"""
stc-compiler — a REST compiler for the STC12C5A60S2 (and other 8051 parts).

POST C source, get back an Intel HEX image ready for stcgal. The heavy lifting
is SDCC's; this is a thin, stateless wrapper so a browser can reach it.

Shaped deliberately like CrispStrobe/legacy-lego-compiler so the BrickWright
extensions can talk to both with the same client code.
"""

import base64
import hashlib
import html
import json
import os
import re
import shutil
import stat
import struct
import sys
import subprocess
import tempfile
import uuid

import keil2sdcc
import riscv_cc
import stc_disasm
import arduino_build
import bundle_xz
import ack_build
import cowgol_build
import esp8266_image
import stc_pseudocode
import stc_symtab

import collections
import threading
import time as _time
from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, Response
from pydantic import BaseModel

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
SRC_BIN = os.path.join(BASE_DIR, "bin")
SRC_SHARE = os.path.join(BASE_DIR, "share")

# Vercel's deployment directory is read-only and does not reliably preserve the
# executable bit, so the toolchain gets staged into /tmp once per container.
# We copy `share/` alongside `bin/` rather than pointing at the originals,
# because SDCC locates its headers and libraries as `<argv[0]>/../share/sdcc`.
# Keeping that relative layout intact means no path flags and no surprises.
STAGE = "/tmp/sdcc"
STAGE_BIN = os.path.join(STAGE, "bin")
STAGE_SHARE = os.path.join(STAGE, "share")

# A bare option value: numbers, identifiers, "0x1F", "a,b". Deliberately
# excludes '/' and '\\' so a path can never be smuggled in as an input file.
VALUE_RE = re.compile(r"[A-Za-z0-9_.,=+:-]+")

# `#include` naming a file outside the workspace. Blocking a path in `options`
# was never enough on its own: the SOURCE can name one, and a C compiler will
# read it and then quote the offending line back in its diagnostics. Since the
# compiler's output is returned to the caller, `#include "/proc/self/environ"`
# turns a compile service into a file-read primitive. Confirmed against the
# deployment with /etc/os-release before this was written.
#
# Angle-bracket includes are untouched: those resolve inside the vendored
# toolchain, which is the point of having one.
INCLUDE_RE = re.compile(r'^[ \t]*#[ \t]*include[ \t]*"([^"]*)"',
                        re.MULTILINE)


def too_large(*texts) -> dict | None:
    """Refuse input past MAX_SOURCE_BYTES.

    /compile and /translate-project already did this; the endpoints that only
    parse did not, on the reasoning that parsing is cheap. It is cheap per
    byte, which is not the same thing: this runs in a metered function with a
    memory ceiling, and an unbounded body is a way to spend someone else's
    quota. The limit is generous -- a megabyte of pseudocode is not a program.
    """
    total = sum(len((t or "").encode("utf-8", "replace")) for t in texts)
    if total > MAX_SOURCE_BYTES:
        return {"success": False,
                "error": f"input too large: {total} bytes, limit "
                         f"{MAX_SOURCE_BYTES}"}
    return None


def reject_path_options(options) -> dict | None:
    """No caller-supplied option may contain a path separator.

    Blocking a bare path was not enough on its own. `-I/etc` starts with a
    dash, so it went straight through -- and it moves where a RELATIVE
    `#include "os-release"` resolves to, which means the source-side check
    never sees a suspicious path at all. Same for -B, -L and --include-dir.

    Nothing this service legitimately accepts needs a slash: the memory and
    size flags come from TARGETS, and the shim's include paths from
    keil2sdcc.shim_args(). Neither passes through here.
    """
    for opt in options or ():
        opt = str(opt)
        if "/" in opt or "\\" in opt:
            return {"success": False, "stage": "options",
                    "error": f"options cannot contain a path; rejected {opt!r}"}
    return None


def reject_escaping_includes(source: str):
    """None if the source only includes files beside it, else an error dict."""
    for path in INCLUDE_RE.findall(source):
        cleaned = path.strip().replace("\\", "/")
        if (cleaned.startswith("/") or cleaned.startswith("~")
                or ".." in cleaned.split("/")
                or re.match(r"^[A-Za-z]:", cleaned)):
            return {"success": False, "stage": "source",
                    "error": f'#include "{path}" names a file outside the '
                             f"build directory. Only headers beside the source "
                             f"and the toolchain's own <angle-bracket> headers "
                             f"can be included."}
    return None

# Anything beyond this is a runaway, not a program.
COMPILE_TIMEOUT = 25
MAX_SOURCE_BYTES = 1_000_000

# Known parts. `defines` are handed to SDCC as -D flags; `flags` are the memory
# and size limits that make an image actually fit the chip.
TARGETS = {
    "stc12c5a60s2": {
        "flags": ["--iram-size", "256", "--xram-size", "1024",
                  "--code-size", "61440"],
        "description": "STC12C5A60S2 — 60 KB flash, 256 B IRAM, 1024 B XRAM",
    },
    "stc12c5a16s2": {
        "flags": ["--iram-size", "256", "--xram-size", "1024",
                  "--code-size", "16384"],
        "description": "STC12C5A16S2 — 16 KB flash",
    },
    "stc89c52rc": {
        "flags": ["--iram-size", "256", "--xram-size", "256",
                  "--code-size", "8192"],
        "description": "STC89C52RC — 8 KB flash, 256 B IRAM, 256 B XRAM, 12T",
    },
    "stc15f2k60s2": {
        "flags": ["--iram-size", "256", "--xram-size", "1792",
                  "--code-size", "61440"],
        "description": "STC15F2K60S2 — 60 KB flash, 256 B IRAM, 1792 B XRAM, 1T",
    },
    # Both of these are DEVICE names the pseudocode front end knows, and
    # neither had an entry here -- so a `DEVICE STC89C52RC:` program was
    # compiled with whatever `target` the request happened to carry, which
    # defaults to the STC12's 60 KB. An 8 KB part does not tell you it
    # overflowed; the linker does, and only if it is asked.
    "stc89c52": {
        "flags": ["--iram-size", "256", "--xram-size", "256",
                  "--code-size", "8192"],
        "description": "STC89C52 — 8 KB flash, 256 B IRAM, 256 B XRAM, 12T",
    },
    # STC15W408AS: 8 KB flash and 512 B SRAM, NOT the STC15F2K60S2's 60 KB
    # and 1792 B. Same register layout, an order of magnitude less of it.
    "stc15w408as": {
        "flags": ["--iram-size", "256", "--xram-size", "256",
                  "--code-size", "8192"],
        "description": "STC15W408AS — 8 KB flash, 256 B IRAM, 256 B XRAM, 1T",
    },
    # Escape hatch: no size limits, caller supplies everything via `options`.
    "mcs51": {
        "flags": [],
        "description": "Generic 8051, no size limits applied",
    },
}

# ------------------------------------------------------------------ AVR side
#
# The second toolchain. avr-gcc is a separate bundle from SDCC's, staged
# separately and only when an AVR part is actually asked for, so an 8051
# request never pays for it.
#
# What is deliberately NOT here: arduino-cli (~250 MB with its downloads).
# stc_pseudocode's AvrTarget writes the ports directly instead, which is both
# smaller and the same discipline the 8051 target already uses.
#
# For `language: "arduino"` sketches, the real cores are vendored in
# arduino-core/ -- ArduinoCore-avr for the ATmegas, ATTinyCore for the
# ATtinys -- and compiled as C++ by arduino_build.py. LGPL-2.1, server-side
# only: the compiled .hex is returned, not the core. See NOTICE.md.
SRC_AVR = os.path.join(BASE_DIR, "avr")
SRC_ARDUINO_CORE = arduino_build.CORE_ROOT

# Arduino language route: every target it accepts, chip names and board
# names alike, with the core and variant each one means.
ARDUINO_TARGETS = arduino_build.BOARDS
AVR_STAGE = "/tmp/avr"
AVR_STAGE_BIN = os.path.join(AVR_STAGE, "bin")

# `default_clock` is the part's usual crystal (the ATtinys' is the 8 MHz
# internal oscillator, as the pseudocode targets and ATTinyCore assume). It is
# what hand-written C gets as F_CPU when the request names no clock, because
# CompileReq.fosc's own default is the 8051's 11.0592 MHz: <util/delay.h> on
# a 16 MHz Uno built for 11 MHz runs every delay 31% short.
AVR_TARGETS = {
    "atmega328p": {
        "mcu": "atmega328p", "default_clock": 16000000, "flash": 32768,
        "description": "ATmega328P — Arduino Uno/Nano/Pro Mini, 32 KB flash",
    },
    "atmega168p": {
        "mcu": "atmega168p", "default_clock": 16000000, "flash": 16384,
        "description": "ATmega168P — 16 KB flash",
    },
    "atmega2560": {
        "mcu": "atmega2560", "default_clock": 16000000, "flash": 262144,
        "description": "ATmega2560 — Arduino Mega, 256 KB flash",
    },
    "attiny85": {
        "mcu": "attiny85", "default_clock": 8000000, "flash": 8192,
        "description": "ATtiny85 — 8 KB flash, no hardware UART",
    },
    "attiny88": {
        "mcu": "attiny88", "default_clock": 8000000, "flash": 8192,
        "description": "ATtiny88 — 8 KB flash, 28-pin DIP (Blinkenrocket)",
    },
}

# ---- ARM (Cortex-M) toolchain, same pattern as AVR above ---------------------
# The bundle is built by scripts/fetch-arm-gcc.sh from Debian bullseye
# packages, trimmed to the v6-m multilib only (Cortex-M0/M0+). No newlib,
# no C++, only libgcc's integer helpers (division, shifts).
SRC_ARM = os.path.join(BASE_DIR, "arm")
ARM_STAGE = "/tmp/arm"
ARM_STAGE_BIN = os.path.join(ARM_STAGE, "bin")
ARM_LINKER_SCRIPT = os.path.join(BASE_DIR, "pico-sram.ld")

ARM_TARGETS = {
    "rp2040": {
        "mcu": "cortex-m0plus", "sram": 256 * 1024,
        "description": "RP2040 — Raspberry Pi Pico, 264 KB SRAM, Cortex-M0+",
    },
    # The image is a REAL flash image (vectors first, SP/reset in words
    # 0/1) — see stm32f030-flash.ld. origin is the flash base; the
    # emulator boots via the vector table, so entry need not equal it.
    # "startup" is linked in first: its Reset_Handler initialises .data/.bss
    # before main (SRAM is garbage at power-on) and its table forwards
    # exceptions to the program's own .vectors; "vectors" sizes that table.
    "stm32f030": {
        "mcu": "cortex-m0", "sram": 4 * 1024, "chip": "stm32f030",
        "ld": "stm32f030-flash.ld", "origin": 0x08000000,
        "startup": "stm32-startup.S", "vectors": 16 + 32,
        "description": "STM32F030 — Cortex-M0, 16 KB flash at 0x08000000, 4 KB SRAM",
    },
    "stm32g030": {
        "mcu": "cortex-m0plus", "sram": 8 * 1024, "chip": "stm32g030",
        "ld": "stm32g030-flash.ld", "origin": 0x08000000,
        "startup": "stm32-startup.S", "vectors": 16 + 32,
        "description": "STM32G030 — Cortex-M0+, 64 KB flash at 0x08000000, 8 KB SRAM",
    },
    "stm32f103": {
        "mcu": "cortex-m3", "sram": 20 * 1024, "chip": "stm32f103",
        "ld": "stm32f103-flash.ld", "origin": 0x08000000,
        "startup": "stm32-startup.S", "vectors": 16 + 60,
        "description": "STM32F103 — Cortex-M3 (Blue Pill), 64 KB flash at 0x08000000, 20 KB SRAM",
    },
}

# 6502 compile target: the composable EATER6502 machine. The assemble path
# (ca65+ld65) landed first; build_6502 completes the C story using the
# same staged bundle, now carrying the cc65 compiler binary and include/.
EATER_TARGETS = {
    "eater6502": {
        "cpu": "65C02", "rom": 32768,
        "description": "EATER6502 — composable 6502 machine, 32 KB ROM at $8000",
    },
}

# Z80 compile target: the composable Z80 breadboard machine. The assemble
# path (sdasz80+sdldz80, /assemble target "z80") landed first; build_z80
# completes the C story out of the SAME vendored SDCC bundle the 8051 uses
# -- sdcc has the z80 port compiled in (`sdcc --version` lists it), it only
# ever lacked share/sdcc/lib/z80, which scripts/fetch-sdcc.sh now copies.
#
# THE MEMORY MAP IS NOT INVENTED HERE. It is what bw-board's
# extractZ80Machine reads off the bench wiring, asserted by
# brickwright-lite's examples/z80-pd-bench/check-extract.mjs and written
# out in that example's EXPECTED.md:
#
#     MAP ROM $0000-$7FFF
#     MAP RAM $8000-$FFFF
#
# so --data-loc is the first byte of RAM and the image lives in the low
# 32 KB. --code-loc clears SDCC's own absolute areas, which are fixed by
# the Z80 itself and by crt0: the RST vectors at $00-$3B, the NMI at $66,
# and crt0's init block at $0100. $0200 is the first round address above
# all of them.
#
# SDCC's stock z80 crt0 SUITS this bench and is used unmodified rather
# than replaced: it puts `jp init` at $0000 (which is the Z80's reset
# vector), sets SP to $0000 -- so the first push lands at $FFFE, the top
# of the bench's RAM -- runs gsinit to copy initialised data down from
# ROM, and calls _main. A hand-written crt0 would have to do exactly that
# and would only add a second thing to keep in step with SDCC's areas.
Z80_TARGETS = {
    "z80": {
        "mcu": "z80", "rom": 32768,
        "code_loc": 0x0200, "data_loc": 0x8000,
        "description": "Z80 bench — 32 KB ROM at 0x0000, 32 KB RAM at 0x8000",
    },
}
# The device id the Code tab sends is `z80`; `z80-bench` is the name the
# gallery example carries, and callers reach for it. Same machine.
Z80_TARGETS["z80-bench"] = Z80_TARGETS["z80"]
Z80_TARGETS["z80-cpm"] = {
    "description": "CP/M 2.2 program (.COM at $0100)",
}
# ---- RISC-V (RV32IM) compile target -----------------------------------------
# Unlike the other toolchains this hosts no native compiler: it runs shecc
# (github.com/sysprog21/shecc, BSD-2-Clause) as WebAssembly under wasmtime — the
# same riscv/riscv-cc.wasm the browser page and the bw-board engine use, so one
# artifact serves all three (see riscv/riscv-cc.PROVENANCE.md, riscv_cc.py).
# shecc emits a Linux ELF32; the response carries the ELF and its {entry,
# segments} image. The image is booted on an emulated RV32 machine (bw-board's
# RiscV32Machine) — there is no hardware to flash — so its Linux ecall ABI
# (a7=64 write, a7=93 exit) is what that machine services.
RISCV_TARGETS = {
    "riscv32": {
        "mcu": "rv32im", "toolchain": "shecc",
        "description": "RISC-V RV32IM — shecc (wasm), a C subset; emulated console",
    },
    # The full-C companion: a native gcc + picolibc bundle (riscv-gcc/, like the
    # arm/ and avr/ bundles), for arbitrary C — floats, malloc, qsort, math.h,
    # string.h — that shecc's subset cannot compile. Same {entry, segments}
    # image, same emulated RV32IM console; the difference is the compiler.
    "riscv32-gcc": {
        "mcu": "rv32imac", "toolchain": "riscv64-unknown-elf-gcc",
        "description": "RISC-V RV32IMAC — full C via native gcc + picolibc; emulated console",
    },
}

# ESP8266 (Xtensa LX106). Hand-written C against our own blob-free runtime
# (esp8266/, from CrispStrobe/esp8266js — see esp8266/PROVENANCE.md): no
# Espressif SDK, no Arduino core, no mask ROM. The program is a sketch —
# setup()/loop() over an Arduino-style layer (#include <Arduino.h>) — linked
# with the runtime and libgcc only, and turned into a flash image (.bin) by
# esp8266_image.py. There is no hardware flow here: the image boots in the
# emulator, which is what the response is for.
ESP8266_TARGETS = {
    "esp8266": {
        "mcu": "lx106", "toolchain": "xtensa-lx106-elf-gcc",
        "description": "ESP8266 (LX106) — C against the blob-free bw8266 runtime "
                       "and Arduino-style layer; emulated",
    },
}
SRC_XTENSA_GCC = os.path.join(BASE_DIR, "xtensa-lx106-gcc")
XTENSA_GCC_STAGE = "/tmp/xtensa-lx106-gcc"
XTENSA_GCC_STAGE_BIN = os.path.join(XTENSA_GCC_STAGE, "bin")
SRC_ESP8266_RUNTIME = os.path.join(BASE_DIR, "esp8266")

# The full-C RISC-V bundle: native gcc + picolibc, staged like the ARM bundle.
SRC_RISCV_GCC = os.path.join(BASE_DIR, "riscv-gcc")
RISCV_GCC_STAGE = "/tmp/riscv-gcc"
RISCV_GCC_STAGE_BIN = os.path.join(RISCV_GCC_STAGE, "bin")

# ---- cc65 toolchain (6502 assembler/linker) ---------------------------------
SRC_CC65 = os.path.join(BASE_DIR, "cc65")
CC65_STAGE = "/tmp/cc65"
CC65_STAGE_BIN = os.path.join(CC65_STAGE, "bin")

app = FastAPI(title="stc-compiler", docs_url="/docs")
app.add_middleware(
    CORSMiddleware, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"]
)

# ---- Compile-endpoint abuse guard -------------------------------------------
# The compile endpoints hand untrusted source to real compilers, which is CPU
# heavy. This is a BEST-EFFORT, PER-INSTANCE guard: Vercel runs many stateless
# instances, so it bounds a single instance's exposure (per-IP burst + on-box
# concurrency), not a global quota — a true global limit needs external state.
# It is deliberately generous; it exists to stop a runaway loop or one client
# monopolising an instance, not to meter normal use. Compiles are also already
# wall-clock-bounded (COMPILE_TIMEOUT) and the toolchains never RUN user code.
_RL_WINDOW_S = 60
_RL_MAX_PER_IP = 40          # requests per IP per window, per instance
_RL_MAX_INFLIGHT = 6         # concurrent compiles on this instance
_rl_lock = threading.Lock()
_rl_hits: "dict[str, list[float]]" = collections.defaultdict(list)
_rl_inflight = 0


def _client_ip(request: Request) -> str:
    xff = request.headers.get("x-forwarded-for", "")
    if xff:
        return xff.split(",")[0].strip()
    return request.client.host if request.client else "?"


def _rate_ok(request: Request) -> bool:
    """True if this IP is under its per-window budget (and records the hit)."""
    ip = _client_ip(request)
    now = _time.monotonic()
    cutoff = now - _RL_WINDOW_S
    with _rl_lock:
        hits = _rl_hits[ip]
        hits[:] = [t for t in hits if t > cutoff]
        if len(hits) >= _RL_MAX_PER_IP:
            return False
        hits.append(now)
        if len(_rl_hits) > 4096:   # bound memory: drop idle IPs
            for k in [k for k, v in list(_rl_hits.items()) if not v or v[-1] <= cutoff]:
                _rl_hits.pop(k, None)
        return True


def _slot_acquire() -> bool:
    global _rl_inflight
    with _rl_lock:
        if _rl_inflight >= _RL_MAX_INFLIGHT:
            return False
        _rl_inflight += 1
        return True


def _slot_release() -> None:
    global _rl_inflight
    with _rl_lock:
        _rl_inflight = max(0, _rl_inflight - 1)


def _guarded_build(req: "CompileReq", request: Request):
    """Rate-limit + concurrency-cap around build(); shared by /compile."""
    if not _rate_ok(request):
        return JSONResponse(
            {"success": False, "stage": "rate-limit",
             "error": f"Too many requests. The limit is {_RL_MAX_PER_IP} per minute; "
                      "please slow down."},
            status_code=429)
    if not _slot_acquire():
        return JSONResponse(
            {"success": False, "stage": "busy",
             "error": "The compiler is busy right now — retry in a moment."},
            status_code=503)
    try:
        return build(req)
    finally:
        _slot_release()


# Require the architecture headers as well as the runtime when reusing a stage.
STAGE_BIN_SENTINEL = os.path.join(STAGE_BIN, "sdcc")
STAGE_SHARE_FILES = (
    "sdcc/lib/z80/crt0.rel",
    "sdcc/include/asm/default/features.h",
    "sdcc/include/asm/mcs51/features.h",
    "sdcc/include/asm/z80/features.h",
)


def stage_toolchain():
    """Copy the toolchain into /tmp on cold start. Cheap and idempotent.
    A PARTIAL stage (interrupted copy: bin/ exists, sdcc missing) used to
    stick forever — the copy was skipped because the dir existed. Heal it
    by wiping and recopying; heal a STALE share/ by overlaying the missing
    files rather than wiping, because another request may be reading it."""
    bin_ok = os.path.isdir(STAGE_BIN) and os.path.exists(STAGE_BIN_SENTINEL)
    share_ok = all(os.path.isfile(os.path.join(STAGE_SHARE, path)) for path in STAGE_SHARE_FILES)
    if bin_ok and share_ok:
        return
    os.makedirs(STAGE, exist_ok=True)
    if os.path.isdir(STAGE_BIN) and not bin_ok:
        shutil.rmtree(STAGE_BIN, ignore_errors=True)
    if not os.path.isdir(STAGE_BIN):
        shutil.copytree(SRC_BIN, STAGE_BIN)
    if not share_ok:
        shutil.copytree(SRC_SHARE, STAGE_SHARE, dirs_exist_ok=True)
    for name in os.listdir(STAGE_BIN):
        path = os.path.join(STAGE_BIN, name)
        os.chmod(path, os.stat(path).st_mode | stat.S_IEXEC | stat.S_IXGRP | stat.S_IXOTH)


