"""Pipeline for an order whose app is written by an operator (a person with a coding assistant) instead of the model builder.

Used when an order brings no model access. The harness still owns the release: the app is loaded from a commit of its own
product repository into an immutable folder, the separate acceptance checks must pass on exactly that folder, the gate
decision is recorded, and only then is it switched live and reported. Nothing here knows any client.

The operator hands over a version by writing <home>/products/<product>/handover/<order>.json: {"version": 1, "commit": sha}.
While a change order waits for its version, new cases are held by the app (Holds), as in the other pipelines."""

from __future__ import annotations

import asyncio
import dataclasses
import importlib
import importlib.util
import json
import logging
import os
import re
import subprocess
import sys
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

from vdh.config import Settings
from vdh.ledger.writer import Ledger
from vdh.pipeline.common import _save_catalog, app_class
from vdh.release.barrier import copies, session_of
from vdh.release.gate import CheckResult, Gate
from vdh.release.product_repo import AUTHOR
from vdh.release.runtime import Runtime
from vdh.store.db import connect, utcnow
from vdh.world.client import factory_accepted
from vdh.world.pool import PooledWorldClient

log = logging.getLogger("vdh.pipeline.operator")
CHANGE_WAIT_S = 1500.0


class OperatorPipeline:
    def __init__(self, settings: Settings, runtime: Runtime, ledger: Ledger, *, client_factory: Any = None) -> None:
        self.settings, self.runtime, self.ledger = settings, runtime, ledger
        self.orders: Any = None
        self.client_factory = client_factory or (lambda u, t: PooledWorldClient(u, t, timeout_s=30.0, backoff_s=(2.0, 8.0), world_idempotency_verified=True))
        # The factory door: 30 s for a call, then growing waits (Sim Hours' advice after the outage of 18 Dec). Four quick tries in
        # two seconds ended an interview that day. The app's client waits 30 s too: with 6 s no call of the 19 Dec shift got through for 35 minutes.
        # Its answers are still in time, because the delivery service answers `deferred` by itself and lets the app finish.
        self.factory_client = client_factory or (lambda u, t: PooledWorldClient(u, t, timeout_s=30.0, max_attempts=8, backoff_s=(1.0, 20.0),
                                                                                       world_idempotency_verified=True))
        self.gate = Gate(ledger)
        self._since: dict[str, str] = {}  # order -> when its present wait for an app began
        self.apps: dict[str, Any] = {}
        self.lives: dict[str, Any] = {}
        self.poll_s = 2.0
        self.interviews: dict[str, asyncio.Task[None]] = {}
        self._interview_gw: Any = None

    def _row(self, order_id: str) -> dict[str, Any]:
        with self.orders._lock:
            return dict(self.orders.conn.execute("SELECT * FROM orders WHERE order_id=?", (order_id,)).fetchone())

    async def __call__(self, order_id: str) -> None:
        row, sec = self._row(order_id), self.orders.secrets.get(order_id)
        sec["product_id"] = row["product_id"]
        world = sec["world"]
        if not (world["mcp_url"].startswith("https://") or self.settings.vdh_allow_http_world):
            self.orders.set_state(order_id, "queued", stage="contract_check", note="world mcp_url is not https; nothing built")
            return
        pid = row["product_id"]
        old = self.apps.get(pid)
        change = row["kind"] == "change"
        if change:
            if old is None:
                self.orders.set_state(order_id, "failed", note="no live version to change")
                return
            old.holds.activate(order_id, str(json.loads(row["virtual_now"])))
        self.orders.set_state(order_id, "building", stage="operator", note="waiting for the operator's version")
        log.warning("OPERATOR: version needed", extra={"order_id": order_id, "product_id": pid, "kind": row["kind"],
                                                       "request_text": json.loads(row["request_json"])["request_text"]})
        self._start_prepared(order_id, row, world)
        self._start_interview(order_id, row, world)
        end = time.monotonic() + CHANGE_WAIT_S if change else None
        self._since[order_id] = utcnow()
        while True:
            try:
                app, ho = await self._candidate(order_id, pid, world, change, end)
                break
            except TimeoutError:
                await self._abandon(order_id, old)
                return
            except Exception as e:  # a refused candidate changes nothing: say why and wait for the next one
                log.exception("candidate refused", extra={"order_id": order_id})
                self.orders.set_state(order_id, "building", stage="operator", note=f"candidate refused: {e}"[:900])
        self.orders.set_state(order_id, "deploying", stage="switch")
        switching = utcnow()
        self.runtime.promote(pid, app.version, order_id=order_id)
        self.apps[pid] = app
        factory = self.factory_client(world["mcp_url"], world["factory_token"])
        await factory.connect()
        release = {"product_id": pid, "version": app.version, "commit_sha": app.commit,
                   "notes": "acceptance checks passed; the commit is in the product's own repository, not pushed to a remote yet"}
        if change:
            res = await factory.call("report_change_live", {"order_id": order_id, "version": app.version, "commit_sha": app.commit})
        else:
            res = await factory.call("mark_build_complete", {"order_id": order_id, "release": release})
        ok = factory_accepted(res)
        self._stage(row, pid, "switch and report", switching, "ok" if ok else "fail", app.commit)
        self.ledger.append("releases", {"product_id": pid, "version": app.version, "commit": app.commit, "order_id": order_id,
                                        "kind": "change" if change else "new", "sim_run_id": row["run_id"], "gate_id": ho["gate_id"],
                                        "pushed_remote": "", "pushed_verified": False, "time": utcnow(),
                                        "reported": "report_change_live" if change else "mark_build_complete", "reported_at": utcnow(),
                                        "commit_author": f"{AUTHOR[0]} <{AUTHOR[1]}>"})
        log.info("release reported", extra={"order_id": order_id, "version": app.version, "accepted": ok, "answer": res.text[:300]})
        if change:
            log.info("held cases released", extra={"count": await app.release_held(order_id)})
        self.orders.set_state(order_id, "live" if ok else "failed", stage="live", release=release,
                              note=f"v{app.version} live" if ok else f"not accepted: {res.text[:300]}")

    def _start_prepared(self, order_id: str, row: dict[str, Any], world: dict[str, Any]) -> None:
        """The prepared questions, beside a new order. Their result is for the operator; it releases and blocks nothing."""
        path = self.settings.vdh_prepared_questions
        out = self.settings.home / "products" / row["product_id"] / "evidence" / "findings" / f"{order_id}-prepared.json"
        conv = out.parent.parent / "conversations" / f"{order_id}-prepared.jsonl"
        if path is None or row["kind"] == "change" or out.exists() or conv.exists():  # after a restart nobody is asked all over again
            return

        async def go() -> None:
            from vdh.pipeline.prepared import ask

            out.parent.mkdir(parents=True, exist_ok=True)
            try:
                factory = self.factory_client(world["mcp_url"], world["factory_token"])
                await factory.connect()
                res = await ask(factory, json.loads(path.read_text()), order_id=order_id, conv_path=conv, ledger=self.ledger,
                                sim_run_id=row["run_id"], virtual_now=str(json.loads(row["virtual_now"])))
            except Exception as e:  # noqa: BLE001 - recorded; every topic then counts as not asked
                log.exception("prepared interview failed", extra={"order_id": order_id})
                res = {"order_id": order_id, "error": f"{type(e).__name__}: {e}"[:300]}
            out.write_text(json.dumps(res, indent=1, ensure_ascii=False))
            log.warning("OPERATOR: prepared questions asked", extra={"order_id": order_id, "count": res.get("count"), "error": res.get("error"),
                                                                     "escalate": [f"{e['topic']} -> {e['to']}" for e in res.get("escalate", [])]})
        self.interviews[f"{order_id}-prepared"] = asyncio.create_task(go())

    def _start_interview(self, order_id: str, row: dict[str, Any], world: dict[str, Any]) -> None:
        """Beside the order, never in its way: the operator's version is released whether or not this succeeds."""
        out = self.settings.home / "products" / row["product_id"] / "evidence" / "findings" / f"{order_id}.json"
        if not self.settings.vdh_model_interview or out.exists():
            return

        async def go() -> None:
            from vdh.models.gateway import config_from_env, gateway_from_settings
            from vdh.pipeline.interview import interview

            out.parent.mkdir(parents=True, exist_ok=True)
            try:
                s = self.settings
                if self._interview_gw is None:
                    cfg = config_from_env(s)
                    cfg = cfg and dataclasses.replace(cfg, budget_usd=s.vdh_interview_budget_usd)
                    self._interview_gw = gateway_from_settings(s, self.ledger, cfg, reserve_usd=Decimal("0"), stop_fraction=Decimal("1"))
                if not self._interview_gw.available or not s.vdh_builder_model:
                    raise RuntimeError("no model configured")
                factory = self.factory_client(world["mcp_url"], world["factory_token"])
                await factory.connect()
                change = row["kind"] == "change"
                res = await interview(self._interview_gw, self.ledger, factory, provider=s.vdh_builder_provider, model=s.vdh_builder_model,
                                      order_id=order_id, sim_run_id=row["run_id"], request_text=json.loads(row["request_json"])["request_text"],
                                      conv_path=out.parent.parent / "conversations" / f"{order_id}-model.jsonl",
                                      virtual_now=str(json.loads(row["virtual_now"])), max_questions=12 if change else 45, rounds=2 if change else 4)
            except Exception as e:  # noqa: BLE001 - the interview is advice; its failure is recorded and nothing else changes
                log.exception("model interview failed", extra={"order_id": order_id})
                res = {"order_id": order_id, "error": f"{type(e).__name__}: {e}"[:300]}
            out.write_text(json.dumps(res, indent=1, ensure_ascii=False))
            log.warning("OPERATOR: interview findings", extra={"order_id": order_id, "found": len(res.get("findings", [])), "error": res.get("error")})
        self.interviews[order_id] = asyncio.create_task(go())

    async def _candidate(self, order_id: str, pid: str, world: dict[str, Any], change: bool, end: float | None) -> tuple[Any, dict[str, Any]]:
        f = self.settings.home / "products" / pid / "handover" / f"{order_id}.json"
        while not f.exists():
            if end is not None and time.monotonic() > end:
                raise TimeoutError
            await asyncio.sleep(self.poll_s)
        ho = json.loads(f.read_text())
        f.rename(f.with_suffix(f".v{ho['version']}.taken"))
        self.orders.set_state(order_id, "testing", stage="acceptance", note=f"checking v{ho['version']} {ho['commit'][:12]}")
        version, commit = str(ho["version"]), ho["commit"]
        row = self._row(order_id)
        self._stage(row, pid, "interview and app (operator)", self._since.get(order_id) or utcnow(), "ok", commit)
        began = utcnow()
        try:
            folder = await asyncio.to_thread(self._export, pid, version, commit)
            results, rules = await asyncio.to_thread(self._accept, pid, version, folder)
            problem = None
        except Exception as e:  # the refusal is recorded like a pass
            results, rules, problem = getattr(e, "results", []), getattr(e, "rules", ["acceptance"]), e
        gate = self.gate.decide(product_id=pid, version=version, commit=commit, sim_run_id=row["run_id"], rules=rules, results=results,
                                **({} if problem else await asyncio.to_thread(self._barrier, pid, version, commit, folder)))
        self._stage(row, pid, "acceptance checks", began, "fail" if problem or not gate.passed else "ok", commit)
        self._since[order_id] = utcnow()  # a refused version: the next wait starts here, so that no time is counted twice
        if problem is not None:
            raise problem
        self.gate.require_pass(gate.gate_id, product_id=pid, version=version, commit=commit)
        live = await self._live(pid, world)
        covers = tuple(ho.get("covers", [order_id] if change else []))
        app = self._load(pid, str(ho["version"]), ho["commit"], folder, live, covers)
        self.runtime.register(pid, app, order_id=order_id)
        errors = self.runtime.check_health(pid, app.version, {n: t.input_schema for n, t in live.tools.items()})
        if errors:
            raise RuntimeError("; ".join(errors))
        ho["gate_id"] = gate.gate_id
        return app, ho

    async def _live(self, pid: str, world: dict[str, Any]) -> Any:
        if pid not in self.lives:
            c = self.client_factory(world["mcp_url"], world["app_token"])
            _save_catalog(c, self.settings.home / "products" / pid / "evidence" / "world" / "catalog_live.json")
            await c.connect()
            self.lives[pid] = c
        return self.lives[pid]

    def _export(self, pid: str, version: str, commit: str) -> Path:
        """The app exactly as committed, in a folder of its own."""
        base = self.settings.home / "products" / pid
        out = base / "releases" / f"v{version}-{commit[:12]}"
        if not out.exists():
            tmp = out.with_suffix(".tmp")
            tmp.mkdir(parents=True, exist_ok=True)
            tar = subprocess.run(["git", "-C", str(base / "repo"), "archive", commit, "app"], capture_output=True, check=True).stdout
            subprocess.run(["tar", "-x", "-C", str(tmp)], input=tar, check=True)
            tmp.rename(out)
        return out

    def _stage(self, row: dict[str, Any], pid: str, stage: str, began: str, outcome: str, commit: str | None = None) -> None:
        """One line in the ledger per stage. No model: a person (with a coding assistant) wrote the app, the harness did the rest."""
        ended = utcnow()
        self.ledger.append("stage_runs", {
            "id": f"stage-{uuid.uuid4().hex[:12]}", "product_id": pid, "order_id": row["order_id"], "sim_run_id": row["run_id"],
            "stage": stage, "harness": "vdh-operator", "model": None, "reason": "the order brings no model access; no model is called",
            "started": began, "ended": ended, "outcome": outcome, "commit": commit,
            "duration_ms": int((datetime.fromisoformat(ended) - datetime.fromisoformat(began)).total_seconds() * 1000)})

    def _barrier(self, pid: str, version: str, commit: str, folder: Path) -> dict[str, Any]:
        """Could the builder of this app read its checks? What the gate needs to know (release/barrier.py)."""
        checks = (self.settings.vdh_checks_dir or self.settings.home / "checks") / pid / f"v{version}"
        return {"checks_in_product": copies(self.settings.home / "products" / pid / "repo", commit, checks),
                "builder_session": session_of(self.ledger, pid, folder / "app"),
                "require_session": self.settings.vdh_require_builder_session}

    def _accept(self, pid: str, version: str, folder: Path) -> tuple[list[CheckResult], list[str]]:
        """Run the acceptance checks twice, each time in a process of its own. Gives the results by check, and the rules they must
        cover: those of coverage.json ({"rules": [...], "checks": {check: [rule, ...]}}) beside the checks, when there is one."""
        checks = (self.settings.vdh_checks_dir or self.settings.home / "checks") / pid / f"v{version}"
        cov = json.loads((checks / "coverage.json").read_text()) if (checks / "coverage.json").exists() else None
        rules = list(cov["rules"]) if cov else ["acceptance"]
        runs: dict[str, list[bool]] = {}
        text, error = "", ""

        def once(_: int) -> subprocess.CompletedProcess[str] | None:
            try:
                return subprocess.run([sys.executable, str(checks / "acceptance.py"), str(folder)], capture_output=True, text=True, timeout=120,
                                      env={"PATH": os.environ.get("PATH", ""), "PYTHONPATH": os.pathsep.join(p for p in sys.path if p)})
            except subprocess.TimeoutExpired:
                return None
        with ThreadPoolExecutor(2) as two:  # side by side: customers' tickets are held while a change is checked
            both = list(two.map(once, range(2)))
        for n, r in enumerate(both):
            if r is None:
                error = "acceptance checks did not finish in 120 s"
                break
            text += f"--- run {n + 1}\n" + r.stdout + r.stderr[-4000:]
            passed, failed = ([x.split()[1].rstrip(":") for x in r.stdout.splitlines() if x.startswith(f"{w} ")] for w in ("PASS", "FAIL"))
            for names, ok in ((passed, True), (failed, False)):
                for name in names:
                    runs.setdefault(name, []).append(ok)
            total = re.findall(r"^(\d+) passed, (\d+) failed$", r.stdout, re.M)
            if r.returncode != 0:
                error = "acceptance checks failed: " + " | ".join(x for x in r.stdout.splitlines() if x.startswith("FAIL"))[:600]
            elif len(total) != 1 or int(total[0][0]) == 0 or int(total[0][1]) or (passed and len(passed) != int(total[0][0])):
                # an empty, cut off or silent run says nothing about the app; 0 is not a pass
                error = "acceptance checks incomplete: no believable '<n> passed, 0 failed' line"
            if error:
                break
            if cov and (gone := sorted(set(cov["checks"]) - set(passed))):
                error = f"acceptance checks incomplete: {', '.join(gone)} did not run"
                break
            if not passed:  # checks that only print their total count as one check
                runs.setdefault("acceptance", []).append(True)
        (checks / "result.txt").write_text(text + error)
        results = [CheckResult(name, tuple(cov["checks"].get(name, [])) if cov else ("acceptance",), tuple(ok), money_moving=True)
                   for name, ok in runs.items()]
        if error:
            e = RuntimeError(error)
            e.results, e.rules = results, rules  # type: ignore[attr-defined]
            raise e
        log.info("acceptance checks passed", extra={"product_id": pid, "version": version, "result": total[0]})
        return results, rules

    def _load(self, pid: str, version: str, commit: str, folder: Path, live: Any, covers: tuple[str, ...]) -> Any:
        name = f"product_app_{pid.replace('-', '_')}_v{version}_{commit[:8]}"
        spec = importlib.util.spec_from_file_location(name, folder / "app" / "__init__.py", submodule_search_locations=[str(folder / "app")])
        pkg = importlib.util.module_from_spec(spec)  # type: ignore[arg-type]
        sys.modules[name] = pkg
        spec.loader.exec_module(pkg)  # type: ignore[union-attr]
        desk = importlib.import_module(f"{name}.desk")
        return app_class(desk)(version=version, commit=commit, world=live, product_id=pid, covers_changes=covers,
                            conn=connect(self.settings.product_db_path(pid), "product", shared=True),
                            deadline_s=float(self.settings.vdh_deliver_deadline_s))

    async def _abandon(self, order_id: str, old: Any) -> None:
        """No version came in time: the old rules stay, and the held cases are served under them rather than lost."""
        old.covers_changes.add(order_id)
        await old.release_held(order_id)
        self.orders.set_state(order_id, "failed", note="no accepted version in time; the earlier version keeps serving")

    async def fixes(self) -> None:
        """A repair of a live version between orders: handover/fix.json, same checks and switch. The services have no call to
        report it, so it is recorded here and the next reported release contains it."""
        while True:
            await asyncio.sleep(self.poll_s)
            for pid in list(self.apps):
                await self._fix(pid)

    async def _fix(self, pid: str) -> None:
        old, f = self.apps[pid], self.settings.home / "products" / pid / "handover" / "fix.json"
        if not f.exists():
            return
        with self.orders._lock:
            o = self.orders.conn.execute("SELECT order_id, run_id FROM orders WHERE product_id=? AND kind='new_product'", (pid,)).fetchone()
        sec = self.orders.secrets.get(o["order_id"])
        f = f.rename(f.with_name(f"fix-{time.time_ns()}.taken"))
        try:
            ho = json.loads(f.read_text())
            folder = await asyncio.to_thread(self._export, pid, str(ho["version"]), ho["commit"])
            results, rules = await asyncio.to_thread(self._accept, pid, str(ho["version"]), folder)
            gate = self.gate.decide(product_id=pid, version=str(ho["version"]), commit=ho["commit"], sim_run_id=o["run_id"], rules=rules, results=results,
                                    **await asyncio.to_thread(self._barrier, pid, str(ho["version"]), ho["commit"], folder))
            self.gate.require_pass(gate.gate_id, product_id=pid, version=str(ho["version"]), commit=ho["commit"])
            live = await self._live(pid, sec["world"])
            app = self._load(pid, str(ho["version"]), ho["commit"], folder, live, tuple(old.covers_changes))
            self.runtime.register(pid, app, order_id=o["order_id"])
            errors = self.runtime.check_health(pid, app.version, {n: t.input_schema for n, t in live.tools.items()})
            if errors:
                raise RuntimeError("; ".join(errors))
            self.runtime.promote(pid, app.version, order_id=o["order_id"])
            self.apps[pid] = app
            self.ledger.append("releases", {
                "product_id": pid, "version": app.version, "commit": app.commit, "order_id": o["order_id"], "kind": "new",
                "sim_run_id": o["run_id"], "gate_id": gate.gate_id, "pushed_remote": "",
                "pushed_verified": False, "time": utcnow(), "commit_author": f"{AUTHOR[0]} <{AUTHOR[1]}>"})
            for n, post in enumerate(ho.get("posts", [])):  # what people must know about mistakes of the replaced version
                await app._do(f"fix:{app.version}", {"tool": "teamchat_post", "action": f"post:{n}", "args": post})
            log.warning("fix live", extra={"version": app.version, "commit": app.commit, "reopened": app.reopen() if ho.get("reopen") else 0})
        except Exception:  # the live version keeps serving
            log.exception("fix refused", extra={"product_id": pid})

    async def resume(self) -> None:
        """After a restart: put the live version back, finish its open cases, and take up unfinished orders."""
        with self.orders._lock:
            rows = [dict(r) for r in self.orders.conn.execute(
                "SELECT order_id, product_id, state, kind FROM orders ORDER BY created_at")]
        mine = [r for r in rows if self.orders.secrets.get(r["order_id"]) is not None]
        for r in mine:
            pid, sec = r["product_id"], self.orders.secrets.get(r["order_id"])
            sec["product_id"] = pid
            with self.orders._lock:
                v = self.orders.conn.execute("SELECT version, commit_sha FROM live_pointer WHERE product_id=?", (pid,)).fetchone()
                done = [x["order_id"] for x in rows if x["product_id"] == pid and x["kind"] == "change" and x["state"] == "live"]
            if v is not None and pid not in self.apps:
                live = await self._live(pid, sec["world"])
                app = self._load(pid, v["version"], v["commit_sha"], self._export(pid, v["version"], v["commit_sha"]), live, tuple(done))
                self.runtime._apps[(pid, v["version"])] = app  # the same immutable version, loaded again
                self.apps[pid] = app
                await self._fix(pid)  # a waiting repair first, so that it and not the old version finishes the open cases
                app = self.apps[pid]
                with self.orders._lock:  # calls the old process was still answering: let the app, which is durable, continue them
                    n = self.orders.conn.execute("DELETE FROM deliveries WHERE product_id=? AND state='in_flight'", (pid,)).rowcount
                    self.orders.conn.commit()
                log.info("unfinished deliveries reopened", extra={"count": n})
                log.info("live version restored", extra={"product_id": pid, "version": app.version, "open": await app.resume()})
            if r["state"] not in ("live", "failed"):
                self.orders._start(r["order_id"])


def create_operator_front_door(settings: Settings, *, client_factory: Any = None) -> Any:
    from vdh.frontdoor.server import create_front_door

    ledger = Ledger(settings.ledger_dir)
    runtime = Runtime(connect(settings.harness_db_path, "harness", shared=True), ledger)
    pipeline = OperatorPipeline(settings, runtime, ledger, client_factory=client_factory)
    fd = create_front_door(settings, dispatcher=runtime, runner=pipeline)
    pipeline.orders = fd.orders
    fd.runtime, fd.pipeline = runtime, pipeline
    return fd
