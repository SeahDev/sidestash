import io
import os
import plistlib
import unittest
import zipfile
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import httpx


def setUpModule():
    global builds, main
    data = TemporaryDirectory()
    unittest.addModuleCleanup(data.cleanup)
    with patch.dict(os.environ, {"DATA_DIR": data.name}):
        from app import builds, main


class ArtifactImportTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.build = {
            "id": "build-1", "fork": "owner/builds", "run_id": 42, "run_confirmed": True,
            "status": "in_progress", "started": builds.now_iso(), "bundleIdentifier": "com.example.app",
        }
        self.events = []
        self.fail_import = False
        self.second_bundle = "com.example.app"
        self.missing = False
        self.damaged = None
        self.second_name = "app-b"
        self.run_path = "/repos/owner/builds/actions/runs/42"
        self.artifact_path = "/repos/owner/builds/actions/artifacts"

    def artifact(self, id_, name, expired=False):
        return {
            "id": id_, "name": name, "expired": expired,
            "archive_download_url": f"{builds.API}{self.artifact_path}/{id_}/zip",
        }

    def github(self, request):
        path = request.url.path
        self.assertEqual(request.method, "GET")
        if path == self.run_path:
            return httpx.Response(200, json={"status": "completed", "conclusion": "success"})
        if path == self.run_path + "/artifacts":
            if self.missing:
                return httpx.Response(200, json={"artifacts": []})
            if request.url.params["page"] == "1":
                return httpx.Response(200, json={"artifacts": [self.artifact(1, "app-a")]}, headers={
                    "Link": f'<{builds.API}{path}?per_page=100&page=2>; rel="next"',
                })
            self.assertEqual(request.url.params["page"], "2")
            return httpx.Response(200, json={"artifacts": [
                self.artifact(2, self.second_name), self.artifact(3, "package-deb"),
                self.artifact(4, "expired", expired=True),
            ]})
        self.assertIn(path, (f"{self.artifact_path}/1/zip", f"{self.artifact_path}/2/zip"))
        id_ = path.split("/")[-2]
        if self.damaged and id_ == "2":
            return self.damaged
        bundle = self.second_bundle if id_ == "2" else "com.example.app"
        info = plistlib.dumps({"CFBundleIdentifier": bundle, "CFBundleShortVersionString": "1.0"})
        ipa = self.zip({"Payload/A.app/Info.plist": info})
        return httpx.Response(200, content=self.zip({f"{id_}.ipa": ipa}))

    def zip(self, files):
        archive = io.BytesIO()
        with zipfile.ZipFile(archive, "w") as z:
            for name, data in files.items():
                z.writestr(name, data)
        return archive.getvalue()

    async def ingest(self, path: Path, name, *, origin, metadata):
        self.assertEqual(metadata["bundleIdentifier"], self.build["bundleIdentifier"])
        self.events.append(f"import {name}")
        path.unlink()
        if self.fail_import and name == "2.ipa":
            raise builds.BuildError("Could not import the second IPA.")
        return {"version": "1.0"}

    async def watch_build(self):
        client = httpx.AsyncClient(transport=httpx.MockTransport(self.github),
                                   headers={"Authorization": "Bearer mock-token"})
        with (patch.object(builds.httpx, "AsyncClient", return_value=client),
              patch.dict(builds.store.data["apps"], {"com.example.app": {}}),
              patch.object(builds, "ingest", side_effect=self.ingest)):
            await builds._watch(self.build)

    async def test_imports_ipas_without_deleting_any_github_artifact(self):
        await self.watch_build()
        self.assertEqual(self.events, ["import 1.ipa", "import 2.ipa"])
        self.assertEqual(self.build["status"], "done")
        self.assertEqual(len(self.build["imported"]), 2)
        self.assertIsNone(self.build["cleanup_error"])

    async def test_failed_second_import_leaves_all_artifacts_available(self):
        self.fail_import = True
        with self.assertLogs("builds", level="ERROR"):
            await self.watch_build()
        self.assertEqual(self.events, ["import 1.ipa", "import 2.ipa"])
        self.assertEqual(self.build["status"], "failed")
        self.assertIn("second IPA", self.build["error"])

    async def test_damaged_artifact_fails_the_import_and_deletes_nothing(self):
        ipa = self.zip({"Payload/A.app/Info.plist": b"x", "Payload/A.app/res": b"RESOURCE"})
        bad = ipa.replace(b"RESOURCE", b"RESOURCF")
        archive = io.BytesIO()
        with zipfile.ZipFile(archive, "w") as z, self.assertWarns(UserWarning):
            z.writestr("Payload/A.app/Info.plist", b"x")
            z.writestr("Payload/A.app/res", b"RESOURCE")
            z.writestr("Payload/A.app/res", b"fine")
        twice = archive.getvalue().replace(b"RESOURCE", b"RESOURCF")
        for name, content in (("app-b", b"cut off"), ("app-b.ipa", twice), ("app-b", self.zip({"2.ipa": bad})), ("app-b.ipa", bad),
                              ("report.log", self.zip({"x.zip": b"cut off"}))):
            with self.subTest(name, content=content[:20]):
                self.events.clear()
                self.build["status"] = "in_progress"
                self.second_name, self.damaged = name, httpx.Response(200, content=content)
                with self.assertLogs("builds", level="ERROR"):
                    await self.watch_build()
                self.assertEqual(self.events, [])
                self.assertEqual(self.build["status"], "failed")
                self.assertIn(name, self.build["error"])

    async def test_debug_ipa_is_imported_and_plain_file_is_skipped(self):
        for name in ("app-debug.ipa", "app-debug", "ios-91deb28"):
            self.second_name = name
            await self.watch_build()
            self.assertIn("import 2.ipa", self.events)
            self.events.clear()
            self.build["status"] = "in_progress"
        self.second_name, self.damaged = "log.txt", httpx.Response(200, content=b"all good")
        await self.watch_build()
        self.assertEqual(self.events, ["import 1.ipa"])

    async def test_signed_link_stays_out_of_the_log(self):
        self.damaged = httpx.Response(503, request=httpx.Request("GET", "https://x/?sig=SIGNED"))
        with self.assertLogs("builds", level="ERROR") as logs:
            await self.watch_build()
        self.assertNotIn("/2/zip", "".join(logs.output))
        self.assertIn("503", self.build["error"])

    async def test_guessed_run_is_never_imported(self):
        self.build["run_confirmed"] = False
        with patch.object(builds.uploads, "remove_linked") as remove:
            await self.watch_build()
        remove.assert_not_called()
        self.assertEqual(self.events, [])
        self.assertEqual(self.build["status"], "failed")
        self.assertIn("didn't confirm", self.build["error"])
        with self.assertRaisesRegex(builds.BuildError, "didn't confirm"):
            builds.recheck(self.build)

    async def test_mismatched_bundle_in_later_artifact_stops_all_publication(self):
        self.second_bundle = "com.example.other"
        with self.assertLogs("builds", level="ERROR"):
            await self.watch_build()
        self.assertEqual(self.events, [])
        self.assertEqual(self.build["status"], "failed")
        self.assertIn("2.ipa has bundle ID com.example.other", self.build["error"])
        self.assertFalse(list(builds.TMP_DIR.glob("*.ipa")))

    async def test_retry_reports_missing_artifacts(self):
        self.missing = True
        self.build.update(status="failed", conclusion="success")
        with patch.object(builds.store, "find_build", return_value=self.build):
            await main.retry_watch(self.build["id"])
            task = builds._tasks.pop(self.build["id"])
            with self.assertLogs("builds", level="ERROR"):
                client = httpx.AsyncClient(transport=httpx.MockTransport(self.github))
                with patch.object(builds.httpx, "AsyncClient", return_value=client):
                    await task
        self.assertEqual(self.events, [])
        self.assertEqual(self.build["status"], "failed")
        self.assertIn("Start a new build", self.build["error"])

    async def test_retry_preserves_already_published_build(self):
        self.build.update(status="done", imported=[{"version": "1.0"}])
        with patch.object(builds.store, "find_build", return_value=self.build):
            with self.assertRaises(main.HTTPException) as error:
                await main.retry_watch(self.build["id"])
        self.assertEqual(error.exception.status_code, 400)
        self.assertIn("already published", error.exception.detail)
        self.assertEqual(self.build["status"], "done")

    async def test_recheck_follows_rerun_and_records_existing_ipa(self):
        self.build.update(status="failed", conclusion="failure", error="Original attempt failed")
        polled = []

        def github(request):
            if request.url.path == self.run_path:
                polled.append(self.build["status"])
                if len(polled) == 1:
                    return httpx.Response(200, json={"status": "queued", "conclusion": None})
                if len(polled) == 2:
                    return httpx.Response(200, json={"status": "in_progress", "conclusion": None})
            return self.github(request)

        async def existing(path, name, *, origin, metadata):
            await self.ingest(path, name, origin=origin, metadata=metadata)
            return {"version": "1.0", "duplicate": True}

        client = httpx.AsyncClient(transport=httpx.MockTransport(github),
                                   headers={"Authorization": "Bearer mock-token"})
        with (patch.object(builds.store, "find_build", return_value=self.build),
              patch.object(builds.httpx, "AsyncClient", return_value=client),
              patch.dict(builds.store.data["apps"], {"com.example.app": {}}),
              patch.object(builds, "ingest", side_effect=existing),
              patch.object(builds, "POLL_SECONDS", 0)):
            await main.retry_watch(self.build["id"])
            await builds._tasks.pop(self.build["id"])
        self.assertEqual(polled, ["in_progress", "queued", "in_progress"])
        self.assertEqual(self.build["status"], "done")
        self.assertEqual(self.build["run_id"], 42)
        self.assertTrue(all(ipa["duplicate"] for ipa in self.build["imported"]))


