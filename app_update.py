"""The iPhone app's self-updater, the monitor's side: the build the owner
published, whether a phone is behind it, short-lived install links (with how
iOS's download of each goes), and the one notification that a new version
is ready.

The builds. scripts/publish.sh in the app's repo copies each build over ssh
into a folder on the NAS, mounted read-only at /app-builds (the code
default; JACKERY_BUILDS_DIR in tests). Nothing public can write it:

    current.json             {"schema":1,"build":"202612081530","rollback_from":null}
    202612081530/Jackery.ipa the signed app (at most MAX_IPA_BYTES)
    202612081530/build.json  what publish.sh says about it (version, notes, size,
                             sha256, signing, push environment, when it was
                             published and until when its profile works)

Everything else in the folder (current.json.prev, .incoming-*, .probe,
older builds) is ignored. A build is served only when its files hold
together (`state`): the size and sha256 build.json names, one
Payload/*.app/Info.plist in the zip whose build, version and bundle ID
match, the bundle ID the Apple push key is for, a signing paired with its
push environment. What was checked is cached by each file's (mtime_ns,
size), so a new current.json is picked up without a restart, and an IPA is
hashed once (always off the event loop: callers on it use asyncio.to_thread).

`problem`, the first that applies: no_build, unreadable, mismatch,
too_large, no_public_address (JACKERY_PUBLIC_URL is not an https address),
push_refused (a production-push build while Apple has not accepted the
monitor's key for production, apns.production_push), none. A phone is
offered the build only under none: an ad hoc build moves a phone to
production push, which a key limited to the sandbox would silently break
(alerts, widgets, the Live Activity).

Install links (`Links`). Tokens are HMAC-signed with a key derived from the
at-rest key (nothing new stored): a link token (15 min) in the page and
manifest URLs, and an IPA token (60 min) minted each time the manifest is
served, carrying the link's nonce, so every token minted from one link
shares its use caps. Neither is bound to a phone: the label only names the
phone in log lines, and tells `progress` whose link it is. Every refusal is
the same 404 as an unknown route; the reason is logged, never the token.
The three link routes sit under /api/app/update/<token>/: Cloudflare Access
lets /api/app/* through (iOS's installer sends no cookie), and the token is
the credential.

`Notices` pushes "A new version of Jackery is ready." once per build to each
phone that takes alerts and is behind (and, with its own words, once per
rollback to the phones on the build it goes back from), and runs the
production push check (apns.check_production) at startup, when a key is
saved and while it is unknown.

    python -m app_update status

prints one JSON line for publish.sh (no hostname, path, key ID or token).
"""

from __future__ import annotations

import asyncio
import base64
import collections
import contextlib
import hashlib
import hmac
import html
import json
import logging
import math
import os
import plistlib
import re
import stat
import struct
import sys
import threading
import time
import zipfile
from dataclasses import dataclass
from datetime import UTC, datetime
from urllib.parse import quote, urlsplit
from zoneinfo import ZoneInfo

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse, Response
from starlette.concurrency import run_in_threadpool
from starlette.responses import MalformedRangeHeader, RangeNotSatisfiable

import apns
import crypto_util

log = logging.getLogger("app_update")

DEFAULT_BUILDS_DIR = "/app-builds"
MAX_IPA_BYTES = 200 * 1024 * 1024
MAX_BUILD_JSON_BYTES = 16 * 1024
MAX_CURRENT_JSON_BYTES = 1024
MAX_INFO_PLIST_BYTES = 1024 * 1024
NOTES_MAX = 500
# Always used with fullmatch, and [0-9] rather than \d: \d also takes
# other scripts' digits, and a build names a folder.
BUILD_RE = re.compile(r"[0-9]{12}")
QUERY_BUILD_RE = re.compile(r"[0-9]{1,14}")
VERSION_RE = re.compile(r"[0-9A-Za-z.\-]{1,20}")
SHA256_RE = re.compile(r"[0-9a-f]{64}")
INFO_PLIST_RE = re.compile(r"Payload/[^/]+\.app/Info\.plist")
BUNDLE_RE = re.compile(r"[A-Za-z0-9.-]{3,155}")
IPA_NAME = "Jackery.ipa"
APP_NAME = "Jackery"
# What each signing pushes through (DESIGN 3.4, 8).
SIGNINGS = {"ad-hoc": "production", "development": "development"}
PROBLEMS = ("no_build", "unreadable", "mismatch", "too_large", "no_public_address", "push_refused",
            "none")
NOT_SERVED = ("no_build", "unreadable", "mismatch", "too_large")

# ---- tokens ----
LINK, IPA = 1, 2
TOKEN_VERSION = 1
LINK_TTL_S = 15 * 60
IPA_TTL_S = 60 * 60
TTL_SLACK_S = 60                       # a clock a little ahead still verifies
_PAYLOAD = struct.Struct(">BBQI8s8s")  # version, kind, build, exp, label, nonce: 30 bytes
MAC_BYTES = 16
TOKEN_CHARS = 62                       # base64url of 46 bytes, no padding
TOKEN_RE = re.compile(r"[A-Za-z0-9_-]{62}")
DASHBOARD = "dashboard"

# ---- caps (DESIGN 6.6) ----
CAPS = {"page": 10, "manifest": 4, "ipa_full": 3, "ipa_resume": 20,
        "head_page": 10, "head_manifest": 10, "head_ipa": 10}
MAX_LINKS_KEPT = 1000
MAX_STREAMS = 3
MAX_FULL_PER_HOUR = 20
MAX_IPA_PER_HOUR = 200
BUSY_RETRY_S = 60
MINTS_PER_PHONE = 10
MINTS_IN_ALL = 30
HOUR_S = 3600.0
NO_STORE = {"Cache-Control": "no-store, private"}
# On every answer of the link routes: the page is never framed, sniffed or
# named in a Referer (its address holds the token).
LINK_HEADERS = {**NO_STORE, "X-Frame-Options": "DENY", "X-Content-Type-Options": "nosniff",
                "Referrer-Policy": "no-referrer",
                "Content-Security-Policy": "frame-ancestors 'none'"}

