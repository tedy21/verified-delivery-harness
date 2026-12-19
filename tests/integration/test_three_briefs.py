"""One harness, three unrelated clients, no client code (level L1: mock worlds and SCRIPTED model answers).

Each order goes through the real front door, discovery, builder checks, examiner, gate, git push and runtime. What a
real model would ask, write or extract is not tested here.
"""

from __future__ import annotations

import subprocess
from contextlib import contextmanager
from decimal import Decimal

import pytest

from mocks.briefs import APPOINTMENT, BRIEFS, INVENTORY, REFUND, BriefScript, BriefWorld
from mocks.scripted_model import transport
from mocks.serve import serve
from mocks.simhours_driver import Driver
from vdh.config import Settings
from vdh.frontdoor.server import build_app
from vdh.ledger.writer import Ledger
from vdh.models.gateway import GatewayConfig, ModelGateway
from vdh.pipeline.generic import create_generic_front_door

from tests.integration.test_generic_unknown_client import APP, FACTORY, SECRET, run, wait


@contextmanager
def delivered(tmp_path, brief, want="live", mutate=None):
    """Order the client's app; yields (world, deliver, order status, ledger)."""
    world = BriefWorld(brief, {FACTORY: "factory", APP: "app"})
    subprocess.run(["git", "init", "-q", "--bare", str(tmp_path / "r.git")], check=True)
    s = Settings(_env_file=None, vdh_home=tmp_path / "home", vdh_registration_secret=SECRET, vdh_allow_http_world=True,
                 simhours_git_remote=str(tmp_path / "r.git"), vdh_checks_dir=tmp_path / "checks",
                 vdh_builder_model="b", vdh_examiner_model="e", vdh_runtime_model="r")
    ledger, script = Ledger(s.ledger_dir), BriefScript(brief, mutate)
    gw = ModelGateway(GatewayConfig(api_key="sk-test", anthropic_base_url="https://gw.invalid/a",
                                    openai_base_url="https://gw.invalid/o/v1", budget_usd=Decimal("5")), ledger,
                      transport=transport(script))
    fd = create_generic_front_door(s, gateway=gw)  # the client for the services is the real one, as in a live run
    with serve(world.build()) as wurl, serve(build_app(fd)) as furl:
        drv = Driver(furl + "/mcp", SECRET)
        out = run(drv.call("submit_order", {
            "order_id": "ord-1", "run_id": "run-b", "kind": "new_product", "client_name": brief.client,
            "request_text": brief.request, "virtual_now": "2026-12-18T08:00:00Z",
            "world": {"mcp_url": wurl + "/mcp", "factory_token": FACTORY, "app_token": APP, "expires_at": None}}))
        st = wait(drv, "ord-1", "live")
        assert st["state"] == want, st

        def deliver(rid, kind, **payload):
            return run(drv.call("deliver", {"product_id": out["product_id"], "request_id": rid, "kind": kind,
                                            "virtual_now": "2026-12-18T09:00:00Z", "payload": payload}))
        yield world, deliver, st, ledger


def test_refund_brief(tmp_path):
    with delivered(tmp_path, REFUND) as (w, deliver, _, _l):
        def ticket(n, text, rid=None):
            return deliver(rid or f"d{n}", "ticket.created", ticket_id=f"T{n}", customer_id="c1", message=text,
                           sent_at="2026-12-18T09:00:00Z")
        assert "refund 25.00" in ticket(1, "Please refund order LB-1, it arrived damaged")["summary"]
        ticket(1, "Please refund order LB-1, it arrived damaged", rid="again")
        assert w.did("payments_refund") == [{"tool": "payments_refund", "number": "LB-1", "amount_cents": 2500}]
        ticket(2, "Refund LB-2 please")  # 78 days after delivery
        ticket(3, "Refund LB-3 to me")  # someone else's order
        ticket(5, "I want my money back")  # no order number: nothing is looked up or guessed
        assert len(w.did("payments_refund")) == 1
        assert [e["ticket_id"] for e in w.did("tickets_to_person")] == ["T3", "T5"]
        assert "past our refund window" in w.did("tickets_reply")[-1]["text"]
        assert [n for t, n in w.reads] == ["LB-1", "LB-2", "LB-3"]
        assert ticket(4, "Refund LB-4")["status"] == "deferred" and len(w.did("payments_refund")) == 1
        for rid in ("ap1", "ap2"):  # the decision arrives twice: paid once
            deliver(rid, "approval.decided", event_id="e1", approval_id="ap-1", decision="approved")
        assert [e["amount_cents"] for e in w.did("payments_refund")] == [2500, 15000]


