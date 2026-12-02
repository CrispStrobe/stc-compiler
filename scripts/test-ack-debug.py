#!/usr/bin/env python3
"""
test-ack-debug -- an ACK build's debug data, end to end (I51-PLAN M5.2).

The multi-WHEN pseudocode fixture of test-symtab.py is built through the
service with toolchain "ack", disassemble and symbols on, and then:

  * the response carries what the SDCC route's does: `listing`
    {asm, lineMap, format, v: 1} and the spec-004 table with bw_ms and every
    task's state, until and yields; with a runnable sdcc, the same fixture
    built by SDCC has the same tasks, yield states and labels;
  * emu8051-stc (its WASM build; EMU8051_JS=<checkout>/build/emu8051.js)
    loads the image, halts at a code breakpoint on EVERY yield address with
    the task's state variable (read from the table's space and address)
    equal to that yield's state, sees bw_ms advance, and steps instruction by
    instruction from a yield to the next source line of the lineMap. With
    sdcc present, the (task_state, bw_ms) seen at every yield must equal the
    SDCC build's: the two images run the same schedule;
  * ucsim-stc (UCSIM=<path to ucsim_51>) halts at every yield address too,
    with the state read from the table's emitted space (`di`/`dx`).

Each emulator part is skipped, and says so, when its variable is unset.
Needs an ACK bundle (STC_ACK_BUNDLE or vendor/ack) and node for emu8051-stc.
"""

from __future__ import annotations

import base64
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import ack_build                           # noqa: E402
import app                                 # noqa: E402

FIXTURE = (ROOT / "scripts/test-symtab.py").read_text().split('FIXTURE = """')[1].split('"""')[0]

checks = failures = 0


def ok(cond, what):
    global checks, failures
    checks += 1
    if not cond:
        failures += 1
    print(f"  {'ok  ' if cond else 'FAIL'} {what}")


def build(toolchain):
    return app.build(app.CompileReq(code=FIXTURE, language="pseudocode", toolchain=toolchain,
                                    disassemble=True, symbols=True))


def have_sdcc():
    try:
        return app.build(app.CompileReq(code="void main(void){}\n"))["success"]
    except Exception:   # noqa: BLE001 - no runnable sdcc here
        return False


def emu8051(work, tag, out):
    for name, data in (("hex", base64.b64decode(out["base64"])),
                       ("sym.json", json.dumps(out["symbols"]).encode()),
                       ("lst.json", json.dumps(out["listing"]).encode())):
        (work / f"{tag}.{name}").write_bytes(data)
    r = subprocess.run(["node", str(ROOT / "scripts/emu8051-debug-step.mjs"),
                        os.environ["EMU8051_JS"], *(str(work / f"{tag}.{n}")
                                                    for n in ("hex", "sym.json", "lst.json"))],
                       capture_output=True, text=True, timeout=300)
    if r.returncode:
        print(r.stderr)
        return None
    return json.loads(r.stdout)


