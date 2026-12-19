"""Regression (Runs 4 and 5, 16 Dec): mark_build_complete's control envelope was read as a failure."""

from vdh.world.client import CallResult, Outcome, classify_envelope, EnvelopeKind, factory_accepted

# verbatim from var/harness.db orders.note, run 01a28025 (Run 5)
RUN5 = ('{"ok": true, "data": {"order_id": "halden-order-1", "product_id": "halden-trail-9590e7db", "version": "1", '
        '"seq": 101, "repeat": false}, "error": null, "grade": null}')


def res(text, outcome=Outcome.TOOL_ERROR):
    return CallResult("mark_build_complete", outcome, None, text, 1)


def test_recorded_run5_acceptance_is_accepted():
    assert factory_accepted(res(RUN5))


def test_refusals_stay_refusals():
    assert not factory_accepted(res(RUN5.replace('"error": null', '"error": "bad release"')))
    assert not factory_accepted(res(RUN5.replace('"ok": true', '"ok": false')))
    assert not factory_accepted(res("not json"))


def test_money_path_classifier_unchanged():
    import json
    assert classify_envelope(json.loads(RUN5)).kind is EnvelopeKind.MALFORMED  # still fail-closed for writes
