"""Profile gating and optional source-to-Wasm SDK qualification."""

import base64
import os
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import cowgol_build
import cowgol_wasm_build


def request(target="wasm32-wasi", **kwargs):
    return SimpleNamespace(**{
        "target": target, "format": "wasm", "code": r'include "cowgol.coh"; print("Cowgol WASI\n");',
        "options": [], "defines": {}, "disassemble": False, "symbols": False, **kwargs,
    })


class CowgolWasmTests(unittest.TestCase):
    def test_missing_sdk_cannot_advertise_wasm_targets(self):
        with patch.object(cowgol_wasm_build, "configured", return_value=None):
            status = cowgol_build.bundle_status()
            for target in cowgol_wasm_build.TARGETS:
                self.assertNotIn(target, status["targets"])
                self.assertIn(target, status["missing_targets"])
                self.assertEqual(cowgol_build.build_cowgol(request(target))["stage"], "toolchain")

    def test_wasm_status_keeps_existing_compiler_routes(self):
        existing = {"available": True, "targets": {"cowgol-cgen": "C source"}, "missing_targets": []}
        with patch.object(cowgol_build, "_bundle_status", return_value=existing), patch.object(
                cowgol_wasm_build, "configured", return_value=object()):
            status = cowgol_build.bundle_status()
            self.assertEqual(set(status["targets"]), {"cowgol-cgen", *cowgol_wasm_build.TARGETS})

    def test_format_options_and_untrusted_source_are_checked_before_the_sdk(self):
        with patch.object(cowgol_wasm_build, "build") as build:
            self.assertEqual(cowgol_build.build_cowgol(request(format="bin"))["stage"], "target")
            self.assertEqual(cowgol_build.build_cowgol(request(options=["-O1"]))["stage"], "options")
            for source in ['include "other.coh";', 'include "../cowgol.coh";', '@asm "nop";']:
                self.assertEqual(cowgol_build.build_cowgol(request(code=source))["stage"], "source")
            build.assert_not_called()

    @unittest.skipUnless(os.environ.get("COWGOL_WASM_SOURCE"), "requires the pinned source checkout and SDK")
    def test_real_wasi_and_canvas_compilation(self):
        status = cowgol_build.bundle_status()
        self.assertEqual(status["wasm_compiler_commit"], cowgol_wasm_build.SOURCE_COMMIT)
        self.assertEqual(set(cowgol_wasm_build.TARGETS) - status["targets"].keys(), set())
        cases = {
            "wasm32-wasi": request().code,
            "wasm32-brickwright": 'include "cowgol.coh"; include "brickwright.coh"; bw_canvas_pixel(85, 24, 255);',
        }
        for target, source in cases.items():
            reply = cowgol_build.build_cowgol(request(target, code=source))
            self.assertTrue(reply["success"], reply)
            self.assertTrue(base64.b64decode(reply["base64"]).startswith(b"\0asm\x01\0\0\0"))
            self.assertEqual(reply["toolchain"], "cowgol-" + target)
            self.assertIn("Emscripten", reply["compiler_version"])
        diagnostic = cowgol_build.build_cowgol(request(code='include "cowgol.coh"; var n: int32 := ;'))
        self.assertEqual(diagnostic["stage"], "compile")
        self.assertIn("main.cow", diagnostic["log"])
