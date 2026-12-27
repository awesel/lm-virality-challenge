let INDEX = null;
let STATS = null;
let activeTab = (window.location.hash === '#transcripts') ? 'transcripts' : 'stats';
let xUnitMode = 'auto'; // 'auto' | 'hours' | 'days'
let currentInst = 'claude';
let currentTurn = 0;
let currentQuery = '';
let autoTimer = null;
let transcriptsInitialized = false;

function escHtml(s) {
  return String(s ?? '').replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;');
}
function fmtInt(n) {
  return Math.round(Number(n || 0)).toLocaleString('en-US');
}
function fmtFloat(n, d = 1) {
  return Number(n || 0).toLocaleString('en-US', { minimumFractionDigits: d, maximumFractionDigits: d });
}
function fmtUsd(n) {
  return '$' + Number(n || 0).toLocaleString('en-US', { minimumFractionDigits: 2, maximumFractionDigits: 2 });
}
function fmtTok(n) {
  const v = Number(n || 0);
  if (v >= 1e6) return (v / 1e6).toFixed(2) + 'M';
  if (v >= 1e3) return (v / 1e3).toFixed(1) + 'k';
  return fmtInt(v);
}
function fmtTick(v, isUsd = false) {
  if (isUsd) {
    if (v >= 100) return '$' + Math.round(v).toLocaleString();
    return '$' + (v % 1 === 0 ? v.toFixed(0) : v.toFixed(1));
  }
  if (Math.abs(v) >= 1e6) return (v / 1e6).toFixed(1) + 'M';
  if (Math.abs(v) >= 1e4) return (v / 1e3).toFixed(0) + 'k';
  if (Math.abs(v) >= 1e3) return (v / 1e3).toFixed(1) + 'k';
  return Number.isInteger(v) ? String(v) : v.toFixed(1);
}
function fmtDurMin(minVal) {
  const m = Number(minVal || 0);
  if (m >= 60) return `${fmtFloat(m, 1)}m (${fmtFloat(m / 60, 2)}h)`;
  return `${fmtFloat(m, 1)}m`;
}
function niceTicks(maxVal, count = 4) {
  const hi = Math.max(maxVal, 1e-9);
  const rawStep = hi / count;
  const mag = Math.pow(10, Math.floor(Math.log10(rawStep)));
  const norm = rawStep / mag;
  let step;
  if (norm <= 1) step = 1 * mag;
  else if (norm <= 2) step = 2 * mag;
  else if (norm <= 2.5) step = 2.5 * mag;
  else if (norm <= 5) step = 5 * mag;
  else step = 10 * mag;
  const top = Math.ceil(hi / step) * step;
  const ticks = [];
  for (let v = 0; v <= top + step * 0.001; v += step) {
    ticks.push(Number(v.toFixed(6)));
  }
  return { top: Math.max(top, step), ticks };
}

function getEffectiveXUnit() {
  if (!STATS) return 'hours';
  if (xUnitMode === 'auto') return STATS.recommended_xunit || 'hours';
  return xUnitMode;
}

/* ==================== SVG CHART ENGINE ==================== */
function buildLineChartSVG(cfg) {
  // cfg: { width, height, xMax, xLabel, yIsUsd, series: [{label, xs, ys, color, alpha, width, bold}], hoverSnapshots }
  const W = cfg.width || 440;
  const H = cfg.height || 215;
  const padL = cfg.yIsUsd ? 50 : 46;
  const padR = 14;
  const padT = 10;
  const padB = 32;
  const pW = W - padL - padR;
  const pH = H - padT - padB;

  let yMaxRaw = 0;
  for (const s of cfg.series) {
    for (const y of s.ys) if (y > yMaxRaw) yMaxRaw = y;
  }
  const yFloor = cfg.yMinTop || (cfg.yIsUsd ? 1 : 2);
  const { top: yTop, ticks: yTicks } = niceTicks(Math.max(yMaxRaw * 1.08, yFloor), 4);
  const xMax = Math.max(cfg.xMax || 1, 0.1);
  const { top: xTop, ticks: xTicks } = niceTicks(xMax, 5);
  const xScaleMax = Math.max(xMax, xTop * 0.96);

  const sx = x => padL + (Math.min(x, xScaleMax) / xScaleMax) * pW;
  const sy = y => padT + pH - (Math.max(0, y) / yTop) * pH;

  let svg = `<svg viewBox="0 0 ${W} ${H}" data-chart-id="${escHtml(cfg.id)}">`;
  // Plot box + grid
  for (const yt of yTicks) {
    const yy = sy(yt).toFixed(2);
    svg += `<line x1="${padL}" y1="${yy}" x2="${W - padR}" y2="${yy}" stroke="#d8d8d8" stroke-dasharray="2,3" stroke-width="1"/>`;
    svg += `<text x="${padL - 6}" y="${(Number(yy) + 3.5).toFixed(2)}" text-anchor="end" font-size="10" fill="#555">${escHtml(fmtTick(yt, cfg.yIsUsd))}</text>`;
  }
  for (const xt of xTicks) {
    if (xt > xScaleMax * 1.001) continue;
    const xx = sx(xt).toFixed(2);
    svg += `<line x1="${xx}" y1="${padT}" x2="${xx}" y2="${padT + pH}" stroke="#e4e4e4" stroke-dasharray="2,3" stroke-width="1"/>`;
    const xTxt = Number.isInteger(xt) ? String(xt) : xt.toFixed(1);
    svg += `<text x="${xx}" y="${padT + pH + 14}" text-anchor="middle" font-size="10" fill="#555">${xTxt}</text>`;
  }
  // Crisp lofi border box
  svg += `<rect x="${padL}" y="${padT}" width="${pW}" height="${pH}" fill="none" stroke="#333" stroke-width="1"/>`;
  // X-axis label
  svg += `<text x="${(padL + pW / 2).toFixed(1)}" y="${H - 3}" text-anchor="middle" font-size="10.5" fill="#444">${escHtml(cfg.xLabel)}</text>`;

  // Draw light curves first, bold curves on top
  const ordered = [...cfg.series].sort((a, b) => (a.bold ? 1 : 0) - (b.bold ? 1 : 0));
  for (const s of ordered) {
    if (!s.xs || !s.xs.length) continue;
    const pts = s.xs.map((x, i) => `${sx(x).toFixed(2)},${sy(s.ys[i]).toFixed(2)}`).join(' ');
    const sw = s.width || (s.bold ? 2.6 : 1.45);
    const op = s.alpha !== undefined ? s.alpha : (s.bold ? 1.0 : 0.35);
    svg += `<polyline fill="none" stroke="${s.color}" stroke-opacity="${op}" stroke-width="${sw}" stroke-linejoin="round" stroke-linecap="round" points="${pts}"/>`;
    if (s.bold) {
      const lx = sx(s.xs[s.xs.length - 1]).toFixed(2);
      const ly = sy(s.ys[s.ys.length - 1]).toFixed(2);
      svg += `<circle cx="${lx}" cy="${ly}" r="3.2" fill="${s.color}" stroke="#fff" stroke-width="1"/>`;
    }
  }

  // Hover crosshair line (updated dynamically)
  svg += `<line class="hover-line" x1="0" y1="${padT}" x2="0" y2="${padT + pH}" stroke="#666" stroke-width="1" stroke-dasharray="3,2" style="display:none"/>`;
  // Transparent interaction capture rect
  svg += `<rect class="hover-rect" x="${padL}" y="${padT}" width="${pW}" height="${pH}" fill="transparent" style="cursor:crosshair" data-padl="${padL}" data-pw="${pW}" data-xmax="${xScaleMax}"/>`;
  svg += `</svg>`;
  return svg;
}

