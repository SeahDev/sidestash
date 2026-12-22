"""Uploads, sign-in and pages: what must hold whichever way the code behind them is arranged."""
import asyncio
import atexit
import base64
import io
import os
import plistlib
import shutil
import tempfile
import threading
import unittest
import zipfile
from unittest.mock import patch

import httpx
from fastapi.testclient import TestClient


def setUpModule():
    global enrich, ingest, main, store_mod, uploads
    data = tempfile.mkdtemp()
    atexit.register(shutil.rmtree, data, True)   # other test modules may share the imported app
    with patch.dict(os.environ, {"DATA_DIR": data, "UPDATE_CHECK_HOURS": "0"}):
        from app import enrich, ingest, main, uploads
        from app import store as store_mod
    for d in (store_mod.IPA_DIR, store_mod.ICON_DIR, store_mod.TMP_DIR, uploads.UPLOAD_DIR):
        d.mkdir(parents=True, exist_ok=True)


def ipa(**info):
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as z:
        z.writestr("Payload/A.app/Info.plist", plistlib.dumps(info))
    return out.getvalue()


ADMIN = {"Authorization": "Basic " + base64.b64encode(b"admin:pw").decode(), "X-Sidestash": "1"}
GOOD = {"CFBundleIdentifier": "com.example.dash", "CFBundleShortVersionString": "2.0", "CFBundleName": "Dash"}


