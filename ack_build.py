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

BrickWright pseudocode (language "pseudocode") is transpiled by
stc_pseudocode exactly as on the SDCC route, and the generated C is then
rewritten for ACK (pseudocode_c_for_ack): its few SDCC keywords become the
Keil spelling and keil2ack does the rest. The DEVICE line picks the target.

Debug data (I51-PLAN M5.2): `disassemble` and `symbols` build with
`-Gline -NL` (line labels in the image; like SDCC's --debug this changes
the image, and the data is valid only for the image returned with it) and
run the ACK bundle's scripts/i51-debuginfo.py, which writes the listing
{asm, lineMap, format: "ack", v: 1} and an address map. stc_symtab turns
the map into the spec-004 symbol table. ACK's current allocator places
these scheduler statics in internal RAM, so the table records `iram`; the
loader must always use the emitted `space`, never an assumed xram address.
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
import stc_symtab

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
             "keil": "c", "c51": "c",   # Keil C51: translated by keil2ack.py first
             "pseudocode": "c", "pseudo": "c", "bw": "c"}   # via stc_pseudocode
PSEUDOCODE = ("pseudocode", "pseudo", "bw")
# SDCC keywords the pseudocode C back end can emit, and their Keil spelling;
# keil2ack turns the Keil spelling into ACK's convention. Anything else
# spelled __word is refused (SDCC_LEFT).
SDCC_TO_KEIL = [
    (re.compile(r"\)\s*__interrupt\s*\(\s*(\d+)\s*\)"), r") interrupt \1"),
    (re.compile(r"\b__sbit\s+__at\s*\(\s*(\w+)\s*\)\s*(\w+)\s*;"), r"sbit \2 = \1;"),
    (re.compile(r"\b__sfr\s+__at\s*\(\s*(\w+)\s*\)\s*(\w+)\s*;"), r"sfr \2 = \1;"),
    (re.compile(r"\b__code\b"), "code"),
]
SDCC_LEFT = re.compile(r"\b__(?:interrupt|using|code|data|idata|pdata|xdata|bit|sbit|sfr|sfr16"
                       r"|at|critical|naked|reentrant|banked|nonbanked|far|near)\b")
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
            "targets": sorted(TARGETS), "languages": sorted(LANGUAGES),
            # disassemble/symbols need the bundle's scripts/i51-debuginfo.py
            "debug": debuginfo_script() is not None}


def provenance():
    """Where the bundle that compiled an image came from."""
    status = bundle_status()
    return {"source": status["source"], "revision": status["revision"]}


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
    debug = bool(getattr(req, "disassemble", False) or getattr(req, "symbols", False))
    program = None
    if lang in PSEUDOCODE:
        import stc_pseudocode
        try:
            generated, program = stc_pseudocode.transpile(req.code)
        except stc_pseudocode.PseudocodeError as exc:
            return {"success": False, "stage": "transpile", "toolchain": "ack",
                    "error": str(exc), "line": exc.line}
        chip = program.target
        if chip.toolchain != "sdcc-mcs51" or chip.key not in TARGETS:
            return {"success": False, "stage": "target", "toolchain": "ack",
                    "error": f"{chip.display}: the ACK route builds pseudocode for "
                             + ", ".join(TARGETS), "c": generated}
        # As on the SDCC route, the DEVICE line picks the part and the
        # pseudocode's CLOCK is already in the C.
        target = TARGETS[chip.key]
        req = req.model_copy(update={"code": generated, "fosc": None, "target": chip.key})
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
    elif program is not None:
        try:
            code = pseudocode_c_for_ack(req.code, plat, stage)
        except ValueError as exc:
            return {"success": False, "stage": "translate", "toolchain": "ack",
                    "error": str(exc), "c": req.code}
    tool = debuginfo_script(stage) if debug else None
    if debug and tool is None:
        return {"success": False, "stage": "toolchain", "toolchain": "ack",
                "error": "this ACK bundle has no scripts/i51-debuginfo.py, so it cannot "
                         "produce a listing or symbols (rebuild it with "
                         "scripts/build-ack-bundle.sh)"}
    # -NL keeps the source file's name in xdata: keep it short.
    stem = "main"
    src = f"{stem}.{LANGUAGES[lang]}"
    debug_out = {}
    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp)
        (work / src).write_text(code)
        env = {"ACKDIR": str(stage), "PATH": "/usr/bin:/bin", "TMPDIR": str(work)}
        ack = [str(stage / "bin/ack"), f"-m{plat}"]
        if debug:
            # Link to a.out (the line labels and symbols live there), then
            # let the platform's own `cv` step turn that same file into HEX.
            steps = [[*ack, "-O", "-Gline", "-NL", *flags, "-c.out", "-o", f"{stem}.out", src],
                     [*ack, "-o", f"{stem}.ihx", f"{stem}.out"]]
        else:
            steps = [[*ack, "-O", *flags, "-o", f"{stem}.ihx", src]]
        log = ""
        try:
            for cmd in steps:
                r = subprocess.run(cmd, cwd=work, env=env,
                                   capture_output=True, text=True, timeout=TIMEOUT)
                log += r.stdout + r.stderr
                if r.returncode != 0:
                    break
        except subprocess.TimeoutExpired:
            return {"success": False, "stage": "compile", "toolchain": "ack",
                    "error": f"ACK compile timed out after {TIMEOUT}s"}
        log = log.replace(str(work) + "/", "").replace(str(stage), "<ack>")
        errors = [{"line": int(m.group(1)), "message": m.group(2).strip()}
                  for m in ERROR.finditer(log)]
        image_path = work / f"{stem}.ihx"
        if r.returncode != 0 or not image_path.exists():
            out = {"success": False, "stage": "compile", "toolchain": "ack",
                   "errors": errors, "log": log, **_keil_fields(keil)}
            if program is not None:
                out["c"] = code
            if "the limit is" in log:
                out["error"] = "the program does not fit the part's flash"
            return out
        text = image_path.read_text()
        if debug:
            debug_out = _debuginfo(req, tool, stage, work, stem, src, code, program)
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
    return {"success": True, "toolchain": "ack", "provenance": provenance(),
            "platform": plat, "language": lang,
            "filename": name, "base64": base64.b64encode(data).decode(),
            "bytes": len(data), "size": {"code": size, "flash": flash},
            "errors": errors, "log": log, **_keil_fields(keil),
            **({"c": code} if program is not None else {}), **debug_out}


