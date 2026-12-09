"""Production push for the updater: whether Apple takes the monitor's key
for production (apns.check_production), the push_refused gate that holds a
production build back until it does, and when the check runs
(app_update.Notices)."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import threading

import httpx
import pytest

import apns
import app_update
from tests import update_data as ud
from tests.test_app_update import (
    ALEX,
    NOW,
    PEM,
    modules,
    site,
)

TEAM, KEY_ID, OTHER_KEY = "TEAM123456", "KEY1234567", "KEY7654321"
SANDBOX, PRODUCTION = "api.sandbox.push.apple.com", "api.push.apple.com"
BDT = httpx.Response(400, json={"reason": "BadDeviceToken"})
TOKEN_A = "a1" * 32


def apple(*answers):
    """A stand-in for Apple: the requests made, and a client answering each
    in turn (a Response, or an exception to raise)."""
    seen: list[httpx.Request] = []
    queue = list(answers)

    def handle(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        answer = queue.pop(0) if queue else BDT
        if isinstance(answer, Exception):
            raise answer
        return answer

    return seen, httpx.AsyncClient(transport=httpx.MockTransport(handle))


@pytest.fixture()
def keyed(isolated_data):
    import importlib

    import crypto_util
    importlib.reload(crypto_util)
    apns._provider_token = None
    apns.save_key(TEAM, KEY_ID, ud.BUNDLE, PEM)
    return isolated_data


def answer(state: str, reason: str | None = None, key_id: str = KEY_ID) -> None:
    apns._write(apns._production_file(), {"key_id": key_id, "state": state, "reason": reason,
                                          "checked_at": NOW})


# ---------------------------------------------------------------------------
# apns.check_production
# ---------------------------------------------------------------------------
async def test_bad_device_token_on_production_means_allowed(keyed, caplog):
    caplog.set_level(logging.DEBUG)
    seen, client = apple(BDT, BDT)
    async with client:
        assert await apns.check_production(client=client, now=NOW) == ("allowed", None)
    assert [r.url.host for r in seen] == [SANDBOX, PRODUCTION]
    for request in seen:
        assert request.url.path == f"/3/device/{apns.PRODUCTION_PROBE_TOKEN}"
        assert request.headers["apns-push-type"] == "background"
        assert request.headers["apns-priority"] == "5"
        assert request.headers["apns-topic"] == ud.BUNDLE
        assert json.loads(request.content) == {"aps": {"content-available": 1}}
    assert apns.PRODUCTION_PROBE_TOKEN == hashlib.sha256(b"jackery/production-check").hexdigest()
    assert apns.production_push() == {"state": "allowed", "reason": None, "checked_at": NOW}
    lines = [r.getMessage() for r in caplog.records if r.name == "apns"]
    assert lines == ["production push: allowed"]
    assert "PRIVATE" not in caplog.text


@pytest.mark.parametrize("production,reason", [
    (httpx.Response(403, json={"reason": "InvalidProviderToken"}), "InvalidProviderToken"),
    (httpx.Response(403, json={"reason": "BadEnvironmentKeyInToken"}), "BadEnvironmentKeyInToken"),
    (httpx.Response(403, json={}), "HTTP 403"),
    (httpx.Response(400, json={"reason": "TopicDisallowed"}), "TopicDisallowed"),
    (httpx.Response(400, json={"reason": "BadTopic"}), "BadTopic"),
])
async def test_a_key_the_sandbox_takes_and_production_refuses_is_refused(keyed, caplog,
                                                                         production, reason):
    caplog.set_level(logging.INFO, logger="apns")
    seen, client = apple(BDT, production)
    async with client:
        assert await apns.check_production(client=client, now=NOW) == ("refused", reason)
    assert apns.production_push() == {"state": "refused", "reason": reason, "checked_at": NOW}
    assert f"production push: refused ({reason})" in caplog.text


async def test_a_key_both_hosts_refuse_is_refused_as_a_bad_key(keyed):
    no = httpx.Response(403, json={"reason": "InvalidProviderToken"})
    seen, client = apple(no, no)
    async with client:
        assert await apns.check_production(client=client, now=NOW) == (
            "refused", "the key is refused on both hosts")


async def test_an_expired_signed_token_is_signed_again_once(keyed):
    expired = httpx.Response(403, json={"reason": "ExpiredProviderToken"})
    seen, client = apple(BDT, expired, BDT, BDT)
    async with client:
        assert await apns.check_production(client=client, now=NOW) == ("allowed", None)
    assert len(seen) == 4
    signed = [r.headers["authorization"] for r in seen]
    assert signed[0] == signed[1] and signed[2] == signed[3] and signed[1] != signed[2]
    seen, client = apple(expired, expired, expired, expired)
    async with client:
        assert await apns.check_production(client=client, now=NOW + 1) == (
            "refused", "the key is refused on both hosts")
    assert len(seen) == 4


@pytest.mark.parametrize("answers,said", [
    ((httpx.ConnectError("no route"), httpx.ConnectError("no route")), "unknown (ConnectError)"),
    ((BDT, httpx.ReadTimeout("slow")), "unknown (ReadTimeout)"),
    ((httpx.ConnectError("no route"), httpx.Response(403, json={"reason": "Forbidden"})),
     "unknown (ConnectError)"),
    ((BDT, httpx.Response(500, json={"reason": "InternalServerError"})),
     "unknown (InternalServerError)"),
    ((BDT, httpx.Response(200)), "unknown (no answer)"),
    ((httpx.Response(429, json={"reason": "TooManyRequests"}),
      httpx.Response(403, json={"reason": "InvalidProviderToken"})), "unknown (InvalidProviderToken)"),
])
async def test_anything_else_is_unknown(keyed, caplog, answers, said):
    caplog.set_level(logging.INFO, logger="apns")
    seen, client = apple(*answers)
    async with client:
        assert await apns.check_production(client=client, now=NOW) == ("unknown", None)
    assert apns.production_push() == {"state": "unknown", "reason": None, "checked_at": NOW}
    assert f"production push: {said}" in caplog.text


async def test_the_check_never_raises_and_never_waits_long(keyed, monkeypatch):
    async def hang(request):
        await asyncio.sleep(5)

    monkeypatch.setattr(apns, "PRODUCTION_CHECK_TIMEOUT_S", 0.05)
    async with httpx.AsyncClient(transport=httpx.MockTransport(hang)) as slow:
        assert await apns.check_production(client=slow, now=NOW) == ("unknown", None)

    async def broken(*a, **kw):
        raise RuntimeError("bug")

    monkeypatch.setattr(apns, "_check_production", broken)
    assert await apns.check_production(now=NOW) == ("unknown", None)


async def test_an_unreadable_key_is_unknown_and_asks_nothing(keyed):
    (keyed / ".key").write_bytes(b"\0" * 32)        # a new at-rest key: the stored one won't open
    seen, client = apple()
    async with client:
        assert await apns.check_production(client=client, now=NOW) == ("unknown", None)
    assert seen == []


async def test_no_key_is_no_key_and_nothing_is_sent(isolated_data):
    seen, client = apple()
    async with client:
        assert await apns.check_production(client=client) == ("no_key", None)
    assert seen == [] and apns.production_push() == {"state": "no_key", "reason": None,
                                                     "checked_at": None}


async def test_the_check_touches_no_phone(keyed, caplog):
    """Never through _send_to_all: nothing stored or dropped, whatever Apple
    says about the made-up token."""
    caplog.set_level(logging.DEBUG)
    apns.register_device(ALEX, {"name": "Alex's iPhone", "push_token": TOKEN_A})
    before = apns.devices()
    gone = httpx.Response(410, json={"reason": "Unregistered"})
    seen, client = apple(gone, gone)
    async with client:
        await apns.check_production(client=client, now=NOW)
    assert apns.devices() == before
    assert all(r.url.path.endswith(apns.PRODUCTION_PROBE_TOKEN) for r in seen)
    assert "dropping" not in caplog.text and TOKEN_A not in caplog.text
    ours = " ".join(r.getMessage() for r in caplog.records if r.name == "apns")
    assert apns.PRODUCTION_PROBE_TOKEN not in ours


def test_an_answer_for_another_key_counts_as_unknown(keyed):
    answer("allowed")
    assert apns.production_push()["state"] == "allowed"
    answer("allowed", key_id=OTHER_KEY)
    assert apns.production_push() == {"state": "unknown", "reason": None, "checked_at": None}
    answer("maybe")
    assert apns.production_push()["state"] == "unknown"
    answer("allowed")
    # Saving a key (even the same one again) or removing it forgets the answer.
    apns.save_key(TEAM, KEY_ID, ud.BUNDLE, PEM)
    assert apns.production_push() == {"state": "unknown", "reason": None, "checked_at": None}
    answer("allowed")
    apns.remove_key()
    assert apns.production_push()["state"] == "no_key"
    assert not (keyed / "apns-production.json").exists()


def test_a_damaged_answer_file_reads_safely(keyed):
    (keyed / "apns-production.json").write_text(json.dumps(
        {"key_id": KEY_ID, "state": "refused", "reason": 7, "checked_at": True}))
    assert apns.production_push() == {"state": "refused", "reason": None, "checked_at": None}
    (keyed / "apns-production.json").write_text("not json")
    assert apns.production_push()["state"] == "unknown"


# ---------------------------------------------------------------------------
# The gate: a production-push build is offered only once Apple took the key
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("state", ["unknown", "refused"])
def test_a_production_build_is_held_until_apple_takes_the_key(site, state):
    apns.save_key(TEAM, KEY_ID, ud.BUNDLE, PEM)
    site.publish(signing="ad-hoc")
    if state == "refused":
        answer("refused", "BadEnvironmentKeyInToken")
    alex = site.phone()
    r = site.check(alex, ud.OLDER)
    assert (r.json()["available"], r.json()["problem"]) == (False, "push_refused")
    assert r.json()["published"]["signing"] == "ad-hoc"                     # still said
    r = site.anon.post("/api/app/update", headers=alex, json={})
    assert (r.status_code, r.json()) == (409, {"detail": "push_refused"})
    # The dashboard's own link still installs it: its owner chose to.
    link = site.link()
    assert site.get(link["page_url"].split("example.com", 1)[1]).status_code == 200
    assert app_update.status()["production_push"] == state
    # Apple takes it: offered.
    answer("allowed")
    r = site.check(alex, ud.OLDER)
    assert (r.json()["available"], r.json()["problem"]) == (True, "none")
    assert site.anon.post("/api/app/update", headers=alex, json={}).status_code == 200


def test_a_development_build_is_not_held(site):
    apns.save_key(TEAM, KEY_ID, ud.BUNDLE, PEM)
    site.publish(signing="development")
    answer("refused", "InvalidProviderToken")
    assert app_update.state().problem == "none"


def test_without_a_key_nothing_is_held(site):
    site.publish(signing="ad-hoc")
    assert apns.production_push()["state"] == "no_key"
    assert app_update.state().problem == "none"


async def test_nothing_is_said_while_the_build_is_held(keyed, monkeypatch):
    monkeypatch.setenv("JACKERY_PUBLIC_URL", "https://jackery.example.com")
    monkeypatch.setenv("JACKERY_BUILDS_DIR", str(keyed / "app-builds"))
    ud.publish(keyed / "app-builds", signing="ad-hoc")
    apns.register_device(ALEX, {"name": "Alex's iPhone", "push_token": TOKEN_A})
    apns.note_build(ALEX, "1.0", ud.OLDER)
    said = []

    async def pusher(*a, **kw):
        said.append(a)

    notices = app_update.Notices(pusher=pusher)
    assert await notices.round() == [] and said == []
    answer("allowed")
    assert await notices.round() == [ALEX]


# ---------------------------------------------------------------------------
# When the check runs
# ---------------------------------------------------------------------------
class Clock:
    def __init__(self, t: float):
        self.t = t

    def __call__(self) -> float:
        return self.t


async def test_when_the_check_runs(keyed):
    """At startup; again after a key is saved; every 10 minutes while
    Apple's answer is unknown; never while it is known."""
    clock, asked = Clock(NOW), []

    async def checker(now=None):
        asked.append(now)
        answer("unknown" if len(asked) <= 2 else "allowed")
        return "unknown", None

    notices = app_update.Notices(checker=checker, clock=clock)
    await notices.production_round()
    assert asked == [NOW]
    clock.t += app_update.RECHECK_S - 1
    await notices.production_round()
    assert asked == [NOW]
    clock.t += 1
    await notices.production_round()
    assert asked == [NOW, NOW + app_update.RECHECK_S]
    clock.t += app_update.RECHECK_S
    await notices.production_round()
    assert len(asked) == 3 and apns.production_push()["state"] == "allowed"
    clock.t += 10 * app_update.RECHECK_S
    await notices.production_round()
    assert len(asked) == 3                                   # known: not asked again
    notices.key_changed()
    await notices.production_round()
    assert len(asked) == 4                                   # a new key: asked at once


