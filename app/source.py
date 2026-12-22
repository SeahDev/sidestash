"""Build the public AltStore source JSON."""
import re
import uuid
from urllib.parse import quote

from .news import for_source as news_for_source
from .store import is_own


# The categories AltStore-format sources recognize (anything else shows as Other),
# with the names the dashboard shows for them.
CATEGORIES = {
    "developer": "Developer", "entertainment": "Entertainment", "games": "Games",
    "lifestyle": "Lifestyle", "other": "Other", "photo-video": "Photo & Video",
    "social": "Social", "utilities": "Utilities",
}
# App Store genres (primaryGenreName) that have a match; the rest are Other.
GENRES = {
    "Developer Tools": "developer", "Entertainment": "entertainment", "Music": "entertainment",
    "Games": "games", "Lifestyle": "lifestyle", "Health & Fitness": "lifestyle",
    "Food & Drink": "lifestyle", "Shopping": "lifestyle", "Travel": "lifestyle",
    "Photo & Video": "photo-video", "Graphics & Design": "photo-video",
    "Social Networking": "social", "Utilities": "utilities", "Productivity": "utilities",
}


def category_id(value: str) -> str:
    """'Social', 'photo & video' or 'photo-video' -> 'photo-video'; unknown -> '' ."""
    v = (value or "").strip().lower()
    if v in CATEGORIES:
        return v
    by_name = {name.lower(): cid for cid, name in CATEGORIES.items()}
    return by_name.get(v, "")


def app_category(app: dict) -> str:
    """The category you picked, else the App Store's (mapped), else other."""
    chosen = category_id(app.get("category", ""))
    if chosen:
        return chosen
    genre = (app.get("appstore") or {}).get("primaryGenreName", "")
    return GENRES.get(genre, "other")


def screenshot_entry(url: str, mirror: dict | None = None, base: str = "") -> dict:
    """AltStore 2 screenshot object. Sizes help store apps lay them out before loading;
    App Store image links end in e.g. /392x696bb.jpg, which gives them. A link into a
    private repo is replaced by Sidestash's copy (shots.py)."""
    if mirror:
        entry = {"imageURL": base + mirror["path"]}
        if mirror.get("width"):
            entry["width"], entry["height"] = mirror["width"], mirror["height"]
        return entry
    entry = {"imageURL": url}
    m = re.search(r"/(\d+)x(\d+)[a-z]*\.(?:jpe?g|png|webp)$", url)
    if m:
        entry["width"], entry["height"] = int(m.group(1)), int(m.group(2))
    return entry


def app_icon(app: dict) -> str:
    """The icon the source lists: the chosen one, else whichever of the others exists."""
    custom, ipa = app.get("iconURL", ""), app.get("ipa_icon", "")
    store_icon = "" if is_own(app) else (app.get("appstore") or {}).get("artworkUrl512", "")
    order = {"custom": (custom, ipa, store_icon), "appstore": (store_icon, ipa, custom)}.get(
        app.get("icon_source") or "ipa", (ipa, store_icon, custom))
    return next((u for u in order if u), "")


def version_tuple(s: str) -> tuple:
    """A version number to compare; '454.1' and '454.1.0' are the same, as trailing zeros don't count."""
    nums = [int(x) for x in re.findall(r"\d+", s or "")]
    while nums and nums[-1] == 0:
        nums.pop()
    return tuple(nums)


def version_key(v):
    """Newest version number first; upload date breaks ties (same base, newer tweak)."""
    nums = tuple(int(x) for x in re.findall(r"\d+", v["version"]))
    return (nums, v["date"])


def default_description(app: dict, latest: dict) -> str:
    """Used when you haven't written one: says what the tweak is, not what the base app is."""
    lines = []
    if app.get("subtitle"):
        lines.append(app["subtitle"].rstrip(".") + ".")
    base = "" if is_own(app) else app.get("base_app_name")
    by = f" by {app['developerName']}" if app.get("developerName") else ""
    if base:
        lines.append(f"A modified {base}{by}, built on {base} {latest['version']}.")
    if app.get("github_repo"):
        lines.append(f"Source: https://github.com/{app['github_repo']}")
    return "\n\n".join(lines)


