"""Get an app from the App Store through the optional companion container (appstore/).

Sidestash never holds the Apple login. It asks the companion for a status, a
version list or one decrypted IPA, checks that file again itself, and puts it
behind the same secret link Upload .ipa makes. It can pass on the vault's
passphrase to unlock it, and never keeps or logs it. Blank settings turn this off.

A build asks for an app by using "appstore:latest" or "appstore:<version ID>" as its
input. builds.py swaps that for a link from fetch() before it starts the run, so
nothing here has to outlive a page or a restart. One fetch runs at a time.
"""
import asyncio
import errno
import logging
import os
import plistlib
import re
import secrets
import zipfile
from pathlib import Path

import httpx

from . import uploads
from .ipa import inspect_ipa
from .store import TMP_DIR, save_stream

log = logging.getLogger("appstore")

URL = os.environ.get("APPSTORE_URL", "").strip().rstrip("/")
TOKEN = os.environ.get("APPSTORE_TOKEN", "").strip()
TRANSPORT = None                 # tests put a fake companion here
TIMEOUT = httpx.Timeout(30, connect=5)
PAUSE = 2                        # seconds between polls
LIMIT = 90 * 60                  # longest one fetch may take
BUSY_TRIES = 900                 # half an hour: the companion may be finishing something else first
LOST_TRIES = 15                  # polls in a row that may fail before giving up
BUNDLE = re.compile(r"[A-Za-z0-9][A-Za-z0-9.-]{0,154}")
VERSION = re.compile(r"[0-9]{1,20}")
CHOICE = re.compile(r"appstore:(?:latest|([0-9]{1,20})(?::[\w.() -]{0,40})?)")   # the version's name is only for show
EMAIL = re.compile(r"[\w.+-]@[\w-]+\.\w")   # one character before the @: a longer match gets slow on long text
ACCOUNT_KEYS = ("appleid", "username", "personid", "purchaserid", "dsid", "familyid", "accountinfo", "accountid")

MESSAGES = {
    "no_vault": "The App Store container isn't set up yet. Open its Console and run: appstore setup",
    "locked": "The App Store vault is locked.",
    "needs_model": "Import your UnfairPlay file into the App Store container first. The README has the command.",
    "needs_login": "Apple wants you to sign in again. Open the App Store container's Console and run: appstore login",
    "unreachable": "Sidestash can't reach the App Store container. Check that it's running.",
    "token": "The App Store container refused the token. Use the same APPSTORE_TOKEN in both containers.",
    "lost": "The App Store container lost this download (it may have been locked or restarted). Try again.",
    "wrong_app": "The App Store container sent a different app, so it was deleted.",
    "account_data_found": "The decrypted app didn't pass the safety check, so it was deleted.",
    "bad_file": "The file from the App Store container isn't a valid .ipa, so it was deleted.",
    "no_space": "There isn't enough free space on the server.",
    "timeout": "It took too long, so it was stopped. Try again.",
    "failed": "Something went wrong. Use Upload .ipa for now.",
}

# What unlocking says. The container's own text isn't shown: it was just handed the passphrase.
UNLOCK_MESSAGES = {
    "wrong_passphrase": "Wrong passphrase, or the vault file is damaged.",
    "too_many_tries": "Too many wrong tries. Wait a minute and try again.",
    "not_in_memory": "The App Store container's /run/appstore isn't a tmpfs mount, so the vault stays locked. Check its extra parameters.",
    "busy": "The App Store container is busy with something else. Try again in a moment.",
    **{k: MESSAGES[k] for k in ("no_vault", "unreachable", "token")},
}
UNLOCK_FAILED = ("Couldn't unlock it from here. Update both containers, or open the App Store container's "
                 "Console and run: appstore unlock")

_one = asyncio.Lock()
one_change = asyncio.Lock()      # held from checking the dashboard password until the vault has answered


class AppStoreError(Exception):
    def __init__(self, code: str, message: str = ""):
        self.code = code
        super().__init__(message or MESSAGES.get(code) or MESSAGES["failed"])


def configured() -> bool:
    return bool(URL and TOKEN)


# ---------------- talking to the companion ----------------

def _client() -> httpx.AsyncClient:
    # trust_env=False: a proxy set in the environment must never see the token
    return httpx.AsyncClient(base_url=URL, headers={"Authorization": f"Bearer {TOKEN}"}, timeout=TIMEOUT,
                             follow_redirects=False, trust_env=False, transport=TRANSPORT)


def _refusal(status: int, r: httpx.Response | None) -> AppStoreError:
    """The companion's code and plain message, and nothing else it said."""
    if status == 401:
        return AppStoreError("token")
    try:
        e = r.json()["error"]
        code, message = str(e["code"])[:40], str(e["message"])[:300]
    except Exception:
        return AppStoreError("no_route" if status == 404 else "failed")
    return AppStoreError(code, message.replace(TOKEN, "…"))