async def test_without_a_key_the_check_asks_nothing(isolated_data):
    asked = []

    async def checker(now=None):
        asked.append(now)

    notices = app_update.Notices(checker=checker)
    await notices.production_round()
    await notices.check_now()
    assert asked == []


async def test_the_task_checks_then_tells_and_a_saved_key_wakes_it(keyed, monkeypatch):
    """run(): the check, then the round, then a wait that a key saved on
    another thread (the key route runs in the thread pool) cuts short."""
    monkeypatch.setattr(app_update, "ROUND_S", 30)
    steps = []

    async def checker(now=None):
        steps.append("check")
        answer("allowed")

    notices = app_update.Notices(checker=checker)

    async def round_():
        steps.append("round")
        return []

    monkeypatch.setattr(notices, "round", round_)
    task = asyncio.create_task(notices.run())
    for _ in range(100):
        await asyncio.sleep(0.01)
        if steps == ["check", "round"]:
            break
    assert steps == ["check", "round"]
    saver = threading.Thread(target=notices.key_changed)
    saver.start()
    saver.join()
    for _ in range(100):
        await asyncio.sleep(0.01)
        if len(steps) == 4:
            break
    task.cancel()
    assert steps == ["check", "round", "check", "round"]


def test_a_key_changed_with_no_task_running_is_checked_at_its_start(keyed):
    notices = app_update.Notices()
    notices.key_changed()                      # no loop yet: nothing to wake, nothing raised
    assert notices._checked_once is False
