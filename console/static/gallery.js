/* 采集模块 -> 历史图集: 缩略图按天分组, 点开大图可缩放/拖动/左右切换。
   图片由服务端在每小时 00 / 20 / 40 分自动拍摄(已在看实时画面时直接复用当前画面),
   最多保留 100 张; 列表与图片本体都走需要登录的 /api/cam/history*。 */
const $ = (id) => document.getElementById(id);
const metaEl = $('gal-meta');
const emptyEl = $('gal-empty');
const groupsEl = $('gal-groups');
const countEl = $('gal-count');
const btnRefresh = $('gal-refresh');
const viewer = $('gal-viewer');
const fullImg = $('gal-full');
const counterEl = $('gal-counter');
const timeEl = $('gal-time');
const prevBtn = $('gal-prev');
const nextBtn = $('gal-next');
const closeBtn = $('gal-close');
const zoomEl = $('gal-zoom');

let items = [];
let current = -1;
let loadSeq = 0;

const pad2 = (n) => String(n).padStart(2, '0');
const WEEK = ['日', '一', '二', '三', '四', '五', '六'];
const dayTitle = (d) => `${d.getFullYear()}年${d.getMonth() + 1}月${d.getDate()}日 星期${WEEK[d.getDay()]}`;
const dayKey = (d) => `${d.getFullYear()}-${pad2(d.getMonth() + 1)}-${pad2(d.getDate())}`;
const hm = (d) => `${pad2(d.getHours())}:${pad2(d.getMinutes())}`;
const hms = (d) => `${pad2(d.getHours())}:${pad2(d.getMinutes())}:${pad2(d.getSeconds())}`;
const fullTime = (ts) => { const d = new Date(ts); return `${dayKey(d)} ${hms(d)}`; };

const imgUrl = (name, thumb) =>
  `/api/cam/history/img?name=${encodeURIComponent(name)}${thumb ? '&thumb=1' : ''}`;

function buildTile(it, index) {
  const d = new Date(it.ts);
  const b = document.createElement('button');
  b.type = 'button';
  b.className = 'gal-item';
  b.title = `${fullTime(it.ts)} · 点击放大`;
  b.setAttribute('aria-label', `查看 ${fullTime(it.ts)} 的图片`);
  const im = document.createElement('img');
  im.loading = 'lazy';
  im.decoding = 'async';
  im.alt = fullTime(it.ts);
  im.src = imgUrl(it.name, true);
  im.addEventListener('error', () => {
    // 缩略图不存在/生成失败: 退回直接加载原图
    if (im.dataset.fallback) return;
    im.dataset.fallback = '1';
    im.src = imgUrl(it.name, false);
  });
  const tag = document.createElement('span');
  tag.className = 't';
  tag.textContent = hm(d);
  b.append(im, tag);
  b.addEventListener('click', () => openViewer(index));
  return b;
}

function render(data) {
  items = Array.isArray(data.images) ? data.images : [];
  const max = data.max || 100;
  countEl.textContent = items.length ? `${items.length} 张` : '';
  groupsEl.textContent = '';

  const parts = [`共 ${items.length} 张`, `最多保留 ${max} 张`];
  if (data.next) parts.push(`下次自动拍摄 ${hm(new Date(data.next))}`);
  metaEl.textContent = parts.join(' · ');
  if (data.last && data.last.ok === false && data.last.err) {
    const err = document.createElement('span');
    err.className = 'gal-last-err';
    err.textContent = ` · 上次自动拍摄失败：${data.last.err}`;
    metaEl.appendChild(err);
  }

  if (!items.length) {
    emptyEl.hidden = false;
    return;
  }
  emptyEl.hidden = true;

  let curDay = '';
  let grid = null;
  items.forEach((it, index) => {
    const d = new Date(it.ts);
    const key = dayKey(d);
    if (key !== curDay) {
      curDay = key;
      const sec = document.createElement('section');
      sec.className = 'gal-day';
      const h = document.createElement('h2');
      const name = document.createElement('span');
      name.textContent = dayTitle(d);
      const cnt = document.createElement('small');
      const dayCount = items.filter((x) => dayKey(new Date(x.ts)) === key).length;
      cnt.textContent = `${dayCount} 张`;
      h.append(name, cnt);
      grid = document.createElement('div');
      grid.className = 'gal-grid';
      sec.append(h, grid);
      groupsEl.append(sec);
    }
    grid.appendChild(buildTile(it, index));
  });
}

