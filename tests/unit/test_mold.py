"""Versioned mold (M1): schema, validator, diff, store. Unit level (L0).

The example product below is invented test data ("Example Co", made-up rules). It is not a client
policy and not the Halden case.
"""

import json
from pathlib import Path

import pytest
from pydantic import ValidationError

from vdh.mold.diff import diff_molds
from vdh.mold.schema import Mold
from vdh.mold.store import MoldError, MoldStore, from_yaml, mold_sha256, to_yaml
from vdh.mold.validator import validate

CONV = "conversations/example/order-1.jsonl"


def write_conv(base: Path, rel: str = CONV, qids=("q-1", "q-2", "q-3")) -> None:
    p = base / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("".join(json.dumps({"qid": q, "question": "?", "answer": "!"}) + "\n" for q in qids))


def mold_dict(**over):
    d = {
        "schema": "mold.v1", "product_id": "example-1", "version": 1, "order_id": "order-1",
        "client_name": "Example Co", "request_text": "EXAMPLE request", "summary": "EXAMPLE app",
        "conversation_files": [CONV],
        "deliveries": [{"kind": "example.created", "handler": "on_created", "business_id": "item.id",
                        "source_qids": ["q-1"], "reason": "the brief lists this kind"}],
        "rules": [
            {"id": "LIMIT", "kind": "threshold", "text": "amounts above the limit need approval",
             "params": {"limit": {"type": "money", "value": "100.00"}}, "applies_to": ["example.created"],
             "source_qids": ["q-2"], "reason": "finance stated the limit"},
            {"id": "ROUNDING_NOTE", "kind": "other", "text": "round to the cent",
             "default": True, "default_reason": "nobody specified rounding", "reason": "common practice"},
        ],
        "services": [{"tool": "records_update", "purpose": "change a record", "writes": True,
                      "source_qids": ["q-3"], "reason": "IT named the system"}],
        "rounding": {"mode": "ROUND_HALF_UP", "places": 2, "default": True,
                     "default_reason": "not asked yet", "reason": "cents"},
    }
    d.update(over)
    return d


# --- schema --------------------------------------------------------------------------------------

def test_valid_mold_parses():
    m = Mold.model_validate(mold_dict())
    assert m.rules[0].params["limit"].decimal() == __import__("decimal").Decimal("100.00")


@pytest.mark.parametrize("rule_patch,msg", [
    ({"source_qids": []}, "must cite the qids"),
    ({"source_qids": [], "default": True}, "must say why"),
    ({"default": True, "default_reason": "x"}, "cites no qids"),
    ({"reason": ""}, "at least 1 character"),
    ({"params": {"limit": {"type": "money", "value": 100.0}}}, "no floats"),
    ({"params": {"limit": {"type": "money", "value": "100.001"}}}, "at most 2 decimal places"),
    ({"params": {"limit": {"type": "money", "value": "abc"}}}, "not a decimal"),
    ({"params": {"limit": {"type": "money", "value": "NaN"}}}, "finite"),
    ({"params": {"n": {"type": "int", "value": True}}}, "integer"),
    ({"params": {"d": {"type": "date", "value": "2026-13-01"}}}, "does not match format"),
    ({"applies_to": ["unknown.kind"]}, "no handler"),
    ({"id": "bad id!"}, "short identifier"),
    ({"effective_from": "yesterday"}, "isoformat"),
    ({"surprise": 1}, "Extra inputs"),
])
def test_schema_refuses(rule_patch, msg):
    d = mold_dict()
    d["rules"][0] = {**d["rules"][0], **rule_patch}
    with pytest.raises(ValidationError, match=msg):
        Mold.model_validate(d)


def test_structure_refusals():
    with pytest.raises(ValidationError, match="duplicate rule ids"):
        d = mold_dict()
        d["rules"].append(dict(d["rules"][0]))
        Mold.model_validate(d)
    with pytest.raises(ValidationError, match="no parent"):
        Mold.model_validate(mold_dict(parent_sha256="abc"))
    with pytest.raises(ValidationError, match="names its parent"):
        Mold.model_validate(mold_dict(version=2))
    with pytest.raises(ValidationError, match="conversation"):
        Mold.model_validate(mold_dict(conversation_files=[]))


