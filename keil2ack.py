"""
keil2ack — translate Keil C51 source into C for the ACK 8051 toolchain
(CrispStrobe/ack I51-PLAN M5.3), the second output mode beside keil2sdcc.

ACK C has no 8051 language extensions. Its part headers (<stc12.h>,
<stc15.h>, <stc15w.h>, <stc89.h>, <mcs51.h>) are generated from the
parts' datasheets and follow the M3.4 convention:

    SFR      #define P1 SFR_AT(0x90)        a volatile byte the backend
                                            turns into MOV direct
    bit      #define TR0_SFR TCON / #define TR0_BIT 4,
             used through SETB(n), CLRB(n), GETB(n)
    vector   a C function named isr_timer0, isr_uart, ... is the handler

So the Keil dialect is rewritten as:

    sfr  P4 = 0xC0;              -> #define P4 SFR_AT(0xC0)
    sbit LED = P1^0;             -> #define LED_SFR P1 / #define LED_BIT 0
    LED = x;  LED ^= 1;          -> K2A_PUT(LED, x);  K2A_PUT(LED, K2A_GET(LED) ^ (1));
    if (LED) ...                 -> if (K2A_GET(LED)) ...   (any other use reads)
    bit flag;                    -> unsigned char flag;
    xdata/idata/pdata/bdata/data -> dropped (ACK places data itself)
    code                         -> const (the table is kept in RAM)
    void f(void) interrupt 1     -> f, plus void isr_timer0(void) { f(); }
    xdata T x _at_ 0x8000;       -> #define x (*(volatile T*)0x8000)
    reentrant, using n, small/compact/large -> dropped
    <intrins.h>                  -> _nop_, _crol_, _cror_, _irol_, _iror_,
                                    _lrol_, _lror_, _testbit_ as macros
    <reg52.h>, <STC12C5A60S2.H>, ... -> the target's ACK part header

Nothing here comes from Keil's or SDCC's headers: the register names and
addresses are the ACK part headers' (datasheet extractions), the vector
numbers those of the platforms' vector tables, and the Keil dialect is
handled from its documented syntax.
"""

from __future__ import annotations

import re

# Keil vector number -> ACK handler (isr_<name>), from each platform's
# vector table (plat/<p>/boot.s in CrispStrobe/ack).
VECTORS = {
    "stc12": {0: "int0", 1: "timer0", 2: "int1", 3: "timer1", 4: "uart", 5: "adc",
              6: "lvd", 7: "pca", 8: "uart2", 9: "spi"},
    "stc15": {0: "int0", 1: "timer0", 2: "int1", 3: "timer1", 4: "uart", 5: "adc",
              6: "lvd", 7: "pca", 8: "uart2", 9: "spi", 10: "int2", 11: "int3",
              12: "timer2"},
    "stc15w": {0: "int0", 1: "timer0", 2: "int1", 4: "uart", 5: "adc", 6: "lvd",
               7: "pca", 9: "spi", 10: "int2", 11: "int3", 12: "timer2"},
    "stc89": {0: "int0", 1: "timer0", 2: "int1", 3: "timer1", 4: "uart", 5: "timer2",
              6: "int2", 7: "int3"},
    "mcs51": {0: "int0", 1: "timer0", 2: "int1", 3: "timer1", 4: "uart", 5: "timer2"},
}

# Keil register headers that name a part (or the generic 8051/8052): all
# become the target's own ACK part header.
PART_HEADER = re.compile(
    r"^(?:reg5[12x]|regx5[12]|reg8252|at89\w*|stc\w*|8051|8052|w78e\w*)\.h$", re.I)

SYSTEM_HEADERS = {"math.h", "stdio.h", "stdlib.h", "string.h", "ctype.h",
                  "stdarg.h", "stddef.h", "setjmp.h", "limits.h", "float.h",
                  "assert.h", "errno.h", "stdint.h", "stdbool.h"}

