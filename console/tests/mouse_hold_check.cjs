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

const timers = new Map();
let nextTimer = 1;
const events = [];
const attrs = {};
function control(text = '') {
  return {
    textContent: text,
    classList: {
      toggle(_name, on) { this.on = on; },
      remove() {}, add() {},
    },
    setAttribute(name, value) { attrs[name] = value; },
    get offsetWidth() { return 1; },
  };
}
const elements = {
  'pad-drag': control(), 'pad-l': control('左键'), 'pad-r': control('右键'),
  'pad-mode-toast': control(),
};
const c = {
  BTN_LEFT: 1, BTN_RIGHT: 4, DBLTAP_MS: 300,
  dragLock: 0, dragButton: 1, dragClickTimer: 0, padButtonPress: null,
  mask: 0, tapDrag: false, lastTapAt: 123, Map,
  $: (id) => elements[id], ready: () => true,
  sendPointer: (mask) => events.push(mask),
  setTimeout: (fn, delay) => { const id = nextTimer++; timers.set(id, { fn, delay }); return id; },
  clearTimeout: (id) => timers.delete(id),
  cancelPadGesture() {},
};
vm.createContext(c);
for (const [name, params] of [
  ['press', 'b'], ['release', 'b'], ['click', 'b'], ['syncDragLockUI', ''],
  ['resetDragLock', 'sendRelease'], ['cancelPadButtonHold', 'pointerId = null'],
  ['beginPadButtonHold', 'button, pointerId'], ['endPadButtonHold', 'pointerId, canceled = false'],
  ['showPadToast', 'msg'],
]) {
  vm.runInContext(`function ${name}(${params}) {${body(`function ${name}(`)}}`, c);
}

function fire(id) {
  const timer = timers.get(id);
  assert(timer, 'expected a live hold timer');
  timers.delete(id);
  timer.fn();
}

c.syncDragLockUI();
c.beginPadButtonHold(c.BTN_LEFT, 1);
let timerId = c.padButtonPress.timer;
assert.strictEqual(timers.get(timerId).delay, 500);
assert.deepStrictEqual(events, [], 'short press does not click on pointerdown');
c.endPadButtonHold(1, false);
assert.strictEqual(timers.size, 0);
assert.deepStrictEqual(events, [1, 0], 'short pointerup sends one ordinary click');
assert.strictEqual(elements['pad-mode-toast'].textContent, '', 'ordinary click shows no banner');

c.beginPadButtonHold(c.BTN_RIGHT, 2);
timerId = c.padButtonPress.timer;
fire(timerId);
assert.strictEqual(c.dragButton, c.BTN_RIGHT, 'long hold selects the matching drag mode');
assert.strictEqual(c.dragLock, c.BTN_RIGHT);
assert.strictEqual(c.mask, c.BTN_RIGHT);
assert.strictEqual(elements['pad-drag'].textContent, '按住右键');
assert.strictEqual(elements['pad-drag'].classList.on, true);
assert.strictEqual(elements['pad-r'].textContent, '按住右键');
assert.strictEqual(elements['pad-r'].classList.on, true);
assert.strictEqual(elements['pad-mode-toast'].textContent, '已按住右键');
const afterLongHold = events.slice();
c.endPadButtonHold(2, false);
assert.deepStrictEqual(events, afterLongHold, 'pointerup after long hold neither clicks nor releases');
assert.strictEqual(c.dragLock, c.BTN_RIGHT);

c.beginPadButtonHold(c.BTN_RIGHT, 3);
timerId = c.padButtonPress.timer;
fire(timerId);
assert.deepStrictEqual(events, afterLongHold, 'holding the already locked key sends no duplicate press/release');
c.endPadButtonHold(3, false);
assert.deepStrictEqual(events, afterLongHold);

c.beginPadButtonHold(c.BTN_RIGHT, 4);
c.endPadButtonHold(4, false);
assert.strictEqual(c.dragLock, 0, 'short press on the locked key releases it');
assert.strictEqual(c.mask, 0);
assert.strictEqual(elements['pad-r'].textContent, '右键');
assert.strictEqual(elements['pad-r'].classList.on, false);
assert.strictEqual(elements['pad-mode-toast'].textContent, '已松开右键');
assert.strictEqual(events.at(-1), 0);

c.beginPadButtonHold(c.BTN_LEFT, 5);
timerId = c.padButtonPress.timer;
c.endPadButtonHold(5, true);
assert.strictEqual(timers.size, 0, 'pointercancel clears a not-yet-fired timer');
assert.deepStrictEqual(events, [1, 0, 4, 0], 'cancel does not synthesize a click');
assert.strictEqual(c.dragLock, 0);

c.beginPadButtonHold(c.BTN_LEFT, 6);
timerId = c.padButtonPress.timer;
c.resetDragLock(false);
assert(!timers.has(timerId), 'reset clears a pending hold timer on reconnect');
assert.strictEqual(c.padButtonPress, null);
assert.deepStrictEqual(events, [1, 0, 4, 0]);

console.log('PASS pad button short click, 0.5s lock, release, same-key hold, and timer cancellation');
