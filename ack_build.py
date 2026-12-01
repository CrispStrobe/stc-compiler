"""ACK, the Amsterdam Compiler Kit, as an optional second toolchain for the
8051/STC targets (CrispStrobe/ack I51-PLAN M6.1).

A request opts in with `"toolchain": "ack"`; SDCC stays the default. ACK
compiles C, Pascal, Modula-2 and BASIC to native 8051 code for the same
parts. The response has the SDCC route's shape -- success, base64,
filename, bytes, errors[{line, message}], log -- plus `toolchain: "ack"`
and the image size.

The toolchain is the vendor/ack bundle: an ACK staging tree (bin/ack,
lib/ack, share/ack) with only the 8051/STC platforms, built from a pinned
CrispStrobe/ack commit by scripts/build-ack-bundle.sh, with
vendor/ack/manifest.json naming that commit. Like vendor/cowgol it is not
committed; deploying it is a separate step.
Without it every ACK request is refused with stage "toolchain". For tests,
STC_ACK_BUNDLE may point at another staging tree.

Requests never choose executable paths or flags: the language picks the
front end, the target picks the platform, and only -D defines and the
clock pass through.
"""

import base64
import json
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

import keil2ack

ROOT = Path(__file__).resolve().parent
TIMEOUT = 25
MAX_SOURCE_BYTES = 1_000_000

# target -> (ACK platform, flash bytes usable, description)
TARGETS = {
    "stc12c5a60s2": ("stc12", 61440, "STC12C5A60S2 (plat stc12)"),
    "stc12c5a16s2": ("stc12", 16384, "STC12C5A16S2 (plat stc12, 16 KB checked)"),
    "stc15f2k60s2": ("stc15", 61440, "STC15F2K60S2 (plat stc15)"),
    "stc15w408as": ("stc15w", 8185, "STC15W408AS (plat stc15w)"),
    "stc89c52rc": ("stc89", 8192, "STC89C52RC (plat stc89, 12T)"),
    "stc89c52": ("stc89", 8192, "STC89C52 (plat stc89, 12T)"),
    "mcs51": ("mcs51", 65536, "generic 8052 with 32 KB of external RAM (plat mcs51)"),
}
# language -> source file extension (ACK picks the front end by it)
LANGUAGES = {"c": "c", "pascal": "p", "modula2": "mod", "modula-2": "mod", "basic": "bas",
             "keil": "c", "c51": "c"}   # Keil C51: translated by keil2ack.py first
DEFINE_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
DEFINE_VALUE = re.compile(r"[A-Za-z0-9_.+-]*")
INCLUDE = re.compile(r'^[ \t]*#[ \t]*include[ \t]*"([^"]*)"', re.M)
ERROR = re.compile(r'^"[^"]*", line (\d+): (?:\(warning\) )?(.*)$', re.M)


def bundle_root():
    env = os.environ.get("STC_ACK_BUNDLE")
    return Path(env) if env else ROOT / "vendor/ack"


def bundle_status():
    root = bundle_root()
    ack = root / "bin/ack"
    manifest = {}
    if (root / "manifest.json").exists():
        manifest = json.loads((root / "manifest.json").read_text())
    platforms = sorted(p.name for p in (root / "lib/ack").iterdir()
                       if (p / "be").exists()) if (root / "lib/ack").exists() else []
    return {"available": ack.exists(), "source": manifest.get("source_repository"),
            "revision": manifest.get("revision"), "platforms": platforms,
            "targets": sorted(TARGETS), "languages": sorted(LANGUAGES)}


def _staged():
    """The bundle, copied to /tmp with the executable bits restored (the
    deployment directory may be read-only and drop them)."""
    root = bundle_root()
    stage = Path(tempfile.gettempdir()) / "ack-bundle"
    if os.environ.get("STC_ACK_BUNDLE"):
        return root
    if not (stage / "bin/ack").exists():
        shutil.copytree(root, stage, dirs_exist_ok=True)
        for p in stage.rglob("*"):
            if p.is_file() and (p.parent.name == "bin" or "lib/ack" in str(p)):
                p.chmod(0o755)
    return stage


