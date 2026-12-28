"""Run a build repo's IPA workflow on GitHub Actions, wait for it, import the result.

A build whose inputs ask for an App Store app gets that first. It's "pending" until
its run is sent to GitHub: "locked" while the vault waits for its passphrase, then
"getting". Everything it needs is saved, so a restart picks it up again.
"""
import asyncio
import datetime as dt
import logging
import re
import shutil
import zipfile
import zlib
from pathlib import Path

import httpx

from . import appstore, uploads
from .enrich import API, GITHUB_TOKEN, gh_headers
from .ingest import ingest
from .ipa import INFO_RE
from .store import TMP_DIR, new_id, now_iso, save_stream, store

log = logging.getLogger("builds")
POLL_SECONDS = 30
TIMEOUT = dt.timedelta(hours=3)
NO_RUN = dt.timedelta(minutes=15)  # how long GitHub may take to list a new run
UNLOCK_POLL = 3  # seconds between looks at a locked vault
MAX_MISSES = 10  # failed polls in a row (about 5 minutes) before a build is marked failed
PLAIN_FILES = {".txt", ".log", ".md", ".json", ".xml", ".html", ".plist", ".yml", ".yaml", ".csv", ".sha256"}
DEB = re.compile(r"(?<![a-z0-9])debs?(?![a-z0-9])")   # "package-deb", but not "app-debug" or a commit like 91deb28
DAMAGED = (zipfile.BadZipFile, zlib.error, EOFError, NotImplementedError, RuntimeError)   # what zipfile raises for one
_tasks: dict[str, asyncio.Task] = {}
_retrying: set[str] = set()   # failed builds with a retry being sent


class BuildError(Exception):
    pass


def _now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def _parse(ts: str) -> dt.datetime:
    return dt.datetime.fromisoformat(ts.replace("Z", "+00:00"))


def friendly(e: Exception) -> str:
    """Turn GitHub API failures into something you can act on."""
    if isinstance(e, httpx.HTTPStatusError):
        code = e.response.status_code
        if code == 401:
            return "GitHub rejected the token. Check GITHUB_TOKEN on the container and restart it."
        if code == 403:
            return "The token can't do this. It needs Actions read and write access on the build repo."
        if code == 404:
            return "GitHub can't find the build repo, workflow file or run. Check the repo name and that the token covers that repo."
        return f"GitHub returned an error ({code})."
    if isinstance(e, httpx.TransportError):
        return "Couldn't reach GitHub from the server. It will need network access to api.github.com."
    return str(e)


def _set(build: dict, **kw):
    if kw.get("status") in ("done", "failed", "importing"):
        kw.update(waiting_for_mac=False, expected_attempt=None)   # only a running build waits on these
    build.update(kw)
    build["updated"] = now_iso()
    store.save()


