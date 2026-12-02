"""Hosted Cowgol boundary, plus real compiler/emulator contract tests.

The dedicated Cowgol CI job installs the pinned bundle and requires all real
toolchain checks. The ordinary Python suite also runs every input guard.
"""

import asyncio
import base64
import hashlib
from html.parser import HTMLParser
import json
import os
from pathlib import Path
import shutil
import struct
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import cowgol_build as cowgol

BW_BOARD_PIN = "d21d6d8b819263eb08231134b7556efa82289a90"

HELLO = '''include "cowgol.coh";
var total: uint16 := 0;
var count: uint8 := 0;
while count < 7 loop
    total := total + 6;
    count := count + 1;
end loop;
if total == 42 then
    print("Cowgol ");
    print_i16(total);
    print_nl();
end if;
'''


def request(**values):
    defaults = dict(code=HELLO, language="cowgol", target="z80-cpm", format="bin",
                    options=[], defines={}, disassemble=False, symbols=False)
    defaults.update(values)
    return SimpleNamespace(**defaults)


class CowgolBoundaryTests(unittest.TestCase):
    def test_trusted_includes_and_literals(self):
        source = '# @asm "ignored"; include "/etc/passwd";\ninclude "cowgol.coh";\nprint("include @asm #");\nvar c := \'#\';'
        self.assertIsNone(cowgol.reject_source(source, "cpmz"))
        self.assertIsNone(cowgol.reject_source('include "brickwright.coh";', "cgen"))

    def test_include_paths_and_escapes_are_refused_before_toolchain_access(self):
        for name in ("/etc/passwd", "../cowgol.coh", "unknown.coh", "rt/cowgol.coh", "cowgol\\x2ecoh"):
            with self.subTest(name=name):
                result = cowgol.build_cowgol(request(code=f'include "{name}";'))
                self.assertFalse(result["success"])
                self.assertEqual(result["stage"], "source")
        self.assertIsNone(cowgol.reject_source('include "brickwright.coh";', "cpmz"))

    def test_inline_assembler_and_external_names_are_refused(self):
        for source in ('@asm "%include /etc/passwd";', 'extern "bad";', '@extern "bad";'):
            with self.subTest(source=source):
                result = cowgol.build_cowgol(request(code="# comment\n" + source))
                self.assertFalse(result["success"])
                self.assertEqual(result["line"], 2)

    def test_target_format_and_options_are_explicit(self):
        for values in ({"target": "stc12c5a60s2"}, {"format": "hex"}, {"options": ["-I/etc"]},
                       {"defines": {"X": "1"}}, {"symbols": True}, {"disassemble": True}):
            with self.subTest(values=values):
                self.assertFalse(cowgol.build_cowgol(request(**values))["success"])

    def test_source_limits_and_nul_are_refused(self):
        self.assertIsNotNone(cowgol.reject_source("#" * (cowgol.MAX_SOURCE_BYTES + 1), "cgen"))
        self.assertIsNotNone(cowgol.reject_source("\0", "cgen"))

    def test_riscv_refuses_filesystem_header_before_compiling(self):
        for target, output_format in (("riscv32", "elf"), ("eater6502", "bin"), ("atmega328p", "hex"), ("arduino-nano", "hex"), ("atmega168p", "hex")):
            with self.subTest(target=target):
                result = cowgol.build_cowgol(request(target=target, format=output_format, code='include "file.coh";'))
                self.assertFalse(result["success"])
                self.assertEqual(result["stage"], "source")

    def test_avr_hex_and_elf_layout_require_matching_memory_evidence(self):
        image = bytearray(110)
        image[:4] = b"\x0c\x94\x34\x00"  # JMP $0068 after 26 four-byte vectors
        def record(address, kind, data=b""):
            payload = bytes([len(data), address >> 8, address & 255, kind]) + data
            return ":" + (payload + bytes([-sum(payload) & 255])).hex().upper() + "\n"
        artifact = ("".join(record(address, 0, image[address:address + 16])
                           for address in range(0, len(image), 16)) + record(0, 1)).encode()
        elf = bytearray(52)
        elf[:7] = b"\x7fELF\x01\x01\x01"
        struct.pack_into("<HHI", elf, 16, 2, 83, 1)
        values = {"__data_start": 0x800100, "__data_end": 0x800102, "__bss_end": 0x800420,
                  "__data_load_start": 108, "__data_load_end": 110, "__stack": 0x8ff,
                  "ram": 0x800220, "cowgol_avr_halted": 0x800210, "cowgol_avr_status": 0x800211}
        def listing(changes=None, sizes=None):
            byte_sizes = {"ram": 512, "cowgol_avr_halted": 1, "cowgol_avr_status": 1, **(sizes or {})}
            return "\n".join(f"{value:08x} g O .bss {byte_sizes.get(name, 0):08x} {name}"
                              for name, value in {**values, **(changes or {})}.items())
        self.assertEqual(cowgol.avr_hex(artifact), image)
        layout = cowgol.avr_memory(listing(), artifact, elf)
        self.assertEqual((layout["heap_end"] - layout["heap_start"], layout["stack_reserve"]), (512, 512))
        self.assertEqual(cowgol.avr_memory(listing(), artifact, elf, 0x7800)["flash_limit"], 30720)
        smaller = {"__bss_end": 0x800230, "ram": 0x800180, "__stack": 0x4ff,
                   "cowgol_avr_halted": 0x800110, "cowgol_avr_status": 0x800111}
        small_layout = cowgol.avr_memory(listing(smaller, {"ram": 128}), artifact, elf, 0x4000, "atmega168p")
        self.assertEqual((small_layout["mcu"], small_layout["ram_end"], small_layout["stack_start"],
                          small_layout["heap_size"], small_layout["flash_size"]),
                         ("atmega168p", 0x500, 0x300, 128, 0x4000))
        # Neither the Uno's stack/heap nor its bootloader boundary is valid on 168P.
        for changes, sizes in (({}, {}), (smaller, {"ram": 512}),
                               ({**smaller, "__stack": 0x8ff}, {"ram": 128}),
                               ({**smaller, "__bss_end": 0x800301}, {"ram": 128})):
            with self.assertRaises(ValueError):
                cowgol.avr_memory(listing(changes, sizes), artifact, elf, 0x4000, "atmega168p")
        with self.assertRaises(ValueError):
            cowgol.avr_memory(listing(smaller, {"ram": 128}), artifact, elf, 0x7e00, "atmega168p")
        for changes in ({"__bss_end": 0x800701}, {"__stack": 0x6ff}, {"ram": 0x800500},
                        {"__data_load_end": 112}, {"cowgol_avr_halted": 0x800230}, {"__data_load_start": 104}):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                cowgol.avr_memory(listing(changes), artifact, elf)
        for invalid in (artifact.replace(b"0C94", b"0C95", 1), artifact[:-12],
                        artifact + record(0, 0, b"x").encode(), artifact.replace(b":00000001FF", b":00000001FE"),
                        (record(0, 2, b"\x00\x00") + artifact.decode()).encode()):
            with self.assertRaises(ValueError):
                cowgol.avr_hex(invalid)
        wrong_cpu = elf.copy()
        struct.pack_into("<H", wrong_cpu, 18, 243)
        with self.assertRaises(ValueError):
            cowgol.avr_memory(listing(), artifact, wrong_cpu)

    def test_nano_has_an_independent_30_kib_flash_boundary(self):
        self.assertNotIn("arduino-nano", cowgol.ALIASES)
        self.assertEqual(cowgol.TARGETS["arduino-nano"]["flash_limit"], 30720)
        self.assertEqual(cowgol.TARGETS["arduino-nano"]["board"], "arduino-nano")
        def hex_image(size):
            image = bytearray(size)
            image[:4] = b"\x0c\x94\x34\x00"
            records = []
            for address in range(0, size, 16):
                data = image[address:address + 16]
                payload = bytes([len(data), address >> 8, address & 255, 0]) + data
                records.append(":" + (payload + bytes([-sum(payload) & 255])).hex().upper())
            return ("\n".join(records) + "\n:00000001FF\n").encode()
        self.assertEqual(len(cowgol.avr_hex(hex_image(0x7800), 0x7800)), 0x7800)
        self.assertEqual(len(cowgol.avr_hex(hex_image(0x4000), 0x4000, "atmega168p")), 0x4000)
        with self.assertRaisesRegex(ValueError, "exceeds flash"):
            cowgol.avr_hex(hex_image(0x4002), 0x4000, "atmega168p")
        with self.assertRaisesRegex(ValueError, "qualified flash boundary"):
            cowgol.avr_hex(hex_image(0x4000), 0x4000)
        with self.assertRaisesRegex(ValueError, "qualified flash boundary"):
            cowgol.avr_hex(hex_image(0x4000), 0x4000, "atmega168")
        # An image fitting the Uno is not necessarily safe for either Nano bootloader.
        larger = hex_image(0x7802)
        self.assertEqual(len(cowgol.avr_hex(larger)), 0x7802)
        with self.assertRaisesRegex(ValueError, "exceeds flash"):
            cowgol.avr_hex(larger, 0x7800)
        with self.assertRaisesRegex(ValueError, "qualified flash boundary"):
            cowgol.avr_hex(larger, 0x8000)

    def test_eater_rom_requires_ram_relocation_and_vector_evidence(self):
        labels = {"LOMEM": 0x240, "eater_workspace_end": 0x230, "eater_zp_end": 38,
                  "eater_code_end": 0x8110, "eater_data_load": 0x8100, "eater_data_size": 16,
                  "eater_reset": 0x8000, "eater_irq": 0x8004, "eater_halt": 0x8003}
        rom = bytearray(b"\xea" * 32768)
        rom[3] = 0xdb
        rom[4] = 0x40
        struct.pack_into("<HHH", rom, 0x7ffa, 0x8004, 0x8000, 0x8004)

        def listing(values):
            return "\n".join(f"{key} = ${value:x}" if index % 2 else f"{key} = {value}"
                             for index, (key, value) in enumerate(values.items()))

        self.assertEqual(cowgol.eater_memory(listing(labels), rom)["lomem"], 0x240)
        for bad in ({"LOMEM": 0x3ff9}, {"eater_workspace_end": 0x100}, {"eater_zp_end": 257},
                    {"eater_data_size": 17}, {"eater_code_end": 0x10000}, {"eater_reset": 0x8100},
                    {"eater_irq": 0x8101}):
            with self.subTest(labels=bad), self.assertRaises(ValueError):
                cowgol.eater_memory(listing({**labels, **bad}), rom)
        wrong_vector = rom.copy()
        struct.pack_into("<H", wrong_vector, 0x7ffc, 0x8100)
        wrong_halt = rom.copy()
        wrong_halt[3] = 0xea
        wrong_irq = rom.copy()
        wrong_irq[4] = 0xea
        for candidate in (wrong_vector, wrong_halt, wrong_irq, rom[:-1]):
            with self.assertRaises(ValueError):
                cowgol.eater_memory(listing(labels), candidate)
        with self.assertRaises(ValueError):
            cowgol.eater_memory(listing(labels) + "\nLOMEM = 576", rom)

    def test_riscv_elf_validation_counts_uninitialized_workspace(self):
        # One code segment with eight initialized bytes and eight BSS bytes.
        image = bytearray(0x108)
        image[:7] = b"\x7fELF\x01\x01\x01"
        struct.pack_into("<HHIIIIIHHHHHH", image, 16,
                         2, 243, 1, 0x1000, 52, 0, 0, 52, 32, 1, 0, 0, 0)
        struct.pack_into("<IIIIIIII", image, 52, 1, 0x100, 0x1000, 0x1000, 8, 16, 5, 0x100)
        image[0x100:] = b"12345678"
        parsed = cowgol.riscv_image(image)
        self.assertEqual(parsed["entry"], 0x1000)
        self.assertEqual(base64.b64decode(parsed["segments"][0]["bytes"]), b"12345678" + bytes(8))
        invalid = []
        huge_bss = image.copy()
        struct.pack_into("<I", huge_bss, 52 + 20, cowgol.RISCV_STATIC_END - 0x1000 + 1)
        invalid.append(huge_bss)
        bss_entry = image.copy()
        struct.pack_into("<I", bss_entry, 24, 0x1008)
        invalid.append(bss_entry)
        wrong_cpu = image.copy()
        struct.pack_into("<H", wrong_cpu, 18, 40)
        invalid.append(wrong_cpu)
        wrong_endian = image.copy()
        wrong_endian[5] = 2
        invalid.append(wrong_endian)
        wrong_physical = image.copy()
        struct.pack_into("<I", wrong_physical, 52 + 12, 0x2000)
        invalid.append(wrong_physical)
        truncated = image[:-1]
        invalid.append(truncated)
        overlap = image.copy()
        struct.pack_into("<H", overlap, 44, 2)
        overlap[84:116] = overlap[52:84]
        invalid.append(overlap)
        for candidate in invalid:
            with self.subTest(header=candidate[:84].hex()), self.assertRaises(ValueError):
                cowgol.riscv_image(candidate)

    def test_missing_bundle_is_reported_without_c_fallback(self):
        with tempfile.TemporaryDirectory() as temporary, patch.dict(
                os.environ, {"COWGOL_BUNDLE": temporary, "COWGOL_WASM_SOURCE": ""}):
            self.assertEqual(cowgol.bundle_status()["targets"], {})
            result = cowgol.build_cowgol(request())
            self.assertFalse(result["success"])
            self.assertEqual(result["stage"], "toolchain")

    def test_missing_riscv_gcc_does_not_hide_the_installed_c_export(self):
        with tempfile.TemporaryDirectory() as temporary, patch.dict(
                os.environ, {"COWGOL_BUNDLE": temporary, "COWGOL_WASM_SOURCE": ""}):
            directory = Path(temporary)
            for name in ("bin/cowfe-cgen", "bin/cowbe-cgen", "bin/cowlink-cgen", "rt/cgen/cowgol.coh",
                         "rt/cgen/brickwright.coh", "rt/common.coh", "rt/cgen/cowgol.h",
                         "rt/cgen/brickwright.h", "rt/cgen/brickwright-console.h"):
                output = directory / name
                output.parent.mkdir(parents=True, exist_ok=True)
                output.write_text("test bundle marker")
            (directory / "manifest.json").write_text(json.dumps({"schema": 1,
                "source_commit": "1" * 40, "targets": ["cowgol-cgen", "riscv32"]}))
            with patch.object(cowgol, "_riscv_toolchain", return_value=None):
                self.assertEqual(set(cowgol.bundle_status()["targets"]), {"cowgol-cgen"})
                result = cowgol.build_cowgol(request(target="riscv32", format="elf"))
                self.assertEqual(result["stage"], "toolchain")
                self.assertIn("riscv-gcc/picolibc", result["error"])

    def test_missing_avr_gcc_is_explicit_and_does_not_hide_c_export(self):
        with tempfile.TemporaryDirectory() as temporary, patch.dict(
                os.environ, {"COWGOL_BUNDLE": temporary, "COWGOL_WASM_SOURCE": ""}):
            directory = Path(temporary)
            for name in cowgol._required(cowgol.TARGETS["atmega328p"])[0]:
                output = directory / name
                output.parent.mkdir(parents=True, exist_ok=True)
                output.write_text("test bundle marker")
            (directory / "manifest.json").write_text(json.dumps({"schema": 1,
                "source_commit": "1" * 40, "targets": ["cowgol-cgen", "atmega328p", "arduino-nano", "atmega168p"]}))
            with patch.object(cowgol, "_avr_toolchain", return_value=None):
                self.assertEqual(set(cowgol.bundle_status()["targets"]), {"cowgol-cgen"})
                for target in ("atmega328p", "arduino-nano", "atmega168p"):
                    result = cowgol.build_cowgol(request(target=target, format="hex"))
                    self.assertEqual(result["stage"], "toolchain")
                    self.assertEqual(result["toolchain"], "cowgol-" + target)
                    self.assertIn("AVR GCC/avr-libc", result["error"])

    def test_corrupt_bundle_fails_content_hash(self):
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            (directory / "rt").mkdir()
            (directory / "rt/common.coh").write_text("corrupt")
            (directory / "manifest.json").write_text(json.dumps({"sha256": {
                "rt/common.coh": hashlib.sha256(b"expected").hexdigest()}}))
            with self.assertRaisesRegex(ValueError, "checksum mismatch"):
                cowgol._stage_bundle(directory)

    def test_cpm_layout_guard_requires_static_storage_evidence(self):
        self.assertEqual(cowgol.cpm_memory("top 164\nws = 1e4\nlomem = 1ec\n", 100)["lomem"], 0x1ec)
        for listing in ("top 164\n", "top 164\nws = 1e4\nlomem = d001\n", "top 164\nws = 1e4\nlomem = 100\n"):
            with self.subTest(listing=listing), self.assertRaises(ValueError):
                cowgol.cpm_memory(listing, 100)

    def test_api_routes_cowgol_without_generic_c_validation(self):
        from app import CompileReq, build, transpile_only
        response = {"success": True, "artifact_kind": "source"}
        with patch.object(cowgol, "build_cowgol", return_value=response) as compiler:
            self.assertEqual(build(CompileReq(code=HELLO, language="cowgol", target="z80-cpm", format="bin")), response)
            self.assertEqual(compiler.call_args.args[0].target, "z80-cpm")
            self.assertEqual(asyncio.run(transpile_only(CompileReq(code=HELLO, language="cowgol"))), response)
            self.assertEqual(compiler.call_args.args[0].target, "cowgol-cgen")
            self.assertEqual(compiler.call_args.args[0].format, "c")

    def test_http_cowgol_transpile_and_download_share_the_compile_guard(self):
        import app
        from fastapi.responses import JSONResponse
        limited = JSONResponse({"success": False, "error": "rate limited"}, status_code=429)
        req = app.CompileReq(code=HELLO, language="cowgol", target="z80-cpm", format="bin")
        with patch.object(app, "_guarded_build", return_value=limited) as guarded:
            self.assertIs(asyncio.run(app.transpile_only(req, object())), limited)
            self.assertEqual(guarded.call_args.args[0].target, "cowgol-cgen")
            self.assertIs(asyncio.run(app.download(req, object())), limited)
            self.assertEqual(guarded.call_args.args[0].target, "z80-cpm")

    def test_demo_builds_all_cowgol_targets_and_preserves_shared_avr_routes(self):
        from app import PAGE, CompileReq, build

        class TargetOptions(HTMLParser):
            def __init__(self):
                super().__init__(convert_charrefs=True)
                self.in_target = False
                self.current = None
                self.options = []

            def handle_starttag(self, tag, attrs):
                attrs = dict(attrs)
                if tag == "select":
                    self.in_target = attrs.get("id") == "target"
                if tag == "option" and self.in_target:
                    self.current = {"value": attrs["value"], "textContent": "", "dataset": {}}
                    if "data-cowgol-label" in attrs:
                        self.current["dataset"]["cowgolLabel"] = attrs["data-cowgol-label"]
                    self.options.append(self.current)

            def handle_data(self, data):
                if self.current is not None:
                    self.current["textContent"] += data

            def handle_endtag(self, tag):
                if tag == "option":
                    self.current = None
                if tag == "select":
                    self.in_target = False

        parser = TargetOptions()
        parser.feed(PAGE)
        node = shutil.which("node")
        if not node:
            if os.environ.get("REQUIRE_COWGOL_TOOLCHAIN") == "1":
                self.fail("Cowgol CI requires Node to exercise the demo's real event handlers")
            self.skipTest("Node is unavailable for the demo JavaScript execution test")
        # Execute the actual event handlers with lightweight DOM controls and a
        # captured HTTP boundary. No frontend target/format logic is replaced.
        script = r'''
const assert = require('node:assert/strict');
const vm = require('node:vm');
const input = JSON.parse(require('node:fs').readFileSync(0, 'utf8'));
const controls = Object.fromEntries(['language', 'target', 'code', 'format', 'fosc',
  'go', 'dl', 'copy', 'status', 'out', 'asm', 'cgen', 'mem', 'log'].map(id => [id, {}]));
controls.language.value = 'c'; controls.target.value = 'stc12c5a60s2';
controls.target.options = input.options;
controls.code.value = 'untouched C'; controls.format.value = 'hex'; controls.fosc.value = '11059200';
const requests = [];
const context = vm.createContext({
  $: id => controls[id], TextDecoder, Uint8Array,
  document: {querySelector: () => ({})},
  setBusy: () => {},
  bytesFromBase64: b64 => Uint8Array.from(Buffer.from(b64, 'base64')),
  hexdump: () => 'binary artifact',
  fetch: async (url, request) => {
    assert.equal(url, '/compile');
    requests.push(JSON.parse(request.body));
    return {json: async () => ({success: true, base64: 'OklOVEVMSEVY',
      bytes: 9, filename: 'program.hex'})};
  },
});
const start = input.page.indexOf('const STARTERS =');
const endMarker = "$('language').onchange();";
const end = input.page.indexOf(endMarker, start) + endMarker.length;
assert.ok(start > 0 && end > start);
const source = input.page.slice(start, end)
  .replace('__PSEUDO_EXAMPLE__', JSON.stringify('untouched pseudocode'))
  .replace('__ARDUINO_EXAMPLE__', JSON.stringify('untouched Arduino'));
vm.runInContext('let image = null;\n' + source, context);
const compileStart = input.page.indexOf("$('go').onclick = async () => {");
const compileEnd = input.page.indexOf("$('proj').onclick", compileStart);
assert.ok(compileStart > 0 && compileEnd > compileStart);
vm.runInContext(input.page.slice(compileStart, compileEnd), context);
const changeLanguage = language => { controls.language.value = language; controls.language.onchange(); };
const changeTarget = target => { controls.target.value = target; controls.target.onchange(); };
const option = target => controls.target.options.find(entry => entry.value === target);
(async () => {
  changeLanguage('cowgol');
  assert.equal(controls.target.value, 'z80-cpm');
  const formats = {'z80-cpm': 'bin', 'i8080-cpm': 'bin', dos: 'bin', riscv32: 'elf',
    eater6502: 'bin', 'cowgol-cgen': 'c', atmega328p: 'hex', 'arduino-nano': 'hex', atmega168p: 'hex'};
  assert.deepEqual(controls.target.options.filter(entry => !entry.disabled).map(entry => entry.value).sort(),
    Object.keys(formats).sort());
  for (const [target, format] of Object.entries(formats)) {
    changeTarget(target);
    assert.equal(controls.format.value, format, target);
    assert.equal(controls.format.disabled, true);
    await controls.go.onclick();
    const sent = requests.at(-1);
    assert.equal(sent.target, target); assert.equal(sent.format, format);
    assert.equal(sent.language, 'cowgol'); assert.equal(sent.disassemble, false);
    assert.equal(Object.hasOwn(sent, 'fosc'), false);
    assert.equal(controls.dl.disabled, false);
    assert.equal(controls.copy.disabled, format === 'bin' || format === 'elf');
  }
  assert.match(option('atmega328p').textContent, /Arduino Uno.*\.HEX/);
  assert.match(option('arduino-nano').textContent, /Classic Arduino Nano.*\.HEX/);
  assert.match(option('atmega168p').textContent, /Bare ATmega168P.*\.HEX/);
  controls.code.value = 'authored source';
  changeTarget('atmega328p'); changeLanguage('c');
  assert.equal(controls.target.value, 'atmega328p');
  assert.equal(option('atmega328p').disabled, false);
  assert.equal(controls.fosc.disabled, false); assert.equal(controls.format.disabled, false);
  assert.equal(option('arduino-nano').disabled, true);
  assert.equal(controls.code.value, 'authored source');
  changeTarget('atmega168p');
  assert.equal(option('atmega168p').disabled, false);
  assert.equal(option('atmega168p').textContent, 'ATmega168P');
  changeLanguage('cowgol'); changeTarget('arduino-nano'); changeLanguage('c');
  assert.equal(controls.target.value, 'stc12c5a60s2');
  changeLanguage('arduino');
  assert.equal(controls.target.value, 'arduino-uno');
  assert.equal(option('arduino-nano').disabled, false);
  changeTarget('arduino-nano'); changeLanguage('cowgol');
  assert.equal(controls.target.value, 'arduino-nano'); assert.equal(controls.format.value, 'hex');
  changeTarget('cowgol-cgen'); changeLanguage('arduino');
  assert.equal(controls.target.value, 'arduino-uno'); assert.equal(controls.format.value, 'hex');
  assert.equal(controls.code.value, 'authored source');
  assert.equal(option('arduino-nano').textContent, 'Arduino Nano');
  console.log(JSON.stringify({requests: requests.length, passed: true}));
})().catch(error => { console.error(error); process.exitCode = 1; });
'''
        executed = subprocess.run([node, "-e", script], input=json.dumps({"page": PAGE, "options": parser.options}),
                                  text=True, capture_output=True, timeout=10)
        self.assertEqual(executed.returncode, 0, executed.stderr)
        self.assertEqual(json.loads(executed.stdout)["requests"], 9)
        # Nano's Cowgol board profile must never add a plain-C board alias.
        unsupported = build(CompileReq(code="int main(void) { return 0; }", language="c", target="arduino-nano"))
        self.assertFalse(unsupported["success"])
        self.assertIn("unknown target", unsupported["error"])


class CowgolCompilerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        required = {"cowgol-cgen", "z80-cpm", "i8080-cpm", "dos"}
        if not required <= set(cowgol.bundle_status()["targets"]):
            if os.environ.get("REQUIRE_COWGOL_TOOLCHAIN") == "1":
                raise AssertionError("CI requires the pinned C, CP/M and DOS Cowgol targets; build the bundle first")
            raise unittest.SkipTest("Cowgol bundle is not installed")

    def compile(self, target, **values):
        result = cowgol.build_cowgol(request(target=target, format="c" if target == "cowgol-cgen" else "bin", **values))
        self.assertTrue(result["success"], result)
        image = base64.b64decode(result["base64"], validate=True)
        self.assertEqual(len(image), result["bytes"])
        self.assertTrue(result["toolchain"].startswith("cowgol-"))
        self.assertRegex(result["compiler_commit"], r"^[a-f0-9]{40}$")
        return result, image

    def oracle(self, name):
        path = os.environ.get(name)
        if not path or not Path(path).is_file():
            if os.environ.get("REQUIRE_COWGOL_TOOLCHAIN") == "1":
                self.fail(f"CI requires {name}")
            self.skipTest(f"set {name} to exercise native program execution")
        return path

    def test_cpms_compile_and_execute_in_emulator(self):
        emulator = self.oracle("COWGOL_CPMEMU")
        for target in ("z80-cpm", "i8080-cpm"):
            with self.subTest(target=target), tempfile.TemporaryDirectory() as temporary:
                result, image = self.compile(target)
                self.assertEqual(result["origin"], 0x100)
                self.assertEqual(result["filename"], "main.com")
                self.assertLess(len(image), 0xcf00)
                self.assertLessEqual(result["memory_end"], 0xd000)
                program = Path(temporary) / "main.com"
                program.write_bytes(image)
                output = subprocess.run([emulator, str(program)], capture_output=True, text=True, timeout=10, check=True)
                self.assertEqual(output.stdout.strip(), "Cowgol 42")

    def test_dos_compiles_and_executes_in_emu2(self):
        emulator = self.oracle("COWGOL_EMU2")
        result, image = self.compile("dos")
        self.assertEqual(image[:2], b"MZ")
        self.assertEqual(result["filename"], "main.exe")
        with tempfile.TemporaryDirectory() as temporary:
            program = Path(temporary) / "main.exe"
            program.write_bytes(image)
            output = subprocess.run([emulator, str(program)], capture_output=True, text=True, timeout=10, check=True)
            self.assertEqual(output.stdout.strip(), "Cowgol 42")

    def test_standalone_c_builds_and_runs_without_cowgol_headers(self):
        compiler = shutil.which("cc")
        if not compiler:
            self.skipTest("C compiler unavailable")
        result, image = self.compile("cowgol-cgen")
        self.assertEqual(result["artifact_kind"], "source")
        self.assertEqual(result["c"].encode(), image)
        self.assertIn(b"Redistribution", image)
        with tempfile.TemporaryDirectory() as temporary:
            source, binary = Path(temporary) / "main.c", Path(temporary) / "main"
            source.write_bytes(image)
            subprocess.run([compiler, "-std=gnu99", "-fwrapv", "-fno-strict-aliasing", str(source), "-o", str(binary)],
                           capture_output=True, text=True, timeout=15, check=True)
            output = subprocess.run([str(binary)], capture_output=True, text=True, timeout=10, check=True)
            self.assertEqual(output.stdout.strip(), "Cowgol 42")

    def test_real_diagnostics_keep_source_line_and_fail(self):
        result = cowgol.build_cowgol(request(code='include "cowgol.coh";\nthis is invalid;'))
        self.assertFalse(result["success"])
        self.assertIn("main.cow", result["log"])
        self.assertNotIn("cowgol-request-", result["log"])

    def test_portable_console_bridge_signed_limits_on_each_machine(self):
        source = '''include "cowgol.coh";
include "brickwright.coh";
bw_print_text("console");
bw_print_number(-2147483647 as int32 - 1);
bw_print_number(2147483647 as int32);
bw_print_number(-42 as int32);
'''
        for target, oracle_name in (("z80-cpm", "COWGOL_CPMEMU"), ("i8080-cpm", "COWGOL_CPMEMU"), ("dos", "COWGOL_EMU2")):
            with self.subTest(target=target), tempfile.TemporaryDirectory() as temporary:
                result, image = self.compile(target, code=source)
                program = Path(temporary) / result["filename"]
                program.write_bytes(image)
                output = subprocess.run([self.oracle(oracle_name), str(program)], capture_output=True, text=True, timeout=10, check=True)
                self.assertEqual(output.stdout.strip().splitlines(), ["console", "-2147483648", "2147483647", "-42"])

    def test_native_bridge_does_not_fake_canvas_or_gpio(self):
        for target in ("z80-cpm", "i8080-cpm", "dos"):
            with self.subTest(target=target):
                result = cowgol.build_cowgol(request(target=target, code='include "cowgol.coh";\ninclude "brickwright.coh";\nbw_digital_write(1 as int32, 1 as int32);'))
                self.assertFalse(result["success"])
                self.assertIn("bw_digital_write", result.get("log", ""))

    def test_cpm_rejects_uninitialized_workspace_that_would_overlap_os(self):
        source = '''include "cowgol.coh";
var large: uint8[54000];
large[53999] := 42;
print_i8(large[53999]);
'''
        for target in ("z80-cpm", "i8080-cpm"):
            with self.subTest(target=target):
                result = cowgol.build_cowgol(request(target=target, code=source))
                self.assertFalse(result["success"])
                self.assertIn("static workspace exceed", result["error"])


class CowgolRiscVCompilerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if "riscv32" not in cowgol.bundle_status()["targets"]:
            if os.environ.get("REQUIRE_COWGOL_TOOLCHAIN") == "1":
                raise AssertionError("CI requires the Cowgol RISC-V target and pinned GCC runtime")
            raise unittest.SkipTest("Cowgol RISC-V bundle is not installed")

    def compile(self, source=HELLO):
        result = cowgol.build_cowgol(request(target="riscv32", format="elf", code=source))
        self.assertTrue(result["success"], result)
        self.assertEqual(result["target"], "riscv32")
        self.assertEqual(result["format"], "elf")
        self.assertEqual(result["toolchain"], "cowgol-riscv32")
        self.assertEqual(result["artifact_kind"], "executable")
        self.assertEqual(result["filename"], "main.elf")
        self.assertEqual(result["entry"], result["image"]["entry"])
        elf = base64.b64decode(result["base64"], validate=True)
        self.assertEqual(len(elf), result["bytes"])
        self.assertEqual(cowgol.riscv_image(elf), result["image"])
        self.assertLessEqual(result["memory_end"], cowgol.RISCV_STATIC_END)
        return result

    def run_program(self, result):
        board = os.environ.get("COWGOL_BW_BOARD")
        node = shutil.which("node")
        if not node or not board or not (Path(board) / "src/riscv32-machine.js").is_file():
            if os.environ.get("REQUIRE_COWGOL_TOOLCHAIN") == "1":
                self.fail("CI requires node and COWGOL_BW_BOARD for actual RV32 execution")
            self.skipTest("set COWGOL_BW_BOARD to the pinned machine checkout to execute RV32 output")
        self.assertEqual(subprocess.check_output(["git", "-C", board, "rev-parse", "HEAD"], text=True).strip(),
                         BW_BOARD_PIN, "the execution oracle must match Brickwright's exact machine pin")
        with tempfile.TemporaryDirectory() as temporary:
            image_file = Path(temporary) / "image.json"
            image_file.write_text(json.dumps(result["image"]))
            process = subprocess.run([node, str(Path(__file__).parent / "scripts/run-cowgol-riscv.mjs"), str(image_file)],
                                     capture_output=True, text=True, timeout=20, check=True)
            return process.stdout

    def test_full_cowgol_compiles_and_executes_on_the_brickwright_machine(self):
        source = '''include "cowgol.coh";
include "brickwright.coh";
include "malloc.coh";
include "argv.coh";
var values: int32[3];
values[0] := 20;
values[1] := 22;
values[2] := values[0] + values[1];
var quotient: uint32;
var remainder: uint32;
(quotient, remainder) := divmodu32(85, 2);
var memory := Alloc(8);
[memory] := 17;
ArgvInit();
if ArgvNext() != nil then
    ExitWithError();
end if;
bw_print_text("RISC-V Cowgol");
bw_print_number(values[2]);
bw_print_number(quotient as int32);
bw_print_number(remainder as int32);
bw_print_number([memory] as int32);
Free(memory);
bw_print_number(-2147483647 as int32 - 1);
bw_print_number(2147483647 as int32);
'''
        output = self.run_program(self.compile(source))
        self.assertEqual(output.strip().splitlines(),
                         ["RISC-V Cowgol", "42", "42", "1", "17", "-2147483648", "2147483647"])

    def test_ordinary_console_cowgol_runs_without_portable_bridge(self):
        self.assertEqual(self.run_program(self.compile()).strip(), "Cowgol 42")

    def test_unsupported_riscv_host_operations_fail_at_link(self):
        for call in ("bw_digital_write(1 as int32, 1 as int32)", "bw_delay(1 as int32)",
                     "bw_canvas_clear(0 as int32)"):
            with self.subTest(call=call):
                result = cowgol.build_cowgol(request(target="riscv32", format="elf", code=
                    'include "cowgol.coh";\ninclude "brickwright.coh";\n' + call + ";"))
                self.assertFalse(result["success"])
                self.assertEqual(result["stage"], "compile")
                self.assertIn("cowgol_" + call.split("(")[0], result.get("log", ""))

    def test_riscv_refuses_source_layout_overflow_before_narrowing(self):
        # Array indices and lengths are uint16 in this bootstrap. Multiple
        # simultaneously-live arrays exercise the linked workspace bound
        # without relying on an out-of-range source array length.
        source = 'include "cowgol.coh";\n'
        source += "\n".join(f"var large{i}: uint8[65000];" for i in range(64))
        source += "\n" + "\n".join(f"MemSet(&large{i}[0], 42, @bytesof large{i});" for i in range(64))
        source += "\nvar index := get_char() as uint16;\n"
        source += "\n".join(f"print_i8(large{i}[index]);" for i in range(64))
        result = cowgol.build_cowgol(request(target="riscv32", format="elf", code=source))
        self.assertFalse(result["success"])
        self.assertEqual(result["stage"], "compile")
        self.assertRegex((result.get("error", "") + result.get("log", "")).lower(),
                         "workspace|array|overflow|too large")


