"""stc_symtab on an ACK address map (CrispStrobe/ack scripts/i51-debuginfo.py
--map): no toolchain needed, the map is synthetic. The real-build tests are
in test_ack_build.py and scripts/test-ack-debug.py."""
import pytest

import stc_symtab

C = """static unsigned int bw_ms;
static unsigned int bw_task0_state;
static unsigned int bw_task0_until;
static void bw_task0(void)
{
    switch (bw_task0_state) {
    case 0:
    bw_task0_state = 1;
    case 1:
    if ((int)(bw_ms - bw_task0_until) < 0) return;
    bw_task0_state = 1;
    return;
    }
    bw_task0_state = 0xFFFF;   /* ran to the end */
}
void main(void) { for (;;) bw_task0(); }
"""


def amap(**over):
    m = {"format": "ack-i51", "v": 1, "source": "main.c",
         # line 8 has code twice; line 10 once; line 16 is main's
         "lines": [{"addr": a, "file": "main.c", "line": l}
                   for a, l in ((0x120, 8), (0x150, 8), (0x130, 10), (0x140, 11),
                                (0x160, 14), (0x200, 16))],
         "code": {"_bw_task0": 0x110, "_main": 0x1F0},
         "data": {"_bw_ms": {"space": "xram", "addr": 0x40},
                  "_bw_task0_state": {"space": "xram", "addr": 0x42},
                  "_bw_task0_until": {"space": "xram", "addr": 0x44}}}
    m.update(over)
    return m


def test_table_from_ack_map():
    t = stc_symtab.build_symbol_table_ack(amap(), C, fosc=11059200, device="stc12c5a60s2")
    s = t["scheduler"]
    assert s["bw_ms"] == {"space": "xram", "addr": 0x40, "size": 2}
    (task,) = s["tasks"]
    assert task["name"] == "bw_task0" and task["func_addr"] == 0x110
    assert task["state"] == {"space": "xram", "addr": 0x42, "size": 2}
    # a case line has no code: its address is the next labelled line's,
    # the lowest address of that line
    assert [(y["state"], y["label"], y["addr"]) for y in task["yields"]] == [
        (0, "entry", 0x120), (1, "wait_until", 0x130)]


def test_line_search_stays_inside_the_function():
    m = amap(lines=[{"addr": 0x200, "file": "main.c", "line": 16}])
    with pytest.raises(stc_symtab.SymbolTableError, match="-Gline -NL"):
        stc_symtab.build_symbol_table_ack(m, C, fosc=1, device="x")


def test_missing_variable_and_bad_space_are_refused():
    m = amap()
    del m["data"]["_bw_ms"]
    with pytest.raises(stc_symtab.SymbolTableError, match="bw_ms"):
        stc_symtab.build_symbol_table_ack(m, C, fosc=1, device="x")
    m = amap()
    m["data"]["_bw_ms"]["space"] = "pdata"
    with pytest.raises(stc_symtab.SymbolTableError, match="Refusing to guess"):
        stc_symtab.build_symbol_table_ack(m, C, fosc=1, device="x")


def test_not_an_ack_map():
    with pytest.raises(stc_symtab.SymbolTableError, match="not an ACK"):
        stc_symtab.build_symbol_table_ack({"format": "x"}, C, fosc=1, device="x")
