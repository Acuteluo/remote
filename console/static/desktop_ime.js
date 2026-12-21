// 漏收 compositionend 时，只接受浏览器明确标为非组合的后续事件。
// 部分浏览器在选词边界仍发 229 或组合文本事件，不能据此提前提交拼音。
export function resumesDesktopInput(event) {
  if (event.isComposing !== false) return false;
  if (event.type === 'keydown') {
    return event.keyCode !== 229 && event.key !== 'Process' && event.key !== 'Dead';
  }
  return event.type === 'input' && !!event.inputType &&
    !['insertCompositionText', 'deleteCompositionText', 'deleteByComposition'].includes(event.inputType);
}

// 桌面全屏需要可编辑焦点才能让本机输入法选词。复用移动端的文本框和发送队列，
// 但自动聚焦不等于用户打开了软键盘，也不应触发 iPad 的全屏保护。
export function createDesktopIme(input, canFocus) {
  // iPad 的桌面模式也可报告精细指针。触屏设备保留手动开键盘，避免意外弹窗。
  const enabled = navigator.maxTouchPoints === 0 && window.matchMedia('(pointer: fine)').matches;
  let active = false;

  function focus() {
    if (!enabled || !canFocus()) return false;
    if (document.activeElement !== input) {
      active = true;
      input.focus({ preventScroll: true });
      active = document.activeElement === input;
    }
    return active;
  }

  function release() {
    if (!active) return;
    // Chromium 在 blur 之前可能先提交组合串。先清掉草稿，避免退出时发出拼音。
    input.value = '';
    input.blur();
    active = false;
  }

  return {
    enabled, focus, release,
    get active() { return active; },
    // 手动点键盘时将已聚焦的输入框交还给原来的开关逻辑。
    detach() { active = false; },
  };
}