async function load(silent = false) {
  const seq = ++loadSeq;
  if (btnRefresh) btnRefresh.disabled = true;
  if (!silent) metaEl.textContent = '正在加载…';
  try {
    const r = await fetch('/api/cam/history', { cache: 'no-store', headers: { Accept: 'application/json' } });
    if (!r.ok) throw new Error(`HTTP ${r.status}`);
    if (!(r.headers.get('content-type') || '').includes('application/json')) {
      throw new Error('登录已过期，请刷新页面重新登录');
    }
    const data = await r.json();
    if (seq !== loadSeq) return;
    render(data);
  } catch (e) {
    if (seq !== loadSeq) return;
    metaEl.textContent = `加载失败：${e && e.message ? e.message : e}`;
    if (!items.length) emptyEl.hidden = false;
  } finally {
    if (seq === loadSeq && btnRefresh) btnRefresh.disabled = false;
  }
}

// ---- 大图查看(双指/双击/滚轮缩放, 放大后可拖动) ----
const ZMIN = 1, ZMAX = 8;
let zScale = 1, zTx = 0, zTy = 0;
let gesture = null, lastTap = 0, lastTouchEndAt = 0, suppressClickUntil = 0;
let mouseDrag = null;
const clamp = (v, lo, hi) => Math.max(lo, Math.min(hi, v));

function applyZoom() {
  fullImg.style.transform = `translate(${zTx}px, ${zTy}px) scale(${zScale})`;
  if (zoomEl) {
    if (zScale > 1.01) {
      zoomEl.hidden = false;
      zoomEl.textContent = `×${zScale.toFixed(1)}`;
    } else {
      zoomEl.hidden = true;
    }
  }
}

function clampPan() {
  // 放大后可以拖到画面边缘, 但别把图片拖出可视区
  const vw = viewer.clientWidth, vh = viewer.clientHeight;
  const iw = fullImg.offsetWidth, ih = fullImg.offsetHeight;
  const mx = Math.max(0, (iw * zScale - vw) / 2);
  const my = Math.max(0, (ih * zScale - vh) / 2);
  zTx = clamp(zTx, -mx, mx);
  zTy = clamp(zTy, -my, my);
}

function resetZoom() {
  zScale = 1; zTx = 0; zTy = 0; gesture = null;
  applyZoom();
}

function zoomAt(ns, cx, cy) {
  const r = viewer.getBoundingClientRect();
  const px = cx - r.left - r.width / 2;
  const py = cy - r.top - r.height / 2;
  ns = clamp(ns, ZMIN, ZMAX);
  const k = ns / zScale;
  zTx = px - (px - zTx) * k;
  zTy = py - (py - zTy) * k;
  zScale = ns;
  clampPan();
  applyZoom();
}

function toggleZoomAt(cx, cy) {
  if (zScale > 1.01) resetZoom();
  else zoomAt(2.5, cx, cy);
}

function onCtrl(t) {
  return !!(t && t.closest && t.closest('button, .gal-v-top, .gal-nav'));
}

function showAt(i) {
  if (i < 0 || i >= items.length) return;
  current = i;
  resetZoom();
  const it = items[i];
  fullImg.src = imgUrl(it.name, false);
  fullImg.alt = fullTime(it.ts);
  counterEl.textContent = `${i + 1} / ${items.length}`;
  timeEl.textContent = fullTime(it.ts);
  prevBtn.disabled = i <= 0;
  nextBtn.disabled = i >= items.length - 1;
  // 预取相邻两张, 左右翻看更顺
  [i - 1, i + 1].forEach((j) => {
    if (items[j]) { const pre = new Image(); pre.src = imgUrl(items[j].name, false); }
  });
}

