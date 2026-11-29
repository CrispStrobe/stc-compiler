# ACK coordination and existing compiler-service boundaries

Status: documentation checkpoint; ACK hosting here is deferred, 2026-11-29.
Source inspected: `bf9da5c4ef669e6039f6e53b326f5bbc3b2f2bd6`.

The coordinated [Brickwright ANSI C, Pascal and BASIC plan](https://github.com/CrispStrobe/brickwright/blob/main/docs/ACK-LANGUAGE-PLAN.md)
uses the existing [CrispStrobe/ack fork](https://github.com/CrispStrobe/ack).
Its [fork plan](https://github.com/CrispStrobe/ack/blob/default/doc/BRICKWRIGHT-PLAN.md)
owns compiler builds and upstream provenance. Keep the first implementation in
the existing repositories. Plan links name the intended default-branch
destinations; coordinated changes may initially be under review.

## Keep the current target owners

ACK complements the current toolchain set. Its first platforms are retro DOS
and CP/M program environments. It does not supply a ready replacement for the
GCC, SDCC and cc65 routes maintained here.

| Current service family | Toolchain / contract to retain |
| --- | --- |
| STC / 8051 C | SDCC with the declared MCU memory and header contract. |
| Z80 bench C | SDCC, bench memory map, startup and I/O declarations. |
| Z80 CP/M C | Existing `target: "z80-cpm"`, `language: "c"`, `format: "bin"` emits a `.COM` program with CP/M startup at `0x100`. |
| AVR C and Arduino | AVR GCC, with the selected bare-metal or Arduino runtime and target memory limits. |
| ARM MCU C | ARM GCC and the selected board/startup contract; an SRAM image is not automatically a Pico SDK firmware image. |
| 6502 C | cc65 and the selected machine's ROM/runtime contract. |
| Other existing routes | Retain their explicit compiler, ABI, output-format and execution qualifications as documented in the [target table](../README.md#targets). |

The SDCC CP/M C target already exists in source. A null ACK/CP/M editor endpoint
does not mean this separate service lacks CP/M C. Conversely, this source table
does not prove which revision or toolchain the production deployment serves.

## Build evidence first, then extend the existing ACK service

Brickwright already contains
[`services/pascal-ack-compiler`](https://github.com/CrispStrobe/brickwright/tree/main/services/pascal-ack-compiler).
The started increment adds reproducible build/compile helpers in the ACK fork
and a qualification-receipt consumer in the media lab. A planned later step
generalizes that service without breaking its Pascal request shape: allowlisted
language and platform selections, pinned fork provenance, target-specific
compiler arguments and explicit artifact metadata. Service implementation
remains pending Brickwright's claim-first review process. The initial
qualification matrix is ANSI C, Pascal, Modula-2 and ACK BASIC against
`msdos86` and `cpm`.

This is an implementation and qualification plan, not a declaration that every
cell runs. In particular, the pinned
[CP/M runtime excludes floating point](https://github.com/CrispStrobe/ack/blob/7afa32a0a0f13e865fa2e8104e442689005cd627/plat/cpm/README);
ACK BASIC may enter unsupported runtime paths even for a small sample. Report
that limitation rather than inferring compatibility from compiler acceptance.

- [x] Record that the existing MCU and SDCC CP/M routes retain their ownership.
- [ ] Qualify the ACK service API and real compiler outputs in Brickwright and
  the fork, then actual guest execution through media-lab/`bw-board` consumers.
- [ ] Keep source changes, image builds, deployed endpoints and browser route
  enablement as separate milestones with their own evidence.
- [ ] Evaluate consolidation into this service only after there is a concrete
  hosting or maintenance benefit. No new public ACK endpoint is added here by
  this documentation change.

## Contract required before any future consolidation

1. **Explicit language and platform.** Use a closed supported set and named
   dialects. Preserve existing target IDs and request compatibility. ACK BASIC
   is not BBC BASIC; ACK ANSI-era C is not the full C99 contract used by the
   CrispBASIC generator.
2. **Unambiguous artifact identity.** DOS and CP/M can both emit `.com` files,
   but have different CPU/OS startup and service conventions. Include the
   selected platform/ABI in the response and require the consumer to choose a
   matching runner. Never infer it from the extension alone.
3. **Pinned build provenance.** Record the full fork commit and upstream base,
   compiler/runtime build identities, command arguments and source/binary
   hashes. ACK uses its own object format; mixing ACK objects with GCC, SDCC
   or cc65 output is not an assumed link path.
4. **Bounded independent compilation.** Keep per-request workspaces, no shell
   interpolation, explicit input/output limits, process/resource deadlines and
   cleanup. Retain actionable language diagnostics without returning an empty
   or stale artifact as success.
5. **Separate qualification layers.** API validation tests establish request
   handling; real compiler tests establish actual artifacts; machine tests
   establish guest execution. Deployed-service checks must identify the
   deployed revision and run the consumer path.

The [current deployment authority](../README.md#which-version-is-authoritative)
remains in force: production is deliberately deployed, and `GET /health` plus
the exercised API behaviour identify a live service. A source commit, PR or
successful local compile is not evidence of a production change. Do not change
deployment cadence or promote a service as part of a documentation checkpoint.

## Longer-term platform boundaries

The useful next ACK candidates are 8086 boot images, a deliberately qualified
386/DPMI path and a future 68000 SBC runtime. Each needs its actual machine and
ABI. Existing bounded DPMI evidence is not general DPMI compatibility, and
floating-point paths require separate support. Upstream `rpi` means VideoCore IV,
not RP2040 or an ARM MCU; `linux68k` requires 68020/Linux, not a bare 68000 board.
Adding ACK backends for the service's MCU families is a separate compiler
project, not a configuration switch in this plan.

Browser-hosted ACK and EM22 are later experiments. They do not remove target
runtime requirements, and they do not replace the working toolchains already
used by this service.
