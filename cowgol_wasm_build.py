"""Optional Cowgol application compiler for an operator-installed SDK and source tree."""

import base64
from dataclasses import dataclass
from functools import lru_cache
import os
from pathlib import Path
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile


SOURCE_COMMIT = "cd3a20cebc4872c85c71d78d320f0c012e2d08e0"
MAX_ARTIFACT_BYTES = 4 * 1024 * 1024
TIMEOUT = 25
TARGETS = {
    "wasm32-wasi": {
        "description": "Cowgol WASI console application",
        "format": "wasm", "family": "wasm", "profile": "wasi",
    },
    "wasm32-brickwright": {
        "description": "Cowgol WebAssembly application with Brickwright host imports",
        "format": "wasm", "family": "wasm", "profile": "brickwright",
    },
}


@dataclass(frozen=True)
class Toolchain:
    source: Path
    emcc: str
    sdk_version: str


@lru_cache(maxsize=4)
def _configured(source_path, compiler):
    if not source_path:
        return None
    source = Path(source_path).resolve()
    emcc = shutil.which(compiler)
    if not emcc or not (source / "scripts/compile-wasm.py").is_file():
        return None
    try:
        version = subprocess.run(["git", "-C", str(source), "rev-parse", "HEAD"],
                                 capture_output=True, check=True, text=True, timeout=2).stdout.strip()
        status = subprocess.run(["git", "-C", str(source), "status", "--porcelain", "--untracked-files=no"],
                                capture_output=True, check=True, text=True, timeout=2).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    if version != SOURCE_COMMIT or status:
        return None
    try:
        version = subprocess.run([emcc, "--version"], capture_output=True, check=True,
                                 text=True, timeout=5).stdout.splitlines()
    except (OSError, subprocess.SubprocessError):
        return None
    return Toolchain(source, emcc, version[0]) if version else None


def configured():
    return _configured(os.environ.get("COWGOL_WASM_SOURCE"), os.environ.get("COWGOL_WASM_EMCC", "emcc"))


def build(code, target, *, timeout=TIMEOUT):
    toolchain = configured()
    if toolchain is None:
        return {"success": False, "stage": "toolchain",
                "error": "Cowgol Wasm needs the pinned source checkout and an installed Emscripten SDK."}
    with tempfile.TemporaryDirectory(prefix="cowgol-wasm-") as directory:
        work = Path(directory).resolve()
        source, output = work / "main.cow", work / "program.wasm"
        source.write_text(code, encoding="utf-8")
        bootstrap = Path(os.environ["COWGOL_WASM_BUILD_DIR"]) if os.environ.get("COWGOL_WASM_BUILD_DIR") else work / "bootstrap"
        command = [sys.executable, str(toolchain.source / "scripts/compile-wasm.py"),
                   str(source), "--profile", TARGETS[target]["profile"], "-o", str(output),
                   "--emcc", shlex.quote(toolchain.emcc), "--build-dir", str(bootstrap)]
        try:
            with tempfile.TemporaryFile() as logs:
                with subprocess.Popen(command, cwd=work, stdin=subprocess.DEVNULL,
                                      stdout=logs, stderr=subprocess.STDOUT, start_new_session=True) as process:
                    try:
                        process.wait(timeout=timeout)
                    except subprocess.TimeoutExpired:
                        try:
                            os.killpg(process.pid, signal.SIGKILL)
                        except ProcessLookupError:
                            pass
                        process.wait()
                        return {"success": False, "stage": "timeout", "error": "Cowgol Wasm compilation timed out."}
                logs.seek(0)
                log = logs.read(65536).decode("utf-8", "replace")
                log = log.replace(str(work) + os.sep, "").replace(str(toolchain.source) + os.sep, "")
            if process.returncode:
                return {"success": False, "stage": "compile", "error": "Cowgol Wasm compilation failed.", "log": log}
            with output.open("rb") as artifact:
                binary = artifact.read(MAX_ARTIFACT_BYTES + 1)
        except OSError:
            return {"success": False, "stage": "compile", "error": "Cowgol Wasm compiler did not produce an artifact."}
    if not binary.startswith(b"\0asm\x01\0\0\0") or len(binary) > MAX_ARTIFACT_BYTES:
        return {"success": False, "stage": "artifact", "error": "Cowgol compiler produced an invalid Wasm artifact."}
    return {"success": True, "base64": base64.b64encode(binary).decode("ascii"),
            "filename": output.name, "bytes": len(binary), "log": log, "language": "cowgol",
            "target": target, "format": "wasm", "toolchain": f"cowgol-{target}",
            "compiler_commit": SOURCE_COMMIT, "compiler_version": toolchain.sdk_version, "artifact_kind": "executable"}


if __name__ == "__main__":
    # Build exactly the same profiles as a request, without spending its
    # deadline on a freshly installed SDK's system libraries or bootstrap.
    for target, code in (
        ("wasm32-wasi", r'include "cowgol.coh"; print("Cowgol WASI ready\n");'),
        ("wasm32-brickwright", 'include "cowgol.coh"; include "brickwright.coh"; bw_canvas_pixel(1, 1, 255);'),
    ):
        result = build(code, target, timeout=120)
        if not result["success"]:
            sys.exit(result.get("log") or result["error"])
        print(f"{target} compiler cache ready")
