"""Get an app from the App Store through the optional companion container (appstore/).

Sidestash never holds the Apple login. It asks the companion for a status, a
version list or one decrypted IPA, checks that file again itself, and puts it
behind the same secret link Upload .ipa makes. It can pass on the vault's
passphrase to unlock it, and never keeps or logs it. Blank settings turn this off.

One fetch runs at a time and its state is only in memory: after a restart the
dashboard is told to start again.
"""
import asyncio
import errno
import logging
import os
import plistlib
import re
import secrets
import time
import zipfile
from pathlib import Path

import httpx

from . import uploads
from .ipa import inspect_ipa
from .store import TMP_DIR

log = logging.getLogger("appstore")

URL = os.environ.get("APPSTORE_URL", "").strip().rstrip("/")
TOKEN = os.environ.get("APPSTORE_TOKEN", "").strip()
TRANSPORT = None                 # tests put a fake companion here
TIMEOUT = httpx.Timeout(30, connect=5)
PAUSE = 2                        # seconds between polls
LIMIT = 90 * 60                  # longest one fetch may take
BUSY_TRIES = 10                  # the companion may still be letting go of the last job
LOST_TRIES = 15                  # polls in a row that may fail before giving up
BUNDLE = re.compile(r"[A-Za-z0-9][A-Za-z0-9.-]{0,154}")
VERSION = re.compile(r"[0-9]{1,20}")
EMAIL = re.compile(r"[\w.+-]@[\w-]+\.\w")   # one character before the @: a longer match gets slow on long text
ACCOUNT_KEYS = ("appleid", "username", "personid", "purchaserid", "dsid", "familyid", "accountinfo", "accountid")

