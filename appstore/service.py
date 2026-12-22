"""The container's state: the vault, one slot for work, one fetched app at a time."""
import contextlib
import json
import logging
import re
import secrets
import shutil
import threading
import time
from pathlib import Path

from . import tools
from .check import CheckError, account_values, check
from .tools import MESSAGES, ToolError
from .vault import Vault, VaultError, empty, write_private

log = logging.getLogger("appstore")
PAGE = 8                    # versions per request; each new name takes seconds to look up
IDS_FRESH = 600             # seconds a version list is reused
KEEP = 30 * 60              # seconds a finished app waits to be collected
MIN_FREE = 2 << 30          # free space needed to start a download
MODEL_MAX = 1 << 20
TRIES, PAUSE = 5, 60        # wrong passphrases before a pause, and its length in seconds


def in_memory(folder: Path) -> bool:
    """Whether this folder is on tmpfs, so nothing unlocked can reach a disk."""
    best, kind = "", ""
    for line in Path("/proc/mounts").read_text().splitlines():
        _, mount, fs, *_ = line.split()
        if (str(folder) + "/").startswith(mount.rstrip("/") + "/") and len(mount) >= len(best):
            best, kind = mount, fs
    return kind in ("tmpfs", "ramfs")


def mac() -> str:
    for p in sorted(Path("/sys/class/net").glob("*/address")):
        if p.parent.name != "lo":
            return p.read_text().strip()
    return ""


