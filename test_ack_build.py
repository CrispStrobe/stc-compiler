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
    assert set(out["provenance"]) == {"source", "revision"}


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


# ---- pseudocode and debug data (I51-PLAN M5.2) -------------------------------

SCHEDULED = """
DEVICE STC12C5A60S2:
  CLOCK 11059200

  PIN led1 = P1.0 OUTPUT ACTIVE LOW
  PIN led2 = P1.1 OUTPUT ACTIVE LOW

  WHEN started:
    FOREVER:
      turn on led1
      wait 500 ms
      turn off led1
      wait 500 ms

  WHEN started:
    REPEAT 3:
      toggle led2
      wait 150 ms
    FOREVER:
      wait 1000 ms
      toggle led2
"""


def test_pseudocode_c_keywords_become_ack():
    c = ("#include <stc12.h>\n"
         "static const __code unsigned char t[2] = {1, 2};\n"
         "__sfr  __at (0xD6) T2H;   /* __interrupt in a comment stays */\n"
         "void bw_tick(void) __interrupt(1)\n{\n}\n"
         "void main(void) { for (;;) ; }\n")
    out = ack_build.pseudocode_c_for_ack(c, "stc12")
    assert "__code" not in out and "const unsigned char t[2]" in out
    assert "#define T2H SFR_AT(0xD6)" in out
    assert "void isr_timer0(void) { bw_tick(); }" in out
    assert "/* __interrupt in a comment stays */" in out


def test_unknown_sdcc_keyword_is_refused():
    with pytest.raises(ValueError, match="__xdata"):
        ack_build.pseudocode_c_for_ack("__xdata int x;\nvoid main(void){}\n", "stc12")


def test_pseudocode_for_a_part_ack_lacks_is_refused():
    out = app.build(req(language="pseudocode",
                        code="DEVICE ATMEGA328P:\n  WHEN started:\n    wait 1 ms\n"))
    assert not out["success"] and out["stage"] in ("target", "transpile")


@needs_ack
def test_pseudocode_compiles_without_debug_data():
    out = app.build(req(language="pseudocode", code=SCHEDULED))
    assert out["success"], out.get("log")
    assert "isr_timer0" in out["c"] and "__interrupt" not in out["c"]
    assert "symbols" not in out and "listing" not in out


@needs_ack
def test_debug_build_returns_listing_and_symbols():
    out = app.build(req(language="pseudocode", code=SCHEDULED,
                        disassemble=True, symbols=True))
    assert out["success"], out.get("log")
    listing = out["listing"]
    assert set(listing) == {"asm", "lineMap", "format", "v"}
    assert listing["format"] == "ack" and listing["v"] == 1
    assert out["disassembly"] == listing["asm"] and listing["lineMap"]
    assert all(e["file"] == "main.c" for e in listing["lineMap"])
    sym = out["symbols"]
    assert out["symbols_error"] is None
    assert sym["fosc"] == 11059200 and sym["device"] == "stc12c5a60s2"
    assert sym["scheduler"]["bw_ms"]["space"] == "xram"
    tasks = sym["scheduler"]["tasks"]
    assert [t["name"] for t in tasks] == ["bw_task0", "bw_task1"]
    mapped = {e["addr"] for e in listing["lineMap"]}
    for t in tasks:
        assert t["state"]["space"] == t["until"]["space"] == "xram"
        assert t["state"]["size"] == t["until"]["size"] == 2
        assert [y["state"] for y in t["yields"]] == list(range(len(t["yields"])))
        for y in t["yields"]:
            # every yield is an instruction of the task, mapped to a line
            assert y["addr"] > t["func_addr"] and y["addr"] in mapped


@needs_ack
def test_single_task_symbols_error_is_not_fatal():
    one = ("DEVICE STC12C5A60S2:\n  CLOCK 11059200\n  PIN led1 = P1.0 OUTPUT\n"
           "  WHEN started:\n    FOREVER:\n      toggle led1\n      wait 500 ms\n")
    out = app.build(req(language="pseudocode", code=one, symbols=True))
    assert out["success"] and out["symbols"] is None
    assert "single-WHEN" in out["symbols_error"]


@needs_ack
def test_c_debug_build_has_a_listing():
    out = app.build(req(disassemble=True))
    assert out["success"] and out["listing"]["format"] == "ack"
    assert "_main:" in out["disassembly"]