def _make_executable(directory: str):
    for name in os.listdir(directory):
        path = os.path.join(directory, name)
        if os.path.isfile(path):
            os.chmod(path, os.stat(path).st_mode
                     | stat.S_IEXEC | stat.S_IXGRP | stat.S_IXOTH)


_EXEC_PROBE: dict = {}


def _can_execute(path: str) -> bool:
    """Whether a staged binary actually runs on THIS host. The vendored
    bundles are linux-x86_64 for Vercel; on a mac dev machine they exist
    but exec fails (Errno 8), and returning them anyway shadowed a
    perfectly good Homebrew toolchain on PATH. Probed once, cached."""
    if path in _EXEC_PROBE:
        return _EXEC_PROBE[path]
    try:
        subprocess.run([path, "--version"], capture_output=True, timeout=10)
        _EXEC_PROBE[path] = True
    except OSError:
        _EXEC_PROBE[path] = False
    except Exception:
        _EXEC_PROBE[path] = True   # ran but complained: still executable
    return _EXEC_PROBE[path]


def sdcc_bin_dir() -> str:
    """Where the 8051 toolchain lives ON THIS HOST: the staged bundle in
    production (linux-x86_64), the PATH sdcc on a dev machine where the
    vendored binaries cannot exec. Mirrors stage_avr's dual resolution."""
    stage_toolchain()
    staged = os.path.join(STAGE_BIN, "sdcc")
    if os.path.exists(staged) and _can_execute(staged):
        return STAGE_BIN
    found = shutil.which("sdcc")
    return os.path.dirname(found) if found else STAGE_BIN


def _avr_bundle_fingerprint() -> str:
    """Every path in the committed bundle with its size: what a stage made
    from it must match. Cheap (a few hundred files), and unlike comparing one
    directory it notices a bundle that grew anywhere -- a new compiler
    program, a new device header, a new device library."""
    items = []
    for root, _dirs, files in os.walk(SRC_AVR):
        for f in files:
            path = os.path.join(root, f)
            try:
                items.append(f"{os.path.relpath(path, SRC_AVR)}:{os.lstat(path).st_size}")
            except OSError:
                pass
    return hashlib.sha256("\n".join(sorted(items)).encode()).hexdigest()


_AVR_STAMP = os.path.join(AVR_STAGE, ".bundle-fingerprint")


def _avr_stage_is_stale() -> bool:
    """Whether /tmp/avr was staged from a different bundle than the one here.

    Staging happens once per instance. The first version of this check
    compared only the compiler-programs directory, which caught cc1plus and
    lto1 joining cc1 and missed a bundle that gained a DEVICE HEADER
    (iom32u4.h, for the Arduboy): the stage kept the old tree and every
    32U4 compile failed with "avr/iom32u4.h: No such file". So the stage is
    stamped with a fingerprint of the whole committed bundle."""
    try:
        with open(_AVR_STAMP) as fh:
            return fh.read() != _avr_bundle_fingerprint()
    except OSError:
        return True


def stage_avr() -> str | None:
    """Directory holding avr-gcc, or None if no AVR toolchain is reachable.

    Two ways this resolves, and both matter. In production the bundle is
    vendored under avr/ and staged into /tmp exactly as SDCC's is, because
    Vercel's deployment directory is read-only and drops the executable bit.
    In local development there is usually a system avr-gcc on PATH (Homebrew's
    avr-gcc, Debian's gcc-avr), and falling back to it means the AVR path can
    be exercised without first building a Linux bundle.

    Neither case needs -B or -isystem. fetch-avr-gcc.sh lays the bundle out as
    a real cross-toolchain prefix ($prefix/$target/{bin,include,lib}), so the
    driver resolves cc1, `as`, `ld` and avr-libc by itself. That is deliberate:
    scripts/verify-avr.sh compiles with no flags either, so what CI proves is
    what this function actually runs. Papering over a bad layout with flags
    here would mean the verifier no longer verifies anything.
    """
    if os.path.isdir(SRC_AVR):
        if not os.path.exists(os.path.join(AVR_STAGE_BIN, "avr-gcc")) \
                or _avr_stage_is_stale():
            shutil.rmtree(AVR_STAGE, ignore_errors=True)
            os.makedirs(AVR_STAGE, exist_ok=True)
            for part in os.listdir(SRC_AVR):
                source = os.path.join(SRC_AVR, part)
                destination = os.path.join(AVR_STAGE, part)
                if os.path.isdir(source) and not os.path.isdir(destination):
                    shutil.copytree(source, destination, symlinks=True)
                elif os.path.isfile(source) and not os.path.exists(destination):
                    shutil.copy2(source, destination)
            # cc1, cc1plus and lto1 are committed xz-compressed to fit
            # Vercel's 225 MB function limit (bundle_xz.py); /tmp is where
            # they become runnable.
            bundle_xz.materialize(AVR_STAGE)
            with open(_AVR_STAMP, "w") as fh:
                fh.write(_avr_bundle_fingerprint())
            # cc1, collect2, as and ld are all fork/exec'd and all lose the
            # executable bit on the way through Vercel's deployment.
            for sub in ("bin", os.path.join("lib", "avr", "bin"),
                        os.path.join("lib", "gcc")):
                for root, _dirs, _files in os.walk(os.path.join(AVR_STAGE, sub)):
                    _make_executable(root)
        staged = os.path.join(AVR_STAGE_BIN, "avr-gcc")
        if os.path.exists(staged) and _can_execute(staged):
            return AVR_STAGE_BIN

    found = shutil.which("avr-gcc")
    return os.path.dirname(found) if found else None


def stage_arm() -> str | None:
    """Directory holding arm-none-eabi-gcc, or None if unavailable.

    Same cold-start staging as stage_avr — the bundle ships in git, gets
    copied into /tmp on Vercel (read-only deployment dir, executable bit
    stripped), and falls back to a system arm-none-eabi-gcc for local dev.
    """
    # The vendored bundle is LINUX binaries (built for Vercel's runtime).
    # On any other platform staging it yields tools that cannot exec
    # (ENOEXEC on a dev Mac) — go straight to the system toolchain there.
    if sys.platform.startswith("linux") and os.path.isdir(SRC_ARM):
        if not os.path.exists(os.path.join(ARM_STAGE_BIN, "arm-none-eabi-gcc")):
            os.makedirs(ARM_STAGE, exist_ok=True)
            for part in os.listdir(SRC_ARM):
                source = os.path.join(SRC_ARM, part)
                destination = os.path.join(ARM_STAGE, part)
                if os.path.islink(source):
                    if not os.path.exists(destination):
                        linkto = os.readlink(source)
                        os.symlink(linkto, destination)
                elif os.path.isdir(source) and not os.path.isdir(destination):
                    shutil.copytree(source, destination, symlinks=True)
                elif os.path.isfile(source) and not os.path.exists(destination):
                    shutil.copy2(source, destination)
            for sub in ("bin",
                        os.path.join("lib", "arm-none-eabi", "bin"),
                        os.path.join("lib", "gcc")):
                for root, _dirs, _files in os.walk(
                        os.path.join(ARM_STAGE, sub)):
                    _make_executable(root)
        staged_arm = os.path.join(ARM_STAGE_BIN, "arm-none-eabi-gcc")
        if os.path.exists(staged_arm) and _can_execute(staged_arm):
            return ARM_STAGE_BIN

    found = shutil.which("arm-none-eabi-gcc")
    return os.path.dirname(found) if found else None


def stage_riscv_gcc() -> str | None:
    """Directory holding riscv64-unknown-elf-gcc, or None if unavailable.

    Same cold-start staging as stage_arm: the riscv-gcc/ bundle ships in git,
    is copied into /tmp on Vercel (read-only deployment dir, executable bit
    stripped), and falls back to a system riscv64-unknown-elf-gcc for local
    dev. The bundle's gcc driver resolves its own cc1 / as / ld relative to
    argv[0] (its configured absolute /usr/lib paths are absent on Vercel), so
    no PATH surgery is needed — exactly like the ARM bundle.
    """
    if sys.platform.startswith("linux") and os.path.isdir(SRC_RISCV_GCC):
        if not os.path.exists(os.path.join(RISCV_GCC_STAGE_BIN, "riscv64-unknown-elf-gcc")):
            os.makedirs(RISCV_GCC_STAGE, exist_ok=True)
            for part in os.listdir(SRC_RISCV_GCC):
                source = os.path.join(SRC_RISCV_GCC, part)
                destination = os.path.join(RISCV_GCC_STAGE, part)
                if os.path.islink(source):
                    if not os.path.exists(destination):
                        os.symlink(os.readlink(source), destination)
                elif os.path.isdir(source) and not os.path.isdir(destination):
                    shutil.copytree(source, destination, symlinks=True)
                elif os.path.isfile(source) and not os.path.exists(destination):
                    shutil.copy2(source, destination)
            # cc1 is committed xz-compressed (Vercel's size limit, bundle_xz.py).
            bundle_xz.materialize(RISCV_GCC_STAGE)
            for sub in ("bin",
                        os.path.join("lib", "riscv64-unknown-elf", "bin"),
                        os.path.join("lib", "gcc")):
                for root, _dirs, _files in os.walk(os.path.join(RISCV_GCC_STAGE, sub)):
                    _make_executable(root)
        staged = os.path.join(RISCV_GCC_STAGE_BIN, "riscv64-unknown-elf-gcc")
        if os.path.exists(staged) and _can_execute(staged):
            return RISCV_GCC_STAGE_BIN

    found = shutil.which("riscv64-unknown-elf-gcc")
    return os.path.dirname(found) if found else None


def stage_xtensa_gcc() -> str | None:
    """Directory holding xtensa-lx106-elf-gcc, or None if unavailable.

    Same cold-start staging as stage_riscv_gcc: the xtensa-lx106-gcc/ bundle
    ships in git, is copied into /tmp (read-only deployment dir, executable
    bit stripped), and its xz-compressed cc1 is decompressed there as the AVR
    bundle's are (bundle_xz.py). The driver finds cc1/collect2/as/ld relative
    to argv[0]. Falls back to a system xtensa-lx106-elf-gcc for local dev.
    """
    if sys.platform.startswith("linux") and os.path.isdir(SRC_XTENSA_GCC):
        staged = os.path.join(XTENSA_GCC_STAGE_BIN, "xtensa-lx106-elf-gcc")
        if not os.path.exists(staged):
            os.makedirs(XTENSA_GCC_STAGE, exist_ok=True)
            for part in os.listdir(SRC_XTENSA_GCC):
                source = os.path.join(SRC_XTENSA_GCC, part)
                destination = os.path.join(XTENSA_GCC_STAGE, part)
                if os.path.isdir(source) and not os.path.isdir(destination):
                    shutil.copytree(source, destination, symlinks=True)
                elif os.path.isfile(source) and not os.path.exists(destination):
                    shutil.copy2(source, destination)
            bundle_xz.materialize(XTENSA_GCC_STAGE)
            for sub in ("bin", "libexec", os.path.join("xtensa-lx106-elf", "bin")):
                for root, _dirs, _files in os.walk(os.path.join(XTENSA_GCC_STAGE, sub)):
                    _make_executable(root)
        if os.path.exists(staged) and _can_execute(staged):
            return XTENSA_GCC_STAGE_BIN

    found = shutil.which("xtensa-lx106-elf-gcc")
    return os.path.dirname(found) if found else None


def stage_cc65() -> str | None:
    """Directory holding ca65/ld65, or None if unavailable.

    Same pattern as stage_arm: Linux-only staging from a vendored bundle,
    falling back to system ca65 for local dev on macOS/Homebrew.
    """
    if sys.platform.startswith("linux") and os.path.isdir(SRC_CC65):
        if not os.path.exists(os.path.join(CC65_STAGE_BIN, "ca65")):
            os.makedirs(CC65_STAGE, exist_ok=True)
            for part in os.listdir(SRC_CC65):
                source = os.path.join(SRC_CC65, part)
                destination = os.path.join(CC65_STAGE, part)
                if os.path.isdir(source) and not os.path.isdir(destination):
                    shutil.copytree(source, destination, symlinks=True)
                elif os.path.isfile(source) and not os.path.exists(destination):
                    shutil.copy2(source, destination)
            for root, _dirs, _files in os.walk(CC65_STAGE_BIN):
                _make_executable(root)
        staged = os.path.join(CC65_STAGE_BIN, "ca65")
        if os.path.exists(staged) and _can_execute(staged):
            return CC65_STAGE_BIN

    found = shutil.which("ca65")
    return os.path.dirname(found) if found else None


class CompileReq(BaseModel):
    code: str
    # "c" compiles the body as-is; "pseudocode" runs it through the
    # BrickWright-style front end first (see stc_pseudocode.py); "keil"
    # translates the Keil C51 dialect into SDCC's (see keil2sdcc.py).
    language: str = "c"
    target: str = "stc12c5a60s2"
    # Clock in Hz. Emitted as -DFOSC_HZ=<n>UL, which is what the
    # stc12c5a60s2-lab examples expect. None omits it entirely.
    fosc: int | None = 11059200
    # Extra -D defines, as {"NAME": "value"} or {"NAME": None} for bare defines.
    defines: dict[str, str | None] = {}
    # Raw extra SDCC flags, e.g. ["--model-large", "--opt-code-size"].
    options: list[str] = []
    # "ihx" is SDCC's raw output; "hex" runs it through packihx; "bin" through
    # makebin. stcgal accepts hex and bin.
    format: str = "hex"
    # Also return an 8051 disassembly of the image. Off by default: it is
    # several KB of text nobody asked for.
    disassemble: bool = False
    # Also return the debug symbol table (stc_symtab): the addresses of bw_ms,
    # <task>_state and <task>_until, and the code address of every yield point.
    # A browser cannot run sdcc or Python, so this endpoint is the ONLY way a
    # front end can obtain one — and without it a debugger can halt a program
    # but not say where it stopped.
    #
    # This adds --debug to the compile, and --debug CHANGES THE IMAGE: measured
    # on a two-task fixture, 8 of 39 hex records differ and the image grows by
    # two bytes, because SDCC stops tail-merging returns so that line records
    # map cleanly (a `JNB/RET` pair becomes `JB/SJMP`). The program behaves the
    # same — it is the same C — but it is not the same bytes.
    #
    # So a symbol table is only ever valid for the image it was built WITH.
    # Never pair one with a separately compiled release image: every code
    # address in it would be off, and a breakpoint would land somewhere
    # arbitrary. Ask for both together, or neither.
    symbols: bool = False
    # "sdcc" (the default) or "ack": the Amsterdam Compiler Kit as a second
    # 8051 toolchain, for C, Pascal, Modula-2 and BASIC on the same parts
    # (ack_build.py). Only where an ACK bundle is deployed. `disassemble` and
    # `symbols` work there too (ack -Gline -NL; the symbol table's locations
    # are in xram, where ACK keeps C globals).
    toolchain: str = "sdcc"
    # riscv32-gcc, the ARM targets (rp2040, stm32f030) and z80: also return the
    # image's DWARF line table, for source debugging. The build adds -g
    # (-gdwarf-2 on ARM), which adds debug sections and changes no loaded
    # byte; the response then carries
    #   "lines": {"file": "main.c", "decodedLine": "<objdump --dwarf=decodedline>"}
    # and the client (Brickwright's Code) reads its breakpoint and step sites
    # from that table: for main.c, or for the file the C's #line directives
    # name (CrispBASIC's editor.bas). On z80, sdcc --debug writes a .cdb whose
    # C line and function rows come back as
    #   "lines": {"file": "main.c", "format": "sdcc-cdb", "cdb": "<L:C / F: / L:G / L:XG rows>"}
    # (sdcc honours #line, so those rows already name editor.bas). Other
    # targets ignore it.
    lines: bool = False


_DEFINES_F_CPU = re.compile(r"^[ \t]*#[ \t]*define[ \t]+F_CPU\b", re.M)


def build_avr(req: CompileReq, spec: dict, generated_c: str | None,
              f_cpu: int | None, stem: str = "main") -> dict:
    """Compile C for an ATmega with avr-gcc, and return an Intel HEX image.

    Deliberately the same response shape as the SDCC path -- base64 image,
    filename, bytes, log, memory -- so a client that already speaks to this
    service does not learn a second one.
    """
    refusal = reject_path_options(req.options)
    if refusal:
        return refusal

    bin_dir = stage_avr()
    if bin_dir is None:
        return {"success": False, "stage": "compile",
                "error": "no AVR toolchain available; the avr/ bundle is not "
                         "vendored in this deployment and no avr-gcc is on PATH",
                "c": generated_c}

    # cc1 links against libmpc/libmpfr/libgmp and the binutils against libz,
    # none of which exist on Vercel's Amazon Linux 2023. They are vendored in
    # lib-deps/; without this the driver starts and cc1 dies with
    # "error while loading shared libraries". Harmless where the system
    # already provides them -- ours simply win.
    deps = os.path.join(os.path.dirname(bin_dir), "lib-deps")
    env = dict(os.environ)
    if os.path.isdir(deps):
        env["LD_LIBRARY_PATH"] = deps + os.pathsep + env.get("LD_LIBRARY_PATH", "")

    work = os.path.join(tempfile.gettempdir(), f"build-{uuid.uuid4().hex}")
    os.makedirs(work, exist_ok=True)
    src = os.path.join(work, "main.c")
    with open(src, "w", encoding="utf-8") as handle:
        handle.write(req.code)

    elf = os.path.join(work, "main.elf")
    cmd = [os.path.join(bin_dir, "avr-gcc"), f"-mmcu={spec['mcu']}",
           "-Os", "-std=c99", "-Wall", "-Wextra",
           # The cooperative scheduler is a Duff's device: every yield state
           # is a `case` the previous statement falls into. That is the
           # lowering, not a mistake, and SDCC does not warn about it either.
           "-Wno-implicit-fallthrough",
           # gcc-avr 5.4 reports "promoted ~unsigned is always non-zero" for
           # an active-low whole-port read, `(unsigned char)~PINC > 0`. The
           # cast is what makes it a byte and the code is correct; the check
           # fires on every spelling of the complement, so it is the check
           # that goes rather than the expression.
           "-Wno-sign-compare",
           "-ffunction-sections", "-fdata-sections", "-Wl,--gc-sections"]
    # Source that already sets its own clock wins: generated code bakes F_CPU
    # in, and defining it twice from the command line is a warning at best and
    # a conflicting redefinition at worst. "Sets" means a #define: a program
    # that only USES F_CPU (`F_CPU / 1000`, `#if F_CPU > 8000000UL`) used to
    # be treated as setting it, got no clock at all, and <util/delay.h> then
    # silently assumed 1 MHz.
    defines_clock = _DEFINES_F_CPU.search(req.code) is not None
    if f_cpu and not defines_clock:
        cmd.append(f"-DF_CPU={int(f_cpu)}UL")
    if req.symbols or req.disassemble:
        # DWARF is the AVR's .cdb: the line records avr_symtab joins the
        # yield map against. DWARF-2 SPECIFICALLY: gcc 5.4's default DWARF-4
        # produces a .debug_line the bundled binutils 2.26 objdump decodes to
        # NOTHING (section present, zero rows — found live, not guessed).
        # Debug info changes nothing about the image bytes; the image and
        # the table still come from the SAME request, as the 8051 path
        # insists.
        cmd.append("-gdwarf-2")
    for name, value in req.defines.items():
        if not name.replace("_", "").isalnum():
            shutil.rmtree(work, ignore_errors=True)
            return {"success": False, "error": f"bad define name: {name!r}"}
        cmd.append(f"-D{name}" if value is None else f"-D{name}={value}")
    for index, opt in enumerate(req.options):
        opt = str(opt)
        if opt.startswith("-"):
            cmd.append(opt)
            continue
        if index == 0 or not VALUE_RE.fullmatch(opt):
            shutil.rmtree(work, ignore_errors=True)
            return {"success": False,
                    "error": f"options must be flags, or plain values following "
                             f"a flag; rejected {opt!r}"}
        cmd.append(opt)
    cmd += ["-o", elf, src]

    try:
        result = subprocess.run(cmd, capture_output=True, text=True,
                                timeout=COMPILE_TIMEOUT, cwd=work, env=env)
    except subprocess.TimeoutExpired:
        shutil.rmtree(work, ignore_errors=True)
        return {"success": False, "error": f"compile timed out after {COMPILE_TIMEOUT}s"}

    log = ((result.stdout or "") + (result.stderr or "")).replace(work + os.sep, "")
    if result.returncode != 0 or not os.path.exists(elf):
        shutil.rmtree(work, ignore_errors=True)
        return {"success": False, "error": log.strip() or "compilation failed",
                "log": log, "c": generated_c, "stage": "compile"}

    try:
        objcopy = os.path.join(bin_dir, "avr-objcopy")
        if req.format == "bin":
            out, name, args = (os.path.join(work, "main.bin"),
                               f"{stem}.bin", ["-O", "binary"])
        else:
            # "ihx" and "hex" are one format here: avr-objcopy emits Intel HEX
            # directly, so there is no packihx step to distinguish them.
            out, name, args = (os.path.join(work, "main.hex"),
                               f"{stem}.hex", ["-O", "ihex"])
        subprocess.run([objcopy, *args, "-R", ".eeprom", elf, out],
                       capture_output=True, timeout=10, env=env)
        if not os.path.exists(out):
            return {"success": False, "error": "avr-objcopy produced no image",
                    "log": log, "c": generated_c}
        with open(out, "rb") as handle:
            blob = handle.read()

        # avr-size's own report, so a caller can warn before an image outgrows
        # the part -- the counterpart to SDCC's .mem file.
        mem = ""
        try:
            sized = subprocess.run(
                [os.path.join(bin_dir, "avr-size"), f"--mcu={spec['mcu']}",
                 "--format=avr", elf],
                capture_output=True, text=True, timeout=10, env=env)
            mem = sized.stdout or ""
        except (OSError, subprocess.SubprocessError):
            mem = ""

        symbols = None
        symbols_error = None
        if req.symbols:
            try:
                # objdump -t, not nm: the vendored bundle ships objdump
                # only, and avr_symtab.parse_nm reads both spellings.
                nm = subprocess.run(
                    [os.path.join(bin_dir, "avr-objdump"), "-t", elf],
                    capture_output=True, text=True, timeout=10, env=env)
                decoded = subprocess.run(
                    [os.path.join(bin_dir, "avr-objdump"),
                     "--dwarf=decodedline", elf],
                    capture_output=True, text=True, timeout=15, env=env)
                import avr_symtab
                try:
                    symbols = avr_symtab.build_symbol_table(
                        nm.stdout or "", decoded.stdout or "", req.code,
                        f_cpu=int(f_cpu or 16000000), mcu=spec["mcu"])
                except Exception as inner:
                    # Carry the evidence: the first lines of what the tools
                    # actually said beats guessing at a distance.
                    head = lambda t: " / ".join((t or "").splitlines()[3:14])[:600]
                    raise RuntimeError(
                        f"{inner} [objdump-t: {head(nm.stdout) or head(nm.stderr) or 'EMPTY'}]"
                        f" [decodedline: {head(decoded.stdout) or head(decoded.stderr) or 'EMPTY'}]")
            except Exception as exc:  # noqa: BLE001 - reported, never fatal
                symbols_error = str(exc)

        listing = None
        listing_artifact = None
        if req.disassemble:
            import listing as listing_mod
            listing_artifact = listing_mod.from_objdump(
                bin_dir, "avr", elf, env, "avr-gcc")
            listing = listing_artifact.get("asm")
            if not listing:
                listing = f"(disassembly failed: {listing_artifact.get('error', 'unknown')})"

        return {
            "success": True,
            "c": generated_c,
            "translated": None,
            "unresolved": None,
            "warnings": None,
            "disassembly": listing,
            "listing": listing_artifact,
            "base64": base64.b64encode(blob).decode("ascii"),
            "filename": name,
            "bytes": len(blob),
            "log": log,
            "memory": mem,
            "symbols": symbols,
            "symbols_error": symbols_error,
            "toolchain": "avr-gcc",
            "mcu": spec["mcu"],
            # The F_CPU this build defined, or None when the source set its
            # own (generated code does) or none was given.
            "f_cpu": int(f_cpu) if f_cpu and not defines_clock else None,
        }
    finally:
        shutil.rmtree(work, ignore_errors=True)