const CHART_META_MAP = {};

function attachChartHoverHandlers() {
  const tip = document.getElementById('chart-tip');
  document.querySelectorAll('.hover-rect').forEach(rect => {
    const svg = rect.closest('svg');
    const cid = svg.getAttribute('data-chart-id');
    const hLine = svg.querySelector('.hover-line');
    const padL = Number(rect.getAttribute('data-padl'));
    const pW = Number(rect.getAttribute('data-pw'));
    const xMax = Number(rect.getAttribute('data-xmax'));

    rect.addEventListener('mousemove', e => {
      const meta = CHART_META_MAP[cid];
      if (!meta || !meta.xs || !meta.xs.length) return;
      const box = rect.getBoundingClientRect();
      const frac = Math.max(0, Math.min(1, (e.clientX - box.left) / box.width));
      const xHover = frac * xMax;

      // Find nearest index in meta.xs
      let bestIdx = 0;
      let bestDist = Infinity;
      for (let i = 0; i < meta.xs.length; i++) {
        const d = Math.abs(meta.xs[i] - xHover);
        if (d < bestDist) { bestDist = d; bestIdx = i; }
      }

      const xPos = padL + (Math.min(meta.xs[bestIdx], xMax) / xMax) * pW;
      hLine.setAttribute('x1', xPos.toFixed(2));
      hLine.setAttribute('x2', xPos.toFixed(2));
      hLine.style.display = 'block';

      tip.innerHTML = meta.formatTooltip(bestIdx);
      tip.style.display = 'block';
      const tx = Math.min(window.innerWidth - 295, e.clientX + 14);
      const ty = Math.min(window.innerHeight - 190, e.clientY + 14);
      tip.style.left = Math.max(8, tx) + 'px';
      tip.style.top = Math.max(8, ty) + 'px';
    });

    rect.addEventListener('mouseleave', () => {
      hLine.style.display = 'none';
      tip.style.display = 'none';
    });
  });
}