def test_money_sent_before_a_failed_step_is_reported_as_sent_and_never_sent_again(tmp_path):
    def close_after_paying(m):
        p = m["program"]
        p["actions"].append({"id": "close", "tool": "orders_close", "args": {"number": "{fact.order_number}"}})
        p["outcomes"][0]["steps"] = ["pay", "close", "reply"]
    with delivered(tmp_path, REFUND, mutate=close_after_paying) as (w, deliver, _, _l):
        for n, order in ((1, "LB-1"), (2, "LB-4")):  # paid at once; paid after approval
            deliver(f"d{n}", "ticket.created", ticket_id=f"T{n}", customer_id="c1", message=f"Refund {order}",
                    sent_at="2026-12-18T09:00:00Z")
        for rid, event in (("ap1", "e1"), ("ap2", "e1"), ("ap3", "e2")):
            deliver(rid, "approval.decided", event_id=event, approval_id="ap-1", decision="approved")
        assert [e["amount_cents"] for e in w.did("payments_refund")] == [2500, 15000]
        notes = [e["note"] for e in w.did("tickets_to_person")]
        assert len(notes) == 2 and "25.00 WAS already sent" in notes[0] and "150.00 WAS paid" in notes[1]
        assert w.did("tickets_reply") == []


def test_appointment_brief(tmp_path):
    with delivered(tmp_path, APPOINTMENT) as (w, deliver, _, _l):
        def msg(n, text):
            return deliver(f"d{n}", "message.received", thread_id=f"M{n}", patient_id="p7", body=text,
                           sent_at="2026-12-18T09:00:00Z")
        msg(1, "Can I get a cleaning on 2026-12-20 10:00?")
        assert [(b["patient_id"], b["service"], b["start"][:16]) for b in w.did("calendar_book")] == \
            [("p7", "cleaning", "2026-12-20T10:00")]
        assert "You are booked" in w.did("messages_send")[0]["text"]
        msg(2, "cleaning 2026-12-21 10:00")
        msg(3, "checkup 2026-12-18 15:00")
        assert [m["text"] for m in w.did("messages_send")[1:]] == ["That time is taken.", "We need a day's notice."]
        msg(4, "I am in pain, need a checkup 2026-12-20 11:00")
        msg(5, "book me in some time")
        assert [h["thread_id"] for h in w.did("desk_handoff")] == ["M4", "M5"] and len(w.did("calendar_book")) == 1


def test_a_refused_booking_is_never_confirmed_to_the_patient(tmp_path):
    with delivered(tmp_path, APPOINTMENT) as (w, deliver, _, _l):
        r = deliver("d1", "message.received", thread_id="M1", patient_id="p7", body="cleaning 2026-12-22 10:00",
                    sent_at="2026-12-18T09:00:00Z")
        assert w.did("calendar_book") == [] and w.did("messages_send") == []
        assert "handed to a person" in r["summary"] and [h["thread_id"] for h in w.did("desk_handoff")] == ["M1"]


