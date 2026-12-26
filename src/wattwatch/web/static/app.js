/*
 * wattwatch dashboard. Plain JavaScript: no dependencies, no build step, no external requests.
 * Layout, look, charts and widgets come from packwatch's dashboard (SamadiPour/packwatch, MIT).
 *
 * Loaded as a classic script in <head> so a saved theme applies before the first paint; the rest
 * waits for DOMContentLoaded. All DOM is built with h() (and s() for SVG), which only ever set text
 * content, so values from the inverter or the config can never inject markup.
 *
 * Sections: utilities, API and live stream, static demo mode (GitHub Pages, no server), canvas plots (time
 * chart, bar chart), widgets, inverter helpers (power flow, tiles, events in plain words), views (overview,
 * energy, events, inverter, export, system), router and start-up.
 */
(() => {
'use strict';

/* ================================================================= storage and theme */

const store = {
  get(k) { try { return localStorage.getItem('wattwatch.' + k); } catch { return null; } },
  set(k, v) {
    try { v == null || v === '' ? localStorage.removeItem('wattwatch.' + k) : localStorage.setItem('wattwatch.' + k, v); }
    catch { /* storage disabled: settings last for this page only */ }
  },
};
const root = document.documentElement;
const darkQuery = matchMedia('(prefers-color-scheme: dark)');
const savedTheme = store.get('theme');
if (savedTheme === 'light' || savedTheme === 'dark') root.dataset.theme = savedTheme;

/* ========================================================================= utilities */

const $ = (sel, el = document) => el.querySelector(sel);
const clamp = (v, lo, hi) => Math.min(hi, Math.max(lo, v));
const isNum = (v) => typeof v === 'number' && Number.isFinite(v);
const DASH = '–';
const now = () => Date.now() / 1000;

/** Build an element. props: class, style (string), on<event> handlers, html (trusted static markup only). */
function h(tag, props, ...kids) {
  const el = document.createElement(tag);
  let value;
  for (const [k, v] of Object.entries(props || {})) {
    if (v == null || v === false) continue;
    if (k === 'class') el.className = v;
    else if (k === 'style') el.style.cssText = v;
    else if (k === 'html') el.innerHTML = v;
    else if (k === 'value') value = v;
    else if (k.startsWith('on') && typeof v === 'function') el.addEventListener(k.slice(2), v);
    else el.setAttribute(k, v === true ? '' : v);
  }
  for (const kid of kids.flat(Infinity)) if (kid != null && kid !== false) el.append(kid instanceof Node ? kid : String(kid));
  if (value !== undefined) el.value = value; // after children, so a <select> has its options
  return el;
}

const nfCache = new Map();
function fmt(v, d = 1) {
  if (!isNum(v)) return DASH;
  let f = nfCache.get(d);
  if (!f) nfCache.set(d, f = new Intl.NumberFormat(undefined, {minimumFractionDigits: d, maximumFractionDigits: d}));
  return f.format(v);
}
const fmtU = (v, d, unit) => (isNum(v) ? `${fmt(v, d)} ${unit}` : DASH);
const fmtPower = (w) => (!isNum(w) ? [DASH, ''] : Math.abs(w) >= 1000 ? [fmt(Math.abs(w) / 1000, 2), 'kW'] : [fmt(Math.abs(w), 0), 'W']);
const fmtKwh = (kwh) => (!isNum(kwh) ? DASH : kwh < 1 ? `${fmt(kwh * 1000, 0)} Wh` : `${fmt(kwh, 2)} kWh`);
function fmtDuration(hours) {
  if (!isNum(hours) || hours < 0) return DASH;
  const m = Math.round(hours * 60);
  if (m < 60) return `${m} min`;
  if (m < 2880) return `${Math.floor(m / 60)} h ${m % 60} min`;
  return `${Math.floor(m / 1440)} d ${Math.round((m % 1440) / 60)} h`;
}
function fmtAgo(sec) {
  if (!isNum(sec)) return DASH;
  if (sec < 2) return 'just now';
  if (sec < 60) return `${Math.round(sec)} s ago`;
  if (sec < 3600) return `${Math.floor(sec / 60)} min ago`;
  if (sec < 86400) return `${Math.floor(sec / 3600)} h ago`;
  return `${Math.floor(sec / 86400)} d ago`;
}
function fmtBytes(n) {
  if (!isNum(n)) return DASH;
  const u = ['B', 'KB', 'MB', 'GB', 'TB'];
  let i = 0;
  while (n >= 1024 && i < u.length - 1) { n /= 1024; i++; }
  return `${fmt(n, i ? 1 : 0)} ${u[i]}`;
}
const DTF = {
  full: {year: 'numeric', month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit', second: '2-digit'},
  short: {month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit'},
  time: {hour: '2-digit', minute: '2-digit'},
  timeS: {hour: '2-digit', minute: '2-digit', second: '2-digit'},
  day: {month: 'short', day: 'numeric'},
  shortY: {year: 'numeric', month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit'},
  dayY: {year: 'numeric', month: 'short', day: 'numeric'},
  wday: {weekday: 'short', month: 'short', day: 'numeric'},
};
for (const k of Object.keys(DTF)) DTF[k] = new Intl.DateTimeFormat(undefined, DTF[k].hour ? {...DTF[k], hourCycle: 'h23'} : DTF[k]); // 24-hour times in every language
const fmtTime = (ts, f = 'full') => (isNum(ts) ? DTF[f].format(new Date(ts * 1000)) : DASH);
/** A stretch of time: days only from a week on, the year only when it is not this one. */
const fmtWindow = (from, to) => DTF[(to - from >= 7 * 86400 ? 'day' : 'short') + (new Date(from * 1000).getFullYear() === new Date().getFullYear() ? '' : 'Y')]
  .formatRange(new Date(from * 1000), new Date(to * 1000));
const toLocalInput = (ts) => new Date(ts * 1000 - new Date(ts * 1000).getTimezoneOffset() * 60000).toISOString().slice(0, 16);
const ACRONYMS = {soc: 'SOC', bms: 'BMS', id: 'ID', pv: 'PV', pv1: 'PV1', pv2: 'PV2', ac: 'AC', mqtt: 'MQTT', sn: 'SN', wifi: 'Wi-Fi', kwh: 'kWh'};
const humanize = (key) => {
  const s = String(key).replace(/_/g, ' ').replace(/\b[a-z0-9]+\b/g, (w) => ACRONYMS[w] || w);
  return s.charAt(0).toUpperCase() + s.slice(1);
};
const mean = (a) => a.reduce((x, y) => x + y, 0) / a.length;

/** A time element whose relative text the global tick keeps fresh. */
const timeAgo = (ts) => h('time', {class: 'rel', 'data-ts': ts, datetime: new Date(ts * 1000).toISOString(), title: fmtTime(ts)}, fmtAgo(now() - ts));

const ICON = {
  logo: '<svg viewBox="0 0 24 24" aria-hidden="true"><rect x="2.5" y="6.5" width="17" height="11" rx="2.6" fill="none" stroke="currentColor" stroke-width="1.8"/><path d="M21.6 10.2v3.6" stroke="currentColor" stroke-width="1.8" stroke-linecap="round"/><path d="M5.8 12h2.6l1.5-3 2.2 6 1.5-3h2.6" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"/></svg>',
  sun: '<svg viewBox="0 0 24 24" aria-hidden="true"><circle cx="12" cy="12" r="4.2" fill="none" stroke="currentColor" stroke-width="1.8"/><path d="M12 2.6v2.2M12 19.2v2.2M4.6 4.6l1.6 1.6M17.8 17.8l1.6 1.6M2.6 12h2.2M19.2 12h2.2M4.6 19.4l1.6-1.6M17.8 6.2l1.6-1.6" stroke="currentColor" stroke-width="1.8" stroke-linecap="round"/></svg>',
  moon: '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M20 14.6A8.2 8.2 0 0 1 9.4 4a8.2 8.2 0 1 0 10.6 10.6Z" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linejoin="round"/></svg>',
  chevron: '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="m7 10 5 5 5-5" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"/></svg>',
  prev: '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="m14 7-5 5 5 5" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"/></svg>',
  next: '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="m10 7 5 5-5 5" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"/></svg>',
  tick: '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="m5 12.5 4.5 4.5L19 7.5" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"/></svg>',
  check: '<svg viewBox="0 0 24 24" aria-hidden="true"><circle cx="12" cy="12" r="9" fill="none" stroke="currentColor" stroke-width="1.8"/><path d="m8 12.4 2.7 2.6L16.2 9.4" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"/></svg>',
  info: '<svg viewBox="0 0 24 24" aria-hidden="true"><circle cx="12" cy="12" r="9" fill="none" stroke="currentColor" stroke-width="1.8"/><path d="M12 11v5.5M12 7.6v.1" stroke="currentColor" stroke-width="2" stroke-linecap="round"/></svg>',
  warning: '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M12 3.5 2.8 19.5h18.4Z" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linejoin="round"/><path d="M12 9.5v4.5M12 16.8v.1" stroke="currentColor" stroke-width="2" stroke-linecap="round"/></svg>',
  critical: '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M8.3 3h7.4L21 8.3v7.4L15.7 21H8.3L3 15.7V8.3Z" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linejoin="round"/><path d="M12 7.5v5.5M12 16.3v.1" stroke="currentColor" stroke-width="2" stroke-linecap="round"/></svg>',
  x: '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M6 6l12 12M18 6 6 18" stroke="currentColor" stroke-width="2" stroke-linecap="round"/></svg>',
  balance: '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M4 9h14l-3.5-3.5M20 15H6l3.5 3.5" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"/></svg>',
  download: '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M12 4v11m0 0-4.5-4.5M12 15l4.5-4.5M5 19.5h14" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"/></svg>',
};
const icon = (name, cls = 'icon') => h('span', {class: cls, html: ICON[name]});
/** replaceChildren that skips null/false (replaceChildren itself would insert the text "null"). */
const fill = (el, ...kids) => el.replaceChildren(...kids.flat().filter((k) => k != null && k !== false));

/* ================================================================ toasts and tooltip */

function toast(msg, kind = 'info', ms = 6000) {
  const box = $('#toasts');
  if ([...box.children].some((t) => t.dataset.msg === msg)) return; // the same error from several requests
  const el = h('div', {class: `toast toast-${kind}`, role: kind === 'error' ? 'alert' : 'status', 'data-msg': msg},
    icon(kind === 'error' ? 'critical' : kind === 'warn' ? 'warning' : 'info'), h('span', null, msg),
    h('button', {type: 'button', class: 'icon-btn', 'aria-label': 'Dismiss', html: ICON.x, onclick: () => el.remove()}));
  box.append(el);
  while (box.children.length > 3) box.firstChild.remove(); // keep the corner calm when many events arrive at once
  setTimeout(() => el.remove(), ms);
}

const tipEl = () => $('#tip');
/** Show the shared tooltip near client point (x, y), flipped to stay on screen. */
function showTip(title, rows, x, y) {
  const el = tipEl();
  el.replaceChildren(h('div', {class: 'tip-title'}, title), ...rows.map(([color, name, val]) =>
    h('div', {class: 'tip-row'}, color ? h('i', {class: 'swatch', style: `background:${color}`}) : h('i'), h('span', null, name), h('b', null, val))));
  el.hidden = false;
  const r = el.getBoundingClientRect();
  let left = x + 14, top = y;
  if (left + r.width > innerWidth - 8) left = x - r.width - 14;
  if (top + r.height > innerHeight - 8) top = innerHeight - r.height - 8;
  el.style.transform = `translate(${Math.max(8, left)}px, ${Math.max(8, top)}px)`;
}
const hideTip = () => { tipEl().hidden = true; };

/* ====================================================================== API + state */

// Relative to the page, so the dashboard also works behind a path prefix (reverse proxy, Home Assistant ingress).
const API = new URL('api/v1', location.href.split('#')[0]).pathname;
const S = {
  overview: null, devices: [], device: null, auth: null, live: 'connecting', registers: null,
  readings: {}, // latest reading per device
  // the History window: its length (span: seconds, for a custom one) and where it ends (null: now, following new readings)
  range: store.get('range') || '24h', span: null, end: null,
};
let token = store.get('token') || '';
let view = null; // the mounted view: {reading, event, status, devices, tick, destroy}
const dev = () => S.devices.find((d) => d.id === S.device) || null;
const devName = (id) => S.devices.find((d) => d.id === id)?.name || id;
const enc = encodeURIComponent;

/** URL with ?token= when the server wants a token for reads too (EventSource and links cannot send headers). */
function withToken(url) {
  if (!token || S.auth?.auth !== 'all') return url;
  return url + (url.includes('?') ? '&' : '?') + 'token=' + encodeURIComponent(token);
}

async function api(path, {method = 'GET', body, quiet = false} = {}) {
  if (demo) return demo.request(path, method, quiet);
  const headers = {Accept: 'application/json'};
  if (token) headers.Authorization = 'Bearer ' + token;
  if (body !== undefined) headers['Content-Type'] = 'application/json';
  let res;
  try {
    res = await fetch(API + path, {method, headers, cache: 'no-store', body: body === undefined ? undefined : JSON.stringify(body)});
  } catch {
    const err = new Error('Cannot reach wattwatch. Is it running?');
    if (!quiet) toast(err.message, 'error');
    throw err;
  }
  const text = await res.text();
  let data = null;
  try { data = text ? JSON.parse(text) : null; } catch { data = text; }
  if (!res.ok) {
    const err = new Error(data?.error || `${res.status} ${res.statusText}`);
    err.status = res.status;
    if (res.status === 401) err.message = method === 'GET' ? 'This server needs an access token.' :
      `Changes need an access token (${err.message}). Enter it on the System page.`;
    if (!quiet) toast(err.message, 'error');
    throw err;
  }
  return data;
}

async function loadOverview(quiet = true) {
  const o = await api('/overview', {quiet});
  S.overview = o;
  S.devices = o.devices || [];
  for (const d of S.devices) if (d.reading && !(S.readings[d.id]?.ts >= d.reading.ts)) S.readings[d.id] = d.reading;
  fillDevicePicker();
  return o;
}

/* Live stream: one EventSource for all devices. The browser reconnects by itself on network errors;
   when the server answers with an error the source closes and we retry with backoff. */
let es = null, esRetry = 0, esTimer = 0;
function onReading(r) {
  S.readings[r.device_id] = r;
  const d = S.devices.find((x) => x.id === r.device_id);
  if (d) d.last_ok = r.ts;
  view?.reading?.(r);
}
function connectStream() {
  if (demo) return demo.stream();
  clearTimeout(esTimer);
  es?.close();
  setLive(S.live === 'live' ? 'reconnecting' : 'connecting');
  es = new EventSource(withToken(API + '/stream'));
  es.onopen = () => {
    if (esRetry || S.live === 'reconnecting') loadOverview().then(() => view?.devices?.()).catch(() => {});
    esRetry = 0;
    setLive('live');
  };
  es.onerror = () => {
    if (es.readyState === EventSource.CLOSED) {
      setLive('offline');
      esTimer = setTimeout(connectStream, Math.min(30000, 2000 * 2 ** esRetry++));
    } else setLive('reconnecting');
  };
  const on = (name, fn) => es.addEventListener(name, (m) => {
    let data;
    try { data = JSON.parse(m.data); } catch { return; }
    fn(data);
  });
  on('reading', onReading);
  on('event', (e) => {
    if (e.severity === 'critical') toast(`${devName(e.device_id)}: ${describeEvent(e).title}`, 'error', 10000);
    view?.event?.(e);
  });
  on('status', ({device_id, data}) => {
    const d = S.devices.find((x) => x.id === device_id);
    if (d) { d.status = data; d.connected = !!data.connected; }
    view?.status?.(device_id);
  });
}
function setLive(state) {
  S.live = state;
  const el = $('#live');
  const text = {live: 'Live', demo: 'Demo', connecting: 'Connecting', reconnecting: 'Reconnecting', offline: 'Offline'}[state];
  el.className = 'live live-' + state;
  el.lastElementChild.textContent = text;
  el.title = state === 'live' ? 'Live updates connected' : state === 'demo' ? 'Demo: recorded simulator readings, replayed in this browser'
    : `Live updates: ${text.toLowerCase()}`;
}

/* ==================================================================== static demo mode */
/*
 * The GitHub Pages demo has no server. scripts/build_pages.py runs wattwatch with the simulated inverter,
 * stores its API responses and readings in data/*.json and marks index.html with
 * <meta name="wattwatch-static" content="data/">. With that marker api() answers from those files:
 * history buckets, daily energy, events and exports are computed here from the stored readings, the live
 * stream replays recorded readings with the clock moved to now, and changes are refused. All timestamps
 * move by the time since the build, so the newest reading is always "just now".
 * Without the marker (the normal server) none of this runs. Adapted from packwatch's static demo.
 */

const DEMO_MSG = 'Demo: simulated data, changes are disabled.';
const staticMeta = document.querySelector('meta[name="wattwatch-static"]');
const demo = staticMeta ? createDemo(new URL(staticMeta.content || 'data/', location.href.split('#')[0]), staticMeta.dataset.repo) : null;

const NICE_BUCKETS = [1, 5, 10, 15, 30, 60, 120, 300, 600, 900, 1800, 3600, 7200, 10800, 21600, 43200, 86400];
const roundTo = (v, d) => Math.round(v * 10 ** d) / 10 ** d;
const httpError = (status, message) => Object.assign(new Error(message), {status});
const midnight = (ts) => { const d = new Date(ts * 1000); d.setHours(0, 0, 0, 0); return d.getTime() / 1000; };

/** Index of the first value at or after ts (ts sorted). */
function lowerBound(ts, t) {
  let lo = 0, hi = ts.length;
  while (lo < hi) { const m = (lo + hi) >> 1; if (ts[m] < t) lo = m + 1; else hi = m; }
  return lo;
}

/** Move every timestamp field (names listed by the build) by dt seconds, in place. */
function shiftTimes(v, keys, dt, lo, hi) {
  for (const [k, x] of Object.entries(v)) {
    if (x && typeof x === 'object') shiftTimes(x, keys, dt, lo, hi);
    else if (keys.has(k) && isNum(x) && x > lo && x < hi) v[k] = x + dt;
  }
}

/* Readings are stored by column (see encode_column in scripts/build_pages.py): {r: [[index, value], ...]}
   for values that seldom change, {d: decimals, dv: deltas} or {d, dr: run-length deltas} for numbers. */
function decodeColumn(c, n) {
  const out = new Array(n);
  if (c.r) {
    for (let i = 0, j = -1; i < n; i++) { if (j + 1 < c.r.length && c.r[j + 1][0] === i) j++; out[i] = c.r[j][1]; }
    return out;
  }
  const deltas = c.dv || decodeColumn({r: c.dr}, n), scale = 10 ** c.d;
  for (let i = 0, acc = 0; i < n; i++) {
    if (deltas[i] == null) { out[i] = null; continue; }
    acc += deltas[i];
    out[i] = c.d ? acc / scale : acc;
  }
  return out;
}
const decodeColumns = (f) => Object.fromEntries(f.keys.map((k) => [k, decodeColumn(f.cols[k], f.n)]));

/** Bucketed history, as Database.history in wattwatch/storage/db.py: avg/min/max per bucket, buckets on the local clock. */
function demoHistory(st, from, to, points, fields) {
  const span = Math.max(1, (to - from) / Math.max(points, 1));
  const bucket = NICE_BUCKETS.find((b) => span <= b * 1.01) ?? (Math.floor(span / 86400) + 1) * 86400;
  const o = -new Date(to * 1000).getTimezoneOffset() * 60, ts = st.cols.ts, cols = fields.map((f) => st.cols[f]), out = [];
  let cur = null, acc = null;
  const close = () => {
    if (cur) fields.forEach((f, j) => { const [sum, n, lo, hi] = acc[j]; cur[f] = n ? sum / n : null; cur[f + '_min'] = n ? lo : null; cur[f + '_max'] = n ? hi : null; });
  };
  for (let i = lowerBound(ts, from); i < ts.length && ts[i] <= to; i++) {
    const t = Math.floor((ts[i] + o) / bucket) * bucket - o;
    if (!cur || cur.t !== t) { close(); cur = {t, n: 0, last_ts: ts[i]}; acc = fields.map(() => [0, 0, Infinity, -Infinity]); out.push(cur); }
    cur.n++; cur.last_ts = ts[i];
    for (let j = 0; j < cols.length; j++) {
      const v = cols[j]?.[i], a = acc[j];
      if (isNum(v)) { a[0] += v; a[1]++; if (v < a[2]) a[2] = v; if (v > a[3]) a[3] = v; }
    }
  }
  close();
  return {bucket, source: 'samples', fields, rows: out};
}

/** Per local day, as the hourly rollups and Database.daily compute it. Energy is integrated from power (trapezoid
    rule, no step over 10 minutes); the simulated inverter's counters count the same. */
function demoDaily(st, days) {
  const c = st.cols, ts = c.ts, out = new Map();
  const d0 = new Date(); d0.setHours(0, 0, 0, 0); d0.setDate(d0.getDate() - (Math.max(days, 1) - 1));
  const lower = (d, k, v) => { if (isNum(v) && (d[k] == null || v < d[k])) d[k] = v; };
  const upper = (d, k, v) => { if (isNum(v) && (d[k] == null || v > d[k])) d[k] = v; };
  const avg = (col, i) => (col && isNum(col[i - 1]) && isNum(col[i]) ? (col[i - 1] + col[i]) / 2 : null);
  for (let i = lowerBound(ts, d0.getTime() / 1000); i < ts.length; i++) {
    const day = localDay(ts[i]);
    let d = out.get(day);
    if (!d) {
      out.set(day, d = {day, samples: 0, grid_import_kwh: 0, grid_export_kwh: 0, output_kwh: 0, pv_kwh: 0, load_kwh: 0, battery_charge_kwh: 0,
        battery_discharge_kwh: 0, grid_off_s: 0, soc_min: null, soc_max: null, grid_voltage_min: null, grid_voltage_max: null, load_power_max: null,
        load_power_avg: null, inverter_temperature_max: null, bms_temperature_max: null});
      Object.defineProperties(d, {start: {value: midnight(ts[i])}, loads: {value: [0, 0], writable: true}});
    }
    d.samples++;
    lower(d, 'soc_min', c.battery_soc?.[i]); upper(d, 'soc_max', c.battery_soc?.[i]);
    lower(d, 'grid_voltage_min', c.grid_voltage?.[i]); upper(d, 'grid_voltage_max', c.grid_voltage?.[i]);
    upper(d, 'load_power_max', c.load_power?.[i]); upper(d, 'inverter_temperature_max', c.inverter_temperature?.[i]);
    upper(d, 'bms_temperature_max', c.bms_temperature?.[i]);
    if (isNum(c.load_power?.[i])) { d.loads[0] += c.load_power[i]; d.loads[1]++; }
    const dt = i ? ts[i] - Math.max(ts[i - 1], d.start) : 0;
    if (dt <= 0 || ts[i] - ts[i - 1] > 600) continue;
    const hrs = dt / 3600, g = avg(c.grid_power, i), l = avg(c.load_power, i), b = avg(c.battery_power, i), pv = avg(c.pv_total_power, i);
    if (g != null) d[g >= 0 ? 'grid_import_kwh' : 'grid_export_kwh'] += Math.abs(g) * hrs / 1000; // positive = importing
    if (l != null) { d.load_kwh += Math.max(l, 0) * hrs / 1000; d.output_kwh = d.load_kwh; }
    if (b != null) d[b >= 0 ? 'battery_discharge_kwh' : 'battery_charge_kwh'] += Math.abs(b) * hrs / 1000; // positive = discharging
    if (pv != null) d.pv_kwh += Math.max(pv, 0) * hrs / 1000;
    if (isNum(c.grid_voltage?.[i - 1]) && c.grid_voltage[i - 1] < 90) d.grid_off_s += dt;
  }
  const kwh = ['grid_import_kwh', 'grid_export_kwh', 'output_kwh', 'pv_kwh', 'load_kwh', 'battery_charge_kwh', 'battery_discharge_kwh'];
  return [...out.values()].map((d) => ({...d, ...Object.fromEntries(kwh.map((k) => [k, roundTo(d[k], 3)])), grid_off_s: Math.round(d.grid_off_s),
    load_power_avg: d.loads[1] ? Math.round(d.loads[0] / d.loads[1]) : null}));
}

/* Exports, as wattwatch/storage/export.py writes them. */
function isoTime(ts, utc) {
  const d = new Date(Math.floor(ts) * 1000);
  if (utc) return d.toISOString().slice(0, 19) + '+00:00';
  return `${localDay(ts)}T${pad2(d.getHours())}:${pad2(d.getMinutes())}:${pad2(d.getSeconds())}`;
}
const csvLine = (values) => values.map((v) => {
  if (v == null) return '';
  const s = String(v);
  return /[",\r\n]/.test(s) ? `"${s.replace(/"/g, '""')}"` : s;
}).join(',') + '\n';
/** json.dumps with Python's default separators, for values inside CSV cells and JSON Lines. */
const pyJson = (v) => (Array.isArray(v) ? `[${v.map(pyJson).join(', ')}]`
  : v && typeof v === 'object' ? `{${Object.entries(v).map(([k, x]) => `${JSON.stringify(k)}: ${pyJson(x)}`).join(', ')}}` : JSON.stringify(v ?? null));
const pyFloat = (v) => (Number.isInteger(v) ? v.toFixed(1) : String(v));
const lpEscape = (s) => s.replace(/[, =]/g, (c) => '\\' + c);
function tableText(rows, format, utc) {
  if (format === 'json') return JSON.stringify(rows, null, 1);
  if (format === 'jsonl') return rows.map((r) => pyJson(r) + '\n').join('');
  if (!rows.length) return '';
  const cols = Object.keys(rows[0]);
  if (cols.includes('ts')) cols.unshift('time');
  return csvLine(cols) + rows.map((r) => csvLine(cols.map((c) => (c === 'time' ? isoTime(r.ts, utc)
    : r[c] && typeof r[c] === 'object' ? pyJson(r[c]) : r[c])))).join('');
}

function createDemo(base, repo) {
  let data = null, loading = null, appended = 0;
  const store = {}, replay = {}, last = {}; // per device: stored readings by column, replay state, last replayed reading
  const copy = (v) => structuredClone(v);

  async function fetchJson(name) {
    let res;
    try { res = await fetch(new URL(name, base), {cache: 'no-cache'}); } catch { res = null; }
    if (!res?.ok) throw new Error(`Cannot load the demo data (${name}${res ? ': ' + res.status : ''}).`);
    return res.json();
  }
  async function load() {
    const index = await fetchJson('index.json'), v = Math.round(index.built), shift = Math.round(now() - index.built);
    shiftTimes(index, new Set(index.ts_keys), shift, index.built - 400 * 86400, index.built + 400 * 86400);
    await Promise.all(Object.entries(index.devices).map(async ([id, d]) => {
      const [hist, rec] = await Promise.all([fetchJson(`${d.samples}?v=${v}`), fetchJson(`${d.live}?v=${v}`)]);
      const cols = decodeColumns(hist);
      cols.ts = cols.ts.map((t) => t + shift);
      store[id] = {keys: hist.keys, cols};
      const rc = decodeColumns(rec);
      replay[id] = {rows: Array.from({length: rec.n}, (_, i) => Object.fromEntries(rec.keys.map((k) => [k, rc[k][i]]))), next: 0, timer: 0};
    }));
    data = index;
  }
  const ready = () => (loading ??= load().catch((e) => { loading = null; throw e; }));

  const lastOk = (x) => ({...x, last_ok: last[x.id]?.ts ?? x.last_ok, reading: x.reading ? current(x.id) : x.reading});
  const current = (id) => counters(id, copy(last[id] || data.devices[id].now.reading));
  /** The simulated inverter's own today/month/year counters follow the build's clock; recount them from the
      stored readings on the visitor's clock, so they agree with the daily figures. */
  function counters(id, r) {
    const days = demoDaily(store[id], 400), day = localDay(now());
    const sum = (k, p) => roundTo(days.filter((x) => x.day.startsWith(p)).reduce((a, x) => a + x[k], 0), 2);
    for (const [key, col, suffix = ''] of [['grid_import', 'grid_import_kwh'], ['grid_feed_in', 'grid_export_kwh'], ['output_energy', 'output_kwh'], ['pv_energy', 'pv_kwh', '_all']]) {
      for (const [period, prefix] of [['today', day], ['month', day.slice(0, 7)], ['year', day.slice(0, 4)], ['total', '']]) {
        if (`${key}_${period}${suffix}` in r) r[`${key}_${period}${suffix}`] = sum(col, prefix);
      }
    }
    return r;
  }
  /** Stored reading i as the API sends it: keys without a value left out. */
  function row(id, i) {
    const s = store[id], r = {device_id: id};
    for (const k of s.keys) if (s.cols[k][i] != null) r[k] = s.cols[k][i];
    return r;
  }
  const between = (id, from, to) => { const ts = store[id].cols.ts; return [lowerBound(ts, from), lowerBound(ts, to + 1e-9)]; };

  /** One API answer; path and query as the real server takes them (docs/api.md). */
  function answer(path, method) {
    const u = new URL(path, 'http://demo.invalid/'), q = u.searchParams, p = u.pathname;
    const num = (k, d) => (q.has(k) ? Number(q.get(k)) : d);
    const range = (hours) => {
      const to = num('to', now()), from = q.has('from') ? num('from') : to - num('hours', hours) * 3600;
      if (!(from < to)) throw httpError(400, 'from must be before to');
      return [from, to];
    };
    const events = (id) => {
      const sev = {info: 0, warning: 1, critical: 2}, min = sev[q.get('severity')] ?? 0, kinds = (q.get('kinds') || '').split(',').filter(Boolean);
      const from = num('from', 0), to = num('to', now() + 1);
      return data.events.filter((e) => (!id || e.device_id === id) && e.ts >= from && e.ts <= to && sev[e.severity] >= min && (!kinds.length || kinds.includes(e.kind)))
        .slice(0, clamp(num('limit', 300), 1, 100000)).map(copy);
    };
    const m = p.match(/^\/devices\/([^/]+)(?:\/([a-z]+))?$/);
    const id = m && decodeURIComponent(m[1]), d = m && data.devices[id];
    if (m && !d) throw httpError(404, `no device '${id}'`);
    if (method === 'POST' && m?.[2] === 'read') return {device: id, reading: current(id)}; // a read changes nothing: answer with the latest reading
    if (method !== 'GET') throw Object.assign(httpError(403, DEMO_MSG), {kind: 'warn'});
    if (p === '/auth') return copy(data.auth);
    if (p === '/overview') { const o = copy(data.overview); o.devices = o.devices.map(lastOk); return o; }
    if (p === '/devices') return copy(data.devices_view).map(lastOk);
    if (p === '/registers') return copy(data.registers);
    if (p === '/events') return events(q.get('device'));
    if (p === '/stats') {
      const st = copy(data.stats);
      st.samples += appended;
      st.last_sample = Math.max(...Object.values(store).map((s) => s.cols.ts[s.cols.ts.length - 1] || 0));
      return st;
    }
    switch (m && (m[2] || 'view')) {
      case 'view': return lastOk(copy(data.devices_view.find((x) => x.id === id)));
      case 'now': { const r = current(id), view = data.devices_view.find((x) => x.id === id); return {device: id, reading: r, status: copy(view?.status), age: roundTo(now() - r.ts, 1)}; }
      case 'history': {
        const [from, to] = range(24), fields = (q.get('fields') || 'grid_power,load_power,battery_power,battery_soc').split(',').filter((f) => data.measurements.includes(f));
        return {device: id, from, to, ...demoHistory(store[id], from, to, clamp(Math.trunc(num('points', 600)), 10, 5000), [...new Set(fields)])};
      }
      case 'samples': { const [from, to] = range(1), [a, b] = between(id, from, to); return Array.from({length: Math.min(b - a, num('limit', 2000), 20000)}, (_, i) => row(id, a + i)); }
      case 'events': return events(id);
      case 'daily': return demoDaily(store[id], clamp(num('days', 30), 1, 3660));
      case 'config': { const c = copy(d.config); c.history = c.history.slice(0, num('limit', 50)); return c; }
      case 'cloud': return copy(d.cloud);
      case 'raw': return {device: id, words: [], frames: []};
      default: throw httpError(404, 'not found');
    }
  }

  /** Replay one recorded reading as if it had just arrived; readings loop when the recording ends. */
  function emit(id) {
    const r = replay[id], s = {...copy(r.rows[r.next++ % r.rows.length]), device_id: id, ts: now()}, st = store[id];
    for (const k of st.keys) st.cols[k].push(k === 'ts' ? s.ts : s[k] ?? null);
    appended++;
    last[id] = s;
    onReading(current(id));
  }

  /** The export the server would stream, built from the stored readings. */
  function exportFile({device, table, format, range: period, utc, from, to}) {
    let start = 0, end = now();
    if (period === 'custom') [start, end] = [from, to];
    else if (period !== 'all') start = end - Number(period) * 3600;
    let text;
    if (table === 'samples') {
      const rows = (device ? [device] : Object.keys(store)).flatMap((id) => { const [a, b] = between(id, start, end); return Array.from({length: b - a}, (_, i) => row(id, a + i)); });
      if (!device) rows.sort((a, b) => a.ts - b.ts);
      const real = new Set(['ts', ...data.measurements]);
      if (format === 'csv') {
        text = csvLine(data.csv_columns) + rows.map((r) => csvLine(data.csv_columns.map((c) => (c === 'time' ? isoTime(r.ts, utc)
          : c === 'faults' || c === 'alarms' ? (r[c] || []).join('; ') : c === 'problem' && r[c] != null ? +r[c] : real.has(c) && isNum(r[c]) ? pyFloat(r[c]) : r[c])))).join('');
      } else if (format === 'jsonl') text = rows.map((r) => JSON.stringify(r) + '\n').join('');
      else if (format === 'json') text = '[' + rows.map((r) => '\n' + JSON.stringify(r)).join(',') + '\n]\n';
      else {
        text = rows.map((r) => {
          const f = data.measurements.filter((k) => r[k] != null).map((k) => `${k}=${pyFloat(r[k])}`);
          for (const k of ['inverter_state', 'charge_stage']) if (r[k] != null) f.push(`${k}="${r[k]}"`);
          for (const k of ['fault_code', 'alarm_code']) if (r[k] != null) f.push(`${k}=${Math.trunc(r[k])}i`);
          if (r.problem != null) f.push(`problem=${r.problem ? 'true' : 'false'}`);
          return f.length ? `inverter,device=${lpEscape(r.device_id)} ${f.join(',')} ${(BigInt(Math.round(r.ts * 1000)) * 1000000n).toString()}\n` : '';
        }).join('');
      }
    } else {
      if (format === 'influx') throw httpError(400, 'influx export is for samples only');
      if (table !== 'events' && !device) throw httpError(400, `${table} export needs a device`);
      const rows = table === 'events' ? data.events.filter((e) => (!device || e.device_id === device) && e.ts >= start && e.ts <= end).reverse()
        : table === 'daily' ? demoDaily(store[device], Math.floor((end - start) / 86400) + 1)
          : data.devices[device].config.history.filter((c) => c.ts >= start && c.ts <= end).reverse().map((c) => ({ts: c.ts, ...c.data}));
      text = tableText(rows, format, utc);
    }
    const ext = {csv: 'csv', jsonl: 'jsonl', json: 'json', influx: 'lp'}[format];
    const type = {csv: 'text/csv', jsonl: 'application/x-ndjson', json: 'application/json', influx: 'text/plain'}[format];
    const e = new Date(end * 1000), stamp = `${localDay(end).replace(/-/g, '')}-${pad2(e.getHours())}${pad2(e.getMinutes())}`;
    return {name: `wattwatch-${(device || 'all').replace(/[^A-Za-z0-9_-]+/g, '_')}-${table}-${stamp}.${ext}`, type, text};
  }

  return {
    async request(path, method, quiet) {
      try {
        await ready();
        return answer(path, method);
      } catch (err) {
        if (!quiet) toast(err.message, err.kind || 'error');
        throw err;
      }
    },
    async stream() {
      setLive('demo');
      try { await ready(); } catch { return setLive('offline'); }
      for (const [id, r] of Object.entries(replay)) {
        clearInterval(r.timer);
        emit(id); // as the server sends the latest reading on connect
        r.timer = setInterval(() => emit(id), clamp(data.interval || 5, 2, 30) * 1000);
      }
    },
    download(st) {
      try {
        const f = exportFile(st), url = URL.createObjectURL(new Blob([f.text], {type: `${f.type};charset=utf-8`}));
        const a = h('a', {href: url, download: f.name, hidden: true});
        document.body.append(a);
        a.click();
        a.remove();
        setTimeout(() => URL.revokeObjectURL(url), 30000);
      } catch (err) { toast(err.message, 'error'); }
    },
    banner: () => h('aside', {class: 'demo-banner', 'aria-label': 'About this demo'}, icon('info'),
      h('span', null, 'Demo with a simulated inverter and made-up data, replayed in your browser.'),
      repo ? h('a', {href: repo, rel: 'noopener'}, 'Install from GitHub') : null),
  };
}
/* ===================================================================== canvas plots */

/* Colours come from CSS variables so charts follow the theme; re-read when it changes. */
let colors = null;
const COLOR_VARS = ['text', 'text-2', 'text-3', 'grid', 'axis', 'surface', 'charge', 'discharge', 'crit', 'warn-fill',
  'c-grid', 'c-load', 'c-pv', 'c-out', 'c-charge', 'c-discharge', 's1', 's2', 's3', 's4', 's5', 's6', 's7', 's8'];
function palette() {
  if (!colors) {
    const cs = getComputedStyle(root);
    colors = Object.fromEntries(COLOR_VARS.map((k) => [k, cs.getPropertyValue('--' + k).trim()]));
  }
  return colors;
}
const rgb = (hex) => { const n = parseInt(hex.slice(1), 16); return [n >> 16, (n >> 8) & 255, n & 255]; };
const alpha = (hex, a) => `rgba(${rgb(hex).join(',')},${a})`;
const FONT = '11px system-ui, -apple-system, "Segoe UI", Roboto, sans-serif';

const plots = new Set();
const cursor = {t: null, src: null}; // shared crosshair: every plot on the page shows the same moment
function setCursor(t, src) {
  cursor.t = t; cursor.src = src;
  if (t == null) hideTip();
  for (const p of plots) p.schedule();
}
function redrawAll() { colors = null; for (const p of plots) p.schedule(); }
darkQuery.addEventListener('change', redrawAll);
document.addEventListener('pointerdown', (e) => { if (cursor.t != null && !(e.target instanceof HTMLCanvasElement)) setCursor(null, null); });

/** Round tick values for a y axis. */
function niceTicks(lo, hi, count) {
  if (!(hi > lo)) { const d = Math.abs(lo) * 0.05 || 1; lo -= d; hi += d; }
  const raw = (hi - lo) / count, mag = 10 ** Math.floor(Math.log10(raw));
  const step = [1, 2, 2.5, 5, 10].map((m) => m * mag).find((s) => s >= raw * 0.999);
  const min = Math.floor(lo / step + 1e-9) * step, max = Math.ceil(hi / step - 1e-9) * step;
  const ticks = [];
  for (let v = min; v <= max + step / 2; v += step) ticks.push(+v.toPrecision(12));
  const s = String(+step.toPrecision(6)), dot = s.indexOf('.');
  return {min, max, ticks, decimals: dot < 0 ? 0 : s.length - dot - 1};
}

/** Time ticks aligned to the local clock (whole hours, local midnight, ...). */
const TIME_STEPS = [60, 300, 600, 900, 1800, 3600, 7200, 10800, 21600, 43200, 86400, 172800, 259200, 604800, 1209600, 2592000];
function timeTicks(from, to, maxTicks) {
  const span = to - from;
  const step = TIME_STEPS.find((s) => span / s <= maxTicks) || Math.ceil(span / maxTicks / 86400) * 86400;
  const off = new Date(from * 1000).getTimezoneOffset() * 60;
  const ticks = [];
  for (let t = Math.ceil((from - off) / step) * step + off; t <= to; t += step) ticks.push(t);
  return ticks.map((t) => {
    const d = new Date(t * 1000);
    const midnight = d.getHours() === 0 && d.getMinutes() === 0;
    return [t, step >= 86400 || (midnight && span > 86400) ? fmtTime(t, 'day') : fmtTime(t, 'time'), midnight];
  });
}

const HOLD_MS = 350; // a finger resting this long reads values instead of moving the window

/**
 * Base for canvas plots: HiDPI sizing, resize, pointer and keyboard handling, time scale. A plot can hold more rows
 * (all) than its window from..to shows (rows), so the window can move at once. onPan(end) asks to move it.
 */
class CanvasPlot {
  constructor(host, height, label) {
    this.height = height;
    this.pad = {l: 40, r: 12, t: 10, b: 22};
    this.from = 0; this.to = 1; this.bucket = 1;
    this.all = []; this.rows = []; this.line = [];
    this.pending = false; // the window's rows are still on their way
    this.onPan = () => {};
    this.canvas = h('canvas', {tabindex: 0, role: 'img', 'aria-label': label});
    this.body = h('div', {class: 'plot-body'}, this.canvas);
    host.append(this.body);
    this.ctx = this.canvas.getContext('2d');
    this.ro = new ResizeObserver(() => this.schedule());
    this.ro.observe(this.body);
    this.pointers();
    this.canvas.addEventListener('blur', () => { if (cursor.src === this) setCursor(null, null); });
    this.canvas.addEventListener('keydown', (e) => this.key(e));
    plots.add(this);
  }
  /**
   * A mouse reads values while it hovers and moves the window while it drags. A finger moves the window with a swipe
   * and reads with a tap, or along the chart after resting on it. A sideways scroll (trackpad) moves the window too.
   */
  pointers() {
    const cv = this.canvas;
    let press = null; // {x, end, scale: where the drag began, mode: null (undecided), 'pan' or 'read', hold: timer}
    const read = (e) => { const r = cv.getBoundingClientRect(); this.hover(e.clientX - r.left, e.clientY - r.top); };
    const pan = (end) => { if (cursor.t != null) setCursor(null, null); this.onPan(end); };
    cv.addEventListener('pointerdown', (e) => {
      const touch = e.pointerType === 'touch';
      if (!touch) read(e);
      if (!e.isPrimary || e.button !== 0) return;
      cv.setPointerCapture(e.pointerId); // a drag goes on outside the chart
      press = {x: e.clientX, end: this.to, scale: this.secondsPerPixel(), mode: null};
      if (touch) press.hold = setTimeout(() => { press.mode = 'read'; read(e); }, HOLD_MS);
    });
    cv.addEventListener('pointermove', (e) => {
      if (!e.isPrimary) return;
      if (press && !press.mode) {
        if (Math.abs(e.clientX - press.x) < (e.pointerType === 'touch' ? 8 : 4)) return;
        clearTimeout(press.hold);
        press.mode = 'pan';
        cv.classList.add('is-panning');
      }
      if (press?.mode === 'pan') pan(press.end - (e.clientX - press.x) * press.scale); else read(e);
    });
    cv.addEventListener('pointerup', (e) => { if (press && !press.mode && e.pointerType === 'touch') read(e); });
    cv.addEventListener('lostpointercapture', () => { clearTimeout(press?.hold); press = null; cv.classList.remove('is-panning'); });
    cv.addEventListener('pointerleave', (e) => { if (e.pointerType !== 'touch' && cursor.src === this) setCursor(null, null); });
    cv.addEventListener('contextmenu', (e) => { if (press?.mode === 'read') e.preventDefault(); }); // a long press on a phone
    cv.addEventListener('wheel', (e) => {
      if (Math.abs(e.deltaX) <= Math.abs(e.deltaY)) return;
      e.preventDefault(); // else the browser goes a page back
      pan(this.to + e.deltaX * (e.deltaMode ? 16 : 1) * this.secondsPerPixel());
    }, {passive: false});
  }
  destroy() { this.ro.disconnect(); plots.delete(this); }
  schedule() {
    if (!this.raf) this.raf = requestAnimationFrame(() => { this.raf = 0; if (this.canvas.isConnected) this.draw(); });
  }
  /** Back the canvas with device pixels and draw in CSS pixels. */
  size() {
    const w = this.body.clientWidth, H = this.height, dpr = window.devicePixelRatio || 1;
    if (this.canvas.width !== Math.round(w * dpr) || this.canvas.height !== Math.round(H * dpr)) {
      this.canvas.width = Math.round(w * dpr); this.canvas.height = Math.round(H * dpr);
      this.canvas.style.height = H + 'px';
    }
    this.ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    this.ctx.clearRect(0, 0, w, H);
    this.ctx.font = FONT;
    this.w = w;
    return w;
  }
  x(t) { return this.pad.l + ((t - this.from) / (this.to - this.from)) * (this.w - this.pad.l - this.pad.r); }
  secondsPerPixel() { return (this.to - this.from) / Math.max(1, this.w - this.pad.l - this.pad.r); }
  tAt(px) { return this.from + ((px - this.pad.l) / (this.w - this.pad.l - this.pad.r)) * (this.to - this.from); }
  drawTimeAxis(c, P, grid = true) {
    const bottom = this.height - this.pad.b;
    c.fillStyle = P['text-3']; c.textAlign = 'center'; c.textBaseline = 'top';
    c.strokeStyle = P.axis; c.lineWidth = 1;
    c.beginPath(); c.moveTo(this.pad.l, bottom + 0.5); c.lineTo(this.w - this.pad.r, bottom + 0.5); c.stroke();
    let lastRight = -Infinity;
    for (const [t, text, midnight] of timeTicks(this.from, this.to, Math.max(2, Math.floor((this.w - this.pad.l) / 80)))) {
      const x = Math.round(this.x(t)) + 0.5, tw = c.measureText(text).width;
      if (x - tw / 2 < lastRight + 6 || x + tw / 2 > this.w - this.pad.r + 12) continue;
      if (grid) {
        c.strokeStyle = midnight ? P.axis : P.grid;
        c.beginPath(); c.moveTo(x, this.pad.t); c.lineTo(x, bottom); c.stroke();
      }
      c.fillText(text, x, bottom + 5);
      lastRight = x + tw / 2;
    }
  }
  /** Index of the row nearest to time t (rows sorted by _x). */
  nearest(t) {
    const r = this.rows;
    if (!r.length || t == null) return -1;
    let lo = 0, hi = r.length - 1;
    while (hi - lo > 1) { const m = (lo + hi) >> 1; if (r[m]._x < t) lo = m; else hi = m; }
    return Math.abs(r[lo]._x - t) <= Math.abs(r[hi]._x - t) ? lo : hi;
  }
  hover(px, py) {
    if (!this.rows.length) return;
    this.hoverY = py;
    setCursor(clamp(this.tAt(px), this.from, this.to), this);
  }
  key(e) {
    if (!this.rows.length) return;
    let i = this.nearest(cursor.t);
    const last = this.rows.length - 1;
    if (e.key === 'ArrowLeft') i = i < 0 ? last : Math.max(0, i - 1);
    else if (e.key === 'ArrowRight') i = i < 0 ? last : Math.min(last, i + 1);
    else if (e.key === 'Home') i = 0;
    else if (e.key === 'End') i = last;
    else if (e.key === 'Escape') return setCursor(null, null);
    else return;
    e.preventDefault();
    this.hoverY = null;
    setCursor(this.rows[i]._x, this);
  }
  setData(rows, bucket) {
    for (const r of rows) r._x = r.t + bucket / 2; // plot each bucket at its middle
    this.all = rows; this.bucket = bucket;
    // Break lines at gaps: over three times the usual spacing of the readings around (or the bucket). Around, not of
    // all: one chart can hold a stick's uploads every 5 minutes and a relay's readings every 30 seconds.
    const d = rows.map((r, i) => (i ? r.t - rows[i - 1].t : 0));
    rows.forEach((r, i) => {
      const near = d.slice(Math.max(1, i - 5), i + 6).sort((a, b) => a - b);
      r._gap = i > 0 && d[i] > 3 * Math.max(bucket, near[near.length >> 1]);
    });
  }
  /** Show from..to of the rows held. */
  setView(from, to) {
    const index = (test) => { const i = this.all.findIndex(test); return i < 0 ? this.all.length : i; };
    const a = index((r) => r.t + this.bucket > from), b = index((r) => r.t > to);
    this.from = from; this.to = to;
    this.rows = this.all.slice(a, b);
    this.line = this.all.slice(Math.max(0, a - 1), b + 1); // and a neighbour on each side: lines run to the edges
    this.schedule();
  }
  segments(rows = this.line) {
    const out = [];
    let cur = [];
    for (const r of rows) {
      if (cur.length && r._gap) { out.push(cur); cur = []; }
      cur.push(r);
    }
    if (cur.length) out.push(cur);
    return out;
  }
  /**
   * The stretches where on(row) holds, as [from, to]. One lasts until the next reading that says otherwise (readings
   * can be further apart than a bucket) or until the data has a gap; on(row) == null means not known, no change.
   */
  spans(on) {
    const out = [];
    let cur = null;
    for (const r of this.all) {
      if (r._gap) cur = null;
      const v = on(r);
      if (!cur) { if (v) out.push(cur = [r.t, r.t + this.bucket]); }
      else if (v || v == null) cur[1] = r.t + this.bucket;
      else { cur[1] = r.t; cur = null; }
    }
    return out;
  }
}

/**
 * Time series chart. opts: title, unit, digits, height, zero (include 0), min/max (fixed range), span (the least the
 * y axis covers, so that a sensor flickering by its last digit does not fill the chart),
 * shade (row => bool, null when not known: tint the background while it holds, e.g. a grid outage),
 * series: [{key, label, color (CSS variable name), band (min/max band from <key>_min/_max), sign, fmt, unit, right}].
 * A `sign` series is drawn green above zero and orange below (charging / discharging); sign: 'out' swaps the
 * two (battery power is positive while discharging). fmt(v) words a value for the legend and tooltip.
 * right: [min, max] draws a series of another unit over the whole height, on a scale of its own at the right edge, and
 * dotted, so it does not read as one of the others; without values there is no such scale.
 */
const signColor = (s, v, P) => ((v >= 0) === (s.sign !== 'out') ? P['c-charge'] : P['c-discharge']);
class TimeChart extends CanvasPlot {
  constructor(host, opts) {
    const legend = h('div', {class: 'legend'});
    const fig = h('figure', {class: 'chart'}, h('figcaption', {class: 'chart-head'}, h('span', {class: 'chart-title'}, opts.title), legend));
    host.append(fig);
    super(fig, opts.height || 168, `${opts.title} chart. Use the arrow keys to read values.`);
    this.o = opts;
    this.vals = {};
    this.items = {};
    this.series = opts.series.filter((s) => !s.right); // those drawn: one with its own scale joins when it has values
    for (const s of opts.series) {
      this.vals[s.key] = h('b', {class: 'num'}, DASH);
      const sw = s.sign ? `background:linear-gradient(90deg,var(--c-${s.sign === 'out' ? 'discharge' : 'charge'}) 50%,var(--c-${s.sign === 'out' ? 'charge' : 'discharge'}) 50%)` : `background:var(--${s.color})`;
      legend.append(this.items[s.key] = h('span', {class: 'legend-item', hidden: !!s.right}, h('i', {class: s.right ? 'swatch swatch-dots' : 'swatch', style: s.right ? `color:var(--${s.color})` : sw}), h('span', null, s.label), this.vals[s.key]));
    }
  }
  setData(rows, bucket) {
    super.setData(rows, bucket);
    this.series = this.o.series.filter((s) => !s.right || rows.some((r) => isNum(r[s.key])));
    for (const s of this.o.series) this.items[s.key].hidden = !this.series.includes(s);
  }
  draw() {
    const c = this.ctx, w = this.size(), H = this.height, P = palette(), o = this.o, other = this.series.find((s) => s.right);
    let lo = Infinity, hi = -Infinity;
    for (const r of this.rows) for (const s of this.series) for (const k of s.right ? [] : s.band ? [s.key + '_min', s.key + '_max', s.key] : [s.key]) {
      const v = r[k];
      if (isNum(v)) { if (v < lo) lo = v; if (v > hi) hi = v; }
    }
    const has = lo <= hi;
    if (!has) { lo = o.min ?? 0; hi = o.max ?? 1; }
    if (o.zero) { lo = Math.min(lo, 0); hi = Math.max(hi, 0); }
    if (o.min != null) lo = Math.min(lo, o.min);
    if (o.max != null) hi = Math.max(hi, o.max);
    if (hi - lo < o.span) {
      const more = o.span - (hi - lo), up = !o.zero || (lo < 0 && hi > 0) ? 0.5 : lo < 0 ? 0 : 1; // around the values, or away from 0
      lo -= more * (1 - up); hi += more * up;
    }
    const yt = niceTicks(lo, hi, Math.max(2, Math.round(H / 42)));
    const labels = yt.ticks.map((v) => fmt(v, yt.decimals)), widest = (texts) => Math.ceil(Math.max(...texts.map((l) => c.measureText(l).width))) + 12;
    const top = this.pad.t, bottom = H - this.pad.b;
    const scale = (min, max) => (v) => top + (1 - (v - min) / (max - min)) * (bottom - top);
    const main = scale(yt.min, yt.max), right = other && scale(...other.right);
    const marks = other ? [other.right[0], mean(other.right), other.right[1]].map((v) => [right(v), fmtU(v, 0, other.unit)]) : [];
    this.pad.l = widest(labels);
    this.pad.r = other ? widest(marks.map(([, text]) => text)) : 12;
    c.textAlign = 'right'; c.textBaseline = 'middle'; c.lineWidth = 1;
    yt.ticks.forEach((v, i) => {
      const yy = Math.round(main(v)) + 0.5;
      c.strokeStyle = v === 0 && yt.min < 0 ? P.axis : P.grid;
      c.beginPath(); c.moveTo(this.pad.l, yy); c.lineTo(w - this.pad.r, yy); c.stroke();
      c.fillStyle = P['text-3']; c.fillText(labels[i], this.pad.l - 7, yy);
    });
    c.textAlign = 'left';
    for (const [at, text] of marks) c.fillText(text, w - this.pad.r + 7, Math.round(at) + 0.5);
    this.drawTimeAxis(c, P);
    if (o.shade) {
      c.fillStyle = alpha(P['warn-fill'], 0.13);
      for (const [from, to] of this.spans(o.shade)) {
        const x0 = Math.max(this.pad.l, this.x(from)), x1 = Math.min(w - this.pad.r, this.x(to));
        if (x1 > x0) c.fillRect(x0, top, Math.max(1, x1 - x0), bottom - top);
      }
    }
    if (!has) {
      c.fillStyle = P['text-3']; c.textAlign = 'center'; c.textBaseline = 'middle';
      c.fillText(this.rows.length ? 'No values in this range' : this.pending ? 'Loading' : 'No data in this range', (this.pad.l + w) / 2, (top + bottom) / 2);
      this.legend(-1);
      return;
    }
    const zeroY = main(clamp(0, yt.min, yt.max));
    for (const s of other ? [other, ...this.series.filter((x) => x !== other)] : this.series) { // the dotted one behind the others
      const y = s.right ? right : main, slack = s.right ? 2 : 0; // whole dots also at the ends of the scale
      const segs = this.segments(s.right ? this.all : this.line); // dots count from the line's start: keep it while the window moves
      c.save();
      c.beginPath(); c.rect(this.pad.l, top - slack, w - this.pad.l - this.pad.r, bottom - top + 2 * slack); c.clip();
      const paint = (color, clipTop, clipBottom) => {
        c.save();
        if (clipTop != null) { c.beginPath(); c.rect(0, clipTop, w, clipBottom - clipTop); c.clip(); }
        for (const seg of segs) {
          const pts = seg.filter((r) => isNum(r[s.key]));
          if (!pts.length) continue;
          if (s.band) { // min/max of each bucket as a soft band behind the average line
            c.beginPath();
            pts.forEach((r, i) => c[i ? 'lineTo' : 'moveTo'](this.x(r._x), y(r[s.key + '_max'] ?? r[s.key])));
            for (let i = pts.length - 1; i >= 0; i--) c.lineTo(this.x(pts[i]._x), y(pts[i][s.key + '_min'] ?? pts[i][s.key]));
            c.closePath(); c.fillStyle = alpha(color, 0.16); c.fill();
          }
          if (s.sign) { // area to zero, so charging and discharging read at a glance
            c.beginPath(); c.moveTo(this.x(pts[0]._x), zeroY);
            for (const r of pts) c.lineTo(this.x(r._x), y(r[s.key]));
            c.lineTo(this.x(pts[pts.length - 1]._x), zeroY); c.closePath();
            c.fillStyle = alpha(color, 0.12); c.fill();
          }
          c.beginPath();
          pts.forEach((r, i) => c[i ? 'lineTo' : 'moveTo'](this.x(r._x), y(r[s.key])));
          if (pts.length === 1) c.arc(this.x(pts[0]._x), y(pts[0][s.key]), 1.5, 0, 7);
          c.strokeStyle = color; c.lineWidth = 2; c.lineJoin = 'round'; c.lineCap = 'round';
          c.setLineDash(s.right ? [0.01, 4.5] : []); c.stroke();
        }
        c.restore();
      };
      if (s.sign) { paint(signColor(s, 1, P), 0, zeroY); paint(signColor(s, -1, P), zeroY, H); } else paint(P[s.color]);
      c.restore();
    }
    // crosshair
    const i = this.nearest(cursor.t);
    if (i >= 0) {
      const r = this.rows[i], cx = Math.round(this.x(r._x)) + 0.5;
      c.strokeStyle = P['text-2']; c.lineWidth = 1; c.setLineDash([3, 3]);
      c.beginPath(); c.moveTo(cx, top); c.lineTo(cx, bottom); c.stroke(); c.setLineDash([]);
      for (const s of this.series) {
        const v = r[s.key];
        if (!isNum(v)) continue;
        c.beginPath(); c.arc(cx, (s.right ? right : main)(v), 3.5, 0, 7);
        c.fillStyle = s.sign ? signColor(s, v, P) : P[s.color]; c.fill();
        c.strokeStyle = P.surface; c.lineWidth = 2; c.stroke();
      }
      if (cursor.src === this) {
        const rect = this.canvas.getBoundingClientRect();
        const rows = this.series.map((s) => {
          const v = r[s.key];
          const band = s.band && isNum(r[s.key + '_min']) && r[s.key + '_min'] !== r[s.key + '_max']
            ? ` (${fmt(r[s.key + '_min'], s.digits ?? o.digits)} to ${fmt(r[s.key + '_max'], s.digits ?? o.digits)})` : '';
          return [s.sign ? signColor(s, v, P) : P[s.color], s.label, this.show(s, v) + band];
        });
        const label = this.bucket > 60 ? `${fmtTime(r.t, 'short')} to ${fmtTime(r.t + this.bucket, 'time')}` : fmtTime(r.t, 'full');
        showTip(label, rows, rect.left + cx, rect.top + top + 6);
      }
    }
    this.legend(i);
  }
  show(s, v) { return s.fmt && isNum(v) ? s.fmt(v) : fmtU(v, s.digits ?? this.o.digits, s.unit ?? this.o.unit); }
  /** Legend values: at the crosshair, else the latest bucket. */
  legend(i) {
    const r = this.rows[i >= 0 ? i : this.rows.length - 1];
    for (const s of this.o.series) this.vals[s.key].textContent = r ? this.show(s, r[s.key]) : DASH;
  }
}

/**
 * Bars over categories (days or months). opts: unit, digits, height, label (aria),
 * series: [{key, label, color (CSS variable name), fmt}], tick(row, sparse) => x label, title(row) => tooltip title,
 * extra(row) => more tooltip rows [[color, name, value]].
 */
class BarChart {
  constructor(host, opts) {
    this.o = opts;
    this.rows = [];
    this.hover = -1;
    this.height = opts.height || 200;
    this.pad = {l: 40, r: 10, t: 10, b: 24};
    this.canvas = h('canvas', {tabindex: 0, role: 'img', 'aria-label': `${opts.label || 'Bar chart'}. Use the arrow keys to read values.`});
    this.body = h('div', {class: 'bars-host'}, this.canvas);
    host.append(this.body);
    this.ctx = this.canvas.getContext('2d');
    this.ro = new ResizeObserver(() => this.schedule());
    this.ro.observe(this.body);
    const move = (e) => {
      if (!this.rows.length) return;
      const r = this.canvas.getBoundingClientRect();
      this.setHover(clamp(Math.floor((e.clientX - r.left - this.pad.l) / this.slot()), 0, this.rows.length - 1), e.clientX, e.clientY);
    };
    this.canvas.addEventListener('pointermove', move);
    this.canvas.addEventListener('pointerdown', move);
    this.canvas.addEventListener('pointerleave', (e) => { if (e.pointerType !== 'touch') this.setHover(-1); });
    this.canvas.addEventListener('blur', () => this.setHover(-1));
    this.canvas.addEventListener('keydown', (e) => {
      const last = this.rows.length - 1;
      let i = this.hover;
      if (last < 0) return;
      if (e.key === 'ArrowLeft') i = i < 0 ? last : Math.max(0, i - 1);
      else if (e.key === 'ArrowRight') i = i < 0 ? last : Math.min(last, i + 1);
      else if (e.key === 'Home') i = 0;
      else if (e.key === 'End') i = last;
      else if (e.key === 'Escape') i = -1;
      else return;
      e.preventDefault();
      this.setHover(i);
    });
    plots.add(this);
  }
  destroy() { this.ro.disconnect(); plots.delete(this); }
  schedule() {
    if (!this.raf) this.raf = requestAnimationFrame(() => { this.raf = 0; if (this.canvas.isConnected) this.draw(); });
  }
  setData(rows, series) {
    this.rows = rows;
    if (series) this.o.series = series;
    this.hover = -1;
    this.schedule();
  }
  slot() { return (this.w - this.pad.l - this.pad.r) / Math.max(1, this.rows.length); }
  fmt(v, s) { return s?.fmt ? (isNum(v) ? s.fmt(v) : DASH) : fmtU(v, this.o.digits ?? 1, this.o.unit); }
  setHover(i, x, y) {
    this.hover = i;
    this.schedule();
    const row = this.rows[i];
    if (!row) return hideTip();
    const P = palette();
    const lines = this.o.series.map((s) => [P[s.color], s.label, this.fmt(row[s.key], s)]);
    if (this.o.extra) lines.push(...this.o.extra(row));
    if (x == null) {
      const rect = this.canvas.getBoundingClientRect();
      x = rect.left + this.pad.l + (i + 0.5) * this.slot();
      y = rect.top + this.pad.t;
    }
    showTip(this.o.title(row), lines, x, y);
  }
  draw() {
    const w = this.body.clientWidth, H = this.height, dpr = window.devicePixelRatio || 1;
    if (this.canvas.width !== Math.round(w * dpr) || this.canvas.height !== Math.round(H * dpr)) {
      this.canvas.width = Math.round(w * dpr); this.canvas.height = Math.round(H * dpr);
      this.canvas.style.height = H + 'px';
    }
    const c = this.ctx, P = palette(), rows = this.rows, series = this.o.series;
    c.setTransform(dpr, 0, 0, dpr, 0, 0);
    c.clearRect(0, 0, w, H);
    c.font = FONT;
    this.w = w;
    let hi = 0;
    for (const r of rows) for (const s of series) if (isNum(r[s.key]) && r[s.key] > hi) hi = r[s.key];
    const yt = niceTicks(0, hi || 1, Math.max(2, Math.round(H / 45)));
    const labels = yt.ticks.map((v) => fmt(v, yt.decimals));
    this.pad.l = Math.ceil(Math.max(...labels.map((l) => c.measureText(l).width))) + 12;
    const top = this.pad.t, bottom = H - this.pad.b;
    const y = (v) => bottom - ((v - yt.min) / (yt.max - yt.min)) * (bottom - top);
    c.textAlign = 'right'; c.textBaseline = 'middle'; c.lineWidth = 1;
    yt.ticks.forEach((v, i) => {
      const yy = Math.round(y(v)) + 0.5;
      c.strokeStyle = v === 0 ? P.axis : P.grid;
      c.beginPath(); c.moveTo(this.pad.l, yy); c.lineTo(w - this.pad.r, yy); c.stroke();
      c.fillStyle = P['text-3']; c.fillText(labels[i], this.pad.l - 7, yy);
    });
    if (!rows.length) {
      c.fillStyle = P['text-3']; c.textAlign = 'center';
      c.fillText('No data in this period', (this.pad.l + w) / 2, (top + bottom) / 2);
      return;
    }
    // dataviz marks: bars at most 24 px, a 2 px surface gap between neighbours, 4 px rounded data-end
    const slot = this.slot(), n = series.length, gapPx = slot / n > 6 ? 2 : 0;
    const bw = Math.max(1, Math.min(24, (slot * 0.64 - gapPx * (n - 1)) / n));
    rows.forEach((r, i) => {
      const left = this.pad.l + i * slot;
      if (i === this.hover) { c.fillStyle = alpha(P['text-3'], 0.13); c.fillRect(left, top, slot, bottom - top); }
      const x0 = left + (slot - bw * n - gapPx * (n - 1)) / 2;
      series.forEach((s, j) => {
        const v = r[s.key];
        if (!isNum(v) || v <= 0) return;
        const yy = Math.min(y(v), bottom - 1), bx = x0 + j * (bw + gapPx), rad = Math.min(4, bw / 2, bottom - yy);
        c.fillStyle = P[s.color];
        c.beginPath();
        if (c.roundRect && rad >= 1) c.roundRect(bx, yy, bw, bottom - yy, [rad, rad, 0, 0]); else c.rect(bx, yy, bw, bottom - yy);
        c.fill();
      });
    });
    const every = Math.ceil(rows.length / Math.max(2, Math.floor((w - this.pad.l) / 58)));
    c.fillStyle = P['text-3']; c.textAlign = 'center'; c.textBaseline = 'top';
    rows.forEach((r, i) => { if (i % every === 0) c.fillText(this.o.tick(r, every > 1), this.pad.l + (i + 0.5) * slot, bottom + 6); });
  }
}
/* ========================================================================== widgets */

function card({title, actions, cls = '', sub} = {}, ...kids) {
  return h('section', {class: `card ${cls}`},
    title ? h('header', {class: 'card-head'}, h('div', null, h('h2', null, title), sub ? h('p', {class: 'card-sub'}, sub) : null),
      actions ? h('div', {class: 'card-actions'}, actions) : null) : null, kids);
}
const empty = (text, sub) => h('div', {class: 'empty'}, h('p', null, text), sub ? h('p', {class: 'muted small'}, sub) : null);
const chip = (text, cls = '') => h('span', {class: `chip ${cls}`}, text);

/** Segmented control (radio buttons under the hood: arrow keys and screen readers work). */
function segmented(name, options, value, onChange, labelText) {
  const g = h('div', {class: 'seg', role: 'radiogroup', 'aria-label': labelText});
  for (const [v, text] of options) {
    const id = `${name}-${v}`;
    g.append(h('input', {type: 'radio', name, id, value: v, checked: v === value, onchange: () => onChange(v)}), h('label', {for: id}, text));
  }
  return g;
}

function kvTable(rows) {
  return h('table', {class: 'kv'}, h('tbody', null, rows.filter(Boolean).map(([k, v]) => h('tr', null, h('th', {scope: 'row'}, k), h('td', null, v ?? DASH)))));
}
/**
 * A labelled date and 24-hour time (datetime-local would show AM and PM where the browser's language does).
 * el.ts: epoch seconds, NaN while it holds no time.
 */
function momentInput(label, ts) {
  const day = h('input', {type: 'date', required: true, 'aria-label': `${label}, date`});
  const time = h('input', {type: 'text', class: 'clock', required: true, maxlength: 5, placeholder: 'HH:MM', autocomplete: 'off',
    pattern: '([01]?[0-9]|2[0-3]):?[0-5][0-9]', title: '24-hour time, such as 17:30', 'aria-label': `${label}, time`});
  const el = h('div', {class: 'field', role: 'group', 'aria-label': label}, h('span', null, label), h('div', {class: 'moment'}, day, time));
  Object.defineProperty(el, 'ts', {
    get() {
      const [, hh, mm] = time.validity.valid && time.value.match(/^(\d{1,2}):?(\d\d)$/) || [];
      return mm ? new Date(`${day.value}T${hh.padStart(2, '0')}:${mm}`).getTime() / 1000 : NaN;
    },
    set(v) { [day.value, time.value] = toLocalInput(v).split('T'); },
  });
  el.ts = ts;
  return el;
}
/** A .grid table. Each heading takes the alignment of the cells below it, so a right-aligned number sits under its heading. */
function gridTable(cls, labels, rows) {
  const body = h('tbody', null, rows), first = body.rows[0]?.cells || [];
  return h('table', {class: cls}, h('thead', null, h('tr', null, labels.map((t, i) => h('th', {scope: 'col', class: first[i]?.classList.contains('num') ? 'num' : null}, t)))), body);
}

/* Readable rendering of nested settings: units from key suffixes, nested groups, tables, hex dumps. */
const UNIT_SUFFIX = [['_micro_ohm', 'µΩ'], ['_mohm', 'mΩ'], ['_mv', 'mV'], ['_ah', 'Ah'], ['_pct', '%'], ['_us', 'µs'], ['_min', 'min'],
  ['_c', '°C'], ['_a', 'A'], ['_v', 'V'], ['_s', 's'], ['_voltage', 'V', true], ['_current', 'A', true]]; // true: keep the word in the label
function hexBlock(hex) {
  const bytes = hex.match(/../g) || [];
  const lines = [];
  for (let i = 0; i < bytes.length; i += 16) lines.push(i.toString(16).padStart(4, '0') + '  ' + bytes.slice(i, i + 16).join(' '));
  const zero = bytes.every((b) => b === '00');
  return h('details', {class: 'hex'}, h('summary', null, `${bytes.length} bytes${zero ? ', all zero' : ''}`), h('pre', null, lines.join('\n')));
}
function renderValue(v, key = '') {
  if (v == null) return DASH;
  if (typeof v === 'boolean') return v ? 'yes' : 'no';
  if (typeof v === 'number') {
    const u = UNIT_SUFFIX.find(([s]) => key.endsWith(s));
    return u ? `${v} ${u[1]}` : String(v);
  }
  if (typeof v === 'string') return (key.endsWith('_raw') || /^[0-9a-f]{40,}$/i.test(v)) && /^([0-9a-f]{2})+$/i.test(v) ? hexBlock(v) : v;
  if (Array.isArray(v)) {
    if (!v.length) return 'none';
    if (v.every((x) => x === null || typeof x !== 'object')) return v.map((x) => x ?? DASH).join(', ');
    const cols = [...new Set(v.flatMap((x) => Object.keys(x || {})))];
    return h('div', {class: 'table-wrap'}, gridTable('grid small', cols.map(humanize), v.map((x) => h('tr', null, cols.map((c) => h('td', null, renderValue(x?.[c], c)))))));
  }
  return kvObject(v);
}
function kvObject(obj) {
  return h('table', {class: 'kv'}, h('tbody', null, Object.entries(obj).map(([k, v]) => {
    const u = typeof v === 'number' ? UNIT_SUFFIX.find(([s]) => k.endsWith(s)) : null;
    const name = humanize(u && !u[2] ? k.slice(0, -u[0].length) : k);
    if (v && typeof v === 'object' && !Array.isArray(v)) {
      return h('tr', null, h('td', {colspan: 2, class: 'nest'}, h('details', {open: true}, h('summary', null, name), kvObject(v))));
    }
    return h('tr', null, h('th', {scope: 'row'}, name), h('td', null, renderValue(v, k)));
  })));
}

/** Settings as a grid of groups: each nested object becomes its own column, loose values go last. */
function kvGroups(obj) {
  const isGroup = ([, v]) => v && typeof v === 'object' && !Array.isArray(v);
  const groups = Object.entries(obj).filter(isGroup), loose = Object.entries(obj).filter((e) => !isGroup(e));
  if (!groups.length) return kvObject(obj);
  return h('div', {class: 'kv-groups'}, groups.map(([k, v]) => h('div', {class: 'kv-group'}, h('h3', null, humanize(k)), kvObject(v))),
    loose.length ? h('div', {class: 'kv-group'}, h('h3', null, 'Other'), kvObject(Object.fromEntries(loose))) : null);
}

/* ---- dropdowns ----
   Every <select> is shown as an app-styled dropdown: a button and a list drawn by the page. The <select> stays,
   hidden, as the source of truth, so code that reads .value or listens for "change" works unchanged. Any select
   added to the page later is enhanced automatically (see watchSelects). */

let ddSeq = 0;
let ddOpen = null;  // the open dropdown's close function

function enhanceSelect(sel) {
  if (sel.dataset.dd) return;
  sel.dataset.dd = '1';
  const id = `dd${++ddSeq}`;
  const label = h('span', {class: 'dd-label'});
  const btn = h('button', {type: 'button', class: 'dd-btn', id: `${id}-btn`, 'aria-haspopup': 'listbox', 'aria-expanded': 'false',
    'aria-controls': `${id}-list`}, label, icon('chevron', 'dd-chev'));
  const list = h('ul', {class: 'dd-list', id: `${id}-list`, role: 'listbox', tabindex: '-1', hidden: true});
  const wrap = h('div', {class: 'dd'});
  if (sel.getAttribute('aria-label')) btn.setAttribute('aria-label', sel.getAttribute('aria-label'));
  sel.replaceWith(wrap);
  wrap.append(btn, sel, list);  // the button first, so a wrapping <label> activates it
  sel.classList.add('dd-native');
  sel.tabIndex = -1;
  sel.setAttribute('aria-hidden', 'true');
  if (sel.id) for (const l of document.querySelectorAll(`label[for="${sel.id}"]`)) l.htmlFor = btn.id;

  let active = -1;
  const options = () => [...sel.options].filter((o) => !o.hidden);
  const sync = () => { const o = sel.options[sel.selectedIndex]; label.textContent = o ? o.textContent : ''; btn.disabled = sel.disabled; };
  // programmatic changes of value / selectedIndex / options keep the button in step
  for (const prop of ['value', 'selectedIndex']) {
    const d = Object.getOwnPropertyDescriptor(HTMLSelectElement.prototype, prop);
    Object.defineProperty(sel, prop, {configurable: true, get() { return d.get.call(this); }, set(v) { d.set.call(this, v); sync(); }});
  }
  new MutationObserver(sync).observe(sel, {childList: true, subtree: true, attributes: true, characterData: true});
  sel.addEventListener('change', sync);

  const setActive = (i) => {
    const items = [...list.children];
    if (!items.length) return;
    active = Math.max(0, Math.min(items.length - 1, i));
    items.forEach((li, k) => li.classList.toggle('is-active', k === active));
    btn.setAttribute('aria-activedescendant', items[active].id);
    items[active].scrollIntoView({block: 'nearest'});
  };
  const close = (focus = true) => {
    if (list.hidden) return;
    list.hidden = true;
    wrap.classList.remove('is-open', 'opens-up');
    btn.setAttribute('aria-expanded', 'false');
    btn.removeAttribute('aria-activedescendant');
    if (ddOpen === close) ddOpen = null;
    if (focus) btn.focus();
  };
  const choose = (i) => {
    const o = options()[i];
    if (o && o.value !== sel.value) { sel.value = o.value; sel.dispatchEvent(new Event('change', {bubbles: true})); }
    close();
  };
  const open = () => {
    if (ddOpen) ddOpen(false);
    const opts = options();
    list.replaceChildren(...opts.map((o, i) => h('li', {role: 'option', id: `${id}-o${i}`, class: o.selected ? 'is-selected' : '',
      'aria-selected': o.selected ? 'true' : 'false', onclick: () => choose(i),
      onmousemove: () => setActive(i)}, icon('tick', 'dd-tick'), h('span', null, o.textContent))));
    list.hidden = false;
    wrap.classList.add('is-open');
    const r = btn.getBoundingClientRect();
    wrap.classList.toggle('opens-up', window.innerHeight - r.bottom < Math.min(list.offsetHeight, 320) + 12 && r.top > window.innerHeight - r.bottom);
    btn.setAttribute('aria-expanded', 'true');
    setActive(Math.max(0, opts.findIndex((o) => o.selected)));
    ddOpen = close;
  };
  btn.addEventListener('click', (e) => { e.stopPropagation(); list.hidden ? open() : close(); });
  // A click in the list must not reach a wrapping <label>: its default action would click the button and reopen the list.
  list.addEventListener('click', (e) => { e.preventDefault(); e.stopPropagation(); });
  btn.addEventListener('keydown', (e) => {
    const isOpen = !list.hidden, n = list.children.length;
    if (['ArrowDown', 'ArrowUp'].includes(e.key)) {
      e.preventDefault();
      if (!isOpen) open(); else setActive(active + (e.key === 'ArrowDown' ? 1 : -1));
    } else if (e.key === 'Home' && isOpen) { e.preventDefault(); setActive(0); }
    else if (e.key === 'End' && isOpen) { e.preventDefault(); setActive(n - 1); }
    else if ((e.key === 'Enter' || e.key === ' ') && isOpen) { e.preventDefault(); choose(active); }
    else if (e.key === 'Escape' && isOpen) { e.preventDefault(); close(); }
    else if (e.key === 'Tab' && isOpen) close(false);
    else if (e.key.length === 1 && /\S/.test(e.key)) {  // type-ahead: jump to the next option starting with that letter
      const opts = options(), from = isOpen ? active : sel.selectedIndex;
      for (let k = 1; k <= opts.length; k++) {
        const i = (from + k) % opts.length;
        if (opts[i].textContent.trim().toLowerCase().startsWith(e.key.toLowerCase())) {
          if (isOpen) setActive(i); else { sel.value = opts[i].value; sel.dispatchEvent(new Event('change', {bubbles: true})); }
          break;
        }
      }
    }
  });
  sync();
}

function watchSelects() {
  document.querySelectorAll('select').forEach(enhanceSelect);
  new MutationObserver((records) => {
    for (const r of records) for (const n of r.addedNodes) {
      if (n.nodeType !== 1) continue;
      if (n.tagName === 'SELECT') enhanceSelect(n); else n.querySelectorAll?.('select').forEach(enhanceSelect);
    }
  }).observe(document.body, {childList: true, subtree: true});
  document.addEventListener('click', () => ddOpen && ddOpen(false));
  window.addEventListener('resize', () => ddOpen && ddOpen(false));
}

/* ================================================================== inverter helpers */

const cap = (t) => (t ? t[0].toUpperCase() + t.slice(1) : t);
const pad2 = (n) => String(n).padStart(2, '0');
const localDay = (ts) => { const d = new Date(ts * 1000); return `${d.getFullYear()}-${pad2(d.getMonth() + 1)}-${pad2(d.getDate())}`; };
const dayTs = (day) => new Date(day + 'T12:00').getTime() / 1000;

const STATE_WORDS = {power_on: 'Powering on', initialization: 'Starting', standby: 'Standby', grid_mode: 'Grid mode',
  solar_mode: 'Solar mode', battery_mode: 'Battery mode', generator_mode: 'Generator mode', fault: 'Fault', power_off: 'Off',
  factory_mode: 'Factory mode', upgrade: 'Updating firmware'};
const words = (code) => (code == null ? DASH : cap(String(code).replace(/_/g, ' ')));
const stateWord = (code) => STATE_WORDS[code] || words(code);
const GRID_LOST_V = 90;
const gridDown = (r) => isNum(r?.grid_voltage) && r.grid_voltage < GRID_LOST_V;
const ACTIVE_W = 5;

/** PV is shown only for inverters that have it (any PV power, energy or string voltage seen). */
let pvSeen = store.get('pv') === '1';
function hasPV(r) {
  if (!pvSeen && r && ((r.pv_total_power ?? 0) > ACTIVE_W || (r.pv_energy_total_all ?? 0) > 0 || (r.pv_energy_total ?? 0) > 0
    || (r.pv1_voltage ?? 0) > 60 || (r.pv2_voltage ?? 0) > 60)) {
    pvSeen = true;
    store.set('pv', '1');
  }
  return pvSeen;
}

/** Read over Bluetooth, not through the stick's own connection: no cloud relay, no uploads. */
const isBle = (d) => d?.status?.transport === 'ble';
/** Seconds between readings: the Bluetooth relay's when there is one, else wattwatch's own reads. */
const readEvery = (d) => d?.status?.relay?.interval || d?.poll?.interval || 30;
/** online: the stick, Bluetooth or a relay is connected and readings are fresh; waiting: connected, nothing fresh;
    offline: none is. */
function devState(d) {
  if (!d?.status?.connected) return 'offline';
  const r = S.readings[d.id], limit = Math.max(120, readEvery(d) * 4);
  return r && now() - r.ts <= limit ? 'online' : 'waiting';
}

const STATE = {online: ['Online', 'good'], offline: ['Offline', 'crit'], waiting: ['Waiting for readings', 'warn']};
const statePill = (state) => { const [t, c] = STATE[state] || [state || 'Unknown', 'muted']; return h('span', {class: `pill pill-${c}`}, h('i', {class: 'dot'}), t); };

const absW = (w) => { const [v, u] = fmtPower(w); return v === DASH ? DASH : `${v} ${u}`; };
const gridWords = (w) => (!isNum(w) ? DASH : Math.abs(w) < ACTIVE_W ? `${fmt(w, 0)} W` : `${w > 0 ? 'importing' : 'exporting'} ${absW(w)}`);
const battWords = (w) => (!isNum(w) ? DASH : Math.abs(w) < ACTIVE_W ? 'idle' : `${w > 0 ? 'discharging' : 'charging'} ${absW(w)}`);
const fmtHours = (sec) => (!isNum(sec) ? DASH : sec < 60 ? (sec > 0 ? `${Math.round(sec)} s` : 'none') : fmtDuration(sec / 3600));

/** What the system is doing, in a few words, and the tone for it. */
function flowOf(r) {
  if (!r) return {cls: 'idle', word: 'No reading yet'};
  if (r.inverter_state === 'fault') return {cls: 'discharge', word: 'Inverter fault'};
  const b = r.battery_power, soc = r.battery_soc;
  if (gridDown(r)) return {cls: 'discharge', word: `Grid down · on battery${isNum(soc) ? ` (${fmt(soc, 0)} %)` : ''}`};
  if (isNum(b) && b <= -ACTIVE_W) return {cls: 'charge', word: 'On grid · charging the battery'};
  if (isNum(b) && b >= ACTIVE_W) return {cls: 'discharge', word: 'Battery supplying the load'};
  if (isNum(soc) && soc >= 99) return {cls: 'idle', word: 'On grid · battery full'};
  return {cls: 'idle', word: r.inverter_state ? stateWord(r.inverter_state) : 'Idle'};
}

/* ---- events in plain words ----
   Each event gets a title that says what happened, a tone (good / warn / crit / neutral) for its icon, and a
   short context line (the inverter's state at that moment, from data.at). */

function eventContext(e) {
  const a = e.data?.at;
  if (!a) return null;
  const parts = [];
  if (a.inverter_state) parts.push(stateWord(a.inverter_state).toLowerCase());
  if (isNum(a.grid_voltage)) parts.push(`grid ${fmt(a.grid_voltage, 0)} V${isNum(a.grid_power) && Math.abs(a.grid_power) >= ACTIVE_W ? `, ${gridWords(a.grid_power)}` : ''}`);
  if (isNum(a.load_power)) parts.push(`load ${absW(a.load_power)}`);
  if (isNum(a.battery_soc)) parts.push(`battery ${fmt(a.battery_soc, 0)} %${isNum(a.battery_power) && Math.abs(a.battery_power) >= ACTIVE_W ? `, ${battWords(a.battery_power)}` : ''}`);
  if (isNum(a.pv_total_power) && a.pv_total_power > ACTIVE_W) parts.push(`PV ${absW(a.pv_total_power)}`);
  return parts.join(' · ');
}

function describeEvent(e) {
  const d = e.data || {}, msg = e.message || '';
  let title = cap(msg), tone = 'neutral', note = null;
  switch (e.kind) {
    case 'grid':
      if (/^Grid lost/.test(msg)) { title = 'Grid lost: running on battery'; tone = 'warn'; }
      else { title = isNum(d.outage_s) ? `Grid back after ${fmtHours(d.outage_s)}` : 'Grid back'; tone = 'good'; }
      break;
    case 'state':
      if (d.new) { title = `Inverter: ${stateWord(d.new)}`; note = d.old ? `was ${stateWord(d.old).toLowerCase()}` : null; }
      tone = d.new === 'fault' ? 'crit' : d.new === 'battery_mode' ? 'warn' : d.old === 'fault' || d.old === 'battery_mode' ? 'good' : 'neutral';
      break;
    case 'charge':
      if (d.new) { title = `Charge stage: ${words(d.new).toLowerCase()}`; note = d.old ? `was ${words(d.old).toLowerCase()}` : null; }
      break;
    case 'fault':
    case 'alarm': {
      const label = e.kind === 'fault' ? 'Fault' : 'Alarm';
      if (d.active?.length) { title = `${label}: ${d.active.join(', ')}`; tone = e.kind === 'fault' ? 'crit' : 'warn'; }
      else { title = `${label}s cleared`; tone = 'good'; note = d.cleared?.length ? d.cleared.join(', ') : null; }
      break;
    }
    case 'settings':
      title = 'Inverter settings changed'; tone = 'warn';
      break;
    case 'link':
      tone = /disconnected|not reporting|lost the/.test(msg) ? 'warn' : 'good';
      break;
    case 'cloud':
      if (/^Cloud relay connected/.test(msg)) tone = 'good';
      else if (/^Cloud relay down|^dropped|did not answer/.test(msg)) tone = 'warn';
      break;
    case 'guard':
      title = 'Read-only guard blocked a message'; note = msg; tone = 'crit';
      break;
    case 'app':
      title = msg;
      break;
    case 'alert':
      if (d.state === 'resolved') { title = `Resolved: ${d.rule}`; tone = 'good'; }
      else { title = d.state === 'repeat' ? `${d.rule} (still)` : d.rule || title; tone = e.severity === 'critical' ? 'crit' : 'warn';
        note = msg.includes(': ') ? msg.split(': ').slice(1).join(': ') : null; }
      break;
  }
  if (e.severity === 'critical') tone = 'crit';
  else if (e.severity === 'warning' && (tone === 'neutral' || tone === 'good')) tone = 'warn';
  return {title, tone, note, context: eventContext(e)};
}

const TONE_ICON = {good: 'check', warn: 'warning', crit: 'critical', neutral: 'info'};

function eventItem(e, showDevice) {
  const ev = describeEvent(e);
  const extra = Array.isArray(e.data?.changes) && e.data.changes.length ? e.data.changes : null;
  const sub = [ev.note, ev.context].filter(Boolean).join(' · ');
  return h('li', {class: `ev tone-${ev.tone}`},
    h('span', {class: 'ev-badge'}, icon(TONE_ICON[ev.tone] in ICON ? TONE_ICON[ev.tone] : 'info')),
    h('div', {class: 'ev-main'},
      h('div', {class: 'ev-head'},
        h('span', {class: 'ev-title'}, ev.title),
        showDevice ? h('span', {class: 'ev-device'}, e.device_id === 'wattwatch' ? 'wattwatch' : devName(e.device_id)) : null,
        h('span', {class: 'ev-when', title: fmtTime(e.ts)}, timeAgo(e.ts))),
      sub ? h('div', {class: 'ev-sub'}, sub) : null,
      extra ? h('ul', {class: 'ev-changes'}, extra.map((c) => h('li', null, c))) : null));
}

/* ---- tiles ---- */

function tile(label, value, {unit, sub, cls = ''} = {}) {
  return h('div', {class: `tile ${cls}`}, h('div', {class: 'tile-label'}, label),
    h('div', {class: 'tile-value'}, value, unit ? h('span', {class: 'unit'}, unit) : null), sub ? h('div', {class: 'tile-sub'}, sub) : null);
}
function tileList(label, pairs, cls = '') {
  return h('div', {class: `tile ${cls}`}, h('div', {class: 'tile-label'}, label),
    h('dl', {class: 'mini-kv'}, pairs.filter(Boolean).map(([k, v]) => [h('dt', null, k), h('dd', null, v)])));
}
/** ` · CV 58.4 V · float 54.0 V` from the reading, else the last stored settings; '' when neither is known. */
function setpointWords(r) {
  const known = SETPOINTS.get(r.device_id) || {};
  const cv = isNum(r.constant_charge_voltage) ? r.constant_charge_voltage : known.constant_charge_voltage;
  const fl = isNum(r.float_charge_voltage) ? r.float_charge_voltage : known.float_charge_voltage;
  return isNum(cv) || isNum(fl) ? ` · CV ${fmtU(cv, 1, 'V')} · float ${fmtU(fl, 1, 'V')}` : '';
}

function socTile(r) {
  const soc = r.battery_soc, rad = 34, circ = 2 * Math.PI * rad, p = clamp(soc ?? 0, 0, 100);
  const cls = !isNum(soc) ? '' : soc < 20 ? 'crit' : soc < 40 ? 'warn' : 'good';
  const ring = h('div', {class: `ring ring-${cls}`, role: 'img', 'aria-label': `Battery ${fmt(soc, 0)} percent`,
    html: `<svg viewBox="0 0 80 80" aria-hidden="true"><circle cx="40" cy="40" r="${rad}" class="ring-track"/>` +
      `<circle cx="40" cy="40" r="${rad}" class="ring-fill" stroke-dasharray="${(circ * p / 100).toFixed(2)} ${circ.toFixed(2)}" transform="rotate(-90 40 40)"/></svg>`},
  h('span', {class: 'ring-text'}, h('b', null, fmt(soc, 0)), h('small', null, '%')));
  const b = r.battery_power;
  return h('div', {class: 'tile tile-soc'}, ring, h('div', null, h('div', {class: 'tile-label'}, 'Battery'),
    h('div', {class: `tile-sub level-word ${isNum(b) && b <= -ACTIVE_W ? 'ok-text' : isNum(b) && b >= ACTIVE_W ? 'warn-text' : ''}`}, cap(battWords(b))),
    h('div', {class: 'tile-sub', title: 'Battery voltage and current; CV and float are the inverter\'s charge voltage settings'},
      `${fmtU(r.battery_voltage, 1, 'V')} · ${fmtU(isNum(r.battery_current) ? Math.abs(r.battery_current) : null, 1, 'A')}${setpointWords(r)}`),
    h('div', {class: 'tile-sub'}, isNum(r.bms_soc) || isNum(r.bms_temperature) ? `BMS ${fmtU(r.bms_soc, 0, '%')} · ${fmtU(r.bms_temperature, 1, '°C')}` : null),
    h('div', {class: 'tile-sub', title: 'The current the battery\'s BMS allows right now'}, isNum(r.bms_charge_current_limit) ? `Limits: charge ${fmtU(r.bms_charge_current_limit, 0, 'A')} · discharge ${fmtU(r.bms_discharge_current_limit, 0, 'A')}` : null)));
}

function renderTiles(r) {
  const [gv, gu] = fmtPower(r.grid_power), [lv, lu] = fmtPower(r.load_power), down = gridDown(r);
  const g = r.grid_power, gridCls = down ? 'level-crit' : isNum(g) && g <= -ACTIVE_W ? 'flow-charge' : '';
  const temps = [['Inverter', fmtU(r.inverter_temperature, 1, '°C')], ['Ambient', fmtU(r.ambient_temperature, 1, '°C')],
    isNum(r.pv_temperature) && ['Heatsink (PV)', fmtU(r.pv_temperature, 1, '°C')], isNum(r.charger_temperature) && ['Charger', fmtU(r.charger_temperature, 1, '°C')],
    ['Battery (BMS)', fmtU(r.bms_temperature, 1, '°C')], isNum(r.fan_speed) && ['Fan', fmtU(r.fan_speed, 0, '%')]];
  const row1 = [
    socTile(r),
    tile('Grid', down ? 'No grid' : gv, {unit: down ? null : gu, cls: gridCls,
      sub: down ? `${fmtU(r.grid_voltage, 0, 'V')} · the battery carries the load` : `${cap(isNum(g) && Math.abs(g) >= ACTIVE_W ? (g > 0 ? 'importing' : 'exporting') : 'idle')} · ${fmtU(r.grid_voltage, 1, 'V')} · ${fmtU(r.grid_frequency, 2, 'Hz')}`}),
    tile('Load', lv, {unit: lu, sub: `${fmtU(r.load_percentage, 1, '%')} of rated · ${fmtU(r.load_apparent_power, 0, 'VA')}`}),
  ];
  if (hasPV(r)) {
    const [pv, pu] = fmtPower(r.pv_total_power);
    row1.push(tile('Solar', pv, {unit: pu, sub: `PV1 ${fmtU(r.pv1_voltage, 0, 'V')} ${absW(r.pv1_power)} · PV2 ${fmtU(r.pv2_voltage, 0, 'V')} ${absW(r.pv2_power)}`}));
  }
  return [h('div', {class: 'tile-row'}, row1),
    h('div', {class: 'tile-row more'},
      tileList('Output', [['Power', absW(r.output_power)], ['Voltage', fmtU(r.output_voltage, 1, 'V')], ['Frequency', fmtU(r.output_frequency, 2, 'Hz')],
        ['Current', fmtU(r.output_current, 2, 'A')]]),
      tileList('Inverter', [['State', stateWord(r.inverter_state)], ['Charge stage', words(r.charge_stage)], ['Faults', r.faults?.length ? h('span', {class: 'crit-text'}, r.faults.join(', ')) : r.faults ? 'none' : DASH],
        ['Alarms', r.alarms?.length ? h('span', {class: 'warn-text'}, r.alarms.join(', ')) : r.alarms ? 'none' : DASH]]),
      tileList('Temperatures', temps))];
}

/* ---- power flow ---- */

const SVGNS = 'http://www.w3.org/2000/svg';
/** Build an SVG element; text content only, like h(). */
function s(tag, attrs, ...kids) {
  const el = document.createElementNS(SVGNS, tag);
  for (const [k, v] of Object.entries(attrs || {})) if (v != null && v !== false) el.setAttribute(k, v === true ? '' : v);
  for (const kid of kids.flat(Infinity)) if (kid != null && kid !== false) el.append(kid instanceof Node ? kid : String(kid));
  return el;
}
const FLOW_ICON = {
  grid: 'M-7 12 -2.5-12h5L7 12M-10-6h20M-5.5 2.5h11M-4.2-6 4.2 2.5M4.2-6-4.2 2.5',
  load: 'M-11 0 0-10 11 0M-8-2.5V11H8V-2.5M-2.5 11V4h5v7',
  batt: 'M-11-6.5h19v13h-19ZM8-2.5h3v5H8M-7.5-3v6M-3.5-3v6M.5-3v6',
  pv: 'M-11 7 -7-5h14L11 7ZM-9 1h18M-3.5-5-4.5 7M3.5-5 4.5 7M0-12v3M-6-11l1.5 2.5M6-11 4.5-8.5',
  inv: 'M2.5-11-6 1.5h5.5L-2 11 6.5-1.5H1Z',
};
const FLOW_POS = {pv: [210, 42], grid: [62, 150], inv: [210, 150], load: [358, 150], batt: [210, 290]};
const FLOW_LINES = {pv: 'M210 70V122', grid: 'M90 150H182', load: 'M238 150H330', batt: 'M210 178V262'};

/** Last known slow values per device: the inverter's stored settings and its BMS full capacity (both from
 * /config). A reading carries them only when they were read in it, and with polling off they never are.
 * The power flow falls back to these for CV, float and the time estimate. */
const SETPOINTS = new Map();

/** Time to full or to empty at the present rate, as packwatch works it out from its BMS, from the inverter's own
 * values: remaining Ah = SOC × the BMS's full capacity, current positive while discharging. */
function battEstimate(r, known) {
  const full = isNum(r.bms_full_capacity) ? r.bms_full_capacity : known.bms_full_capacity;
  const soc = r.battery_soc, amps = r.battery_current;
  if (!isNum(full) || full <= 0 || !isNum(soc) || !isNum(amps)) return ''; // no BMS capacity reported: no estimate
  const rem = full * soc / 100;
  if (amps > 0.05) return `empty in ${fmtDuration(rem / amps)} at this rate`;
  if (amps < -0.05) return `full in ${fmtDuration(Math.max(full - rem, 0) / -amps)} at this rate`;
  return '';
}

/** The power-flow diagram: grid, solar (if any), battery and load around the inverter. Returns update(reading). */
function powerFlow(host) {
  const nodes = {}, lines = {}, text = {};
  const svg = s('svg', {class: 'flow', viewBox: '0 95 420 254', role: 'img', 'aria-label': 'Power flow'});
  for (const k of ['pv', 'grid', 'load', 'batt']) {
    svg.append(s('path', {class: 'flow-track', d: FLOW_LINES[k]}), lines[k] = s('path', {class: `flow-line line-${k}`, d: FLOW_LINES[k]}));
  }
  for (const [k, [x, y]] of Object.entries(FLOW_POS)) {
    const shape = k === 'inv' ? s('rect', {x: x - 28, y: y - 28, width: 56, height: 56, rx: 14}) : s('circle', {cx: x, cy: y, r: 28});
    nodes[k] = s('g', {class: `flow-node node-${k}`}, shape, s('path', {class: 'f-icon', d: FLOW_ICON[k], transform: `translate(${x} ${y})`}));
    svg.append(nodes[k]);
  }
  const label = (k, x, y, anchor, name) => {
    text[k] = {name: s('text', {x, y, 'text-anchor': anchor, class: 'f-name'}, name),
      val: s('text', {x, y: y + 21, 'text-anchor': anchor, class: 'f-val'}, DASH),
      sub: s('text', {x, y: y + 38, 'text-anchor': anchor, class: 'f-sub'}, '')};
    svg.append(text[k].name, text[k].val, text[k].sub);
    if (k === 'batt') { // time to full or empty at the present rate
      text[k].sub2 = s('text', {x, y: y + 55, 'text-anchor': anchor, class: 'f-sub'}, '');
      svg.append(text[k].sub2);
    }
  };
  label('grid', 62, 198, 'middle', 'GRID');
  label('load', 358, 198, 'middle', 'LOAD');
  label('batt', 250, 273, 'start', 'BATTERY');
  label('pv', 250, 25, 'start', 'SOLAR');
  text.inv = {sub: s('text', {x: 246, y: 128, 'text-anchor': 'start', class: 'f-sub'}, '')};
  svg.append(text.inv.sub);
  const note = h('p', {class: 'flow-note'});
  host.append(h('div', {class: 'flow-wrap'}, svg), note);

  const set = (k, v, sub) => { text[k].val.textContent = v; text[k].sub.textContent = sub || ''; };
  /** dir: 1 along the drawn path, -1 against it, 0 none. */
  const line = (k, watts, dir, extra = '') => {
    const on = isNum(watts) && Math.abs(watts) >= ACTIVE_W && dir !== 0;
    const dur = on ? clamp(2.6 - Math.log10(Math.max(Math.abs(watts), 1)) * 0.55, 0.45, 2.6) : 0;
    lines[k].setAttribute('class', `flow-line line-${k}${on ? ' is-on is-moving' : ''}${dir < 0 ? ' is-reverse' : ''} ${extra}`);
    lines[k].style.setProperty('--dur', `${dur.toFixed(2)}s`);
    nodes[k].classList.toggle('is-active', on);
  };
  return function update(r) {
    const pv = hasPV(r);
    svg.setAttribute('viewBox', pv ? '0 8 420 341' : '0 95 420 254');
    for (const k of ['pv']) { nodes[k].style.display = lines[k].style.display = pv ? '' : 'none'; for (const t of Object.values(text.pv)) t.style.display = pv ? '' : 'none'; }
    svg.querySelectorAll('.flow-track')[0].style.display = pv ? '' : 'none';
    if (!r) {
      for (const k of ['grid', 'load', 'batt', 'pv']) { set(k, DASH); line(k, 0, 0); }
      text.batt.sub2.textContent = ''; note.textContent = 'No reading yet.'; return;
    }
    const g = r.grid_power, down = gridDown(r);
    set('grid', down ? 'No grid' : absW(g), down ? `${fmtU(r.grid_voltage, 0, 'V')}` : `${fmtU(r.grid_voltage, 1, 'V')} · ${fmtU(r.grid_frequency, 1, 'Hz')}`);
    nodes.grid.classList.toggle('node-off', down);
    line('grid', g, isNum(g) ? Math.sign(g) : 0);
    set('load', absW(r.load_power), `${fmtU(r.load_percentage, 0, '%')} of rated`);
    line('load', r.load_power, 1);
    const b = r.battery_power;
    const amps = isNum(r.battery_current) && isNum(b) && Math.abs(b) >= ACTIVE_W ? ` · ${fmtU(Math.abs(r.battery_current), 1, 'A')}` : '';
    set('batt', `${fmt(r.battery_soc, 0)} %`, `${fmtU(r.battery_voltage, 1, 'V')}${amps} · ${battWords(b)}`);
    text.batt.sub2.textContent = battEstimate(r, SETPOINTS.get(r.device_id) || {});
    line('batt', b, isNum(b) ? (b > 0 ? -1 : 1) : 0, isNum(b) && b > 0 ? 'is-discharging' : 'is-charging');
    nodes.batt.classList.toggle('is-charging', isNum(b) && b <= -ACTIVE_W);
    nodes.batt.classList.toggle('is-discharging', isNum(b) && b >= ACTIVE_W);
    if (pv) { set('pv', absW(r.pv_total_power), `${fmtU(r.pv_total_voltage, 0, 'V')}`); line('pv', r.pv_total_power, 1); }
    text.inv.sub.textContent = stateWord(r.inverter_state);
    nodes.inv.classList.toggle('is-fault', r.inverter_state === 'fault' || !!r.faults?.length);
    note.textContent = flowOf(r).word;
  };
}

/* ============================================================================ views */

const RANGES = [['1h', '1 h', 1], ['6h', '6 h', 6], ['24h', '24 h', 24], ['7d', '7 d', 168], ['30d', '30 d', 720], ['90d', '90 d', 2160],
  ['1y', '1 y', 8760], ['custom', 'Custom']];
const HISTORY_FIELDS = 'grid_power,load_power,battery_power,pv_total_power,battery_soc,battery_voltage,grid_voltage,inverter_temperature,ambient_temperature,bms_temperature,fan_speed';
const outage = (r) => (isNum(r.grid_voltage_min) ? r.grid_voltage_min < GRID_LOST_V : null);
function chartSpecs(pv) {
  return [
    {title: 'Power', unit: 'W', digits: 0, zero: true, span: 100, height: 210, shade: outage, series: [
      {key: 'load_power', label: 'Load', color: 'c-load'},
      {key: 'grid_power', label: 'Grid', color: 'c-grid', fmt: (v) => cap(gridWords(v))},
      pv && {key: 'pv_total_power', label: 'Solar', color: 'c-pv'}].filter(Boolean)},
    {title: 'Battery power', unit: 'W', digits: 0, zero: true, span: 100, shade: outage, series: [
      {key: 'battery_power', label: 'Battery', sign: 'out', fmt: (v) => cap(battWords(v))}]},
    {title: 'Battery charge', unit: '%', digits: 0, min: 0, max: 100, shade: outage, series: [{key: 'battery_soc', label: 'SOC', color: 's1'}]},
    {title: 'Battery voltage', unit: 'V', digits: 1, span: 2, shade: outage, series: [{key: 'battery_voltage', label: 'Voltage', color: 's7', band: true}]},
    {title: 'Grid voltage', unit: 'V', digits: 0, span: 20, shade: outage, series: [{key: 'grid_voltage', label: 'Grid', color: 'c-grid', band: true}]},
    {title: 'Temperatures', unit: '°C', digits: 1, span: 10, shade: outage, series: [{key: 'inverter_temperature', label: 'Inverter', color: 's1'},
      {key: 'ambient_temperature', label: 'Ambient', color: 's2'}, {key: 'bms_temperature', label: 'Battery', color: 's3'},
      {key: 'fan_speed', label: 'Fan', color: 'text-2', unit: '%', digits: 0, right: [0, 100]}]},
  ];
}

const rangeSpan = () => (S.range === 'custom' && S.span) || (RANGES.find((r) => r[0] === S.range && r[2]) || RANGES[2])[2] * 3600;
function rangeBounds() {
  const to = S.end ?? now();
  return [to - rangeSpan(), to];
}

function noDevices(main) {
  main.append(card({title: 'No inverter yet'}, empty('wattwatch has not seen an inverter\'s Wi-Fi stick yet.',
    'Point the stick at this host (see docs/stick.md); the inverter appears here as soon as its stick connects.')));
  return {};
}

const CLOUD_NAMES = {off: 'Off', readonly: 'Read-only', mirror: 'Mirror'};

function overviewView(main) {
  const d = dev();
  if (!d) return noDevices(main);
  const id = enc(d.id);
  const banner = h('section', {class: 'banner card', 'aria-label': 'Inverter status'});
  const flowHost = h('div');
  const todayHost = h('div', {class: 'today'});
  const tiles = h('section', {class: 'tiles', 'aria-label': 'Readings'});
  const chartGrid = h('div', {class: 'chart-grid'});
  const evList = h('ul', {class: 'events compact'});
  const custom = h('form', {class: 'custom-range', hidden: S.range !== 'custom'});
  const rangeInfo = h('span', {class: 'muted small'});
  const [fromIn, toIn] = ['From', 'To'].map((label, i) => momentInput(label, rangeBounds()[i]));
  custom.append(fromIn, toIn, h('button', {type: 'submit', class: 'btn'}, 'Show'));
  custom.addEventListener('submit', (e) => {
    e.preventDefault();
    const f = fromIn.ts, t = toIn.ts;
    if (!(t > f)) return toast('The end must be after the start.', 'error');
    S.span = t - f; S.end = t;
    loadHistory();
  });
  const syncCustom = () => { [fromIn.ts, toIn.ts] = rangeBounds(); };
  const seg = segmented('range', RANGES.map(([v, t]) => [v, t]), S.range, (v) => {
    const was = rangeSpan();
    S.range = v;
    store.set('range', v === 'custom' ? null : v);
    custom.hidden = v !== 'custom';
    if (v === 'custom') { S.span = was; syncCustom(); return; } // starts from the window on screen
    moveTo(S.end == null ? now() : S.end + (rangeSpan() - was) / 2); // zoom around the middle of an earlier window
  }, 'Time range');
  const navButton = (name, label, dir) => h('button', {type: 'button', class: 'icon-btn', 'aria-label': label, title: label, html: ICON[name],
    onclick: () => moveTo(rangeBounds()[1] + dir * rangeSpan())});
  const prevBtn = navButton('prev', 'Earlier', -1), nextBtn = navButton('next', 'Later', 1);
  const nowBtn = h('button', {type: 'button', class: 'btn', title: 'Back to the latest readings', onclick: () => moveTo(now())}, 'Now');
  const windowText = h('span', {class: 'history-window', title: 'Drag a chart sideways to move through time'});
  // The table twin of the charts (every value reachable without hover or colour).
  const tableBox = h('div', {class: 'table-wrap'});
  const tableView = h('details', {class: 'more', ontoggle: () => { if (tableView.open) drawTable(); }}, h('summary', null, 'Show as table'), tableBox);
  const outageKey = h('span', {class: 'legend-item small muted', title: 'Shaded where the grid was down'},
    h('i', {class: 'swatch', style: 'background:color-mix(in srgb, var(--warn-fill) 35%, transparent)'}), 'Grid down');

  main.append(banner,
    h('div', {class: 'overview-top'},
      card({title: 'Power flow', cls: 'flow-card'}, flowHost),
      card({title: 'Today', actions: h('a', {href: `#/energy/${id}`, class: 'link'}, 'Energy')}, todayHost)),
    tiles,
    card({title: 'History', actions: [outageKey, seg], cls: 'history-card'}, custom,
      h('div', {class: 'history-bar'}, prevBtn, nextBtn, nowBtn, windowText, rangeInfo), chartGrid, tableView),
    card({title: 'Recent events', actions: h('a', {href: `#/events/${id}`, class: 'link'}, 'All events')}, evList));

  const updateFlow = powerFlow(flowHost);
  const remember = (vals) => { SETPOINTS.set(d.id, {...(SETPOINTS.get(d.id) || {}), ...vals}); render(); };
  api(`/devices/${id}/config?limit=1`, {quiet: true}).then((c) => {
    remember({...(c?.latest?.data || {}), bms_full_capacity: c?.bms_full_capacity});
  }).catch(() => {});
  let reading = S.readings[d.id] || null, today = null, gridLostAt = null, ageEl = null, timer = 0, dayTimer = 0;
  let charts = [], chartsPV = null, lastData = null, shown = rangeBounds(), tableTimer = 0;
  const cur = () => dev() || d; // device objects are replaced on every overview refresh

  function buildCharts() {
    const pv = hasPV(reading);
    if (pv === chartsPV) return;
    for (const c of charts) c.destroy();
    chartGrid.replaceChildren();
    charts = chartSpecs(pv).map((spec) => new TimeChart(chartGrid, spec));
    chartsPV = pv;
    for (const ch of charts) {
      ch.onPan = (end) => moveTo(end, true);
      if (lastData) ch.setData(lastData.rows.map((r) => ({...r})), lastData.bucket);
      ch.setView(...shown);
    }
  }

  function drawTable() {
    if (!lastData) return tableBox.replaceChildren(empty('No data yet.'));
    const b = lastData.bucket, pv = hasPV(reading);
    const cols = [['Grid', 'grid_power', (v) => fmtU(v, 0, 'W')], ['Load', 'load_power', (v) => fmtU(v, 0, 'W')],
      ['Battery', 'battery_power', (v) => (isNum(v) ? cap(battWords(v)) : DASH)], pv && ['Solar', 'pv_total_power', (v) => fmtU(v, 0, 'W')],
      ['Battery charge', 'battery_soc', (v) => fmtU(v, 0, '%')], ['Battery voltage', 'battery_voltage', (v) => fmtU(v, 1, 'V')],
      ['Grid voltage', 'grid_voltage', (v) => fmtU(v, 0, 'V')], ['Lowest grid voltage', 'grid_voltage_min', (v) => fmtU(v, 0, 'V')],
      ['Inverter', 'inverter_temperature', (v) => fmtU(v, 1, '°C')],
      lastData.rows.some((r) => isNum(r.fan_speed)) && ['Fan', 'fan_speed', (v) => fmtU(v, 0, '%')]].filter(Boolean);
    tableBox.replaceChildren(gridTable('grid small', [`Time (${b >= 3600 ? `${b / 3600} h` : `${b / 60} min`} averages)`, ...cols.map(([t]) => t)],
      charts[0].rows.slice().reverse().map((r) => h('tr', {class: outage(r) ? 'is-up' : ''},
        h('th', {scope: 'row'}, fmtTime(r.t, b >= 86400 ? 'day' : 'short')), cols.map(([, k, f]) => h('td', {class: 'num'}, f(r[k])))))));
  }

  function renderBanner() {
    const r = reading, x = cur(), st = devState(x), flow = flowOf(r);
    const chips = [];
    if (r?.inverter_state) {
      const cls = r.inverter_state === 'fault' ? 'chip-crit' : r.inverter_state === 'battery_mode' ? 'chip-warn' : r.inverter_state === 'grid_mode' ? 'chip-on' : '';
      chips.push(chip(stateWord(r.inverter_state), `state-chip ${cls}`));
    }
    if (gridDown(r) && gridLostAt) chips.push(h('span', {class: 'chip chip-warn'}, icon('warning', 'chip-icon'), `Grid down for ${fmtHours(now() - gridLostAt)}`));
    const faults = r?.faults || [], alarms = (r?.alarms || []).filter((a) => !faults.includes(a)); // e.g. Overtemperature is in both: show it once
    for (const f of faults) chips.push(h('span', {class: 'chip chip-crit'}, icon('critical', 'chip-icon'), f));
    for (const a of alarms) chips.push(h('span', {class: 'chip chip-warn'}, icon('warning', 'chip-icon'), a));
    if (r?.charge_stage && r.charge_stage !== 'not_charging') chips.push(chip(`Charge stage: ${words(r.charge_stage).toLowerCase()}`, 'chip-info'));
    const c = x.status?.cloud, mode = x.status?.cloud_mode;
    if (isBle(x)) chips.push(chip('Bluetooth'));
    else if (mode) {
      const bad = mode !== 'off' && x.status?.stick_connected && c?.state !== 'connected';
      chips.push(h('a', {class: `chip chip-link ${bad ? 'chip-warn' : ''}`, href: `#/inverter/${id}`},
        `Cloud relay: ${CLOUD_NAMES[mode] || mode}${mode !== 'off' && c?.state ? ' · ' + c.state : ''}`));
    }
    ageEl = h('span', {class: 'age'});
    banner.className = `banner card flow-${flow.cls}${r?.faults?.length ? ' has-fault' : ''}`;
    fill(banner,
      h('div', {class: 'banner-main'},
        h('div', {class: 'banner-title'}, h('h1', null, x.name), statePill(st)),
        h('div', {class: 'banner-flow'}, flow.word, ageEl)),
      chips.length ? h('div', {class: 'chips'}, chips) : null,
      st === 'offline' ? h('p', {class: 'banner-error is-warn'}, isBle(x) ? 'No Bluetooth connection to the inverter.'
        : x.status?.relay ? 'Neither the inverter\'s Wi-Fi stick nor the Bluetooth relay is connected to wattwatch.' : 'The inverter\'s Wi-Fi stick is not connected to wattwatch.',
        r ? ' Showing the last stored reading.' : null) : null);
    tickAge();
  }
  function tickAge() {
    if (!ageEl) return;
    const ts = reading?.ts;
    const age = isNum(ts) ? now() - ts : null;
    const stale = age != null && age > Math.max(90, readEvery(cur()) * 4);
    ageEl.className = 'age' + (stale ? ' is-stale' : '');
    ageEl.textContent = age == null ? '' : `Updated ${fmtAgo(age)}`;
    ageEl.title = isNum(ts) ? `${fmtTime(ts)} · ${{poll: 'wattwatch read', upload: 'the stick\'s upload', cloud: 'answer to the cloud', relay: 'Bluetooth relay'}[reading.source] || reading.source}` : '';
  }
  function renderToday() {
    const r = reading || {}, pv = hasPV(r);
    const row = (color, name, value, sub) => h('div', {class: 'today-row'}, h('i', {class: 'swatch', style: `background:var(--${color})`}), h('span', null, name), h('b', null, value),
      sub ? h('span', {class: 'muted'}, sub) : null);
    const rows = [
      row('c-grid', 'Grid import', fmtKwh(r.grid_import_today), isNum(r.grid_import_month) ? `${fmtKwh(r.grid_import_month)} this month` : null),
      row('c-load', 'Load', fmtKwh(r.output_energy_today), isNum(r.output_energy_month) ? `${fmtKwh(r.output_energy_month)} this month` : null),
    ];
    if (pv) rows.push(row('c-pv', 'Solar', fmtKwh(r.pv_energy_today_all), isNum(r.pv_energy_month_all) ? `${fmtKwh(r.pv_energy_month_all)} this month` : null));
    if ((r.grid_feed_in_today || 0) > 0 || (r.grid_feed_in_month || 0) > 0) rows.push(row('c-out', 'Fed into the grid', fmtKwh(r.grid_feed_in_today), `${fmtKwh(r.grid_feed_in_month)} this month`));
    if (today) {
      rows.push(row('c-charge', 'Battery charged', fmtKwh(today.battery_charge_kwh)), row('c-discharge', 'Battery discharged', fmtKwh(today.battery_discharge_kwh)));
      rows.push(row('warn-fill', 'Without grid', today.grid_off_s > 0 ? fmtHours(today.grid_off_s) : 'no outage'));
    }
    todayHost.replaceChildren(...rows, h('p', {class: 'muted small', style: 'margin:8px 0 0'}, 'Grid and load from the inverter\'s own counters; battery from its power readings.'));
  }
  function render() {
    renderBanner();
    updateFlow(reading);
    tiles.replaceChildren(...(reading ? renderTiles(reading) : [h('div', {class: 'tile tile-empty'}, devState(cur()) !== 'offline' ? 'No reading yet.'
      : `Waiting for ${isBle(cur()) ? 'a Bluetooth connection to the inverter' : 'the inverter\'s stick to connect'}. Readings appear here as soon as it is there.`)]));
    renderToday();
    buildCharts();
  }

  /*
   * The charts hold the window alone while it follows new readings. Once it has moved back they hold as much again on
   * each side, so a drag or a step shows at once, and the next stretch is fetched when half of that is used up.
   */
  let loading = 0, asked = null, held = null; // the stretch last asked for and the one the charts have: {span, live, from, to, latest}
  function covers(x, margin) {
    const live = S.end == null, [from, to] = rangeBounds();
    if (!x || x.span !== rangeSpan() || x.live !== live) return false;
    return live || (x.from <= from - margin && x.to >= (x.latest ? to : to + margin)); // latest: nothing newer to fetch
  }
  function showNav() {
    windowText.textContent = fmtWindow(...rangeBounds());
    nowBtn.disabled = S.end == null;
    nextBtn.disabled = S.end == null || S.end >= now();
  }
  function showWindow() {
    shown = rangeBounds();
    const pending = !covers(held, 0);
    for (const ch of charts) { ch.pending = pending; ch.setView(...shown); }
    clearTimeout(tableTimer);
    if (tableView.open) tableTimer = setTimeout(drawTable, 150); // not for every step of a drag
  }
  /** Move the window to end at `end`, at most now; there it follows new readings again. */
  function moveTo(end, dragging = false) {
    const t = now();
    end = Math.min(end, Math.max(t, S.end ?? t)); // a custom window may end later than now
    S.end = Math.abs(end - t) < rangeSpan() / 200 ? null : end;
    showNav();
    if (S.range === 'custom') syncCustom();
    if (dragging || covers(held, 0)) showWindow(); // else the charts change when the readings are here
    if (!covers(asked, rangeSpan() / 2)) loadHistory();
  }
  async function loadHistory() {
    clearTimeout(timer);
    const [from, to] = rangeBounds(), span = rangeSpan(), live = S.end == null, side = live ? 0 : span;
    const last = Math.max(to, now()), n = ++loading;
    const want = asked = {span, live, from: Math.floor(from - side), to: Math.ceil(Math.min(to + side, last)), latest: to + side >= last};
    showNav();
    if (!covers(held, 0)) rangeInfo.textContent = 'Loading';
    try {
      const q = new URLSearchParams({from: want.from, to: want.to, points: Math.round(500 * (want.to - want.from) / span), fields: HISTORY_FIELDS});
      const data = await api(`/devices/${id}/history?${q}`, {quiet: true});
      if (n !== loading) return;
      lastData = data; held = want;
      for (const ch of charts) ch.setData(data.rows.map((r) => ({...r})), data.bucket);
      showWindow();
      const b = data.bucket;
      rangeInfo.textContent = data.rows.length ? `${b >= 86400 ? `${b / 86400} d` : b >= 3600 ? `${b / 3600} h` : b >= 60 ? `${b / 60} min` : `${b} s`} steps` : '';
      if (live) timer = setTimeout(loadHistory, clamp(b * 1000, 15000, 300000));
    } catch (e) {
      if (n !== loading) return;
      rangeInfo.textContent = e.status === 404 ? 'History needs [storage]' : 'Could not load, trying again';
      showWindow();
      timer = setTimeout(loadHistory, 30000);
    }
  }
  async function loadEvents() {
    try {
      const rows = await api(`/devices/${id}/events?limit=6`, {quiet: true});
      evList.replaceChildren(...(rows.length ? rows.map((e) => eventItem(e, false)) : [h('li', {class: 'empty small'}, 'No events yet.')]));
      const g = await api(`/devices/${id}/events?kinds=grid&limit=1`, {quiet: true});
      gridLostAt = g[0] && /^Grid lost/.test(g[0].message) ? g[0].ts : null;
      renderBanner();
    } catch { /* the list stays as it is */ }
  }
  async function loadToday() {
    clearTimeout(dayTimer);
    try {
      const rows = await api(`/devices/${id}/daily?days=1`, {quiet: true});
      today = rows.find((x) => x.day === localDay(now())) || null;
      renderToday();
    } catch { /* storage off */ }
    dayTimer = setTimeout(loadToday, 300000);
  }

  render();
  loadHistory();
  loadEvents();
  loadToday();
  if (!reading) api(`/devices/${id}/now`, {quiet: true}).then((x) => {
    if (x?.reading && !reading) { reading = {device_id: d.id, ...x.reading}; render(); }
  }).catch(() => {});

  return {
    reading(r) { if (r.device_id === d.id) { reading = r; render(); } },
    status(dev2) { if (dev2 === d.id) renderBanner(); },
    devices: renderBanner,
    event(e) {
      if (e.device_id !== d.id) return;
      if (e.kind === 'grid') gridLostAt = /^Grid lost/.test(e.message) ? e.ts : null;
      evList.querySelector('.empty')?.remove();
      evList.prepend(eventItem(e, false));
      while (evList.children.length > 6) evList.lastChild.remove();
      renderBanner();
    },
    tick: tickAge,
    destroy() { clearTimeout(timer); clearTimeout(dayTimer); clearTimeout(tableTimer); },
  };
}

/* ----------------------------------------------------------------------------- energy */

const MONTH = new Intl.DateTimeFormat(undefined, {month: 'short'});
const MONTH_YEAR = new Intl.DateTimeFormat(undefined, {month: 'long', year: 'numeric'});
const SUMMED = ['grid_import_kwh', 'grid_export_kwh', 'output_kwh', 'pv_kwh', 'load_kwh', 'battery_charge_kwh', 'battery_discharge_kwh', 'grid_off_s', 'samples'];

/** Per-month totals and extremes from per-day rows. */
function byMonth(days) {
  const out = new Map();
  for (const x of days) {
    const k = x.day.slice(0, 7);
    let m = out.get(k);
    if (!m) out.set(k, m = {day: k + '-01', month: k, days: 0, ...Object.fromEntries(SUMMED.map((f) => [f, 0]))});
    m.days++;
    for (const f of SUMMED) if (isNum(x[f])) m[f] += x[f];
    for (const [f, pick] of [['soc_min', Math.min], ['soc_max', Math.max], ['grid_voltage_min', Math.min], ['grid_voltage_max', Math.max],
      ['load_power_max', Math.max], ['inverter_temperature_max', Math.max], ['bms_temperature_max', Math.max]]) {
      if (isNum(x[f])) m[f] = isNum(m[f]) ? pick(m[f], x[f]) : x[f];
    }
  }
  return [...out.values()];
}

function energyView(main) {
  const d = dev();
  if (!d) return noDevices(main);
  const id = enc(d.id);
  let days = Number(store.get('energy.days')) || 30;
  let group = store.get('energy.group') || 'auto';
  const totals = h('section', {class: 'tiles health', 'aria-label': 'Totals'});
  const counters = h('div');
  const energyHost = h('div'), battHost = h('div'), gridHost = h('div'), legend = h('div', {class: 'legend-row'}), table = h('div');
  const periodSeg = segmented('eperiod', [['7', '7 d'], ['30', '30 d'], ['90', '90 d'], ['365', '1 y'], ['3650', 'All']], String(days), (v) => {
    days = Number(v); store.set('energy.days', v); load();
  }, 'Period');
  const groupSeg = segmented('egroup', [['auto', 'Auto'], ['day', 'Days'], ['month', 'Months']], group, (v) => {
    group = v; store.set('energy.group', v === 'auto' ? null : v); draw();
  }, 'Group by');
  main.append(h('div', {class: 'page-head'}, h('h1', null, `Energy · ${d.name}`), h('div', {class: 'card-actions'}, groupSeg, periodSeg)),
    totals,
    card({title: 'Energy', sub: 'From the inverter\'s own counters, so the totals match the WattSeek app.', actions: legend}, energyHost),
    h('div', {class: 'two-col'},
      card({title: 'Battery', sub: 'Integrated from the battery power readings (the inverter keeps no battery counters).'}, battHost),
      card({title: 'Time without grid', sub: 'Hours the grid was down, from the grid voltage.'}, gridHost)),
    card({title: 'Inverter counters', sub: 'As the inverter reports them right now.'}, counters),
    card({title: 'Table'}, table));

  const tickDay = (x, sparse) => (x.month ? MONTH.format(new Date(dayTs(x.day) * 1000)) : sparse ? x.day.slice(8) : fmtTime(dayTs(x.day), 'day'));
  const title = (x) => (x.month ? MONTH_YEAR.format(new Date(dayTs(x.day) * 1000)) : fmtTime(dayTs(x.day), 'wday'));
  const kwh = (v) => fmtKwh(v);
  const extra = (x) => [['', 'Battery charge', isNum(x.soc_min) ? `${fmt(x.soc_min, 0)} to ${fmt(x.soc_max, 0)} %` : DASH],
    ['', 'Peak load', absW(x.load_power_max)], ['', 'Without grid', x.grid_off_s > 0 ? fmtHours(x.grid_off_s) : 'no outage']];
  const energyChart = new BarChart(energyHost, {label: 'Energy', unit: 'kWh', digits: 1, height: 220, series: [], tick: tickDay, title, extra});
  const battChart = new BarChart(battHost, {label: 'Battery energy', unit: 'kWh', digits: 2, height: 180, tick: tickDay, title,
    series: [{key: 'battery_charge_kwh', label: 'Charged', color: 'c-charge', fmt: kwh}, {key: 'battery_discharge_kwh', label: 'Discharged', color: 'c-discharge', fmt: kwh}]});
  const gridChart = new BarChart(gridHost, {label: 'Time without grid', unit: 'h', digits: 1, height: 180, tick: tickDay, title,
    series: [{key: 'grid_off_h', label: 'Without grid', color: 'warn-fill', fmt: (v) => fmtHours(v * 3600)}]});
  let rows = [], outages = [];

  function draw() {
    const monthly = group === 'month' || (group === 'auto' && days > 90);
    const data = (monthly ? byMonth(rows) : rows).map((x) => ({...x, grid_off_h: (x.grid_off_s || 0) / 3600}));
    const pv = hasPV(S.readings[d.id]) || data.some((x) => x.pv_kwh > 0), feed = data.some((x) => x.grid_export_kwh > 0);
    const series = [{key: 'grid_import_kwh', label: 'Grid import', color: 'c-grid', fmt: kwh}, {key: 'output_kwh', label: 'Load', color: 'c-load', fmt: kwh},
      pv && {key: 'pv_kwh', label: 'Solar', color: 'c-pv', fmt: kwh}, feed && {key: 'grid_export_kwh', label: 'Fed in', color: 'c-out', fmt: kwh}].filter(Boolean);
    energyChart.setData(data, series);
    battChart.setData(data);
    gridChart.setData(data);
    legend.replaceChildren(...series.map((s2) => h('span', null, h('i', {class: 'swatch', style: `background:var(--${s2.color})`}), s2.label)));
    const sum = (k) => rows.reduce((a, x) => a + (isNum(x[k]) ? x[k] : 0), 0);
    const longest = outages.reduce((m, e) => Math.max(m, e.data?.outage_s || 0), 0);
    const lost = outages.filter((e) => /^Grid back/.test(e.message)).length;
    fill(totals,
      tile('Grid import', fmt(sum('grid_import_kwh'), 1), {unit: 'kWh', sub: rows.length ? `${fmt(sum('grid_import_kwh') / rows.length, 1)} kWh a day on average` : null}),
      tile('Load', fmt(sum('output_kwh'), 1), {unit: 'kWh', sub: rows.length ? `${fmt(sum('output_kwh') / rows.length, 1)} kWh a day on average` : null}),
      pv ? tile('Solar', fmt(sum('pv_kwh'), 1), {unit: 'kWh'}) : null,
      tile('Battery', fmt(sum('battery_discharge_kwh'), 1), {unit: 'kWh out', sub: `${fmt(sum('battery_charge_kwh'), 1)} kWh charged`}),
      tile('Without grid', fmtHours(sum('grid_off_s')), {sub: lost ? `${lost} outage${lost > 1 ? 's' : ''}, longest ${fmtHours(longest)}` : 'No outage recorded'}));
    const cols = [['Day', (x) => (x.month ? MONTH_YEAR.format(new Date(dayTs(x.day) * 1000)) : x.day)], ['Grid import', (x) => kwh(x.grid_import_kwh)],
      ['Load', (x) => kwh(x.output_kwh)], pv && ['Solar', (x) => kwh(x.pv_kwh)], feed && ['Fed in', (x) => kwh(x.grid_export_kwh)],
      ['Battery in', (x) => kwh(x.battery_charge_kwh)], ['Battery out', (x) => kwh(x.battery_discharge_kwh)], ['Without grid', (x) => (x.grid_off_s > 0 ? fmtHours(x.grid_off_s) : DASH)],
      ['Battery', (x) => (isNum(x.soc_min) ? `${fmt(x.soc_min, 0)}–${fmt(x.soc_max, 0)} %` : DASH)], ['Grid voltage', (x) => (isNum(x.grid_voltage_min) ? `${fmt(x.grid_voltage_min, 0)}–${fmt(x.grid_voltage_max, 0)} V` : DASH)],
      ['Peak load', (x) => absW(x.load_power_max)]].filter(Boolean);
    table.replaceChildren(data.length ? h('div', {class: 'table-wrap'}, gridTable('grid small', cols.map(([t]) => t),
      data.slice().reverse().map((x) => h('tr', null, cols.map(([, f], i) => (i ? h('td', {class: 'num'}, f(x)) : h('th', {scope: 'row'}, f(x)))))))) : empty('No data in this period.', 'Daily figures are built from the hourly summaries.'));
  }
  function drawCounters() {
    const r = S.readings[d.id] || {};
    const lines = [['Grid import', 'grid_import'], ['Fed into the grid', 'grid_feed_in'], ['Load (output)', 'output_energy'],
      hasPV(r) && ['Solar', 'pv_energy', '_all']].filter(Boolean);
    counters.replaceChildren(h('div', {class: 'table-wrap'}, gridTable('grid', ['', 'Today', 'This month', 'This year', 'Total'],
      lines.map(([name, k, suffix = '']) => h('tr', null, h('th', {scope: 'row'}, name),
        ['today', 'month', 'year', 'total'].map((p) => h('td', {class: 'num'}, kwh(r[`${k}_${p}${suffix}`]))))))));
  }
  async function load() {
    try {
      const from = Math.floor(now() - days * 86400);
      [rows, outages] = await Promise.all([api(`/devices/${id}/daily?days=${days}`),
        api(`/devices/${id}/events?kinds=grid&from=${from}&limit=100000`, {quiet: true}).catch(() => [])]);
    } catch { rows = []; outages = []; }
    draw();
  }
  drawCounters();
  load();
  let pending = 0;
  const reload = setInterval(load, 600000);
  return {
    reading(r) { if (r.device_id === d.id) { clearTimeout(pending); pending = setTimeout(drawCounters, 500); } },
    destroy() { clearInterval(reload); clearTimeout(pending); },
  };
}

/* ----------------------------------------------------------------------------- events */

const KNOWN_KINDS = ['grid', 'state', 'charge', 'fault', 'alarm', 'alert', 'settings', 'link', 'cloud', 'guard', 'app'];
function eventsView(main) {
  const f = {severity: store.get('ev.severity') || 'info', kind: '', device: ''};
  const list = h('ul', {class: 'events'});
  const more = h('button', {type: 'button', class: 'btn', hidden: true}, 'Load older events');
  const count = h('span', {class: 'muted small', 'aria-live': 'polite'});
  const sev = h('select', {id: 'f-sev'}, h('option', {value: 'info'}, 'All'), h('option', {value: 'warning'}, 'Warnings and critical'), h('option', {value: 'critical'}, 'Critical only'));
  const kind = h('select', {id: 'f-kind'}, h('option', {value: ''}, 'All kinds'), KNOWN_KINDS.map((k) => h('option', {value: k}, humanize(k))));
  const devSel = h('select', {id: 'f-dev'}, h('option', {value: ''}, 'All sources'), S.devices.map((x) => h('option', {value: x.id}, x.name)), h('option', {value: 'wattwatch'}, 'wattwatch itself'));
  sev.value = f.severity;
  const onF = () => { f.severity = sev.value; f.kind = kind.value; f.device = devSel.value; store.set('ev.severity', f.severity === 'info' ? null : f.severity); load(); };
  for (const el of [sev, kind, devSel]) el.addEventListener('change', onF);
  main.append(card({title: 'Events', actions: count},
    h('div', {class: 'filters'}, h('label', {for: 'f-sev'}, 'Severity', sev), h('label', {for: 'f-kind'}, 'Kind', kind), h('label', {for: 'f-dev'}, 'Source', devSel)),
    list, h('div', {class: 'center'}, more)));
  const SEV = {info: 0, warning: 1, critical: 2};
  const matches = (e) => SEV[e.severity] >= SEV[f.severity] && (!f.kind || e.kind === f.kind) && (!f.device || e.device_id === f.device);
  let oldest = null;
  const PAGE = 200;
  async function load(append = false) {
    const q = new URLSearchParams({limit: PAGE, severity: f.severity});
    if (f.kind) q.set('kinds', f.kind);
    if (f.device) q.set('device', f.device);
    if (append && oldest != null) q.set('to', oldest - 1e-6);
    try {
      const rows = await api(`/events?${q}`);
      if (!append) list.replaceChildren();
      list.append(...rows.map((e) => eventItem(e, true)));
      if (rows.length) oldest = rows[rows.length - 1].ts;
      for (const e of rows) if (![...kind.options].some((o) => o.value === e.kind)) kind.append(h('option', {value: e.kind}, humanize(e.kind)));
      more.hidden = rows.length < PAGE;
      if (!list.children.length) list.append(h('li', {class: 'empty'}, 'No events match these filters.'));
      count.textContent = `${list.querySelectorAll('.ev').length} shown`;
    } catch { /* toast shown */ }
  }
  more.addEventListener('click', () => load(true));
  load();
  return {
    event(e) {
      if (!matches(e)) return;
      list.querySelector('.empty')?.remove();
      const li = eventItem(e, true);
      li.classList.add('is-new');
      list.prepend(li);
      count.textContent = `${list.querySelectorAll('.ev').length} shown`;
    },
  };
}


/* --------------------------------------------------------------------------- inverter */

const CLOUD_MODES = [
  ['off', 'Off', 'The stick never reaches the WattSeek cloud. The app cannot see the inverter remotely; wattwatch keeps reading it locally.'],
  ['readonly', 'Read-only', 'wattwatch relays the stick to the WattSeek cloud, so the app keeps showing data. Only reads from the cloud reach the inverter; setting changes and firmware updates from the app are dropped.'],
  ['mirror', 'Mirror', 'Everything the cloud sends reaches the inverter, including setting changes from the app and firmware updates.'],
];
function cloudCard(d) {
  const status = h('div');
  const host = h('div', {class: 'cloud'});
  const id = enc(d.id);
  let state = {mode: d.status?.cloud_mode, ...(d.status?.cloud || {})}, busy = false;
  function draw(st) {
    state = st;
    const mode = st.mode;
    fill(host,
      segmented('cloud', CLOUD_MODES.map(([v, t]) => [v, t]), mode, change, 'Cloud relay mode'),
      h('ul', {class: 'modes'}, CLOUD_MODES.map(([v, t, text]) => h('li', {class: v === mode ? 'is-active' : ''}, h('b', null, t), ' ', text,
        v === 'mirror' ? h('span', {class: 'warn-text block'}, icon('warning', 'chip-icon'), 'Use only if you trust the vendor cloud with full control of the inverter.') : null))));
    const runtime = st.config_mode && st.config_mode !== mode;
    status.replaceChildren(kvTable([['Relay', mode === 'off' ? 'off' : st.state || DASH],
      ['Mode', [CLOUD_NAMES[mode] || mode || DASH, runtime ? h('span', {class: 'muted'}, ` (set here; the config says ${CLOUD_NAMES[st.config_mode] || st.config_mode})`) : null]],
      st.host && ['Cloud broker', h('code', {class: 'wrap'}, st.host)], ['To the cloud', fmt(st.to_cloud, 0)], ['From the cloud', fmt(st.from_cloud, 0)],
      ['Dropped', st.dropped ? h('b', {class: 'warn-text'}, fmt(st.dropped, 0)) : fmt(st.dropped, 0)], ['Uploads held for the cloud', fmt(st.buffered, 0)],
      ['Startup requests answered here', fmt(st.local_replies, 0)], st.error && ['Error', h('span', {class: 'crit-text'}, st.error)]]));
  }
  async function change(v) {
    if (busy || v === state.mode) return;
    if (demo) { toast(DEMO_MSG, 'warn'); return draw(state); }
    if (v === 'mirror' && !confirm('Mirror lets the WattSeek cloud send any command to the inverter, including settings changes. Turn it on?')) return draw(state);
    busy = true;
    try {
      await api(`/devices/${id}/cloud`, {method: 'PUT', body: {mode: v}});
      toast(`Cloud relay set to ${CLOUD_NAMES[v]}.`, 'ok');
      await refresh();
    } catch { draw(state); } finally { busy = false; }
  }
  async function refresh() {
    try { const st = await api(`/devices/${id}/cloud`, {quiet: true}); if (!busy) draw(st); } catch { /* keep the last state */ }
  }
  draw(state);
  refresh();
  return {el: card({title: 'Vendor cloud relay', sub: 'The stick talks only to wattwatch. Choose whether wattwatch passes it on to the WattSeek cloud. This changes wattwatch, never the inverter.'},
    h('div', {class: 'split'}, host, status)), refresh};
}

const SOURCE_WORDS = {poll: 'wattwatch\'s own read', upload: 'the stick\'s periodic upload', cloud: 'an answer to the cloud (e.g. the app\'s Refresh)', relay: 'the Bluetooth relay'};
const SETTING_ORDER = ['output_priority', 'operating_mode', 'charging_priority', 'ac_charging_current', 'constant_charge_voltage', 'float_charge_voltage',
  'back_to_grid_voltage', 'back_to_battery_voltage', 'grid_low_voltage', 'grid_high_voltage'];
/** Every named setting in register order, from /registers; the short list until that has loaded. */
const settingKeys = () => {
  const named = Object.entries(S.registers || {}).filter(([, m]) => m.group === 'setting').sort((a, b) => (a[1].address ?? 0) - (b[1].address ?? 0));
  return named.length ? named.map(([k]) => k) : SETTING_ORDER;
};
const settingName = (k) => (k.startsWith('0x') ? `Register ${k}` : (S.registers?.[k]?.name || humanize(k)).replace(/ \(setting\)$/, ''));
/** A reading value with its register's unit and precision. */
const regValue = (k, v) => {
  const m = S.registers?.[k];
  if (v == null) return DASH;
  if (typeof v !== 'number') return String(v);
  return `${fmt(v, m?.decimals ?? (Number.isInteger(v) ? 0 : 2))}${m?.unit ? ' ' + m.unit : ''}`;
};
const settingValue = regValue;
function signalBars(dbm) {
  if (!isNum(dbm)) return null;
  const n = dbm >= -55 ? 4 : dbm >= -65 ? 3 : dbm >= -75 ? 2 : 1;
  return h('span', {class: `signal s${n}`, 'aria-hidden': 'true'}, h('i'), h('i'), h('i'), h('i'));
}
function valueGroups(r) {
  const meta = S.registers || {}, groups = new Map();
  const NAMES = {grid: 'Grid', load: 'Load', output: 'Output', battery: 'Battery', bms: 'BMS', pv: 'Solar', pv1: 'Solar', pv2: 'Solar', charge: 'Battery', float: 'Battery', inverter: 'Inverter stage'};
  for (const [k, m] of Object.entries(meta)) {
    if (m.group === 'setting' || (m.relay && r?.[k] == null)) continue; // relay: only a Bluetooth relay reads it
    const g = m.group === 'energy' ? 'Energy counters' : m.kind === 'temperature' || k.startsWith('fan_') ? 'Temperatures and cooling' : NAMES[k.split('_')[0]] || 'Other';
    if (!groups.has(g)) groups.set(g, []);
    groups.get(g).push([m.name, regValue(k, r?.[k])]);
  }
  groups.set('Status', [['Firmware', r?.firmware_version ?? DASH], ['Protocol', r?.protocol_version ?? DASH],
    ['State', stateWord(r?.inverter_state)], ['State code', r?.inverter_state_code ?? DASH], ['Charge stage', words(r?.charge_stage)],
    ['Faults', r?.faults ? r.faults.join(', ') || 'none' : DASH], ['Fault code', r?.fault_code ?? DASH], ['Alarms', r?.alarms ? r.alarms.join(', ') || 'none' : DASH],
    ['Alarm code', r?.alarm_code ?? DASH], ['Reading from', SOURCE_WORDS[r?.source] || r?.source || DASH], ['Time', r?.ts ? fmtTime(r.ts) : DASH]]);
  return h('div', {class: 'kv-groups'}, [...groups].map(([g, rows]) => h('div', {class: 'kv-group'}, h('h3', null, g), kvTable(rows))));
}

const settingsMinutes = (d) => fmt(((d.status?.relay && S.overview?.relay?.settings_every) || d.poll?.slow_every || 900) / 60, 0);
const signalWords = (dbm) => (isNum(dbm) && dbm < 0 ? [`${dbm} dBm`, signalBars(dbm)] : DASH);
function relayTable(y) {
  if (!y?.id) return empty('Not heard from yet.', 'The relay shows up here with its first post.');
  const yes = (ok, a, b) => h('span', {class: ok ? 'ok-text' : 'crit-text'}, ok ? a : b);
  return kvTable([['Reporting', [yes(y.online, 'yes', 'no'), ` · last heard ${fmtAgo(y.seen_age)}`]],
    ['Inverter\'s Bluetooth', [yes(y.inverter, 'linked', 'not linked'), y.ble_name ? ` · ${y.ble_name}` : '']],
    ['Bluetooth signal', signalWords(y.ble_rssi)], ['Wi-Fi signal', signalWords(y.wifi_rssi)],
    ['Reads', `everything every ${fmt(y.interval, 0)} s${isNum(y.cycle_ms) ? `, in ${fmt(y.cycle_ms / 1000, 1)} s` : ''}`],
    ['Readings', `${fmt(y.readings, 0)}${y.late ? ` · ${fmt(y.late, 0)} delivered late` : ''}`],
    ['Waiting in its flash', fmt(y.queued, 0)],
    ['Lost, queue full', y.lost ? h('b', {class: 'warn-text'}, fmt(y.lost, 0)) : fmt(y.lost, 0)],
    ['Reads without answer', fmt(y.missed, 0)],
    ['Running for', isNum(y.uptime) ? `${fmtHours(y.uptime)} (${y.reset || 'unknown'})` : DASH],
    ['Firmware', y.fw || DASH], ['Relay ID', h('code', {class: 'wrap'}, y.id)]]);
}

function inverterView(main) {
  const d = dev();
  if (!d) return noDevices(main);
  const id = enc(d.id);
  const identity = h('div'), stick = h('div'), relay = h('div'), settings = h('div'), history = h('div'), all = h('div');
  const ble = isBle(d), cloud = ble ? null : cloudCard(d);
  const readResult = h('div', {class: 'read-result'});
  const READS = [['live', 'Live values'], ['counters', 'Energy counters'], ['settings', 'Settings'], ['all', 'Everything']];
  const readButtons = READS.map(([what, text]) => h('button', {type: 'button', class: 'btn', 'data-what': what, onclick: () => readNow(what)}, text));
  async function readNow(what) {
    for (const b of readButtons) b.disabled = true;
    const btn = readButtons.find((b) => b.dataset.what === what);
    btn.classList.add('is-busy');
    readResult.replaceChildren(h('p', {class: 'muted', role: 'status'}, 'Reading… this can take a few seconds.'));
    try {
      const x = await api(`/devices/${id}/read`, {method: 'POST', body: {what}});
      if (x.reading) S.readings[d.id] = {device_id: d.id, ...x.reading};
      readResult.replaceChildren(h('p', {class: 'ok-text', role: 'status'}, `Read at ${fmtTime(now(), 'timeS')}`));
      draw();
    } catch (e) {
      readResult.replaceChildren(h('p', {class: 'crit-text', role: 'alert'}, e.message));
    } finally {
      for (const b of readButtons) b.disabled = false;
      btn.classList.remove('is-busy');
    }
  }
  main.append(h('div', {class: 'page-head'}, h('h1', null, `Inverter · ${d.name}`)),
    ...(cloud ? [cloud.el] : []),
    h('div', {class: 'two-col'}, card({title: 'Identity'}, identity), card({title: ble ? 'Bluetooth' : 'Wi-Fi stick'}, stick)),
    ...(d.status?.relay ? [card({title: 'Bluetooth relay', sub: 'A board near the inverter that reads it over Bluetooth and holds its readings while wattwatch or the network is away.'}, relay)] : []),
    card({title: 'Read now', sub: 'Ask the inverter for fresh values now. Reads only: wattwatch never writes to the inverter.'}, h('div', {class: 'btn-row'}, readButtons), readResult),
    h('div', {class: 'two-col'},
      card({title: 'Settings', sub: `wattwatch only reads these (every ${settingsMinutes(d)} minutes); change them in the WattSeek app.`}, settings),
      card({title: 'Settings history', sub: 'A new entry is stored only when something changed.'}, history)),
    card({title: 'Every value', sub: 'The latest reading, as decoded from the inverter\'s registers.'}, all));

  function draw() {
    const x = dev() || d, st = x.status || {}, r = S.readings[d.id];
    identity.replaceChildren(kvTable([['Name', x.name], ['Serial number', st.inverter_sn || r?.inverter_serial || DASH],
      ['Firmware', r?.firmware_version ?? DASH], ['Protocol', r?.protocol_version ?? DASH], [ble ? 'Bluetooth address' : 'Stick ID', x.stick_id ? h('code', {class: 'wrap'}, x.stick_id) : DASH],
      ['State', statePill(devState(x))], ['Inverter state', stateWord(r?.inverter_state)], ['Operating mode', r?.operating_mode ?? DASH],
      ['Last reading', r?.ts ? [timeAgo(r.ts), ' · ', SOURCE_WORDS[r.source] || r.source] : DASH], ['First seen', x.first_seen ? fmtTime(x.first_seen) : DASH]]));
    stick.replaceChildren(kvTable([['Connected', st.stick_connected ? h('span', {class: 'ok-text'}, 'yes') : h('span', {class: 'crit-text'}, 'no')],
      st.link_error && ['Problem', h('span', {class: 'crit-text'}, st.link_error)],
      [ble ? 'Signal when it connected' : 'Signal', isNum(st.stick_signal) ? [`${st.stick_signal} dBm`, signalBars(st.stick_signal)] : DASH],
      !ble && ['Upload to the cloud', isNum(st.stick_upload_minutes) ? `every ${st.stick_upload_minutes} min` : DASH],
      ['wattwatch reads', x.poll && !x.poll.interval ? 'none: only the stick\'s own uploads' : x.poll ? `every ${fmt(x.poll.interval, 0)} s (counters ${fmt(x.poll.medium_every / 60, 0)} min, settings ${fmt(x.poll.slow_every / 60, 0)} min)` : DASH],
      ['Reads', `${fmt(st.polls_ok, 0)} ok${st.polls_failed ? ` · ${fmt(st.polls_failed, 0)} failed` : ''}`],
      ['Requests', `${fmt(st.requests, 0)}${st.request_errors ? ` · ${fmt(st.request_errors, 0)} without answer` : ''}`],
      ble ? ['Connections made', fmt(st.connects, 0)] : ['Answers kept local', fmt(st.kept_local, 0)]]));
    if (st.relay) relay.replaceChildren(relayTable(st.relay));
    const rawSettings = Object.entries(r?.settings_raw || {});
    const order = settingKeys();
    settings.replaceChildren(...(r && order.some((k) => r[k] != null) ? [kvTable(order.map((k) => [settingName(k), settingValue(k, r[k])])),
      rawSettings.length ? h('details', {class: 'more'}, h('summary', null, `Other settings registers (${rawSettings.length}, not named yet)`),
        kvTable(rawSettings.map(([k, v]) => [k, `${v} (0x${v.toString(16).toUpperCase().padStart(4, '0')})`]))) : null].filter(Boolean)
      : [empty('Not read yet.', `Settings are read every ${settingsMinutes(x)} minutes.`)]));
    all.replaceChildren(r ? valueGroups(r) : empty('No reading yet.'));
  }
  async function loadHistory() {
    try {
      const cfg = await api(`/devices/${id}/config?limit=50`, {quiet: true});
      const rows = cfg.history || [];
      history.replaceChildren(rows.length ? h('ul', {class: 'history-list'}, rows.map((x, i) => {
        const older = rows[i + 1]?.data;
        const changes = older ? Object.keys(x.data).filter((k) => k in older && older[k] !== x.data[k])
          .map((k) => `${settingName(k)}: ${settingValue(k, older[k])} → ${settingValue(k, x.data[k])}`) : null;
        return h('li', null, h('b', null, older ? 'Changed' : 'First read'), ' ', timeAgo(x.ts), h('span', {class: 'muted'}, ` · ${fmtTime(x.ts)}`),
          changes?.length ? h('ul', {class: 'changes'}, changes.map((c) => h('li', null, c))) : null);
      })) : empty('No settings stored yet.'));
    } catch (e) { history.replaceChildren(empty(e.status === 404 ? 'Settings history needs [storage].' : 'Could not load the settings history.')); }
  }
  const ready = S.registers ? Promise.resolve() : api('/registers', {quiet: true}).then((m) => { S.registers = m; }).catch(() => {});
  ready.then(() => { draw(); loadHistory(); });
  draw();
  const t = cloud ? setInterval(cloud.refresh, 10000) : 0;
  let pending = 0;
  return {
    reading(r) { if (r.device_id === d.id) { clearTimeout(pending); pending = setTimeout(draw, 300); } },
    status: draw, devices: draw,
    event(e) { if (e.device_id === d.id && e.kind === 'settings') loadHistory(); },
    destroy() { clearInterval(t); clearTimeout(pending); },
  };
}

/* ----------------------------------------------------------------------------- export */

function exportView(main) {
  const st = {device: S.device || '', table: 'samples', format: 'csv', range: '24', utc: false, from: now() - 86400, to: now()};
  const link = h('a', {class: 'btn btn-primary', download: ''}, icon('download'), 'Download');
  const urlBox = h('code', {class: 'url'});
  const problem = h('p', {class: 'crit-text', role: 'alert'});
  const fromIn = momentInput('From', st.from), toIn = momentInput('To', st.to);
  const customBox = h('div', {class: 'custom-range', hidden: true}, fromIn, toIn);
  const sel = (idv, opts, value, onchange) => h('select', {id: idv, value, onchange}, opts.map(([v, t]) => h('option', {value: v}, t)));
  const FORMATS = {csv: 'CSV for spreadsheets; one column per value', jsonl: 'JSON Lines: one object per line, good for scripts', json: 'One JSON array', influx: 'InfluxDB line protocol, ready to import (readings only)'};
  const TABLES = {samples: 'Every reading', events: 'Events', daily: 'Per-day energy and extremes (one inverter)', settings: 'The inverter\'s settings, one row per change (one inverter)'};
  const fmtHelp = h('p', {class: 'muted small'}), tableHelp = h('p', {class: 'muted small'});
  function update() {
    const q = new URLSearchParams({format: st.format, table: st.table});
    if (st.device) q.set('device', st.device);
    if (st.range === 'custom') { q.set('from', Math.floor(st.from)); q.set('to', Math.ceil(st.to)); } else if (st.range === 'all') q.set('from', 0);
    else q.set('hours', st.range);
    if (st.utc) q.set('utc', 1);
    const url = withToken(`${API}/export?${q}`);
    let err = '';
    if ((st.table === 'daily' || st.table === 'settings') && !st.device) err = 'This table needs one inverter.';
    if (st.format === 'influx' && st.table !== 'samples') err = 'InfluxDB line protocol is for readings only.';
    if (st.range === 'custom' && !(st.to > st.from)) err = isNum(st.from) && isNum(st.to) ? 'The end must be after the start.' : 'Enter dates and 24-hour times, such as 17:30.';
    problem.textContent = err;
    if (err) link.setAttribute('aria-disabled', 'true'); else link.removeAttribute('aria-disabled');
    link.classList.toggle('is-disabled', !!err);
    if (err) link.removeAttribute('href'); else link.href = demo ? '#/export' : url; // the demo builds the file in the browser
    urlBox.textContent = demo ? `http://localhost:8080/api/v1/export?${q}` : location.origin + url.replace(/token=[^&]+/, 'token=…');
    fmtHelp.textContent = FORMATS[st.format];
    tableHelp.textContent = TABLES[st.table];
  }
  const devSel = sel('x-dev', [['', 'All inverters'], ...S.devices.map((x) => [x.id, x.name])], st.device, (e) => { st.device = e.target.value; update(); });
  const form = h('form', {class: 'form-grid', onsubmit: (e) => e.preventDefault()},
    h('label', {for: 'x-dev'}, 'Inverter', devSel),
    h('div', null, h('label', {for: 'x-table'}, 'Data', sel('x-table', Object.keys(TABLES).map((k) => [k, humanize(k)]), st.table, (e) => { st.table = e.target.value; update(); })), tableHelp),
    h('div', null, h('label', {for: 'x-format'}, 'Format', sel('x-format', [['csv', 'CSV'], ['jsonl', 'JSON Lines'], ['json', 'JSON'], ['influx', 'InfluxDB line protocol']], st.format, (e) => { st.format = e.target.value; update(); })), fmtHelp),
    h('div', {class: 'full'}, h('span', {class: 'label'}, 'Period'),
      segmented('xrange', [['1', '1 h'], ['24', '24 h'], ['168', '7 d'], ['720', '30 d'], ['all', 'All'], ['custom', 'Custom']], st.range, (v) => { st.range = v; customBox.hidden = v !== 'custom'; update(); }, 'Period'),
      customBox),
    h('label', {class: 'check full'}, h('input', {type: 'checkbox', onchange: (e) => { st.utc = e.target.checked; update(); }}), 'Timestamps in UTC (otherwise the server\'s local time)'),
    h('div', {class: 'full btn-row'}, link), problem,
    h('div', {class: 'full'}, h('span', {class: 'label'}, 'Same export from a script'), urlBox));
  customBox.addEventListener('change', () => { st.from = fromIn.ts; st.to = toIn.ts; update(); });
  link.addEventListener('click', (e) => {
    if (link.classList.contains('is-disabled') || demo) e.preventDefault();
    if (demo && !link.classList.contains('is-disabled')) demo.download(st);
  });
  const stats = h('div', null, h('p', {class: 'muted'}, 'Loading'));
  main.append(h('div', {class: 'page-head'}, h('h1', null, 'Export')),
    h('div', {class: 'two-col wide-left'}, card({title: 'Download data', sub: 'Exports stream straight from the database, so large ranges work. A copy of the whole database is available from the command line (wattwatch db backup).'}, form),
      card({title: 'Database'}, stats)));
  update();
  api('/stats', {quiet: true}).then((s) => stats.replaceChildren(storageTable(s)))
    .catch((e) => stats.replaceChildren(empty(e.status === 404 ? 'Storage is off ([storage] enabled = false).' : 'Could not load the database figures.')));
  return {};
}


/* ----------------------------------------------------------------------------- system */

function storageTable(s) {
  return kvTable([['Size', fmtBytes(s.size_bytes)], ['Readings', fmt(s.samples, 0)], ['Hourly summaries', fmt(s.rollup_hourly, 0)], ['Events', fmt(s.events, 0)],
    ['Settings snapshots', fmt(s.config_history, 0)], ['Inverters', fmt(s.devices, 0)], ['First reading', fmtTime(s.first_sample)], ['Last reading', fmtTime(s.last_sample)],
    ['Schema version', s.schema], ['File', h('code', {class: 'wrap'}, s.path)]]);
}

function systemView(main) {
  const o = S.overview || {};
  const access = h('div'), storage = h('div', null, h('p', {class: 'muted'}, 'Loading')), sinks = h('div'), rulesBox = h('div');
  function drawSinks() {
    const entries = Object.entries(S.overview?.sinks || {});
    sinks.replaceChildren(entries.length ? h('ul', {class: 'toggles'}, entries.map(([name, x]) => {
      const id = `sink-${name}`;
      const input = h('input', {type: 'checkbox', role: 'switch', id, checked: !!x.enabled});
      input.addEventListener('change', async () => {
        input.disabled = true;
        try {
          await api(`/sinks/${enc(name)}`, {method: 'PUT', body: {enabled: input.checked}});
          x.enabled = input.checked;
          toast(`${humanize(name)} ${input.checked ? 'switched on' : 'switched off'}.`, 'ok');
        } catch { input.checked = !input.checked; } finally { input.disabled = false; }
      });
      const facts = [x.broker || x.url, x.state, isNum(x.published) && `${fmt(x.published, 0)} published`, isNum(x.written) && `${fmt(x.written, 0)} written`,
        x.buffered ? `${fmt(x.buffered, 0)} waiting` : null, x.error && `error: ${x.error}`].filter(Boolean).join(' · ');
      return h('li', null, h('div', null, h('label', {for: id, class: 'toggle-name'}, name === 'mqtt' ? 'MQTT (Home Assistant)' : name === 'influxdb' ? 'InfluxDB' : humanize(name)),
        facts ? h('p', {class: 'muted small'}, facts) : null), h('span', {class: 'switch'}, input, h('span', {class: 'switch-ui', 'aria-hidden': 'true'})));
    })) : empty('No outputs configured.', 'Enable [mqtt] (Home Assistant discovery) or [influxdb] in the config file; they show up here to switch on and off.'));
  }
  function drawRules() {
    const rules = S.overview?.rules || [];
    rulesBox.replaceChildren(rules.length ? h('div', {class: 'table-wrap'}, gridTable('grid', ['Rule', 'Condition', 'For', 'Repeat', 'Severity', 'Active on'],
      rules.map((r) => h('tr', {class: r.active?.length ? 'is-up' : ''}, h('th', {scope: 'row'}, r.name, r.builtin ? h('span', {class: 'muted small'}, ' · built in') : null),
        h('td', null, h('code', null, r.when)), h('td', null, r.for), h('td', null, r.repeat === '0' ? DASH : r.repeat),
        h('td', null, chip(r.severity, r.severity === 'critical' ? 'chip-crit' : r.severity === 'warning' ? 'chip-warn' : '')),
        h('td', null, r.active?.length ? h('span', {class: 'chips'}, r.active.map((x) => chip(devName(x), 'chip-crit'))) : h('span', {class: 'muted'}, 'not active')))))) : empty('No alert rules.'));
  }
  const yes = (v) => (v ? h('span', {class: 'ok-text'}, 'on') : h('span', {class: 'muted'}, 'off'));
  function drawAccess() {
    const a = S.auth || {};
    const input = h('input', {type: 'password', id: 'token', autocomplete: 'off', spellcheck: 'false', placeholder: token ? 'A token is saved in this browser' : 'Paste the web token'});
    const save = async (e) => {
      e.preventDefault();
      if (demo) return toast(DEMO_MSG, 'warn');
      token = input.value.trim();
      store.set('token', token || null);
      try { S.auth = await api('/auth', {quiet: true}); } catch { /* shown below */ }
      toast(token ? (S.auth?.changes_allowed ? 'Token saved. Changes are allowed.' : 'Token saved, but the server did not accept it.') : 'Token removed.', S.auth?.changes_allowed || !token ? 'ok' : 'error');
      if (S.auth?.auth === 'all') connectStream();
      drawAccess();
    };
    access.replaceChildren(kvTable([['Protection', {none: 'Open: no token needed', changes: 'Token needed for changes', all: 'Token needed for everything'}[a.auth] || DASH],
      ['Token on the server', a.token_set ? 'set' : 'not set'], ['Changes from this browser', a.changes_allowed ? h('span', {class: 'ok-text'}, 'allowed') : h('span', {class: 'warn-text'}, 'not allowed')]]),
    h('form', {class: 'inline-form', onsubmit: save}, h('label', {for: 'token'}, 'Access token'), input, h('button', {type: 'submit', class: 'btn'}, 'Save'),
      token ? h('button', {type: 'button', class: 'btn btn-quiet', onclick: (e) => { input.value = ''; save(e); }}, 'Forget') : null),
    h('p', {class: 'muted small'}, 'The token is kept in this browser only (local storage) and sent with change requests. The only change this dashboard can make is the cloud relay mode; nothing here can change the inverter.'));
  }
  const srv = o.server || {}, poll = o.poll || {}, st = o.storage || {}, al = o.alerts || {};
  const theme = segmented('theme-pick', [['auto', 'Match system'], ['light', 'Light'], ['dark', 'Dark']], root.dataset.theme || 'auto', setTheme, 'Theme');
  main.append(h('div', {class: 'page-head'}, h('h1', null, 'System')),
    h('div', {class: 'two-col'},
      card({title: 'wattwatch'}, kvTable([['Version', o.version], ['Running since', o.started ? [fmtTime(o.started), ' (', timeAgo(o.started), ')'] : DASH],
        ['Stick server', srv.enabled === false ? 'off: every inverter is read over Bluetooth' : srv.listen ? `${srv.listen}${srv.tls ? ', TLS' : ', no TLS'}` : DASH], srv.enabled !== false && ['Allowed sticks', srv.allow_from?.length ? srv.allow_from.join(', ') : 'any address'],
        srv.enabled !== false && ['Sticks connected', fmt(srv.sticks?.length, 0)], srv.enabled !== false && ['Cloud relay (config)', `${CLOUD_NAMES[o.cloud?.mode] || o.cloud?.mode || DASH}${o.cloud?.host ? ' · ' + o.cloud.host : ''}`],
        ['Reads', poll.interval ? `every ${fmt(poll.interval, 0)} s; counters every ${fmt(poll.medium_every / 60, 0)} min; settings every ${fmt(poll.slow_every / 60, 0)} min` : 'only the stick\'s own uploads'],

        ['Bluetooth relay', o.relay?.enabled ? `for ${o.relay.device}; everything every ${fmt(o.relay.interval, 0)} s, settings every ${fmt(o.relay.settings_every / 60, 0)} min` : 'not set up']])),
      card({title: 'Appearance'}, theme)),
    h('div', {class: 'two-col'},
      card({title: 'Database', sub: st.enabled ? `Readings kept ${st.retention_days ? `${fmt(st.retention_days, 0)} days` : 'forever'}; hourly summaries always. ${st.sample_interval ? `At most one reading every ${fmt(st.sample_interval, 0)} s.` : 'Every reading is stored.'}` : null}, storage),
      card({title: 'Outputs', sub: 'Switch a configured output on or off without a restart. The database always keeps recording.'}, sinks,
        kvTable([['Prometheus', h('a', {href: 'metrics'}, '/metrics')], ['Health', h('a', {href: 'healthz'}, '/healthz')]]))),
    card({title: 'Alert rules', sub: 'Built-in rules plus [[alerts.rules]] from the config file. A rule is active while its condition holds.'}, rulesBox),
    card({title: 'Alerts', sub: 'Sent once when a problem starts and once when it clears.'}, kvTable([['Telegram', yes(al.telegram)], ['Webhook', yes(al.webhook)], ['ntfy', yes(al.ntfy)],
      ['Alerts on', al.on?.length ? h('span', {class: 'chips'}, al.on.map((k) => chip(humanize(k)))) : 'none'],
      ['Stick offline', isNum(al.stick_offline_minutes) ? `after ${fmt(al.stick_offline_minutes, 0)} min` : DASH], ['Cloud relay down', isNum(al.cloud_down_minutes) ? `after ${fmt(al.cloud_down_minutes, 0)} min` : DASH],
      ['No fresh readings', isNum(al.stale_minutes) ? `after ${fmt(al.stale_minutes, 0)} min` : DASH],
      ...(o.relay?.enabled ? [['Relay not reading', isNum(al.relay_offline_minutes) ? `after ${fmt(al.relay_offline_minutes, 0)} min` : DASH]] : [])])),
    card({title: 'Access'}, access));
  drawAccess(); drawSinks(); drawRules();
  let lastSys = JSON.stringify([S.overview?.sinks, S.overview?.rules]);
  if (st.enabled) api('/stats', {quiet: true}).then((s2) => storage.replaceChildren(storageTable(s2))).catch(() => storage.replaceChildren(empty('Could not load the database figures.')));
  else storage.replaceChildren(empty('Storage is off.', 'Set [storage] enabled = true to keep history, energy and events.'));
  // redraw only when something changed, so a focused switch keeps its focus
  return {devices() { const n = JSON.stringify([S.overview?.sinks, S.overview?.rules]); if (n !== lastSys) { lastSys = n; drawSinks(); drawRules(); } }};
}

/* =========================================================================== router */

/* =========================================================================== router */

const VIEWS = {overview: ['Overview', overviewView], energy: ['Energy', energyView], events: ['Events', eventsView], inverter: ['Inverter', inverterView], export: ['Export', exportView], system: ['System', systemView]};

function setTheme(mode) {
  if (mode === 'light' || mode === 'dark') root.dataset.theme = mode; else delete root.dataset.theme;
  store.set('theme', mode === 'auto' ? null : mode);
  updateThemeButton();
  redrawAll();
}
function updateThemeButton() {
  const dark = root.dataset.theme ? root.dataset.theme === 'dark' : darkQuery.matches;
  const b = $('#theme');
  b.innerHTML = dark ? ICON.sun : ICON.moon;
  b.setAttribute('aria-label', dark ? 'Switch to light theme' : 'Switch to dark theme');
  b.title = b.getAttribute('aria-label');
}

function fillDevicePicker() {
  const sel = $('#device');
  const ids = S.devices.map((d) => d.id).join();
  if (sel.dataset.ids !== ids) {
    sel.replaceChildren(...S.devices.map((d) => h('option', {value: d.id}, d.name)));
    sel.dataset.ids = ids;
  }
  sel.closest('label').hidden = S.devices.length < 2;
  if (S.device) sel.value = S.device;
}

function route() {
  const m = location.hash.match(/^#\/([\w-]+)(?:\/([^/?#]+))?/);
  const name = m && VIEWS[m[1]] ? m[1] : 'overview';
  let id = m?.[2] ? decodeURIComponent(m[2]) : S.device || store.get('device');
  if (!S.devices.some((d) => d.id === id)) id = S.devices[0]?.id || null;
  const changed = id !== S.device || name !== route.current;
  S.device = id;
  if (id) store.set('device', id);
  fillDevicePicker();
  for (const a of document.querySelectorAll('.tabs a')) {
    a.href = `#/${a.dataset.view}${id ? '/' + encodeURIComponent(id) : ''}`;
    if (a.dataset.view === name) a.setAttribute('aria-current', 'page'); else a.removeAttribute('aria-current');
  }
  if (!changed && view) return;
  route.current = name;
  view?.destroy?.();
  for (const p of [...plots]) p.destroy();
  setCursor(null, null);
  const main = $('#main');
  main.replaceChildren();
  if (name !== route.shown) window.scrollTo(0, 0);
  route.shown = name;
  const [title, fn] = VIEWS[name];
  document.title = `${title}${dev() ? ' · ' + dev().name : ''} · wattwatch`;
  try { view = fn(main) || {}; } catch (e) {
    console.error(e);
    view = {};
    main.replaceChildren(card({title: 'Something went wrong'}, empty('This page failed to draw.', String(e.message || e))));
  }
}

function tickAll() {
  view?.tick?.();
  for (const el of document.querySelectorAll('time.rel')) {
    const t = fmtAgo(now() - Number(el.dataset.ts));
    if (el.textContent !== t) el.textContent = t;
  }
}

async function refresh() {
  try {
    await loadOverview();
    view?.devices?.();
  } catch { /* stream state shows the problem */ }
}

function tokenGate(err) {
  $('#main').replaceChildren(card({title: err.status === 401 ? 'Access token needed' : 'wattwatch is not reachable'},
    err.status === 401 ? h('form', {class: 'inline-form', onsubmit: (e) => {
      e.preventDefault();
      token = $('#gate-token').value.trim();
      store.set('token', token);
      start();
    }}, h('label', {for: 'gate-token'}, 'Token'), h('input', {type: 'password', id: 'gate-token', autocomplete: 'off', required: true}), h('button', {type: 'submit', class: 'btn btn-primary'}, 'Open'))
      : h('div', null, h('p', null, err.message), h('button', {type: 'button', class: 'btn', onclick: start}, 'Try again'))));
}

let started = false;
async function start() {
  try {
    S.auth = await api('/auth', {quiet: true}).catch(() => null);
    await loadOverview();
  } catch (e) {
    setLive('offline');
    return tokenGate(e);
  }
  connectStream();
  route();
  if (started) return;
  started = true;
  window.addEventListener('hashchange', route);
  setInterval(tickAll, 1000);
  setInterval(refresh, 15000);
}

document.addEventListener('DOMContentLoaded', () => {
  watchSelects();
  if (demo) $('#main').before(demo.banner());
  updateThemeButton();
  darkQuery.addEventListener('change', updateThemeButton);
  $('#theme').addEventListener('click', () => setTheme((root.dataset.theme ? root.dataset.theme === 'dark' : darkQuery.matches) ? 'light' : 'dark'));
  $('#device').addEventListener('change', (e) => { location.hash = `#/${route.current || 'overview'}/${encodeURIComponent(e.target.value)}`; });
  // focus the page content after choosing a section, for keyboard and screen reader users
  for (const a of document.querySelectorAll('.tabs a')) a.addEventListener('click', () => requestAnimationFrame(() => $('#main').focus({preventScroll: true})));
  start();
});
})();

