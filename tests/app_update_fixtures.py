"""The updater's answers as the iPhone app reads them, made by the
monitor's own routes, for the app's contract tests (the app repo's
scripts/update-contract.sh runs `python -m tests.app_update_fixtures <dir>`).

At 7:31 AM PST on Tue Dec 8 2026, Jackery 1.1 (build 202612081530, a
made-up 12 MB IPA signed ad hoc) is published. Alex's iPhone runs 1.0
(build 202612071200):

    update_none.json      GET  /api/app/update from Alex's iPhone before
                          the build is published (no_build)
    update_available.json GET  /api/app/update from Alex's iPhone: 1.1
                          offered
    update_link.json      POST /api/app/update from Alex's iPhone: its
                          install link, good for 15 minutes (a made-up
                          at-rest key and nonce, so the same bytes each run)
    update_progress.json  GET  /api/app/update?link= from Alex's iPhone,
                          right after: 1.1 offered, and iOS has not
                          downloaded it yet ("waiting")

Everything runs in a temporary folder: no /data, no network."""

from __future__ import annotations

import contextlib
import importlib
import json
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from tests import update_data as ud  # noqa: E402

PUBLIC = "https://jackery.example.com"
ALEX = "0f8fad5b-d9cb-469f-a165-70867728950e"
NOW = ud.PUBLISHED_AT + 60.0
MADE_UP_AT_REST_KEY = b"\x42" * 32
MADE_UP_NONCE = b"EXAMPLE!"
FILES = ("update_none.json", "update_available.json", "update_link.json", "update_progress.json")
_ENV = ("JACKERY_AT_REST_KEY_FILE", "JACKERY_APNS_FILE", "JACKERY_APP_DEVICES_FILE",
        "JACKERY_AUTH_FILE", "JACKERY_LOCATION_FILE", "JACKERY_BUILDS_DIR", "JACKERY_PUBLIC_URL")


@contextlib.contextmanager
def _isolated():
    saved = {k: os.environ.get(k) for k in _ENV}
    with tempfile.TemporaryDirectory() as tmp:
        data = Path(tmp)
        os.environ.update(
            JACKERY_AT_REST_KEY_FILE=str(data / ".key"), JACKERY_APNS_FILE=str(data / "apns.json"),
            JACKERY_APP_DEVICES_FILE=str(data / "app-devices.json"),
            JACKERY_AUTH_FILE=str(data / "auth.json"), JACKERY_LOCATION_FILE=str(data / "location.json"),
            JACKERY_BUILDS_DIR=str(data / "app-builds"), JACKERY_PUBLIC_URL=PUBLIC)
        (data / ".key").write_bytes(MADE_UP_AT_REST_KEY)
        try:
            import crypto_util
            importlib.reload(crypto_util)
            yield data
        finally:
            for k, v in saved.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v
            importlib.reload(crypto_util)


def build() -> dict[str, object]:
    """{file name: the JSON a route answered}."""
    import api_auth
    import apns
    import app_update
    with _isolated() as data:
        app_update._checked_ipa = None
        app = FastAPI()
        api_auth.install(app, ROOT / "web", extra_public_prefixes=(app_update.UPDATE_LINKS,))
        links = app_update.Links(clock=lambda: NOW)
        app.include_router(app_update.router(links))
        real_nonce = app_update.new_nonce
        app_update.new_nonce = lambda: MADE_UP_NONCE
        try:
            alex = {"Authorization": f"Bearer {apns.issue_api_token(ALEX)}"}
            apns.register_device(ALEX, {"name": "Alex's iPhone", "environment": "production"})
            with TestClient(app) as phone:
                check = f"/api/app/update?build={ud.OLDER}&version=1.0"
                none = phone.get(check, headers=alex).json()
                ud.publish(data / "app-builds", ipa=ud.fake_ipa(size=ud.APP_SIZE), signing="ad-hoc")
                available = phone.get(check, headers=alex).json()
                link = phone.post("/api/app/update", headers=alex, json={}).json()
                progress = phone.get(f"{check}&link={link['link_id']}", headers=alex).json()
        finally:
            app_update.new_nonce = real_nonce
            app_update._checked_ipa = None
    out = {"update_none.json": none, "update_available.json": available,
           "update_link.json": link, "update_progress.json": progress}
    assert set(out) == set(FILES), sorted(out)
    return out


def write(out_dir: str | Path) -> list[Path]:
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    paths = []
    for name, body in build().items():
        path = out_dir / name
        path.write_text(json.dumps(body, indent=2, sort_keys=True) + "\n")
        paths.append(path)
    return paths


def main(argv: list[str]) -> int:
    if len(argv) != 1:
        print("usage: python -m tests.app_update_fixtures <out dir>", file=sys.stderr)
        return 2
    for path in write(argv[0]):
        print(path)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