# ---- Arduino build ----------------------------------------------------------
# A sketch is compiled as real C++ against the vendored core (arduino_build.py
# owns the pipeline: .ino preprocessing, cached core objects, libraries, LTO
# link). This wrapper only stages the toolchain and maps failures onto the
# service's response shape.

def build_arduino(req: CompileReq, spec: dict, stem: str = "main",
                  generated: str | None = None) -> dict:
    """Compile an Arduino sketch for `spec` (an arduino_build.BOARDS entry).

    Returns the same response shape as build_avr: base64 image, filename,
    bytes, log, memory -- plus `prototypes` (what the .ino preprocessing
    declared on the sketch's behalf) and `libraries` (which bundled libraries
    it pulled in). `generated` is the source a pseudocode program lowered to,
    echoed back as `c` exactly as the other pseudocode routes echo theirs.
    """
    refusal = reject_path_options(req.options)
    if refusal:
        return refusal
    if req.format not in ("ihx", "hex", "bin"):
        return {"success": False, "error": "format must be ihx, hex or bin"}

    bin_dir = stage_avr()
    if bin_dir is None:
        return {"success": False, "stage": "compile",
                "error": "no AVR toolchain available; the avr/ bundle is not "
                         "vendored in this deployment and no avr-gcc is on PATH",
                "c": generated}

    deps = os.path.join(os.path.dirname(bin_dir), "lib-deps")
    env = dict(os.environ)
    if os.path.isdir(deps):
        env["LD_LIBRARY_PATH"] = deps + os.pathsep + env.get("LD_LIBRARY_PATH", "")

    # The board's clock unless the caller NAMED one. `fosc` defaults to the
    # 8051's 11.0592 MHz crystal, so reading it unconditionally built every
    # sketch that did not mention a clock for an 11 MHz Uno: it compiled, ran
    # on the real 16 MHz board, and every delay() was 31% short.
    f_cpu = req.fosc if "fosc" in req.model_fields_set else None

    try:
        out = arduino_build.build(
            req.code, spec, bin_dir=bin_dir, env=env, f_cpu=f_cpu,
            defines=req.defines, fmt=req.format, stem=stem,
            timeout=COMPILE_TIMEOUT, disassemble=req.disassemble,
            symbols=req.symbols)
    except arduino_build.ArduinoBuildError as exc:
        return {"success": False, "error": str(exc), "log": exc.log or str(exc),
                "stage": exc.stage, "c": generated}
    out["c"] = generated
    return out


def build_arm(req: CompileReq, spec: dict, generated_c: str | None,
              stem: str = "main") -> dict:
    """Compile C for an RP2040 (Cortex-M0+) with arm-none-eabi-gcc.

    Same response shape as build_avr: base64 image, filename, bytes, log,
    memory, plus origin (the SRAM load address) and entry (the ELF entry
    point, which must equal the origin for the emulator to work).

    The image is a raw binary (objcopy -O binary), not Intel HEX — the
    emulator loads it directly into SRAM at 0x20000000. bss is not in the
    file; the emulator zero-fills SRAM before loading.
    """
    refusal = reject_path_options(req.options)
    if refusal:
        return refusal

    bin_dir = stage_arm()
    if bin_dir is None:
        return {"success": False, "stage": "compile",
                "error": "no ARM toolchain available; the arm/ bundle is not "
                         "vendored in this deployment and no arm-none-eabi-gcc "
                         "is on PATH",
                "c": generated_c}

    deps = os.path.join(os.path.dirname(bin_dir), "lib-deps")
    env = dict(os.environ)
    if os.path.isdir(deps):
        env["LD_LIBRARY_PATH"] = deps + os.pathsep + env.get("LD_LIBRARY_PATH", "")

    work = os.path.join(tempfile.gettempdir(), f"build-{uuid.uuid4().hex}")
    os.makedirs(work, exist_ok=True)
    src = os.path.join(work, "main.c")
    with open(src, "w", encoding="utf-8") as handle:
        handle.write(req.code)

    # The linker script lives in the repo root, but on Vercel the deployment
    # dir is read-only. Copy it into the work dir so the linker can find it
    # relative to cwd and without the source path leaking into diagnostics.
    ld_name = spec.get("ld", "pico-sram.ld")
    ld_script = os.path.join(work, ld_name)
    shutil.copy2(os.path.join(BASE_DIR, ld_name), ld_script)

    elf = os.path.join(work, "main.elf")
    cmd = [os.path.join(bin_dir, "arm-none-eabi-gcc"),
           f"-mcpu={spec['mcu']}", "-mthumb", "-Os", "-ffreestanding",
           "-ffunction-sections", "-nostdlib",
           # Duff's device scheduler: same intentional fallthroughs as AVR/8051
           "-Wno-implicit-fallthrough",
           f"-T{ld_script}",
           ]
    if req.symbols or req.disassemble or req.lines:
        # Same DWARF-2 trap as AVR: gcc 8's default DWARF-4 produces line
        # records the bundled binutils 2.35 objdump decodes to nothing.
        cmd.append("-gdwarf-2")
    for name, value in req.defines.items():
        if not name.replace("_", "").isalnum():
            shutil.rmtree(work, ignore_errors=True)
            return {"success": False, "error": f"bad define name: {name!r}"}
        cmd.append(f"-D{name}" if value is None else f"-D{name}={value}")
    for index, opt in enumerate(req.options):
        opt = str(opt)
        if opt.startswith("-"):
            cmd.append(opt)
            continue
        if index == 0 or not VALUE_RE.fullmatch(opt):
            shutil.rmtree(work, ignore_errors=True)
            return {"success": False,
                    "error": f"options must be flags, or plain values following "
                             f"a flag; rejected {opt!r}"}
        cmd.append(opt)
    # -lgcc is REQUIRED: the cooperative scheduler does 64-bit division
    # (__aeabi_uldivmod) for bw_now, and the compiler may emit other
    # runtime helpers for shifts and multiplies.
    startup = []
    if spec.get("startup"):
        startup_src = os.path.join(work, spec["startup"])
        shutil.copy2(os.path.join(BASE_DIR, spec["startup"]), startup_src)
        startup = [startup_src]
        cmd += [f"-DBW_VECTOR_COUNT={int(spec['vectors'])}",
                "-Wl,--entry=Reset_Handler"]
    cmd += ["-o", elf, src, *startup, "-lgcc"]

    try:
        result = subprocess.run(cmd, capture_output=True, text=True,
                                timeout=COMPILE_TIMEOUT, cwd=work, env=env)
    except subprocess.TimeoutExpired:
        shutil.rmtree(work, ignore_errors=True)
        return {"success": False, "error": f"compile timed out after {COMPILE_TIMEOUT}s"}

    log = ((result.stdout or "") + (result.stderr or "")).replace(work + os.sep, "")
    # The linker emits "LOAD segment with RWX permissions" for the SRAM
    # image — harmless, expected, not worth suppressing because doing so
    # would also hide real warnings.
    if result.returncode != 0 or not os.path.exists(elf):
        shutil.rmtree(work, ignore_errors=True)
        return {"success": False, "error": log.strip() or "compilation failed",
                "log": log, "c": generated_c, "stage": "compile"}

    try:
        objcopy = os.path.join(bin_dir, "arm-none-eabi-objcopy")
        objdump = os.path.join(bin_dir, "arm-none-eabi-objdump")
        origin = spec.get("origin", 0x20000000)

        # Check the ELF entry point: main must land at the origin for the
        # emulator (which jumps to 0x20000000 on reset). Thumb bit (bit 0)
        # is expected and stripped for the comparison.
        try:
            hdr = subprocess.run(
                [objdump, "-f", elf], capture_output=True, text=True,
                timeout=10, env=env)
            m = re.search(r"start address\s+0x([0-9a-fA-F]+)", hdr.stdout or "")
            entry = int(m.group(1), 16) if m else None
            # Vector-table images (the F0) boot via words 0/1 of the image,
            # not by jumping to the origin — the check is pico-layout only.
            if "ld" not in spec and entry is not None and (entry & ~1) != origin:
                shutil.rmtree(work, ignore_errors=True)
                return {"success": False, "stage": "link",
                        "error": f"ELF entry 0x{entry:08x} is not at the SRAM "
                                 f"origin 0x{origin:08x}. main must be the "
                                 f"first function — check the linker script.",
                        "log": log, "c": generated_c}
        except (OSError, subprocess.SubprocessError):
            entry = None

        # Raw binary: text + rodata + data, contiguous. bss is NOT in the
        # file — the emulator zero-fills SRAM.
        out = os.path.join(work, "main.bin")
        subprocess.run([objcopy, "-O", "binary", elf, out],
                       capture_output=True, timeout=10, env=env)
        if not os.path.exists(out):
            return {"success": False, "error": "arm-none-eabi-objcopy produced no image",
                    "log": log, "c": generated_c}
        with open(out, "rb") as handle:
            blob = handle.read()

        # Size report
        mem = ""
        try:
            sized = subprocess.run(
                [os.path.join(bin_dir, "arm-none-eabi-size"), elf],
                capture_output=True, text=True, timeout=10, env=env)
            mem = sized.stdout or ""
        except (OSError, subprocess.SubprocessError):
            mem = ""

        # Symbol extraction: same objdump -t + --dwarf=decodedline as AVR.
        # ARM addresses are absolute — no 0x800000 strip (avr_symtab handles
        # this via its DATA_VMA constant; for ARM we use arm_symtab which
        # has DATA_VMA = 0).
        symbols = None
        symbols_error = None
        if req.symbols:
            try:
                nm = subprocess.run(
                    [objdump, "-t", elf],
                    capture_output=True, text=True, timeout=10, env=env)
                decoded = subprocess.run(
                    [objdump, "--dwarf=decodedline", elf],
                    capture_output=True, text=True, timeout=15, env=env)
                import avr_symtab
                try:
                    symbols = avr_symtab.build_symbol_table(
                        nm.stdout or "", decoded.stdout or "", req.code,
                        f_cpu=125000000, mcu="rp2040",
                        data_vma_override=0)
                except Exception as inner:
                    head = lambda t: " / ".join((t or "").splitlines()[3:14])[:600]
                    raise RuntimeError(
                        f"{inner} [objdump-t: {head(nm.stdout) or head(nm.stderr) or 'EMPTY'}]"
                        f" [decodedline: {head(decoded.stdout) or head(decoded.stderr) or 'EMPTY'}]")
            except Exception as exc:  # noqa: BLE001 - reported, never fatal
                symbols_error = str(exc)

        listing = None
        listing_artifact = None
        if req.disassemble:
            import listing as listing_mod
            listing_artifact = listing_mod.from_objdump(
                bin_dir, "arm-none-eabi", elf, env, "arm-gcc")
            listing = listing_artifact.get("asm")
            if not listing:
                listing = f"(disassembly failed: {listing_artifact.get('error', 'unknown')})"

        lines = None
        if req.lines:
            # The raw line table, as for riscv32-gcc: Brickwright's Code reads
            # its breakpoint and step sites from it. Never fatal.
            try:
                decoded = subprocess.run([objdump, "--dwarf=decodedline", elf], capture_output=True,
                                         text=True, timeout=15, env=env)
                if decoded.returncode == 0 and len(decoded.stdout) <= RISCV_LINE_TABLE_LIMIT:
                    lines = {"file": "main.c", "decodedLine": decoded.stdout.replace(work + os.sep, "")}
                else:
                    log += f"\n(no line table: objdump exited {decoded.returncode})"
            except (OSError, subprocess.TimeoutExpired) as exc:
                log += f"\n(no line table: {exc})"

        return {
            "success": True,
            **({"lines": lines} if lines is not None else {}),
            "c": generated_c,
            "translated": None,
            "unresolved": None,
            "warnings": None,
            "disassembly": listing,
            "listing": listing_artifact,
            "base64": base64.b64encode(blob).decode("ascii"),
            "filename": f"{stem}.bin",
            "bytes": len(blob),
            "log": log,
            "memory": mem,
            "symbols": symbols,
            "symbols_error": symbols_error,
            "toolchain": "arm-none-eabi-gcc",
            "mcu": spec.get("chip", "rp2040"),
            "origin": origin,
            "entry": entry,
        }
    finally:
        shutil.rmtree(work, ignore_errors=True)


def cc65_env(bin_dir: str) -> dict:
    """Subprocess env for the cc65 tools: CC65_HOME points at the bundle
    root so cc65 finds include/, ca65 asminc/ and ld65 lib/ — the flat
    layout the vendored cc65/ directory (and its /tmp stage) uses. A
    system cc65 (local dev) keeps its own defaults when no bundle root
    exists next to its bin dir."""
    env = dict(os.environ)
    root = os.path.dirname(bin_dir)
    # none.lib specifically, not just any lib/ — Homebrew's bin dir sits
    # under a prefix whose lib/ is the GENERAL one, and claiming it as
    # CC65_HOME would send ld65 looking for none.lib where it never is.
    if os.path.exists(os.path.join(root, "lib", "none.lib")):
        env["CC65_HOME"] = root
    return env


def _ihex_from_bin(blob: bytes, origin: int) -> str:
    """Intel HEX for a flat binary at a 16-bit origin — 16-byte records
    plus EOF, so /flash-style consumers can stay format-agnostic."""
    lines = []
    for offset in range(0, len(blob), 16):
        chunk = blob[offset:offset + 16]
        addr = origin + offset
        rec = bytes([len(chunk), (addr >> 8) & 0xff, addr & 0xff, 0x00]) + chunk
        checksum = (-sum(rec)) & 0xff
        lines.append(":" + rec.hex().upper() + f"{checksum:02X}")
    lines.append(":00000001FF")
    return "\n".join(lines) + "\n"


def build_6502(req: CompileReq, generated_c: str | None,
               stem: str = "main") -> dict:
    """Compile C for the EATER6502 machine with cc65 and return the ROM.

    The pipeline is sb3-creator's reference/6502-target, verbatim:
        cc65 -t none --cpu 65C02 -O  ->  ca65 x2  ->  ld65 -C eater.cfg
    yielding a raw 32 KB ROM image loaded at $8000, vectors included.
    Same response shape as every other path — base64 image, filename,
    bytes, log — so clients learn nothing new.
    """
    refusal = reject_path_options(req.options)
    if refusal:
        return refusal

    bin_dir = stage_cc65()
    if bin_dir is None or not (
            os.path.exists(os.path.join(bin_dir, "cc65"))
            or shutil.which("cc65")):
        return {"success": False, "stage": "compile",
                "error": "no cc65 C compiler available; the cc65/ bundle in "
                         "this deployment lacks the cc65 binary and none is "
                         "on PATH",
                "c": generated_c}
    env = cc65_env(bin_dir)

    def tool(name):
        p = os.path.join(bin_dir, name)
        return p if os.path.exists(p) else name

    work = os.path.join(tempfile.gettempdir(), f"build-{uuid.uuid4().hex}")
    os.makedirs(work, exist_ok=True)
    src = os.path.join(work, "main.c")
    with open(src, "w", encoding="utf-8") as handle:
        handle.write(req.code)
    for name in req.defines:
        if not name.replace("_", "").isalnum():
            shutil.rmtree(work, ignore_errors=True)
            return {"success": False, "error": f"bad define name: {name!r}"}

    def run(cmd):
        return subprocess.run(cmd, capture_output=True, text=True,
                              timeout=COMPILE_TIMEOUT, cwd=work, env=env)

    import assemble as asm_mod
    try:
        # C -> assembly. -O is the reference flag set; the volatile-read
        # pitfall it creates is handled in the EMITTER (the static
        # volatile sink), not by weakening optimization here.
        asm = os.path.join(work, "main.s")
        # With `lines`, cc65 -g and ca65 -g carry the C line records and
        # ld65 --dbgfile resolves them to addresses; the ROM is unchanged.
        debug = ["-g"] if req.lines else []
        cc_cmd = [tool("cc65"), "-t", "none", "--cpu", "65C02", "-O", *debug,
                  "-o", asm]
        for name, value in req.defines.items():
            cc_cmd.append(f"-D{name}" if value is None else f"-D{name}={value}")
        result = run(cc_cmd + [src])
        log = ((result.stdout or "") + (result.stderr or "")).replace(work + os.sep, "")
        if result.returncode != 0 or not os.path.exists(asm):
            return {"success": False, "stage": "compile",
                    "errors": asm_mod._parse_ca65_errors(log, "main.c") or
                              [{"line": 0, "message": log.strip() or "cc65 failed"}],
                    "error": log.strip() or "cc65 failed",
                    "log": log, "c": generated_c}

        obj = os.path.join(work, "main.o")
        result = run([tool("ca65"), "--cpu", "65C02", *debug, "-o", obj, asm])
        log += ((result.stdout or "") + (result.stderr or "")).replace(work + os.sep, "")
        if result.returncode != 0:
            return {"success": False, "stage": "assemble",
                    "error": log.strip() or "ca65 failed", "log": log,
                    "c": generated_c}
        crt_obj = os.path.join(work, "crt0.o")
        result = run([tool("ca65"), "--cpu", "65C02", "-o", crt_obj,
                      os.path.join(BASE_DIR, "crt0.s")])
        log += ((result.stdout or "") + (result.stderr or "")).replace(work + os.sep, "")
        if result.returncode != 0:
            return {"success": False, "stage": "assemble",
                    "error": log.strip() or "ca65 (crt0) failed", "log": log,
                    "c": generated_c}

        # Link: crt0 first (STARTUP order), none.lib for the runtime
        # helpers — absolute path from the bundle root (or the system
        # share for a PATH toolchain), no search ambiguity.
        root = env.get("CC65_HOME")
        if root:
            none_lib = os.path.join(root, "lib", "none.lib")
        else:
            cc_path = shutil.which("cc65") or tool("cc65")
            none_lib = os.path.normpath(os.path.join(
                os.path.dirname(cc_path), "..", "share", "cc65", "lib", "none.lib"))
        rom = os.path.join(work, "main.rom")
        labels = os.path.join(work, "main.lbl")
        result = run([tool("ld65"), "-C", os.path.join(BASE_DIR, "eater.cfg"),
                      "-Ln", labels,
                      *(["--dbgfile", os.path.join(work, "main.dbg")] if req.lines else []),
                      "-o", rom, crt_obj, obj, none_lib])
        log += ((result.stdout or "") + (result.stderr or "")).replace(work + os.sep, "")
        if result.returncode != 0 or not os.path.exists(rom):
            return {"success": False, "stage": "link",
                    "error": log.strip() or "ld65 failed", "log": log,
                    "c": generated_c}

        with open(rom, "rb") as handle:
            blob = handle.read()
        symbols = None
        if req.symbols and os.path.exists(labels):
            # ld65 -Ln: "al 00XXXX .name" — the 6502's plain-text symbol
            # side-channel, enough for the debugger's label view.
            symbols = {}
            with open(labels, encoding="utf-8") as handle:
                for line in handle:
                    parts = line.split()
                    if len(parts) == 3 and parts[0] == "al":
                        symbols[parts[2].lstrip(".")] = int(parts[1], 16)

        if req.format == "bin":
            payload, name = blob, f"{stem}.rom"
            body = {"base64": base64.b64encode(payload).decode("ascii")}
        else:
            text = _ihex_from_bin(blob, 0x8000)
            payload, name = text.encode(), f"{stem}.hex"
            body = {"hex": text,
                    "base64": base64.b64encode(payload).decode("ascii")}

        return {
            "success": True,
            "c": generated_c,
            **body,
            "filename": name,
            "bytes": len(blob),
            "origin": 0x8000,
            "log": log,
            "symbols": symbols,
            "toolchain": "cc65",
            "mcu": "eater6502",
            **({"lines": lines} if (lines := _cc65_dbg_lines(os.path.join(work, "main.dbg"))
                                    if req.lines else None) else {}),
        }
    except subprocess.TimeoutExpired:
        return {"success": False, "error": f"compile timed out after {COMPILE_TIMEOUT}s"}
    finally:
        shutil.rmtree(work, ignore_errors=True)


