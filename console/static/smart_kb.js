// 智能触控唤起/收回软键盘模块
//
// 结合服务端 XFixesGetCursorImage 真实光标识别(是否为文本输入 I-beam 竖线光标):
//   - 点普通按钮/菜单/链接(箭头或手型光标, isTextCursor=false): 点几次都不会误弹键盘
//   - 点真实输入框(I-beam 光标, isTextCursor=true):
//       第 1 次点击: 聚焦输入框、光标闪烁(不弹键盘)
//       第 2 次再点同一区域(间隔 0.30s~4s, 半径 <= 28px): 自动唤出手机软键盘
//       第 3 次再点(或点击其它区域): 自动收回软键盘
//   - 快速双击(< 0.30s): 保持正常桌面双击(选词/打开文件)

export function createSmartKeyboardToggle(opts = {}) {
  const maxDist = opts.maxDist ?? 28;
  const minGapMs = opts.minGapMs ?? 300;
  const maxGapMs = opts.maxGapMs ?? 4000;
  let last = null;

  return {
    /**
     * 在一次有效轻点结束时调用, 返回动作: 'open' | 'close' | 'none'
     * @param {boolean} isTextCursor 远端 X11 当前光标是否为文本输入 I-beam
     */
    onTap(x, y, now, wasKbOpen, isTextCursor = false) {
      const sameSpot = !!(last && Math.hypot(x - last.x, y - last.y) <= maxDist);
      const dt = last ? (now - last.at) : Infinity;

      if (wasKbOpen) {
        last = null;
        return 'close';
      }
      if (isTextCursor && sameSpot && dt >= minGapMs && dt <= maxGapMs) {
        last = { x, y, at: now };
        return 'open';
      }
      // 始终记录最近一次轻点(允许首击后网络稍晚回报 I-beam 状态), 但绝只在 isTextCursor=true 时弹键盘
      last = { x, y, at: now };
      return 'none';
    },
    reset() {
      last = null;
    },
  };
}