def main() -> int:
    if not (ack_build.bundle_root() / "bin/ack").exists():
        print("test-ack-debug: SKIP, no ACK bundle (set STC_ACK_BUNDLE)")
        return 0
    out = build("ack")
    print("the ACK build and its debug data")
    ok(out.get("success"), f"compiles: {out.get('error') or out.get('log') or ''}")
    if not out.get("success"):
        return 1
    lst, sym = out["listing"], out["symbols"]
    ok(set(lst) == {"asm", "lineMap", "format", "v"} and lst["v"] == 1, "listing shape")
    ok(out["disassembly"] == lst["asm"], "disassembly is the listing's asm")
    ok(sym is not None, f"a symbol table ({out.get('symbols_error')})")
    sched = sym["scheduler"]
    ok(sched["bw_ms"]["space"] in ("iram", "xram", "sfr"),
       f"bw_ms has an explicit space ({sched['bw_ms']['space']})")
    ok([t["name"] for t in sched["tasks"]] == ["bw_task0", "bw_task1"], "two tasks")

    sdcc = build("sdcc") if have_sdcc() else None
    if sdcc and sdcc.get("success") and sdcc.get("symbols"):
        print("the same fixture through SDCC")
        shape = lambda s: [(t["name"], [(y["state"], y["label"]) for y in t["yields"]])
                           for t in s["scheduler"]["tasks"]]
        ok(shape(sym) == shape(sdcc["symbols"]), "same tasks, yield states and labels")
        ok(set(lst) == set(sdcc["listing"]), "same listing fields")
        ok(set(sym) == set(sdcc["symbols"]), "same symbol table fields")
    else:
        sdcc = None
        print("  skip SDCC comparison (no runnable sdcc)")

    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp)
        if os.environ.get("EMU8051_JS") and shutil.which("node"):
            print("emu8051-stc: breakpoints on every yield, then a step")
            got = emu8051(work, "ack", out)
            ok(got is not None, "the debug driver ran")
            if got:
                for h in got["hits"]:
                    ok(h["halted"] and h["pc"] == h["addr"] and h["task_state"] == h["state"],
                       f"{h['task']} state {h['state']}: halted at 0x{h['pc']:04X}, "
                       f"state variable {h['task_state']}, bw_ms {h['bw_ms']}")
                ok(any(h.get("bw_ms_later", 0) > h["bw_ms"] for h in got["hits"]),
                   "bw_ms advances between two hits")
                st = got["step"]
                ok(st["to"] is not None and st["to_line"] != st["from_line"],
                   f"stepped from line {st['from_line']} to line {st['to_line']} "
                   f"in {st['instructions']} instructions")
                if sdcc:
                    ref = emu8051(work, "sdcc", sdcc)
                    key = lambda r: [(h["task"], h["state"], h["task_state"], h["bw_ms"],
                                      h.get("bw_ms_later")) for h in r["hits"]]
                    ok(ref is not None and key(got) == key(ref),
                       "every yield is reached with the same state and bw_ms as the SDCC build")
        else:
            print("  skip emu8051-stc (set EMU8051_JS=<emu8051-stc>/build/emu8051.js; needs node)")

        if os.environ.get("UCSIM"):
            print("ucsim-stc: breakpoints on every yield")
            hexf = work / "ack-ucsim.hex"
            hexf.write_bytes(base64.b64decode(out["base64"]))
            for t in sched["tasks"]:
                loc = t["state"]
                space_cmd = {"iram": "di", "xram": "dx", "sfr": "ds"}.get(loc["space"])
                if not space_cmd:
                    ok(False, f"{t['name']} state has unknown space {loc['space']!r}")
                    continue
                for y in t["yields"]:
                    cmds = (f"break 0x{y['addr']:04x}\nrun\npc\n"
                            f"{space_cmd} 0x{loc['addr']:04x} 0x{loc['addr'] + 1:04x}\nquit\n")
                    r = subprocess.run([os.environ["UCSIM"], "-t", "STC12", str(hexf)],
                                       input=cmds, capture_output=True, text=True, timeout=120)
                    stop = re.search(r"Stop at 0x0*([0-9a-f]+):.*Breakpoint", r.stdout)
                    mem = re.search(rf"^0x0*{loc['addr']:x}\s+([0-9a-f]{{2}})\s+([0-9a-f]{{2}})",
                                    r.stdout, re.M)
                    value = int(mem.group(1), 16) | int(mem.group(2), 16) << 8 if mem else None
                    ok(stop and int(stop.group(1), 16) == y["addr"] and value == y["state"],
                       f"{t['name']} state {y['state']}: ucsim halted at "
                       f"{stop.group(1) if stop else '?'}, {loc['space']} state {value}")
        else:
            print("  skip ucsim-stc (set UCSIM=<ucsim-stc>/ucsim/src/sims/s51.src/ucsim_51)")

    print(f"\n{checks} checks, {failures} failures")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
