"""The one encrypted file that holds the Apple login and the UnfairPlay model.

vault.enc = header (magic, version, salt, nonce) + AES-256-GCM(tar of the state folder).
The key comes from the passphrase through scrypt and exists only in memory.
Unlocked, the contents live in a memory-backed folder, never on disk.
"""
import io
import os
import shutil
import tarfile
from pathlib import Path

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.scrypt import Scrypt

MAGIC = b"SSVAULT\x01"
SALT, NONCE = 16, 12
HEADER = len(MAGIC) + SALT + NONCE
MAX_SIZE = 32 << 20
MIN_PASSPHRASE = 12


class VaultError(Exception):
    def __init__(self, message: str, code: str = "vault"):
        self.code = code        # what Sidestash gets instead of the message
        super().__init__(message)


def derive(passphrase: str, salt: bytes) -> bytes:
    return Scrypt(salt=salt, length=32, n=2**17, r=8, p=1).derive(passphrase.encode())


def pack(folder: Path) -> bytes:
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w") as t:
        for p in sorted(folder.rglob("*")):
            if p.is_symlink() or not (p.is_file() or p.is_dir()):
                continue
            t.add(p, arcname=str(p.relative_to(folder)), recursive=False)
    return out.getvalue()


def unpack(data: bytes, folder: Path) -> None:
    with tarfile.open(fileobj=io.BytesIO(data)) as t:
        for m in t.getmembers():
            path = Path(m.name)
            if path.is_absolute() or ".." in path.parts or not (m.isreg() or m.isdir()):
                raise VaultError("The vault holds something unexpected, so it wasn't opened.")
            target = folder / path
            if m.isdir():
                target.mkdir(mode=0o700, parents=True, exist_ok=True)
            else:
                target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                write_private(target, t.extractfile(m).read())


def write_private(path: Path, data: bytes) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with open(fd, "wb") as f:
        f.write(data)


def empty(folder: Path) -> None:
    """Delete what's inside. One stubborn file doesn't save the others, but is reported."""
    error = None
    for p in list(folder.iterdir()) if folder.is_dir() else ():
        try:
            shutil.rmtree(p) if p.is_dir() and not p.is_symlink() else p.unlink()
        except OSError as e:
            error = e
    if error:
        raise error


class Vault:
    """`path` is the encrypted file, `folder` the memory-backed place it's unpacked to."""

    def __init__(self, path: Path, folder: Path):
        self.path, self.folder = path, folder
        self._key = self._salt = None

    @property
    def exists(self) -> bool:
        return self.path.exists()

    @property
    def unlocked(self) -> bool:
        return self._key is not None

    def create(self, passphrase: str, files: dict[str, bytes]) -> None:
        """Make the vault with these files already in it, so there's never a half-made one."""
        if self.exists:
            raise VaultError("There's already a vault. Use 'forget' first if you want to start again.")
        if len(passphrase) < MIN_PASSPHRASE:
            raise VaultError(f"Use a passphrase of at least {MIN_PASSPHRASE} characters.")
        empty(self.folder)
        salt = os.urandom(SALT)
        self._key, self._salt = derive(passphrase, salt), salt
        try:
            for name, data in files.items():
                write_private(self.folder / name, data)
            self.save()
        except BaseException:
            self.lock()
            raise

    def _open(self, passphrase: str) -> tuple[bytes, bytes, bytes]:
        """What's in the file, with its key and salt. Changes nothing."""
        try:
            if self.path.stat().st_size > MAX_SIZE:
                raise VaultError("The vault file is damaged.")
            blob = self.path.read_bytes()
        except FileNotFoundError:
            raise VaultError("There's no vault yet. Run 'appstore setup' first.", "no_vault") from None
        wrong = VaultError("Wrong passphrase, or the vault file is damaged.", "wrong_passphrase")
        if len(blob) <= HEADER or not blob.startswith(MAGIC):
            raise wrong
        header, body = blob[:HEADER], blob[HEADER:]
        salt, nonce = header[len(MAGIC):-NONCE], header[-NONCE:]
        key = derive(passphrase, salt)
        try:
            data = AESGCM(key).decrypt(nonce, body, header)
        except InvalidTag:
            raise wrong from None
        return data, key, salt

    def unlock(self, passphrase: str) -> None:
        data, key, salt = self._open(passphrase)
        self._key = self._salt = None      # if this fails, what's in the folder must never be saved
        empty(self.folder)
        try:
            unpack(data, self.folder)
        except BaseException:
            empty(self.folder)
            raise
        self._key, self._salt = key, salt

    def change(self, old: str, new: str) -> None:
        """Make `new` the passphrase. A locked vault stays locked, and nothing is unpacked.
        It re-encrypts what the file holds, never the open copy, which could be incomplete.
        Fine if `new` opens it already: an earlier change worked, but its answer got lost."""
        if len(new) < MIN_PASSPHRASE:
            raise VaultError(f"Use a passphrase of at least {MIN_PASSPHRASE} characters.", "too_short")
        try:
            data, _, _ = self._open(old)
        except VaultError as e:
            if e.code != "wrong_passphrase":
                raise
            self._open(new)
            return
        salt = os.urandom(SALT)
        self._write(data, derive(new, salt), salt)

    def save(self) -> None:
        if not self.unlocked:
            raise VaultError("The vault is locked.")
        self._write(pack(self.folder), self._key, self._salt)

    def _write(self, data: bytes, key: bytes, salt: bytes) -> None:
        """Replace the file in one step, so an interrupted save leaves the old one whole."""
        nonce = os.urandom(NONCE)
        header = MAGIC + salt + nonce
        blob = header + AESGCM(key).encrypt(nonce, data, header)
        if len(blob) > MAX_SIZE:
            raise VaultError("The vault would be too big to save.")
        tmp = self.path.with_suffix(".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with open(fd, "wb") as f:
            f.write(blob)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, self.path)
        if self.unlocked:       # at once, or a later save would bring the old passphrase back
            self._key, self._salt = key, salt
        d = os.open(self.path.parent, os.O_RDONLY)
        try:
            os.fsync(d)
        finally:
            os.close(d)

    def lock(self) -> None:
        self._key = self._salt = None
        empty(self.folder)

    def forget(self) -> None:
        try:
            self.lock()
        finally:
            self.path.unlink(missing_ok=True)
            self.path.with_suffix(".tmp").unlink(missing_ok=True)
