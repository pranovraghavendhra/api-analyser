/**
 * dashboard.js — API Traffic Analyser live dashboard
 *
 * Manages:
 *  - SSE connection to /stream with exponential back-off reconnect
 *  - Per-endpoint card rendering & metric updates
 *  - Lightweight sparkline history (canvas 2D)
 *  - Aggregate summary bar
 *  - Anomaly/critical event log
 */

'use strict';

// ---------------------------------------------------------------------------
// Constants
// ---------------------------------------------------------------------------

const SPARKLINE_HISTORY = 60;   // data points retained per endpoint metric
const RECONNECT_BASE_MS  = 1000;
const RECONNECT_MAX_MS   = 30000;
const MAX_LOG_ROWS       = 60;

// Thresholds for value colouring (match settings.yaml analysis section)
const WARN_ERROR_RATE    = 0.10;
const CRIT_ERROR_RATE    = 0.15;
const WARN_LATENCY_MS    = 200;
const CRIT_LATENCY_MS    = 400;

// ---------------------------------------------------------------------------
// State
// ---------------------------------------------------------------------------

let evtSource          = null;
let reconnectAttempts  = 0;
let reconnectTimer     = null;

// E3 — uptime counter
let uptimeStart        = null;
let uptimeInterval     = null;

// { path: { latency: [], p95: [], errorRate: [], reqCount: [] } }
const sparkHistory = {};

// { path: DOMElement }
const cardElements = {};

// Aggregate running totals (reset each render tick is fine for this use case)
let latestByPath = {};

// ---------------------------------------------------------------------------
// DOM refs (set after DOMContentLoaded)
// ---------------------------------------------------------------------------

let $statusDot, $statusText, $headerTs;
let $endpointsGrid, $summaryTotal, $summaryAvgLat,
    $summaryAvgP95, $summaryAvgErr;
let $eventList;
let $uptimeCounter, $sparkTooltip;  // E3, E5

// ---------------------------------------------------------------------------
// Utilities
// ---------------------------------------------------------------------------

function fmt(val, decimals = 1) {
  if (val == null || isNaN(val)) return '—';
  return Number(val).toFixed(decimals);
}

function fmtMs(val) {
  if (val == null || isNaN(val)) return '—';
  return Math.round(val).toString();
}

function fmtPct(val) {
  if (val == null || isNaN(val)) return '—';
  return (val * 100).toFixed(1);
}

function fmtTs(ts) {
  // ts is a Unix timestamp float (seconds), NOT an ISO string
  try {
    const d = new Date(ts * 1000);
    return d.toLocaleTimeString('en-GB', { hour12: false });
  } catch { return ''; }
}

function fmtHMS(totalSeconds) {
  const s = Math.floor(totalSeconds);
  const h = Math.floor(s / 3600);
  const m = Math.floor((s % 3600) / 60);
  const sec = s % 60;
  return String(h).padStart(2, '0') + ':' +
         String(m).padStart(2, '0') + ':' +
         String(sec).padStart(2, '0');
}

function nowTs() {
  return new Date().toLocaleTimeString('en-GB', { hour12: false }) +
         '.' + String(new Date().getMilliseconds()).padStart(3, '0');
}

function clamp(v, lo, hi) { return Math.max(lo, Math.min(hi, v)); }

function latencyClass(ms) {
  if (ms == null) return '';
  if (ms >= CRIT_LATENCY_MS)  return 'critical';
  if (ms >= WARN_LATENCY_MS)  return 'warn';
  return 'ok';
}

function errorClass(rate) {
  if (rate == null) return '';
  if (rate >= CRIT_ERROR_RATE) return 'critical';
  if (rate >= WARN_ERROR_RATE) return 'warn';
  return 'ok';
}

// ---------------------------------------------------------------------------
// Sparkline renderer (canvas 2D — no dependencies)
// ---------------------------------------------------------------------------

