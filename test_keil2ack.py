"""Keil C51 -> ACK C (keil2ack.py) and the ACK route's `language: "keil"`.

The translation tests always run. The compile tests need an ACK staging
tree (STC_ACK_BUNDLE=<prefix>, or a deployed vendor/ack bundle); without
one they are skipped, not passed.
"""
import re

import pytest

import ack_build
import app
import keil2ack

HAVE = (ack_build.bundle_root() / "bin/ack").exists()
needs_ack = pytest.mark.skipif(not HAVE, reason="no ACK bundle (set STC_ACK_BUNDLE)")

# the bits a part header defines (keil2ack.header_bits of <stc12.h>)
HEADER_BITS = {"TR0", "ET0", "EA", "TI", "RI"}

KEIL = """#include <reg52.h>
#include <intrins.h>
typedef unsigned char u8;
sbit LED = P1^0;
sbit ABS = 0x93;
sfr  AUXR = 0x8E;
bit flag;
u8 code tab[] = {3, 1, 4, 1, 5};
u8 xdata buf[3];
u8 data ticks;
unsigned char xdata port _at_ 0x8000;
void t0(void) interrupt 1 using 1
{
    if (++ticks == 5) { TR0 = 0; flag = 1; }
}
int add(int a, int b) reentrant { return a + b; }
void main(void)
{
    u8 i, s = 0;
    /* LED = 1; in a comment stays */
    LED = 1; ABS = 1; AUXR = 0;
    LED ^= 1;
    for (i = 0; i < sizeof tab; i++) s += tab[i];
    buf[0] = s; port = s;
    if (!LED && _testbit_(ABS)) P2 = _crol_(s, 1);
    TMOD = 0x01; ET0 = 1; EA = 1; TR0 = 1;
    while (!flag) _nop_();
}
"""


def tr(src=KEIL, plat="stc12"):
    return keil2ack.translate(src, plat, HEADER_BITS)


def test_declarations():
    t = tr().text
    assert "#include <stc12.h>" in t and "reg52.h" not in t
    assert "#define LED_SFR P1\n#define LED_BIT 0" in t
    assert "#define ABS_SFR SFR_AT(0x90)\n#define ABS_BIT 3" in t
    assert "#define AUXR SFR_AT(0x8E)" in t
    assert "unsigned char flag;" in t
    assert "u8 const tab[]" in t
    assert "u8 buf[3];" in t and "u8 ticks;" in t
    assert "#define port (*(volatile unsigned char*)(0x8000))" in t
    assert not re.search(r"\b(?:sbit|sfr|xdata|code|reentrant|using|interrupt)\b",
                         re.sub(r"/\*.*?\*/", "", t, flags=re.S))


def test_bit_uses():
    t = tr().text
    assert "K2A_PUT(LED, 1);" in t
    assert "K2A_PUT(LED, K2A_GET(LED) ^ (1));" in t
    assert "K2A_PUT(TR0, 0);" in t and "K2A_PUT(EA, 1);" in t
    assert "!K2A_GET(LED)" in t
    assert "(K2A_GET(ABS) ? (K2A_CLR(ABS), 1) : 0)" in t
    assert "/* LED = 1; in a comment stays */" in t


def test_interrupt_wrapper_per_platform():
    t = tr().text
    assert re.search(r"void t0\(void\)\s*\{", t)
    assert "void isr_timer0(void) { t0(); }" in t
    # vector 5 is the ADC on the STC12 and Timer 2 on the 8052
    src = "void f(void) interrupt 5 { }\n"
    assert "isr_adc" in keil2ack.translate(src, "stc12").text
    assert "isr_timer2" in keil2ack.translate(src, "stc89").text
    out = keil2ack.translate("void g(void) interrupt 8 { }\n", "mcs51")
    assert out.unresolved and "no such vector" in out.unresolved[0]


def test_intrinsics_only_when_included():
    assert "#define _crol_" in tr().text
    assert "#define _crol_" not in tr("int main(void) { return 0; }\n").text


def test_data_as_identifier_is_kept():
    t = keil2ack.translate("int data;\nint f(int *data) { return data[0]; }\n"
                           "unsigned char data x;\n", "stc12").text
    assert "int data;" in t and "int *data" in t and "data[0]" in t
    assert "unsigned char x;" in t


def test_changes_are_counted():
    c = tr().changes
    for kind in ("sbit", "sfr", "bit", "code", "xdata", "interrupt", "_at_", "bit-use"):
        assert c.get(kind), kind


def test_header_bits():
    h = "#define TR0_SFR TCON\t/* p. 1 */\n#define TR0_BIT 4\n#define P1 SFR_AT(0x90)\n"
    assert keil2ack.header_bits(h) == {"TR0"}


def test_unknown_platform():
    with pytest.raises(ValueError):
        keil2ack.translate("", "atmega328p")


@needs_ack
@pytest.mark.parametrize("target", ["stc12c5a60s2", "stc15f2k60s2", "stc89c52rc"])
def test_keil_compiles_with_ack(target):
    out = app.build(app.CompileReq(code=KEIL, language="keil", target=target, toolchain="ack"))
    assert out["success"], out.get("log")
    assert out["translated"]["sbit"] == 2 and "K2A_PUT(LED, 1);" in out["c"]


@needs_ack
def test_translate_endpoint_ack_mode():
    import asyncio
    out = asyncio.run(app.translate_keil(app.CompileReq(
        code=KEIL, language="keil", target="stc89c52rc", toolchain="ack")))
    assert out["success"] and out["toolchain"] == "ack"
    assert "#include <stc89.h>" in out["c"] and "K2A_PUT(TR0, 0);" in out["c"]
