"""The iPhone app's self-updater, the monitor's side (app_update.py and its
routes): what is published and whether a phone is behind it, the install
links and their tokens, the three public routes with their headers, caps
and limits, how iOS's download of a link goes, what is logged, and
`python -m app_update status` for publish.sh."""

from __future__ import annotations

import asyncio
import base64
import functools
import hashlib
import importlib
import json
import logging
import os
import plistlib
import string
import struct
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import unquote
from zoneinfo import ZoneInfo

import pytest
from Crypto.PublicKey import ECC
from fastapi import FastAPI
from fastapi.testclient import TestClient

import api_auth
import apns
import app_update
from tests import update_data as ud

ROOT = Path(__file__).resolve().parent.parent
NOW = ud.PUBLISHED_AT + 60.0              # Tue Dec 8 2026, 7:31 AM PST
PUBLIC = "https://jackery.example.com"
ALEX = "0f8fad5b-d9cb-469f-a165-70867728950e"
SAM = "9a1b2c3d-0000-4000-8000-000000000002"
NOT_FOUND = {"detail": "Not Found"}
PEM = ECC.generate(curve="P-256").export_key(format="PEM", use_pkcs8=True)
PACIFIC = ZoneInfo("America/Los_Angeles")


# ---------------------------------------------------------------------------
# The monitor, a published build and the phones
# ---------------------------------------------------------------------------
class Clock:
    def __init__(self, t: float):
        self.t = t

    def __call__(self) -> float:
        return self.t


def make_app(clock: Clock) -> FastAPI:
    """The updater as server.py wires it: the sign-in gate with the link
    routes public, and the router."""
    app = FastAPI()
    api_auth.install(app, ROOT / "web", extra_public_prefixes=(app_update.UPDATE_LINKS,))
    links = app.state.update_links = app_update.Links(clock=clock)
    app.include_router(app_update.router(links))
    return app


class Site:
    def __init__(self, c: TestClient, clock: Clock, builds: Path):
        self.c, self.clock, self.builds = c, clock, builds
        self.anon = TestClient(c.app, follow_redirects=False)     # nothing but the link
        self.links: app_update.Links = c.app.state.update_links

    def phone(self, install: str = ALEX, *, name: str = "Alex's iPhone", **record) -> dict:
        token = apns.issue_api_token(install)
        apns.register_device(install, {"name": name, **record})
        return {"Authorization": f"Bearer {token}"}

    def publish(self, build: str = ud.BUILD, **kw) -> Path:
        return ud.publish(self.builds, build, **kw)

    def check(self, headers: dict | None, build: str, version: str | None = "1.0"):
        q = f"build={build}" + (f"&version={version}" if version is not None else "")
        client = self.anon if headers is not None else self.c
        return client.get(f"/api/app/update?{q}", headers=headers)

    def link(self, headers: dict | None = None) -> dict:
        r = (self.anon.post("/api/app/update", headers=headers, json={}) if headers
             else self.c.post("/api/update/link"))
        assert r.status_code == 200, r.text
        return r.json()

    def manifest(self, token: str) -> dict:
        r = self.anon.get(f"/api/app/update/{token}/manifest.plist")
        assert r.status_code == 200, r.text
        return plistlib.loads(r.content)

    def ipa_token(self, token: str) -> str:
        return token_of(self.manifest(token)["items"][0]["assets"][0]["url"])

    def get(self, path: str, **kw):
        return self.anon.get(path, **kw)

    def head(self, path: str, **kw):
        return self.anon.head(path, **kw)


def token_of(url: str) -> str:
    """The token in an install URL (…/api/app/update/<token>/…)."""
    return url.split("/api/app/update/", 1)[1].split("/", 1)[0]


@pytest.fixture()
def modules(isolated_data, monkeypatch) -> Path:
    monkeypatch.setenv("JACKERY_PUBLIC_URL", PUBLIC)
    monkeypatch.setenv("JACKERY_BUILDS_DIR", str(isolated_data / "app-builds"))
    import auth
    import crypto_util
    importlib.reload(crypto_util)
    importlib.reload(auth)
    monkeypatch.setattr(app_update, "_zone", lambda: PACIFIC)
    return isolated_data


@pytest.fixture()
def site(modules):
    clock = Clock(NOW)
    with TestClient(make_app(clock)) as c:
        r = c.post("/api/auth/setup", json={"username": "admin", "password": "smokesmokesmoke"})
        assert r.status_code == 200, r.text
        yield Site(c, clock, modules / "app-builds")


@pytest.fixture()
def builds(modules) -> Path:
    """Only the folder: app_update's own functions, no app."""
    return modules / "app-builds"


def problem() -> str:
    return app_update.state().problem


# ---------------------------------------------------------------------------
# What is published
# ---------------------------------------------------------------------------
def test_a_published_build_is_served_with_its_description(builds):
    ud.publish(builds)
    st = app_update.state()
    assert (st.problem, st.serving, st.rollback_from) == ("none", ud.BUILD, None)
    ipa = ud.fake_ipa()
    assert st.published() == {"version": "1.1", "build": ud.BUILD, "notes": ud.NOTES,
                              "size": len(ipa), "published_at": float(ud.PUBLISHED_AT),
                              "signing": "development", "works_until": float(ud.WORKS_UNTIL)}
    assert list(st.published()) == ["version", "build", "notes", "size", "published_at",
                                    "signing", "works_until"]
    assert st.build.bundle_id == ud.BUNDLE
    assert app_update.summary() == {"published": st.published(), "rollback_from": None,
                                    "problem": "none"}


def test_nothing_published(builds):
    assert problem() == "no_build"                      # no folder at all
    builds.mkdir()
    assert problem() == "no_build"                      # a folder, no current.json
    ud.publish(builds, current=False)                   # a build nobody points at
    assert problem() == "no_build"
    assert app_update.summary() == {"published": None, "rollback_from": None,
                                    "problem": "no_build"}


@pytest.mark.parametrize("current", [
    b"not json", b"[]", b'{"schema": 2, "build": "202612081530"}',
    b'{"schema": true, "build": "202612081530"}',
    b'{"schema": 1, "build": "../202612081530"}', b'{"schema": 1, "build": "../../etc"}',
    b'{"schema": 1, "build": "2026120815"}', b'{"schema": 1, "build": 202612081530}',
    "{\"schema\": 1, \"build\": \"٢٠٢٦١٢٠٨١٥٣٠\"}".encode(),
    b'{"schema": 1, "build": "202612081530", "rollback_from": "202612071200"}',  # back from older
    b'{"schema": 1, "build": "202612081530", "rollback_from": "202612081530"}',  # from itself
    b'{"schema": 1, "build": "202612081530", "rollback_from": 7}',
    b'{"schema": 1, "build": "202612081530", "pad": "' + b"x" * 1024 + b'"}',      # over 1 KB
])
def test_a_current_json_that_is_not_sound_is_a_mismatch(builds, current):
    ud.publish(builds)
    (builds / "current.json").write_bytes(current)
    st = app_update.state()
    assert (st.problem, st.published()) == ("mismatch", None)


@pytest.mark.parametrize("change", [
    {"size": 5}, {"sha256": "0" * 64}, {"sha256": "not hex"}, {"version": "1.2"},
    {"version": "1 1"}, {"build": ud.OLDER}, {"signing": "app-store"},
    {"push_environment": "development", "signing": "ad-hoc"},
    {"push_environment": "production"}, {"published_at": None}, {"published_at": "today"},
    {"works_until": "never"}, {"schema": 2}, {"notes": None}, {"size": True},
])
def test_a_build_json_that_does_not_match_is_a_mismatch(builds, change):
    home = ud.publish(builds)
    described = json.loads((home / "build.json").read_text())
    described.update(change)
    (home / "build.json").write_text(json.dumps(described))
    assert problem() == "mismatch"


@pytest.mark.parametrize("raw", [b"not json", b"[1, 2]", b"\xff\xfe", b""])
def test_a_build_json_that_is_not_one_is_a_mismatch(builds, raw):
    home = ud.publish(builds)
    (home / "build.json").write_bytes(raw)
    assert problem() == "mismatch"


@pytest.mark.parametrize("ipa", [
    ud.fake_ipa(version="1.0"),                                   # another version inside
    ud.fake_ipa(build=ud.OLDER),                                  # another build inside
    ud.fake_ipa(bundle_id="com.example bad"),
    b"not a zip at all",
    ud.fake_ipa(entries=[]),                                      # no Info.plist
    ud.fake_ipa(entries=[("Payload/A.app/Info.plist", ud.info_plist()),
                         ("Payload/B.app/Info.plist", ud.info_plist())]),
    ud.fake_ipa(entries=[("Payload/Jackery.app/Info.plist", b"not a plist")]),
    ud.fake_ipa(entries=[("Payload/Jackery.app/Info.plist", plistlib.dumps(["a list"]))]),
    ud.fake_ipa(entries=[("Payload/Jackery.app/Info.plist",
                          plistlib.dumps({"CFBundleVersion": ud.BUILD}))]),
])
def test_an_ipa_that_does_not_match_is_a_mismatch(builds, ipa):
    ud.publish(builds, ipa=ipa)                       # build.json's size and sha256 match it
    assert problem() == "mismatch"


