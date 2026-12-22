"""Uploads, sign-in and pages: what must hold whichever way the code behind them is arranged."""
import asyncio
import atexit
import io
import json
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
    global enrich, ingest, main, password, store_mod, uploads
    data = tempfile.mkdtemp()
    atexit.register(shutil.rmtree, data, True)   # other test modules may share the imported app
    with patch.dict(os.environ, {"DATA_DIR": data, "UPDATE_CHECK_HOURS": "0"}):
        from app import enrich, ingest, main, password, uploads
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
            (main, "ADMIN_USER", "admin"), (password, "FROM_ENV", "pw"), (password, "COST", {"n": 16, "r": 8, "p": 1}), (main, "ADMIN_TOKEN", "token"),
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
        self.addCleanup(password.FILE.unlink, missing_ok=True)

    def client(self, **headers):
        c = TestClient(main.app, headers=headers, follow_redirects=False)
        c.__enter__()
        self.addCleanup(c.__exit__, None, None, None)
        return c

    def signed_in(self):
        c = self.client(**{"X-Sidestash": "1"})
        c.cookies.set(main.SESSION_COOKIE, main._new_session())
        return c

    def leftovers(self):
        return sorted(p.name for p in store_mod.TMP_DIR.iterdir())

    def test_a_refused_upload_leaves_no_file_behind(self):
        c = self.signed_in()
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
        c = self.signed_in()
        first = c.post("/api/upload", files={"file": ("a.ipa", ipa(**GOOD))})
        self.assertEqual(first.status_code, 200, first.text)
        self.assertEqual((store_mod.IPA_DIR / first.json()["file"]).read_bytes(), ipa(**GOOD))
        self.assertTrue(c.post("/api/upload", files={"file": ("a.ipa", ipa(**GOOD))}).json()["duplicate"])
        self.assertEqual(self.leftovers(), [])
        source = c.get("/source.json")
        self.assertEqual(source.json()["apps"][0]["bundleIdentifier"], "com.example.dash")
        self.assertEqual(c.get("/source.json", headers={"If-None-Match": source.headers["etag"]}).status_code, 304)

    def test_startup_clears_what_a_restart_cut_off_and_nothing_else(self):
        secrets = [store_mod.DATA_DIR / n for n in ("admin.1a2b3c4d.tmp", "session.1a2b3c4d.tmp")]
        for p in secrets:
            p.write_text("x")
        names = ("abc.part", "abc.ipa", "artifact-1.zip", "backup-1.zip", "notes.txt")
        for name in names:
            (store_mod.TMP_DIR / name).write_bytes(b"x")
        self.addCleanup((store_mod.TMP_DIR / "notes.txt").unlink)
        self.client()
        self.assertEqual(self.leftovers(), ["notes.txt"])
        self.assertFalse(any(p.exists() for p in secrets))

    def test_changing_the_type_looks_the_app_up_once_and_rewrites_every_version(self):
        app = store_mod.store.ensure_app("com.example.dash", "Dash")
        app["github_repo"] = "owner/dash"
        for i, tweak in enumerate(("1.0", "1.1")):
            store_mod.store.data["versions"].append({
                "id": f"v{i}", "bundleIdentifier": "com.example.dash", "version": "2.0", "tweakVersion": tweak,
                "date": "2026-01-01T00:00:00Z", "file": "x/none.ipa", "size": 1, "published": True})
        app["kind"] = "own"
        c = self.signed_in()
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
        c = self.signed_in()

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
        c = self.signed_in()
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
        c = self.signed_in()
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

    def login(self, c, pw, user="admin"):
        return c.post("/login", data={"username": user, "password": pw}).headers["location"].removeprefix("/login?error=")

    def test_wrong_passwords_lock_out_every_way_in(self):
        c = self.signed_in()
        self.assertEqual(self.login(c, "no"), "wrong")
        self.assertEqual(self.login(c, "pw", "someone"), "wrong")
        self.assertEqual(self.login(c, "no"), "wrong")
        self.assertEqual(self.login(c, "pw"), "locked")
        change = lambda pw: c.post("/api/password", json={"current": pw, "new": "long enough now"})
        for _ in range(main.FAIL_LIMIT):                             # a limit of its own once signed in
            self.assertIn("isn't your current", change("no").json()["detail"])
        r = change("pw")
        self.assertIn("Too many", r.json()["detail"])
        self.assertFalse(password.is_saved())
        self.assertEqual(c.get("/api/state").status_code, 200)       # signed in already

    def test_a_burst_of_guesses_is_counted_one_by_one(self):
        c, tried = self.client(), []

        def slow(pw):
            tried.append(pw)
            threading.Event().wait(0.02)
            return False
        with patch.object(password, "matches", slow):
            threads = [threading.Thread(target=self.login, args=(c, "no")) for _ in range(12)]
            [t.start() for t in threads]
            [t.join() for t in threads]
        self.assertEqual(len(tried), main.FAIL_LIMIT)

    def test_a_password_in_the_request_is_not_accepted(self):
        self.assertEqual(self.client().get("/api/state", auth=("admin", "pw")).status_code, 401)

    def test_choosing_a_password(self):
        here, new = self.signed_in(), "a new long password"
        self.assertEqual(here.get("/api/state").json()["password"], "env")
        change = lambda c, **body: c.post("/api/password", json=body)
        for body in ({}, {"current": "pw"}, {"current": "pw", "new": ""}, {"current": "pw", "new": 5}, {"current": "pw", "new": "short"},
                     {"current": "pw", "new": "x" * 1025}, {"current": new, "new": new}):
            self.assertEqual(change(here, **body).status_code, 400, body)
        with patch.object(password.os, "replace", side_effect=OSError):
            self.assertEqual(change(here, current="pw", new=new).status_code, 500)
        self.assertEqual(list(store_mod.DATA_DIR.glob("*.tmp")), [])
        here, other = self.signed_in(), self.signed_in()     # they may have to sign in again
        self.assertEqual(self.login(self.client(), "pw"), "/admin")
        r = change(here, current="pw", new=new)
        self.assertEqual((r.status_code, r.json()), (200, {"ok": True, "vault": "none", "sure": True}))
        self.assertEqual(here.get("/api/state").json()["password"], "env_left")
        self.assertEqual(other.get("/api/state").status_code, 401)
        c = self.client()
        self.assertEqual((self.login(c, "pw"), self.login(c, new)), ("wrong", "/admin"))
        self.assertEqual(password.FILE.stat().st_mode & 0o777, 0o600)
        self.assertNotIn(new, password.FILE.read_text())
        with zipfile.ZipFile(io.BytesIO(here.get("/api/backup").content)) as z:
            self.assertNotIn("admin.json", z.namelist())
            self.assertNotIn(json.loads(password.FILE.read_text())["hash"], z.read("db.json").decode())
        with patch.object(password, "FROM_ENV", ""):
            self.assertEqual(here.get("/api/state").json()["password"], "saved")
        password.FILE.unlink()                              # how you start over
        self.assertEqual(self.login(self.client(), "pw"), "/admin")

    def test_a_damaged_password_file_never_brings_the_old_password_back(self):
        password.save("a new long password")
        for damage in ("", "{}", "[]", '{"salt": "zz"}', password.FILE.read_text().replace('"hash": "', '"hash": "zz')):
            password.FILE.write_text(damage)
            main._failures.clear()
            self.assertEqual(self.login(self.client(), "pw"), "wrong", damage)
            self.assertEqual(self.login(self.client(), "a new long password"), "wrong", damage)

    def test_a_damaged_password_file_ends_sessions_too(self):
        password.save("a new long password")
        c, good = self.signed_in(), json.loads(password.FILE.read_text())
        self.assertEqual(c.get("/api/state").status_code, 200)
        for damage in ({"v": 9}, {"salt": ""}, {"hash": good["hash"][:-2]}, {"hash": 5}):
            password.FILE.write_text(json.dumps({**good, **damage}))
            self.assertEqual(c.get("/api/state").status_code, 401, damage)
        flipped = ("1" if good["salt"][0] == "0" else "0") + good["salt"][1:]
        password.FILE.write_text(json.dumps({**good, "salt": flipped}))
        self.assertEqual(c.get("/api/state").status_code, 401)
        password.FILE.unlink()
        password.FILE.symlink_to("/nowhere/at/all")
        self.assertEqual(self.login(self.client(), "pw"), "wrong")

    def test_a_reset_doesnt_bring_old_sign_ins_back(self):
        old, here = self.signed_in(), self.signed_in()
        self.assertEqual(here.post("/api/password", json={"current": "pw", "new": "a new long password"}).status_code, 200)
        password.FILE.unlink()
        self.assertEqual(old.get("/api/state").status_code, 401)
        self.assertEqual(here.get("/api/state").status_code, 401)

    def test_a_disk_error_never_brings_the_first_password_back(self):
        password.save("a new long password")
        real = os.lstat

        def lstat(path, *a, **kw):
            if str(path) == str(password.FILE):
                raise OSError(5, "I/O error")
            return real(path, *a, **kw)
        with patch.object(password.os, "lstat", lstat):
            self.assertEqual(self.login(self.client(), "pw"), "wrong")

    def test_nothing_changes_unless_old_sign_ins_can_be_ended(self):
        here = self.signed_in()
        with patch.object(main, "write_private", side_effect=OSError):
            r = here.post("/api/password", json={"current": "pw", "new": "a new long password"})
        self.assertEqual((r.status_code, password.is_saved()), (500, False))
        self.assertEqual(self.login(self.client(), "pw"), "/admin")

    def test_an_error_after_the_change_doesnt_say_nothing_changed(self):
        here, late = self.signed_in(), self.client()
        with patch.object(main, "_new_session", side_effect=OSError):
            r = here.post("/api/password", json={"current": "pw", "new": "a new long password"})
        self.assertEqual((r.status_code, r.json()["ok"]), (200, True))
        self.assertEqual(self.login(late, "a new long password"), "/admin")

    def test_an_unsure_save_says_to_keep_the_old_password(self):
        here, real = self.signed_in(), os.fsync

        def fsync(fd):
            if os.path.isdir(fd):
                raise OSError
            real(fd)
        with patch.object(store_mod.os, "fsync", fsync):
            r = here.post("/api/password", json={"current": "pw", "new": "a new long password"})
        self.assertEqual((r.status_code, r.json()["sure"]), (200, False))
        r = here.post("/api/password", json={"current": "a new long password", "new": "a newer long password"})
        self.assertEqual((r.status_code, r.json()["sure"]), (200, True))

    def test_a_very_long_first_password_still_works(self):
        long = "x" * 1100
        with patch.object(password, "FROM_ENV", long):
            c = self.signed_in()
            self.assertEqual(self.login(self.client(), long), "/admin")
            self.assertEqual(c.post("/api/password", json={"current": long, "new": "a new long password"}).status_code, 200)

    def held_up(self, step, first, then):
        """Run `first` up to a step after its password was checked, and `then` meanwhile."""
        checked, go, real, out = threading.Event(), threading.Event(), getattr(*step), {}

        def slow(*args):
            if not checked.is_set():
                checked.set()
                go.wait(1)
            return real(*args)
        with patch.object(*step, slow):
            a = threading.Thread(target=lambda: out.update(first=first()))
            a.start()
            checked.wait(5)
            b = threading.Thread(target=lambda: out.update(then=then()))
            b.start()
            b.join(0.3)
            go.set()
            a.join()
            b.join()
        return out["first"], out["then"]

    def test_two_changes_at_once_cannot_both_work(self):
        one, two = self.signed_in(), self.signed_in()
        change = lambda c, new: lambda: c.post("/api/password", json={"current": "pw", "new": new}).status_code
        results = self.held_up((password, "save"), change(one, "the first new one"), change(two, "the second new one"))
        self.assertEqual(sorted(results)[0], 200)
        self.assertNotEqual(sorted(results)[1], 200)

    def test_a_sign_in_overtaken_by_a_change_is_worth_nothing(self):
        late, here = self.client(), self.signed_in()
        self.held_up((main, "_new_session"), lambda: self.login(late, "pw"),
                     lambda: here.post("/api/password", json={"current": "pw", "new": "a new long password"}))
        self.assertTrue(password.is_saved())
        self.assertEqual(late.get("/api/state").status_code, 401)

    def test_waiting_sign_ins_dont_hold_up_the_source(self):
        c, go = self.client(), threading.Event()

        def slow(pw):
            go.wait(5)
            return False
        with patch.object(password, "matches", slow):
            waiting = [threading.Thread(target=self.login, args=(c, "no")) for _ in range(60)]    # more than the shared pool
            [t.start() for t in waiting]
            threading.Event().wait(0.3)
            got = []
            source = threading.Thread(target=lambda: got.append(c.get("/fonts/none.woff2").status_code))
            source.start()
            source.join(2)
            early = list(got)
            go.set()
            [t.join() for t in (*waiting, source)]
            self.assertEqual(early, [404])

    def test_no_password_means_no_way_in(self):
        with patch.object(password, "FROM_ENV", ""):
            c = self.client()
            self.assertEqual(self.login(c, ""), "wrong")
            c.cookies.set(main.SESSION_COOKIE, "v1.9999999999.00")
            self.assertEqual(c.get("/api/state").status_code, 401)

    def test_the_real_cost(self):
        with patch.object(password, "COST", {"n": 2**17, "r": 8, "p": 1}):
            password.save("a new long password")
            self.assertTrue(password.matches("a new long password"))
            self.assertFalse(password.matches("a new long passworD"))

    def test_made_up_addresses_run_into_the_total(self):
        c = self.client()
        with patch.object(main, "FAIL_TOTAL", 5):
            for i in range(5):
                with patch.object(main, "_client", lambda r: f"10.0.0.{i}"):
                    self.login(c, "no")
            self.assertEqual(self.login(c, "pw"), "locked")
            c.cookies.set(main.SESSION_COOKIE, main._new_session())
            self.assertEqual(c.get("/api/state").status_code, 200)

    def test_a_made_up_address_cannot_pass_for_the_signed_in_owner(self):
        c = self.signed_in()
        with patch.object(main, "_client", lambda r: str(main.SIGNED_IN)):
            for _ in range(main.FAIL_LIMIT):
                self.login(c, "no")
        self.assertEqual(c.post("/api/password", json={"current": "pw", "new": "long enough now"}).status_code, 200)

    def test_a_right_password_clears_the_count_and_other_sites_are_refused(self):
        c = self.client()
        self.assertEqual((self.login(c, "no"), self.login(c, "pw")), ("wrong", "/admin"))
        self.assertEqual(main._failures, {})
        self.assertEqual(c.put("/api/source", json={}).status_code, 403)
        self.assertEqual(c.put("/api/source", json={}, headers={"X-Sidestash": "1"}).status_code, 200)

    def test_pages_carry_the_shared_styles(self):
        c = self.client()
        pages = [c.get("/", headers={"Accept": "text/html"}), c.get("/login")]
        self.login(c, "pw")
        pages += [c.get("/admin"), c.get("/password")]
        for r in pages:
            self.assertEqual(r.status_code, 200)
            self.assertIn("--accent:#0071e3", r.text)
            self.assertNotIn("@include", r.text)
            self.assertNotRegex(r.text, r"\{\{\w+\}\}")


if __name__ == "__main__":
    unittest.main()