# ---- notices ----
ROUND_S = 60
RECHECK_S = 10 * 60                    # the production check, again while Apple's answer is unknown
MAX_TRIES = 3
TITLE = "Update available"
BODY = "A new version of Jackery is ready."
ROLLBACK_BODY = "Jackery is going back to an earlier version. Open Jackery to install it."
UPDATE_KIND = "update"                 # the notification's `kind`: the app installs on its tap
UPDATE_PAGE = "settings"

MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")


def builds_dir() -> str:
    return os.environ.get("JACKERY_BUILDS_DIR") or DEFAULT_BUILDS_DIR


def public_base() -> str | None:
    """JACKERY_PUBLIC_URL as https://host[/path], or None when it is
    unset or not an https address. Every URL a phone is given is built
    on it; the request's own address is never used."""
    raw = (os.environ.get("JACKERY_PUBLIC_URL") or "").strip()
    try:
        parts = urlsplit(raw)
        host = parts.hostname
        _ = parts.port                  # a port that is no number raises
    except ValueError:
        return None
    if (parts.scheme != "https" or not host or parts.query or parts.fragment
            or parts.username or parts.password):
        return None
    return f"https://{parts.netloc}{parts.path.rstrip('/')}"


# ---------------------------------------------------------------------------
# The published build
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class Build:
    build: str
    version: str
    notes: str
    size: int
    sha256: str
    signing: str
    push_environment: str
    works_until: float | None
    published_at: float
    bundle_id: str
    ipa: str                       # its path

    def published(self) -> dict:
        """As GET /api/app/update and the push status serve it."""
        return {"version": self.version, "build": self.build, "notes": self.notes,
                "size": self.size, "published_at": self.published_at,
                "signing": self.signing, "works_until": self.works_until}


@dataclass(frozen=True)
class Files:
    """What the builds folder holds, before anything outside it counts."""
    problem: str                   # no_build | unreadable | mismatch | too_large | none
    serving: str | None            # current.json's build, when current.json is sound
    build: Build | None
    rollback_from: str | None


@dataclass(frozen=True)
class State:
    problem: str
    serving: str | None
    build: Build | None            # None unless it can be shown (problem not in NOT_SERVED)
    rollback_from: str | None

    def published(self) -> dict | None:
        return None if self.build is None else self.build.published()


class _Broken(Exception):
    def __init__(self, problem: str):
        super().__init__(problem)
        self.problem = problem


_lock = threading.Lock()
# (path, mtime_ns, size, inode) of the newest IPA read -> (its sha256 hex,
# its Info.plist values or None): an IPA is read once per build.
_checked_ipa: tuple[tuple, tuple[str, dict | None]] | None = None


def _read_small(path: str, limit: int) -> bytes:
    with open(path, "rb") as handle:
        data = handle.read(limit + 1)
    if len(data) > limit:
        raise _Broken("mismatch")
    return data


def _number(v) -> float | None:
    if isinstance(v, bool) or not isinstance(v, int | float):
        return None
    v = float(v)
    return v if math.isfinite(v) else None


def _schema_1(data) -> bool:
    return (isinstance(data, dict) and data.get("schema") == 1
            and not isinstance(data.get("schema"), bool))


def _current(raw: bytes) -> tuple[str, str | None]:
    try:
        data = json.loads(raw)
    except ValueError:
        raise _Broken("mismatch") from None
    if not _schema_1(data):
        raise _Broken("mismatch")
    build, back = data.get("build"), data.get("rollback_from")
    if not isinstance(build, str) or not BUILD_RE.fullmatch(build):
        raise _Broken("mismatch")
    # A rollback goes back from a newer build; anything else would offer
    # a phone the build it already has, over and over.
    if back is not None and (not isinstance(back, str) or not BUILD_RE.fullmatch(back)
                             or int(back) <= int(build)):
        raise _Broken("mismatch")
    return build, back


def _described(raw: bytes, name: str) -> dict:
    try:
        data = json.loads(raw)
    except ValueError:
        raise _Broken("mismatch") from None
    if not _schema_1(data):
        raise _Broken("mismatch")
    version, notes, size = data.get("version"), data.get("notes"), data.get("size")
    sha, signing, push = data.get("sha256"), data.get("signing"), data.get("push_environment")
    works_until, published_at = data.get("works_until"), _number(data.get("published_at"))
    if (data.get("build") != name or not isinstance(version, str) or not VERSION_RE.fullmatch(version)
            or not isinstance(notes, str) or isinstance(size, bool) or not isinstance(size, int)
            or size < 0 or not isinstance(sha, str) or not SHA256_RE.fullmatch(sha.lower())
            or signing not in SIGNINGS or push != SIGNINGS[signing] or published_at is None
            or (works_until is not None and _number(works_until) is None)):
        raise _Broken("mismatch")
    return {"version": version, "notes": notes[:NOTES_MAX], "size": size, "sha256": sha.lower(),
            "signing": signing, "push_environment": push, "published_at": published_at,
            "works_until": None if works_until is None else _number(works_until)}