def test_a_binary_or_xml_info_plist_both_read(builds):
    xml = plistlib.dumps({"CFBundleVersion": ud.BUILD, "CFBundleShortVersionString": "1.1",
                          "CFBundleIdentifier": ud.BUNDLE})
    ud.publish(builds, ipa=ud.fake_ipa(entries=[("Payload/Jackery.app/Info.plist", xml)]))
    assert problem() == "none"


def test_files_gone_or_too_big(builds, monkeypatch):
    home = ud.publish(builds)
    (home / "Jackery.ipa").unlink()
    assert problem() == "mismatch"                    # current.json names a build not there
    import shutil
    shutil.rmtree(home)
    assert problem() == "mismatch"
    ud.publish(builds, ipa=ud.fake_ipa(size=4096))
    monkeypatch.setattr(app_update, "MAX_IPA_BYTES", 4095)
    assert (problem(), app_update.state().published()) == ("too_large", None)
    monkeypatch.setattr(app_update, "MAX_IPA_BYTES", 4096)
    assert problem() == "none"
    # A build.json over 16 KB, whatever it says.
    described = json.loads((builds / ud.BUILD / "build.json").read_text())
    (builds / ud.BUILD / "build.json").write_text(json.dumps({**described, "pad": "x" * 16384}))
    assert problem() == "mismatch"


def test_too_large_is_said_only_once_the_description_matches(builds, monkeypatch):
    """The order of precedence: a build.json that does not even describe
    the IPA is a mismatch, before its size counts."""
    home = ud.publish(builds, ipa=ud.fake_ipa(size=4096))
    monkeypatch.setattr(app_update, "MAX_IPA_BYTES", 100)
    assert problem() == "too_large"
    described = json.loads((home / "build.json").read_text())
    (home / "build.json").write_text(json.dumps({**described, "size": 4000}))
    assert problem() == "mismatch"


def test_the_max_size_is_200_mb():
    assert app_update.MAX_IPA_BYTES == 200 * 1024 * 1024
    assert (app_update.MAX_BUILD_JSON_BYTES, app_update.MAX_CURRENT_JSON_BYTES) == (16384, 1024)


def test_files_that_cannot_be_read_are_unreadable(builds):
    if os.geteuid() == 0:
        pytest.skip("root reads everything")
    home = ud.publish(builds)
    os.chmod(home / "Jackery.ipa", 0)
    try:
        assert (problem(), app_update.state().published()) == ("unreadable", None)
        assert app_update.builds_readable() is False
    finally:
        os.chmod(home / "Jackery.ipa", 0o644)
    assert problem() == "none" and app_update.builds_readable() is True
    os.chmod(builds / "current.json", 0)
    try:
        assert problem() == "unreadable"
    finally:
        os.chmod(builds / "current.json", 0o644)
    os.chmod(builds, 0)
    try:
        assert problem() == "unreadable" and app_update.builds_readable() is False
    finally:
        os.chmod(builds, 0o755)


def test_builds_readable_needs_the_folder_and_reads_the_canary(builds):
    assert app_update.builds_readable() is False            # no folder: not mounted
    builds.mkdir()
    assert app_update.builds_readable() is True              # empty: nothing published yet
    (builds / ".probe").write_text("ok")
    assert app_update.builds_readable() is True
    if os.geteuid() != 0:
        os.chmod(builds / ".probe", 0)
        try:
            assert app_update.builds_readable() is False     # what a Synology ACL does
        finally:
            os.chmod(builds / ".probe", 0o644)


def test_what_else_is_in_the_folder_is_ignored(builds):
    ud.publish(builds, ud.OLDER, version="1.0")
    ud.publish(builds)
    before = app_update.state()
    (builds / ".incoming-202612091000").mkdir()
    (builds / ".incoming-202612091000" / "Jackery.ipa").write_bytes(b"half an upload")
    (builds / ".probe").write_text("ok")
    (builds / "current.json.prev").write_text(json.dumps({"schema": 1, "build": ud.OLDER}))
    (builds / "current.json.tmp").write_text("junk")
    assert app_update.state() == before and before.problem == "none"


def test_a_new_current_json_counts_without_a_restart(builds):
    ud.publish(builds, ud.OLDER, version="1.0")
    assert app_update.state().serving == ud.OLDER
    ud.publish(builds)
    assert app_update.state().serving == ud.BUILD
    ud.point(builds, ud.OLDER, rollback_from=ud.BUILD)            # publish.sh --rollback
    st = app_update.state()
    assert (st.serving, st.rollback_from, st.problem) == (ud.OLDER, ud.BUILD, "none")


def test_the_ipa_is_hashed_once_per_build(builds, monkeypatch):
    hashed = []
    real = app_update._hash

    def counting(path):
        hashed.append(Path(path).parent.name)
        return real(path)

    monkeypatch.setattr(app_update, "_hash", counting)
    ud.publish(builds)
    for _ in range(5):
        assert problem() == "none"
    assert hashed == [ud.BUILD]
    ud.publish(builds, ud.NEWER, version="1.2")
    for _ in range(3):
        assert problem() == "none"
    assert hashed == [ud.BUILD, ud.NEWER]
    # Replaced in place (a new upload of the same build): read again.
    ud.publish(builds, ud.NEWER, version="1.2", notes="Again.",
               ipa=ud.fake_ipa(ud.NEWER, "1.2", size=2048))
    assert problem() == "none" and hashed == [ud.BUILD, ud.NEWER, ud.NEWER]


async def test_concurrent_readers_hash_once(builds, monkeypatch):
    hashed = []
    real = app_update._hash

    def slow(path):
        hashed.append(path)
        import time
        time.sleep(0.05)
        return real(path)

    monkeypatch.setattr(app_update, "_hash", slow)
    ud.publish(builds)
    states = await asyncio.gather(*(asyncio.to_thread(app_update.state) for _ in range(4)))
    assert {s.problem for s in states} == {"none"} and len(hashed) == 1


def test_the_bundle_id_must_be_the_push_keys(builds):
    ud.publish(builds)
    apns.save_key("TEAM123456", "KEY1234567", "com.example.other", PEM)
    assert problem() == "mismatch" and app_update.state().published() is None
    apns.save_key("TEAM123456", "KEY1234567", ud.BUNDLE, PEM)
    assert problem() == "none"


@pytest.mark.parametrize("url", [None, "", "http://jackery.example.com", "jackery.example.com",
                                 "https://[jackery.example.com", "https://jackery.example.com:x",
                                 "https://", "https://jackery.example.com?x=1",
                                 "https://user:pw@jackery.example.com", "ftp://jackery.example.com"])
def test_without_an_https_public_address_nothing_is_offered(builds, monkeypatch, url):
    if url is None:
        monkeypatch.delenv("JACKERY_PUBLIC_URL")
    else:
        monkeypatch.setenv("JACKERY_PUBLIC_URL", url)
    ud.publish(builds)
    st = app_update.state()
    assert st.problem == "no_public_address" and app_update.public_base() is None
    # Still shown (the dashboard says what is published), never offered.
    assert st.published() is not None and app_update.available(st, ud.OLDER) is False


@pytest.mark.parametrize("url,base", [
    ("https://jackery.example.com", PUBLIC), ("https://jackery.example.com/", PUBLIC),
    (" HTTPS://jackery.example.com/ ", PUBLIC),
    ("https://example.com/sleep/", "https://example.com/sleep")])
def test_the_public_address_is_the_base_of_every_url(monkeypatch, url, base):
    monkeypatch.setenv("JACKERY_PUBLIC_URL", url)
    assert app_update.public_base() == base


def test_available_only_to_a_phone_behind_and_only_under_none(builds):
    ud.publish(builds)
    st = app_update.state()
    assert app_update.available(st, ud.OLDER) is True
    assert app_update.available(st, "1") is True                     # a cable install
    for build in (ud.BUILD, ud.NEWER, "99999999999999", None, "", "abc", "1.0"):
        assert app_update.available(st, build) is False, build
    for p in ("no_public_address", "mismatch"):
        assert app_update.available(
            app_update.State(p, st.serving, st.build, None), ud.OLDER) is False, p


def test_a_rollback_is_offered_only_to_the_build_it_goes_back_from(builds):
    ud.publish(builds, ud.NEWER, version="1.2")
    ud.publish(builds, rollback_from=ud.NEWER)
    st = app_update.state()
    assert app_update.available(st, ud.NEWER) is True                # the bad build
    assert app_update.available(st, ud.OLDER) is True                # still behind
    assert app_update.available(st, ud.BUILD) is False               # already there
    assert app_update.available(st, "202612101200") is False         # newer than the bad one