def build_ack(req):
    target = TARGETS.get(req.target)
    if not target:
        return {"success": False, "stage": "target", "toolchain": "ack",
                "error": f"ACK has no target {req.target!r}; known: " + ", ".join(TARGETS)}
    lang = req.language.lower()
    if lang not in LANGUAGES:
        return {"success": False, "stage": "language", "toolchain": "ack",
                "error": f"ACK compiles c, keil, pascal, modula2 and basic, not {req.language!r}"}
    if len(req.code.encode("utf-8")) > MAX_SOURCE_BYTES:
        return {"success": False, "stage": "source", "error": "source too large"}
    if req.options:
        return {"success": False, "stage": "options", "toolchain": "ack",
                "error": "the ACK route takes no compiler options"}
    if req.format not in ("hex", "ihx", "bin"):
        return {"success": False, "stage": "format", "error": f"unknown format {req.format!r}"}
    if getattr(req, "disassemble", False) or getattr(req, "symbols", False):
        return {"success": False, "stage": "options", "toolchain": "ack",
                "error": "disassembly and debug symbols are not available on the ACK route yet"}
    for name in INCLUDE.findall(req.code):
        if "/" in name or "\\" in name or name.startswith("."):
            return {"success": False, "stage": "source", "toolchain": "ack",
                    "error": f'#include "{name}": only files of the workspace'}
    flags = []
    defs = dict(req.defines or {})
    if req.fosc and lang == "c":
        defs.setdefault("FOSC_HZ", f"{int(req.fosc)}UL")
    for name, value in defs.items():
        if not DEFINE_NAME.fullmatch(name) or (value is not None and
                                                not DEFINE_VALUE.fullmatch(str(value))):
            return {"success": False, "stage": "defines", "error": f"bad define {name!r}"}
        flags.append(f"-D{name}" if value is None else f"-D{name}={value}")

    root = bundle_root()
    if not (root / "bin/ack").exists():
        return {"success": False, "stage": "toolchain", "toolchain": "ack",
                "error": "the ACK toolchain is not deployed on this host "
                         "(no vendor/ack bundle; see scripts/build-ack-bundle.sh)"}
    plat, flash, _ = target
    stage = _staged()
    code, keil = req.code, None
    if lang in ("keil", "c51"):
        keil = translate_keil(req.code, plat, stage)
        code = keil.text
    stem = "main"
    src = f"{stem}.{LANGUAGES[lang]}"
    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp)
        (work / src).write_text(code)
        env = {"ACKDIR": str(stage), "PATH": "/usr/bin:/bin", "TMPDIR": str(work)}
        try:
            r = subprocess.run([str(stage / "bin/ack"), f"-m{plat}", "-O", *flags,
                                "-o", f"{stem}.ihx", src], cwd=work, env=env,
                               capture_output=True, text=True, timeout=TIMEOUT)
        except subprocess.TimeoutExpired:
            return {"success": False, "stage": "compile", "toolchain": "ack",
                    "error": f"ACK compile timed out after {TIMEOUT}s"}
        log = (r.stdout + r.stderr).replace(str(work) + "/", "").replace(str(stage), "<ack>")
        errors = [{"line": int(m.group(1)), "message": m.group(2).strip()}
                  for m in ERROR.finditer(log)]
        image_path = work / f"{stem}.ihx"
        if r.returncode != 0 or not image_path.exists():
            out = {"success": False, "stage": "compile", "toolchain": "ack",
                   "errors": errors, "log": log, **_keil_fields(keil)}
            if "the limit is" in log:
                out["error"] = "the program does not fit the part's flash"
            return out
        text = image_path.read_text()
    image = _image(text)
    size = max(image) + 1 if image else 0
    if size > flash:
        return {"success": False, "stage": "link", "toolchain": "ack",
                "error": f"the image is {size} bytes; {req.target} has {flash}",
                "log": log}
    if req.format == "bin":
        data = bytes(image.get(a, 0xFF) for a in range(size))
        name = f"{stem}.bin"
    else:
        data = text.encode()
        name = f"{stem}.{'ihx' if req.format == 'ihx' else 'hex'}"
    return {"success": True, "toolchain": "ack", "platform": plat, "language": lang,
            "filename": name, "base64": base64.b64encode(data).decode(),
            "bytes": len(data), "size": {"code": size, "flash": flash},
            "errors": errors, "log": log, **_keil_fields(keil)}


def translate_keil(code, plat, stage=None):
    """Keil C51 -> ACK C for platform plat, with the bit names of the
    bundle's own part header."""
    header = (stage or bundle_root()) / f"share/ack/{plat}/include/{plat}.h"
    bits = keil2ack.header_bits(header.read_text()) if header.exists() else set()
    return keil2ack.translate(code, plat, bits)


def _keil_fields(keil):
    """The SDCC route's Keil fields: the translated C and what changed."""
    if keil is None:
        return {}
    return {"c": keil.text, "translated": keil.changes or None,
            "unresolved": keil.unresolved or None, "warnings": keil.warnings or None}


def _image(text):
    out = {}
    for line in text.splitlines():
        line = line.strip()
        if line.startswith(":") and line[7:9] == "00":
            n, addr = int(line[1:3], 16), int(line[3:7], 16)
            for i in range(n):
                out[addr + i] = int(line[9 + 2 * i:11 + 2 * i], 16)
    return out
