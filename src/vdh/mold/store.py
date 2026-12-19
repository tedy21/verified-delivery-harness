"""Versioned mold store inside a product repository (plan J.1: mold/mold.yaml, mold/CHANGELOG.md).

Layout under `<product repo>/mold/`:
  v1.yaml, v2.yaml, ...   immutable history, published whole or not at all (temp file + fsync + link)
  HASHES                  append-only anchor: one "vN <sha256>" line per published version
  mold.yaml               derived: a copy of the newest vN.yaml
  CHANGELOG.md            derived: rendered from the verified history, one entry per version
  .lock                   writer lock (flock)

Integrity on every read (`verify`): versions are 1..N with no gaps, each file is in canonical form,
its hash matches its HASHES line, and each version names its predecessor's hash. An edited or missing
version is an error; it is never repaired.

Publishing a version is: link vN.yaml -> append HASHES -> replace mold.yaml -> replace CHANGELOG.md.
A crash can stop it between any two steps. `recover()` finishes only that exact interrupted state
(newest version not yet anchored, derived files behind it); anything else raises.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterator

import yaml

from vdh.mold.diff import diff_molds
from vdh.mold.schema import Mold
from vdh.mold.validator import Report, validate


class MoldError(Exception):
    def __init__(self, message: str, report: Report | None = None) -> None:
        super().__init__(message)
        self.report = report


class MoldIntegrityError(MoldError):
    """History was edited, lost or does not chain. Needs a person; never repaired automatically."""


def _dump(m: Mold) -> dict[str, Any]:
    return m.model_dump(mode="json", by_alias=True, exclude={"program"} if m.program is None else None)


def canonical(m: Mold) -> bytes:
    return json.dumps(_dump(m), sort_keys=True, separators=(",", ":"),
                      ensure_ascii=False).encode("utf-8")


def mold_sha256(m: Mold) -> str:
    return hashlib.sha256(canonical(m)).hexdigest()


def to_yaml(m: Mold) -> str:
    return yaml.safe_dump(_dump(m), sort_keys=False,
                          allow_unicode=True)


def from_yaml(text: str) -> Mold:
    # safe_load parses 1.5 as a float; the schema refuses floats, so numbers must be quoted strings.
    return Mold.model_validate(yaml.safe_load(text))


def _fsync_dir(d: Path) -> None:
    try:
        fd = os.open(d, os.O_RDONLY)
    except OSError:
        return  # platforms without directory fds
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def _write_tmp(d: Path, name: str, body: bytes) -> Path:
    tmp = d / f".{name}.{os.getpid()}.{uuid.uuid4().hex}.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o444)
    try:
        view = memoryview(body)
        while view:
            view = view[os.write(fd, view):]
        os.fsync(fd)
    finally:
        os.close(fd)
    return tmp


def _replace_atomic(d: Path, name: str, body: bytes) -> None:
    tmp = _write_tmp(d, name, body)
    os.replace(tmp, d / name)
    _fsync_dir(d)


@dataclass
class Verified:
    molds: list[Mold] = field(default_factory=list)
    shas: list[str] = field(default_factory=list)
    unanchored: bool = False  # newest version linked but its HASHES line not yet written (interrupted)
    pointer_stale: bool = False  # mold.yaml missing or equal to the previous version (interrupted)
    changelog_behind: bool = False  # CHANGELOG.md is a strict prefix of the rendering (interrupted)

    @property
    def incomplete(self) -> bool:
        return self.unanchored or self.pointer_stale or self.changelog_behind


class MoldStore:
    def __init__(self, repo_dir: Path, evidence_dir: Path) -> None:
        """`repo_dir`: the product repository. `evidence_dir`: where conversation files resolve."""
        self.dir = repo_dir / "mold"
        self.evidence_dir = evidence_dir

    # --- reading -----------------------------------------------------------------------------------

    def versions(self) -> list[int]:
        if not self.dir.is_dir():
            return []
        return sorted(int(p.stem[1:]) for p in self.dir.glob("v*.yaml") if p.stem[1:].isdigit())

    def _anchors(self) -> list[tuple[int, str]]:
        p = self.dir / "HASHES"
        if not p.exists():
            return []
        out = []
        for i, line in enumerate(p.read_text(encoding="utf-8").splitlines(), 1):
            parts = line.split()
            if len(parts) != 2 or not parts[0].startswith("v") or not parts[0][1:].isdigit():
                raise MoldIntegrityError(f"HASHES line {i} is malformed")
            out.append((int(parts[0][1:]), parts[1]))
        return out

    def verify(self) -> Verified:
        """Check the whole history. Raises MoldIntegrityError on anything but a known interrupted publish."""
        res = Verified()
        vs = self.versions()
        if vs != list(range(1, len(vs) + 1)):
            raise MoldIntegrityError(f"mold versions are not 1..N without gaps: {vs}")
        anchors = self._anchors()
        if [v for v, _ in anchors] != list(range(1, len(anchors) + 1)):
            raise MoldIntegrityError("HASHES is not v1..vN in order")
        if len(anchors) > len(vs):
            raise MoldIntegrityError(f"version v{len(vs) + 1} is anchored in HASHES but its file is missing")
        if len(vs) > len(anchors) + 1:
            raise MoldIntegrityError("more than one version is missing from HASHES")
        for v in vs:
            text = (self.dir / f"v{v}.yaml").read_text(encoding="utf-8")
            try:
                m = from_yaml(text)
            except Exception as e:  # noqa: BLE001 - any parse failure is corruption
                raise MoldIntegrityError(f"v{v}.yaml does not parse: {e}") from e
            if text != to_yaml(m):
                raise MoldIntegrityError(f"v{v}.yaml is not in canonical form (edited by hand?)")
            sha = mold_sha256(m)
            if m.version != v:
                raise MoldIntegrityError(f"v{v}.yaml says version {m.version}")
            if v <= len(anchors) and anchors[v - 1][1] != sha:
                raise MoldIntegrityError(f"v{v}.yaml does not match its recorded hash")
            if v > 1 and m.parent_sha256 != res.shas[-1]:
                raise MoldIntegrityError(f"v{v}.yaml does not name v{v - 1}'s hash as its parent")
            if v > 1 and m.product_id != res.molds[0].product_id:
                raise MoldIntegrityError(f"v{v}.yaml belongs to another product")
            res.molds.append(m)
            res.shas.append(sha)
        res.unanchored = len(vs) == len(anchors) + 1

        ptr = self.dir / "mold.yaml"
        if res.molds:
            latest = (self.dir / f"v{vs[-1]}.yaml").read_text(encoding="utf-8")
            prev = (self.dir / f"v{vs[-2]}.yaml").read_text(encoding="utf-8") if len(vs) > 1 else None
            cur = ptr.read_text(encoding="utf-8") if ptr.exists() else None
            if cur != latest:
                # Only the newest publish can be unfinished; the pointer may then lag by exactly one.
                if cur is None or cur == prev:
                    res.pointer_stale = True
                else:
                    raise MoldIntegrityError("mold.yaml does not match the newest version")
        elif ptr.exists():
            raise MoldIntegrityError("mold.yaml exists but there is no version history")

        log = self.dir / "CHANGELOG.md"
        have = log.read_text(encoding="utf-8") if log.exists() else ""
        if have != self._render_changelog(res.molds, res.shas):
            # Replaced atomically, so an interrupted publish leaves exactly the previous rendering.
            if have == self._render_changelog(res.molds[:-1], res.shas[:-1]):
                res.changelog_behind = True
            else:
                raise MoldIntegrityError("CHANGELOG.md disagrees with the version history")
        # Publish order is link -> anchor -> pointer -> changelog, so an earlier step undone implies
        # every later one is undone too. Any other combination is tampering, not a crash.
        if (res.unanchored and not res.pointer_stale) or (res.pointer_stale and not res.changelog_behind):
            raise MoldIntegrityError("mold files are in a state no interrupted publish can produce")
        return res

    def load(self, version: int | None = None) -> Mold:
        """Return a verified version. Raises if history is corrupt or a publish is unfinished."""
        res = self.verify()
        if not res.molds:
            raise MoldError("no mold versions yet")
        if res.incomplete:
            raise MoldError("the newest mold publish was interrupted; call recover() first")
        v = len(res.molds) if version is None else version
        if not 1 <= v <= len(res.molds):
            raise MoldError(f"no mold version {v}")
        return res.molds[v - 1]

    # --- writing -----------------------------------------------------------------------------------

    @contextmanager
    def _locked(self) -> Iterator[None]:
        self.dir.mkdir(parents=True, exist_ok=True)
        with open(self.dir / ".lock", "a") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(f, fcntl.LOCK_UN)

    def recover(self) -> Verified:
        """Finish an interrupted publish and remove stale temp files. Never touches verified history."""
        with self._locked():
            return self._recover()

    def _recover(self) -> Verified:
        for tmp in self.dir.glob(".*.tmp"):
            tmp.unlink(missing_ok=True)  # never published; we hold the only writer lock
        res = self.verify()
        if res.incomplete:
            self._finish(res.molds, res.shas, anchored=not res.unanchored)
            res = self.verify()
        return res

    def write(self, mold: Mold, *, catalog: dict[str, dict[str, Any]] | None = None,
              live: Mold | None = None) -> tuple[str, Report]:
        with self._locked():
            res = self._recover()
            previous = res.molds[-1] if res.molds else None
            expected = len(res.molds) + 1
            if mold.version != expected:
                raise MoldError(f"next version must be {expected}, got {mold.version}")
            if previous is not None and mold.parent_sha256 != res.shas[-1]:
                raise MoldError("parent_sha256 does not match the current version")
            report = validate(mold, base_dir=self.evidence_dir, previous=previous, live=live, catalog=catalog)
            if not report.ok:
                raise MoldError("mold failed validation: " + "; ".join(report.errors), report)

            body = to_yaml(mold).encode("utf-8")
            if from_yaml(body.decode()) != mold:
                raise MoldError("YAML round trip changed the mold; refusing to write it")
            tmp = _write_tmp(self.dir, f"v{mold.version}.yaml", body)
            try:
                os.link(tmp, self.dir / f"v{mold.version}.yaml")  # fails if the version exists
            except FileExistsError as e:
                raise MoldError(f"version {mold.version} already exists") from e
            finally:
                tmp.unlink(missing_ok=True)
            _fsync_dir(self.dir)
            self._finish(res.molds + [mold], res.shas + [mold_sha256(mold)], anchored=False)
            return mold_sha256(mold), report

    def _finish(self, molds: list[Mold], shas: list[str], *, anchored: bool) -> None:
        """Complete the publish of the newest version: anchor, pointer, changelog (each idempotent)."""
        n = len(molds)
        if not anchored:
            with open(self.dir / "HASHES", "a", encoding="utf-8") as f:
                f.write(f"v{n} {shas[-1]}\n")
                f.flush()
                os.fsync(f.fileno())
            _fsync_dir(self.dir)
        latest = (self.dir / f"v{n}.yaml").read_bytes()
        ptr = self.dir / "mold.yaml"
        if not ptr.exists() or ptr.read_bytes() != latest:
            _replace_atomic(self.dir, "mold.yaml", latest)
        want = self._render_changelog(molds, shas)
        log = self.dir / "CHANGELOG.md"
        if not log.exists() or log.read_text(encoding="utf-8") != want:
            _replace_atomic(self.dir, "CHANGELOG.md", want.encode("utf-8"))

    @staticmethod
    def _render_changelog(molds: list[Mold], shas: list[str]) -> str:
        """Deterministic: the changelog is a function of the verified history, so it can be rebuilt."""
        out = []
        for i, (m, sha) in enumerate(zip(molds, shas)):
            items = m.decided_items()
            defaults = [p for p, it in items if it.default]
            lines = [f"## v{m.version}", "", f"- order: `{m.order_id}`", f"- sha256: `{sha}`",
                     f"- decisions: {len(items)} ({len(defaults)} marked defaults)"]
            if defaults:
                lines.append("- defaults to confirm with the client: " + ", ".join(f"`{p}`" for p in defaults))
            if i > 0:
                lines.append("- diff: `" + json.dumps(diff_molds(molds[i - 1], m).as_dict(), sort_keys=True) + "`")
            out.append("\n".join(lines) + "\n\n")
        return "".join(out)
