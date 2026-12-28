import asyncio
import hashlib
import hmac
import html
import json
import logging
import os
import re
import secrets
import shutil
import time
import zipfile
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
from fastapi import Depends, FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response
from starlette.background import BackgroundTask

from . import appstore, builds, news, shots, tools, upstream, uploads, workflow
from . import password as password_
from .enrich import compose_notes
from .ingest import backfill_ipa_icons, enrich_versions, ingest, refresh_appstore, refresh_ipa_icon, slug
from .ipa import IPAError, inspect_ipa
from .source import CATEGORIES, app_category, build_playcover, build_source, category_id
from .store import DATA_DIR, ICON_DIR, IPA_DIR, TMP_DIR, clear_tmp, new_id, now_iso, repo_name, store, write_private

logging.basicConfig(level=logging.INFO)
logging.getLogger("httpx").setLevel(logging.WARNING)   # it logs whole URLs, and GitHub's download links are signed


class HideUploadLinks(logging.Filter):
    """Keep the secret part of an uploaded IPA's link out of the access log."""

    def filter(self, record):
        if isinstance(record.args, tuple):
            record.args = tuple(re.sub(r"/base/[^/?\s]+", "/base/…", a) if isinstance(a, str) else a for a in record.args)
        return True


logging.getLogger("uvicorn.access").addFilter(HideUploadLinks())
STATIC = Path(__file__).parent / "static"
ADMIN_USER = os.environ.get("ADMIN_USER", "admin")
ADMIN_TOKEN = os.environ.get("ADMIN_TOKEN", "")
PUBLIC_URL = os.environ.get("PUBLIC_URL", "").rstrip("/")


@asynccontextmanager
async def lifespan(_app):
    if not password_.is_set():
        logging.warning("ADMIN_PASSWORD is not set: the dashboard will refuse every login.")
    clear_tmp()
    store.migrate()
    uploads.prune()
    appstore.reset()
    builds.resume_unfinished()
    asyncio.get_running_loop().run_in_executor(None, backfill_ipa_icons)
    tasks = [asyncio.create_task(upstream.loop()), asyncio.create_task(uploads.prune_loop())]
    yield
    for t in tasks:
        t.cancel()
    await builds.shutdown()


app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)


# ---------------- auth ----------------

SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}
FAIL_LIMIT, FAIL_WINDOW = 10, 15 * 60          # 10 wrong passwords in 15 minutes locks that address out
FAIL_TOTAL = 100                               # this many from anywhere stops all sign-ins: on your own network, an address can be made up
_failures: dict[str | None, list[float]] = {}
SIGNED_IN = None                               # counted apart from any address, so nobody else can use up your tries.
                                               # Not text: an address can be made up, and could then match it.
_checker = ThreadPoolExecutor(1, "password")


def _same(a: str, b: str) -> bool:
    return secrets.compare_digest(a.encode(), b.encode())


def _client(request: Request) -> str:
    return request.client.host if request.client else "?"


def _locked_out(who: str | None) -> bool:
    now = time.monotonic()
    for address, times in list(_failures.items()):     # forget old ones, whoever they were from
        recent = [t for t in times if now - t < FAIL_WINDOW]
        if recent:
            _failures[address] = recent
        else:
            _failures.pop(address, None)
    if len(_failures.get(who, [])) >= FAIL_LIMIT:
        return True
    return who != SIGNED_IN and sum(len(times) for address, times in _failures.items() if address != SIGNED_IN) >= FAIL_TOTAL


async def _with_password(request: Request, password: str, user: str | None = None, then=lambda: None) -> tuple[str, object]:
    """Check the password: "ok", "wrong" or "locked", and what `then` returned if it was right.
    user: the name typed to sign in, or None for someone signed in who's asked again.

    A wrong one counts towards locking that address out, or whoever is signed in. All of it, `then`
    included, is one at a time in a thread of its own: guesses can't get in before earlier ones are
    counted, nothing acts on a password that has just been changed, and waiting ones don't hold up
    the source."""
    ip = _client(request)
    who = SIGNED_IN if user is None else ip

    def run():
        if _locked_out(who):
            return "locked", None
        if password_.matches(password) and (user is None or _same(user, ADMIN_USER)):
            _failures.pop(who, None)
            return "ok", then()
        _failures.setdefault(who, []).append(time.monotonic())
        logging.warning("Wrong dashboard password from %s", ip)
        return "wrong", None
    return await asyncio.get_running_loop().run_in_executor(_checker, run)


def _from_other_site(request: Request) -> bool:
    """True for requests another web page made your browser send (cross-site request forgery).

    The browser sends the sign-in cookie with requests to this address,
    whichever page started it, so changes are only accepted from the dashboard itself:
    it sends an X-Sidestash header, which a page on another site can't add without
    a CORS preflight this server never approves.
    """
    if request.method in SAFE_METHODS:
        return False
    if request.headers.get("sec-fetch-site", "same-origin") not in ("same-origin", "none"):
        return True
    return request.headers.get("x-sidestash") != "1"