_CC65_DBG_ROWS = ("file\t", "seg\t", "span\t", "line\t", "scope\t")


def _cc65_dbg_lines(path: str) -> dict | None:
    """The rows of ld65's debug file that place C lines: file, seg, span,
    line and scope. File names keep only their base name and lose their
    mtimes (no host paths in the response). None when there is no file."""
    if not os.path.exists(path):
        return None
    with open(path, encoding="utf-8", errors="replace") as handle:
        rows = [row for row in handle.read().splitlines() if row.startswith(_CC65_DBG_ROWS)]
    rows = [re.sub(r',mtime=0x[0-9A-Fa-f]+', "", re.sub(r'name="[^"]*[\\/]([^"\\/]+)"', r'name="\1"', row))
            if row.startswith("file\t") else row for row in rows]
    text = "\n".join(rows) + "\n"
    if len(text) > RISCV_LINE_TABLE_LIMIT:
        return None
    return {"file": "main.c", "format": "cc65-dbg", "dbg": text}


_Z80_MAP_SYMBOL = re.compile(r"^\s+([0-9A-Fa-f]{8})\s+(\S+)\s+\S+\s*$")


def _parse_z80_map_symbols(text: str) -> dict:
    """Final addresses out of sdldz80's .map.

    The .sym next to it carries RELOCATABLE offsets (`_main = 000026 GR`),
    which is a different number from the one a debugger needs. The .map's
    per-area "Value / Global / Global Defined In Module" blocks carry the
    linked addresses, so those are what is read here.
    """
    symbols = {}
    for row in text.splitlines():
        m = _Z80_MAP_SYMBOL.match(row)
        if not m:
            continue
        name = m.group(2)
        if name.startswith("."):
            continue
        symbols[name] = int(m.group(1), 16)
    return symbols


def _parse_sdcc_errors(text: str, src_basename: str) -> list[dict]:
    """sdcc's own diagnostics: `main.c:12: error 20: message`.

    Same shape as assemble.py's `_parse_sdas_errors` output ({line, message})
    so a caller reads one error format across every chain. Linker complaints
    (`?ASlink-Error-Undefined Global '_x'`) have no line and come back as 0,
    which is exactly how the sdas path reports them.
    """
    errors = []
    for m in re.finditer(r"^(.+?):(\d+):\s*(?:error|warning|syntax error)\b[^:]*:?\s*(.*)$",
                         text, re.M | re.I):
        if src_basename not in m.group(1):
            continue
        errors.append({"line": int(m.group(2)),
                       "message": (m.group(3) or "").strip() or m.group(0).strip()})
    for m in re.finditer(r"^\?ASlink-\w+-.+", text, re.M):
        errors.append({"line": 0, "message": m.group(0).strip()})
    return errors


_CDB_LINE_ROWS = re.compile(r"^(?:L:C\$|F:|L:G\$|L:XG\$)")


def _sdcc_cdb_lines(path: str) -> dict | None:
    """The rows of sdcc's .cdb that place C lines: `L:C$file$line$...:addr`
    plus the function records (F:, L:G$ entry, L:XG$ end). None when sdcc
    wrote no .cdb; the image still runs, without source stops."""
    if not os.path.exists(path):
        return None
    with open(path, encoding="utf-8", errors="replace") as handle:
        rows = [row for row in handle.read().splitlines() if _CDB_LINE_ROWS.match(row)]
    text = "\n".join(rows) + "\n"
    if len(text) > RISCV_LINE_TABLE_LIMIT:
        return None
    return {"file": "main.c", "format": "sdcc-cdb", "cdb": text}


def build_z80(req: CompileReq, spec: dict, generated_c: str | None,
              stem: str = "main") -> dict:
    """Compile C for the Z80 bench with `sdcc -mz80` and return the ROM.

    One toolchain call: sdcc drives sdcpp, its z80 backend, sdasz80 and
    sdldz80 itself, so unlike the cc65 path there is nothing to sequence
    here. What this function owns is the MEMORY MAP (see Z80_TARGETS) and
    the response shape, which is the 6502 path's: base64 image, filename,
    bytes, origin, log -- plus `hex`, because sdldz80's native output IS
    Intel HEX and handing back a re-encoded copy of it would be silly.

    `listing` and `stages` are gated behind `disassemble`, as on the 8051
    path, and both come from the EXISTING z80 parsers (listing.from_sdcc_rst
    over the .lst, stages.stages_z80 over the .lst + .sym) rather than a
    second copy of them.
    """
    refusal = reject_path_options(req.options)
    if refusal:
        return refusal
    if req.format not in ("ihx", "hex", "bin"):
        return {"success": False, "error": "format must be ihx, hex or bin",
                "c": generated_c}

    stage_toolchain()
    sdcc_dir = sdcc_bin_dir()
    sdcc = os.path.join(sdcc_dir, "sdcc")
    if not os.path.exists(sdcc) and not shutil.which("sdcc"):
        return {"success": False, "stage": "compile",
                "error": "no sdcc available for the z80 target",
                "c": generated_c}

    work = os.path.join(tempfile.gettempdir(), f"build-{uuid.uuid4().hex}")
    os.makedirs(work, exist_ok=True)
    src = os.path.join(work, "main.c")
    with open(src, "w", encoding="utf-8") as handle:
        handle.write(req.code)

    cmd = [sdcc, "-mz80", "--std-c99",
           "--code-loc", f"0x{spec['code_loc']:04x}",
           "--data-loc", f"0x{spec['data_loc']:04x}"]
    if req.fosc:
        cmd.append(f"-DFOSC_HZ={int(req.fosc)}UL")
    for name, value in req.defines.items():
        if not name.replace("_", "").isalnum():
            shutil.rmtree(work, ignore_errors=True)
            return {"success": False, "error": f"bad define name: {name!r}"}
        cmd.append(f"-D{name}" if value is None else f"-D{name}={value}")
    for index, opt in enumerate(req.options):
        opt = str(opt)
        if opt.startswith("-"):
            cmd.append(opt)
            continue
        if index == 0 or not VALUE_RE.fullmatch(opt):
            shutil.rmtree(work, ignore_errors=True)
            return {"success": False,
                    "error": f"options must be flags, or plain values following "
                             f"a flag; rejected {opt!r}"}
        cmd.append(opt)
    if req.lines:
        # --debug only adds the .cdb/.adb side files; the image is unchanged.
        cmd.append("--debug")
    cmd += ["-o", os.path.join(work, "main.ihx"), src]

    env = dict(os.environ, PATH=sdcc_dir + os.pathsep + os.environ.get("PATH", ""))
    try:
        result = subprocess.run(cmd, capture_output=True, text=True,
                                timeout=COMPILE_TIMEOUT, cwd=work, env=env)
    except subprocess.TimeoutExpired:
        shutil.rmtree(work, ignore_errors=True)
        return {"success": False,
                "error": f"compile timed out after {COMPILE_TIMEOUT}s",
                "c": generated_c}

    log = ((result.stdout or "") + (result.stderr or "")).replace(work + os.sep, "")
    ihx = os.path.join(work, "main.ihx")
    try:
        if result.returncode != 0 or not os.path.exists(ihx):
            return {"success": False, "stage": "compile",
                    "errors": _parse_sdcc_errors(log, "main.c") or
                              [{"line": 0, "message": log.strip()
                                or "sdcc -mz80 failed"}],
                    "error": log.strip() or "sdcc -mz80 failed",
                    "log": log, "c": generated_c}

        with open(ihx, encoding="utf-8") as handle:
            hex_text = handle.read()

        if req.format == "ihx":
            blob, name = hex_text.encode(), f"{stem}.ihx"
        elif req.format == "hex":
            packed = subprocess.run([os.path.join(sdcc_dir, "packihx"), ihx],
                                    capture_output=True, text=True, timeout=10)
            hex_text = packed.stdout or hex_text
            blob, name = hex_text.encode(), f"{stem}.hex"
        else:
            # makebin -s 32768: the bench's ROM is a 32 KB part and the
            # burner wants the whole window, exactly as assemble_z80 does it.
            made = subprocess.run(
                [os.path.join(sdcc_dir, "makebin"), "-s", str(spec["rom"]), ihx],
                capture_output=True, timeout=10)
            blob, name = made.stdout, f"{stem}.bin"

        symbols = None
        map_path = os.path.join(work, "main.map")
        if req.symbols and os.path.exists(map_path):
            with open(map_path, encoding="utf-8", errors="replace") as handle:
                symbols = _parse_z80_map_symbols(handle.read())

        listing_artifact = None
        stages_payload = None
        lst_path = os.path.join(work, "main.lst")
        if req.disassemble:
            import listing as listing_mod
            import stages as stages_mod
            listing_artifact = listing_mod.from_sdcc_rst(lst_path)
            lst_text = sym_text = ""
            if os.path.exists(lst_path):
                with open(lst_path, encoding="utf-8", errors="replace") as handle:
                    lst_text = handle.read()
            sym_path = os.path.join(work, "main.sym")
            if os.path.exists(sym_path):
                with open(sym_path, encoding="utf-8", errors="replace") as handle:
                    sym_text = handle.read()
            asm_path = os.path.join(work, "main.asm")
            asm_text = ""
            if os.path.exists(asm_path):
                with open(asm_path, encoding="utf-8", errors="replace") as handle:
                    asm_text = handle.read()
            stages_payload = stages_mod.stages_z80(asm_text, lst_text, sym_text)

        return {
            "success": True,
            "c": generated_c,
            "hex": hex_text if req.format != "bin" else None,
            "base64": base64.b64encode(blob).decode("ascii"),
            "filename": name,
            "bytes": len(blob),
            "origin": 0x0000,
            "errors": _parse_sdcc_errors(log, "main.c"),
            "listing": listing_artifact,
            "symbols": symbols,
            "log": log,
            "toolchain": "sdcc-z80",
            "mcu": spec["mcu"],
            **({"stages": stages_payload} if stages_payload else {}),
            **({"lines": _sdcc_cdb_lines(os.path.join(work, "main.cdb"))} if req.lines else {}),
        }
    finally:
        shutil.rmtree(work, ignore_errors=True)


def build_z80_cpm(req: CompileReq) -> dict:
    """Link a transient program for the CP/M program entry and BDOS vector."""
    if req.language.lower() != "c" or req.format != "bin" or req.options or req.defines:
        return {"success": False, "error": "CP/M accepts C and emits a .COM image with a fixed linker layout"}
    stage_toolchain()
    sdcc_dir = sdcc_bin_dir()
    env = dict(os.environ, PATH=sdcc_dir + os.pathsep + os.environ.get("PATH", ""))
    runtime = os.path.join(os.path.dirname(os.path.abspath(__file__)), "cpm-crt0.s")
    with tempfile.TemporaryDirectory(prefix="bw-cpm-") as work:
        shutil.copyfile(runtime, os.path.join(work, "crt0.s"))
        with open(os.path.join(work, "main.c"), "w", encoding="utf-8") as source:
            source.write(req.code)
        log = ""
        # With `lines`, sdcc --debug writes its line records into the
        # assembly, the assembler keeps them (-y) and the link resolves them
        # to absolute addresses in main.cdb; the image is unchanged.
        debug = ["--debug"] if req.lines else []
        commands = [
            ["sdcc", "-mz80", "--std-c99", *debug, "-S", "main.c"],
            ["sdasz80", "-ogy" if req.lines else "-og", "main.rel", "main.asm"],
            ["sdasz80", "-o", "crt0.rel", "crt0.s"],
            ["sdcc", "-mz80", *debug, "--no-std-crt0", "--code-loc", "0x0100",
             "--data-loc", "0", "crt0.rel", "main.rel", "-o", "main.ihx"],
        ]
        try:
            for command in commands:
                result = subprocess.run(command, cwd=work, env=env, capture_output=True,
                                        text=True, timeout=COMPILE_TIMEOUT)
                log += ((result.stdout or "") + (result.stderr or "")).replace(work + os.sep, "")
                if result.returncode:
                    return {"success": False, "stage": "compile", "log": log,
                            "error": log.strip() or "SDCC could not compile the CP/M program"}
                if command[0] == "sdcc" and "-S" in command:
                    with open(os.path.join(work, "main.asm"), encoding="utf-8") as assembly:
                        if re.search(r"(?i)(?<![\w.])\.(?:include|incbin|define|macro|irp|irpc|rept)\b", assembly.read()):
                            return {"success": False, "error": "CP/M inline assembly cannot read files or expand assembler macros"}
            with open(os.path.join(work, "main.map"), encoding="utf-8") as link_map:
                # Leave space for the transient stack and CP/M itself, including
                # for uninitialized data absent from the emitted HEX records.
                for addr, size in re.findall(r"^\S+\s+([0-9A-F]{8})\s+([0-9A-F]{8})\s*=", link_map.read(), re.M):
                    if int(size, 16) and int(addr, 16) + int(size, 16) > 0xD000:
                        return {"success": False, "error": "CP/M program and data exceed the $0100–$CFFF area"}
            packed = subprocess.run(["makebin", "-p", "-s", str(0xD000), "main.ihx"],
                                    cwd=work, env=env, capture_output=True, timeout=COMPILE_TIMEOUT)
            image = packed.stdout[0x100:]
            if packed.returncode or not image:
                return {"success": False, "error": "SDCC did not produce a valid CP/M image",
                        "log": packed.stderr.decode("utf-8", errors="replace")}
            lines = _sdcc_cdb_lines(os.path.join(work, "main.cdb")) if req.lines else None
        except (OSError, subprocess.TimeoutExpired):
            return {"success": False, "error": "CP/M compiler tools are unavailable or timed out"}
        result = {"success": True, "base64": base64.b64encode(image).decode("ascii"),
                  "filename": "main.com", "bytes": len(image), "origin": 0x0100,
                  "toolchain": "sdcc-z80-cpm", "log": log}
        if lines:
            result["lines"] = lines
        return result


def _fosc_from_source(code: str) -> int | None:
    """The clock, read back out of the source.

    The pseudocode path deliberately clears `fosc` on the request because the
    CLOCK line already baked it into the generated C, and defining it twice is
    a warning at best. The symbol table still wants the number, and the C is
    where it now lives.
    """
    m = re.search(r"^\s*#define\s+FOSC_HZ\s+(\d+)", code, re.M)
    return int(m.group(1)) if m else None


def build_riscv(req: CompileReq, spec: dict, generated_c: str | None,
                stem: str = "main") -> dict:
    """Compile C for RV32IM by running shecc as WebAssembly (see riscv_cc.py).

    Same base response shape as the other toolchains — base64 image, filename,
    bytes, log, memory — plus ``entry`` and an ``image`` of {entry, segments}
    (each segment base64). The image is not a flashable HEX/binary: it is the
    PT_LOAD picture an emulated RV32 machine boots, so there is no objcopy and
    no symbol/disassembly path (shecc ships neither).
    """
    refusal = reject_path_options(req.options)
    if refusal:
        return refusal

    if not riscv_cc.available():
        return {"success": False, "stage": "compile",
                "error": "no RISC-V compiler available; riscv/riscv-cc.wasm is "
                         "not vendored in this deployment, or wasmtime is not "
                         "installed",
                "c": generated_c}

    try:
        ok, elf, log = riscv_cc.compile_c(req.code)
    except riscv_cc.RiscvUnavailable as exc:
        return {"success": False, "stage": "compile",
                "error": f"the RISC-V compiler could not run: {exc}",
                "c": generated_c}
    if not ok:
        return {"success": False, "stage": "compile", "error": log or "compilation failed",
                "log": log, "c": generated_c}

    try:
        image = riscv_cc.elf32_to_image(elf)
    except ValueError as exc:
        return {"success": False, "stage": "compile",
                "error": f"the compiler produced no loadable image: {exc}",
                "log": log, "c": generated_c}

    total = sum(len(s["bytes"]) for s in image["segments"])
    mem = (f"RV32 image: {total} bytes across {len(image['segments'])} segment(s), "
           f"entry 0x{image['entry']:x}")
    return {
        "success": True,
        "c": generated_c,
        "translated": None,
        "unresolved": None,
        "warnings": None,
        "disassembly": None,
        "listing": None,
        "base64": base64.b64encode(elf).decode("ascii"),
        "filename": f"{stem}.elf",
        "bytes": len(elf),
        "log": log,
        "memory": mem,
        "symbols": None,
        "symbols_error": None,
        "toolchain": "shecc",
        "mcu": spec["mcu"],
        "entry": image["entry"],
        # The loadable image, ready for the RV32 machine: each segment's bytes
        # base64-encoded at its virtual address. A client without an ELF parser
        # uses this directly; one with a parser can re-derive it from base64.
        "image": {
            "entry": image["entry"],
            "segments": [
                {"addr": s["addr"], "bytes": base64.b64encode(s["bytes"]).decode("ascii")}
                for s in image["segments"]
            ],
        },
    }


# The largest decoded line table returned beside a riscv32-gcc image (characters).
RISCV_LINE_TABLE_LIMIT = 4 * 1024 * 1024


