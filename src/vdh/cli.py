"""`vdh` command line: check-config, init-db, serve."""

from __future__ import annotations

import argparse
import json
import logging
import sys

from vdh.config import load_settings
from vdh.logs import configure_logging
from vdh.store.db import connect


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="vdh")
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("check-config", help="load settings from the environment and print them, secrets redacted")
    sub.add_parser("init-db", help="create or migrate the harness database")
    sub.add_parser("serve", help="serve the front door (POST /mcp, GET /health) on $PORT")
    pm = sub.add_parser("probe-models", help="check the model gateway and the builder/examiner/runtime models, one paid call each")
    pm.add_argument("--role", choices=["builder", "examiner", "runtime"], help="check this role only: one paid call, never retried")
    sub.add_parser("relay", help="answer Sim Hours over the relay (no public URL): needs VDH_RELAY_KEY")
    bp = sub.add_parser("builder", help="run a builder's command in a sandbox that holds the product repository and no checks")
    bp.add_argument("product")
    bp.add_argument("--network", action="store_true", help="let the builder reach the network, for a coding agent that calls a model")
    bp.add_argument("command", nargs=argparse.REMAINDER, help="after --; default: a shell")
    args = parser.parse_args(argv)

    settings = load_settings()
    configure_logging(settings.vdh_log_level, settings.secret_values())
    log = logging.getLogger("vdh")

    if args.cmd == "check-config":
        shown = settings.model_dump(mode="json")
        for k, v in list(shown.items()):
            if v is not None and ("key" in k or "secret" in k):
                shown[k] = "[SET]"
        print(json.dumps({"settings": shown, "home": str(settings.home)}, indent=2))
        return 0
    if args.cmd == "init-db":
        conn = connect(settings.harness_db_path, "harness")
        conn.close()
        log.info("harness database ready", extra={"path": str(settings.harness_db_path)})
        return 0
    if args.cmd == "builder":
        from vdh.ledger.writer import Ledger
        from vdh.release.barrier import BarrierUnavailable, run_builder

        try:
            s = run_builder([c for c in args.command if c != "--"] or ["/bin/bash"], product_id=args.product,
                            repo=settings.home / "products" / args.product / "repo", network=args.network,
                            checks=(settings.vdh_checks_dir or settings.home / "checks") / args.product, ledger=Ledger(settings.ledger_dir))
        except BarrierUnavailable as e:
            log.error(str(e))
            return 2
        print(s.model_dump_json(indent=1))
        return 0 if s.exit_code == 0 else 1
    if args.cmd == "serve":
        import uvicorn

        from vdh.frontdoor.server import build_app

        if settings.vdh_registration_secret is None:
            log.warning("no registration secret configured: every call to /mcp is rejected (enforce mode)")
        if settings.vdh_hmac_mode.value == "log":
            log.warning("VDH_HMAC_MODE=log: failed signature checks are served anyway. Diagnostic only")
        from vdh.pipeline.generic import create_front_door_for

        app = build_app(create_front_door_for(settings))
        uvicorn.run(app, host=settings.vdh_host, port=settings.port, log_config=None, access_log=False)
        return 0
    if args.cmd == "probe-models":
        from vdh.ledger.writer import Ledger
        from vdh.models.gateway import config_from_env, gateway_from_settings
        from vdh.models.probe import probe

        gw = gateway_from_settings(settings, Ledger(settings.ledger_dir), config_from_env(settings), attempts=1)
        if not gw.available:
            print(json.dumps({"ok": False, "error": "SIMHOURS_MODEL_API_KEY is not set; no gateway to probe"}))
            return 2
        roles = {"builder": (settings.vdh_builder_provider, settings.vdh_builder_model),
                 "examiner": (settings.vdh_examiner_provider, settings.vdh_examiner_model),
                 "runtime": (settings.vdh_runtime_provider, settings.vdh_runtime_model)}
        rep = probe(gw, {args.role: roles[args.role]} if args.role else roles)
        print(json.dumps(rep, indent=2, default=str))
        return 0 if rep["ok"] else 1
    if args.cmd == "relay":
        import asyncio

        from vdh.frontdoor.relay import run_relay
        from vdh.pipeline.generic import create_front_door_for

        if settings.vdh_relay_key is None:
            log.error("VDH_RELAY_KEY (or SIMHOURS_RELAY_KEY) is not set: register a Relay endpoint and paste its key")
            return 2
        if settings.vdh_public_url:
            log.warning("VDH_PUBLIC_URL is set: over relay the release record must omit webhook_url; unset it")
        fd = create_front_door_for(settings)
        log.info("relay starting", extra={"url": settings.vdh_relay_url})
        async def serve_relay() -> None:
            if hasattr(fd.pipeline, "resume"):
                await fd.pipeline.resume()
            fixes = asyncio.create_task(fd.pipeline.fixes()) if hasattr(fd.pipeline, "fixes") else None  # noqa: F841
            await run_relay(fd, settings.vdh_relay_url, settings.vdh_relay_key.get_secret_value(),  # type: ignore[union-attr]
                            pollers=settings.vdh_relay_pollers, watch_run=settings.vdh_relay_stop_after_run)
        try:
            asyncio.run(serve_relay())
        except KeyboardInterrupt:
            pass
        return 0
    return 2


if __name__ == "__main__":
    sys.exit(main())
