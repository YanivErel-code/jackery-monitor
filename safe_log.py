"""Log lines that can never hold the program up.

A plain log handler waits until its line is taken. On 31 December 2026 the NAS
stopped taking the bridge's lines (its log database was locked), the pipe filled,
and the whole bridge stood still on one log line for 19 hours. Here a line goes
into a queue, and a thread of its own writes it. When nobody takes the lines the
queue fills, further lines are dropped and counted, and the program goes on.
"""

from __future__ import annotations

import atexit
import logging
import os
import queue
import threading
import time

QUEUE_LINES = 2000
EXIT_WAIT_S = 1.0


class DroppingHandler(logging.Handler):
    """Writes straight to the file descriptor: no lock of Python's own streams is
    ever held by a write that does not come back, so the program can also end."""

    def __init__(self, fd: int = 2, lines: int = QUEUE_LINES) -> None:
        super().__init__()
        self._fd = fd
        self._queue: queue.Queue[str] = queue.Queue(maxsize=lines)
        self.dropped = 0
        threading.Thread(target=self._write_all, name="log-writer", daemon=True).start()
        atexit.register(self.drain)

    def emit(self, record: logging.LogRecord) -> None:
        try:
            self._queue.put_nowait(self.format(record))
        except Exception:  # full, or a line that cannot be formatted
            self.dropped += 1

    def _write_all(self) -> None:
        while True:
            line = self._queue.get()
            dropped, self.dropped = self.dropped, 0
            if dropped:
                line = f"({dropped} log lines were dropped: nobody took them)\n{line}"
            data = (line + "\n").encode("utf-8", "replace")
            try:
                while data:
                    data = data[os.write(self._fd, data):]
            except OSError:
                pass
            self._queue.task_done()

    def drain(self, seconds: float = EXIT_WAIT_S) -> bool:
        """Give the last lines a moment to get out. Never waits longer than that."""
        until = time.monotonic() + seconds
        while self._queue.unfinished_tasks and time.monotonic() < until:
            time.sleep(0.01)
        return not self._queue.unfinished_tasks


def install(fmt: str, level: int = logging.INFO) -> None:
    logging.basicConfig(level=level, format=fmt, handlers=[DroppingHandler()])