def build_riscv_gcc(req: CompileReq, spec: dict, generated_c: str | None,
                    stem: str = "main") -> dict:
    """Compile ARBITRARY C for RV32 with the native gcc + picolibc bundle.

    The full-C companion to build_riscv (shecc's subset): floats, malloc,
    qsort, math.h, string.h. Same {entry, segments} image an emulated RV32IM
    machine boots — the difference is the compiler. Freestanding: the tiny
    startup + picolibc console live in riscv-gcc/runtime/ over the machine's
    ECALL ABI, so there is no hosted libc syscall layer and no execution here.
    """
    refusal = reject_path_options(req.options)
    if refusal:
        return refusal

    bin_dir = stage_riscv_gcc()
    if bin_dir is None:
        return {"success": False, "stage": "compile",
                "error": "no RISC-V gcc toolchain available; the riscv-gcc/ bundle "
                         "is not vendored in this deployment and no "
                         "riscv64-unknown-elf-gcc is on PATH",
                "c": generated_c}

    root = os.path.dirname(bin_dir)
    runtime = os.path.join(root, "runtime")
    picoinc = os.path.join(root, "picolibc", "include")
    picolib = os.path.join(root, "picolibc", "lib")
    deps = os.path.join(root, "lib-deps")
    env = dict(os.environ)
    if os.path.isdir(deps):
        env["LD_LIBRARY_PATH"] = deps + os.pathsep + env.get("LD_LIBRARY_PATH", "")

    work = os.path.join(tempfile.gettempdir(), f"build-{uuid.uuid4().hex}")
    os.makedirs(work, exist_ok=True)
    try:
        src = os.path.join(work, "main.c")
        with open(src, "w", encoding="utf-8") as handle:
            handle.write(req.code)
        elf = os.path.join(work, f"{stem}.elf")
        cmd = [os.path.join(bin_dir, "riscv64-unknown-elf-gcc"),
               "-march=rv32imac", "-mabi=ilp32", "-Os",
               "-ffunction-sections", "-fdata-sections", "-Wl,--gc-sections",
               "-nostdlib", "-isystem", picoinc,
               "-T", os.path.join(runtime, "riscv-cc.ld"),
               os.path.join(runtime, "crt0.S"), os.path.join(runtime, "console.c"), src]
        for name, val in (req.defines or {}).items():
            cmd.append(f"-D{name}" + (f"={val}" if val is not None else ""))
        cmd += list(req.options or [])
        if req.lines:
            cmd.append("-g")
        cmd += ["-L" + picolib, "-lc", "-lm", "-lgcc", "-o", elf]
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True,
                                  timeout=COMPILE_TIMEOUT, cwd=work, env=env)
        except subprocess.TimeoutExpired:
            return {"success": False, "error": f"compile timed out after {COMPILE_TIMEOUT}s"}
        log = (proc.stdout + proc.stderr).replace(work + os.sep, "")
        if proc.returncode != 0 or not os.path.exists(elf):
            return {"success": False, "stage": "compile",
                    "error": log or "compilation failed", "log": log, "c": generated_c}
        with open(elf, "rb") as handle:
            elf_bytes = handle.read()
        try:
            image = riscv_cc.elf32_to_image(elf_bytes)
        except ValueError as exc:
            return {"success": False, "stage": "compile",
                    "error": f"the compiler produced no loadable image: {exc}",
                    "log": log, "c": generated_c}
        lines = None
        if req.lines:
            # The bundle's own objdump (binutils 2.32), as for the other GCC
            # targets' symbol tables. A failure is reported, never fatal: the
            # image still runs, without source stops.
            objdump = os.path.join(bin_dir, "riscv64-unknown-elf-objdump")
            try:
                decoded = subprocess.run([objdump, "--dwarf=decodedline", elf], capture_output=True,
                                         text=True, timeout=15, env=env)
                if decoded.returncode == 0 and len(decoded.stdout) <= RISCV_LINE_TABLE_LIMIT:
                    lines = {"file": "main.c", "decodedLine": decoded.stdout.replace(work + os.sep, "")}
                else:
                    log += f"\n(no line table: objdump exited {decoded.returncode})"
            except (OSError, subprocess.TimeoutExpired) as exc:
                log += f"\n(no line table: {exc})"
        total = sum(len(s["bytes"]) for s in image["segments"])
        mem = (f"RV32 image: {total} bytes across {len(image['segments'])} segment(s), "
               f"entry 0x{image['entry']:x}")
        return {
            "success": True, "c": generated_c, "translated": None, "unresolved": None,
            "warnings": None, "disassembly": None, "listing": None,
            "base64": base64.b64encode(elf_bytes).decode("ascii"),
            "filename": f"{stem}.elf", "bytes": len(elf_bytes), "log": log, "memory": mem,
            "symbols": None, "symbols_error": None,
            "toolchain": "riscv64-unknown-elf-gcc", "mcu": spec["mcu"],
            "entry": image["entry"],
            **({"lines": lines} if lines is not None else {}),
            "image": {
                "entry": image["entry"],
                "segments": [
                    {"addr": s["addr"], "bytes": base64.b64encode(s["bytes"]).decode("ascii")}
                    for s in image["segments"]
                ],
            },
        }
    finally:
        shutil.rmtree(work, ignore_errors=True)


def build_esp8266(req: CompileReq, spec: dict, generated_c: str | None,
                  stem: str = "main") -> dict:
    """Compile a C sketch for the ESP8266 against the blob-free bw8266 runtime.

    The flags are the ones CrispStrobe/esp8266js's own CI builds its sketches
    with: freestanding, no start files, no C library, long calls and text
    literals for the LX106, -Werror. The link is runtime.c + arduino.c + the
    sketch + libgcc and nothing else, and the ELF becomes a flash image
    (boot image + any flash-mapped code) via esp8266_image.py.
    """
    refusal = reject_path_options(req.options)
    if refusal:
        return refusal

    bin_dir = stage_xtensa_gcc()
    if bin_dir is None:
        return {"success": False, "stage": "compile",
                "error": "no ESP8266 gcc toolchain available; the xtensa-lx106-gcc/ "
                         "bundle is not vendored in this deployment and no "
                         "xtensa-lx106-elf-gcc is on PATH",
                "c": generated_c}

    rt = SRC_ESP8266_RUNTIME
    work = os.path.join(tempfile.gettempdir(), f"build-{uuid.uuid4().hex}")
    os.makedirs(work, exist_ok=True)
    try:
        src = os.path.join(work, "main.c")
        with open(src, "w", encoding="utf-8") as handle:
            handle.write(req.code)
        elf = os.path.join(work, f"{stem}.elf")
        cmd = [os.path.join(bin_dir, "xtensa-lx106-elf-gcc"),
               "-Os", "-ffreestanding", "-nostdlib", "-nostartfiles",
               "-mlongcalls", "-mtext-section-literals",
               "-Wall", "-Wextra", "-Werror",
               "-I", rt, "-I", os.path.join(rt, "arduino"),
               "-T", os.path.join(rt, "bw8266.ld"), "-L", rt]
        for name, val in (req.defines or {}).items():
            cmd.append(f"-D{name}" + (f"={val}" if val is not None else ""))
        cmd += list(req.options or [])
        cmd += [os.path.join(rt, "runtime.c"), os.path.join(rt, "arduino", "arduino.c"),
                src, "-lgcc", "-o", elf]
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True,
                                  timeout=COMPILE_TIMEOUT, cwd=work)
        except subprocess.TimeoutExpired:
            return {"success": False, "error": f"compile timed out after {COMPILE_TIMEOUT}s"}
        log = (proc.stdout + proc.stderr).replace(work + os.sep, "").replace(rt + os.sep, "")
        if proc.returncode != 0 or not os.path.exists(elf):
            return {"success": False, "stage": "compile",
                    "error": log or "compilation failed", "log": log, "c": generated_c}
        with open(elf, "rb") as handle:
            elf_bytes = handle.read()
        try:
            out = esp8266_image.elf2image(elf_bytes)
        except (ValueError, struct.error) as exc:
            return {"success": False, "stage": "link",
                    "error": f"the linked program is not a placeable ESP8266 image: {exc}",
                    "log": log, "c": generated_c}
        image = out["image"]
        ram = sum(n for _a, n in out["segments"])
        mem = (f"ESP8266 image: {len(image)} bytes (boot image {out['boot_length']} B, "
               f"{len(out['segments'])} RAM segment(s) {ram} B"
               + (f", {sum(n for _a, n, _o in out['mapped'])} B flash-mapped" if out["mapped"] else "")
               + f"), entry 0x{out['entry']:x}; ELF {len(elf_bytes)} B")
        return {
            "success": True, "c": generated_c, "translated": None, "unresolved": None,
            "warnings": None, "disassembly": None, "listing": None,
            "base64": base64.b64encode(image).decode("ascii"),
            "filename": f"{stem}.bin", "bytes": len(image), "log": log, "memory": mem,
            "symbols": None, "symbols_error": None,
            "toolchain": "xtensa-lx106-elf-gcc", "mcu": spec["mcu"],
            "entry": out["entry"], "elf_bytes": len(elf_bytes),
        }
    finally:
        shutil.rmtree(work, ignore_errors=True)


def build(req: CompileReq) -> dict:
    """Compile and return the JSON-shaped result. Shared by both endpoints."""
    if len(req.code.encode("utf-8")) > MAX_SOURCE_BYTES:
        return {"success": False, "error": "source too large"}

    if req.language.lower() in ("cowgol", "cow"):
        return cowgol_build.build_cowgol(req)

    refusal = reject_escaping_includes(req.code) or reject_path_options(req.options)
    if refusal:
        return refusal

    if req.toolchain.lower() == "ack":
        return ack_build.build_ack(req)
    if req.toolchain.lower() != "sdcc":
        return {"success": False, "stage": "toolchain",
                "error": f"unknown toolchain {req.toolchain!r}: sdcc (default) or ack"}

    stem = "main"
    generated_c = None
    keil_changes: dict = {}
    keil_unresolved: list = []
    keil_warnings: list = []
    if req.language.lower() in ("pseudocode", "pseudo", "bw"):
        try:
            generated_c, program = stc_pseudocode.transpile(req.code)
        except stc_pseudocode.PseudocodeError as exc:
            return {"success": False, "error": str(exc), "line": exc.line,
                    "stage": "transpile"}
        # Transpiling is target-agnostic; compiling is not. The DEVICE line --
        # not the request's `target` field -- decides which toolchain the
        # generated source needs, because it is what decided the dialect.
        chip = program.target
        stem = program.name or "main"
        req = req.model_copy(update={"code": generated_c})
        # The pseudocode's own CLOCK wins; the clock is already baked into the
        # generated C as FOSC_HZ or F_CPU, and defining it twice is a warning
        # at best.
        req = req.model_copy(update={"fosc": None})
        if chip.toolchain == "avr-gcc":
            return build_avr(req, AVR_TARGETS[chip.key], generated_c, None, stem)
        if chip.toolchain == "arduino-core":
            # The emitted sketch is compiled exactly as a hand-written one
            # is; the board is the DEVICE line's (the Nano's variant is not
            # the Uno's), and F_CPU is the board's, which is why the Arduino
            # emitter ignores CLOCK.
            return build_arduino(req, ARDUINO_TARGETS[chip.key], stem,
                                 generated=generated_c)
        if chip.toolchain == "arm-none-eabi-gcc":
            return build_arm(req, ARM_TARGETS[chip.key], generated_c, stem)
        if chip.toolchain == "sdcc-mcs51" and chip.key in TARGETS:
            # The comment above is only half-true until this line exists. The
            # DEVICE picked the toolchain, but the SIZE LIMITS were still
            # coming from the request's `target` field, which defaults to the
            # STC12C5A60S2 -- so `DEVICE STC89C52RC:` linked against a 60 KB
            # code-size ceiling on a part with 8 KB of flash, and an image
            # that outgrew the chip linked cleanly and was handed back.
            req = req.model_copy(update={"target": chip.key})
        if chip.toolchain != "sdcc-mcs51":
            return {"success": False, "stage": "compile",
                    "error": f"{chip.display} transpiles here, but building it "
                             f"needs {chip.toolchain}, which this service does "
                             f"not host. Use /transpile to get the source."
                             + (f" {chip.compile_hint}" if chip.compile_hint else ""),
                    "c": generated_c,
                    "toolchain": chip.toolchain,
                    "language": stc_pseudocode.source_language(program),
                    "filename": f"{stem}.{chip.source_extension}"}
    elif req.language.lower() in ("keil", "c51"):
        stage_toolchain()      # SFR addresses come from the staged SDCC headers
        result = keil2sdcc.translate(req.code)
        generated_c = result.text
        keil_changes = result.changes
        keil_unresolved = result.unresolved
        keil_warnings = result.warnings
        req = req.model_copy(update={"code": generated_c})
    elif req.language.lower() in ("arduino", "ino"):
        # Arduino sketch: real C++ against the vendored core the target
        # names -- ArduinoCore-avr for the ATmegas, ATTinyCore for the tinys.
        spec = ARDUINO_TARGETS.get(req.target.lower())
        if spec is None:
            known = sorted(ARDUINO_TARGETS)
            return {"success": False,
                    "error": f"the Arduino language has no board '{req.target}'. "
                             f"Known: {', '.join(known)}"}
        return build_arduino(req, spec, stem)
    elif req.language.lower() != "c":
        return {"success": False,
                "error": f"unknown language '{req.language}'; "
                         f"use 'c', 'pseudocode', 'arduino', 'keil', or 'cowgol'"}

    if req.format not in ("ihx", "hex", "bin"):
        return {"success": False, "error": "format must be ihx, hex or bin"}

    # Hand-written C reaches an AVR part through the `target` field, since
    # there is no DEVICE line to read it from. Keil is 8051-only by
    # definition, so it never routes here.
    avr = AVR_TARGETS.get(req.target.lower())
    if avr is not None:
        if keil_changes:
            return {"success": False,
                    "error": "the Keil C51 dialect is 8051-only; it cannot be "
                             f"compiled for {avr['mcu']}"}
        return build_avr(req, avr, generated_c,
                         req.fosc if "fosc" in req.model_fields_set
                         else avr["default_clock"])

    arm = ARM_TARGETS.get(req.target.lower())
    if arm is not None:
        if keil_changes:
            return {"success": False,
                    "error": "the Keil C51 dialect is 8051-only; it cannot be "
                             f"compiled for {arm['mcu']}"}
        return build_arm(req, arm, generated_c)

    eater = EATER_TARGETS.get(req.target.lower())
    if eater is not None:
        if keil_changes:
            return {"success": False,
                    "error": "the Keil C51 dialect is 8051-only; it cannot be "
                             "compiled for the 6502"}
        return build_6502(req, generated_c, stem)

    if req.target.lower() == "z80-cpm":
        return build_z80_cpm(req)

    z80 = Z80_TARGETS.get(req.target.lower())
    if z80 is not None:
        if keil_changes:
            return {"success": False,
                    "error": "the Keil C51 dialect is 8051-only; it cannot be "
                             "compiled for the Z80"}
        return build_z80(req, z80, generated_c, stem)
    riscv = RISCV_TARGETS.get(req.target.lower())
    if riscv is not None:
        if keil_changes:
            return {"success": False,
                    "error": "the Keil C51 dialect is 8051-only; it cannot be "
                             "compiled for RISC-V"}
        if riscv.get("toolchain") == "riscv64-unknown-elf-gcc":
            return build_riscv_gcc(req, riscv, generated_c, stem)
        return build_riscv(req, riscv, generated_c, stem)

    esp = ESP8266_TARGETS.get(req.target.lower())
    if esp is not None:
        if keil_changes:
            return {"success": False,
                    "error": "the Keil C51 dialect is 8051-only; it cannot be "
                             "compiled for the ESP8266"}
        return build_esp8266(req, esp, generated_c, stem)

    target = TARGETS.get(req.target.lower())
    if target is None:
        known = sorted(list(TARGETS) + list(AVR_TARGETS) + list(ARM_TARGETS)
                       + list(EATER_TARGETS) + list(Z80_TARGETS) + list(RISCV_TARGETS)
                       + list(ESP8266_TARGETS))
        return {"success": False,
                "error": f"unknown target '{req.target}'; known: {', '.join(known)}"}

    stage_toolchain()

    work = os.path.join(tempfile.gettempdir(), f"build-{uuid.uuid4().hex}")
    os.makedirs(work, exist_ok=True)
    src = os.path.join(work, "main.c")
    with open(src, "w", encoding="utf-8") as handle:
        handle.write(req.code)

    sdcc_dir = sdcc_bin_dir()
    cmd = [os.path.join(sdcc_dir, "sdcc"), "-mmcs51"]
    # Keil source predates C99 habits and leans on the older grammar; forcing
    # --std-c99 on it costs compiles for nothing.
    if not keil_changes:
        cmd.append("--std-c99")
    cmd += keil2sdcc.shim_args()
    cmd += target["flags"]
    if req.symbols or req.disassemble:
        # --debug is needed for: .cdb (symbol table addresses) AND .rst
        # (source-interleaved listing). It changes the image slightly
        # (SDCC stops tail-merging returns), but the listing artifact
        # requires it.
        cmd.append("--debug")
    if req.fosc:
        cmd.append(f"-DFOSC_HZ={int(req.fosc)}UL")
    for name, value in req.defines.items():
        if not name.replace("_", "").isalnum():
            return {"success": False, "error": f"bad define name: {name!r}"}
        cmd.append(f"-D{name}" if value is None else f"-D{name}={value}")
    # Flags, plus the bare values that some of them take ("--code-size", "64").
    # What we must not allow is a path: sdcc would happily accept it as a
    # second input file and compile something out of the container.
    for index, opt in enumerate(req.options):
        opt = str(opt)
        if opt.startswith("-"):
            cmd.append(opt)
            continue
        if index == 0 or not VALUE_RE.fullmatch(opt):
            return {"success": False,
                    "error": f"options must be flags, or plain values following "
                             f"a flag; rejected {opt!r}"}
        cmd.append(opt)
    cmd += ["-o", work + os.sep, src]

    env = dict(os.environ, PATH=sdcc_dir + os.pathsep + os.environ.get("PATH", ""))

    try:
        result = subprocess.run(cmd, capture_output=True, text=True,
                                timeout=COMPILE_TIMEOUT, cwd=work, env=env)
    except subprocess.TimeoutExpired:
        shutil.rmtree(work, ignore_errors=True)
        return {"success": False, "error": f"compile timed out after {COMPILE_TIMEOUT}s"}

    # The workspace path is an implementation detail; callers should see the
    # same "main.c:12: error" they would get compiling locally.
    log = ((result.stdout or "") + (result.stderr or "")).replace(work + os.sep, "")
    ihx = os.path.join(work, "main.ihx")

    if result.returncode != 0 or not os.path.exists(ihx):
        shutil.rmtree(work, ignore_errors=True)
        return {"success": False, "error": log.strip() or "compilation failed",
                "log": log}

    try:
        if req.format == "ihx":
            out, name = ihx, f"{stem}.ihx"
        elif req.format == "hex":
            out, name = os.path.join(work, "main.hex"), f"{stem}.hex"
            with open(out, "w", encoding="utf-8") as handle:
                packed = subprocess.run([os.path.join(sdcc_dir, "packihx"), ihx],
                                        capture_output=True, text=True, timeout=10)
                handle.write(packed.stdout)
        else:
            out, name = os.path.join(work, "main.bin"), f"{stem}.bin"
            subprocess.run([os.path.join(sdcc_dir, "makebin"), "-p", ihx, out],
                           capture_output=True, timeout=10)

        with open(out, "rb") as handle:
            blob = handle.read()

        symbols = None
        symbols_error = None
        if req.symbols:
            try:
                # objdump -t, not nm: the vendored bundle ships objdump
                # only, and avr_symtab.parse_nm reads both spellings.
                nm = subprocess.run(
                    [os.path.join(bin_dir, "avr-objdump"), "-t", elf],
                    capture_output=True, text=True, timeout=10, env=env)
                decoded = subprocess.run(
                    [os.path.join(bin_dir, "avr-objdump"),
                     "--dwarf=decodedline", elf],
                    capture_output=True, text=True, timeout=15, env=env)
                import avr_symtab
                try:
                    symbols = avr_symtab.build_symbol_table(
                        nm.stdout or "", decoded.stdout or "", req.code,
                        f_cpu=int(f_cpu or 16000000), mcu=spec["mcu"])
                except Exception as inner:
                    # Carry the evidence: the first lines of what the tools
                    # actually said beats guessing at a distance.
                    head = lambda t: " / ".join((t or "").splitlines()[3:14])[:600]
                    raise RuntimeError(
                        f"{inner} [objdump-t: {head(nm.stdout) or head(nm.stderr) or 'EMPTY'}]"
                        f" [decodedline: {head(decoded.stdout) or head(decoded.stderr) or 'EMPTY'}]")
            except Exception as exc:  # noqa: BLE001 - reported, never fatal
                symbols_error = str(exc)

        listing = None
        listing_artifact = None
        if req.disassemble:
            try:
                with open(ihx, encoding="utf-8") as handle:
                    listing = stc_disasm.disassemble_hex(handle.read())
            except (ValueError, OSError) as exc:
                listing = f"(disassembly failed: {exc})"
            # Source-interleaved listing from .rst (SDCC's relocatable listing)
            import listing as listing_mod
            rst_path = os.path.join(work, "main.rst")
            listing_artifact = listing_mod.from_sdcc_rst(rst_path)

        # SDCC's memory map. Useful enough to hand back that callers can warn
        # before an image silently outgrows the part.
        mem = ""
        mem_path = os.path.join(work, "main.mem")
        if os.path.exists(mem_path):
            with open(mem_path, encoding="utf-8", errors="replace") as handle:
                mem = handle.read()

        # The debug symbol table, when asked for. A failure here must NOT fail
        # the compile: the commonest reason is a single-WHEN program, which has
        # no scheduler and therefore no Level 1 position to describe. The image
        # is still perfectly good, so hand it back with the reason attached
        # rather than turning a working build into an error.
        symbols = None
        symbols_error = None
        if req.symbols:
            cdb_path = os.path.join(work, "main.cdb")
            try:
                with open(cdb_path, encoding="utf-8", errors="replace") as handle:
                    cdb_text = handle.read()
                symbols = stc_symtab.build_symbol_table(
                    cdb_text, req.code,
                    fosc=req.fosc or _fosc_from_source(req.code) or 11059200,
                    device=req.target.lower(),
                )
            except FileNotFoundError:
                symbols_error = ("sdcc wrote no main.cdb, so there are no addresses "
                                 "to report. That is a toolchain problem, not a "
                                 "problem with this source.")
            except stc_symtab.SymbolTableError as exc:
                symbols_error = str(exc)

        return {
            "success": True,
            "c": generated_c,          # None unless the source was translated
            "translated": keil_changes or None,
            "unresolved": keil_unresolved or None,
            "warnings": keil_warnings or None,
            "disassembly": listing,     # None unless disassemble was requested
            "listing": listing_artifact,
            "symbols": symbols,         # None unless symbols was requested
            "symbols_error": symbols_error,
            "base64": base64.b64encode(blob).decode("ascii"),
            "filename": name,
            "bytes": len(blob),
            "log": log,
            "memory": mem,
            "symbols": symbols,
            "symbols_error": symbols_error,
        }
    finally:
        shutil.rmtree(work, ignore_errors=True)


@app.post("/compile")
async def compile_source(req: CompileReq, request: Request = None):
    """Compile and return the image base64-encoded inside JSON.

    Over HTTP this is behind a best-effort per-instance rate limit + concurrency
    cap (see _guarded_build): the endpoint hands untrusted source to real
    compilers. FastAPI always injects the live Request for an HTTP call; a
    DIRECT in-process call (tests, the CI service job) passes no request and is
    trusted — it skips the guard and compiles straight away.
    """
    if request is None:
        return build(req)
    return _guarded_build(req, request)


