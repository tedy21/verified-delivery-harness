"""Generic order pipeline (Option A), the default runner: any client, no client-specific code.

new_product: discovery (model plans questions; every Q/A logged) -> build (builder model writes the mold and
  program; harness validates) -> product repo commit (issue + run trailers) -> candidate registered ->
  health (program vs the live tools/list) -> examiner (different model; checks outside the repo; run against
  the candidate; mutants) -> gate (recorded against version + commit) -> push -> atomic switch ->
  mark_build_complete. A refused gate releases nothing.
change: hold (cases dated after the change wait) -> discovery to confirm the change -> next mold version
  (changed rules: new ids, supersedes, effective_from) -> same build/examine/gate -> push -> atomic switch ->
  report_change_live -> held cases served by the new version. The earlier version stays registered (rollback).
  If the change cannot go live, held cases go to a person with no money moved.
Every stage is appended to the stage_runs ledger with its model, tokens, cost and time.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Iterator

from vdh.apps.generic.app import GenericApp
from vdh.apps.generic.extract import ModelExtractor
from vdh.config import Settings
from vdh.examiner.examiner import Examiner
from vdh.release.barrier import copies
from vdh.ledger.writer import Ledger
from vdh.models.gateway import (GatewayError, ModelGateway, choose_model, config_from_env, config_from_order, field_names,
                                gateway_from_settings, parse_prices)
from vdh.mold.schema import Mold
from vdh.mold.store import MoldStore, mold_sha256
from vdh.pipeline.builder import BuildFailed, Builder, write_product_files
from vdh.pipeline.discovery import Discoverer
from vdh.pipeline.common import ClientFactory, _save_catalog, git_commit
from vdh.release.gate import Gate, GateRefused
from vdh.release.github_app import github_app_from_settings
from vdh.release.product_repo import AUTHOR, ProductRepo, PushResult, RepoError, redact
from vdh.release.runtime import Runtime
from vdh.store.db import connect, utcnow
from vdh.world.client import Outcome, factory_accepted
from vdh.world.pool import PooledWorldClient

log = logging.getLogger("vdh.pipeline.generic")


MODEL_POLL_S = 30.0
# what may change while an order waits; the spending ceiling and the price requirement may not
MODEL_SETTINGS = ("simhours_model_api_key", "simhours_model_openai_base_url", "simhours_model_anthropic_base_url",
                  "simhours_budget_usd", "vdh_model_prices", "vdh_builder_model", "vdh_builder_provider",
                  "vdh_examiner_model", "vdh_examiner_provider", "vdh_runtime_model", "vdh_runtime_provider")


class StageFailed(Exception):
    pass


class GenericPipeline:
    def __init__(self, settings: Settings, runtime: Runtime, *, client_factory: ClientFactory | None = None,
                 ledger: Ledger | None = None, gateway: ModelGateway | None = None,
                 repo_root: Path | None = None) -> None:
        self.settings, self.runtime = settings, runtime
        self.orders: Any = None
        # Kept connections and growing waits, for any client (19 Dec). Whether a service honours a repeated key is not known for a new
        # client, so a payment whose answer was lost is never sent again here (world_idempotency_verified stays off).
        self.client_factory = client_factory or (lambda url, tok: PooledWorldClient(url, tok, timeout_s=30.0, backoff_s=(2.0, 8.0)))
        self.ledger = ledger or Ledger(settings.ledger_dir)
        self._gateway = gateway  # tests inject one; otherwise built per order from the order or the environment
        self.gate = Gate(self.ledger)
        self.apps: dict[str, GenericApp] = {}
        self.repo_root = repo_root or Path(__file__).resolve().parents[3]
        self.transcripts: dict[str, list[str]] = {}
        self._reload_settings: Callable[[], Settings] = Settings
        self._gateways: dict[str, ModelGateway] = {}  # run id -> its gateway and meter
        # the sandbox's remote is where its release commits are graded, so it takes priority over the App
        self.github = None if settings.simhours_git_remote else github_app_from_settings(settings)
        if settings.simhours_git_remote and settings.vdh_github_app_enabled:
            log.warning("SIMHOURS_GIT_REMOTE is set: GitHub App mode is ignored")

    # --- plumbing ------------------------------------------------------------------------------------------
    async def __call__(self, order_id: str) -> None:
        with self.orders._lock:
            row = self.orders.conn.execute("SELECT request_json, product_id FROM orders WHERE order_id=?",
                                           (order_id,)).fetchone()
        req = json.loads(row["request_json"])
        req["product_id"] = row["product_id"]
        sec = self.orders.secrets.get(order_id)
        if sec is not None:
            sec["product_id"] = req["product_id"]
        url = (sec or {}).get("world", {}).get("mcp_url", "")
        if not (url.startswith("https://") or self.settings.vdh_allow_http_world):
            self.orders.set_state(order_id, "queued", stage="contract_check",
                                  note="world mcp_url is not https; nothing built (contract check)")
            return
        try:
            if req["kind"] == "new_product":
                await self.new_product(order_id, req, sec["world"])
            else:
                await self.change(order_id, req, sec["world"])
        except (StageFailed, GatewayError) as e:
            self.orders.set_state(order_id, "failed", note=str(e)[:900])

    def gateway(self, req: dict[str, Any], order_id: str) -> ModelGateway:
        """The order's own gateway, else the one this run already uses, else the environment's. One meter per run."""
        if self._gateway is not None:
            return self._gateway
        # from memory: the stored copy of the order has its key removed
        given = ((self.orders.secrets.get(order_id) if self.orders else None) or {}).get("model_gateway")
        cfg = config_from_order(given)
        if given and cfg is None:
            log.error("model_gateway in the order was not understood", extra={"fields": field_names(given)})
        run = req.get("run_id") or "local"
        have = self._gateways.get(run)
        if have is not None and (cfg is None or cfg.api_key == have.config.api_key):
            return have
        cfg = cfg or config_from_env(self.settings)
        gw = gateway_from_settings(self.settings, self.ledger, cfg)
        if gw.available:
            if have is not None:  # a new key within the run does not reset what the run has spent
                gw.meter = have.meter
            self._gateways[run] = gw
        return gw

    def _model_problem(self, gw: ModelGateway) -> str | None:
        """Why this order cannot use models yet, or None. Lists models at most; never calls one."""
        if not gw.available:
            return "no model gateway (order has none and SIMHOURS_MODEL_API_KEY is unset)"
        try:
            roles = self._models(gw)
        except StageFailed as e:
            return str(e)
        unpriced = sorted({m for _, m in roles.values() if gw.require_price and m not in gw.prices})
        return f"no price in VDH_MODEL_PRICES for {', '.join(unpriced)}" if unpriced else None

    async def _await_model(self, gw: ModelGateway, req: dict[str, Any], order_id: str) -> ModelGateway:
        """Hold a new order open until models are usable, rereading the settings, instead of failing a run whose build
        phase has hours left. Nothing has been spent yet, so the run's gateway may be rebuilt."""
        end, said = time.monotonic() + self.settings.vdh_model_wait_s, None
        while (problem := await asyncio.to_thread(self._model_problem, gw)) is not None:
            if time.monotonic() >= end:
                raise StageFailed(f"{problem}; nothing built")
            if problem != said:
                said = problem
                log.warning("order waits for model access", extra={"order_id": order_id, "problem": problem})
                self.orders.set_state(order_id, "discovering", stage="waiting_for_model", note=problem[:900])
            await asyncio.sleep(min(MODEL_POLL_S, max(0.0, end - time.monotonic())))
            if self._gateway is None:
                try:
                    fresh = self._reload_settings()
                    parse_prices(fresh.vdh_model_prices)
                except (ValueError, ArithmeticError, TypeError, AttributeError) as e:  # a half-edited file: keep the settings we have
                    log.warning("settings not reread", extra={"error": type(e).__name__})
                    continue
                self.settings = self.settings.model_copy(update={k: getattr(fresh, k) for k in MODEL_SETTINGS})
                self._gateways.pop(req.get("run_id") or "local", None)
                gw = self.gateway(req, order_id)
        return gw

    def _models(self, gw: ModelGateway) -> dict[str, tuple[str, str]]:
        """role -> (provider, model): configured ids first, else chosen from what the gateway offers."""
        s, roles, offered = self.settings, {}, None
        for role in ("builder", "examiner", "runtime"):
            model = getattr(s, f"vdh_{role}_model")
            if model:
                roles[role] = (getattr(s, f"vdh_{role}_provider"), model)
                continue
            offered = gw.offered() if offered is None else offered
            pick = choose_model(offered, role, avoid=roles["builder"][1] if role == "examiner" else None)
            if pick is None:
                raise StageFailed(f"model ids not configured: VDH_{role.upper()}_MODEL is unset and the gateway lists no "
                                  "models; nothing built")
            roles[role] = pick
        log.info("models", extra={r: f"{p}:{m}" for r, (p, m) in roles.items()})
        return roles

    @contextmanager
    def stage(self, gw: ModelGateway, *, product_id: str, order_id: str, sim_run_id: str | None, stage: str,
              model: str | None, harness: str = "vdh-direct", issue: str | None = None) -> Iterator[dict[str, Any]]:
        info: dict[str, Any] = {"commit": None}
        t0, started = time.monotonic(), utcnow()
        before = gw.meter.snapshot()
        outcome = "ok"
        try:
            yield info
        except BaseException:
            outcome = "fail"
            raise
        finally:
            after = gw.meter.snapshot()
            self.ledger.append("stage_runs", {
                "id": f"sr-{uuid.uuid4().hex[:12]}", "product_id": product_id, "order_id": order_id,
                "sim_run_id": sim_run_id, "stage": stage, "harness": harness, "model": model,
                "input_tokens": after[2] - before[2], "output_tokens": after[3] - before[3],
                "cost_usd": after[0] - before[0], "cost_basis": "price_table" if after[0] > before[0] else "none",
                "started": started, "ended": utcnow(), "duration_ms": int((time.monotonic() - t0) * 1000),
                "outcome": outcome, "issue": issue, "commit": info.get("commit")})

    def _paths(self, product_id: str) -> tuple[Path, Path]:
        base = self.settings.home / "products" / product_id
        return base / "repo", base / "evidence"

    def checks_dir(self) -> Path:
        return self.settings.vdh_checks_dir or (self.settings.home / "checks")

    def _issue_sink(self, repo: ProductRepo, run_id: str) -> Any:
        opened: set[str] = set()

        def sink(key: str, title: str, body: str) -> None:
            if key not in opened:  # one issue per distinct problem; committed with the next release
                opened.add(key)
                repo.open_issue(title, body, run_id=run_id)
        return sink

    def _push(self, repo: ProductRepo) -> PushResult | None:
        """Push HEAD to the configured remote. None only when no remote is configured (local work)."""
        remote, gh = self.settings.simhours_git_remote, self.github
        if remote:
            mode = "base" if self.settings.vdh_git_remote_mode == "base" else "single"
            res = repo.push(remote, mode)  # type: ignore[arg-type]
        elif gh is not None:
            try:
                gh.ensure_repo(repo.product_id)
                res = repo.push(gh.remote_base, "base", pushed_as=gh.identity,
                                token=lambda fresh: gh.token(repo.product_id, fresh=fresh))
            except RepoError as e:
                url, ref = repo.target(gh.remote_base, "base")
                res = PushResult(url, ref, repo.head(), False, str(e), gh.identity)
        else:
            return None
        if not res.verified:
            log.error("product push not verified", extra={"remote": res.remote, "error": res.error})
        return res

    async def _mirror_issues(self, repo: ProductRepo) -> None:
        """Runs after the release is reported. A failure is logged and left for the next release to catch up."""
        if self.github is None or not self.settings.vdh_github_issues_mirror:
            return
        try:
            n = await asyncio.to_thread(self.github.mirror_issues, repo.product_id, repo.path / "issues")
            log.info("issues mirrored", extra={"product_id": repo.product_id, "created": n})
        except Exception as e:  # noqa: BLE001 - the local files are the record; the copy is a convenience
            log.warning("issue mirror failed; local issue files are complete",
                        extra={"product_id": repo.product_id, "error": f"{type(e).__name__}: {e}"})

    # --- shared build/examine/gate --------------------------------------------------------------------------
    async def _build_and_gate(self, gw: ModelGateway, *, req: dict[str, Any], order_id: str, product_id: str,
                              world: dict[str, Any], factory: Any, previous: Mold | None,
                              effective_from: str | None, old_app: GenericApp | None) -> tuple[GenericApp, Mold, Any, PushResult | None, ProductRepo]:
        roles = self._models(gw)
        (b_prov, b_model), (e_prov, e_model), (r_prov, r_model) = (roles[r] for r in ("builder", "examiner", "runtime"))
        run_id = req.get("run_id") or "local"
        repo_dir, evidence = self._paths(product_id)
        repo = ProductRepo(repo_dir, product_id)
        repo.init()
        conv_rel = f"conversations/{order_id}.jsonl"
        sim = req.get("run_id")

        self.orders.set_state(order_id, "discovering", stage="discovery", note="asking the client's people")
        with self.stage(gw, product_id=product_id, order_id=order_id, sim_run_id=sim, stage="discovery", model=b_model):
            extra = ""
            if previous is not None:
                extra = (f"This is a CHANGE ORDER to a live app. Current rules:\n"
                         f"{json.dumps([{'id': r.id, 'text': r.text} for r in previous.rules])}\n"
                         "Ask only what is needed to apply the change correctly (what changes, from when, for whom).")
            tr = await Discoverer(gw, self.ledger, provider=b_prov, model=b_model,
                                  rounds=2 if previous is not None else 3).run(
                factory, order_id=order_id, sim_run_id=sim, request_text=req.get("request_text", ""),
                conv_path=evidence / conv_rel, extra_context=extra, virtual_now=str(req.get("virtual_now")))
        history = self.transcripts.setdefault(product_id, [])
        history.append(tr.text())
        files = [conv_rel] + (list(previous.conversation_files) if previous is not None else [])
        files = list(dict.fromkeys(files))

        self.orders.set_state(order_id, "building", stage="build", note="builder writes the mold and program")
        issue = repo.open_issue(f"{'change' if previous else 'build'} for order {order_id}",
                                f"Request:\n\n{req.get('request_text', '')}\n", run_id=run_id)
        live = old_app.world if old_app is not None else self.client_factory(world["mcp_url"], world["app_token"])
        if old_app is None:
            _save_catalog(live, evidence / "world" / "catalog_live.json")
            await live.connect()
        tools = getattr(live, "tools", {}) or {}
        catalog = {n: t.input_schema for n, t in tools.items()}
        with self.stage(gw, product_id=product_id, order_id=order_id, sim_run_id=sim, stage="build", model=b_model,
                        issue=issue) as st:
            try:
                mold, sha, defaults = await Builder(gw, provider=b_prov, model=b_model).build(
                    MoldStore(repo_dir, evidence), product_id=product_id, order_id=order_id,
                    client_name=req.get("client_name", ""), request_text=req.get("request_text", ""),
                    transcript_text="\n".join(history), conversation_files=files, tools=tools, catalog=catalog,
                    sim_run_id=sim, previous=previous, effective_from=effective_from)
            except BuildFailed as e:
                raise StageFailed(str(e)) from e
            # the conversations the mold cites travel with it
            (repo_dir / "conversations").mkdir(exist_ok=True)
            for rel in files:
                src = evidence / rel
                if src.exists():
                    (repo_dir / rel).write_text(src.read_text())
            runtime_commit, _ = git_commit(self.repo_root)
            write_product_files(repo_dir, mold, runtime_commit)
            commit = repo.commit(f"mold v{mold.version}: {mold.summary[:60]}", issue=issue, run_id=run_id,
                                 body=f"Defaults: {', '.join(defaults) or 'none'}.",
                                 trailers={"Order": order_id, "Client": mold.client_name,
                                           "Mold-Version": str(mold.version), "Mold-SHA256": sha})
            st["commit"] = commit

        version = str(mold.version)
        conn = connect(self.settings.product_db_path(product_id), "product", shared=True)
        extractor = ModelExtractor(gw, provider=r_prov, model=r_model, sim_run_id=sim)
        covers = tuple(old_app.covers_changes) + ((order_id,) if previous is not None else ()) if old_app else ()
        app = GenericApp(version=version, commit=commit, mold=mold, world=live, conn=conn, product_id=product_id,
                         extractor=extractor, deadline_s=float(self.settings.vdh_deliver_deadline_s),
                         covers_changes=covers, issue_sink=self._issue_sink(repo, run_id))
        self.runtime.register(product_id, app, order_id=order_id)

        self.orders.set_state(order_id, "testing", stage="examine", note="independent checks")
        with self.stage(gw, product_id=product_id, order_id=order_id, sim_run_id=sim, stage="examine", model=e_model,
                        issue=issue):
            health = self.runtime.check_health(product_id, version, catalog)
            ex = Examiner(gw, provider=e_prov, model=e_model, checks_dir=self.checks_dir())
            checks = await ex.write_checks(mold, "\n".join(history), sim_run_id=sim,
                                           default_time=str(req.get("virtual_now")))
            results = ex.run(app, mold, checks)
            mutation = ex.mutation_report(mold, checks)
        decision = self.gate.decide(product_id=product_id, version=version, commit=commit, sim_run_id=sim,
                                    rules=sorted(ex.required_rules(mold)), results=results,
                                    examiner_model=e_model, builder_model=b_model,
                                    checks_in_product=copies(repo_dir, commit, self.checks_dir() / product_id / f"v{version}"))
        if health:
            decision = self.gate.decide(product_id=product_id, version=version, commit=commit, sim_run_id=sim,
                                        rules=["health"], results=[], examiner_model=e_model, builder_model=b_model)
        log.info("gate", extra={"product_id": product_id, "version": version, "passed": decision.passed,
                                "reasons": decision.reasons, "mutants_caught": len(mutation["caught"]),
                                "mutants": mutation["mutants"]})
        try:
            self.gate.require_pass(decision.gate_id, product_id=product_id, version=version, commit=commit)
        except GateRefused as e:
            failed = repo.open_issue(f"gate refused v{version}", "\n".join(decision.reasons + health), run_id=run_id)
            repo.commit(f"gate refused v{version}", issue=failed, run_id=run_id)
            await asyncio.to_thread(self._push, repo)
            raise StageFailed(f"release blocked: {e}") from e
        push = await asyncio.to_thread(self._push, repo)  # a slow remote must not stall live deliveries
        if push is not None and not push.verified:
            failed = repo.open_issue(f"push not verified v{version}", f"Remote: {push.remote}\n\n{push.error}",
                                     run_id=run_id)
            repo.commit(f"push not verified v{version}", issue=failed, run_id=run_id)
            raise StageFailed(f"release blocked: commit {commit[:12]} is not verified on the remote: {push.error}")
        return app, mold, decision, push, repo

    def _record_release(self, *, product_id: str, version: str, commit: str, mold: Mold, order_id: str, kind: str,
                        sim: str | None, gate_id: str, push: PushResult | None, reported: str) -> dict[str, Any]:
        self.ledger.append("releases", {
            "product_id": product_id, "version": version, "commit": commit, "order_id": order_id, "kind": kind,
            "sim_run_id": sim, "gate_id": gate_id, "pushed_remote": push.remote if push else "",
            "pushed_verified": bool(push and push.verified), "time": utcnow(), "reported": reported,
            "reported_at": utcnow(), "client_name": mold.client_name, "mold_version": mold.version,
            "mold_sha256": mold_sha256(mold), "commit_author": f"{AUTHOR[0]} <{AUTHOR[1]}>",
            "pushed_as": push.pushed_as if push else None})
        url = redact(push.remote) if push else (self.settings.simhours_git_remote and redact(self.settings.simhours_git_remote)) or ""
        return {"product_id": product_id, "version": version, "repo_url": url, "commit_sha": commit,
                "notes": f"gate {gate_id} passed" + ("" if (push and push.verified) else "; commit not verified on a remote")}

    # --- orders ---------------------------------------------------------------------------------------------
    async def new_product(self, order_id: str, req: dict[str, Any], world: dict[str, Any]) -> None:
        pid = req["product_id"]
        gw = self.gateway(req, order_id)
        factory = self.client_factory(world["mcp_url"], world["factory_token"])
        seen = self._paths(pid)[1] / "world"
        _save_catalog(factory, seen / "catalog_factory.json")
        await factory.connect()
        # who can be asked and which tools exist: kept even when the order cannot be built
        view = await factory.call("view", {})
        seen.mkdir(parents=True, exist_ok=True)
        (seen / "view.json").write_text(json.dumps(view.data, indent=1, default=str))
        gw = await self._await_model(gw, req, order_id)
        app, mold, decision, push, repo = await self._build_and_gate(
            gw, req=req, order_id=order_id, product_id=pid, world=world, factory=factory, previous=None,
            effective_from=None, old_app=None)
        self.orders.set_state(order_id, "deploying", stage="switch")
        self.runtime.promote(pid, app.version, order_id=order_id)
        self.apps[pid] = app
        release = self._record_release(product_id=pid, version=app.version, commit=app.commit, mold=mold, order_id=order_id,
                                       kind="new", sim=req.get("run_id"), gate_id=decision.gate_id, push=push,
                                       reported="mark_build_complete")
        res = await factory.call("mark_build_complete", {"order_id": order_id, "release": release})
        if not factory_accepted(res):
            raise StageFailed(f"mark_build_complete: {res.text[:300]}")
        self.orders.set_state(order_id, "live", stage="live", note=f"v{app.version} live", release=release)
        await self._mirror_issues(repo)

    async def change(self, order_id: str, req: dict[str, Any], world: dict[str, Any]) -> None:
        pid = req["product_id"]
        old = self.apps.get(pid)
        if old is None:
            raise StageFailed("no live version of this product to change")
        effective = str(req.get("virtual_now"))
        old.holds.activate(order_id, effective)
        gw = self.gateway(req, order_id)
        try:
            if not gw.available:
                raise StageFailed("no model gateway; the change cannot be built")
            factory = self.client_factory(world["mcp_url"], world["factory_token"])
            await factory.connect()
            app, mold, decision, push, repo = await self._build_and_gate(
                gw, req=req, order_id=order_id, product_id=pid, world=world, factory=factory, previous=old.mold,
                effective_from=effective.replace("+00:00", "Z"), old_app=old)
        except Exception as e:  # any failure: cases held for this change must reach a person, not wait for ever
            await old.abandon_held(order_id, f"change {order_id} could not go live: {e}")
            raise
        self.orders.set_state(order_id, "deploying", stage="switch")
        self.runtime.promote(pid, app.version, order_id=order_id)
        self.apps[pid] = app
        res = await factory.call("report_change_live", {"order_id": order_id, "version": app.version,
                                                        "commit_sha": app.commit})
        if not factory_accepted(res):
            log.error("report_change_live failed", extra={"order_id": order_id, "detail": res.text[:300]})
        await app.release_held(order_id)
        await app.resume_pending_payments()
        release = self._record_release(product_id=pid, version=app.version, commit=app.commit, mold=mold, order_id=order_id,
                                       kind="change", sim=req.get("run_id"), gate_id=decision.gate_id, push=push,
                                       reported="report_change_live")
        self.orders.set_state(order_id, "live", stage="live", note=f"v{app.version} live; held cases served",
                              release=release)
        await self._mirror_issues(repo)


def create_generic_front_door(settings: Settings, *, client_factory: ClientFactory | None = None,
                              gateway: ModelGateway | None = None) -> Any:
    from vdh.frontdoor.server import create_front_door

    ledger = Ledger(settings.ledger_dir)
    runtime = Runtime(connect(settings.harness_db_path, "harness", shared=True), ledger)
    pipeline = GenericPipeline(settings, runtime, client_factory=client_factory, ledger=ledger, gateway=gateway)
    fd = create_front_door(settings, dispatcher=runtime, runner=pipeline)
    pipeline.orders = fd.orders
    fd.runtime, fd.pipeline = runtime, pipeline  # type: ignore[attr-defined]
    return fd


def create_front_door_for(settings: Settings) -> Any:
    """The runner chosen by VDH_PIPELINE: generic (default) or halden (reference app)."""
    if settings.vdh_pipeline == "halden":
        from vdh.pipeline.halden import create_halden_front_door
        return create_halden_front_door(settings)
    if settings.vdh_pipeline == "operator":
        from vdh.pipeline.operator import create_operator_front_door
        return create_operator_front_door(settings)
    return create_generic_front_door(settings)
