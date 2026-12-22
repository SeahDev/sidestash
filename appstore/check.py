"""Make sure a decrypted IPA carries nothing of the Apple account, whatever the tool reported."""
import plistlib
import struct
import zipfile

ACCOUNT_KEYS = ("appleid", "username", "personid", "purchaserid", "dsid", "familyid", "accountinfo", "accountid")
CHUNK = 1 << 20


class CheckError(Exception):
    pass


class _Once(dict):
    """A plist may repeat a key, and a plain dict would hide all but the last one."""

    def __setitem__(self, key, value):
        if key in self:
            raise CheckError("repeated metadata entry")
        super().__setitem__(key, value)


def _walk(value, key=""):
    """Every value with the key it sits under, list items included."""
    if isinstance(value, dict):
        for k, v in value.items():
            yield str(k), v
            yield from _walk(v, str(k))
    elif isinstance(value, list):
        for v in value:
            yield key, v
            yield from _walk(v, key)


def _is_account_key(key: str) -> bool:
    k = key.lower().replace("-", "").replace("_", "")
    return any(k == a or k.endswith(a) for a in ACCOUNT_KEYS)


def _metadata(z: zipfile.ZipFile):
    for info in z.infolist():   # not by name: a zip can hold two files of one name
        if info.filename.lower().rsplit("/", 1)[-1] == "itunesmetadata.plist":
            try:
                yield plistlib.loads(z.read(info), dict_type=_Once)
            except CheckError:
                raise
            except Exception:
                raise CheckError("unreadable metadata") from None


def account_values(path) -> set[bytes]:
    """The account's email and IDs, as written into the downloaded (encrypted) IPA."""
    out = set()
    with zipfile.ZipFile(path) as z:
        for m in _metadata(z):
            for k, v in _walk(m):
                if _is_account_key(k) and isinstance(v, (str, int)) and not isinstance(v, bool) and len(str(v)) >= 5:
                    out.add(str(v).lower().encode())
    return out


def _patterns(account: set[bytes]) -> list[bytes]:
    """What to look for anywhere in the app: emails and long IDs, as plain text and UTF-16.
    Shorter IDs would turn up by chance, so those are only compared with metadata values."""
    found = [a for a in account if b"@" in a or (len(a) >= 9 and a.lstrip(b"+").isdigit())]
    return [a.decode().encode(enc) for a in found for enc in ("utf-8", "utf-16-le", "utf-16-be")]


def _encrypted(f, base: int) -> bool:
    """Whether the Mach-O image at this offset still has an encrypted part."""
    f.seek(base)
    head = f.read(32)
    if head[:4] not in (b"\xcf\xfa\xed\xfe", b"\xce\xfa\xed\xfe"):
        return False
    count, size = struct.unpack("<II", head[16:24])
    f.seek(base + (32 if head[0] == 0xCF else 28))
    cmds, o = f.read(size), 0
    for _ in range(count):
        if o + 8 > len(cmds):
            raise CheckError("unreadable executable")
        cmd, length = struct.unpack_from("<II", cmds, o)
        if cmd in (0x21, 0x2C) and struct.unpack_from("<I", cmds, o + 16)[0]:
            return True
        if length < 8:
            raise CheckError("unreadable executable")
        o += length
    return False


def _member_encrypted(z: zipfile.ZipFile, info: zipfile.ZipInfo) -> bool:
    with z.open(info) as f:
        magic = f.read(4)
        if magic in (b"\xcf\xfa\xed\xfe", b"\xce\xfa\xed\xfe"):
            return _encrypted(f, 0)
        if magic in (b"\xca\xfe\xba\xbe", b"\xca\xfe\xba\xbf"):
            wide = magic[3] == 0xBF
            n = struct.unpack(">I", f.read(4))[0]
            if n > 32:   # a Java class file, which starts the same way
                return False
            entries = f.read(n * (32 if wide else 20))
            offsets = [struct.unpack_from(">Q" if wide else ">I", entries, i * (32 if wide else 20) + 8)[0]
                       for i in range(n)]
            return any(_encrypted(f, o) for o in offsets)
    return False


def check(path, account: set[bytes]) -> None:
    """Raise CheckError unless the IPA is fully decrypted and free of account data."""
    patterns = _patterns(account)
    keep = max((len(p) for p in patterns), default=1) - 1

    def leaks(data: bytes) -> bool:
        data = data.lower()
        return any(p in data for p in patterns)

    try:
        with zipfile.ZipFile(path) as z:
            for info in z.infolist():
                if "sc_info" in info.filename.lower().split("/"):
                    raise CheckError("license files left")
                if leaks(info.filename.encode() + b"\0" + info.comment + b"\0" + info.extra):
                    raise CheckError("account data left")
            if leaks(z.comment):
                raise CheckError("account data left")
            for m in _metadata(z):
                for k, v in _walk(m):
                    raw = v if isinstance(v, bytes) else str(v).encode()
                    if _is_account_key(k) or k.lower().encode() in account or leaks(k.encode()) or raw.lower() in account or leaks(raw):
                        raise CheckError("account fields left")
            for info in z.infolist():   # folders too: an entry marked as one can still hold data
                if _member_encrypted(z, info):
                    raise CheckError("still encrypted")
                tail = b""
                with z.open(info) as f:   # reading to the end also checks the CRC
                    while chunk := f.read(CHUNK):
                        data = tail + chunk
                        if leaks(data):
                            raise CheckError("account data left")
                        tail = data[-keep:] if keep else b""
    except (zipfile.BadZipFile, struct.error, EOFError, NotImplementedError):
        raise CheckError("damaged file") from None