class CowgolAVRCompilerTests(unittest.TestCase):
    target = "atmega328p"
    board = "arduino-uno"
    flash_limit = 0x7e00
    flash_size = 0x8000
    mcu = "atmega328p"
    heap_size = 512
    static_end = 0x700
    sram_size = 2048
    allocation_size = 400

    @classmethod
    def setUpClass(cls):
        if cls.target not in cowgol.bundle_status()["targets"]:
            if os.environ.get("REQUIRE_COWGOL_TOOLCHAIN") == "1":
                raise AssertionError(f"CI requires the Cowgol {cls.target} target and AVR GCC")
            raise unittest.SkipTest(f"Cowgol {cls.target} bundle is not installed")

    def compile(self, source):
        result = cowgol.build_cowgol(request(target=self.target, format="hex", code=source))
        self.assertTrue(result["success"], result)
        self.assertEqual((result["language"], result["target"], result["format"], result["toolchain"]),
                         ("cowgol", self.target, "hex", "cowgol-" + self.target))
        self.assertEqual((result["artifact_kind"], result["filename"]), ("executable", "main.hex"))
        self.assertEqual((result["origin"], result["entry"], result["f_cpu"], result["uart_baud"]),
                         (0, 0, 16000000, 9600))
        artifact = base64.b64decode(result["base64"], validate=True)
        self.assertEqual(len(artifact), result["bytes"])
        layout = result["memory_layout"]
        self.assertEqual(result["board"], self.board)
        self.assertEqual(result["bootloader_reserve"], self.flash_size - self.flash_limit)
        self.assertEqual(result["mcu"], self.mcu)
        self.assertEqual(layout["mcu"], self.mcu)
        self.assertEqual(layout["flash_size"], self.flash_size)
        self.assertEqual(layout["ram_end"], 256 + self.sram_size)
        self.assertEqual(layout["flash_limit"], self.flash_limit)
        self.assertEqual(len(cowgol.avr_hex(artifact, self.flash_limit, self.mcu)), layout["flash_end"])
        self.assertEqual(result["memory_end"], layout["bss_end"])
        self.assertLessEqual(layout["bss_end"], self.static_end)
        self.assertEqual(layout["heap_end"] - layout["heap_start"], self.heap_size)
        self.assertEqual(layout["stack_reserve"], 512)
        return result

    def run_program(self, result, **options):
        runner, node = os.environ.get("COWGOL_AVR_RUNNER"), shutil.which("node")
        if not node or not runner or not Path(runner).is_file() or not os.environ.get("AVR8JS_ROOT"):
            if os.environ.get("REQUIRE_COWGOL_TOOLCHAIN") == "1":
                self.fail("CI requires COWGOL_AVR_RUNNER, AVR8JS_ROOT and Node for AVR execution")
            self.skipTest("set COWGOL_AVR_RUNNER and AVR8JS_ROOT for real AVR execution")
        with tempfile.TemporaryDirectory() as temporary:
            artifact, layout = Path(temporary) / "main.hex", Path(temporary) / "layout.json"
            artifact.write_bytes(base64.b64decode(result["base64"], validate=True))
            layout.write_text(json.dumps(result["memory_layout"]))
            process = subprocess.run([node, runner, str(artifact), str(layout), json.dumps(options)],
                                     capture_output=True, text=True, timeout=20, check=True)
            runs = json.loads(process.stdout)["runs"]
            for run in runs:
                self.assertTrue(run["stopped"], run)
                self.assertTrue(run["flashUnchanged"])
                self.assertGreaterEqual(run["minSP"], self.static_end)
                self.assertEqual((run["mcu"], run["flashSize"], run["sramSize"]),
                                 (self.mcu, self.flash_size, self.sram_size))
                self.assertEqual(run["uart"], {"ubrr": 103, "ucsrb": 24, "ucsrc": 6})
            return runs

    def test_full_source_console_allocations_arrays_and_signed_limits_execute(self):
        source = '''include "cowgol.coh"; include "brickwright.coh";
include "malloc.coh"; include "argv.coh";
var values: int32[] := {21, 30, -9};
var pointer := &values[0];
var total: int32 := [pointer] + values[1] + values[2];
bw_print_text("AVR Cowgol"); bw_print_number(total / 2);
var block := Alloc(400); [block] := 42; bw_print_number([block] as int32);
Free(block); var again := Alloc(400);
if again != block then ExitWithError(); end if;
if [again] != 0 then ExitWithError(); end if;
Free(again);
if RawAlloc(65544) != nil then ExitWithError(); end if;
ArgvInit(); if ArgvNext() != nil then ExitWithError(); end if;
bw_print_number(-2147483648); bw_print_number(2147483647);
'''
        source = source.replace("Alloc(400)", f"Alloc({self.allocation_size})")
        runs = self.run_program(self.compile(source), runs=2)
        for run in runs:
            self.assertEqual((run["status"], run["text"]),
                             (0, "AVR Cowgol\n21\n42\n-2147483648\n2147483647\n"))

    def test_serial_input_gpio_and_output_latch_execute(self):
        source = '''include "cowgol.coh"; include "brickwright.coh";
print_char(get_char()); print_nl();
bw_pin_mode(2, 0); bw_print_number(bw_digital_read(2));
bw_pin_mode(13, 1); bw_digital_write(13, 1);
bw_pin_mode(19, 2); bw_print_number(bw_digital_read(19));
bw_digital_toggle(19); bw_pin_mode(19, 1); bw_print_number(bw_digital_read(19));
'''
        run = self.run_program(self.compile(source), input="Z", pins={"2": True, "19": False})[0]
        self.assertEqual((run["status"], run["text"]), (0, "Z\n1\n0\n0\n"))
        self.assertEqual(run["registers"]["B"]["port"], 32)
        self.assertEqual(run["registers"]["C"]["port"], 0)
        self.assertEqual(run["registers"]["C"]["ddr"], 32)

    def test_reserved_serial_pin_fails_in_the_machine(self):
        run = self.run_program(self.compile('include "cowgol.coh"; include "brickwright.coh"; bw_digital_toggle(1);'))[0]
        self.assertEqual(run["status"], 1)
        self.assertIn("reserved for serial", run["text"])

    def test_blocking_delays_execute_between_actual_gpio_edges(self):
        source = 'include "cowgol.coh"; include "brickwright.coh"; bw_pin_mode(13, 1);\n'
        for milliseconds in (0, 1, 7):
            source += f'bw_digital_write(13, 1); bw_delay({milliseconds}); bw_digital_write(13, 0);\n'
        for run in self.run_program(self.compile(source), runs=2):
            self.assertEqual((run["status"], run["text"]), (0, ""))
            edges = [event for event in run["gpio"] if event["bank"] == "B"
                     and event["ddr"] & 32 and (event["value"] ^ event["previous"]) & 32]
            self.assertEqual(len(edges), 6, edges)
            for index, milliseconds in enumerate((0, 1, 7)):
                high, low = edges[2 * index:2 * index + 2]
                self.assertEqual((high["value"] & 32, low["value"] & 32), (32, 0))
                elapsed = low["cycle"] - high["cycle"]
                self.assertGreaterEqual(elapsed, milliseconds * 16000)
                self.assertLess(elapsed, milliseconds * 16100 + 1000)

    def test_negative_delay_stops_before_later_gpio_writes(self):
        for milliseconds in (-1, -2147483648):
            with self.subTest(milliseconds=milliseconds):
                source = 'include "cowgol.coh"; include "brickwright.coh";\n'
                source += f'bw_pin_mode(13, 1); bw_delay({milliseconds}); bw_digital_write(13, 1);\n'
                run = self.run_program(self.compile(source))[0]
                self.assertEqual(run["status"], 1)
                self.assertIn("delay requires nonnegative milliseconds", run["text"])
                self.assertEqual(run["registers"]["B"]["port"] & 32, 0)

    def test_unimplemented_peripherals_and_static_workspace_overflow_are_refused(self):
        for body, diagnostic in (
            ('include "brickwright.coh"; bw_print_number(bw_millis());', "cowgol_bw_millis"),
            ('include "brickwright.coh"; bw_analog_write(3, 100);', "cowgol_bw_analog_write"),
            ('include "brickwright.coh"; bw_canvas_clear(0);', "cowgol_bw_canvas_clear"),
            ('var large: uint8[1600]; MemSet(&large[0], 1, @bytesof large); print_i8(large[0]);', "data"),
        ):
            with self.subTest(body=body):
                result = cowgol.build_cowgol(request(target=self.target, format="hex", code='include "cowgol.coh";' + body))
                self.assertFalse(result["success"])
                self.assertEqual(result["stage"], "compile")
                self.assertIn(diagnostic, result.get("log", "") + result.get("error", ""))
                self.assertNotIn("base64", result)


