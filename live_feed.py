"""Notice when Jackery's cloud keeps answering with an old snapshot.

The cloud can go on returning 200 OK with the last reading it stored while
nothing new arrives from the battery. Receipt times stay fresh, so the
readings look live. `frozen_telemetry` proves such a freeze from the energy
that should have left the battery, which takes over an hour on a large
system. This module notices within minutes that the feed went quiet. It
decides what is shown and which readings are kept; it never commands
anything and does not feed charging decisions.

Two rules, both only while power is flowing (an idle battery is quiet):
- A device that was pushing updates steadily has sent none, and the polled
  snapshot has not changed in any field, for QUIET_S.
- A device whose pushes were not seen (the bridge restarted during the
  freeze) has an unchanged snapshot under a larger load for UNCHANGED_S.

A single message can slip through during a freeze, so a steady device is
live again only after several within a short time. That needs a load: a
battery with little to report, or one whose pushes cannot reach us, is live
again at the first changed snapshot.
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import tempfile
import time
from collections import deque
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import TypedDict

QUIET_S = 300
QUIET_MIN_W = 100.0
UNCHANGED_S = 1200
UNCHANGED_MIN_W = 200.0
# Polls that must have found the same snapshot before it counts as quiet.
MIN_POLLS = 5
# With no poll for this long (paused, signed out, restarting) the silence was
# not observed, so the wait starts over.
MAX_POLL_GAP_S = 180
# This many pushes within this time make a device a steady one.
STEADY_PUSHES, STEADY_WINDOW_S = 20, 600
# This many live events within this time end a freeze on a steady device.
RESUME_EVENTS, RESUME_WINDOW_S = 3, 120
SAVE_INTERVAL_S = 60
MAX_STATE_BYTES, MAX_DEVICES = 256 * 1024, 128
log = logging.getLogger(__name__)


class FeedHealth(TypedDict):
    stuck_since: float | None       # last live reading before the freeze
    # Latest live reading, also within a freeze. None when none was seen: a
    # first poll may already be an old snapshot.
    last_real_ts: float | None


@dataclass
class Feed:
    digest: str
    last_event: float               # latest push or change of the snapshot, or the first poll
    watched_from: float             # start of the unbroken run of polls
    last_poll: float
    polls: int = 1                  # polls since the latest event or gap
    seen_live: bool = False         # `last_event` was a push or a change
    steady: bool = False
    stuck_since: float | None = None
    recent: deque[float] = field(default_factory=lambda: deque(maxlen=STEADY_PUSHES))
    resuming: deque[float] = field(default_factory=lambda: deque(maxlen=RESUME_EVENTS))


_SAVED = ("digest", "last_event", "watched_from", "last_poll", "polls", "seen_live", "steady", "stuck_since")


def _digest(props: dict) -> str:
    return hashlib.sha256(json.dumps(props, sort_keys=True, default=str).encode()).hexdigest()


def _within(times: deque[float], now: float, window_s: float) -> bool:
    return len(times) == times.maxlen and 0 <= now - times[0] <= window_s


class LiveFeedMonitor:
    def __init__(self, *, state_path: Path | None = None) -> None:
        self._feeds: dict[str, Feed] = {}
        self.state_path = state_path
        self._last_saved = float("-inf")
        self._load()

    # ---- observations ----

    def push(self, device_sn: str, now: float) -> bool | None:
        """A reading the battery sent by itself. Returns like `poll`."""
        feed = self._feeds.get(device_sn)
        if feed is None:
            return None             # the first poll supplies the snapshot
        feed.recent.append(now)
        if _within(feed.recent, now, STEADY_WINDOW_S):
            feed.steady = True
        return self._event(feed, now)

    def poll(self, device_sn: str, props: dict, *, power_w: float, now: float,
             listening: bool = True) -> bool | None:
        """A successful reply from the cloud with its whole snapshot. Returns
        True when the feed just got stuck, False when it just came back.
        `listening` is False while our own push connection is down: missing
        pushes then say nothing about the battery."""
        digest = _digest(props)
        feed = self._feeds.get(device_sn)
        if feed is None or now < feed.last_poll - MAX_POLL_GAP_S:   # new, or the clock was set back
            self._feeds[device_sn] = Feed(digest, now, now, now)
            self._save(force=False)
            return None
        if now - feed.last_poll > MAX_POLL_GAP_S:
            feed.watched_from, feed.polls = now, 0
        feed.last_poll = now
        if digest != feed.digest:
            feed.digest = digest
            change = self._event(feed, now, certain=not listening or not power_w >= QUIET_MIN_W)
            feed.polls = 1
            self._save(force=False)
            return change
        feed.polls += 1
        flowing = power_w if math.isfinite(power_w) else 0.0
        if feed.stuck_since is None:
            if flowing < QUIET_MIN_W or not listening:
                feed.steady = False     # silence says nothing until it pushes again
            wait_s, min_w = ((QUIET_S, QUIET_MIN_W) if feed.steady
                             else (UNCHANGED_S, UNCHANGED_MIN_W))
            quiet_s = now - max(feed.last_event, feed.watched_from)
            if flowing >= min_w and quiet_s >= wait_s and feed.polls >= MIN_POLLS:
                feed.stuck_since = feed.last_event
                feed.resuming.clear()
                self._save(force=True)
                return True
        self._save(force=False)
        return None

    def _event(self, feed: Feed, now: float, *, certain: bool = False) -> bool | None:
        feed.last_event, feed.polls, feed.seen_live = now, 0, True
        if feed.stuck_since is None:
            return None
        feed.resuming.append(now)
        if feed.steady and not certain and not _within(feed.resuming, now, RESUME_WINDOW_S):
            return None
        feed.stuck_since = None
        feed.resuming.clear()
        self._save(force=True)
        return False

    def health(self, device_sn: str) -> FeedHealth:
        feed = self._feeds.get(device_sn)
        return {"stuck_since": feed.stuck_since if feed else None,
                "last_real_ts": feed.last_event if feed and feed.seen_live else None}

    def forget(self, device_sn: str | None = None) -> None:
        if device_sn is None:
            self._feeds.clear()
        else:
            self._feeds.pop(device_sn, None)
        self._save(force=True)

    # ---- surviving a restart in the middle of a freeze ----

    def _load(self) -> None:
        if self.state_path is None:
            return
        try:
            if self.state_path.stat().st_size > MAX_STATE_BYTES:
                raise ValueError("feed state exceeds size limit")
            document = json.loads(self.state_path.read_text())
            if document["version"] != 1 or len(document["feeds"]) > MAX_DEVICES:
                raise ValueError("invalid feed state version or device count")
            feeds = {}
            for device_sn, values in document["feeds"].items():
                feed = Feed(**{key: values[key] for key in _SAVED})
                times = [feed.last_event, feed.watched_from, feed.last_poll]
                if feed.stuck_since is not None:
                    times.append(feed.stuck_since)
                if (not isinstance(feed.digest, str) or not isinstance(feed.steady, bool)
                        or not isinstance(feed.seen_live, bool)
                        or isinstance(feed.polls, bool) or not isinstance(feed.polls, int)
                        or any(isinstance(ts, bool) or not isinstance(ts, (int, float))
                               or not math.isfinite(ts) for ts in times)):
                    raise ValueError("invalid feed record")
                feeds[device_sn] = feed
            self._feeds = feeds
        except FileNotFoundError:
            return
        except (OSError, ValueError, TypeError, KeyError, AttributeError) as error:
            log.warning("Feed state unavailable, starting over (%s)", type(error).__name__)

    def flush(self) -> None:
        self._save(force=True)

    def _save(self, *, force: bool) -> None:
        if self.state_path is None or (not force and time.monotonic() - self._last_saved < SAVE_INTERVAL_S):
            return
        self._last_saved = time.monotonic()
        temporary = None
        try:
            self.state_path.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(mode="w", dir=self.state_path.parent,
                                             prefix=self.state_path.name + ".", delete=False) as stream:
                temporary = Path(stream.name)
                json.dump({"version": 1, "feeds": {
                    device_sn: {key: value for key, value in asdict(feed).items() if key in _SAVED}
                    for device_sn, feed in self._feeds.items()}}, stream, allow_nan=False)
            os.replace(temporary, self.state_path)
        except (OSError, ValueError, TypeError) as error:
            log.warning("Feed state could not be saved (%s)", type(error).__name__)
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