async def _call(client: httpx.AsyncClient, method: str, path: str, **kw) -> dict:
    try:
        r = await client.request(method, path, **kw)
    except Exception as e:     # the text of these can quote headers, so only the type is logged
        log.warning("App Store container unreachable (%s)", type(e).__name__)
        raise AppStoreError("unreachable") from None
    if not r.is_success:
        raise _refusal(r.status_code, r)
    try:
        body = r.json()
        if not isinstance(body, dict):
            raise ValueError
    except ValueError:
        raise AppStoreError("failed") from None
    return body


async def status() -> dict:
    try:
        async with _client() as client:
            state = str((await _call(client, "GET", "/status")).get("state"))
    except AppStoreError as e:
        return {"state": "unreachable", "message": str(e)}
    return {"state": state, "message": "" if state == "ready" else MESSAGES.get(state, MESSAGES["failed"])}


async def _with_passphrase(path: str, otherwise: str, **body: str) -> None:
    try:
        async with _client() as client:
            await _call(client, "POST", path, json=body)
    except AppStoreError as e:
        raise AppStoreError(e.code, UNLOCK_MESSAGES.get(e.code, otherwise)) from None


async def change_passphrase(old: str, new: str) -> None:
    await _with_passphrase("/passphrase", "The App Store container couldn't change its passphrase.", old=old, new=new)


async def unlock(passphrase: str, old: str = "") -> str:
    """old: the vault's passphrase, if it still has another one. It then moves to this one first.
    Returns something to tell the user, if there is anything."""
    note = ""
    if old:
        try:
            await change_passphrase(old, passphrase)
        except AppStoreError as e:
            if e.code != "no_route":
                raise
            # a container from before it could do this
            passphrase, note = old, "Unlocked. Update the App Store container, or it will keep asking for its old passphrase."
    await _with_passphrase("/unlock", UNLOCK_FAILED, passphrase=passphrase)
    return note


def bundle_for(app: dict) -> str:
    """The App Store bundle ID from the app's own settings, never from the request."""
    bundle = str(app.get("appstore_bundle_id") or app.get("bundleIdentifier") or "").strip()
    if not BUNDLE.fullmatch(bundle):
        raise AppStoreError("bad_bundle", "The App Store bundle ID doesn't look right. Check it on the Listing tab.")
    return bundle


async def versions(bundle: str, before: str | None) -> dict:
    params = {"bundle_id": bundle, **({"before": before} if before else {})}
    async with _client() as client:
        r = await _call(client, "GET", "/versions", params=params)
    try:
        found = [{"id": str(v["id"]), "version": str(v.get("version", ""))[:40], "date": str(v.get("date", ""))[:10]}
                 for v in r["versions"] if VERSION.fullmatch(str(v["id"]))]
        older = str(r.get("next") or "")
        return {"loading": bool(r["loading"]), "versions": found, "next": older if VERSION.fullmatch(older) else None}
    except (KeyError, TypeError, AttributeError):
        raise AppStoreError("failed") from None


# ---------------- what a build asks for ----------------

def wanted(inputs: dict) -> bool:
    """Whether these build inputs ask for anything from the App Store."""
    return any(str(v).strip().startswith("appstore:") for v in inputs.values())


def chosen(inputs: dict) -> dict[str, str | None]:
    """The inputs that ask for an App Store app, with the version ID (None: the latest)."""
    out = {}
    for name, value in inputs.items():
        if wanted({name: value}):
            m = CHOICE.fullmatch(str(value).strip())
            if not m:
                raise AppStoreError("bad_version", "That App Store version doesn't look right. Choose it again.")
            out[name] = m.group(1)
    return out


def reset() -> None:
    """At startup: locks for this server's event loop."""
    global _one, one_change
    _one, one_change = asyncio.Lock(), asyncio.Lock()


async def _ask(client, bundle, version_id, acquire) -> str:
    """Start the companion's job and return its ID."""
    body = {"bundle_id": bundle, "version_id": version_id, "acquire": acquire}
    for attempt in range(BUSY_TRIES):
        asking = asyncio.ensure_future(_call(client, "POST", "/fetch", json=body))
        try:
            remote = str((await asyncio.shield(asking)).get("id"))
            break
        except asyncio.CancelledError:      # wait for its answer, or the job would run on unknown to anyone
            try:
                await _call(client, "DELETE", f"/jobs/{(await asking).get('id')}")
            except AppStoreError:
                pass
            raise
        except AppStoreError as e:
            if e.code != "busy" or attempt == BUSY_TRIES - 1:
                raise
            await asyncio.sleep(PAUSE)
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", remote):
        raise AppStoreError("failed")
    return remote