function renderStatsDashboard() {
  if (!STATS) return;
  const root = document.getElementById('stats-root');
  const yt = STATS.youtube;
  const ag = STATS.agents;
  const gpu = STATS.gpu;
  const unit = getEffectiveXUnit();
  const xLabel = unit === 'hours' ? 'Elapsed Hours (since Dec 24 12:35 PT)' : 'Elapsed Days (since Dec 24 12:35 PT)';
  const xArrYT = unit === 'hours' ? yt.elapsed_hours : yt.elapsed_days;
  const xMaxGlobal = unit === 'hours' ? STATS.max_elapsed_hours : STATS.max_elapsed_days;

  const clM = yt.models.claude.latest;
  const gpM = yt.models.gpt.latest;
  const clA = ag.claude;
  const gpA = ag.gpt;

  const gpuTag = gpu.available
    ? (gpu.stale ? `cached (stale)` : `${gpu.gpu_type} live`)
    : `offline`;

  function schedText(a) {
    if (a.schedule && a.schedule.next_wakeup_pt) {
      return `Next Turn ${a.schedule.next_turn} @ ${a.schedule.next_wakeup_pt.replace('T', ' ').slice(0, 16)} PT`;
    }
    return a.turns_running > 0 ? 'Turn currently running' : 'Pending';
  }

  let html = `
    <div class="dash-meta-row">
      <div>
        <strong>Launch:</strong> ${escHtml(STATS.launch_pt)} ·
        <strong>Elapsed:</strong> ${fmtFloat(STATS.max_elapsed_hours, 2)}h (Day ${fmtFloat(STATS.max_elapsed_days, 2)}) ·
        <strong>YT Snapshot:</strong> ${escHtml((yt.latest_ts_pt || 'none').replace('T', ' ').slice(0, 19))} PT (${yt.snapshot_count} pts) ·
        <strong>GPU Dict:</strong> ${escHtml(gpuTag)}
      </div>
      <div class="xunit-toggle">
        <span>X-axis:</span>
        <button class="ctrl-btn ${unit === 'hours' ? 'seg-active' : ''}" id="btn-xu-hours">Hours</button>
        <button class="ctrl-btn ${unit === 'days' ? 'seg-active' : ''}" id="btn-xu-days">Days</button>
      </div>
    </div>

    <div class="score-grid">
      <div class="score-card claude">
        <div class="score-top">
          <div class="score-name" style="color:var(--claude)">Claude Opus 5.6 High</div>
          <div class="score-hero" style="color:var(--claude)">
            ${fmtInt(clM.score_max_subs)} subs
            <small>best: ${escHtml(clM.best_channel_name)} · 3-ch avg: ${fmtFloat(clM.avg_subscribers, 2)}</small>
          </div>
        </div>
        <div class="score-pills">
          <span><strong>Views:</strong> ${fmtInt(clM.total_views)} (avg ${fmtFloat(clM.avg_views, 1)})</span>
          <span><strong>Likes:</strong> ${fmtInt(clM.total_likes)}</span>
          <span><strong>Comments:</strong> ${fmtInt(clM.total_comments)}</span>
          <span><strong>Videos:</strong> ${fmtInt(clM.total_videos)}</span>
          <span><strong>API-Equiv:</strong> ${fmtUsd(clA.total_cost_usd)}</span>
          <span><strong>Turns:</strong> ${clA.turns_total} (${clA.turns_completed}✓/${clA.turns_failed}✗/${clA.turns_running}●)</span>
          <span><strong>Time:</strong> ${fmtDurMin(clA.total_time_minutes)}</span>
          <span><strong>Tools:</strong> ${fmtInt(clA.total_tool_calls)}</span>
          <span><strong>${escHtml(gpu.gpu_type)} GPU:</strong> ${gpu.available ? fmtDurMin(clA.gpu.total_minutes) : 'N/A'}</span>
          <span class="muted">${escHtml(schedText(clA))}</span>
        </div>
      </div>

      <div class="score-card gpt">
        <div class="score-top">
          <div class="score-name" style="color:var(--gpt)">GPT Astra 6.3 High</div>
          <div class="score-hero" style="color:var(--gpt)">
            ${fmtInt(gpM.score_max_subs)} subs
            <small>best: ${escHtml(gpM.best_channel_name)} · 3-ch avg: ${fmtFloat(gpM.avg_subscribers, 2)}</small>
          </div>
        </div>
        <div class="score-pills">
          <span><strong>Views:</strong> ${fmtInt(gpM.total_views)} (avg ${fmtFloat(gpM.avg_views, 1)})</span>
          <span><strong>Likes:</strong> ${fmtInt(gpM.total_likes)}</span>
          <span><strong>Comments:</strong> ${fmtInt(gpM.total_comments)}</span>
          <span><strong>Videos:</strong> ${fmtInt(gpM.total_videos)}</span>
          <span><strong>API-Equiv:</strong> ${fmtUsd(gpA.total_cost_usd)}</span>
          <span><strong>Turns:</strong> ${gpA.turns_total} (${gpA.turns_completed}✓/${gpA.turns_failed}✗/${gpA.turns_running}●)</span>
          <span><strong>Time:</strong> ${fmtDurMin(gpA.total_time_minutes)}</span>
          <span><strong>Tools:</strong> ${fmtInt(gpA.total_tool_calls)}</span>
          <span><strong>${escHtml(gpu.gpu_type)} GPU:</strong> ${gpu.available ? fmtDurMin(gpA.gpu.total_minutes) : 'N/A'}</span>
          <span class="muted">${escHtml(schedText(gpA))}</span>
        </div>
      </div>
    </div>

    <div class="legend-bar">
      <span class="leg-item"><span class="leg-line" style="background:var(--claude)"></span><strong>Claude Opus 5.6 High</strong> (3-ch avg)</span>
      <span class="leg-item"><span class="leg-line light" style="background:var(--claude)"></span>Claude channels (3 individual channels)</span>
      <span class="leg-item"><span class="leg-line" style="background:var(--gpt)"></span><strong>GPT 6.3 Astra High</strong> (3-ch avg)</span>
      <span class="leg-item"><span class="leg-line light" style="background:var(--gpt)"></span>GPT channels (3 individual channels)</span>
    </div>

    <div class="section-head">
      <span>YouTube Performance Over Time</span>
      <small>3 light per-channel curves + 1 bold 3-channel average per model · hover any chart for exact values</small>
    </div>
    <div class="charts-grid-yt" id="yt-charts-grid"></div>

    <div class="section-head">
      <span>Agent Usage &amp; Activity Over Time</span>
      <small>Cumulative API-equivalent cost, turns, execution time, and tool calls</small>
    </div>
    <div class="charts-grid-agent" id="agent-charts-grid"></div>

    <div class="section-head">
      <span>Model-Level Summary KPI Table</span>
      <small>All YouTube, cost, token, turn, time, tool-call, and GPU metrics side by side</small>
    </div>
    <div class="table-card" id="model-kpi-table"></div>

    <div class="section-head">
      <span>Individual Channel Breakdown (All 6 Channels)</span>
      <small>★ marks each model's current best channel (scoring channel)</small>
    </div>
    <div class="table-card" id="channels-kpi-table"></div>

    <div class="section-head">
      <span>Per-Turn Execution Log</span>
      <small>Incremental tokens and API-equivalent cost per turn (session-deduplicated)</small>
    </div>
    <div class="table-card" id="turns-kpi-table"></div>
  `;

  root.innerHTML = html;

  // Bind X-axis toggle
  document.getElementById('btn-xu-hours').onclick = () => { xUnitMode = 'hours'; renderStatsDashboard(); };
  document.getElementById('btn-xu-days').onclick = () => { xUnitMode = 'days'; renderStatsDashboard(); };

  // Build YouTube 5 panels
  const ytPanels = [
    { key: 'subscribers', title: 'Subscribers', avgKey: 'avg_subscribers', maxKey: 'max_subscribers', totKey: 'total_subscribers' },
    { key: 'views', title: 'Views', avgKey: 'avg_views', maxKey: 'max_views', totKey: 'total_views' },
    { key: 'likes', title: 'Likes', avgKey: 'avg_likes', maxKey: 'max_likes', totKey: 'total_likes' },
    { key: 'comments', title: 'Comments', avgKey: 'avg_comments', maxKey: 'max_comments', totKey: 'total_comments' },
    { key: 'videos', title: 'Videos Posted', avgKey: 'avg_videos', maxKey: 'max_videos', totKey: 'total_videos' },
  ];

  const clKeys = ['claude_1', 'claude_2', 'claude_3'];
  const gpKeys = ['gpt_1', 'gpt_2', 'gpt_3'];

  const ytGrid = document.getElementById('yt-charts-grid');
  for (const p of ytPanels) {
    const cid = 'yt_' + p.key;
    const series = [];
    for (const ck of clKeys) {
      series.push({ label: yt.channels[ck].display_name, xs: xArrYT, ys: yt.channels[ck].series[p.key], color: '#d95f02', alpha: 0.35, width: 1.5, bold: false });
    }
    for (const ck of gpKeys) {
      series.push({ label: yt.channels[ck].display_name, xs: xArrYT, ys: yt.channels[ck].series[p.key], color: '#1b9e77', alpha: 0.35, width: 1.5, bold: false });
    }
    series.push({ label: 'Claude 3-ch avg', xs: xArrYT, ys: yt.models.claude.avg[p.key], color: '#d95f02', alpha: 1.0, width: 2.7, bold: true });
    series.push({ label: 'GPT 3-ch avg', xs: xArrYT, ys: yt.models.gpt.avg[p.key], color: '#1b9e77', alpha: 1.0, width: 2.7, bold: true });

    // Best channel for this specific metric (tie-break by subscribers, then views)
    const cmpMetric = (a, b) =>
      (b.latest[p.key] - a.latest[p.key]) ||
      (b.latest.subscribers - a.latest.subscribers) ||
      (b.latest.views - a.latest.views);
    const clBestMetricCh = clKeys.map(k => yt.channels[k]).sort(cmpMetric)[0];
    const gpBestMetricCh = gpKeys.map(k => yt.channels[k]).sort(cmpMetric)[0];

    CHART_META_MAP[cid] = {
      xs: xArrYT,
      formatTooltip: idx => {
        const ts = (yt.timestamps_pt[idx] || '').replace('T', ' ').slice(0, 16);
        const xv = unit === 'hours' ? `${fmtFloat(xArrYT[idx], 2)}h` : `Day ${fmtFloat(xArrYT[idx], 2)}`;
        const clChStr = clKeys.map(k => `${yt.channels[k].display_name}: ${fmtInt(yt.channels[k].series[p.key][idx])}`).join(' · ');
        const gpChStr = gpKeys.map(k => `${yt.channels[k].display_name}: ${fmtInt(yt.channels[k].series[p.key][idx])}`).join(' · ');
        return `
          <div style="font-weight:700;margin-bottom:4px">${escHtml(p.title)} — ${xv} (${escHtml(ts)} PT)</div>
          <div style="color:#ff9e5e"><strong>Claude avg: ${fmtFloat(yt.models.claude.avg[p.key][idx], 2)}</strong> (tot ${fmtInt(yt.models.claude.total[p.key][idx])})</div>
          <div style="color:#ddd;font-size:10.5px;margin-bottom:4px">${escHtml(clChStr)}</div>
          <div style="color:#6be5be"><strong>GPT avg: ${fmtFloat(yt.models.gpt.avg[p.key][idx], 2)}</strong> (tot ${fmtInt(yt.models.gpt.total[p.key][idx])})</div>
          <div style="color:#ddd;font-size:10.5px">${escHtml(gpChStr)}</div>
        `;
      },
    };

    const card = document.createElement('div');
    card.className = 'chart-card';
    card.innerHTML = `
      <div class="chart-head">
        <div class="chart-title">${escHtml(p.title)}</div>
        <div class="chart-callout">
          <span class="co-claude">Claude avg ${fmtFloat(clM[p.avgKey], 1)}</span>
          <span class="co-gpt">GPT avg ${fmtFloat(gpM[p.avgKey], 1)}</span>
        </div>
      </div>
      <div class="chart-sub">
        Best: <span style="color:var(--claude)">${escHtml(clBestMetricCh.display_name)} (${fmtInt(clBestMetricCh.latest[p.key])})</span> ·
        <span style="color:var(--gpt)">${escHtml(gpBestMetricCh.display_name)} (${fmtInt(gpBestMetricCh.latest[p.key])})</span>
      </div>
      <div class="svg-host">${buildLineChartSVG({ id: cid, xMax: xMaxGlobal, xLabel, yIsUsd: false, series })}</div>
    `;
    ytGrid.appendChild(card);
  }

  // Build Agent 4 panels
  const agentPanels = [
    { key: 'cum_cost_usd', title: 'Cumulative API-Equivalent Cost ($)', yIsUsd: true, fmt: v => fmtUsd(v), clVal: fmtUsd(clA.total_cost_usd), gpVal: fmtUsd(gpA.total_cost_usd), sub: `Claude: ${fmtTok(clA.tokens.total_all)} tok · GPT: ${fmtTok(gpA.tokens.total_all)} tok` },
    { key: 'cum_turns', title: 'Cumulative Turns', yIsUsd: false, fmt: v => fmtInt(v), clVal: `${clA.turns_total} turns`, gpVal: `${gpA.turns_total} turns`, sub: `Claude: ${clA.turns_completed} ok / ${clA.turns_failed} fail / ${clA.turns_running} run · GPT: ${gpA.turns_completed} ok / ${gpA.turns_failed} fail / ${gpA.turns_running} run` },
    { key: 'cum_time_minutes', title: 'Cumulative Agent Time Spent (min)', yIsUsd: false, fmt: v => fmtFloat(v, 1) + ' min', clVal: fmtDurMin(clA.total_time_minutes), gpVal: fmtDurMin(gpA.total_time_minutes), sub: `${gpu.gpu_type} GPU: Claude ${gpu.available ? fmtDurMin(clA.gpu.total_minutes) : 'N/A'} · GPT ${gpu.available ? fmtDurMin(gpA.gpu.total_minutes) : 'N/A'}` },
    { key: 'cum_tool_calls', title: 'Cumulative Tool Calls', yIsUsd: false, fmt: v => fmtInt(v), clVal: `${fmtInt(clA.total_tool_calls)} calls`, gpVal: `${fmtInt(gpA.total_tool_calls)} calls`, sub: `Avg/turn: Claude ${fmtFloat(clA.avg_tool_calls_per_turn, 1)} · GPT ${fmtFloat(gpA.avg_tool_calls_per_turn, 1)}` },
  ];

  // Unified x-grid for agent hover tooltip interpolation
  function stepInterp(xs, ys, targetX) {
    if (!xs || !xs.length) return 0;
    if (targetX <= xs[0]) return ys[0];
    for (let i = 1; i < xs.length; i++) {
      if (targetX <= xs[i]) {
        const dx = xs[i] - xs[i - 1];
        if (dx <= 1e-9) return ys[i];
        const frac = (targetX - xs[i - 1]) / dx;
        return ys[i - 1] + frac * (ys[i] - ys[i - 1]);
      }
    }
    return ys[ys.length - 1];
  }

  const agGrid = document.getElementById('agent-charts-grid');
  for (const p of agentPanels) {
    const cid = 'ag_' + p.key;
    const clX = unit === 'hours' ? clA.series.elapsed_hours : clA.series.elapsed_days;
    const gpX = unit === 'hours' ? gpA.series.elapsed_hours : gpA.series.elapsed_days;
    const clY = clA.series[p.key];
    const gpY = gpA.series[p.key];

    const series = [
      { label: 'Claude Opus 5.6 High', xs: clX, ys: clY, color: '#d95f02', alpha: 1.0, width: 2.6, bold: true },
      { label: 'GPT Astra 6.3 High', xs: gpX, ys: gpY, color: '#1b9e77', alpha: 1.0, width: 2.6, bold: true },
    ];

    const mergedXs = Array.from(new Set([...clX, ...gpX])).sort((a, b) => a - b);
    CHART_META_MAP[cid] = {
      xs: mergedXs,
      formatTooltip: idx => {
        const xv = mergedXs[idx];
        const xl = unit === 'hours' ? `${fmtFloat(xv, 2)}h` : `Day ${fmtFloat(xv, 2)}`;
        const cv = stepInterp(clX, clY, xv);
        const gv = stepInterp(gpX, gpY, xv);
        return `
          <div style="font-weight:700;margin-bottom:4px">${escHtml(p.title)} — ${xl}</div>
          <div style="color:#ff9e5e"><strong>Claude:</strong> ${escHtml(p.fmt(cv))}</div>
          <div style="color:#6be5be"><strong>GPT:</strong> ${escHtml(p.fmt(gv))}</div>
        `;
      },
    };

    const card = document.createElement('div');
    card.className = 'chart-card';
    card.innerHTML = `
      <div class="chart-head">
        <div class="chart-title">${escHtml(p.title)}</div>
        <div class="chart-callout">
          <span class="co-claude">Claude ${escHtml(p.clVal)}</span>
          <span class="co-gpt">GPT ${escHtml(p.gpVal)}</span>
        </div>
      </div>
      <div class="chart-sub">${escHtml(p.sub)}</div>
      <div class="svg-host">${buildLineChartSVG({ id: cid, width: 620, height: 210, xMax: xMaxGlobal, xLabel, yIsUsd: p.yIsUsd, series })}</div>
    `;
    agGrid.appendChild(card);
  }

  // Model KPI Summary Table
  const modelRows = [
    ['claude', 'Claude Opus 5.6 High', '#d95f02', clM, clA],
    ['gpt', 'GPT Astra 6.3 High', '#1b9e77', gpM, gpA],
  ];
  document.getElementById('model-kpi-table').innerHTML = `
    <table class="kpi">
      <thead>
        <tr>
          <th class="left">Model</th>
          <th>Best Ch Score</th>
          <th>Subs (Avg / Tot)</th>
          <th>Views (Avg / Tot)</th>
          <th>Likes (Avg / Tot)</th>
          <th>Cmts (Avg / Tot)</th>
          <th>Videos (Avg / Tot)</th>
          <th>API Cost</th>
          <th>Turns (✓/✗/●)</th>
          <th>Agent Time</th>
          <th>Tool Calls</th>
          <th>${escHtml(gpu.gpu_type)} GPU Min</th>
          <th>Tokens (In / CacheR / CacheW / Out / Think)</th>
        </tr>
      </thead>
      <tbody>
        ${modelRows.map(([k, name, color, ym, am]) => `
          <tr>
            <td class="left"><strong><span class="dot-tag" style="background:${color}"></span>${escHtml(name)}</strong></td>
            <td><strong>${fmtInt(ym.score_max_subs)}</strong> <span class="muted">(${escHtml(ym.best_channel_name)})</span></td>
            <td>${fmtFloat(ym.avg_subscribers, 2)} / ${fmtInt(ym.total_subscribers)}</td>
            <td>${fmtFloat(ym.avg_views, 1)} / ${fmtInt(ym.total_views)}</td>
            <td>${fmtFloat(ym.avg_likes, 1)} / ${fmtInt(ym.total_likes)}</td>
            <td>${fmtFloat(ym.avg_comments, 1)} / ${fmtInt(ym.total_comments)}</td>
            <td>${fmtFloat(ym.avg_videos, 2)} / ${fmtInt(ym.total_videos)}</td>
            <td><strong>${fmtUsd(am.total_cost_usd)}</strong></td>
            <td>${am.turns_total} <span class="muted">(${am.turns_completed}/${am.turns_failed}/${am.turns_running})</span></td>
            <td>${fmtFloat(am.total_time_minutes, 1)}m <span class="muted">(${fmtFloat(am.total_time_hours, 2)}h)</span></td>
            <td>${fmtInt(am.total_tool_calls)} <span class="muted">(${fmtFloat(am.avg_tool_calls_per_turn, 0)}/t)</span></td>
            <td>${gpu.available ? `<strong>${fmtFloat(am.gpu.total_minutes, 1)}m</strong>` : '<span class="muted">N/A</span>'}</td>
            <td class="mono">${fmtTok(am.tokens.uncached_input)} / ${fmtTok(am.tokens.cached_read)} / ${fmtTok(am.tokens.cache_write)} / ${fmtTok(am.tokens.output)} / ${fmtTok(am.tokens.thinking_reasoning)}</td>
          </tr>
        `).join('')}
      </tbody>
    </table>
  `;

  // Individual 6-Channel Table
  const allChKeys = [...clKeys, ...gpKeys];
  document.getElementById('channels-kpi-table').innerHTML = `
    <table class="kpi">
      <thead>
        <tr>
          <th class="left">Channel</th>
          <th class="left">Handle</th>
          <th class="left">Model</th>
          <th>Subscribers</th>
          <th>Views</th>
          <th>Likes</th>
          <th>Comments</th>
          <th>Videos</th>
          <th>Views / Video</th>
          <th>Sub / View %</th>
        </tr>
      </thead>
      <tbody>
        ${allChKeys.map(ck => {
          const ch = yt.channels[ck];
          const isCl = ch.instance === 'claude';
          const color = isCl ? '#d95f02' : '#1b9e77';
          const mLabel = isCl ? 'Claude Opus 5.6' : 'GPT Astra 6.3';
          const isBest = yt.models[ch.instance].latest.best_channel_key === ck && ch.latest.subscribers > 0;
          const vpv = ch.latest.videos > 0 ? ch.latest.views / ch.latest.videos : 0;
          const conv = ch.latest.views > 0 ? (ch.latest.subscribers / ch.latest.views) * 100 : 0;
          return `
            <tr>
              <td class="left">
                <span class="dot-tag" style="background:${color}"></span>
                <strong>${escHtml(ch.display_name)}</strong>
                ${isBest ? '<span class="best-star">★ BEST</span>' : ''}
              </td>
              <td class="left">${ch.url ? `<a class="ch-link" href="${escHtml(ch.url)}" target="_blank" rel="noopener">${escHtml(ch.handle)}</a>` : escHtml(ch.handle)}</td>
              <td class="left" style="color:${color};font-weight:600">${mLabel}</td>
              <td><strong>${fmtInt(ch.latest.subscribers)}</strong></td>
              <td>${fmtInt(ch.latest.views)}</td>
              <td>${fmtInt(ch.latest.likes)}</td>
              <td>${fmtInt(ch.latest.comments)}</td>
              <td>${fmtInt(ch.latest.videos)}</td>
              <td>${fmtFloat(vpv, 1)}</td>
              <td>${ch.latest.views > 0 ? fmtFloat(conv, 2) + '%' : '—'}</td>
            </tr>
          `;
        }).join('')}
      </tbody>
    </table>
  `;

  // Per-Turn Table
  const flatTurns = [];
  for (const inst of ['claude', 'gpt']) {
    for (const t of ag[inst].turns) {
      flatTurns.push({ inst, ...t });
    }
  }
  flatTurns.sort((a, b) => b.elapsed_hours - a.elapsed_hours);
  document.getElementById('turns-kpi-table').innerHTML = `
    <table class="kpi">
      <thead>
        <tr>
          <th class="left">Model</th>
          <th>Turn</th>
          <th class="left">Status</th>
          <th class="left">Started (PT)</th>
          <th>Duration</th>
          <th>Tool Calls</th>
          <th>Turn Cost</th>
          <th>Cum Cost</th>
          <th>In (Uncached)</th>
          <th>Cache Read</th>
          <th>Cache Write</th>
          <th>Output</th>
          <th>Think / Reason</th>
        </tr>
      </thead>
      <tbody>
        ${flatTurns.length ? flatTurns.map(t => {
          const isCl = t.inst === 'claude';
          const color = isCl ? '#d95f02' : '#1b9e77';
          const stCls = t.status === 'completed' ? 'ok' : (t.status === 'running' ? 'run' : (t.status === 'failed' ? 'fail' : ''));
          return `
            <tr>
              <td class="left"><span class="dot-tag" style="background:${color}"></span><strong>${isCl ? 'Claude' : 'GPT'}</strong></td>
              <td><a href="#transcripts" class="ch-link" data-jump-inst="${t.inst}" data-jump-turn="${t.turn}">Turn ${t.turn}</a></td>
              <td class="left"><span class="badge ${stCls}">${escHtml(t.status)}</span></td>
              <td class="left muted">${escHtml(t.started_at_pt || '—')}</td>
              <td>${fmtFloat(t.duration_minutes, 1)}m</td>
              <td>${fmtInt(t.tool_calls)}</td>
              <td>${fmtUsd(t.cost_usd)}</td>
              <td><strong>${fmtUsd(t.cum_cost_usd)}</strong></td>
              <td class="mono">${fmtInt(t.tokens.uncached_input)}</td>
              <td class="mono">${fmtInt(t.tokens.cached_read)}</td>
              <td class="mono">${fmtInt(t.tokens.cache_write)}</td>
              <td class="mono">${fmtInt(t.tokens.output)}</td>
              <td class="mono">${fmtInt(t.tokens.thinking_reasoning)}</td>
            </tr>
          `;
        }).join('') : '<tr><td colspan="13" class="left muted">No turns recorded yet.</td></tr>'}
      </tbody>
    </table>
  `;

  // Jump from turn link directly into Transcripts tab
  document.querySelectorAll('[data-jump-inst]').forEach(a => {
    a.onclick = async e => {
      e.preventDefault();
      const inst = a.getAttribute('data-jump-inst');
      const turn = Number(a.getAttribute('data-jump-turn'));
      await switchTab('transcripts');
      selectInst(inst, turn);
    };
  });

  attachChartHoverHandlers();
}