function drawSparkline(canvas, values, colour) {
  if (!canvas) return;
  const W = canvas.offsetWidth  || 200;
  const H = canvas.offsetHeight || 36;

  // Only resize if needed (avoid unnecessary clears)
  if (canvas.width !== W || canvas.height !== H) {
    canvas.width  = W;
    canvas.height = H;
  }

  const ctx = canvas.getContext('2d');
  ctx.clearRect(0, 0, W, H);

  const pts = values.filter(v => v != null);
  if (pts.length < 2) return;

  const min = Math.min(...pts);
  const max = Math.max(...pts);
  const range = max - min || 1;

  const padT = 3, padB = 3;
  const xStep = W / (pts.length - 1);

  const x = (i) => i * xStep;
  const y = (v) => padT + (1 - (v - min) / range) * (H - padT - padB);

  // Fill
  const grad = ctx.createLinearGradient(0, 0, 0, H);
  grad.addColorStop(0, colour + '30');
  grad.addColorStop(1, colour + '00');

  ctx.beginPath();
  ctx.moveTo(x(0), y(pts[0]));
  for (let i = 1; i < pts.length; i++) ctx.lineTo(x(i), y(pts[i]));
  ctx.lineTo(x(pts.length - 1), H);
  ctx.lineTo(x(0), H);
  ctx.closePath();
  ctx.fillStyle = grad;
  ctx.fill();

  // Line
  ctx.beginPath();
  ctx.moveTo(x(0), y(pts[0]));
  for (let i = 1; i < pts.length; i++) ctx.lineTo(x(i), y(pts[i]));
  ctx.strokeStyle = colour;
  ctx.lineWidth = 1.5;
  ctx.lineJoin = 'round';
  ctx.stroke();
}

// ---------------------------------------------------------------------------
// Histogram renderer — E4 (canvas 2D, no libs)
// Buckets: <50ms, 50-100ms, 100-200ms, 200ms+
// We accumulate bucket hit counts over time as data arrives.
// ---------------------------------------------------------------------------

const HIST_BUCKETS = ['<50', '50-100', '100-200', '200+'];
const HIST_COLOURS = ['#3a9e6e', '#3a7a9e', '#c47d1a', '#b84040'];

function drawHistogram(canvas, bucketCounts) {
  if (!canvas) return;
  const W = canvas.offsetWidth  || 200;
  const H = canvas.offsetHeight || 32;

  if (canvas.width !== W || canvas.height !== H) {
    canvas.width  = W;
    canvas.height = H;
  }

  const ctx = canvas.getContext('2d');
  ctx.clearRect(0, 0, W, H);

  const total = bucketCounts.reduce((a, b) => a + b, 0);
  if (total === 0) return;

  const nBuckets = bucketCounts.length;
  const gap      = 3;
  const barW     = (W - gap * (nBuckets - 1)) / nBuckets;
  const maxCount = Math.max(...bucketCounts, 1);

  for (let i = 0; i < nBuckets; i++) {
    const ratio  = bucketCounts[i] / maxCount;
    const barH   = Math.max(ratio * (H - 2), ratio > 0 ? 2 : 0);
    const bx     = i * (barW + gap);
    const by     = H - barH;

    ctx.fillStyle = HIST_COLOURS[i] + '55';   // dim fill
    ctx.fillRect(bx, by, barW, barH);

    ctx.fillStyle = HIST_COLOURS[i];
    ctx.fillRect(bx, by, barW, 1.5);           // top cap line
  }
}



// ---------------------------------------------------------------------------
// Card creation & update
// ---------------------------------------------------------------------------

