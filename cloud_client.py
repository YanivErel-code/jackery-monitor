"""
Jackery cloud API client (US region).

Reverse-engineered from:
  - https://qiita.com/Hsky16/items/c163137265a87186ac39
  - https://note.com/kotobuki157/n/n4b977c03f88b
  - https://github.com/theak/jackery-homeassistant

Auth flow:
  1. POST /v1/auth/login   query string carries:
       aesEncryptData = AES-ECB-PKCS7(plaintext=login_json, key=fixed 16-byte key)
       rsaForAesKey   = RSA-PKCS1v15(aes_key, public_key)
     body is a multipart/form-data with an empty 'file' field (Alamofire quirk).
     response: { code: 0, msg: "SUCCESS", token: "<jwt>" }
  2. GET  /v1/device/list                                   -> list of devices
  3. GET  /v1/device/property?deviceId=<id>                 -> properties dict

Token lifetime — empirical findings 2026-05-13:
  - HTTP tokens are JWTs with a 30-day `exp` claim (decoded from the
    header.payload). Under normal conditions the token persists for that
    full duration — a single login can serve thousands of polls.
  - The cloud returns 200 OK with body {code:10402, msg:"Token expires"}
    ONLY when our session has been kicked by another login on the same
    account. It's not a TTL signal — it's a contention signal. (We
    initially misread it as TTL because a leaked credential was
    constantly invalidating us every ~5s; with clean creds the kick
    never happens unless the user signs into the phone app or another
    bridge instance runs.)
  - Codes 401 / 1001 / 1002 are the legacy contention signals; same
    semantics as 10402. All four are treated identically: cool down,
    let the contender keep the session, retry after the configured
    `session_contested_cooldown_s` (default 60s).
  - There is NO refresh endpoint. Probed all common variants — they
    either 404 or return 10402. /v1/auth/* requires the AES+RSA-
    encrypted login flow. The MQTT password isn't a stand-in HTTP
    token either.
  - MQTT pushes flow independently throughout (separate auth/connection)
    so live `ip`/`op` deltas keep arriving even while HTTP is paused
    during a contested-session cooldown.

The properties dict shape matches BLE (rb, bt, ip, op, acip, acov, acohz, oac, odc, odcu, odcc, ec, ot, it, ...),
so we reuse the same _portable_status_to_dict adapter from device_client.

MQTT vs HTTP coverage — HTTP `/v1/device/property` returns the full
~34-field property dict. MQTT usually pushes dynamic power fields and
can also include `rb` (battery %), depending on the device/firmware.
Coverage varies, so HTTP polling still fills fields absent from pushes.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import time
import uuid
from dataclasses import dataclass
from typing import Any, ClassVar

import httpx
from Cryptodome.Cipher import AES, PKCS1_v1_5
from Cryptodome.PublicKey import RSA
from Cryptodome.Util.Padding import pad

from errors import ConfigError, IntegrationError

log = logging.getLogger("cloud_client")

BASE_URL = "https://iot.jackeryapp.com"
LOGIN_PUBLIC_KEY_B64 = (
    "MIGfMA0GCSqGSIb3DQEBAQUAA4GNADCBiQKBgQCVmzgJy/4XolxPnkfu32YtJqYG"
    "FLYqf9/rnVgURJED+8J9J3Pccd6+9L97/+7COZE5OkejsgOkqeLNC9C3r5mhpE4z"
    "k/HStss7Q8/5DqkGD1annQ+eoICo3oi0dITZ0Qll56Dowb8lXi6WHViVDdih/oeU"
    "wVJY89uJNtTWrz7t7QIDAQAB"
)
AES_KEY = b"1234567890123456"  # fixed key per reverse-engineered protocol

DEFAULT_HEADERS = {
    "accept": "*/*",
    "app_version": "2.0.2",
    "sys_version": "26.4.2",
    "platform": "1",  # 1 = iOS
    "accept-language": "en-US",
    "accept-encoding": "br;q=1.0, gzip;q=0.9, deflate;q=0.8",
    "user-agent": "DxPowerProject/2.0.2 (com.hb.jackery; build:3; iOS 26.4.2) Alamofire/5.11.2",
    "model": "iPhone18,4",
}

CLOUD_POLL_INTERVAL_S = 60
PACK_CACHE_TTL_S = 120


@dataclass
class CloudDevice:
    device_id: str
    name: str
    model_code: int
    model_name: str
    device_sn: str


class CloudAuthError(IntegrationError, RuntimeError):
    """Cloud-side auth failed. Could be config (bad creds) or transient
    (rate-limited, session contested). Subtypes narrow this when known."""


class SessionContestedError(CloudAuthError):
    """Raised when the cloud rejects our token (401/1001/1002).

    This usually means another device (e.g. the official Jackery iOS app)
    just signed in on the same account and invalidated our session. We
    deliberately don't auto-relogin here — that creates a token war that
    keeps booting the user out of the phone app. The caller decides whether
    to back off or reclaim immediately.

    Note: not a TransientError — re-login fixes it but at the cost of
    invalidating the user's phone-app session, so callers must opt in
    rather than retrying blindly.
    """
    pass


class CloudCredentialsError(CloudAuthError, ConfigError):
    """The saved Jackery cloud email/password is wrong (not just stale).
    Don't retry; surface to the user."""
    pass