async def start_build(bundle_id: str, inputs: dict, base: str = "", acquire: bool = False, links: dict | None = None) -> dict:
    """base: the address App Store apps are offered to GitHub at. acquire: may add a free app to the
    Apple account. links: apps an earlier try already got, by input."""
    if not GITHUB_TOKEN:
        raise BuildError("Set GITHUB_TOKEN on the container to run builds on GitHub Actions.")
    app = store.data["apps"].get(bundle_id)
    if not app:
        raise BuildError("Unknown app.")
    cfg = app.get("build") or {}
    (fork, ref), wf = store.build_target(app), cfg.get("workflow")
    if not fork or not wf:
        raise BuildError("Set a build repo (under Source → Builds, or on this app) and the workflow file first.")

    schema = cfg.get("schema") or {}
    if schema and (schema.get("fork_repo"), schema.get("workflow"), schema.get("ref")) == (fork, wf, ref):
        # Only send inputs the workflow declares: GitHub rejects the run otherwise.
        known = {i["name"]: i for i in schema["inputs"]}
        inputs = {k: v for k, v in inputs.items() if k in known}
        missing = [i.get("description") or i["name"] for i in known.values()
                   if i["required"] and not i["default"] and not str(inputs.get(i["name"], "")).strip()]
        if missing:
            raise BuildError("Fill in: " + ", ".join(missing) + ".")
    clean_inputs = {k: str(v) for k, v in inputs.items() if str(v).strip() != ""}
    build = {
        "id": new_id(), "bundleIdentifier": bundle_id, "fork": fork, "workflow": wf, "ref": ref,
        "status": "starting", "pending": True, "conclusion": None, "run_id": None, "run_url": None,
        "started": now_iso(), "updated": now_iso(), "imported": [], "error": None, "inputs": clean_inputs,
    }
    try:
        wants = appstore.chosen(clean_inputs)
        links = {k: v for k, v in (links or {}).items() if k in wants and uploads.usable(v)}
        locked = False
        if wants.keys() - links.keys():
            if not appstore.configured():
                raise BuildError("The App Store container isn't set up. Use your own .ipa or link instead.")
            if not uploads.reachable_from_internet(base):
                raise BuildError(f"GitHub can't reach {base or 'this server'} to download the app. Set PUBLIC_URL to your public address.")
            vault = await appstore.status()
            if vault["state"] not in ("ready", "locked"):
                raise BuildError(vault["message"])
            locked = vault["state"] == "locked"
        if wants:
            build.update(status="locked" if locked else "getting", vault="locked" if locked else None, base=base, acquire=acquire,
                         bundle=appstore.bundle_for(app), links=links)
    except appstore.AppStoreError as e:
        raise BuildError(str(e)) from None
    store.data["builds"].insert(0, build)
    if not wants:
        try:
            await _dispatch(build)
        except Exception:     # you're told right away, so it needs no place in the history
            store.data["builds"].remove(build)
            store.save()
            raise

    cfg["inputs"] = {**cfg.get("inputs", {}), **inputs}  # remember what you last used
    del store.data["builds"][30:]
    store.save()
    watch(build)
    return build


async def _get_apps(build: dict) -> None:
    """Get each App Store app the build asks for, waiting for the vault if it's locked."""
    if build["bundleIdentifier"] not in store.data["apps"]:
        raise BuildError("This app was removed.")
    bundle = build.get("bundle")     # as it was when you started it, even if the app's settings change meanwhile
    links = build.setdefault("links", {})     # a restored backup has none
    give_up = _parse(build["started"]) + TIMEOUT
    for name, version_id in appstore.chosen(build["inputs"]).items():
        misses = 0
        while not uploads.usable(links.get(name, "")):
            if build["status"] == "locked" and _now() > give_up:
                raise BuildError("The App Store vault wasn't unlocked in time.")
            vault = await appstore.status()
            waiting = build["status"] == "locked"
            misses = misses + 1 if vault["state"] == "unreachable" else 0
            if vault["state"] == "locked" or (waiting and 0 < misses < MAX_MISSES):   # it may be restarting
                if not waiting:
                    _set(build, status="locked", vault="locked")
                await asyncio.sleep(UNLOCK_POLL)
                continue
            if vault["state"] != "ready":
                raise appstore.AppStoreError(vault["state"], vault["message"])
            if build["status"] != "getting":
                _set(build, status="getting", vault="unlocked")
            job_for, job = build.get("remote") or (None, None)
            resume = job if job_for == name else None
            try:
                link, version = await appstore.fetch(bundle, version_id, bool(build.get("acquire")), build["base"],
                                                     resume, lambda job: _set(build, remote=[name, job]))
            except appstore.AppStoreError as e:
                if e.code == "locked":     # it locked itself just then
                    continue
                raise
            links[name] = link
            _set(build, got=version, remote=None)


def vault_unlocked() -> None:
    """Move waiting builds on at once, so the dashboard doesn't offer Unlock until their next look at the vault."""
    for b in store.data["builds"]:
        if b["status"] == "locked":
            _set(b, status="getting", vault="unlocked")


