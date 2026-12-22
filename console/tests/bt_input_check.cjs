// 验证蓝牙键盘快捷键、iPadOS Option+字母还原、以及底边 Dock 吸附逻辑
'use strict';
const assert = require('assert');
const fs = require('fs');
const path = require('path');

(async () => {
  const hwMod = await import('file://' + path.resolve(__dirname, '../static/hw_keyboard.js'));
  const { keysymForKey, dispatchShortcutKey, isEditableTarget, attachHardwareKeyboard } = hwMod;

  // 1) 普通键 + 特殊键 + iPadOS Option+字母(Dead 或 ç/å 等特殊字符) + 中文输入法 Process/标点按 e.code 还原
  assert.deepStrictEqual(keysymForKey('Enter'), [0xff0d, 'Enter']);
  assert.deepStrictEqual(keysymForKey('a'), [0x61, 'KeyA']);
  assert.deepStrictEqual(keysymForKey('Dead', 'KeyC'), [0x63, 'KeyC']);
  assert.deepStrictEqual(keysymForKey('Dead', 'Digit1'), [0x31, 'Digit1']);
  assert.deepStrictEqual(keysymForKey('ç', 'KeyC'), [0x63, 'KeyC']);
  assert.deepStrictEqual(keysymForKey('Process', 'KeyV'), [0x76, 'KeyV']);
  assert.deepStrictEqual(keysymForKey('、', 'Slash'), [0x2f, 'Slash']);
  assert.deepStrictEqual(keysymForKey('Process', 'Space'), [0x20, 'Space']);
  assert.deepStrictEqual(keysymForKey('+', 'NumpadAdd'), [0x2b, 'NumpadAdd']);
  assert.deepStrictEqual(keysymForKey('0', 'Numpad0'), [0x30, 'Numpad0']);
  assert.deepStrictEqual(keysymForKey('Enter', 'NumpadEnter'), [0xff0d, 'Enter']);
  assert.deepStrictEqual(keysymForKey('\u0003', ''), [0x63, 'KeyC']);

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

  // Option+C (iPadOS/macOS e.key='ç') 与中文输入法下的 Ctrl+V (e.key='Process', keyCode=229) 也应转发
  sent.length = 0;
  assert.strictEqual(
    dispatchShortcutKey({ key: 'ç', code: 'KeyC', altKey: true, preventDefault() {} }, sendKey),
    true
  );
  assert.deepStrictEqual(sent, [
    [0xffe9, 'AltLeft', true],
    [0x63, 'KeyC', true],
    [0x63, 'KeyC', false],
    [0xffe9, 'AltLeft', false],
  ]);

  sent.length = 0;
  assert.strictEqual(
    dispatchShortcutKey({ key: 'Process', code: 'KeyV', keyCode: 229, ctrlKey: true, preventDefault() {} }, sendKey),
    true
  );
  assert.deepStrictEqual(sent, [
    [0xffe3, 'ControlLeft', true],
    [0x76, 'KeyV', true],
    [0x76, 'KeyV', false],
    [0xffe3, 'ControlLeft', false],
  ]);

  // 3) 校验 vnc.js 已包含 kbPinned、iPad 全屏开键盘不退出保护、全屏键盘锁、保序快捷键队列、绘制鼠标开关、蓝牙鼠标双层绑定与底边 Dock 吸附
  const vncSrc = fs.readFileSync(path.resolve(__dirname, '../static/vnc.js'), 'utf8');
  assert(vncSrc.includes('let kbPinned = false;'), 'missing kbPinned state');
  assert(vncSrc.includes('fsKbGuardUntil'), 'missing iPad fullscreen keyboard guard');
  assert(vncSrc.includes('fsLockKeyboard'), 'missing fullscreen navigator.keyboard.lock');
  assert(vncSrc.includes('function sendOrderedKeys('), 'missing ordered key queue');
  assert(vncSrc.includes('clearActiveMods'), 'missing modifier cleanup on blur');
  assert(vncSrc.includes('drawCursor: true'), 'missing drawCursor default setting');
  assert(vncSrc.includes('drawCursorManual: false'), 'missing drawCursorManual default setting');
  assert(vncSrc.includes('syncAutoDrawCursor'), 'missing syncAutoDrawCursor auto detection');
  assert(vncSrc.includes('(any-pointer: fine)'), 'missing any-pointer fine media query');
  assert(vncSrc.includes('applyDrawCursor'), 'missing applyDrawCursor handler');
  assert(vncSrc.includes('dispatchShortcutKey('), 'missing kb keydown shortcut forwarding');
  assert(vncSrc.includes('bindMouseSurface($(\'screen\'), false)'), 'missing normal screen mouse binding');
  assert(vncSrc.includes('bindMouseSurface($(\'vnc-fs-tap\'), true)'), 'missing fullscreen mouse binding');
  assert(vncSrc.includes('mouseBottomLatch'), 'missing bottom-edge Dock latch for mouse');

  const vncHtml = fs.readFileSync(path.resolve(__dirname, '../templates/vnc.html'), 'utf8');
  assert(vncHtml.includes('id="set-draw-cursor"'), 'missing draw cursor toggle in vnc.html');
  assert(vncHtml.includes('body.no-client-cursor #screen canvas'), 'missing VNC fallback cursor visibility rule');

  // 4) isEditableTarget 忽略非文本控件(checkbox/range)及隐藏面板内残留焦点元素
  assert.strictEqual(isEditableTarget({ tagName: 'INPUT', type: 'checkbox' }), false);
  assert.strictEqual(isEditableTarget({ tagName: 'INPUT', type: 'range' }), false);
  assert.strictEqual(isEditableTarget({ tagName: 'INPUT', type: 'text' }), true);
  assert.strictEqual(isEditableTarget({ tagName: 'TEXTAREA' }), true);
  assert.strictEqual(
    isEditableTarget({ tagName: 'TEXTAREA', parentElement: { style: { display: 'none' } } }),
    false
  );

  // 5) attachHardwareKeyboard 在无编辑焦点时收到本机中文输入法事件(keyCode=229/Process):
  //    Enter 等功能键直接放行, 字母键触发 onImeKey 接管焦点, 不静默丢键
  let kdHandler = null;
  global.window = {
    addEventListener(type, fn) { if (type === 'keydown') kdHandler = fn; },
    removeEventListener() {},
  };
  global.document = { activeElement: { tagName: 'BODY' } };
  const hwKeys = [];
  let imeHandoffCount = 0;
  const detach = attachHardwareKeyboard({
    isConnected: () => true,
    isBlocked: () => false,
    sendKey: (ks, code, down) => hwKeys.push([ks, code, down]),
    sendText: () => {},
    onImeKey: () => { imeHandoffCount++; },
  });
  kdHandler({ key: 'Process', code: 'Enter', keyCode: 229, target: { tagName: 'BODY' }, preventDefault() {}, stopPropagation() {} });
  assert.deepStrictEqual(hwKeys, [[0xff0d, 'Enter', true], [0xff0d, 'Enter', false]]);
  kdHandler({ key: 'Process', code: 'KeyA', keyCode: 229, target: { tagName: 'BODY' }, preventDefault() {}, stopPropagation() {} });
  assert.strictEqual(imeHandoffCount, 1);
  detach();

  console.log('PASS bt_input_check: Bluetooth shortcuts, iPad Option+key, kbPinned, and mouse Dock latch');
})().catch((e) => {
  console.error(e);
  process.exit(1);
});