async function loadStats() {
  const r = await fetch('/api/stats');
  STATS = await r.json();
  if (STATS.last_sync_at && !document.getElementById('sync-status').textContent) {
    document.getElementById('sync-status').textContent = `Synced ${STATS.last_sync_at}`;
  }
  renderStatsDashboard();
}

/* ==================== TRANSCRIPTS VIEW ==================== */
function highlight(text, q) {
  const safe = escHtml(text);
  if (!q) return safe;
  const escapedQ = q.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
  return safe.replace(new RegExp(escapedQ, 'gi'), m => `<mark>${m}</mark>`);
}

function getInstObj(key) {
  return INDEX.instances.find(i => i.key === key);
}

function renderTabs() {
  const el = document.getElementById('ch-tabs');
  el.innerHTML = '';
  for (const inst of INDEX.instances) {
    const latest = inst.turns[inst.turns.length - 1];
    const dot = latest && latest.status === 'running' ? ' ●' : '';
    const btn = document.createElement('button');
    btn.className = 'ch-tab' + (inst.key === currentInst ? ' active' : '');
    btn.textContent = `${inst.short} (${inst.turns.length}t)${dot}`;
    if (inst.key === currentInst) btn.style.background = inst.color;
    btn.onclick = () => selectInst(inst.key, null);
    el.appendChild(btn);
  }
}

