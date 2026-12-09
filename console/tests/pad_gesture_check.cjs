const fs = require('fs');
const vm = require('vm');
const assert = require('assert');
const path = require('path');

const src = fs.readFileSync(path.join(__dirname, '../static/vnc.js'), 'utf8');

function body(marker) {
  const start = src.indexOf(marker);
  assert(start >= 0, `source marker missing: ${marker}`);
  const open = src.indexOf('{', start);
  let depth = 1;
  for (let i = open + 1; i < src.length; i++) {
    if (src[i] === '{') depth++;
    if (src[i] === '}' && --depth === 0) return src.slice(open + 1, i);
  }
  throw new Error(`unterminated body: ${marker}`);
}

const scrollStart = src.indexOf('const BASE_STEP =');
const scrollEnd = src.indexOf('// ================= 触控板手势', scrollStart);
assert(scrollStart >= 0 && scrollEnd > scrollStart, 'scroll helpers must exist');
const scrollHelpers = src.slice(scrollStart, scrollEnd);
const flushBody = body('function flushPadScroll(');
const downBody = body("padArea.addEventListener('pointerdown', (e) => {");
const moveBody = body("padArea.addEventListener('pointermove', (e) => {");
const upBody = body('function padUp(e)');
const cancelBody = src.includes('function cancelPadGesture()')
  ? body('function cancelPadGesture()')
  : body("padArea.addEventListener('pointercancel', () => {");

function makeHarness() {
  const clock = { mono: 0, wall: 1000 };
  const frames = new Map();
  let nextFrame = 1;
  const calls = { clicks: [], moves: [], wheels: [], releases: [] };
  const c = {
    S: { scrollSpeed: 0.5, scrollDir: 1 },
    BTN_LEFT: 1,
    BTN_RIGHT: 4,
    TAP_MAX_MOVE: 12,
    TAP_MAX_MS: 450,
    DBLTAP_MS: 300,
    SPEEDS: [1, 1.5, 2.1, 2.8],
    speedIdx: 0,
    mask: 0,
    dragLock: 0,
    tapDrag: false,
    lastTapAt: 0,
    lastMoveAt: 0,
    virt: { ok: true, x: 30, y: 40 },
    padPanel: { classList: { contains: () => false } },
    padArea: { setPointerCapture() {} },
    padCursor: { style: {} },
    Date: { now: () => clock.wall },
    Math,
    performance: { now: () => clock.mono },
    requestAnimationFrame: (fn) => {
      const id = nextFrame++;
      frames.set(id, fn);
      return id;
    },
    cancelAnimationFrame: (id) => frames.delete(id),
    virtInit() {},
    virtClamp() {},
    placeCursor() {},
    queueMove: () => calls.moves.push('move'),
    edgeUpdate() {},
    click: (button) => calls.clicks.push(button),
    press: (button) => { c.mask |= button; calls.wheels.push(['press', button]); },
    release: (button) => { c.mask &= ~button; calls.releases.push(button); },
    wheelStep: (y, x) => calls.wheels.push([y, x]),
    setClock: (mono, wall = clock.wall) => { clock.mono = mono; clock.wall = wall; },
    runFrame: (time) => {
      const first = frames.entries().next().value;
      assert(first, 'expected a pending animation frame');
      const [id, fn] = first;
      frames.delete(id);
      clock.mono = time;
      fn(time);
    },
    pendingFrames: () => frames.size,
  };
  vm.createContext(c);

  const prelude = `
    const pts = new Map();
    let gesture = null;
    let scrollFrame = 0, scrollDX = 0, scrollDY = 0;
    function flushPadScroll() {${flushBody}}
    function pointerDown(e) {${downBody}}
    function pointerMove(e) {${moveBody}}
    function padUp(e) {${upBody}}
    function cancelPadGesture() {${cancelBody}}
  `;
  vm.runInContext(`${scrollHelpers}\n${prelude}\n
    this.pointerDown = pointerDown;
    this.pointerMove = pointerMove;
    this.padUp = padUp;
    this.cancelPadGesture = cancelPadGesture;
    this.runMomentum = () => startMomentum();
    this.setVelocity = (y, x = 0) => { SCROLL.vel = y; SCROLL.velX = x; };
    this.scrollState = () => ({
      acc: SCROLL.acc, accX: SCROLL.accX, vel: SCROLL.vel, velX: SCROLL.velX,
      lastT: SCROLL.lastT, raf: SCROLL.raf, points: pts.size,
      scrolled: !!(gesture && gesture.scrolled),
      virtX: virt.x, virtY: virt.y,
    });
  `, c);
  return { c, calls, frames, clock };
}