class CowgolNanoCompilerTests(CowgolAVRCompilerTests):
    """Execute the complete AVR contract with Nano's independent linker bounds."""
    target = "arduino-nano"
    board = "arduino-nano"
    flash_limit = 0x7800


class CowgolATmega168PCompilerTests(CowgolAVRCompilerTests):
    """Require the smaller MCU's real startup, memory and peripheral contract."""
    target = board = mcu = "atmega168p"
    flash_limit = flash_size = 0x4000
    heap_size = 128
    static_end = 0x300
    sram_size = 1024
    allocation_size = 64

    def test_small_heap_exhaustion_and_static_boundary_are_explicit(self):
        result = self.compile('include "cowgol.coh"; include "malloc.coh"; var p := Alloc(129);')
        run = self.run_program(result)[0]
        self.assertEqual(run["status"], 1)
        self.assertIn("Out of memory", run["text"])
        result = cowgol.build_cowgol(request(target=self.target, format="hex",
            code='include "cowgol.coh"; var data: uint8[512]; '
                 'MemSet(&data[0], 1, @bytesof data); print_i8(data[0]);'))
        self.assertFalse(result["success"])
        self.assertEqual(result["stage"], "compile")
        self.assertIn("data", result.get("error", "") + result.get("log", ""))
        self.assertNotIn("base64", result)