PRELUDE = """\
/* keil2ack: Keil C51 dialect support for ACK */
#ifndef K2A_PRELUDE
#define K2A_PRELUDE
#define K2A_GET(n) ((n##_SFR >> n##_BIT) & 1)
#define K2A_SET(n) (n##_SFR |= (unsigned char)(1 << n##_BIT))
#define K2A_CLR(n) (n##_SFR &= (unsigned char)~(1 << n##_BIT))
#define K2A_PUT(n, v) ((v) ? K2A_SET(n) : K2A_CLR(n))
#define bit unsigned char
#endif
"""

INTRINSICS = """\
/* keil2ack: <intrins.h> */
#ifndef K2A_INTRINS
#define K2A_INTRINS
#define _nop_() ((void)0)
#define _crol_(a, n) ((unsigned char)((((unsigned int)(unsigned char)(a) << ((n) & 7)) | ((unsigned char)(a) >> ((8 - ((n) & 7)) & 7))) & 0xFF))
#define _cror_(a, n) ((unsigned char)((((unsigned char)(a) >> ((n) & 7)) | ((unsigned int)(unsigned char)(a) << ((8 - ((n) & 7)) & 7))) & 0xFF))
#define _irol_(a, n) ((unsigned int)((((unsigned int)(a) & (0xFFFFU >> ((n) & 15))) << ((n) & 15)) | ((unsigned int)(a) >> ((16 - ((n) & 15)) & 15))))
#define _iror_(a, n) ((unsigned int)((((unsigned int)(a) & (0xFFFFU >> ((16 - ((n) & 15)) & 15))) << ((16 - ((n) & 15)) & 15)) | ((unsigned int)(a) >> ((n) & 15))))
#define _lrol_(a, n) ((unsigned long)((((unsigned long)(a) & (0xFFFFFFFFUL >> ((n) & 31))) << ((n) & 31)) | ((unsigned long)(a) >> ((32 - ((n) & 31)) & 31))))
#define _lror_(a, n) ((unsigned long)((((unsigned long)(a) & (0xFFFFFFFFUL >> ((32 - ((n) & 31)) & 31))) << ((32 - ((n) & 31)) & 31)) | ((unsigned long)(a) >> ((n) & 31))))
#endif
"""

# STC-style pin names (P13 for bit 3 of P1), defined for every port the
# part header names; ports 0-7, bits 0-7.
PIN_NAMES = "".join(
    f"#if defined(P{p}) && !defined(P{p}{b}_SFR)\n#define P{p}{b}_SFR P{p}\n#define P{p}{b}_BIT {b}\n#endif\n"
    for p in range(8) for b in range(8))
PIN_BITS = {f"P{p}{b}" for p in range(8) for b in range(8)}

TYPE_WORDS = (r"(?:unsigned|signed|char|short|int|long|float|double|void|const|volatile"
              r"|struct\s+\w+|union\s+\w+|enum\s+\w+|[A-Za-z_]\w*_t|u8|u16|u32|s8|s16|s32"
              r"|uchar|uint|ulong|UCHAR|UINT|ULONG|BYTE|WORD|DWORD|INT8U|INT16U|INT32U|bit)")
IDENT = r"[A-Za-z_]\w*"


class Translation:
    def __init__(self, text: str, changes: dict, unresolved: list, warnings: list):
        self.text = text
        self.changes = changes
        self.unresolved = unresolved
        self.warnings = warnings


def sbit_names(source: str) -> set[str]:
    """The names a Keil file declares with sbit -- for a project, collect
    them from every file first: a header's sbits are used in the .c files."""
    return set(re.findall(r"\bsbit\s+(" + IDENT + r")\s*=", source))


def header_bits(header_text: str) -> set[str]:
    """The bit names a generated ACK part header defines (NAME_SFR)."""
    return set(re.findall(r"^#define (\w+)_SFR\b", header_text, re.M))