function openViewer(i) {
  if (i < 0 || i >= items.length) return;
  viewer.hidden = false;
  document.body.classList.add('gal-lock');
  showAt(i);
}

function closeViewer() {
  resetZoom();
  viewer.hidden = true;
  document.body.classList.remove('gal-lock');
  fullImg.removeAttribute('src');
  current = -1;
}

prevBtn.addEventListener('click', (e) => { e.stopPropagation(); showAt(current - 1); });
nextBtn.addEventListener('click', (e) => { e.stopPropagation(); showAt(current + 1); });
closeBtn.addEventListener('click', (e) => { e.stopPropagation(); closeViewer(); });
viewer.addEventListener('click', (e) => {
  if (Date.now() < suppressClickUntil) return;
  if (e.target === viewer) closeViewer();
});

document.addEventListener('keydown', (e) => {
  if (viewer.hidden) return;
  if (e.key === 'Escape') closeViewer();
  else if (e.key === 'ArrowLeft') showAt(current - 1);
  else if (e.key === 'ArrowRight') showAt(current + 1);
  else if (e.key === '+' || e.key === '=') zoomAt(zScale * 1.5, innerWidth / 2, innerHeight / 2);
  else if (e.key === '-') zoomAt(zScale / 1.5, innerWidth / 2, innerHeight / 2);
  else if (e.key === '0') resetZoom();
});

// 触屏: 双指缩放 / 放大后单指拖动 / 双击放大复位 / 未放大时左右切换、下滑关闭
viewer.addEventListener('touchstart', (e) => {
  if (onCtrl(e.target)) { gesture = null; return; }
  const r = viewer.getBoundingClientRect();
  if (e.touches.length === 1) {
    const t = e.touches[0];
    gesture = { mode: 'pan', x: t.clientX, y: t.clientY, tx: zTx, ty: zTy,
                moved: 0, startX: t.clientX, startY: t.clientY, fromPinch: false };
  } else if (e.touches.length === 2) {
    const [a, b] = e.touches;
    const cx = (a.clientX + b.clientX) / 2, cy = (a.clientY + b.clientY) / 2;
    gesture = {
      mode: 'pinch',
      dist: Math.hypot(a.clientX - b.clientX, a.clientY - b.clientY) || 1,
      scale: zScale, tx: zTx, ty: zTy,
      // 锚点: 双指初始中点(相对 viewer 中心), 缩放时让它跟着手指走
      ax: cx - r.left - r.width / 2,
      ay: cy - r.top - r.height / 2,
      moved: 99,
    };
    e.preventDefault();
  } else {
    gesture = null;
  }
}, { passive: false });

viewer.addEventListener('touchmove', (e) => {
  if (!gesture) return;
  e.preventDefault();
  const r = viewer.getBoundingClientRect();
  if (gesture.mode === 'pan' && e.touches.length === 1) {
    const t = e.touches[0];
    const dx = t.clientX - gesture.x;
    const dy = t.clientY - gesture.y;
    gesture.moved = Math.max(gesture.moved, Math.abs(dx) + Math.abs(dy));
    if (zScale > 1.01) {
      zTx = gesture.tx + dx;
      zTy = gesture.ty + dy;
      clampPan();
      applyZoom();
    }
  } else if (gesture.mode === 'pinch' && e.touches.length === 2) {
    const [a, b] = e.touches;
    const d = Math.hypot(a.clientX - b.clientX, a.clientY - b.clientY) || 1;
    const ns = clamp(gesture.scale * (d / gesture.dist), ZMIN, ZMAX);
    const k = ns / gesture.scale;
    const cx = (a.clientX + b.clientX) / 2, cy = (a.clientY + b.clientY) / 2;
    const bx = cx - r.left - r.width / 2;
    const by = cy - r.top - r.height / 2;
    zScale = ns;
    zTx = bx - (gesture.ax - gesture.tx) * k;
    zTy = by - (gesture.ay - gesture.ty) * k;
    clampPan();
    applyZoom();
  }
}, { passive: false });