async def _dispatch(build: dict) -> None:
    """Start the workflow run."""
    fork, wf = build["fork"], build["workflow"]
    async with httpx.AsyncClient(timeout=30, headers=gh_headers(), follow_redirects=True) as c:
        # The newest run before this one, so the fallback in _find_run can match
        # by run ID instead of by time (the server's clock may not agree with GitHub's).
        after_run_id = None
        try:
            prev = await c.get(f"{API}/repos/{fork}/actions/workflows/{wf}/runs", params={"per_page": 1})
            if prev.status_code == 200:
                runs = prev.json().get("workflow_runs", [])
                after_run_id = runs[0]["id"] if runs else 0
        except (httpx.HTTPError, ValueError, KeyError):
            pass
        # Saved before asking, so a restart looks for this run and never starts a second one.
        _set(build, pending=False, status="starting", after_run_id=after_run_id, dispatched=now_iso())
        try:
            r = await c.post(f"{API}/repos/{fork}/actions/workflows/{wf}/dispatches",
                             json={"ref": build["ref"], "inputs": {**build["inputs"], **build.get("links", {})},
                                   "return_run_details": True})
        except (httpx.ConnectError, httpx.ConnectTimeout) as e:
            _set(build, pending=True)     # GitHub never heard of it
            raise BuildError(friendly(e)) from None
        except httpx.TransportError as e:
            r = None
            log.warning("build %s: no answer from GitHub (%s), looking for its run", build["id"], type(e).__name__)
    if r is None or r.status_code >= 500:    # it may have started all the same, so look before anything starts another
        _set(build, status="queued")
        return
    if r.status_code not in (200, 204):
        _set(build, pending=True)
        if r.status_code == 422:
            raise BuildError(f"GitHub refused the inputs or branch: {r.json().get('message', r.text[:200])}")
        raise BuildError(friendly(httpx.HTTPStatusError("", request=r.request, response=r)))

    # With return_run_details, GitHub answers with the new run's ID (200). A 204 with
    # no body leaves it to _find_run.
    try:
        run = r.json() if r.status_code == 200 else {}
    except ValueError:
        run = {}
    run_id = run.get("workflow_run_id")
    # only a run GitHub named is certainly ours; _find_run's match is a good guess
    _set(build, status="queued", run_id=run_id, run_url=run.get("html_url"), run_confirmed=bool(run_id))


async def retry_build(build_id: str, base: str = "", acquire: bool = False) -> dict:
    """Start a new run with a failed build's inputs (e.g. GitHub had no runner free)."""
    old = store.find_build(build_id)
    if not old:
        raise BuildError("That build isn't in the history any more.")
    if old["status"] != "failed":
        raise BuildError("Only a failed build can be tried again.")
    _check_not_retrying(build_id)
    inputs = old.get("inputs") or {}
    try:
        uploads.check_links(inputs.values())
        app = store.data["apps"].get(old["bundleIdentifier"]) or {}
        same = old.get("bundle") and old["bundle"] == appstore.bundle_for(app)
    except (LookupError, appstore.AppStoreError) as e:
        raise BuildError(str(e))
    _retrying.add(build_id)
    try:
        return await start_build(old["bundleIdentifier"], inputs, base, acquire, old.get("links") if same else None)
    finally:
        _retrying.discard(build_id)


def _check_not_retrying(build_id: str):
    if build_id in _retrying:
        raise BuildError("This build is already being retried.")


def recheck(build: dict):
    if build["status"] == "done":
        raise BuildError("This build was already published. Its GitHub artifacts may have been removed.")
    if build["status"] == "importing":
        raise BuildError("This build is already being published.")
    if build.get("pending"):
        raise BuildError("This build never reached GitHub. Use Try again.")
    _check_not_retrying(build["id"])
    if build["status"] != "failed":
        raise BuildError("This build is already being checked.")
    _resume_watch(build)


def _resume_watch(build: dict, expected_attempt: int | None = None):
    fields = {"dispatched": now_iso()} if build["run_id"] else {}
    _set(build, status="in_progress" if build["run_id"] else "queued", error=None, conclusion=None,
         waiting_for_mac=False, packaging_job_id=None, packaging_attempt=None,
         expected_attempt=expected_attempt, **fields)
    _tasks.pop(build["id"], None)   # a failed build's watcher may still be closing, and would block a new one
    watch(build)


