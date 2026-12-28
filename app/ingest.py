"""Turn an .ipa on disk into a published version in the source."""
import asyncio
import hashlib
import os
import re
import shutil
from pathlib import Path

from . import enrich
from .ipa import extract_icon, inspect_ipa, sha256_file
from .source import version_key, version_tuple
from .store import ICON_DIR, IPA_DIR, is_own, new_id, now_iso, store


def slug(s: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "-", s).strip("-") or "app"


# The naming scheme builds use and Sidestash publishes under:
#   <Tweak>_<tweak version>_<App>_<app version>[_<variant>].ipa
#   e.g. Sparkle_1.6.1_Instagram_454.1.0.ipa, YTKACE_1.1.5_YouTube_21.33.6_iOS16.ipa
# Published copies add _<8 hex hash> at the end, which is never a variant.
NAME_SCHEME = re.compile(
    r"^(?P<tweak>[^_/]+)_v?(?P<tweak_version>\d+(?:\.\d+)*)_(?P<app>[^_/]+)_v?(?P<app_version>\d+(?:\.\d+)*)"
    r"(?:_(?!(?:[0-9a-f]{8})\.t?ipa$)(?P<variant>[A-Za-z0-9.-]+?))?(?:_[0-9a-f]{8})?\.t?ipa$")


def parse_name(filename: str) -> dict | None:
    m = NAME_SCHEME.match(Path(filename).name)
    return m.groupdict() if m else None


def tweak_version_from(filename: str) -> str:
    """The tweak version in a standard file name, or "" for any other name
    (set it by hand under Versions → Edit)."""
    parsed = parse_name(filename)
    return parsed["tweak_version"] if parsed else ""


def refresh_ipa_icon(app: dict) -> bool:
    """Take the app's icon from its newest published version's .ipa. Returns True
    if it changed. Blocking (reads the .ipa): run it in a thread."""
    mine = store.versions_for(app["bundleIdentifier"])
    published = [v for v in mine if v.get("published")] or mine
    if not published:
        return False
    newest = max(published, key=version_key)
    current = app.get("ipa_icon", "")
    if app.get("ipa_icon_from") == newest["id"] and (not current or (ICON_DIR / current.rsplit("/", 1)[-1]).is_file()):
        return False
    png = extract_icon(IPA_DIR / newest["file"])
    url = ""
    if png:
        name = f"{slug(app['bundleIdentifier'])}-ipa-{hashlib.sha256(png).hexdigest()[:12]}.png"
        if not (ICON_DIR / name).is_file():
            (ICON_DIR / name).write_bytes(png)
        url = f"/icons/{name}"
    if current and current != url and current.startswith(f"/icons/{slug(app['bundleIdentifier'])}-ipa-"):
        (ICON_DIR / current.rsplit("/", 1)[-1]).unlink(missing_ok=True)   # the previous version's icon
    app["ipa_icon"], app["ipa_icon_from"] = url, newest["id"]
    store.save()
    return current != url


def backfill_ipa_icons() -> None:
    """At startup: icons for versions published before icons were taken from the .ipa."""
    for app in list(store.data["apps"].values()):
        try:
            refresh_ipa_icon(app)
        except Exception:
            pass


async def refresh_appstore(app: dict) -> dict | None:
    """Look the app up again; what was saved stays if there's no answer. Returns what appstore_lookup does."""
    info = await enrich.appstore_lookup(app.get("appstore_bundle_id") or app["bundleIdentifier"])
    if info:
        # Don't copy the App Store description into the app: store apps such as
        # FlareStore already show their own "On the App Store" card, so it
        # would appear twice. The source builds a tweak description instead.
        app["appstore"] = info
        store.save()
    return info


