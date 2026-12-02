"""Create a fresh Vercel project directory with only the Cowgol service inputs."""

import argparse
import hashlib
from pathlib import Path
import re
import shutil
import tempfile


DEPLOY = Path(__file__).resolve().parent
REPO = DEPLOY.parents[1]
BUNDLE_NAME = "cowgol-wasm-runtime.tar.xz"
DIGEST_NAME = "cowgol-wasm-runtime.sha256"

# Import dependencies of the dedicated service and its shared request guard.
REPO_FILES = (
    "ack_build.py",
    "app.py",
    "arduino_build.py",
    "bundle_xz.py",
    "bw_arcade.py",
    "bw_micropython.py",
    "cowgol_build.py",
    "cowgol_wasm_build.py",
    "cowgol_wasm_bundle.py",
    "cowgol_wasm_service.py",
    "esp8266_image.py",
    "keil2ack.py",
    "keil2sdcc.py",
    "riscv_cc.py",
    "stc_disasm.py",
    "stc_pseudocode.py",
    "stc_symtab.py",
)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive", type=Path, help="Compiler and SDK runtime tar.xz")
    parser.add_argument("destination", type=Path, help="New deployment staging directory")
    parser.add_argument("--sha256", required=True, help="Expected archive digest")
    args = parser.parse_args()

    digest = args.sha256.lower()
    if not re.fullmatch(r"[a-f0-9]{64}", digest):
        parser.error("--sha256 must be a SHA-256 digest")
    if args.destination.exists() or args.destination.is_symlink():
        parser.error("the destination already exists")

    try:
        with tempfile.TemporaryDirectory(prefix=".cowgol-vercel-", dir=args.destination.parent) as temp:
            staging = Path(temp) / "project"
            staging.mkdir()
            bundle = staging / BUNDLE_NAME
            shutil.copyfile(args.archive, bundle)
            with bundle.open("rb") as stream:
                actual = hashlib.file_digest(stream, "sha256").hexdigest()
            if digest != actual:
                parser.error("the staged archive does not match --sha256")

            # Vercel discovers the dedicated app.py at the root. Keep the
            # shared board compiler module under compiler_runtime.
            modules = staging / "compiler_runtime"
            modules.mkdir()
            for name in REPO_FILES:
                shutil.copyfile(REPO / name, modules / name)
            for name in ("LICENSE", "requirements.txt"):
                shutil.copyfile(REPO / name, staging / name)
            shutil.copyfile(DEPLOY / "index.py", staging / "app.py")
            shutil.copyfile(DEPLOY / "vercel.json", staging / "vercel.json")
            (staging / DIGEST_NAME).write_text(digest + "\n", encoding="ascii")
            staging.rename(args.destination)
    except OSError as error:
        parser.exit(1, f"Could not stage Cowgol on Vercel: {error}\n")

    print(args.destination.resolve())


if __name__ == "__main__":
    main()