class PackagingRetryTests(unittest.IsolatedAsyncioTestCase):
    async def test_expired_packaging_inputs_never_send_a_retry(self):
        build = {"id": "expired-packaging", "fork": "owner/builds", "status": "failed", "run_id": 42, "run_confirmed": True,
                 "packaging_job_id": 8, "packaging_attempt": 2, "inputs": {"ipa_url": "appstore:latest"},
                 "links": {"ipa_url": "https://stash.example/base/" + "a" * 32 + "/app.ipa"}}
        with patch.object(builds.httpx, "AsyncClient", side_effect=AssertionError("Unexpected GitHub request")) as client:
            with self.assertRaisesRegex(builds.BuildError, "Try again"):
                await builds.retry_packaging(build)
            client.assert_not_called()
        self.assertEqual(build["status"], "failed")

    async def test_waiting_job_and_runner_timeout_can_retry_only_packaging(self):
        actions = "/repos/owner/builds/actions"
        build = {"id": "packaging", "fork": "owner/builds", "workflow": "ytkace.yml",
                 "run_id": 42, "run_confirmed": True, "status": "in_progress", "started": builds.now_iso()}
        runs = iter([
            (2, "queued", None), (2, "completed", "failure"),
            (2, "completed", "failure"), (2, "completed", "failure"),
            (3, "completed", "success"),
        ])
        posts = []
        seen_waiting = []
        packaging_status = "queued"
        failed_job_lookups = 0

        def github(request):
            nonlocal packaging_status, failed_job_lookups
            if request.method == "POST":
                posts.append(request.url.path)
                return httpx.Response(201)
            if request.url.path == f"{actions}/runs/42":
                attempt, status, conclusion = next(runs)
                seen_waiting.append(bool(build.get("waiting_for_mac")))
                packaging_status = status
                return httpx.Response(200, json={"status": status, "conclusion": conclusion, "run_attempt": attempt})
            self.assertEqual(request.url.path, f"{actions}/runs/42/attempts/2/jobs")
            if packaging_status == "completed" and not failed_job_lookups:
                failed_job_lookups += 1
                return httpx.Response(503)
            return httpx.Response(200, json={"jobs": [
                {"id": 7, "name": "tweak", "conclusion": "success"},
                {"id": 8, "name": "ipa", "status": packaging_status, "conclusion": "cancelled"},
            ]})

        client = httpx.AsyncClient
        with (patch.object(builds.httpx, "AsyncClient", side_effect=lambda **kw: client(
                  transport=httpx.MockTransport(github), **kw)),
              patch.object(builds, "POLL_SECONDS", 0),
              patch.object(builds, "_import_artifacts") as import_artifacts,
              patch.object(builds.store, "find_build", return_value=build)):
            await builds._watch(build)
            self.assertEqual(build["status"], "failed")
            self.assertIn("before a Mac runner picked it up", build["error"])
            self.assertEqual(build["packaging_job_id"], 8)
            await main.retry_packaging(build["id"])
            await builds._tasks.pop(build["id"])
            import_artifacts.assert_awaited_once()
        self.assertEqual(posts, [f"{actions}/jobs/8/rerun"])
        self.assertEqual(failed_job_lookups, 1)
        self.assertEqual(seen_waiting, [False, True, False, False, False])
        self.assertEqual(build["conclusion"], "success")

    def failed_packaging(self, id_):
        return {"id": id_, "fork": "owner/builds", "workflow": "ytkace.yml", "bundleIdentifier": "a.b",
                "status": "failed", "run_id": 42, "run_confirmed": True, "packaging_job_id": 8, "packaging_attempt": 2,
                "inputs": {}, "started": builds.now_iso()}

    async def test_unanswered_packaging_retry_is_still_followed(self):
        for answer in (httpx.ReadTimeout("no answer"), httpx.Response(502)):
            build = self.failed_packaging("unanswered")

            def github(request):
                if request.method == "GET":
                    return httpx.Response(200, json={"status": "completed", "conclusion": "failure", "run_attempt": 2})
                if isinstance(answer, Exception):
                    raise answer
                return answer

            client = httpx.AsyncClient(transport=httpx.MockTransport(github))
            with (patch.object(builds.httpx, "AsyncClient", return_value=client),
                  patch.object(builds, "watch") as watch):
                with self.assertRaisesRegex(builds.BuildError, "Checking the run"):
                    await builds.retry_packaging(build)
            watch.assert_called_once_with(build)
            self.assertEqual((build["status"], build["expected_attempt"]), ("in_progress", 3))

    async def test_packaging_cannot_be_retried_while_try_again_is_starting(self):
        build = self.failed_packaging("trying-again")

        async def starting(*args):
            with self.assertRaisesRegex(builds.BuildError, "already being retried"):
                await builds.retry_packaging(build)
            return {}

        with (patch.object(builds.store, "find_build", return_value=build),
              patch.object(builds, "start_build", side_effect=starting) as start,
              patch.object(builds.httpx, "AsyncClient", side_effect=AssertionError("Unexpected GitHub request"))):
            await builds.retry_build(build["id"])
        start.assert_awaited_once()