def published_apps(data: dict):
    """(app, published versions newest first) for each app that has any, in display order."""
    for app in sorted(data["apps"].values(), key=lambda a: a.get("order", 0)):
        versions = sorted(
            (v for v in data["versions"] if v["bundleIdentifier"] == app["bundleIdentifier"] and v.get("published")),
            key=version_key, reverse=True,
        )
        if versions:
            yield app, versions


def build_source(data: dict, base: str) -> dict:
    src = data["source"]
    apps_out = []
    for app, versions in published_apps(data):
        latest = versions[0]
        store_info = app.get("appstore") or {}
        icon = app_icon(app)
        if icon.startswith("/"):
            icon = base + icon
        screenshots = app.get("screenshots") or (
            store_info.get("screenshotUrls", []) if app.get("use_appstore_screenshots") else []
        )
        mirrors = app.get("screenshot_mirrors") or {}
        shots = [screenshot_entry(u, mirrors.get(u), base) for u in screenshots]
        vs = []
        for v in versions:
            entry = {
                "version": v["version"],
                "buildVersion": v["buildVersion"],
                "date": v["date"],
                "localizedDescription": v.get("localizedDescription", ""),
                "downloadURL": f"{base}/ipa/{v['file']}",
                "size": v["size"],
            }
            if v.get("minOSVersion"):
                entry["minOSVersion"] = v["minOSVersion"]
            vs.append(entry)

        apps_out.append({
            "name": app["name"],
            "bundleIdentifier": app["bundleIdentifier"],
            "developerName": app.get("developerName", ""),
            "subtitle": app.get("subtitle", ""),
            "localizedDescription": app.get("localizedDescription", "").strip() or default_description(app, latest),
            "iconURL": icon,
            "tintColor": app.get("tintColor", "").lstrip("#"),
            "category": app_category(app),
            # AltStore 2 objects, plus the AltStore 1 list of links that many store apps still read.
            "screenshots": shots,
            "screenshotURLs": [s["imageURL"] for s in shots],
            "versions": vs,
            "appPermissions": {
                "entitlements": latest.get("entitlements", []),
                "privacy": latest.get("privacy", {}),
            },
            # Flat legacy fields: older AltStore builds and most signer apps
            # (Feather, ESign-style "AltStore repo" importers) read these.
            "version": latest["version"],
            "versionDate": latest["date"],
            "versionDescription": latest.get("localizedDescription", ""),
            "downloadURL": f"{base}/ipa/{latest['file']}",
            "size": latest["size"],
        })

    icon = src.get("iconURL", "")
    if icon.startswith("/"):
        icon = base + icon
    return {
        "name": src.get("name", "Apps"),
        "identifier": src.get("identifier", "com.example.apps"),
        "subtitle": src.get("subtitle", ""),
        "description": src.get("description", ""),
        "iconURL": icon,
        "website": src.get("website") or base,
        "tintColor": src.get("tintColor", "").lstrip("#"),
        "sourceURL": f"{base}/source.json",
        "featuredApps": [a["bundleIdentifier"] for a in apps_out
                         if data["apps"][a["bundleIdentifier"]].get("featured", True)],
        "apps": apps_out,
        "news": news_for_source(data, base),
    }


def build_playcover(data: dict, base: str, country: str = "us") -> dict:
    """Newest published version of each app, in the shape PlayCover's store reads."""
    src = data["source"]
    out = []
    for app, versions in published_apps(data):
        bundle = app["bundleIdentifier"]
        latest = versions[0]
        # Only apps really on the App Store get a lookup: an empty result crashes the store view.
        listed = not is_own(app) and app.get("appstore")
        entry = {
            "bundleID": bundle,
            "name": app["name"],
            "version": latest["version"],
            "itunesLookup": f"https://itunes.apple.com/lookup?bundleId={quote(bundle)}&country={country}" if listed else "",
            "link": f"{base}/ipa/{latest['file']}",
        }
        if latest.get("sha256"):
            entry["checksum"] = latest["sha256"].lower()
        out.append(entry)
    return {
        "name": src.get("name", "Apps"),
        "id": str(uuid.uuid5(uuid.NAMESPACE_URL, src.get("identifier", "com.example.apps"))),
        "data": out,
    }
