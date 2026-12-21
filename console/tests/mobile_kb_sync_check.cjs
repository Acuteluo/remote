const fs = require('fs');
const vm = require('vm');
const path = require('path');
const assert = require('assert');

// 验证手机软键盘输入同步修复:
//   1. 输入法替换词时先清空 kb.value 再写入新词, 绝不丢失退格导致 tailscscale
//   2. 输入法提交后真正清空 kb.value(超过 24ms), 不误发退格
//   3. deleteContentBackward 删到空串时补发退格
//   4. input 事件拦截 e.isComposing / insertCompositionText 中间态
//   5. 词内 Backspace 交由 textarea 自然删字 + input 差分, 不破坏输入法缓冲
//   6. 词尾空格后自动归零 kb.value / kbLast, 避免长历史上下文污染后续单词
const src = fs.readFileSync(path.join(__dirname, '../static/vnc.js'), 'utf8');

function extractFn(name) {
  const start = src.indexOf('function ' + name + '(');
  assert(start >= 0, 'missing function ' + name);
  const brace = src.indexOf('{', start);
  let depth = 1, end = brace + 1;
  for (; depth; end++) {
    if (src[end] === '{') depth++;
    if (src[end] === '}') depth--;
  }
  return src.slice(start, end);
}

function extractBlock(markerStart, markerEnd) {
  const s = src.indexOf(markerStart);
  assert(s >= 0, 'missing markerStart: ' + markerStart);
  const e = src.indexOf(markerEnd, s);
  assert(e >= 0, 'missing markerEnd: ' + markerEnd);
  return src.slice(s, e);
}

