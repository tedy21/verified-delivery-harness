"""Append-only JSONL ledger (plan C.2 #20, J.2).

Each append validates the record against its schema, takes an exclusive flock (safe across
processes), writes one complete line with O_APPEND, then fsyncs the file. The directory is
fsynced when a file is first created. A record is durable once `append` returns.

There is no update or delete API: the ledger is append-only by construction.
"""

from __future__ import annotations

import fcntl
import json
import os
import threading
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from vdh.ledger.schemas import KINDS, Record


class LedgerError(Exception):
    pass


class LedgerCorrupt(LedgerError):
    """A line in the middle of a ledger file does not parse or validate."""


@dataclass(frozen=True)
class ReadResult:
    records: list[Record]
    torn_lines: list[int]  # 1-based line numbers of writes cut off by a crash; reported, never silently dropped


class Ledger:
    def __init__(self, root: Path | str) -> None:
        self.root = Path(root)
        self._lock = threading.Lock()

    def path(self, kind: str) -> Path:
        if kind not in KINDS:
            raise LedgerError(f"unknown ledger kind {kind!r}")
        return self.root / f"{kind}.jsonl"

    def append(self, kind: str, record: Record | dict[str, Any]) -> Record:
        model = KINDS[kind] if kind in KINDS else None
        if model is None:
            raise LedgerError(f"unknown ledger kind {kind!r}")
        if isinstance(record, dict):
            try:
                record = model.model_validate(record)
            except ValidationError as e:
                raise LedgerError(f"invalid {kind} record: {e}") from e
        elif not isinstance(record, model):
            raise LedgerError(f"{kind} expects {model.__name__}, got {type(record).__name__}")
        line = json.dumps(record.model_dump(mode="json", by_alias=True), ensure_ascii=False, sort_keys=True)
        if "\n" in line:
            raise LedgerError("serialised record contains a newline")
        data = (line + "\n").encode("utf-8")

        path = self.path(kind)
        with self._lock:
            self.root.mkdir(parents=True, exist_ok=True)
            created = not path.exists()
            fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o644)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX)
                try:
                    self._repair_missing_newline(fd, path)
                    written = 0
                    while written < len(data):
                        written += os.write(fd, data[written:])
                    os.fsync(fd)
                finally:
                    fcntl.flock(fd, fcntl.LOCK_UN)
            finally:
                os.close(fd)
            if created:
                dfd = os.open(self.root, os.O_RDONLY)
                try:
                    os.fsync(dfd)
                finally:
                    os.close(dfd)
        return record

    @staticmethod
    def _repair_missing_newline(fd: int, path: Path) -> None:
        """If a crash left a torn final line, terminate it so the next record starts on its own line.

        The torn fragment stays in the file (append-only) and is reported by `read`.
        """
        size = os.fstat(fd).st_size
        if size == 0:
            return
        with open(path, "rb") as f:
            f.seek(size - 1)
            if f.read(1) != b"\n":
                os.write(fd, b"\n")

    def read(self, kind: str) -> ReadResult:
        model = KINDS[kind]
        path = self.path(kind)
        if not path.exists():
            return ReadResult([], [])
        records: list[Record] = []
        torn: list[int] = []
        for i, b in enumerate(path.read_bytes().split(b"\n"), 1):
            if not b:
                continue
            try:
                obj = json.loads(b)
            except ValueError:
                # Not even JSON: a write cut off by a crash. Kept in the file, reported, never parsed.
                torn.append(i)
                continue
            try:
                records.append(model.model_validate(obj))
            except ValidationError as e:
                # Complete JSON that breaks the schema is corruption or tampering, not a crash.
                raise LedgerCorrupt(f"{path}:{i}: {e}") from e
        return ReadResult(records, torn)

    def iter_records(self, kind: str) -> Iterator[Record]:
        yield from self.read(kind).records
