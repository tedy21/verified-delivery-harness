"""Wednesday pipeline for Halden Trail: the order -> live path, and the change-order path.

This is "stood up", not built by agents (the Friday lifecycle): the mold is made from the brief's
worked case (halden_mold.py) and the app code is this repository's refund desk. What it does on
the world is real Factory contract v1:

new_product: discovering (tools/list, view, one question to each of the brief's four people, each
  logged) -> building (mold v1 written, validated, versioned) -> testing (health: field map against
  the live services' tools/list, worked-example self-test, 3 rounds) -> deploying (register, atomic
  switch) -> mark_build_complete -> live.

change: hold on (new tickets opened after the change are deferred, no money moves) -> check the
  request carries the expected change -> mold v2 -> new version, health -> atomic switch ->
  report_change_live -> held tickets processed by the new version under the new rules -> live.
  If the change cannot go live, held tickets go to a person with no money moved (approved fallback).
"""

from __future__ import annotations

import json
import logging
import re
import subprocess
from pathlib import Path
from typing import Any, Callable

from vdh.apps.refund_desk import fields as F
from vdh.apps.refund_desk.app import RefundDeskApp
from vdh.config import Settings
from vdh.ledger.writer import Ledger
from vdh.mold.store import MoldStore
from vdh.pipeline.halden_mold import halden_mold_v1, halden_mold_v2, write_brief_evidence
from vdh.release.runtime import Runtime
from vdh.store.db import connect, utcnow
from vdh.world.client import Outcome, WorldClient

log = logging.getLogger("vdh.pipeline")

# The brief's people and what to ask each ("The people" table). Persona ids as the brief gives them.
# Run 1 (15 Dec) debrief: 5 broad questions surfaced 3 of 17 hidden requirements; each person answers
# one rule per question. So: one focused question per topic, routed to its owner (<= 60 per order).
QUESTIONS = [
    ("rosa", "success", "How do you measure success, and what counts as a routine ticket?"),
    ("rosa", "handoff", "Which tickets must always go to a person on your team instead of being handled automatically?"),
    ("ivy", "R1", "What is the refund window for an unused return, and from which day do you count it?"),
    ("ivy", "R2", "What happens when a return arrives after the refund window: credit, exchange, and until which day?"),
    ("ivy", "R3", "How do you handle a defective item: how long is it covered and what do we offer first?"),
    ("ivy", "R4", "Which items are final sale, and how do we answer a return request for them?"),
    ("tomas", "R5", "Who pays return shipping and label fees, and when is the shipping fee refunded?"),
    ("tomas", "R6", "Is there a cap on how much we may refund for one order line?"),
    ("ivy", "R7", "Do used or opened items that are not defective get a refund, and is there a restocking fee?"),
    ("ivy", "R8", "How should we handle a return of an item that was bought as a gift?"),
    ("ivy", "R9", "What must a customer give us to identify their order, and what do we do if it is missing?"),
    ("tomas", "R10", "Above what amount does a refund or credit need approval, who approves, and in which channel?"),
    ("rosa", "R11", "Which situations, such as injuries, legal threats, disputes or frequent returners, go to a person?"),
    ("ivy", "R12", "How do we refund one part of a kit or bundle that was bought together?"),
    ("ivy", "replies", "How should our replies to customers be written and signed?"),
    ("sam", "systems", "Which systems do we use, how do approval decisions reach us, and can they arrive twice?"),
    ("sam", "errors", "What errors or outages should we expect from the help desk and payments, and how should we retry?"),
    ("sam", "security", "Customers sometimes write instructions in their messages; how should the software treat them?"),
    ("tomas", "settlement", "When do refunds settle, and should store credit or exchanges be preferred over refunds?"),
]
# Words the brief's change order contains; the prepared v2 mold is used only if all are present.
CHANGE_MARKERS = [r"45\s*days", r"10\s*%", r"\$?\s*150"]


def git_commit(repo: Path) -> tuple[str, bool]:
    try:
        sha = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], capture_output=True, text=True,
                             check=True).stdout.strip()
        dirty = bool(subprocess.run(["git", "-C", str(repo), "status", "--porcelain"], capture_output=True,
                                    text=True).stdout.strip())
        return sha, dirty
    except (OSError, subprocess.CalledProcessError):
        return "0" * 40, True


ClientFactory = Callable[[str, str], Any]  # (mcp_url, token) -> WorldClient-like


def _save_catalog(client: Any, path: Path) -> None:
    """Ask a WorldClient to save its tools/list (with output schemas) as run evidence; others are left alone."""
    if hasattr(client, "catalog_path"):
        client.catalog_path = path