def pseudocode_c_for_ack(c_text, plat, stage=None):
    """The pseudocode C back end's output (SDCC dialect) as ACK C.

    The back end emits a closed, small set of SDCC keywords (an
    `__interrupt(n)` handler, `const __code` tables, and `__sbit`/`__sfr
    __at` supplements on the STC15). Each has a Keil spelling, and keil2ack
    -- the tested Keil-to-ACK translator -- already does everything else
    the generated C needs: bit names through SETB/CLRB/GETB-style macros,
    `interrupt n` to the platform's isr_<vector>, the part header. Any other
    SDCC keyword is refused rather than passed to a compiler that would
    misread it."""
    text, kept = keil2ack._mask(c_text)
    # The back end's register supplements (`#define P_SW1 AUXR1` on the
    # STC15) give names SDCC's header lacks; where the ACK part header
    # already defines the name, the header's definition is the one to keep.
    header = (stage or bundle_root()) / f"share/ack/{plat}/include/{plat}.h"
    known = set(re.findall(r"^#define (\w+)\b", header.read_text(), re.M)) \
        if header.exists() else set()
    text = re.sub(r"^[ \t]*#[ \t]*define[ \t]+(\w+)\b.*$",
                  lambda m: (f"/* {plat}.h defines {m.group(1)} */"
                             if m.group(1) in known else m.group(0)), text, flags=re.M)
    for pattern, repl in SDCC_TO_KEIL:
        text = pattern.sub(repl, text)
    left = SDCC_LEFT.search(text)
    if left:
        raise ValueError(f"the generated C uses {left.group(0)}, which the ACK route "
                         f"does not translate")
    out = translate_keil(keil2ack._unmask(text, kept), plat, stage)
    if out.unresolved:
        raise ValueError("cannot translate for ACK: " + "; ".join(out.unresolved))
    return out.text


def debuginfo_script(stage=None):
    """CrispStrobe/ack's scripts/i51-debuginfo.py: in a bundle, beside bin/;
    in an ACK checkout's staging tree (STC_ACK_BUNDLE=<ack>/.obj/staging),
    in the checkout's scripts/."""
    roots = [stage, bundle_root()] if stage else [bundle_root()]
    for p in [c for r in roots for c in (r / "scripts/i51-debuginfo.py",
                                         r.parent.parent / "scripts/i51-debuginfo.py")]:
        if p.exists():
            return p
    return None


def _debuginfo(req, tool, stage, work, stem, src, code, program):
    """The SDCC route's debug fields for an ACK build: disassembly, listing,
    symbols, symbols_error."""
    out = {"disassembly": None, "listing": None, "symbols": None, "symbols_error": None}
    listing_path, map_path = work / "listing.json", work / "debug.json"
    r = subprocess.run([os.environ.get("PYTHON", "python3"), "-I", str(tool),
                        "--staging", str(stage), "--image", f"{stem}.out", "--source", src,
                        "--listing", str(listing_path), "--map", str(map_path)],
                       cwd=work, capture_output=True, text=True, timeout=TIMEOUT,
                       env={"PATH": "/usr/bin:/bin", "ACKDIR": str(stage)})
    if r.returncode != 0 or not map_path.exists():
        why = (r.stderr or r.stdout).strip().splitlines()
        msg = "i51-debuginfo failed: " + (why[-1] if why else "no output")
        out["symbols_error"] = msg if req.symbols else None
        if req.disassemble:
            out["disassembly"] = f"(disassembly failed: {msg})"
            out["listing"] = {"asm": "", "lineMap": [], "format": "ack", "v": 1,
                              "error": msg}
        return out
    if req.disassemble:
        listing = json.loads(listing_path.read_text())
        out["listing"] = listing
        out["disassembly"] = listing.get("asm")
    if req.symbols:
        try:
            out["symbols"] = stc_symtab.build_symbol_table_ack(
                json.loads(map_path.read_text()), code,
                fosc=int(req.fosc or _fosc_in(code) or 11059200), device=req.target.lower())
        except stc_symtab.SymbolTableError as exc:
            out["symbols_error"] = str(exc)
    return out


def _fosc_in(code):
    m = re.search(r"^[ \t]*#[ \t]*define[ \t]+FOSC_HZ[ \t]+(\d+)", code, re.M)
    return int(m.group(1)) if m else None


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
