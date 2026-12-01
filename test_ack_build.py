"""The optional ACK toolchain for the 8051/STC targets (ack_build.py).

The refusal tests always run. The compile tests need an ACK staging tree:
STC_ACK_BUNDLE=<prefix of a CrispStrobe/ack build>, or a deployed ack/
bundle; without one they are skipped, not passed.
"""
import base64
import os
from pathlib import Path

import pytest

import ack_build
import app

HAVE = (ack_build.bundle_root() / "bin/ack").exists()
needs_ack = pytest.mark.skipif(not HAVE, reason="no ACK bundle (set STC_ACK_BUNDLE)")

BLINK = """#include <stc12.h>
static void wait(unsigned int n) { volatile unsigned int i = n; while (i) i--; }
int main(void) { for (;;) { P1 ^= 1; wait(1000); } }
"""
PASCAL = """program hello(output);
var i: integer;
begin
  for i := 1 to 3 do writeln('hello ', i)
end.
"""
MODULA2 = """MODULE Hello;
FROM InOut IMPORT WriteString, WriteLn;
BEGIN
  WriteString("hello"); WriteLn
END Hello.
"""
BASIC = """10 PRINT "HELLO"
20 END
"""


def req(**kw):
    base = dict(code=BLINK, language="c", target="stc12c5a60s2", toolchain="ack")
    base.update(kw)
    return app.CompileReq(**base)


def test_unknown_toolchain_is_refused():
    out = app.build(req(toolchain="keil"))
    assert not out["success"] and out["stage"] == "toolchain"


def test_options_are_refused():
    out = app.build(req(options=["--model-large"]))
    assert not out["success"] and out["stage"] == "options"


def test_unknown_language_and_target():
    assert app.build(req(language="cobol"))["stage"] == "language"
    assert app.build(req(target="atmega328p"))["stage"] == "target"


def test_escaping_include_is_refused():
    out = app.build(req(code='#include "/etc/passwd"\nint main(void){return 0;}\n'))
    assert not out["success"]


def test_missing_bundle_says_so(monkeypatch, tmp_path):
    monkeypatch.setenv("STC_ACK_BUNDLE", str(tmp_path / "none"))
    out = app.build(req())
    assert not out["success"] and out["stage"] == "toolchain"
    assert ack_build.bundle_status()["available"] is False


@needs_ack
@pytest.mark.parametrize("target", ["stc12c5a60s2", "stc15f2k60s2", "stc89c52rc"])
def test_c_compiles_to_hex(target):
    out = app.build(req(target=target, code=BLINK.replace("stc12.h", {
        "stc12c5a60s2": "stc12.h", "stc15f2k60s2": "stc15.h", "stc89c52rc": "stc89.h"}[target])))
    assert out["success"], out.get("log")
    assert out["toolchain"] == "ack" and out["filename"] == "main.hex"
    text = base64.b64decode(out["base64"]).decode()
    assert text.startswith(":") and text.rstrip().endswith(":00000001FF")
    assert 0 < out["size"]["code"] <= out["size"]["flash"]


@needs_ack
@pytest.mark.parametrize("language,code", [("pascal", PASCAL), ("modula2", MODULA2),
                                           ("basic", BASIC)])
def test_other_languages(language, code):
    out = app.build(req(language=language, code=code, target="stc15f2k60s2"))
    assert out["success"], out.get("log")
    assert out["language"] == language


@needs_ack
def test_compile_errors_have_lines():
    out = app.build(req(code="int main(void) {\n  return undefined_name;\n}\n"))
    assert not out["success"] and out["stage"] == "compile"
    assert out["errors"] and out["errors"][0]["line"] == 2


@needs_ack
def test_bin_format_and_flash_check():
    out = app.build(req(format="bin"))
    assert out["success"] and out["filename"] == "main.bin"
    # the 16 KB part checks the size against its own flash
    big = "char t[20000] = {1};\nint main(void){return t[0];}\n"
    out = app.build(req(code=big, target="stc12c5a16s2"))
    assert not out["success"]