class Service:
    def __init__(self, data: Path, run: Path, lock_after: float = 3600):
        self.lock_after, self.lock_at = lock_after, 0.0     # seconds open per unlock; 0 means no limit
        self.data, self.run, self.work = data, run, data / "work"
        self.home, self.login_home, self.backup = run / "vault", run / "login", run / "backup"
        for d in (self.work, self.home, self.login_home, self.backup):
            d.mkdir(mode=0o700, parents=True, exist_ok=True)
            empty(d)
        (data / "vault.tmp").unlink(missing_ok=True)
        self.vault = Vault(data / "vault.enc", self.home)
        self.slot = threading.Lock()
        self.cancel = threading.Event()
        self.loading = None         # the bundle ID whose versions are being looked up
        self.job = None
        self.job_lock = threading.RLock()   # held to replace, finish or clear the job
        self.ids: dict[str, tuple[float, list[str]]] = {}
        self.version_errors: dict[str, str] = {}
        self.names_path = data / "versions.json"
        try:
            self.names = json.loads(self.names_path.read_text())
        except (FileNotFoundError, ValueError):
            self.names = {}
        self.wrong, self.retry_at = 0, 0.0
        self.unclean = False        # something unlocked couldn't be deleted yet; auto_lock tries again

    # ---------------- vault ----------------

    def _meta(self) -> dict:
        try:
            return json.loads((self.home / "meta.json").read_text())
        except (FileNotFoundError, ValueError):
            return {}

    def _set_meta(self, **kw) -> None:
        write_private(self.home / "meta.json", json.dumps({**self._meta(), **kw}).encode())

    def _time_up(self) -> bool:
        return self.vault.unlocked and bool(self.lock_after) and time.monotonic() >= self.lock_at

    def state(self) -> str:
        if not self.vault.exists:
            return "no_vault"
        if not self.vault.unlocked or self._time_up():      # time's up: nothing new may start
            return "locked"
        if not (self.home / "model.bin").exists():
            return "needs_model"
        return "ready" if (self.home / ".ipatool" / "account").exists() else "needs_login"

    def status(self) -> dict:
        was = self._meta().get("mac") if self.vault.unlocked else None
        return {"state": self.state(), "busy": self.slot.locked() and not self.loading,
                "mac_changed": bool(was and was != mac())}

    def _take(self, wait: float = 0) -> None:
        if not self.slot.acquire(timeout=wait) if wait else not self.slot.acquire(blocking=False):
            raise ToolError("busy")
        self.cancel.clear()

    def _preempt(self) -> None:
        """Stop looking up version names if that's all that's going on, and take the slot."""
        if self.loading:
            self.cancel.set()
            self._take(15)
        else:
            self._take()

    def _need_unlocked(self) -> None:
        if not self.vault.unlocked or self._time_up():
            raise VaultError("The vault is locked. Run 'appstore unlock' first." if self.vault.exists
                             else "There's no vault yet. Run 'appstore setup' first.")

    def setup(self, passphrase: str) -> None:
        self._take()
        try:
            self._open(self.vault.create, passphrase, {"keyring-pass": secrets.token_hex(32).encode()})
        finally:
            self.slot.release()

    def _open(self, action, *args) -> None:
        self._only_memory()
        self._finish_cleaning()
        try:
            action(*args)
        except BaseException:       # it may have stopped halfway: auto_lock clears what's left
            self.unclean = not self.vault.unlocked      # before looking, which can fail too
            with contextlib.suppress(OSError):
                self.unclean = self.unclean and any(self.home.iterdir())
            raise
        self.lock_at = time.monotonic() + self.lock_after

    def _only_memory(self) -> None:
        if not in_memory(self.home):
            raise VaultError("/run/appstore isn't a tmpfs mount, so the vault stays locked. Check the container's extra parameters.", "not_in_memory")

    def unlock(self, passphrase: str) -> None:
        self._take()
        try:
            if self.vault.unlocked and not self._time_up():
                return              # and no extra time: the passphrase wasn't checked
            self._open(self._try, self.vault.unlock, passphrase)
        finally:
            self.slot.release()

    def change_passphrase(self, old: str, new: str) -> None:
        """Locked stays locked, and unlocked stays unlocked for as long as it had left."""
        self._preempt()
        try:
            self._try(self.vault.change, old, new)
        finally:
            self.slot.release()

    def _try(self, action, *passphrases: str) -> None:
        """Do something that needs the passphrase, slowing down wrong ones."""
        if time.monotonic() < self.retry_at:
            raise VaultError("Too many wrong tries. Wait a minute and try again.", "too_many_tries")
        try:
            action(*passphrases)
            self.wrong = 0
        except VaultError as e:
            if e.code == "wrong_passphrase":
                self.wrong += 1
                if self.wrong >= TRIES:
                    self.wrong, self.retry_at = 0, time.monotonic() + PAUSE
            raise

    def lock(self) -> None:
        self.cancel.set()      # stops a running job, which lets go of the slot
        self._take(30)
        try:
            self._wipe(self.vault.lock)
        finally:
            self.slot.release()

    def auto_lock(self) -> None:
        """Lock once the time is up, after any running or uncollected download.
        Also finishes a clean-up that failed earlier."""
        due = lambda: self._time_up() or self.unclean
        if not due() or not self.slot.acquire(blocking=False):
            return
        try:
            if due() and not (self.job and self.job["state"] == "ready"):
                self._wipe(self.vault.lock, keep_failure=True)
        except VaultError as e:
            log.error("%s", e)
        finally:
            self.slot.release()

    def forget(self) -> None:
        self.cancel.set()
        self._take(30)
        try:
            self._wipe(self.vault.forget)
        finally:
            self.slot.release()

    def _finish_cleaning(self) -> None:
        """Before opening the vault: nothing may be left that a later clean-up would still be after."""
        if self.unclean:
            self._wipe(self.vault.lock, keep_failure=True)

    def _wipe(self, close, keep_failure: bool = False) -> None:
        """Close the vault and clear every folder a secret or an app could be left in."""
        with self.job_lock:
            if not (keep_failure and self.job and self.job["state"] == "failed"):   # Sidestash may still ask why
                self.job = None
        failed = False
        for step in (close, *(lambda d=d: empty(d) for d in (self.login_home, self.backup, self.work))):
            try:
                step()
            except OSError as e:
                log.error("couldn't clear everything (%s)", type(e).__name__)
                failed = True
        self.unclean = failed
        if failed and close == self.vault.forget and self.vault.exists:
            raise VaultError("The vault is closed, but its file couldn't be deleted. Check the data folder's permissions, then run 'appstore forget' again.")
        if failed:
            raise VaultError("The vault is closed, but some unlocked files couldn't be deleted. Restart the container to clear them.")

    def import_model(self, data: bytes) -> None:
        self._preempt()
        try:
            self._need_unlocked()
            if not 0 < len(data) <= MODEL_MAX:
                raise VaultError("That doesn't look like an UnfairPlay file.")
            new = self.home / "model.new"
            try:
                write_private(new, data)
                user = tools.model_user(new, self.home)
                if not user:
                    raise VaultError("That doesn't look like an UnfairPlay file.")
                signed_in = self._meta().get("login_user")
                if signed_in and signed_in != user:
                    raise VaultError("This UnfairPlay file is for a different Apple account than the one signed in here. Nothing was changed.")
                new.replace(self.home / "model.bin")
            finally:
                new.unlink(missing_ok=True)
            self._set_meta(model_user=user)
            self.vault.save()
        finally:
            self.slot.release()

    # Login runs in the console's process, on the user's terminal. It works on a copy,
    # so a failed or abandoned login leaves the saved session as it was.

    def login_begin(self) -> str:
        self._preempt()
        try:
            self._need_unlocked()
            empty(self.login_home)
            shutil.copy2(self.home / "keyring-pass", self.login_home)
            if (self.home / ".ipatool").is_dir():
                shutil.copytree(self.home / ".ipatool", self.login_home / ".ipatool",
                                ignore=shutil.ignore_patterns("cookies", "account"))
            return str(self.login_home)
        except BaseException:
            try:
                empty(self.login_home)
            finally:
                self.slot.release()
            raise

    def login_end(self, ok: bool) -> str:
        """Returns a warning to show, if any."""
        try:
            fresh = self.login_home / ".ipatool"
            if not ok or not (fresh / "account").exists():
                return ""
            if not self._whole(fresh, self.home / ".ipatool"):
                raise VaultError("The sign-in wasn't saved properly, so the earlier one was kept. Try again.")
            user = tools.login_user(self.login_home)
            shutil.rmtree(self.home / ".ipatool", ignore_errors=True)
            shutil.copytree(fresh, self.home / ".ipatool")
            self._set_meta(login_user=user, mac=mac())
            self.ids.clear()
            self.vault.save()
            model = self._meta().get("model_user")
            if model and user and model != user:
                return "This isn't the account your UnfairPlay file was made with. Import one made with this account."
            return ""
        finally:
            try:
                empty(self.login_home)
            finally:
                self.slot.release()

    # ---------------- the App Store ----------------

    def _need_ready(self) -> None:
        state = self.state()
        if state != "ready":
            raise ToolError("locked" if state in ("no_vault", "locked") else state)

    def _ipatool(self, args: list[str], timeout: float) -> dict:
        """ipatool may refresh the session as it runs. A refresh is only kept if the command
        worked and left a whole session; otherwise the one from before is put back."""
        live, old = self.home / ".ipatool", self.backup / ".ipatool"
        empty(self.backup)
        try:
            shutil.copytree(live, old)
        except BaseException:
            shutil.rmtree(old, ignore_errors=True)
            raise
        try:
            if self._time_up():     # checked last, so nothing starts once the vault counts as locked
                raise ToolError("locked")
            result = tools.ipatool(args, self.home, timeout, self.cancel)
            if not self._whole(live, old):
                raise ToolError("failed")
        except BaseException:
            shutil.rmtree(live, ignore_errors=True)
            old.replace(live)
            raise
        empty(self.backup)
        try:
            self.vault.save()
        except (OSError, VaultError) as e:
            log.warning("couldn't save the refreshed session (%s)", type(e).__name__)
        return result

    @staticmethod
    def _whole(live: Path, old: Path) -> bool:
        """Whether neither file was cut short, going by the shape each had before."""
        read = lambda p: p.read_bytes().strip() if p.is_file() else b""

        def sealed(data: bytes) -> bool:   # five parts, the last a 16-byte checksum (compact JWE)
            parts = data.split(b".")
            return len(parts) == 5 and len(parts[4]) == 22

        def readable(data: bytes) -> bool:
            try:
                json.loads(data)
                return True
            except ValueError:
                return False

        for name, shape in (("account", sealed), ("cookies", readable)):
            new, before = read(live / name), read(old / name)
            if (before and not new) or (shape(before) and not shape(new)):
                return False
        return True

    def versions(self, bundle: str, before: str | None) -> dict:
        """What's known so far of one page, newest first. Looks up the rest in the background."""
        self._need_ready()
        if code := self.version_errors.pop(bundle, None):
            raise ToolError(code)
        when, ids = self.ids.get(bundle, (0.0, []))
        fresh = bool(ids) and (before is not None or time.monotonic() - when < IDS_FRESH)
        start = ids.index(before) + 1 if before in ids else 0
        page = ids[start:start + PAGE] if fresh else []
        known = self.names.get(bundle, {})
        missing = not fresh or any(i not in known for i in page)
        if missing and self.loading != bundle:
            self._take()
            self.loading = bundle
            try:
                self._need_ready()
                threading.Thread(target=self._load, args=(bundle, None if not fresh else page), daemon=True).start()
            except BaseException:
                self.loading = None
                self.slot.release()
                raise
        return {"loading": missing, "versions": [{"id": i, **known[i]} for i in page if i in known],
                "next": page[-1] if page and start + PAGE < len(ids) else None}

    def _load(self, bundle: str, page: list[str] | None) -> None:
        try:
            if page is None:
                r = self._ipatool(["list-versions", "-b", bundle], 180)
                ids = [str(i) for i in r.get("externalVersionIdentifiers") or [] if re.fullmatch(r"\d{1,20}", str(i))]
                if not ids:
                    raise ToolError("apple_changed")
                page = ids[::-1][:PAGE]
                self.ids[bundle] = (time.monotonic(), ids[::-1])
            for i in page:
                if i in self.names.get(bundle, {}):
                    continue
                r = self._ipatool(["get-version-metadata", "-b", bundle, "--external-version-id", i], 180)
                self.names = {**self.names, bundle: {**self.names.get(bundle, {}), i: {
                    "version": str(r.get("displayVersion", ""))[:40], "date": str(r.get("releaseDate", ""))[:10]}}}
            tmp = self.names_path.with_suffix(".tmp")
            tmp.write_text(json.dumps(self.names))
            tmp.replace(self.names_path)
        except ToolError as e:
            if e.code not in ("cancelled", "locked"):
                self.version_errors[bundle] = e.code
        except Exception as e:
            log.error("version lookup failed (%s)", type(e).__name__)
            self.version_errors[bundle] = "failed"
        finally:
            self.loading = None
            self.slot.release()

    def fetch(self, bundle: str, version: str | None, acquire: bool) -> dict:
        self._need_ready()
        self._preempt()
        try:
            self._need_ready()
            self._drop_job()
            try:
                empty(self.work)   # anything an earlier clean-up couldn't delete
            except OSError as e:
                log.warning("couldn't delete an old download (%s)", type(e).__name__)
            meta = self._meta()
            if meta.get("login_user") and meta.get("model_user") and meta["login_user"] != meta["model_user"]:
                raise ToolError("model_mismatch")
            if shutil.disk_usage(self.work).free < MIN_FREE:
                raise ToolError("no_space")
            job = {"id": secrets.token_hex(12), "bundle_id": bundle, "version": "", "state": "downloading", "error": None}
            (self.work / job["id"]).mkdir(mode=0o700)
            self.job = job
            try:
                threading.Thread(target=self._fetch, args=(job, version, acquire), daemon=True).start()
            except BaseException:
                self._drop_job()
                raise
        except BaseException:
            self.slot.release()
            raise
        return job

    def _fetch(self, job: dict, version: str | None, acquire: bool) -> None:
        folder = self.work / job["id"]
        src, out = folder / "encrypted.ipa", folder / "app.ipa"
        code = None
        try:
            args = ["download", "-b", job["bundle_id"], "-o", str(src)]
            if version:
                args += ["--external-version-id", version]
            if acquire:
                args.append("--purchase")   # ipatool refuses this for apps with a price
            self._ipatool(args, 45 * 60)
            if not src.is_file():
                raise ToolError("apple_changed")
            job["state"] = "decrypting"
            if shutil.disk_usage(self.work).free < src.stat().st_size * 1.2:
                raise ToolError("no_space")
            tools.decrypt(src, out, self.home, self.cancel)
            job["state"] = "checking"
            check(out, account_values(src))
            src.unlink()
        except ToolError as e:
            code = e.code
        except CheckError as e:
            log.error("the decrypted app failed its check: %s", e)   # fixed wording, no account data
            code = "account_data_found"
        except Exception as e:
            log.error("fetch failed (%s)", type(e).__name__)
            code = "no_space" if getattr(e, "errno", None) == 28 else "failed"
        finally:
            try:
                with self.job_lock:   # a cancel lands either before this or on a finished job
                    if not code and self.cancel.is_set():
                        code = "cancelled"
                    if code:
                        shutil.rmtree(folder, ignore_errors=True)
                        job.update(state="failed", error={"code": code, "message": MESSAGES[code]})
                    else:
                        job.update(state="ready", expires=time.monotonic() + KEEP)
            finally:
                self.slot.release()

    def find(self, job_id: str) -> dict | None:
        job = self.job
        return job if job and secrets.compare_digest(job["id"], job_id) else None

    def file(self, job_id: str) -> Path | None:
        job = self.find(job_id)
        return self.work / job["id"] / "app.ipa" if job and job["state"] == "ready" else None

    def remove(self, job_id: str) -> bool:
        with self.job_lock:
            job = self.find(job_id)
            if not job:
                return False
            if job["state"] in ("ready", "failed"):
                self._drop_job()
            else:
                self.cancel.set()
            return True

    def _drop_job(self) -> None:
        """Forget the current job and delete its folder, and only its folder."""
        with self.job_lock:
            job, self.job = self.job, None
            if job:
                shutil.rmtree(self.work / job["id"], ignore_errors=True)

    def expire(self) -> None:
        with self.job_lock:
            job = self.job
            if job and job["state"] == "ready" and time.monotonic() > job["expires"]:
                self._drop_job()
