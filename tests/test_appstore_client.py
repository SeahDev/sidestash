"""Get from App Store on the Sidestash side, against the pretend container in fake_companion.py."""
import atexit
import base64
import logging
import os
import plistlib
import shutil
import tempfile
import time
import unittest
from unittest.mock import patch

import httpx
from fastapi.testclient import TestClient

from tests import fake_companion as fake


def setUpModule():
    global appstore, main, uploads, store_mod
    data = tempfile.mkdtemp()
    # removed at exit, not after this module: later test modules share the imported app
    atexit.register(shutil.rmtree, data, True)
    with patch.dict(os.environ, {"DATA_DIR": data, "UPDATE_CHECK_HOURS": "0"}):
        from app import appstore, main, uploads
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
    AUTH = {"Authorization": "Basic " + base64.b64encode(b"admin:pw").decode(), "X-Sidestash": "1"}
    BUNDLE = "com.example.store"

    def setUp(self):
        self.fake = fake.make_app(delay=0, name_delay=0)
        for target, name, value in (
            (appstore, "URL", "http://companion"), (appstore, "TOKEN", fake.TOKEN), (appstore, "PAUSE", 0.01),
            (appstore, "TRANSPORT", httpx.ASGITransport(self.fake)), (appstore, "_job", None),
            (appstore, "_task", None), (main, "ADMIN_TOKEN", "admin-token"),
            (main, "ADMIN_USER", "admin"), (main, "ADMIN_PASSWORD", "pw"), (main, "PUBLIC_URL", ""),
        ):
            p = patch.object(target, name, value)
            p.start()
            self.addCleanup(p.stop)
        self.addCleanup(patch.stopall)
        store = store_mod.store
        store.data["apps"].clear()
        store.data["uploads"] = []
        app_ = store.ensure_app("com.example.tweak", "Tweak")
        app_["appstore_bundle_id"] = self.BUNDLE
        self.log = Records()
        root = logging.getLogger()
        level = root.level
        root.addHandler(self.log)
        root.setLevel(logging.DEBUG)
        self.addCleanup(lambda: (root.removeHandler(self.log), root.setLevel(level)))
        self.client = TestClient(main.app, headers=self.AUTH)
        self.client.__enter__()          # runs startup
        self.addCleanup(self.client.__exit__, None, None, None)
        self.replies = []

    def call(self, method, path, **kw):
        r = self.client.request(method, path, **kw)
        self.replies.append(r.text + str(r.headers))
        return r

    def fetch(self, **body):
        r = self.call("POST", "/api/appstore/fetch", json={"app_id": "com.example.tweak", **body})
        self.assertEqual(r.status_code, 202, r.text)
        for _ in range(500):
            job = self.call("GET", f"/api/appstore/jobs/{r.json()['id']}").json()
            if job["state"] in ("ready", "failed"):
                return job
            time.sleep(0.01)
        self.fail("the fetch never finished")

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
            r = self.call("POST", "/api/appstore/fetch", json={"app_id": "com.example.tweak"})
            self.assertEqual(r.status_code, 404)
        self.assertEqual(self.fake.state.log, [])

    def test_state_never_calls_the_companion(self):
        self.call("GET", "/api/state")
        self.assertEqual(self.fake.state.log, [])

    def test_unreachable_companion_leaves_the_rest_working(self):
        with patch.object(appstore, "URL", "http://127.0.0.1:9"), patch.object(appstore, "TRANSPORT", None):
            with TestClient(main.app, headers=self.AUTH) as started:
                self.assertEqual(started.get("/source.json").status_code, 200)
            self.assertEqual(self.call("GET", "/api/appstore/status").json()["state"], "unreachable")
            self.assertEqual(self.fetch()["error"]["code"], "unreachable")
            self.assert_rest_works()
        self.assert_token_hidden()

    def test_locked_companion_leaves_the_rest_working(self):
        self.fake.state.mode = "locked"
        status = self.call("GET", "/api/appstore/status").json()
        self.assertEqual(status["state"], "locked")
        self.assertIn("appstore unlock", status["message"])
        self.assertEqual(self.fetch()["error"]["code"], "locked")
        r = self.call("GET", "/api/appstore/versions?app_id=com.example.tweak")
        self.assertEqual(r.status_code, 502)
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
        self.assertEqual(unlock(passphrase=fake.PASSPHRASE).json(), {"ok": True})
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

    def test_unlock_only_from_the_dashboard(self):
        body = {"passphrase": fake.PASSPHRASE}
        script = TestClient(main.app, headers={"Authorization": "Bearer admin-token"})
        self.assertEqual(script.post("/api/appstore/unlock", json=body).status_code, 403)
        other_site = TestClient(main.app, headers={"Authorization": self.AUTH["Authorization"]})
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
        self.client.cookies.set(main.SESSION_COOKIE, main._new_session())
        r = page(self.client)
        self.assertEqual((r.status_code, r.headers["cache-control"]), (200, "no-store"))
        self.assertIn('autocomplete="current-password"', r.text)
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

    def test_successful_fetch(self):
        job = self.fetch(version_id="900000007", bundle_id="com.attacker.app", acquire=True)
        self.assertEqual(job["state"], "ready", job)
        self.assertEqual(job["version"], "21.7.1")
        # the bundle ID is the app's configured one, whatever the browser says
        self.assertEqual(self.fake.state.last["bundle_id"], self.BUNDLE)
        self.assertTrue(self.fake.state.last["acquire"])
        self.assertEqual(self.fake.state.jobs, {})     # removed from the companion
        self.assertTrue(job["url"].startswith("http://testserver/base/"))
        self.assertEqual(self.client.get(job["url"]).status_code, 200)
        self.assertEqual(list(store_mod.TMP_DIR.glob("appstore-*")), [])
        self.assert_token_hidden()

    def test_bad_version_id(self):
        r = self.call("POST", "/api/appstore/fetch", json={"app_id": "com.example.tweak", "version_id": "1; rm"})
        self.assertEqual(r.status_code, 400)
        self.assertEqual(self.fake.state.log, [])

    def test_wrong_bundle_is_rejected(self):
        self.fake.state.outcome = "wrong_bundle"
        self.assertEqual(self.fetch()["error"]["code"], "wrong_app")
        self.assert_nothing_kept()
        self.assertEqual(self.fake.state.jobs, {})

    def test_account_data_is_rejected(self):
        self.fake.state.outcome = "account_data"
        self.assertEqual(self.fetch()["error"]["code"], "account_data_found")
        self.assert_nothing_kept()

    def test_license_files_are_rejected(self):
        path = store_mod.TMP_DIR / "sc.ipa"
        path.write_bytes(fake.fake_ipa("a.b", "1", {"Payload/Fake.app/SC_Info/x.sinf": b"x"}))
        self.addCleanup(path.unlink)
        with self.assertRaises(appstore.AppStoreError) as error:
            appstore.verify(path, "a.b")
        self.assertEqual(error.exception.code, "account_data_found")

    def test_companion_error_is_passed_on(self):
        self.fake.state.outcome = "not_owned"
        job = self.fetch()
        self.assertEqual(job["error"], {"code": "not_owned", "message": fake.ERRORS["not_owned"]})
        self.assert_nothing_kept()

    def test_cancel_one_at_a_time_and_shutdown(self):
        self.fake = fake.make_app(delay=60)
        with patch.object(appstore, "TRANSPORT", httpx.ASGITransport(self.fake)):
            job = self.call("POST", "/api/appstore/fetch", json={"app_id": "com.example.tweak"}).json()
            for _ in range(500):
                if self.fake.state.jobs:
                    break
                time.sleep(0.01)
            again = self.call("POST", "/api/appstore/fetch", json={"app_id": "com.example.tweak"})
            self.assertEqual(again.status_code, 409)
            self.assertEqual(self.call("GET", "/api/appstore/status").json()["running"]["id"], job["id"])
            self.assertEqual(self.call("DELETE", f"/api/appstore/jobs/{job['id']}").status_code, 200)
            self.assertEqual(self.fake.state.jobs, {})
            self.assertEqual(self.call("GET", f"/api/appstore/jobs/{job['id']}").json()["error"]["code"], "cancelled")
        self.assert_nothing_kept()

    def test_forgotten_job(self):
        self.assertEqual(self.call("GET", "/api/appstore/jobs/abc").status_code, 404)

    def test_refused_token(self):
        with patch.object(appstore, "TOKEN", "wrong-" + fake.TOKEN):
            self.assertEqual(self.fetch()["error"]["code"], "token")
        self.assert_token_hidden()

    def test_upload_token_cannot_use_the_apple_account(self):
        script = TestClient(main.app, headers={"Authorization": "Bearer admin-token"})
        self.assertEqual(script.get("/api/state").status_code, 200)
        r = script.post("/api/appstore/fetch", json={"app_id": "com.example.tweak", "acquire": True})
        self.assertEqual(r.status_code, 403)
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
                             ("POST", "/api/appstore/fetch"), ("GET", "/api/appstore/jobs/x"),
                             ("DELETE", "/api/appstore/jobs/x")):
            self.assertEqual(signed_out.request(method, path, json={}).status_code, 401, path)
        self.assertEqual(self.fake.state.log, [])