def _refuse_other_sites(request: Request) -> None:
    if _from_other_site(request):
        raise HTTPException(403, "Changes are only accepted from the Sidestash dashboard.")


# Signing in sets a cookie holding an expiry time and a signature over it. The
# signing key mixes a random secret kept in /data with the dashboard password,
# so changing the password (or deleting session.key) signs every device out.
SESSION_COOKIE = "sidestash_session"
SESSION_DAYS = 30
_KEY_FILE = DATA_DIR / "session.key"


def _new_key() -> bool:
    return write_private(_KEY_FILE, secrets.token_hex(32))


def _session_key() -> bytes:
    if not _KEY_FILE.exists():
        _new_key()
    secret = _KEY_FILE.read_text().strip()
    return hashlib.sha256(f"{secret}\0{ADMIN_USER}\0{password_.fingerprint()}".encode()).digest()


def _new_session() -> str:
    msg = f"v1.{int(time.time()) + SESSION_DAYS * 86400}"
    return f"{msg}.{hmac.new(_session_key(), msg.encode(), 'sha256').hexdigest()}"


def _signed_in(request: Request) -> bool:
    token = request.cookies.get(SESSION_COOKIE, "")
    try:
        version, expires, sig = token.split(".")
        good = hmac.new(_session_key(), f"{version}.{expires}".encode(), "sha256").hexdigest()
        return version == "v1" and int(expires) > time.time() and _same(sig, good)
    except ValueError:      # not a cookie of ours, or no password to go by
        return False


def _has_upload_token(request: Request) -> bool:
    auth = request.headers.get("authorization", "")
    return bool(ADMIN_TOKEN) and auth.startswith("Bearer ") and _same(auth[7:], ADMIN_TOKEN)


def require_admin(request: Request):
    if _signed_in(request):
        return _refuse_other_sites(request)
    if _has_upload_token(request):
        raise HTTPException(403, "The upload token can only upload apps. Sign in to the dashboard for this.")
    raise HTTPException(401, "Sign in required")


admin = Depends(require_admin)


def require_uploader(request: Request):
    """For publishing an .ipa: the upload token is enough. A browser never sends it on its
    own, so scripts can skip the check for other sites."""
    if not _has_upload_token(request):
        require_admin(request)


uploader = Depends(require_uploader)


def require_appstore(request: Request):
    require_admin(request)
    if not appstore.configured():
        raise HTTPException(404)


companion = Depends(require_appstore)


# ---------------- shared by the routes below ----------------

def _app(bundle_id: str) -> dict:
    app_ = store.data["apps"].get(bundle_id)
    if not app_:
        raise HTTPException(404)
    return app_


def _version(vid: str) -> dict:
    v = store.find_version(vid)
    if not v:
        raise HTTPException(404)
    return v


def _repo(value, label: str) -> str:
    """owner/name from what was typed, which may be the repo's whole address."""
    repo = repo_name(value)
    if repo and not re.fullmatch(r"[\w.-]+/[\w.-]+", repo):
        raise HTTPException(400, f"{label} should look like owner/name.")
    return repo


async def _save_image(file: UploadFile, name: str, label: str, limit: int | None = None) -> str:
    """Keep an uploaded image with the app icons, which /icons/ serves publicly. Returns its address."""
    ext = Path(file.filename or "").suffix.lower()
    if ext not in (".png", ".jpg", ".jpeg", ".webp"):
        raise HTTPException(400, f"{label} must be PNG, JPEG or WebP.")
    data = await file.read()
    if limit and len(data) > limit:
        raise HTTPException(400, f"Keep images under {limit >> 20} MB; store apps show them at phone size.")
    name = f"{name}-{new_id()}{ext}"
    (ICON_DIR / name).write_bytes(data)
    return f"/icons/{name}"


def page(name: str, headers: dict, **values: str) -> HTMLResponse:
    """One of our pages, with what it shares put in where it says /* @include x.css */ (or .js).
    values go in where it says {{name}}."""
    text = re.sub(r"/\* @include ([\w-]+\.(?:css|js)) \*/", lambda m: (STATIC / m[1]).read_text("utf-8"),
                  (STATIC / name).read_text("utf-8"))
    for key, value in values.items():
        text = text.replace("{{" + key + "}}", html.escape(value))
    return HTMLResponse(text, headers=headers)


def base_url(request: Request) -> str:
    return PUBLIC_URL or str(request.base_url).rstrip("/")