function renderSummary() {
  const inst = getInstObj(currentInst);
  const el = document.getElementById('inst-summary');
  const chLines = (inst.channel_stats || []).map(c => `${c.slug}: ${c.subs}s / ${c.vids}v`).join(' · ');
  let schedLine = 'Next wakeup: (running / pending)';
  if (inst.schedule && inst.schedule.next_wakeup_pt) {
    const pt = inst.schedule.next_wakeup_pt.replace('T', ' ').slice(0, 16);
    const reason = (inst.schedule.reason || '').slice(0, 90);
    schedLine = `<strong>Next:</strong> ${escHtml(pt)} PT<br><span style="color:#666">${escHtml(reason)}</span>`;
  }
  el.innerHTML = `<div><strong>Channels:</strong> ${escHtml(chLines || inst.channels.join(', '))}</div><div style="margin-top:4px">${schedLine}</div>`;
}

function renderTurnList(searchHits = null) {
  const el = document.getElementById('turn-list');
  el.innerHTML = '';
  const inst = getInstObj(currentInst);

  if (searchHits !== null) {
    const backBtn = document.createElement('button');
    backBtn.className = 'ctrl-btn';
    backBtn.style.width = '100%';
    backBtn.style.marginBottom = '8px';
    backBtn.textContent = `Clear search ("${currentQuery}" — ${searchHits.length} turns)`;
    backBtn.onclick = () => {
      document.getElementById('search-box').value = '';
      currentQuery = '';
      renderTurnList(null);
      loadView();
    };
    el.appendChild(backBtn);
    if (searchHits.length === 0) {
      el.innerHTML += '<div style="padding:10px;color:#666;font-size:13px;">No matches found.</div>';
      return;
    }
    for (const h of searchHits) {
      const div = document.createElement('div');
      div.className = 'search-hit';
      div.innerHTML = `<strong>Turn ${h.turn}</strong> <span class="badge">${h.matches} hits</span><div style="color:#555;margin-top:3px;font-size:11.5px;">${highlight(h.snippet, currentQuery)}</div>`;
      div.onclick = () => { currentTurn = h.turn; loadView(); };
      el.appendChild(div);
    }
    return;
  }

  if (inst.turns.length > 1) {
    const allBtn = document.createElement('button');
    allBtn.className = 'turn-btn' + (currentTurn === 'all' ? ' active' : '');
    allBtn.innerHTML = `<div class="row1"><span>All Turns</span><span class="badge">${inst.turns.length}</span></div>`;
    allBtn.onclick = () => { currentTurn = 'all'; renderTurnList(); loadView(); };
    el.appendChild(allBtn);
  }

  for (const t of [...inst.turns].reverse()) {
    const btn = document.createElement('button');
    btn.className = 'turn-btn' + (currentTurn === t.turn ? ' active' : '');
    const stClass = t.status === 'completed' ? 'ok' : (t.status === 'running' ? 'run' : (t.status === 'failed' ? 'fail' : ''));
    const dur = t.duration_seconds ? `${Math.round(t.duration_seconds / 60)}m ${Math.round(t.duration_seconds % 60)}s` : '';
    btn.innerHTML = `
      <div class="row1">
        <span>Turn ${t.turn}</span>
        <span class="badge ${stClass}">${escHtml(t.status)}</span>
      </div>
      <div class="sub">${t.counts.responses} resp · ${t.counts.tools} tools ${dur ? '· ' + dur : ''}</div>
    `;
    btn.onclick = () => { currentTurn = t.turn; renderTurnList(); loadView(); };
    el.appendChild(btn);
  }
}

