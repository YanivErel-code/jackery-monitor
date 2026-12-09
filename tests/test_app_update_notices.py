"""'Update available' for the iPhone app (app_update.Notices): which phones
are told, once per build (and once per rollback), what a failed try counts
for, and what goes to Apple."""

from __future__ import annotations

import functools
import importlib
import json
import logging

import httpx
import pytest
from Crypto.PublicKey import ECC

import apns
import app_update
from tests import update_data as ud

PUBLIC = "https://jackery.example.com"
PEM = ECC.generate(curve="P-256").export_key(format="PEM", use_pkcs8=True)
ALEX = "0f8fad5b-d9cb-469f-a165-70867728950e"
SAM = "9a1b2c3d-0000-4000-8000-000000000002"
KAI = "7c7c7c7c-0000-4000-8000-000000000003"
TOKEN_A, TOKEN_S, TOKEN_K = "a1" * 32, "5a" * 32, "4b" * 32


class Pusher:
    """Stands in for apns.send_alert_to: what it was asked, answering
    `answer` (None: delivered)."""

    def __init__(self):
        self.calls: list[tuple] = []
        self.answer: str | Exception | None = None

    async def __call__(self, install_id, title, message, **kw):
        self.calls.append((install_id, title, message, kw))
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer


def allow_production(state: str = "allowed", reason: str | None = None) -> None:
    """What apns.check_production keeps once Apple has answered."""
    apns._write(apns._production_file(), {"key_id": "KEY1234567", "state": state,
                                          "reason": reason, "checked_at": 1.0})


class Home:
    """A monitor with a push key, a published build, and phones."""

    def __init__(self, builds):
        self.builds, self.pusher = builds, Pusher()
        apns.save_key("TEAM123456", "KEY1234567", ud.BUNDLE, PEM)
        allow_production()
        self.notices = self.start()

    def start(self) -> app_update.Notices:
        """A fresh one on the same data: what a restart is."""
        self.notices = app_update.Notices(pusher=self.pusher)
        return self.notices

    def phone(self, iid, build, *, name, token=TOKEN_A, version="1.0"):
        apns.register_device(iid, {"name": name, **({"push_token": token} if token else {})})
        if build is not None:
            apns.note_build(iid, version, build)

    async def round(self) -> list[str]:
        return await self.notices.round()

    def told(self) -> list[tuple]:
        return [(iid, title, message) for iid, title, message, _ in self.pusher.calls]


@pytest.fixture()
def home(isolated_data, monkeypatch):
    monkeypatch.setenv("JACKERY_PUBLIC_URL", PUBLIC)
    monkeypatch.setenv("JACKERY_BUILDS_DIR", str(isolated_data / "app-builds"))
    import crypto_util
    importlib.reload(crypto_util)
    h = Home(isolated_data / "app-builds")
    ud.publish(h.builds, signing="ad-hoc")
    return h


async def test_a_phone_that_is_behind_is_told_once_per_build(home, caplog):
    caplog.set_level(logging.INFO, logger="app_update")
    home.phone(ALEX, ud.OLDER, name="Alex's iPhone")
    assert await home.round() == [ALEX]
    iid, title, message, kw = home.pusher.calls[0]
    assert (iid, title, message) == (ALEX, "Update available", "A new version of Jackery is ready.")
    assert kw == {"kind": "update", "page": "settings"}
    assert apns.devices()[ALEX]["update_said"] == ud.BUILD
    assert await home.round() == [] and len(home.pusher.calls) == 1
    assert "update notice for Jackery 1.1 (202612081530): told Alex's iPhone" in caplog.text


@pytest.mark.parametrize("phone", [
    dict(build=ud.BUILD),                                  # up to date
    dict(build=ud.NEWER),                                  # a newer dev build
    dict(build=None),                                      # an older app: never said
    dict(build=ud.OLDER, token=None),                      # no push token
])
async def test_who_is_not_told(home, phone):
    kw = dict(phone)
    build = kw.pop("build")
    home.phone(ALEX, build, name="Alex's iPhone", **kw)
    assert await home.round() == [] and home.pusher.calls == []
    assert home.notices._failed == {}                       # nothing counted as a try either
    assert "update_said" not in apns.devices()[ALEX]


async def test_only_the_phones_behind_and_taking_alerts_are_told(home):
    home.phone(ALEX, ud.OLDER, name="Alex's iPhone")
    home.phone(SAM, ud.OLDER, name="Sam's iPhone", token=None)
    home.phone(KAI, "7", name="Kai's iPhone", token=TOKEN_K)          # a cable install
    assert sorted(await home.round()) == [ALEX, KAI]
    assert sorted(i for i, *_ in home.told()) == [ALEX, KAI]