class DashboardTests(unittest.TestCase):
    def setUp(self):
        self.lookups, self.real_releases = [], enrich.github_releases

        async def lookup(bundle, country="us"):
            if not bundle:
                return {}
            self.lookups.append("App Store")
            return {"trackName": "Base", "version": "2", "releaseNotes": "Store notes"}

        async def releases(repo):
            self.lookups.append("GitHub")
            return [{"tag_name": "v1.1", "body": "newer"}, {"tag_name": "v1.0", "name": None, "body": "older"}]

        for target, name, value in (
            (main, "ADMIN_USER", "admin"), (main, "ADMIN_PASSWORD", "pw"), (main, "ADMIN_TOKEN", "token"),
            (main, "FAIL_LIMIT", 3), (enrich, "appstore_lookup", lookup),
            (enrich, "github_releases", releases),
        ):
            p = patch.object(target, name, value)
            p.start()
            self.addCleanup(p.stop)
        for key in ("versions", "builds", "uploads"):
            store_mod.store.data[key] = []
        store_mod.store.data["apps"].clear()
        main._failures.clear()
        self.addCleanup(main._failures.clear)

    def client(self, **headers):
        c = TestClient(main.app, headers=headers, follow_redirects=False)
        c.__enter__()
        self.addCleanup(c.__exit__, None, None, None)
        return c

    def leftovers(self):
        return sorted(p.name for p in store_mod.TMP_DIR.iterdir())

    def test_a_refused_upload_leaves_no_file_behind(self):
        c = self.client(**ADMIN)
        cut_short = ipa(**GOOD).replace(b"</plist>", b"</plis")     # a bad checksum
        out = io.BytesIO()
        with zipfile.ZipFile(out, "w") as z:
            z.writestr("Payload/A.app/Info.plist", plistlib.dumps(GOOD)[:120])
        damaged = [b"not a zip", cut_short, out.getvalue(), ipa(**{**GOOD, "CFBundleIdentifier": ["a"]})]
        for path in ("/api/upload", "/api/uploads"):
            for content in damaged + ([ipa(CFBundleName="No ID")] if path == "/api/upload" else []):
                r = c.post(path, files={"file": ("a.ipa", content)})
                self.assertEqual(r.status_code, 400, r.text)
                self.assertEqual(self.leftovers(), [])

    def test_an_upload_cancelled_as_it_starts_leaves_no_file_behind(self):
        started, go = threading.Event(), threading.Event()
        real = asyncio.to_thread

        async def slow(func, *args):
            def run():
                started.set()
                go.wait(5)
                return func(*args)
            return await real(run)

        async def cancel():
            task = asyncio.create_task(main.save_upload(main.UploadFile(io.BytesIO(b"x" * 100))))
            while not started.is_set():
                await asyncio.sleep(0.01)
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            go.set()
        with patch.object(main.asyncio, "to_thread", slow):
            asyncio.run(cancel())      # also waits for the worker thread
        self.assertEqual(self.leftovers(), [])

    def test_upload_is_published_once(self):
        c = self.client(**ADMIN)
        first = c.post("/api/upload", files={"file": ("a.ipa", ipa(**GOOD))})
        self.assertEqual(first.status_code, 200, first.text)
        self.assertEqual((store_mod.IPA_DIR / first.json()["file"]).read_bytes(), ipa(**GOOD))
        self.assertTrue(c.post("/api/upload", files={"file": ("a.ipa", ipa(**GOOD))}).json()["duplicate"])
        self.assertEqual(self.leftovers(), [])
        source = c.get("/source.json")
        self.assertEqual(source.json()["apps"][0]["bundleIdentifier"], "com.example.dash")
        self.assertEqual(c.get("/source.json", headers={"If-None-Match": source.headers["etag"]}).status_code, 304)

    def test_startup_clears_what_a_restart_cut_off_and_nothing_else(self):
        names = ("abc.part", "abc.ipa", "artifact-1.zip", "backup-1.zip", "notes.txt")
        for name in names:
            (store_mod.TMP_DIR / name).write_bytes(b"x")
        self.addCleanup((store_mod.TMP_DIR / "notes.txt").unlink)
        self.client()
        self.assertEqual(self.leftovers(), ["notes.txt"])

    def test_changing_the_type_looks_the_app_up_once_and_rewrites_every_version(self):
        app = store_mod.store.ensure_app("com.example.dash", "Dash")
        app["github_repo"] = "owner/dash"
        for i, tweak in enumerate(("1.0", "1.1")):
            store_mod.store.data["versions"].append({
                "id": f"v{i}", "bundleIdentifier": "com.example.dash", "version": "2.0", "tweakVersion": tweak,
                "date": "2026-01-01T00:00:00Z", "file": "x/none.ipa", "size": 1, "published": True})
        app["kind"] = "own"
        c = self.client(**ADMIN)
        self.assertEqual(c.put("/api/apps/com.example.dash", json={"kind": "tweak"}).status_code, 200)
        self.assertEqual(sorted(self.lookups), ["App Store", "GitHub"])
        notes = [v["localizedDescription"] for v in store_mod.store.data["versions"]]
        self.assertIn("older", notes[0])
        self.assertIn("newer", notes[1])
        self.assertTrue(all("Store notes" in n for n in notes))   # 2 and 2.0 are the same version
        self.lookups.clear()
        c.put("/api/apps/com.example.dash", json={"kind": "own"})
        self.assertEqual(self.lookups, ["GitHub"])
        self.assertTrue(all(v["appstore_notes"] is None for v in store_mod.store.data["versions"]))

    def add_version(self, vid, version, date, **kw):
        store_mod.store.ensure_app("com.example.dash", "Dash")
        v = {"id": vid, "bundleIdentifier": "com.example.dash", "version": version, "buildVersion": "1", "tweakVersion": "1.0",
             "date": date, "file": f"x/{vid}.ipa", "size": 1, "published": True, **kw}
        store_mod.store.data["versions"].append(v)
        return v

    def test_the_newer_upload_wins_when_only_trailing_zeros_differ(self):
        self.add_version("old", "454.1.0", "2026-01-01T00:00:00Z")
        self.add_version("new", "454.1", "2026-02-01T00:00:00Z")
        app = self.client().get("/source.json").json()["apps"][0]
        self.assertEqual([v["version"] for v in app["versions"]], ["454.1", "454.1.0"])

    def test_saved_notes_survive_a_failed_lookup(self):
        v = self.add_version("v", "2.0", "2026-01-01T00:00:00Z", github_release={"tag": "v1.0", "body": "kept"},
                             localizedDescription="edited")
        c = self.client(**ADMIN)

        async def none(*_):
            return None
        with patch.object(enrich, "github_releases", none):
            self.assertEqual(c.post("/api/versions/v/refresh").status_code, 502)
            self.assertEqual((v["localizedDescription"], v["github_release"]["body"]), ("edited", "kept"))
        self.assertEqual(c.post("/api/versions/v/refresh").status_code, 200)
        self.assertIn("older", v["localizedDescription"])

    def test_the_upload_token_only_uploads(self):
        c = self.client(Authorization="Bearer token")
        for method, path in (("GET", "/api/state"), ("GET", "/api/backup"), ("PUT", "/api/source"), ("POST", "/api/uploads"),
                             ("DELETE", "/api/apps/com.example.dash?versions=true"), ("PUT", "/api/build-defaults")):
            self.assertEqual(c.request(method, path, json={}).status_code, 403, path)
        self.assertEqual(c.post("/api/upload", files={"file": ("a.ipa", ipa(**GOOD))}).status_code, 200)
        wrong = self.client(Authorization="Bearer nope")
        self.assertEqual(wrong.post("/api/upload", files={"file": ("a.ipa", b"")}).status_code, 401)

    def test_a_repo_address_is_saved_as_owner_and_name(self):
        app = store_mod.store.ensure_app("com.example.dash", "Dash")
        c = self.client(**ADMIN)
        body = {"github_repo": "https://github.com/x/y/", "build": {"fork_repo": "github.com/me/builds.git", "workflow": "a.yml"}}
        self.assertEqual(c.put("/api/apps/com.example.dash", json=body).status_code, 200)
        self.assertEqual((app["github_repo"], app["build"]["fork_repo"]), ("x/y", "me/builds"))
        for bad in ("https://example.com/x/y", "x"):
            self.assertEqual(c.put("/api/apps/com.example.dash", json={"github_repo": bad}).status_code, 400)
        self.assertEqual(app["github_repo"], "x/y")

    def test_addresses_saved_by_older_versions_are_repaired(self):
        app = store_mod.store.ensure_app("com.example.dash", "Dash")
        app["github_repo"], app["build"]["fork_repo"] = "https://github.com/x/y", "https://github.com/me/builds/"
        self.client()
        self.assertEqual((app["github_repo"], app["build"]["fork_repo"]), ("x/y", "me/builds"))

    def test_images_go_when_nothing_uses_them(self):
        app = store_mod.store.ensure_app("com.example.dash", "Dash")
        c = self.client(**ADMIN)
        before = set(store_mod.ICON_DIR.iterdir())
        images = lambda: {f"/icons/{p.name}" for p in set(store_mod.ICON_DIR.iterdir()) - before}
        send = lambda path: c.post(path, files={"file": ("a.png", b"png")}).json()
        first = send("/api/apps/com.example.dash/icon")["iconURL"]
        c.put("/api/source", json={"iconURL": "https://x.example" + first.replace("com", "%63om")})                      # shared with the source
        second = send("/api/apps/com.example.dash/icon")["iconURL"]
        self.assertEqual(images(), {first, second})
        c.put("/api/source", json={"iconURL": first})
        c.put("/api/source", json={"iconURL": ""})
        self.assertEqual(images(), {second})
        c.put("/api/apps/com.example.dash", json={"subtitle": "x"})
        self.assertEqual((images(), app["iconURL"]), ({second}, second))
        news = c.post("/api/news", json={"title": "T", "caption": "C", "imageURL": send("/api/news/image")["url"]}).json()
        c.put(f"/api/news/{news['id']}", json={"published": False})
        self.assertEqual(images(), {second, news["imageURL"]})
        c.delete(f"/api/news/{news['id']}")
        self.assertEqual(images(), {second})
        c.delete("/api/apps/com.example.dash")
        self.assertEqual(images(), set())

    def test_every_part_of_a_private_link_counts_towards_its_limit(self):
        c = self.client()

        def link():
            tmp = store_mod.TMP_DIR / "x.part"
            tmp.write_bytes(b"0123456789")
            u = uploads.add(tmp, "a.ipa", {})
            return u, f"/base/{u['token']}/a.ipa"
        whole = ({}, {"Range": "bytes=0-"}, {"Range": "bytes=00-"}, {"Range": "bytes=-10"}, {"Range": "bytes=0-5,3-9"},
                 {"Range": "bytes=9-9", "If-Range": "x"})
        for headers in whole:
            with self.subTest(headers):
                u, url = link()
                for _ in range(uploads.MAX_DOWNLOADS):
                    self.assertIn(c.get(url, headers=headers).status_code, (200, 206))
                for again in (*whole, {"Range": "bytes=1-"}):
                    self.assertEqual(c.get(url, headers=again).status_code, 404)
        u, url = link()
        self.assertEqual(c.head(url).status_code, 200)
        self.assertEqual(c.get(url, headers={"Range": "bytes=5-"}).content, b"56789")    # resuming half-way
        self.assertEqual(u["downloads"], 0.5)

    def test_a_renamed_repo_is_followed(self):
        def github(request):
            if request.url.path.startswith("/repos/"):
                return httpx.Response(301, headers={"Location": "https://api.github.com/repositories/1/releases"})
            return httpx.Response(200, json=[{"tag_name": "v3"}])
        client = httpx.AsyncClient
        with patch.object(enrich.httpx, "AsyncClient", lambda **kw: client(transport=httpx.MockTransport(github), **kw)):
            self.assertEqual(asyncio.run(self.real_releases("x/y")), [{"tag_name": "v3"}])

    def test_pruning_saves_only_when_something_changed(self):
        app = store_mod.store.ensure_app("com.example.dash", "Dash")
        with patch.object(store_mod.store, "save") as save:
            uploads.prune()
            save.assert_not_called()
            app["build"]["inputs"] = {"ipa_url": "https://x.example/base/" + "a" * 24 + "/a.ipa"}
            uploads.prune()
            save.assert_called_once()
        self.assertEqual(app["build"]["inputs"], {"ipa_url": ""})

    def test_wrong_passwords_lock_out_both_ways_in(self):
        c = self.client()
        wrong = lambda: c.post("/login", data={"username": "admin", "password": "no"}).headers["location"]
        self.assertEqual(wrong(), "/login?error=wrong")
        self.assertEqual(c.get("/api/state", auth=("admin", "no")).status_code, 401)
        self.assertEqual(wrong(), "/login?error=wrong")
        self.assertEqual(wrong(), "/login?error=locked")
        self.assertEqual(c.get("/api/state", auth=("admin", "pw")).status_code, 429)

    def test_made_up_addresses_run_into_the_total(self):
        c = self.client()
        with patch.object(main, "FAIL_TOTAL", 5):
            for i in range(5):
                with patch.object(main, "_client", lambda r: f"10.0.0.{i}"):
                    c.post("/login", data={"username": "admin", "password": "no"})
            self.assertEqual(c.post("/login", data={"username": "admin", "password": "pw"}).headers["location"], "/login?error=locked")
            c.cookies.set(main.SESSION_COOKIE, main._new_session())
            self.assertEqual(c.get("/api/state").status_code, 200)

    def test_a_right_password_clears_the_count_and_other_sites_are_refused(self):
        c = self.client()
        c.get("/api/state", auth=("admin", "no"))
        self.assertEqual(c.get("/api/state", auth=("admin", "pw")).status_code, 200)
        self.assertEqual(main._failures, {})
        self.assertEqual(c.put("/api/source", json={}, auth=("admin", "pw")).status_code, 403)
        self.assertEqual(c.post("/login", data={"username": "admin", "password": "pw"}).headers["location"], "/admin")
        self.assertEqual(c.put("/api/source", json={}).status_code, 403)
        self.assertEqual(c.put("/api/source", json={}, headers={"X-Sidestash": "1"}).status_code, 200)

    def test_pages_carry_the_shared_styles(self):
        c = self.client()
        pages = [c.get("/", headers={"Accept": "text/html"}), c.get("/login")]
        c.post("/login", data={"username": "admin", "password": "pw"})
        pages.append(c.get("/admin"))
        for r in pages:
            self.assertEqual(r.status_code, 200)
            self.assertIn("--accent:#0071e3", r.text)
            self.assertNotIn("@include", r.text)


if __name__ == "__main__":
    unittest.main()