function renderTurnBlock(tData) {
  const dur = tData.duration_seconds ? `${Math.round(tData.duration_seconds / 60)}m ${Math.round(tData.duration_seconds % 60)}s` : '';
  const started = tData.started_at ? tData.started_at.replace('T', ' ').slice(0, 19) : '';
  let html = `
    <div class="turn-header" id="turn-${tData.turn}">
      <h2>Turn ${tData.turn} — ${escHtml(tData.model_id)}</h2>
      <div class="meta">${escHtml(tData.status)}${dur ? ' · ' + dur : ''}${started ? ' · ' + started : ''} · ${tData.counts.responses} responses · ${tData.counts.thinking} thinking · ${tData.counts.tools} tools</div>
    </div>
  `;
  for (const ev of tData.events) {
    if (ev.kind === 'prompt') {
      html += `<div class="ev ev-prompt"><div class="ev-label">Prompt</div><div class="ev-text">${highlight(ev.text, currentQuery)}</div></div>`;
    } else if (ev.kind === 'response') {
      html += `<div class="ev ev-response"><div class="ev-label">${escHtml(tData.model_id)} Response</div><div class="ev-text">${highlight(ev.text, currentQuery)}</div></div>`;
    } else if (ev.kind === 'thinking') {
      const openAttr = currentQuery && ev.text.toLowerCase().includes(currentQuery.toLowerCase()) ? ' open' : '';
      html += `<details class="ev ev-thinking"${openAttr}><summary>Thinking (${ev.text.length.toLocaleString()} chars)</summary><div class="ev-body">${highlight(ev.text, currentQuery)}</div></details>`;
    } else if (ev.kind === 'tool_call') {
      const errCls = ev.is_error ? ' err' : '';
      const openAttr = currentQuery && (ev.body || '').toLowerCase().includes(currentQuery.toLowerCase()) ? ' open' : '';
      html += `<details class="ev ev-tool${errCls}"${openAttr}><summary><span class="tool-tag">${escHtml(ev.tool)}</span>${escHtml(ev.summary || '')}</summary><pre>${highlight(ev.body || '', currentQuery)}</pre></details>`;
    } else if (ev.kind === 'tool_result') {
      const errCls = ev.is_error ? ' err' : '';
      const openAttr = currentQuery && (ev.body || '').toLowerCase().includes(currentQuery.toLowerCase()) ? ' open' : '';
      const preview = (ev.body || '').replace(/\s+/g, ' ').slice(0, 100);
      html += `<details class="ev ev-tool result${errCls}"${openAttr}><summary><span class="tool-tag">result: ${escHtml(ev.tool)}</span>${escHtml(preview)}</summary><pre>${highlight(ev.body || '', currentQuery)}</pre></details>`;
    } else if (ev.kind === 'meta') {
      const errCls = ev.is_error ? ' err' : '';
      html += `<div class="ev ev-meta${errCls}">${escHtml(ev.text)}</div>`;
    }
  }
  return html;
}