def _hash(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _info_plist(path: str) -> dict | None:
    """The app's Info.plist values, or None when the zip is not one IPA."""
    try:
        with zipfile.ZipFile(path) as ipa:
            found = [i for i in ipa.infolist() if INFO_PLIST_RE.fullmatch(i.filename)]
            if len(found) != 1 or found[0].file_size > MAX_INFO_PLIST_BYTES:
                return None
            plist = plistlib.loads(ipa.read(found[0]))
    except (zipfile.BadZipFile, plistlib.InvalidFileException, ValueError, KeyError,
            EOFError, NotImplementedError, RuntimeError):
        return None
    if not isinstance(plist, dict):
        return None
    values = {k: plist.get(k) for k in ("CFBundleVersion", "CFBundleShortVersionString",
                                        "CFBundleIdentifier")}
    return values if all(isinstance(v, str) for v in values.values()) else None


def _read_ipa(path: str, st: os.stat_result) -> tuple[str, dict | None]:
    global _checked_ipa
    key = (path, st.st_mtime_ns, st.st_size, st.st_ino)
    if _checked_ipa is None or _checked_ipa[0] != key:
        _checked_ipa = (key, (_hash(path), _info_plist(path)))
    return _checked_ipa[1]


def _load(folder: str) -> Files:
    try:
        raw = _read_small(os.path.join(folder, "current.json"), MAX_CURRENT_JSON_BYTES)
    except FileNotFoundError:
        return Files("no_build", None, None, None)        # nothing published (or no folder)
    serving, back = _current(raw)
    try:
        described = _described(_read_small(os.path.join(folder, serving, "build.json"),
                                           MAX_BUILD_JSON_BYTES), serving)
        ipa = os.path.join(folder, serving, IPA_NAME)
        st = os.stat(ipa)
        if not stat.S_ISREG(st.st_mode) or st.st_size != described["size"]:
            raise _Broken("mismatch")
        if st.st_size > MAX_IPA_BYTES:
            return Files("too_large", serving, None, None)
        sha, info = _read_ipa(ipa, st)
    except FileNotFoundError:
        return Files("mismatch", serving, None, None)     # current.json names a build not there
    except _Broken as broken:
        return Files(broken.problem, serving, None, None)
    except OSError:
        return Files("unreadable", serving, None, None)
    if (sha != described["sha256"] or info is None
            or info["CFBundleVersion"] != serving
            or info["CFBundleShortVersionString"] != described["version"]
            or not BUNDLE_RE.fullmatch(info["CFBundleIdentifier"])):
        return Files("mismatch", serving, None, None)
    return Files("none", serving, Build(build=serving, bundle_id=info["CFBundleIdentifier"],
                                        ipa=ipa, **described), back)


def load_files() -> Files:
    """What the builds folder serves. current.json and build.json are tiny
    and read each time, so a new current.json counts at once; the IPA is
    hashed and opened only when its (mtime_ns, size, inode) changed. Never
    raises. Blocking: on the event loop, use asyncio.to_thread."""
    with _lock:
        try:
            return _load(builds_dir())
        except _Broken as broken:
            return Files(broken.problem, None, None, None)
        except OSError:
            return Files("unreadable", None, None, None)
        except Exception:
            log.exception("could not read the published build")
            return Files("unreadable", None, None, None)


def state() -> State:
    """The published build as phones are offered it, with what outside the
    folder decides (the push key's bundle ID, the public address, the
    production check). Never raises; blocking (see load_files)."""
    files = load_files()
    if files.problem != "none":
        return State(files.problem, files.serving, None, None)
    build = files.build
    config = apns._config()
    if config and build.bundle_id != config.get("bundle_id"):
        return State("mismatch", files.serving, None, None)
    if public_base() is None:
        return State("no_public_address", files.serving, build, files.rollback_from)
    if (build.push_environment == "production" and config
            and apns.production_push()["state"] != "allowed"):
        return State("push_refused", files.serving, build, files.rollback_from)
    return State("none", files.serving, build, files.rollback_from)


def available(st: State, phone_build: str | None) -> bool:
    """Whether a phone on `phone_build` is offered the serving build."""
    if st.problem != "none" or st.build is None or phone_build is None \
            or not QUERY_BUILD_RE.fullmatch(phone_build):
        return False
    mine = int(phone_build)
    return mine < int(st.build.build) or (st.rollback_from is not None
                                          and mine == int(st.rollback_from))


def answer(st: State, phone_build: str | None) -> dict:
    """GET /api/app/update."""
    return {"available": available(st, phone_build), **summary(st)}


def summary(st: State | None = None) -> dict:
    """The push status's `app_update`. Never raises."""
    try:
        st = state() if st is None else st
    except Exception:
        log.exception("could not tell what is published")
        st = State("unreadable", None, None, None)
    published = st.published()
    return {"published": published,
            "rollback_from": st.rollback_from if published is not None else None,
            "problem": st.problem}


def builds_mounted() -> bool:
    """The builds folder is there at all: on the NAS it is a volume in
    docker-compose.yml, which a release doesn't add by itself."""
    return os.path.isdir(builds_dir())


def builds_readable(st: State | None = None) -> bool:
    """The folder can be listed, deploy.sh's canary (if there) read, and
    the published build is not unreadable."""
    folder = builds_dir()
    try:
        os.listdir(folder)
        with open(os.path.join(folder, ".probe"), "rb") as probe:
            probe.read(16)
    except FileNotFoundError as error:
        if os.path.basename(str(error.filename or "")) != ".probe":
            return False
    except OSError:
        return False
    st = state() if st is None else st
    return st.problem != "unreadable"


# ---------------------------------------------------------------------------
# Words
# ---------------------------------------------------------------------------

def build_time(build: str) -> float | None:
    """A 12-digit build is the UTC minute it was made."""
    if not BUILD_RE.fullmatch(build or ""):
        return None
    try:
        return datetime.strptime(build, "%Y%m%d%H%M").replace(tzinfo=UTC).timestamp()
    except ValueError:
        return None


def _zone() -> ZoneInfo:
    """The monitor's time zone, as the dashboard learned it from the
    browser; UTC until it has."""
    try:
        import location
        return ZoneInfo(location.get_timezone_name() or "UTC")
    except Exception:
        return ZoneInfo("UTC")


def _local(epoch: float) -> datetime:
    return datetime.fromtimestamp(epoch, _zone())


def clock_time(epoch: float) -> str:
    """7:45 AM, in the monitor's time zone."""
    t = _local(epoch)
    return f"{t.hour % 12 or 12}:{t.minute:02d} {'AM' if t.hour < 12 else 'PM'}"


def day_and_time(epoch: float) -> str:
    """Dec 8, 7:30 AM, in the monitor's time zone."""
    t = _local(epoch)
    return f"{MONTHS[t.month - 1]} {t.day}, {clock_time(epoch)}"


def megabytes(size: int) -> str:
    """As the app's card (UpdateWording.size) says it: "12 MB", in MB of
    1,048,576 bytes; under 10 MB with a tenth, "4.5 MB". (The dashboard's
    Published line has a tenth always, as publish.sh prints it.)"""
    mb = max(0, size) / 1_048_576
    if mb >= 9.95:
        return f"{math.floor(mb + 0.5)} MB"
    return f"{max(0.1, mb):.1f} MB"


# ---------------------------------------------------------------------------
# Tokens
# ---------------------------------------------------------------------------

def _link_key() -> bytes:
    """Derived from the at-rest key: nothing new is stored, and a new
    at-rest key ends every token."""
    return hmac.new(crypto_util._get_or_create_key(), b"jackery/app-update-link/v1",
                    hashlib.sha256).digest()


def label_of(who: str) -> bytes:
    """Names the phone (or the dashboard) in log lines. Never checked."""
    return hashlib.sha256(str(who).encode()).digest()[:8]


def new_nonce() -> bytes:
    return os.urandom(8)


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


# A link's id: its nonce, which each of the link's tokens carries, as
# base64url without padding. The phone that asked for the link polls with
# it (GET /api/app/update?link=) to learn when iOS downloads the build:
# the app must then leave the front, or iOS never installs it.
# Not a secret: it opens nothing, and only its own phone hears about it.
LINK_ID_RE = re.compile(r"[A-Za-z0-9_-]{11}")


def link_id(nonce: bytes) -> str:
    return _b64(nonce)


def _older(phone_build: str | None, build: str | None) -> bool:
    """The phone's build is a number below `build`."""
    try:
        return int(phone_build) < int(build)
    except (TypeError, ValueError):
        return False


def _nonce_of(link: str) -> bytes | None:
    if not isinstance(link, str) or not LINK_ID_RE.fullmatch(link):
        return None
    nonce = base64.urlsafe_b64decode(link + "=")
    return nonce if len(nonce) == 8 and _b64(nonce) == link else None


def mint(kind: int, build: str, label: bytes, nonce: bytes, now: float) -> tuple[str, int]:
    """A token and its expiry (epoch seconds)."""
    exp = int(now) + (LINK_TTL_S if kind == LINK else IPA_TTL_S)
    payload = _PAYLOAD.pack(TOKEN_VERSION, kind, int(build), exp, label, nonce)
    mac = hmac.new(_link_key(), payload, hashlib.sha256).digest()[:MAC_BYTES]
    return _b64(payload + mac), exp


@dataclass(frozen=True)
class Ticket:
    kind: int
    build: str
    exp: int
    label: bytes
    nonce: bytes


class Refused(Exception):
    def __init__(self, reason: str, ticket: Ticket | None = None):
        super().__init__(reason)
        self.reason = reason
        self.ticket = ticket


def verify(token: str, kind: int, now: float) -> Ticket:
    """The token's contents, or Refused with why (DESIGN 6.4, steps 1-5;
    the build, the files and the caps are the caller's)."""
    if not isinstance(token, str) or not TOKEN_RE.fullmatch(token):
        raise Refused("malformed")
    raw = base64.urlsafe_b64decode(token + "==")
    if _b64(raw) != token:                 # stray bits in the last character
        raise Refused("malformed")
    version, got_kind, build, exp, label, nonce = _PAYLOAD.unpack(raw[:_PAYLOAD.size])
    if version != TOKEN_VERSION:
        raise Refused("malformed")
    expected = hmac.new(_link_key(), raw[:_PAYLOAD.size], hashlib.sha256).digest()[:MAC_BYTES]
    if not hmac.compare_digest(raw[_PAYLOAD.size:], expected):
        raise Refused("bad_mac")
    ticket = Ticket(got_kind, f"{build:012d}", exp, label, nonce)
    if got_kind != kind:
        raise Refused("wrong_kind", ticket)
    ttl = LINK_TTL_S if kind == LINK else IPA_TTL_S
    if not now < exp <= now + ttl + TTL_SLACK_S:
        raise Refused("expired", ticket)
    return ticket


# ---------------------------------------------------------------------------
# The page and the manifest
# ---------------------------------------------------------------------------

def token_url(base: str, token: str, leaf: str = "") -> str:
    return f"{base}/api/app/update/{token}/{leaf}"


def itms_link(manifest_url: str) -> str:
    return "itms-services://?action=download-manifest&url=" + quote(manifest_url, safe="")


def manifest_body(build: Build, ipa_url: str) -> bytes:
    """No platform-identifier, sha256 or md5 (a wrong one breaks the
    install), and no images."""
    return plistlib.dumps({"items": [{
        "assets": [{"kind": "software-package", "url": ipa_url}],
        "metadata": {"bundle-identifier": build.bundle_id, "bundle-version": build.build,
                     "kind": "software", "title": APP_NAME}}]})


PAGE_STYLE = ("body{font:17px -apple-system,system-ui,sans-serif;margin:0;padding:24px;"
              "max-width:34em;color:#111;background:#fff}h1{font-size:28px;margin:0 0 4px}"
              ".muted{color:#666}.notes{white-space:pre-wrap}"
              ".install{display:block;margin:24px 0;padding:16px;border-radius:12px;"
              "background:#0a84ff;color:#fff;text-align:center;font-size:20px;"
              "font-weight:600;text-decoration:none}")


def page_body(build: Build, manifest_url: str, link_exp: float) -> bytes:
    """The install page for Safari on the phone. No script; every value
    escaped."""
    e = html.escape
    built = build_time(build.build) or build.published_at
    lines = [
        "<!doctype html>", '<html lang="en"><head><meta charset="utf-8">',
        '<meta name="viewport" content="width=device-width, initial-scale=1">',
        f"<title>{APP_NAME} {e(build.version)}</title><style>{PAGE_STYLE}</style></head><body><main>",
        f"<h1>{APP_NAME} {e(build.version)}</h1>",
        f'<p class="muted">Built {e(day_and_time(built))} · {e(megabytes(build.size))}</p>',
        f'<p class="notes">{e(build.notes)}</p>' if build.notes else "",
        f'<a class="install" href="{e(itms_link(manifest_url))}">Install</a>',
        "<p>" + e('Open this page on the iPhone in Safari. iPhone asks "Install Jackery?" once; '
                  "then go to the Home Screen and open Jackery when its icon is ready.") + "</p>",
        "<p>" + e("If the install stops, don't delete Jackery: that signs it out. Tap its icon "
                  "to try again, or ask for a new link.") + "</p>",
        f'<p class="muted">This link works until {e(clock_time(link_exp))}.</p>',
        "</main></body></html>", ""]
    return "\n".join(line for line in lines if line != "").encode()


# ---------------------------------------------------------------------------
# Links: minting, the download routes, their caps
# ---------------------------------------------------------------------------

def _not_found() -> JSONResponse:
    return JSONResponse({"detail": "Not Found"}, status_code=404)


def _busy() -> JSONResponse:
    return JSONResponse({"detail": "busy"}, status_code=503,
                        headers={"Retry-After": str(BUSY_RETRY_S)})


def _phone(label: bytes) -> str:
    if label == label_of(DASHBOARD):
        return DASHBOARD
    with contextlib.suppress(Exception):
        for iid, device in apns.devices().items():
            if label_of(iid) == label:
                return str(device.get("name") or "iPhone")
    return "unknown"


def _starts_after_zero(range_header: str | None) -> bool:
    """A Range that starts after byte 0 resumes a download; none, one that
    starts at 0, or one that can't be read counts as a full one."""
    if not range_header:
        return False
    unit, _, spec = range_header.partition("=")
    first = spec.split(",")[0].strip()
    if unit.strip().lower() != "bytes" or "-" not in first:
        return False
    start = first.split("-", 1)[0].strip()
    if start == "":
        return True                            # the last n bytes
    return start.isascii() and start.isdigit() and int(start) > 0


class TooMany(Exception):
    def __init__(self, retry_after: int):
        super().__init__("too_many")
        self.retry_after = retry_after


def _range_used(path: str, st: os.stat_result, range_header: str | None,
                if_range: str | None) -> bool:
    """Whether FileResponse will read the Range: there is one, and no
    If-Range, or one that still matches the file (else the whole file comes).
    FileResponse's own check (starlette is locked), so the two can't disagree."""
    return range_header is not None and (
        if_range is None or FileResponse(path, stat_result=st)._should_use_range(if_range))


def _range_refusal(path: str, st: os.stat_result, range_header: str | None,
                   if_range: str | None) -> Response | None:
    """The 400 or 416 FileResponse would answer this Range with, found before
    anything is counted, and sent no-store like every answer here; None when
    the Range is good or not used. FileResponse's own parser, as above."""
    if not _range_used(path, st, range_header, if_range):
        return None
    try:
        FileResponse._parse_range_header(range_header, st.st_size)
    except MalformedRangeHeader as bad:
        return PlainTextResponse(bad.content, status_code=400, headers=NO_STORE)
    except RangeNotSatisfiable as bad:
        return PlainTextResponse("", status_code=416, headers={
            **NO_STORE, "Content-Range": f"bytes */{bad.max_size}"})
    return None


class _Download(FileResponse):
    """The IPA, telling `done(finished)` when it is over, however it ended;
    finished only when the file (or the part asked for) went out to its end."""

    def __init__(self, *args, done, **kwargs):
        super().__init__(*args, **kwargs)
        self._done = done

    async def __call__(self, scope, receive, send):
        finished = False
        status = None

        async def watch(message):
            nonlocal finished, status
            await send(message)
            if message.get("type") == "http.response.start":
                status = message.get("status")
            elif status in (200, 206) and (
                    message.get("type") == "http.response.pathsend"
                    or (message.get("type") == "http.response.body"
                        and not message.get("more_body", False))):
                finished = True

        try:
            await super().__call__(scope, receive, watch)
        finally:
            self._done(finished)


class Links:
    """Install links: minting with its rate limits, and the three public
    routes with their caps. In memory, one per app; on the event loop."""

    def __init__(self, clock):
        self._clock = clock
        self._uses: dict[bytes, dict] = {}
        self._mints: dict[str, collections.deque] = {}
        self._all_mints: collections.deque = collections.deque()
        self._full: collections.deque = collections.deque()
        self._ipa_any: collections.deque = collections.deque()
        self.streams = 0
        self._log_quiet: dict[str, float] = {}

    # ----- minting -----
    @staticmethod
    def _window(times: collections.deque, now: float) -> collections.deque:
        while times and now - times[0] >= HOUR_S:
            times.popleft()
        return times

    def mint_link(self, who: str, st: State) -> dict:
        """A link for the serving build. `who`: the phone's install id, or
        "dashboard". Raises TooMany past the hourly limits."""
        now = self._clock()
        mine = self._window(self._mints.setdefault(who, collections.deque()), now)
        everyone = self._window(self._all_mints, now)
        waits = ([mine[0]] if len(mine) >= MINTS_PER_PHONE else []) + (
            [everyone[0]] if len(everyone) >= MINTS_IN_ALL else [])
        if waits:
            raise TooMany(max(1, math.ceil(max(waits) + HOUR_S - now)))
        base = public_base()
        nonce = new_nonce()
        token, exp = mint(LINK, st.build.build, label_of(who), nonce, now)
        mine.append(now)
        everyone.append(now)
        # Kept with the link's use counts from the start: whose link it is,
        # and for which build, for `progress`.
        use = self._use(Ticket(LINK, st.build.build, exp, label_of(who), nonce), now)
        use.update(label=label_of(who), build=st.build.build)
        log.info("update link made (build %s, %s)", st.build.build,
                 DASHBOARD if who == DASHBOARD else _phone(label_of(who)))
        return {"build": st.build.build, "manifest_url": token_url(base, token, "manifest.plist"),
                "page_url": token_url(base, token), "expires_at": float(exp),
                "link_id": link_id(nonce)}

    def progress(self, link: str, who: str, phone_build: str | None = None) -> str:
        """How iOS's download of a phone's own link is going: "waiting" (no
        download of it yet), "started", "finished" (one went to its end),
        or "unknown" (not a link of this phone's, or one forgotten).

        iOS downloads a build once: an install it holds (the app stayed in
        front) is not downloaded again for a newer link. So a link not
        downloaded takes the word of this phone's download of the same
        build within the last hour, while the phone (`phone_build`) is
        still older than that build."""
        nonce = _nonce_of(link)
        use = self._uses.get(nonce) if nonce is not None else None
        now = self._clock()
        if use is None or use["prune_at"] <= now or use.get("label") != label_of(who):
            return "unknown"
        said = self._said(use)
        if said != "waiting" or not _older(phone_build, use.get("build")):
            return said
        for other in self._uses.values():
            if (other is not use and other.get("label") == use["label"]
                    and other.get("build") == use["build"]
                    and now - other.get("started_at", float("-inf")) < IPA_TTL_S):
                return self._said(other)
        return "waiting"

    @staticmethod
    def _said(use: dict) -> str:
        if "finished_at" in use:
            return "finished"
        return "started" if "started_at" in use else "waiting"

    # ----- the use caps -----
    def _use(self, ticket: Ticket, now: float) -> dict:
        for nonce in [n for n, u in self._uses.items() if u["prune_at"] <= now]:
            del self._uses[nonce]
        prune_at = ticket.exp + (IPA_TTL_S if ticket.kind == LINK else 0)
        use = self._uses.get(ticket.nonce)
        if use is None:
            if len(self._uses) >= MAX_LINKS_KEPT:
                del self._uses[min(self._uses, key=lambda n: self._uses[n]["prune_at"])]
            use = self._uses[ticket.nonce] = {"prune_at": prune_at}
        use["prune_at"] = max(use["prune_at"], prune_at)
        return use

    def _refused(self, reason: str, ticket: Ticket | None, now: float) -> JSONResponse:
        if ticket is None:
            # Nothing in it can be trusted: no build, no phone. At most once
            # a minute, so a scanner can't fill the log.
            if now >= self._log_quiet.get(reason, float("-inf")):
                self._log_quiet[reason] = now + 60
                log.info("update download refused: %s", reason)
        else:
            log.info("update download refused: %s (build %s, %s)", reason, ticket.build,
                     _phone(ticket.label))
        return _not_found()

    async def _admit(self, token: str, kind: int, now: float):
        """(ticket, state) for a token that verifies, the serving build's
        files and all; else the 404 to answer."""
        try:
            ticket = verify(token, kind, now)
        except Refused as refused:
            return None, self._refused(refused.reason, refused.ticket, now)
        st = await asyncio.to_thread(state)
        if st.serving is None or int(ticket.build) != int(st.serving):
            return None, self._refused("wrong_build", ticket, now)
        # push_refused: the dashboard's own link still installs it (the
        # phone was not offered it, and its owner chose to).
        if st.problem not in ("none", "push_refused") or st.build is None:
            return None, self._refused("files", ticket, now)
        return (ticket, st), None

    # ----- the routes -----
    async def page(self, token: str, *, head: bool) -> Response:
        now = self._clock()
        admitted, refusal = await self._admit(token, LINK, now)
        if refusal is not None:
            return refusal
        ticket, st = admitted
        what = "head_page" if head else "page"
        use = self._use(ticket, now)
        if use.get(what, 0) >= CAPS[what]:
            return self._refused("cap_head" if head else "cap_page", ticket, now)
        use[what] = use.get(what, 0) + 1
        base = public_base()
        body = page_body(st.build, token_url(base, token, "manifest.plist"), ticket.exp)
        if not head:
            log.info("update page opened (build %s, %s)", ticket.build, _phone(ticket.label))
        return _answer(body, "text/html; charset=utf-8", head)

    async def manifest(self, token: str, *, head: bool) -> Response:
        now = self._clock()
        admitted, refusal = await self._admit(token, LINK, now)
        if refusal is not None:
            return refusal
        ticket, st = admitted
        what = "head_manifest" if head else "manifest"
        use = self._use(ticket, now)
        if use.get(what, 0) >= CAPS[what]:
            return self._refused("cap_head" if head else "cap_manifest", ticket, now)
        use[what] = use.get(what, 0) + 1
        if head:
            ipa_token = "A" * TOKEN_CHARS        # the same length: the same Content-Length
        else:
            ipa_token, _ = mint(IPA, ticket.build, ticket.label, ticket.nonce, now)
            log.info("update manifest served (build %s, %s)", ticket.build, _phone(ticket.label))
        body = manifest_body(st.build, token_url(public_base(), ipa_token, IPA_NAME))
        return _answer(body, "text/xml", head)

    async def ipa(self, token: str, *, head: bool, range_header: str | None,
                  if_range: str | None = None) -> Response:
        now = self._clock()
        admitted, refusal = await self._admit(token, IPA, now)
        if refusal is not None:
            return refusal
        ticket, st = admitted
        try:
            stat = await asyncio.to_thread(os.stat, st.build.ipa)
        except OSError:
            return self._refused("files", ticket, now)
        # A Range that can't be served is no download: it uses up nothing.
        bad_range = _range_refusal(st.build.ipa, stat, range_header, if_range)
        if bad_range is not None:
            if now >= self._log_quiet.get("range", float("-inf")):
                self._log_quiet["range"] = now + 60
                log.info("update download range refused: %s (build %s, %s)",
                         bad_range.status_code, ticket.build, _phone(ticket.label))
            return bad_range
        resume = (not head and _range_used(st.build.ipa, stat, range_header, if_range)
                  and _starts_after_zero(range_header))
        what = "head_ipa" if head else "ipa_resume" if resume else "ipa_full"
        use = self._use(ticket, now)
        if use.get(what, 0) >= CAPS[what]:
            return self._refused({"head_ipa": "cap_head", "ipa_resume": "cap_ipa_resume",
                                  "ipa_full": "cap_ipa_full"}[what], ticket, now)
        # Limits for everyone, only once the token is good: 503, try later.
        full = self._window(self._full, now)
        any_ipa = self._window(self._ipa_any, now)
        if ((not head and self.streams >= MAX_STREAMS)
                or (what == "ipa_full" and len(full) >= MAX_FULL_PER_HOUR)
                or len(any_ipa) >= MAX_IPA_PER_HOUR):
            log.info("update download busy (build %s, %s)", ticket.build, _phone(ticket.label))
            return _busy()
        use[what] = use.get(what, 0) + 1
        any_ipa.append(now)
        if what == "ipa_full":
            full.append(now)
        phone = _phone(ticket.label)
        if head:
            return _Download(st.build.ipa, media_type="application/octet-stream",
                             headers=LINK_HEADERS, stat_result=stat, done=lambda finished: None)
        self.streams += 1
        use.setdefault("started_at", now)
        log.info("update download %s (build %s, %s)", "resumed" if resume else "started",
                 ticket.build, phone)

        def done(finished: bool) -> None:
            self.streams -= 1
            if finished:
                use.setdefault("finished_at", self._clock())
                log.info("update download finished (build %s, %s)", ticket.build, phone)

        return _Download(st.build.ipa, media_type="application/octet-stream",
                         headers=LINK_HEADERS, stat_result=stat, done=done)


def _answer(body: bytes, content_type: str, head: bool) -> Response:
    """The same headers for HEAD and GET, Content-Length included; HEAD
    with no body. The content type exactly as given (no charset added)."""
    headers = {**LINK_HEADERS, "content-type": content_type, "content-length": str(len(body))}
    return Response(b"" if head else body, headers=headers)


# ---------------------------------------------------------------------------
# The update notification
# ---------------------------------------------------------------------------

class Notices:
    """Tells each phone that is behind, once per build, and runs the
    production push check. `pusher` stands in for apns.send_alert_to in
    tests, `checker` for apns.check_production, `clock` for time.time."""

    def __init__(self, *, pusher=None, checker=None, clock=None):
        self._push = pusher or apns.send_alert_to
        self._check = checker or apns.check_production
        self._clock = clock or time.time
        self._failed: dict[tuple[str, str], int] = {}
        self._loop: asyncio.AbstractEventLoop | None = None
        self._wake: asyncio.Event | None = None
        self._checked_once = False
        self._check_started = float("-inf")

    def key_changed(self) -> None:
        """A key was saved: check it now, not at the next round. Safe from
        any thread (the key route is a plain def, run in the threadpool):
        the wake-up is set on run()'s own loop, as an asyncio.Event must be."""
        self._checked_once = False
        loop, wake = self._loop, self._wake
        if loop is not None and wake is not None:
            with contextlib.suppress(RuntimeError):       # that loop has closed
                loop.call_soon_threadsafe(wake.set)

    async def run(self) -> None:
        self._loop = asyncio.get_running_loop()
        self._wake = asyncio.Event()
        while True:
            for step, what in ((self.production_round, "production push check"),
                               (self.round, "update notice round")):
                try:
                    await step()
                except Exception:
                    log.exception("%s failed", what)
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._wake.wait(), ROUND_S)
            self._wake.clear()

    async def check_now(self) -> None:
        """Ask Apple whether it takes the key for production."""
        if not apns.is_configured():
            return
        self._check_started = self._clock()
        self._checked_once = True
        await self._check(now=self._check_started)

    async def production_round(self) -> None:
        """At startup and after a key is saved; again every RECHECK_S while
        Apple's answer is unknown."""
        if not apns.is_configured():
            return
        unknown = apns.production_push()["state"] == "unknown"
        if not self._checked_once or (unknown and self._clock() - self._check_started >= RECHECK_S):
            await self.check_now()

    async def round(self) -> list[str]:
        """Tell each phone that is behind, once per build. Returns the
        install ids told."""
        if not apns.is_configured():
            return []
        st = await asyncio.to_thread(state)
        if st.problem != "none" or st.build is None:
            return []
        serving = st.build.build
        told, names, missed = [], [], []
        for iid, device in sorted(apns.devices().items()):
            if not apns.gets_alerts(device):
                continue
            phone_build = device.get("app_build")
            if not isinstance(phone_build, str) or not available(st, phone_build):
                continue
            back = st.rollback_from is not None and int(phone_build) == int(st.rollback_from)
            # Keyed by what is offered: a phone once told of the build a
            # rollback goes back to has still not heard of the rollback.
            said = f"{serving}<{st.rollback_from}" if back else serving
            if device.get("update_said") == said or self._failed.get((iid, said), 0) >= MAX_TRIES:
                continue
            name = str(device.get("name") or "iPhone")
            try:
                error = await self._push(iid, TITLE, ROLLBACK_BODY if back else BODY,
                                         page=UPDATE_PAGE, kind=UPDATE_KIND)
            except Exception as failure:
                error = type(failure).__name__
            if error is None:
                apns.note_update_said(iid, said)
                told.append(iid)
                names.append(name)
            else:
                self._failed[(iid, said)] = self._failed.get((iid, said), 0) + 1
                missed.append(f"{name} ({error})")
        if told or missed:
            line = f"update notice for {APP_NAME} {st.build.version} ({serving})"
            if names:
                line += ": told " + ", ".join(names)
            if missed:
                line += ("; " if names else ": ") + "not delivered to " + ", ".join(missed)
            log.info("%s", line)
        return told