@pytest.mark.parametrize("break_it", ["no_public_address", "mismatch", "no_build"])
async def test_nothing_is_said_unless_the_build_is_offered(home, monkeypatch, break_it):
    home.phone(ALEX, ud.OLDER, name="Alex's iPhone")
    if break_it == "no_public_address":
        monkeypatch.setenv("JACKERY_PUBLIC_URL", "http://jackery.example.com")
    elif break_it == "mismatch":
        (home.builds / ud.BUILD / "Jackery.ipa").write_bytes(b"tampered")
    else:
        (home.builds / "current.json").unlink()
    assert app_update.state().problem == break_it
    assert await home.round() == [] and home.pusher.calls == []


async def test_not_told_again_after_a_restart_and_told_of_the_next_build(home):
    home.phone(ALEX, ud.OLDER, name="Alex's iPhone")
    await home.round()
    home.start()                                              # a restart
    assert await home.round() == [] and len(home.pusher.calls) == 1
    ud.publish(home.builds, ud.NEWER, version="1.2", signing="ad-hoc")
    assert await home.round() == [ALEX]
    assert apns.devices()[ALEX]["update_said"] == ud.NEWER
    # The phone installs it and says so: nothing more to tell.
    apns.note_build(ALEX, "1.2", ud.NEWER)
    assert await home.round() == []


async def test_a_rollback_target_hears_its_own_words(home):
    ud.publish(home.builds, ud.NEWER, version="1.2", signing="ad-hoc")
    home.phone(ALEX, ud.NEWER, name="Alex's iPhone", version="1.2")
    home.phone(SAM, ud.OLDER, name="Sam's iPhone", token=TOKEN_S)
    await home.round()                                          # Sam told about 1.2
    assert apns.devices()[ALEX].get("update_said") is None      # Alex has it
    home.pusher.calls.clear()
    ud.point(home.builds, ud.BUILD, rollback_from=ud.NEWER)     # publish.sh --rollback
    assert sorted(await home.round()) == [ALEX, SAM]
    assert sorted(home.told()) == [
        (ALEX, "Update available",
         "Jackery is going back to an earlier version. Open Jackery to install it."),
        (SAM, "Update available", "A new version of Jackery is ready.")]


async def test_a_rollback_is_news_to_a_phone_once_told_of_the_build_it_goes_back_to(home):
    """Told of 1.1, then 1.2 installed from the card before any round told
    of it. Going back from 1.2 to 1.1 is still news: the notice is keyed by
    what was offered, not only by the build."""
    home.phone(ALEX, ud.OLDER, name="Alex's iPhone")
    assert await home.round() == [ALEX]                         # told of 1.1
    ud.publish(home.builds, ud.NEWER, version="1.2", signing="ad-hoc")
    apns.note_build(ALEX, "1.2", ud.NEWER)                      # installed 1.2
    assert await home.round() == []                             # up to date
    home.pusher.calls.clear()
    ud.point(home.builds, ud.BUILD, rollback_from=ud.NEWER)
    assert await home.round() == [ALEX]
    assert home.told() == [(ALEX, "Update available", app_update.ROLLBACK_BODY)]
    home.start()
    assert await home.round() == [] and len(home.pusher.calls) == 1
    later = "202612101200"
    ud.publish(home.builds, later, version="1.3", signing="ad-hoc")
    assert await home.round() == [ALEX]
    assert home.told()[-1] == (ALEX, "Update available", "A new version of Jackery is ready.")


async def test_failed_tries_at_a_rollback_are_counted_apart(home):
    home.phone(ALEX, ud.OLDER, name="Alex's iPhone")
    home.pusher.answer = "TooManyRequests"
    for _ in range(4):
        await home.round()
    assert len(home.pusher.calls) == 3
    ud.publish(home.builds, ud.NEWER, version="1.2", signing="ad-hoc")
    apns.note_build(ALEX, "1.2", ud.NEWER)
    ud.point(home.builds, ud.BUILD, rollback_from=ud.NEWER)
    home.pusher.answer = None
    assert await home.round() == [ALEX]
    assert home.told()[-1][2] == app_update.ROLLBACK_BODY