async def retry_packaging(build: dict):
    build_id = build["id"]
    job_id, attempt = build.get("packaging_job_id"), build.get("packaging_attempt")
    if build["status"] != "failed" or not job_id or not attempt or not build.get("run_id"):
        raise BuildError("Packaging can only be retried after GitHub cancels it while waiting for a Mac.")
    _check_not_retrying(build_id)
    try:
        uploads.check_links([*(build.get("inputs") or {}).values(), *(build.get("links") or {}).values()])
    except LookupError:
        raise BuildError("The build's source IPA link has expired. Choose Try again to get it from the App Store, "
                         "or upload the IPA again and start a new build.") from None
    _retrying.add(build_id)
    try:
        async with httpx.AsyncClient(timeout=30, headers=gh_headers(), follow_redirects=True) as c:
            repo_url = f"{API}/repos/{build['fork']}"
            r = await c.get(f"{repo_url}/actions/runs/{build['run_id']}")
            r.raise_for_status()
            run = r.json()
            if (run.get("run_attempt"), run["status"], run["conclusion"]) != (attempt, "completed", "failure"):
                raise BuildError("The run changed on GitHub. Choose Check GitHub again.")
            try:
                r = await c.post(f"{repo_url}/actions/jobs/{job_id}/rerun")
            except (httpx.ConnectError, httpx.ConnectTimeout):
                raise     # GitHub never heard of it
            except httpx.TransportError:
                r = None
            unsure = r is None or r.status_code >= 500    # it may have started all the same, so watch for it
            if r is not None and r.status_code in (403, 422):   # not only the token: an old run can't be rerun
                try:
                    reason = r.json()["message"]
                except (ValueError, KeyError, TypeError):
                    reason = r.text[:200]
                raise BuildError(f"GitHub refused the retry: {reason} (If that's about access, "
                                 "the token needs Actions read and write on the build repo.)")
            if not unsure:
                r.raise_for_status()
            _resume_watch(build, expected_attempt=attempt + 1)
            if unsure:
                raise BuildError("GitHub didn't confirm the retry. Checking the run to find out.")
    except (httpx.HTTPStatusError, httpx.TransportError) as e:
        raise BuildError(friendly(e)) from None
    finally:
        _retrying.discard(build_id)


async def cancel_build(build_id: str) -> dict:
    """Stop a build that's still running: cancel its GitHub run, if it has one, and stop watching."""
    build = store.find_build(build_id)
    if not build:
        raise BuildError("That build isn't in the history any more.")
    if build["status"] in ("done", "failed"):
        raise BuildError("That build has already finished.")
    if build["status"] == "importing":
        raise BuildError("The build already worked and is being published. Wait a moment.")
    if build["status"] == "starting":     # stopping now could leave a run nobody is watching
        raise BuildError("The build is just starting on GitHub. Try again in a moment.")
    if not build.get("pending") and not build["run_id"]:     # it would run on, with nobody watching
        raise BuildError("GitHub hasn't shown this build's run yet, so it can't be cancelled. Try again in a minute.")
    task = _tasks.pop(build_id, None)
    if task and not task.done():
        task.cancel()
        await asyncio.wait([task], timeout=15)     # lets a download in progress be stopped too
    if build["run_id"]:
        try:
            async with httpx.AsyncClient(timeout=30, headers=gh_headers(), follow_redirects=True) as c:
                r = await c.post(f"{API}/repos/{build['fork']}/actions/runs/{build['run_id']}/cancel")
        except httpx.HTTPError as e:
            watch(build)
            raise BuildError("GitHub didn't cancel the run: " + friendly(e)) from None
        # 409: the run has already finished (for example, cancelled on GitHub).
        if r.status_code not in (202, 409):
            watch(build)   # couldn't cancel it, so keep following it
            raise BuildError("GitHub didn't cancel the run: " +
                             friendly(httpx.HTTPStatusError("", request=r.request, response=r)))
    _set(build, status="failed", conclusion="cancelled", error="Cancelled.")
    return build


def watch(build: dict):
    if build["id"] not in _tasks or _tasks[build["id"]].done():
        _tasks[build["id"]] = asyncio.create_task(_watch(build))


def resume_unfinished():
    for b in store.data["builds"]:
        if b["status"] not in ("done", "failed"):
            watch(b)


async def shutdown() -> None:
    """Sidestash is stopping. Downloads are dropped, and start again with it."""
    getting = [t for b in store.data["builds"] if b.get("pending") and (t := _tasks.get(b["id"])) and not t.done()]
    for t in getting:
        t.cancel()
    if getting:
        await asyncio.wait(getting, timeout=8)