# --- validator -----------------------------------------------------------------------------------

def test_validator_accepts_and_lists_defaults(tmp_path):
    write_conv(tmp_path)
    rep = validate(Mold.model_validate(mold_dict()), base_dir=tmp_path)
    assert rep.ok, rep.errors
    assert rep.defaults == ["rules.ROUNDING_NOTE", "rounding"]
    assert rep.decisions == 5 and rep.qids_cited == 3


def test_validator_mold1_unknown_qid(tmp_path):
    write_conv(tmp_path, qids=("q-1", "q-2"))  # q-3 never asked
    rep = validate(Mold.model_validate(mold_dict()), base_dir=tmp_path)
    assert rep.errors == ["MOLD-1 services.records_update cites qids not in its conversations: ['q-3']"]


def test_validator_mold2_missing_or_escaping_conversation(tmp_path):
    rep = validate(Mold.model_validate(mold_dict()), base_dir=tmp_path)
    assert any(e.startswith("MOLD-2") for e in rep.errors)
    rep = validate(Mold.model_validate(mold_dict(conversation_files=["../outside.jsonl"])), base_dir=tmp_path)
    assert any("outside the evidence directory" in e for e in rep.errors)


def test_validator_catalog_checks(tmp_path):
    write_conv(tmp_path)
    m = Mold.model_validate(mold_dict())
    good = {"records_update": {"properties": {"record_id": {}, "delta": {}, "idempotency_key": {}}}}
    assert validate(m, base_dir=tmp_path, catalog=good).ok
    assert "not in the world's tools/list" in validate(m, base_dir=tmp_path, catalog={}).errors[0]
    no_key = {"records_update": {"properties": {"record_id": {}}}}
    assert "disagrees with its schema" in validate(m, base_dir=tmp_path, catalog=no_key).errors[0]
    d = mold_dict()
    d["services"][0]["amount_field"] = "amount"
    assert "amount_field amount" in validate(Mold.model_validate(d), base_dir=tmp_path, catalog=good).errors[0]


# --- diff and versions ---------------------------------------------------------------------------

def v2_from(v1: Mold, **rule_over) -> Mold:
    d = v1.model_dump(mode="json", by_alias=True)
    d.update(version=2, parent_sha256=mold_sha256(v1), order_id="order-2",
             conversation_files=[CONV, "conversations/example/order-2.jsonl"])
    d["rules"][0] = {**d["rules"][0], **rule_over}
    return Mold.model_validate(d)


def test_diff_reports_param_change_and_ignores_provenance():
    v1 = Mold.model_validate(mold_dict())
    v2 = v2_from(v1, params={"limit": {"type": "money", "value": "50.00", "unit": None}},
                 effective_from="2026-12-14T12:00:00Z", source_qids=["q-9"], reason="changed by finance")
    d = diff_molds(v1, v2)
    assert d.touched_rules == ["LIMIT"]
    fields = {c.field for c in d.rules_changed[0].changes}
    assert fields == {"params.limit", "effective_from"}  # source_qids / reason are provenance, not behaviour
    assert not diff_molds(v1, v1).rules_changed and diff_molds(v1, v1).empty


