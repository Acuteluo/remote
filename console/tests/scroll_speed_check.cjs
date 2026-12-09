const fs = require('fs');
const vm = require('vm');
const assert = require('assert');
const path = require('path');

const src = fs.readFileSync(path.join(__dirname, '../static/vnc.js'), 'utf8');
const start = src.indexOf('const BASE_STEP =');
const end = src.indexOf('// ================= 触控板手势', start);
assert(start >= 0 && end > start, 'scroll accumulator helpers must exist');
const scrollHelpers = src.slice(start, end);

function body(marker) {
  const index = src.indexOf(marker);
  assert(index >= 0, `source marker missing: ${marker}`);
  const open = src.indexOf('{', index);
  let depth = 1;
  for (let i = open + 1; i < src.length; i++) {
    if (src[i] === '{') depth++;
    if (src[i] === '}' && --depth === 0) return src.slice(open + 1, i);
  }
  throw new Error(`unterminated body: ${marker}`);
}
const flushBody = body('function flushPadScroll(');

function scrollNotches(speed, axis, direction) {
  const steps = [];
  const c = {
    S: { scrollSpeed: speed, scrollDir: direction },
    Math,
    performance: { now: () => 16 },
    cancelAnimationFrame() {},
    wheelStep: (y, x) => steps.push([y, x]),
  };
  vm.createContext(c);
  vm.runInContext(`${scrollHelpers}
    let scrollFrame = 0, scrollDX = 0, scrollDY = 0;
    let gesture = null;
    function flushPadScroll() {${flushBody}}
    this.prepare = (dx, dy) => {
      scrollDX = dx; scrollDY = dy;
      gesture = { scrollMove: 0, scrolled: false };
      SCROLL.acc = SCROLL.accX = SCROLL.vel = SCROLL.velX = 0;
      SCROLL.lastT = 0;
    };
    this.flush = () => flushPadScroll();
    this.getAcc = (which) => SCROLL[which];
  `, c);

  c.prepare(axis === 'x' ? -40 : 0, axis === 'y' ? -40 : 0);
  c.flush();
  assert.strictEqual(c.getAcc(axis === 'y' ? 'acc' : 'accX'), 0);
  return steps;
}

for (const axis of ['x', 'y']) {
  for (const direction of [1, -1]) {
    const expectedStep = axis === 'y' ? [direction, 0] : [0, direction];
    const counts = [0.5, 1, 2].map((speed) => {
      const steps = scrollNotches(speed, axis, direction);
      assert.deepStrictEqual(steps, Array.from({ length: [1, 2, 4][[0.5, 1, 2].indexOf(speed)] },
        () => expectedStep),
      `${axis}-axis scroll should follow the same direction factor at ${speed}x`);
      return steps.length;
    });
    assert.deepStrictEqual(counts, [1, 2, 4],
      `${axis}-axis scroll should scale linearly at 0.5x/1x/2x`);
  }
}
console.log('PASS touchpad scroll gain and direction match across both axes');
