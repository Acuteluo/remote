// 只读本机汇总。按控制台所在时区显示，浏览器时区不参与分桶。
(() => {
  const card = document.getElementById('traffic');
  if (!card) return;
  const el = id => document.getElementById('tr-' + id);
  const tabs = card.querySelectorAll('[data-view]');
  const slider = el('select');
  let data, timer, request, visible = false;
  let view = 'minutes', requestedView = view, direction = 1, day = '', hour = null, selected = null;

  function bytes(n) {
    const units = ['B', 'KiB', 'MiB', 'GiB', 'TiB'];
    let i = 0;
    while (n >= 1024 && i < units.length - 1) { n /= 1024; i++; }
    return n.toFixed(i ? (n >= 100 ? 1 : 2) : 0) + ' ' + units[i];
  }

  function change(next, date = '', h = null) {
    requestedView = next;
    day = date;
    hour = h;
    selected = null;
    load();
  }

  // 只在主动切换时短暂过渡，不在 5 秒采样刷新或拖动时重播。
  function revealPlot() {
    if (window.matchMedia('(prefers-reduced-motion: reduce)').matches) return;
    el('svg').animate?.([{ opacity: .35, transform: 'translateY(4px)' },
      { opacity: 1, transform: 'none' }], { duration: 190, easing: 'ease-out' });
  }

  function draw() {
    if (!data || card.classList.contains('collapsed')) return;
    const svg = el('svg'), width = svg.clientWidth;
    if (!width) return;
    const rows = data[view], line = view === 'minutes';
    const sum = i => rows.reduce((total, row) => total + row[i], 0);
    const tx = sum(1), rx = sum(2);
    const date = data.day;
    const dayIndex = data.days.findIndex(r => r[0] === date);
    const recent = line && data.hour === null;
    const label = t => view === 'days' ? t.slice(5) : t;
    const first = rows[0][0], last = rows[rows.length - 1][0];
    el('period').textContent = view === 'days' ? label(first) + ' 至 ' + label(last)
      : !line ? date : recent ? first + ' – ' + last : date.slice(5) + ' · ' + first + ' – ' + last;
    el('prev').hidden = el('next').hidden = view === 'days' || recent;
    el('prev').disabled = dayIndex === 0 && (!line || data.hour === 0);
    el('next').disabled = dayIndex === 6 && (!line || data.hour >= Number(data.now.slice(0, 2)));
    tabs.forEach(b => {
      b.setAttribute('aria-pressed', String(b.dataset.view === view));
      if (b.dataset.view === 'minutes') b.textContent = line && !recent ? '分时明细' : '近一小时';
    });
    for (const [id, i, total] of [['tx', 1, tx], ['rx', 2, rx]]) {
      el(id).setAttribute('aria-pressed', String(direction === i));
      el(id).querySelector('b').textContent = sum(3) ? bytes(total) : '—';
    }
    el('kind').textContent = (direction === 1 ? '出站' : '入站') + (line ? '累计 · 每分钟' : view === 'days' ? '用量 · 每天' : '用量 · 每小时');
    el('cost').textContent = sum(3) ? '出站估算 ¥' + (tx / 2 ** 30 * data.price).toFixed(3) : '';
    // 空桶保留缺口，不能把断采或未来时段画成零用量。
    let total = 0, latest = -1;
    const values = rows.map((r, i) => {
      if (!r[3]) return null;
      latest = i;
      total += r[direction];
      return line ? total : r[direction];
    });
    const index = selected === null ? Math.max(0, latest) : selected;
    const row = rows[index];
    slider.max = rows.length - 1;
    slider.value = index;
    const coverage = Math.round(row[3]);
    const span = line ? 60 : view === 'hours' ? 3600 : 86400;
    const partial = row[3] && coverage < span - 1;
    const duration = coverage < 60 ? coverage + ' 秒' : coverage < 3600 ? Math.floor(coverage / 60) + ' 分'
      : Math.floor(coverage / 3600) + ' 时 ' + Math.floor(coverage % 3600 / 60) + ' 分';
    const title = row[0] + (partial ? ' · 已采 ' + duration : '');
    el('value').textContent = latest < 0 ? '本时段暂无样本' : title + '\n' + (!row[3] ? '暂无样本'
      : '↑ ' + bytes(row[1]) + '　↓ ' + bytes(row[2]) + (line ? '\n累计 ' + bytes(values[index]) : ''));
    slider.setAttribute('aria-valuetext', el('value').textContent);
    el('open').hidden = recent || (!line && !row[3]);
    el('open').textContent = line ? '回到实时' : view === 'days' ? '查看分时 ›' : '查看分钟 ›';
    el('note').textContent = '点按或拖动查看明细 · 整张网卡收发量，每 5 秒采样。仅汇总已记录时段，空缺不补算。';

    const left = 48, right = width - 7, bottom = 127, height = 114;
    const step = (right - left) / rows.length;
    const x = i => left + (i + .5) * step;
    const peak = Math.max(2, ...values);
    const y = v => bottom - v / peak * height;
    let html = '';
    for (const f of [0, .5, 1]) {
      const yy = y(peak * f);
      const tick = f ? bytes(peak * f).replace(/(\d+\.\d)\d? /, '$1').replace('iB', '') : '0';
      html += `<path d="M${left} ${yy}H${right}" stroke="currentColor" opacity=".16"/><text x="0" y="${yy+3}" fill="var(--dim)">${tick}</text>`;
    }
    const ticks = width > 420 || (view === 'days' && width > 300) ? 6 : 3;
    for (let j = 0; j <= ticks; j++) {
      const i = Math.round((rows.length - 1) * j / ticks);
      const pos = Math.max(left, Math.min(width - 16, x(i)));
      html += `<text x="${pos}" y="147" text-anchor="middle" fill="var(--dim)">${label(rows[i][0])}</text>`;
    }
    html += `<path d="M${x(index)} 10V${bottom}" stroke="var(--fg)" opacity=".5" stroke-dasharray="3 3"/>`;
    let path = '';
    values.forEach((v, i) => {
      if (v === null) return;
      const xx = x(i), yy = y(v);
      if (line) {
        path += (values[i-1] == null ? 'M' : 'L') + xx + ' ' + yy;
        if (i === index || values[i-1] == null || values[i+1] == null)
          html += `<circle cx="${xx}" cy="${yy}" r="${i === index ? 4 : 2}" fill="var(--acc)"/>`;
      } else {
        const w = Math.min(40, step * .7), h = Math.max(2, bottom - yy);
        html += `<rect x="${xx-w/2}" y="${bottom-h}" width="${w}" height="${h}" rx="2" fill="var(--acc)" opacity="${i === index ? 1 : .6}"/>`;
      }
    });
    if (path) html += `<path d="${path}" stroke="var(--acc)" stroke-width="2" fill="none"/>`;
    svg.innerHTML = html;
  }

  function move(delta) {
    if (!data) return;
    const i = data.days.findIndex(r => r[0] === data.day);
    const h = view === 'hours' ? null : data.hour + delta;
    const offset = h === null ? delta : Math.floor(h / 24);
    if (!data.days[i + offset]) return;
    change(view, data.days[i + offset][0], h === null ? null : (h + 24) % 24);
  }
  tabs.forEach(b => b.onclick = () => change(b.dataset.view));
  el('prev').onclick = () => move(-1);
  el('next').onclick = () => move(1);
  for (const [id, next] of [['tx', 1], ['rx', 2]]) {
    el(id).onclick = () => {
      if (direction === next) return;
      direction = next;
      draw();
      revealPlot();
    };
  }
  slider.oninput = () => { selected = Number(slider.value); draw(); };
  el('open').onclick = () => {
    if (!data) return;
    const i = Number(slider.value);
    if (view === 'days') change('hours', data.days[i][0]);
    else if (view === 'hours') change('minutes', data.day, i);
    else change('minutes');
  };

  async function load() {
    clearTimeout(timer);
    request?.abort();
    const current = request = new AbortController();
    const timeout = setTimeout(() => current.abort(), 8000);
    try {
      const params = new URLSearchParams({ day, hour: hour ?? '' });
      const res = await fetch('/api/traffic/history?' + params, { signal: current.signal, cache: 'no-store' });
      if (res.status === 404 || res.redirected) return;
      const result = await res.json();
      if (request !== current) return;
      if (result.disabled) { data = null; card.hidden = true; return; }
      card.hidden = false;
      if (!result.ok) {
        el('status').textContent = result.err;
        if (!data) card.querySelector('.tr-body').hidden = true;
        return;
      }
      card.querySelector('.tr-body').hidden = false;
      if (selected !== null && data && view === requestedView) {
        const oldLabel = data[view][selected][0];
        const nextIndex = result[view].findIndex(r => r[0] === oldLabel);
        selected = nextIndex < 0 ? null : nextIndex;
      }
      const changed = data && (view !== requestedView || data.day !== result.day || data.hour !== result.hour);
      view = requestedView;
      data = result;
      el('status').textContent = data.error ? '本地记录异常' : data.live.ok
        ? bytes(data.live.rate_kbps * 125) + '/s ↑' : data.live.err;
      draw();
      if (changed) revealPlot();
    } catch {
      if (request === current && !document.hidden) {
        card.hidden = false;
        el('status').textContent = '读取失败，稍后重试';
        if (!data) card.querySelector('.tr-body').hidden = true;
      }
    } finally {
      clearTimeout(timeout);
      if (request === current && visible && !card.hidden && !document.hidden && !card.classList.contains('collapsed'))
        timer = setTimeout(load, 5000);
    }
  }
  function sync() {
    clearTimeout(timer);
    if (visible && !document.hidden && !card.classList.contains('collapsed')) load();
    else if (!card.hidden) { const old = request; request = null; old?.abort(); }
  }
  new IntersectionObserver(([entry]) => { visible = entry.isIntersecting; sync(); },
    { rootMargin: '120px' }).observe(card);
  new MutationObserver(sync).observe(card, { attributes: true, attributeFilter: ['class'] });
  new ResizeObserver(draw).observe(el('plot'));
  document.addEventListener('visibilitychange', sync);
  load();
})();
