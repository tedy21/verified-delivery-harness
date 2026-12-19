"""Are our calls getting through? A process that is up says nothing about that: on 19 Dec no call of a live shift succeeded for
35 minutes, and nothing reported it. Every attempt is counted here; a change of state is logged once, as an ERROR when calls
start to fail and as a WARNING when they work again."""

from __future__ import annotations

import logging
import threading
import time
from collections import deque
from typing import Any

log = logging.getLogger("vdh.health")


class CallHealth:
    def __init__(self, *, window_s: float = 120.0, min_calls: int = 8, bad_share: float = 0.5, clock: Any = time.monotonic) -> None:
        self.window_s, self.min_calls, self.bad_share, self.clock = window_s, min_calls, bad_share, clock
        self._seen: deque[tuple[float, bool]] = deque()
        self._lock = threading.Lock()
        self.failing = False

    def record(self, ok: bool) -> None:
        with self._lock:
            now = self.clock()
            self._seen.append((now, ok))
            while self._seen and self._seen[0][0] < now - self.window_s:
                self._seen.popleft()
            n, bad = len(self._seen), sum(not x for _, x in self._seen)
            was = self.failing
            if n >= self.min_calls:
                # leaving the state needs clearly better numbers than entering it, so that it does not flicker
                self.failing = bad / n >= (self.bad_share / 2 if was else self.bad_share)
            if self.failing != was:
                say = log.error if self.failing else log.warning
                say("WORLD CALLS FAILING" if self.failing else "world calls work again",
                    extra={"failed": bad, "calls": n, "window_s": self.window_s})

    def status(self) -> dict[str, Any]:
        with self._lock:
            n, bad = len(self._seen), sum(not x for _, x in self._seen)
            return {"failing": self.failing, "calls": n, "failed": bad, "window_s": self.window_s}


HEALTH = CallHealth()  # one world per harness process