class DisassembleReq(BaseModel):
    """An Intel HEX image, as text or base64."""
    hex: str | None = None
    base64: str | None = None


@app.post("/disassemble")
async def disassemble_image(req: DisassembleReq):
    """Intel HEX in, 8051 assembly out.

    Handy for checking what actually landed in the image rather than trusting
    the compiler -- and for diffing two builds that should be identical.
    """
    refusal = too_large(req.hex, req.base64)
    if refusal:
        return refusal
    text = req.hex
    if text is None and req.base64:
        try:
            text = base64.b64decode(req.base64).decode("utf-8", "replace")
        except Exception as exc:  # noqa: BLE001 - reported to the caller
            return {"success": False, "error": f"bad base64: {exc}"}
    if not text:
        return {"success": False, "error": "provide 'hex' or 'base64'"}
    try:
        memory = stc_disasm.parse_hex(text)
        entries = stc_disasm.disassemble(memory)
    except ValueError as exc:
        return {"success": False, "error": str(exc)}
    return {
        "success": True,
        "disassembly": stc_disasm.format_listing(entries),
        "instructions": len(entries),
        "bytes": len(memory),
        "start": min(memory) if memory else 0,
        "end": max(memory) if memory else 0,
    }


class AssembleReq(BaseModel):
    """Raw assembly source for one of the supported architectures."""
    asm: str
    # Target device — determines which assembler chain to use.
    # 8051: sdas8051+sdld; 6502/eater6502: ca65+ld65; atmega*: avr-gcc;
    # nrf52833: arm-none-eabi-gcc
    target: str = "stc12c5a60s2"
    # debug: if True, response gains a `stages` payload with tokens,
    # symbol passes, and the raw assembler listing.
    debug: bool = False


ASSEMBLE_TARGETS = {
    # 8051 family → sdas8051
    "stc12c5a60s2": "8051", "stc12c5a16s2": "8051", "stc89c52rc": "8051",
    "stc15f2k60s2": "8051", "stc89c52": "8051", "stc15w408as": "8051",
    "mcs51": "8051",
    # 6502 → ca65+ld65
    "eater6502": "6502", "6502": "6502", "w65c02": "6502",
    # AVR → avr-gcc
    "atmega328p": "avr", "atmega168p": "avr", "atmega2560": "avr",
    "attiny85": "avr", "attiny88": "avr",
    # ARM → arm-none-eabi-gcc
    "nrf52833": "arm", "rp2040": "arm", "stm32f030": "arm",
    "stm32g030": "arm", "stm32f103": "arm",
    # Z80 → sdasz80+sdldz80
    "z80": "z80",
}

ARM_MCU_FOR_TARGET = {
    "nrf52833": "cortex-m4",
    "rp2040": "cortex-m0plus",   # Raspberry Pi Pico
    "stm32f030": "cortex-m0",    # STM32F0 value line
    "stm32g030": "cortex-m0plus", # STM32G0 value line
    "stm32f103": "cortex-m3",    # STM32F1 mainstream (Blue Pill)
}

ARM_LD_FOR_TARGET = {
    "nrf52833": os.path.join(BASE_DIR, "nrf52833.ld"),
    # Same scripts the C-compile ARM chain uses: pico is SRAM-only (rp2040js
    # jumps to 0x20000000), the F030 is a real flash image at 0x08000000.
    "rp2040": os.path.join(BASE_DIR, "pico-sram.ld"),
    "stm32f030": os.path.join(BASE_DIR, "stm32f030-flash.ld"),
    "stm32g030": os.path.join(BASE_DIR, "stm32g030-flash.ld"),
    "stm32f103": os.path.join(BASE_DIR, "stm32f103-flash.ld"),
}

AVR_MCU_FOR_TARGET = {
    "atmega328p": "atmega328p", "atmega168p": "atmega168p",
    "atmega2560": "atmega2560", "attiny85": "attiny85",
    "attiny88": "attiny88",
}


@app.post("/assemble")
async def assemble_source(req: AssembleReq):
    """Assemble raw assembly source and return the image.

    Four toolchains: sdas8051+sdld (8051), ca65+ld65 (6502),
    avr-gcc (AVR), arm-none-eabi-gcc (ARM/nRF52833).
    """
    if len(req.asm.encode("utf-8")) > MAX_SOURCE_BYTES:
        return {"success": False, "error": "source too large"}

    import assemble as asm_mod
    target = req.target.lower()
    chain = ASSEMBLE_TARGETS.get(target)

    if chain == "8051":
        stage_toolchain()
        return asm_mod.assemble_8051(req.asm, sdcc_bin_dir(), debug=req.debug)
    elif chain == "z80":
        stage_toolchain()
        return asm_mod.assemble_z80(req.asm, sdcc_bin_dir(), debug=req.debug)
    elif chain == "6502":
        cc65_bin = stage_cc65()
        if cc65_bin is None:
            return {"success": False,
                    "error": "no cc65 toolchain available"}
        cfg = os.path.join(BASE_DIR, "eater.cfg")
        return asm_mod.assemble_6502(req.asm, cfg, bin_dir=cc65_bin, debug=req.debug)
    elif chain == "avr":
        avr_bin = stage_avr()
        if avr_bin is None:
            return {"success": False, "error": "no AVR toolchain available"}
        deps = os.path.join(os.path.dirname(avr_bin), "lib-deps")
        env = dict(os.environ)
        if os.path.isdir(deps):
            env["LD_LIBRARY_PATH"] = deps + os.pathsep + env.get("LD_LIBRARY_PATH", "")
        mcu = AVR_MCU_FOR_TARGET.get(target, "atmega328p")
        return asm_mod.assemble_avr(req.asm, mcu, avr_bin, env, debug=req.debug)
    elif chain == "arm":
        arm_bin = stage_arm()
        if arm_bin is None:
            return {"success": False,
                    "error": "no ARM toolchain available"}
        deps = os.path.join(os.path.dirname(arm_bin), "lib-deps")
        env = dict(os.environ)
        if os.path.isdir(deps):
            env["LD_LIBRARY_PATH"] = deps + os.pathsep + env.get("LD_LIBRARY_PATH", "")
        mcu = ARM_MCU_FOR_TARGET.get(target, "cortex-m4")
        ld = ARM_LD_FOR_TARGET.get(target)
        if not ld or not os.path.exists(ld):
            return {"success": False,
                    "error": f"no linker script for target {target!r}"}
        return asm_mod.assemble_arm(req.asm, mcu, arm_bin, env, ld, debug=req.debug)
    else:
        known = sorted(ASSEMBLE_TARGETS.keys())
        return {"success": False,
                "error": f"unknown assemble target {req.target!r}; "
                         f"known: {', '.join(known)}"}


class UF2Req(BaseModel):
    """Request body for /uf2: convert a raw binary to UF2 container."""
    base64: str  # raw binary image, base64-encoded
    origin: int = 0x10000000  # target address (default: RP2040 flash)


@app.post("/uf2")
async def convert_to_uf2(req: UF2Req):
    """Convert a raw binary to a UF2 container for BOOTSEL drag-flash.

    Takes the base64-encoded binary and an origin address, returns a UF2
    file (also base64-encoded) ready for the browser to offer as a download.
    """
    import uf2 as uf2_mod
    try:
        raw = base64.b64decode(req.base64)
    except Exception:
        return {"success": False, "error": "invalid base64 input"}
    if len(raw) > 2 * 1024 * 1024:
        return {"success": False, "error": "binary too large (max 2 MB)"}
    if len(raw) == 0:
        return {"success": False, "error": "empty binary"}

    container = uf2_mod.binary_to_uf2(raw, req.origin)
    return {
        "success": True,
        "base64": base64.b64encode(container).decode("ascii"),
        "filename": "firmware.uf2",
        "bytes": len(container),
        "blocks": len(container) // 512,
        "origin": req.origin,
        "family_id": uf2_mod.RP2040_FAMILY_ID,
    }


@app.post("/translate")
async def translate_keil(req: CompileReq):
    """Keil C51 in, SDCC-dialect C out. No compiler involved."""
    refusal = too_large(req.code)
    if refusal:
        return refusal
    if req.toolchain.lower() == "ack":   # ACK's dialect, for the request's target
        target = ack_build.TARGETS.get(req.target.lower())
        if target is None:
            return {"success": False, "stage": "target", "toolchain": "ack",
                    "error": f"ACK has no target {req.target!r}"}
        result = ack_build.translate_keil(req.code, target[0])
        return {"success": True, "toolchain": "ack", "c": result.text,
                "translated": result.changes, "unresolved": result.unresolved,
                "warnings": result.warnings}
    stage_toolchain()
    result = keil2sdcc.translate(req.code)
    return {"success": True, "c": result.text, "translated": result.changes,
            "unresolved": result.unresolved, "warnings": result.warnings}


class ProjectReq(BaseModel):
    """A whole Keil project: {relative path: file content}.

    Paths are used for the header map and the -I layout, so keep the project's
    own directory structure. Non-C files are passed through untouched.
    """
    files: dict[str, str]
    # Also compile every .c and link the project into one image.
    link: bool = False
    target: str = "stc12c5a60s2"
    fosc: int | None = None      # Keil projects usually bake timing themselves
    defines: dict[str, str | None] = {}
    options: list[str] = []
    format: str = "hex"
    disassemble: bool = False
    # The endpoint reads req.symbols on the link path; this field was
    # never added when symbols support landed there, so EVERY linked
    # project translation 500'd with AttributeError in production
    # (found by scripts/test-api.py after the 2026-08-25 redeploy).
    symbols: bool = False


@app.post("/translate-project")
async def translate_project_endpoint(req: ProjectReq):
    """Keil project in, SDCC project out — optionally linked into a .hex.

    This exists because two of the Keil/SDCC differences are project-wide, not
    per-file: include resolution (uVision is case-insensitive and carries a
    project include path) and interrupt vectors (SDCC only emits one when the
    handler is visible in main()'s translation unit; Keil links them
    separately, so a per-file translation compiles cleanly and the interrupt
    never fires).
    """
    total = sum(len(text.encode("utf-8", "replace")) for text in req.files.values())
    if total > 4 * MAX_SOURCE_BYTES:
        return {"success": False, "error": "project too large"}
    for path in req.files:
        clean = path.replace("\\", "/")
        if clean.startswith("/") or ".." in clean.split("/") or not clean:
            return {"success": False, "error": f"bad path: {path!r}"}
    # The file NAMES were already checked; their CONTENTS can name a path too,
    # and this endpoint compiles them.
    for path, text in req.files.items():
        refusal = reject_escaping_includes(text)
        if refusal:
            refusal["error"] = f"{path}: {refusal['error']}"
            return refusal
    refusal = reject_path_options(req.options)
    if refusal:
        return refusal

    stage_toolchain()
    result = keil2sdcc.translate_project(req.files)
    response = {
        "success": True,
        "files": result.files,
        "translated": result.changes or None,
        "unresolved": result.unresolved or None,
        "warnings": result.warnings or None,
        "isr_injected": result.isr_injected or None,
        "sources": result.sources,          # from the .uvproj, when present
        "model_flags": result.model_flags or None,
    }
    if not req.link:
        return response

    target = TARGETS.get(req.target.lower())
    if target is None:
        return {"success": False,
                "error": f"unknown target '{req.target}'; "
                         f"known: {', '.join(sorted(TARGETS))}"}
    if req.format not in ("ihx", "hex", "bin"):
        return {"success": False, "error": "format must be ihx, hex or bin"}

    work = os.path.join(tempfile.gettempdir(), f"project-{uuid.uuid4().hex}")
    try:
        sources = []
        include_dirs = set()
        for path, text in result.files.items():
            clean = path.replace("\\", "/")
            dest = os.path.join(work, *clean.split("/"))
            os.makedirs(os.path.dirname(dest), exist_ok=True)
            with open(dest, "w", encoding="utf-8") as handle:
                handle.write(text)
            include_dirs.add(os.path.dirname(dest))
            in_build = (result.sources is None
                        or path in result.sources)
            if clean.lower().endswith(".c") and in_build:
                # main()'s unit first: sdcc wants the module holding main at
                # the front of the link line.
                is_main = bool(keil2sdcc._MAIN_DEF.search(text))
                sources.append((not is_main, dest))
        if not sources:
            return {"success": False, "error": "no .c files in project"}

        sdcc_dir = sdcc_bin_dir()
        base = [os.path.join(sdcc_dir, "sdcc"), "-mmcs51"]
        base += result.model_flags       # Keil memory model, via the .uvproj
        base += keil2sdcc.shim_args()
        for directory in sorted(include_dirs):
            base += ["-I", directory]
        if req.fosc:
            base.append(f"-DFOSC_HZ={int(req.fosc)}UL")
        for name, value in req.defines.items():
            if not name.replace("_", "").isalnum():
                return {"success": False, "error": f"bad define name: {name!r}"}
            base.append(f"-D{name}" if value is None else f"-D{name}={value}")
        for index, opt in enumerate(req.options):
            opt = str(opt)
            if opt.startswith("-"):
                base.append(opt)
                continue
            if index == 0 or not VALUE_RE.fullmatch(opt):
                return {"success": False,
                        "error": f"options must be flags, or plain values "
                                 f"following a flag; rejected {opt!r}"}
            base.append(opt)

        env = dict(os.environ,
                   PATH=sdcc_dir + os.pathsep + os.environ.get("PATH", ""))
        log = ""
        rels = []
        for _, source in sorted(sources):
            rel = source[:-2] + ".rel"
            run = subprocess.run(
                base + ["-c", "-o", rel, source], capture_output=True,
                text=True, timeout=COMPILE_TIMEOUT, cwd=work, env=env)
            log += ((run.stdout or "") + (run.stderr or "")).replace(
                work + os.sep, "")
            if run.returncode != 0:
                return {**response, "success": False, "log": log,
                        "error": f"compile failed: "
                                 f"{os.path.relpath(source, work)}"}
            rels.append(rel)

        ihx = os.path.join(work, "project.ihx")
        run = subprocess.run(
            base + target["flags"] + ["-o", ihx] + rels, capture_output=True,
            text=True, timeout=COMPILE_TIMEOUT, cwd=work, env=env)
        log += ((run.stdout or "") + (run.stderr or "")).replace(work + os.sep, "")
        if run.returncode != 0 or not os.path.exists(ihx):
            return {**response, "success": False, "log": log,
                    "error": "link failed"}

        if req.format == "ihx":
            out, name = ihx, "project.ihx"
        elif req.format == "hex":
            out, name = os.path.join(work, "project.hex"), "project.hex"
            packed = subprocess.run([os.path.join(sdcc_dir, "packihx"), ihx],
                                    capture_output=True, text=True, timeout=10)
            with open(out, "w", encoding="utf-8") as handle:
                handle.write(packed.stdout)
        else:
            out, name = os.path.join(work, "project.bin"), "project.bin"
            subprocess.run([os.path.join(sdcc_dir, "makebin"), "-p", ihx, out],
                           capture_output=True, timeout=10)
        with open(out, "rb") as handle:
            blob = handle.read()

        symbols = None
        symbols_error = None
        if req.symbols:
            try:
                # objdump -t, not nm: the vendored bundle ships objdump
                # only, and avr_symtab.parse_nm reads both spellings.
                nm = subprocess.run(
                    [os.path.join(bin_dir, "avr-objdump"), "-t", elf],
                    capture_output=True, text=True, timeout=10, env=env)
                decoded = subprocess.run(
                    [os.path.join(bin_dir, "avr-objdump"),
                     "--dwarf=decodedline", elf],
                    capture_output=True, text=True, timeout=15, env=env)
                import avr_symtab
                try:
                    symbols = avr_symtab.build_symbol_table(
                        nm.stdout or "", decoded.stdout or "", req.code,
                        f_cpu=int(f_cpu or 16000000), mcu=spec["mcu"])
                except Exception as inner:
                    # Carry the evidence: the first lines of what the tools
                    # actually said beats guessing at a distance.
                    head = lambda t: " / ".join((t or "").splitlines()[3:14])[:600]
                    raise RuntimeError(
                        f"{inner} [objdump-t: {head(nm.stdout) or head(nm.stderr) or 'EMPTY'}]"
                        f" [decodedline: {head(decoded.stdout) or head(decoded.stderr) or 'EMPTY'}]")
            except Exception as exc:  # noqa: BLE001 - reported, never fatal
                symbols_error = str(exc)

        listing = None
        if req.disassemble:
            try:
                with open(ihx, encoding="utf-8") as handle:
                    listing = stc_disasm.disassemble_hex(handle.read())
            except (ValueError, OSError) as exc:
                listing = f"(disassembly failed: {exc})"
        mem = ""
        mem_path = os.path.join(work, "project.mem")
        if os.path.exists(mem_path):
            with open(mem_path, encoding="utf-8", errors="replace") as handle:
                mem = handle.read()

        response.update(base64=base64.b64encode(blob).decode("ascii"),
                        filename=name, bytes=len(blob), log=log, memory=mem,
                        disassembly=listing)
        return response
    except subprocess.TimeoutExpired:
        return {**response, "success": False,
                "error": f"compile timed out after {COMPILE_TIMEOUT}s"}
    finally:
        shutil.rmtree(work, ignore_errors=True)


@app.post("/decompile")
async def decompile_pseudocode(req: CompileReq):
    """Pseudocode in, canonical pseudocode out.

    The front end's AST is the source of truth, so this is `parse` followed by
    `emit_pseudocode`: normalised layout, comments dropped, and a fixed point
    -- feeding the result back in returns it unchanged.
    """
    refusal = too_large(req.code)
    if refusal:
        return refusal
    try:
        return {"success": True, "pseudocode": stc_pseudocode.decompile(req.code)}
    except stc_pseudocode.PseudocodeError as exc:
        return {"success": False, "error": str(exc), "line": exc.line}


@app.post("/transpile")
async def transpile_only(req: CompileReq, request: Request = None):
    """Pseudocode in, C out. No compiler involved -- useful for seeing exactly
    what the front end produced before handing it to SDCC."""
    refusal = too_large(req.code)
    if refusal:
        return refusal
    if req.language.lower() in ("cowgol", "cow"):
        cowgol_request = req.model_copy(update={"target": "cowgol-cgen", "format": "c"})
        return build(cowgol_request) if request is None else _guarded_build(cowgol_request, request)
    try:
        code, program = stc_pseudocode.transpile(req.code)
    except stc_pseudocode.PseudocodeError as exc:
        return {"success": False, "error": str(exc), "line": exc.line}
    return {
        "success": True,
        "c": code,
        # Not always C any more: a micro:bit transpiles to MicroPython. The
        # field keeps its name so existing callers keep working, and this says
        # what is actually in it.
        "language": stc_pseudocode.source_language(program),
        "isp": program.target.isp_protocol,
        "filename": f"{program.name or 'main'}.{program.target.source_extension}",
        "part": program.part,
        "clock": program.clock,
        # `where` is the target-neutral location token ("P1.0", "D13", "A0").
        # `sfr` is reported only by targets that have one, so an 8051 consumer
        # keeps the field it already reads and a non-8051 device does not have
        # to invent a register name to fill it.
        "pins": {name: {"where": pin.where, "direction": pin.direction,
                        "active_low": pin.active_low,
                        **({"sfr": pin.sfr} if hasattr(pin, "sfr") else {})}
                 for name, pin in program.pins.items()},
        "variables": program.variables,
    }


@app.post("/download")
async def download(req: CompileReq, request: Request = None):
    """Same as /compile, but returns the raw file with a filename attached.

    Saves callers from base64-decoding by hand:
        curl -X POST .../download -H 'Content-Type: application/json' \
             -d @req.json -OJ
    """
    result = build(req) if request is None else _guarded_build(req, request)
    if isinstance(result, Response):
        return result
    if not result["success"]:
        # A target that transpiles but cannot be built here is not a failure
        # to report as one: the generated source IS the deliverable, and a
        # micro:bit .py or an Arduino .ino is exactly what the caller wanted.
        # Anything else -- a syntax error, an unknown target -- is still 400.
        if result.get("c") and result.get("toolchain"):
            name = result.get("filename", "main.txt")
            return Response(
                content=result["c"].encode("utf-8"),
                media_type="text/x-python" if name.endswith(".py") else "text/plain",
                headers={
                    "Content-Disposition": f'attachment; filename="{name}"',
                    "X-Source-Only": result["toolchain"],
                    "Access-Control-Expose-Headers":
                        "Content-Disposition, X-Source-Only",
                },
            )
        return PlainTextResponse(result["error"], status_code=400)
    return Response(
        content=base64.b64decode(result["base64"]),
        media_type="application/octet-stream",
        headers={
            "Content-Disposition": f'attachment; filename="{result["filename"]}"',
            "X-Image-Bytes": str(result["bytes"]),
            # So a browser fetch() can read the size without a preflight dance.
            "Access-Control-Expose-Headers": "Content-Disposition, X-Image-Bytes",
        },
    )


