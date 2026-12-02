"""Profile gating and optional source-to-Wasm SDK qualification."""

import base64
import hashlib
import io
import os
from pathlib import Path
import tarfile
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import cowgol_build
import cowgol_wasm_build
from cowgol_wasm_bundle import stage_bundle


def request(target="wasm32-wasi", **kwargs):
    return SimpleNamespace(**{
        "target": target, "format": "wasm", "code": r'include "cowgol.coh"; print("Cowgol WASI\n");',
        "options": [], "defines": {}, "disassemble": False, "symbols": False, **kwargs,
    })


class CowgolWasmTests(unittest.TestCase):
    def test_deployment_bundle_stages_only_the_pinned_sdk(self):
        with TemporaryDirectory() as work:
            archive = Path(work) / "sdk.tar.xz"

            def write_bundle(entries):
                with tarfile.open(archive, "w:xz") as bundle:
                    for entry, content in entries:
                        bundle.addfile(entry, io.BytesIO(content))
                return hashlib.sha256(archive.read_bytes()).hexdigest()

            def file(name, content, mode=0o644):
                entry = tarfile.TarInfo(name)
                entry.size = len(content)
                entry.mode = mode
                return entry, content

            directory = tarfile.TarInfo("bootstrap")
            directory.type = tarfile.DIRTYPE
            entries = [
                (directory, b""),
                file("source-commit", cowgol_wasm_build.SOURCE_COMMIT.encode()),
                file("cowgol/scripts/compile-wasm.py", b"# entry point"),
                file("emcc", b"#!/bin/sh\necho Emscripten test\n", 0o755),
            ]
            digest = write_bundle(entries)
            with patch.dict(os.environ, {
                "COWGOL_WASM_BUNDLE": str(archive), "COWGOL_WASM_BUNDLE_SHA256": digest,
            }):
                sdk = None
                try:
                    sdk = cowgol_wasm_build.configured()
                    self.assertEqual(sdk.sdk_version, "Emscripten test")
                    self.assertEqual(sdk.source.name, "cowgol")
                    self.assertIs(sdk, cowgol_wasm_build.configured())
                finally:
                    cowgol_wasm_build._configured_bundle.cache_clear()
                    if sdk is not None:
                        sdk.bundle.cleanup()
            with self.assertRaisesRegex(ValueError, "checksum mismatch"):
                stage_bundle(archive, "0" * 64, cowgol_wasm_build.SOURCE_COMMIT)
            with self.assertRaisesRegex(ValueError, "revision mismatch"):
                stage_bundle(archive, digest, "wrong")
            with self.assertRaisesRegex(ValueError, "Unsafe path"):
                stage_bundle(archive, write_bundle([file("../emcc", b"")]), cowgol_wasm_build.SOURCE_COMMIT)
            sym = tarfile.TarInfo("emcc")
            sym.type, sym.linkname = tarfile.SYMTYPE, "/bin/sh"
            with self.assertRaisesRegex(ValueError, "Unsupported file"):
                stage_bundle(archive, write_bundle([(sym, b"")]), cowgol_wasm_build.SOURCE_COMMIT)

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

    @unittest.skipUnless(os.environ.get("COWGOL_WASM_SOURCE") or os.environ.get("COWGOL_WASM_BUNDLE"),
                         "requires a pinned Cowgol source and SDK")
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