async def save_upload(upload: UploadFile) -> Path:
    tmp = TMP_DIR / f"{new_id()}.part"
    try:
        with open(tmp, "wb") as f:       # opened here, so a cancelled upload can't create it afterwards
            await asyncio.to_thread(shutil.copyfileobj, upload.file, f, 1 << 20)   # large: other requests carry on
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    return tmp


# ---------------- public ----------------

# IPAs and images are stored under names that are unique to their content
# (a hash or a random id), so a name never points at different bytes. Caches,
# including Cloudflare's, may keep them for good.
FOREVER = {"Cache-Control": "public, max-age=31536000, immutable"}


def source_response(request: Request, extra: dict | None = None, build=None) -> Response:
    """The source JSON with an ETag, so store apps refreshing an unchanged source
    get a tiny 304 instead of the whole file."""
    body = json.dumps((build or build_source)(store.snapshot(), base_url(request)), separators=(",", ":")).encode()
    etag = '"' + hashlib.sha256(body).hexdigest()[:32] + '"'
    headers = {"Cache-Control": "no-cache", "Access-Control-Allow-Origin": "*", "ETag": etag, **(extra or {})}
    if etag in [t.strip().removeprefix("W/") for t in request.headers.get("if-none-match", "").split(",")]:
        return Response(status_code=304, headers=headers)
    return Response(body, media_type="application/json", headers=headers)


@app.get("/source.json")
@app.get("/apps.json")
def source(request: Request):
    return source_response(request)


@app.get("/playcover.json", include_in_schema=False)
def playcover(request: Request):
    return source_response(request, build=build_playcover)


@app.get("/")
def landing(request: Request):
    """The site root works as the source address too.

    Browsers ask for HTML (their Accept header lists text/html) and get the landing
    page. Store apps such as AltStore and FlareStore don't (AltStore sends */*), so
    they get the source JSON, and https://your-host/ can be added directly.
    """
    vary = {"Vary": "Accept", "Cache-Control": "no-cache"}   # one URL, two answers: tell caches
    if "text/html" in request.headers.get("accept", ""):
        return page("index.html", vary)
    return source_response(request, vary)


@app.get("/ipa/{bundle}/{filename}")
def download_ipa(bundle: str, filename: str):
    path = (IPA_DIR / bundle / filename).resolve()
    if not path.is_relative_to(IPA_DIR.resolve()) or not path.is_file():
        raise HTTPException(404)
    return FileResponse(path, media_type="application/octet-stream", filename=filename, headers=FOREVER)


@app.get("/icons/{filename}")
def icon(filename: str):
    path = (ICON_DIR / filename).resolve()
    if not path.is_relative_to(ICON_DIR.resolve()) or not path.is_file():
        raise HTTPException(404)
    return FileResponse(path, headers=FOREVER)


FAVICONS = {  # path -> (file, type); built by scripts/build-icon.py
    "favicon.ico": ("favicon.ico", "image/x-icon"),
    "favicon.svg": ("favicon.svg", "image/svg+xml"),
    "apple-touch-icon.png": ("apple-touch-icon.png", "image/png"),
    "apple-touch-icon-precomposed.png": ("apple-touch-icon.png", "image/png"),  # older iOS asks for this
}


def _favicon_route(file: str, media: str):
    def serve():
        return FileResponse(STATIC / "favicon" / file, media_type=media, headers={"Cache-Control": "public, max-age=86400"})
    return serve


# Favicons live at the site root, where browsers and iOS look for them. Each path is
# registered on its own (not as /{name}), so they can't shadow /admin or other routes.
for _path, (_file, _media) in FAVICONS.items():
    app.add_api_route(f"/{_path}", _favicon_route(_file, _media), methods=["GET"], include_in_schema=False)


FONT_DIR = STATIC / "fonts"


@app.get("/fonts/{filename}")
def font(filename: str):
    """The page fonts. They never change under a name, so browsers may keep them a year."""
    path = (FONT_DIR / filename).resolve()
    if not path.is_relative_to(FONT_DIR.resolve()) or not path.is_file() or path.suffix != ".woff2":
        raise HTTPException(404)
    return FileResponse(path, media_type="font/woff2", headers=FOREVER)


@app.api_route("/base/{token}/{filename}", methods=["GET", "HEAD"])
def uploaded_ipa(token: str, filename: str, request: Request):
    """A decrypted IPA you uploaded for a build. Only reachable with its secret link."""
    # With If-Range the whole file may be sent whatever the range says, so it counts as all of it.
    rng = "" if "if-range" in request.headers else request.headers.get("range", "")
    path = uploads.find(token, filename, rng, count=request.method == "GET")
    if not path or not path.is_file():
        raise HTTPException(404)
    # Never cached: a cached copy would outlive the link's download limit and expiry.
    return FileResponse(path, media_type="application/octet-stream", filename=filename,
                        headers={"Cache-Control": "private, no-store"})