viewer.addEventListener('touchend', (e) => {
  if (!gesture) return;
  const now = Date.now();
  lastTouchEndAt = now;
  if (e.touches.length === 0) {
    const g = gesture;
    gesture = null;
    const t = e.changedTouches[0];
    if (g.fromPinch) {
      suppressClickUntil = now + 450;
    } else if (g.mode === 'pan' && g.moved < 12) {
      if (now - lastTap < 300) {
        lastTap = 0;
        toggleZoomAt(t.clientX, t.clientY);
        suppressClickUntil = now + 450;
      } else {
        lastTap = now;
      }
    } else if (g.mode === 'pan' && zScale <= 1.01) {
      const dx = t.clientX - g.startX;
      const dy = t.clientY - g.startY;
      if (Math.abs(dx) >= 50 && Math.abs(dx) > Math.abs(dy)) {
        showAt(dx < 0 ? current + 1 : current - 1);
        suppressClickUntil = now + 450;
      } else if (dy >= 80 && Math.abs(dy) > Math.abs(dx)) {
        closeViewer();
      } else {
        suppressClickUntil = now + 450;
      }
    } else {
      suppressClickUntil = now + 450;
    }
  } else if (e.touches.length === 1 && gesture && gesture.mode === 'pinch') {
    // 双指松开一根: 无缝接回单指拖动, 别再误判成滑动切换
    const t = e.touches[0];
    gesture = { mode: 'pan', x: t.clientX, y: t.clientY, tx: zTx, ty: zTy,
                moved: 99, startX: t.clientX, startY: t.clientY, fromPinch: true };
    lastTap = 0;
  }
}, { passive: false });
viewer.addEventListener('touchcancel', () => { gesture = null; }, { passive: true });

// 桌面: 滚轮缩放 / 双击放大复位 / 放大后鼠标拖动
viewer.addEventListener('wheel', (e) => {
  if (viewer.hidden || onCtrl(e.target)) return;
  e.preventDefault();
  zoomAt(zScale * (e.deltaY < 0 ? 1.15 : 1 / 1.15), e.clientX, e.clientY);
}, { passive: false });

viewer.addEventListener('dblclick', (e) => {
  if (Date.now() - lastTouchEndAt < 500 || onCtrl(e.target)) return;
  toggleZoomAt(e.clientX, e.clientY);
});

viewer.addEventListener('mousedown', (e) => {
  if (e.button !== 0 || onCtrl(e.target) || zScale <= 1.01) return;
  mouseDrag = { x: e.clientX, y: e.clientY, tx: zTx, ty: zTy, moved: 0 };
  e.preventDefault();
});
window.addEventListener('mousemove', (e) => {
  if (!mouseDrag) return;
  const dx = e.clientX - mouseDrag.x;
  const dy = e.clientY - mouseDrag.y;
  mouseDrag.moved = Math.max(mouseDrag.moved, Math.abs(dx) + Math.abs(dy));
  zTx = mouseDrag.tx + dx;
  zTy = mouseDrag.ty + dy;
  clampPan();
  applyZoom();
});
window.addEventListener('mouseup', () => {
  if (!mouseDrag) return;
  if (mouseDrag.moved >= 4) suppressClickUntil = Date.now() + 300;
  mouseDrag = null;
});

window.addEventListener('resize', () => {
  if (!viewer.hidden) { clampPan(); applyZoom(); }
});
fullImg.addEventListener('load', () => {
  if (!viewer.hidden) { clampPan(); applyZoom(); }
});

btnRefresh.addEventListener('click', () => load(true));
document.addEventListener('visibilitychange', () => {
  if (!document.hidden) load(true);
});

load();
