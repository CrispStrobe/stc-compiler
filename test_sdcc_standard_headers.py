"""Compile standard-library code with the same bundle used in production."""
import os
import sys
from pathlib import Path

import pytest

import app


@pytest.mark.parametrize("port", ("default", "mcs51", "z80"))
def test_bundle_has_standard_header_dependencies(port):
    header = Path(app.SRC_SHARE) / "sdcc" / "include" / "asm" / port / "features.h"
    assert header.is_file()


@pytest.mark.skipif(sys.platform != "linux" or os.uname().machine != "x86_64",
                    reason="the hosted SDCC bundle contains Linux x86-64 binaries")
@pytest.mark.parametrize("target", ("stc89c52rc", "z80"))
def test_stdlib_with_stale_stage(target, monkeypatch, tmp_path):
    stage = tmp_path / "sdcc"
    stage_bin = stage / "bin"
    stage_share = stage / "share"
    monkeypatch.setattr(app, "STAGE", str(stage))
    monkeypatch.setattr(app, "STAGE_BIN", str(stage_bin))
    monkeypatch.setattr(app, "STAGE_SHARE", str(stage_share))
    monkeypatch.setattr(app, "STAGE_BIN_SENTINEL", str(stage_bin / "sdcc"))
    app.stage_toolchain()
    feature = stage_share / "sdcc" / "include" / "asm" / ("z80" if target == "z80" else "mcs51") / "features.h"
    feature.unlink()

    result = app.build(app.CompileReq(code="#include <stdio.h>\nvoid main(void) {}",
                                      target=target, format="bin"))
    assert result["success"], result
    assert result["base64"]
    assert feature.read_bytes() == (Path(app.SRC_SHARE) / feature.relative_to(stage_share)).read_bytes()
