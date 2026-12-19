"""Which topics of an interview are still open. Deterministic: no model is called.

A reply is not an answer just because it came back. In the first Larkspur run 26 of 62 replies were small talk, and people
repeated a true statement to a question it did not answer. So every topic says what an answer must contain (a pattern), and a
topic without such a reply from anybody stays open: it is asked again in other words, and if it is still open when the app is
built, the app hands those cases to a person. This finds gaps on topics we thought of; it cannot find one we did not.

    python -m vdh.pipeline.coverage <topics.json> <conversation.jsonl> [...]     exit 1 while topics are open"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path
from typing import Any


def reply_of(answer: str) -> str:
    """The person's words. Early records of the Larkspur run kept the whole envelope, cut at 200 characters."""
    if answer.startswith("(ask_person failed"):
        return ""
    if answer.startswith("(no answer"):
        m = re.search(r'"reply": "((?:[^"\\]|\\.)*)', answer)
        return m[1] if m else ""
    return answer


def open_topics(topics: list[dict[str, Any]], records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Topics nobody has answered. `answer`: pattern a reply must match, `ask`: the question, `persona`: whom to ask."""
    out = []
    for t in topics:
        rx = re.compile(t["answer"], re.I)
        hits = [r["qid"] for r in records if rx.search(reply_of(r["answer"]))]
        if not hits:
            out.append(t)
    return out


def main(argv: list[str]) -> int:
    topics = json.loads(Path(argv[0]).read_text())["topics"]
    records = [json.loads(x) for p in argv[1:] for x in Path(p).read_text().splitlines() if x.strip()]
    left = open_topics(topics, records)
    for t in left:
        print(f"OPEN {t['id']}: ask {t['persona']}: {t['ask']}")
    print(f"{len(topics) - len(left)} of {len(topics)} topics answered")
    return int(bool(left))


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