def _mask(source: str):
    """Comments and string/char literals out of the way of the rewriting:
    each becomes \\x00<n>\\x00 and is put back at the end."""
    kept: list[str] = []

    def keep(m):
        kept.append(m.group(0))
        return f"\x00{len(kept) - 1}\x00"

    text = re.sub(r'/\*.*?\*/|//[^\n]*|"(?:\\.|[^"\\\n])*"|\'(?:\\.|[^\'\\\n])*\'',
                  keep, source, flags=re.S)
    return text, kept


def _ascii(piece: str) -> str:
    """ACK's preprocessor reads ASCII only; Keil sources carry GBK/UTF-8
    comments and strings. A comment keeps '_' for each such character, a
    string or character literal the bytes (UTF-8) as octal escapes. (Not
    '?' in comments: two of them start a trigraph, and ??/ is a backslash
    that swallows the newline.)"""
    if piece.isascii():
        return piece
    if piece.startswith(("/*", "//")):
        return "".join(c if c.isascii() else "_" for c in piece)
    return "".join(c if c.isascii() else "".join(f"\\{b:03o}" for b in c.encode())
                   for c in piece)


def _unmask(text: str, kept: list[str]) -> str:
    return re.sub(r"\x00(\d+)\x00", lambda m: _ascii(kept[int(m.group(1))]), text)


