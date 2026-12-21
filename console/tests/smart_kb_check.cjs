const fs = require('fs');
const vm = require('vm');
const assert = require('assert');
const path = require('path');

const smartKbSrc = fs.readFileSync(path.join(__dirname, '../static/smart_kb.js'), 'utf8')
  .replace(/export\s+function\s+createSmartKeyboardToggle/, 'function createSmartKeyboardToggle');
const vncSrc = fs.readFileSync(path.join(__dirname, '../static/vnc.js'), 'utf8');

function fnSrc(marker, fromIdx = 0) {
  const start = vncSrc.indexOf(marker, fromIdx);
  assert(start >= 0, `source marker missing: ${marker}`);
  const open = vncSrc.indexOf('{', start);
  let depth = 1;
  for (let i = open + 1; i < vncSrc.length; i++) {
    if (vncSrc[i] === '{') depth++;
    if (vncSrc[i] === '}' && --depth === 0) return vncSrc.slice(start, i + 1);
  }
  throw new Error(`unterminated body: ${marker}`);
}

// 1. Unit test createSmartKeyboardToggle directly
{
  const ctx = {};
  vm.runInNewContext(`${smartKbSrc}; this.createSmartKeyboardToggle = createSmartKeyboardToggle;`, ctx);
  const sk = ctx.createSmartKeyboardToggle();

  // Non-text cursor: never opens
  assert.strictEqual(sk.onTap(100, 100, 1000, false, false), 'none');
  assert.strictEqual(sk.onTap(100, 100, 1500, false, false), 'none');

  // Text cursor: 1st tap focuses, 2nd tap same spot opens
  assert.strictEqual(sk.onTap(200, 200, 2000, false, true), 'none');
  assert.strictEqual(sk.onTap(205, 204, 2600, false, true), 'open');

  // While keyboard is open: tapping another spot inside text input keeps it open
  assert.strictEqual(sk.onTap(350, 204, 4000, true, true), 'keep');

  // While keyboard is open: tapping outside text input closes it
  assert.strictEqual(sk.onTap(350, 500, 5000, true, false), 'close');

  // Rapid tapping (< 300ms): 2nd tap stays 'none' (double-click), 3rd tap >= 300ms from 1st tap opens
  sk.reset();
  assert.strictEqual(sk.onTap(200, 200, 6000, false, true), 'none');
  assert.strictEqual(sk.onTap(202, 201, 6180, false, true), 'none');
  assert.strictEqual(sk.onTap(203, 201, 6360, false, true), 'open');

  // Tapping another spot inside a wide input box (> 28px) still opens on 2nd text tap
  sk.reset();
  assert.strictEqual(sk.onTap(120, 200, 7000, false, true), 'none');
  assert.strictEqual(sk.onTap(260, 200, 7500, false, true), 'open');
}

// 2. Integration test with vnc.js handleSmartKbTap + onCursor + pendingKbCloseTimer
{
  let now = 1000;
  let nextTimerId = 1;
  const timers = new Map();
  let kbFocused = false;
  let blurCount = 0;
  let focusCount = 0;
  const kbEl = {
    focus() { kbFocused = true; focusCount++; },
    blur() { kbFocused = false; blurCount++; },
  };
  const ctx = {
    S: { smartKb: true },
    streamMode: true,
    remoteTextCursor: false,
    desktopIme: { detach() {} },
    kbOpen: false,
    kbPinned: false,
    vvKbShown: false,
    composing: false,
    kb: kbEl,
    document: {
      get activeElement() { return kbFocused ? kbEl : null; },
    },
    fsOn: () => false,
    syncKbBtn() {},
    streamCursor: { classList: { toggle() {} } },
    cli: {},
    streamCli: null,
    Date: { now: () => now },
    setTimeout(fn, ms) {
      const id = nextTimerId++;
      timers.set(id, { fn, at: now + ms });
      return id;
    },
    clearTimeout(id) { timers.delete(id); },
  };
  ctx.streamCli = ctx.cli;

  const setKbSrc = fnSrc('function setKb(open, pinned = false)');
  const focusKbNowSrc = fnSrc('function focusKbNow()');
  const cancelSrc = fnSrc('function cancelPendingKbClose()');
  const handleSrc = fnSrc('function handleSmartKbTap(x, y, wasKbOpen)');
  const onCursorSrc = fnSrc('onCursor(isText)');

  vm.runInNewContext(`
    ${smartKbSrc}
    const smartKb = createSmartKeyboardToggle();
    let pendingKbCloseTimer = 0;
    ${setKbSrc}
    ${focusKbNowSrc}
    ${cancelSrc}
    ${handleSrc}
    const hooks = { ${onCursorSrc} };
    this.handleSmartKbTap = handleSmartKbTap;
    this.onCursor = hooks.onCursor;
    this.setKb = setKb;
  `, ctx);

  const flushTimersTo = (t) => {
    now = t;
    for (const [id, item] of [...timers.entries()]) {
      if (item.at <= now) {
        timers.delete(id);
        item.fn();
      }
    }
  };

  // Open keyboard by tapping input twice
  ctx.remoteTextCursor = true;
  ctx.handleSmartKbTap(100, 100, false);
  assert.strictEqual(ctx.kbOpen, false);
  now = 1600;
  ctx.handleSmartKbTap(102, 101, false);
  assert.strictEqual(ctx.kbOpen, true);
  assert.strictEqual(kbFocused, true);

  // Tap elsewhere inside the input box: stays open immediately AND after settle timer
  // When vvKbShown=true (keyboard is actually visible), must NOT blur/refocus (no flicker)
  ctx.vvKbShown = true;
  blurCount = 0;
  focusCount = 0;
  now = 3000;
  ctx.handleSmartKbTap(260, 101, true);
  assert.strictEqual(ctx.kbOpen, true, 'should keep keyboard open immediately on inside-input tap');
  assert.strictEqual(kbFocused, true);
  assert.strictEqual(blurCount, 0, 'must not blur when keyboard is visibly open');
  assert.strictEqual(focusCount, 0);
  flushTimersTo(3500);
  assert.strictEqual(ctx.kbOpen, true, 'should remain open after settle timer when still in input');

  // If OS dismissed keyboard without firing blur (kbOpen=true, activeElement=kb, vvKbShown=false),
  // tapping inside input must blur+focus to pop the keyboard back up
  ctx.vvKbShown = false;
  blurCount = 0;
  focusCount = 0;
  now = 3700;
  ctx.handleSmartKbTap(260, 101, true);
  assert.strictEqual(blurCount, 1, 'must blur stale activeElement before refocusing');
  assert.strictEqual(focusCount, 1, 'must refocus kb to re-open dismissed soft keyboard');
  assert.strictEqual(kbFocused, true);
  flushTimersTo(4200);

  // Arbitrary onCursor(false) without a tap (e.g. app hides cursor while typing) must NOT close kb
  ctx.onCursor(false);
  assert.strictEqual(ctx.kbOpen, true, 'typing-induced cursor hide must not close keyboard');

  // Restore text cursor, then tap OUTSIDE input box:
  // At touchend, remoteTextCursor is still stale (true), then 70ms later server sends onCursor(false)
  ctx.onCursor(true);
  now = 4000;
  ctx.handleSmartKbTap(260, 400, true);
  assert.strictEqual(ctx.kbOpen, true, 'briefly waits for server cursor state');
  now = 4070;
  ctx.onCursor(false);
  assert.strictEqual(ctx.kbOpen, false, 'must close immediately once server reports non-text cursor');
  assert.strictEqual(kbFocused, false);
}

console.log('PASS smart_kb_check: keep open on inside-input tap, close on outside-input tap');
