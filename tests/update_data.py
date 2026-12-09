"""Made-up published builds for the updater's tests and the app's contract
fixtures: a fake IPA (a zip holding Payload/Jackery.app/Info.plist)
and the files scripts/publish.sh writes beside it. Everything in them is
made up; the zip's timestamps are fixed, so the same arguments always give
the same bytes (and sha256)."""

from __future__ import annotations

import hashlib
import io
import json
import plistlib
import zipfile
from pathlib import Path

BUILD = "202612081530"           # Tue Dec 8 2026, 15:30 UTC = 7:30 AM PST
OLDER = "202612071200"
NEWER = "202612091710"
VERSION = "1.1"
BUNDLE = "com.example.jackery"
NOTES = "Shows the solar forecast on the Live page."
PUBLISHED_AT = 1796743800        # Tue Dec 8 2026, 7:30 AM PST
WORKS_UNTIL = 1827619200         # Wed Dec 1 2027 (UTC midnight)
APP_SIZE = 12582912              # the design's example size

_WHEN = (2026, 12, 8, 15, 30, 0)


def info_plist(build: str = BUILD, version: str = VERSION, bundle_id: str = BUNDLE,
               **more) -> bytes:
    """A binary Info.plist, as Xcode writes it into the app."""
    return plistlib.dumps({"CFBundleVersion": build, "CFBundleShortVersionString": version,
                           "CFBundleIdentifier": bundle_id, "CFBundleName": "Jackery", **more},
                          fmt=plistlib.FMT_BINARY)


def _zip(entries: list[tuple[str, bytes]]) -> bytes:
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as z:
        for name, data in entries:
            info = zipfile.ZipInfo(name, date_time=_WHEN)
            info.compress_type = zipfile.ZIP_STORED
            z.writestr(info, data)
    return out.getvalue()


def fake_ipa(build: str = BUILD, version: str = VERSION, bundle_id: str = BUNDLE, *,
             size: int | None = None, entries: list[tuple[str, bytes]] | None = None) -> bytes:
    """A zip shaped as an IPA. `entries` replaces its files (Info.plist
    included); `size` pads the app's binary so the zip is exactly that big."""
    files = entries if entries is not None else [
        ("Payload/Jackery.app/Info.plist", info_plist(build, version, bundle_id)),
        ("Payload/Jackery.app/Jackery", b"made-up app binary")]
    data = _zip(files)
    if size is not None:
        pad = size - len(_zip([*files, ("Payload/Jackery.app/pad", b"")]))
        assert pad >= 0, "too small for the files"
        data = _zip([*files, ("Payload/Jackery.app/pad", b"\0" * pad)])
        assert len(data) == size
    return data


def describe(ipa: bytes, build: str = BUILD, *, version: str = VERSION,
             signing: str = "development", notes: str = NOTES,
             published_at: float = PUBLISHED_AT, works_until: float | None = WORKS_UNTIL,
             **changes) -> dict:
    """build.json, as publish.sh writes it."""
    return {"schema": 1, "version": version, "build": build, "revision": "0000000",
            "notes": notes, "size": len(ipa), "sha256": hashlib.sha256(ipa).hexdigest(),
            "signing": signing,
            "push_environment": "production" if signing == "ad-hoc" else "development",
            "works_until": works_until, "published_at": published_at, **changes}


def publish(folder: Path, build: str = BUILD, *, ipa: bytes | None = None,
            rollback_from: str | None = None, current: bool = True, version: str = VERSION,
            **described) -> Path:
    """Put a build in the builds folder as publish.sh does: the build's own
    folder (Jackery.ipa, build.json) and, unless `current` is False,
    current.json naming it. Returns the build's folder."""
    folder = Path(folder)
    ipa = fake_ipa(build, version) if ipa is None else ipa
    home = folder / build
    home.mkdir(parents=True, exist_ok=True)
    (home / "Jackery.ipa").write_bytes(ipa)
    (home / "build.json").write_text(json.dumps(describe(ipa, build, version=version,
                                                         **described)))
    if current:
        point(folder, build, rollback_from)
    return home


def point(folder: Path, build: str, rollback_from: str | None = None) -> None:
    """current.json, naming the build phones are offered."""
    (Path(folder) / "current.json").write_text(json.dumps(
        {"schema": 1, "build": build, "rollback_from": rollback_from}))
