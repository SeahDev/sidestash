"""Apps from the App Store, on the Sidestash side, against the pretend container in fake_companion.py."""
import asyncio
import atexit
import io
import json
import logging
import os
import plistlib
import shutil
import tempfile
import threading
import time
import unittest
import zipfile
from unittest.mock import patch

import httpx
from fastapi.testclient import TestClient

from tests import fake_companion as fake


def setUpModule():
    global appstore, builds, main, password, uploads, store_mod
    data = tempfile.mkdtemp()
    # removed at exit, not after this module: later test modules share the imported app
    atexit.register(shutil.rmtree, data, True)
    with patch.dict(os.environ, {"DATA_DIR": data, "UPDATE_CHECK_HOURS": "0"}):
        from app import appstore, builds, main, password, uploads
        from app import store as store_mod
    for d in (store_mod.IPA_DIR, store_mod.ICON_DIR, store_mod.TMP_DIR, uploads.UPLOAD_DIR):
        d.mkdir(parents=True, exist_ok=True)


class Records(logging.Handler):
    def __init__(self):
        super().__init__(logging.DEBUG)
        self.lines = []

    def emit(self, record):
        self.lines.append(self.format(record))


class AppStoreTests(unittest.TestCase):
    AUTH = {"X-Sidestash": "1"}
    BUNDLE = "com.example.store"

    def setUp(self):
        self.fake = fake.make_app(delay=0, name_delay=0)
        for target, name, value in (
            (appstore, "URL", "http://companion"), (appstore, "TOKEN", fake.TOKEN), (appstore, "PAUSE", 0.01),
            (appstore, "TRANSPORT", httpx.ASGITransport(self.fake)), (main, "ADMIN_TOKEN", "admin-token"),
            (builds, "GITHUB_TOKEN", "github-token"), (builds, "UNLOCK_POLL", 0.01), (builds, "POLL_SECONDS", 0.01),
            (main, "ADMIN_USER", "admin"), (password, "FROM_ENV", "pw"), (password, "COST", {"n": 16, "r": 8, "p": 1}), (main, "PUBLIC_URL", "https://source.example.com"),
        ):
            p = patch.object(target, name, value)
            p.start()
            self.addCleanup(p.stop)
        self.sent, self.asked_github, self.run = [], [], ("in_progress", None)
        self.runs, self.dispatch, self.offline = [], None, False
        client = httpx.AsyncClient
        p = patch.object(builds.httpx, "AsyncClient", lambda **kw: client(**kw) if "base_url" in kw else
                         client(transport=httpx.MockTransport(self.github), **{k: v for k, v in kw.items() if k != "transport"}))
        p.start()
        self.addCleanup(p.stop)
        store = store_mod.store
        store.data["apps"].clear()
        store.data["uploads"], store.data["builds"] = [], []
        app_ = store.ensure_app("com.example.tweak", "Tweak")
        app_["appstore_bundle_id"] = self.BUNDLE
        app_["build"] = {"fork_repo": "owner/builds", "workflow": "x.yml", "ref": "main"}
        self.log = Records()
        root = logging.getLogger()
        level = root.level
        root.addHandler(self.log)
        root.setLevel(logging.DEBUG)
        self.addCleanup(lambda: (root.removeHandler(self.log), root.setLevel(level)))
        self.addCleanup(password.FILE.unlink, missing_ok=True)
        self.addCleanup(main._failures.clear)
        self.client = TestClient(main.app, headers=self.AUTH, cookies={main.SESSION_COOKIE: main._new_session()})
        self.client.__enter__()          # runs startup
        self.addCleanup(self.client.__exit__, None, None, None)
        self.replies = []

    def call(self, method, path, **kw):
        r = self.client.request(method, path, **kw)
        self.replies.append(r.text + str(r.headers))
        return r

    def start(self, choice="appstore:latest"):
        r = self.call("POST", "/api/apps/com.example.tweak/build", json={"inputs": {"ipa_url": choice, "ref": "v1"}})
        self.assertEqual(r.status_code, 200, r.text)
        return r.json()["id"]

    def until(self, build_id, *statuses):
        for _ in range(500):
            build = store_mod.store.find_build(build_id)
            if build["status"] in statuses:
                return dict(build)
            time.sleep(0.01)
        self.fail(f"still {build['status']}")

    def fetch(self, choice="appstore:latest"):
        """A build that takes the app from the App Store: how it stands once GitHub has it, or it failed."""
        return self.until(self.start(choice), "in_progress", "failed")

    def github(self, request):
        if request.method == "POST" and request.url.path.endswith("/dispatches"):
            self.sent.append(json.loads(request.content)["inputs"])
            self.asked_github.append(str(request.headers) + request.content.decode())
            if self.dispatch:
                return self.dispatch(request)
            return httpx.Response(200, json={"workflow_run_id": 42, "html_url": "https://github.com/run"})
        if request.url.path.endswith("/runs/42"):
            return httpx.Response(200, json={"status": self.run[0], "conclusion": self.run[1]})
        if request.url.path.endswith("/cancel"):
            if self.offline:
                raise httpx.ConnectTimeout("", request=request)
            return httpx.Response(202)
        return httpx.Response(200, json={"workflow_runs": self.runs})

    def assert_nothing_kept(self):
        self.assertEqual(list(store_mod.TMP_DIR.glob("appstore-*")), [])
        self.assertEqual(store_mod.store.data["uploads"], [])

    def assert_token_hidden(self):
        self.assertNotIn(fake.TOKEN, "".join(self.replies + self.log.lines))

    def assert_rest_works(self):
        ipa = store_mod.IPA_DIR / "a" / "a.ipa"
        ipa.parent.mkdir(exist_ok=True)
        ipa.write_bytes(b"ipa bytes")
        self.assertEqual(self.call("GET", "/source.json").status_code, 200)
        self.assertEqual(self.call("GET", "/ipa/a/a.ipa").content, b"ipa bytes")
        r = self.call("POST", "/api/uploads", files={"file": ("x.ipa", fake.fake_ipa("com.x", "1.0"))})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(self.client.get(r.json()["url"]).status_code, 200)
        self.assertTrue(self.call("GET", "/api/state").json()["appstore_ready"])

    def test_feature_off(self):
        with patch.object(appstore, "URL", ""):
            self.assertFalse(self.call("GET", "/api/state").json()["appstore_ready"])
            self.assertEqual(self.call("GET", "/api/appstore/status").status_code, 404)
            r = self.call("POST", "/api/apps/com.example.tweak/build", json={"inputs": {"ipa_url": "appstore:latest"}})
            self.assertEqual(r.status_code, 400)
        self.assertEqual(self.fake.state.log, [])

    def test_state_never_calls_the_companion(self):
        self.call("GET", "/api/state")
        self.assertEqual(self.fake.state.log, [])

    def test_unreachable_companion_leaves_the_rest_working(self):
        with patch.object(appstore, "URL", "http://127.0.0.1:9"), patch.object(appstore, "TRANSPORT", None):
            with TestClient(main.app) as started:
                self.assertEqual(started.get("/source.json").status_code, 200)
            self.assertEqual(self.call("GET", "/api/appstore/status").json()["state"], "unreachable")
            r = self.call("POST", "/api/apps/com.example.tweak/build", json={"inputs": {"ipa_url": "appstore:latest"}})
            self.assertEqual(r.status_code, 400)
            self.assertIn("can't reach", r.json()["detail"])
            self.assert_rest_works()
        self.assert_token_hidden()

    def test_locked_companion_leaves_the_rest_working(self):
        self.fake.state.mode = "locked"
        status = self.call("GET", "/api/appstore/status").json()
        self.assertEqual(status["state"], "locked")
        r = self.call("GET", "/api/appstore/versions?app_id=com.example.tweak")
        self.assertEqual(r.status_code, 409)
        self.assert_rest_works()

    def test_unlock(self):
        self.fake.state.mode = "locked"
        unlock = lambda **body: self.call("POST", "/api/appstore/unlock", json=body)
        r = unlock(passphrase="not this one!!")
        self.assertEqual((r.status_code, r.json()["detail"]), (409, "Wrong passphrase, or the vault file is damaged."))
        for bad in ({}, {"passphrase": ""}, {"passphrase": 5}, {"passphrase": "x" * 1025}):
            self.assertEqual(unlock(**bad).status_code, 400, bad)
        for raw in (b"nope", b"[]", b'{"passphrase": "\\ud800"}'):
            self.assertEqual(self.call("POST", "/api/appstore/unlock", content=raw).status_code, 400, raw)
        self.assertEqual(self.fake.state.log, ["POST /unlock"])
        self.assertEqual(unlock(passphrase="é" * 1024).status_code, 409)     # characters, not bytes
        self.assertEqual(self.fake.state.mode, "locked")
        self.assertEqual(unlock(passphrase=fake.PASSPHRASE).json(), {"ok": True, "note": ""})
        self.assertEqual(self.call("GET", "/api/appstore/status").json()["state"], "ready")
        for secret in (fake.PASSPHRASE, "not this one!!"):
            self.assertNotIn(secret, "".join(self.replies + self.log.lines))
        self.assert_token_hidden()

    def test_unlock_with_an_older_or_missing_companion(self):
        old = httpx.MockTransport(lambda _r: httpx.Response(404, json={"detail": "Not Found"}))
        with patch.object(appstore, "TRANSPORT", old):
            r = self.call("POST", "/api/appstore/unlock", json={"passphrase": fake.PASSPHRASE})
        self.assertEqual(r.status_code, 409)
        self.assertIn("Update both containers", r.json()["detail"])
        with patch.object(appstore, "URL", "http://127.0.0.1:9"), patch.object(appstore, "TRANSPORT", None):
            r = self.call("POST", "/api/appstore/unlock", json={"passphrase": fake.PASSPHRASE})
        self.assertIn("can't reach", r.json()["detail"])
        self.assertNotIn(fake.PASSPHRASE, "".join(self.replies + self.log.lines))

    def test_unlock_never_repeats_what_the_companion_says(self):
        for code in ("vault", "wrong_passphrase", "failed", fake.PASSPHRASE):
            echo = httpx.MockTransport(lambda r: httpx.Response(409, json={"error": {"code": code, "message": r.content.decode()}}))
            with patch.object(appstore, "TRANSPORT", echo):
                self.assertEqual(self.call("POST", "/api/appstore/unlock", json={"passphrase": fake.PASSPHRASE}).status_code, 409)
        self.assertNotIn(fake.PASSPHRASE, "".join(self.replies + self.log.lines))

    NEW = "a new long password"

    def choose_password(self, current="pw", new=NEW):
        r = self.call("POST", "/api/password", json={"current": current, "new": new})
        self.assertEqual(r.status_code, 200, r.text)
        return r.json()["vault"]

    def unlock(self, passphrase, old=""):
        r = self.call("POST", "/api/appstore/unlock", json={"passphrase": passphrase, "old": old})
        return r.status_code, r.json()

    def test_one_password_opens_the_vault_after_its_old_passphrase_once(self):
        self.fake.state.mode = "locked"
        self.assertEqual(self.choose_password(), "asks")
        status, body = self.unlock(self.NEW)
        self.assertEqual((status, body["old_needed"], body["detail"]), (409, True, ""))
        status, body = self.unlock(self.NEW, "not the old one")
        self.assertEqual((status, body["old_needed"]), (409, True))
        self.assertIn("old passphrase", body["detail"])
        self.assertEqual(self.fake.state.mode, "locked")
        self.assertEqual(self.unlock(self.NEW, fake.PASSPHRASE), (200, {"ok": True, "note": ""}))
        self.assertEqual((self.fake.state.mode, self.fake.state.passphrase), ("ready", self.NEW))
        self.fake.state.mode = "locked"
        self.assertEqual(self.unlock(self.NEW)[0], 200)
        newer = "an even newer password"
        self.assertEqual(self.choose_password(self.NEW, newer), "changed")      # from now on both change together
        self.assertEqual(self.fake.state.passphrase, newer)
        for secret in (self.NEW, newer, fake.PASSPHRASE):
            self.assertNotIn(secret, "".join(self.replies + self.log.lines))

    def test_a_password_changed_while_the_container_was_off_catches_up(self):
        self.fake.state.passphrase = "pw"
        with patch.object(appstore, "URL", "http://127.0.0.1:9"), patch.object(appstore, "TRANSPORT", None):
            self.assertEqual(self.choose_password(), "asks")
        self.assertTrue(self.unlock(self.NEW)[1]["old_needed"])
        self.assertEqual(self.unlock(self.NEW, "pw")[0], 200)
        self.assertEqual(self.fake.state.passphrase, self.NEW)

    def test_moving_the_vault_can_be_tried_again_when_only_the_unlock_failed(self):
        self.choose_password()
        real, calls = appstore._call, []

        async def flaky(client, method, path, **kw):
            calls.append(path)
            if path == "/unlock" and calls.count(path) == 1:
                raise appstore.AppStoreError("busy")
            return await real(client, method, path, **kw)
        self.fake.state.mode = "locked"
        with patch.object(appstore, "_call", flaky):
            self.assertEqual(self.unlock(self.NEW, fake.PASSPHRASE)[0], 409)
            self.assertEqual(self.fake.state.passphrase, self.NEW)
            self.assertEqual(self.unlock(self.NEW, fake.PASSPHRASE)[0], 200)     # the old one is refused by now

    def test_a_wrong_old_passphrase_is_one_try_and_never_looks_like_a_move(self):
        self.choose_password()
        self.fake.state.log.clear()
        self.assertEqual(self.fake.state.mode, "ready")      # opened meanwhile, so any unlock would succeed
        with patch.object(appstore, "TRANSPORT", httpx.ASGITransport(self.fake)):
            status, body = self.unlock(self.NEW, "not the old one")
        self.assertEqual((status, body["old_needed"]), (409, True))
        self.assertEqual(self.fake.state.log, ["POST /passphrase"])

    def test_passphrases_too_long_for_here_point_to_the_console(self):
        long = "x" * 1025
        self.assertIn("appstore unlock", self.unlock(long)[1]["detail"])
        self.choose_password()
        self.fake.state.log.clear()
        status, body = self.unlock(self.NEW, long)
        self.assertEqual(status, 400)
        self.assertIn("appstore passphrase", body["detail"])
        self.assertEqual(self.fake.state.log, [])

    def test_a_slow_unlock_cannot_undo_a_password_change(self):
        first, second = self.NEW, "the vault's own passphrase"
        self.fake.state.passphrase = second
        self.choose_password()
        real, started = appstore.change_passphrase, threading.Event()

        async def slow(old, new):
            if not started.is_set():
                started.set()
                await asyncio.sleep(0.3)
            await real(old, new)
        with patch.object(appstore, "change_passphrase", slow):
            moving = threading.Thread(target=self.unlock, args=(first, second))
            moving.start()
            started.wait(5)
            self.choose_password(first, second)
            moving.join()
        self.assertTrue(password.matches(second))
        self.assertEqual(self.fake.state.passphrase, second)

    def test_someone_elses_wrong_sign_ins_dont_stop_an_unlock(self):
        self.choose_password()
        self.fake.state.passphrase = self.NEW
        stranger = TestClient(main.app, follow_redirects=False)
        for _ in range(main.FAIL_LIMIT + 1):
            r = stranger.post("/login", data={"username": "admin", "password": "no"})
        self.assertIn("locked", r.headers["location"])
        with patch.object(main, "FAIL_TOTAL", 5):
            self.assertEqual(self.unlock(self.NEW)[0], 200)

    def test_a_wrong_dashboard_password_never_reaches_the_vault(self):
        self.choose_password()
        self.fake.state.log.clear()
        for _ in range(main.FAIL_LIMIT):
            status, body = self.unlock("not it", fake.PASSPHRASE)
            self.assertEqual((status, body["detail"]), (409, "That isn't your current Sidestash password."))
        self.assertIn("Too many", self.unlock(self.NEW)[1]["detail"])
        self.assertEqual(self.fake.state.log, [])

    def test_one_password_with_an_older_container(self):
        self.choose_password()
        asked = []

        def old(request):
            asked.append(request.url.path)
            if request.url.path != "/unlock":
                return httpx.Response(404, json={"detail": "Not Found"})
            return httpx.Response(200, json={"state": "ready"})
        with patch.object(appstore, "TRANSPORT", httpx.MockTransport(old)):
            status, body = self.unlock(self.NEW, fake.PASSPHRASE)
        self.assertEqual((status, asked), (200, ["/passphrase", "/unlock"]))
        self.assertIn("Update the App Store container", body["note"])

    def test_unlock_only_from_the_dashboard(self):
        body = {"passphrase": fake.PASSPHRASE}
        script = TestClient(main.app, headers={"Authorization": "Bearer admin-token"})
        self.assertEqual(script.post("/api/appstore/unlock", json=body).status_code, 403)
        other_site = TestClient(main.app, cookies={main.SESSION_COOKIE: main._new_session()})
        self.assertEqual(other_site.post("/api/appstore/unlock", json=body).status_code, 403)
        both = TestClient(main.app, headers={"Authorization": "Bearer admin-token"}, cookies={main.SESSION_COOKIE: main._new_session()})
        self.assertEqual(both.post("/api/appstore/unlock", json=body, headers={"Sec-Fetch-Site": "cross-site"}).status_code, 403)
        self.assertEqual(both.post("/api/appstore/unlock", json=body).status_code, 403)
        with patch.object(appstore, "URL", ""):
            self.assertEqual(self.call("POST", "/api/appstore/unlock", json=body).status_code, 404)
        self.assertEqual(self.fake.state.log, [])

    def test_unlock_page(self):
        page = lambda c: c.get("/unlock", follow_redirects=False)
        self.assertEqual(page(TestClient(main.app)).headers["location"], "/login")
        r = page(self.client)
        self.assertEqual((r.status_code, r.headers["cache-control"]), (200, "no-store"))
        self.assertIn('autocomplete="current-password"', r.text)
        self.assertIn('value="app-store-vault"', r.text)       # its own entry in a password manager
        self.choose_password()
        r = page(self.client)
        self.assertIn('value="admin"', r.text)
        self.assertNotIn("{{", r.text)
        with patch.object(appstore, "URL", ""):
            self.assertEqual(page(self.client).headers["location"], "/admin")

    def test_versions(self):
        r = self.call("GET", "/api/appstore/versions?app_id=com.example.tweak").json()
        self.assertFalse(r["loading"])
        self.assertEqual(len(r["versions"]), 8)
        older = self.call("GET", f"/api/appstore/versions?app_id=com.example.tweak&before={r['next']}").json()
        self.assertLess(older["versions"][0]["id"], r["versions"][-1]["id"])
        bad = self.call("GET", "/api/appstore/versions?app_id=com.example.tweak&before=abc")
        self.assertEqual(bad.status_code, 400)

    def test_build_gets_the_app_and_starts(self):
        build = self.fetch("appstore:900000007:21.7.1")
        self.assertEqual((build["status"], build["got"], build["run_id"]), ("in_progress", "21.7.1", 42), build)
        self.assertEqual(self.fake.state.last["version_id"], "900000007")
        self.assertEqual(self.fake.state.last["bundle_id"], self.BUNDLE)
        self.assertFalse(self.fake.state.last["acquire"])
        self.assertEqual(self.fake.state.jobs, {})     # removed from the companion
        link = self.sent[0]["ipa_url"]
        self.assertTrue(link.startswith("https://source.example.com/base/"), link)
        self.assertEqual(self.client.get(link.removeprefix("https://source.example.com")).status_code, 200)
        self.assertEqual(self.sent[0]["ref"], "v1")
        # the choice is remembered, not the link, which stops working after the build
        self.assertEqual(store_mod.store.data["apps"]["com.example.tweak"]["build"]["inputs"]["ipa_url"], "appstore:900000007:21.7.1")
        self.assertEqual(list(store_mod.TMP_DIR.glob("appstore-*")), [])
        self.assertNotIn(fake.TOKEN, "".join(self.asked_github))
        self.assert_token_hidden()

    def test_locked_build_continues_once_unlocked(self):
        self.fake.state.mode = "locked"
        build = self.start()
        time.sleep(0.05)
        self.assertEqual(self.until(build, "locked")["pending"], True)
        self.assertEqual(self.sent, [])
        self.call("POST", "/api/appstore/unlock", json={"passphrase": fake.PASSPHRASE})
        self.assertEqual(self.until(build, "in_progress", "failed")["status"], "in_progress")
        self.assertEqual(len(self.sent), 1)

    def test_unlocking_moves_a_waiting_build_on_at_once(self):
        self.fake.state.mode = "locked"
        with patch.object(builds, "UNLOCK_POLL", 0.5):
            build = self.start()
            self.until(build, "locked")
            time.sleep(0.05)
            self.call("POST", "/api/appstore/unlock", json={"passphrase": fake.PASSPHRASE})
            shown = next(b for b in self.call("GET", "/api/state").json()["builds"] if b["id"] == build)
            self.assertEqual((shown["status"], shown["vault"]), ("getting", "unlocked"))
            self.assertEqual(self.until(build, "in_progress", "failed")["status"], "in_progress")
        self.assertEqual(len(self.sent), 1)

    def test_restart_resumes_a_waiting_build(self):
        self.fake.state.mode = "locked"
        build = self.start()
        self.client.__exit__(None, None, None)
        self.assertEqual(store_mod.store.find_build(build)["status"], "locked")
        self.fake.state.mode = "ready"
        self.client.__enter__()
        self.assertEqual(self.until(build, "in_progress", "failed")["status"], "in_progress")
        self.assertEqual(len(self.sent), 1)

    def test_restart_never_starts_a_second_run(self):
        build = self.fetch()
        self.client.__exit__(None, None, None)
        store_mod.store.find_build(build["id"]).update(status="starting", run_id=None)
        self.client.__enter__()
        self.until(build["id"], "queued")
        time.sleep(0.05)
        self.assertEqual(len(self.sent), 1)

    def test_try_again_reuses_the_app_or_gets_a_new_one(self):
        self.run = ("completed", "failure")
        first = self.until(self.start(), "failed")
        again = lambda b: self.until(self.call("POST", f"/api/builds/{b['id']}/rerun").json()["id"], "failed")
        second = again(first)
        self.assertEqual(self.sent[0], self.sent[1])
        self.assertEqual(self.fake.state.log.count("POST /fetch"), 1)
        for u in list(store_mod.store.data["uploads"]):
            uploads.remove(u["id"])
        again(second)
        self.assertNotEqual(self.sent[1]["ipa_url"], self.sent[2]["ipa_url"])
        self.assertEqual(self.fake.state.log.count("POST /fetch"), 2)

    def test_private_link_stays_on_the_server(self):
        self.run = ("completed", "failure")
        build = self.until(self.start(), "failed")
        token = self.sent[0]["ipa_url"].split("/base/")[1].split("/")[0]
        self.call("GET", "/api/state")
        self.call("POST", f"/api/builds/{build['id']}/retry")
        self.until(self.call("POST", f"/api/builds/{build['id']}/rerun").json()["id"], "failed")
        self.assertNotIn(token, "".join(self.replies + self.log.lines))

    def test_changed_settings_do_not_change_a_waiting_build(self):
        self.fake.state.mode = "locked"
        build = self.start()
        app_ = store_mod.store.data["apps"]["com.example.tweak"]
        app_["appstore_bundle_id"] = "com.example.swapped"
        self.fake.state.mode = "ready"
        self.until(build, "in_progress")
        self.assertEqual(self.fake.state.last["bundle_id"], self.BUNDLE)

    def test_try_again_after_changing_the_app_gets_the_new_one(self):
        self.run = ("completed", "failure")
        build = self.until(self.start(), "failed")
        store_mod.store.data["apps"]["com.example.tweak"]["appstore_bundle_id"] = "com.example.swapped"
        self.until(self.call("POST", f"/api/builds/{build['id']}/rerun").json()["id"], "failed")
        self.assertEqual(self.fake.state.last["bundle_id"], "com.example.swapped")

    def test_github_may_have_started_a_run_without_answering(self):
        def lost(request):
            self.runs = [{"id": 42, "html_url": "u", "status": "queued"}]
            raise httpx.ReadTimeout("", request=request)
        self.dispatch = lost
        build = self.until(self.start(), "in_progress", "failed")
        self.assertEqual((build["status"], build["run_id"], len(self.sent)), ("in_progress", 42, 1))

    def test_refused_run_is_never_matched_to_another(self):
        self.dispatch = lambda r: httpx.Response(422, json={"message": "no such branch"})
        build = self.until(self.start(), "failed")
        self.runs = [{"id": 99, "html_url": "u", "status": "queued"}]
        self.assertEqual(self.call("POST", f"/api/builds/{build['id']}/retry").status_code, 400)
        self.dispatch = None
        self.until(self.call("POST", f"/api/builds/{build['id']}/rerun").json()["id"], "in_progress")

    def test_two_builds_never_share_a_run(self):
        self.dispatch = lambda r: httpx.Response(204)
        both = [self.start("https://a.example/a.ipa"), self.start("https://a.example/a.ipa")]
        self.runs = [{"id": n, "html_url": "u", "status": "queued"} for n in (42, 43)]
        for _ in range(500):
            ids = {store_mod.store.find_build(b)["run_id"] for b in both}
            if None not in ids:
                break
            time.sleep(0.01)
        self.assertEqual(ids, {42, 43})

    def test_run_belongs_to_the_build_still_starting(self):
        """A lost answer must not let one build take the run another is just being told about."""
        def lost(request):
            raise httpx.ReadTimeout("", request=request)
        self.dispatch = lost
        first = self.start()
        self.until(first, "queued")
        starting = {**store_mod.store.find_build(first), "id": "other", "status": "starting"}
        store_mod.store.data["builds"].append(starting)
        self.runs = [{"id": 42, "html_url": "u", "status": "queued"}]
        time.sleep(0.05)
        self.assertIsNone(store_mod.store.find_build(first)["run_id"])
        starting.update(status="done", run_id=42)
        time.sleep(0.05)
        self.assertIsNone(store_mod.store.find_build(first)["run_id"])

    def test_only_a_run_from_the_same_branch_and_time_matches(self):
        self.dispatch = lambda r: httpx.Response(204)
        build = self.start()
        run = {"id": 42, "html_url": "u", "status": "queued", "head_branch": "main", "created_at": builds.now_iso()}
        self.runs = [{**run, "id": 40, "head_branch": "other"}, {**run, "id": 41, "created_at": "2099-01-01T00:00:00Z"}]
        time.sleep(0.05)
        self.assertIsNone(store_mod.store.find_build(build)["run_id"])
        self.assertEqual(self.call("POST", f"/api/builds/{build}/cancel").status_code, 400)
        self.runs.append(run)
        self.assertEqual(self.until(build, "in_progress")["run_id"], 42)

    def test_unfinished_download_is_only_used_for_its_own_input(self):
        self.fake.state.mode = "locked"
        r = self.call("POST", "/api/apps/com.example.tweak/build",
                      json={"inputs": {"ipa_url": "appstore:900000001", "ipa_url_2": "appstore:900000002"}})
        build = store_mod.store.find_build(r.json()["id"])
        old = {"id": "old", "bundle_id": self.BUNDLE, "version_id": "900000002", "started": 0, "stopped": False}
        self.fake.state.jobs["old"] = old
        build["remote"] = ["ipa_url_2", "old"]
        self.fake.state.mode = "ready"
        self.until(build["id"], "in_progress")
        self.assertIn("_21.1.1.ipa", self.sent[0]["ipa_url"])
        self.assertIn("_21.2.1.ipa", self.sent[0]["ipa_url_2"])

    def test_uploads_from_before_the_private_mark_stay_hidden(self):
        old = {"stored": "x", "added_ts": time.time(), "bundleIdentifier": "com.a", "version": "1.0"}
        store_mod.store.data["uploads"] = [{**old, "id": "x", "token": "FETCHED", "filename": "com.a_1.0.ipa"},
                                           {**old, "id": "y", "token": "UPLOADED", "filename": "mine.ipa"}]
        store_mod.store.migrate()
        state = self.client.get("/api/state").text
        self.assertNotIn("FETCHED", state)
        self.assertIn("UPLOADED", state)      # your own still works after the update

    def test_runs_match_a_tag_and_builds_saved_without_a_branch(self):
        self.dispatch = lambda r: httpx.Response(204)
        config = store_mod.store.data["apps"]["com.example.tweak"]["build"]
        run = {"html_url": "u", "status": "queued", "head_branch": "v1.0", "created_at": builds.now_iso()}
        config["ref"] = "refs/tags/v1.0"
        build = self.start()
        self.until(build, "queued")
        self.runs = [{**run, "id": 42}]
        self.assertEqual(self.until(build, "in_progress")["run_id"], 42)
        self.runs = []
        build = self.start()
        self.until(build, "queued")
        del store_mod.store.find_build(build)["ref"]
        self.runs = [{**run, "id": 43}]
        for _ in range(500):
            if store_mod.store.find_build(build)["run_id"]:
                break
            time.sleep(0.01)
        self.assertEqual(store_mod.store.find_build(build)["run_id"], 43)

    def test_github_out_of_reach_says_so(self):
        def down(request):
            raise httpx.ConnectError("", request=request)
        self.dispatch = down
        r = self.call("POST", "/api/apps/com.example.tweak/build", json={"inputs": {"ipa_url": "https://a.example/a.ipa"}})
        self.assertEqual(r.status_code, 400)
        self.assertIn("reach GitHub", r.json()["detail"])

    def test_cancel_while_asking_the_companion_leaves_nothing_running(self):
        real, asked = appstore._call, []
        async def slow(client, method, path, **kw):
            reply = await real(client, method, path, **kw)
            if path == "/fetch":
                asked.append(1)
                await appstore.asyncio.sleep(0.2)      # the job runs, but its answer is still on the way
            return reply
        with patch.object(appstore, "_call", slow):
            build = self.start()
            while not asked:
                time.sleep(0.005)
            self.assertEqual(self.call("POST", f"/api/builds/{build}/cancel").status_code, 200)
        self.assertEqual(self.fake.state.jobs, {})
        self.assertEqual(self.sent, [])

    def test_a_wait_that_ends_locked_never_counts_as_unlocked(self):
        self.fake.state.mode = "locked"
        build = self.start()
        self.call("POST", f"/api/builds/{build}/cancel")
        self.assertEqual(store_mod.store.find_build(build)["vault"], "locked")
        build = self.start()
        self.fake.state.mode = "ready"
        self.assertEqual(self.until(build, "in_progress")["vault"], "unlocked")

    def test_run_that_never_appears(self):
        self.dispatch = lambda r: httpx.Response(204)
        with patch.object(builds, "NO_RUN", builds.dt.timedelta(seconds=0.05)):
            self.assertIn("never listed", self.until(self.start(), "failed")["error"])

    def test_crash_picks_the_same_download_up_again(self):
        self.fake = fake.make_app(delay=60)
        with patch.object(appstore, "TRANSPORT", httpx.ASGITransport(self.fake)):
            build = self.start()
            for _ in range(500):
                if store_mod.store.find_build(build).get("remote"):
                    break
                time.sleep(0.01)
            with patch.object(appstore, "_call", side_effect=appstore.AppStoreError("unreachable")):
                self.client.__exit__(None, None, None)      # it can't tell the companion to stop
            self.assertEqual(len(self.fake.state.jobs), 1)
            self.fake.state.last["started"] -= 1000         # done meanwhile
            self.client.__enter__()
            self.assertEqual(self.until(build, "in_progress", "failed")["status"], "in_progress")
        self.assertEqual(self.fake.state.log.count("POST /fetch"), 1)

    def test_app_store_links_never_leave_through_state_or_a_backup(self):
        self.run = ("completed", "failure")
        self.until(self.start(), "failed")
        token = store_mod.store.data["uploads"][0]["token"]
        db = lambda: zipfile.ZipFile(io.BytesIO(self.client.get("/api/backup").content)).read("db.json").decode()
        self.assertNotIn(token, db())
        self.assertEqual(self.client.delete("/api/apps/com.example.tweak").status_code, 200)
        self.assertNotIn(token, self.client.get("/api/state").text + db())
        self.assertEqual(store_mod.store.data["uploads"], [])

    def test_cancel_while_github_is_unreachable_keeps_watching(self):
        build = self.until(self.start(), "in_progress")["id"]
        self.offline = True
        self.assertEqual(self.call("POST", f"/api/builds/{build}/cancel").status_code, 400)
        self.run = ("completed", "failure")
        self.assertEqual(self.until(build, "failed")["conclusion"], "failure")

    def test_try_again_with_a_good_copy_needs_no_companion(self):
        self.run = ("completed", "failure")
        build = self.until(self.start(), "failed")
        self.fake.state.mode = "needs_login"
        self.assertEqual(self.call("POST", f"/api/builds/{build['id']}/rerun").status_code, 200)

    def test_locked_build_expires_even_across_a_restart(self):
        self.fake.state.mode = "locked"
        build = self.start()
        self.client.__exit__(None, None, None)
        store_mod.store.find_build(build)["started"] = "2020-01-01T00:00:00Z"
        self.fake.state.mode = "ready"
        self.client.__enter__()
        self.assertIn("in time", self.until(build, "failed", "in_progress")["error"])
        self.assertEqual(self.sent, [])

    def test_two_builds_take_turns(self):
        self.fake = fake.make_app(delay=0.05)
        with patch.object(appstore, "TRANSPORT", httpx.ASGITransport(self.fake)):
            for build in [self.start(), self.start()]:
                self.assertEqual(self.until(build, "in_progress", "failed")["status"], "in_progress")
        self.assertEqual(len(self.sent), 2)

    def test_choices_that_cannot_work(self):
        def refused(choice):
            r = self.call("POST", "/api/apps/com.example.tweak/build", json={"inputs": {"ipa_url": choice}})
            self.assertEqual(r.status_code, 400, r.text)
            return r.json()["detail"]
        for bad in ("appstore:1; rm", "appstore:", "appstore:1:<b>", "appstore:latest:x"):
            self.assertIn("doesn't look right", refused(bad))
        with patch.object(main, "PUBLIC_URL", "http://192.168.1.5:8080"):
            self.assertIn("PUBLIC_URL", refused("appstore:latest"))
        self.fake.state.mode = "needs_login"
        self.assertIn("sign in again", refused("appstore:latest"))
        self.assertNotIn("POST /fetch", self.fake.state.log)
        self.assertEqual(self.sent, [])
        self.assertEqual(store_mod.store.data["builds"], [])

    def test_your_own_link_never_asks_the_companion(self):
        self.assertEqual(self.fetch("https://example.com/a.ipa")["status"], "in_progress")
        self.assertEqual(self.sent[0]["ipa_url"], "https://example.com/a.ipa")
        self.assertEqual(self.fake.state.log, [])

    def test_refused_run_of_your_own_link_is_reported_at_once(self):
        self.dispatch = lambda r: httpx.Response(422, json={"message": "no such branch"})
        r = self.call("POST", "/api/apps/com.example.tweak/build", json={"inputs": {"ipa_url": "https://a.example/a.ipa"}})
        self.assertEqual(r.status_code, 400)
        self.assertIn("no such branch", r.json()["detail"])
        self.assertEqual(store_mod.store.data["builds"], [])

    def test_update_check_asks_the_app_store(self):
        asked = []
        async def refresh(app):
            asked.append(app["bundleIdentifier"])
            raise RuntimeError("Apple is down")
        with patch("app.upstream.refresh_appstore", refresh):
            self.assertEqual(self.call("POST", "/api/updates/check").status_code, 200)
        self.assertEqual(asked, ["com.example.tweak"])

    def test_wrong_bundle_is_rejected(self):
        self.fake.state.outcome = "wrong_bundle"
        self.assertEqual(self.fetch()["error_code"], "wrong_app")
        self.assert_nothing_kept()
        self.assertEqual(self.fake.state.jobs, {})

    def test_account_data_is_rejected(self):
        self.fake.state.outcome = "account_data"
        self.assertEqual(self.fetch()["error_code"], "account_data_found")
        self.assert_nothing_kept()

    def test_license_files_are_rejected(self):
        path = store_mod.TMP_DIR / "sc.ipa"
        path.write_bytes(fake.fake_ipa("a.b", "1", {"Payload/Fake.app/SC_Info/x.sinf": b"x"}))
        self.addCleanup(path.unlink)
        with self.assertRaises(appstore.AppStoreError) as error:
            appstore.verify(path, "a.b")
        self.assertEqual(error.exception.code, "account_data_found")

    def test_app_not_on_the_account(self):
        self.fake.state.outcome = "not_owned"
        build = self.fetch()
        self.assertEqual((build["error_code"], build["error"]), ("not_owned", fake.ERRORS["not_owned"]))
        self.assertFalse(self.fake.state.last["acquire"])
        self.assert_nothing_kept()
        self.assertEqual(self.sent, [])
        self.assertEqual(self.call("POST", f"/api/builds/{build['id']}/retry").status_code, 400)
        self.fake.state.outcome = "ok"
        r = self.call("POST", f"/api/builds/{build['id']}/rerun?acquire=true")
        self.assertEqual(self.until(r.json()["id"], "in_progress", "failed")["status"], "in_progress")
        self.assertTrue(self.fake.state.last["acquire"])

    def test_cancel_stops_the_companion(self):
        self.fake = fake.make_app(delay=60)
        with patch.object(appstore, "TRANSPORT", httpx.ASGITransport(self.fake)):
            build = self.start()
            for _ in range(500):
                if self.fake.state.jobs:
                    break
                time.sleep(0.01)
            self.assertEqual(self.call("POST", f"/api/builds/{build}/cancel").status_code, 200)
            self.assertEqual(self.fake.state.jobs, {})
            self.assertEqual(self.until(build, "failed")["conclusion"], "cancelled")
        self.assert_nothing_kept()
        self.assertEqual(self.sent, [])

    def test_refused_token(self):
        with patch.object(appstore, "TOKEN", "wrong-" + fake.TOKEN):
            r = self.call("POST", "/api/apps/com.example.tweak/build", json={"inputs": {"ipa_url": "appstore:latest"}})
            self.assertIn("refused the token", r.json()["detail"])
        self.assert_token_hidden()

    def test_upload_token_cannot_use_the_apple_account(self):
        script = TestClient(main.app, headers={"Authorization": "Bearer admin-token"})
        self.assertEqual(script.get("/api/state").status_code, 403)
        body = {"inputs": {"ipa_url": " appstore:latest"}}
        self.assertEqual(script.post("/api/apps/com.example.tweak/build", json=body).status_code, 403)
        self.assertEqual(self.fake.state.log, [])
        self.fake.state.outcome = "not_owned"
        build = self.fetch()["id"]
        self.fake.state.log.clear()
        self.assertEqual(script.post(f"/api/builds/{build}/rerun?acquire=true").status_code, 403)
        self.assertEqual(script.get("/api/appstore/status").status_code, 403)
        self.assertEqual(self.fake.state.log, [])

    def test_hidden_account_data_is_rejected(self):
        path = store_mod.TMP_DIR / "meta.ipa"
        self.addCleanup(path.unlink)
        good = plistlib.dumps({"a": 1, "b": 2})
        for meta in (good.replace(b"<key>b<", b"<key>a<"), plistlib.dumps({"x": ["me@example.com"]}),
                     plistlib.dumps({"me@example.com": 1}), None):
            path.write_bytes(fake.fake_ipa("a.b", "1", {"iTunesMetadata.plist": meta} if meta else {"Payload/x/": b"data"}))
            with self.assertRaises(appstore.AppStoreError) as error:
                appstore.verify(path, "a.b")
            self.assertEqual(error.exception.code, "account_data_found")
        path.write_bytes(fake.fake_ipa("a.b", "1", {"iTunesMetadata.plist": good}))
        appstore.verify(path, "a.b")

    def test_long_metadata_is_searched_quickly(self):
        for text in ("a" * 2_000_000, "a@" * 1_000_000, "a@" + "b" * 2_000_000):
            began = time.monotonic()
            self.assertEqual(list(appstore._account_keys(text)), [])
            self.assertLess(time.monotonic() - began, 1)

    def test_leftover_that_cannot_be_deleted_does_not_stop_startup(self):
        (store_mod.TMP_DIR / "appstore-x.part").mkdir()
        self.addCleanup((store_mod.TMP_DIR / "appstore-x.part").rmdir)
        with TestClient(main.app) as started:
            self.assertEqual(started.get("/source.json").status_code, 200)

    def test_upload_links_stay_out_of_the_access_log(self):
        logging.getLogger("uvicorn.access").info('%s - "%s %s HTTP/%s" %d', "1.2.3.4", "GET", "/base/SECRETTOKEN/a.ipa", "1.1", 200)
        self.assertNotIn("SECRETTOKEN", "".join(self.log.lines))
        self.assertIn("a.ipa", "".join(self.log.lines))
        self.assertGreaterEqual(logging.getLogger("httpx").level, logging.WARNING)

    def test_signed_out(self):
        signed_out = TestClient(main.app)
        for method, path in (("GET", "/api/appstore/status"), ("POST", "/api/appstore/unlock"), ("GET", "/api/appstore/versions?app_id=x"),
                             ("POST", "/api/apps/com.example.tweak/build"), ("POST", "/api/builds/x/rerun")):
            self.assertEqual(signed_out.request(method, path, json={}).status_code, 401, path)
        self.assertEqual(self.fake.state.log, [])