def test_store_writes_immutable_chain_and_changelog(tmp_path):
    write_conv(tmp_path)
    write_conv(tmp_path, "conversations/example/order-2.jsonl", qids=("q-9",))
    store = MoldStore(tmp_path / "repo", tmp_path)
    v1 = Mold.model_validate(mold_dict())
    sha1, rep = store.write(v1)
    assert store.versions() == [1] and sha1 == mold_sha256(v1)
    assert store.load() == v1 == from_yaml(to_yaml(v1))

    with pytest.raises(MoldError, match="next version must be 2"):
        store.write(v1)
    bad_parent = v2_from(v1, effective_from="2026-12-14T12:00:00Z").model_copy(update={"parent_sha256": "0" * 64})
    with pytest.raises(MoldError, match="parent_sha256"):
        store.write(bad_parent)
    no_effective = v2_from(v1, params={"limit": {"type": "money", "value": "50.00", "unit": None}})
    with pytest.raises(MoldError, match="MOLD-3 rule LIMIT changed in v2 but has no effective_from"):
        store.write(no_effective)

    v2 = v2_from(v1, params={"limit": {"type": "money", "value": "50.00", "unit": None}},
                 effective_from="2026-12-14T12:00:00Z", source_qids=["q-9"])
    store.write(v2)
    assert store.versions() == [1, 2] and store.load() == v2 and store.load(1) == v1
    assert (tmp_path / "repo/mold/mold.yaml").read_text() == (tmp_path / "repo/mold/v2.yaml").read_text()
    log = (tmp_path / "repo/mold/CHANGELOG.md").read_text()
    assert "## v1" in log and "## v2" in log and "params.limit" in log and "`rounding`" in log


def test_failed_validation_writes_nothing(tmp_path):
    store = MoldStore(tmp_path / "repo", tmp_path)  # no conversation file exists
    with pytest.raises(MoldError) as e:
        store.write(Mold.model_validate(mold_dict()))
    assert e.value.report is not None and not e.value.report.ok
    assert store.versions() == [] and not (tmp_path / "repo/mold/mold.yaml").exists()


def test_yaml_float_is_refused():
    text = to_yaml(Mold.model_validate(mold_dict())).replace("value: '100.00'", "value: 100.00")
    with pytest.raises(ValidationError, match="no floats"):
        from_yaml(text)


# --- integrity, atomicity, recovery (review fixes) --------------------------------------------------

import os
import threading

from vdh.mold import store as store_mod
from vdh.mold.store import MoldIntegrityError

LIMIT_50 = {"limit": {"type": "money", "value": "50.00", "unit": None}}
EFF = "2026-12-14T12:00:00Z"


def _two_versions(tmp_path):
    write_conv(tmp_path)
    write_conv(tmp_path, "conversations/example/order-2.jsonl", qids=("q-9",))
    s = MoldStore(tmp_path / "repo", tmp_path)
    v1 = Mold.model_validate(mold_dict())
    s.write(v1)
    v2 = v2_from(v1, params=LIMIT_50, effective_from=EFF, source_qids=["q-9"])
    return s, v1, v2


def _snapshot(d: Path) -> dict[str, bytes]:
    return {p.name: p.read_bytes() for p in sorted(d.iterdir()) if p.name != ".lock"}


@pytest.mark.parametrize("fail_at", ["link", "anchor", "pointer", "changelog"])
def test_crash_during_publish_is_recoverable_and_never_partial(tmp_path, monkeypatch, fail_at):
    s, v1, v2 = _two_versions(tmp_path)
    real_link, real_replace = os.link, store_mod._replace_atomic
    calls = {"replace": 0}

    def boom(*a, **k):
        raise KeyboardInterrupt("simulated crash")

    if fail_at == "link":
        monkeypatch.setattr(store_mod.os, "link", boom)
    elif fail_at == "anchor":
        monkeypatch.setattr(store_mod.MoldStore, "_finish", lambda *a, **k: boom())
    else:
        def replace(d, name, body):
            if name == ("mold.yaml" if fail_at == "pointer" else "CHANGELOG.md"):
                boom()
            return real_replace(d, name, body)
        monkeypatch.setattr(store_mod, "_replace_atomic", replace)
    with pytest.raises(KeyboardInterrupt):
        s.write(v2)
    monkeypatch.undo()

    # whatever survived is either v1 alone or a whole v2: never a torn file
    for p in s.dir.glob("v*.yaml"):
        from_yaml(p.read_text())
    if fail_at == "link":
        assert s.versions() == [1] and s.load() == v1
    else:
        with pytest.raises(MoldError, match="interrupted"):
            s.load()
        s.recover()
        assert s.load() == v2 and s.load(1) == v1
        assert (s.dir / "mold.yaml").read_text() == (s.dir / "v2.yaml").read_text()
        log = (s.dir / "CHANGELOG.md").read_text()
        assert log.count("## v1") == 1 and log.count("## v2") == 1  # interrupted changelog completed
    assert not list(s.dir.glob(".*.tmp"))


