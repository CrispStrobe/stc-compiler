"""Vercel entrypoint for the dedicated Cowgol application compiler."""

import os
from pathlib import Path
import sys


bundle_root = Path(__file__).resolve().parent
sys.path.insert(0, str(bundle_root / "compiler_runtime"))
os.environ["COWGOL_WASM_BUNDLE"] = str(bundle_root / "cowgol-wasm-runtime.tar.xz")
os.environ["COWGOL_WASM_BUNDLE_SHA256"] = (bundle_root / "cowgol-wasm-runtime.sha256").read_text(
    encoding="ascii"
).strip()

from compiler_runtime.cowgol_wasm_service import app