async def _wait(client, remote) -> None:
    lost = 0
    while True:
        try:
            r = await _call(client, "GET", f"/jobs/{remote}")
            lost = 0
        except AppStoreError as e:
            lost += 1
            if e.code == "unreachable" and lost < LOST_TRIES:
                await asyncio.sleep(PAUSE)
                continue
            # a job the companion no longer knows is a 404 with no error of its own
            raise AppStoreError("lost") if e.code in ("no_route", "failed") else e
        if r.get("state") == "ready":
            return
        if r.get("state") == "failed":
            error = r.get("error") or {}
            raise AppStoreError(str(error.get("code", "failed"))[:40],
                                str(error.get("message", ""))[:300].replace(TOKEN, "…"))
        await asyncio.sleep(PAUSE)


async def _take(client, remote, tmp: Path) -> None:
    async with client.stream("GET", f"/jobs/{remote}/ipa") as r:
        if r.status_code != 200:
            raise AppStoreError("lost")
        await save_stream(r.aiter_bytes(1 << 20), tmp)


class _Once(dict):
    """A plist may repeat a key, and a plain dict would hide all but the last one."""

    def __setitem__(self, key, value):
        if key in self:
            raise AppStoreError("account_data_found")
        super().__setitem__(key, value)


def _account_keys(value):
    """Account fields and email addresses. Only the companion knows the account itself, so
    it's the one that looks for that exact email and ID everywhere in the app."""
    if isinstance(value, (str, bytes)):
        text = value.decode("latin-1") if isinstance(value, bytes) else value
        if EMAIL.search(text.replace("\0", "")):
            yield "email"
    elif isinstance(value, dict):
        for k, v in value.items():
            key = str(k).lower().replace("-", "").replace("_", "")
            if key.endswith(ACCOUNT_KEYS):
                yield k
            yield from _account_keys(str(k))
            yield from _account_keys(v)
    elif isinstance(value, list):
        for v in value:
            yield from _account_keys(v)


def verify(path: Path, bundle: str) -> dict:
    """Check the file here too, rather than trusting the companion."""
    try:
        meta = inspect_ipa(path)
        if meta["bundleIdentifier"] != bundle:
            raise AppStoreError("wrong_app")
        with zipfile.ZipFile(path) as z:
            for info in z.infolist():
                parts = info.filename.lower().split("/")
                if "sc_info" in parts or (info.is_dir() and info.file_size):   # a folder can't hold data itself
                    raise AppStoreError("account_data_found")
                if parts[-1] == "itunesmetadata.plist" and any(
                        _account_keys(plistlib.loads(z.read(info), dict_type=_Once))):
                    raise AppStoreError("account_data_found")
    except (AppStoreError, OSError):
        raise
    except Exception:    # not a zip, no Info.plist, or a damaged one
        raise AppStoreError("bad_file") from None
    return meta


async def fetch(bundle: str, version_id: str | None, acquire: bool, base: str,
                resume: str | None = None, started=lambda remote: None) -> tuple[str, str]:
    """Get one app. Returns its private link and version. Cancelling this also stops the companion.
    started is told the companion's job ID; resume picks that job up again after a crash."""
    async with _one:
        tmp = TMP_DIR / f"appstore-{secrets.token_hex(12)}.part"
        try:
            async with asyncio.timeout(LIMIT), _client() as client:
                remote = resume
                try:
                    if resume:
                        try:
                            await _wait(client, resume)
                        except AppStoreError as e:
                            if e.code != "lost":
                                raise
                            remote = None
                    if not remote:
                        remote = await _ask(client, bundle, version_id, acquire)
                        started(remote)
                        await _wait(client, remote)
                    await _take(client, remote, tmp)
                finally:
                    if remote:
                        try:
                            await _call(client, "DELETE", f"/jobs/{remote}")
                        except AppStoreError:
                            pass          # it expires there on its own
            meta = await asyncio.to_thread(verify, tmp, bundle)
            uploads.prune()
            u = uploads.add(tmp, f"{bundle}_{meta['version']}.ipa", meta, private=True)
            return uploads.link(base, u), meta["version"]
        except AppStoreError:
            raise
        except TimeoutError:
            raise AppStoreError("timeout") from None
        except httpx.HTTPError as e:
            log.warning("App Store download failed (%s)", type(e).__name__)
            raise AppStoreError("unreachable") from None
        except Exception as e:
            log.error("App Store fetch failed (%s)", type(e).__name__)
            raise AppStoreError("no_space" if getattr(e, "errno", None) == errno.ENOSPC else "failed") from None
        finally:
            tmp.unlink(missing_ok=True)   # already moved away if it worked