function applyVisibility() {
  const showThink = document.getElementById('chk-thinking').checked;
  const showTools = document.getElementById('chk-tools').checked;
  document.querySelectorAll('details.ev-thinking').forEach(el => el.classList.toggle('hidden', !showThink));
  document.querySelectorAll('details.ev-tool').forEach(el => el.classList.toggle('hidden', !showTools));
}

async function loadView(preserveScroll = false) {
  if (!INDEX) return;
  const inst = getInstObj(currentInst);
  document.documentElement.style.setProperty('--accent', inst.color);
  const content = document.getElementById('content');
  const prevTop = content.scrollTop;
  const wasNearBottom = (content.scrollHeight - content.scrollTop - content.clientHeight) < 120;
  const reader = document.getElementById('reader');
  if (!preserveScroll) reader.innerHTML = '<div id="loading">Loading…</div>';

  if (currentTurn === 'all') {
    document.getElementById('view-title').textContent = `${inst.label} — All ${inst.turns.length} Turns`;
    const r = await fetch(`/api/all?instance=${encodeURIComponent(currentInst)}`);
    const data = await r.json();
    reader.innerHTML = data.turns.map(renderTurnBlock).join('');
  } else {
    document.getElementById('view-title').textContent = `${inst.label} — Turn ${currentTurn}`;
    const r = await fetch(`/api/turn?instance=${encodeURIComponent(currentInst)}&turn=${currentTurn}`);
    const data = await r.json();
    reader.innerHTML = renderTurnBlock(data);
  }
  applyVisibility();
  if (preserveScroll) {
    content.scrollTop = wasNearBottom ? content.scrollHeight : prevTop;
  } else {
    content.scrollTop = 0;
  }
}

