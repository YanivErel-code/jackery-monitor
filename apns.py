"""Apple push for the iOS app: alerts and Live Activity updates.

Three parts:

* The signing key from the Apple developer account (a .p8 file), kept
  encrypted in /data/apns.json with its Team ID, Key ID and the app's
  bundle ID.
* The phones that have the app installed, in /data/app-devices.json.
  Each registers itself and its push tokens after sign-in.
* Senders: `send_alert()` for ordinary notifications (`send_alert_to()`
  for one phone),
  `live_start()` / `live_update()` / `live_end()` for the charging
  Live Activity on the lock screen, and `reload_widgets()` to make the
  widgets refresh.

Apple only accepts HTTP/2, and tells us when a token is dead (410, or 400
BadDeviceToken); dead tokens are dropped so they are not retried forever.

The updater (app_update.py) also keeps on each phone's record the version
and build it last reported (`app_version`, `app_build`, from its update
check) and what it was last told about (`update_said`). A phone cannot set
them by registering.

A phone moves between Apple's two push services when a cable (development)
build is replaced by a published (ad hoc, production) one, or back: its
old tokens belong to the old service, so a registration that changes the
environment drops each token it doesn't send anew (`_register`). Whether
Apple takes the key for production at all is `check_production`, kept
with the Key ID in /data/apns-production.json (`production_push`): the
updater holds a production build back until it has.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import threading
import time
from typing import Any

import httpx
from Crypto.Hash import SHA256
from Crypto.PublicKey import ECC
from Crypto.Signature import DSS

import crypto_util

log = logging.getLogger("apns")

HOSTS = {"production": "https://api.push.apple.com",
         "development": "https://api.sandbox.push.apple.com"}
PROVIDER_TOKEN_TTL_S = 50 * 60        # Apple rejects tokens older than an hour
LIVE_ACTIVITY_TYPE = "ChargingAttributes"
LIVE_STALE_AFTER_S = 30 * 60
ENDED_REPORT_WINDOW_S = 120
TOKEN_RE = re.compile(r"^[0-9a-fA-F]{32,400}$")
ID_RE = re.compile(r"^[A-Za-z0-9-]{8,64}$")
DEAD_TOKEN_REASONS = {"BadDeviceToken", "Unregistered", "ExpiredToken", "DeviceTokenNotForTopic"}
NO_KEY = "Push is not set up yet: the Apple push key is missing."
NO_PHONE = "No phone is registered. Open the Jackery app and allow notifications."
UNREACHABLE = "Could not reach Apple"
# The production check (check_production): one background push to this
# made-up token, first on the sandbox, then on production. Apple answers
# BadDeviceToken when it accepted the key and rejected only the token.
PRODUCTION_PROBE_TOKEN = hashlib.sha256(b"jackery/production-check").hexdigest()
PRODUCTION_CHECK_TIMEOUT_S = 20.0
REFUSED_TOPIC_REASONS = {"TopicDisallowed", "BadTopic"}
BOTH_HOSTS_REFUSED = "the key is refused on both hosts"
TOKEN_FIELDS = ("push_token", "start_token", "activity_token", "widget_token")
# A token Apple took only on the other push service than its phone's
# `environment`: that service, under "<field>_environment". iOS 27.3 handed
# a published (production) copy of the app a test-service Live Activity
# start token, while its alert token was production (2026-12).
OTHER_ENVIRONMENT = {"production": "development", "development": "production"}
# What a phone reports about itself on its update check (app_update.py).
APP_BUILD_RE = re.compile(r"[0-9]{1,14}")
APP_VERSION_RE = re.compile(r"[0-9A-Za-z.\-]{1,20}")
# app-devices.json is read, changed and written back from the thread pool
# (the routes) and the event loop (dropping a dead token): one at a time.
_devices_lock = threading.RLock()

_provider_token: tuple[str, float, str] | None = None     # (jwt, issued_at, key_id)


def _config_file() -> str:
    return os.environ.get("JACKERY_APNS_FILE", "/data/apns.json")


def _devices_file() -> str:
    return os.environ.get("JACKERY_APP_DEVICES_FILE", "/data/app-devices.json")


def _production_file() -> str:
    """The last production check's answer, with the Key ID it was made
    with. On disk rather than only in memory, so `python -m app_update
    status` (another process, for publish.sh) sees it too."""
    return os.environ.get("JACKERY_APNS_PRODUCTION_FILE", "/data/apns-production.json")


def _read(path: str) -> dict:
    try:
        with open(path) as handle:
            data = json.load(handle)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _write(path: str, data: dict) -> None:
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    tmp = f"{path}.tmp"
    with open(tmp, "w") as handle:
        json.dump(data, handle, indent=2, sort_keys=True)
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    os.replace(tmp, path)


# ---- signing key ------------------------------------------------------

def _load_key(pem: str) -> ECC.EccKey:
    try:
        key = ECC.import_key(pem)
    except (ValueError, TypeError, IndexError):
        raise ValueError("That is not a valid .p8 key file.") from None
    if not key.has_private() or key.curve not in ("NIST P-256", "p256", "P-256", "prime256v1", "secp256r1"):
        raise ValueError("The key must be the private APNs key from Apple (a P-256 .p8 file).")
    return key


def save_key(team_id: str, key_id: str, bundle_id: str, key_pem: str) -> None:
    """Validate and store the Apple push key. Raises ValueError with a
    plain message when something is off."""
    global _provider_token
    team_id, key_id, bundle_id = (str(v or "").strip() for v in (team_id, key_id, bundle_id))
    if not re.match(r"^[A-Z0-9]{10}$", team_id):
        raise ValueError("The Team ID is 10 letters and numbers, such as A1B2C3D4E5.")
    if not re.match(r"^[A-Z0-9]{10}$", key_id):
        raise ValueError("The Key ID is 10 letters and numbers, shown next to the key on Apple's site.")
    if not re.match(r"^[A-Za-z0-9.-]{3,155}$", bundle_id):
        raise ValueError("The bundle ID looks like com.example.app.")
    _load_key(str(key_pem or ""))
    _write(_config_file(), {"team_id": team_id, "key_id": key_id, "bundle_id": bundle_id,
                            "key": crypto_util.encrypt(str(key_pem).encode())})
    _provider_token = None
    _forget_production()


def remove_key() -> None:
    global _provider_token
    try:
        os.remove(_config_file())
    except FileNotFoundError:
        pass
    _provider_token = None
    _forget_production()


def _config() -> dict | None:
    stored = _read(_config_file())
    if not all(stored.get(k) for k in ("team_id", "key_id", "bundle_id", "key")):
        return None
    return stored


def is_configured() -> bool:
    return _config() is not None


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


def provider_token(config: dict, now: float | None = None) -> str:
    """The signed token Apple wants on every request. Reused for most of
    an hour: Apple rejects both stale tokens and ones minted too often."""
    global _provider_token
    now = time.time() if now is None else now
    if (_provider_token and _provider_token[2] == config["key_id"]
            and 0 <= now - _provider_token[1] < PROVIDER_TOKEN_TTL_S):
        return _provider_token[0]
    pem = crypto_util.decrypt(config["key"])
    if not pem:
        raise ValueError("The stored Apple push key could not be read; upload it again.")
    key = _load_key(pem.decode())
    head = _b64url(json.dumps({"alg": "ES256", "kid": config["key_id"]}, separators=(",", ":")).encode())
    body = _b64url(json.dumps({"iss": config["team_id"], "iat": int(now)}, separators=(",", ":")).encode())
    signing_input = f"{head}.{body}".encode()
    signature = DSS.new(key, "fips-186-3", encoding="binary").sign(SHA256.new(signing_input))
    token = f"{head}.{body}.{_b64url(signature)}"
    _provider_token = (token, now, config["key_id"])
    return token


# ---- phones -----------------------------------------------------------

def devices() -> dict[str, dict]:
    return {k: v for k, v in (_read(_devices_file()).get("devices") or {}).items() if isinstance(v, dict)}


def _save_devices(found: dict[str, dict]) -> None:
    _write(_devices_file(), {"devices": found})


def register_device(install_id: str, patch: dict[str, Any], now: float | None = None) -> dict:
    """Add a phone or update its tokens. A token given as "" clears it;
    a token not mentioned is kept."""
    install_id = str(install_id or "")
    if not ID_RE.match(install_id):
        raise ValueError("install_id must be the app's install identifier.")
    with _devices_lock:
        return _register(install_id, patch, now)


def _register(install_id: str, patch: dict[str, Any], now: float | None) -> dict:
    found = devices()
    stored = found.get(install_id) or {}
    device = {"environment": "production", "name": "iPhone", **stored}
    moved = False
    if "environment" in patch:
        if not isinstance(patch["environment"], str) or patch["environment"] not in HOSTS:
            raise ValueError("environment must be production or development.")
        # A phone that moved to the other Apple push service (a cable build
        # replaced by a published one, or back): the tokens it had belong
        # to the old one.
        moved = "environment" in stored and stored["environment"] != patch["environment"]
        device["environment"] = patch["environment"]
    if "name" in patch:
        device["name"] = str(patch["name"] or "iPhone")[:60]
    for field in TOKEN_FIELDS:
        if field in patch:
            token = str(patch[field] or "")
            if token and not TOKEN_RE.match(token):
                raise ValueError(f"{field} is not a valid push token.")
            device[field] = token or None
        # The environment changed: without a new token the old one is
        # dropped (nothing goes to the wrong service meanwhile), and the
        # old token sent again with the new environment is not kept.
        if moved and (field not in patch or device.get(field) == stored.get(field)):
            device[field] = None
        # Which service took a token is known only for that token.
        if moved or device.get(field) != stored.get(field):
            device.pop(_environment_key(field), None)
    device["updated_ts"] = time.time() if now is None else now
    # A card the monitor ended itself also reports as dismissed; that is not the owner's doing.
    if patch.get("activity_gone") == "dismissed" and device["updated_ts"] - device.get("ended_ts", 0) > ENDED_REPORT_WINDOW_S:
        # The owner swiped the lock-screen card away: do not bring it back
        # for this charging session.
        device["activity_dismissed_ts"] = device["updated_ts"]
    found[install_id] = device
    _save_devices(found)
    return device


def issue_api_token(install_id: str, now: float | None = None) -> str:
    """A long-lived token that lets this install call /api/app/* without
    the browser sign-in, so widgets keep working after that sign-in
    expires. Only its hash is stored; issuing again replaces the old one,
    and removing the phone revokes it."""
    if not ID_RE.match(str(install_id or "")):
        raise ValueError("install_id must be the app's install identifier.")
    token = secrets.token_urlsafe(32)
    with _devices_lock:
        found = devices()
        device = found.get(install_id) or {"environment": "production", "name": "iPhone"}
        device["api_token_sha256"] = hashlib.sha256(token.encode()).hexdigest()
        device["updated_ts"] = time.time() if now is None else now
        found[install_id] = device
        _save_devices(found)
    return token


def install_for_api_token(token: str | None) -> str | None:
    """The install id whose token this is, or None."""
    if not token:
        return None
    digest = hashlib.sha256(token.encode()).hexdigest()
    found = None
    for install_id, device in devices().items():
        # Every record is compared: the time taken says nothing of which matched.
        if hmac.compare_digest(digest, device.get("api_token_sha256") or "") and found is None:
            found = install_id
    return found


def verify_api_token(token: str | None) -> bool:
    return install_for_api_token(token) is not None


def _sound_build(build) -> str | None:
    return build if isinstance(build, str) and APP_BUILD_RE.fullmatch(build) else None


def note_build(install_id: str, version, build) -> None:
    """What the phone said on its update check: its app's version and
    build (app_update.py). A version that is not one is ignored, the build
    is kept. Written only when it changed, and never raises into the
    request."""
    build = _sound_build(build)
    if build is None:
        return
    version = version if isinstance(version, str) and APP_VERSION_RE.fullmatch(version) else None
    try:
        with _devices_lock:
            found = devices()
            device = found.get(str(install_id or ""))
            if not device:
                return
            changed = {"app_build": build, **({"app_version": version} if version else {})}
            if all(device.get(k) == v for k, v in changed.items()):
                return
            device.update(changed)
            _save_devices(found)
    except Exception as error:
        log.warning("could not note a phone's app build: %s", type(error).__name__)


def note_update_said(install_id: str, offer: str) -> None:
    """The phone was told of this offer (app_update.Notices: a build, or a
    rollback to one): never again."""
    with _devices_lock:
        found = devices()
        device = found.get(install_id)
        if device and device.get("update_said") != offer:
            device["update_said"] = offer
            _save_devices(found)


def gets_alerts(device: dict) -> bool:
    """Has a push token for notifications."""
    return bool(device.get("push_token"))


def remove_device(install_id: str) -> bool:
    with _devices_lock:
        found = devices()
        if install_id not in found:
            return False
        del found[install_id]
        _save_devices(found)
    return True


def _environment_key(field: str) -> str:
    return f"{field}_environment"


def token_environment(device: dict, field: str) -> str:
    """The push service this phone's `field` token goes to: the one Apple
    took it on, else the phone's own."""
    home = device.get("environment") or "production"
    found = device.get(_environment_key(field))
    return found if found in HOSTS else home


def _forget_token(install_id: str, field: str, token: str) -> None:
    with _devices_lock:
        found = devices()
        device = found.get(install_id)
        if device and device.get(field) == token:
            device[field] = None
            device.pop(_environment_key(field), None)
            _save_devices(found)


def _note_token_environment(install_id: str, field: str, token: str, environment: str) -> None:
    """Apple took this token on `environment`: send it there from now on
    (kept only while the phone still has this token)."""
    with _devices_lock:
        found = devices()
        device = found.get(install_id)
        if not device or device.get(field) != token:
            return
        key = _environment_key(field)
        if environment == (device.get("environment") or "production"):
            device.pop(key, None)
        else:
            device[key] = environment
        _save_devices(found)
    log.info("%s for %s goes to the %s push service", field, device.get("name"), environment)


def clear_activity_tokens(*, ended_ts: float | None = None) -> None:
    """A new Live Activity gets new tokens; the old ones are useless.
    `ended_ts` notes that the monitor ended the card itself."""
    with _devices_lock:
        found = devices()
        if any(d.get("activity_token") for d in found.values()):
            for device in found.values():
                if ended_ts is not None and device.get("activity_token"):
                    device["ended_ts"] = ended_ts
                device["activity_token"] = None
                device.pop(_environment_key("activity_token"), None)
            _save_devices(found)


def public_status() -> dict[str, Any]:
    """For the Settings page. Never includes the key or any token."""
    config = _config() or {}
    return {
        "configured": bool(config),
        "team_id": config.get("team_id"), "key_id": config.get("key_id"), "bundle_id": config.get("bundle_id"),
        "devices": [{"install_id": install_id, "name": d.get("name"), "environment": d.get("environment"),
                     "updated_ts": d.get("updated_ts"), "alerts": bool(d.get("push_token")),
                     "app_version": d.get("app_version"), "app_build": _sound_build(d.get("app_build")),
                     "live_activity": bool(d.get("start_token")), "widgets": bool(d.get("widget_token"))}
                    for install_id, d in sorted(devices().items(), key=lambda kv: -(kv[1].get("updated_ts") or 0))],
    }


# ---- sending ----------------------------------------------------------

def alert_payload(title: str, message: str, *, priority: str, rule: str, page: str | None = None,
                  kind: str | None = None) -> dict:
    """`page` is the dashboard page the app opens when the notification is
    tapped; `kind` tells the app what else the tap means ("update": install
    the published build). A low-priority notification is delivered
    silently: it waits in Notification Centre without lighting the screen
    or making a sound."""
    aps: dict[str, Any] = {"alert": {"title": title, "body": message}, "thread-id": rule}
    if priority == "low":
        aps["interruption-level"] = "passive"
    else:
        aps["sound"] = "default"
        aps["interruption-level"] = "time-sensitive" if priority in ("high", "urgent") else "active"
    payload: dict[str, Any] = {"aps": aps}
    if page:
        payload["page"] = page
    if kind:
        payload["kind"] = kind
    return payload


def live_payload(event: str, content: dict, now: float, *, device_name: str | None = None,
                 alert: tuple[str, str] | None = None) -> dict:
    """`content` must match the app's ChargingAttributes.ContentState
    field for field, or the phone silently ignores the push. An ended
    card leaves the lock screen at once: the monitor keeps a finished
    card up by not ending it yet (see `alerts.live_step`)."""
    aps: dict[str, Any] = {"timestamp": int(now), "event": event, "content-state": content}
    if event == "start":
        aps["attributes-type"] = LIVE_ACTIVITY_TYPE
        aps["attributes"] = {"deviceName": device_name or "Jackery"}
        title, body = alert or ("Jackery", content.get("status") or "")
        aps["alert"] = {"title": title, "body": body}
    if event == "end":
        aps["dismissal-date"] = int(now)
    else:
        aps["stale-date"] = int(now + LIVE_STALE_AFTER_S)
    return {"aps": aps}


async def _post(client: httpx.AsyncClient, config: dict, environment: str, token: str,
                payload: dict, *, push_type: str, priority: int, collapse_id: str | None = None,
                now: float | None = None, status: list[int] | None = None) -> tuple[bool, str | None]:
    """One push. Returns (delivered, reason). The reason is Apple's own
    word, such as BadDeviceToken, or a short description of a network
    failure. `status` gets the HTTP status when Apple answered."""
    # Live Activity and widget pushes each have a topic of their own.
    topic = config["bundle_id"] + (f".push-type.{push_type}" if push_type in ("liveactivity", "widgets") else "")
    headers = {"authorization": f"bearer {provider_token(config, now)}", "apns-topic": topic,
               "apns-push-type": push_type, "apns-priority": str(priority)}
    if collapse_id:
        headers["apns-collapse-id"] = collapse_id[:64]
    try:
        response = await client.post(f"{HOSTS[environment]}/3/device/{token}", headers=headers, json=payload)
    except httpx.HTTPError as error:
        return False, f"{UNREACHABLE}: {type(error).__name__}"
    if status is not None:
        status.append(response.status_code)
    if response.status_code == 200:
        return True, None
    try:
        reason = response.json().get("reason") or f"HTTP {response.status_code}"
    except ValueError:
        reason = f"HTTP {response.status_code}"
    return False, reason


async def _send_to_all(field: str, payload: dict, *, push_type: str, priority: int,
                       collapse_id: str | None = None, only=None, install: str | None = None,
                       client: httpx.AsyncClient | None = None) -> str | None:
    """Push to every phone that has a token of this kind (`install`: to
    that phone only). Returns None if at least one phone accepted it,
    otherwise why nothing was delivered."""
    config = _config()
    if not config:
        return NO_KEY
    targets = [(install_id, d) for install_id, d in devices().items()
               if d.get(field) and (only is None or only(d)) and (install is None or install_id == install)]
    if not targets:
        return NO_PHONE
    owned = client is None
    client = client or httpx.AsyncClient(http2=True, timeout=10)
    delivered, reasons = 0, []
    try:
        for install_id, device in targets:
            token = device[field]
            environment = token_environment(device, field)
            ok, reason = await _post(client, config, environment, token, payload,
                                     push_type=push_type, priority=priority, collapse_id=collapse_id)
            if not ok and reason == "BadDeviceToken":
                # Not a token of this service; it may be one of the other's
                # (see OTHER_ENVIRONMENT). Dropped if that one refuses it
                # too, or refuses the key itself (a key for one service
                # only can never deliver it); kept if it could not answer.
                other = OTHER_ENVIRONMENT[environment]
                status: list[int] = []
                ok, other_reason = await _post(client, config, other, token, payload, push_type=push_type,
                                               priority=priority, collapse_id=collapse_id, status=status)
                if ok:
                    _note_token_environment(install_id, field, token, other)
                elif status != [403] and other_reason not in REFUSED_TOPIC_REASONS:
                    reason = other_reason
            if ok:
                delivered += 1
                continue
            reasons.append(reason or "unknown")
            if reason in DEAD_TOKEN_REASONS:
                log.info("dropping %s for %s: %s", field, device.get("name"), reason)
                _forget_token(install_id, field, device[field])
    finally:
        if owned:
            await client.aclose()
    return None if delivered else "Apple refused it: " + ", ".join(sorted(set(reasons)))


async def send_alert(title: str, message: str, *, priority: str = "default", rule: str = "alert",
                     page: str | None = None, client: httpx.AsyncClient | None = None) -> str | None:
    return await _send_to_all(
        "push_token", alert_payload(title, message, priority=priority, rule=rule, page=page),
        push_type="alert", priority=5 if priority == "low" else 10, collapse_id=rule, client=client)


async def send_alert_to(install_id: str, title: str, message: str, *, page: str | None = None,
                        kind: str | None = None, client: httpx.AsyncClient | None = None) -> str | None:
    """One notification to one phone (app_update.Notices)."""
    return await _send_to_all(
        "push_token", alert_payload(title, message, priority="default", rule=kind or "alert",
                                    page=page, kind=kind),
        push_type="alert", priority=10, collapse_id=kind, install=install_id, client=client)


async def reload_widgets(*, client: httpx.AsyncClient | None = None) -> str | None:
    """Ask the phone to refresh its home-screen and lock-screen widgets
    now. iOS budgets these and may delay or skip one."""
    return await _send_to_all("widget_token", {"aps": {"content-changed": True}},
                              push_type="widgets", priority=5, client=client)


async def live_start(content: dict, *, device_name: str | None, alert: tuple[str, str],
                     now: float | None = None, only_missing: bool = False,
                     client: httpx.AsyncClient | None = None) -> str | None:
    """Start the card on every phone. `only_missing` restarts it just on
    phones that have lost theirs (an app update removes it), leaving a
    card that is still showing alone."""
    now = time.time() if now is None else now
    if not only_missing:
        clear_activity_tokens()
    return await _send_to_all(
        "start_token", live_payload("start", content, now, device_name=device_name, alert=alert),
        push_type="liveactivity", priority=10, client=client,
        only=(lambda d: not d.get("activity_token")) if only_missing else None)


async def live_update(content: dict, *, now: float | None = None,
                      client: httpx.AsyncClient | None = None) -> str | None:
    now = time.time() if now is None else now
    return await _send_to_all("activity_token", live_payload("update", content, now),
                              push_type="liveactivity", priority=5, client=client)


async def live_end(content: dict, *, now: float | None = None,
                   client: httpx.AsyncClient | None = None) -> str | None:
    """End the card and take it off the lock screen."""
    now = time.time() if now is None else now
    error = await _send_to_all("activity_token", live_payload("end", content, now),
                               push_type="liveactivity", priority=10, client=client)
    clear_activity_tokens(ended_ts=now)
    return error


# ---- may the key push to production? ----------------------------------

def _forget_production() -> None:
    with contextlib.suppress(FileNotFoundError):
        os.remove(_production_file())


def production_push() -> dict[str, Any]:
    """`state`: "allowed" (Apple took the key on production), "refused"
    (with Apple's `reason`), "unknown" (not checked yet with this key, or
    Apple could not be asked) or "no_key"; `checked_at`, when it was last
    asked. A result made with another Key ID counts as unknown."""
    config = _config()
    if not config:
        return {"state": "no_key", "reason": None, "checked_at": None}
    found = _read(_production_file())
    state = found.get("state")
    if found.get("key_id") != config["key_id"] or state not in ("allowed", "refused", "unknown"):
        return {"state": "unknown", "reason": None, "checked_at": None}
    reason = found.get("reason") if state == "refused" and isinstance(found.get("reason"), str) else None
    checked = found.get("checked_at")
    checked = float(checked) if isinstance(checked, int | float) and not isinstance(checked, bool) else None
    return {"state": state, "reason": reason, "checked_at": checked}


async def _probe(client: httpx.AsyncClient, config: dict, environment: str,
                 now: float) -> tuple[int | None, str | None]:
    status: list[int] = []
    _, reason = await _post(client, config, environment, PRODUCTION_PROBE_TOKEN,
                            {"aps": {"content-available": 1}}, push_type="background",
                            priority=5, now=now, status=status)
    return (status[0] if status else None), reason


def _classify(sandbox: tuple[int | None, str | None],
              production: tuple[int | None, str | None]) -> tuple[str, str | None, str]:
    """(state, reason, what to log)."""
    (sb_status, sb_reason), (pr_status, pr_reason) = sandbox, production
    if pr_status == 400 and pr_reason == "BadDeviceToken":
        return "allowed", None, "allowed"
    if sb_status == 403 and pr_status == 403:
        return "refused", BOTH_HOSTS_REFUSED, f"refused ({BOTH_HOSTS_REFUSED})"
    if sb_status == 400 and sb_reason == "BadDeviceToken" and (
            pr_status == 403 or (pr_status == 400 and pr_reason in REFUSED_TOPIC_REASONS)):
        return "refused", pr_reason, f"refused ({pr_reason})"
    if pr_status is None and pr_reason and pr_reason.startswith(f"{UNREACHABLE}: "):
        why = pr_reason.split(": ", 1)[1]
    elif sb_status is None and sb_reason and sb_reason.startswith(f"{UNREACHABLE}: "):
        why = sb_reason.split(": ", 1)[1]
    else:
        why = pr_reason or "no answer"
    return "unknown", None, f"unknown ({why})"


async def _check_production(config: dict, client: httpx.AsyncClient | None,
                            now: float) -> tuple[str, str | None, str]:
    global _provider_token
    owned = client is None
    client = client or httpx.AsyncClient(http2=True, timeout=10)
    try:
        for attempt in (1, 2):
            try:
                provider_token(config, now)
            except ValueError:
                return "unknown", None, "unknown (the key can't be read)"
            sandbox = await _probe(client, config, "development", now)
            production = await _probe(client, config, "production", now)
            if attempt == 1 and "ExpiredProviderToken" in (sandbox[1], production[1]):
                _provider_token = None           # sign a new one and ask once more
                continue
            return _classify(sandbox, production)
    finally:
        if owned:
            await client.aclose()
    raise AssertionError("unreachable")       # pragma: no cover


async def check_production(client: httpx.AsyncClient | None = None,
                           now: float | None = None) -> tuple[str, str | None]:
    """Whether Apple takes the stored key for production push: one
    background push to PRODUCTION_PROBE_TOKEN on the sandbox, then on
    production (never through _send_to_all: no phone's record changes, no
    token is dropped). Production answering BadDeviceToken: "allowed".
    Production refusing the key (403, or TopicDisallowed / BadTopic) while
    the sandbox took it: "refused" with Apple's reason; both hosts
    answering 403: "refused", the key itself is bad. An expired signed
    token is signed again once. Anything else: "unknown". The answer is
    kept with the Key ID (production_push) and said in one log line, which
    never holds the made-up token or the key. Never raises."""
    config = _config()
    if not config:
        return "no_key", None
    now = time.time() if now is None else now
    try:
        state, reason, said = await asyncio.wait_for(_check_production(config, client, now),
                                                     PRODUCTION_CHECK_TIMEOUT_S)
    except TimeoutError:
        state, reason, said = "unknown", None, "unknown (TimeoutError)"
    except Exception as error:
        state, reason, said = "unknown", None, f"unknown ({type(error).__name__})"
    try:
        _write(_production_file(), {"key_id": config["key_id"], "state": state,
                                    "reason": reason, "checked_at": now})
    except OSError as error:
        log.warning("could not keep the production push answer: %s", type(error).__name__)
    log.info("production push: %s", said)
    return state, reason
