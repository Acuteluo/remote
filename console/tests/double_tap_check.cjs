const fs = require('fs');
const vm = require('vm');
const assert = require('assert');
const path = require('path');

const src = fs.readFileSync(path.join(__dirname, '../static/vnc.js'), 'utf8');

function body(marker, fromIdx = 0) {
  const start = src.indexOf(marker, fromIdx);
  assert(start >= 0, `source marker missing: ${marker}`);
  const open = src.indexOf('{', start);
  let depth = 1;
  for (let i = open + 1; i < src.length; i++) {
    if (src[i] === '{') depth++;
    if (src[i] === '}' && --depth === 0) return src.slice(open + 1, i);
  }
  throw new Error(`unterminated body: ${marker}`);
}

// 1. Touchpad double-tap: jitter within TAP_MAX_MOVE on 2nd tap must NOT move cursor or drag;
//    moving >= TAP_MAX_MOVE must drag; 3rd tap must not re-enter tapDrag from tap 1.
{
  const scrollStart = src.indexOf('const BASE_STEP =');
  const scrollEnd = src.indexOf('// ================= 触控板手势', scrollStart);
  const scrollHelpers = src.slice(scrollStart, scrollEnd);
  const flushBody = body('function flushPadScroll(');
  const downBody = body("padArea.addEventListener('pointerdown', (e) => {");
  const moveBody = body("padArea.addEventListener('pointermove', (e) => {");
  const upBody = body('function padUp(e)');
  const cancelBody = body('function cancelPadGesture()');

  let wall = 1000, mono = 0;
  const ops = [];
  const c = {
    S: { scrollSpeed: 0.5, scrollDir: 1 },
    BTN_LEFT: 1, BTN_RIGHT: 4,
    TAP_MAX_MOVE: 12, TAP_MAX_MS: 450, DBLTAP_MS: 350,
    SPEEDS: [1, 1.5, 2.1, 2.8], speedIdx: 1,
    mask: 0, dragLock: 0, tapDrag: false, lastTapAt: 0, lastMoveAt: 0,
    virt: { ok: true, x: 100, y: 100 },
    padPanel: { classList: { contains: () => false } },
    padArea: { setPointerCapture() {} },
    Date: { now: () => wall }, Math,
    performance: { now: () => mono },
    requestAnimationFrame: () => 1,
    cancelAnimationFrame() {},
    virtInit() {}, virtClamp() {}, placeCursor() {}, edgeUpdate() {},
    queueMove: () => ops.push(['move', c.virt.x, c.virt.y]),
    click: (b) => ops.push(['click', b, c.virt.x, c.virt.y]),
    press: (b) => { c.mask |= b; ops.push(['press', b, c.virt.x, c.virt.y]); },
    release: (b) => { c.mask &= ~b; ops.push(['release', b, c.virt.x, c.virt.y]); },
    wheelStep() {},
  };
  vm.createContext(c);
  vm.runInContext(`${scrollHelpers}
    const pts = new Map();
    let gesture = null, scrollFrame = 0, scrollDX = 0, scrollDY = 0;
    function flushPadScroll() {${flushBody}}
    function pointerDown(e) {${downBody}}
    function pointerMove(e) {${moveBody}}
    function padUp(e) {${upBody}}
    function cancelPadGesture() {${cancelBody}}
    this.pointerDown = pointerDown;
    this.pointerMove = pointerMove;
    this.padUp = padUp;
  `, c);

  // Tap 1
  c.pointerDown({ pointerId: 1, clientX: 50, clientY: 50, preventDefault() {} });
  wall += 40; mono += 40;
  c.padUp({ pointerId: 1 });
  assert.deepStrictEqual(ops, [['click', 1, 100, 100]]);

  // Tap 2 within DBLTAP_MS with 6px finger jitter (< TAP_MAX_MOVE = 12)
  wall += 180; mono += 180;
  c.pointerDown({ pointerId: 2, clientX: 50, clientY: 50, preventDefault() {} });
  assert.strictEqual(c.tapDrag, true);
  wall += 20; mono += 20;
  c.pointerMove({ pointerId: 2, clientX: 53, clientY: 53 }); // Manhattan = 6 < 12
  wall += 20; mono += 20;
  c.padUp({ pointerId: 2 });

  assert.deepStrictEqual(ops, [
    ['click', 1, 100, 100],
    ['press', 1, 100, 100],
    ['release', 1, 100, 100],
  ], 'jitter during 2nd tap must not send move events while BTN_LEFT is held');
  assert.strictEqual(c.virt.x, 100);
  assert.strictEqual(c.virt.y, 100);
  assert.strictEqual(c.lastTapAt, 0, 'double-tap completion clears lastTapAt');

  // Tap 3 immediately after must be a normal single tap, not tapDrag
  wall += 80; mono += 80;
  c.pointerDown({ pointerId: 3, clientX: 50, clientY: 50, preventDefault() {} });
  assert.strictEqual(c.tapDrag, false);
  wall += 30; mono += 30;
  c.padUp({ pointerId: 3 });
  assert.strictEqual(ops.at(-1)[0], 'click');

  // Double-tap-and-drag: moving >= TAP_MAX_MOVE after 2nd tap down starts dragging
  ops.length = 0;
  wall += 150; mono += 150;
  c.pointerDown({ pointerId: 4, clientX: 50, clientY: 50, preventDefault() {} });
  assert.strictEqual(c.tapDrag, true);
  wall += 20; mono += 20;
  c.pointerMove({ pointerId: 4, clientX: 65, clientY: 50 }); // Manhattan = 15 >= 12
  wall += 20; mono += 20;
  c.padUp({ pointerId: 4 });
  assert.strictEqual(ops[0][0], 'press');
  assert.strictEqual(ops[1][0], 'move', 'moving past TAP_MAX_MOVE drags normally');
  assert.strictEqual(ops[2][0], 'release');
}