def _sent(build: dict) -> dt.datetime:
    return _parse(build.get("dispatched") or build["started"])


async def _find_run(c: httpx.AsyncClient, build: dict) -> dict | None:
    r = await c.get(f"{API}/repos/{build['fork']}/actions/workflows/{build['workflow']}/runs",
                    params={"event": "workflow_dispatch", "per_page": 10})
    r.raise_for_status()
    # read after asking, and the caller saves the match right away, so two builds never take the same run
    claimed = {b["run_id"] for b in store.data["builds"] if b["run_id"]}
    if any(b["status"] == "starting" and (b["fork"], b["workflow"]) == (build["fork"], build["workflow"])
           for b in store.data["builds"] if b is not build):
        return None     # a new run may be that build's, and GitHub is about to say so
    after = build.get("after_run_id")
    branch = re.sub(r"^refs/(heads|tags)/", "", build.get("ref") or "")     # not saved by older versions
    # Without a run ID from before the dispatch, match by time, allowing for the
    # server's clock running a couple of minutes ahead of GitHub's.
    since = _sent(build) - dt.timedelta(minutes=2)
    for run in sorted(r.json().get("workflow_runs", []), key=lambda x: x["id"]):
        if run["id"] in claimed or (branch and run.get("head_branch") not in (None, branch)):
            continue
        if run.get("created_at") and _parse(run["created_at"]) > _sent(build) + NO_RUN:
            continue     # started long after this build asked for one
        if run["id"] > after if after is not None else _parse(run["created_at"]) >= since:
            return run
    return None


async def _packaging_state(c: httpx.AsyncClient, build: dict, run: dict) -> tuple[bool, int | None]:
    # YTKACE has separate tweak and ipa jobs. Other workflows can use different job layouts.
    attempt = run.get("run_attempt")
    if Path(build.get("workflow") or "").stem.lower() != "ytkace" or not attempt:
        return False, None
    if run["status"] == "completed" and run["conclusion"] != "failure":
        return False, None
    url = f"{API}/repos/{build['fork']}/actions/runs/{build['run_id']}/attempts/{attempt}/jobs"
    # Before settling on a generic failure, give transient job lookups one more chance.
    for retry in (False, True):
        try:
            r = await c.get(url, params={"per_page": 100})
            r.raise_for_status()
            jobs = r.json().get("jobs", [])
            break
        except (httpx.HTTPStatusError, httpx.TransportError) as e:
            if retry or run["status"] != "completed" or (
                isinstance(e, httpx.HTTPStatusError) and e.response.status_code < 500
            ):
                # job detail is optional; keep watching the workflow, and keep what was last known
                return run["status"] != "completed" and bool(build.get("waiting_for_mac")), None
            await asyncio.sleep(POLL_SECONDS)
    if not any(j["name"] == "tweak" and j["conclusion"] == "success" for j in jobs):
        return False, None
    ipa = next((j for j in jobs if j["name"] == "ipa"), None)
    if not ipa or ipa.get("runner_id") or ipa.get("runner_name") or ipa.get("steps"):
        return False, None
    if run["status"] == "completed" and ipa["conclusion"] == "cancelled":
        return False, ipa["id"]
    return ipa["status"] in ("queued", "waiting", "pending"), None


