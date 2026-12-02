"""Stage a pinned, relocatable Cowgol SDK on a read-only deployment."""

import hashlib
import hmac
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import tarfile
from tempfile import TemporaryDirectory


MAX_EXPANDED_BYTES = 500 * 1024 * 1024


def unpack_bundle(archive, digest, destination):
    if not re.fullmatch(r"[0-9a-f]{64}", digest):
        raise ValueError("Invalid Cowgol SDK checksum")
    with open(archive, "rb") as stream:
        checksum = hashlib.sha256()
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            checksum.update(chunk)
        if not hmac.compare_digest(checksum.hexdigest(), digest):
            raise ValueError("Cowgol SDK checksum mismatch")
        stream.seek(0)
        expanded_bytes = 0
        with tarfile.open(fileobj=stream, mode="r|xz") as bundle:
            for entry in bundle:
                relative = PurePosixPath(entry.name)
                if relative.is_absolute() or ".." in relative.parts:
                    raise ValueError("Unsafe path in Cowgol SDK bundle")
                path = destination / relative
                if entry.isdir():
                    path.mkdir(parents=True, exist_ok=True)
                    continue
                if not entry.isreg():
                    raise ValueError("Unsupported file in Cowgol SDK bundle")
                expanded_bytes += entry.size
                if expanded_bytes > MAX_EXPANDED_BYTES:
                    raise ValueError("Cowgol SDK bundle exceeds its expanded size limit")
                path.parent.mkdir(parents=True, exist_ok=True)
                with bundle.extractfile(entry) as source, path.open("xb") as output:
                    shutil.copyfileobj(source, output)
                path.chmod(0o600 | (entry.mode & 0o100))


def stage_bundle(archive, digest, source_commit):
    directory = TemporaryDirectory(prefix="cowgol-sdk-")
    root = Path(directory.name)
    try:
        unpack_bundle(archive, digest, root)
        if (root / "source-commit").read_text(encoding="ascii").strip() != source_commit:
            raise ValueError("Cowgol SDK source revision mismatch")
        if not ((root / "cowgol/scripts/compile-wasm.py").is_file()
                and (root / "bootstrap").is_dir() and os.access(root / "emcc", os.X_OK)):
            raise ValueError("Incomplete Cowgol SDK bundle")
    except BaseException:
        directory.cleanup()
        raise
    return directory