function ensureCard(path) {
  if (cardElements[path]) return cardElements[path];

  if (!sparkHistory[path]) {
    sparkHistory[path] = {
      latency:      new Array(SPARKLINE_HISTORY).fill(null),
      p95:          new Array(SPARKLINE_HISTORY).fill(null),
      errorRate:    new Array(SPARKLINE_HISTORY).fill(null),
      reqCount:     new Array(SPARKLINE_HISTORY).fill(null),
      // E4: accumulated histogram bucket counts [<50, 50-100, 100-200, 200+]
      histBuckets:  [0, 0, 0, 0],
      // E5: parallel timestamp array for sparkline tooltip
      latencyTs:    new Array(SPARKLINE_HISTORY).fill(null),
    };
  }

  const card = document.createElement('div');
  card.className = 'endpoint-card';
  card.dataset.path = path;
  card.innerHTML = `
    <div class="card-header">
      <div class="endpoint-path">${path}</div>
      <div class="card-flags">
        <span class="flag anomaly"  data-flag="anomaly">ANOMALY</span>
        <span class="flag critical" data-flag="critical">CRITICAL</span>
      </div>
    </div>
    <div class="metrics-row">
      <div class="metric">
        <div class="metric-label">MEAN LAT</div>
        <div class="metric-value" data-metric="latency">—<span class="metric-unit"> ms</span></div>
      </div>
      <div class="metric">
        <div class="metric-label">P95 LAT</div>
        <div class="metric-value" data-metric="p95">—<span class="metric-unit"> ms</span></div>
      </div>
      <div class="metric">
        <div class="metric-label">ERR RATE</div>
        <div class="metric-value" data-metric="errorRate">—<span class="metric-unit"> %</span></div>
      </div>
      <div class="metric">
        <div class="metric-label">REQ / WIN</div>
        <div class="metric-value" data-metric="reqCount">—</div>
      </div>
      <div class="metric">
        <div class="metric-label">REQ / S</div>
        <div class="metric-value" data-metric="reqPerSec">—</div>
      </div>
    </div>
    <div class="sparkline-wrap">
      <canvas data-spark="latency"></canvas>
    </div>
    <div class="histogram-wrap">
      <canvas data-hist="latency"></canvas>
    </div>
    <div class="histogram-labels">
      <span>&lt;50ms</span>
      <span>50-100</span>
      <span>100-200</span>
      <span>200ms+</span>
    </div>
    <div class="card-footer">
      <span class="card-last-seen" data-last-seen>—</span>
    </div>
  `;

  // Remove no-data overlay once first card is added
  const overlay = $endpointsGrid.querySelector('.no-data-overlay');
  if (overlay) $endpointsGrid.removeChild(overlay);

  $endpointsGrid.appendChild(card);
  cardElements[path] = card;

  // E5: bind sparkline tooltip after card is in DOM
  _bindSparkTooltip(card, path);

  return card;
}