def test_stale_partial_temp_file_is_removed_not_published(tmp_path):
    s, v1, v2 = _two_versions(tmp_path)
    (s.dir / ".v2.yaml.999.dead.tmp").write_text("schema: mold.v1\nproduct_id: exa")  # torn write
    s.write(v2)
    assert s.load() == v2 and not list(s.dir.glob(".*.tmp"))


def test_edited_historical_version_is_detected(tmp_path):
    s, v1, v2 = _two_versions(tmp_path)
    s.write(v2)
    p = s.dir / "v1.yaml"
    os.chmod(p, 0o644)
    p.write_text(p.read_text().replace("'100.00'", "'999.00'"))  # canonical form, different content
    with pytest.raises(MoldIntegrityError, match="v1.yaml does not match its recorded hash"):
        s.load()
    with pytest.raises(MoldIntegrityError):
        s.write(v2.model_copy(update={"version": 3, "parent_sha256": mold_sha256(v2)}))  # never repaired


def test_edited_latest_version_and_missing_version_are_detected(tmp_path):
    s, v1, v2 = _two_versions(tmp_path)
    s.write(v2)
    p = s.dir / "v2.yaml"
    os.chmod(p, 0o644)
    p.write_text(p.read_text() + "# note\n")
    with pytest.raises(MoldIntegrityError, match="canonical"):
        s.load()
    p.unlink()
    with pytest.raises(MoldIntegrityError, match="missing"):
        s.load()


def test_modified_current_pointer_is_detected(tmp_path):
    s, v1, v2 = _two_versions(tmp_path)
    s.write(v2)
    os.chmod(s.dir / "mold.yaml", 0o644)
    (s.dir / "mold.yaml").write_text((s.dir / "v2.yaml").read_text().replace("'50.00'", "'5.00'"))
    with pytest.raises(MoldIntegrityError, match="mold.yaml does not match"):
        s.load()
    with pytest.raises(MoldIntegrityError):
        s.recover()


def test_edited_or_truncated_changelog_is_detected(tmp_path):
    s, v1, v2 = _two_versions(tmp_path)
    s.write(v2)
    log = s.dir / "CHANGELOG.md"
    os.chmod(log, 0o644)
    text = log.read_text()
    log.write_text(text.split("## v2")[0].replace("## v1", "## v1 (edited)"))
    with pytest.raises(MoldIntegrityError, match="CHANGELOG"):
        s.load()
    # v2's entry dropped: same as a crash between pointer and changelog, so detected and restored
    log.write_text(text.split("## v2")[0])
    with pytest.raises(MoldError, match="interrupted"):
        s.load()
    s.recover()
    assert (s.dir / "CHANGELOG.md").read_text() == text
    # dropping an older entry cannot come from a crash: refused, not repaired
    os.chmod(log, 0o644)
    log.write_text("")
    with pytest.raises(MoldIntegrityError, match="CHANGELOG"):
        s.recover()


def test_failed_validation_leaves_existing_versions_unchanged(tmp_path):
    s, v1, v2 = _two_versions(tmp_path)
    before = _snapshot(s.dir)
    no_effective = v2_from(v1, params=LIMIT_50)  # MOLD-3 refuses it
    with pytest.raises(MoldError, match="MOLD-3"):
        s.write(no_effective)
    assert _snapshot(s.dir) == before and s.load() == v1


