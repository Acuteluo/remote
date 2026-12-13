// 回归: 刚进页面/刚重连时不能把"还没稳的帧龄"当成拥塞去降档(以前会直接跳到极弱网)。
// 纯逻辑检查, 不需要起桌面或连网络。
const fs = require('fs');
const vm = require('vm');
const assert = require('assert');
const path = require('path');

const src = fs.readFileSync(path.join(__dirname, '../static/vnc.js'), 'utf8');
const start = src.indexOf('const DOWNGRADE_GRACE_MS');
const end = src.indexOf('// ---- 链路类型');
assert(start > 0 && end > start, '降档判定函数没找到');

const c = { isFinite };
vm.createContext(c);
vm.runInContext(src.slice(start, end), c);

// 1) 起播/重连后 8 秒内: 帧龄还没对钟、解码器也没预热, 再高也不算拥塞
assert.equal(c.shouldDowngradeOnStall(2500, 0), false);
assert.equal(c.shouldDowngradeOnStall(2500, 7999), false);
// 2) 稳定跑过 8 秒、真的积压 >1.5s 才降档
assert.equal(c.shouldDowngradeOnStall(1600, 9000), true);
// 3) 10 秒以上基本是对钟误差(不是真延迟): 不降档, 由调用方重对时钟
assert.equal(c.shouldDowngradeOnStall(12000, 60000), false);
assert.equal(c.shouldDowngradeOnStall(null, 60000), false);
assert.equal(c.shouldDowngradeOnStall(NaN, 60000), false);

// 4) 断开: 只有"稳定出图 15 秒以上、之后画面停滞"才是真拥塞;
//    首帧/握手超时、被别的页面顶掉、刚连上就断, 都不许降档。
assert.equal(c.shouldDowngradeOnDisconnect('画面停滞', true, 60000), true);
assert.equal(c.shouldDowngradeOnDisconnect('画面停滞', true, 3000), false);
assert.equal(c.shouldDowngradeOnDisconnect('首帧超时', true, 60000), false);
assert.equal(c.shouldDowngradeOnDisconnect('视频握手超时', true, 60000), false);
assert.equal(c.shouldDowngradeOnDisconnect('画面停滞', false, 60000), false);
assert.equal(c.shouldDowngradeOnDisconnect(undefined, true, 60000), false);

// 5) 恢复: 帧龄要减掉播放缓冲再看网络段。DERP 光缓冲就 220ms,
//    以前拿固定的 250ms 门槛比, 等于永远回不到原档。
assert.equal(c.presetNetAge(280, 220), 60);
assert.equal(c.presetNetAge(null, 220), null);
assert.equal(c.shouldRecoverPreset(120, c.presetNetAge(280, 220), 500), true);
assert.equal(c.shouldRecoverPreset(120, c.presetNetAge(900, 220), 500), false);
assert.equal(c.shouldRecoverPreset(500, 100, 500), false);
assert.equal(c.shouldRecoverPreset(120, 100, 5000), false);

// 6) 旧写法不许回来: 页面一打开就按帧龄降档 / 固定 150ms 恢复门槛
assert(!/curFrameAge > 1500 \? delayedSamples/.test(src), '旧的秒降档写法回来了');
assert(!/ms < 150 && fresh/.test(src), '旧的恢复门槛回来了');

console.log('PASS 进页面/重连不误降档, 真拥塞才降, 且 4G/DERP 上能恢复原档');
