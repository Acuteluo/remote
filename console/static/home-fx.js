/* 主页一次性入场动效：卡片扫光 / 信息条错峰弹出 / CPU 核格波浪进入。
   只在元素第一次进入视野时触发一次；数值刷新不触发动画。本文件删掉即可回退。 */
'use strict';
(() => {
  const reduce = window.matchMedia &&
    window.matchMedia('(prefers-reduced-motion: reduce)').matches;
  if (reduce) return;
  const root = document.querySelector('.wrap') || document.body;
  const seen = new WeakSet();
  const hasIO = typeof IntersectionObserver === 'function';

  function trigger(el) {
    if (el.classList.contains('card')) el.classList.add('fx-enter');
    else if (el.classList.contains('chip')) el.classList.add('fx-in');
    else if (el.classList.contains('c')) el.classList.add('fx-cell');
    else if (el.matches && el.matches('.quick > a')) el.classList.add('fx-enter');
  }

  const io = hasIO ? new IntersectionObserver((entries, obs) => {
    for (const en of entries) {
      if (!en.isIntersecting) continue;
      trigger(en.target);
      obs.unobserve(en.target);
    }
  }, { rootMargin: '0px 0px -5% 0px', threshold: 0.08 }) : null;

  function observe(el) {
    if (!el || el.nodeType !== 1 || seen.has(el)) return;
    seen.add(el);
    if (el.classList.contains('c') && el.parentElement) {
      const cells = el.parentElement.querySelectorAll('.c');
      el.style.setProperty('--ci', String(Array.prototype.indexOf.call(cells, el)));
    }
    if (io) io.observe(el);
    else trigger(el);
  }

  const SELECTOR = '.card, .chip, .cores .c, .quick > a';
  function prepare(node) {
    if (!node || node.nodeType !== 1) return;
    if (node.matches && node.matches(SELECTOR)) observe(node);
    if (node.querySelectorAll) node.querySelectorAll(SELECTOR).forEach(observe);
  }

  prepare(root);
  const mo = new MutationObserver((muts) => {
    for (const m of muts) {
      if (m.type === 'childList') {
        m.addedNodes.forEach((n) => { if (n.nodeType === 1) prepare(n); });
      }
    }
  });
  mo.observe(root, { childList: true, subtree: true });
})();