class JackeryCloudClient:
    """Async, single-account Jackery cloud client. Auto-relogins on token expiry."""

    def __init__(self, email: str, password: str, region: str = "US",
                 android_id: str = "abcd1234567890ef") -> None:
        self.email = email
        self.password = password
        self.region = region
        self.android_id = android_id
        self.token: str | None = None
        # Captured from the login response — needed for MQTT control commands.
        # mqtt_password is the base64-encoded 32-byte AES-256 key the cloud
        # gives us to derive the MQTT broker password from.
        self.user_id: str | None = None
        self.mqtt_password: str | None = None
        self.devices: list[CloudDevice] = []
        self._http: httpx.AsyncClient | None = None
        self._lock = asyncio.Lock()
        self._mac_id = self._generate_mac_id()
        # Lazy-initialised MQTT publisher (paho-mqtt). Connects on first
        # publish_command and stays alive until the cloud client closes.
        self._mqtt = None  # type: ignore[var-annotated]
        # Per-device pack cache populated from MQTT SubDevicePropertyChange
        # pushes. Fresher than any HTTP call — short-circuits fetch_battery_packs.
        self.pack_cache_by_sn: dict[str, list[dict[str, Any]]] = {}
        self.pack_cache_ts_by_sn: dict[str, float] = {}
        self.pack_cache_source_by_sn: dict[str, str] = {}
        self.pack_cache_revision_by_sn: dict[str, int] = {}

    # ---- internals ----
    def _generate_mac_id(self) -> str:
        # Match the reference Android UDID derivation (Hsky16 / theak/jackery-homeassistant):
        #   prefix "2" + md5-uuidv3(android_id) when android_id is valid,
        #   prefix "9" + random uuid otherwise.
        # Using the documented default ("abcd1234567890ef") matches the working HA flow.
        if self.android_id and self.android_id != "9774d56d682e549c":
            md5 = hashlib.md5(self.android_id.encode("utf-8")).digest()
            u = uuid.UUID(bytes=md5, version=3)
            return "2" + str(u).replace("-", "")
        random_uuid_str = str(uuid.uuid4()).replace("-", "")
        return "9" + random_uuid_str

    @staticmethod
    def _aes_encrypt(plaintext: str) -> str:
        cipher = AES.new(AES_KEY, AES.MODE_ECB)
        ct = cipher.encrypt(pad(plaintext.encode("utf-8"), AES.block_size))
        return base64.b64encode(ct).decode()

    @staticmethod
    def _rsa_encrypt(data: bytes) -> str:
        pem = (
            "-----BEGIN PUBLIC KEY-----\n"
            + LOGIN_PUBLIC_KEY_B64
            + "\n-----END PUBLIC KEY-----"
        )
        pub = RSA.importKey(pem)
        cipher = PKCS1_v1_5.new(pub)
        return base64.b64encode(cipher.encrypt(data)).decode()

    async def _client(self) -> httpx.AsyncClient:
        if self._http is None:
            self._http = httpx.AsyncClient(timeout=15.0, base_url=BASE_URL,
                                           headers=DEFAULT_HEADERS)
        return self._http

    # ---- public API ----
    def _drop_mqtt(self) -> None:
        """Tear down the MQTT client so the next publish/subscribe builds a
           fresh one with whatever mqtt_password we have now. Called on
           re-login because the broker may have invalidated our session OR
           the login response may have given us a new mqtt_password key."""
        if self._mqtt is None:
            return
        try:
            self._mqtt.loop_stop()
            self._mqtt.disconnect()
        except Exception:
            pass
        self._mqtt = None

    async def login(self) -> str:
        # If we had an MQTT client from a previous login (e.g. before a
        # contested-session cooldown), close it before re-authenticating.
        # The new login response will give us fresh mqtt credentials.
        self._drop_mqtt()
        login_bean = {
            "account": self.email,
            "loginType": 2,             # password
            "macId": self._mac_id,
            "password": self.password,
            "phone": "",
            "registerAppId": "com.hbxn.jackery",
            "verificationCode": "",
        }
        aes_payload = self._aes_encrypt(json.dumps(login_bean, ensure_ascii=False))
        rsa_key = self._rsa_encrypt(AES_KEY)

        client = await self._client()
        resp = await client.post(
            "/v1/auth/login",
            params={"aesEncryptData": aes_payload, "rsaForAesKey": rsa_key},
            # Empty multipart file matches the reference packet capture exactly
            # (Alamofire quirk in the iOS app).
            files={"file": ("", b"", "")},
        )
        if resp.status_code != 200:
            raise CloudAuthError(f"login HTTP {resp.status_code}: {resp.text[:200]}")
        data = resp.json()
        if data.get("code") != 0:
            raise CloudAuthError(f"login failed: {data.get('msg') or data}")
        # Walk both the top level and any nested `data` dict to find token,
        # userId, mqttPassWord. The protocol doc says they're top-level but
        # the actual server has been seen putting them under a nested `data`
        # — be tolerant. Also tolerant of casing variations (mqttPassWord vs
        # mqttPassword vs mqtt_password) noted across reverse-engineered
        # write-ups.
        def _pick(d: dict, *keys: str):
            for k in keys:
                if k in d and d[k] is not None:
                    return d[k]
            return None

        nested = data.get("data") if isinstance(data.get("data"), dict) else {}
        token = _pick(data, "token", "Token") or _pick(nested, "token", "Token") or ""
        if not token:
            raise CloudAuthError(f"login succeeded but no token in response (keys: {sorted(data.keys())})")
        self.token = str(token)
        user_id_raw = (
            _pick(data, "userId", "userid", "user_id")
            or _pick(nested, "userId", "userid", "user_id")
        )
        self.user_id = str(user_id_raw) if user_id_raw is not None else None
        self.mqtt_password = (
            _pick(data, "mqttPassWord", "mqttPassword", "mqtt_password")
            or _pick(nested, "mqttPassWord", "mqttPassword", "mqtt_password")
        )
        # Diagnostic so we can see at a glance whether MQTT control will work
        # without dumping the actual password to the log.
        log.info(
            "Cloud login OK (token len=%d, userId=%s, mqtt_password=%s, top_keys=%s, data_keys=%s)",
            len(self.token), self.user_id,
            "set" if self.mqtt_password else "MISSING",
            sorted(data.keys()),
            sorted(nested.keys()) if nested else [],
        )
        return self.token

    @staticmethod
    def _is_auth_error(data: dict) -> bool:
        """True iff the response is the Jackery server telling us our
        session has been invalidated (because another client signed in).

        Empirical mapping as of 2026-05-13:
          - code=10402, msg='Token expires' — modern signal
          - code=401 / 1001 / 1002 — legacy signals (kept; semantics
            identical in practice)
          - msg containing 'token' + ('expir'|'invalid'|'auth') —
            fuzzy fallback for protocol drift
          - msg='Account logged in elsewhere' — another observed
            invalidated-session response from /v1/device/property
        All map to the same caller action: cool down, let the contender
        keep the session, retry after `session_contested_cooldown_s`."""
        if not isinstance(data, dict):
            return False
        code = data.get("code")
        msg = (data.get("msg") or "").lower()
        if code in (10402, 401, 1001, 1002):
            return True
        if "logged in elsewhere" in msg:
            return True
        if "token" in msg and ("expir" in msg or "invalid" in msg or "auth" in msg):
            return True
        return False

    # Back-compat alias for callers that imported the old name.
    _is_token_expired = _is_auth_error

    async def _authed_get(self, path: str, params: dict | None = None) -> dict:
        if not self.token:
            await self.login()
        client = await self._client()
        resp = await client.get(
            path, params=params or {},
            headers={"token": self.token or "", "content-type": "application/json"},
        )
        if resp.status_code != 200:
            raise CloudAuthError(f"{path} HTTP {resp.status_code}: {resp.text[:200]}")
        data = resp.json()
        if self._is_auth_error(data):
            # Drop the cached token so the next intentional login() is fresh,
            # but don't re-login automatically — that would steal the session
            # back from whoever just claimed it (typically the iOS app).
            self.token = None
            log.warning(
                "cloud session contested on %s: code=%r msg=%r keys=%s",
                path, data.get("code"), data.get("msg"),
                sorted(data.keys())[:10],
            )
            raise SessionContestedError(
                f"{path}: cloud rejected token ({data.get('code')}: {data.get('msg')})"
            )
        return data

    async def fetch_devices(self) -> list[CloudDevice]:
        # The legacy Jackery app uses /v1/device/bind/list. Response shape:
        #   {code:0, data:[{devId, devSn, devModel, devName, devNickname,
        #                   modelCode, region, devState, ...}, ...]}
        data = await self._authed_get("/v1/device/bind/list")
        if data.get("code") != 0:
            raise CloudAuthError(f"device list failed: {data.get('msg') or data}")
        raw = data.get("data")
        if isinstance(raw, dict):
            items = raw.get("list") or []
        elif isinstance(raw, list):
            items = raw
        else:
            items = []
        out: list[CloudDevice] = []
        for d in items:
            if not isinstance(d, dict):
                continue
            out.append(CloudDevice(
                device_id=str(d.get("devId") or d.get("id") or ""),
                name=str(d.get("devNickname") or d.get("devName")
                         or d.get("deviceName") or d.get("modelName") or "?"),
                model_code=int(d.get("modelCode") or 0),
                model_name=str(d.get("devModel") or d.get("modelName") or ""),
                device_sn=str(d.get("devSn") or d.get("deviceCode") or d.get("sn") or ""),
            ))
        self.devices = [d for d in out if d.device_id]
        log.info("Cloud devices: %s", [(d.name, d.model_code) for d in self.devices])
        return self.devices

    _logged_property_keys: bool = False

    async def fetch_properties(self, device_id: str) -> dict[str, Any]:
        # Response shape: {code:0, data:{device:{...}, properties:{rb,bt,ip,op,...}}}
        data = await self._authed_get("/v1/device/property", {"deviceId": device_id})
        if data.get("code") != 0:
            raise CloudAuthError(f"property fetch failed: {data.get('msg') or data}")
        d = data.get("data") or {}
        props = d.get("properties") if isinstance(d, dict) else None
        props = props or {}
        # The `device` sibling sometimes contains expansion-pack metadata
        # (per-battery SOC/SN/model) that the iOS app uses to render the
        # per-battery list. Mirror anything that looks like extension data
        # under reserved property keys so it flows through to the dashboard
        # without breaking the existing telemetry shape.
        device_blob = d.get("device") if isinstance(d, dict) else None
        if isinstance(device_blob, dict):
            for key in ("packs", "subDevices", "expansionPacks", "extPacks",
                        "battery_packs", "modules", "subBatteries",
                        "batteryList", "battList"):
                if device_blob.get(key):
                    props[f"_dev_{key}"] = device_blob[key]
        # One-time log of the full property key set so we can see whether the
        # cloud is exposing per-input solar / per-battery fields that
        # aren't in the reverse-engineered protocol doc. Logged once per
        # process start to avoid noise.
        if not type(self)._logged_property_keys and (props or device_blob):
            type(self)._logged_property_keys = True
            log.info("Cloud /v1/device/property keys=%s | device=%s | sample=%s",
                     sorted(props.keys()),
                     sorted(device_blob.keys()) if isinstance(device_blob, dict) else "(none)",
                     {k: props[k] for k in sorted(props.keys()) if not k.startswith("_dev_")})
        return props

    async def fetch_battery_packs(self, device_sn: str, *,
                                  force_refresh: bool = False) -> list[dict[str, Any]]:
        """Per-expansion-battery state. Reverse-engineered from the iOS app
        (HTTP Toolkit capture). Response shape:
            {code:0, data:[{deviceSn, parentDeviceSn, rb, ip, op, it, ot,
                            ec, bt, deviceOrder, needUpgrade, ...}, ...]}

        Field semantics match the BLE/MQTT prop dict for the main device:
            rb = SOC %        ip = input W       op = output W
            it = internal °C  ec = error code    bt = battery time (mins)
            ot = output temp / 999 sentinel for "unknown"
        Returns the list sorted by deviceOrder so packs render in the same
        order the iOS app shows them.

        Uses a recent cache only. After 120 seconds without a receipt,
        refresh via HTTP; callers can force HTTP to bypass either cache
        layer. Timestamps are local receipt times, not device sample times.
        """
        cached = self.pack_cache_by_sn.get(device_sn)
        cached_ts = self.pack_cache_ts_by_sn.get(device_sn, 0.0)
        if (not force_refresh and cached is not None and cached_ts
                and time.time() - cached_ts < PACK_CACHE_TTL_S):
            return cached
        request_started_at = time.time()
        cache_revision = self.pack_cache_revision_by_sn.get(device_sn, 0)
        data = await self._authed_get("/v1/device/battery/pack/list",
                                      {"deviceSn": device_sn})
        if data.get("code") != 0:
            raise CloudAuthError(
                f"battery pack list failed: {data.get('msg') or data}"
            )
        raw = data.get("data") or []
        if not isinstance(raw, list):
            raise CloudAuthError("battery pack list returned invalid data")
        packs: list[dict[str, Any]] = []
        for d in raw:
            if not isinstance(d, dict):
                continue
            if d.get("isDelete"):
                continue
            packs.append(d)
        packs.sort(key=lambda p: p.get("deviceOrder") or 0)
        # The bridge's MQTT callback can update this cache while HTTP is
        # in flight. A delayed response must not replace that newer push.
        if (self.pack_cache_ts_by_sn.get(device_sn, 0.0) > request_started_at
                or self.pack_cache_revision_by_sn.get(device_sn, 0) != cache_revision):
            return self.pack_cache_by_sn.get(device_sn, packs)
        self.pack_cache_by_sn[device_sn] = packs
        self.pack_cache_ts_by_sn[device_sn] = time.time()
        self.pack_cache_source_by_sn[device_sn] = "http"
        self.pack_cache_revision_by_sn[device_sn] = cache_revision + 1
        return packs

    async def fetch_pack_upgrade_flags(self, device_sn: str) -> dict[str, bool]:
        """Per-pack `needUpgrade` (firmware-update-available) flags.

        Only the HTTP /v1/device/battery/pack/list carries needUpgrade —
        the real-time MQTT SubDevicePropertyChange pushes omit it — so
        this always hits HTTP and deliberately does NOT populate
        pack_cache_by_sn (that cache feeds the live telemetry path).
        Returns {pack_sn: needUpgrade}; empty on any error (best-effort,
        callers treat a missing flag as "no update")."""
        data = await self._authed_get("/v1/device/battery/pack/list",
                                      {"deviceSn": device_sn})
        if data.get("code") != 0 or not isinstance(data.get("data"), list):
            return {}
        flags: dict[str, bool] = {}
        for d in data["data"]:
            if isinstance(d, dict) and d.get("deviceSn") and not d.get("isDelete"):
                flags[str(d["deviceSn"])] = bool(d.get("needUpgrade"))
        return flags

    async def probe_endpoints(self, device_id: str,
                              device_sn: str | None = None,
                              model_code: int | None = None) -> dict[str, Any]:
        """Speculative diagnostic — try endpoint shapes the iOS app might
        use for data we don't currently parse (per-battery, expansion,
        firmware/OTA). Returns a dict mapping each endpoint to its
        response (or error string). Used from the Device tab "Cloud
        probe" button.

        `device_sn` enables the SN-keyed endpoints (battery pack list,
        firmware/upgrade) — the firmware version + needUpgrade the app
        shows are SN-keyed, and `/v1/device/bind/list` returns per-device
        rows whose firmware fields fetch_devices currently discards."""
        sn = (device_sn or "").strip()
        mc = model_code
        # Round 3: POST /v1/device/version returned code=0 (the firmware
        # endpoint — POST, not GET) but empty `data` with simple bodies.
        # Capture the FULL raw body (not just `data`) so a version under a
        # non-`data` key isn't missed, and retry with richer bodies
        # (+modelCode, deviceCode, list shapes). pack/list kept for the
        # per-pack needUpgrade context.
        def body(**kw):
            return {k: v for k, v in kw.items() if v is not None}
        attempts = [
            ("GET",  "/v1/device/battery/pack/list", {"deviceSn": sn}),
            ("POST", "/v1/device/version", body(deviceSn=sn)),
            ("POST", "/v1/device/version", body(deviceSn=sn, modelCode=mc)),
            ("POST", "/v1/device/version", body(deviceId=device_id, deviceSn=sn, modelCode=mc)),
            ("POST", "/v1/device/version", body(deviceCode=sn)),
            ("POST", "/v1/device/version", body(deviceCode=sn, modelCode=mc)),
            ("POST", "/v1/device/version", body(sn=sn)),
            ("POST", "/v1/device/version", body(deviceId=device_id)),
            ("POST", "/v1/device/version", {}),
            ("POST", "/v1/device/version", {"deviceSnList": [sn]}),
            ("GET",  "/v1/device/version", {"deviceSn": sn}),
        ]
        if not self.token:
            await self.login()
        client = await self._client()
        hdr = {"token": self.token or "", "content-type": "application/json"}
        results: dict[str, Any] = {}
        for i, (method, path, params) in enumerate(attempts):
            shape = ",".join(sorted(params)) if params else "-"
            key = f"{i:02d} {method} {path}?{shape}"
            try:
                if method == "GET":
                    resp = await client.get(path, params=params, headers=hdr)
                else:
                    resp = await client.post(path, json=params, headers=hdr)
                if resp.status_code != 200:
                    results[key] = {"error": f"HTTP {resp.status_code}: {resp.text[:160]}"}
                    continue
                results[key] = {"sent": params, "full": resp.json()}
            except Exception as e:
                results[key] = {"error": str(e)[:160]}
        return results

    # ---- MQTT control ----
    # Output toggles (AC/DC/USB/Car/etc.) go over MQTT, NOT the HTTP API.
    # Broker:   emqx.jackeryapp.com:8883 (TLS 1.2)
    # Topic:    hb/app/{userId}/command  (QoS 1)
    # Auth:     username = "{userId}@{macId}"
    #           password = base64(AES-256-CBC(username, key=b64decode(mqttPassWord), iv=key[:16]))
    # Action IDs: AC=4 DC=1 USB=2 Car=3 (body: {<property>: 0|1})
    # Reverse-engineered protocol doc: github.com/jlopez/socketry/docs/protocol.md
    BROKER_HOST = "emqx.jackeryapp.com"
    BROKER_PORT = 8883
    PORT_TO_ACTION: ClassVar[dict[str, tuple[int, str]]] = {
        "ac":  (4, "oac"),
        "dc":  (1, "odc"),
        "usb": (2, "odcu"),
        "car": (3, "odcc"),
    }

    def _mqtt_password(self) -> tuple[str, str]:
        """Return (username, password) for the MQTT broker."""
        if not (self.user_id and self.mqtt_password):
            raise CloudAuthError("MQTT credentials missing — login first")
        username = f"{self.user_id}@{self._mac_id}"
        key = base64.b64decode(self.mqtt_password)
        if len(key) != 32:
            raise CloudAuthError(f"unexpected mqttPassWord length: {len(key)}")
        iv = key[:16]
        cipher = AES.new(key, AES.MODE_CBC, iv=iv)
        ct = cipher.encrypt(pad(username.encode("utf-8"), AES.block_size))
        return username, base64.b64encode(ct).decode()

    @property
    def push_connected(self) -> bool:
        """Whether the push (MQTT) connection to the cloud is up."""
        return self._mqtt is not None and bool(self._mqtt.is_connected())

    async def _ensure_mqtt(self):
        """Lazy-connect on first command. Reconnects automatically thereafter."""
        if self._mqtt is not None and self._mqtt.is_connected():
            return self._mqtt
        # Lazy import so users without paho-mqtt installed aren't blocked at boot.
        try:
            import paho.mqtt.client as mqtt  # type: ignore
        except ImportError as e:
            raise CloudAuthError(f"paho-mqtt not installed: {e}")

        username, password = self._mqtt_password()
        client_id = f"{self.user_id}@APP"
        client = mqtt.Client(
            mqtt.CallbackAPIVersion.VERSION2,
            client_id=client_id,
            protocol=mqtt.MQTTv311,
        )
        client.username_pw_set(username, password)
        # The Jackery broker uses a self-signed CA (`ca.jackery.com`) bundled
        # in the iOS app. We don't have the cert, so we keep TLS encryption
        # on but skip cert verification. Acceptable since the host is fixed
        # and the auth is per-user. To pin properly later, add the cert to
        # the repo and pass it via `client.tls_set(ca_certs=...)`.
        import ssl
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        client.tls_set_context(ctx)

        # paho's connect is synchronous; run it in the default executor so we
        # don't block the asyncio loop.
        loop = asyncio.get_running_loop()
        await loop.run_in_executor(None, client.connect,
                                   self.BROKER_HOST, self.BROKER_PORT, 30)
        client.loop_start()  # background network thread
        self._mqtt = client
        log.info("MQTT connected to %s:%d as %s", self.BROKER_HOST, self.BROKER_PORT, client_id)
        return client

    async def subscribe_realtime(self, on_property_change,
                                 on_pack_change=None) -> None:
        """Subscribe to MQTT property-change pushes from the device.

        `on_property_change(body)` is an async callable; we schedule it on
        the running event loop whenever the device pushes a delta. This is
        how the iOS app gets ~500ms-fresh updates without HTTP polling.
        """
        if not self.user_id:
            raise CloudAuthError("subscribe_realtime: user_id missing — login first")
        client = await self._ensure_mqtt()
        loop = asyncio.get_running_loop()
        topic_prefix = f"hb/app/{self.user_id}"

        # Optional debug capture of every raw MQTT payload — useful for
        # discovering whether pack-level updates push over MQTT (they
        # might come on a different topic or as a different messageType
        # we currently filter out). Enable with:
        #   JACKERY_MQTT_DEBUG_PATH=/tmp/jackery-mqtt.log
        import os as _os
        debug_path = _os.environ.get("JACKERY_MQTT_DEBUG_PATH")

        def _on_message(_client, _userdata, msg):
            raw = msg.payload.decode(errors="replace")
            if debug_path:
                try:
                    with open(debug_path, "a") as f:
                        f.write(f"{time.time():.3f}\t{msg.topic}\t{raw}\n")
                except Exception as e:
                    log.debug("MQTT debug write failed: %s", e)
            try:
                payload = json.loads(raw)
            except Exception as e:
                log.warning("MQTT parse error on %s: %s", msg.topic, e)
                return
            mt = payload.get("messageType")
            # SubDevicePropertyChange pushes per-expansion-battery state
            # (rb/ip/op/it/ec per pack) in the same shape as the HTTP
            # /v1/device/battery/pack/list endpoint, but in real time.
            # Forward to a separate callback so the bridge can update
            # its pack cache without going back to HTTP.
            if mt == "SubDevicePropertyChange" and on_pack_change is not None:
                body = payload.get("body") or {}
                packs = body.get("subDevices") if isinstance(body, dict) else None
                parent_sn = payload.get("deviceSn")
                if isinstance(packs, list) and parent_sn:
                    try:
                        asyncio.run_coroutine_threadsafe(
                            on_pack_change(packs, parent_sn), loop)
                    except RuntimeError:
                        pass
                return
            if mt != "DevicePropertyChange":
                return  # ignore notices/alerts/online-changes — telemetry only
            body = payload.get("body")
            if not isinstance(body, dict):
                return
            # The push topic is per-userId not per-deviceSn, so a single
            # account with multiple devices (e.g. Explorer 5000 Plus +
            # HomePower 3000) gets cross-talk. Pass deviceSn to the callback
            # so the bridge can filter to the active device.
            device_sn = payload.get("deviceSn")
            try:
                asyncio.run_coroutine_threadsafe(
                    on_property_change(body, device_sn), loop)
            except RuntimeError:
                pass  # loop shutting down

        # Re-subscribe on every reconnect — paho fires on_connect on initial
        # connect AND after auto-reconnect. Without this, the realtime stream
        # silently dies after the first network hiccup.
        device_topic = f"{topic_prefix}/device"
        def _on_connect(_client, _userdata, _flags, _rc, _props=None):
            try:
                _client.subscribe(device_topic, qos=1)
                log.info("MQTT (re)subscribed to %s", device_topic)
            except Exception as e:
                log.warning("MQTT subscribe failed: %s", e)

        client.on_message = _on_message
        client.on_connect = _on_connect
        # Already connected? Subscribe now too.
        if client.is_connected():
            client.subscribe(device_topic, qos=1)
            log.info("MQTT subscribed to %s", device_topic)

    async def publish_command(self, device_sn: str, port: str, on: bool,
                              timeout_s: float = 5.0) -> dict:
        """Send an output toggle command. Returns broker ack info."""
        port = (port or "").lower()
        if port not in self.PORT_TO_ACTION:
            raise CloudAuthError(f"unknown output port: {port!r}")
        if not device_sn:
            raise CloudAuthError("device_sn is required")

        action_id, prop_key = self.PORT_TO_ACTION[port]
        client = await self._ensure_mqtt()
        ts_ms = int(time.time() * 1000)
        payload = {
            "deviceSn": device_sn,
            "id": ts_ms,
            "version": 0,
            "messageType": "DevicePropertyChange",
            "actionId": action_id,
            "timestamp": ts_ms,
            "body": {prop_key: 1 if on else 0},
        }
        topic = f"hb/app/{self.user_id}/command"

        loop = asyncio.get_running_loop()
        msg_info = await loop.run_in_executor(
            None, lambda: client.publish(topic, json.dumps(payload), qos=1)
        )
        # Wait for the broker PUBACK so we know it accepted the command. The
        # device's actual property change comes back on a different topic and
        # will be picked up by the next /device/property poll — we don't wait
        # on it here.
        await loop.run_in_executor(None, lambda: msg_info.wait_for_publish(timeout_s))
        if not msg_info.is_published():
            raise CloudAuthError(f"MQTT publish timeout after {timeout_s}s")
        log.info("MQTT publish %s -> %s=%d (action %d)", port, prop_key,
                 1 if on else 0, action_id)
        return {"port": port, "on": bool(on), "action_id": action_id, "topic": topic}

    async def aclose(self) -> None:
        if self._mqtt is not None:
            try:
                self._mqtt.loop_stop()
                self._mqtt.disconnect()
            except Exception:
                pass
            finally:
                self._mqtt = None
        if self._http is not None:
            try:
                await self._http.aclose()
            finally:
                self._http = None