# ---------------------------------------------------------------------------
# The routes
# ---------------------------------------------------------------------------

# An install link's page, manifest and IPA: their token is the credential,
# so these are public (api_auth's extra_public_prefixes). With the trailing
# slash, so /api/app/update itself still needs a sign-in.
UPDATE_LINKS = "/api/app/update/"
# An install link's token in a path, for the access log.
_LINK_PATH = re.compile(r"^/api/app/update/[^/?]+")


class RedactLinkTokens(logging.Filter):
    """uvicorn's access log prints the full path, and an install link's
    path carries its token: written as /api/app/update/*** instead."""

    def filter(self, record: logging.LogRecord) -> bool:
        args = record.args
        if isinstance(args, tuple) and len(args) >= 3 and isinstance(args[2], str):
            record.args = (*args[:2], _LINK_PATH.sub("/api/app/update/***", args[2]), *args[3:])
        return True


def phone_of(request: Request) -> str | None:
    """The install id of the phone whose own token came with the request,
    whichever sign-in let it through (the app sends its browser cookies
    too, so the session may be what passed it)."""
    scheme, _, token = request.headers.get("authorization", "").partition(" ")
    if scheme.lower() != "bearer":
        return None
    return apns.install_for_api_token(token.strip())


def router(links: Links) -> APIRouter:
    """GET and POST /api/app/update, the dashboard's POST /api/update/link
    and the link's three routes."""
    routes = APIRouter()

    @routes.get("/api/app/update")
    async def api_app_update_check(request: Request, build: str | None = None,
                                   version: str | None = None, link: str | None = None):
        """Is there a newer build for a phone on `build`? A phone's own
        token also records its version and build: the only place a phone
        reports them. Anyone else gets the answer, and nothing is
        recorded. With `link` (the link_id of an install link the phone
        asked for), the phone also hears how iOS's download of it is
        going, in `install`."""
        if build is None or not QUERY_BUILD_RE.fullmatch(build):
            raise HTTPException(400, "build must be digits")
        if link is not None and not LINK_ID_RE.fullmatch(link):
            raise HTTPException(400, "link must be a link id")
        phone = await run_in_threadpool(phone_of, request)
        if phone is not None:
            await run_in_threadpool(apns.note_build, phone, version, build)
        st = await asyncio.to_thread(state)
        found = answer(st, build)
        if phone is not None and link is not None:
            found["install"] = {"download": links.progress(link, phone, build)}
        return found

    async def _install_link(who: str, *, refuse_push: bool):
        st = await asyncio.to_thread(state)
        if st.build is None:
            raise HTTPException(409, "no_build")
        if st.problem == "no_public_address":
            raise HTTPException(409, "no_public_address")
        if refuse_push and st.problem == "push_refused":
            raise HTTPException(409, "push_refused")
        try:
            made = links.mint_link(who, st)
        except TooMany as many:
            return JSONResponse({"detail": "too_many"}, status_code=429,
                                headers={"Retry-After": str(many.retry_after)})
        return JSONResponse(made, headers={"Cache-Control": "no-store"})

    @routes.post("/api/app/update")
    async def api_app_update_link(request: Request):
        """An install link for the published build, when Install is tapped
        (also for a phone that is not behind: a reinstall). The body is
        ignored."""
        phone = await run_in_threadpool(phone_of, request)
        return await _install_link(phone or DASHBOARD, refuse_push=True)

    @routes.post("/api/update/link")
    async def api_update_link(request: Request):
        """The same link for the dashboard, to open in Safari on a phone.
        Not under /api/app/, so an app token alone can't get one. Also
        under push_refused: whoever installs that way chose to."""
        return await _install_link(DASHBOARD, refuse_push=False)

    @routes.api_route(UPDATE_LINKS + "{token}/", methods=["GET", "HEAD"])
    async def api_update_page(token: str, request: Request):
        return await links.page(token, head=request.method == "HEAD")

    @routes.api_route(UPDATE_LINKS + "{token}/manifest.plist", methods=["GET", "HEAD"])
    async def api_update_manifest(token: str, request: Request):
        return await links.manifest(token, head=request.method == "HEAD")

    @routes.api_route(UPDATE_LINKS + "{token}/" + IPA_NAME, methods=["GET", "HEAD"])
    async def api_update_ipa(token: str, request: Request):
        return await links.ipa(token, head=request.method == "HEAD",
                               range_header=request.headers.get("range"),
                               if_range=request.headers.get("if-range"))

    return routes


# ---------------------------------------------------------------------------
# python -m app_update status
# ---------------------------------------------------------------------------

def status() -> dict:
    """For publish.sh: whether the monitor can serve a build. No hostname,
    path, key ID or token. `builds_mounted` false: the container has no
    builds folder at all (the NAS's docker-compose.yml lacks the volume);
    `builds_readable` false with it mounted: it can't read the folder."""
    st = state()
    push = apns.production_push()
    return {"problem": st.problem, "serving_build": st.serving,
            "production_push": push["state"], "production_reason": push["reason"],
            "public_url": "ok" if public_base() else "missing",
            "builds_mounted": builds_mounted(),
            "builds_readable": builds_readable(st)}


def main(argv: list[str]) -> int:
    if argv != ["status"]:
        print("usage: python -m app_update status", file=sys.stderr)
        return 2
    print(json.dumps(status(), separators=(",", ":")))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