MESSAGES = {
    "no_vault": "The App Store container isn't set up yet. Open its Console and run: appstore setup",
    "locked": "The App Store container is locked. Open its Console and run: appstore unlock",
    "needs_model": "Import your UnfairPlay file into the App Store container first. The README has the command.",
    "needs_login": "Apple wants you to sign in again. Open the App Store container's Console and run: appstore login",
    "unreachable": "Sidestash can't reach the App Store container. Check that it's running.",
    "token": "The App Store container refused the token. Use the same APPSTORE_TOKEN in both containers.",
    "lost": "The App Store container lost this download (it may have been locked or restarted). Try again.",
    "busy": "Sidestash is already getting an app. Wait for it, or stop it first.",
    "wrong_app": "The App Store container sent a different app, so it was deleted.",
    "account_data_found": "The decrypted app didn't pass the safety check, so it was deleted.",
    "bad_file": "The file from the App Store container isn't a valid .ipa, so it was deleted.",
    "no_space": "There isn't enough free space on the server.",
    "timeout": "It took too long, so it was stopped. Try again.",
    "cancelled": "Cancelled.",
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

_job: dict | None = None
_task: asyncio.Task | None = None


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
        return AppStoreError("failed")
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
    running = None
    if _job and _job["state"] not in ("ready", "failed"):
        running = {k: _job[k] for k in ("id", "bundle_id", "state")}
    try:
        async with _client() as client:
            state = str((await _call(client, "GET", "/status")).get("state"))
    except AppStoreError as e:
        return {"state": "unreachable", "message": str(e), "running": running}
    return {"state": state, "message": "" if state == "ready" else MESSAGES.get(state, MESSAGES["failed"]),
            "running": running}


async def unlock(passphrase: str) -> None:
    try:
        async with _client() as client:
            await _call(client, "POST", "/unlock", json={"passphrase": passphrase})
    except AppStoreError as e:
        raise AppStoreError(e.code, UNLOCK_MESSAGES.get(e.code, UNLOCK_FAILED)) from None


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


# ---------------- one fetch ----------------

def view(job: dict) -> dict:
    return {k: job[k] for k in ("id", "bundle_id", "state", "error", "url", "version")}


def find(job_id: str) -> dict | None:
    return _job if _job and secrets.compare_digest(_job["id"].encode(), job_id.encode()) else None


def start(bundle: str, version_id: str | None, acquire: bool, base: str) -> dict:
    global _job, _task
    if _task and not _task.done():
        raise AppStoreError("busy")
    _job = {"id": secrets.token_hex(12), "bundle_id": bundle, "state": "waiting", "error": None,
            "url": None, "version": "", "stop": False}
    _task = asyncio.create_task(_run(_job, version_id, acquire, base))
    return _job


async def cancel(job_id: str) -> bool:
    job = find(job_id)
    if not job:
        return False
    job["stop"] = True
    if _task and not _task.done():
        await asyncio.wait([_task], timeout=10)
    return True


async def shutdown() -> None:
    """Sidestash is stopping: tell the companion to drop what it's doing for us."""
    if _job:
        await cancel(_job["id"])


def cleanup() -> None:
    """Files left by a fetch that a restart cut off."""
    for f in TMP_DIR.glob("appstore-*.part"):
        try:
            f.unlink(missing_ok=True)
        except OSError as e:   # never worth keeping the source offline for
            log.warning("couldn't delete a leftover download (%s)", type(e).__name__)


def _check_stop(job: dict, deadline: float) -> None:
    if job["stop"]:
        raise AppStoreError("cancelled")
    if time.monotonic() > deadline:
        raise AppStoreError("timeout")


async def _ask(client, job, version_id, acquire, deadline) -> str:
    """Start the companion's job and return its ID."""
    body = {"bundle_id": job["bundle_id"], "version_id": version_id, "acquire": acquire}
    for attempt in range(BUSY_TRIES):
        _check_stop(job, deadline)
        try:
            remote = str((await _call(client, "POST", "/fetch", json=body)).get("id"))
            break
        except AppStoreError as e:
            if e.code != "busy" or attempt == BUSY_TRIES - 1:
                raise
            await asyncio.sleep(PAUSE)
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", remote):
        raise AppStoreError("failed")
    return remote


async def _wait(client, job, remote, deadline) -> None:
    lost = 0
    while True:
        _check_stop(job, deadline)
        try:
            r = await _call(client, "GET", f"/jobs/{remote}")
            lost = 0
        except AppStoreError as e:
            lost += 1
            if e.code == "unreachable" and lost < LOST_TRIES:
                await asyncio.sleep(PAUSE)
                continue
            # a job the companion no longer knows is a 404 with no error of its own
            raise AppStoreError("lost") if e.code == "failed" else e
        state = r.get("state")
        if state == "ready":
            return
        if state == "failed":
            error = r.get("error") or {}
            raise AppStoreError(str(error.get("code", "failed"))[:40],
                                str(error.get("message", ""))[:300].replace(TOKEN, "…"))
        if state in ("downloading", "decrypting", "checking"):
            job["state"] = state
        await asyncio.sleep(PAUSE)


async def _take(client, job, remote, tmp: Path, deadline) -> None:
    async with client.stream("GET", f"/jobs/{remote}/ipa") as r:
        if r.status_code != 200:
            raise AppStoreError("lost")
        with open(tmp, "wb") as f:
            async for chunk in r.aiter_bytes(1 << 20):
                _check_stop(job, deadline)
                f.write(chunk)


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


async def _run(job: dict, version_id: str | None, acquire: bool, base: str) -> None:
    tmp = TMP_DIR / f"appstore-{job['id']}.part"
    deadline = time.monotonic() + LIMIT
    try:
        async with _client() as client:
            remote = await _ask(client, job, version_id, acquire, deadline)
            try:
                await _wait(client, job, remote, deadline)
                job["state"] = "checking"
                await _take(client, job, remote, tmp, deadline)
            finally:
                try:
                    await _call(client, "DELETE", f"/jobs/{remote}")
                except AppStoreError:
                    pass          # it expires there on its own
        meta = await asyncio.to_thread(verify, tmp, job["bundle_id"])
        _check_stop(job, deadline)
        uploads.prune()
        u = uploads.add(tmp, f"{job['bundle_id']}_{meta['version']}.ipa", meta)
        job.update(state="ready", url=uploads.link(base, u), version=meta["version"])
    except AppStoreError as e:
        _fail(job, e.code, str(e))
    except httpx.HTTPError as e:
        log.warning("App Store download failed (%s)", type(e).__name__)
        _fail(job, "unreachable")
    except Exception as e:
        log.error("App Store fetch failed (%s)", type(e).__name__)
        _fail(job, "no_space" if getattr(e, "errno", None) == errno.ENOSPC else "failed")
    finally:
        tmp.unlink(missing_ok=True)   # already moved away if it worked


def _fail(job: dict, code: str, message: str = "") -> None:
    job.update(state="failed", error={"code": code, "message": message or MESSAGES.get(code, MESSAGES["failed"])})