function updateCard(path, metrics) {
  const card = ensureCard(path);
  const hist = sparkHistory[path];

  const meanLat   = metrics.mean_latency_ms;
  const p95Lat    = metrics.p95_latency_ms;
  const errRate   = metrics.error_rate;
  const reqCount  = metrics.request_count;
  const isAnomaly  = !!metrics.is_anomaly  || !!metrics.anomaly;
  const isCritical = !!metrics.is_critical || !!metrics.critical;

  // E1 — req/s derived from request_count / poll_interval (5s)
  const POLL_INTERVAL_S = 5;
  const reqPerSec = (reqCount != null) ? (reqCount / POLL_INTERVAL_S) : null;

  // E5 — record wall-clock timestamp for each sparkline point
  const nowWall = new Date().toLocaleTimeString('en-GB', { hour12: false });

  // Push to sparkline histories
  hist.latency.push(meanLat);       if (hist.latency.length   > SPARKLINE_HISTORY) hist.latency.shift();
  hist.p95.push(p95Lat);            if (hist.p95.length       > SPARKLINE_HISTORY) hist.p95.shift();
  hist.errorRate.push(errRate);     if (hist.errorRate.length > SPARKLINE_HISTORY) hist.errorRate.shift();
  hist.reqCount.push(reqCount);     if (hist.reqCount.length  > SPARKLINE_HISTORY) hist.reqCount.shift();
  hist.latencyTs.push(nowWall);     if (hist.latencyTs.length > SPARKLINE_HISTORY) hist.latencyTs.shift();

  // E4 — update histogram bucket counts
  if (meanLat != null) {
    if      (meanLat <  50)  hist.histBuckets[0]++;
    else if (meanLat < 100)  hist.histBuckets[1]++;
    else if (meanLat < 200)  hist.histBuckets[2]++;
    else                     hist.histBuckets[3]++;
  }

  // Update text nodes carefully (the value node is the first TEXT node)
  const setMetric = (attr, text, cls) => {
    const el = card.querySelector(`[data-metric="${attr}"]`);
    if (!el) return;
    const unit = el.querySelector('.metric-unit');
    el.textContent = text;
    if (unit) el.appendChild(unit);
    el.className = 'metric-value' + (cls ? ' ' + cls : '');
  };

  setMetric('latency',   fmtMs(meanLat),      latencyClass(meanLat));
  setMetric('p95',       fmtMs(p95Lat),        latencyClass(p95Lat));
  setMetric('errorRate', fmtPct(errRate),      errorClass(errRate));
  setMetric('reqCount',  reqCount  != null ? String(reqCount) : '—', '');
  setMetric('reqPerSec', reqPerSec != null ? fmt(reqPerSec, 1) : '—', ''); // E1

  // E2 — last-seen timestamp footer
  const lastSeenEl = card.querySelector('[data-last-seen]');
  if (lastSeenEl) lastSeenEl.textContent = nowWall;

  // Flags
  const anomalyFlag  = card.querySelector('[data-flag="anomaly"]');
  const criticalFlag = card.querySelector('[data-flag="critical"]');
  if (anomalyFlag)  anomalyFlag.style.opacity  = isAnomaly  ? '1' : '0';
  if (criticalFlag) criticalFlag.style.opacity = isCritical ? '1' : '0';

  // Card state classes
  card.classList.toggle('anomaly',  isAnomaly  && !isCritical);
  card.classList.toggle('critical', isCritical);

  // Sparkline
  const sparkCanvas = card.querySelector('[data-spark="latency"]');
  const sparkColour = isCritical ? '#b84040' : isAnomaly ? '#c47d1a' : '#3a7a9e';
  drawSparkline(sparkCanvas, hist.latency, sparkColour);

  // E4 — histogram
  const histCanvas = card.querySelector('[data-hist="latency"]');
  drawHistogram(histCanvas, hist.histBuckets);
}

// ---------------------------------------------------------------------------
// Summary bar
// ---------------------------------------------------------------------------

function updateSummary() {
  const paths = Object.keys(latestByPath);
  if (!paths.length) return;

  let totalReqs = 0, sumLat = 0, sumP95 = 0, sumErr = 0, n = 0;

  for (const p of paths) {
    const m = latestByPath[p];
    if (!m) continue;
    totalReqs += (m.request_count || 0);
    sumLat    += (m.mean_latency_ms || 0);
    sumP95    += (m.p95_latency_ms  || 0);
    sumErr    += (m.error_rate      || 0);
    n++;
  }

  if (!n) return;

  const avgLat = sumLat / n;
  const avgP95 = sumP95 / n;
  const avgErr = sumErr / n;

  const setText = (el, txt) => { if (el) el.textContent = txt; };
  setText($summaryTotal,   String(totalReqs));
  setText($summaryAvgLat,  fmtMs(avgLat));
  setText($summaryAvgP95,  fmtMs(avgP95));
  setText($summaryAvgErr,  fmtPct(avgErr) + ' %');

  if ($summaryAvgErr) {
    $summaryAvgErr.className = 'metric-value ' + errorClass(avgErr);
  }
}

// ---------------------------------------------------------------------------
// Event log
// ---------------------------------------------------------------------------

