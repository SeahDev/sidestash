"""PID 1: the HTTP API Sidestash uses, and the private socket the console commands use."""
import asyncio
import base64
import hmac
import json
import logging
import os
import socketserver
import sys
import threading
from contextlib import asynccontextmanager
from pathlib import Path

import uvicorn
from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, Field

from .service import Service
from .tools import MESSAGES, ToolError
from .vault import VaultError

BUNDLE = r"^[A-Za-z0-9][A-Za-z0-9.-]{0,154}$"
VERSION = r"^[0-9]{1,20}$"
HTTP = {"busy": 409, "locked": 423, "needs_model": 423, "needs_login": 423}
log = logging.getLogger("appstore")


class Fetch(BaseModel):
    bundle_id: str = Field(pattern=BUNDLE)
    version_id: str | None = Field(None, pattern=VERSION)
    acquire: bool = False


class Unlock(BaseModel):
    passphrase: str = Field(min_length=1, max_length=1024)


class Change(BaseModel):
    old: str = Field(min_length=1, max_length=1024)
    new: str = Field(min_length=1, max_length=1024)


def make_app(service: Service, token: str) -> FastAPI:
    if len(token) < 32:
        raise SystemExit("Set APPSTORE_TOKEN to a random string of at least 32 characters.")

    def signed(request: Request):
        given = request.headers.get("authorization", "")
        if not hmac.compare_digest(given.encode(), f"Bearer {token}".encode()):
            raise HTTPException(401)

    @asynccontextmanager
    async def lifespan(_app):
        async def tidy():
            while True:
                await asyncio.sleep(30)
                service.expire()
                service.auto_lock()
        task = asyncio.create_task(tidy())
        yield
        task.cancel()

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    auth = [Depends(signed)]

    @app.exception_handler(ToolError)
    def tool_error(_r, e: ToolError):
        return JSONResponse({"error": {"code": e.code, "message": str(e)}}, HTTP.get(e.code, 502))

    @app.exception_handler(RequestValidationError)
    def invalid(_r, _e):
        return JSONResponse({"detail": "Invalid request."}, 422)

    def public(job: dict) -> dict:
        return {k: job[k] for k in ("id", "bundle_id", "state", "error")}

    @app.get("/healthz")
    def health():
        return {"ok": True}

    @app.get("/status", dependencies=auth)
    def status():
        return service.status()

    # The two console commands Sidestash may pass on. Wrong tries are slowed the same way.
    def with_passphrase(action, *passphrases: str):
        try:
            action(*passphrases)
        except VaultError as e:
            return JSONResponse({"error": {"code": e.code, "message": str(e)}}, 409)
        except ToolError:
            raise
        except Exception as e:     # never the text: it could quote the passphrase
            log.error("vault command failed (%s)", type(e).__name__)
            raise ToolError("failed") from None
        return service.status()

    @app.post("/unlock", dependencies=auth)
    def unlock(body: Unlock):
        return with_passphrase(service.unlock, body.passphrase)

    @app.post("/passphrase", dependencies=auth)
    def passphrase(body: Change):
        return with_passphrase(service.change_passphrase, body.old, body.new)

    @app.get("/versions", dependencies=auth)
    def versions(bundle_id: str = Query(pattern=BUNDLE), before: str | None = Query(None, pattern=VERSION)):
        return service.versions(bundle_id, before)

    @app.post("/fetch", status_code=202, dependencies=auth)
    def fetch(body: Fetch):
        return public(service.fetch(body.bundle_id, body.version_id, body.acquire))

    @app.get("/jobs/{job_id}", dependencies=auth)
    def job(job_id: str):
        j = service.find(job_id)
        if not j:
            raise HTTPException(404)
        return public(j)

    @app.get("/jobs/{job_id}/ipa", dependencies=auth)
    def ipa(job_id: str):
        path = service.file(job_id)
        if not path:
            raise HTTPException(404)
        return FileResponse(path, media_type="application/octet-stream", headers={"Cache-Control": "no-store"})

    @app.delete("/jobs/{job_id}", dependencies=auth)
    def remove(job_id: str):
        if not service.remove(job_id):
            raise HTTPException(404)
        return {"ok": True}

    return app


class Console(socketserver.StreamRequestHandler):
    """One JSON line in, one out. The socket sits in a folder only this user can open."""

    def handle(self):
        s, logging_in = self.server.service, False
        try:
            while line := self.rfile.readline(4 << 20):
                try:
                    msg = json.loads(line)
                    cmd, reply = msg.get("cmd"), {}
                    if cmd == "status":
                        reply = s.status()
                    elif cmd == "setup":
                        s.setup(msg["passphrase"])
                    elif cmd == "unlock":
                        s.unlock(msg["passphrase"])
                    elif cmd == "passphrase":
                        s.change_passphrase(msg["old"], msg["new"])
                    elif cmd == "lock":
                        s.lock()
                    elif cmd == "forget":
                        s.forget()
                    elif cmd == "import-model":
                        s.import_model(base64.b64decode(msg["model"]))
                    elif cmd == "login-begin":
                        reply, logging_in = {"home": s.login_begin()}, True
                    elif cmd == "login-end" and logging_in:
                        logging_in = False
                        reply = {"warning": s.login_end(bool(msg.get("ok")))}
                    else:
                        reply = {"error": "Unknown command."}
                except (VaultError, ToolError) as e:
                    reply = {"error": str(e)}
                except Exception as e:
                    log.error("console command failed (%s)", type(e).__name__)
                    reply = {"error": MESSAGES["failed"]}
                self.wfile.write(json.dumps(reply).encode() + b"\n")
        except (BrokenPipeError, ConnectionResetError):
            pass
        finally:
            if logging_in:   # the console went away in the middle of a login
                s.login_end(False)


class ConsoleServer(socketserver.ThreadingUnixStreamServer):
    daemon_threads = True


def serve_console(service: Service, path: Path) -> ConsoleServer:
    path.unlink(missing_ok=True)
    server = ConsoleServer(str(path), Console)
    server.service = service
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def main():
    os.umask(0o077)
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s: %(message)s")
    data, run = Path(os.environ.get("DATA_DIR", "/data")), Path(os.environ.get("RUN_DIR", "/run/appstore"))
    minutes = os.environ.get("LOCK_AFTER_MINUTES", "").strip() or "60"
    if not (minutes.isascii() and minutes.isdigit()):
        sys.exit("LOCK_AFTER_MINUTES must be a whole number of minutes, or 0 to never lock by itself.")
    try:
        service = Service(data, run, int(minutes) * 60)
    except PermissionError:
        sys.exit(f"Can't write to {data} or {run}. The data folder must belong to 99:100 (nobody:users).")
    app = make_app(service, os.environ.get("APPSTORE_TOKEN", ""))
    serve_console(service, run / "console.sock")
    print("Ready. The vault is locked until you run: appstore unlock" if service.vault.exists
          else "Ready. Start with: appstore setup", flush=True)
    uvicorn.run(app, host="0.0.0.0", port=8687, access_log=False, log_level="warning", server_header=False)


if __name__ == "__main__":
    main()
