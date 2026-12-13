// 回归: 不许"翻档抖动"。
//
// 起因(实测): 手机上"缩到最小后字体一时清楚一时糊"。查 audit.log 发现客户端在一秒内
// 连了三路流: ultra90 -> native -> native120。每换一次档服务端都要重启一次 ffmpeg,
// 码控缓冲重新充能, 分辨率也变了(1920 vs 2880) —— 表现就是一会儿清楚一会儿糊。
//
// 三条防线(本测试守住前两条的实现, 第三条由 stream.js 的 createdAt 保证):
//   1. connect() 有冷却: 非用户触发的重连 1.5s 内一律忽略; 用户点档位用 connect(true)。
//   2. 高刷兜底按**本次会话**计时(streamCli.createdAt), 不能用全局 connectedAt。
//   3. /api/path 晚到时不许改档(只在还没连上过时生效)。
const fs = require('fs');
const vm = require('vm');
const assert = require('assert');
const path = require('path');

const js = fs.readFileSync(path.join(__dirname, '../static/vnc.js'), 'utf8');
const stream = fs.readFileSync(path.join(__dirname, '../static/stream.js'), 'utf8');

// 1) 冷却函数: 抽出来用假时间验语义(这是整个防抖的核心, 必须真跑一遍)
const start = js.indexOf('const CONNECT_COOLDOWN_MS');
const end = js.indexOf('\n}', js.indexOf('function connectAllowed')) + 2;
assert(start > 0 && end > start, '找不到冷却实现');
const ctx = { Date, Math };
vm.createContext(ctx);
// const/function 在 vm 里是词法绑定, 不会挂到 context 上 —— 显式导出来
vm.runInContext(js.slice(start, end) +
  '\n;globalThis.CC = CONNECT_COOLDOWN_MS; globalThis.CA = connectAllowed;', ctx);
const CONNECT_COOLDOWN_MS = ctx.CC;
const connectAllowed = ctx.CA;
assert.equal(typeof connectAllowed, 'function', '冷却函数没取到');
assert.equal(typeof CONNECT_COOLDOWN_MS, 'number', '冷却常量没取到');

assert(CONNECT_COOLDOWN_MS >= 800 && CONNECT_COOLDOWN_MS <= 3000,
  `冷却窗口 ${CONNECT_COOLDOWN_MS}ms 不合理(太短挡不住抖动, 太长切档手感差)`);
const T = 100000;
assert.equal(connectAllowed(T, 0, false), true, '首次连接应放行');
assert.equal(connectAllowed(T, T - 1, false), false, '刚连上就再来一次必须挡住');
assert.equal(connectAllowed(T, T - (CONNECT_COOLDOWN_MS - 1), false), false,
  `差 1ms 仍在冷却内应挡住`);
assert.equal(connectAllowed(T, T - CONNECT_COOLDOWN_MS, false), true, '刚好满冷却应放行');
assert.equal(connectAllowed(T, T - CONNECT_COOLDOWN_MS - 1, false), true, '超过冷却应放行');
assert.equal(connectAllowed(T, T - 1, true), true, '用户主动切档必须立刻放行(force)');

// 2) connect() 里真的过了这道闸, 且用户点档位走 force
assert(/function connect\(force\) \{[\s\S]{0,200}?connectAllowed\(_now, lastConnectAt, force\)/.test(js),
  'connect() 没有接冷却闸');
assert(/connect\(true\)/.test(js), '用户点档位时应 connect(true) 绕过冷却');

// 3) 高刷兜底按本次会话计时
assert(/streamCli\.createdAt/.test(js), '兜底判据应使用本次会话的 createdAt');
assert(/const _sessAt = streamCli && streamCli\.createdAt/.test(js), '兜底判据写法不对');
assert(/this\.createdAt = Date\.now\(\)/.test(stream), 'StreamClient 构造时没记 createdAt');

// 4) /api/path 晚到不许改档
assert(/!S\.presetManual && !everConnected && PATH_PRESET\[p\]/.test(js),
  '/api/path 只能在还没连上过时定档(否则会白白重启一次编码器)');

console.log(`PASS: connect_cooldown_check (冷却 ${CONNECT_COOLDOWN_MS}ms / 兜底按会话 / 路径晚到不改档)`);