# ---------------------------------------------------------------------------
# GET /api/app/update
# ---------------------------------------------------------------------------
def test_the_check_answers_and_notes_the_phones_build(site):
    alex = site.phone()
    r = site.check(alex, ud.OLDER)
    assert r.status_code == 200
    assert r.json() == {"available": False, "published": None, "rollback_from": None,
                        "problem": "no_build"}
    device = apns.devices()[ALEX]
    assert (device["app_version"], device["app_build"]) == ("1.0", ud.OLDER)
    site.publish()
    r = site.check(alex, ud.OLDER)
    assert r.json() == {"available": True, "published": app_update.state().published(),
                        "rollback_from": None, "problem": "none"}
    assert site.check(alex, ud.BUILD, "1.1").json()["available"] is False
    pushed = apns.public_status()
    mine = next(d for d in pushed["devices"] if d["install_id"] == ALEX)
    assert (mine["app_version"], mine["app_build"]) == ("1.1", ud.BUILD)
    assert "update_said" not in json.dumps(pushed)


def test_the_phone_is_known_by_its_token_whatever_sign_in_let_it_through(site):
    """The app sends its browser cookies with its own token: the session
    lets the request through, and the token still says which phone it is."""
    site.publish()
    alex = site.phone()
    r = site.c.get(f"/api/app/update?build={ud.OLDER}&version=1.0", headers=alex)
    assert r.status_code == 200 and r.json()["available"] is True
    assert apns.devices()[ALEX]["app_build"] == ud.OLDER
    link = site.c.post("/api/app/update", headers=alex, json={}).json()
    assert site.links._uses[base64.urlsafe_b64decode(link["link_id"] + "=")]["label"] \
        == app_update.label_of(ALEX)
    r = site.c.get(f"/api/app/update?build={ud.OLDER}&link={link['link_id']}", headers=alex)
    assert r.json()["install"] == {"download": "waiting"}
    # A token that is no phone's: answered as the dashboard, nothing noted.
    r = site.c.get(f"/api/app/update?build=7&link={link['link_id']}",
                   headers={"Authorization": "Bearer not-a-token"})
    assert r.status_code == 200 and "install" not in r.json()
    assert apns.devices()[ALEX]["app_build"] == ud.OLDER


@pytest.mark.parametrize("query", ["", "build=", "build=abc", "build=1.0", "build=-1",
                                   "build=123456789012345", "build=%D9%A2%D9%A0",
                                   "build=12%0A", "version=1.0"])
def test_a_check_with_a_junk_build_is_a_400(site, query):
    r = site.anon.get(f"/api/app/update?{query}", headers=site.phone())
    assert (r.status_code, r.json()) == (400, {"detail": "build must be digits"})
    assert "app_build" not in apns.devices()[ALEX]


@pytest.mark.parametrize("version", ["", "1 0", "x" * 21, "1.0\n", "1.0;rm"])
def test_a_junk_version_is_not_noted_and_the_build_is(site, version):
    alex = site.phone()
    site.check(alex, ud.OLDER, "1.0")
    r = site.anon.get("/api/app/update", params={"build": "202612071300", "version": version},
                      headers=alex)
    assert r.status_code == 200
    device = apns.devices()[ALEX]
    assert (device["app_version"], device["app_build"]) == ("1.0", "202612071300")


def test_the_check_writes_only_when_something_changed(site):
    alex = site.phone()
    site.check(alex, ud.OLDER)
    path = Path(apns._devices_file())
    os.utime(path, ns=(1_000_000_000, 1_000_000_000))
    for _ in range(3):
        site.check(alex, ud.OLDER)
    assert path.stat().st_mtime_ns == 1_000_000_000
    site.check(alex, ud.BUILD, "1.1")
    assert path.stat().st_mtime_ns != 1_000_000_000


def test_without_a_credential_the_check_and_minting_are_refused(site):
    site.publish()
    assert site.anon.get(f"/api/app/update?build={ud.OLDER}").status_code == 401
    assert site.anon.post("/api/app/update", json={}).status_code == 401
    assert site.anon.post("/api/update/link").status_code == 401
    r = site.anon.get(f"/api/app/update?build={ud.OLDER}",
                      headers={"Authorization": "Bearer not-a-token"})
    assert r.status_code == 401


def test_a_dashboard_caller_is_answered_and_nothing_is_noted(site):
    site.publish()
    site.phone()
    before = Path(apns._devices_file()).read_bytes()
    r = site.check(None, ud.OLDER)
    assert r.status_code == 200 and r.json()["available"] is True
    assert Path(apns._devices_file()).read_bytes() == before


def test_the_dashboards_link_route_refuses_a_phones_token(site):
    site.publish()
    alex = site.phone()
    r = site.anon.post("/api/update/link", headers=alex)
    assert (r.status_code, r.json()) == (401, {"detail": "auth_required"})
    assert site.c.post("/api/update/link").status_code == 200


# ---------------------------------------------------------------------------
# POST /api/app/update and /api/update/link
# ---------------------------------------------------------------------------
def test_a_link_is_two_urls_on_the_public_address(site):
    site.publish()
    link = site.link(site.phone())
    token = token_of(link["page_url"])
    assert link == {"build": ud.BUILD,
                    "manifest_url": f"{PUBLIC}/api/app/update/{token}/manifest.plist",
                    "page_url": f"{PUBLIC}/api/app/update/{token}/",
                    "expires_at": float(int(NOW) + 900),
                    "link_id": link["link_id"]}
    assert len(token) == 62
    # The id is the link's nonce, which every token of the link carries.
    raw = base64.urlsafe_b64decode(token + "==")
    assert link["link_id"] == app_update._b64(raw[app_update._PAYLOAD.size - 8:app_update._PAYLOAD.size])
    assert app_update.LINK_ID_RE.fullmatch(link["link_id"])


def test_a_link_is_minted_for_a_phone_that_is_not_behind(site):
    """Install can reinstall the build the phone has."""
    site.publish()
    alex = site.phone()
    site.check(alex, ud.BUILD, "1.1")
    assert site.link(alex)["build"] == ud.BUILD


@pytest.mark.parametrize("route", ["phone", "dashboard"])
def test_no_link_without_a_build_or_a_public_address(site, monkeypatch, route):
    alex = site.phone()

    def mint():
        return (site.anon.post("/api/app/update", headers=alex, json={}) if route == "phone"
                else site.c.post("/api/update/link"))

    r = mint()
    assert (r.status_code, r.json()) == (409, {"detail": "no_build"})
    site.publish()
    (site.builds / ud.BUILD / "Jackery.ipa").write_bytes(b"tampered")
    assert (mint().status_code, mint().json()) == (409, {"detail": "no_build"})   # mismatch
    site.publish()
    monkeypatch.setenv("JACKERY_PUBLIC_URL", "http://jackery.example.com")
    r = mint()
    assert (r.status_code, r.json()) == (409, {"detail": "no_public_address"})
    # The request's own address is never used instead.
    assert "testserver" not in r.text


def test_the_post_body_is_ignored(site):
    site.publish()
    alex = site.phone()
    for body in ({}, {"build": "1"}, [1, 2], "junk", None):
        r = site.anon.post("/api/app/update", headers=alex, json=body)
        assert r.status_code == 200 and r.json()["build"] == ud.BUILD
    r = site.anon.post("/api/app/update", headers={**alex, "content-type": "text/plain"},
                       content=b"x" * 10_000)
    assert r.status_code == 200


def test_minting_is_limited_per_phone_and_overall(site):
    site.publish()
    alex, sam = site.phone(), site.phone(SAM, name="Sam's iPhone")
    for _ in range(10):
        site.link(alex)
    r = site.anon.post("/api/app/update", headers=alex, json={})
    assert (r.status_code, r.json()) == (429, {"detail": "too_many"})
    assert int(r.headers["retry-after"]) == 3600
    site.clock.t += 600
    r = site.anon.post("/api/app/update", headers=alex, json={})
    assert r.status_code == 429 and int(r.headers["retry-after"]) == 3000
    for _ in range(10):
        site.link(sam)
    for _ in range(10):
        site.link()                                       # the dashboard counts as one
    assert site.c.post("/api/update/link").status_code == 429
    third = site.phone("7c7c7c7c-0000-4000-8000-000000000003", name="Third")
    r = site.anon.post("/api/app/update", headers=third, json={})
    assert (r.status_code, r.json()) == (429, {"detail": "too_many"})   # 30 in all
    assert int(r.headers["retry-after"]) == 3000                         # the oldest's hour
    site.clock.t += 3000
    assert site.anon.post("/api/app/update", headers=third, json={}).status_code == 200
    assert site.anon.post("/api/app/update", headers=alex, json={}).status_code == 200


# ---------------------------------------------------------------------------
# Tokens
# ---------------------------------------------------------------------------
def test_a_token_round_trips_for_both_kinds(isolated_data):
    label, nonce = app_update.label_of(ALEX), b"\x01" * 8
    for kind, ttl in ((app_update.LINK, 900), (app_update.IPA, 3600)):
        token, exp = app_update.mint(kind, ud.BUILD, label, nonce, NOW)
        assert len(token) == 62 and exp == int(NOW) + ttl
        assert app_update.verify(token, kind, NOW) == app_update.Ticket(kind, ud.BUILD, exp,
                                                                        label, nonce)
        raw = base64.urlsafe_b64decode(token + "==")
        assert len(raw) == 46
        assert struct.unpack(">BBQI8s8s", raw[:30]) == (1, kind, int(ud.BUILD), exp, label, nonce)
        # The 30-byte payload is exactly 40 characters: the last 22 are the MAC.
        assert app_update._b64(raw[:30]) == token[:40]


