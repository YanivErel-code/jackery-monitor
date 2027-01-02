"""The bridge must go on when nobody takes its log lines, and must not stay frozen.

31 December 2026: the NAS stopped reading the container's log. The bridge stood
still on one log line for 19 hours."""

from __future__ import annotations

import json
import logging
import os
import socket
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
START_BRIDGE = ("import asyncio, bridge; bridge.keychain_get = lambda *a, **k: None; "
                "asyncio.run(bridge.main())")


def _start(code: str, **env) -> subprocess.Popen:
    """A Python program whose log goes into a pipe that nobody reads."""
    return subprocess.Popen([sys.executable, "-c", code], cwd=ROOT, stdout=subprocess.DEVNULL,
                            stderr=subprocess.PIPE, env={**os.environ, **env})


def _ping(port: int, method: str = "ping") -> dict:
    with socket.create_connection(("127.0.0.1", port), timeout=3) as s:
        s.settimeout(3)
        s.sendall((json.dumps({"method": method}) + "\n").encode())
        return json.loads(s.makefile().readline())


def test_the_bridge_answers_though_nobody_reads_its_log(isolated_data):
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    bridge = _start(START_BRIDGE, BRIDGE_HOST="127.0.0.1", BRIDGE_PORT=str(port),
                    JACKERY_EMAIL="", JACKERY_PASSWORD="")
    try:
        until = time.monotonic() + 20
        while True:
            try:
                _ping(port)
                break
            except OSError:
                assert bridge.poll() is None and time.monotonic() < until, "the bridge did not start"
                time.sleep(0.05)
        # Three log lines each, 150 bytes together: far more than a pipe holds.
        for _ in range(1500):
            assert "result" in _ping(port)
        bridge.terminate()
        assert bridge.wait(timeout=10) == 0
    finally:
        bridge.kill()
        bridge.stderr.close()


def test_lines_nobody_takes_are_dropped_and_counted_and_the_rest_arrives():
    import safe_log
    read, write = os.pipe()
    handler = safe_log.DroppingHandler(write, lines=50)
    logger = logging.Logger("unread")
    logger.addHandler(handler)
    for n in range(20_000):
        logger.info("line %d %s", n, "x" * 80)
        if n % 40 == 0 and not handler.drain(0.2):
            break
    assert handler.drain(0.05) is False, "the pipe never filled"
    began = time.monotonic()
    for _ in range(1000):
        logger.info("one of too many")
    assert time.monotonic() - began < 1
    os.set_blocking(read, False)
    got = b""
    until = time.monotonic() + 5
    while handler._queue.unfinished_tasks and time.monotonic() < until:
        try:
            got += os.read(read, 65536)
        except BlockingIOError:
            time.sleep(0.005)
    logger.info("after it")
    assert handler.drain(5)
    got += os.read(read, 65536)
    assert got.startswith(b"line 0 ")
    assert b"log lines were dropped" in got
    assert got.endswith(b"after it\n")


GUARDED = """
import asyncio, sys, time
from loop_guard import LoopGuard
async def main():
    guard = asyncio.create_task(LoopGuard(sys.argv[1], limit_s=0.6, every_s=0.1).run())
    await asyncio.sleep(1.5)            # a loop that runs is left alone
    print("still here", flush=True)
    if sys.argv[2] == "freeze":
        time.sleep(30)                  # a call that does not come back
    guard.cancel()
asyncio.run(main())
"""


def _guarded(report: Path, how: str) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, "-c", GUARDED, str(report), how], cwd=ROOT,
                          capture_output=True, text=True, timeout=20)


def test_a_frozen_loop_ends_the_program_and_says_where_it_stood(tmp_path):
    import loop_guard
    done = _guarded(tmp_path / "freeze.txt", "freeze")
    assert done.returncode == loop_guard.EXIT_CODE
    assert "still here" in done.stdout
    report = (tmp_path / "freeze.txt").read_text()
    assert "stood still for" in report and "in main" in report


def test_a_running_loop_is_left_alone(tmp_path):
    done = _guarded(tmp_path / "freeze.txt", "run")
    assert (done.returncode, done.stdout.strip()) == (0, "still here")
    assert not (tmp_path / "freeze.txt").exists()