def test_concurrent_writers_cannot_overwrite_each_other(tmp_path):
    s, v1, v2 = _two_versions(tmp_path)
    other = v2_from(v1, params={"limit": {"type": "money", "value": "75.00", "unit": None}},
                    effective_from=EFF, source_qids=["q-9"])
    results, barrier = [], threading.Barrier(8)

    def go(m):
        barrier.wait()
        try:
            MoldStore(tmp_path / "repo", tmp_path).write(m)
            results.append(("ok", m))
        except MoldError as e:
            results.append(("err", str(e)))

    ts = [threading.Thread(target=go, args=(v2 if i % 2 else other,)) for i in range(8)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    wins = [m for r, m in results if r == "ok"]
    assert len(wins) == 1 and s.versions() == [1, 2] and s.load() == wins[0]
    assert all("next version must be 3" in m for r, m in results if r == "err")


def test_published_version_cannot_be_overwritten_even_bypassing_checks(tmp_path):
    s, v1, v2 = _two_versions(tmp_path)
    s.write(v2)
    with pytest.raises(FileExistsError):
        os.link(store_mod._write_tmp(s.dir, "x", b"y"), s.dir / "v2.yaml")
    assert os.stat(s.dir / "v2.yaml").st_mode & 0o222 == 0  # published files are read-only


# --- diff semantics ---------------------------------------------------------------------------------

def test_confirming_a_default_is_metadata_not_behaviour(tmp_path):
    v1 = Mold.model_validate(mold_dict())
    rule = next(r for r in v1.rules if r.id == "ROUNDING_NOTE")
    confirmed_rule = rule.model_copy(update={"default": False, "default_reason": None, "source_qids": ["q-9"]})
    confirmed_round = v1.rounding.model_copy(update={"default": False, "default_reason": None,
                                                     "source_qids": ["q-9"]})
    svc = v1.services[0].model_copy(update={"source_qids": ["q-9"], "reason": "confirmed again"})
    dl = v1.deliveries[0].model_copy(update={"reason": "reworded"})
    v2 = v1.model_copy(update={"version": 2, "parent_sha256": mold_sha256(v1), "services": [svc],
                               "deliveries": [dl], "rounding": confirmed_round,
                               "rules": [r if r.id != "ROUNDING_NOTE" else confirmed_rule for r in v1.rules]})
    d = diff_molds(v1, v2)
    assert d.empty and d.metadata_only and d.touched_rules == []
    assert set(d.provenance_changed) == {"rules.ROUNDING_NOTE", "rounding", "services.records_update",
                                         "deliveries.example.created"}
    # and MOLD-3 does not demand effective_from for a pure confirmation
    write_conv(tmp_path)
    write_conv(tmp_path, "conversations/example/order-2.jsonl", qids=("q-9",))
    v2 = v2.model_copy(update={"conversation_files": [CONV, "conversations/example/order-2.jsonl"]})
    assert validate(v2, base_dir=tmp_path, previous=v1).ok


def test_changed_default_value_is_still_behaviour():
    v1 = Mold.model_validate(mold_dict())
    rounding = v1.rounding.model_copy(update={"places": 0, "default": False, "default_reason": None,
                                              "source_qids": ["q-9"]})
    d = diff_molds(v1, v1.model_copy(update={"version": 2, "rounding": rounding}))
    assert d.rounding_changed and not d.empty and "rounding" in d.provenance_changed


def test_success_and_open_question_changes_are_reported():
    base = Mold.model_validate(mold_dict(success=[{"metric": "approval_rate", "target": "0.95",
                                                    "source_qids": ["q-1"], "reason": "ops"}]))
    tgt = base.success[0].model_copy(update={"target": "0.99"})
    v2 = base.model_copy(update={"version": 2, "success": [tgt], "open_questions": ["who signs refunds?"]})
    d = diff_molds(base, v2)
    assert d.success_changed == ["approval_rate"] and not d.empty
    assert d.open_questions_added == ["who signs refunds?"]
    only_q = diff_molds(base, base.model_copy(update={"version": 2, "open_questions": ["x?"]}))
    assert only_q.empty and only_q.metadata_only
    gone = diff_molds(base, base.model_copy(update={"version": 2, "success": []}))
    assert gone.success_removed == ["approval_rate"] and "success_removed" in gone.as_dict()