# ---- adapt cloud properties dict -> our common telemetry shape -----------
def cloud_props_to_telemetry(p: dict[str, Any]) -> dict[str, Any]:
    """Map raw cloud-properties dict into the same shape device_client emits."""
    def f(key: str, default: float = 0) -> float:
        v = p.get(key)
        try:
            return float(v) if v is not None else default
        except (TypeError, ValueError):
            return default

    def i(key: str, default: int = 0) -> int:
        v = p.get(key)
        try:
            return int(v) if v is not None else default
        except (TypeError, ValueError):
            return default

    acov = f("acov")
    acov1 = f("acov1")  # split-phase L1 leg (120V when acov is 240V split-phase)
    acohz = f("acohz")
    # Cloud sends acov in deci-volts (e.g. 2401 -> 240.1V) but acohz already
    # in whole Hz (e.g. 60 -> 60Hz). BLE protocol uses deci-Hz; cloud differs.
    # Per the reverse-engineered protocol (jlopez/socketry/docs/protocol.md):
    #   it / ot  are both decihours (raw 22 → 2.2h, 999 → 99.9h sentinel)
    #   acip     is the AC (grid) input power in watts
    #   cip      is the car/12V input power in watts
    #   ip       is the *total* input — solar = ip - acip - cip
    grid_w = i("acip")
    car_in_w = i("cip")
    total_in_w = i("ip")
    solar_w = max(0, total_in_w - grid_w - car_in_w)
    # 99.9h (raw 999) is the protocol's "not applicable" sentinel; treat as 0.
    raw_it = i("it")
    raw_ot = i("ot")
    return {
        "battery_percent": i("rb"),
        "battery_temp_c": round(f("bt") / 10.0, 1),
        "input_power_w": total_in_w,
        "output_power_w": i("op"),
        "ac_input_w": grid_w,           # grid
        "car_input_w": car_in_w,        # 12V cigarette
        "solar_input_w": solar_w,       # everything else on DC bus
        "ac_output_v": round(acov / 10.0, 1) if acov else 0.0,
        "ac_output_v_l1": round(acov1 / 10.0, 1) if acov1 else 0.0,
        "ac_output_hz": round(acohz, 1) if acohz else 0.0,
        "ac_on": bool(i("oac")),
        "dc_on": bool(i("odc")),
        "usb_on": bool(i("odcu")),
        "car_on": bool(i("odcc")),
        "ups_on": bool(i("ups", 1)),
        "super_charge_on": bool(i("sfc")),
        "error_code": i("ec"),
        "time_to_full_h":   0.0 if raw_it in (0, 999) else round(raw_it / 10.0, 2),
        "time_remaining_h": 0.0 if raw_ot in (0, 999) else round(raw_ot / 10.0, 2),
        # Device-reported UTC offset in seconds (e.g. -25200 for PDT). Used
        # as a fallback by the server to bucket "today" totals at the user's
        # local midnight when no Open-Meteo location is configured.
        "utc_offset_seconds": i("uo") if "uo" in p else None,
    }
