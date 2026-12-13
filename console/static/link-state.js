// 两页只显示当前设备路径。定期刷新不能调用会重选画质的 fetchLinkPath。
(() => {
  const el = document.querySelector('.topbar .link-state');
  if (!el) return;
  const labels = { direct: 'Direct', 'peer-relay': 'Peer Relay', derp: 'DERP' };
  const home = el.id === 'link-state';
  const title = el.textContent;
  const fsInfo = document.getElementById('vnc-fs-info');
  let timer, titleTimer, showingPath = false, revision = 0;
  function renderLabel() {
    const label = labels[el.dataset.path];
    el.textContent = home ? (label || '—') : (showingPath && label ? label : title);
  }
  function show(path) {
    revision++;
    if (path === 'local') path = 'direct';
    if (el.dataset.path === (path || '')) return;
    el.dataset.path = path || '';
    // 全屏统计行只同步配色，文字仍由 renderFsInfo 更新。
    if (fsInfo) fsInfo.dataset.path = el.dataset.path;
    renderLabel();
  }
  window.showLinkState = show;

  async function refresh() {
    const current = ++revision;
    const controller = new AbortController();
    const timeout = setTimeout(() => controller.abort(), 6000);
    try {
      const res = await fetch('/api/path', { cache: 'no-store', signal: controller.signal });
      const data = res.ok ? await res.json() : null;
      if (current === revision) show(data?.path);
    } catch {
      if (current === revision) show();
    } finally {
      clearTimeout(timeout);
    }
  }
  function resume(initial = false) {
    clearInterval(timer);
    clearInterval(titleTimer);
    revision++;
    if (document.hidden) return;
    // 桌面首次连接已有路径请求。每 5 秒仅切换文字，不额外请求网络。
    if (home || !initial) refresh();
    if (!home) {
      showingPath = false;
      renderLabel();
      titleTimer = setInterval(() => {
        showingPath = !showingPath;
        renderLabel();
      }, 5000);
    }
    timer = setInterval(refresh, 10000);
  }
  document.addEventListener('visibilitychange', () => resume());
  window.addEventListener('online', () => { if (home && !document.hidden) refresh(); });
  window.addEventListener('offline', () => show());
  resume(true);
})();