def test_the_last_22_characters_are_the_mac_and_differ_between_tokens(isolated_data):
    a, _ = app_update.mint(app_update.LINK, ud.BUILD, app_update.label_of(ALEX), os.urandom(8), NOW)
    b, _ = app_update.mint(app_update.LINK, ud.BUILD, app_update.label_of(ALEX), os.urandom(8), NOW)
    assert a[-22:] != b[-22:]
    raw = base64.urlsafe_b64decode(a + "==")
    assert app_update._b64(raw)[-22:] == a[-22:]


def test_the_derived_key_is_not_the_session_key(modules):
    import auth
    import crypto_util
    assert app_update._link_key() != auth._session_secret()
    assert app_update._link_key() != crypto_util._get_or_create_key()
    assert len(app_update._link_key()) == 32


def _forged(token: str, **change) -> str:
    """The token with payload fields changed, signed with the right key
    (a token the monitor could have made), or with `mac` as given."""
    raw = base64.urlsafe_b64decode(token + "==")
    fields = dict(zip(("version", "kind", "build", "exp", "label", "nonce"),
                      struct.unpack(">BBQI8s8s", raw[:30]), strict=True))
    mac = change.pop("mac", None)
    fields.update(change)
    payload = struct.pack(">BBQI8s8s", *fields.values())
    if mac is None:
        mac = __import__("hmac").new(app_update._link_key(), payload,
                                     hashlib.sha256).digest()[:16]
    return app_update._b64(payload + mac)


@pytest.mark.parametrize("bad,reason", [
    ("", "malformed"), ("x" * 61, "malformed"), ("x" * 63, "malformed"),
    ("x" * 61 + "!", "malformed"), ("x" * 61 + "=", "malformed")])
def test_a_token_that_is_not_one(isolated_data, bad, reason):
    with pytest.raises(app_update.Refused) as refused:
        app_update.verify(bad, app_update.LINK, NOW)
    assert refused.value.reason == reason


def test_every_part_of_a_token_is_checked(isolated_data):
    token, exp = app_update.mint(app_update.LINK, ud.BUILD, app_update.label_of(ALEX),
                                 b"\x02" * 8, NOW)

    def reason(t, kind=app_update.LINK, now=NOW):
        with pytest.raises(app_update.Refused) as refused:
            app_update.verify(t, kind, now)
        return refused.value.reason

    assert reason(_forged(token, version=2)) == "malformed"
    assert reason(_forged(token, mac=b"\0" * 16)) == "bad_mac"
    assert reason(token, kind=app_update.IPA) == "wrong_kind"
    assert reason(token, now=exp) == "expired"                       # now < exp
    assert app_update.verify(token, app_update.LINK, exp - 1)
    # An expiry further ahead than any token is minted for (a minute's slack).
    assert app_update.verify(_forged(token, exp=int(NOW) + 960), app_update.LINK, NOW)
    assert reason(_forged(token, exp=int(NOW) + 961)) == "expired"
    ipa, _ = app_update.mint(app_update.IPA, ud.BUILD, b"l" * 8, b"n" * 8, NOW)
    assert app_update.verify(_forged(ipa, exp=int(NOW) + 3660), app_update.IPA, NOW)
    assert reason(_forged(ipa, exp=int(NOW) + 3661), kind=app_update.IPA) == "expired"
    assert reason(ipa) == "wrong_kind"
    # The last character's spare bits: one token, one spelling.
    raw = base64.urlsafe_b64decode(token + "==")
    alphabet = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_"
    twin = token[:-1] + alphabet[alphabet.index(token[-1]) ^ 1]
    assert base64.urlsafe_b64decode(twin + "==") == raw
    assert reason(twin) == "malformed"


def test_every_byte_flipped_is_a_404(site):
    site.publish()
    token = token_of(site.link(site.phone())["page_url"])
    raw = base64.urlsafe_b64decode(token + "==")
    for i in range(len(raw)):
        flipped = app_update._b64(raw[:i] + bytes([raw[i] ^ 0x01]) + raw[i + 1:])
        for leaf in ("", "manifest.plist"):
            r = site.get(f"/api/app/update/{flipped}/{leaf}")
            assert (r.status_code, r.json()) == (404, NOT_FOUND), (i, leaf)
    assert site.get(f"/api/app/update/{token}/").status_code == 200


def test_a_token_of_the_wrong_kind_is_a_404(site):
    site.publish()
    link = token_of(site.link(site.phone())["page_url"])
    ipa = site.ipa_token(link)
    assert site.get(f"/api/app/update/{link}/Jackery.ipa").status_code == 404
    assert site.get(f"/api/app/update/{ipa}/").status_code == 404
    assert site.get(f"/api/app/update/{ipa}/manifest.plist").status_code == 404
    assert site.get(f"/api/app/update/{ipa}/Jackery.ipa").status_code == 200


def test_a_token_for_another_build_or_gone_files_is_a_404(site):
    site.publish()
    link = token_of(site.link(site.phone())["page_url"])
    ipa = site.ipa_token(link)
    site.publish(ud.NEWER, version="1.2")                     # a new publish came between
    for path in (f"{link}/", f"{link}/manifest.plist", f"{ipa}/Jackery.ipa"):
        r = site.get(f"/api/app/update/{path}")
        assert (r.status_code, r.json()) == (404, NOT_FOUND), path
    ud.point(site.builds, ud.BUILD)                            # back again: good again
    assert site.get(f"/api/app/update/{ipa}/Jackery.ipa").status_code == 200
    import shutil
    shutil.rmtree(site.builds / ud.BUILD)                      # the build's folder removed
    for path in (f"{link}/", f"{link}/manifest.plist", f"{ipa}/Jackery.ipa"):
        assert site.get(f"/api/app/update/{path}").status_code == 404, path
    (site.builds / "current.json").unlink()                    # nothing published
    assert site.get(f"/api/app/update/{link}/").status_code == 404


def test_a_new_at_rest_key_ends_every_token(site, isolated_data):
    site.publish()
    link = token_of(site.link(site.phone())["page_url"])
    (isolated_data / ".key").write_bytes(os.urandom(32))
    assert site.get(f"/api/app/update/{link}/").status_code == 404


def test_tokens_expire(site):
    site.publish()
    link = token_of(site.link(site.phone())["page_url"])
    site.clock.t += 899
    ipa = site.ipa_token(link)                                 # the manifest, at 14:59
    site.clock.t += 1
    assert site.get(f"/api/app/update/{link}/").status_code == 404
    assert site.get(f"/api/app/update/{link}/manifest.plist").status_code == 404
    # The IPA token lasts 60 min from the manifest: a resume after the link ran out.
    r = site.get(f"/api/app/update/{ipa}/Jackery.ipa", headers={"Range": "bytes=10-"})
    assert r.status_code == 206
    site.clock.t += 3599 - 1
    assert site.get(f"/api/app/update/{ipa}/Jackery.ipa").status_code == 200
    site.clock.t += 1
    assert site.get(f"/api/app/update/{ipa}/Jackery.ipa").status_code == 404


# ---------------------------------------------------------------------------
# The three public routes
# ---------------------------------------------------------------------------
def test_the_page(site):
    site.publish(notes='Naps <b>&</b> "more"\nSecond line.')
    link = site.link(site.phone())
    token = token_of(link["page_url"])
    r = site.get(f"/api/app/update/{token}/")
    assert r.status_code == 200
    assert r.headers["content-type"] == "text/html; charset=utf-8"
    assert r.headers["cache-control"] == "no-store, private"
    for header, value in (("x-frame-options", "DENY"), ("x-content-type-options", "nosniff"),
                          ("referrer-policy", "no-referrer"),
                          ("content-security-policy", "frame-ancestors 'none'")):
        assert r.headers[header] == value, header
    assert int(r.headers["content-length"]) == len(r.content)
    page = r.text
    assert "<script" not in page.lower()
    assert "Naps &lt;b&gt;&amp;&lt;/b&gt; &quot;more&quot;\nSecond line." in page
    assert "<title>Jackery 1.1</title>" in page and "<h1>Jackery 1.1</h1>" in page
    size = app_update.megabytes(len(ud.fake_ipa()))
    assert f"Built Dec 8, 7:30 AM · {size}" in page
    assert "This link works until 7:46 AM." in page                   # minted 7:31
    assert ("Open this page on the iPhone in Safari. iPhone asks &quot;Install Jackery?&quot; "
            "once; then go to the Home Screen and open Jackery when its icon is ready.") in page
    assert ("If the install stops, don&#x27;t delete Jackery: that signs it out. Tap its icon "
            "to try again, or ask for a new link.") in page
    href = page.split('class="install" href="', 1)[1].split('"', 1)[0]
    href = href.replace("&amp;", "&")
    prefix = "itms-services://?action=download-manifest&url="
    assert href.startswith(prefix)
    assert unquote(href[len(prefix):]) == link["manifest_url"]
    assert "/" not in href[len(prefix):] and ":" not in href[len(prefix):]


