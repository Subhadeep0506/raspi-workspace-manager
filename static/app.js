'use strict';

let _workspaces = [];
let _deleteTarget = null;
let _activeTab = 'empty';
let _wsLoaded = false;

// -- API ------------------------------------------------------------------
async function apiFetch(method, path, body) {
  const opts = { method, headers: {} };
  if (body !== undefined) {
    opts.headers['Content-Type'] = 'application/json';
    opts.body = JSON.stringify(body);
  }
  const res = await fetch('/api' + path, opts);
  let data;
  try { data = await res.json(); } catch { data = {}; }
  if (!res.ok) throw new Error(data.detail || `HTTP ${res.status}`);
  return data;
}

function esc(s) {
  return String(s ?? '')
    .replace(/&/g, '&amp;').replace(/</g, '&lt;')
    .replace(/>/g, '&gt;').replace(/"/g, '&quot;').replace(/'/g, '&#39;');
}

function toast(msg) {
  const t = document.getElementById('toast');
  t.textContent = msg;
  t.classList.remove('opacity-0'); t.classList.add('opacity-100');
  clearTimeout(t._timer);
  t._timer = setTimeout(() => { t.classList.add('opacity-0'); t.classList.remove('opacity-100'); }, 2800);
}

// -- Tabs -----------------------------------------------------------------
const TABS = ['system', 'workspaces', 'files', 'terminal'];
const TAB_ACTIONS = { workspaces: 'ws-actions', files: 'files-actions', terminal: 'term-actions' };
let _mainTab = 'system';
let _filesLoaded = false;

function showTab(tab) {
  // Fall back to the dashboard if a tab isn't present (e.g. Terminal is hidden
  // on non-Linux hosts).
  if (!document.getElementById('view-' + tab)) tab = 'system';
  _mainTab = tab;
  _systemActive = (tab === 'system');

  const on = 'bg-zinc-700 text-white', off = 'text-zinc-400 hover:text-zinc-200';
  const btnBase = 'flex-1 sm:flex-none px-3 py-1.5 rounded-md text-sm font-medium transition-colors ';
  for (const t of TABS) {
    const view = document.getElementById('view-' + t);
    if (view) view.classList.toggle('hidden', t !== tab);
    const btn = document.getElementById('tabbtn-' + t);
    if (btn) btn.className = btnBase + (t === tab ? on : off);
  }
  // Contextual nav action groups (shown only on their own tab).
  for (const t in TAB_ACTIONS) {
    const el = document.getElementById(TAB_ACTIONS[t]);
    if (!el) continue;
    el.classList.toggle('hidden', t !== tab);
    el.classList.toggle('flex', t === tab);
  }

  if (location.hash.slice(1) !== tab) history.replaceState(null, '', '#' + tab);

  // Dashboard polling runs only on the system tab.
  if (tab === 'system') { if (!_info) loadInfo(); startPolling(); }
  else stopPolling();

  if (tab === 'workspaces' && !_wsLoaded) loadWorkspaces(true);
  else if (tab === 'files' && !_filesLoaded) { _filesLoaded = true; loadFiles(); }
  else if (tab === 'terminal') { loadTermSessions(); refitTerm(); }
}

// -- Status ---------------------------------------------------------------
let _controls = !!(window.__BOOT__ && window.__BOOT__.controls_enabled);
async function loadStatus() {
  try {
    const s = await apiFetch('GET', '/status');
    const badge = document.getElementById('host-badge');
    badge.textContent = `${s.ip}:${s.manager_port}`;
    badge.classList.remove('hidden');
    document.getElementById('ws-dir-label').textContent = s.workspaces_dir;
    if (!s.code_server_found) document.getElementById('cs-warn').classList.remove('hidden');
    _controls = !!s.controls_enabled;
    _defaultUser = s.default_user || '';
  } catch {}
}

/* ======================================================================
   SYSTEM DASHBOARD
   ====================================================================== */
const POLL_MS = 2000;
const HIST = 60;
let _pollTimer = null;
let _systemActive = true;
let _info = null;
let _lastMetrics = null;
const _hist = { cpu: [], ram: [], temp: [], net_rx: [], net_tx: [], disk_r: [], disk_w: [] };

function pushHist(k, v) { const a = _hist[k]; a.push(v == null ? 0 : v); if (a.length > HIST) a.shift(); }

function startPolling() { stopPolling(); pollOnce(); _pollTimer = setInterval(pollOnce, POLL_MS); }
function stopPolling() { if (_pollTimer) { clearInterval(_pollTimer); _pollTimer = null; } }

async function pollOnce() {
  if (document.hidden || !_systemActive) return;
  try { const m = await apiFetch('GET', '/system/metrics'); renderMetrics(m); }
  catch (e) { /* transient */ }
}

async function loadInfo() {
  try {
    _info = await apiFetch('GET', '/system/info');
    renderInfo(_info);
    const hint = document.getElementById('platform-hint');
    if (_info && !_info.is_linux) {
      hint.textContent = `Limited metrics on this platform (${_info.platform}). Full data (temperature, per-core CPU, throttling, disk/network I/O) is read from Linux /proc & /sys` +
        (_info.psutil ? '.' : ' — install psutil for richer fallback metrics here.');
      hint.classList.remove('hidden');
    } else {
      hint.classList.add('hidden');
    }
  } catch (e) { console.error('info', e); }
}

// -- Formatting helpers ---------------------------------------------------
function fmtBytes(b) {
  if (b == null) return '—';
  const u = ['B', 'KB', 'MB', 'GB', 'TB', 'PB']; let i = 0, n = b;
  while (n >= 1024 && i < u.length - 1) { n /= 1024; i++; }
  return (n < 10 && i > 0 ? n.toFixed(1) : Math.round(n)) + ' ' + u[i];
}
function fmtRate(b) { return b == null ? '—' : fmtBytes(b) + '/s'; }
function fmtHz(h) {
  if (h == null) return '—';
  if (h >= 1e9) return (h / 1e9).toFixed(2) + ' GHz';
  if (h >= 1e6) return Math.round(h / 1e6) + ' MHz';
  if (h >= 1e3) return Math.round(h / 1e3) + ' kHz';
  return h + ' Hz';
}
function fmtUptime(s) {
  if (s == null) return '—'; s = Math.floor(s);
  const d = Math.floor(s / 86400); s %= 86400;
  const h = Math.floor(s / 3600); s %= 3600;
  const m = Math.floor(s / 60);
  const p = []; if (d) p.push(d + 'd'); if (h || d) p.push(h + 'h'); p.push(m + 'm');
  return p.join(' ');
}
function fmtTemp(c) { return c == null ? '—' : c.toFixed(1) + '°C'; }
function fmtDate(epoch) { if (!epoch) return '—'; try { return new Date(epoch * 1000).toLocaleString(); } catch { return '—'; } }

function pctColor(p) { if (p == null) return '#3f3f46'; if (p < 60) return '#34d399'; if (p < 85) return '#fbbf24'; return '#f87171'; }
function tempColor(c) { if (c == null) return '#3f3f46'; if (c < 60) return '#34d399'; if (c < 75) return '#fbbf24'; return '#f87171'; }

function bar(pct, color) {
  const p = Math.max(0, Math.min(100, pct || 0));
  return `<div class="h-1.5 w-full bg-zinc-800 rounded-full overflow-hidden"><div class="bar-fill h-full rounded-full" style="width:${p}%;background:${color}"></div></div>`;
}

function sparkline(values, opts) {
  opts = opts || {};
  const w = 100, h = 28, color = opts.color || '#818cf8';
  const vals = values.filter(v => v != null && !isNaN(v));
  if (vals.length < 2) return `<svg viewBox="0 0 ${w} ${h}" class="w-full h-full"></svg>`;
  const mx = opts.max != null ? opts.max : Math.max(...vals, 0.0001);
  const mn = opts.min != null ? opts.min : Math.min(...vals, 0);
  const range = (mx - mn) || 1;
  const n = values.length;
  const pts = values.map((v, i) => {
    const x = (i / (n - 1)) * w;
    const yv = (v == null || isNaN(v)) ? mn : v;
    const y = h - ((yv - mn) / range) * (h - 2) - 1;
    return `${x.toFixed(1)},${y.toFixed(1)}`;
  }).join(' ');
  return `<svg viewBox="0 0 ${w} ${h}" preserveAspectRatio="none" class="w-full h-full">
    <polyline points="${pts}" fill="none" stroke="${color}" stroke-width="1.5" vector-effect="non-scaling-stroke" stroke-linejoin="round"/>
  </svg>`;
}

function ringGauge(pct, color) {
  const r = 30, c = 2 * Math.PI * r, p = Math.max(0, Math.min(100, pct || 0));
  const off = c * (1 - p / 100);
  return `<svg viewBox="0 0 80 80" class="w-16 h-16 -rotate-90">
    <circle cx="40" cy="40" r="${r}" fill="none" stroke="#27272a" stroke-width="8"/>
    <circle cx="40" cy="40" r="${r}" fill="none" stroke="${color}" stroke-width="8" stroke-linecap="round"
      stroke-dasharray="${c.toFixed(1)}" stroke-dashoffset="${off.toFixed(1)}"/>
  </svg>`;
}

function heroRing(el, { label, centerText, ring, color, value, sub, spark, sparkColor }) {
  el.innerHTML = `
    <div class="flex items-center gap-3">
      <div class="relative shrink-0">
        ${ringGauge(ring, color)}
        <div class="absolute inset-0 flex items-center justify-center">
          <span class="text-xs font-semibold text-zinc-100">${centerText}</span>
        </div>
      </div>
      <div class="min-w-0 flex-1">
        <div class="text-[11px] text-zinc-500 uppercase tracking-wide">${label}</div>
        <div class="text-xl font-semibold text-zinc-100 truncate">${value}</div>
        <div class="text-xs text-zinc-500 truncate">${sub || '&nbsp;'}</div>
      </div>
    </div>
    <div class="h-6 mt-2">${sparkline(spark, { color: sparkColor || color })}</div>`;
}

// -- Static info ----------------------------------------------------------
function infoRow(k, v) {
  return `<div class="flex justify-between gap-3 py-1 border-b border-zinc-800/40 last:border-0">
    <span class="text-xs text-zinc-500 shrink-0">${k}</span>
    <span class="text-xs text-zinc-300 font-mono text-right truncate" title="${esc(v)}">${esc(v)}</span></div>`;
}
function renderInfo(i) {
  const rows = [];
  rows.push(infoRow('Hostname', i.hostname || '—'));
  if (i.model) rows.push(infoRow('Model', i.model));
  rows.push(infoRow('OS', i.os || '—'));
  rows.push(infoRow('Kernel', i.kernel || '—'));
  rows.push(infoRow('Arch', i.arch || '—'));
  if (i.cpu_model) rows.push(infoRow('CPU', i.cpu_model));
  rows.push(infoRow('Cores', i.cpu_count != null ? String(i.cpu_count) : '—'));
  rows.push(infoRow('IP', i.primary_ip || '—'));
  rows.push(infoRow('Booted', fmtDate(i.boot_time)));
  rows.push(infoRow('Python', i.python || '—'));
  if (i.gpu_mem != null) rows.push(infoRow('GPU mem', Math.round(i.gpu_mem / 1048576) + ' MB'));
  if (i.rpi_firmware) rows.push(infoRow('Firmware', (i.rpi_firmware.split('\n')[0] || '').trim()));
  document.getElementById('info-body').innerHTML = rows.join('');
}

// -- Live metrics ---------------------------------------------------------
function renderMetrics(m) {
  _lastMetrics = m;

  // ----- history -----
  const cpuPct = m.cpu ? m.cpu.percent : null;
  const ramPct = m.memory ? m.memory.percent : null;
  const temps = m.temps || [];
  const primaryTemp = temps.length ? Math.max(...temps.map(t => t.temp_c)) : null;
  pushHist('cpu', cpuPct); pushHist('ram', ramPct); pushHist('temp', primaryTemp);

  // ----- hero: CPU -----
  const loads = (m.cpu && m.cpu.load) || [];
  heroRing(document.getElementById('hero-cpu'), {
    label: 'CPU', centerText: cpuPct == null ? '—' : Math.round(cpuPct) + '%',
    ring: cpuPct, color: pctColor(cpuPct), value: cpuPct == null ? '—' : cpuPct.toFixed(0) + '%',
    sub: loads.length ? 'load ' + loads.map(x => x.toFixed(2)).join(' ') : '', spark: _hist.cpu, max: 100,
  });

  // ----- hero: RAM -----
  const mem = m.memory || {};
  heroRing(document.getElementById('hero-ram'), {
    label: 'Memory', centerText: ramPct == null ? '—' : Math.round(ramPct) + '%',
    ring: ramPct, color: pctColor(ramPct),
    value: mem.used != null ? fmtBytes(mem.used) : '—',
    sub: mem.total != null ? 'of ' + fmtBytes(mem.total) : '', spark: _hist.ram,
  });

  // ----- hero: Temp -----
  const tempRing = primaryTemp != null ? Math.min(100, (primaryTemp / 85) * 100) : null;
  heroRing(document.getElementById('hero-temp'), {
    label: 'Temperature', centerText: primaryTemp == null ? '—' : Math.round(primaryTemp) + '°',
    ring: tempRing, color: tempColor(primaryTemp), value: fmtTemp(primaryTemp),
    sub: temps.length ? temps[0].name : 'no sensor', spark: _hist.temp, sparkColor: tempColor(primaryTemp),
  });

  // ----- hero: Uptime -----
  document.getElementById('hero-uptime').innerHTML = `
    <div class="flex items-center gap-3">
      <div class="shrink-0 w-16 h-16 rounded-full bg-zinc-800/70 flex items-center justify-center">
        <svg class="w-7 h-7 text-indigo-400" fill="none" stroke="currentColor" stroke-width="1.6" viewBox="0 0 24 24"><path stroke-linecap="round" stroke-linejoin="round" d="M12 6v6h4.5m4.5 0a9 9 0 11-18 0 9 9 0 0118 0z"/></svg>
      </div>
      <div class="min-w-0 flex-1">
        <div class="text-[11px] text-zinc-500 uppercase tracking-wide">Uptime</div>
        <div class="text-xl font-semibold text-zinc-100 truncate">${fmtUptime(m.uptime)}</div>
        <div class="text-xs text-zinc-500 truncate">${m.processes ? m.processes.total + ' processes' : '&nbsp;'}</div>
      </div>
    </div>
    <div class="h-6 mt-2"></div>`;

  renderCpuCard(m);
  renderMemCard(m);
  renderThermalCard(m);
  renderDiskCard(m);
  renderNetCard(m);
  renderProcCard(m);
}

function renderCpuCard(m) {
  const cpu = m.cpu || {};
  const cores = cpu.per_core || [];
  const freqs = cpu.freqs_hz || [];
  const avgFreq = freqs.length ? freqs.reduce((a, b) => a + b, 0) / freqs.length : null;
  const loads = cpu.load || [];
  const coreRows = cores.map((v, i) =>
    `<div class="flex items-center gap-2">
       <span class="text-[10px] font-mono text-zinc-500 w-7 shrink-0">c${i}</span>
       <div class="flex-1">${bar(v, pctColor(v))}</div>
       <span class="text-[10px] font-mono text-zinc-400 w-9 text-right shrink-0">${v == null ? '—' : v.toFixed(0) + '%'}</span>
     </div>`).join('') || '<div class="text-xs text-zinc-600">per-core data unavailable</div>';
  const gov = _info && _info.cpu_governor ? _info.cpu_governor : '—';
  document.getElementById('cpu-body').innerHTML = `
    <div class="space-y-1.5 mb-3">${coreRows}</div>
    <div class="grid grid-cols-3 gap-2 text-center pt-2 border-t border-zinc-800/60">
      <div><div class="text-[10px] text-zinc-500">Load 1/5/15</div><div class="text-xs font-mono text-zinc-300">${loads.length ? loads.map(x => x.toFixed(2)).join(' / ') : '—'}</div></div>
      <div><div class="text-[10px] text-zinc-500">Freq</div><div class="text-xs font-mono text-zinc-300">${fmtHz(avgFreq)}</div></div>
      <div><div class="text-[10px] text-zinc-500">Governor</div><div class="text-xs font-mono text-zinc-300 truncate">${esc(gov)}</div></div>
    </div>`;
}

function renderMemCard(m) {
  const mem = m.memory || {};
  const seg = (label, val, color) => val == null ? '' :
    `<div class="flex items-center justify-between text-xs py-0.5"><span class="text-zinc-500">${label}</span><span class="font-mono text-zinc-300">${fmtBytes(val)}</span></div>`;
  document.getElementById('mem-body').innerHTML = `
    <div class="mb-1.5">${bar(mem.percent, pctColor(mem.percent))}</div>
    <div class="flex justify-between text-xs mb-2">
      <span class="text-zinc-400 font-mono">${fmtBytes(mem.used)} used</span>
      <span class="text-zinc-500 font-mono">${mem.percent == null ? '—' : mem.percent.toFixed(0) + '%'} of ${fmtBytes(mem.total)}</span>
    </div>
    ${seg('Available', mem.available)}
    ${seg('Cached', mem.cached)}
    ${seg('Buffers', mem.buffers)}
    <div class="pt-2 mt-1 border-t border-zinc-800/60">
      <div class="flex items-center justify-between text-xs mb-1"><span class="text-zinc-500">Swap</span><span class="font-mono text-zinc-400">${fmtBytes(mem.swap_used)} / ${fmtBytes(mem.swap_total)}</span></div>
      ${mem.swap_total ? bar(mem.swap_percent, pctColor(mem.swap_percent)) : '<div class="text-[10px] text-zinc-600">no swap</div>'}
    </div>`;
}

function renderThermalCard(m) {
  const temps = m.temps || [];
  const rpi = m.rpi || {};
  const parts = [];
  if (temps.length) {
    parts.push('<div class="space-y-1.5 mb-2">' + temps.map(t =>
      `<div class="flex items-center gap-2">
         <span class="w-2 h-2 rounded-full shrink-0" style="background:${tempColor(t.temp_c)}"></span>
         <span class="text-xs text-zinc-400 truncate flex-1">${esc(t.name)}</span>
         <span class="text-xs font-mono text-zinc-300">${fmtTemp(t.temp_c)}</span>
       </div>`).join('') + '</div>');
  } else {
    parts.push('<div class="text-xs text-zinc-600 mb-2">No thermal sensors detected</div>');
  }
  // Throttle flags
  if (rpi.throttle_flags) {
    if (rpi.throttle_flags.length) {
      parts.push('<div class="flex flex-wrap gap-1 mb-2">' + rpi.throttle_flags.map(f =>
        `<span class="text-[10px] px-1.5 py-0.5 rounded ${f.when === 'now' ? 'bg-red-500/15 text-red-300' : 'bg-amber-500/15 text-amber-300'}">${esc(f.label)}${f.when === 'now' ? '' : ' (was)'}</span>`).join('') + '</div>');
    } else {
      parts.push('<div class="text-[11px] text-emerald-400 mb-2">✓ No throttling</div>');
    }
  }
  const kv = [];
  if (rpi.core_volt != null) kv.push(['Core volt', rpi.core_volt.toFixed(3) + ' V']);
  if (rpi.arm_clock_hz != null) kv.push(['ARM clock', fmtHz(rpi.arm_clock_hz)]);
  if (rpi.core_clock_hz != null) kv.push(['Core clock', fmtHz(rpi.core_clock_hz)]);
  (m.fans || []).forEach(f => kv.push([f.name, f.rpm + ' rpm']));
  if (m.battery) kv.push(['Battery', m.battery.percent + '% ' + (m.battery.status || '')]);
  if (kv.length) {
    parts.push('<div class="pt-2 border-t border-zinc-800/60 space-y-1">' + kv.map(([k, v]) =>
      `<div class="flex justify-between text-xs"><span class="text-zinc-500">${k}</span><span class="font-mono text-zinc-300">${esc(v)}</span></div>`).join('') + '</div>');
  }
  document.getElementById('thermal-body').innerHTML = parts.join('');
}

function renderDiskCard(m) {
  const disks = m.disks || [];
  const io = m.disk_io || {};
  const rows = disks.map(d =>
    `<div class="mb-2.5 last:mb-0">
       <div class="flex items-center justify-between text-xs mb-1">
         <span class="text-zinc-300 font-mono truncate" title="${esc(d.device)}">${esc(d.mount)}</span>
         <span class="text-zinc-500 font-mono shrink-0 ml-2">${fmtBytes(d.used)} / ${fmtBytes(d.total)}</span>
       </div>
       ${bar(d.percent, pctColor(d.percent))}
     </div>`).join('') || '<div class="text-xs text-zinc-600">No mounted filesystems</div>';
  document.getElementById('disk-body').innerHTML = `
    ${rows}
    <div class="grid grid-cols-2 gap-2 text-center pt-2 mt-2 border-t border-zinc-800/60">
      <div><div class="text-[10px] text-zinc-500">Read</div><div class="text-xs font-mono text-zinc-300">${fmtRate(io.read_bps)}</div></div>
      <div><div class="text-[10px] text-zinc-500">Write</div><div class="text-xs font-mono text-zinc-300">${fmtRate(io.write_bps)}</div></div>
    </div>`;
}

function renderNetCard(m) {
  const ifaces = (m.network || []).filter(i => !i.is_loopback);
  let rxSum = 0, txSum = 0;
  ifaces.forEach(i => { rxSum += i.rx_bps || 0; txSum += i.tx_bps || 0; });
  pushHist('net_rx', rxSum); pushHist('net_tx', txSum);
  const addrs = (_info && _info.net_addrs) || {};
  const rows = ifaces.map(i => {
    const ips = (addrs[i.name] && addrs[i.name].addrs) || [];
    return `<div class="mb-2 last:mb-0">
      <div class="flex items-center justify-between text-xs">
        <span class="text-zinc-300 font-mono truncate">${esc(i.name)}</span>
        <span class="font-mono text-zinc-400 shrink-0 ml-2"><span class="text-emerald-400">↓${fmtRate(i.rx_bps)}</span> <span class="text-indigo-300">↑${fmtRate(i.tx_bps)}</span></span>
      </div>
      ${ips.length ? `<div class="text-[10px] text-zinc-600 font-mono truncate">${ips.map(esc).join(', ')}</div>` : ''}
    </div>`;
  }).join('') || '<div class="text-xs text-zinc-600">No active interfaces</div>';
  document.getElementById('net-body').innerHTML = `
    <div class="grid grid-cols-2 gap-2 mb-2">
      <div><div class="text-[10px] text-emerald-400/80 mb-0.5">Download ${fmtRate(rxSum)}</div><div class="h-6">${sparkline(_hist.net_rx, { color: '#34d399', min: 0 })}</div></div>
      <div><div class="text-[10px] text-indigo-300/80 mb-0.5">Upload ${fmtRate(txSum)}</div><div class="h-6">${sparkline(_hist.net_tx, { color: '#818cf8', min: 0 })}</div></div>
    </div>
    <div class="pt-2 border-t border-zinc-800/60">${rows}</div>`;
}

function procRow(p) {
  const killBtn = _controls
    ? `<button onclick="killProc(${p.pid})" title="Kill process" class="text-zinc-600 hover:text-red-400 transition-colors px-1">
         <svg class="w-3.5 h-3.5" fill="none" stroke="currentColor" stroke-width="2" viewBox="0 0 24 24"><path stroke-linecap="round" stroke-linejoin="round" d="M6 18L18 6M6 6l12 12"/></svg>
       </button>` : '';
  return `<tr class="border-b border-zinc-800/40 last:border-0">
    <td class="py-1 pr-2 font-mono text-zinc-500 tabular-nums">${p.pid}</td>
    <td class="py-1 pr-2 text-zinc-300 truncate max-w-[110px]" title="${esc(p.name)}">${esc(p.name)}</td>
    <td class="py-1 pr-2 text-zinc-500 truncate max-w-[70px] hidden sm:table-cell">${esc(p.user || '')}</td>
    <td class="py-1 pr-2 text-right font-mono text-zinc-400 tabular-nums">${p.cpu == null ? '—' : p.cpu.toFixed(0) + '%'}</td>
    <td class="py-1 pr-1 text-right font-mono text-zinc-400 tabular-nums">${fmtBytes(p.mem)}</td>
    <td class="py-1 text-right">${killBtn}</td>
  </tr>`;
}
function procTable(title, list) {
  const head = `<tr class="text-[10px] text-zinc-600 uppercase"><th class="text-left font-medium pb-1">pid</th><th class="text-left font-medium pb-1">name</th><th class="text-left font-medium pb-1 hidden sm:table-cell">user</th><th class="text-right font-medium pb-1">cpu</th><th class="text-right font-medium pb-1">mem</th><th></th></tr>`;
  const body = (list && list.length) ? list.map(procRow).join('') : '<tr><td colspan="6" class="py-2 text-zinc-600">—</td></tr>';
  return `<div><div class="text-xs text-zinc-500 mb-1.5">${title}</div>
    <table class="w-full text-xs"><thead>${head}</thead><tbody>${body}</tbody></table></div>`;
}
// -- Full "All processes" table (scrollable, sortable, filterable) --------
const _PROC_LABELS = { pid: 'pid', name: 'name', user: 'user', state: 'st', cpu: 'cpu', mem: 'mem' };
const _PROC_TEXT_KEYS = { name: 1, user: 1, state: 1 };
let _procSort = { key: 'cpu', dir: -1 };   // dir: -1 = descending, 1 = ascending
let _procFilter = '';

function procAllRow(p) {
  const killBtn = _controls
    ? `<button onclick="killProc(${p.pid})" title="Kill process" class="text-zinc-600 hover:text-red-400 transition-colors px-1">
         <svg class="w-3.5 h-3.5" fill="none" stroke="currentColor" stroke-width="2" viewBox="0 0 24 24"><path stroke-linecap="round" stroke-linejoin="round" d="M6 18L18 6M6 6l12 12"/></svg>
       </button>` : '';
  return `<tr class="border-b border-zinc-800/40 last:border-0 hover:bg-zinc-800/30">
    <td class="px-2 py-1 font-mono text-zinc-500 tabular-nums">${p.pid}</td>
    <td class="px-2 py-1 text-zinc-300 truncate max-w-[160px]" title="${esc(p.name)}">${esc(p.name)}</td>
    <td class="px-2 py-1 text-zinc-500 truncate max-w-[90px] hidden sm:table-cell">${esc(p.user || '')}</td>
    <td class="px-2 py-1 text-center text-zinc-500 hidden sm:table-cell" title="state">${esc(p.state || '')}</td>
    <td class="px-2 py-1 text-right font-mono tabular-nums ${p.cpu != null && p.cpu >= 50 ? 'text-amber-300' : 'text-zinc-400'}">${p.cpu == null ? '—' : p.cpu.toFixed(0) + '%'}</td>
    <td class="px-2 py-1 text-right font-mono text-zinc-400 tabular-nums">${fmtBytes(p.mem)}</td>
    <td class="px-1 py-1 text-right">${killBtn}</td>
  </tr>`;
}

function renderProcAll() {
  const tbody = document.getElementById('proc-all-tbody');
  if (!tbody) return;
  const all = (_lastMetrics && _lastMetrics.processes && _lastMetrics.processes.all) || [];
  const f = _procFilter.trim().toLowerCase();
  const list = (f
    ? all.filter(p => String(p.pid).includes(f)
        || (p.name || '').toLowerCase().includes(f)
        || (p.user || '').toLowerCase().includes(f))
    : all.slice());
  const k = _procSort.key, dir = _procSort.dir;
  list.sort((a, b) => {
    if (_PROC_TEXT_KEYS[k]) {
      const av = (a[k] || '').toLowerCase(), bv = (b[k] || '').toLowerCase();
      return av < bv ? -dir : av > bv ? dir : a.pid - b.pid;
    }
    const av = a[k] == null ? -1 : a[k], bv = b[k] == null ? -1 : b[k];
    return (av - bv) * dir || a.pid - b.pid;
  });
  // preserve scroll position across the ~2s re-render
  const scroll = document.getElementById('proc-all-scroll');
  const top = scroll ? scroll.scrollTop : 0;
  tbody.innerHTML = list.length
    ? list.map(procAllRow).join('')
    : '<tr><td colspan="7" class="py-3 text-center text-zinc-600">no matching processes</td></tr>';
  if (scroll) scroll.scrollTop = top;
  // sort arrows on the headers
  document.querySelectorAll('#proc-all-scroll th[data-sort]').forEach(th => {
    const key = th.getAttribute('data-sort');
    th.textContent = _PROC_LABELS[key] + (_procSort.key === key ? (_procSort.dir < 0 ? ' ↓' : ' ↑') : '');
  });
  const cnt = document.getElementById('proc-all-count');
  if (cnt) cnt.textContent = f ? `${list.length} of ${all.length}` : `${all.length}`;
}

function renderProcCard(m) {
  const p = m.processes || {};
  // Build the persistent shell once, so the filter input, focus and scroll
  // position survive the ~2s polling re-renders. Later polls only update the
  // dynamic rows/counts.
  if (!document.getElementById('proc-all-tbody')) {
    const th = key =>
      `<th data-sort="${key}" class="${_PROC_TEXT_KEYS[key] || key === 'pid' ? 'text-left' : (key === 'state' ? 'text-center' : 'text-right')} font-medium px-2 py-1.5 cursor-pointer select-none hover:text-zinc-300${key === 'user' || key === 'state' ? ' hidden sm:table-cell' : ''}">${_PROC_LABELS[key]}</th>`;
    document.getElementById('proc-body').innerHTML = `
      <div id="proc-top" class="grid grid-cols-1 sm:grid-cols-2 gap-4"></div>
      <div id="proc-summary" class="text-xs text-zinc-500 mt-3 pt-2 border-t border-zinc-800/60"></div>
      <div class="mt-4 pt-3 border-t border-zinc-800/60">
        <div class="flex items-center gap-2 mb-2 flex-wrap">
          <span class="text-xs text-zinc-400 font-medium">All processes</span>
          <span id="proc-all-count" class="text-[10px] text-zinc-600 tabular-nums"></span>
          <input id="proc-filter" type="text" placeholder="filter name / user / pid" spellcheck="false"
            class="ml-auto w-full sm:w-52 bg-zinc-800 border border-zinc-700 rounded-lg px-2.5 py-1 text-xs font-mono focus:outline-none focus:ring-2 focus:ring-indigo-500 focus:border-transparent placeholder-zinc-600 transition">
        </div>
        <div id="proc-all-scroll" class="max-h-72 overflow-y-auto rounded-lg border border-zinc-800/60">
          <table class="w-full text-xs">
            <thead class="sticky top-0 z-10 bg-zinc-900 text-[10px] text-zinc-500 uppercase">
              <tr>${th('pid')}${th('name')}${th('user')}${th('state')}${th('cpu')}${th('mem')}<th class="px-1"></th></tr>
            </thead>
            <tbody id="proc-all-tbody"></tbody>
          </table>
        </div>
      </div>`;
    const fi = document.getElementById('proc-filter');
    fi.value = _procFilter;
    fi.addEventListener('input', () => { _procFilter = fi.value; renderProcAll(); });
    document.querySelectorAll('#proc-all-scroll th[data-sort]').forEach(el => {
      el.addEventListener('click', () => {
        const key = el.getAttribute('data-sort');
        if (_procSort.key === key) _procSort.dir *= -1;
        else _procSort = { key, dir: _PROC_TEXT_KEYS[key] ? 1 : -1 };
        renderProcAll();
      });
    });
  }
  document.getElementById('proc-top').innerHTML = procTable('Top by CPU', p.top_cpu) + procTable('Top by memory', p.top_mem);
  document.getElementById('proc-summary').innerHTML =
    `${p.total || 0} processes${p.states ? ' · ' + Object.entries(p.states).map(([s, c]) => c + s).join(' ') : ''}`;
  renderProcAll();
}

// -- Controls -------------------------------------------------------------
let _confirmCb = null;
function openConfirm(title, msg, cb, danger) {
  document.getElementById('confirm-title').textContent = title;
  document.getElementById('confirm-msg').textContent = msg;
  _confirmCb = cb;
  document.getElementById('confirm-yes').className = 'flex-1 py-2 text-sm font-medium text-white rounded-lg transition-colors ' +
    (danger === false ? 'bg-indigo-600 hover:bg-indigo-500' : 'bg-red-600 hover:bg-red-500');
  document.getElementById('confirm-modal').classList.remove('hidden');
}
function closeConfirm() { document.getElementById('confirm-modal').classList.add('hidden'); _confirmCb = null; }
async function confirmYes() { const cb = _confirmCb; closeConfirm(); if (cb) await cb(); }

function doReboot() {
  openConfirm('Reboot host', 'This will reboot the machine now. All workspaces and connections will drop.', async () => {
    try { const r = await apiFetch('POST', '/system/reboot'); toast(r.message || 'Reboot initiated'); }
    catch (e) { toast('Reboot failed: ' + e.message); }
  });
}
function doShutdown() {
  openConfirm('Shut down host', 'This will power off the machine now. You will need physical access to turn it back on.', async () => {
    try { const r = await apiFetch('POST', '/system/shutdown'); toast(r.message || 'Shutdown initiated'); }
    catch (e) { toast('Shutdown failed: ' + e.message); }
  });
}
function killProc(pid) {
  let name = String(pid);
  if (_lastMetrics && _lastMetrics.processes) {
    const all = [].concat(_lastMetrics.processes.top_cpu || [], _lastMetrics.processes.top_mem || []);
    const f = all.find(x => x.pid === pid); if (f) name = f.name + ' (pid ' + pid + ')';
  }
  openConfirm('Kill process', `Send SIGTERM to ${name}?`, async () => {
    try { const r = await apiFetch('POST', `/system/process/${pid}/kill`); toast(r.message || 'Signal sent'); pollOnce(); }
    catch (e) { toast('Kill failed: ' + e.message); }
  });
}
function restartService() {
  const name = document.getElementById('svc-name').value.trim();
  if (!name) { toast('Enter a service name'); return; }
  openConfirm('Restart service', `Run: systemctl restart ${name}`, async () => {
    try { const r = await apiFetch('POST', `/system/service/${encodeURIComponent(name)}`, { action: 'restart' }); toast(r.message || 'Service restarted'); }
    catch (e) { toast('Service action failed: ' + e.message); }
  }, false);
}

/* ======================================================================
   WORKSPACES  (existing behaviour, preserved)
   ====================================================================== */
async function loadWorkspaces(showLoader) {
  if (showLoader) {
    document.getElementById('loading').classList.remove('hidden');
    document.getElementById('empty').classList.add('hidden');
    document.getElementById('grid').style.display = 'none';
  }
  try {
    _workspaces = await apiFetch('GET', '/workspaces');
    _wsLoaded = true;
    renderGrid();
  } catch (e) {
    console.error('Failed to load workspaces:', e);
  }
  if (showLoader) document.getElementById('loading').classList.add('hidden');
}

async function refreshWorkspaces(btn) {
  const icon = document.getElementById('refresh-icon');
  icon.classList.add('spinner');
  btn.disabled = true;
  await loadWorkspaces(false);
  icon.classList.remove('spinner');
  btn.disabled = false;
}

function renderGrid() {
  const loading = document.getElementById('loading');
  const empty = document.getElementById('empty');
  const grid = document.getElementById('grid');
  loading.classList.add('hidden');
  if (_workspaces.length === 0) {
    empty.classList.remove('hidden');
    grid.style.display = 'none';
    return;
  }
  empty.classList.add('hidden');
  grid.style.display = 'block';
  document.getElementById('ws-tbody').innerHTML = _workspaces.map(rowHTML).join('');
}

function rowHTML(ws) {
  const name = esc(ws.name);
  const statusDot = ws.running
    ? `<span class="w-2 h-2 rounded-full bg-emerald-400 pulse-dot shrink-0" title="Running"></span>`
    : `<span class="w-2 h-2 rounded-full bg-zinc-600 shrink-0" title="Stopped"></span>`;
  const resCell = (ws.running && ws.mem_mb != null)
    ? `<div class="flex flex-col gap-0.5 text-xs font-mono text-zinc-400">
         <span class="flex items-center gap-1" title="RAM (process tree)">
           <svg class="w-3 h-3 text-zinc-500 shrink-0" fill="none" stroke="currentColor" stroke-width="1.5" viewBox="0 0 24 24"><path stroke-linecap="round" stroke-linejoin="round" d="M20.25 6.375c0 2.278-3.694 4.125-8.25 4.125S3.75 8.653 3.75 6.375m16.5 0c0-2.278-3.694-4.125-8.25-4.125S3.75 4.097 3.75 6.375m16.5 0v11.25c0 2.278-3.694 4.125-8.25 4.125s-8.25-1.847-8.25-4.125V6.375m16.5 2.25c0 2.278-3.694 4.125-8.25 4.125s-8.25-1.847-8.25-4.125m16.5 2.25c0 2.278-3.694 4.125-8.25 4.125s-8.25-1.847-8.25-4.125"/></svg>
           ${ws.mem_mb} MB</span>
         <span class="flex items-center gap-1" title="CPU% since last refresh">
           <svg class="w-3 h-3 text-zinc-500 shrink-0" fill="none" stroke="currentColor" stroke-width="1.5" viewBox="0 0 24 24"><path stroke-linecap="round" stroke-linejoin="round" d="M8.25 3v1.5M4.5 8.25H3m18 0h-1.5M4.5 12H3m18 0h-1.5m-15 3.75H3m18 0h-1.5M8.25 19.5V21M12 3v1.5m0 15V21m3.75-18v1.5m0 15V21m-9-1.5h10.5a2.25 2.25 0 002.25-2.25V6.75a2.25 2.25 0 00-2.25-2.25H6.75A2.25 2.25 0 004.5 6.75v10.5a2.25 2.25 0 002.25 2.25zm.75-12h9v9h-9v-9z"/></svg>
           ${ws.cpu_pct}%</span>
       </div>`
    : `<span class="text-xs text-zinc-700">—</span>`;
  const primaryBtn = ws.running
    ? `<a href="${esc(ws.url)}" target="_blank" rel="noopener noreferrer" class="inline-flex items-center gap-1.5 bg-indigo-600 hover:bg-indigo-500 text-white text-xs font-medium px-2.5 py-1.5 rounded-lg transition-colors">
         <svg class="w-3.5 h-3.5" fill="none" stroke="currentColor" stroke-width="2.2" viewBox="0 0 24 24"><path stroke-linecap="round" stroke-linejoin="round" d="M13.5 6H5.25A2.25 2.25 0 003 8.25v10.5A2.25 2.25 0 005.25 21h10.5A2.25 2.25 0 0018 18.75V10.5m-10.5 6L21 3m0 0h-5.25M21 3v5.25"/></svg>
         Open</a>`
    : `<button onclick="actionStart('${name}')" class="inline-flex items-center gap-1.5 bg-zinc-800 hover:bg-zinc-700 text-zinc-300 text-xs font-medium px-2.5 py-1.5 rounded-lg transition-colors">
         <svg class="w-3.5 h-3.5" fill="none" stroke="currentColor" stroke-width="2.2" viewBox="0 0 24 24"><path stroke-linecap="round" stroke-linejoin="round" d="M5.25 5.653c0-.856.917-1.398 1.667-.986l11.54 6.347a1.125 1.125 0 010 1.972l-11.54 6.347a1.125 1.125 0 01-1.667-.986V5.653z"/></svg>
         Start</button>`;
  const stopBtn = ws.running
    ? `<button onclick="actionStop('${name}')" title="Stop" class="p-1.5 text-zinc-500 hover:text-red-400 hover:bg-zinc-800 rounded-lg transition-colors">
         <svg class="w-4 h-4" fill="none" stroke="currentColor" stroke-width="2" viewBox="0 0 24 24"><path stroke-linecap="round" stroke-linejoin="round" d="M5.25 7.5A2.25 2.25 0 017.5 5.25h9a2.25 2.25 0 012.25 2.25v9a2.25 2.25 0 01-2.25 2.25h-9a2.25 2.25 0 01-2.25-2.25v-9z"/></svg>
       </button>` : '';
  return `
    <tr class="row-enter border-b border-zinc-800/60 hover:bg-zinc-900/40 transition-colors last:border-0">
      <td class="px-4 py-3">
        <div class="flex items-center gap-2.5">
          ${statusDot}
          <div class="min-w-0">
            <div class="font-medium text-zinc-100 truncate">${name}</div>
            ${ws.description ? `<div class="text-xs text-zinc-500 truncate">${esc(ws.description)}</div>` : ''}
          </div>
        </div>
      </td>
      <td class="px-4 py-3 max-w-xs"><span class="font-mono text-xs text-zinc-500 truncate block" title="${esc(ws.path)}">${esc(ws.path)}</span></td>
      <td class="px-4 py-3">${resCell}</td>
      <td class="px-4 py-3 ws-actions">
        <div class="flex items-center justify-end gap-1">
          ${primaryBtn}
          ${stopBtn}
          <button onclick="openLogDrawer('${name}')" title="Logs" class="p-1.5 text-zinc-500 hover:text-indigo-400 hover:bg-zinc-800 rounded-lg transition-colors">
            <svg class="w-4 h-4" fill="none" stroke="currentColor" stroke-width="2" viewBox="0 0 24 24"><path stroke-linecap="round" stroke-linejoin="round" d="M6.75 7.5l3 2.25-3 2.25m4.5 0h3M3.75 21h16.5a1.5 1.5 0 001.5-1.5V5.25a1.5 1.5 0 00-1.5-1.5H3.75a1.5 1.5 0 00-1.5 1.5v14.25a1.5 1.5 0 001.5 1.5z"/></svg>
          </button>
          <button onclick="openDeleteModal('${name}')" title="Remove" class="p-1.5 text-zinc-500 hover:text-red-400 hover:bg-zinc-800 rounded-lg transition-colors">
            <svg class="w-4 h-4" fill="none" stroke="currentColor" stroke-width="2" viewBox="0 0 24 24"><path stroke-linecap="round" stroke-linejoin="round" d="M14.74 9l-.346 9m-4.788 0L9.26 9m9.968-3.21c.342.052.682.107 1.022.166m-1.022-.165L18.16 19.673a2.25 2.25 0 01-2.244 2.077H8.084a2.25 2.25 0 01-2.244-2.077L4.772 5.79m14.456 0a48.108 48.108 0 00-3.478-.397m-12 .562c.34-.059.68-.114 1.022-.165m0 0a48.11 48.11 0 013.478-.397m7.5 0v-.916c0-1.18-.91-2.164-2.09-2.201a51.964 51.964 0 00-3.32 0c-1.18.037-2.09 1.022-2.09 2.201v.916m7.5 0a48.667 48.667 0 00-7.5 0"/></svg>
          </button>
        </div>
      </td>
    </tr>`;
}

async function actionStart(name) {
  try {
    const { url } = await apiFetch('POST', `/workspaces/${name}/start`);
    await loadWorkspaces(false);
    if (url) window.open(url, '_blank', 'noopener,noreferrer');
  } catch (e) { alert(`Start failed: ${e.message}`); }
}
async function actionStop(name) {
  try { await apiFetch('POST', `/workspaces/${name}/stop`); await loadWorkspaces(false); }
  catch (e) { alert(`Stop failed: ${e.message}`); }
}

function setTab(tab) {
  _activeTab = tab;
  ['empty', 'git', 'path'].forEach(t => {
    document.getElementById('tab-' + t).classList.toggle('bg-zinc-700', t === tab);
    document.getElementById('tab-' + t).classList.toggle('text-white', t === tab);
    document.getElementById('tab-' + t).classList.toggle('text-zinc-400', t !== tab);
    const srcEl = document.getElementById('src-' + t);
    t === tab ? srcEl.classList.remove('hidden') : srcEl.classList.add('hidden');
  });
}
function openCreateModal() {
  document.getElementById('create-modal').classList.remove('hidden');
  document.getElementById('create-error').classList.add('hidden');
  setTimeout(() => document.getElementById('c-name').focus(), 50);
}
function closeCreateModal() {
  document.getElementById('create-modal').classList.add('hidden');
  ['c-name', 'c-desc', 'c-git', 'c-path'].forEach(id => document.getElementById(id).value = '');
  document.getElementById('c-autostart').checked = true;
  document.getElementById('create-error').classList.add('hidden');
  setTab('empty');
}
async function submitCreate() {
  const name = document.getElementById('c-name').value.trim();
  if (!name) { showCreateError('Name is required.'); return; }
  const body = {
    name,
    description: document.getElementById('c-desc').value.trim(),
    autostart: document.getElementById('c-autostart').checked,
  };
  if (_activeTab === 'git') {
    body.git_url = document.getElementById('c-git').value.trim();
    if (!body.git_url) { showCreateError('Git URL is required.'); return; }
  } else if (_activeTab === 'path') {
    body.path = document.getElementById('c-path').value.trim();
    if (!body.path) { showCreateError('Path is required.'); return; }
  }
  const btn = document.getElementById('create-btn');
  const label = document.getElementById('create-btn-label');
  const spin = document.getElementById('create-spin');
  btn.disabled = true;
  label.textContent = _activeTab === 'git' ? 'Cloning…' : 'Creating…';
  spin.classList.remove('hidden');
  try {
    const ws = await apiFetch('POST', '/workspaces', body);
    closeCreateModal();
    await loadWorkspaces(false);
    if (ws.url) window.open(ws.url, '_blank', 'noopener,noreferrer');
  } catch (e) {
    showCreateError(e.message);
  } finally {
    btn.disabled = false;
    label.textContent = 'Create';
    spin.classList.add('hidden');
  }
}
function showCreateError(msg) {
  const el = document.getElementById('create-error');
  el.textContent = msg;
  el.classList.remove('hidden');
}

function openDeleteModal(name) {
  _deleteTarget = name;
  document.getElementById('del-name').textContent = name;
  document.getElementById('del-files').checked = false;
  document.getElementById('delete-modal').classList.remove('hidden');
}
function closeDeleteModal() {
  document.getElementById('delete-modal').classList.add('hidden');
  _deleteTarget = null;
}
async function confirmDelete() {
  if (!_deleteTarget) return;
  const deleteFiles = document.getElementById('del-files').checked;
  try {
    await apiFetch('DELETE', `/workspaces/${_deleteTarget}?delete_files=${deleteFiles}`);
    closeDeleteModal();
    await loadWorkspaces(false);
  } catch (e) { alert(`Delete failed: ${e.message}`); }
}

document.addEventListener('keydown', e => {
  if (e.key === 'Escape') { closeCreateModal(); closeDeleteModal(); closeConfirm(); closeLogDrawer(); closeFileModal(); closeTermModal(); }
  if (e.key === 'Enter' && !document.getElementById('create-modal').classList.contains('hidden')) submitCreate();
  const tm = document.getElementById('term-modal');
  if (e.key === 'Enter' && tm && !tm.classList.contains('hidden')) submitTermSession();
});

// -- Log Drawer -----------------------------------------------------------
let _logES = null, _logLines = [], _logWs = null, _logRetryTimer = null;
function _clearLogOutput() {
  const out = document.getElementById('log-output');
  Array.from(out.children).forEach(c => { if (c.id !== 'log-empty-msg') c.remove(); });
}
function openLogDrawer(name) {
  _logWs = name; _logLines = [];
  document.getElementById('log-title').textContent = name + '  ·  logs';
  _clearLogOutput();
  document.getElementById('log-count').textContent = '';
  document.getElementById('log-live').classList.add('hidden');
  document.getElementById('log-disc').classList.add('hidden');
  document.getElementById('log-empty-msg').classList.remove('hidden');
  document.getElementById('log-drawer').classList.remove('hidden');
  _connectLog(name);
}
function closeLogDrawer() {
  document.getElementById('log-drawer').classList.add('hidden');
  _disconnectLog(); _logWs = null;
}
function _connectLog(name) {
  _disconnectLog();
  const es = new EventSource('/api/workspaces/' + encodeURIComponent(name) + '/logs/stream');
  _logES = es;
  es.onopen = () => {
    document.getElementById('log-live').classList.remove('hidden');
    document.getElementById('log-disc').classList.add('hidden');
  };
  es.onmessage = e => { _appendLogLine(JSON.parse(e.data)); };
  es.onerror = () => {
    document.getElementById('log-live').classList.add('hidden');
    document.getElementById('log-disc').classList.remove('hidden');
    _disconnectLog();
    if (_logWs) { clearTimeout(_logRetryTimer); _logRetryTimer = setTimeout(() => { if (_logWs) _connectLog(_logWs); }, 3000); }
  };
}
function _disconnectLog() { if (_logES) { _logES.close(); _logES = null; } clearTimeout(_logRetryTimer); }
function _lineClass(text) {
  const t = text.toLowerCase();
  if (/\b(error|fatal|exception|traceback)\b/.test(t)) return 'text-red-400';
  if (/\bwarn(ing)?\b/.test(t)) return 'text-amber-300';
  if (/\bdebug\b/.test(t)) return 'text-zinc-600';
  return 'text-zinc-400';
}
function _appendLogLine(text) {
  const output = document.getElementById('log-output');
  const div = document.createElement('div');
  div.className = _lineClass(text);
  div.textContent = text;
  output.appendChild(div);
  _logLines.push(text);
  if (_logLines.length > 5000) {
    _logLines.shift();
    const first = Array.from(output.children).find(c => c.id !== 'log-empty-msg');
    if (first) output.removeChild(first);
  }
  document.getElementById('log-count').textContent = _logLines.length + ' lines';
  document.getElementById('log-empty-msg').classList.add('hidden');
  if (document.getElementById('log-follow').checked) output.scrollTop = output.scrollHeight;
}
function clearLogView() {
  _logLines = []; _clearLogOutput();
  document.getElementById('log-count').textContent = '';
  document.getElementById('log-empty-msg').classList.remove('hidden');
  if (_logWs) apiFetch('DELETE', '/workspaces/' + encodeURIComponent(_logWs) + '/logs').catch(() => {});
}
function copyLogs(btn) {
  if (!_logLines.length) return;
  navigator.clipboard.writeText(_logLines.join('\n')).then(() => {
    const orig = btn.textContent; btn.textContent = 'Copied!';
    setTimeout(() => { btn.textContent = orig; }, 1500);
  }).catch(() => {});
}

document.addEventListener('DOMContentLoaded', function () {
  const handle = document.getElementById('log-resize-handle');
  const drawer = document.getElementById('log-drawer');
  if (!handle || !drawer) return;
  let startY, startH;
  handle.addEventListener('mousedown', e => {
    startY = e.clientY; startH = drawer.offsetHeight;
    document.body.style.userSelect = 'none';
    const onMove = ev => {
      const delta = startY - ev.clientY;
      const newH = Math.max(160, Math.min(window.innerHeight * 0.86, startH + delta));
      drawer.style.height = newH + 'px';
    };
    document.addEventListener('mousemove', onMove);
    document.addEventListener('mouseup', () => {
      document.removeEventListener('mousemove', onMove);
      document.body.style.userSelect = '';
    }, { once: true });
  });
});

document.addEventListener('visibilitychange', () => { if (!document.hidden && _systemActive) pollOnce(); });

/* ======================================================================
 *  FILES  (host-level explorer — open, runs as the app OS user)
 * ==================================================================== */
let _defaultUser = '';
let _filesPath = null;      // current directory (absolute, from server)
let _filesParent = null;    // parent of current dir (null at filesystem root)
let _fileViewPath = null;   // path currently open in the viewer/editor

// Icons (kept inline so the file table renders without extra requests).
const _ICO_FOLDER = '<svg class="w-4 h-4 text-indigo-400 shrink-0" fill="none" stroke="currentColor" stroke-width="1.8" viewBox="0 0 24 24"><path stroke-linecap="round" stroke-linejoin="round" d="M2.25 12.75V12A2.25 2.25 0 014.5 9.75h15A2.25 2.25 0 0121.75 12v.75m-8.69-6.44l-2.12-2.12a1.5 1.5 0 00-1.061-.44H4.5A2.25 2.25 0 002.25 6v12a2.25 2.25 0 002.25 2.25h15A2.25 2.25 0 0021.75 18V9a2.25 2.25 0 00-2.25-2.25h-5.379a1.5 1.5 0 01-1.06-.44z"/></svg>';
const _ICO_FILE = '<svg class="w-4 h-4 text-zinc-500 shrink-0" fill="none" stroke="currentColor" stroke-width="1.6" viewBox="0 0 24 24"><path stroke-linecap="round" stroke-linejoin="round" d="M19.5 14.25v-2.625a3.375 3.375 0 00-3.375-3.375h-1.5A1.125 1.125 0 0113.5 7.125v-1.5a3.375 3.375 0 00-3.375-3.375H8.25m2.25 0H5.625c-.621 0-1.125.504-1.125 1.125v17.25c0 .621.504 1.125 1.125 1.125h12.75c.621 0 1.125-.504 1.125-1.125V11.25a9 9 0 00-9-9z"/></svg>';
const _ICO_LINK = '<svg class="w-3 h-3 text-zinc-600 shrink-0" title="symlink" fill="none" stroke="currentColor" stroke-width="1.8" viewBox="0 0 24 24"><path stroke-linecap="round" stroke-linejoin="round" d="M13.19 8.688a4.5 4.5 0 011.242 7.244l-4.5 4.5a4.5 4.5 0 01-6.364-6.364l1.757-1.757m13.35-.622l1.757-1.757a4.5 4.5 0 00-6.364-6.364l-4.5 4.5a4.5 4.5 0 001.242 7.244"/></svg>';
const _FILE_ACT_CLS = 'flex items-center justify-center text-zinc-500 hover:text-zinc-200 hover:bg-zinc-800 p-1.5 rounded-lg transition-colors';

// Join a directory + child name using the directory's own separator style so
// the same code works on Linux (Pi) and Windows (dev box).
function _joinPath(dir, name) {
  const win = /\\/.test(dir) || /^[A-Za-z]:$/.test(dir);
  const sep = win ? '\\' : '/';
  if (dir.endsWith('/') || dir.endsWith('\\')) return dir + name;
  return dir + sep + name;
}
function _baseName(p) { return p.split(/[\\/]/).filter(Boolean).pop() || p; }

function showFilesError(msg) {
  const el = document.getElementById('files-error');
  el.textContent = msg; el.classList.remove('hidden');
}
function hideFilesError() { document.getElementById('files-error').classList.add('hidden'); }

async function loadFiles(path) {
  if (path === undefined) path = _filesPath; // refresh current dir
  hideFilesError();
  try {
    const q = path ? ('?path=' + encodeURIComponent(path)) : '';
    const data = await apiFetch('GET', '/files/list' + q);
    _filesPath = data.path;
    _filesParent = data.parent;
    document.getElementById('files-path').textContent = data.path;
    renderFiles(data);
  } catch (e) {
    showFilesError(e.message);
  }
}

function renderFiles(data) {
  const tbody = document.getElementById('files-tbody');
  const empty = document.getElementById('files-empty');
  const entries = data.entries || [];
  empty.classList.toggle('hidden', entries.length > 0);
  tbody.innerHTML = entries.map(e => fileRowHTML(e, data.path)).join('');
}

function fileRowHTML(e, dir) {
  const full = _joinPath(dir, e.name);
  const enc = encodeURIComponent(full);
  const icon = e.is_dir ? _ICO_FOLDER : _ICO_FILE;
  const link = e.is_symlink ? _ICO_LINK : '';
  const name = `<button onclick="fileOpen('${enc}', ${e.is_dir ? 'true' : 'false'})" class="flex items-center gap-2 min-w-0 text-left ${e.is_dir ? 'text-zinc-100' : 'text-zinc-300'} hover:text-indigo-300 transition-colors">${icon}<span class="truncate">${esc(e.name)}</span>${link}</button>`;
  const size = e.is_dir ? '<span class="text-zinc-600">—</span>' : fmtBytes(e.size);
  const dl = e.is_dir ? '' :
    `<a href="/api/files/download?path=${enc}" title="Download" class="${_FILE_ACT_CLS}"><svg class="w-4 h-4" fill="none" stroke="currentColor" stroke-width="1.8" viewBox="0 0 24 24"><path stroke-linecap="round" stroke-linejoin="round" d="M3 16.5v2.25A2.25 2.25 0 005.25 21h13.5A2.25 2.25 0 0021 18.75V16.5M16.5 12L12 16.5m0 0L7.5 12m4.5 4.5V3"/></svg></a>`;
  const actions = `<div class="flex items-center justify-end gap-1">${dl}
    <button onclick="fileRename('${enc}')" title="Rename" class="${_FILE_ACT_CLS}"><svg class="w-4 h-4" fill="none" stroke="currentColor" stroke-width="1.8" viewBox="0 0 24 24"><path stroke-linecap="round" stroke-linejoin="round" d="M16.862 4.487l1.687-1.688a1.875 1.875 0 112.652 2.652L10.582 16.07a4.5 4.5 0 01-1.897 1.13L6 18l.8-2.685a4.5 4.5 0 011.13-1.897l8.932-8.931z"/></svg></button>
    <button onclick="fileDelete('${enc}', ${e.is_dir ? 'true' : 'false'})" title="Delete" class="${_FILE_ACT_CLS} hover:text-red-400"><svg class="w-4 h-4" fill="none" stroke="currentColor" stroke-width="1.8" viewBox="0 0 24 24"><path stroke-linecap="round" stroke-linejoin="round" d="M14.74 9l-.346 9m-4.788 0L9.26 9m9.968-3.21c.342.052.682.107 1.022.166m-1.022-.165L18.16 19.673a2.25 2.25 0 01-2.244 2.077H8.084a2.25 2.25 0 01-2.244-2.077L4.772 5.79m14.456 0a48.108 48.108 0 00-3.478-.397m-12 .562c.34-.059.68-.114 1.022-.165m0 0a48.11 48.11 0 013.478-.397m7.5 0v-.916c0-1.18-.91-2.164-2.09-2.201a51.964 51.964 0 00-3.32 0c-1.18.037-2.09 1.022-2.09 2.201v.916m7.5 0a48.667 48.667 0 00-7.5 0"/></svg></button>
  </div>`;
  return `<tr class="border-b border-zinc-800/60 hover:bg-zinc-800/30">
    <td class="px-4 py-2.5 max-w-0"><div class="truncate">${name}</div></td>
    <td class="px-4 py-2.5 text-zinc-400 tabular-nums whitespace-nowrap">${size}</td>
    <td class="px-4 py-2.5 text-zinc-500 text-xs whitespace-nowrap">${fmtDate(e.mtime)}</td>
    <td class="px-4 py-2.5 text-zinc-600 font-mono text-xs whitespace-nowrap">${esc(e.mode || '')}</td>
    <td class="px-4 py-2.5 ws-actions">${actions}</td>
  </tr>`;
}

function fileOpen(enc, isDir) {
  const p = decodeURIComponent(enc);
  if (isDir) loadFiles(p);
  else openFileViewer(p);
}

function fileGoUp() { if (_filesParent) loadFiles(_filesParent); }

function fileMkdir() {
  if (!_filesPath) return;
  const name = (prompt('New folder name:') || '').trim();
  if (!name) return;
  apiFetch('POST', '/files/mkdir', { path: _joinPath(_filesPath, name) })
    .then(() => { toast('Folder created'); loadFiles(); })
    .catch(e => toast('Create failed: ' + e.message));
}

function fileRename(enc) {
  const p = decodeURIComponent(enc);
  const base = _baseName(p);
  const next = (prompt('Rename to:', base) || '').trim();
  if (!next || next === base) return;
  const dir = p.slice(0, p.length - base.length); // keeps trailing separator
  apiFetch('POST', '/files/rename', { src: p, dst: dir + next })
    .then(() => { toast('Renamed'); loadFiles(); })
    .catch(e => toast('Rename failed: ' + e.message));
}

function fileDelete(enc, isDir) {
  const p = decodeURIComponent(enc);
  const base = _baseName(p);
  openConfirm(
    'Delete ' + (isDir ? 'folder' : 'file'),
    'Permanently delete "' + base + '"' + (isDir ? ' and everything inside it?' : '?'),
    async () => {
      try {
        await apiFetch('DELETE', '/files?path=' + encodeURIComponent(p) + (isDir ? '&recursive=true' : ''));
        toast('Deleted'); loadFiles();
      } catch (e) { toast('Delete failed: ' + e.message); }
    },
    true
  );
}

function triggerUpload() { document.getElementById('files-upload').click(); }

async function fileUpload(input) {
  const file = input.files && input.files[0];
  if (!file || !_filesPath) { input.value = ''; return; }
  const fd = new FormData();
  fd.append('path', _filesPath);
  fd.append('file', file);
  try {
    const res = await fetch('/api/files/upload', { method: 'POST', body: fd });
    if (!res.ok) {
      let detail; try { detail = (await res.json()).detail; } catch {}
      throw new Error(detail || ('HTTP ' + res.status));
    }
    toast('Uploaded ' + file.name); loadFiles();
  } catch (e) {
    toast('Upload failed: ' + e.message);
  } finally {
    input.value = '';
  }
}

// -- File viewer / editor modal --
async function openFileViewer(path) {
  try {
    const data = await apiFetch('GET', '/files/read?path=' + encodeURIComponent(path));
    _fileViewPath = data.path;
    document.getElementById('file-modal-title').textContent = _baseName(data.path);
    document.getElementById('file-modal-path').textContent = data.path;
    const ta = document.getElementById('file-content');
    const notice = document.getElementById('file-notice');
    const saveBtn = document.getElementById('file-save-btn');
    const dl = document.getElementById('file-download-link');
    dl.href = '/api/files/download?path=' + encodeURIComponent(data.path);
    if (data.binary || data.truncated) {
      ta.classList.add('hidden'); ta.value = '';
      notice.textContent = data.binary
        ? 'Binary file — preview not available. Use Download to fetch it.'
        : 'File is larger than 1 MB — not shown here. Use Download to fetch it.';
      notice.classList.remove('hidden');
      saveBtn.classList.add('hidden');
    } else {
      notice.classList.add('hidden');
      ta.value = data.content || '';
      ta.classList.remove('hidden');
      saveBtn.classList.remove('hidden');
    }
    document.getElementById('file-modal').classList.remove('hidden');
  } catch (e) {
    toast('Open failed: ' + e.message);
  }
}

function closeFileModal() {
  const m = document.getElementById('file-modal');
  if (m) m.classList.add('hidden');
  _fileViewPath = null;
}

async function saveFile() {
  if (!_fileViewPath) return;
  const content = document.getElementById('file-content').value;
  const btn = document.getElementById('file-save-btn');
  btn.disabled = true;
  try {
    await apiFetch('PUT', '/files/write', { path: _fileViewPath, content });
    toast('Saved'); closeFileModal(); loadFiles();
  } catch (e) {
    toast('Save failed: ' + e.message);
  } finally {
    btn.disabled = false;
  }
}

/* ======================================================================
 *  TERMINAL  (web SSH client — PTY on the server, xterm.js in the browser)
 * ==================================================================== */
let _term = null;         // xterm Terminal instance (created lazily, reused)
let _termFit = null;      // FitAddon
let _termWs = null;       // active WebSocket
let _termSid = null;      // id of the attached session
let _termSessions = [];

function _termLabel(s) {
  if (!s) return '';
  return (s.user ? s.user + '@' : '') + s.host + (s.port && s.port !== 22 ? ':' + s.port : '');
}

async function loadTermSessions() {
  try {
    const data = await apiFetch('GET', '/terminal/sessions');
    _termSessions = data.sessions || [];
    renderTermSessions();
  } catch { /* terminal may be unavailable; ignore */ }
}

function renderTermSessions() {
  const box = document.getElementById('term-sessions');
  const empty = document.getElementById('term-sessions-empty');
  if (!box) return;
  empty.classList.toggle('hidden', _termSessions.length > 0);
  box.innerHTML = _termSessions.map(s => {
    const active = s.id === _termSid;
    return `<div class="flex items-center gap-1 rounded-lg px-2 py-1.5 ${active ? 'bg-indigo-600/20 border border-indigo-500/40' : 'bg-zinc-800/60 border border-transparent hover:bg-zinc-800'}">
      <button onclick="attachTerm('${s.id}')" class="flex-1 min-w-0 text-left">
        <div class="truncate text-sm font-mono ${active ? 'text-indigo-200' : 'text-zinc-200'}">${esc(_termLabel(s))}</div>
        <div class="text-[10px] text-zinc-500">${fmtDate(s.created)}</div>
      </button>
      ${active ? '<span class="w-1.5 h-1.5 rounded-full bg-emerald-400 pulse-dot shrink-0"></span>' : ''}
      <button onclick="closeTerm('${s.id}')" title="Close session" class="shrink-0 text-zinc-500 hover:text-red-400 p-1 rounded transition-colors">
        <svg class="w-3.5 h-3.5" fill="none" stroke="currentColor" stroke-width="2" viewBox="0 0 24 24"><path stroke-linecap="round" stroke-linejoin="round" d="M6 18L18 6M6 6l12 12"/></svg>
      </button>
    </div>`;
  }).join('');
}

function openTermModal() {
  const m = document.getElementById('term-modal');
  if (!m) return;
  document.getElementById('term-error').classList.add('hidden');
  const u = document.getElementById('t-user');
  if (u && !u.value && _defaultUser) u.value = _defaultUser;
  m.classList.remove('hidden');
  setTimeout(() => { const h = document.getElementById('t-host'); if (h) h.focus(); }, 30);
}

function closeTermModal() {
  const m = document.getElementById('term-modal');
  if (m) m.classList.add('hidden');
}

async function submitTermSession() {
  const host = (document.getElementById('t-host').value || '').trim() || '127.0.0.1';
  const user = (document.getElementById('t-user').value || '').trim();
  const port = parseInt(document.getElementById('t-port').value, 10) || 22;
  const btn = document.getElementById('term-connect-btn');
  const spin = document.getElementById('term-connect-spin');
  const label = document.getElementById('term-connect-label');
  const err = document.getElementById('term-error');
  err.classList.add('hidden');
  btn.disabled = true; spin.classList.remove('hidden'); label.textContent = 'Connecting…';
  try {
    const d = _termDims();
    const s = await apiFetch('POST', '/terminal/sessions', {
      host, user: user || null, port, cols: d.cols, rows: d.rows,
    });
    closeTermModal();
    await loadTermSessions();
    attachTerm(s.id);
  } catch (e) {
    err.textContent = e.message; err.classList.remove('hidden');
  } finally {
    btn.disabled = false; spin.classList.add('hidden'); label.textContent = 'Connect';
  }
}

function ensureTerm() {
  if (_term) return _term;
  if (!window.Terminal) return null;
  _term = new window.Terminal({
    cursorBlink: true,
    fontFamily: 'ui-monospace, SFMono-Regular, Menlo, Consolas, monospace',
    fontSize: 13,
    scrollback: 5000,
    theme: { background: '#0c0c0e', foreground: '#e4e4e7' },
  });
  if (window.FitAddon) {
    _termFit = new window.FitAddon.FitAddon();
    _term.loadAddon(_termFit);
  }
  _term.open(document.getElementById('term-xterm'));
  _term.onData(d => {
    if (_termWs && _termWs.readyState === 1) {
      _termWs.send(JSON.stringify({ type: 'input', data: d }));
    }
  });
  return _term;
}

function _termDims() {
  if (_term && _termFit) {
    try { _termFit.fit(); } catch {}
    return { cols: _term.cols, rows: _term.rows };
  }
  return { cols: 80, rows: 24 };
}

function sendTermResize() {
  if (!_term || !_termWs || _termWs.readyState !== 1) return;
  const d = _termDims();
  _termWs.send(JSON.stringify({ type: 'resize', cols: d.cols, rows: d.rows }));
}

function refitTerm() {
  if (!_term || !_termFit || _mainTab !== 'terminal') return;
  // Container must be visible for FitAddon to measure it, so defer a tick.
  setTimeout(() => { try { _termFit.fit(); sendTermResize(); } catch {} }, 40);
}

function setTermStatus(connected) {
  const live = document.getElementById('term-live');
  const disc = document.getElementById('term-disc');
  if (live) live.classList.toggle('hidden', !connected);
  if (disc) disc.classList.toggle('hidden', connected);
}

function attachTerm(id) {
  document.getElementById('term-placeholder').classList.add('hidden');
  document.getElementById('term-xterm').classList.remove('hidden');
  const term = ensureTerm();
  if (!term) { toast('Terminal unavailable in this browser'); return; }

  if (_termWs) { try { _termWs.close(); } catch {} _termWs = null; }
  _termSid = id;
  term.reset();
  const sess = _termSessions.find(s => s.id === id);
  document.getElementById('term-title').textContent = sess ? _termLabel(sess) : id;
  renderTermSessions();
  refitTerm();

  const proto = location.protocol === 'https:' ? 'wss' : 'ws';
  const ws = new WebSocket(proto + '://' + location.host + '/api/terminal/sessions/' + id + '/attach');
  ws.binaryType = 'arraybuffer';
  _termWs = ws;
  ws.onopen = () => { setTermStatus(true); sendTermResize(); term.focus(); };
  ws.onmessage = ev => {
    if (typeof ev.data === 'string') term.write(ev.data);
    else term.write(new Uint8Array(ev.data));
  };
  ws.onclose = () => {
    if (_termWs === ws) { setTermStatus(false); _termWs = null; }
    // The session may have ended server-side (logout/exit); refresh the list.
    loadTermSessions();
  };
  ws.onerror = () => setTermStatus(false);
}

function closeTerm(id) {
  const sess = _termSessions.find(s => s.id === id);
  openConfirm(
    'Close session',
    'Close SSH session ' + (sess ? _termLabel(sess) : id) + '? This disconnects it.',
    async () => {
      try { await apiFetch('DELETE', '/terminal/sessions/' + id); }
      catch (e) { toast('Close failed: ' + e.message); }
      if (_termSid === id) {
        if (_termWs) { try { _termWs.close(); } catch {} _termWs = null; }
        _termSid = null;
        if (_term) _term.reset();
        document.getElementById('term-xterm').classList.add('hidden');
        document.getElementById('term-placeholder').classList.remove('hidden');
        document.getElementById('term-title').textContent = 'no session';
        setTermStatus(false);
      }
      loadTermSessions();
    },
    true
  );
}

window.addEventListener('resize', () => { if (_mainTab === 'terminal') refitTerm(); });

// -- Init -----------------------------------------------------------------
loadStatus();
showTab(TABS.includes(location.hash.slice(1)) ? location.hash.slice(1) : 'system');
