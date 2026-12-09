// 验证蓝牙键盘快捷键、iPadOS Option+字母还原、以及底边 Dock 吸附逻辑
'use strict';
const assert = require('assert');
const fs = require('fs');
const path = require('path');

(async () => {
  const hwMod = await import('file://' + path.resolve(__dirname, '../static/hw_keyboard.js'));
  const { keysymForKey, dispatchShortcutKey } = hwMod;

  // 1) 普通键 + 特殊键 + iPadOS Option+字母(e.key === 'Dead' 时靠 e.code 还原)
  assert.deepStrictEqual(keysymForKey('Enter'), [0xff0d, 'Enter']);
  assert.deepStrictEqual(keysymForKey('a'), [0x61, 'KeyA']);
  assert.deepStrictEqual(keysymForKey('Dead', 'KeyC'), [0x63, 'KeyC']);
  assert.deepStrictEqual(keysymForKey('Dead', 'Digit1'), [0x31, 'Digit1']);

  // 2) dispatchShortcutKey: Ctrl+C, Alt+Tab, Shift+ArrowLeft, F5
  const sent = [];
  const sendKey = (ks, code, down) => sent.push([ks, code, down]);
  let prevented = false;
  const okCtrlC = dispatchShortcutKey(
    { key: 'c', code: 'KeyC', ctrlKey: true, altKey: false, shiftKey: false, metaKey: false,
      preventDefault() { prevented = true; } },
    sendKey
  );
  assert.strictEqual(okCtrlC, true);
  assert.strictEqual(prevented, true);
  assert.deepStrictEqual(sent, [
    [0xffe3, 'ControlLeft', true],
    [0x63, 'KeyC', true],
    [0x63, 'KeyC', false],
    [0xffe3, 'ControlLeft', false],
  ]);

  // 普通无修饰字母不应被 dispatchShortcutKey 拦截(交给 #vnc-kb 正常输入法流程)
  sent.length = 0;
  const plainA = dispatchShortcutKey(
    { key: 'a', code: 'KeyA', ctrlKey: false, altKey: false, shiftKey: false, metaKey: false },
    sendKey
  );
  assert.strictEqual(plainA, false);
  assert.strictEqual(sent.length, 0);

  // Shift+Enter 与 F5 应被拦截转发
  assert.strictEqual(
    dispatchShortcutKey({ key: 'Enter', shiftKey: true, preventDefault() {} }, sendKey),
    true
  );
  assert.strictEqual(
    dispatchShortcutKey({ key: 'F5', preventDefault() {} }, sendKey),
    true
  );

  // 3) 校验 vnc.js 已包含 kbPinned、蓝牙鼠标双层绑定与底边 Dock 吸附
  const vncSrc = fs.readFileSync(path.resolve(__dirname, '../static/vnc.js'), 'utf8');
  assert(vncSrc.includes('let kbPinned = false;'), 'missing kbPinned state');
  assert(vncSrc.includes('dispatchShortcutKey('), 'missing kb keydown shortcut forwarding');
  assert(vncSrc.includes('bindMouseSurface($(\'screen\'), false)'), 'missing normal screen mouse binding');
  assert(vncSrc.includes('bindMouseSurface($(\'vnc-fs-tap\'), true)'), 'missing fullscreen mouse binding');
  assert(vncSrc.includes('mouseBottomLatch'), 'missing bottom-edge Dock latch for mouse');

  console.log('PASS bt_input_check: Bluetooth shortcuts, iPad Option+key, kbPinned, and mouse Dock latch');
})().catch((e) => {
  console.error(e);
  process.exit(1);
});