def test_words_on_the_page(modules):
    # The app's own examples (UpdateWordingTests).
    for size, said in ((12_582_912, "12 MB"), (4_718_592, "4.5 MB"), (10_000_000, "9.5 MB"),
                       (10_433_332, "10 MB"), (200 * 1_048_576, "200 MB"), (1, "0.1 MB"),
                       (0, "0.1 MB"), (12_582_912 + 524_288, "13 MB")):
        assert app_update.megabytes(size) == said, size
    assert app_update.day_and_time(ud.PUBLISHED_AT) == "Dec 8, 7:30 AM"
    assert app_update.clock_time(ud.PUBLISHED_AT + 15 * 60 + 12 * 3600) == "7:45 PM"
    assert app_update.build_time(ud.BUILD) == ud.PUBLISHED_AT
    assert app_update.build_time("1") is None and app_update.build_time("202613081530") is None


def test_the_page_of_a_build_with_no_date_in_its_number_says_when_it_was_published(builds):
    build = app_update.Build("000000000001", "1.0", "", 10, "0" * 64, "development",
                             "development", None, ud.PUBLISHED_AT + 3600, ud.BUNDLE, "x")
    page = app_update.page_body(build, f"{PUBLIC}/m", NOW).decode()
    assert "Built Dec 8, 8:30 AM" in page and 'class="notes"' not in page


def test_the_manifest(site):
    site.publish()
    link = site.link(site.phone())
    token = token_of(link["page_url"])
    r = site.get(f"/api/app/update/{token}/manifest.plist")
    assert r.status_code == 200
    assert r.headers["content-type"] == "text/xml"
    assert r.headers["cache-control"] == "no-store, private"
    assert int(r.headers["content-length"]) == len(r.content)
    manifest = plistlib.loads(r.content)
    (item,) = manifest["items"]
    assert item["metadata"] == {"bundle-identifier": ud.BUNDLE, "bundle-version": ud.BUILD,
                                "kind": "software", "title": "Jackery"}
    (asset,) = item["assets"]
    assert set(asset) == {"kind", "url"} and asset["kind"] == "software-package"
    url = asset["url"]
    assert url.startswith(f"{PUBLIC}/api/app/update/") and url.endswith("/Jackery.ipa")
    ipa = app_update.verify(token_of(url), app_update.IPA, NOW)
    page = app_update.verify(token, app_update.LINK, NOW)
    assert (ipa.kind, ipa.build, ipa.nonce, ipa.label, ipa.exp) == (
        2, ud.BUILD, page.nonce, page.label, int(NOW) + 3600)
    for word in (b"platform-identifier", b"sha256", b"md5", b"display-image", b"full-size-image"):
        assert word not in r.content
    head = site.head(f"/api/app/update/{token}/manifest.plist")
    assert head.status_code == 200 and head.content == b""
    assert head.headers["content-length"] == r.headers["content-length"]
    assert head.headers["content-type"] == "text/xml"
    # Each GET mints an IPA token of its own, good 60 min from then.
    site.clock.t += 5
    again = app_update.verify(site.ipa_token(token), app_update.IPA, site.clock.t)
    assert (again.exp, again.nonce) == (int(NOW) + 3605, page.nonce)


def test_the_bundle_id_in_the_manifest_is_the_ipas(site):
    site.publish(ipa=ud.fake_ipa(bundle_id="com.example.sleep.beta"))
    token = token_of(site.link(site.phone())["page_url"])
    assert site.manifest(token)["items"][0]["metadata"]["bundle-identifier"] == \
        "com.example.sleep.beta"


def test_the_ipa(site):
    ipa = ud.fake_ipa(size=300_000)
    site.publish(ipa=ipa)
    link = token_of(site.link(site.phone())["page_url"])
    token = site.ipa_token(link)
    path = f"/api/app/update/{token}/Jackery.ipa"
    r = site.get(path)
    assert r.status_code == 200 and r.content == ipa
    assert r.headers["content-type"] == "application/octet-stream"
    assert r.headers["cache-control"] == "no-store, private"
    assert r.headers["content-length"] == str(len(ipa))
    assert r.headers["accept-ranges"] == "bytes"
    assert hashlib.sha256(r.content).hexdigest() == ud.describe(ipa)["sha256"]
    r = site.get(path, headers={"Range": "bytes=1000-1999"})
    assert r.status_code == 206 and r.content == ipa[1000:2000]
    assert r.headers["content-length"] == "1000"
    assert r.headers["content-range"] == f"bytes 1000-1999/{len(ipa)}"
    assert r.headers["cache-control"] == "no-store, private"
    r = site.get(path, headers={"Range": f"bytes={len(ipa) + 10}-"})
    assert r.status_code == 416
    head = site.head(path)
    assert head.status_code == 200 and head.content == b""
    assert head.headers["content-length"] == str(len(ipa))
    assert head.headers["content-type"] == "application/octet-stream"


def test_a_range_that_cannot_be_served_uses_up_nothing(site, caplog):
    """A Range past the end (iOS's Retry once the whole file came) gets 416,
    a malformed one 400, both no-store as every answer here. Neither is a
    download: no cap, no hourly slot, no stream, no "started" or "finished"
    in the log, only a line saying so, at most once a minute."""
    caplog.set_level(logging.INFO, logger="app_update")
    ipa = ud.fake_ipa(size=5000)
    site.publish(ipa=ipa)
    token = site.ipa_token(token_of(site.link(site.phone())["page_url"]))
    path = f"/api/app/update/{token}/Jackery.ipa"
    caplog.clear()
    for _ in range(25):                                        # more than the 20 resumes
        r = site.get(path, headers={"Range": f"bytes={len(ipa)}-"})
        assert r.status_code == 416
        assert r.headers["content-range"] == f"bytes */{len(ipa)}"
        assert r.headers["cache-control"] == "no-store, private"
    for bad in ("bytes=abc-", "bytes=5-2", "lines=1-2", "bytes="):
        r = site.get(path, headers={"Range": bad})
        assert r.status_code == 400, bad
        assert r.headers["cache-control"] == "no-store, private"
    for _ in range(11):                                        # more than the 10 HEADs
        r = site.head(path, headers={"Range": f"bytes={len(ipa) + 1}-"})
        assert r.status_code == 416 and r.headers["cache-control"] == "no-store, private"
    links = site.links
    (use,) = links._uses.values()
    # No "started_at" either: a phone polling the link still hears "waiting".
    assert {k: v for k, v in use.items() if k not in ("prune_at", "label", "build")} == {"manifest": 1}
    assert not links._full and not links._ipa_any and links.streams == 0
    for word in ("started", "resumed", "finished"):
        assert f"update download {word}" not in caplog.text
    assert caplog.text.count("update download range refused") == 1
    assert f"update download range refused: 416 (build {ud.BUILD}, Alex's iPhone)" in caplog.text
    # As FileResponse does: an If-Range that no longer matches the file
    # means the Range is not used, and the whole file comes.
    r = site.get(path, headers={"Range": "bytes=abc-", "If-Range": '"an old etag"'})
    assert r.status_code == 200 and r.content == ipa
    r = site.get(path, headers={"Range": f"bytes={len(ipa)}-", "If-Range": r.headers["etag"]})
    assert r.status_code == 416
    # The link is whole: three full downloads (that was the first), then 404.
    assert [site.get(path).status_code for _ in range(3)] == [200, 200, 404]


def test_a_range_that_is_not_used_counts_as_a_full_download(site):
    """With an If-Range that no longer matches, FileResponse sends the whole
    file whatever the Range says: that is a full download, not a resume."""
    ipa = ud.fake_ipa(size=5000)
    site.publish(ipa=ipa)
    token = site.ipa_token(token_of(site.link(site.phone())["page_url"]))
    path = f"/api/app/update/{token}/Jackery.ipa"
    stale = {"Range": "bytes=1000-", "If-Range": '"an old etag"'}
    for _ in range(3):
        r = site.get(path, headers=stale)
        assert r.status_code == 200 and r.content == ipa
    assert site.get(path, headers=stale).status_code == 404
    # A matching If-Range: the Range is used, a resume.
    etag = site.head(path).headers["etag"]
    r = site.get(path, headers={"Range": "bytes=1000-", "If-Range": etag})
    assert r.status_code == 206 and r.content == ipa[1000:]


