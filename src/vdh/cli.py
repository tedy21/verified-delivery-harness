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
    if args.cmd == "serve":
        import uvicorn

        from vdh.frontdoor.server import build_app

        if settings.vdh_registration_secret is None:
            log.warning("no registration secret configured: every call to /mcp is rejected (enforce mode)")
        if settings.vdh_hmac_mode.value == "log":
            log.warning("VDH_HMAC_MODE=log: failed signature checks are served anyway. Diagnostic only")
        from vdh.pipeline.halden import create_halden_front_door

        app = build_app(create_halden_front_door(settings))
        uvicorn.run(app, host=settings.vdh_host, port=settings.port, log_config=None, access_log=False)
        return 0
    return 2


if __name__ == "__main__":
    sys.exit(main())