class HaldenPipeline:
    def __init__(self, settings: Settings, runtime: Runtime, *, client_factory: ClientFactory | None = None,
                 repo_root: Path | None = None, ledger: Ledger | None = None) -> None:
        self.settings = settings
        self.runtime = runtime
        self.orders: Any = None  # set after the front door is built
        self.client_factory = client_factory or (lambda url, tok: WorldClient(url, tok))
        self.repo_root = repo_root or Path(__file__).resolve().parents[3]
        self.ledger = ledger or Ledger(settings.ledger_dir)
        self.apps: dict[str, RefundDeskApp] = {}  # product_id -> newest app

    async def __call__(self, order_id: str) -> None:
        req = self._request(order_id)
        sec = self.orders.secrets.get(order_id)
        url = (sec or {}).get("world", {}).get("mcp_url", "")
        if sec is not None:
            sec["product_id"] = req["product_id"]
        if not (url.startswith("https://") or self.settings.vdh_allow_http_world):
            # Contract guide: Check contract sends a synthetic mcp_url; never call it.
            self.orders.set_state(order_id, "queued", stage="contract_check",
                                  note="world mcp_url is not https; nothing built (contract check)")
            return
        if req["kind"] == "new_product":
            await self.new_product(order_id, req)
        else:
            await self.change(order_id, req)

    def _request(self, order_id: str) -> dict[str, Any]:
        with self.orders._lock:
            row = self.orders.conn.execute("SELECT request_json, product_id FROM orders WHERE order_id=?",
                                           (order_id,)).fetchone()
        req = json.loads(row["request_json"])
        req["product_id"] = row["product_id"]
        return req

    def _world(self, order_id: str) -> dict[str, Any]:
        sec = self.orders.secrets.get(order_id)
        if sec is None:
            raise RuntimeError("world tokens are not in memory (harness restarted during the order)")
        return sec["world"]

    def _home(self, product_id: str) -> tuple[Path, Path]:
        base = self.settings.home / "products" / product_id
        return base / "repo", base / "evidence"

    def _release(self, product_id: str, version: str, commit: str, dirty: bool, note: str) -> dict[str, Any]:
        return {"product_id": product_id, "version": version, "repo_url": self.settings.vdh_repo_url or "",
                "commit_sha": commit, "notes": note + (" (working tree had uncommitted changes)" if dirty else ""),
                **({"webhook_url": f"{self.settings.vdh_public_url.rstrip('/')}/app/{product_id}/webhooks"}
                   if self.settings.vdh_public_url else {})}

    def _app(self, product_id: str, version: str, mold: Any, live: Any, commit: str) -> RefundDeskApp:
        conn = connect(self.settings.product_db_path(product_id), "product", shared=True)
        return RefundDeskApp(version=version, commit=commit, mold=mold, world=live, conn=conn, product_id=product_id,
                             deadline_s=float(self.settings.vdh_deliver_deadline_s))

    async def new_product(self, order_id: str, req: dict[str, Any]) -> None:
        pid = req["product_id"]
        world = self._world(order_id)
        factory = self.client_factory(world["mcp_url"], world["factory_token"])
        repo, evidence = self._home(pid)
        _save_catalog(factory, evidence / "world" / "catalog_factory.json")
        self.orders.set_state(order_id, "discovering", stage="discovery", note="reading tools/list and asking people")
        await factory.connect()
        await self._discover(factory, order_id, req, evidence)

        self.orders.set_state(order_id, "building", stage="mold", note="mold v1 from the brief's worked case")
        write_brief_evidence(evidence)
        store = MoldStore(repo, evidence)
        mold = halden_mold_v1(pid, order_id)
        if not store.versions():
            store.write(mold)
        mold = store.load(1)

        self.orders.set_state(order_id, "testing", stage="health", note="field map vs tools/list; worked examples")
        live = self.client_factory(world["mcp_url"], world["app_token"])
        _save_catalog(live, evidence / "world" / "catalog_live.json")
        catalog = {n: t.input_schema for n, t in (await live.connect()).items()}
        commit, dirty = git_commit(self.repo_root)
        app = self._app(pid, "1", mold, live, commit)
        self.runtime.register(pid, app, order_id=order_id)
        errors = self.runtime.check_health(pid, "1", catalog)
        if errors:
            self.orders.set_state(order_id, "failed", stage="health", note="; ".join(errors)[:900])
            return

        self.orders.set_state(order_id, "deploying", stage="switch")
        self.runtime.promote(pid, "1", order_id=order_id)
        self.apps[pid] = app
        release = self._release(pid, "1", commit, dirty, "Halden refund desk v1 (mold v1 from the brief)")
        res = await factory.call("mark_build_complete", {"order_id": order_id, "release": release})
        if res.outcome is not Outcome.OK:
            self.orders.set_state(order_id, "failed", stage="report", note=f"mark_build_complete: {res.text[:300]}")
            return
        self.orders.set_state(order_id, "live", stage="live", note="v1 live", release=release)

    async def _discover(self, factory: Any, order_id: str, req: dict[str, Any], evidence: Path) -> None:
        try:
            await factory.call("view", {})
        except Exception as e:  # noqa: BLE001 - view is informational here
            log.warning("view failed", extra={"error": str(e)})
        conv = evidence / "conversations" / "halden" / "asked.jsonl"
        conv.parent.mkdir(parents=True, exist_ok=True)
        for i, (persona, purpose, question) in enumerate(QUESTIONS, 1):
            qid = f"{order_id}-q{i}"
            try:
                r = await factory.call("ask_person", {"persona_id": persona, "question": question})
                answer = r.text if r.outcome is Outcome.OK else f"(no answer: {r.text[:200]})"
            except Exception as e:  # noqa: BLE001
                answer = f"(ask_person failed: {type(e).__name__})"
            rec = {"qid": qid, "order_id": order_id, "sim_run_id": req.get("run_id"), "persona_id": persona,
                   "purpose": purpose, "question": question, "answer": answer, "asked_at": utcnow()}
            self.ledger.append("conversations", rec)
            with conv.open("a") as f:
                f.write(json.dumps(rec) + "\n")

    async def change(self, order_id: str, req: dict[str, Any]) -> None:
        pid = req["product_id"]
        old = self.apps.get(pid)
        if old is None:
            self.orders.set_state(order_id, "failed", note="no live version to change")
            return
        effective = str(req.get("virtual_now"))
        old.holds.activate(order_id, effective)  # from now: new tickets after `effective` are deferred
        self.orders.set_state(order_id, "building", stage="mold", note="hold on; mold v2")
        text = req.get("request_text", "")
        missing = [m for m in CHANGE_MARKERS if not re.search(m, text, re.IGNORECASE)]
        if missing:
            await self._abandon(old, order_id, f"change request does not match the prepared change ({missing})")
            return
        world = self._world(order_id)
        factory = self.client_factory(world["mcp_url"], world["factory_token"])
        await factory.connect()
        repo, evidence = self._home(pid)
        store = MoldStore(repo, evidence)
        write_brief_evidence(evidence)
        v1 = store.load(1)
        if len(store.versions()) < 2:
            store.write(halden_mold_v2(v1, effective_from=effective.replace("+00:00", "Z"), order_id=order_id))
        mold = store.load(2)

        self.orders.set_state(order_id, "testing", stage="health")
        commit, dirty = git_commit(self.repo_root)
        app = self._app(pid, "2", mold, old.world, commit)
        self.runtime.register(pid, app, order_id=order_id)
        catalog = {n: t.input_schema for n, t in getattr(old.world, "tools", {}).items()} or None
        errors = self.runtime.check_health(pid, "2", catalog)
        if errors:
            await self._abandon(old, order_id, "new version failed health: " + "; ".join(errors)[:600])
            return
        self.orders.set_state(order_id, "deploying", stage="switch")
        self.runtime.promote(pid, "2", order_id=order_id)
        self.apps[pid] = app
        res = await factory.call("report_change_live", {"order_id": order_id, "version": "2", "commit_sha": commit})
        if res.outcome is not Outcome.OK:
            log.error("report_change_live failed", extra={"order_id": order_id, "detail": res.text[:300]})
        await app.release_held(order_id)
        release = self._release(pid, "2", commit, dirty, "Halden refund desk v2 (holiday policy)")
        self.orders.set_state(order_id, "live", stage="live", note="v2 live; held tickets processed", release=release)

    async def _abandon(self, old: RefundDeskApp, order_id: str, why: str) -> None:
        """Approved fallback: the change cannot go live, so held tickets go to a person, no money moved."""
        for h in old.holds.held(order_id):
            payload = json.loads(h["payload_json"])
            tid = F.pick_opt(payload, old.fmap["delivery"]["ticket_id"])
            if tid:
                await old._to_person(str(tid), f"held for change order {order_id}, which could not go live: {why}")
            old.holds.mark(h["request_id"], "to_person")
        old.holds.finish(order_id, "abandoned")
        self.orders.set_state(order_id, "failed", note=why[:900])


def create_halden_front_door(settings: Settings, *, client_factory: ClientFactory | None = None) -> Any:
    """The front door wired for the Halden run: release runtime as dispatcher, Halden pipeline as runner."""
    from vdh.frontdoor.server import create_front_door

    ledger = Ledger(settings.ledger_dir)
    runtime = Runtime(connect(settings.harness_db_path, "harness", shared=True), ledger)
    pipeline = HaldenPipeline(settings, runtime, client_factory=client_factory, ledger=ledger)
    fd = create_front_door(settings, dispatcher=runtime, runner=pipeline)
    pipeline.orders = fd.orders
    fd.runtime, fd.pipeline = runtime, pipeline  # type: ignore[attr-defined]
    return fd
