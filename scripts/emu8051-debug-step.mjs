// Drive emu8051-stc's debug API (its WASM build) over one image and its
// spec-004 symbol table and listing, the way a debugger front end does:
// a code breakpoint on every yield address, run, read the scheduler's
// variables where the table says they are, then step instruction by
// instruction to the next source line of the listing's lineMap.
//
//   node scripts/emu8051-debug-step.mjs <emu8051.js> <image.hex> <symbols.json> <listing.json>
//
// Prints one JSON object; scripts/test-ack-debug.py makes the assertions.
// Spaces as emu_dbg_read_mem numbers them: 0 code, 1 iram, 2 sfr, 3 xram, 4 bit.
import { readFileSync } from 'fs';
import { pathToFileURL } from 'url';

const [emuJs, hexPath, symPath, lstPath] = process.argv.slice(2);
const createEmu8051 = (await import(pathToFileURL(emuJs).href)).default;
const M = await createEmu8051();
const f = (name, ret, args) => M.cwrap(name, ret, args);
const init = f('emu_init', null, ['number']);
const setPart = f('emu_set_part', null, ['number']);
const loadHex = f('emu_load_hex', 'number', ['string', 'number']);
const setBp = f('emu_dbg_set_bp_code', 'number', ['number']);
const clearBp = f('emu_dbg_clear_bp', null, ['number']);
const run = f('emu_dbg_run', null, []);
const runUntil = f('emu_dbg_run_until_ns', 'number', ['number', 'number']);
const step = f('emu_dbg_step', 'number', ['number', 'number']);
const tick = f('emu_dbg_tick', 'number', []);
const state = f('emu_dbg_state', 'number', []);
const pc = f('emu_dbg_pc', 'number', []);
const readMem = f('emu_dbg_read_mem', 'number', ['number', 'number', 'number']);

const SPACE = { code: 0, iram: 1, sfr: 2, xram: 3, bit: 4 };
const hex = readFileSync(hexPath, 'utf-8');
const sym = JSON.parse(readFileSync(symPath, 'utf-8'));
const lst = JSON.parse(readFileSync(lstPath, 'utf-8'));
const lineAt = new Map(lst.lineMap.map((e) => [e.addr, e.line]));

function fresh() {
  init(1);
  setPart(0);
  if (loadHex(hex, hex.length) !== 0) throw new Error('emu_load_hex failed');
}
function read16(loc) {   // little-endian, as SDCC and ACK both store an int
  const p = readMem(SPACE[loc.space], loc.addr, 2);
  return M.HEAPU8[p] | (M.HEAPU8[p + 1] << 8);
}
function stepInsn() {
  step(0, 1);
  for (let i = 0; i < 64 && state() !== 0; i++) tick();
  return pc();
}

const hits = [];
sched: for (const [ti, task] of sym.scheduler.tasks.entries()) {
  for (const y of task.yields) {
    fresh();
    const h = setBp(y.addr);
    run();
    const halted = runUntil(3e9 >>> 0, 0) === 1;   // 3 s of target time
    const at = pc();
    const hit = { task: task.name, state: y.state, addr: y.addr, halted, pc: at,
                  task_state: read16(task.state), bw_ms: read16(sym.scheduler.bw_ms) };
    // A second hit of the same breakpoint, later: bw_ms must have moved on.
    if (halted) {
      clearBp(h);
      stepInsn();
      setBp(y.addr);
      run();
      if (runUntil(6e9 >>> 0, 0) === 1) hit.bw_ms_later = read16(sym.scheduler.bw_ms);
    }
    hits.push(hit);
  }
}

// Step from the first yield of task 0 to the next source line.
fresh();
const first = sym.scheduler.tasks[0].yields.find((y) => y.state === 1) || sym.scheduler.tasks[0].yields[0];
setBp(first.addr);
run();
runUntil(3e9 >>> 0, 0);
const start = pc();
const trail = [start];
let next = null;
for (let i = 0; i < 200; i++) {
  const p = stepInsn();
  trail.push(p);
  if (lineAt.has(p) && lineAt.get(p) !== lineAt.get(start)) { next = p; break; }
}
console.log(JSON.stringify({
  hits,
  step: { from: start, from_line: lineAt.get(start) ?? null, to: next,
          to_line: next === null ? null : lineAt.get(next), instructions: trail.length - 1 },
}));
