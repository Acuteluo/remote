const fs = require('fs');
const path = require('path');
const vm = require('vm');
const assert = require('assert');

// 1. Validate stream.js computeContainRect letterboxing math (including zoomed/panned rect!)
const streamSrc = fs.readFileSync(path.join(__dirname, '../static/stream.js'), 'utf8');
function extractFn(src, marker) {
  const start = src.indexOf(marker);
  assert(start >= 0, `missing ${marker}`);
  const brace = src.indexOf('{', start);
  let depth = 1, end = brace + 1;
  for (; depth; end++) {
    if (src[end] === '{') depth++;
    if (src[end] === '}') depth--;
  }
  return src.slice(start, end);
}
const computeContainRect = new Function(
  `${extractFn(streamSrc, 'export function computeContainRect').replace(/^export\s+/, '')}; return computeContainRect;`
)();

// Wide video (16:9) inside tall phone box (400x800) -> vertical letterbox
const r1 = computeContainRect({ left: 0, top: 0, right: 400, bottom: 800, width: 400, height: 800 }, 1600, 900);
assert.strictEqual(r1.width, 400);
assert.strictEqual(r1.height, 225);
assert.strictEqual(r1.left, 0);
assert.strictEqual(r1.top, 287.5);

// 3:2 desktop (2880x1920) inside landscape phone (800x400) -> horizontal pillarbox
const r2 = computeContainRect({ left: 10, top: 20, right: 810, bottom: 420, width: 800, height: 400 }, 2880, 1920);
assert.strictEqual(r2.height, 400);
assert.strictEqual(r2.width, 600);
assert.strictEqual(r2.left, 110);
assert.strictEqual(r2.top, 20);

// Zoomed 2.0x + panned (+100, -50) simulation:
// Transformed box of (0, 0, 800, 400) around center (400, 200) is:
// left = 400 + (0 - 400)*2 + 100 = -300, top = 200 + (0 - 200)*2 - 50 = -250, w = 1600, h = 800
const zoomedBox = { left: -300, top: -250, right: 1300, bottom: 550, width: 1600, height: 800 };
const rz = computeContainRect(zoomedBox, 2880, 1920);
// 3:2 inside 1600x800 -> width=1200, height=800, left=-100, top=-250
assert.strictEqual(rz.width, 1200);
assert.strictEqual(rz.height, 800);
assert.strictEqual(rz.left, -100);
assert.strictEqual(rz.top, -250);
// Tapping center of transformed media (clientX=500, clientY=150) -> exact (0.5, 0.5)
const fx = (500 - rz.left) / rz.width;
const fy = (150 - rz.top) / rz.height;
assert.strictEqual(fx, 0.5);
assert.strictEqual(fy, 0.5);

// 2. Verify every new DOM id added to vnc.js exists in vnc.html
const vncJs = fs.readFileSync(path.join(__dirname, '../static/vnc.js'), 'utf8');
const vncHtml = fs.readFileSync(path.join(__dirname, '../templates/vnc.html'), 'utf8');
for (const id of ['vnc-engine', 'set-stream-preset', 'stream-info-note', 'set-smartkb',
                  'vnc-fs-touch', 'vnc-fs-menu', 'vnc-fs-kb', 'vnc-fs-zoom']) {
  assert(vncJs.includes(id), `vnc.js missing ${id}`);
  assert(vncHtml.includes(`id="${id}"`), `vnc.html missing id="${id}"`);
}

// 3. Test fullscreen touch gesture state machine (tap, RAF drag, pinch zoom, 3-finger pan, 2-finger scroll)
const tapStart = vncJs.indexOf("if ($('vnc-fs-tap')) {\n  const tapEl = $('vnc-fs-tap');");
assert(tapStart >= 0, 'missing fullscreen touch handler block');
const tapBlock = extractFn(vncJs.slice(tapStart), "if ($('vnc-fs-tap'))");

const listeners = {};
const calls = [];
let rafQueue = [];
const screenEl = { offsetWidth: 800, offsetHeight: 400, style: {} };
const zoomBtn = { textContent: '', classes: new Set(), classList: { toggle(k, v) { v ? this.add(k) : this.delete(k); }, add(k) { zoomBtn.classes.add(k); }, delete(k) { zoomBtn.classes.delete(k); } } };
const tapEl = {
  getBoundingClientRect: () => ({ left: 0, top: 0, width: 800, height: 400 }),
  addEventListener: (ev, fn) => { listeners[ev] = fn; },
};