class CowgolEater6502CompilerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if "eater6502" not in cowgol.bundle_status()["targets"]:
            if os.environ.get("REQUIRE_COWGOL_TOOLCHAIN") == "1":
                raise AssertionError("CI requires the Cowgol EATER6502 ROM compiler")
            raise unittest.SkipTest("Cowgol EATER6502 bundle is not installed")

    def compile(self, source):
        result = cowgol.build_cowgol(request(target="eater6502", format="bin", code=source))
        self.assertTrue(result["success"], result)
        self.assertEqual((result["language"], result["target"], result["format"], result["toolchain"]),
                         ("cowgol", "eater6502", "bin", "cowgol-eater6502"))
        self.assertEqual((result["artifact_kind"], result["filename"]), ("executable", "main.bin"))
        self.assertEqual((result["origin"], result["entry"], result["bytes"]), (0x8000, 0x8000, 32768))
        self.assertEqual(result["memory_end"], result["memory_layout"]["lomem"])
        self.assertLessEqual(result["memory_end"], 0x3ff8)
        self.assertEqual(len(base64.b64decode(result["base64"], validate=True)), 32768)
        return result

    def run_program(self, result, **options):
        board, node = os.environ.get("COWGOL_BW_BOARD"), shutil.which("node")
        if not node or not board or not (Path(board) / "src/m6502-machine.js").is_file():
            if os.environ.get("REQUIRE_COWGOL_TOOLCHAIN") == "1":
                self.fail("CI requires node and COWGOL_BW_BOARD for actual EATER6502 execution")
            self.skipTest("set COWGOL_BW_BOARD to the pinned machine checkout to execute EATER6502 output")
        self.assertEqual(subprocess.check_output(["git", "-C", board, "rev-parse", "HEAD"], text=True).strip(), BW_BOARD_PIN)
        with tempfile.TemporaryDirectory() as temporary:
            binary = Path(temporary) / "main.bin"
            binary.write_bytes(base64.b64decode(result["base64"], validate=True))
            process = subprocess.run([node, str(Path(__file__).parent / "scripts/run-cowgol-eater6502.mjs"),
                                      str(binary), json.dumps(options)],
                                     capture_output=True, text=True, timeout=20, check=True)
            observed = json.loads(process.stdout)
            self.assertTrue(all(run["stopped"] for run in observed["runs"]), observed)
            self.assertEqual(observed["romWrites"], [], "a ROM compiler must not write return slots or data into ROM")
            self.assertTrue(observed["romUnchanged"])
            return observed

    def test_rom_console_and_mutable_data_execute_after_each_reset(self):
        source = '''include "cowgol.coh";
include "brickwright.coh";
var values: int32[] := {10, 20, 30};
sub add(a: int32, b: int32): (out: int32) is out := a + b; end sub;
sub twice(a: int32): (out: int32) is out := add(a, a); end sub;
values[1] := add(values[0], twice(values[1]));
bw_print_text("Eater Cowgol");
bw_print_number(values[1]);
bw_print_number(values[2] / 3);
bw_print_number(-2147483647 as int32 - 1);
bw_print_number(2147483647 as int32);
'''
        observed = self.run_program(self.compile(source), runs=2)
        self.assertEqual([run["text"] for run in observed["runs"]],
                         ["Eater Cowgol\n50\n10\n-2147483648\n2147483647\n"] * 2)
        self.assertTrue(all(run["status"] == 0 for run in observed["runs"]))

    def test_via_gpio_runs_with_real_input_and_output_latches(self):
        source = '''include "cowgol.coh"; include "brickwright.coh";
bw_pin_mode(0, 1); bw_pin_mode(7, 1); bw_pin_mode(8, 1); bw_pin_mode(15, 1);
bw_digital_write(0, 1); bw_digital_write(7, 1); bw_digital_write(8, 1); bw_digital_write(15, 1);
bw_pin_mode(0, 0); bw_print_number(bw_digital_read(0));
bw_digital_toggle(0); bw_pin_mode(0, 1); bw_print_number(bw_digital_read(0));
bw_digital_toggle(15); bw_print_number(bw_digital_read(8));
'''
        observed = self.run_program(self.compile(source), inA=0, inB=0)
        self.assertEqual(observed["runs"][0], {"stopped": True, "status": 0, "text": "0\n0\n1\n"})
        self.assertEqual(observed["via"], {"ora": 0x80, "orb": 0x01, "ddra": 0x81, "ddrb": 0x81})

    def test_invalid_gpio_fails_in_the_machine_with_a_diagnostic(self):
        result = self.compile('include "cowgol.coh"; include "brickwright.coh"; bw_pin_mode(0, 2);')
        observed = self.run_program(result)
        self.assertEqual(observed["runs"][0]["status"], 1)
        self.assertIn("input/output modes only", observed["runs"][0]["text"])

    def test_unimplemented_peripherals_and_oversized_ram_are_refused(self):
        for code, diagnostic in (
            ('include "brickwright.coh"; bw_delay(1);', "bw_delay"),
            ('var large: uint8[20000]; MemSet(&large[0], 1, @bytesof large);', "RAM"),
        ):
            with self.subTest(code=code):
                result = cowgol.build_cowgol(request(target="eater6502", format="bin", code='include "cowgol.coh";\n' + code))
                self.assertFalse(result["success"])
                self.assertEqual(result["stage"], "compile")
                self.assertIn(diagnostic, result.get("error", "") + result.get("log", ""))

    def test_eater_rejects_argument_transfers_above_the_backend_limit(self):
        arguments = ", ".join(f"a{i}: int32" for i in range(33))
        for declaration in (f"sub many({arguments}) is end sub;", f"sub many(): ({arguments}) is end sub;"):
            with self.subTest(declaration=declaration):
                result = cowgol.build_cowgol(request(target="eater6502", format="bin",
                                                    code='include "cowgol.coh";\n' + declaration))
                self.assertFalse(result["success"])
                self.assertEqual(result["stage"], "compile")
                self.assertIn("arguments exceed 128 bytes", result.get("log", ""))


if __name__ == "__main__":
    unittest.main()