async def enrich_versions(app: dict, versions: list[dict]) -> bool:
    """Fill in the release notes of these versions of one app, looking the app up once.
    Returns False if GitHub or the App Store didn't answer; notes saved from it stay."""
    if not versions:
        return True
    own = is_own(app)
    releases, info = await asyncio.gather(
        enrich.github_releases(app.get("github_repo", "")),
        enrich.appstore_lookup("") if own else refresh_appstore(app))   # your own app has no listing to look up
    for v in versions:
        # Your own app's GitHub release is matched by the app's version, a tweak's by the tweak's.
        if releases is not None:
            v["github_release"] = enrich.pick_release(releases, v["version"] if own else v.get("tweakVersion"))
        # App Store notes describe the *current* store version, so only attach them
        # when this IPA is built on that exact version. Your own app has none.
        if own:
            v["appstore_notes"] = None
        elif info and info["version"] and version_tuple(info["version"]) == version_tuple(v["version"]):
            v["appstore_notes"] = {"version": info["version"], "releaseNotes": info.get("releaseNotes", "")}
        else:
            v.setdefault("appstore_notes", None)
        v["localizedDescription"] = enrich.compose_notes(app, v)
    return releases is not None and info is not None


def published_name(app: dict, version: str, tweak_version: str, variant: str | None, sha: str) -> str:
    """<Tweak>_<tweak version>_<App>_<app version>[_<variant>]_<hash>.ipa. The hash
    keeps every published file name unique, so caches can keep files for good."""
    base = app.get("base_app_name") or (app.get("appstore") or {}).get("trackName", "")
    parts = [app["name"], tweak_version, base, version, variant or ""]
    return "_".join(slug(p).replace("_", "-") for p in parts if p) + f"_{sha[:8]}.ipa"


async def ingest(tmp_path: Path, original_name: str, custom_notes: str = "", origin: str = "upload",
                 *, metadata: dict | None = None) -> dict:
    """Publish an .ipa. The file at tmp_path is moved into place, or deleted if it can't be published."""
    try:
        meta = metadata if metadata is not None else await asyncio.to_thread(inspect_ipa, tmp_path)
        return await _publish(tmp_path, original_name, custom_notes, origin, meta)
    finally:
        tmp_path.unlink(missing_ok=True)


async def _publish(tmp_path: Path, original_name: str, custom_notes: str, origin: str, meta: dict) -> dict:
    if not meta["bundleIdentifier"] or not meta["version"]:
        raise ValueError("The .ipa is missing a bundle ID or version in Info.plist.")
    sha = await asyncio.to_thread(sha256_file, tmp_path)

    existing = next((v for v in store.data["versions"] if v["sha256"] == sha), None)
    if existing:
        return {**existing, "duplicate": True}

    created = meta["bundleIdentifier"] not in store.data["apps"]
    app = store.ensure_app(meta["bundleIdentifier"], meta["name"])
    if created and await refresh_appstore(app) == {}:
        # A new bundle ID the App Store says it doesn't have is an app you made.
        # (If the App Store couldn't be asked, it stays a tweak; change it on the Listing tab.)
        app["kind"] = "own"
        store.save()
    dest_dir = IPA_DIR / slug(app["bundleIdentifier"])
    dest_dir.mkdir(parents=True, exist_ok=True)
    tweak_version = "" if is_own(app) else tweak_version_from(original_name)
    filename = published_name(app, meta["version"], tweak_version, (parse_name(original_name) or {}).get("variant"), sha)
    await asyncio.to_thread(shutil.move, str(tmp_path), dest_dir / filename)

    v = {
        "id": new_id(),
        "bundleIdentifier": app["bundleIdentifier"],
        "version": meta["version"],
        "buildVersion": meta["buildVersion"],
        "minOSVersion": meta["minOSVersion"],
        "tweakVersion": tweak_version,
        "date": now_iso(),
        "size": os.path.getsize(dest_dir / filename),
        "sha256": sha,
        "file": f"{slug(app['bundleIdentifier'])}/{filename}",
        "original_name": original_name,
        "origin": origin,
        "privacy": meta["privacy"],
        "entitlements": meta["entitlements"],
        "custom_notes": custom_notes,
        "published": True,
    }
    try:
        await enrich_versions(app, [v])
    except Exception as e:  # enrichment is a nice-to-have; never lose an upload over it
        v["localizedDescription"] = enrich.compose_notes(app, v)
        v["enrich_error"] = str(e)
    store.data["versions"].append(v)
    store.save()
    try:
        await asyncio.to_thread(refresh_ipa_icon, app)
    except Exception:
        pass   # the version is published either way; the icon is a nicety
    return v
