#!/usr/bin/env python3
"""Exercise the packaged HTTP compiler and execute its actual response bytes."""

import argparse
import base64
import hashlib
import json
from pathlib import Path
import tempfile
import time
from urllib.error import URLError
from urllib.request import Request, urlopen

from wasmtime import Engine, ExitTrap, Linker, Module, Store, WasiConfig


def post(endpoint, target, code):
    request = Request(endpoint, json.dumps({
        "language": "cowgol", "format": "wasm", "target": target, "code": code,
    }).encode(), {"Content-Type": "application/json"})
    with urlopen(request, timeout=35) as response:
        return json.load(response)


def wait_for_http(endpoint):
    url = endpoint.removesuffix("/compile") + "/health"
    deadline = time.monotonic() + 30
    while True:
        try:
            with urlopen(url, timeout=3) as response:
                if response.status == 200 and json.load(response)["ok"]:
                    return
        except (URLError, TimeoutError):
            if time.monotonic() >= deadline:
                raise
            time.sleep(1)


def execute(image, target):
    engine = Engine()
    module = Module(engine, image)
    store = Store(engine)
    linker = Linker(engine)
    linker.define_wasi()
    canvas_calls = []
    with tempfile.TemporaryDirectory() as temporary:
        stdout = Path(temporary) / "stdout"
        config = WasiConfig()
        config.stdout_file = str(stdout)
        store.set_wasi(config)
        for entry in module.imports:
            if entry.module == "wasi_snapshot_preview1":
                continue
            assert target == "wasm32-brickwright" and entry.module == "brickwright", entry.module
            assert entry.name in ("cowgol_bw_canvas_pixel", "cowgol_bw_canvas_present"), entry.name

            def callback(*args, name=entry.name):
                canvas_calls.append((name, args))

            linker.define_func(entry.module, entry.name, entry.type, callback)
        instance = linker.instantiate(store, module)
        try:
            instance.exports(store)["_start"](store)
        except ExitTrap as exit_status:
            if exit_status.code != 0:
                raise
        return stdout.read_text(), canvas_calls


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("endpoint")
    parser.add_argument("--sdk", default="3.1.64")
    parser.add_argument("--compiler-commit", required=True)
    args = parser.parse_args()
    wait_for_http(args.endpoint)
    cases = {
        "wasm32-wasi": r'include "cowgol.coh"; print("Cowgol compiled over HTTP!\n");',
        "wasm32-brickwright": ('include "cowgol.coh"; include "brickwright.coh"; '
                               'bw_canvas_pixel(85, 24, 255); bw_canvas_present();'),
    }
    for target, code in cases.items():
        reply = post(args.endpoint, target, code)
        assert reply["success"], reply
        assert (reply["target"], reply["format"], reply["artifact_kind"]) == (target, "wasm", "executable")
        assert reply["compiler_commit"] == args.compiler_commit, reply["compiler_commit"]
        assert args.sdk in reply["compiler_version"], reply["compiler_version"]
        image = base64.b64decode(reply["base64"], validate=True)
        assert len(image) == reply["bytes"], reply["bytes"]
        output, calls = execute(image, target)
        if target == "wasm32-wasi":
            assert output == "Cowgol compiled over HTTP!\n" and not calls, (output, calls)
        else:
            assert output == "" and calls == [
                ("cowgol_bw_canvas_pixel", (85, 24, 255)), ("cowgol_bw_canvas_present", ())
            ], (output, calls)
        print(f"{target}: {len(image)} bytes, SHA-256 {hashlib.sha256(image).hexdigest()}")
    refused = post(args.endpoint, "wasm32-wasi", 'include "cowgol.coh"; var n: int32 := ;')
    assert refused["stage"] == "compile" and "main.cow" in refused["log"], refused


if __name__ == "__main__":
    main()
