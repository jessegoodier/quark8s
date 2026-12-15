// /quark8s/admin/resources (resources.go): charts (uPlot), the workspaces table and storage. Everything comes from the
// three JSON endpoints next to the page. Names in the data are put on the page with textContent only.
(() => {
  const $ = id => document.getElementById(id);
  if (!$('window')) return; // Prometheus isn't set up
  const base = '/quark8s/admin/resources/';
  const el = (tag, props, ...kids) => {
    const e = Object.assign(document.createElement(tag), props);
    e.append(...kids);
    return e;
  };
  const store = {
    get(k, def) { try { return JSON.parse(localStorage.getItem('quark8s.admin.resources.' + k)) ?? def; } catch { return def; } },
    set(k, v) { try { localStorage.setItem('quark8s.admin.resources.' + k, JSON.stringify(v)); } catch { /* private window */ } },
  };

  // ---- Formats

  const num = (v, d) => v.toLocaleString('en-US', { maximumFractionDigits: d });
  const bytes = v => {
    let i = 0;
    for (v = Math.abs(v) < 1 ? 0 : v; Math.abs(v) >= 1024 && i < 5; i++) v /= 1024;
    return num(v, Math.abs(v) < 10 && i > 2 ? 1 : 0) + ' ' + ['B', 'KiB', 'MiB', 'GiB', 'TiB', 'PiB'][i];
  };
  const cores = v => num(v, v < 0.1 ? 3 : v < 1 ? 2 : 1);
  const pct = v => num(v, v < 10 ? 1 : 0) + '%';
  const stamp = t => new Date(t * 1000).toLocaleString([], { month: 'short', day: 'numeric', hour: 'numeric', minute: '2-digit' });
  const ago = iso => {
    const m = (Date.now() - new Date(iso)) / 60000;
    return m < 1 ? 'just now' : m < 60 ? Math.floor(m) + 'm ago' : m < 2880 ? Math.floor(m / 60) + 'h ago' : Math.floor(m / 1440) + 'd ago';
  };
  const severity = share => share >= 0.9 ? 'bad' : share >= 0.75 ? 'warn' : '';
  const meter = (share, cls = severity(share)) => {
    const fill = el('span');
    fill.style.width = Math.min(share * 100, 100) + '%';
    return el('div', { className: 'meter ' + cls }, fill);
  };

  // ---- State: what is being looked at is in the URL, so a view can be shared

  const groups = {
    workspace: [['each', 'Nothing (each workspace)'], ['persona', 'Persona'], ['user', 'User'], ['node', 'Node']],
    pod: [['each', 'Nothing (each pod)'], ['namespace', 'Namespace']],
    node: [['each', 'Nothing (each node)']],
  };
  const params = new URLSearchParams(location.search);
  const pick = (k, allowed, def) => allowed.includes(params.get(k)) ? params.get(k) : def;
  const state = {
    window: pick('window', ['24h', '7d', '30d', '90d'], '24h'),
    level: pick('level', Object.keys(groups), 'workspace'),
    style: pick('style', ['stacked', 'lines'], 'stacked'),
  };
  state.group = pick('group', groups[state.level].map(g => g[0]), 'each');
  const saveState = () => history.replaceState(null, '', '?' + new URLSearchParams(state));

  const segment = (id, key, changed) => {
    const paint = () => { for (const b of $(id).children) b.setAttribute('aria-pressed', b.dataset.v === state[key]); };
    $(id).addEventListener('click', e => {
      const v = e.target.dataset.v;
      if (!v || v === state[key]) return;
      state[key] = v;
      paint();
      changed();
      saveState();
    });
    paint();
  };

  // ---- Charts

  // Validated for this card color, in this order (colorblind-safe between neighbors). "Other" is gray.
  const palette = ['#338ced', '#e76624', '#00a888', '#d28e05', '#e24d8b', '#0aac23', '#9887ef', '#eb6263'];
  const gray = '#8d96a0', grid = '#21262d';
  // A name keeps its color while the page is open, whatever window it is in; a chart never shows one color twice.
  const slots = {};
  const colorsFor = (scope, names) => {
    const known = slots[scope] ??= new Map(), used = new Set(), out = new Map();
    for (const n of names) if (known.has(n) && !used.has(known.get(n))) { out.set(n, known.get(n)); used.add(known.get(n)); }
    for (const n of names) {
      if (out.has(n)) continue;
      const free = palette.findIndex((_, i) => !used.has(i));
      out.set(n, free);
      used.add(free);
      known.set(n, free);
    }
    return n => n === 'Other' ? gray : palette[out.get(n)] ?? gray;
  };
  const alpha = (hex, a) => hex + Math.round(a * 255).toString(16).padStart(2, '0');

  const charts = {}; // element id -> uPlot
  let zoomed = false;
  const fit = u => u.setSize({ width: u.root.parentElement.clientWidth, height: 260 });
  new ResizeObserver(() => Object.values(charts).forEach(fit)).observe(document.querySelector('main'));

  // draw replaces the chart in #id. series: [{name, color, values}]; opts: fmt, max (fixed top), stacked, limit, binary, sync.
  const draw = (id, data, series, opts) => {
    const box = $(id);
    charts[id]?.destroy();
    delete charts[id];
    box.replaceChildren();
    if (!series.some(s => s.values?.some(v => v != null))) {
      box.append(el('div', { className: 'empty', textContent: opts.empty || 'No data in this window.' }));
      return;
    }
    const xs = Array.from({ length: data.N }, (_, i) => data.Start + i * data.Step);
    let lines = series.map(s => ({ ...s, plot: s.values }));
    if (opts.stacked) { // each line is the sum up to it; drawn from the top one down, so every fill ends at the next line
      let below = null;
      lines = lines.map(s => {
        const prev = below;
        below = xs.map((_, i) => series.some(t => t.values[i] != null) ? (prev?.[i] ?? 0) + (s.values[i] ?? 0) : null);
        return { ...s, plot: below };
      }).reverse();
    }
    if (opts.limit?.some(v => v != null)) lines.push({ name: opts.limitName, color: gray, plot: opts.limit, values: opts.limit, dash: [6, 4] });
    const filled = opts.stacked || series.length === 1;
    const tip = el('div', { className: 'tip', hidden: true });
    const showTip = u => {
      const i = u.cursor.idx;
      tip.hidden = i == null || u.cursor.left < 0;
      if (tip.hidden) return;
      const rows = lines.map((s, k) => ({ s, k, v: s.values[i] })).filter(r => r.v != null && u.series[r.k + 1].show);
      if (!opts.stacked) rows.sort((a, b) => b.v - a.v);
      tip.replaceChildren(el('div', { className: 'when', textContent: stamp(xs[i]) }), ...rows.map(({ s, v }) => {
        const key = el('span', { className: 'key' });
        key.style.background = s.color;
        return el('div', { className: 'r' }, key, el('b', { textContent: opts.fmt(v) }), el('span', { className: 'nm', textContent: s.name }));
      }));
      if (!rows.length) tip.append('No data');
      const x = u.over.offsetLeft + u.cursor.left, w = tip.offsetWidth;
      tip.style.left = (x + 14 + w > box.clientWidth ? Math.max(x - w - 14, 0) : x + 14) + 'px';
      tip.style.top = u.over.offsetTop + 8 + 'px';
    };
    const axis = { stroke: gray, grid: { stroke: grid, width: 1 }, ticks: { show: false }, font: '11px ' + getComputedStyle(document.body).fontFamily };
    const gib = [0.0625, 0.125, 0.25, 0.5, 1, 2, 4, 8, 16, 32, 64, 128, 256, 512, 1024, 2048].map(g => g * 2 ** 30);
    const u = new uPlot({
      width: box.clientWidth, height: 260, padding: [12, 8, 0, 0],
      cursor: { sync: opts.sync ? { key: opts.sync } : undefined, drag: { x: true, y: false }, points: { size: 8 }, y: false },
      scales: { x: { range: (_, lo, hi) => [lo, hi] }, y: { range: (_, lo, hi) => [0, opts.max ?? Math.max(hi * 1.08, 1e-3)] } },
      axes: [{ ...axis, space: 70 }, { ...axis, size: 64, values: (_, vs) => vs.map(v => opts.fmt(v)), ...(opts.binary ? { incrs: gib } : {}) }],
      series: [{}, ...lines.map(s => ({
        label: s.name, stroke: s.color, width: 2, dash: s.dash, spanGaps: false, points: { show: data.N < 4 },
        fill: filled && !s.dash ? alpha(s.color, opts.stacked ? 0.35 : 0.1) : undefined,
      }))],
      bands: opts.stacked ? series.slice(1).map((_, i) => ({ series: [i + 1, i + 2] })) : [],
      hooks: {
        setCursor: [showTip],
        setScale: [(u, key) => { if (key === 'x' && u.data) zoomed = u.scales.x.min > xs[0] || u.scales.x.max < xs.at(-1); }],
      },
    }, [xs, ...lines.map(s => s.plot)], box);
    box.append(tip);
    charts[id] = u;
  };

  // ---- Usage

  let usage = null;
  const hidden = new Set(); // series names switched off in the legend
  const drawUsage = () => {
    if (!usage) return;
    // "Other" is a sum, which next to single lines would look like the biggest of them.
    const stacked = state.style === 'stacked', drawn = c => c.Series.filter(s => stacked || !s.Other);
    const names = [...new Set([...drawn(usage.Memory), ...drawn(usage.CPU)].map(s => s.Name))];
    const color = colorsFor(state.level + state.group, names.filter(n => n !== 'Other'));
    const opts = { stacked, sync: 'usage', limitName: usage.LimitName,
      empty: state.level === 'workspace' ? 'No workspace has run in this window, or Prometheus does not scrape atelet.' : undefined };
    $('memnote').textContent = 'Working set, ' + (stacked ? 'average over' : 'peak in') + ' each interval';
    const memory = { ...usage.Memory, Series: stacked ? usage.MemoryMean : usage.Memory.Series };
    for (const [id, c, more] of [['mem', memory, { fmt: bytes, binary: true }], ['cpu', usage.CPU, { fmt: cores }]]) {
      const series = drawn(c).filter(s => !hidden.has(s.Name)).map(s => ({ name: s.Name, color: color(s.Name), values: s.Values }));
      draw(id, usage, series, { ...opts, ...more, limit: $('limit').checked ? c.Limit : null });
    }
    const other = usage.Memory.Series.find(s => s.Other) ?? usage.CPU.Series.find(s => s.Other);
    $('legend').replaceChildren(...names.map(n => {
      const key = el('span', { className: 'key' });
      key.style.background = color(n);
      const b = el('button', { type: 'button', title: 'Show or hide' }, key, n === 'Other' ? `Other (${other?.Count})` : n);
      b.setAttribute('aria-pressed', !hidden.has(n));
      b.addEventListener('click', () => { if (!hidden.delete(n)) hidden.add(n); drawUsage(); });
      return b;
    }));
    if (other && !stacked) $('legend').append(el('span', { className: 'note', textContent: `${other.Count} smaller not drawn` }));
  };

  // ---- Summary

  const tile = (label, value, unit, sub, share) => {
    const t = el('div', { className: 'card kpi' }, el('div', { className: 'label', textContent: label }),
      el('div', { className: 'value' }, value, el('small', { textContent: unit ? ' ' + unit : '' })), el('div', { className: 'sub', textContent: sub }));
    if (share != null) t.append(meter(share));
    return t;
  };
  let wsData = null, storageData = null;
  const drawSummary = () => {
    const tiles = [];
    if (wsData) {
      const T = wsData.Total, rows = wsData.Rows ?? [], registered = rows.filter(r => r.Names);
      const running = registered.filter(r => r.State === 'running').length;
      const workers = Object.entries(T.Workers ?? {}).filter(([, n]) => n > 0).map(([s, n]) => n + ' ' + s.replace('_', ' ')).join(', ');
      tiles.push(tile('Workspaces running', String(running), 'of ' + registered.length, workers ? 'Workers: ' + workers : 'Workers: none reported'));
      const use = (label, now, peak, limit, fmt, unit) => tile(label, peak == null ? '–' : fmt(peak), limit == null ? unit : 'of ' + fmt(limit) + unit,
        now == null ? 'Nothing running now' : fmt(now) + unit + ' now', peak != null && limit ? peak / limit : null);
      tiles.push(use('Workspace memory, peak', T.MemNow, T.MemPeak, T.MemLimit, bytes, ''));
      tiles.push(use('Workspace CPU, peak', T.CPUNow, T.CPUPeak, T.CPULimit, cores, ' cores'));
      const nodeHours = Object.values(T.NodeHours ?? {}).reduce((a, h) => a + h, 0);
      if (nodeHours > 0) {
        const hrs = h => num(h, h < 10 ? 1 : 0);
        const types = Object.entries(T.NodeHours).sort((a, b) => b[1] - a[1]).map(([t, h]) => `${hrs(h)} h ${t || 'unknown type'}`).join(', ');
        const priced = nodeHours - (T.NodeUnpricedHours ?? 0) > 1e-6;
        const days = ((wsData.N - 1) * wsData.Step) / 86400;
        if (priced) {
          tiles.push(tile('Node cost, est.', '$' + T.NodeUSD.toFixed(2), days >= 1 ? `$${(T.NodeUSD / days).toFixed(2)}/day` : 'on-demand',
            types + (T.NodeUnpricedHours > 0 ? ` · ${hrs(T.NodeUnpricedHours)} h not priced` : '') + ' · on-demand list price'));
        } else {
          tiles.push(tile('Node cost, est.', '–', 'not priced', types));
        }
      }
      if (T.NodeCPUBusy != null) tiles.push(tile('Node CPU busy', pct(T.NodeCPUBusy * 100), 'average',
        T.NodeCPURequested == null ? 'of all node cores' : pct(T.NodeCPURequested * 100) + ' of allocatable requested by pods now', T.NodeCPUBusy));
      const tight = registered.filter(r => fitOf(r) === 'near limit');
      tiles.push(tile('Near their memory limit', String(tight.length), tight.length === 1 ? 'workspace' : 'workspaces',
        tight.length ? tight.slice(0, 3).map(r => r.User).join(', ') : 'Nobody peaked above 90%'));
    }
    if (storageData) {
      const full = [...(storageData.Disks ?? []), ...(storageData.Volumes ?? [])].filter(v => v.Used != null && v.Size).sort((a, b) => b.Used / b.Size - a.Used / a.Size)[0];
      if (full) tiles.push(tile('Fullest disk', pct(full.Used / full.Size * 100), 'used', full.Name, full.Used / full.Size));
    }
    $('kpis').replaceChildren(...tiles);
  };

  // ---- Workspaces table

  // How a workspace's memory limit suits it. One that hardly ran says nothing.
  const fitOf = r => {
    if (r.MemPeak == null || !r.MemLimit) return '';
    const peak = r.MemPeak / r.MemLimit;
    return peak >= 0.9 ? 'near limit' : peak >= 0.75 ? 'watch' : (r.RunHours ?? 0) >= 1 && (r.MemP95 ?? 0) / r.MemLimit < 0.3 ? 'roomy' : 'ok';
  };
  const fitNames = { 'near limit': 'near', watch: 'watch', roomy: 'roomy', ok: 'ok' };
  const pill = (text, cls) => text ? el('span', { className: 'pill ' + cls, textContent: text }) : '–';
  const sparkline = values => {
    const ns = 'http://www.w3.org/2000/svg', w = 88, h = 22, top = Math.max(...values.map(v => v ?? 0));
    const svg = document.createElementNS(ns, 'svg'), path = document.createElementNS(ns, 'path');
    let d = '', pen = false;
    values.forEach((v, i) => {
      if (v != null) {
        const p = (i / (values.length - 1) * (w - 4) + 2).toFixed(1) + ' ' + (h - 2 - v / (top || 1) * (h - 4)).toFixed(1);
        d += pen ? 'L' + p : 'M' + p + 'h.1'; // the h: a lone sample still shows
      }
      pen = v != null;
    });
    for (const [k, v] of Object.entries({ width: w, height: h, class: 'spark', 'aria-hidden': 'true' })) svg.setAttribute(k, v);
    for (const [k, v] of Object.entries({ d, fill: 'none', stroke: '#4493f8', 'stroke-width': 1.5, 'stroke-linecap': 'round' })) path.setAttribute(k, v);
    svg.append(path);
    return svg;
  };
  const withMeter = (text, share, cls) => share == null ? text : el('div', {}, text, meter(share, cls));
  const nums = rows => fn => { const vs = rows.map(fn).filter(v => v != null); return vs.length ? vs : null; };
  const sum = (rows, k) => nums(rows)(r => r[k])?.reduce((a, b) => a + b, 0) ?? null;
  const most = (rows, k) => { const vs = nums(rows)(r => r[k]); return vs && Math.max(...vs); };

  // One column: how to show it, sort by it and combine it across an aggregate's rows ("sum" or "max"; none: left out).
  const columns = [
    { key: 'User', label: 'User', on: true, cell: r => el('div', {}, el('b', { textContent: r.User }), r.Email ? el('div', { className: 'muted small', textContent: r.Email }) : '') },
    { key: 'Names', label: 'Workspace', on: true, sort: r => (r.Names ?? []).join(), cell: r => r.Names?.join(', ') ?? '–' },
    { key: 'Persona', label: 'Persona', on: true },
    { key: 'State', label: 'State', on: true, cell: r => pill(r.State, r.State) },
    { key: 'MemPeak', label: 'Memory peak', on: true, agg: 'max', fmt: bytes, cell: r => withMeter(bytes(r.MemPeak), r.MemLimit ? r.MemPeak / r.MemLimit : null), tip: 'Highest working set in the window; the bar is its share of the limit' },
    { key: 'MemLimit', label: 'Memory limit', on: true, agg: 'max', fmt: bytes, tip: "Each workspace's limit, from its persona's current template" },
    { key: 'Fit', label: 'Sizing', on: true, sort: fitOf, cell: r => pill(fitOf(r), fitNames[fitOf(r)] ?? ''), tip: 'near limit: peak at 90% or more. watch: 75% or more. roomy: ran an hour or more with p95 under 30%' },
    { key: 'Trend', label: 'Memory trend', on: true, nosort: true, cell: r => r.Trend?.some(v => v != null) ? sparkline(r.Trend) : '–' },
    { key: 'CPUPeak', label: 'CPU peak', on: true, agg: 'max', fmt: cores, cell: r => withMeter(cores(r.CPUPeak), r.CPULimit ? r.CPUPeak / r.CPULimit : null, ''), tip: 'Cores, highest 5-minute average; the bar is its share of the limit (reaching it only slows things down)' },
    { key: 'CPUHours', label: 'CPU hours', on: true, agg: 'sum', fmt: v => num(v, v < 1 ? 2 : 1), tip: 'Core-hours used in the window' },
    { key: 'RunHours', label: 'Hours running', on: true, agg: 'sum', fmt: v => num(v, 1), tip: 'Time it was not suspended' },
    { key: 'MemNow', label: 'Memory now', agg: 'sum', fmt: bytes },
    { key: 'MemP95', label: 'Memory p95', agg: 'max', fmt: bytes, tip: 'While running' },
    { key: 'MemAvg', label: 'Memory average', agg: 'max', fmt: bytes, tip: 'While running' },
    { key: 'CPUNow', label: 'CPU now', agg: 'sum', fmt: cores },
    { key: 'CPULimit', label: 'CPU limit', agg: 'max', fmt: cores },
    { key: 'Resumes', label: 'Resumes', agg: 'sum', fmt: v => num(v, 0) },
    { key: 'ResumeSec', label: 'Resume time', agg: 'max', fmt: v => num(v, 1) + ' s', tip: 'Average seconds to wake from a snapshot' },
    { key: 'SnapshotBytes', label: 'Snapshot size', agg: 'max', fmt: bytes, tip: 'Average, uncompressed' },
    { key: 'Crashes', label: 'Crashes', agg: 'sum', fmt: v => num(v, 0) },
    { key: 'Nodes', label: 'Node', sort: r => (r.Nodes ?? []).join(), cell: r => r.Nodes?.join(', ') ?? '–' },
    { key: 'Template', label: 'Template', cell: r => r.Template ? el('span', { className: 'mono', textContent: r.Template + (r.Outdated ? ' (migrate pending)' : '') }) : '–' },
    { key: 'Status', label: 'Status', cell: r => pill(r.Status, r.Status) },
    { key: 'SSOSeen', label: 'Last sign-in', cell: r => ago(r.SSOSeen) },
    { key: 'LastActive', label: 'Last Bedrock call', cell: r => ago(r.LastActive) },
    { key: 'Spend7d', label: 'Bedrock spend, 7d', agg: 'sum', fmt: v => '$' + v.toFixed(2) },
  ];
  const shown = new Set(store.get('columns', columns.filter(c => c.on).map(c => c.key)));
  let sort = store.get('sort', { key: 'MemPeak', desc: true });
  $('agg').value = store.get('agg', '');

  const groupOf = { persona: r => [r.Persona || '(none)'], user: r => [r.User], node: r => r.Nodes ?? ['(not running)'], state: r => [r.State] };
  const tableView = () => {
    const by = $('agg').value, q = $('q').value.trim().toLowerCase();
    let rows = (wsData?.Rows ?? []).filter(r => !q || [r.User, r.Email, r.Persona, r.State, r.Template, fitOf(r), ...(r.Names ?? []), ...(r.Nodes ?? [])].join(' ').toLowerCase().includes(q));
    let cols = columns.filter(c => shown.has(c.key));
    if (by) {
      const found = new Map();
      for (const r of rows) for (const g of groupOf[by](r)) found.set(g, [...(found.get(g) ?? []), r]);
      rows = [...found].map(([name, rs]) => ({ Group: name, Count: rs.reduce((n, r) => n + (r.Names?.length ?? 0), 0),
        ...Object.fromEntries(columns.filter(c => c.agg).map(c => [c.key, c.agg === 'sum' ? sum(rs, c.key) : most(rs, c.key)])) }));
      cols = [
        { key: 'Group', label: $('agg').selectedOptions[0].textContent, cell: r => el('b', { textContent: r.Group }) },
        { key: 'Count', label: 'Workspaces', agg: 'sum', fmt: v => num(v, 0) },
        ...cols.filter(c => c.agg).map(c => ({ ...c, cell: undefined, label: c.label + (c.agg === 'max' && !c.label.endsWith('peak') ? ' (max)' : ''),
          tip: (c.agg === 'max' ? 'Highest of any workspace in the group' : 'Total for the group') + (c.tip ? '. ' + c.tip : '') })),
      ];
    }
    const s = cols.find(c => c.key === sort.key && !c.nosort) ?? cols.find(c => !c.nosort);
    if (s) {
      const val = s.sort ?? (r => r[s.key]);
      rows = [...rows].sort((a, b) => {
        const x = val(a), y = val(b), none = v => v == null || v === '';
        if (none(x) || none(y)) return none(x) - none(y); // always last
        return (x < y ? -1 : x > y ? 1 : 0) * (sort.desc ? -1 : 1);
      });
    }
    return { rows, cols, sorted: s };
  };
  const drawTable = () => {
    if (!wsData) return;
    const { rows, cols, sorted } = tableView();
    $('ws').tHead.replaceChildren(el('tr', {}, ...cols.map(c => {
      const th = el('th', { className: c.agg ? 'n' : '', title: c.tip ?? '', scope: 'col' });
      if (c.nosort) { th.textContent = c.label; return th; }
      const on = c === sorted;
      if (on) th.setAttribute('aria-sort', sort.desc ? 'descending' : 'ascending');
      const b = el('button', { type: 'button', textContent: c.label + (on ? (sort.desc ? ' ↓' : ' ↑') : '') });
      b.addEventListener('click', () => {
        sort = { key: c.key, desc: on ? !sort.desc : !!c.agg };
        store.set('sort', sort);
        drawTable();
      });
      th.append(b);
      return th;
    })));
    $('ws').tBodies[0].replaceChildren(...rows.map(r => el('tr', {}, ...cols.map(c => {
      const none = r[c.key] == null && !c.sort;
      return el('td', { className: c.agg ? 'n' : '' }, none ? '–' : c.cell ? c.cell(r) : c.fmt ? c.fmt(r[c.key]) : r[c.key] || '–');
    }))));
    if (!rows.length) $('ws').tBodies[0].append(el('tr', {}, el('td', { colSpan: cols.length || 1, className: 'muted', textContent: $('q').value ? 'Nothing matches.' : 'No workspaces yet.' })));
  };
  for (const c of columns) {
    const box = el('input', { type: 'checkbox', checked: shown.has(c.key) });
    box.addEventListener('change', () => {
      if (box.checked) shown.add(c.key); else shown.delete(c.key);
      store.set('columns', [...shown]);
      drawTable();
    });
    $('colmenu').append(el('label', {}, box, c.label));
  }
  $('q').addEventListener('input', drawTable);
  $('agg').addEventListener('change', () => { store.set('agg', $('agg').value); drawTable(); });
  document.addEventListener('click', e => { const m = document.querySelector('details.menu'); if (!m.contains(e.target)) m.open = false; });
  document.addEventListener('keydown', e => { if (e.key === 'Escape') document.querySelector('details.menu').open = false; });
  // What the table shows, with raw numbers (bytes, cores, hours).
  $('csv').addEventListener('click', () => {
    const { rows, cols } = tableView(), out = cols.filter(c => c.key !== 'Trend');
    const quote = v => {
      v = String(v ?? '');
      if (/^[=+\-@\t\r]/.test(v) && isNaN(v)) v = "'" + v; // a spreadsheet would run it as a formula
      return '"' + v.replaceAll('"', '""') + '"';
    };
    const text = [out.map(c => quote(c.label)), ...rows.map(r => out.map(c => quote(c.key === 'Fit' ? fitOf(r) : [r[c.key] ?? ''].flat().join(' '))))].map(l => l.join(',')).join('\r\n');
    const a = el('a', { href: URL.createObjectURL(new Blob([text], { type: 'text/csv' })), download: `quark8s-workspaces-${state.window}.csv` });
    a.click();
    setTimeout(() => URL.revokeObjectURL(a.href), 10000);
  });

  // ---- Storage

  const drawStorage = () => {
    if (!storageData) return;
    for (const [plot, list, vols, none] of [['disks', 'disklist', storageData.Disks, 'No node disks found.'], ['pvcs', 'pvclist', storageData.Volumes, 'No persistent volumes found.']]) {
      const charted = (vols ?? []).filter(v => v.Values).slice(0, palette.length); // fullest first; all are in the list
      const color = colorsFor(plot, charted.map(v => v.Name));
      draw(plot, storageData, charted.map(v => ({ name: v.Name, color: color(v.Name), values: v.Values })),
        { fmt: pct, max: 100, sync: 'storage', empty: vols?.length ? "These volumes' storage class doesn't report how full they are." : none });
      $(list).replaceChildren(el('tbody', {}, ...(vols ?? []).map(v => {
        const name = el('td', {});
        if (charted.includes(v)) {
          const key = el('span', { className: 'key' });
          Object.assign(key.style, { background: color(v.Name), display: 'inline-block', marginRight: '8px', verticalAlign: 'middle' });
          name.append(key);
        }
        name.append(v.Name);
        const days = v.DaysLeft == null ? '' : v.DaysLeft > 365 ? 'over a year left' : v.DaysLeft < 1 ? 'full within a day' : `full in ${num(v.DaysLeft, 0)} days`;
        return el('tr', {}, name,
          el('td', { className: 'n' }, v.Used == null ? bytes(v.Size) + ' requested' : withMeter(`${bytes(v.Used)} of ${bytes(v.Size)}`, v.Used / v.Size)),
          el('td', { className: 'n muted', title: 'At the rate it grew over this window' }, v.Used == null ? 'use not reported' : v.PerDay == null ? '' : v.PerDay > 0 ? `+${bytes(v.PerDay)}/day, ${days}` : 'not growing'));
      })));
    }
  };

  // ---- Loading: the old picture stays, dimmed, until the new one is here

  const problems = {};
  const showProblems = () => {
    const all = [...new Set(Object.values(problems).flat())];
    $('problems').hidden = !all.length;
    $('problems').replaceChildren(el('b', { textContent: 'Some data could not be read:' }), el('ul', {}, ...all.map(p => el('li', { textContent: p }))));
  };
  const turn = {};
  const load = async (kind, query, sections, done) => {
    const mine = turn[kind] = (turn[kind] ?? 0) + 1;
    sections.forEach(s => s.classList.add('busy'));
    try {
      const resp = await fetch(base + kind + '.json?' + new URLSearchParams(query));
      const data = await resp.json().catch(() => ({ Error: 'The server answered ' + resp.status + '. Reload the page to sign in again.' }));
      if (mine !== turn[kind]) return; // a newer choice was made meanwhile
      if (data.Error) throw new Error(data.Error);
      problems[kind] = data.Problems ?? [];
      done(data);
      $('updated').textContent = 'Updated ' + new Date().toLocaleTimeString();
    } catch (e) {
      if (mine === turn[kind]) problems[kind] = [e.message];
    }
    if (mine !== turn[kind]) return;
    sections.forEach(s => s.classList.remove('busy'));
    showProblems();
  };
  const loadUsage = () => load('usage', { window: state.window, view: state.level + '-' + state.group }, [$('usage')], d => {
    usage = d;
    drawUsage();
    $('history').textContent = d.HistoryStart ? `Prometheus has data since ${stamp(new Date(d.HistoryStart) / 1000)}, less than this window.` : '';
  });
  const loadAll = () => {
    loadUsage();
    load('workspaces', { window: state.window }, [$('ws'), $('kpis')], d => { wsData = d; drawTable(); drawSummary(); });
    load('storage', { window: state.window }, [$('disks'), $('pvcs')], d => { storageData = d; drawStorage(); drawSummary(); });
  };

  const groupMenu = () => {
    $('group').replaceChildren(...groups[state.level].map(([v, t]) => el('option', { value: v, textContent: t })));
    $('group').value = state.group;
    $('group').disabled = groups[state.level].length === 1;
  };
  groupMenu();
  segment('window', 'window', loadAll);
  segment('level', 'level', () => { state.group = 'each'; groupMenu(); hidden.clear(); loadUsage(); });
  segment('style', 'style', drawUsage);
  $('group').addEventListener('change', () => { state.group = $('group').value; hidden.clear(); saveState(); loadUsage(); });
  $('limit').addEventListener('change', drawUsage);
  $('refresh').addEventListener('click', loadAll);
  setInterval(() => { if (!document.hidden && !zoomed) loadAll(); }, 60000); // not under someone's zoom
  loadAll();
})();
