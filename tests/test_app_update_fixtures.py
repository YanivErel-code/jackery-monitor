"""The updater fixtures the iPhone app's contract tests read
(tests/app_update_fixtures.py): made by the real routes, the same bytes
each run, and saying what the app expects."""

from __future__ import annotations

import base64
import json
import subprocess
import sys
from pathlib import Path

import app_update
from tests import app_update_fixtures as fx
from tests import update_data as ud

ROOT = Path(__file__).resolve().parent.parent


def test_the_fixtures_say_what_the_app_reads(isolated_data):
    out = fx.build()
    assert list(out) == list(fx.FILES)
    none, available = out["update_none.json"], out["update_available.json"]
    assert none == {"available": False, "published": None, "rollback_from": None,
                    "problem": "no_build"}
    assert available["available"] is True and available["problem"] == "none"
    assert available["published"]["build"] == ud.BUILD
    assert available["published"]["signing"] == "ad-hoc"
    assert available["published"]["size"] == ud.APP_SIZE
    link = out["update_link.json"]
    assert sorted(link) == ["build", "expires_at", "link_id", "manifest_url", "page_url"]
    assert link["link_id"] == base64.urlsafe_b64encode(fx.MADE_UP_NONCE).decode().rstrip("=")
    assert link["manifest_url"].startswith(fx.PUBLIC + "/api/app/update/")
    assert link["manifest_url"].endswith("/manifest.plist")
    assert link["expires_at"] == float(int(fx.NOW) + app_update.LINK_TTL_S)
    assert out["update_progress.json"] == {**available, "install": {"download": "waiting"}}


def test_the_fixtures_are_the_same_each_run(isolated_data):
    assert json.dumps(fx.build(), sort_keys=True) == json.dumps(fx.build(), sort_keys=True)


def test_written_as_the_app_repo_runs_it(tmp_path):
    out = subprocess.run([sys.executable, "-m", "tests.app_update_fixtures", str(tmp_path)],
                         cwd=ROOT, capture_output=True, text=True, timeout=120, check=True)
    assert sorted(p.name for p in tmp_path.iterdir()) == sorted(fx.FILES)
    assert out.stderr == ""
    assert fx.main([]) == 2
