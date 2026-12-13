// 蓝牙 / 物理外接键盘自动识别模块
//
// 解决痛点: 手机/平板连接蓝牙键盘或电脑浏览器访问时, 无需先点一下「键盘」按钮
// (也绝不会误弹出手机软键盘), 直接敲键即可实时发送到远端桌面, 全屏下同样生效。

const SPECIAL_KEY_MAP = {
  Enter: [0xff0d, 'Enter'],
  Backspace: [0xff08, 'BackSpace'],
  Escape: [0xff1b, 'Escape'],
  Tab: [0xff09, 'Tab'],
  Delete: [0xffff, 'Delete'],
  ArrowUp: [0xff52, 'ArrowUp'],
  ArrowDown: [0xff54, 'ArrowDown'],
  ArrowLeft: [0xff51, 'ArrowLeft'],
  ArrowRight: [0xff53, 'ArrowRight'],
  Home: [0xff50, 'Home'],
  End: [0xff57, 'End'],
  PageUp: [0xff55, 'PageUp'],
  PageDown: [0xff56, 'PageDown'],
  Insert: [0xff63, 'Insert'],
  PrintScreen: [0xff61, 'PrintScreen'],
  F1: [0xffbe, 'F1'], F2: [0xffbf, 'F2'], F3: [0xffc0, 'F3'], F4: [0xffc1, 'F4'],
  F5: [0xffc2, 'F5'], F6: [0xffc3, 'F6'], F7: [0xffc4, 'F7'], F8: [0xffc5, 'F8'],
  F9: [0xffc6, 'F9'], F10: [0xffc7, 'F10'], F11: [0xffc8, 'F11'], F12: [0xffc9, 'F12'],
};

const MOD_KEYS = new Set(['Control', 'Alt', 'Shift', 'Meta', 'CapsLock', 'NumLock', 'ScrollLock']);

export function isEditableTarget(el) {
  if (!el) return false;
  const tag = (el.tagName || '').toUpperCase();
  return tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT' || !!el.isContentEditable;
}

export function keysymForKey(key, code = '') {
  if (SPECIAL_KEY_MAP[key]) return SPECIAL_KEY_MAP[key];
  if (typeof key === 'string' && key.length === 1) {
    const cp = key.codePointAt(0);
    if (cp >= 0x20 && cp <= 0xff) return [cp, 'Key' + key.toUpperCase()];
    if (cp > 0xff) return [0x01000000 | cp, 'VoidSymbol'];
  }
  // iPadOS / macOS 下按 Option(Alt)+字母 时 e.key 常变成 Dead 或特殊符号, 用 e.code 还原真实键位
  if (typeof code === 'string') {
    if (/^Key[A-Z]$/.test(code)) {
      const ch = code.charAt(3).toLowerCase();
      return [ch.codePointAt(0), code];
    }
    if (/^Digit[0-9]$/.test(code)) {
      const ch = code.charAt(5);
      return [ch.codePointAt(0), code];
    }
  }
  return null;
}

/**
 * 发送带修饰键的快捷键组合(供全局蓝牙键盘监听与 #vnc-kb 聚焦态共同复用)。
 * 返回 true 表示已拦截并发送。
 */
export function dispatchShortcutKey(e, sendKey) {
  if (!e || MOD_KEYS.has(e.key)) return false;
  const hasMod = !!(e.ctrlKey || e.altKey || e.metaKey);
  const spec = SPECIAL_KEY_MAP[e.key];
  // 仅当带修饰键、或是 F1-F12 / 带 Shift 的功能键时走本函数
  const isFnKey = /^F([1-9]|1[0-2])$/.test(e.key || '');
  if (!hasMod && !isFnKey && !(spec && e.shiftKey)) return false;

  const mapped = keysymForKey(e.key, hasMod ? e.code : '');
  if (!mapped) return false;

  e.preventDefault?.();
  const [ks, code] = mapped;
  const mods = [];
  if (e.ctrlKey) mods.push([0xffe3, 'ControlLeft']);
  if (e.altKey) mods.push([0xffe9, 'AltLeft']);
  if (e.shiftKey && (spec || hasMod)) mods.push([0xffe1, 'ShiftLeft']);
  if (e.metaKey) mods.push([0xffeb, 'MetaLeft']);

  for (const [mks, mc] of mods) sendKey(mks, mc, true);
  sendKey(ks, code, true);
  sendKey(ks, code, false);
  for (let i = mods.length - 1; i >= 0; i--) sendKey(mods[i][0], mods[i][1], false);
  return true;
}

/**
 * 挂载全局物理/蓝牙键盘监听:
 *   opts: {
 *     isConnected: () => boolean,
 *     isBlocked: () => boolean,       // 例如剪贴板或设置面板打开时不抢键
 *     sendKey: (ks, code, down) => void,
 *     sendText: (text) => void,
 *     onDetected?: () => void,        // 首次检测到蓝牙/外接键盘时可选提示一次
 *   }
 */
export function attachHardwareKeyboard(opts) {
  let detected = false;

  const onKeyDown = (e) => {
    if (!opts.isConnected || !opts.isConnected()) return;
    if (opts.isBlocked && opts.isBlocked()) return;
    if (e.isComposing || e.keyCode === 229) return;
    if (isEditableTarget(e.target) || isEditableTarget(document.activeElement)) return;
    if (MOD_KEYS.has(e.key)) return;

    const hasMod = e.ctrlKey || e.altKey || e.metaKey;
    const spec = SPECIAL_KEY_MAP[e.key];

    if (!spec && !hasMod && e.key && e.key.length === 1) {
      // 普通可见字符: 走现有 /api/type 队列(自动处理 fcitx 输入法与终端适配)
      e.preventDefault();
      if (!detected) { detected = true; opts.onDetected?.(); }
      opts.sendText(e.key);
      return;
    }

    const mapped = keysymForKey(e.key, hasMod ? e.code : '');
    if (!mapped) return;

    e.preventDefault();
    if (!detected) { detected = true; opts.onDetected?.(); }
    const [ks, code] = mapped;
    const mods = [];
    if (e.ctrlKey) mods.push([0xffe3, 'ControlLeft']);
    if (e.altKey) mods.push([0xffe9, 'AltLeft']);
    if (e.shiftKey && (spec || hasMod)) mods.push([0xffe1, 'ShiftLeft']);
    if (e.metaKey) mods.push([0xffeb, 'MetaLeft']);

    for (const [mks, mc] of mods) opts.sendKey(mks, mc, true);
    opts.sendKey(ks, code, true);
    opts.sendKey(ks, code, false);
    for (let i = mods.length - 1; i >= 0; i--) opts.sendKey(mods[i][0], mods[i][1], false);
  };

  window.addEventListener('keydown', onKeyDown, true);
  return () => window.removeEventListener('keydown', onKeyDown, true);
}