# ----------------------------------------------------------------- about
# Mirrors the About screen of the sibling apps (CrisperWeaver, CrispSorter):
# service provider, contact, privacy, disclaimer, licence, then the list of
# third-party components. Bilingual, like the rest of this project's docs.
#
# The provider block can be overridden per-deployment so a fork does not
# publish someone else's details:  IMPRINT_NAME / _ADDRESS / _EMAIL / _PHONE.
PROVIDER_NAME = os.environ.get("IMPRINT_NAME", "Christian Ströbele")
PROVIDER_ADDRESS = os.environ.get(
    "IMPRINT_ADDRESS", "Nikolausstr. 5\n70190 Stuttgart\nDeutschland / Germany")
PROVIDER_EMAIL = os.environ.get("IMPRINT_EMAIL", "postmaster@crispstro.be")
PROVIDER_PHONE = os.environ.get("IMPRINT_PHONE", "+49 176 6421 8601")

SDCC_VERSION_LABEL = "4.0.0+dfsg-2"

LICENCE_ROWS = [
    ("This service &mdash; API, browser UI, build scripts",
     "MIT", "https://github.com/CrispStrobe/stc-compiler/blob/main/LICENSE"),
    ("<a href='https://sdcc.sourceforge.net/' target=_blank rel=noopener>SDCC</a> 4.0.0 &mdash; "
     "<code>sdcc</code>, <code>sdcpp</code>, <code>sdas8051</code>, <code>sdld</code>, "
     "<code>packihx</code>, <code>makebin</code>",
     "GPL-2.0-or-later", "https://www.gnu.org/licenses/old-licenses/gpl-2.0.html"),
    ("SDCC runtime headers and libraries, including <code>mcs51/stc12.h</code>",
     "GPL-2.0-or-later<br>with linking exception",
     "https://www.gnu.org/licenses/old-licenses/gpl-2.0.html"),
    ("<a href='https://github.com/fastapi/fastapi' target=_blank rel=noopener>FastAPI</a>, "
     "<a href='https://github.com/pydantic/pydantic' target=_blank rel=noopener>Pydantic</a>",
     "MIT", "https://opensource.org/license/mit"),
    ("<a href='https://github.com/encode/starlette' target=_blank rel=noopener>Starlette</a>, "
     "<a href='https://github.com/encode/uvicorn' target=_blank rel=noopener>Uvicorn</a>",
     "BSD-3-Clause", "https://opensource.org/license/bsd-3-clause"),
]

LINKING_EXCEPTION = (
    "As a special exception, if you link this library with other files, some of which "
    "are compiled with SDCC, to produce an executable, this library does not by itself "
    "cause the resulting executable to be covered by the GNU General Public License."
)

TEXT = {
    "en": {
        "tagline": "Compiles C to Intel HEX for the STC12C5A60S2 and other 8051 parts. "
                   "The compile side of a Scratch-blocks-to-8051 back-end for BrickWright.",
        "provider": "Service Provider",
        "contact": "Contact",
        "email": "Email",
        "phone": "Phone",
        "project": "Project",
        "privacy": "Privacy",
        "privacy_text":
            "Source you submit is compiled in an ephemeral container and the workspace is "
            "deleted as soon as the response is sent. Nothing is stored, put in a database, "
            "or used for anything else. No cookies, no analytics, no tracking. The hosting "
            "provider may keep ordinary request metadata such as IP address and timestamps "
            "in its own logs.",
        "disclaimer": "Disclaimer",
        "disclaimer_text":
            "This software is provided \u201cas is\u201d, without warranty of any kind, express "
            "or implied, including but not limited to the warranties of merchantability, "
            "fitness for a particular purpose and noninfringement. In no event shall the "
            "authors be liable for any claim, damages or other liability arising from, out "
            "of or in connection with the software or its use.",
        "hardware": "You are responsible for what you flash and for the hardware you flash it to:",
        "hw_1": "The <strong>STC12C5A60S2 is a 5&nbsp;V part</strong> (3.5&ndash;5.5&nbsp;V). "
                "The <strong>STC12LE5A60S2 is not</strong> (2.1&ndash;3.6&nbsp;V) and 5&nbsp;V "
                "will destroy it. Check the marking on your chip.",
        "hw_2": "A wrong <code>FOSC</code> produces working code that keeps the wrong time. "
                "Verify it against a clock before trusting anything time-critical.",
        "hw_3": "Nothing here is validated for safety-critical, medical or industrial use.",
        "licence": "Licence",
        "licence_text":
            "This service is free software under the MIT licence. It bundles the SDCC "
            "compiler, which is GPL-2.0-or-later.",
        "output_yours": "What you compile here is yours.",
        "output_text":
            "SDCC is GPL, but its runtime libraries and headers &mdash; the ones your program "
            "actually links against &mdash; carry an explicit exception:",
        "source_offer":
            "The SDCC binaries are unmodified, from Debian bullseye. Corresponding source: ",
        "components": "Third-party components",
        "affil": "Not affiliated",
        "affil_text":
            "Not affiliated with, endorsed by or connected to STC MCU Limited (Hongjing "
            "Technology), the SDCC project, or the LEGO Group. All trademarks belong to "
            "their respective owners.",
        "close": "Close",
    },
    "de": {
        "tagline": "Übersetzt C nach Intel HEX für den STC12C5A60S2 und andere 8051-Typen. "
                   "Die Compiler-Seite eines Scratch-Blöcke-nach-8051-Backends für BrickWright.",
        "provider": "Anbieter",
        "contact": "Kontakt",
        "email": "E-Mail",
        "phone": "Telefon",
        "project": "Projekt",
        "privacy": "Datenschutz",
        "privacy_text":
            "Eingesendeter Quelltext wird in einem flüchtigen Container übersetzt; das "
            "Arbeitsverzeichnis wird gelöscht, sobald die Antwort verschickt ist. Es wird "
            "nichts gespeichert, in eine Datenbank gelegt oder anderweitig verwendet. Keine "
            "Cookies, keine Analyse, kein Tracking. Der Hosting-Anbieter kann übliche "
            "Verbindungsdaten wie IP-Adresse und Zeitstempel in seinen eigenen Protokollen "
            "vorhalten.",
        "disclaimer": "Haftungsausschluss",
        "disclaimer_text":
            "Diese Software wird \u201ewie besehen\u201c zur Verfügung gestellt, ohne jegliche "
            "ausdrückliche oder stillschweigende Gewährleistung, insbesondere der "
            "Marktgängigkeit, Eignung für einen bestimmten Zweck oder der Nichtverletzung "
            "von Rechten Dritter. In keinem Fall haften die Autor:innen für Ansprüche, "
            "Schäden oder sonstige Haftungen, die sich aus oder im Zusammenhang mit der "
            "Software oder deren Nutzung ergeben.",
        "hardware": "Sie sind selbst dafür verantwortlich, was Sie flashen und auf welche Hardware:",
        "hw_1": "Der <strong>STC12C5A60S2 ist ein 5-V-Typ</strong> (3,5&ndash;5,5&nbsp;V). Der "
                "<strong>STC12LE5A60S2 ist es nicht</strong> (2,1&ndash;3,6&nbsp;V), 5&nbsp;V "
                "zerstören ihn. Prüfen Sie den Aufdruck auf dem Chip.",
        "hw_2": "Ein falsches <code>FOSC</code> ergibt lauffähigen Code mit falschen Zeiten. "
                "Vor zeitkritischem Einsatz gegen eine Uhr prüfen.",
        "hw_3": "Nichts hiervon ist für sicherheitskritische, medizinische oder industrielle "
                "Anwendungen geprüft.",
        "licence": "Lizenz",
        "licence_text":
            "Dieser Dienst ist freie Software unter der MIT-Lizenz. Er bündelt den "
            "SDCC-Compiler, der unter GPL-2.0-or-later steht.",
        "output_yours": "Was Sie hier übersetzen, gehört Ihnen.",
        "output_text":
            "SDCC steht unter der GPL, seine Laufzeitbibliotheken und Header &mdash; also das, "
            "wogegen Ihr Programm tatsächlich gelinkt wird &mdash; tragen jedoch eine "
            "ausdrückliche Ausnahme:",
        "source_offer":
            "Die SDCC-Binaries stammen unverändert aus Debian bullseye. Zugehöriger Quelltext: ",
        "components": "Fremdkomponenten",
        "affil": "Keine Verbindung",
        "affil_text":
            "Keine Verbindung zu, Billigung durch oder Zugehörigkeit zu STC MCU Limited "
            "(Hongjing Technology), dem SDCC-Projekt oder der LEGO-Gruppe. Alle Marken "
            "gehören ihren jeweiligen Inhabern.",
        "close": "Schließen",
    },
}

REPO_LINKS = (
    '<a href="https://github.com/CrispStrobe" target=_blank rel=noopener>CrispStrobe</a> &middot; '
    '<a href="https://github.com/CrispStrobe/stc-compiler" target=_blank rel=noopener>stc-compiler</a> &middot; '
    '<a href="https://github.com/CrispStrobe/stc12c5a60s2-lab" target=_blank rel=noopener>stc12c5a60s2-lab</a> &middot; '
    '<a href="https://github.com/CrispStrobe/brickwright" target=_blank rel=noopener>BrickWright</a> &middot; '
    '<a href="https://github.com/CrispStrobe/legacy-lego-compiler" target=_blank rel=noopener>legacy-lego-compiler</a>'
)


def about_pane(lang: str) -> str:
    """One language's worth of About content."""
    s = TEXT[lang]
    address = "<br>".join(html.escape(line) for line in PROVIDER_ADDRESS.splitlines() if line.strip())
    mail = html.escape(PROVIDER_EMAIL)
    tel = html.escape(PROVIDER_PHONE)
    tel_href = "tel:" + re.sub(r"[^+0-9]", "", PROVIDER_PHONE)

    rows = "".join(
        f"<tr><td>{what}</td><td><a href='{url}' target=_blank rel=noopener>{lic}</a></td></tr>"
        for what, lic, url in LICENCE_ROWS
    )

    return f"""<div class=pane data-lang="{lang}">
  <p class=dim>{s['tagline']}</p>

  <h3>{s['provider']}</h3>
  <address><strong>{html.escape(PROVIDER_NAME)}</strong><br>{address}</address>

  <h3>{s['contact']}</h3>
  <p>{s['email']}: <a href="mailto:{mail}">{mail}</a><br>
     {s['phone']}: <a href="{tel_href}">{tel}</a></p>

  <h3>{s['project']}</h3>
  <p>{REPO_LINKS}</p>

  <h3>{s['privacy']}</h3>
  <p>{s['privacy_text']}</p>

  <h3>{s['disclaimer']}</h3>
  <p>{s['disclaimer_text']}</p>
  <p>{s['hardware']}</p>
  <ul><li>{s['hw_1']}</li><li>{s['hw_2']}</li><li>{s['hw_3']}</li></ul>

  <h3>{s['licence']}</h3>
  <p>{s['licence_text']}</p>
  <p><strong>{s['output_yours']}</strong> {s['output_text']}</p>
  <blockquote>{LINKING_EXCEPTION}</blockquote>
  <p>{s['source_offer']}<code>apt-get source sdcc={SDCC_VERSION_LABEL}</code> &middot;
     <a href="https://github.com/CrispStrobe/stc-compiler/blob/main/NOTICE.md"
        target=_blank rel=noopener>NOTICE.md</a></p>

  <h3>{s['components']}</h3>
  <table>{rows}</table>

  <h3>{s['affil']}</h3>
  <p>{s['affil_text']}</p>
</div>"""


def about_html() -> str:
    return about_pane("en") + about_pane("de")


@app.get("/health")
async def health():
    stage_toolchain()
    try:
        version = subprocess.run([os.path.join(STAGE_BIN, "sdcc"), "--version"],
                                 capture_output=True, text=True, timeout=10).stdout
    except Exception as exc:  # noqa: BLE001 - surfaced to the caller as text
        return {"ok": False, "error": str(exc)}
    # The AVR side is reported separately and never fails the health check:
    # a deployment without the avr/ bundle is a perfectly good 8051 compiler,
    # and saying so plainly beats a red light nobody can act on.
    avr_bin = stage_avr()
    avr_version = ""
    if avr_bin:
        try:
            deps = os.path.join(os.path.dirname(avr_bin), "lib-deps")
            health_env = dict(os.environ)
            if os.path.isdir(deps):
                health_env["LD_LIBRARY_PATH"] = (
                    deps + os.pathsep + health_env.get("LD_LIBRARY_PATH", ""))
            # -print-prog-name=cc1 resolves it; running --version on the DRIVER
            # would pass even when cc1 cannot load its libraries, which is the
            # exact way this looked healthy while being broken.
            probe = subprocess.run(
                [os.path.join(avr_bin, "avr-gcc"), "-print-prog-name=cc1"],
                capture_output=True, text=True, timeout=10, env=health_env)
            cc1 = (probe.stdout or "").strip()
            if cc1 and os.path.exists(cc1):
                started = subprocess.run([cc1, "--version"], capture_output=True,
                                         text=True, timeout=10, env=health_env)
                if started.returncode != 0:
                    avr_version = f"BROKEN: {(started.stderr or '').strip()[:120]}"
                else:
                    avr_version = subprocess.run(
                        [os.path.join(avr_bin, "avr-gcc"), "--version"],
                        capture_output=True, text=True, timeout=10,
                        env=health_env).stdout
            else:
                avr_version = subprocess.run(
                    [os.path.join(avr_bin, "avr-gcc"), "--version"],
                    capture_output=True, text=True, timeout=10,
                    env=health_env).stdout
        except Exception:  # noqa: BLE001 - absence is reported, not raised
            avr_version = ""

    # The Arduino route needs two more compilers proper than C does: cc1plus
    # for the sketch and core, lto1 for the -flto link. Probed the way cc1 is
    # above, because the driver answering --version says nothing about them.
    arduino_cpp = None
    if avr_bin and avr_version and not avr_version.startswith("BROKEN"):
        try:
            missing = []
            for prog in ("cc1plus", "lto1"):
                path = subprocess.run(
                    [os.path.join(avr_bin, "avr-gcc"), f"-print-prog-name={prog}"],
                    capture_output=True, text=True, timeout=10,
                    env=health_env).stdout.strip()
                if not (path and os.path.exists(path)) or subprocess.run(
                        [path, "--version"], capture_output=True, timeout=10,
                        env=health_env, stdin=subprocess.DEVNULL).returncode != 0:
                    missing.append(prog)
            with open(os.path.join(SRC_ARDUINO_CORE, "VERSION")) as fh:
                cores = [line.split()[0] + " " + line.split()[-1].strip("()")
                         for line in fh if line.startswith(("ArduinoCore", "ATTiny"))]
            arduino_cpp = (f"BROKEN: {', '.join(missing)} will not start" if missing
                           else "; ".join(cores))
        except Exception:  # noqa: BLE001 - absence is reported, not raised
            arduino_cpp = None

    # ARM side — same pattern as AVR.
    arm_bin = stage_arm()
    arm_version = ""
    if arm_bin:
        try:
            deps = os.path.join(os.path.dirname(arm_bin), "lib-deps")
            health_env = dict(os.environ)
            if os.path.isdir(deps):
                health_env["LD_LIBRARY_PATH"] = (
                    deps + os.pathsep + health_env.get("LD_LIBRARY_PATH", ""))
            probe = subprocess.run(
                [os.path.join(arm_bin, "arm-none-eabi-gcc"),
                 "-print-prog-name=cc1"],
                capture_output=True, text=True, timeout=10, env=health_env)
            cc1 = (probe.stdout or "").strip()
            if cc1 and os.path.exists(cc1):
                started = subprocess.run([cc1, "--version"], capture_output=True,
                                         text=True, timeout=10, env=health_env)
                if started.returncode != 0:
                    arm_version = f"BROKEN: {(started.stderr or '').strip()[:120]}"
                else:
                    arm_version = subprocess.run(
                        [os.path.join(arm_bin, "arm-none-eabi-gcc"), "--version"],
                        capture_output=True, text=True, timeout=10,
                        env=health_env).stdout
            else:
                arm_version = subprocess.run(
                    [os.path.join(arm_bin, "arm-none-eabi-gcc"), "--version"],
                    capture_output=True, text=True, timeout=10,
                    env=health_env).stdout
        except Exception:  # noqa: BLE001 - absence is reported, not raised
            arm_version = ""

    # cc65 side — simpler than gcc, just check ca65 --version.
    cc65_bin = stage_cc65()
    cc65_version = ""
    if cc65_bin:
        try:
            cc65_version = subprocess.run(
                [os.path.join(cc65_bin, "ca65"), "--version"],
                capture_output=True, text=True, timeout=10).stderr or ""
        except Exception:  # noqa: BLE001
            cc65_version = ""

    # RISC-V — both routes, reported like the others (never fails the check).
    # shecc runs as wasm under wasmtime; the full-C target is a native bundle
    # probed the same way as ARM/AVR.
    riscv_wasm_ok = riscv_cc.available()
    riscv_gcc_bin = stage_riscv_gcc()
    riscv_gcc_version = ""
    if riscv_gcc_bin:
        try:
            deps = os.path.join(os.path.dirname(riscv_gcc_bin), "lib-deps")
            henv = dict(os.environ)
            if os.path.isdir(deps):
                henv["LD_LIBRARY_PATH"] = deps + os.pathsep + henv.get("LD_LIBRARY_PATH", "")
            riscv_gcc_version = subprocess.run(
                [os.path.join(riscv_gcc_bin, "riscv64-unknown-elf-gcc"), "--version"],
                capture_output=True, text=True, timeout=10, env=henv).stdout
        except Exception:  # noqa: BLE001 - absence is reported, not raised
            riscv_gcc_version = ""

    return {
        "ok": True,
        "version": os.environ.get("VERCEL_GIT_COMMIT_SHA", "")[:7] or "unknown",
        "sdcc": version.strip().splitlines()[0] if version else "",
        "avr_gcc": avr_version.strip().splitlines()[0] if avr_version else None,
        "arduino_cpp": arduino_cpp,
        "arm_gcc": arm_version.strip().splitlines()[0] if arm_version else None,
        "cc65": cc65_version.strip().splitlines()[0] if cc65_version else None,
        "riscv_gcc": riscv_gcc_version.strip().splitlines()[0] if riscv_gcc_version else None,
        "riscv_wasm": "shecc (wasm)" if riscv_wasm_ok else None,
        "cowgol": cowgol_build.bundle_status(),
        "ack": ack_build.bundle_status(),
        "targets": {name: cfg["description"] for name, cfg in TARGETS.items()},
        "avr_targets": ({name: cfg["description"] for name, cfg in AVR_TARGETS.items()}
                        if avr_bin else {}),
        "arduino_targets": ({name: cfg["description"]
                             for name, cfg in ARDUINO_TARGETS.items()}
                            if avr_bin and os.path.isdir(SRC_ARDUINO_CORE) else {}),
        "arm_targets": ({name: cfg["description"] for name, cfg in ARM_TARGETS.items()}
                        if arm_bin else {}),
        # The two retro chains. eater6502 needs the cc65 bundle; the Z80 rides
        # the SAME sdcc the 8051 does, so it is reported whenever sdcc is --
        # there is no separate bundle that can be missing, only
        # share/sdcc/lib/z80, whose absence would fail the link loudly.
        "eater_targets": ({name: cfg["description"]
                           for name, cfg in EATER_TARGETS.items()}
                          if cc65_bin else {}),
        "z80_targets": {name: cfg["description"] for name, cfg in Z80_TARGETS.items()},
        "riscv_targets": {name: cfg["description"] for name, cfg in RISCV_TARGETS.items()},
        "esp8266_targets": ({name: cfg["description"] for name, cfg in ESP8266_TARGETS.items()}
                            if stage_xtensa_gcc() else {}),
        "devices": sorted(stc_pseudocode.TARGETS),
        "assemble_targets": sorted(ASSEMBLE_TARGETS.keys()),
    }


EXAMPLE = """#include <stc12.h>

/* Blink two LEDs on P1.0 (pin 1) and P1.1 (pin 2), wired active-low:
   +5V --[1k]--|>|-- pin.  Writing 0 lights the LED. */

#define T0_RELOAD (65536UL - (FOSC_HZ / 12UL / 1000UL))

static void delay_ms(unsigned int ms)
{
    while (ms--) {
        TL0 = (unsigned char)(T0_RELOAD & 0xFF);
        TH0 = (unsigned char)(T0_RELOAD >> 8);
        TF0 = 0;
        TR0 = 1;
        while (!TF0) ;
        TR0 = 0;
        TF0 = 0;
    }
}

void main(void)
{
    P1M1 &= ~0x03;              /* P1.0, P1.1 -> push-pull */
    P1M0 |=  0x03;
    AUXR &= ~0x80;              /* Timer 0 at FOSC/12 */
    TMOD  = (TMOD & 0xF0) | 0x01;

    for (;;) {
        P1_0 = 0; P1_1 = 1; delay_ms(500);
        P1_0 = 1; P1_1 = 0; delay_ms(500);
    }
}
"""