# ---------------- dashboard ----------------

@app.get("/admin")
def admin_page(request: Request):
    if not _signed_in(request):
        return RedirectResponse("/login", 303)
    return page("admin.html", {"Cache-Control": "no-store"})


@app.get("/admin/")
def admin_slash():
    return RedirectResponse("/admin")


@app.get("/login")
def login_page(request: Request):
    if _signed_in(request):
        return RedirectResponse("/admin", 303)
    return page("login.html", {"Cache-Control": "no-store"})


@app.get("/unlock")
def unlock_page(request: Request):
    """A page of its own, so a password manager sees one plain form and fills the right entry."""
    if not _signed_in(request):
        return RedirectResponse("/login", 303)
    if not appstore.configured():
        return RedirectResponse("/admin", 303)
    if password_.is_saved():
        values = {"user": ADMIN_USER, "label": "Password", "hint": "Use your Sidestash password."}
    else:       # the vault has a passphrase of its own, and this username gives it its own entry in a password manager
        values = {"user": "app-store-vault", "label": "Passphrase", "hint": "Unlock it to get apps from the App Store."}
    return page("unlock.html", {"Cache-Control": "no-store"}, **values)


@app.get("/password")
def password_page(request: Request):
    if not _signed_in(request):
        return RedirectResponse("/login", 303)
    return page("password.html", {"Cache-Control": "no-store"}, user=ADMIN_USER, min=str(password_.MIN), max=str(password_.MAX))


@app.post("/login")
async def login(request: Request, username: str = Form(""), password: str = Form("")):
    """A plain form post, so password managers offer to fill and save it."""
    # Only this site's own sign-in page may sign you in (stops another site signing you in).
    if request.headers.get("sec-fetch-site", "same-origin") not in ("same-origin", "none"):
        raise HTTPException(403)
    result, session = await _with_password(request, password, username, _new_session)
    if result != "ok":
        return RedirectResponse(f"/login?error={result}", 303)
    return _sign_in(request, RedirectResponse("/admin", 303), session)


def _sign_in(request: Request, r: Response, session: str) -> Response:
    r.set_cookie(SESSION_COOKIE, session, max_age=SESSION_DAYS * 86400, path="/",
                 httponly=True, samesite="strict", secure=request.url.scheme == "https")
    return r


async def _typed(request: Request, *names: str) -> list[str]:
    """Passwords from a request's JSON. Errors never quote them."""
    try:
        body = await request.json()
        values = [body[n] for n in names]
        if not all(isinstance(v, str) and v.encode() for v in values):
            raise ValueError
    except (ValueError, KeyError, TypeError):
        raise HTTPException(400, "Fill in every field.") from None
    return values


async def _confirm(request: Request, password: str, then=lambda: None):
    """Ask for the dashboard password again. Never 401: the dashboard would sign you out."""
    result, value = await _with_password(request, password, then=then)
    if result != "ok":
        raise HTTPException(409, "Too many wrong passwords. Try again in 15 minutes." if result == "locked"
                            else "That isn't your current Sidestash password.")
    return value


@app.post("/api/password", dependencies=[admin])
async def change_password(request: Request):
    """Choose the dashboard password, and move the App Store vault to it.

    Saved here first. If the vault can't follow now, or has a passphrase of its own, the unlock
    page asks for its old one once, so there's no order of failures that leaves it shut for good."""
    current, new = await _typed(request, "current", "new")
    if not password_.MIN <= len(new) <= password_.MAX:
        raise HTTPException(400, f"Use at least {password_.MIN} characters, and at most {password_.MAX}.")
    if new == current:
        raise HTTPException(400, "That's the password you have now. Choose a new one.")

    def save() -> tuple[str, bool]:
        sure = _new_key()      # first, so no earlier sign-in can work again if the password is ever reset
        sure = password_.save(new) and sure
        try:
            return _new_session(), sure
        except (OSError, ValueError):       # it has changed all the same: you just have to sign in
            return "", sure
    vault = "none"
    async with appstore.one_change:     # or a slower unlock could move the vault back afterwards
        try:
            session, sure = await _confirm(request, current, save)
        except OSError:
            raise HTTPException(500, "The new password couldn't be saved, so your current one still works. You may have to "
                                     "sign in again. Check that /data has space.") from None
        if appstore.configured():
            try:
                await appstore.change_passphrase(current, new)
                vault = "changed"
            except appstore.AppStoreError as e:
                vault = "none" if e.code == "no_vault" else "asks"
    r = JSONResponse({"ok": True, "vault": vault, "sure": sure})
    return _sign_in(request, r, session) if session else r


