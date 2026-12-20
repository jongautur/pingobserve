// SPDX-License-Identifier: AGPL-3.0-or-later
// SmokePing-style graph: grey "smoke" bands for the RTT spread, a median line,
// and packet loss as red bars on a 0–100% right-hand axis.
// Mounts on every #chart element and every [data-chart] (several small graphs on a host page),
// including ones htmx swaps in later (monitor tabs). Range and location buttons and the stats are
// looked up in the nearest [data-chart-scope], or the page.
(function () {
function mount(el) {
  if (el.dataset.mounted) return;
  el.dataset.mounted = '1';
  const mid = el.dataset.monitor;
  const seriesUrl = el.dataset.seriesUrl || `/api/monitors/${mid}/series`;
  const scope = el.closest('[data-chart-scope]') || document;
  const statsEl = scope.querySelector('#stats');
  const height = Number(el.dataset.height) || 340;
  const t = JSON.parse(el.dataset.i18n || '{}');
  const tr = (k, fallback) => t[k] || fallback;
  const css = getComputedStyle(document.documentElement);
  const c = name => css.getPropertyValue(name).trim();
  let plot = null;
  let range = el.dataset.range || '3h';
  let probe = el.dataset.probe || '';

  const fmtMs = (u, v) => v == null ? '–' : v.toFixed(1) + ' ms';
  const fmtPct = (u, v) => v == null ? '–' : v.toFixed(0) + ' %';
  const hidden = label => ({ label, stroke: 'transparent', width: 0, points: { show: false }, value: fmtMs });

  function yMax(d) {
    // Scale on the 90th percentile so single outliers don't flatten the graph.
    let m = 0;
    for (let i = 0; i < d.t.length; i++) {
      const v = d.p90[i] ?? d.median[i];
      if (v != null && v > m) m = v;
    }
    return Math.max(1, m * 1.4);
  }

  function render(j) {
    const d = j.data;
    const data = [d.t, d.min, d.max, d.p10, d.p90, d.p25, d.p75, d.median, d.loss];
    const axis = { stroke: c('--muted'), grid: { stroke: c('--grid'), width: 1 }, ticks: { stroke: c('--grid') } };
    const opts = {
      width: el.clientWidth,
      height,
      cursor: { drag: { x: true, y: false } },
      scales: {
        x: { time: true, range: [j.start, j.end] },
        y: { range: () => [0, yMax(d)] },
        loss: { range: [0, 100] },
      },
      series: [
        {},
        hidden('min'), hidden('max'), hidden('p10'), hidden('p90'), hidden('p25'), hidden('p75'),
        { label: tr('median', 'median'), stroke: c('--median'), width: 2, points: { show: false }, value: fmtMs },
        {
          label: tr('loss', 'loss'), scale: 'loss', stroke: c('--loss'), fill: c('--loss-fill'), width: 1,
          paths: uPlot.paths.bars({ size: [0.9, 10] }), points: { show: false }, value: fmtPct,
        },
      ],
      bands: [
        { series: [2, 1], fill: c('--smoke1') },
        { series: [4, 3], fill: c('--smoke2') },
        { series: [6, 5], fill: c('--smoke3') },
      ],
      axes: [
        axis,
        { ...axis, label: 'ms', size: 60 },
        { ...axis, scale: 'loss', side: 1, label: 'loss %', grid: { show: false }, size: 50 },
      ],
      legend: { live: true, show: height >= 200 },
      hooks: {
        // Shade maintenance periods behind the data.
        drawClear: [u => {
          const ctx = u.ctx;
          ctx.save();
          ctx.fillStyle = c('--maint') || 'rgba(234, 179, 8, 0.08)';
          for (const w of j.maintenance || []) {
            const x0 = u.valToPos(Math.max(w.start, j.start), 'x', true);
            const x1 = u.valToPos(Math.min(w.end, j.end), 'x', true);
            if (x1 > x0) ctx.fillRect(x0, u.bbox.top, x1 - x0, u.bbox.height);
          }
          ctx.restore();
        }],
      },
    };
    if (plot) plot.destroy();
    plot = new uPlot(opts, data, el);
    renderStats(j);
  }

  function renderStats(j) {
    if (!statsEl) return;
    const s = j.stats || {};
    const f = v => v == null ? '–' : v.toFixed(1) + ' ms';
    const lossTxt = s.avg_loss == null ? '–' : s.avg_loss.toFixed(2) + ' %';
    const rows = [
      ['rounds', 'Rounds', s.rounds ?? 0],
      ['avg_median', 'Avg median', f(s.avg_median)],
      ['best', 'Best', f(s.best)],
      ['worst', 'Worst', f(s.worst)],
      ['avg_loss', 'Avg loss', lossTxt],
      ['rounds_with_loss', 'Rounds with loss', s.rounds_with_loss ?? 0],
      ['uptime', 'Uptime', s.uptime == null ? '–' : Number(s.uptime).toFixed(3) + ' %'],
    ];
    statsEl.replaceChildren(...rows.map(([key, fallback, value]) => {
      const div = document.createElement('div');
      const label = document.createElement('span');
      const val = document.createElement('b');
      label.textContent = tr(key, fallback);
      val.textContent = value;
      div.append(label, val);
      return div;
    }));
  }

  async function load() {
    if (probe === 'all') return loadOverlay();
    const res = await fetch(`${seriesUrl}?range=${encodeURIComponent(range)}${probe ? '&probe=' + probe : ''}`);
    if (res.status === 401) { location.href = '/login'; return; }
    if (!res.ok) return;
    render(await res.json());
  }

  // Compare locations: one median line per probe, on a shared time axis.
  const OVERLAY_COLORS = ['#22c55e', '#60a5fa', '#f59e0b', '#e879f9', '#2dd4bf', '#f87171', '#a3e635', '#c084fc'];

  async function loadOverlay() {
    const buttons = [...scope.querySelectorAll('#probes button')].filter(b => b.dataset.probe !== 'all');
    const results = await Promise.all(buttons.map(async b => {
      const res = await fetch(`${seriesUrl}?range=${encodeURIComponent(range)}&probe=${b.dataset.probe}`);
      if (res.status === 401) { location.href = '/login'; return null; }
      return res.ok ? { name: b.textContent, j: await res.json() } : null;
    }));
    const ok = results.filter(r => r && r.j.data.t.length);
    if (!ok.length) return;
    const data = uPlot.join(ok.map(r => [r.j.data.t, r.j.data.median]));
    const first = ok[0].j;
    let top = 1;
    for (const r of ok) for (const v of r.j.data.p90) if (v != null && v > top) top = v;
    const axis = { stroke: c('--muted'), grid: { stroke: c('--grid'), width: 1 }, ticks: { stroke: c('--grid') } };
    const opts = {
      width: el.clientWidth,
      height,
      cursor: { drag: { x: true, y: false } },
      scales: { x: { time: true, range: [first.start, first.end] }, y: { range: () => [0, top * 1.4] } },
      series: [{}, ...ok.map((r, i) => ({
        label: r.name, stroke: OVERLAY_COLORS[i % OVERLAY_COLORS.length], width: 2, spanGaps: true,
        points: { show: false }, value: fmtMs,
      }))],
      axes: [axis, { ...axis, label: 'ms', size: 60 }],
      legend: { live: true },
    };
    if (plot) plot.destroy();
    plot = new uPlot(opts, data, el);
    const f = v => v == null ? '–' : v.toFixed(1) + ' ms';
    if (statsEl) statsEl.replaceChildren(...ok.map(r => {
      const div = document.createElement('div');
      const label = document.createElement('span');
      const val = document.createElement('b');
      const s = r.j.stats || {};
      label.textContent = r.name;
      val.textContent = `${f(s.avg_median)} · ${s.avg_loss == null ? '–' : s.avg_loss.toFixed(2) + ' %'}`;
      div.append(label, val);
      return div;
    }));
  }

  function select(r) {
    range = r;
    scope.querySelectorAll('#ranges button').forEach(b => b.classList.toggle('on', b.dataset.range === r));
    load();
  }

  scope.querySelectorAll('#ranges button').forEach(b => b.addEventListener('click', () => select(b.dataset.range)));
  scope.querySelectorAll('#probes button').forEach(b => b.addEventListener('click', () => {
    probe = b.dataset.probe;
    scope.querySelectorAll('#probes button').forEach(x => x.classList.toggle('on', x === b));
    load();
  }));
  const onResize = () => plot && el.isConnected && plot.setSize({ width: el.clientWidth, height });
  window.addEventListener('resize', onResize);
  select(range);
  const timer = setInterval(() => {
    if (!el.isConnected) { clearInterval(timer); window.removeEventListener('resize', onResize); return; }
    load();
  }, 30000);
}

const mountAll = (root) => {
  if (root.matches && root.matches('#chart, [data-chart]')) mount(root);
  if (root.querySelectorAll) root.querySelectorAll('#chart, [data-chart]').forEach(mount);
};
mountAll(document);
document.addEventListener('htmx:load', (e) => mountAll(e.target));
})();
