import io, json, os, plistlib, pty, struct, sys, tarfile, tempfile, threading, time, unittest, zipfile
from pathlib import Path
from unittest import mock

HERE = Path(__file__).parent
os.environ["IPATOOL"], os.environ["UNFAIRPLAY"] = str(HERE / "fake_ipatool.py"), str(HERE / "fake_unfairplay.py")
from fastapi.testclient import TestClient
from appstore import service as service_mod, tools, vault as vault_mod
from appstore.check import CheckError, check
from appstore.server import make_app, serve_console
from appstore.service import Service
from appstore.tools import ToolError
from appstore.vault import Vault, VaultError

PASS, TOKEN, DSID = "correct horse battery", "t" * 40, 11111111111
USER = f"{DSID & 0xFFFFFFFF:08x}"
fast = lambda p, s: __import__("hashlib").sha256(p.encode() + s).digest()


class Base(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory(dir="/tmp"); self.addCleanup(t.cleanup)
        self.tmp = Path(t.name); self.data, self.run_dir = self.tmp / "d", self.tmp / "r"
        self.data.mkdir(), self.run_dir.mkdir()
        for p in (mock.patch.object(service_mod, "in_memory", lambda f: True), mock.patch.object(vault_mod, "derive", fast)):
            p.start(); self.addCleanup(p.stop)
        self.steer(dsid=DSID)

    def steer(self, **kw):
        (self.run_dir / "FAKE.json").write_text(json.dumps({"dsid": DSID, **kw}))

    def ready(self):
        s = Service(self.data, self.run_dir); s.setup(PASS)
        s.import_model(f"{USER}:00000005".encode()); self.login(s)
        return s

    def login(self, s, ok=True, dsid=DSID):
        home = Path(s.login_begin())
        if ok:
            (home / ".ipatool").mkdir(exist_ok=True); (home / ".ipatool/account").write_text("a")
            (home / ".ipatool/cookies").write_text(json.dumps([{"Name": f"mz_at_ssl-{dsid}"}]))
        return s.login_end(ok)

    def finish(self, s, job, n=100):
        for _ in range(n):
            if job["state"] in ("ready", "failed") and not s.slot.locked(): return job
            time.sleep(0.1)
        self.fail("job never finished")


class VaultTests(Base):
    def make(self):
        (self.run_dir / "v").mkdir(exist_ok=True)
        v = Vault(self.data / "vault.enc", self.run_dir / "v"); v.create(PASS, {})
        (v.folder / "a").mkdir(); (v.folder / "a/secret").write_text("hush-hush"); v.save()
        return v

    def test_real_key_derivation_roundtrip(self):
        mock.patch.stopall()
        v = self.make(); v.lock()
        self.assertEqual(list(v.folder.iterdir()), [])
        self.assertNotIn(b"hush-hush", v.path.read_bytes())
        self.assertEqual(v.path.stat().st_mode & 0o777, 0o600)
        v.unlock(PASS); self.assertEqual((v.folder / "a/secret").read_text(), "hush-hush")

    def test_wrong_passphrase_and_damage_never_change_the_file(self):
        v = self.make(); v.lock(); good = v.path.read_bytes()
        with self.assertRaises(VaultError): v.unlock("wrong passphrase!")
        for bad in (good[:-1], good[:20], b"", good[:12] + bytes([good[12] ^ 1]) + good[13:], good[:-5] + b"\0" * 5):
            v.path.write_bytes(bad)
            with self.assertRaises(VaultError): v.unlock(PASS)
            self.assertFalse(v.unlocked); self.assertEqual(v.path.read_bytes(), bad); self.assertEqual(list(v.folder.iterdir()), [])
        with self.assertRaises(VaultError): v.create(PASS, {})

    def test_interrupted_save_keeps_the_old_vault(self):
        v = self.make(); (v.folder / "a/secret").write_text("newer")
        with mock.patch("os.replace", side_effect=OSError), self.assertRaises(OSError): v.save()
        v.lock(); v.unlock(PASS); self.assertEqual((v.folder / "a/secret").read_text(), "hush-hush")

    def test_changing_the_passphrase(self):
        v = self.make(); new = "another long passphrase"
        for locked in (True, False):
            v.lock(); before = v.path.read_bytes()
            if not locked: v.unlock(PASS); (v.folder / "a/secret").write_text("newer")   # not saved yet
            for old, new_, code in (("wrong passphrase!", new, "wrong_passphrase"), (PASS, "short", "too_short")):
                with self.assertRaises(VaultError) as e: v.change(old, new_)
                self.assertEqual((e.exception.code, v.path.read_bytes()), (code, before))
            with mock.patch("os.replace", side_effect=OSError), self.assertRaises(OSError): v.change(PASS, new)
            self.assertEqual(v.path.read_bytes(), before)
            v.change(PASS, new)
            self.assertNotEqual(v.path.read_bytes()[8:24], before[8:24])        # a salt of its own
            self.assertEqual((v.unlocked, bool(list(v.folder.iterdir()))), (not locked, not locked))
            if not locked: v.save()                                            # later saves keep the new one
            v.lock()
            with self.assertRaises(VaultError): v.unlock(PASS)
            v.unlock(new); self.assertEqual((v.folder / "a/secret").read_text(), "hush-hush" if locked else "newer")
            v.change(new, PASS)

    def test_changing_the_passphrase_never_saves_a_half_open_vault(self):
        v, new = self.make(), "another long passphrase"          # still open, as when the time is up
        with mock.patch.object(vault_mod, "unpack", side_effect=OSError), self.assertRaises(OSError): v.unlock(PASS)
        self.assertFalse(v.unlocked)
        v.change(PASS, new); v.unlock(new); self.assertEqual((v.folder / "a/secret").read_text(), "hush-hush")
        (v.folder / "a/secret").unlink()                         # something went wrong with the open copy
        v.change(new, PASS); v.lock(); v.unlock(PASS); self.assertEqual((v.folder / "a/secret").read_text(), "hush-hush")

    def test_a_changed_passphrase_stays_changed_if_the_disk_complains_afterwards(self):
        v, new, real = self.make(), "another long passphrase", os.fsync
        def fsync(fd):
            if os.path.isdir(fd): raise OSError
            real(fd)
        with mock.patch("os.fsync", fsync), self.assertRaises(OSError): v.change(PASS, new)
        v.save(); v.lock()
        with self.assertRaises(VaultError): v.unlock(PASS)
        v.unlock(new)

    def test_unsafe_archives_are_refused(self):
        for name, kind in (("../x", tarfile.REGTYPE), ("/x", tarfile.REGTYPE), ("l", tarfile.SYMTYPE), ("h", tarfile.LNKTYPE)):
            b = io.BytesIO()
            with tarfile.open(fileobj=b, mode="w") as t:
                m = tarfile.TarInfo(name); m.type = kind; m.linkname = "/etc/passwd"; t.addfile(m)
            with self.assertRaises(VaultError): vault_mod.unpack(b.getvalue(), self.run_dir)


class CheckTests(Base):
    EMAIL = {b"me@example.com"}

    def ipa(self, **files):
        p = self.tmp / "x.ipa"
        with zipfile.ZipFile(p, "w") as z:
            for n, d in files.items(): z.writestr(n.replace("__", "/"), d)
        return p

    def macho(self, crypt):
        cmd = struct.pack("<IIIIII", 0x2C, 24, 0, 0, crypt, 0)
        return struct.pack("<IIIIIIII", 0xFEEDFACF, 0, 0, 2, 1, len(cmd), 0, 0) + cmd

    def fat(self, *images):
        out, off = struct.pack(">II", 0xCAFEBABE, len(images)), 4096
        for i in images: out += struct.pack(">IIIII", 0, 0, off, len(i), 0); off += 4096
        out = out.ljust(4096, b"\0")
        return out + b"".join(i.ljust(4096, b"\0") for i in images)

    def test_clean(self):
        check(self.ipa(Payload__A=self.fat(self.macho(0), self.macho(0)), B=self.macho(0),
                       **{"iTunesMetadata.plist": plistlib.dumps({"itemId": 5, "com.apple.iTunesStore.downloadInfo": {}})}), self.EMAIL)

    def test_everything_left_behind_is_caught(self):
        edge = b"\0" * ((1 << 20) - 5) + b"ME@example.com" + b"\0" * 9
        meta = lambda d: {"iTunesMetadata.plist": plistlib.dumps(d)}
        for name, files in {
            "sinf": {"Payload__A.app__SC_Info__A.sinf": b"x"}, "email across chunks": {"blob": edge},
            "thin": {"A": self.macho(1)}, "second slice": {"A": self.fat(self.macho(0), self.macho(1))},
            "key": meta({"DSPersonID": 1}), "nested key": meta({"x": [{"accountInfo": {"AppleID": "q"}}]}),
            "value": meta({"odd": "me@example.com"}), "id in a list": meta({"odd": [1, DSID]}), "id in text": {"blob": b"x%d" % DSID},
            "utf-16": {"blob": "x Me@Example.com".encode("utf-16")}, "utf-16 id": {"blob": str(DSID).encode("utf-16-be")},
            "repeated key": {"iTunesMetadata.plist": plistlib.dumps({"a": 1, "b": 2}).replace(b"<key>b<", b"<key>a<")},
            "key name": meta({"me@example.com": 1}), "folder with data": {"Payload/x/": b"me@example.com"},
            "file name": {"me@example.com.txt": b""}, "data value": meta({"odd": b"me@example.com"}), "truncated": {"A": self.macho(1)[:40]},
        }.items():
            with self.subTest(name), self.assertRaises(CheckError): check(self.ipa(**files), self.EMAIL | {str(DSID).encode()})

    def test_two_files_of_one_name(self):
        p = self.tmp / "x.ipa"
        with zipfile.ZipFile(p, "w") as z, __import__("warnings").catch_warnings():
            __import__("warnings").simplefilter("ignore")
            for d in ({"DSPersonID": 1}, {"itemId": 5}): z.writestr("iTunesMetadata.plist", plistlib.dumps(d))
        with self.assertRaises(CheckError): check(p, set())


class ScreenTests(unittest.TestCase):
    def test_prompt_in_pieces(self):
        text = b"enter password: ***\r\n" + tools.PROMPT + b" x: ****\r\nINF done\r\n"
        for size in range(1, len(text)):
            for idle in (False, True):
                s, out, answers = tools._Screen(), b"", 0
                for i in range(0, len(text), size):
                    show, n = s.feed(text[i:i + size]); out += show; answers += n
                    if idle: out += s.idle()
                self.assertEqual(answers, 1); self.assertNotIn(b"****", out); self.assertTrue(out.endswith(b"INF done\r\n"))
                self.assertTrue(out.startswith(b"enter password: ***\r\n"))
                if not idle: self.assertEqual(out, b"enter password: ***\r\nINF done\r\n")


class ServiceTests(Base):
    def test_starts_locked_and_lock_wipes(self):
        s = self.ready(); self.assertEqual(s.state(), "ready")
        s = Service(self.data, self.run_dir); self.assertEqual(s.state(), "locked"); self.assertEqual(list(s.home.iterdir()), [])
        with self.assertRaises(ToolError): s.fetch("a.b", None, False)
        s.unlock(PASS); self.assertEqual(s.state(), "ready"); s.lock()
        self.assertEqual(list(s.home.iterdir()), []); self.assertIsNone(s.vault._key)

    def test_wrong_tries_are_slowed(self):
        s = self.ready(); s.lock()
        for _ in range(5):
            with self.assertRaises(VaultError): s.unlock("nope nope nope")
        with self.assertRaisesRegex(VaultError, "Too many"): s.unlock(PASS)

    def test_changing_the_passphrase_leaves_the_time_and_shares_the_limit(self):
        s = self.ready(); at, new = s.lock_at, "another long passphrase"
        s.change_passphrase(PASS, new); self.assertEqual((s.state(), s.lock_at), ("ready", at))
        for _ in range(6):                                       # not a guess, so never slowed
            with self.assertRaisesRegex(VaultError, "at least 12"): s.change_passphrase(new, "short")
        s.lock(); s.change_passphrase(new, PASS); self.assertEqual(s.state(), "locked"); self.assertEqual(list(s.home.iterdir()), [])
        for i in range(5):
            with self.assertRaises(VaultError): s.change_passphrase("nope nope nope", new) if i % 2 else s.unlock("nope nope nope")
        with self.assertRaisesRegex(VaultError, "Too many"): s.change_passphrase(PASS, new)
        s.retry_at = 0; s.unlock(PASS); self.assertEqual(s.state(), "ready"); self.assertFalse(s.slot.locked())

    def test_a_failed_reopening_is_cleaned_up_later(self):
        s = self.ready(); s.lock_at = time.monotonic() - 1
        with mock.patch.object(vault_mod, "empty", side_effect=OSError), self.assertRaises(OSError): s.unlock(PASS)
        self.assertEqual(s.state(), "locked"); self.assertTrue(list(s.home.iterdir()))
        s.auto_lock(); self.assertEqual(list(s.home.iterdir()), [])
        s.unlock(PASS); self.assertEqual(s.state(), "ready"); s.lock_at = time.monotonic() - 1
        with mock.patch.object(Path, "iterdir", side_effect=OSError), self.assertRaises(OSError): s.unlock(PASS)
        s.auto_lock(); self.assertEqual(list(s.home.iterdir()), [])

    def test_a_change_that_already_happened_is_fine_and_a_typo_counts_once(self):
        s = self.ready(); new = "another long passphrase"; s.change_passphrase(PASS, new); before = s.vault.path.read_bytes()
        s.change_passphrase(PASS, new); self.assertEqual(s.vault.path.read_bytes(), before)
        for i in range(4):
            with self.assertRaisesRegex(VaultError, "Wrong"): s.change_passphrase("nope nope nope", "not it either")
        s.change_passphrase(new, PASS); self.assertEqual(s.wrong, 0)

    def test_not_tmpfs_stays_locked(self):
        s = self.ready(); s.lock()
        with mock.patch.object(service_mod, "in_memory", lambda f: False), self.assertRaises(VaultError): s.unlock(PASS)

    def test_locks_itself_when_the_time_is_up(self):
        s = self.ready(); s.auto_lock(); self.assertEqual(s.state(), "ready")
        s.unlock("anything"); s.lock_at = time.monotonic() - 1       # an unlock while open adds no time
        self.assertEqual(s.state(), "locked")
        for start in (lambda: s.fetch("a.b", None, False), lambda: s.versions("a.b", None)):
            with self.assertRaises(ToolError): start()
        with self.assertRaises(VaultError): s.login_begin()
        with s.slot: s.auto_lock(); self.assertTrue(s.vault.unlocked)  # waits for what's running
        s.job = {"id": "x", "state": "ready"}; s.auto_lock(); self.assertTrue(s.vault.unlocked); s.job = None
        with self.assertRaises(VaultError): s.unlock("nope nope nope")
        self.assertEqual(s.state(), "locked"); s.unlock(PASS); self.assertEqual(s.state(), "ready")
        s.lock_at = 0; s.auto_lock()
        self.assertIsNone(s.vault._key); self.assertEqual(list(s.home.iterdir()), []); self.assertFalse(s.slot.locked())
        s.unlock(PASS); self.assertGreater(s.lock_at, time.monotonic() + 3000)
        s.lock_after = 0; s.lock_at = 0; s.auto_lock(); self.assertEqual(s.state(), "ready")

    def test_download_outlives_the_time_limit(self):
        s = self.ready(); real = tools.ipatool
        def running(*a): s.lock_at = 0; s.auto_lock(); self.assertTrue(s.vault.unlocked); return real(*a)
        with mock.patch.object(tools, "ipatool", running): job = self.finish(s, s.fetch("a.b", None, False))
        self.assertEqual((job["state"], s.state()), ("ready", "locked")); s.auto_lock(); self.assertTrue(s.file(job["id"]).is_file())
        s.remove(job["id"]); s.auto_lock(); self.assertFalse(s.vault.unlocked)

    def test_version_lookup_stops_when_the_time_is_up(self):
        s = self.ready(); real, calls = tools.ipatool, []
        def slow(args, *a):
            calls.append(args[0]); r = real(args, *a)
            if len(calls) == 2: s.lock_at = 0
            return r
        with mock.patch.object(tools, "ipatool", slow):
            s.versions("a.b", None)
            for _ in range(100):
                if not s.slot.locked(): break
                time.sleep(0.05)
        self.assertEqual(calls, ["list-versions", "get-version-metadata"]); self.assertEqual(s.version_errors, {})
        s.auto_lock(); self.assertFalse(s.vault.unlocked)
        s.unlock(PASS); s.ids.clear(); take = s._take
        def late(*a): take(*a); s.lock_at = 0
        with mock.patch.object(s, "_take", late), self.assertRaises(ToolError): s.versions("a.b", None)
        self.assertFalse(s.slot.locked()); self.assertIsNone(s.loading)

    def test_nothing_starts_if_the_time_runs_out_during_the_backup(self):
        s = self.ready(); before = (s.home / ".ipatool/account").read_text(); real = service_mod.shutil.copytree
        def slow(*a, **k): real(*a, **k); s.lock_at = 0
        with mock.patch.object(service_mod.shutil, "copytree", slow), mock.patch.object(tools, "ipatool") as launched:
            job = self.finish(s, s.fetch("a.b", None, False))
        launched.assert_not_called(); self.assertEqual(job["error"]["code"], "locked")
        self.assertEqual((s.home / ".ipatool/account").read_text(), before)

    def test_failed_cleanup_is_tried_again(self):
        s = self.ready(); s.lock_at = 0
        with mock.patch.object(vault_mod.shutil, "rmtree", side_effect=OSError), mock.patch.object(Path, "unlink", side_effect=OSError):
            s.auto_lock(); self.assertTrue(s.unclean); self.assertTrue(list(s.home.iterdir()))
            with self.assertRaises(VaultError): s.unlock(PASS)
            self.assertEqual((s.state(), s.wrong), ("locked", 0))
        s.auto_lock(); self.assertFalse(s.unclean); self.assertEqual(list(s.home.iterdir()), [])
        s.unclean = True; s.unlock(PASS); s.auto_lock(); self.assertEqual(s.state(), "ready")

    def test_auto_lock_keeps_the_reason_a_download_failed(self):
        s = self.ready(); s.job = {"id": "x", "state": "failed", "error": {"code": "needs_login"}}; s.lock_at = 0
        s.auto_lock(); self.assertFalse(s.vault.unlocked); self.assertEqual(s.find("x")["error"]["code"], "needs_login")
        s.unlock(PASS); self.assertIsNotNone(s.find("x")); s.lock(); self.assertIsNone(s.job)
        s.job = {"id": "x", "state": "failed", "error": None}; s.unclean = True; s.unlock(PASS); self.assertIsNotNone(s.find("x"))

    def test_failed_login_keeps_session(self):
        s = self.ready(); before = (s.home / ".ipatool/cookies").read_text()
        self.login(s, ok=False)
        self.assertEqual((s.home / ".ipatool/cookies").read_text(), before); self.assertEqual(s.state(), "ready")
        self.assertEqual(list(s.login_home.iterdir()), []); self.assertFalse(s.slot.locked())

    def test_account_mismatch(self):
        s = self.ready()
        with self.assertRaisesRegex(VaultError, "different Apple account"): s.import_model(b"deadbeef:00000001")
        self.assertIn(USER, (s.home / "model.bin").read_text())
        with self.assertRaises(VaultError): s.import_model(b"junk")
        self.assertIn("isn't the account", self.login(s, dsid=22222222222))
        with self.assertRaises(ToolError) as e: s.fetch("a.b", None, False)
        self.assertEqual(e.exception.code, "model_mismatch"); self.assertFalse(s.slot.locked())

    def test_fetch_and_secrets(self):
        s = self.ready(); secret = (s.home / "keyring-pass").read_text()
        job = self.finish(s, s.fetch("a.b", "7", True)); self.assertEqual(job["state"], "ready", job)
        self.assertEqual([p.name for p in (s.work / job["id"]).iterdir()], ["app.ipa"])
        seen = (self.run_dir / "seen.log").read_text()
        self.assertIn("--purchase", seen); self.assertNotIn(secret, seen); self.assertNotIn("APPSTORE_TOKEN", seen)
        s.lock(); s.unlock(PASS); self.assertEqual((s.home / ".ipatool/account").read_text(), "refreshed")
        self.assertEqual(list(s.work.iterdir()), [])

    def test_interrupted_refresh_keeps_the_old_session(self):
        s = self.ready()
        for error in (None, ToolError("cancelled")):
            def broken(args, home, timeout, cancel):
                (home / ".ipatool/account").write_text("")
                if error: raise error
                return {}
            with mock.patch.object(tools, "ipatool", broken): self.finish(s, s.fetch("a.b", None, False))
            self.assertEqual((s.home / ".ipatool/account").read_text(), "a")
            self.assertEqual(s.vault.exists and list(s.backup.iterdir()), [])
        s.lock(); s.unlock(PASS); self.assertEqual((s.home / ".ipatool/account").read_text(), "a")

    def test_cut_off_session_is_not_kept(self):
        s = self.ready(); whole = b"a.b.c.d." + b"x" * 22; (s.home / ".ipatool/account").write_bytes(whole)
        for name, bad in (("cookies", '[{"Name": "mz'), ("account", "a.b.c.d.xx")):
            def cut(args, home, timeout, cancel): (home / ".ipatool" / name).write_text(bad); return {}
            with mock.patch.object(tools, "ipatool", cut): self.finish(s, s.fetch("a.b", None, False))
            self.assertEqual((s.home / ".ipatool/account").read_bytes(), whole); json.loads((s.home / ".ipatool/cookies").read_text())

    def test_cut_off_login_keeps_the_old_session(self):
        s = self.ready(); before = (s.home / ".ipatool/cookies").read_text(); home = Path(s.login_begin())
        (home / ".ipatool").mkdir(exist_ok=True); (home / ".ipatool/account").write_text("b"); (home / ".ipatool/cookies").write_text("[{")
        with self.assertRaisesRegex(VaultError, "earlier one was kept"): s.login_end(True)
        self.assertEqual((s.home / ".ipatool/cookies").read_text(), before); self.assertFalse(s.slot.locked())

    def test_forget_says_when_the_vault_is_still_there(self):
        s = self.ready()
        with mock.patch.object(Path, "unlink", side_effect=PermissionError), self.assertRaisesRegex(VaultError, "forget' again"): s.forget()
        s.forget(); self.assertEqual(s.state(), "no_vault")

    def test_lock_and_forget_clear_every_folder(self):
        for close in ("lock", "forget"):
            s = Service(self.data, self.run_dir)
            s.unlock(PASS) if s.vault.exists else s.setup(PASS)
            for d in (s.backup, s.login_home, s.work): (d / "left").mkdir(); (d / "left/secret").write_text("x")
            getattr(s, close)()
            for d in (s.home, s.backup, s.login_home, s.work): self.assertEqual(list(d.iterdir()), [])
        s.setup(PASS); real = service_mod.empty
        def stuck(d):
            if d == s.backup: raise PermissionError
            real(d)
        (s.login_home / "x").write_text("x")
        with mock.patch.object(service_mod, "empty", stuck), self.assertRaisesRegex(VaultError, "couldn't be deleted"): s.forget()
        self.assertEqual(s.state(), "no_vault"); self.assertEqual(list(s.login_home.iterdir()), []); self.assertFalse(s.slot.locked())

    def test_failed_backup_leaves_no_copy(self):
        s = self.ready()
        def half(src, dst, **kw): dst.mkdir(); (dst / "cookies").write_text("secret"); raise OSError
        with mock.patch.object(service_mod.shutil, "copytree", half): job = self.finish(s, s.fetch("a.b", None, False))
        self.assertEqual(job["state"], "failed"); self.assertEqual(list(s.backup.iterdir()), []); self.assertEqual(s.state(), "ready")

    def test_errors_never_keep_the_slot(self):
        s = self.ready(); s.login_begin()
        with mock.patch.object(service_mod, "empty", side_effect=OSError), self.assertRaises(OSError): s.login_end(False)
        self.assertFalse(s.slot.locked())
        with mock.patch.object(service_mod.threading.Thread, "start", side_effect=RuntimeError):
            with self.assertRaises(RuntimeError): s.versions("a.b", None)
            self.assertFalse(s.slot.locked()); self.assertIsNone(s.loading)
            with self.assertRaises(RuntimeError): s.fetch("a.b", None, False)
            self.assertFalse(s.slot.locked()); self.assertIsNone(s.job)
        with mock.patch.object(service_mod.shutil, "rmtree", side_effect=OSError), mock.patch.object(tools, "ipatool", side_effect=ToolError("failed")):
            hook, threading.excepthook = threading.excepthook, lambda a: None
            try:
                s.fetch("a.b", None, False)
                for _ in range(50):
                    if not s.slot.locked(): break
                    time.sleep(0.05)
            finally: threading.excepthook = hook
        self.assertFalse(s.slot.locked())

    def test_old_cleanup_leaves_a_newer_job_alone(self):
        s = self.ready(); old = self.finish(s, s.fetch("a.b", None, False)); new = self.finish(s, s.fetch("a.b", None, False))
        self.assertFalse(s.remove(old["id"])); s.expire()
        self.assertTrue(s.file(new["id"]).is_file()); (s.work / "other").mkdir(); s.remove(new["id"])
        self.assertEqual([p.name for p in s.work.iterdir()], ["other"])

    def test_interrupted_setup_leaves_no_vault(self):
        s = Service(self.data, self.run_dir)
        with mock.patch.object(vault_mod, "write_private", side_effect=OSError), self.assertRaises(OSError): s.setup(PASS)
        self.assertEqual(s.state(), "no_vault"); s.setup(PASS); s.lock(); s.unlock(PASS); self.assertTrue((s.home / "keyring-pass").exists())

    def test_failures_are_plain_and_leave_nothing(self):
        s = self.ready()
        for steer, code in (({"error": "license is required"}, "not_owned"), ({"error": "auth code is required"}, "needs_login"),
                            ({"error": "weird"}, "failed"), ({"mismatch": True}, "model_mismatch"), ({"leak": "me@example.com"}, "account_data_found")):
            self.steer(**steer); job = self.finish(s, s.fetch("a.b", None, False))
            self.assertEqual(job["error"]["code"], code); self.assertNotIn("SECRET", json.dumps(job["error"])); self.assertEqual(list(s.work.iterdir()), [])

    def test_lock_stops_a_running_job(self):
        s = self.ready(); self.steer(hang=True); job = s.fetch("a.b", None, False)
        with self.assertRaises(ToolError): s.fetch("a.b", None, False)
        time.sleep(0.5); s.lock(); self.assertEqual(job["error"]["code"], "cancelled"); self.assertEqual(s.state(), "locked")

    def test_versions(self):
        s = self.ready()
        def page(before=None):
            for _ in range(200):
                r = s.versions("a.b", before)
                if not r["loading"]: return r
                time.sleep(0.05)
        r = page(); self.assertEqual([v["id"] for v in r["versions"]], [str(i) for i in range(20, 12, -1)]); self.assertEqual(r["next"], "13")
        self.assertEqual(r["versions"][0], {"id": "20", "version": "1.20", "date": "2026-01-02"})
        self.assertEqual(page("13")["next"], "5"); self.assertIsNone(page("5")["next"])

    def test_leftovers_are_removed_at_start(self):
        s = self.ready(); (s.work / "x").mkdir(); (s.work / "x/encrypted.ipa").write_text("x"); (s.home / "loose").write_text("x")
        s = Service(self.data, self.run_dir); self.assertEqual(list(s.work.iterdir()) + list(s.home.iterdir()), [])


class ApiTests(Base):
    def test_api(self):
        with self.assertRaises(SystemExit): make_app(None, "short")
        s = self.ready(); c = TestClient(make_app(s, TOKEN)); ok = {"Authorization": "Bearer " + TOKEN}
        self.assertEqual(c.get("/healthz").json(), {"ok": True})
        for h in ({}, {"Authorization": "Bearer nope"}, {"Authorization": TOKEN}):
            for m, u in (("GET", "/status"), ("POST", "/unlock"), ("POST", "/passphrase"), ("GET", "/versions?bundle_id=a.b"), ("POST", "/fetch"), ("GET", "/jobs/x"), ("GET", "/jobs/x/ipa"), ("DELETE", "/jobs/x")):
                self.assertEqual(c.request(m, u, headers=h).status_code, 401, u)
        for body in ({"bundle_id": "--purchase"}, {"bundle_id": "a b"}, {"bundle_id": "a.b\n"}, {"bundle_id": "a.b", "version_id": "1;2"}, {}):
            self.assertEqual(c.post("/fetch", json=body, headers=ok).status_code, 422, body)
        self.assertEqual(c.get("/status", headers=ok).json(), {"state": "ready", "busy": False, "mac_changed": False})
        j = c.post("/fetch", json={"bundle_id": "a.b"}, headers=ok); self.assertEqual(j.status_code, 202)
        self.finish(s, s.job); u = "/jobs/" + j.json()["id"]
        self.assertEqual(c.get(u, headers=ok).json()["state"], "ready"); self.assertEqual(c.get(u + "/ipa", headers=ok).content[:2], b"PK")
        c.delete(u, headers=ok); self.assertEqual(c.get(u, headers=ok).status_code, 404); self.assertEqual(list(s.work.iterdir()), [])
        s.lock(); self.assertEqual(c.post("/fetch", json={"bundle_id": "a.b"}, headers=ok).status_code, 423)

    def test_unlock(self):
        s = self.ready(); s.lock(); c = TestClient(make_app(s, TOKEN), headers={"Authorization": "Bearer " + TOKEN})
        go = lambda p: c.post("/unlock", json={"passphrase": p})
        for bad in ("", "x" * 1025, 5, None): self.assertEqual(go(bad).status_code, 422)
        r = c.post("/unlock", content=b'{"passphrase": "hush\\ud800"}', headers={"Content-Type": "application/json"})
        self.assertEqual(r.status_code, 422); self.assertNotIn("hush", r.text)
        with mock.patch.object(s, "unlock", side_effect=RuntimeError(PASS)), self.assertLogs("appstore", "ERROR") as logs: r = go(PASS)
        self.assertEqual(r.json()["error"]["code"], "failed"); self.assertNotIn(PASS, r.text + "".join(logs.output))
        with s.slot: self.assertEqual((go(PASS).status_code, go(PASS).json()["error"]["code"]), (409, "busy"))
        for _ in range(5): r = go("nope nope nope"); self.assertEqual(r.status_code, 409); self.assertEqual(r.json()["error"]["code"], "wrong_passphrase"); self.assertNotIn("nope", r.text)
        self.assertEqual(go(PASS).json()["error"]["code"], "too_many_tries"); self.assertEqual(s.state(), "locked")
        s.retry_at = 0; self.assertEqual(go(PASS).json()["state"], "ready"); self.assertEqual(go(PASS).status_code, 200)


    def test_change_passphrase(self):
        s = self.ready(); s.lock(); c = TestClient(make_app(s, TOKEN), headers={"Authorization": "Bearer " + TOKEN})
        go = lambda o, n: c.post("/passphrase", json={"old": o, "new": n}); new = "another long passphrase"
        for o, n in (("", new), (PASS, ""), (PASS, "x" * 1025), (5, new), (PASS, None)):
            r = go(o, n); self.assertEqual(r.status_code, 422); self.assertNotIn(PASS, r.text)
        for o, n, code in ((PASS, "short", "too_short"), ("nope nope nope", new, "wrong_passphrase")):
            r = go(o, n); self.assertEqual((r.status_code, r.json()["error"]["code"]), (409, code)); self.assertNotIn(o, r.text)
        with mock.patch.object(s, "change_passphrase", side_effect=RuntimeError(PASS)), self.assertLogs("appstore", "ERROR") as logs: r = go(PASS, new)
        self.assertNotIn(PASS, r.text + "".join(logs.output))
        self.assertEqual(go(PASS, new).json()["state"], "locked")
        s.unlock(new); self.assertEqual(s.state(), "ready")


class ConsoleTests(Base):
    """The real `appstore` commands on a real terminal."""
    def cli(self, cmd, *answers):
        pid, fd = pty.fork()
        if pid == 0:
            os.chdir(HERE.parents[1]); os.environ["RUN_DIR"] = str(self.run_dir)
            os.execv(sys.executable, [sys.executable, "-m", "appstore.cli", cmd])
        out, answers = b"", list(answers)
        while True:
            try: d = os.read(fd, 4096)
            except OSError: d = b""
            if not d: break
            out += d
            if answers and answers[0][0].encode() in out.split(b"\x00")[-1]:
                time.sleep(0.2); os.write(fd, answers.pop(0)[1].encode() + b"\r"); out += b"\x00"
        os.waitpid(pid, 0); os.close(fd)
        return out.decode().replace("\x00", "")

    def test_setup_login_unlock(self):
        s = Service(self.data, self.run_dir); srv = serve_console(s, self.run_dir / "console.sock"); self.addCleanup(srv.server_close); self.addCleanup(srv.shutdown)
        self.assertIn("ready and unlocked", self.cli("setup", ("Passphrase: ", PASS), ("Again: ", PASS)))
        s.import_model(f"{USER}:00000005".encode())
        out = self.cli("login", ("Apple ID: ", "me@example.com"), ("password: ", "wrong")); self.assertIn("Not signed in", out)
        out = self.cli("login", ("Apple ID: ", "me@example.com"), ("password: ", "right"))
        self.assertIn("Signed in.", out); self.assertNotIn("enter passphrase", out); self.assertLess(out.count("*"), 10)
        self.assertEqual(s.state(), "ready"); self.assertIn("Locked.", self.cli("lock"))
        self.assertIn("Wrong passphrase", self.cli("unlock", ("Passphrase: ", "not this one!!")))
        out = self.cli("unlock", ("Passphrase: ", PASS)); self.assertIn("Unlocked and ready", out); self.assertNotIn(PASS, out)
        self.assertIn("Nothing was changed", self.cli("passphrase", ("Current passphrase: ", PASS), ("New passphrase: ", "a new long one"), ("Again: ", "another one")))
        out = self.cli("passphrase", ("Current passphrase: ", PASS), ("New passphrase: ", "a new long one"), ("Again: ", "a new long one"))
        self.assertIn("Changed.", out); self.assertNotIn("a new long one", out); s.lock(); s.unlock("a new long one")
        self.assertIn("Nothing was deleted", self.cli("forget", ("go on: ", "no"))); self.assertIn("Deleted", self.cli("forget", ("go on: ", "DELETE")))
        self.assertEqual(s.state(), "no_vault")


if __name__ == "__main__":
    unittest.main()
