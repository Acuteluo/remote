// 回归: 档位策略 —— **只在"出不了帧"时降档, 出帧后一律不自动动**。
//
// 背景: 以前有"帧龄超了就连环降档(高清档一步到移动60)、网络好了再自动升档"那套。
// 实测代价很大: 每跳一次档服务端就重启一次 ffmpeg(码控缓冲重新充能), 分辨率还在
// 1920/2880 之间变, 用户看到的是"一时清楚一时糊"。用户明确要求移除。
//
// 现在允许的自动行为只有两个, 而且都只在**从来没出过画面**时:
//   1. 首次进入按链路定档(fetchLinkPath + PATH_PRESET, 且 !everConnected);
//   2. 高刷兜底: 4 秒没有首帧 -> 退回同族 60fps 档。
// 一旦出过帧, 档位只由用户点击决定。
const fs = require('fs');
const assert = require('assert');
const path = require('path');

const js = fs.readFileSync(path.join(__dirname, '../static/vnc.js'), 'utf8');

// 1) 自动降档/升档的机器必须彻底不存在(不是"关掉", 是删掉)
for (const dead of ['retryPreset', 'lowerStreamPreset', 'shouldDowngradeOnStall',
                    'shouldDowngradeOnDisconnect', 'shouldRecoverPreset', 'presetNetAge',
                    'recoverySamples', 'delayedSamples']) {
  assert(!new RegExp(`\\b${dead}\\b`).test(js), `${dead} 应已删除(自动降档已移除)`);
}

// 2) 档位只由 S.streamPreset 决定(链路首次选定 / 用户手选)
assert(/const want = S\.streamPreset \|\| 'mobile60';/.test(js),
  'applyQuality 应只认 S.streamPreset');
assert(!/want = retryPreset/.test(js), 'applyQuality 里不该再有重试档');

// 3) 图传模式下 updateAutoSaver 直接返回(不参与档位)
assert(/function updateAutoSaver\(ms\) \{[\s\S]{0,300}?if \(typeof streamMode !== 'undefined' && streamMode\) return;/m.test(js),
  'updateAutoSaver 在图传模式下必须直接返回');

// 4) 两个"允许的自动行为"都还在, 且都只在没出过帧时生效
assert(/const _sessAt = streamCli && streamCli\.createdAt/.test(js), '高刷兜底应存在且按会话计时');
assert(/!streamCli\.lastDisplayAt && !hiFallbackDone/.test(js),
  '高刷兜底必须有"本次会话还没出过帧"的前置条件');
assert(/!S\.presetManual && !everConnected && PATH_PRESET\[p\]/.test(js),
  '首次按链路定档必须保留(且只在还没连上过时)');
assert(/const PATH_PRESET = \{ direct:/.test(js), 'PATH_PRESET 应保留');

// 5) 策略要写进代码里, 免得以后又有人"顺手加回自动降档"
assert(/档位策略: \*\*只在"出不了帧"时才降档\*\*/.test(js), '缺档位策略说明');
assert(/拥塞不靠换档解决/.test(js), '应说明拥塞由服务端丢帧解决, 不由客户端换档');

// 6) 顺手守住: 8 个档位按钮仍按码率从高到低排(降档阶梯删了, 但顺序仍是 UI 语义)
const html = fs.readFileSync(path.join(__dirname, '../templates/vnc.html'), 'utf8');
const labels = [...html.matchAll(/<button data-sp="[a-z0-9]+"[^>]*><span class="sp-label">([^<]+)<\/span>/g)]
  .map((m) => m[1]);
assert.equal(labels.length, 8, `档位按钮应为 8 颗, 实际 ${labels.length}`);
const mbps = labels.map((t) => {
  const m = /·\s*([\d.]+)([Mk])\s*·/.exec(t);
  return Number(m[1]) * (m[2] === 'M' ? 1 : 0.001);
});
for (let i = 1; i < mbps.length; i++) {
  assert(mbps[i] <= mbps[i - 1], `档位应按码率降序: 第 ${i + 1} 颗(${mbps[i]}M) 不该高于前一颗(${mbps[i - 1]}M)`);
}

console.log('PASS: preset_policy_check (无自动降档/升档; 只在无首帧时定档或兜底; 8 档仍按码率降序)');
