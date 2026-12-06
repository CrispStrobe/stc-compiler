"""cc65 line records for the Eater 6502 C build (`lines`)."""
import base64
import shutil

import pytest

from app import CompileReq, build

pytestmark = pytest.mark.skipif(not shutil.which("cc65"), reason="cc65 unavailable")

CODE = """
unsigned char total;
unsigned char square(unsigned char x) {
    return x * x;
}
void main(void) {
    unsigned char i;
    for (i = 1; i <= 3; i++) {
        total += square(i);
    }
    for (;;) {}
}
"""


def test_lines_return_the_debug_rows_and_keep_the_rom():
    plain = build(CompileReq(code=CODE, target="eater6502", format="bin"))
    lined = build(CompileReq(code=CODE, target="eater6502", format="bin", lines=True))
    assert plain["success"] and lined["success"], lined
    assert "lines" not in plain
    assert lined["base64"] == plain["base64"]
    assert (lined["lines"]["file"], lined["lines"]["format"]) == ("main.c", "cc65-dbg")
    rows = lined["lines"]["dbg"].splitlines()
    files = [row for row in rows if row.startswith("file\t")]
    assert any('name="main.c"' in row for row in files)
    assert not any("/" in row.split('name="', 1)[1].split('"', 1)[0] for row in files)
    assert not any("mtime=" in row for row in files)
    c_lines = {row.split("line=")[1].split(",")[0] for row in rows
               if row.startswith("line\t") and "type=1" in row}
    assert {"3", "8"} <= c_lines
    assert any(row.startswith("seg\t") and 'name="CODE"' in row for row in rows)
    assert len(base64.b64decode(lined["base64"])) == 0x8000
