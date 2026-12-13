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
  '\nthis.api = { MobileQuality, StreamClient };', env);
const { MobileQuality, StreamClient } = env.api;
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
assert.deepEqual({ ...rates }, { received: 3, decoded: 3, drawn: 1, kbps: 24 });
assert.equal(client.sampleRates(1).drawn, 0);

const policy = new MobileQuality('mobile60');
const sample = (preset, age, kbps, now = 0) => policy.sample(preset, age, 60, kbps, now);
for (let i = 0; i < 30; i++) assert.equal(sample('mobile60', 210, 80), undefined);
assert.equal(sample('mobile60', 1000, 2200), undefined);
assert.equal(sample('mobile60', 1100, 2200), 'cellular');
policy.reset();
for (let i = 1; i < 45; i++) assert.equal(sample('cellular', 200, 1500, i * 1000), undefined);
assert.equal(sample('cellular', 200, 1500, 45000), 'mobile60');
policy.reset();
sample('mobile60', 1100, 600);
assert.equal(sample('mobile60', 1300, 600), 'cellular');
const low = new MobileQuality('cellular');
for (let i = 0; i < 30; i++) assert.equal(low.sample('cellular', 100, 60, 1200, 60000), undefined);
console.log('PASS receive/decode/draw, downshift, cooldown, recovery and ceiling');