async def test_three_failed_tries_per_build_then_no_more(home, caplog):
    caplog.set_level(logging.INFO, logger="app_update")
    home.phone(ALEX, ud.OLDER, name="Alex's iPhone")
    home.pusher.answer = "Could not reach Apple: ConnectError"
    for _ in range(5):
        assert await home.round() == []
    assert len(home.pusher.calls) == 3
    assert ("update notice for Jackery 1.1 (202612081530): not delivered to Alex's iPhone "
            "(Could not reach Apple: ConnectError)") in caplog.text
    assert "update_said" not in apns.devices()[ALEX]
    home.pusher.answer = RuntimeError("bug")                     # a pusher that raises
    ud.publish(home.builds, ud.NEWER, version="1.2", signing="ad-hoc")
    for _ in range(4):
        await home.round()
    assert len(home.pusher.calls) == 6
    home.pusher.answer = None
    home.start()                                                 # a new process tries again
    assert await home.round() == [ALEX]


async def test_without_a_key_nothing_is_tried(home):
    home.phone(ALEX, ud.OLDER, name="Alex's iPhone")
    apns.remove_key()
    assert await home.round() == [] and home.pusher.calls == []


async def test_a_round_that_fails_does_not_end_the_task(home, monkeypatch):
    calls = []

    async def round_():
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("bug")
        raise SystemExit                                          # out of the loop

    async def no_wait(_):
        return None

    monkeypatch.setattr(home.notices, "round", round_)
    monkeypatch.setattr(app_update.asyncio, "sleep", no_wait)
    with pytest.raises(SystemExit):
        await home.notices.run()
    assert len(calls) == 2


async def test_through_apple_it_is_an_alert_to_that_phone_only(home):
    """The real apns.send_alert_to behind it: kind update, page settings,
    to that phone's token only."""
    home.phone(ALEX, ud.OLDER, name="Alex's iPhone")
    home.phone(SAM, ud.BUILD, name="Sam's iPhone", token=TOKEN_S)
    home.phone(KAI, ud.OLDER, name="Kai's iPhone", token=TOKEN_K)
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200)

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    home.notices._push = functools.partial(apns.send_alert_to, client=client)
    async with client:
        assert sorted(await home.round()) == [ALEX, KAI]
    assert sorted(r.url.path for r in seen) == sorted([f"/3/device/{TOKEN_A}", f"/3/device/{TOKEN_K}"])
    request = next(r for r in seen if r.url.path.endswith(TOKEN_A))
    assert request.url.host == "api.push.apple.com"
    assert request.headers["apns-push-type"] == "alert"
    assert request.headers["apns-collapse-id"] == "update"
    assert json.loads(request.content) == {
        "aps": {"alert": {"title": "Update available", "body": "A new version of Jackery is ready."},
                "thread-id": "update", "sound": "default", "interruption-level": "active"},
        "page": "settings", "kind": "update"}


async def test_send_alert_to_a_phone_without_a_token_sends_nothing(home):
    home.phone(ALEX, ud.OLDER, name="Alex's iPhone", token=None)
    client = httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(200)))
    async with client:
        said = await apns.send_alert_to(ALEX, "t", "m", client=client)
    assert said == "No phone is registered. Open the Jackery app and allow notifications."


def test_note_build_takes_only_sound_values_and_writes_only_on_change(home):
    home.phone(ALEX, None, name="Alex's iPhone")
    for build in (None, "", "abc", "1.0", "123456789012345", 7):
        apns.note_build(ALEX, "1.0", build)
    assert "app_build" not in apns.devices()[ALEX]
    apns.note_build(ALEX, "1 0", "7")
    assert (apns.devices()[ALEX].get("app_version"), apns.devices()[ALEX]["app_build"]) == (None, "7")
    apns.note_build("no-such-phone", "1.0", "7")
    assert "no-such-phone" not in apns.devices()


def test_note_build_never_raises(home, monkeypatch, caplog):
    home.phone(ALEX, None, name="Alex's iPhone")

    def broken(_):
        raise OSError("disk full")

    monkeypatch.setattr(apns, "_save_devices", broken)
    apns.note_build(ALEX, "1.0", "7")
    assert "could not note a phone's app build: OSError" in caplog.text


def test_the_token_says_which_phone(home):
    a = apns.issue_api_token(ALEX)
    s = apns.issue_api_token(SAM)
    assert apns.install_for_api_token(a) == ALEX and apns.install_for_api_token(s) == SAM
    for bad in (None, "", "nope", a + "x"):
        assert apns.install_for_api_token(bad) is None
        assert apns.verify_api_token(bad) is False
    assert apns.verify_api_token(a) is True
    apns.remove_device(ALEX)
    assert apns.install_for_api_token(a) is None