# The page is a plain string with a __EXAMPLE__ placeholder rather than an
# f-string: JavaScript is mostly braces, and doubling every one of them to
# survive f-string interpolation makes it unreadable and easy to break.
PAGE = r"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>stc-compiler</title>
<style>
  :root { color-scheme: dark; }
  * { box-sizing: border-box; }
  body { margin:0; font:14px/1.5 -apple-system,BlinkMacSystemFont,system-ui,sans-serif;
         background:#14161a; color:#e6e6e6; display:flex; flex-direction:column; height:100vh; }
  header { padding:10px 18px; background:#1c1f26; border-bottom:1px solid #2a2e37;
           display:flex; gap:14px; align-items:center; flex-wrap:wrap; }
  h1 { font-size:15px; margin:0 auto 0 0; font-weight:600; white-space:nowrap; }
  h1 small { font-weight:400; color:#8a91a0; margin-left:8px; }
  main { flex:1; display:flex; min-height:0; }
  textarea { flex:1; border:0; padding:16px; resize:none; background:#14161a; color:#e6e6e6;
             font:13px/1.55 ui-monospace,SFMono-Regular,Menlo,monospace; outline:none; }
  aside { width:44%; min-width:300px; border-left:1px solid #2a2e37;
          display:flex; flex-direction:column; background:#101216; }
  #tabs { display:flex; gap:2px; padding:8px 10px 0; border-bottom:1px solid #2a2e37; }
  #tabs button { background:none; border:0; border-bottom:2px solid transparent;
                 color:#8a91a0; padding:6px 12px; font-size:12px; cursor:pointer; }
  #tabs button.on { color:#e6e6e6; border-bottom-color:#3b82f6; }
  #panes { flex:1; overflow:auto; padding:14px 16px; }
  pre { margin:0; white-space:pre-wrap; word-break:break-all;
        font:12px/1.5 ui-monospace,SFMono-Regular,Menlo,monospace; color:#b9c0cc; }
  button.primary { background:#3b82f6; color:#fff; border:0; padding:7px 16px;
                   border-radius:6px; font-size:13px; font-weight:500; cursor:pointer; }
  button.ghost { background:#22262f; color:#e6e6e6; border:1px solid #333945;
                 padding:7px 14px; border-radius:6px; font-size:13px; cursor:pointer; }
  button:disabled { opacity:.4; cursor:default; }
  select, input { background:#22262f; color:#e6e6e6; border:1px solid #333945;
                  border-radius:6px; padding:6px 8px; font-size:13px; }
  label { color:#8a91a0; font-size:12px; display:flex; align-items:center; gap:5px; }
  .ok { color:#4ade80; } .err { color:#f87171; } .dim { color:#8a91a0; }
  a { color:#7aa2f7; }
  button.link { background:none; border:0; color:#8a91a0; font-size:13px;
                cursor:pointer; text-decoration:underline; padding:4px; }
  button.link:hover { color:#e6e6e6; }
  dialog { background:#181b21; color:#e6e6e6; border:1px solid #2a2e37; border-radius:10px;
           max-width:640px; width:calc(100% - 32px); padding:0; }
  dialog::backdrop { background:rgba(0,0,0,.6); }
  .sheet { padding:22px 26px 26px; max-height:78vh; overflow:auto; }
  dialog h2 { margin:0 0 4px; font-size:17px; }
  dialog h3 { margin:22px 0 6px; font-size:13px; text-transform:uppercase;
              letter-spacing:.06em; color:#8a91a0; }
  dialog p, dialog li { font-size:13px; line-height:1.6; color:#c8cedb; margin:6px 0; }
  dialog ul { margin:6px 0; padding-left:18px; }
  dialog table { width:100%; border-collapse:collapse; margin:8px 0; font-size:12.5px; }
  dialog td { padding:5px 8px 5px 0; border-bottom:1px solid #23272f;
              vertical-align:top; color:#c8cedb; }
  dialog td:last-child { text-align:right; white-space:nowrap; color:#8a91a0; }
  dialog address { font-style:normal; font-size:13px; line-height:1.65; color:#c8cedb; }
  dialog blockquote { margin:8px 0; padding:8px 12px; border-left:2px solid #3b82f6;
                      background:#14161a; font-size:12.5px; color:#b9c0cc; }
  .sheet-head { display:flex; align-items:center; gap:12px; padding:18px 26px 12px;
               border-bottom:1px solid #2a2e37; }
  .sheet-head h2 { margin:0 auto 0 0; font-size:17px; }
  .langs { display:flex; gap:4px; }
  button.lang { background:none; border:1px solid #2a2e37; color:#8a91a0;
                border-radius:6px; padding:4px 10px; font-size:12px; cursor:pointer; }
  button.lang.on { color:#e6e6e6; border-color:#3b82f6; }
  .pane[hidden] { display:none; }
  .sheet-foot { display:flex; justify-content:flex-end; gap:8px;
                padding:12px 26px; border-top:1px solid #2a2e37; background:#14161a; }
  code { font:12px ui-monospace,SFMono-Regular,Menlo,monospace; color:#b9c0cc; }
</style></head><body>
<header>
  <h1>stc-compiler <small>C &rarr; Intel HEX for STC12 / 8051, via SDCC</small></h1>
  <label>language
    <select id=language>
      <option value=pseudocode>Pseudocode</option>
      <option value=c selected>C</option>
      <option value=keil>Keil C51</option>
      <option value=arduino>Arduino sketch (C++)</option>
      <option value=cowgol>Cowgol</option>
    </select>
  </label>
  <label>target
    <select id=target>
      <optgroup label="8051 (SDCC)">
        <option value=stc12c5a60s2>STC12C5A60S2</option>
        <option value=stc12c5a16s2>STC12C5A16S2</option>
        <option value=stc89c52rc>STC89C52RC</option>
        <option value=stc15f2k60s2>STC15F2K60S2</option>
        <option value=mcs51>generic 8051</option>
      </optgroup>
      <optgroup label="AVR (avr-gcc)">
        <option value=atmega328p data-cowgol-label="Arduino Uno (ATmega328P, .HEX)">ATmega328P &mdash; Uno / Nano</option>
        <option value=atmega168p data-cowgol-label="Bare ATmega168P (16 KiB flash, .HEX)">ATmega168P</option>
        <option value=atmega2560>ATmega2560 &mdash; Mega</option>
        <option value=attiny85>ATtiny85</option>
        <option value=attiny88>ATtiny88</option>
      </optgroup>
      <optgroup label="Arduino board profiles">
        <option value=arduino-uno>Arduino Uno</option>
        <option value=arduino-nano data-cowgol-label="Classic Arduino Nano (ATmega328P, .HEX)">Arduino Nano</option>
        <option value=arduino-mega>Arduino Mega 2560</option>
      </optgroup>
      <optgroup label="Cowgol">
        <option value=z80-cpm>Z80 CP/M (.COM)</option>
        <option value=i8080-cpm>8080 CP/M (.COM)</option>
        <option value=dos>8086 DOS (.EXE)</option>
        <option value=riscv32>RISC-V RV32 console (.ELF)</option>
        <option value=eater6502>EATER6502 ROM (.BIN)</option>
        <option value=cowgol-cgen>Standalone C source</option>
      </optgroup>
    </select>
  </label>
  <label>FOSC <input id=fosc value=11059200 size=9></label>
  <label>format
    <select id=format>
      <option value=hex>.hex (packihx)</option>
      <option value=ihx>.ihx (raw)</option>
      <option value=bin>.bin</option>
      <option value=elf>.elf (Cowgol RISC-V)</option>
      <option value=c>.c (Cowgol source export)</option>
    </select>
  </label>
  <button class=primary id=go>Compile</button>
  <button class=ghost id=proj title="Pick a whole Keil project's .c/.h/.uvproj files; translate, link and download one image">Keil project&hellip;</button>
  <input type=file id=projfiles multiple hidden>
  <button class=ghost id=dl disabled>Download</button>
  <button class=ghost id=copy disabled>Copy</button>
  <span id=status class=dim>ready</span>
  <button class=link id=aboutBtn title="Licences, disclaimer and imprint">About</button>
</header>
<main>
  <textarea id=code spellcheck=false>__EXAMPLE__</textarea>
  <aside>
    <div id=tabs>
      <button class=on data-pane=out>Output</button>
      <button data-pane=cgen hidden>C</button>
      <button data-pane=asm hidden>Disassembly</button>
      <button data-pane=mem>Memory</button>
      <button data-pane=log>Log</button>
    </div>
    <div id=panes>
      <pre id=out>Press Compile, or POST to <code>/compile</code> for JSON and
<code>/download</code> for the raw file.

See <a href="/docs">/docs</a> for the schema and <a href="/health">/health</a> for the SDCC version.</pre>
      <pre id=cgen hidden></pre>
      <pre id=asm hidden></pre>
      <pre id=mem hidden></pre>
      <pre id=log hidden></pre>
    </div>
  </aside>
</main>

<dialog id=about>
  <div class=sheet-head>
    <h2>stc-compiler</h2>
    <div class=langs>
      <button class="lang on" data-lang=en>English</button>
      <button class=lang data-lang=de>Deutsch</button>
    </div>
  </div>
  <div class=sheet>__ABOUT__</div>
  <div class=sheet-foot><button class=primary id=aboutClose>Close</button></div>
</dialog>

<script>
const $ = id => document.getElementById(id);
let image = null;          // {bytes: Uint8Array, filename: string}

document.querySelectorAll('#tabs button').forEach(tab => {
  tab.onclick = () => {
    document.querySelectorAll('#tabs button').forEach(b => b.classList.toggle('on', b === tab));
    ['out', 'cgen', 'asm', 'mem', 'log'].forEach(p => { $(p).hidden = (p !== tab.dataset.pane); });
  };
});

function bytesFromBase64(b64) {
  const binary = atob(b64);
  const out = new Uint8Array(binary.length);
  for (let i = 0; i < binary.length; i++) out[i] = binary.charCodeAt(i);
  return out;
}

// .bin is not text, so show a classic offset/hex/ascii dump instead of mojibake.
function hexdump(bytes, limit = 4096) {
  const lines = [];
  const n = Math.min(bytes.length, limit);
  for (let off = 0; off < n; off += 16) {
    const row = bytes.subarray(off, Math.min(off + 16, n));
    const hex = [...row].map(b => b.toString(16).padStart(2, '0')).join(' ').padEnd(47);
    const ascii = [...row].map(b => (b >= 32 && b < 127) ? String.fromCharCode(b) : '.').join('');
    lines.push(off.toString(16).padStart(6, '0') + '  ' + hex + '  |' + ascii + '|');
  }
  if (bytes.length > limit) lines.push(`... ${bytes.length - limit} more bytes`);
  return lines.join('\n');
}

function setBusy(busy) {
  $('go').disabled = busy;
  if (busy) { $('dl').disabled = true; $('copy').disabled = true; }
}

$('go').onclick = async () => {
  setBusy(true);
  $('status').className = 'dim';
  $('status').textContent = 'compiling...';
  image = null;
  const format = $('format').value;
  try {
    const response = await fetch('/compile', {
      method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({
        code: $('code').value,
        language: $('language').value,
        target: $('target').value,
        // Omitted, not null, when the field is off: a sketch is built for
        // its board's crystal unless a clock is SENT, and this field's
        // default is the 8051's 11.0592 MHz.
        fosc: $('fosc').disabled ? undefined : (parseInt($('fosc').value, 10) || null),
        format,
        disassemble: $('language').value !== 'cowgol',
      })
    });
    const data = await response.json();
    if (data.success) {
      image = {bytes: bytesFromBase64(data.base64), filename: data.filename};
      $('status').className = 'ok';
      $('status').textContent = data.bytes + ' bytes → ' + data.filename;
      $('out').textContent = (format === 'bin' || format === 'elf')
        ? hexdump(image.bytes)
        : new TextDecoder().decode(image.bytes);
      $('asm').textContent = data.disassembly || '';
      document.querySelector('#tabs button[data-pane=asm]').hidden = !data.disassembly;
      $('cgen').textContent = data.c || '';
      document.querySelector('#tabs button[data-pane=cgen]').hidden = !data.c;
      $('mem').textContent = data.memory || '(none)';
      $('log').textContent = data.log || '(no warnings)';
      $('dl').disabled = false;
      $('copy').disabled = (format === 'bin' || format === 'elf');
    } else if (data.c && data.toolchain) {
      // Transpiled fine; this service just cannot BUILD it -- a micro:bit is
      // interpreted, an Arduino sketch needs the Arduino build system. The
      // source is the result, so this is a success with a different artefact,
      // not a failure. Download hands back main.py / main.ino.
      image = {bytes: new TextEncoder().encode(data.c),
               filename: data.filename || 'main.txt'};
      $('status').className = 'ok';
      $('status').textContent = image.filename + ' \u2014 source only, needs '
                              + data.toolchain;
      $('out').textContent = data.c;
      $('cgen').textContent = data.c;
      document.querySelector('#tabs button[data-pane=cgen]').hidden = false;
      document.querySelector('#tabs button[data-pane=asm]').hidden = true;
      $('mem').textContent = '(nothing was compiled)';
      $('log').textContent = data.error || '';
      $('dl').disabled = false;
      $('copy').disabled = false;
    } else {
      $('status').className = 'err';
      $('status').textContent = 'failed';
      $('out').textContent = data.error || 'unknown error';
      $('log').textContent = data.log || data.error || '';
    }
  } catch (err) {
    $('status').className = 'err';
    $('status').textContent = 'error';
    $('out').textContent = String(err);
  }
  setBusy(false);
};

$('proj').onclick = () => $('projfiles').click();
$('projfiles').onchange = async () => {
  const picked = Array.from($('projfiles').files);
  if (!picked.length) return;
  setBusy(true);
  $('status').className = 'dim';
  $('status').textContent = 'translating ' + picked.length + ' files...';
  image = null;
  try {
    const files = {};
    for (const f of picked) files[f.name] = await f.text();
    const response = await fetch('/translate-project', {
      method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({
        files, link: true,
        target: $('target').value,
        format: $('format').value,
        disassemble: true,
      })
    });
    const data = await response.json();
    const notes = []
      .concat(data.isr_injected ? ['ISR prototypes injected:',
              ...data.isr_injected.map(s => '  ' + s), ''] : [])
      .concat(data.warnings ? ['warnings:',
              ...data.warnings.map(s => '  ' + s), ''] : [])
      .concat(data.log ? [data.log] : []);
    $('log').textContent = notes.join('\n') || '(no warnings)';
    if (data.success && data.base64) {
      image = {bytes: bytesFromBase64(data.base64), filename: data.filename};
      $('status').className = 'ok';
      $('status').textContent = data.bytes + ' bytes → ' + data.filename;
      $('out').textContent = ($('format').value === 'bin')
        ? hexdump(image.bytes)
        : new TextDecoder().decode(image.bytes);
      $('asm').textContent = data.disassembly || '';
      document.querySelector('#tabs button[data-pane=asm]').hidden = !data.disassembly;
      $('mem').textContent = data.memory || '(none)';
      $('dl').disabled = false;
      $('copy').disabled = ($('format').value === 'bin');
    } else {
      $('status').className = 'err';
      $('status').textContent = data.success === false ? 'failed' : 'translated, link failed';
      $('out').textContent = data.error || 'unknown error';
    }
  } catch (err) {
    $('status').className = 'err';
    $('status').textContent = 'error';
    $('out').textContent = String(err);
  }
  $('projfiles').value = '';
  setBusy(false);
};

$('dl').onclick = () => {
  if (!image) return;
  const url = URL.createObjectURL(new Blob([image.bytes], {type: 'application/octet-stream'}));
  const anchor = document.createElement('a');
  anchor.href = url;
  anchor.download = image.filename;
  document.body.appendChild(anchor);
  anchor.click();
  anchor.remove();
  // Revoke on the next tick; Safari cancels the download if it goes too early.
  setTimeout(() => URL.revokeObjectURL(url), 1000);
};

$('copy').onclick = async () => {
  if (!image) return;
  await navigator.clipboard.writeText(new TextDecoder().decode(image.bytes));
  const previous = $('copy').textContent;
  $('copy').textContent = 'Copied';
  setTimeout(() => { $('copy').textContent = previous; }, 1200);
};

const STARTERS = {c: $('code').value, pseudocode: __PSEUDO_EXAMPLE__,
                  arduino: __ARDUINO_EXAMPLE__, keil: $('code').value,
                  cowgol: 'include "cowgol.coh";\nprint("Hello from Cowgol!\\n");\n'};
const cowgolFormats = Object.freeze({
  'z80-cpm': 'bin', 'i8080-cpm': 'bin', dos: 'bin', riscv32: 'elf',
  eater6502: 'bin', 'cowgol-cgen': 'c', atmega328p: 'hex', 'arduino-nano': 'hex', atmega168p: 'hex',
});
// These six menu entries are reserved for Cowgol. The three AVR entries also
// serve their existing C/Arduino routes, so membership in cowgolFormats alone
// must not disable them when the language changes.
const cowgolOnlyTargets = new Set(['z80-cpm', 'i8080-cpm', 'dos', 'riscv32', 'eater6502', 'cowgol-cgen']);
function targetAvailable(target, language) {
  if (language === 'cowgol') return Object.hasOwn(cowgolFormats, target);
  if (cowgolOnlyTargets.has(target)) return false;
  // A board name selects an Arduino core in sketch mode. Plain C targets the
  // MCU and does not inherit Cowgol's Nano bootloader or memory contract.
  if (target.startsWith('arduino-')) return language === 'arduino' || language === 'pseudocode';
  return true;
}
function syncCowgolFormat() {
  if ($('language').value === 'cowgol') {
    $('format').value = cowgolFormats[$('target').value];
  }
}
$('target').onchange = syncCowgolFormat;
let lastLanguage = $('language').value;
$('language').onchange = () => {
  const next = $('language').value;
  // Only clobber the editor if it still holds the untouched starter program.
  if ($('code').value.trim() === (STARTERS[lastLanguage] || '').trim()) {
    $('code').value = STARTERS[next];
  }
  lastLanguage = next;
  // pseudocode carries CLOCK; a sketch is built for its board's crystal.
  $('fosc').disabled = (next === 'pseudocode' || next === 'arduino' || next === 'cowgol');
  $('format').disabled = next === 'cowgol';
  for (const option of $('target').options) {
    option.dataset.defaultLabel ||= option.textContent;
    option.textContent = next === 'cowgol' && option.dataset.cowgolLabel
      ? option.dataset.cowgolLabel : option.dataset.defaultLabel;
    option.disabled = !targetAvailable(option.value, next);
  }
  if (!targetAvailable($('target').value, next)) {
    $('target').value = next === 'cowgol' ? 'z80-cpm' : 'stc12c5a60s2';
  }
  if (next !== 'cowgol' && ['c', 'elf'].includes($('format').value)) $('format').value = 'hex';
  syncCowgolFormat();
  if (next === 'arduino' && !/^(arduino-|atmega|attiny)/.test($('target').value)) {
    $('target').value = 'arduino-uno';
  }
};
$('language').onchange();

$('aboutBtn').onclick = () => $('about').showModal();
document.querySelectorAll('button.lang').forEach(btn => {
  btn.onclick = () => {
    document.querySelectorAll('button.lang').forEach(b => b.classList.toggle('on', b === btn));
    document.querySelectorAll('#about .pane').forEach(pane => {
      pane.hidden = (pane.dataset.lang !== btn.dataset.lang);
    });
    $('aboutClose').textContent = (btn.dataset.lang === 'de') ? 'Schlie\u00dfen' : 'Close';
  };
});
// Start on the browser's language if it is German.
if ((navigator.language || '').toLowerCase().startsWith('de')) {
  document.querySelector('button.lang[data-lang=de]').click();
} else {
  document.querySelectorAll('#about .pane').forEach(p => { p.hidden = (p.dataset.lang !== 'en'); });
}
$('aboutClose').onclick = () => $('about').close();
// Click outside the sheet closes it; <dialog> already handles Escape.
$('about').addEventListener('click', event => {
  if (event.target === $('about')) $('about').close();
});

// Cmd/Ctrl-Enter compiles, like every other editor.
$('code').addEventListener('keydown', event => {
  if ((event.metaKey || event.ctrlKey) && event.key === 'Enter') { event.preventDefault(); $('go').click(); }
});
</script></body></html>
"""


# The page's starter for `language: "arduino"`: the C++ the C route could
# never take -- a class, String, Serial -- so choosing the language shows why
# it exists.
ARDUINO_EXAMPLE = """\
// An Arduino sketch: real C++ against the Arduino core.
class Blinker {
 public:
  Blinker(uint8_t pin, unsigned long period) : pin_(pin), period_(period) {}
  void begin() { pinMode(pin_, OUTPUT); }
  void update() {
    if (millis() - last_ >= period_) {
      last_ = millis();
      digitalWrite(pin_, !digitalRead(pin_));
      report(last_);          // defined below: its prototype is generated
    }
  }
 private:
  uint8_t pin_;
  unsigned long period_;
  unsigned long last_ = 0;
};

Blinker led(LED_BUILTIN, 500);

void setup() {
  Serial.begin(9600);
  Serial.println(F("hello from C++"));
  led.begin();
}

void loop() {
  led.update();
}

void report(unsigned long t) {
  Serial.println(String("toggled at ") + t + " ms");
}
"""


@app.get("/", response_class=HTMLResponse)
async def index():
    # RCDATA inside <textarea> tolerates a bare "<", but "&" would be read as
    # an entity -- and the example has "&=" in it. Escape properly.
    return (PAGE.replace("__EXAMPLE__", html.escape(EXAMPLE))
                .replace("__PSEUDO_EXAMPLE__", json.dumps(stc_pseudocode.EXAMPLE))
                .replace("__ARDUINO_EXAMPLE__",
                         json.dumps(ARDUINO_EXAMPLE).replace("</", "<\\/"))
                .replace("__ABOUT__", about_html()))