@app.post("/logout")
def logout(request: Request):
    if _from_other_site(request):
        raise HTTPException(403)
    r = Response(status_code=204)
    r.delete_cookie(SESSION_COOKIE, path="/")
    return r


def _public(build: dict) -> dict:
    return {k: v for k, v in build.items() if k != "links"}


def _shareable() -> dict:
    """The data without the links of apps from the App Store: those are only for the build that asked."""
    data = store.snapshot()
    data["builds"] = [_public(b) for b in data["builds"]]
    data["uploads"] = [u for u in data.get("uploads", []) if not u.get("private")]
    return data


@app.get("/api/state", dependencies=[admin])
def state(request: Request):
    data = _shareable()
    base = base_url(request)
    data["public_url"] = base
    data["github_ready"] = bool(builds.GITHUB_TOKEN)
    data["public_reachable"] = uploads.reachable_from_internet(base)
    data["password"] = "env" if not password_.is_saved() else "env_left" if password_.FROM_ENV else "saved"
    data["categories"] = CATEGORIES
    data["appstore_ready"] = appstore.configured()   # no call to the companion here
    for a in data["apps"].values():
        # what "Automatic" resolves to: the App Store's category, mapped
        a["category_auto"] = app_category({**a, "category": ""})
        rel = (a.get("upstream") or {}).get("release")
        if rel:
            upstream.mark_newer(rel, a["bundleIdentifier"])
        if a.get("upstream"):
            a["upstream"]["fork"] = upstream.current_fork(a)
    for u in data["uploads"]:
        u["url"] = uploads.link(base, u)
    return data


@app.post("/api/uploads", dependencies=[admin])
async def upload_for_build(request: Request, file: UploadFile = File(...)):
    """Store a decrypted IPA and return a secret link to paste into a build input."""
    if not (file.filename or "").lower().endswith(".ipa"):
        raise HTTPException(400, "Choose an .ipa file.")
    tmp = await save_upload(file)
    try:
        meta = await asyncio.to_thread(inspect_ipa, tmp)
        uploads.prune()
        u = uploads.add(tmp, file.filename, meta)
    except IPAError as e:
        raise HTTPException(400, str(e))
    finally:
        tmp.unlink(missing_ok=True)   # already moved away if it worked
    return {**u, "url": uploads.link(base_url(request), u)}


@app.delete("/api/uploads/{uid}", dependencies=[admin])
def delete_upload(uid: str):
    if not uploads.remove(uid):
        raise HTTPException(404)
    return {"ok": True}


# ---- get from App Store (the optional companion container) ----

@app.get("/api/appstore/status", dependencies=[companion])
async def appstore_status():
    return await appstore.status()


@app.post("/api/appstore/unlock", dependencies=[companion])
async def appstore_unlock(request: Request):
    """passphrase: the dashboard password, or the vault's own until one is chosen here.
    old: the vault's, if it still has another one. It then moves to the dashboard password."""
    one = password_.is_saved()
    [passphrase], old = await _typed(request, "passphrase"), ""
    if one and (await request.json()).get("old"):
        [old] = await _typed(request, "old")
    if len(old) > password_.MAX:         # the container's limit too
        raise HTTPException(400, "A passphrase this long can't be entered here. In the App Store container's Console, run "
                                 "appstore passphrase and choose your Sidestash password as the new one.")
    if len(passphrase) > password_.MAX:
        raise HTTPException(400, "A passphrase this long only works in the App Store container's Console: appstore unlock")
    try:
        async with appstore.one_change:
            if one:
                await _confirm(request, passphrase)
            note = await appstore.unlock(passphrase, old)
    except appstore.AppStoreError as e:     # 409, never 401: the dashboard would sign you out
        if e.code == "wrong_passphrase" and one:
            return JSONResponse({"old_needed": True, "detail": "That isn't the vault's old passphrase, or the vault file is damaged." if old else ""}, 409)
        raise HTTPException(409, str(e))
    builds.vault_unlocked()
    return {"ok": True, "note": note}


@app.get("/api/appstore/versions", dependencies=[companion])
async def appstore_versions(app_id: str, before: str | None = None):
    try:
        bundle = appstore.bundle_for(_app(app_id))
    except appstore.AppStoreError as e:
        raise HTTPException(400, str(e))
    if before is not None and not appstore.VERSION.fullmatch(before):
        raise HTTPException(400, "Invalid version.")
    try:
        return await appstore.versions(bundle, before)
    except appstore.AppStoreError as e:
        raise HTTPException(409 if e.code == "locked" else 502, str(e))   # never 401: the dashboard would sign you out


@app.put("/api/source", dependencies=[admin])
async def update_source(request: Request):
    body = await request.json()
    allowed = {"name", "identifier", "subtitle", "description", "iconURL", "website", "tintColor"}
    icon_before = store.data["source"].get("iconURL")
    store.data["source"].update({k: v for k, v in body.items() if k in allowed})
    store.save()
    store.drop_image(icon_before)
    return store.data["source"]


