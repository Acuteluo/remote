// 离线模拟突发到帧和移动链路变化，无需启动桌面或访问网络。
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const source = fs.readFileSync(path.join(__dirname, '../static/stream.js'), 'utf8');
let raf;
const env = {
  requestAnimationFrame(fn) { raf = fn; return 1; },
  window: {
    EncodedVideoChunk: class {},
    VideoDecoder: class {
      constructor({ output }) { this.output = output; }
      configure() { this.state = 'configured'; }
      decode() { this.output({ displayWidth: 32, displayHeight: 32, close() {} }); }
    },
  },
};
vm.runInNewContext(source.replace(/^export /gm, '') +
  '\nthis.api = { StreamClient };', env);
const { StreamClient } = env.api;
const client = new StreamClient(null, { watchDisplay: true });
Object.assign(client, {
  connected: true, cap: { mode: 'webcodecs' }, meta: {}, el: {}, ctx: { drawImage() {} },
  counts: { received: 0, decoded: 0, drawn: 0, bytes: 0 },
});
client._initWebCodecs({});
for (const type of [2, 3, 3]) {
  const packet = new Uint8Array(1000);
  packet[0] = type;
  client._onBinary(packet.buffer);
}
raf();
const rates = client.sampleRates(1);
assert.deepEqual({ ...rates },
  // raf / drawMs 是诊断字段: 没连 WS(没启 rAF 探针)/没量到耗时时为 null;
  // dropped 是丢帧记账: 三帧进、队列只留两帧, 所以第一帧被丢(绘 1 + 丢 1 = 解 3)。
  { received: 3, decoded: 3, drawn: 1, dropped: 1, kbps: 24, raf: null, drawMs: null });
assert.equal(client.sampleRates(1).drawn, 0);

// 所有链路和档位都只保留最新两帧，丢弃时释放旧帧。
for (const [linkPath, preset] of [
  ['peer-relay', 'mobile60'], ['peer-relay', 'lite60'], ['direct', 'mobile60'],
  ['direct', 'ultra'], ['derp', 'cellular'], ['unknown', 'eco'], ['local', 'native'],
]) {
  const stream = new StreamClient(null, { linkPath });
  stream._initWebCodecs({ preset });
  const closed = [];
  for (let i = 1; i <= 4; i++) stream.decoder.output({ i, close() { closed.push(i); } });
  assert.deepEqual(Array.from(stream.frameQ, f => f.i), [3, 4]);
  assert.deepEqual(closed, [1, 2]);
}
console.log('PASS receive/decode/draw and WebCodecs queue limits');