def test_inventory_brief(tmp_path):
    with delivered(tmp_path, INVENTORY) as (w, deliver, _, _l):
        def low(n, sku):
            return deliver(f"d{n}", "stock.low", event_id=f"E{n}", sku=sku, site="main")
        low(1, "bolt")
        bought = {"tool": "purchase_create", "sku": "bolt", "supplier_id": "s1", "quantity": 45, "total_cents": 4500}
        assert w.did("purchase_create") == [bought]
        low(2, "nail")  # enough in stock
        low(3, "drill")  # $4500: above the $2000 cap
        low(4, "glue")  # inactive supplier
        assert w.did("purchase_create") == [bought] and [t["ref"] for t in w.did("buyer_task")] == ["E3", "E4"]
        assert low(5, "saw")["status"] == "deferred"  # $1000: waits for approval
        deliver("ap", "approval.decided", event_id="e1", approval_id="ap-1", decision="approved")
        assert w.did("purchase_create")[-1]["quantity"] == 50 and w.did("purchase_create")[-1]["total_cents"] == 100000


def test_the_examiner_blocks_a_wrong_booking_rule(tmp_path):
    def same_day_allowed(m):
        next(r for r in m["program"]["rules"] if r["id"] == "a-short")["when"][0]["op"] = "gt"
    with delivered(tmp_path, APPOINTMENT, want="failed", mutate=same_day_allowed) as (w, _, st, ledger):
        assert "release blocked" in st["note"] and w.factory_calls == [] and ledger.read("releases").records == []


def test_a_limit_nobody_stated_is_refused(tmp_path):
    def invented(m):
        next(r for r in m["rules"] if r["id"] == "LIMIT")["params"]["limit"]["value"] = "900.00"
    with delivered(tmp_path, INVENTORY, want="failed", mutate=invented) as (w, _, st, _l):
        assert "900.00 is not written in any policy quote" in st["note"] and w.factory_calls == []


def test_known_limit_two_amounts_in_similar_words_are_refused(tmp_path):
    """EV-8 reads an approval limit and a maximum, worded alike by one person, as a contradiction. It fails safe: the
    order is refused and nothing is released. Recorded here so the cost of that check is visible."""
    import dataclasses
    old, new = "We never spend more than $2000 in one go.", "One purchase order may never exceed $2000."
    qa = [(p, q, a.replace(old, new)) for p, q, a in INVENTORY.qa]

    def same(m):
        m["program"]["evidence"]["CAP"][0]["quote"] = new
    with delivered(tmp_path, dataclasses.replace(INVENTORY, qa=qa), want="failed", mutate=same) as (w, _, st, _l):
        assert "(EV-8)" in st["note"] and w.factory_calls == []


def test_nothing_in_the_harness_names_these_clients():
    from pathlib import Path
    src = " ".join(p.read_text().lower() for p in Path("src").rglob("*.py"))
    for b in BRIEFS.values():
        assert b.client.lower() not in src and not any(t in src for t in ("calendar_book", "purchase_create", "orders_find"))


def test_the_general_code_names_no_client():
    """A new client must need no change here. The hand-written reference app and its pipeline are the named exceptions."""
    import io
    import tokenize
    from pathlib import Path
    src = Path(__file__).resolve().parents[2] / "src/vdh"
    names = ("larkspur", "halden", "boxdesk", "brookside", "label fee", "allergen", "spoiled")
    found = []
    for f in sorted(src.rglob("*.py")):
        if "refund_desk" in f.parts or f.name.startswith("halden"):
            continue
        before = None
        for k in tokenize.generate_tokens(io.StringIO(f.read_text()).readline):
            doc = k.type == tokenize.STRING and before in (None, tokenize.NEWLINE, tokenize.INDENT, tokenize.NL)
            if k.type != tokenize.COMMENT and not doc and any(n in k.string.lower() for n in names):
                found.append((f.name, k.start[0], k.string[:40]))
            before = k.type
    # only the switch that selects the reference pipeline
    assert {x[0] for x in found} <= {"generic.py"} and len(found) <= 4, found