// 2. Fullscreen direct touch (fsTouch): 2nd tap within 24px and 400ms snaps to 1st tap's remote pt
{
  const fsMarker = "if ($('vnc-fs-tap')) {\n  const tapEl = $('vnc-fs-tap');";
  const fsBlockStart = src.indexOf(fsMarker);
  assert(fsBlockStart >= 0);
  const fsBlock = body(fsMarker, fsBlockStart);

  let wall = 2000;
  const listeners = {};
  const ops = [];
  const tapEl = {
    addEventListener(type, fn) { listeners[type] = fn; },
    getBoundingClientRect: () => ({ left: 0, top: 0, width: 400, height: 800 }),
  };
  const c = {
    S: { fsTouch: true, scrollDir: 1, smartKb: false },
    BTN_LEFT: 1, BTN_RIGHT: 4,
    Date: { now: () => wall }, Math,
    $: (id) => (id === 'vnc-fs-tap' ? tapEl : null),
    fsOn: () => true,
    fsHideUi() {},
    fsFlushMove() {},
    fsQueueMove: (pt) => ops.push(['fsQueueMove', pt.fx, pt.fy]),
    fsClientToRemote: (x, y) => ({ fx: x / 400, fy: y / 800 }),
    fsSendMove: (pt) => ops.push(['move', pt.fx, pt.fy]),
    fsSendClick: (b, pt) => ops.push(['click', b, pt.fx, pt.fy]),
    fsSendButton: (b, down, pt) => ops.push(['btn', b, down, pt.fx, pt.fy]),
    fsRipple() {},
    setTimeout: () => 1,
    clearTimeout() {},
  };
  vm.createContext(c);
  vm.runInContext(fsBlock, c);

  // Tap 1 at (100, 200) -> fx=0.25, fy=0.25
  listeners.touchstart({ touches: [{ clientX: 100, clientY: 200 }], preventDefault() {} });
  wall += 40;
  listeners.touchend({ touches: [] });

  // Tap 2 180ms later at (108, 206) -> distance 10px (< 24px): must snap to (0.25, 0.25)
  wall += 180;
  listeners.touchstart({ touches: [{ clientX: 108, clientY: 206 }], preventDefault() {} });
  wall += 40;
  listeners.touchend({ touches: [] });

  assert.deepStrictEqual(ops, [
    ['move', 0.25, 0.25],
    ['click', 1, 0.25, 0.25],
    ['move', 0.25, 0.25],
    ['click', 1, 0.25, 0.25],
  ], '2nd tap near 1st tap must snap to exact same remote coordinates');

  // Tap 3 180ms later at (108, 206) -> after double-tap completed, must NOT snap to Tap 1
  ops.length = 0;
  wall += 180;
  listeners.touchstart({ touches: [{ clientX: 108, clientY: 206 }], preventDefault() {} });
  wall += 40;
  listeners.touchend({ touches: [] });
  assert.deepStrictEqual(ops, [
    ['move', 108 / 400, 206 / 800],
    ['click', 1, 108 / 400, 206 / 800],
  ], '3rd tap uses its own coordinates after double-tap completes');
}

console.log('PASS double_tap_check: touchpad deadzone, tapDrag reset, and fsTouch coordinate snap');
