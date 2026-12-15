"""Structured difference between two mold versions (plan C.3 change order step 3).

It drives the change fast path (which rules the builder must touch, which checks the examiner must
rewrite) and feeds the release record and CHANGELOG. Pure function: no I/O, no model.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from vdh.mold.schema import Mold, Rule


@dataclass(frozen=True)
class FieldChange:
    field: str
    before: Any
    after: Any


@dataclass(frozen=True)
class RuleChange:
    id: str
    changes: list[FieldChange]


@dataclass
class MoldDiff:
    """Behaviour changes (what the app does) are kept apart from metadata changes (provenance, open
    questions). Confirming a default without changing its values is metadata only."""

    from_version: int
    to_version: int
    rules_added: list[str] = field(default_factory=list)
    rules_removed: list[str] = field(default_factory=list)
    rules_changed: list[RuleChange] = field(default_factory=list)
    deliveries_added: list[str] = field(default_factory=list)
    deliveries_removed: list[str] = field(default_factory=list)
    deliveries_changed: list[str] = field(default_factory=list)
    services_added: list[str] = field(default_factory=list)
    services_removed: list[str] = field(default_factory=list)
    services_changed: list[str] = field(default_factory=list)
    success_added: list[str] = field(default_factory=list)
    success_removed: list[str] = field(default_factory=list)
    success_changed: list[str] = field(default_factory=list)
    rounding_changed: bool = False
    # metadata only: never makes the diff non-empty, never touches a rule
    provenance_changed: list[str] = field(default_factory=list)  # e.g. "rules.LIMIT", "rounding"
    open_questions_added: list[str] = field(default_factory=list)
    open_questions_removed: list[str] = field(default_factory=list)

    @property
    def empty(self) -> bool:
        """True when behaviour is unchanged (metadata changes may still be present)."""
        return not any((self.rules_added, self.rules_removed, self.rules_changed, self.deliveries_added,
                        self.deliveries_removed, self.deliveries_changed, self.services_added,
                        self.services_removed, self.services_changed, self.success_added,
                        self.success_removed, self.success_changed, self.rounding_changed))

    @property
    def metadata_only(self) -> bool:
        return self.empty and bool(self.provenance_changed or self.open_questions_added
                                   or self.open_questions_removed)

    @property
    def touched_rules(self) -> list[str]:
        """Rules whose checks must be (re)written and whose code the builder may change."""
        return sorted(set(self.rules_added) | {c.id for c in self.rules_changed})

    def as_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for k, v in vars(self).items():
            out[k] = [{"id": c.id, "changes": [vars(f) for f in c.changes]} for c in v] if k == "rules_changed" else v
        return out


# Provenance: who/why a decision was made. A change there is not a change in behaviour. `checks` is
# examiner output. The `default` flag is provenance too: confirming a default keeps behaviour.
PROVENANCE = frozenset({"source_qids", "reason", "default", "default_reason"})
_IGNORED_RULE_FIELDS = PROVENANCE | {"checks"}


def _rule_changes(a: Rule, b: Rule) -> list[FieldChange]:
    da, db = a.model_dump(mode="json"), b.model_dump(mode="json")
    out = []
    for k in sorted(set(da) | set(db)):
        if k in _IGNORED_RULE_FIELDS:
            continue
        if k == "params":
            pa, pb = da.get(k) or {}, db.get(k) or {}
            for name in sorted(set(pa) | set(pb)):
                if pa.get(name) != pb.get(name):
                    out.append(FieldChange(f"params.{name}", pa.get(name), pb.get(name)))
        elif da.get(k) != db.get(k):
            out.append(FieldChange(k, da.get(k), db.get(k)))
    return out


def _split(item: Any, ignore: frozenset[str] = PROVENANCE) -> tuple[dict[str, Any], dict[str, Any]]:
    d = item.model_dump(mode="json")
    return ({k: v for k, v in d.items() if k not in ignore}, {k: v for k, v in d.items() if k in PROVENANCE})


def diff_molds(a: Mold, b: Mold) -> MoldDiff:
    d = MoldDiff(a.version, b.version)
    ra, rb = {r.id: r for r in a.rules}, {r.id: r for r in b.rules}
    d.rules_added = sorted(set(rb) - set(ra))
    d.rules_removed = sorted(set(ra) - set(rb))
    for rid in sorted(set(ra) & set(rb)):
        ch = _rule_changes(ra[rid], rb[rid])
        if ch:
            d.rules_changed.append(RuleChange(rid, ch))
        if _split(ra[rid])[1] != _split(rb[rid])[1]:
            d.provenance_changed.append(f"rules.{rid}")
    for name, key in (("deliveries", "kind"), ("services", "tool"), ("success", "metric")):
        ka = {getattr(i, key): _split(i) for i in getattr(a, name)}
        kb = {getattr(i, key): _split(i) for i in getattr(b, name)}
        setattr(d, f"{name}_added", sorted(set(kb) - set(ka)))
        setattr(d, f"{name}_removed", sorted(set(ka) - set(kb)))
        common = sorted(set(ka) & set(kb))
        setattr(d, f"{name}_changed", [k for k in common if ka[k][0] != kb[k][0]])
        d.provenance_changed += [f"{name}.{k}" for k in common if ka[k][1] != kb[k][1]]
    ra_, rb_ = a.rounding, b.rounding
    if ra_ is None or rb_ is None:
        d.rounding_changed = (ra_ is None) != (rb_ is None)
    else:
        d.rounding_changed = _split(ra_)[0] != _split(rb_)[0]
        if _split(ra_)[1] != _split(rb_)[1]:
            d.provenance_changed.append("rounding")
    d.open_questions_added = [q for q in b.open_questions if q not in a.open_questions]
    d.open_questions_removed = [q for q in a.open_questions if q not in b.open_questions]
    return d