const ctx = {
  $: (id) => ({ 'vnc-fs-tap': tapEl, screen: screenEl, 'vnc-fs-zoom': zoomBtn }[id] || null),
  S: { fsTouch: true, scrollDir: 1, scrollSpeed: 1.0 },
  fsOn: () => true,
  ZMIN: 1, ZMAX: 4, zScale: 1, zTx: 0, zTy: 0, zGesture: null, zLastTap: 0,
  BTN_LEFT: 1, BTN_RIGHT: 4,
  Math, Date, setTimeout: () => 1, clearTimeout: () => {},
  requestAnimationFrame: (fn) => { rafQueue.push(fn); return rafQueue.length; },
  cancelAnimationFrame: () => { rafQueue = []; },
  scrollStepPx: () => 20,
  fsClientToRemote: (x, y) => ({ fx: x / 800, fy: y / 400 }),
  fsSendMove: (pt) => calls.push(['move', pt.fx, pt.fy]),
  fsQueueMove: (pt) => calls.push(['qmove', pt.fx, pt.fy]),
  fsFlushMove: () => calls.push(['flush']),
  fsSendButton: (btn, down, pt) => calls.push(['btn', btn, down, pt.fx, pt.fy]),
  fsSendClick: (btn, pt) => calls.push(['click', btn, pt.fx, pt.fy]),
  fsSendWheel: (dx, dy) => calls.push(['wheel', dx, dy]),
  fsRipple: (x, y, r) => calls.push(['ripple', x, y, r]),
  zClamp() {
    const mx = Math.max(0, (800 * (ctx.zScale - 1)) / 2);
    const my = Math.max(0, (400 * (ctx.zScale - 1)) / 2);
    ctx.zTx = Math.max(-mx, Math.min(mx, ctx.zTx));
    ctx.zTy = Math.max(-my, Math.min(my, ctx.zTy));
  },
  zApply() {
    screenEl.style.transform = ctx.zScale <= 1.0001 ? '' : `translate(${ctx.zTx}px, ${ctx.zTy}px) scale(${ctx.zScale})`;
    zoomBtn.classList.toggle('show', ctx.zScale > 1.05);
    if (ctx.zScale > 1.05) zoomBtn.textContent = ctx.zScale.toFixed(1) + '× ↺';
  },
  zReset() { ctx.zScale = 1; ctx.zTx = 0; ctx.zTy = 0; ctx.zApply(); },
};
vm.createContext(ctx);
vm.runInContext(tapBlock, ctx);

const mkTouch = (x, y) => ({ clientX: x, clientY: y });
const mkEv = (touches) => ({ touches, preventDefault() {} });

// A) Single-finger tap -> atomic click + ripple
calls.length = 0;
listeners.touchstart(mkEv([mkTouch(400, 200)]));
listeners.touchend(mkEv([]));
assert(calls.some((c) => c[0] === 'click' && c[1] === 1 && c[2] === 0.5 && c[3] === 0.5),
  'tap should emit atomic left click: ' + JSON.stringify(calls));

// B) Single-finger drag -> press, qmove, flush, release
calls.length = 0;
listeners.touchstart(mkEv([mkTouch(100, 100)]));
listeners.touchmove(mkEv([mkTouch(160, 140)]));
listeners.touchend(mkEv([]));
assert(calls.some((c) => c[0] === 'btn' && c[1] === 1 && c[2] === true));
assert(calls.some((c) => c[0] === 'qmove'));
assert(calls.some((c) => c[0] === 'flush'));
assert(calls.some((c) => c[0] === 'btn' && c[1] === 1 && c[2] === false));

// C) Two-finger pinch in touch mode -> zooms zScale > 1.5 and shows zoom reset pill
listeners.touchstart(mkEv([mkTouch(350, 200), mkTouch(450, 200)])); // dist = 100
listeners.touchmove(mkEv([mkTouch(300, 200), mkTouch(500, 200)]));  // dist = 200 -> 2.0x
listeners.touchend(mkEv([]));
assert(ctx.zScale >= 1.9 && ctx.zScale <= 2.1, `expected ~2.0x zoom, got ${ctx.zScale}`);
assert(zoomBtn.classes.has('show'), 'zoom reset pill should show when zoomed');

// D) Three-finger pan while zoomed -> updates zTx/zTy without sending remote clicks/wheels
calls.length = 0;
const tx0 = ctx.zTx;
listeners.touchstart(mkEv([mkTouch(300, 200), mkTouch(400, 200), mkTouch(500, 200)]));
listeners.touchmove(mkEv([mkTouch(360, 220), mkTouch(460, 220), mkTouch(560, 220)]));
listeners.touchend(mkEv([]));
assert(ctx.zTx > tx0, `3-finger pan should shift zTx (${tx0} -> ${ctx.zTx})`);
assert(!calls.some((c) => c[0] === 'click' || c[0] === 'wheel'), '3-finger pan must not emit remote click/wheel');

// E) Two-finger scroll in touch mode -> emits wheel events
calls.length = 0;
listeners.touchstart(mkEv([mkTouch(380, 250), mkTouch(420, 250)]));
listeners.touchmove(mkEv([mkTouch(380, 190), mkTouch(420, 190)])); // dy = -60 -> 3 wheel steps
listeners.touchend(mkEv([]));
assert(calls.filter((c) => c[0] === 'wheel').length >= 2, '2-finger swipe should emit wheel events');

console.log('PASS stream.js contain-rect math, fullscreen zoom+pan+touch gestures, and DOM bindings');