APP_FIELDS = {"name", "subtitle", "developerName", "localizedDescription", "tintColor", "category",
              "iconURL", "icon_source", "screenshots", "use_appstore_screenshots", "featured", "github_repo",
              "appstore_bundle_id", "base_app_name", "build", "order", "kind"}


@app.post("/api/apps", dependencies=[admin])
async def create_app(request: Request):
    """Add an app before it has any versions, e.g. to set up a GitHub build first."""
    body = await request.json()
    bundle_id = str(body.get("bundleIdentifier", "")).strip()
    if not re.fullmatch(r"[A-Za-z0-9-]+(\.[A-Za-z0-9-]+)+", bundle_id):
        raise HTTPException(400, "Enter the base app's bundle ID, like com.example.app.")
    if bundle_id in store.data["apps"]:
        raise HTTPException(409, "That bundle ID is already in the dashboard.")
    repo = _repo(body.get("github_repo"), "GitHub repo")
    app_ = store.ensure_app(bundle_id, str(body.get("name", "")).strip())
    app_["github_repo"] = repo or app_.get("github_repo", "")
    if repo and not app_.get("developerName"):
        app_["developerName"] = repo.split("/")[0]
    if body.get("base_app_name"):
        app_["base_app_name"] = str(body["base_app_name"]).strip()
    if body.get("kind") in ("tweak", "own"):
        app_["kind"] = body["kind"]
    store.save()
    return app_


@app.put("/api/apps/{bundle_id}", dependencies=[admin])
async def update_app(bundle_id: str, request: Request):
    app_ = _app(bundle_id)
    body = await request.json()
    if "icon_source" in body and body["icon_source"] not in ("ipa", "appstore", "custom"):
        raise HTTPException(400, "Icon must come from the .ipa, the App Store, or a custom image.")
    if "kind" in body and body["kind"] not in ("tweak", "own"):
        raise HTTPException(400, "Type must be Tweaked App or Custom App.")
    if "github_repo" in body:
        body["github_repo"] = _repo(body["github_repo"], "The original repo")
    if isinstance(body.get("build"), dict) and "fork_repo" in body["build"]:
        body["build"]["fork_repo"] = _repo(body["build"]["fork_repo"], "The build repo")
    if body.get("kind") == "own":
        app_["appstore"] = {}   # no App Store listing: no icon, screenshots or genre from it
    if "category" in body:
        # store the id AltStore understands; "" means use the App Store's
        body["category"] = category_id(body["category"])
    before, kind_before, icon_before = store.build_target(app_), app_.get("kind", "tweak"), app_.get("iconURL")
    app_.update({k: v for k, v in body.items() if k in APP_FIELDS})
    store.save()
    store.drop_image(icon_before)
    if "screenshots" in body:
        try:
            await shots.sync(app_)
        except Exception as e:
            app_["screenshot_problems"] = [f"Couldn't copy screenshots: {e}"]
            store.save()
    if app_.get("kind", "tweak") != kind_before:
        # Same versions, new framing: rewrite each version's notes (release matched
        # by the app's version or the tweak's, App Store notes only for tweaks).
        await enrich_versions(app_, store.versions_for(bundle_id))
        store.save()
    if store.build_target(app_) != before and builds.GITHUB_TOKEN:
        upstream.refresh_soon()   # the saved fork status was about the old repo
    return app_


@app.delete("/api/apps/{bundle_id}", dependencies=[admin])
def delete_app(bundle_id: str, versions: bool = False):
    """Remove an app. With ?versions=true its versions and their IPAs go too;
    otherwise an app that still has versions is refused."""
    if bundle_id not in store.data["apps"]:
        raise HTTPException(404)
    if any(b["bundleIdentifier"] == bundle_id and b["status"] not in ("done", "failed") for b in store.data["builds"]):
        raise HTTPException(400, "A build of this app is still running. Wait for it, or cancel it on GitHub.")
    mine = store.versions_for(bundle_id)
    if mine and not versions:
        raise HTTPException(400, "Delete this app's versions first.")
    for v in mine:
        (IPA_DIR / v["file"]).unlink(missing_ok=True)
        store.data["versions"].remove(v)
    folder = (IPA_DIR / slug(bundle_id)).resolve()
    if folder.is_relative_to(IPA_DIR.resolve()) and folder.is_dir() and not any(folder.iterdir()):
        folder.rmdir()
    uploads.remove_linked(link for b in store.data["builds"] if b["bundleIdentifier"] == bundle_id
                          for link in (b.get("links") or {}).values())
    store.data["builds"] = [b for b in store.data["builds"] if b["bundleIdentifier"] != bundle_id]
    app_ = store.data["apps"].pop(bundle_id)
    store.save()
    mirrors = (app_.get("screenshot_mirrors") or {}).values()
    for image in (app_.get("iconURL"), app_.get("ipa_icon"), *(m["path"] for m in mirrors)):
        store.drop_image(image)
    return {"ok": True, "versions_deleted": len(mine)}


