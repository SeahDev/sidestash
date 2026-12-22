"""Uploads, sign-in and pages: what must hold whichever way the code behind them is arranged."""
import asyncio
import atexit
import io
import os
import plistlib
import shutil
import tempfile
import threading
import unittest
import zipfile
from unittest.mock import patch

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


GOOD = {"CFBundleIdentifier": "com.example.dash", "CFBundleShortVersionString": "2.0", "CFBundleName": "Dash"}


class DashboardTests(unittest.TestCase):
    def setUp(self):
        self.lookups = []

        async def listed(bundle, country="us"):
            return True

        async def lookup(bundle, country="us"):
            self.lookups.append("App Store")
            return {"trackName": "Base", "version": "2", "releaseNotes": "Store notes"}

        async def releases(repo):
            self.lookups.append("GitHub")
            return [{"tag_name": "v1.1", "body": "newer"}, {"tag_name": "v1.0", "name": None, "body": "older"}]

        for target, name, value in (
            (main, "ADMIN_USER", "admin"), (main, "ADMIN_PASSWORD", "pw"), (main, "ADMIN_TOKEN", "token"),
            (main, "FAIL_LIMIT", 3), (enrich, "appstore_listed", listed), (enrich, "appstore_lookup", lookup),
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
        c = self.client(Authorization="Bearer token")
        bad = (b"not a zip", ipa(CFBundleName="No ID"))
        for path in ("/api/upload", "/api/uploads"):
            for content in bad if path == "/api/upload" else bad[:1]:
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
        c = self.client(Authorization="Bearer token")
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
        c = self.client(Authorization="Bearer token")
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
        self.assertEqual(c.get("/api/state", headers={"Authorization": "Bearer token"}).status_code, 200)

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