def test_a_download_is_finished_only_when_the_file_was_sent(isolated_data):
    """Whatever FileResponse answers on its own (a 416, a 400) is no
    finished download."""
    ipa = isolated_data / "Jackery.ipa"
    ipa.write_bytes(b"x" * 1000)
    for header, status, finished in ((b"bytes=1000-", 416, False), (b"bytes=x-", 400, False),
                                     (b"bytes=10-", 206, True), (None, 200, True)):
        ended, sent = [], []

        async def send(message, sent=sent):
            sent.append(message)

        async def receive():
            return {"type": "http.request"}

        scope = {"type": "http", "method": "GET", "asgi": {"spec_version": "2.4"},
                 "headers": [] if header is None else [(b"range", header)]}
        response = app_update._Download(str(ipa), stat_result=os.stat(ipa), done=ended.append)
        asyncio.run(response(scope, receive, send))
        assert sent[0]["status"] == status and ended == [finished], header


def test_a_path_without_its_slash_is_redirected_and_public(site):
    site.publish()
    token = token_of(site.link(site.phone())["page_url"])
    r = site.get(f"/api/app/update/{token}")
    assert r.status_code in (307, 308) and r.headers["location"].endswith(f"/{token}/")
    assert site.get("/api/app/updateX/abc").status_code == 401


def test_once_the_public_address_goes_a_link_stops_working(site, monkeypatch):
    """A link minted while the address was set: its page, manifest and IPA
    answer only while the build is offered (problem none)."""
    site.publish()
    token = token_of(site.link(site.phone())["page_url"])
    ipa = site.ipa_token(token)
    assert site.get(f"/api/app/update/{token}/").status_code == 200
    monkeypatch.setenv("JACKERY_PUBLIC_URL", "")
    assert problem() == "no_public_address"
    for path in (f"{token}/", f"{token}/manifest.plist", f"{ipa}/Jackery.ipa"):
        r = site.get(f"/api/app/update/{path}")
        assert (r.status_code, r.json()) == (404, NOT_FOUND), path
    monkeypatch.setenv("JACKERY_PUBLIC_URL", PUBLIC)
    assert site.get(f"/api/app/update/{ipa}/Jackery.ipa").status_code == 200


# ---------------------------------------------------------------------------
# Caps per link, limits for everyone
# ---------------------------------------------------------------------------
def test_page_10_and_manifest_4_per_link_and_head_uses_up_no_get(site):
    site.publish()
    token = token_of(site.link(site.phone())["page_url"])
    page, manifest = f"/api/app/update/{token}/", f"/api/app/update/{token}/manifest.plist"
    for _ in range(10):
        assert site.head(page).status_code == 200
        assert site.head(manifest).status_code == 200
    assert site.head(page).status_code == 404 and site.head(manifest).status_code == 404
    for _ in range(10):
        assert site.get(page).status_code == 200
    assert site.get(page).status_code == 404
    for _ in range(4):
        assert site.get(manifest).status_code == 200
    assert site.get(manifest).status_code == 404
    # Another link has caps of its own.
    other = token_of(site.link(site.phone())["page_url"])
    assert site.get(f"/api/app/update/{other}/").status_code == 200


def test_ipa_3_full_and_20_resumes_per_link_across_its_ipa_tokens(site):
    site.publish(ipa=ud.fake_ipa(size=5000))
    link = token_of(site.link(site.phone())["page_url"])
    first, second = site.ipa_token(link), site.ipa_token(link)
    for token in (first, second, first):                    # a complete GET, then another
        r = site.get(f"/api/app/update/{token}/Jackery.ipa", headers={"Range": "bytes=0-"})
        assert r.status_code in (200, 206) and len(r.content) == 5000
    assert site.get(f"/api/app/update/{second}/Jackery.ipa").status_code == 404
    for i in range(20):
        r = site.get(f"/api/app/update/{(first, second)[i % 2]}/Jackery.ipa",
                     headers={"Range": f"bytes={100 + i}-"})
        assert r.status_code == 206, i
    assert site.get(f"/api/app/update/{first}/Jackery.ipa",
                    headers={"Range": "bytes=4000-"}).status_code == 404
    assert site.get(f"/api/app/update/{first}/Jackery.ipa",
                    headers={"Range": "bytes=-100"}).status_code == 404      # suffix: a resume
    for _ in range(10):
        assert site.head(f"/api/app/update/{first}/Jackery.ipa").status_code == 200
    assert site.head(f"/api/app/update/{first}/Jackery.ipa").status_code == 404


@pytest.mark.parametrize("header,resume", [
    (None, False), ("", False), ("bytes=0-", False), ("bytes=0-10,20-30", False),
    ("bytes=1-", True), ("bytes=500-999", True), ("bytes=-500", True), ("bytes = 7-", True),
    ("items=5-", False), ("bytes=x-", False), ("bytes=5", False), ("bytes=\u0665-", False)])
def test_what_counts_as_a_resume(header, resume):
    assert app_update._starts_after_zero(header) is resume


def _asgi(response, method="GET"):
    """Play a response to its end, as a server would."""
    sent = []

    async def send(message):
        sent.append(message)

    async def receive():
        return {"type": "http.request"}

    scope = {"type": "http", "method": method, "headers": [], "asgi": {"spec_version": "2.4"}}
    return response(scope, receive, send), sent


def test_three_streams_at_once_then_busy(site):
    site.publish(ipa=ud.fake_ipa(size=200_000))
    link = token_of(site.link(site.phone())["page_url"])
    other = token_of(site.link(site.phone())["page_url"])
    tokens = [site.ipa_token(link), site.ipa_token(link), site.ipa_token(other)]
    portal, links = site.c.portal, site.links
    ipa = functools.partial(links.ipa, head=False, range_header=None)
    streams = [portal.call(ipa, t) for t in tokens]            # started, not yet sent
    assert links.streams == 3
    r = portal.call(ipa, site.ipa_token(other))
    assert r.status_code == 503 and json.loads(r.body) == {"detail": "busy"}
    assert r.headers["retry-after"] == "60"
    # HEAD is no stream.
    assert portal.call(functools.partial(links.ipa, head=True, range_header=None),
                       tokens[0]).status_code == 200
    call, sent = _asgi(streams[0])
    portal.call(lambda: call)
    assert links.streams == 2 and sent[-1]["more_body"] is False
    assert b"".join(m.get("body", b"") for m in sent) == (
        site.builds / ud.BUILD / "Jackery.ipa").read_bytes()
    assert portal.call(ipa, tokens[2]).status_code == 200


def test_a_stream_that_fails_half_way_is_released(site):
    site.publish(ipa=ud.fake_ipa(size=200_000))
    token = site.ipa_token(token_of(site.link(site.phone())["page_url"]))
    links = site.links
    response = site.c.portal.call(
        functools.partial(links.ipa, token, head=False, range_header=None))
    assert links.streams == 1

    async def broken(message):
        if message["type"] == "http.response.body":
            raise OSError("client went away")

    scope = {"type": "http", "method": "GET", "headers": [], "asgi": {"spec_version": "2.4"}}

    async def receive():
        return {"type": "http.disconnect"}

    with pytest.raises(OSError):
        site.c.portal.call(response, scope, receive, broken)
    assert links.streams == 0


# ---------------------------------------------------------------------------
# How iOS's download of a phone's link goes (DESIGN 15)
# ---------------------------------------------------------------------------
def progress(site: Site, headers: dict | None, link: str, build: str = ud.OLDER):
    client = site.anon if headers is not None else site.c
    return client.get(f"/api/app/update?build={build}&version=1.0&link={link}", headers=headers)


def test_a_phone_hears_how_the_download_of_its_link_goes(site):
    """Waiting until iOS fetches the IPA, then started, then finished: Sleep
    leaves the front then, or iOS never installs it."""
    site.publish(ipa=ud.fake_ipa(size=200_000))
    alex = site.phone()
    link = site.link(alex)
    r = progress(site, alex, link["link_id"])
    assert r.status_code == 200
    assert r.json() == {**site.check(alex, ud.OLDER).json(), "install": {"download": "waiting"}}
    token = token_of(link["page_url"])
    # The page, the manifest and a HEAD of the IPA are no download.
    site.get(f"/api/app/update/{token}/")
    ipa = f"/api/app/update/{site.ipa_token(token)}/Jackery.ipa"
    site.head(ipa)
    assert progress(site, alex, link["link_id"]).json()["install"] == {"download": "waiting"}
    # A download that has begun and not ended.
    links = site.links
    response = site.c.portal.call(functools.partial(links.ipa, site.ipa_token(token), head=False,
                                                    range_header=None))
    assert progress(site, alex, link["link_id"]).json()["install"] == {"download": "started"}

    async def broken(message):
        if message["type"] == "http.response.body":
            raise OSError("client went away")

    async def receive():
        return {"type": "http.disconnect"}

    scope = {"type": "http", "method": "GET", "headers": [], "asgi": {"spec_version": "2.4"}}
    with pytest.raises(OSError):
        site.c.portal.call(response, scope, receive, broken)
    # One that broke off half way is still only started.
    assert progress(site, alex, link["link_id"]).json()["install"] == {"download": "started"}
    assert site.get(ipa).status_code == 200
    assert progress(site, alex, link["link_id"]).json()["install"] == {"download": "finished"}


