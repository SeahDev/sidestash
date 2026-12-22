"""A pretend App Store container, for tests and for looking at the dashboard. No Apple involved.

    uv run --no-project --python 3.12 --with-requirements requirements.txt \
      python tests/fake_companion.py --state ready --outcome ok

The passphrase that unlocks it is "correct horse battery", until it's changed.
State: ready, locked, no_vault, needs_model, needs_login.
Outcome of a fetch: ok, not_owned, wrong_bundle, account_data.
"""
import argparse
import io
import plistlib
import secrets
import time
import zipfile

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, Response

TOKEN = "fake-token-fake-token-fake-token-fake-token"
PASSPHRASE = "correct horse battery"
STAGES = ("downloading", "decrypting", "checking")
ERRORS = {
    "locked": "The App Store vault is locked.",
    "needs_login": "Apple wants you to sign in again. Open the App Store container's console and run: appstore login",
    "needs_model": "Import your UnfairPlay file first. The README has the command.",
    "not_owned": "Your Apple account doesn't have this app yet.",
    "busy": "The App Store container is busy with something else. Try again in a moment.",
}


def wrong_passphrase():
    return JSONResponse({"error": {"code": "wrong_passphrase", "message": "Wrong passphrase, or the vault file is damaged."}}, 409)


def fake_ipa(bundle: str, version: str, extra: dict | None = None) -> bytes:
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as z:
        z.writestr("Payload/Fake.app/Info.plist", plistlib.dumps(
            {"CFBundleIdentifier": bundle, "CFBundleShortVersionString": version, "CFBundleName": "Fake"}))
        for name, data in (extra or {}).items():
            z.writestr(name, data)
    return out.getvalue()


def make_app(state="ready", outcome="ok", delay=3.0, name_delay=1.0, token=TOKEN) -> FastAPI:
    """delay: seconds per fetch stage. name_delay: seconds per version name."""
    app = FastAPI()
    app.state.mode, app.state.outcome = state, outcome
    app.state.jobs, app.state.seen, app.state.log = {}, {}, []
    app.state.passphrase = PASSPHRASE

    def signed(request: Request):
        if request.headers.get("authorization") != f"Bearer {token}":
            raise HTTPException(401)
        app.state.log.append(f"{request.method} {request.url.path}")

    auth = [Depends(signed)]

    def refuse(code, status=423):
        return JSONResponse({"error": {"code": code, "message": ERRORS[code]}}, status)

    def state_of(job):
        if job["stopped"]:
            return "failed", "busy"
        stage = int((time.monotonic() - job["started"]) / delay) if delay else len(STAGES)
        if stage < len(STAGES):
            return STAGES[stage], None
        return ("failed", "not_owned") if app.state.outcome == "not_owned" else ("ready", None)

    @app.get("/status", dependencies=auth)
    def status():
        return {"state": app.state.mode, "busy": False, "mac_changed": False}

    @app.post("/unlock", dependencies=auth)
    async def unlock(request: Request):
        if (await request.json())["passphrase"] != app.state.passphrase:
            return wrong_passphrase()
        app.state.mode = "ready"
        return status()

    @app.post("/passphrase", dependencies=auth)
    async def change_passphrase(request: Request):
        body = await request.json()
        if app.state.passphrase not in (body["old"], body["new"]):      # new: it had already changed
            return wrong_passphrase()
        app.state.passphrase = body["new"]
        return status()

    @app.get("/versions", dependencies=auth)
    def versions(bundle_id: str, before: str | None = None):
        if app.state.mode != "ready":
            return refuse("locked" if app.state.mode == "no_vault" else app.state.mode)
        top = int(before) - 1 if before else 900000020
        ids = [str(i) for i in range(top, max(top - 8, 900000000), -1)]
        first = app.state.seen.setdefault((bundle_id, before), time.monotonic())
        known = int((time.monotonic() - first) / name_delay) if name_delay else len(ids)
        found = [{"id": i, "version": f"21.{int(i) - 900000000}.1", "date": f"2026-{1 + int(i) % 12:02d}-12"}
                 for i in ids[:known]]
        return {"loading": known < len(ids), "versions": found,
                "next": ids[-1] if int(ids[-1]) > 900000001 else None}

    @app.post("/fetch", status_code=202, dependencies=auth)
    async def fetch(request: Request):
        if app.state.mode != "ready":
            return refuse("locked" if app.state.mode == "no_vault" else app.state.mode)
        body = await request.json()
        job = {"id": secrets.token_hex(12), "bundle_id": body["bundle_id"], "version_id": body.get("version_id"),
               "acquire": body.get("acquire"), "started": time.monotonic(), "stopped": False}
        app.state.jobs[job["id"]] = job
        app.state.last = job
        return {"id": job["id"], "bundle_id": job["bundle_id"], "state": "downloading", "error": None}

    def find(job_id):
        if job_id not in app.state.jobs:
            raise HTTPException(404)
        return app.state.jobs[job_id]

    @app.get("/jobs/{job_id}", dependencies=auth)
    def job_status(job_id: str):
        job = find(job_id)
        state, code = state_of(job)
        return {"id": job_id, "bundle_id": job["bundle_id"], "state": state,
                "error": {"code": code, "message": ERRORS[code]} if code else None}

    @app.get("/jobs/{job_id}/ipa", dependencies=auth)
    def ipa(job_id: str):
        job = find(job_id)
        if state_of(job)[0] != "ready":
            raise HTTPException(404)
        bundle = "com.example.other" if app.state.outcome == "wrong_bundle" else job["bundle_id"]
        extra = ({"iTunesMetadata.plist": plistlib.dumps({"com.apple.iTunesStore.downloadInfo": {
            "accountInfo": {"AppleID": "someone@example.com"}}})} if app.state.outcome == "account_data" else None)
        version = f"21.{int(job['version_id']) - 900000000}.1" if job["version_id"] else "21.51.1"
        return Response(fake_ipa(bundle, version, extra), media_type="application/octet-stream")

    @app.delete("/jobs/{job_id}", dependencies=auth)
    def remove(job_id: str):
        find(job_id)["stopped"] = True
        del app.state.jobs[job_id]
        return {"ok": True}

    return app


if __name__ == "__main__":
    import uvicorn

    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--state", default="ready", choices=["ready", "locked", "no_vault", "needs_model", "needs_login"])
    p.add_argument("--outcome", default="ok", choices=["ok", "not_owned", "wrong_bundle", "account_data"])
    p.add_argument("--delay", type=float, default=3, help="seconds per fetch stage")
    p.add_argument("--name-delay", type=float, default=1, help="seconds per version name")
    p.add_argument("--port", type=int, default=8687)
    a = p.parse_args()
    print(f"APPSTORE_URL=http://127.0.0.1:{a.port}\nAPPSTORE_TOKEN={TOKEN}", flush=True)
    uvicorn.run(make_app(a.state, a.outcome, a.delay, a.name_delay), host="127.0.0.1", port=a.port, log_level="warning")