@app.post("/api/apps/{bundle_id}/appstore", dependencies=[admin])
async def refresh_store(bundle_id: str):
    app_ = _app(bundle_id)
    info = await refresh_appstore(app_)
    if info is None:
        raise HTTPException(502, "Couldn't reach the App Store. Try again in a moment.")
    if not info:
        raise HTTPException(404, "The App Store has no listing for that bundle ID in the US store.")
    return info


# ---- news ----

@app.post("/api/news", dependencies=[admin])
async def create_news(request: Request):
    try:
        return news.create(await request.json())
    except news.NewsError as e:
        raise HTTPException(400, str(e))


@app.put("/api/news/{nid}", dependencies=[admin])
async def update_news(nid: str, request: Request):
    try:
        return news.update(nid, await request.json())
    except KeyError:
        raise HTTPException(404)
    except news.NewsError as e:
        raise HTTPException(400, str(e))


@app.delete("/api/news/{nid}", dependencies=[admin])
def delete_news(nid: str):
    if not news.delete(nid):
        raise HTTPException(404)
    return {"ok": True}


@app.post("/api/news/image", dependencies=[admin])
async def upload_news_image(file: UploadFile = File(...)):
    return {"url": await _save_image(file, "news", "Images", limit=8 << 20)}


@app.post("/api/apps/{bundle_id}/icon", dependencies=[admin])
async def upload_icon(bundle_id: str, file: UploadFile = File(...)):
    app_ = _app(bundle_id)
    image = await _save_image(file, slug(bundle_id), "Icons")
    old, app_["iconURL"], app_["icon_source"] = app_.get("iconURL"), image, "custom"
    store.save()
    store.drop_image(old)
    return app_


@app.post("/api/upload", dependencies=[uploader])
async def upload(file: UploadFile = File(...), notes: str = Form("")):
    if not (file.filename or "").lower().endswith(".ipa"):
        raise HTTPException(400, "Choose an .ipa file.")
    tmp = await save_upload(file)
    try:
        return await ingest(tmp, file.filename, custom_notes=notes)
    except (IPAError, ValueError) as e:
        raise HTTPException(400, str(e))


@app.patch("/api/versions/{vid}", dependencies=[admin])
async def patch_version(vid: str, request: Request):
    v = _version(vid)
    body = await request.json()
    for k in ("published", "localizedDescription", "custom_notes", "tweakVersion"):
        if k in body:
            v[k] = body[k]
    if "custom_notes" in body and "localizedDescription" not in body:
        v["localizedDescription"] = compose_notes(store.data["apps"][v["bundleIdentifier"]], v)
    store.save()
    if "published" in body:   # the newest published version may have changed, and its icon with it
        await asyncio.to_thread(refresh_ipa_icon, store.data["apps"][v["bundleIdentifier"]])
    return v


@app.post("/api/versions/{vid}/refresh", dependencies=[admin])
async def refresh_version(vid: str):
    v = _version(vid)
    fresh = dict(v)      # all or nothing: a failed lookup mustn't replace notes you edited
    if not await enrich_versions(store.data["apps"][v["bundleIdentifier"]], [fresh]):
        raise HTTPException(502, "Couldn't read everything from GitHub or the App Store, so nothing was changed.")
    v.update({k: fresh[k] for k in ("github_release", "appstore_notes", "localizedDescription")})
    store.save()
    return v


@app.delete("/api/versions/{vid}", dependencies=[admin])
def delete_version(vid: str):
    v = _version(vid)
    (IPA_DIR / v["file"]).unlink(missing_ok=True)
    store.data["versions"].remove(v)
    store.save()
    app_ = store.data["apps"].get(v["bundleIdentifier"])
    if app_:
        refresh_ipa_icon(app_)   # the newest remaining version's icon
    return {"ok": True}


# ---- builds ----

@app.post("/api/updates/check", dependencies=[admin])
async def check_updates():
    """Check every app's original repo for releases and how far behind each fork is."""
    return await upstream.check_all()


@app.get("/api/backup", dependencies=[admin])
def backup():
    """Settings, versions, news and images in one zip. Not the IPAs: they're large,
    and GitHub can build them again. Back up /data as a whole for those."""
    stamp = time.strftime("%Y-%m-%d")
    out = TMP_DIR / f"backup-{new_id()}.zip"
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("db.json", json.dumps(_shareable(), indent=2))
        for f in sorted(ICON_DIR.iterdir()):
            if f.is_file():
                z.write(f, f"icons/{f.name}")
    return FileResponse(out, media_type="application/zip", filename=f"sidestash-backup-{stamp}.zip",
                        headers={"Cache-Control": "no-store"}, background=BackgroundTask(out.unlink, missing_ok=True))


