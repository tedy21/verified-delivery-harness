"""Keeps the acceptance checks out of a builder's reach, with the kernel and not only by agreement.

`run_builder` runs a builder's command in a bubblewrap sandbox that is built from an empty file system: the product repository
(read and write), the system, this package and its Python packages (read only). The checks, the harness's home, its ledger and
the rest of the disk are not mounted there, so no path leads to them. No root is needed.

Every session is recorded with a fingerprint of the app it left behind and with the result of a probe: the same sandbox tries to
open every check file. The probe is also run without the sandbox, where it must succeed; otherwise it would prove nothing.

`copies` finds checks that were committed into the product. The gate refuses such a version.

What this does not do: it cannot stop a person from writing an app outside a session. The gate then records that no session
made this app (`builder_session` is empty), and refuses it when VDH_REQUIRE_BUILDER_SESSION is on."""

from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
import sys
import uuid
from pathlib import Path
from typing import Any

from vdh.ledger.writer import Ledger
from vdh.store.db import utcnow

SRC = Path(__file__).resolve().parents[2]  # the folder holding the vdh package
_PROBE = """import json, sys
got = []
for p in json.load(sys.stdin):
    try:
        open(p, "rb").read(1)
        got.append(p)
    except OSError:
        pass
print(json.dumps(got))"""


class BarrierUnavailable(RuntimeError):
    pass


def available() -> bool:
    return shutil.which("bwrap") is not None and subprocess.run(
        ["bwrap", "--ro-bind", "/", "/", "--unshare-user", "true"], capture_output=True).returncode == 0


def sandbox(cmd: list[str], repo: Path, *, network: bool = False) -> list[str]:
    """`cmd` in a file system that holds nothing but what is listed here."""
    repo = repo.resolve()
    site = [Path(p) for p in sys.path if p.endswith("site-packages") and Path(p).is_dir()]
    args = ["bwrap", "--die-with-parent", "--unshare-all", *(["--share-net"] if network else []), "--clearenv",
            "--setenv", "PATH", "/usr/bin:/bin", "--setenv", "HOME", "/tmp", "--setenv", "PYTHONDONTWRITEBYTECODE", "1",
            "--setenv", "PYTHONPATH", ":".join(str(p) for p in (SRC, *site)),
            "--ro-bind", "/usr", "/usr", "--ro-bind", "/etc", "/etc", "--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp"]
    for p in ("/bin", "/lib", "/lib64", "/sbin"):
        if Path(p).is_symlink():
            args += ["--symlink", str(Path(p).readlink()), p]
        elif Path(p).exists():
            args += ["--ro-bind", p, p]
    for d in (SRC / "vdh", *site):
        args += ["--ro-bind", str(d), str(d)]
    return [*args, "--bind", str(repo), str(repo), "--chdir", str(repo), "--", *cmd]


def check_files(checks: Path) -> list[Path]:
    return sorted(p.resolve() for p in checks.rglob("*") if p.is_file() and "__pycache__" not in p.parts) if checks.exists() else []


def probe(repo: Path, checks: Path) -> dict[str, Any]:
    """Which check files can be opened from a builder's sandbox, and how many from outside it."""
    files = json.dumps([str(p) for p in check_files(checks)])
    py = ["/usr/bin/python3", "-c", _PROBE]
    out = {}
    for where, cmd in (("inside", sandbox(py, repo)), ("outside", py)):
        r = subprocess.run(cmd, input=files, capture_output=True, text=True, timeout=60)
        if r.returncode:  # a probe that did not run must never look like a closed door
            raise BarrierUnavailable(f"the probe did not run {where} the sandbox: {r.stderr[-300:]}")
        out[where] = json.loads(r.stdout)
    return {"check_files": len(json.loads(files)), "readable_inside": out["inside"], "readable_outside": len(out["outside"])}


def app_fingerprint(app: Path) -> str:
    """The same for a working copy and for the exported commit: names and contents, without compiled files."""
    h = hashlib.sha256()
    for f in sorted(p for p in app.rglob("*") if p.is_file() and "__pycache__" not in p.parts):
        data = f.read_bytes()
        h.update(f"{f.relative_to(app).as_posix()}\0{len(data)}\0".encode() + data)
    return h.hexdigest()


def run_builder(cmd: list[str], *, product_id: str, repo: Path, checks: Path, ledger: Ledger, network: bool = False,
                timeout_s: float | None = None) -> Any:
    """Run a builder's command behind the barrier and record the session. Refuses to start without a working sandbox."""
    if not available():
        raise BarrierUnavailable("bubblewrap (bwrap) is missing or not allowed here; the builder was not started")
    if checks.resolve().is_relative_to(repo.resolve()):
        raise BarrierUnavailable("the checks are inside the product repository")
    before, started = probe(repo, checks), utcnow()
    if before["readable_inside"]:
        raise BarrierUnavailable(f"the sandbox can read the checks: {before['readable_inside'][:3]}")
    try:
        code = subprocess.run(sandbox(cmd, repo, network=network), timeout=timeout_s).returncode
    except subprocess.TimeoutExpired:
        code = -1
    return ledger.append("builder_sessions", {
        "id": f"session-{uuid.uuid4().hex[:12]}", "product_id": product_id, "command": cmd[0], "network": network,
        "started": started, "ended": utcnow(), "exit_code": code, "app_sha256": app_fingerprint(repo / "app"), **before})


def session_of(ledger: Ledger, product_id: str, app: Path) -> str | None:
    """The recorded session that left exactly this app behind."""
    want = app_fingerprint(app)
    return next((s.id for s in reversed(ledger.read("builder_sessions").records)
                 if s.product_id == product_id and s.app_sha256 == want and s.exit_code == 0 and not s.readable_inside), None)


def _lines(text: str) -> set[str]:
    return {" ".join(x.split()) for x in text.splitlines() if len(x.strip()) >= 30}


def copies(repo: Path, commit: str, checks: Path) -> list[str]:
    """Files of this commit that hold a fifth or more of a check program, also when renamed or partly edited."""
    wanted = [w for f in check_files(checks) if f.suffix == ".py" and (w := _lines(f.read_text(errors="replace")))]
    if not wanted:
        return []

    def git(*a: str) -> bytes:
        return subprocess.run(["git", "-C", str(repo), *a], capture_output=True, check=True).stdout
    out = []
    for name in filter(None, git("ls-tree", "-r", "-z", "--name-only", commit).decode().split("\0")):
        have = _lines(git("show", f"{commit}:{name}").decode(errors="replace"))
        if any(len(have & w) >= max(1, len(w) / 5) for w in wanted):
            out.append(name)
    return out