function down(h, id, x, y) {
  h.c.pointerDown({ pointerId: id, clientX: x, clientY: y, preventDefault() {} });
}
function move(h, id, x, y) {
  h.c.pointerMove({ pointerId: id, clientX: x, clientY: y });
}
function up(h, id) {
  h.c.padUp({ pointerId: id });
}

// Both pointers contribute half of their movement. The second pointer is accepted,
// and moving both fingers the same distance produces one center displacement.
{
  const h = makeHarness();
  down(h, 1, 0, 0);
  down(h, 2, 100, 0);
  move(h, 2, 100, -8);
  h.c.runFrame(16);
  assert.strictEqual(h.c.scrollState().acc, 4, 'second pointer contributes half of its movement');
  move(h, 1, 0, -8);
  h.c.runFrame(32);
  assert.strictEqual(h.c.scrollState().acc, 8, 'two equal finger movements are not counted twice');
  assert.strictEqual(h.c.scrollState().scrolled, true);
}

// Once a gesture has had two pointers, lifting one must not turn the remaining
// pointer into a mouse move before the gesture ends.
{
  const h = makeHarness();
  down(h, 11, 0, 0);
  down(h, 12, 100, 0);
  up(h, 11);
  move(h, 12, 120, 30);
  assert.deepStrictEqual(h.calls.moves, []);
  assert.strictEqual(h.c.scrollState().virtX, 30);
  assert.strictEqual(h.c.scrollState().virtY, 40);
}

// Pointer cancellation clears a live scroll without turning it into a click or
// starting momentum.
{
  const h = makeHarness();
  down(h, 21, 0, 0);
  down(h, 22, 100, 0);
  move(h, 22, 100, -20);
  h.c.runFrame(16);
  assert(h.c.scrollState().vel > 0, 'the gesture had accumulated scroll velocity');
  h.c.cancelPadGesture();
  const state = h.c.scrollState();
  assert.deepStrictEqual(h.calls.clicks, []);
  assert.strictEqual(state.points, 0);
  assert.strictEqual(state.acc, 0);
  assert.strictEqual(state.vel, 0);
  assert.strictEqual(h.c.pendingFrames(), 0);
}

// Momentum uses the decayed velocity for each frame's displacement.
{
  const h = makeHarness();
  h.c.setVelocity(1);
  h.c.runMomentum();
  h.c.runFrame(16.7);
  const firstStep = h.c.scrollState().acc;
  h.c.runFrame(33.4);
  const secondStep = h.c.scrollState().acc - firstStep;
  assert(firstStep > 0);
  assert(secondStep > 0 && secondStep < firstStep,
    'momentum displacement should decrease as velocity decays');
}

// A pause longer than 80ms between the last two-finger movement and release
// cancels the glide.
{
  const h = makeHarness();
  down(h, 31, 0, 0);
  down(h, 32, 100, 0);
  move(h, 32, 100, -20);
  h.c.runFrame(16);
  up(h, 31);
  h.c.setClock(116, 1116);
  up(h, 32);
  const state = h.c.scrollState();
  assert.strictEqual(state.raf, 0);
  assert.strictEqual(state.vel, 0);
  assert.strictEqual(state.acc, 0);
  assert.strictEqual(h.c.pendingFrames(), 0);
}

console.log('PASS two-finger averaging, remaining-finger isolation, cancellation, and momentum decay/idle cutoff');