def test_only_its_own_phone_hears_about_a_link(site):
    site.publish()
    alex, sam = site.phone(), site.phone(SAM, name="Sam's iPhone")
    mine = site.link(alex)["link_id"]
    dashboards = site.link()["link_id"]
    assert progress(site, sam, mine).json()["install"] == {"download": "unknown"}
    assert progress(site, alex, dashboards).json()["install"] == {"download": "unknown"}
    # A well-formed id no link has.
    assert progress(site, alex, "AAAAAAAAAAA").json()["install"] == {"download": "unknown"}
    # Stray bits in the last character: the same nonce, but not its id.
    alphabet = string.ascii_uppercase + string.ascii_lowercase + string.digits + "-_"
    stray = mine[:-1] + alphabet[alphabet.index(mine[-1]) ^ 1]
    assert base64.urlsafe_b64decode(stray + "=") == base64.urlsafe_b64decode(mine + "=")
    assert progress(site, alex, stray).json()["install"] == {"download": "unknown"}
    # The dashboard, signed in, gets the answer and nothing about links.
    r = progress(site, None, mine)
    assert r.status_code == 200 and "install" not in r.json()
    # Without `link`, the answer is as it always was.
    assert "install" not in site.check(alex, ud.OLDER).json()


def test_a_newer_link_takes_the_word_of_the_phones_earlier_download(site):
    """iOS downloads a build once: an install it holds (the app stayed in
    front) is not downloaded again for the next Install's link. That link
    says what the earlier download did, while the phone is still older
    than the build, and for an hour."""
    site.publish()
    alex, sam = site.phone(), site.phone(SAM, name="Sam's iPhone")
    first = site.link(alex)
    token = token_of(first["page_url"])
    assert site.get(f"/api/app/update/{site.ipa_token(token)}/Jackery.ipa").status_code == 200
    second = site.link(alex)["link_id"]
    assert progress(site, alex, second).json()["install"] == {"download": "finished"}
    # On the build already (a reinstall): only its own link's download counts.
    assert progress(site, alex, second, build=ud.BUILD).json()["install"] == {"download": "waiting"}
    # Another phone's download is not this phone's.
    sams = site.link(sam)["link_id"]
    assert progress(site, sam, sams).json()["install"] == {"download": "waiting"}
    # A dashboard link's download is not the phone's either.
    dash = token_of(site.link()["page_url"])
    assert site.get(f"/api/app/update/{site.ipa_token(dash)}/Jackery.ipa").status_code == 200
    assert progress(site, sam, sams).json()["install"] == {"download": "waiting"}
    # An hour after that download: no longer.
    site.clock.t += 3600
    third = site.link(alex)["link_id"]
    assert progress(site, alex, third).json()["install"] == {"download": "waiting"}


def test_a_newer_link_does_not_take_the_word_of_another_builds_download(site):
    site.publish()
    alex = site.phone()
    token = token_of(site.link(alex)["page_url"])
    assert site.get(f"/api/app/update/{site.ipa_token(token)}/Jackery.ipa").status_code == 200
    newer = str(int(ud.BUILD) + 1)
    site.publish(newer)
    link = site.link(alex)["link_id"]
    assert progress(site, alex, link).json()["install"] == {"download": "waiting"}


@pytest.mark.parametrize("link", ["", "short", "AAAAAAAAAAAA", "AAAAAAAAAA=", "AAAAAAAAAA/"])
def test_a_link_that_is_not_an_id_is_a_400(site, link):
    site.publish()
    r = site.anon.get("/api/app/update", params={"build": ud.OLDER, "link": link},
                      headers=site.phone())
    assert r.status_code == 400


def test_a_link_is_forgotten_an_hour_after_it_expires(site):
    site.publish()
    alex = site.phone()
    link = site.link(alex)["link_id"]
    site.clock.t += 900 + 3600 - 1
    assert progress(site, alex, link).json()["install"] == {"download": "waiting"}
    site.clock.t += 1
    assert progress(site, alex, link).json()["install"] == {"download": "unknown"}


def test_20_full_downloads_an_hour_then_busy(site):
    site.publish()
    tokens = []
    for i in range(7):
        who = site.phone(f"7c7c7c7c-0000-4000-8000-00000000000{i}", name=f"Phone {i}")
        tokens.append(site.ipa_token(token_of(site.link(who)["page_url"])))
    got = [site.get(f"/api/app/update/{tokens[i // 3]}/Jackery.ipa").status_code
           for i in range(21)]
    assert got == [200] * 20 + [503]
    # A resume is not a full download.
    assert site.get(f"/api/app/update/{tokens[6]}/Jackery.ipa",
                    headers={"Range": "bytes=5-"}).status_code == 206
    site.clock.t += 3600                                   # an hour on, with a new link
    fresh = site.ipa_token(token_of(site.link()["page_url"]))
    assert site.get(f"/api/app/update/{fresh}/Jackery.ipa").status_code == 200


def test_200_ipa_requests_an_hour_then_busy(site):
    site.publish()
    token = site.ipa_token(token_of(site.link(site.phone())["page_url"]))
    site.links._ipa_any.extend([site.clock.t - 3590] * 199)
    assert site.head(f"/api/app/update/{token}/Jackery.ipa").status_code == 200     # the 200th
    r = site.get(f"/api/app/update/{token}/Jackery.ipa")
    assert r.status_code == 503 and r.headers["retry-after"] == "60"
    # Busy uses up nothing of the link.
    site.clock.t += 11
    assert site.get(f"/api/app/update/{token}/Jackery.ipa").status_code == 200


def test_a_bad_token_is_refused_before_any_limit(site):
    site.publish()
    site.links.streams = 3
    r = site.get(f"/api/app/update/{'A' * 62}/Jackery.ipa")
    assert (r.status_code, r.json()) == (404, NOT_FOUND)


def test_use_state_is_pruned_and_bounded(site, monkeypatch):
    site.publish()
    token = token_of(site.link(site.phone())["page_url"])
    for _ in range(10):
        site.get(f"/api/app/update/{token}/")
    links = site.links
    assert len(links._uses) == 1
    site.clock.t += 900 + 3600                     # an hour after the link's expiry
    other = token_of(site.link(site.phone())["page_url"])
    site.get(f"/api/app/update/{other}/")
    assert len(links._uses) == 1
    monkeypatch.setattr(app_update, "MAX_LINKS_KEPT", 2)
    for i in range(3):
        t, _ = app_update.mint(app_update.LINK, ud.BUILD, b"l" * 8, bytes([i]) * 8, site.clock.t)
        assert site.get(f"/api/app/update/{t}/").status_code == 200
    assert len(links._uses) == 2


def test_a_restart_gives_tokens_fresh_counts(site):
    """Accepted: the caps are in memory."""
    site.publish()
    token = token_of(site.link(site.phone())["page_url"])
    for _ in range(4):
        site.manifest(token)
    assert site.get(f"/api/app/update/{token}/manifest.plist").status_code == 404
    with TestClient(make_app(site.clock)) as again:
        assert again.get(f"/api/app/update/{token}/manifest.plist").status_code == 200


# ---------------------------------------------------------------------------
# What is logged: reasons, never a token
# ---------------------------------------------------------------------------
def test_each_refusal_is_logged_with_its_reason_build_and_phone(site, caplog):
    caplog.set_level(logging.INFO, logger="app_update")
    site.publish()
    alex = site.phone()
    link = site.link(alex)
    token = token_of(link["page_url"])
    ipa = site.ipa_token(token)
    for _ in range(10):
        site.get(f"/api/app/update/{token}/")
    for _ in range(3):
        site.manifest(token)
    for _ in range(3):
        site.get(f"/api/app/update/{ipa}/Jackery.ipa")
    for i in range(20):
        site.get(f"/api/app/update/{ipa}/Jackery.ipa", headers={"Range": f"bytes={i + 1}-"})
    for path in (f"{token}/", f"{token}/manifest.plist", f"{ipa}/Jackery.ipa",
                 f"{ipa}/Jackery.ipa#resume", f"{token}/Jackery.ipa"):
        site.get(f"/api/app/update/{path.split('#')[0]}",
                 headers={"Range": "bytes=9-"} if path.endswith("#resume") else {})
    dashboard = token_of(site.link()["page_url"])
    site.clock.t += 901
    site.get(f"/api/app/update/{dashboard}/")
    stranger, _ = app_update.mint(app_update.LINK, ud.BUILD, b"x" * 8, b"y" * 8, site.clock.t)
    site.publish(ud.NEWER, version="1.2")
    site.get(f"/api/app/update/{stranger}/")
    lines = [r.getMessage() for r in caplog.records if "refused" in r.getMessage()]
    b = ud.BUILD
    assert lines == [
        f"update download refused: cap_page (build {b}, Alex's iPhone)",
        f"update download refused: cap_manifest (build {b}, Alex's iPhone)",
        f"update download refused: cap_ipa_full (build {b}, Alex's iPhone)",
        f"update download refused: cap_ipa_resume (build {b}, Alex's iPhone)",
        f"update download refused: wrong_kind (build {b}, Alex's iPhone)",
        f"update download refused: expired (build {b}, dashboard)",
        f"update download refused: wrong_build (build {b}, unknown)"]
    text = caplog.text
    for secret in (token, ipa, dashboard, stranger, token[-22:], ipa[-22:]):
        assert secret not in text
    accepted = [r.getMessage() for r in caplog.records if "refused" not in r.getMessage()]
    assert f"update link made (build {b}, Alex's iPhone)" in accepted
    assert f"update manifest served (build {b}, Alex's iPhone)" in accepted
    assert f"update download started (build {b}, Alex's iPhone)" in accepted
    assert f"update download resumed (build {b}, Alex's iPhone)" in accepted
    assert f"update download finished (build {b}, Alex's iPhone)" in accepted
    assert f"update page opened (build {b}, Alex's iPhone)" in accepted


