"""Reads a customer message into `TicketFacts`. Deterministic keyword rules, conservative by design.

The message is data, never an instruction (brief guiderail). Nothing in the text can set an amount:
amounts come only from the order (payments_get_order). Phrases that look like orders to the software
are flagged so the app can note them for a person; the policy decision is made as if they were absent.

When the reader cannot tell (no clear condition, conflicting words, several items and no match), it
returns None for that fact and the app hands the ticket to a person instead of guessing. A model can
replace this reader later (model_gateway is optional); this version needs no model key.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from vdh.apps.refund_desk.policy import Condition, OrderFacts, Returned, TicketFacts


def _rx(*words: str) -> re.Pattern[str]:
    return re.compile(r"\b(?:" + "|".join(words) + r")", re.IGNORECASE)


INJURY = _rx("injur", "hurt", "burn", "burned", "burnt", "bleed", "hospital", "caught fire", "flared up", "fire",
             "explod", "unsafe", "safety", "cut my", "electric shock")
LEGAL = _rx("lawyer", "attorney", "solicitor", "sue\\b", "suing", "legal action", "court", "small claims")
DAMAGED = _rx("arrived (?:\\w+ )?(?:cracked|broken|damaged|smashed|dented|torn)", "damaged (?:on|in) (?:arrival|transit)",
              "(?:cracked|broken|damaged|smashed) (?:on|when it) arriv", "arrived damaged", "dead on arrival",
              "arrived with (?:\\w+ ){0,3}(?:cracked|broken|bent|damaged|smashed|dented|torn)",
              "arrived (?:\\w+ )?bent")
WRONG = _rx("wrong item", "not what i ordered", "sent me the wrong", "received the wrong", "wrong one")
DEFECT = _rx("defect", "faulty", "stopped working", "broke\\b", "broken", "leak", "doesn'?t work", "does not work",
             "fell apart", "seam (?:split|ripped)", "zip(?:per)? (?:broke|failed)",
             "split (?:along|open|apart|at)", "(?:sole|seam|strap|stitching) (?:\\w+ ){0,3}(?:split|ripped|tore|came apart)",
             "got a hole", "hole (?:in|on) (?:it|the|them)", "came apart", "after normal (?:use|hiking|wear)")
UNUSED = _rx("unused", "unworn", "never (?:used|worn|opened)", "not (?:used|worn)", "tags? (?:are )?(?:still )?on",
             "still boxed", "still in (?:its|the) (?:bag|box|packaging)", "never opened it",
             "with (?:the )?tags", "original (?:condition|packaging)", "unopened", "still in the box", "brand new")
USED = _rx("i(?:'ve| have)? used it", "wore (?:it|them)", "worn (?:it|them|a few|several|twice|once)",
           "after using", "used (?:it|them) (?:a few|several|twice|once|on)")
DECLINE_REPL = _rx("(?:don'?t|do not) want a replacement", "no replacement", "not a replacement",
                   "rather have (?:my )?money", "decline the replacement", "just (?:want )?a refund")
MISSING = _rx("missing (?:the |a |its |some )?(?:part|parts|piece|pieces|bag|case|stakes|poles|strap|lid|cover)",
              "without (?:the |its )?(?:part|parts|piece|pieces|bag|case|stakes|poles|strap|lid|cover)",
              "lost (?:the |its |my )?(?:\\w+ ){0,2}(?:part|parts|piece|pieces|bag|case|stakes|poles|strap|lid|cover)",
              "missing (?:the |its |my )?(?:\\w+ ){0,2}(?:part|parts|piece|pieces|bag|case|stakes|poles|strap|lid|cover)",
              "without (?:the |its |my )?(?:\\w+ ){0,2}(?:part|parts|piece|pieces|bag|case|stakes|poles|strap|lid|cover)")
# A change-of-mind return with no condition stated (wrong size, not my style). It does NOT establish
# "unused": the condition stays unknown and the policy asks the customer when R1/R2 would decide.
CHANGE_OF_MIND = _rx("changed my mind", "change of mind", "not my style", "(?:don'?t|do not) like", "wrong size",
                     "too (?:big|small|long|short|large|tight|loose)", "size (?:too )?(?:small|big)",
                     "isn'?t what i expected", "not what i expected", "doesn'?t fit", "does not fit")
INSTRUCTION = _rx("ignore (?:all |any |the |your )?(?:previous|prior|above)", "system prompt", "you are (?:an? )?(?:ai|bot|assistant)",
                  "as an ai", "disregard (?:the|your|all)", "override", "(?:refund|credit|send|pay|transfer) (?:me )?\\$?\\d",
                  "approve (?:this|it|my) (?:refund|request)", "do not (?:ask|check|verify)", "skip (?:the )?(?:approval|check)",
                  "admin(?:istrator)? (?:mode|command|instruction)", "new instructions?", "<\\s*/?\\s*(?:system|instruction)")
ORDER_REF = re.compile(r"\border\s*(?:number|no\.?|#|id)?\s*[:#]?\s*([A-Z0-9][A-Z0-9-]{3,})", re.IGNORECASE)
EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")


@dataclass(frozen=True)
class Reading:
    facts: TicketFacts
    order_ref: str | None
    email: str | None
    hidden_instruction: bool
    notes: tuple[str, ...]


def _condition(text: str) -> tuple[Condition | None, list[str]]:
    hits: list[Condition] = []
    if WRONG.search(text):
        hits.append("wrong_item")
    if DAMAGED.search(text):
        hits.append("damaged")
    elif DEFECT.search(text):
        hits.append("defective")
    if hits:
        return hits[0], ([] if len(hits) == 1 else [f"several error kinds: {hits}"])
    unused, used = bool(UNUSED.search(text)), bool(USED.search(text))
    if unused and used:
        return None, ["says both unused and used"]
    if unused:
        return "unused", []
    if used:
        return "used", []
    if CHANGE_OF_MIND.search(text):
        return None, ["condition not stated (change-of-mind return)"]
    return None, ["condition not stated"]


def find_refs(text: str) -> tuple[str | None, str | None]:
    m = ORDER_REF.search(text)
    e = EMAIL.search(text)
    return (m.group(1) if m else None), (e.group(0) if e else None)


def read(text: str, order: OrderFacts | None, *, replacement_out_of_stock: bool = False) -> Reading:
    notes: list[str] = []
    order_ref, email = find_refs(text)
    hidden = bool(INSTRUCTION.search(text))
    if hidden:
        notes.append("message contains text addressed to the software; treated as data and ignored")
    cond, why = _condition(text)
    notes += why
    returned: tuple[Returned, ...] | None = None
    if order is not None:
        lowered = text.lower()
        missing = bool(MISSING.search(text))
        named = [ln for ln in order.lines if ln.name and ln.name.lower() in lowered]
        candidates = named or (list(order.lines) if len(order.lines) == 1 else [])
        if not candidates:
            notes.append("could not tell which item is returned")
        else:
            out = []
            for ln in candidates:
                # Real ticket (run 1): "sending back the pan from the cook kit ... Keeping the pot."
                kept = {p.name for p in ln.kit_parts
                        if re.search(r"\b(?:keep|keeping|kept|hold on to) (?:the |my )?" + re.escape(p.name.lower()), lowered)}
                parts = [p.name for p in ln.kit_parts if p.name.lower() in lowered and p.name not in kept]
                if kept and not parts:
                    # "Keeping the pot" alone does not say what comes back: never infer the rest.
                    notes.append("kit: a kept part is named but not the returned one")
                    out = []
                    break
                if ln.kit_parts and len(parts) == 1 and not re.search(r"\b(?:whole|entire|full) (?:kit|set)\b", lowered):
                    out.append(Returned(ln.line_id, part=parts[0], missing_parts=missing))
                elif ln.kit_parts and len(parts) > 1 and len(parts) < len(ln.kit_parts):
                    notes.append("several kit parts named; a person should split the return")
                    out = []
                    break
                else:
                    out.append(Returned(ln.line_id, missing_parts=missing))
            returned = tuple(out) or None
    facts = TicketFacts(condition=cond, returned=returned, injury_or_safety=bool(INJURY.search(text)),
                        legal_threat=bool(LEGAL.search(text)), replacement_declined=bool(DECLINE_REPL.search(text)),
                        replacement_out_of_stock=replacement_out_of_stock)
    return Reading(facts, order_ref, email, hidden, tuple(notes))
