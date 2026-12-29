"""The 1Password CLI (op): downloaded when it is needed, never part of the image.

op is closed source and the image is public, so the image cannot carry it. When
FW_OP_CONNECT_HOST is set, the launcher fetches this exact version on its first start
into <store>/op/<version>/op and checks it against the hashes below. Every later start
hashes the file again before it is offered to the core. Without that setting nothing
here runs.

The launcher runs as root and so owns the file and its directories (0755): the op user
can run it, and the uids that read web pages cannot change it. An op that is already on
PATH (a run from source on a desktop) is used as it is.
"""

import hashlib
import io
import os
import platform
import shutil
import stat
import time
import urllib.request
import zipfile
from collections.abc import Mapping
from pathlib import Path

from .secrets import connect_host
from .util import sha256_file

# Bump all three together. BINARY_SHA256 is the hash of `op` inside the archive.
VERSION = "2.43.0"
ZIP_SHA256 = "bf8618bc435d44f024459f31c7e6c55f7497dcc4f05caf0168c59edd1facc751"
BINARY_SHA256 = "146b8df0456c97298137edbb15cde30ab84f7aec8aac3ba18dfb0b23184b76a2"
URL = f"https://cache.agilebits.com/dist/1P/op2/pkg/v{VERSION}/op_linux_amd64_v{VERSION}.zip"
MAX_ZIP = 64 << 20  # the archive is 16 MB
TIMEOUT_S = 15  # for one read
DOWNLOAD_S = 120  # for all of it


def wanted(environ: Mapping[str, str]) -> bool:
    """Connect is on, there is no op yet, and this is the container: only root can run
    op as its own user, and the pinned build is for Linux x64."""
    return (
        connect_host(dict(environ)) is not None
        and os.geteuid() == 0
        and platform.machine() == "x86_64"
        and shutil.which("op", path=environ.get("PATH")) is None
    )


def folder(store: Path) -> Path:
    return store / "op" / VERSION


def installed(store: Path) -> bool:
    """The pinned op is in the store, unchanged."""
    path = folder(store) / "op"
    try:
        return stat.S_ISREG(path.lstat().st_mode) and sha256_file(path) == BINARY_SHA256
    except OSError:
        return False


def ensure(store: Path) -> bool:
    """Put the pinned op into the store. False when it was already there. Raises OSError
    or ValueError; nothing but a file with the right hash ever gets the name op."""
    dest = folder(store)
    for d in (dest.parent, dest):
        if d.is_symlink():
            raise OSError(f"{d} is a symlink; the store never follows links under it")
        d.mkdir(mode=0o755, parents=True, exist_ok=True)
        d.chmod(0o755)  # whatever the umask was, or an earlier hand did
    if installed(store):
        (dest / "op").chmod(0o755)
        return False
    binary = _unpack(_download())
    tmp = dest / f".op.tmp-{os.getpid()}"
    tmp.unlink(missing_ok=True)
    try:
        with tmp.open("xb") as f:
            f.write(binary)
            f.flush()
            os.fsync(f.fileno())
        tmp.chmod(0o755)
        os.replace(tmp, dest / "op")
    finally:
        tmp.unlink(missing_ok=True)
    return True


def _download() -> bytes:
    deadline = time.monotonic() + DOWNLOAD_S
    data = bytearray()
    with urllib.request.urlopen(URL, timeout=TIMEOUT_S) as reply:  # noqa: S310 - fixed https URL
        while chunk := reply.read1(1 << 20):
            data += chunk
            if len(data) > MAX_ZIP:
                raise ValueError("the op archive is larger than expected")
            if time.monotonic() > deadline:
                raise TimeoutError("the op download took too long")
    return bytes(data)


def _unpack(archive: bytes) -> bytes:
    if (got := hashlib.sha256(archive).hexdigest()) != ZIP_SHA256:
        raise ValueError(f"the op archive has sha256 {got}, not the pinned one")
    with zipfile.ZipFile(io.BytesIO(archive)) as z:
        binary = z.read("op")
    if (got := hashlib.sha256(binary).hexdigest()) != BINARY_SHA256:
        raise ValueError(f"op in the archive has sha256 {got}, not the pinned one")
    return binary
