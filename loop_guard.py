"""Ends the program when its event loop stands still, so that Docker starts it anew.

Everything the bridge does runs in one event loop. If one call in it never comes
back, the process looks alive and does nothing, and Docker leaves it like that:
"unhealthy" alone restarts nothing. A thread beside the loop notices, writes down
where the program stood, and ends it.
"""

from __future__ import annotations

import asyncio
import faulthandler
import logging
import os
import threading
import time
from collections.abc import Callable

log = logging.getLogger("loop_guard")

LIMIT_S = 180.0
EVERY_S = 5.0
EXIT_CODE = 75


class LoopGuard:
    def __init__(self, report_path: str, *, limit_s: float = LIMIT_S, every_s: float = EVERY_S,
                 end: Callable[[int], None] = os._exit) -> None:
        self.report_path = report_path
        self.limit_s, self.every_s, self._end = limit_s, every_s, end
        self._beat = time.monotonic()
        self._over = threading.Event()

    async def run(self) -> None:
        """Lives in the loop it guards. The watching ends with it."""
        self._beat = time.monotonic()
        threading.Thread(target=self._watch, name="loop-guard", daemon=True).start()
        try:
            while True:
                self._beat = time.monotonic()
                await asyncio.sleep(self.every_s)
        finally:
            self._over.set()

    def _watch(self) -> None:
        looked = time.monotonic()
        while not self._over.wait(self.every_s):
            now = time.monotonic()
            if now - looked > self.every_s + self.limit_s / 2:
                self._beat = now  # this thread stood still too: the computer slept, not the loop
            looked = now
            if now - self._beat > self.limit_s:
                self._report(now - self._beat)
                self._end(EXIT_CODE)
                return

    def _report(self, still_s: float) -> None:
        log.error("the event loop has stood still for %.0f s; ending so that it is started anew", still_s)
        try:
            with open(self.report_path, "w", encoding="utf-8") as f:
                f.write(f"{time.strftime('%Y-%m-%dT%H:%M:%S%z')} stood still for {still_s:.0f} s at:\n")
                f.flush()
                faulthandler.dump_traceback(file=f, all_threads=True)
        except OSError:
            pass