@app.put("/api/build-defaults", dependencies=[admin])
async def set_build_defaults(request: Request):
    """The build repo and branch apps use unless they name their own.
    "apply_all": true also clears every app's own repo and branch."""
    body = await request.json()
    repo = _repo(body.get("repo"), "The build repo")
    ref = str(body.get("ref", "")).strip() or "main"
    store.data["build_defaults"] = {"repo": repo, "ref": ref}
    cleared = 0
    if body.get("apply_all"):
        for a in store.data["apps"].values():
            cfg = a.setdefault("build", {})
            if cfg.get("fork_repo") or cfg.get("ref"):
                cfg["fork_repo"], cfg["ref"] = "", ""
                cleared += 1
    store.save()
    if builds.GITHUB_TOKEN:
        upstream.refresh_soon()   # fork status and build tools for the new repo
    return {**store.data["build_defaults"], "cleared": cleared}


@app.post("/api/tools/update", dependencies=[admin])
async def update_tools(request: Request):
    """Move pinned build tools to their latest version (one commit to pins.json).
    Body: {"repo": "you/builds", "keys": ["cyan"]}; leave out keys for every pin not on hold."""
    body = await request.json()
    try:
        return await tools.update(str(body.get("repo", "")), body.get("keys"))
    except tools.ToolsError as e:
        raise HTTPException(400, str(e))
    except httpx.HTTPError:
        raise HTTPException(502, "Couldn't reach GitHub.")


@app.post("/api/apps/{bundle_id}/sync", dependencies=[admin])
async def sync_fork(bundle_id: str):
    """Pull the original repo's changes into your fork's build branch."""
    app_ = _app(bundle_id)
    try:
        return await upstream.sync_fork(app_)
    except upstream.SyncError as e:
        raise HTTPException(400, str(e))


@app.post("/api/apps/{bundle_id}/workflow", dependencies=[admin])
async def load_workflow(bundle_id: str):
    """Read the inputs the fork's workflow accepts, so the dashboard can show them."""
    app_ = _app(bundle_id)
    cfg = app_.setdefault("build", {})
    (fork, ref), wf = store.build_target(app_), cfg.get("workflow", "")
    try:
        inputs = await workflow.fetch_inputs(fork, wf, ref)
    except workflow.WorkflowError as e:
        raise HTTPException(400, str(e))
    cfg["schema"] = {"fork_repo": fork, "workflow": wf, "ref": ref, "inputs": inputs, "fetched": now_iso()}
    store.save()
    return cfg["schema"]


@app.post("/api/apps/{bundle_id}/build", dependencies=[admin])
async def start_build(bundle_id: str, request: Request):
    inputs = (await request.json()).get("inputs") or {}
    try:
        return _public(await builds.start_build(bundle_id, inputs, base_url(request)))
    except builds.BuildError as e:
        raise HTTPException(400, str(e))


@app.post("/api/builds/{build_id}/rerun", dependencies=[admin])
async def rerun_build(build_id: str, request: Request, acquire: bool = False):
    """acquire: the app isn't on the Apple account yet, and may be added if it's free."""
    try:
        return _public(await builds.retry_build(build_id, base_url(request), acquire))
    except builds.BuildError as e:
        raise HTTPException(400, str(e))


@app.post("/api/builds/{build_id}/cancel", dependencies=[admin])
async def cancel_build(build_id: str):
    try:
        return _public(await builds.cancel_build(build_id))
    except builds.BuildError as e:
        raise HTTPException(400, str(e))


@app.post("/api/builds/{build_id}/retry", dependencies=[admin])
async def retry_watch(build_id: str):
    b = store.find_build(build_id)
    if not b:
        raise HTTPException(404)
    if b["status"] == "done":
        raise HTTPException(400, "This build was already published. Its GitHub artifacts may have been removed.")
    if b["status"] == "importing":
        raise HTTPException(400, "This build is already being published.")
    if b.get("pending"):
        raise HTTPException(400, "This build never reached GitHub. Use Try again.")
    try:
        builds.recheck(b)
    except builds.BuildError as e:
        raise HTTPException(400, str(e)) from None
    return _public(b)


@app.post("/api/builds/{build_id}/retry-packaging", dependencies=[admin])
async def retry_packaging(build_id: str):
    b = store.find_build(build_id)
    if not b:
        raise HTTPException(404)
    try:
        await builds.retry_packaging(b)
    except builds.BuildError as e:
        raise HTTPException(400, str(e)) from None
    return _public(b)