function logEvent(path, metrics) {
  const isAnomaly  = !!metrics.is_anomaly  || !!metrics.anomaly;
  const isCritical = !!metrics.is_critical || !!metrics.critical;

  if (!isAnomaly && !isCritical) return;

  const row = document.createElement('div');
  const cls = isCritical ? 'critical' : 'anomaly';
  row.className = `event-row ${cls}`;

  const msg = isCritical
    ? `critical — err ${fmtPct(metrics.error_rate)}%  lat ${fmtMs(metrics.mean_latency_ms)}ms`
    : `anomaly  — z-score threshold exceeded`;

  row.innerHTML = `
    <span class="ev-ts">${nowTs()}</span>
    <span class="ev-path">${path}</span>
    <span class="ev-msg">${msg}</span>
  `;

  $eventList.insertBefore(row, $eventList.firstChild);

  while ($eventList.children.length > MAX_LOG_ROWS) {
    $eventList.removeChild($eventList.lastChild);
  }
}
// ---------------------------------------------------------------------------
// E3 — Connection uptime counter
// ---------------------------------------------------------------------------

function startUptime() {
  uptimeStart = Date.now();
  if (uptimeInterval) clearInterval(uptimeInterval);
  uptimeInterval = setInterval(() => {
    if (!$uptimeCounter) return;
    const elapsed = Math.floor((Date.now() - uptimeStart) / 1000);
    $uptimeCounter.textContent = fmtHMS(elapsed);
  }, 1000);
  if ($uptimeCounter) $uptimeCounter.textContent = fmtHMS(0);
}

function stopUptime() {
  if (uptimeInterval) { clearInterval(uptimeInterval); uptimeInterval = null; }
  uptimeStart = null;
  if ($uptimeCounter) $uptimeCounter.textContent = '—';
}

// ---------------------------------------------------------------------------
// E5 — Sparkline hover tooltip binding
// ---------------------------------------------------------------------------

function _bindSparkTooltip(card, path) {
  const canvas = card.querySelector('[data-spark="latency"]');
  if (!canvas) return;

  canvas.addEventListener('mousemove', (e) => {
    const hist = sparkHistory[path];
    if (!hist) return;

    const pts = hist.latency;
    const tss = hist.latencyTs;
    const nonNull = pts.map((v, i) => ({ v, i })).filter(p => p.v != null);
    if (nonNull.length < 2) return;

    const rect   = canvas.getBoundingClientRect();
    const mouseX = e.clientX - rect.left;
    const W      = rect.width;
    const xStep  = W / (nonNull.length - 1);

    // Find closest point by x position
    let closestIdx = 0;
    let closestDist = Infinity;
    for (let k = 0; k < nonNull.length; k++) {
      const cx = k * xStep;
      const dist = Math.abs(mouseX - cx);
      if (dist < closestDist) { closestDist = dist; closestIdx = k; }
    }

    const pt  = nonNull[closestIdx];
    const val = pt.v;
    const ts  = tss[pt.i] || '—';

    if ($sparkTooltip) {
      $sparkTooltip.innerHTML = `${ts}<br>${Math.round(val)} ms`;
      // Position: above cursor, clamped to viewport
      const tx = Math.min(e.clientX + 10, window.innerWidth - 100);
      const ty = Math.max(e.clientY - 44, 4);
      $sparkTooltip.style.left = tx + 'px';
      $sparkTooltip.style.top  = ty + 'px';
      $sparkTooltip.classList.add('visible');
    }
  });

  canvas.addEventListener('mouseleave', () => {
    if ($sparkTooltip) $sparkTooltip.classList.remove('visible');
  });
}

// ---------------------------------------------------------------------------
// SSE connection
// ---------------------------------------------------------------------------