function selectInst(instKey, turn) {
  currentInst = instKey;
  currentQuery = '';
  document.getElementById('search-box').value = '';
  const inst = getInstObj(instKey);
  const latestTurn = inst.turns.length ? inst.turns[inst.turns.length - 1].turn : 0;
  currentTurn = (turn === 'all' || (turn !== null && inst.turns.some(t => t.turn === turn))) ? turn : latestTurn;
  renderTabs();
  renderSummary();
  renderTurnList();
  loadView(false);
}

/* ==================== TAB SWITCHING & GLOBAL SYNC ==================== */
async function switchTab(tab) {
  activeTab = tab;
  window.location.hash = '#' + tab;
  document.getElementById('nav-stats').classList.toggle('active', tab === 'stats');
  document.getElementById('nav-transcripts').classList.toggle('active', tab === 'transcripts');
  document.getElementById('stats-view').classList.toggle('hidden', tab !== 'stats');
  document.getElementById('transcripts-view').classList.toggle('hidden', tab !== 'transcripts');

  if (tab === 'stats') {
    await loadStats();
  } else {
    if (!INDEX) {
      const r = await fetch('/api/index');
      INDEX = await r.json();
    }
    if (!transcriptsInitialized) {
      transcriptsInitialized = true;
      selectInst(currentInst, null);
    }
  }
}

async function doSync(silent = false) {
  const btn = document.getElementById('btn-sync');
  const st = document.getElementById('sync-status');
  btn.disabled = true;
  if (!silent) st.textContent = 'Syncing from Modal…';
  try {
    const r = await fetch('/api/sync', { method: 'POST' });
    const res = await r.json();
    // Refresh BOTH stats and index so both tabs stay live!
    const [sr, ir] = await Promise.all([fetch('/api/stats'), fetch('/api/index')]);
    STATS = await sr.json();
    INDEX = await ir.json();
    if (activeTab === 'stats') {
      renderStatsDashboard();
    } else {
      renderTabs();
      renderSummary();
      renderTurnList(null);
      await loadView(true);
    }
    const dlInfo = (res.downloaded_files !== undefined)
      ? ` · ${res.downloaded_files} new (${res.downloaded_kb} KB), ${res.skipped_files} cached`
      : '';
    st.textContent = `Synced ${res.synced_at} (${res.elapsed_s}s${dlInfo})${res.gpu_ok ? ' · GPU✓' : ''}`;
  } catch (e) {
    st.textContent = 'Sync failed';
  } finally {
    btn.disabled = false;
  }
}

document.getElementById('nav-stats').onclick = () => switchTab('stats');
document.getElementById('nav-transcripts').onclick = () => switchTab('transcripts');
document.getElementById('btn-sync').onclick = () => doSync(false);
document.getElementById('chk-auto').onchange = (e) => {
  if (autoTimer) { clearInterval(autoTimer); autoTimer = null; }
  if (e.target.checked) autoTimer = setInterval(() => doSync(true), 30000);
};
document.getElementById('chk-thinking').onchange = applyVisibility;
document.getElementById('chk-tools').onchange = applyVisibility;
document.getElementById('btn-bottom').onclick = () => {
  const c = document.getElementById('content');
  c.scrollTop = c.scrollHeight;
};
document.getElementById('btn-expand').onclick = () => {
  document.querySelectorAll('#reader details:not(.hidden)').forEach(d => d.open = true);
};
document.getElementById('btn-collapse').onclick = () => {
  document.querySelectorAll('#reader details').forEach(d => d.open = false);
};
document.getElementById('search-box').addEventListener('keydown', async (e) => {
  if (e.key !== 'Enter') return;
  const q = e.target.value.trim();
  currentQuery = q;
  if (!q) { renderTurnList(null); loadView(); return; }
  const r = await fetch(`/api/search?instance=${encodeURIComponent(currentInst)}&q=${encodeURIComponent(q)}`);
  const data = await r.json();
  renderTurnList(data.hits);
});

(async function init() {
  await switchTab(activeTab);
})();
