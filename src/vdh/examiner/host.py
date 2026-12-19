"""Runs one released app in a process of its own, for an examiner in another process.

The app's only contact is this pipe: JSON lines in (deliveries, answers of the client's services) and JSON lines out (service
calls, delivery results). The examiner never imports the app, and the app's process is never told where the checks are.
Usage: python -m vdh.examiner.host <folder holding app/> <database file> <version>"""

from __future__ import annotations

import asyncio
import importlib
import json
import sys
from pathlib import Path
from typing import Any

from vdh.pipeline.common import app_class
from vdh.store.db import connect
from vdh.world.client import CallResult, Outcome, WorldUnavailable


class PipeWorld:
    def __init__(self) -> None:
        self.waiting: dict[int, asyncio.Future[Any]] = {}
        self.n = 0

    async def call(self, tool: str, args: Any = None, *, idempotency_key: str | None = None, deadline_s: Any = None,
                   once: bool = False) -> CallResult:
        self.n += 1
        n, f = self.n, asyncio.get_running_loop().create_future()
        self.waiting[n] = f
        say({"call": n, "tool": tool, "args": args or {}, "key": idempotency_key})
        a = await f
        if a.get("down"):
            raise WorldUnavailable("503")
        d = a["data"]
        return CallResult(tool, Outcome.TOOL_ERROR if isinstance(d, dict) and "error" in d else Outcome.OK, d, json.dumps(d), 1)


def say(m: dict[str, Any]) -> None:
    sys.__stdout__.write(json.dumps(m, default=str) + "\n")  # type: ignore[union-attr]
    sys.__stdout__.flush()  # type: ignore[union-attr]


async def main(folder: str, db: str, version: str) -> None:
    sys.path.insert(0, folder)
    sys.stdout = sys.stderr
    world = PipeWorld()
    app = app_class(importlib.import_module("app.desk"))(version=version, commit="examined", world=world, product_id="examined",
                                                      conn=connect(Path(db), "product", shared=True))
    app.RETRY_S = 0.02
    reader = asyncio.StreamReader(limit=2**22)
    await asyncio.get_running_loop().connect_read_pipe(lambda: asyncio.StreamReaderProtocol(reader), sys.stdin)
    tasks: set[asyncio.Task[None]] = set()

    async def serve(m: dict[str, Any]) -> None:
        try:
            r = await app.handle(m["request_id"], m["kind"], m["virtual_now"], m["payload"])
        except Exception as e:  # noqa: BLE001 - reported to the examiner, which fails the case
            r = {"status": "crashed", "summary": repr(e)[:300]}
        say({"result": m["request_id"], **r})
    say({"ready": True})
    while line := await reader.readline():
        m = json.loads(line)
        if "answer" in m:
            world.waiting.pop(m["answer"]).set_result(m)
        else:
            t = asyncio.create_task(serve(m))
            tasks.add(t)
            t.add_done_callback(tasks.discard)


if __name__ == "__main__":
    asyncio.run(main(*sys.argv[1:4]))
