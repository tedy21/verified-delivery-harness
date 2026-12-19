"""Deterministic mold validation (plan C.2 #6, J.3 MOLD-1..3). No model is involved.

Schema-level rules (sourced-or-default, reasons, Decimal money, unique ids, handlers for every kind a
rule applies to) are enforced when the Mold is parsed (schema.py). This module adds the checks that
need outside evidence:

- MOLD-1  every cited qid exists in one of the conversation files the mold names;
- MOLD-2  every named conversation file exists and is readable;
- MOLD-3  a change version: every rule that changed or was added carries `effective_from` (plan I-11);
- CAT-1   with a world catalog: every service tool is in the world's tools/list, a write is a tool
          whose schema has `idempotency_key`, and an `amount_field` is a property of that tool.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from vdh.mold.diff import diff_molds
from vdh.mold.schema import Mold


@dataclass
class Report:
    errors: list[str] = field(default_factory=list)
    decisions: int = 0
    defaults: list[str] = field(default_factory=list)  # paths of marked defaults: what to confirm with the client
    qids_cited: int = 0

    @property
    def ok(self) -> bool:
        return not self.errors


def load_qids(path: Path) -> set[str]:
    qids: set[str] = set()
    for i, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        if not line.strip():
            continue
        try:
            rec = json.loads(line)
        except ValueError:
            continue  # a torn line from a crash is reported by the ledger reader, not here
        if "qid" in rec:
            qids.add(rec["qid"])
    return qids


def load_records(path: Path) -> list[dict[str, Any]]:
    out = []
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if isinstance(rec, dict) and "qid" in rec:
            out.append(rec)
    return out


def validate(mold: Mold, *, base_dir: Path, previous: Mold | None = None, live: Mold | None = None,
             catalog: dict[str, dict[str, Any]] | None = None) -> Report:
    """`base_dir` resolves the mold's relative conversation paths. `catalog` maps tool name -> inputSchema.

    `previous` is the parent in the version history. `live` is the version being served, when that is an older one
    (the parent was built but its release was blocked): what counts as changed is judged against `live`."""
    rep = Report()

    known_qids: set[str] = set()
    records: list[dict[str, Any]] = []
    for rel in mold.conversation_files:
        p = (base_dir / rel).resolve()
        if base_dir.resolve() not in p.parents and p != base_dir.resolve():
            rep.errors.append(f"MOLD-2 conversation file {rel} is outside the evidence directory")
            continue
        if not p.is_file():
            rep.errors.append(f"MOLD-2 conversation file {rel} does not exist")
            continue
        known_qids |= load_qids(p)
        records += load_records(p)

    for path, item in mold.decided_items():
        rep.decisions += 1
        if item.default:
            rep.defaults.append(path)
            continue
        rep.qids_cited += len(item.source_qids)
        missing = [q for q in item.source_qids if q not in known_qids]
        if missing:
            rep.errors.append(f"MOLD-1 {path} cites qids not in its conversations: {missing}")

    if previous is not None:
        if previous.product_id != mold.product_id or mold.version != previous.version + 1:
            rep.errors.append("MOLD-3 a change version must follow its parent version of the same product")
        d = diff_molds(live or previous, mold)
        for rid in d.rules_added + [c.id for c in d.rules_changed]:
            rule = next(r for r in mold.rules if r.id == rid)
            if rule.effective_from is None:
                rep.errors.append(f"MOLD-3 rule {rid} changed in v{mold.version} but has no effective_from")

    if mold.program is not None:
        from vdh.mold.program import validate_program

        from vdh.mold.evidence import check_evidence

        rep.errors += [f"PROG {e}" for e in validate_program(mold.program, {r.id: r for r in mold.rules}, catalog)]
        rep.errors += check_evidence(mold, records)

    if catalog is not None:
        for s in mold.services:
            schema = catalog.get(s.tool)
            if schema is None:
                rep.errors.append(f"CAT-1 service {s.tool} is not in the world's tools/list")
                continue
            props = schema.get("properties") or {}
            if s.writes != ("idempotency_key" in props):
                rep.errors.append(f"CAT-1 service {s.tool}: writes={s.writes} disagrees with its schema")
            if s.amount_field is not None and s.amount_field not in props:
                rep.errors.append(f"CAT-1 service {s.tool}: amount_field {s.amount_field} is not in its schema")
    return rep