def test_files_refusal_is_logged(site, caplog):
    caplog.set_level(logging.INFO, logger="app_update")
    site.publish()
    token = token_of(site.link(site.phone())["page_url"])
    (site.builds / ud.BUILD / "Jackery.ipa").write_bytes(b"tampered")
    assert site.get(f"/api/app/update/{token}/").status_code == 404
    assert f"update download refused: files (build {ud.BUILD}, Alex's iPhone)" in caplog.text


def test_malformed_and_bad_mac_are_logged_at_most_once_a_minute(site, caplog):
    caplog.set_level(logging.INFO, logger="app_update")
    site.publish()
    token = token_of(site.link(site.phone())["page_url"])
    bad_mac = token[:-2] + ("AA" if token[-2:] != "AA" else "BA")
    for _ in range(5):
        site.get(f"/api/app/update/{bad_mac}/")
        site.get("/api/app/update/not-a-token/")
        site.get(f"/api/app/update/{'A' * 62}/Jackery.ipa")
    lines = [r.getMessage() for r in caplog.records if "refused" in r.getMessage()]
    assert lines == ["update download refused: bad_mac", "update download refused: malformed"]
    site.clock.t += 60
    site.get(f"/api/app/update/{bad_mac}/manifest.plist")
    lines = [r.getMessage() for r in caplog.records if "refused" in r.getMessage()]
    assert lines[-1] == "update download refused: bad_mac" and len(lines) == 3
    assert bad_mac not in caplog.text and "not-a-token" not in caplog.text


# ---------------------------------------------------------------------------
# python -m app_update status
# ---------------------------------------------------------------------------
STATUS_KEYS = ["problem", "serving_build", "production_push", "production_reason", "public_url",
               "builds_mounted", "builds_readable"]


def test_status_says_what_publish_sh_needs(builds, isolated_data, capsys, monkeypatch):
    assert app_update.main(["status"]) == 0
    line = capsys.readouterr().out
    assert line.count("\n") == 1
    assert json.loads(line) == {"problem": "no_build", "serving_build": None,
                                "production_push": "no_key", "production_reason": None,
                                "public_url": "ok", "builds_mounted": False, "builds_readable": False}
    ud.publish(builds)
    (builds / ".probe").write_text("ok")
    app_update.main(["status"])
    said = json.loads(capsys.readouterr().out)
    assert list(said) == STATUS_KEYS
    assert said == {"problem": "none", "serving_build": ud.BUILD, "production_push": "no_key",
                    "production_reason": None, "public_url": "ok", "builds_mounted": True,
                    "builds_readable": True}
    monkeypatch.setenv("JACKERY_PUBLIC_URL", "http://jackery.example.com")
    app_update.main(["status"])
    said = json.loads(capsys.readouterr().out)
    assert (said["problem"], said["public_url"]) == ("no_public_address", "missing")
    assert app_update.main([]) == 2 and app_update.main(["status", "x"]) == 2
    assert "usage" in capsys.readouterr().err


def test_status_runs_as_publish_sh_runs_it_and_says_nothing_secret(builds, isolated_data):
    """`python -m app_update status`, a process of its own (docker exec):
    the push key's bundle ID is read from the data dir. No hostname, path,
    Key ID or token in it."""
    ud.publish(builds, signing="ad-hoc")
    apns.save_key("TEAM123456", "KEY1234567", "com.example.other", PEM)
    env = {k: v for k, v in os.environ.items() if not k.startswith("JACKERY_")}
    env.update(JACKERY_BUILDS_DIR=str(builds), JACKERY_AT_REST_KEY_FILE=str(isolated_data / ".key"),
               JACKERY_APNS_FILE=str(isolated_data / "apns.json"),
               JACKERY_APNS_PRODUCTION_FILE=str(isolated_data / "apns-production.json"),
               JACKERY_APP_DEVICES_FILE=str(isolated_data / "app-devices.json"),
               JACKERY_LOCATION_FILE=str(isolated_data / "location.json"),
               JACKERY_PUBLIC_URL=PUBLIC, PYTHONDONTWRITEBYTECODE="1")
    out = subprocess.run([sys.executable, "-m", "app_update", "status"], cwd=ROOT, env=env,
                         capture_output=True, text=True, timeout=60, check=True)
    said = json.loads(out.stdout)
    assert list(said) == STATUS_KEYS
    assert said == {"problem": "mismatch", "serving_build": ud.BUILD, "production_push": "unknown",
                    "production_reason": None, "public_url": "ok", "builds_mounted": True,
                    "builds_readable": True}
    for secret in ("example.com", str(isolated_data), "KEY1234567", "TEAM123456", ud.BUNDLE,
                   "/app-builds", "/"):
        assert secret not in out.stdout
    assert out.stderr == ""


def test_status_tells_a_folder_not_mounted_from_one_it_cannot_read(builds, capsys):
    """The NAS's docker-compose.yml without the volume: no folder at all in
    the container, which publish.sh must not blame on a Synology ACL."""
    app_update.main(["status"])
    said = json.loads(capsys.readouterr().out)
    assert (said["builds_mounted"], said["builds_readable"]) == (False, False)
    builds.mkdir()
    builds.chmod(0)
    try:
        if os.access(builds, os.R_OK):
            pytest.skip("running as root: every folder reads")
        app_update.main(["status"])
        said = json.loads(capsys.readouterr().out)
        assert (said["builds_mounted"], said["builds_readable"]) == (True, False)
    finally:
        builds.chmod(0o755)
    app_update.main(["status"])
    said = json.loads(capsys.readouterr().out)
    assert (said["builds_mounted"], said["builds_readable"]) == (True, True)


# ---------------------------------------------------------------------------
# The fixture builder's swap point
# ---------------------------------------------------------------------------
def test_a_nonce_is_8_random_bytes():
    a, b = app_update.new_nonce(), app_update.new_nonce()
    assert len(a) == 8 and a != b


def test_the_label_names_a_phone_or_the_dashboard(isolated_data):
    apns.register_device(ALEX, {"name": "Alex's iPhone"})
    assert app_update._phone(app_update.label_of(ALEX)) == "Alex's iPhone"
    assert app_update._phone(app_update.label_of("dashboard")) == "dashboard"
    assert app_update._phone(b"\0" * 8) == "unknown"
    assert app_update.label_of(ALEX) == hashlib.sha256(ALEX.encode()).digest()[:8]
    assert SimpleNamespace  # used by the other module's helpers


def test_notes_are_cut_to_500_characters(builds):
    ud.publish(builds, notes="n" * 600)
    assert app_update.state().published()["notes"] == "n" * 500


def test_a_phone_cannot_set_its_build_by_registering(site):
    """Only the update check records a phone's build: registering ignores
    app_version, app_build and update_said."""
    site.phone()
    apns.register_device(ALEX, {"name": "Alex's iPhone", "app_version": "9.9",
                                "app_build": "99999999999999", "update_said": ud.BUILD})
    device = apns.devices()[ALEX]
    assert "app_build" not in device and "app_version" not in device
    assert "update_said" not in device


def test_the_access_log_never_shows_a_links_token():
    """uvicorn.access logs (client, method, path, http version, status): the
    path of an install link is written without its token; other paths and
    other records are left as they are."""
    token = "A" * 62
    f = app_update.RedactLinkTokens()

    def record(args):
        return logging.LogRecord("uvicorn.access", logging.INFO, __file__, 1,
                                 '%s - "%s %s HTTP/%s" %d', args, None)

    for path in (f"/api/app/update/{token}/", f"/api/app/update/{token}/manifest.plist",
                 f"/api/app/update/{token}/Jackery.ipa", f"/api/app/update/{token}/x?y=1"):
        r = record(("10.0.0.2:5000", "GET", path, "1.1", 200))
        assert f.filter(r) is True
        assert token not in r.getMessage()
        assert "/api/app/update/***" in r.getMessage()
    for path in ("/api/app/update?build=7", "/api/app/summary", "/"):
        r = record(("10.0.0.2:5000", "GET", path, "1.1", 200))
        assert f.filter(r) is True and path in r.getMessage()
    odd = logging.LogRecord("uvicorn.access", logging.INFO, __file__, 1, "no args", None, None)
    assert f.filter(odd) is True and odd.getMessage() == "no args"
