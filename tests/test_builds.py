import io
import os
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


class ArtifactCleanupTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.build = {
            "id": "build-1", "fork": "owner/builds", "run_id": 42, "run_confirmed": True,
            "status": "in_progress", "started": builds.now_iso(),
        }
        self.events = []
        self.fail_import = False
        self.fail_delete = False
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
        if request.method == "DELETE":
            self.assertEqual(request.headers["Authorization"], "Bearer mock-token")
            self.assertTrue(path.startswith(self.artifact_path + "/"))
            id_ = int(path.rsplit("/", 1)[-1])
            self.events.append(f"delete {id_}")
            if self.fail_delete and id_ == 1:
                return httpx.Response(403, text="Bearer mock-token")
            return httpx.Response(204)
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
        return httpx.Response(200, content=self.zip({f"{id_}.ipa": self.zip({"Payload/A.app/Info.plist": b"x"})}))

    def zip(self, files):
        archive = io.BytesIO()
        with zipfile.ZipFile(archive, "w") as z:
            for name, data in files.items():
                z.writestr(name, data)
        return archive.getvalue()

    async def ingest(self, path: Path, name, *, origin):
        self.events.append(f"import {name}")
        path.unlink()
        if self.fail_import and name == "2.ipa":
            raise builds.BuildError("Could not import the second IPA.")
        return {"version": "1.0"}

    async def watch_build(self):
        client = httpx.AsyncClient(transport=httpx.MockTransport(self.github),
                                   headers={"Authorization": "Bearer mock-token"})
        with (patch.object(builds.httpx, "AsyncClient", return_value=client),
              patch.object(builds, "ingest", side_effect=self.ingest)):
            await builds._watch(self.build)

    async def test_deletes_all_live_artifacts_only_after_all_imports(self):
        await self.watch_build()
        self.assertEqual(self.events, ["import 1.ipa", "import 2.ipa", "delete 1", "delete 2", "delete 3"])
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
                self.assertEqual(self.events, ["import 1.ipa"])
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
        self.assertEqual(self.events, ["import 1.ipa", "delete 1", "delete 2", "delete 3"])

    async def test_signed_link_stays_out_of_the_log(self):
        self.damaged = httpx.Response(503, request=httpx.Request("GET", "https://x/?sig=SIGNED"))
        with self.assertLogs("builds", level="ERROR") as logs:
            await self.watch_build()
        self.assertNotIn("/2/zip", "".join(logs.output))
        self.assertIn("503", self.build["error"])

    async def test_guessed_run_is_published_but_never_cleaned_up(self):
        self.build["run_confirmed"] = False
        with patch.object(builds.uploads, "remove_linked") as remove:
            await self.watch_build()
        remove.assert_not_called()
        self.assertEqual(self.events, ["import 1.ipa", "import 2.ipa"])
        self.assertEqual(self.build["status"], "done")
        self.assertIn("left there", self.build["cleanup_error"])

    async def test_delete_failure_keeps_build_published_and_cleanup_continues(self):
        self.fail_delete = True
        with self.assertLogs("builds", level="WARNING") as logs:
            await self.watch_build()
        self.assertEqual(self.events[-3:], ["delete 1", "delete 2", "delete 3"])
        self.assertEqual(self.build["status"], "done")
        self.assertIn("could not be removed", self.build["cleanup_error"])
        self.assertIn("403", logs.output[0])
        self.assertNotIn("mock-token", logs.output[0])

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