(async () => {
  const sent = [];
  const specialSent = [];
  let remoteDoc = '';
  let nextTimerId = 1;
  const timers = new Map();
  const listeners = {};

  const kb = {
    value: '',
    selectionStart: 0,
    selectionEnd: 0,
    addEventListener(type, fn) {
      (listeners[type] = listeners[type] || []).push(fn);
    },
  };

  const ctx = {
    kb,
    desktopIme: { enabled: false, active: false },
    composing: false,
    kbLast: '',
    compGuardTimer: 0,
    emptyResetTimer: 0,
    typeBuf: [],
    typeBusy: false,
    typeTimer: 0,
    selfClipUntil: 0,
    S: { typeMode: 'auto', typeBatch: 80 },
    MODS: [],
    modsActive: {},
    SPECIAL: { backspace: [0xff08, 'BackSpace'], enter: [0xff0d, 'Enter'] },
    rfb: { sendKey() {} },
    connected: true,
    canSend: () => true,
    clearMods() {},
    releaseHold() {},
    clearInputAlert() {},
    showTypeErr(msg) { throw new Error('unexpected type error: ' + msg); },
    sendSpecial(name) { specialSent.push(name); },
    dispatchShortcutKey() { return false; },
    sendOrderedKeys() {},
    fsOn: () => false,
    performance: { now: () => 0 },
    AbortController,
    setTimeout(fn, ms) {
      const id = nextTimerId++;
      timers.set(id, { fn, ms });
      return id;
    },
    clearTimeout(id) {
      timers.delete(id);
    },
    Date,
    fetch(_url, args) {
      const body = JSON.parse(args.body);
      sent.push(body);
      const bs = body.backspaces || 0;
      if (bs > 0) {
        const arr = Array.from(remoteDoc);
        arr.splice(Math.max(0, arr.length - bs), bs);
        remoteDoc = arr.join('');
      }
      remoteDoc += body.text || '';
      return Promise.resolve({ status: 200, json: async () => ({ ok: true }) });
    },
  };

  vm.createContext(ctx);
  const fns = ['cleanText', 'flushType', 'queueType', 'queueReplace', 'sendText']
    .map(extractFn).join('\n');
  const syncAndListeners = extractBlock(
    'const DELETE_INPUT_TYPES = new Set([',
    '// 严格保序发送按键/快捷键序列:',
  );
  vm.runInContext(fns + '\n' + syncAndListeners, ctx);

  async function flushAllTimers() {
    while (timers.size) {
      const [id, entry] = timers.entries().next().value;
      timers.delete(id);
      entry.fn();
      await new Promise(setImmediate);
      await new Promise(setImmediate);
    }
  }

  function setKbVal(v) {
    kb.value = v;
    kb.selectionStart = v.length;
    kb.selectionEnd = v.length;
  }

  function emit(type, ev = {}) {
    for (const fn of (listeners[type] || [])) fn(ev);
  }

  function resetAll() {
    timers.clear();
    sent.length = 0;
    specialSent.length = 0;
    remoteDoc = '';
    setKbVal('');
    ctx.kbLast = '';
    ctx.composing = false;
    ctx.emptyResetTimer = 0;
  }

  // 1) 输入法替换词时先清空 kb.value 再立刻写入新词 -> 不得变成 tailscscale
  resetAll();
  setKbVal('tailsc');
  emit('input', { inputType: 'insertText' });
  await flushAllTimers();
  assert.strictEqual(remoteDoc, 'tailsc');

  // 模拟输入法先清空再写入 tailscale (同一帧/24ms 内)
  setKbVal('');
  emit('input', { inputType: 'insertReplacementText' });
  setKbVal('tailscale');
  emit('input', { inputType: 'insertReplacementText' });
  await flushAllTimers();
  assert.strictEqual(remoteDoc, 'tailscale', '先清空再替换不应变成 tailscscale');

  // 2) 输入法提交后真正清空 kb.value (>24ms 无新输入) -> 不应向远端发退格
  resetAll();
  setKbVal('hello');
  emit('input', { inputType: 'insertText' });
  await flushAllTimers();
  assert.strictEqual(remoteDoc, 'hello');

  setKbVal('');
  emit('input', { inputType: 'insertText' });
  await flushAllTimers(); // 24ms emptyResetTimer 触发, 仅重置 kbLast
  assert.strictEqual(remoteDoc, 'hello');
  setKbVal('world');
  emit('input', { inputType: 'insertText' });
  await flushAllTimers();
  assert.strictEqual(remoteDoc, 'helloworld');

  // 3) deleteContentBackward 删到空串 -> 必须补发退格
  resetAll();
  setKbVal('a');
  emit('input', { inputType: 'insertText' });
  await flushAllTimers();
  assert.strictEqual(remoteDoc, 'a');

  setKbVal('');
  emit('input', { inputType: 'deleteContentBackward' });
  await flushAllTimers();
  assert.strictEqual(remoteDoc, '');

  // 4) e.isComposing / insertCompositionText 拦截中间态
  resetAll();
  setKbVal('tai');
  emit('input', { isComposing: true, inputType: 'insertCompositionText' });
  await flushAllTimers();
  assert.strictEqual(remoteDoc, '');
  setKbVal('tailscale');
  emit('compositionend', {});
  await flushAllTimers();
  assert.strictEqual(remoteDoc, 'tailscale');

  // 5) 词内 Backspace 走自然删字 + input 差分, 不清空 kb.value
  resetAll();
  setKbVal('tailsc');
  emit('input', { inputType: 'insertText' });
  await flushAllTimers();
  assert.strictEqual(remoteDoc, 'tailsc');

  let prevented = false;
  emit('keydown', { key: 'Backspace', preventDefault() { prevented = true; } });
  assert.strictEqual(prevented, false, '有未清理内容时 Backspace 不应被 preventDefault');
  assert.strictEqual(kb.value, 'tailsc');
  assert.strictEqual(specialSent.length, 0);

  setKbVal('tails');
  emit('input', { inputType: 'deleteContentBackward' });
  setKbVal('tailscale');
  emit('input', { inputType: 'insertText' });
  await flushAllTimers();
  assert.strictEqual(remoteDoc, 'tailscale');

  // 空框时 Backspace 才走 sendSpecial('backspace')
  resetAll();
  let emptyPrevented = false;
  emit('keydown', { key: 'Backspace', preventDefault() { emptyPrevented = true; } });
  assert.strictEqual(emptyPrevented, true);
  assert.deepStrictEqual(specialSent, ['backspace']);

  // 6) 词尾空格后自动归零 kb.value / kbLast
  resetAll();
  setKbVal('tailscale ');
  emit('input', { inputType: 'insertText' });
  await flushAllTimers();
  assert.strictEqual(remoteDoc, 'tailscale ');
  assert.strictEqual(kb.value, '');
  assert.strictEqual(ctx.kbLast, '');
  setKbVal('up');
  emit('input', { inputType: 'insertText' });
  await flushAllTimers();
  assert.strictEqual(remoteDoc, 'tailscale up');

  console.log('PASS: mobile keyboard sync handles replacement, backspace, composing guard, and space reset');
})().catch((e) => {
  console.error(e);
  process.exit(1);
});
