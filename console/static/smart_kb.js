// 智能触控唤起/收回软键盘模块
//
// 结合服务端 XFixesGetCursorImage 真实光标识别(是否为文本输入 I-beam 竖线光标):
//   - 点普通按钮/菜单/链接(箭头或手型光标, isTextCursor=false): 点几次都不会误弹键盘
//   - 点真实输入框(I-beam 光标, isTextCursor=true):
//       第 1 次点击: 聚焦输入框、光标闪烁(不弹键盘)
//       第 2 次再点同一区域(间隔 0.30s~4s, 半径 <= 28px): 自动唤出手机软键盘
//       键盘已弹出时再点输入框内(isTextCursor=true): 保持键盘不收起, 移动光标继续输入
//       点输入框外(isTextCursor=false): 自动收回软键盘
//   - 快速双击(< 0.30s): 保持正常桌面双击(选词/打开文件)

export function createSmartKeyboardToggle(opts = {}) {
  const maxDist = opts.maxDist ?? 28;
  const textMaxDist = opts.textMaxDist ?? 240;
  const minGapMs = opts.minGapMs ?? 300;
  const maxGapMs = opts.maxGapMs ?? 4000;
  let last = null;

  return {
    /**
     * 在一次有效轻点结束时调用, 返回动作: 'open' | 'close' | 'keep' | 'none'
     * @param {boolean} isTextCursor 远端 X11 当前光标是否为文本输入 I-beam
     */
    onTap(x, y, now, wasKbOpen, isTextCursor = false) {
      const dist = last ? Math.hypot(x - last.x, y - last.y) : Infinity;
      const limit = (last && last.isText && isTextCursor) ? Math.max(maxDist, textMaxDist) : maxDist;
      const sameSpot = dist <= limit;
      const dt = last ? (now - last.at) : Infinity;

      if (wasKbOpen) {
        last = null;
        return isTextCursor ? 'keep' : 'close';
      }
      if (isTextCursor && sameSpot && dt >= minGapMs && dt <= maxGapMs) {
        last = { x, y, at: now, isText: true };
        return 'open';
      }
      // 快速连点(< minGapMs)视作桌面双击选词: 保留首击时间, 避免连续快点一直重置计时而永远无法弹键盘
      if (sameSpot && dt < minGapMs) {
        last = { x, y, at: last.at, isText: !!(last.isText || isTextCursor) };
        return 'none';
      }
      // 始终记录最近一次轻点(允许首击后网络稍晚回报 I-beam 状态), 但绝只在 isTextCursor=true 时弹键盘
      last = { x, y, at: now, isText: !!isTextCursor };
      return 'none';
    },
    reset() {
      last = null;
    },
  };
}