def translate(source: str, platform: str = "stc12",
              bits: set[str] | None = None,
              headers: dict[str, str] | None = None) -> Translation:
    """Translate one Keil C51 file for ACK platform `platform`.

    `bits` are the bit names the platform's part header defines (see
    header_bits()); uses of them are rewritten like the file's own sbits.
    `headers` maps a lowercased header basename of the project to its real
    name: uVision resolves includes case-insensitively.
    """
    if platform not in VECTORS:
        raise ValueError(f"unknown ACK platform {platform!r}")
    bits = set(bits or ())
    if PART_HEADER.search(source.lower().replace(".h>", ".h").replace('.h"', ".h")) or \
            re.search(r"#\s*include\s*[<\"][^>\"]*\b(?:reg|stc|at89)", source, re.I):
        bits |= PIN_BITS
    changes: dict[str, int] = {}
    unresolved: list[str] = []
    warnings: list[str] = []

    def bump(kind, n=1):
        if n:
            changes[kind] = changes.get(kind, 0) + n

    text, kept = _mask(source)
    intrins = False

    # Keil's preprocessor passes an unknown directive (a `#defind` include
    # guard ships in real projects); ACK's stops. Keep it as a comment.
    def fix_directive(m):
        bump("unknown-directive")
        warnings.append("unknown preprocessing directive kept as a comment: "
                        + m.group(0).strip()[:48])
        return "/* " + m.group(0).strip().replace("*/", "* /") + " */"

    text = re.sub(r"^[ \t]*#[ \t]*(?!(?:define|undef|include|if|ifdef|ifndef|else|elif"
                  r"|endif|error|warning|pragma|line)\b|\d)\w+[^\n]*", fix_directive, text,
                  flags=re.M)

    # --- includes -----------------------------------------------------------
    def fix_include(m):
        nonlocal intrins
        raw = _unmask(m.group(2), kept).strip('"<>').replace("\\", "/")
        name = raw.split("/")[-1]
        low = name.lower()
        if low == "intrins.h":
            intrins = True
            bump("include-intrins")
            return "/* <intrins.h>: see the keil2ack definitions above */"
        if low == "absacc.h":
            bump("include-absacc")
            return ("#define XBYTE ((volatile unsigned char*)0)\n"
                    "#define XWORD ((volatile unsigned int*)0)")
        if PART_HEADER.match(low):
            bump("include-part")
            return f"#include <{platform}.h>\n" + PIN_NAMES
        if low in SYSTEM_HEADERS:
            return f"#include <{low}>"
        real = (headers or {}).get(low, name)
        if raw != real:
            bump("include-path")
            return f'#include "{real}"'
        return m.group(0)

    text = re.sub(r'^([ \t]*#[ \t]*include[ \t]*)(\x00\d+\x00|<[^>\n]*>)[^\n]*',
                  fix_include, text, flags=re.M)

    # --- sfr / sfr16 / sbit declarations --------------------------------------
    defs: list[str] = []

    def fix_sfr(m):
        name, value = m.group(1), m.group(2).strip()
        bump("sfr")
        return f"#undef {name}\n#define {name} SFR_AT({value})"

    text = re.sub(r"\bsfr\s+(" + IDENT + r")\s*=\s*([^;]+);", fix_sfr, text)

    def fix_sfr16(m):
        name, value = m.group(1), m.group(2).strip()
        bump("sfr16")
        warnings.append(f"sfr16 {name}: a 16-bit SFR pair is two byte accesses in ACK "
                        f"({name}_L at {value}, {name}_H after it)")
        return (f"#define {name}_L SFR_AT({value})\n"
                f"#define {name}_H SFR_AT(({value}) + 1)")

    text = re.sub(r"\bsfr16\s+(" + IDENT + r")\s*=\s*([^;]+);", fix_sfr16, text)

    def fix_sbit(m):
        name, rhs = m.group(1), m.group(2).strip()
        bits.add(name)
        bump("sbit")
        mm = re.fullmatch(r"(.+?)\s*\^\s*(\w+)", rhs)
        if mm:
            sfr, bit = mm.group(1).strip(), mm.group(2)
        else:   # an absolute bit address
            try:
                a = int(rhs.rstrip("hH"), 16) if rhs.lower().endswith("h") else int(rhs, 0)
            except ValueError:
                unresolved.append(f"sbit {name} = {rhs}")
                return f"/* keil2ack: unresolved sbit {name} = {rhs} */"
            if a < 0x80:
                warnings.append(f"sbit {name} = {rhs}: a bit in bit-addressable RAM; "
                                f"ACK keeps it in byte 0x{0x20 + a // 8:02X} (bdata)")
                sfr, bit = f"(*(volatile unsigned char*)0x{0x20 + a // 8:02X})", str(a % 8)
            else:
                sfr, bit = f"SFR_AT(0x{a & 0xF8:02X})", str(a & 7)
        return (f"#undef {name}_SFR\n#undef {name}_BIT\n"
                f"#define {name}_SFR {sfr}\n#define {name}_BIT {bit}")

    text = re.sub(r"\bsbit\s+(" + IDENT + r")\s*=\s*([^;]+);", fix_sbit, text)

    # --- interrupt handlers -----------------------------------------------------
    handlers: list[tuple[str, str]] = []

    def fix_isr(m):
        head, name, num = m.group(1), m.group(2), m.group(3)
        bump("interrupt")
        d = re.search(r"^[ \t]*#[ \t]*define[ \t]+" + re.escape(num) + r"[ \t]+\(?(\w+)\)?[ \t]*$",
                      text, re.M)   # a vector named by a macro of the file
        if d:
            num = d.group(1)
        try:
            num = int(num, 0)
        except ValueError:
            unresolved.append(f"interrupt {num} ({name}): not a vector number")
            return head
        vec = VECTORS[platform].get(num)
        if vec is None:
            unresolved.append(f"interrupt {num} ({name}): no such vector on {platform}")
        else:
            handlers.append((name, vec))
        return head

    text = re.sub(r"(\b(" + IDENT + r")\s*\([^()]*\))\s*interrupt\s+(\w+)(?:\s+using\s+\w+)?",
                  fix_isr, text)
    n = len(re.findall(r"\)\s*using\s+\w+", text))
    text = re.sub(r"\)\s*using\s+\w+", ")", text)
    bump("using", n)
    n = len(re.findall(r"\b(?:reentrant|small|compact|large)\b(?=\s*[;{])", text))
    text = re.sub(r"\s*\b(?:reentrant|small|compact|large)\b(?=\s*[;{])", "", text)
    bump("reentrant", n)

    # --- _at_ -------------------------------------------------------------------
    def fix_at(m):
        decl, name, dims, addr = m.group(1), m.group(2), m.group(3) or "", m.group(4).strip()
        space = re.search(r"\b(xdata|pdata|data|idata|code)\b", decl)
        typ = re.sub(r"\b(?:xdata|pdata|data|idata|bdata|code|volatile|extern)\b", "",
                     decl).strip()
        bump("_at_")
        if space and space.group(1) in ("xdata", "pdata"):
            if dims:   # an array at a fixed xdata address: a pointer to it
                return f"#define {name} ((volatile {typ}*)({addr}))"
            return f"#define {name} (*(volatile {typ}*)({addr}))"
        warnings.append(f"{name} _at_ {addr}: ACK has no fixed placement in "
                        f"{space.group(1) if space else 'data'}; it is an ordinary variable")
        return f"{decl} {name}{dims};"

    text = re.sub(r"^[ \t]*((?:" + TYPE_WORDS + r"|xdata|pdata|idata|data|code|\s)+?)\s+("
                  + IDENT + r")(\s*\[[^\]]*\])?\s*_at_\s*([^;]+);", fix_at, text, flags=re.M)

    # --- implicit int: `void f(unsigned char a, b)` declares b as int (Keil
    # accepts it; ACK does not). Only in a header line: a type, a name, then
    # the parameter list and `{`, `;` or the end of the line.
    def fix_params(m):
        params = m.group(3).split(",")
        if len(params) < 2 or not re.search(r"\s", params[0].strip()):
            return m.group(0)
        out = [params[0]]
        for p in params[1:]:
            if re.fullmatch(r"\s*" + IDENT + r"\s*", p) and p.strip() not in ("void",):
                bump("implicit-int")
                p = " int " + p.strip()
            out.append(p)
        return m.group(1) + m.group(2) + "(" + ",".join(out) + ")"

    text = re.sub(r"^([ \t]*(?:" + TYPE_WORDS + r"|\w+)[\w\s*]*?\s\**)(" + IDENT +
                  r")\s*\(([^()]*)\)(?=\s*(?:[{;]|$))", fix_params, text, flags=re.M)

    # --- storage classes and bit variables ----------------------------------------
    def fix_code(m):
        bump("code")
        line_start = text.rfind("\n", 0, m.start()) + 1
        return "" if re.search(r"\bconst\b", text[line_start:m.start()]) else "const "

    text = re.sub(r"(?<=[\s*(,])code\s+(?=[A-Za-z_*])", fix_code, text)
    for space in ("xdata", "idata", "pdata", "bdata"):
        n = len(re.findall(r"\b" + space + r"\b", text))
        text = re.sub(r"\b" + space + r"\b\s*", "", text)
        bump(space, n)
    # bare `data` only as a specifier (between a type word and a name, or
    # before a type word): it is also a common identifier.
    n = len(re.findall(r"\b(?:char|int|long|short|float|double)\s+data\s+\*?\s*" + IDENT, text))
    text = re.sub(r"\b(char|int|long|short|float|double)\s+data\b(?=\s+\*?\s*" + IDENT + r")",
                  r"\1", text)
    text = re.sub(r"(?<![\w.>])data\s+(?=(?:unsigned|signed|char|int|long|short|float|double|struct)\b)",
                  "", text)
    # `T data x;` with T any type name (a typedef or a macro like uchar):
    # two names then `data`, then a declarator, is a declaration
    m2 = len(re.findall(r"(?<=\w)\s+data\s+(?=\*?\s*" + IDENT + r"\s*[;=\[,)])", text))
    text = re.sub(r"(?<=\w)\s+data\s+(?=\*?\s*" + IDENT + r"\s*[;=\[,)])", " ", text)
    # `data T x` (T a typedef such as u8): a name after it, then a declarator
    m3 = len(re.findall(r"(?<![\w.>])data\s+(?=" + IDENT + r"\s+\**\s*" + IDENT + r")", text))
    text = re.sub(r"(?<![\w.>])data\s+(?=" + IDENT + r"\s+\**\s*" + IDENT + r")", "", text)
    bump("data", n + m2 + m3)
    n = len(re.findall(r"\bbit\b(?=\s+" + IDENT + r")", text))
    text = re.sub(r"\bbit\b(?=\s+" + IDENT + r")", "unsigned char", text)
    bump("bit", n)

    # --- uses of bits ---------------------------------------------------------------
    if bits:
        names = "|".join(sorted(map(re.escape, bits), key=len, reverse=True))
        B = r"(?<![\w.>#\x01])(" + names + r")(?![\w\x01])"

        def protect(name):
            return f"\x01{name}\x01"

        def fix_testbit(m):
            bump("bit-use")
            n = protect(m.group(1))
            return f"(K2A_GET({n}) ? (K2A_CLR({n}), 1) : 0)"

        text = re.sub(r"\b_testbit_\s*\(\s*" + B + r"\s*\)", fix_testbit, text)

        chain = re.compile(B + r"\s*=(?!=)\s*(.*)$", re.S)

        def fix_assign(m):
            name, op, rhs = m.group(1), m.group(2), m.group(3).strip()
            bump("bit-use")
            n = protect(name)
            if op == "=":
                names = [n]      # LED1 = LED2 = 0;
                while (c := chain.match(rhs)):
                    names.append(protect(c.group(1)))
                    rhs = c.group(2).strip()
                if len(names) > 1:
                    return "(" + ", ".join(f"K2A_PUT({x}, {rhs})" for x in names) + ");"
                return f"K2A_PUT({n}, {rhs});"
            return f"K2A_PUT({n}, K2A_GET({n}) {op[0]} ({rhs}));"

        text = re.sub(B + r"\s*(=(?!=)|\^=|\|=|&=)\s*([^;]*);", fix_assign, text)

        def fix_incdec(m):
            bump("bit-use")
            n = protect(m.group(1))
            return f"K2A_SET({n})" if m.group(2) == "++" else f"K2A_CLR({n})"

        text = re.sub(B + r"\s*(\+\+|--)", fix_incdec, text)

        def fix_read(m):
            # A macro's own definition (#define LED_SFR ...) never matches:
            # the names there carry the _SFR/_BIT suffix.
            bump("bit-use")
            return f"K2A_GET({protect(m.group(1))})"

        # not inside preprocessor #define/#undef lines that name the bit itself
        out = []
        for line in text.split("\n"):
            if re.match(r"\s*#\s*(?:undef|ifdef|ifndef)\b", line):
                out.append(line)
            elif (d := re.match(r"(\s*#\s*define\s+\w+)(.*)$", line)):
                out.append(d.group(1) + re.sub(B, fix_read, d.group(2)))   # not the name
            else:
                out.append(re.sub(B, fix_read, line))
        text = "\n".join(out).replace("\x01", "")

    # --- handlers ----------------------------------------------------------------
    tail = ""
    for name, vec in handlers:
        if name == f"isr_{vec}":
            continue
        tail += f"\nvoid isr_{vec}(void) {{ {name}(); }}   /* keil2ack: interrupt vector */\n"

    # the part header first: it defines SFR_AT, and the pin names test its ports
    head = f"#include <{platform}.h>\n" + PRELUDE + (INTRINSICS if intrins else "")
    if not text.isascii():
        bump("non-ascii")
        text = "".join(c if c.isascii() else " " for c in text)
    result = head + _unmask(text, kept) + tail
    if not result.endswith("\n"):   # ACK's preprocessor needs the last newline
        result += "\n"
    return Translation(result, changes, unresolved, warnings)