async def _watch(build: dict):
    try:
        if build.get("pending"):
            await _get_apps(build)
            await _dispatch(build)
        elif build["status"] == "starting":     # a restart cut _dispatch off
            _set(build, status="queued")
        async with httpx.AsyncClient(timeout=60, headers=gh_headers(), follow_redirects=True) as c:
            misses = 0
            while _sent(build) + TIMEOUT > _now():
                try:
                    if build["run_id"]:
                        r = await c.get(f"{API}/repos/{build['fork']}/actions/runs/{build['run_id']}")
                        r.raise_for_status()
                        run = r.json()
                    else:
                        run = await _find_run(c, build)
                    misses = 0
                except (httpx.HTTPStatusError, httpx.TransportError) as e:
                    # A run GitHub just created can 404 for a moment, and GitHub has
                    # brief outages. Only a bad token, or errors that last, end the watch.
                    code = getattr(getattr(e, "response", None), "status_code", None)
                    misses += 1
                    if code in (401, 403) or misses >= MAX_MISSES:
                        raise
                    log.warning("build %s: polling run %s failed (%s), retrying", build["id"], build["run_id"], code or type(e).__name__)
                    await asyncio.sleep(POLL_SECONDS)
                    continue
                if not build["run_id"]:
                    if run:
                        _set(build, run_id=run["id"], run_url=run["html_url"], status=run["status"])
                    elif _sent(build) + NO_RUN < _now():
                        raise BuildError("GitHub never listed a run for this build. Check its Actions page before you try again.")
                else:
                    expected = build.get("expected_attempt")
                    if expected and (run.get("run_attempt") or 0) < expected:
                        if _sent(build) + NO_RUN < _now():
                            raise BuildError("GitHub hasn't listed the packaging retry. Choose Check GitHub again.")
                        await asyncio.sleep(POLL_SECONDS)
                        continue  # GitHub can briefly return the previous attempt after accepting a retry
                    waiting, job_id = await _packaging_state(c, build, run)
                    if run["status"] != "completed":
                        if run["status"] != build["status"] or waiting != bool(build.get("waiting_for_mac")) or expected:
                            _set(build, status=run["status"], waiting_for_mac=waiting, expected_attempt=None)
                    elif job_id:
                        _set(build, status="failed", conclusion="failure",
                             packaging_job_id=job_id, packaging_attempt=run["run_attempt"],
                             error="GitHub cancelled packaging before a Mac runner picked it up.")
                        return
                    elif run["conclusion"] == "cancelled":
                        _set(build, status="failed", conclusion="cancelled", error="Cancelled on GitHub.")
                        return
                    elif run["conclusion"] != "success":
                        _set(build, status="failed", conclusion=run["conclusion"],
                             error=f"Workflow finished with '{run['conclusion']}'. Open the run on GitHub for the log.")
                        # Keep the uploaded IPA so you can try again; it expires on its own.
                        return
                    else:
                        _set(build, status="importing", conclusion="success")
                        await _import_artifacts(c, build)
                        return
                await asyncio.sleep(POLL_SECONDS)
            _set(build, status="failed", error="Gave up waiting after 3 hours.")
    except appstore.AppStoreError as e:
        _set(build, status="failed", error=str(e), error_code=e.code)
    except Exception as e:
        if isinstance(e, httpx.HTTPError):   # its text and traceback can quote a signed download link
            log.error("build watcher failed: %s", friendly(e))
        else:
            log.exception("build watcher failed")
        _set(build, status="failed", error=friendly(e))


