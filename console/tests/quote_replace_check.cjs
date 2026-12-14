const fs = require('fs');
const vm = require('vm');
const path = require('path');
const assert = require('assert');

// 验证手机输入法自动配对 “” / () 把光标放进引号中间后继续打字时的原子退格+写入流程:
// 1. 先输入 “” -> 发 { text: "“”" }
// 2. 光标在中间接着输入 "你好" -> kb.value 变成 "“你好”"
//    -> 必须走单次原子 /api/type { backspaces: 1, text: "你好”" }, 不得拆成 WS 退格 + HTTP 粘贴竞态!
// 3. 接着继续输入 "世界" -> kb.value 变成 "“你好世界”"
//    -> 必须发 { backspaces: 1, text: "世界”" }
// 4. 远端文本按顺序模拟应用后, 最终结果精确等于 "“你好世界”"!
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

(async () => {
  const sent = [];
  let remoteDoc = '';
  const pending = [];

  const ctx = {
    kb: { value: '' },
    kbLast: '',
    typeBuf: [],
    typeBusy: false,
    typeTimer: 0,
    selfClipUntil: 0,
    S: { typeMode: 'auto', typeBatch: 80 },
    MODS: [],
    modsActive: {},
    SPECIAL: { backspace: [0xff08, 'BackSpace'] },
    rfb: { sendKey() { throw new Error('不应走 WebSocket 退格!'); } },
    connected: true,
    canSend: () => true,
    clearMods() {},
    releaseHold() {},
    clearInputAlert() {},
    showTypeErr(msg) { throw new Error('unexpected type error: ' + msg); },
    AbortController,
    setTimeout(fn) { pending.push(fn); return pending.length; },
    clearTimeout() {},
    Date,
    fetch(_url, args) {
      const body = JSON.parse(args.body);
      sent.push(body);
      // 按服务端原子顺序模拟远端文本变化: 先退格再写入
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
  const code = [
    'cleanText', 'flushType', 'queueType', 'queueReplace', 'sendText', 'kbSync',
  ].map(extractFn).join('\n');
  vm.runInContext(code, ctx);

  async function drainTimers() {
    while (pending.length) {
      const fn = pending.shift();
      fn();
      await new Promise(setImmediate);
      await new Promise(setImmediate);
    }
  }

  // 步骤 1: 手机输入法点 “” 自动配对
  ctx.kb.value = '“”';
  ctx.kbSync();
  await drainTimers();
  assert.strictEqual(remoteDoc, '“”');
  assert.strictEqual(sent.length, 1);
  assert.strictEqual(sent[0].backspaces, undefined);

  // 步骤 2: 输入法光标自动在 “|” 中间, 用户输入 "你好"
  ctx.kb.value = '“你好”';
  ctx.kbSync();
  await drainTimers();
  assert.strictEqual(remoteDoc, '“你好”');
  assert.strictEqual(sent.length, 2);
  assert.strictEqual(sent[1].backspaces, 1);
  assert.strictEqual(sent[1].text, '你好”');

  // 步骤 3: 继续在引号内输入 "世界"
  ctx.kb.value = '“你好世界”';
  ctx.kbSync();
  await drainTimers();
  assert.strictEqual(remoteDoc, '“你好世界”');
  assert.strictEqual(sent.length, 3);
  assert.strictEqual(sent[2].backspaces, 1);
  assert.strictEqual(sent[2].text, '世界”');

  // 步骤 4: 英文自动纠错 recovr -> recover
  ctx.kb.value = '';
  ctx.kbLast = '';
  remoteDoc = '';
  ctx.kb.value = 'recovr';
  ctx.kbSync();
  await drainTimers();
  assert.strictEqual(remoteDoc, 'recovr');
  ctx.kb.value = 'recover';
  ctx.kbSync();
  await drainTimers();
  assert.strictEqual(remoteDoc, 'recover');

  console.log('PASS: paired quotes “” and autocorrect use atomic /api/type backspaces+text');
})().catch((e) => {
  console.error(e);
  process.exit(1);
});
