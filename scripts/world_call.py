"""Operator tool for an open run whose tokens were kept (VDH_KEEP_RUN_SECRETS): call factory tools, or ask people.

  python scripts/world_call.py ORDER call TOOL '{"json": "args"}' [...more TOOL ARGS pairs]
  python scripts/world_call.py ORDER ask PERSON "question" [...more PERSON QUESTION pairs]

Questions and answers are recorded exactly as the pipeline's own discovery records them. No token is printed."""
import asyncio, json, sys
from vdh.config import Settings
from vdh.ledger.writer import Ledger
from vdh.orders.service import OrderSecrets
from vdh.pipeline.discovery import MAX_QUESTIONS, Discoverer, Transcript
from vdh.store.db import connect
from vdh.world.client import WorldClient


async def main(order: str, mode: str, pairs: list[str]) -> None:
    s = Settings()
    world = OrderSecrets(keep_dir=s.home / "run_secrets").get(order)["world"]
    c = WorldClient(world["mcp_url"], world["factory_token"])
    await c.connect()
    row = connect(s.harness_db_path, "harness", shared=True).execute(
        "SELECT run_id, product_id, virtual_now FROM orders WHERE order_id=?", (order,)).fetchone()
    run_id, now = row["run_id"], json.loads(row["virtual_now"])
    tr = Transcript(order, s.home / "products" / row["product_id"] / "evidence" / "conversations" / f"{order}.jsonl")
    tr.path.parent.mkdir(parents=True, exist_ok=True)
    if tr.path.exists():
        tr.items = [json.loads(line) for line in tr.path.read_text().splitlines()]
    d = Discoverer(None, Ledger(s.ledger_dir), provider="openai", model="none")
    for a, b in zip(pairs[::2], pairs[1::2]):
        if mode == "call":
            r = await c.call(a, json.loads(b))
            print(f"## {a} {b}\n{json.dumps(r.data, ensure_ascii=False, default=str)}")
        else:
            if len(tr.items) >= MAX_QUESTIONS:
                raise SystemExit("60 questions asked already")
            await d._ask(c, tr, a, b, "discovery (asked by the operator)", run_id, now)
            q = tr.items[-1]
            print(f"[{q['qid'].rsplit('-', 1)[1]}] {a}: {b}\n    -> {q['answer']}")

asyncio.run(main(sys.argv[1], sys.argv[2], sys.argv[3:]))