async def _import_artifacts(c: httpx.AsyncClient, build: dict):
    artifact_api = f"{API}/repos/{build['fork']}/actions/artifacts"
    run_artifacts = f"{API}/repos/{build['fork']}/actions/runs/{build['run_id']}/artifacts"
    artifacts = []
    page = 1
    while True:
        r = await c.get(run_artifacts, params={"per_page": 100, "page": page})
        r.raise_for_status()
        artifacts.extend(a for a in r.json().get("artifacts", []) if not a.get("expired"))
        if "next" not in r.links:
            break
        page += 1
    if not artifacts:
        raise BuildError("No artifacts are available for this run. They may have expired or been removed. Start a new build.")

    imported, seen = [], []
    for art in artifacts:
        if DEB.search(art["name"].lower()) and not art["name"].lower().endswith((".ipa", ".tipa")):
            continue
        zpath = TMP_DIR / f"artifact-{art['id']}.zip"
        try:
            async with c.stream("GET", art["archive_download_url"]) as resp:
                if resp.status_code in (404, 410):
                    raise BuildError("An artifact is no longer available from GitHub. Start a new build.")
                resp.raise_for_status()
                await save_stream(resp.aiter_bytes(1 << 20), zpath)
            found, names = await asyncio.to_thread(_extract_ipas, zpath, art["name"])
        except DAMAGED:
            # An unzipped upload keeps its file name, so a log.txt can be skipped. Anything
            # else should have opened: stop here, with every artifact still on GitHub.
            with open(zpath, "rb") as f:
                looks_zipped = f.read(2) == b"PK"
            if looks_zipped or Path(art["name"]).suffix.lower() not in PLAIN_FILES:
                raise BuildError(f"The artifact '{art['name']}' is damaged or didn't download fully. Try the import again.") from None
            found, names = [], [f"{art['name']} (not a zip file)"]
        finally:
            zpath.unlink(missing_ok=True)
        seen += names
        try:
            for ipa_path, name in found:
                v = await ingest(ipa_path, name, origin=f"actions:{build['run_id']}")
                imported.append({"version": v["version"], "file": name, "duplicate": v.get("duplicate", False)})
        finally:
            for ipa_path, _ in found:   # the ones after a failure; the rest were moved
                ipa_path.unlink(missing_ok=True)

    if not imported:
        listing = ", ".join(seen[:6]) + (" …" if len(seen) > 6 else "")
        raise BuildError(f"Artifacts downloaded, but none contained an .ipa. They held: {listing or 'nothing'}.")
    # Save publication before removing any of the files needed to retry it.
    _set(build, status="done", imported=imported, cleanup_error=None)
    if not build.get("run_confirmed"):
        _set(build, cleanup_error="GitHub didn't confirm which run was this build's, so its files were left there. They expire on their own.")
        return
    # The decrypted IPA it was built from isn't needed any more.
    uploads.remove_linked([*(build.get("inputs") or {}).values(), *(build.get("links") or {}).values()])
    cleanup_failed = False
    for art in artifacts:
        try:
            response = await c.delete(f"{artifact_api}/{art['id']}")
            response.raise_for_status()
        except httpx.HTTPError as e:
            reason = e.response.status_code if isinstance(e, httpx.HTTPStatusError) else type(e).__name__
            log.warning("build %s: could not delete GitHub artifact %s (%s)", build["id"], art["id"], reason)
            cleanup_failed = True
    if cleanup_failed:
        _set(build, cleanup_error="Some build artifacts could not be removed from GitHub.")


def _ipa_name(name: str) -> str:
    """Keep the build's file name (the tweak version is read from it), always ending in .ipa."""
    stem = Path(name).name
    for ext in (".ipa", ".tipa", ".zip"):
        if stem.lower().endswith(ext):
            stem = stem[: -len(ext)]
    return stem + ".ipa"


def _copy_member(z: zipfile.ZipFile, name: str) -> Path:
    target = TMP_DIR / f"{new_id()}.ipa"
    try:
        with z.open(name) as src, open(target, "wb") as dst:
            shutil.copyfileobj(src, dst, 1 << 20)
    except BaseException:
        target.unlink(missing_ok=True)
        raise
    return target


def _check_ipa(path: Path) -> None:
    """Read the whole IPA, so a damaged file inside it is noticed before it's published."""
    with zipfile.ZipFile(path) as z:
        for info in z.infolist():   # testzip() goes by name, so it misses one of two files with the same name
            with z.open(info) as f:   # reading to the end checks it
                while f.read(1 << 20):
                    pass


def _extract_ipas(zpath: Path, artifact_name: str, depth: int = 0) -> tuple[list[tuple[Path, str]], list[str]]:
    """Find IPAs in a downloaded artifact. Returns (ipas, names of everything inside)."""
    out = []
    try:
        with zipfile.ZipFile(zpath) as z:
            names = [n for n in z.namelist() if not n.endswith("/")]
            # upload-artifact with `archive: false` serves the file itself, and an IPA is a zip.
            if any(INFO_RE.match(n) for n in names):
                _check_ipa(zpath)
                target = TMP_DIR / f"{new_id()}.ipa"
                zpath.rename(target)   # not a copy: these can be gigabytes
                return [(target, _ipa_name(artifact_name))], [artifact_name]
            for name in names:
                low = name.lower()
                if low.endswith((".ipa", ".tipa")):
                    out.append((_copy_member(z, name), _ipa_name(name)))
                    _check_ipa(out[-1][0])
                elif low.endswith(".zip") and depth == 0:
                    inner = _copy_member(z, name)
                    try:
                        found, _ = _extract_ipas(inner, name, depth + 1)
                        out += found
                    finally:
                        inner.unlink(missing_ok=True)
    except BaseException:
        for path, _ in out:
            path.unlink(missing_ok=True)
        raise
    return out, [Path(n).name for n in names]