function setConnectionState(state) {
  // state: 'connecting' | 'connected' | 'disconnected'
  if ($statusDot)  { $statusDot.className  = `status-dot ${state}`; }
  if ($statusText) { $statusText.textContent = state.toUpperCase(); }

  // E3 — uptime counter control
  if (state === 'connected')    startUptime();
  if (state === 'disconnected') stopUptime();
  if (state === 'connecting')   stopUptime();
}

function connect() {
  setConnectionState('connecting');

  evtSource = new EventSource('/stream');

  evtSource.onopen = () => {
    reconnectAttempts = 0;
    setConnectionState('connected');
  };

  evtSource.onmessage = (e) => {
    try {
      const payload = JSON.parse(e.data);
      handlePayload(payload);
    } catch (err) {
      console.warn('[dashboard] Failed to parse SSE message:', err);
    }
  };

  evtSource.onerror = () => {
    setConnectionState('disconnected');
    evtSource.close();
    evtSource = null;
    scheduleReconnect();
  };

  evtSource.addEventListener('error', (e) => {
    // Server-sent error events (distinct from connection errors)
    console.warn('[dashboard] SSE error event:', e.data);
  });
}

function scheduleReconnect() {
  if (reconnectTimer) return;
  const delay = Math.min(RECONNECT_BASE_MS * Math.pow(1.6, reconnectAttempts), RECONNECT_MAX_MS);
  reconnectAttempts++;
  console.info(`[dashboard] Reconnecting in ${Math.round(delay / 1000)}s (attempt ${reconnectAttempts})`);
  reconnectTimer = setTimeout(() => {
    reconnectTimer = null;
    connect();
  }, delay);
}

// ---------------------------------------------------------------------------
// Payload handler
// ---------------------------------------------------------------------------

function handlePayload(payload) {
  /**
   * Expected shape from metrics_engine.py Redis publish:
   * {
   *   timestamp: "2024-01-01T12:00:00",
   *   metrics: {
   *     "/api/users":    { mean_latency_ms, p95_latency_ms, error_rate,
   *                        request_count, is_anomaly, is_critical },
   *     "/api/products": { … },
   *     …
   *   }
   * }
   */
  if (!payload || typeof payload !== 'object') return;

  const metrics = payload.metrics || payload.endpoints || payload; // tolerate flat or nested

  for (const [path, data] of Object.entries(metrics)) {
    if (typeof data !== 'object') continue;
    latestByPath[path] = data;
    updateCard(path, data);
    logEvent(path, data);
  }

  updateSummary();

  if ($headerTs && payload.timestamp) {
    $headerTs.textContent = fmtTs(payload.timestamp);
  }
}

// ---------------------------------------------------------------------------
// Clock
// ---------------------------------------------------------------------------

function startClock() {
  const tick = () => {
    if ($headerTs && !Object.keys(latestByPath).length) {
      // No data yet — show wall clock
      $headerTs.textContent = new Date().toLocaleTimeString('en-GB', { hour12: false });
    }
  };
  tick();
  setInterval(tick, 1000);
}

// ---------------------------------------------------------------------------
// Init
// ---------------------------------------------------------------------------

document.addEventListener('DOMContentLoaded', () => {
  $statusDot    = document.getElementById('status-dot');
  $statusText   = document.getElementById('status-text');
  $headerTs     = document.getElementById('header-ts');
  $endpointsGrid = document.getElementById('endpoints-grid');
  $summaryTotal  = document.getElementById('summary-total');
  $summaryAvgLat = document.getElementById('summary-avg-lat');
  $summaryAvgP95 = document.getElementById('summary-avg-p95');
  $summaryAvgErr = document.getElementById('summary-avg-err');
  $eventList     = document.getElementById('event-list');
  $uptimeCounter = document.getElementById('uptime-counter');  // E3
  $sparkTooltip  = document.getElementById('spark-tooltip');   // E5

  const clearBtn = document.getElementById('clear-log');
  if (clearBtn) clearBtn.addEventListener('click', () => {
    if ($eventList) $eventList.innerHTML = '';
  });

  startClock();
  connect();
});