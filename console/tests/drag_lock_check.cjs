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
const canceled = [];
let nextTimer = 1;
const events = [];
function makeButton(textContent = '') {
  const el = {
    textContent,
    attributes: {},
    setAttribute(name, value) { el.attributes[name] = value; },
  };
  el.classList = { toggle(_name, on) { el.on = on; } };
  return el;
}
const button = makeButton();
const leftPad = makeButton('左键');
const rightPad = makeButton('右键');
const toast = {
  textContent: '',
  classList: { remove() {}, add() {} },
  get offsetWidth() { return 1; },
};
const c = {
  BTN_LEFT: 1,
  BTN_RIGHT: 4,
  DBLTAP_MS: 300,
  mask: 0,
  dragLock: 0,
  dragButton: 1,
  dragClickTimer: 0,
  tapDrag: false,
  lastTapAt: 123,
  Map,
  $: (id) => ({ 'pad-drag': button, 'pad-l': leftPad, 'pad-r': rightPad,
    'pad-mode-toast': toast }[id]),
  ready: () => true,
  sendPointer: (mask) => events.push(mask),
  setTimeout: (fn, delay) => {
    const id = nextTimer++;
    timers.set(id, { fn, delay });
    return id;
  },
  clearTimeout: (id) => {
    canceled.push(id);
    timers.delete(id);
  },
  cancelPadGesture: () => {},
  cancelPadButtonHold: () => {},
};
vm.createContext(c);

for (const [name, params] of [
  ['press', 'b'], ['release', 'b'], ['click', 'b'], ['syncDragLockUI', ''],
  ['resetDragLock', 'sendRelease'], ['toggleDragLock', ''], ['switchDragButton', ''],
  ['showPadToast', 'msg'],
]) {
  vm.runInContext(`function ${name}(${params}) {${body(`function ${name}(`)}}`, c);
}
vm.runInContext(`function handleDragClick() {${body("$('pad-drag').addEventListener('click', () => {")}}`, c);

function runNextTimer() {
  const [id, timer] = timers.entries().next().value || [];
  assert(timer, 'expected a pending single-click timer');
  timers.delete(id);
  timer.fn();
}

c.syncDragLockUI();
assert.strictEqual(button.textContent, '按住左键', 'left button is the default mode');
assert.strictEqual(button.on, false);
assert.strictEqual(leftPad.textContent, '左键');
assert.strictEqual(rightPad.textContent, '右键');

c.handleDragClick();
assert.strictEqual(c.mask, 0, 'single click waits for the double-click window');
assert.strictEqual(timers.size, 1);
runNextTimer();
assert.strictEqual(c.dragLock, c.BTN_LEFT);
assert.strictEqual(c.mask, c.BTN_LEFT);
assert.strictEqual(button.textContent, '按住左键');
assert.strictEqual(button.attributes['aria-pressed'], 'true');
assert.strictEqual(leftPad.textContent, '按住左键');
assert.strictEqual(leftPad.on, true);

c.handleDragClick();
runNextTimer();
assert.strictEqual(c.dragLock, 0, 'second single click releases the selected button');
assert.strictEqual(c.mask, 0);
assert.strictEqual(button.textContent, '按住左键', 'release changes the highlight, not the mode label');
assert.strictEqual(button.on, false);
assert.strictEqual(leftPad.textContent, '左键');
assert.strictEqual(leftPad.on, false);

c.handleDragClick();
const pendingDoubleClick = c.dragClickTimer;
c.handleDragClick();
assert(canceled.includes(pendingDoubleClick), 'double click cancels the pending single-click action');
assert.strictEqual(c.dragButton, c.BTN_RIGHT);
assert.strictEqual(c.dragLock, 0, 'switching mode never leaves a button held');
assert.strictEqual(c.mask, 0);
assert.strictEqual(button.textContent, '按住右键');
assert.strictEqual(button.on, false);
assert.strictEqual(toast.textContent, '右键模式：单击按住 / 松开');
assert.strictEqual(timers.size, 0);

c.handleDragClick();
runNextTimer();
assert.strictEqual(c.dragLock, c.BTN_RIGHT, 'single click holds the newly selected right button');
assert.strictEqual(c.mask, c.BTN_RIGHT);
const beforeHeldClick = events.slice();
c.click(c.BTN_RIGHT);
assert.deepStrictEqual(events, beforeHeldClick, 'clicking the held button does not release it');
c.click(c.BTN_LEFT);
assert.deepStrictEqual(events.slice(-2), [c.BTN_RIGHT | c.BTN_LEFT, c.BTN_RIGHT]);

c.handleDragClick();
c.handleDragClick();
assert.strictEqual(c.dragButton, c.BTN_LEFT, 'double click switches back to left mode');
assert.strictEqual(c.dragLock, 0);
assert.strictEqual(c.mask, 0);
assert.strictEqual(events.at(-1), 0, 'switching modes releases an active lock');

c.handleDragClick();
const pendingReset = c.dragClickTimer;
c.mask = c.BTN_LEFT;
c.dragLock = c.BTN_LEFT;
c.resetDragLock(true);
assert(canceled.includes(pendingReset), 'disconnect reset cancels a pending click timer');
assert.strictEqual(c.dragClickTimer, 0);
assert.strictEqual(c.dragLock, 0);
assert.strictEqual(c.mask, 0);
assert.strictEqual(button.on, false);
assert.strictEqual(timers.size, 0, 'reset prevents delayed input after disconnect');

console.log('PASS drag lock single click, double-click mode switch, held-button clicks, and reset timer cleanup');
