/* KI-Heizung Simulator – Web-Oberfläche.
 *
 * Reines JS ohne Build-Schritt. Spricht die HTTP-API des Simulators (sim/SCHNITTSTELLE.md):
 *   GET  /api/info | /api/state | /api/history?hours= | /api/plan | /api/kpi | /api/compare
 *   WS   /api/ws  (Snapshot je Schritt)
 *   POST /api/control | /api/event | /api/compare
 * Fehlende Felder werden als "–" angezeigt, damit die Seite mit jedem Ausbaustand läuft.
 * API auf anderem Host: index.html?api=http://host:8090
 */
'use strict';

const API = (new URLSearchParams(location.search).get('api') || (location.protocol.startsWith('http') ? '' : 'http://localhost:8090')).replace(/\/$/, '');
const SPEEDS = [1, 10, 60, 360, 0]; // 0 = so schnell wie möglich
const MAX_POINTS = 6000;

// ------------------------------------------------------------------ Helfer
const $ = (id) => document.getElementById(id);
function h(tag, attrs, ...kids) {
  const el = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs || {})) {
    if (v == null || v === false) continue;
    if (k === 'class') el.className = v;
    else if (k === 'style') el.setAttribute('style', v);
    else if (k.startsWith('on')) el.addEventListener(k.slice(2), v);
    else el.setAttribute(k, v === true ? '' : v);
  }
  for (const kid of kids.flat()) if (kid != null && kid !== false) el.append(kid instanceof Node ? kid : String(kid));
  return el;
}
const isNum = (v) => typeof v === 'number' && Number.isFinite(v);
function fmt(v, digits = 1, unit = '') {
  if (!isNum(v)) return '–';
  return v.toLocaleString('de-DE', { minimumFractionDigits: digits, maximumFractionDigits: digits }) + (unit ? ' ' + unit : '');
}
const get = (obj, path) => path.split('.').reduce((o, k) => (o == null ? undefined : o[k]), obj);
function tempColor(t) {
  if (!isNum(t)) return '#3a414b';
  const k = Math.max(0, Math.min(1, (t - 30) / 40));
  const a = [124, 183, 232], b = [242, 140, 75];
  return 'rgb(' + a.map((v, i) => Math.round(v + (b[i] - v) * k)).join(',') + ')';
}
function simDate(s) { const d = s ? new Date(s) : null; return d && !isNaN(d) ? d : null; }
// Zeiten immer in der Zeitzone der Simulation anzeigen, nicht in der des Browsers
let TZ = 'Europe/Berlin';
const FMT = {
  full: { weekday: 'short', day: '2-digit', month: '2-digit', hour: '2-digit', minute: '2-digit' },
  short: { weekday: 'short', hour: '2-digit', minute: '2-digit' },
  time: { hour: '2-digit', minute: '2-digit' },
  day: { day: '2-digit', month: '2-digit' },
};
function fmtSim(s, style = 'full') {
  const d = simDate(s);
  if (!d) return '–';
  return d.toLocaleString('de-DE', { ...FMT[style === true ? 'full' : style === false ? 'time' : style], timeZone: TZ });
}

async function api(path, body) {
  const res = await fetch(API + path, body === undefined ? {} : {
    method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body),
  });
  if (!res.ok) throw new Error(`${path}: HTTP ${res.status} ${await res.text().catch(() => '')}`.trim());
  const type = res.headers.get('content-type') || '';
  return type.includes('json') ? res.json() : null;
}

// ------------------------------------------------------------------ Zustand
const state = { info: null, snap: null, prev: null, plan: null, tab: 'temp', hours: 48, hist: { t: [], s: {} } };

// Zeitreihen: Schlüssel = Name in /api/history (series), get = Wert aus einem Snapshot
const SERIES = {
  outdoor: { label: 'Außen', unit: '°C', color: '#9aa4b1', get: (s) => s.outdoor },
  buffer_top: { label: 'Puffer 1 oben', unit: '°C', color: '#f28c4b', get: (s) => get(s, 'buffer.0.0') },
  buffer_mid: { label: 'Puffer 2 mitte', unit: '°C', color: '#c98fd6', get: (s) => get(s, 'buffer.1.1') },
  buffer_bottom: { label: 'Puffer 3 unten', unit: '°C', color: '#5aa9ff', get: (s) => get(s, 'buffer.2.2') },
  dhw_top: { label: 'WW oben', unit: '°C', color: '#4cc38a', get: (s) => get(s, 'dhw.top') },
  dhw_bottom: { label: 'WW unten', unit: '°C', color: '#2e8a5e', get: (s) => get(s, 'dhw.bottom') },
  wp_p_el: { label: 'WP elektrisch', unit: 'kW', color: '#5aa9ff', get: (s) => sum(s.heatpumps, 'p_el') },
  wp_p_th: { label: 'WP thermisch', unit: 'kW', color: '#f28c4b', get: (s) => sum(s.heatpumps, 'p_th') },
  wood_p_th: { label: 'Holz thermisch', unit: 'kW', color: '#d9534f', get: (s) => get(s, 'wood.p_th') },
  rod_kw: { label: 'Heizstab', unit: 'kW', color: '#ff7b7b', get: (s) => (get(s, 'dhw.rod') ? 2 : 0) },
  pv_kw: { label: 'PV', unit: 'kW', color: '#f2c14b', get: (s) => get(s, 'pv.p') },
  house_kw: { label: 'Haus', unit: 'kW', color: '#c9d1db', get: (s) => s.house_kw },
  grid_kw: { label: 'Netz', unit: 'kW', color: '#b48cff', get: (s) => s.grid_kw },
  battery_soc: { label: 'Batterie', unit: '%', color: '#4cc38a', get: (s) => get(s, 'battery.soc') },
  price_ct: { label: 'Preis', unit: 'ct/kWh', color: '#9aa4b1', get: (s) => s.price_ct },
  cop: { label: 'COP', unit: '', color: '#7fe0ad', get: (s) => { const e = sum(s.heatpumps, 'p_el'), t = sum(s.heatpumps, 'p_th'); return e > 0.2 ? t / e : null; } },
  room_1: { label: 'Raum HK 1', unit: '°C', color: '#f28c4b', get: (s) => get(s, 'circuits.0.rooms.0.t') },
  room_2: { label: 'Raum HK 2', unit: '°C', color: '#5aa9ff', get: (s) => get(s, 'circuits.1.rooms.0.t') },
  room_3: { label: 'Raum HK 3', unit: '°C', color: '#4cc38a', get: (s) => get(s, 'circuits.2.rooms.0.t') },
  flow_1: { label: 'Vorlauf HK 1', unit: '°C', color: '#e8a06e', get: (s) => get(s, 'circuits.0.flow') },
  flow_2: { label: 'Vorlauf HK 2', unit: '°C', color: '#8cc4ff', get: (s) => get(s, 'circuits.1.flow') },
  flow_3: { label: 'Vorlauf HK 3', unit: '°C', color: '#9fe0bf', get: (s) => get(s, 'circuits.2.flow') },
};
// Sperren/Störungen als Liste: Simulator liefert locks als Objekt {holz, uebertemperatur, sensoren_ok, ich_heize_an}
// plus faults[] und server_online; ältere Formate als Liste.
const LOCK_NAMES = { holz: 'Holz-Sperre', uebertemperatur: 'Übertemperatur', ich_heize_an: '„Ich heize an“' };
function activeLocks(sf) {
  if (!sf) return [];
  const out = [];
  const l = sf.locks;
  if (Array.isArray(l)) out.push(...l.map(String));
  else if (l && typeof l === 'object') {
    for (const [k, v] of Object.entries(l)) {
      if (k === 'sensoren_ok') { if (v === false) out.push('Sensorfehler'); }
      else if (v === true) out.push(LOCK_NAMES[k] || k);
    }
  }
  if (Array.isArray(sf.faults)) out.push(...sf.faults.map((f) => (typeof f === 'string' ? f : f.text || f.type || JSON.stringify(f))));
  if (sf.server_online === false) out.push('KI-Server offline');
  return out;
}
function hpName(hp, i) {
  const id = hp.id ?? i + 1;
  return typeof id === 'string' && /^wp\d+$/i.test(id) ? id.toUpperCase().replace('WP', 'WP ') : `WP ${id}`;
}
function sum(arr, key) {
  if (!Array.isArray(arr)) return null;
  const vals = arr.map((x) => x && x[key]).filter(isNum);
  return vals.length ? vals.reduce((a, b) => a + b, 0) : null;
}

const TABS = [
  { id: 'temp', name: 'Temperaturen', keys: ['buffer_top', 'buffer_mid', 'buffer_bottom', 'dhw_top', 'dhw_bottom', 'outdoor'],
    plan: [{ field: 'buffer_target', label: 'Puffer-Ziel (Plan)', unit: '°C', color: '#f28c4b' }] },
  { id: 'power', name: 'Leistungen', keys: ['wp_p_th', 'wp_p_el', 'wood_p_th', 'rod_kw', 'pv_kw', 'house_kw', 'grid_kw'] },
  { id: 'plan', name: 'Preis & Plan', keys: ['price_ct', 'wp_p_th'],
    plan: [{ field: 'price_ct', into: 'price_ct' }, { field: 'wp_power_kw', label: 'WP geplant', unit: 'kW', color: '#8cc4ff' }] },
  { id: 'rooms', name: 'Räume', keys: ['room_1', 'room_2', 'room_3', 'flow_1', 'flow_2', 'flow_3'] },
  { id: 'eff', name: 'COP & Akku', keys: ['cop', 'battery_soc'] },
];

// ------------------------------------------------------------------ Protokoll
const logEntries = [];
function log(text, level = '', simTime) {
  logEntries.unshift({ t: simTime || (state.snap && state.snap.sim_time), text, level });
  if (logEntries.length > 200) logEntries.pop();
  const list = $('log');
  list.replaceChildren(...logEntries.map((e) => h('li', { class: e.level },
    h('span', { class: 't num' }, fmtSim(e.t, 'short')), h('span', {}, e.text))));
}

function diffForLog(prev, s) {
  if (!prev) return;
  const mode = get(s, 'safety.mode'), pmode = get(prev, 'safety.mode');
  if (mode && mode !== pmode) log(`Betriebsart: ${pmode || '–'} → ${mode}`, mode === 'ki' ? '' : 'warn');
  const locks = activeLocks(s.safety).join(', '), plocks = activeLocks(prev.safety).join(', ');
  if (locks !== plocks) log(locks ? `Sperre aktiv: ${locks}` : 'Alle Sperren aufgehoben', locks ? 'warn' : '');
  if (get(s, 'safety.plan_valid') !== get(prev, 'safety.plan_valid') && get(s, 'safety.plan_valid') != null)
    log(get(s, 'safety.plan_valid') ? 'KI-Plan gültig' : 'Kein gültiger KI-Plan → Fallback', get(s, 'safety.plan_valid') ? '' : 'warn');
  (s.heatpumps || []).forEach((hp, i) => {
    const p = (prev.heatpumps || [])[i];
    if (p && hp.on !== p.on) log(`${hpName(hp, i)} ${hp.on ? 'an' : 'aus'}${hp.on && hp.mode ? ' (' + hp.mode + ')' : ''}`);
    else if (p && hp.on && hp.mode !== p.mode) log(`${hpName(hp, i)} wechselt auf ${hp.mode}`);
  });
  if (get(s, 'dhw.shower') && !get(prev, 'dhw.shower')) log('Dusche läuft');
  if (get(s, 'dhw.rod') !== get(prev, 'dhw.rod')) log(`Heizstab ${get(s, 'dhw.rod') ? 'an' : 'aus'}`);
  const wood = get(s, 'wood.status');
  if (wood && wood !== get(prev, 'wood.status')) log(`Fröling S9: ${wood}`);
  if (s.scenario && s.scenario !== prev.scenario) log(`Szenario: ${s.scenario}`);
  if (s.controller && s.controller !== prev.controller) log(`Regler: ${s.controller === 'ki' ? 'KI-Server' : 'Fallback'}`);
  // Meldungen, die der Simulator selbst liefert
  for (const e of s.log || []) if (!logEntries.some((x) => x.t === e.t && x.text === e.text)) log(e.text, { warn: 'warn', error: 'bad' }[e.level] || '', e.t);
}

// ------------------------------------------------------------------ Rendern
function render(s) {
  state.prev = state.snap;
  state.snap = s;
  diffForLog(state.prev, s);

  $('simTime').textContent = fmtSim(s.sim_time);
  const run = $('btnRun');
  run.textContent = s.running ? 'Pause' : 'Start';
  run.classList.toggle('primary', true);
  for (const b of $('speeds').children) b.setAttribute('aria-pressed', String(Number(b.dataset.speed) === (s.speed ?? -1)));
  // Snapshot nennt das Szenario per id oder per Name
  const scen = (state.info?.scenarios || []).find((x) => x.id === s.scenario || x.name === s.scenario);
  if (scen && $('scenario').value !== scen.id && document.activeElement !== $('scenario')) $('scenario').value = scen.id;
  if (s.controller && document.activeElement !== $('controller')) $('controller').value = s.controller;
  $('subtitle').textContent = `Szenario ${scen ? scen.name : s.scenario || '–'} · Regler ${s.controller === 'fallback' ? 'Fallback' : 'KI-Server'}`
    + (isNum(s.persons_home) ? ` · ${s.persons_home} ${s.persons_home === 1 ? 'Person' : 'Personen'} zu Hause` : '');

  const ob = $('btnObserve');
  ob.textContent = 'Beobachtermodus ' + (s.observe ? 'an' : 'aus');
  ob.setAttribute('aria-pressed', String(!!s.observe));
  ob.classList.toggle('primary', !!s.observe);
  const hh = s.household || {};
  const hb = $('btnHousehold');
  hb.textContent = 'Haushalt-Agent ' + (hh.enabled ? 'an' : 'aus');
  hb.setAttribute('aria-pressed', String(!!hh.enabled));
  hb.classList.toggle('primary', !!hh.enabled);
  $('household').textContent = hh.enabled
    ? (hh.persons || []).map((p) => `${p.name}: ${p.activity}`).join(' · ')
      + ((hh.windows_open || []).length ? ` · Fenster offen: ${hh.windows_open.join(', ')}` : '')
      + ((hh.today || []).length ? ` · Heute: ${hh.today.join('; ')}` : '')
    : '';

  renderSchema(s);
  renderRooms(s);
  renderKpi(s.kpi);
  renderPlanStep(s.plan_step);
  appendHistory(s);
}

function node(title, lines, cls = '') {
  return h('div', { class: 'node ' + cls }, h('b', {}, title), ...lines.map((l) => (l instanceof Node ? l : h('span', {}, l))));
}

function renderSchema(s) {
  const hps = s.heatpumps || [];
  const prod = hps.map((hp, i) => node(`${hpName(hp, i)}${hp.unit ? ' (' + hp.unit + ')' : ''}`, [
    h('span', { class: 'num' + (hp.on ? ' state-on' : '') }, hp.on ? `${fmt(hp.p_el, 1)} kW el · ${fmt(hp.p_th, 1)} th` : 'aus'),
    h('span', { class: 'mut' }, `${hp.mode || '–'} · COP ${fmt(hp.cop, 1)}`),
    h('span', { class: 'mut num' }, `VL ${fmt(hp.flow, 1)} / RL ${fmt(hp.ret, 1)} °C`),
  ], hp.on ? '' : 'off'));
  const w = s.wood || {};
  prod.push(node('Fröling S9', [h('span', {}, w.status || '–'), h('span', { class: 'mut num' }, isNum(w.p_th) && w.p_th > 0 ? fmt(w.p_th, 1, 'kW') : '')], w.p_th > 0 ? '' : 'off'));
  prod.push(node('PV / Akku', [
    h('span', { class: 'num' }, `PV ${fmt(get(s, 'pv.p'), 1, 'kW')}`),
    h('span', { class: 'num' }, `Akku ${fmt(get(s, 'battery.soc'), 0, '%')} · ${fmt(get(s, 'battery.p'), 1, 'kW')}`),
    h('span', { class: 'mut num' }, `Haus ${fmt(s.house_kw, 1)} · Netz ${fmt(s.grid_kw, 1)} kW`),
    h('span', { class: 'mut num' }, `Preis ${fmt(s.price_ct, 0, 'ct')}`),
  ]));
  $('producers').replaceChildren(...prod);

  // Puffer: 3 Fühlerschichten, darunter feines Schichtbild aus buffer_temps_nodes (18 Knoten)
  const buf = s.buffer || [];
  const nodes = Array.isArray(s.buffer_temps_nodes) ? s.buffer_temps_nodes : null;
  const per = nodes ? Math.floor(nodes.length / Math.max(1, buf.length)) : 0;
  const tanks = [h('div', { class: 'pipe', title: 'Vorlauf von den Erzeugern' })];
  buf.forEach((layers, i) => {
    const fine = nodes ? h('div', { class: 'nodes', title: 'Simuliertes Schichtbild' },
      nodes.slice(i * per, (i + 1) * per).map((t) => h('div', { style: `background:${tempColor(t)}` }))) : null;
    tanks.push(h('div', { class: 'tank' },
      h('div', { class: 'body' }, (layers || []).map((t, j) => h('div', {
        class: 'layer num', style: `background:${tempColor(t)}`, title: `Puffer ${i + 1} ${['oben', 'mitte', 'unten'][j] || ''}`,
      }, isNum(t) ? Math.round(t) + '°' : '–')), fine),
      h('span', { class: 'mut small' }, `Puffer ${i + 1}`)));
    tanks.push(h('div', { class: 'pipe' + (i === buf.length - 1 ? ' cold' : '') }));
  });
  $('tanks').replaceChildren(...tanks);

  $('circuits').replaceChildren(...(s.circuits || []).map((c, i) => node(c.name || `Heizkreis ${c.id ?? i + 1}`, [
    h('span', { class: 'num' }, `${fmt(c.flow, 1)} / ${fmt(c.ret, 1)} °C`),
    h('span', { class: 'mut' }, `Pumpe ${c.pump ? 'an' : 'aus'} · Mischer-Soll ${fmt(c.mixer, 1, '°C')}`),
    ...(c.rooms || []).flatMap((r) => [
      h('div', { class: 'row small' }, h('span', {}, r.name || r.id, r.window_open ? ' · Fenster offen' : ''), h('span', { class: 'num' }, `${fmt(r.t, 1)} `, h('span', { class: 'mut' }, `/ ${fmt(r.target, 1)}`))),
      h('div', { class: 'bar', title: `Ventil ${fmt(pct(r.valve), 0, '%')}` }, h('div', { style: `width:${Math.max(0, Math.min(100, pct(r.valve) || 0))}%` })),
    ]),
  ], c.pump ? '' : 'off')));

  const d = s.dhw || {};
  const sf = s.safety || {};
  const locks = activeLocks(sf);
  $('side').replaceChildren(
    node('Warmwasser 800 l', [
      h('span', { class: 'num' }, `oben ${fmt(d.top, 1, '°C')}`),
      h('span', { class: 'num' }, `unten ${fmt(d.bottom, 1, '°C')}`),
      h('span', { class: 'mut' }, `Heizstab ${d.rod ? 'an' : 'aus'}${d.shower ? ' · Dusche läuft' : ''}`),
      h('span', { class: 'mut num' }, isNum(d.draw_kw) && d.draw_kw > 0 ? `Zapfung ${fmt(d.draw_kw, 1, 'kW')}` : ''),
    ]),
    node('Sicherheit', [
      h('span', { style: `color:var(${sf.mode === 'ki' ? '--ok' : sf.mode === 'notkuehlung' ? '--bad' : '--warn'})` }, modeName(sf.mode)),
      h('span', {}, sf.plan_valid ? 'Plan gültig' : 'Kein gültiger Plan'),
      h('span', { class: 'mut' }, locks.length ? 'Sperren: ' + locks.join(', ') : 'Keine Sperre aktiv'),
    ], sf.mode === 'notkuehlung' || locks.length ? 'alarm' : ''),
    node('Außen', [h('span', { class: 'num' }, fmt(s.outdoor, 1, '°C'))]),
  );
  $('safetyLine').textContent = `${modeName(sf.mode)} · ${sf.plan_valid ? 'Plan gültig' : 'kein Plan'}${locks.length ? ' · ' + locks.join(', ') : ''}`;
}
function pct(v) { return isNum(v) ? (v <= 1 ? v * 100 : v) : null; }
function modeName(m) { return { ki: 'KI steuert', fallback: 'Fallback', notkuehlung: 'NOTKÜHLUNG', schatten: 'Schattenmodus', beobachten: 'Beobachtermodus (Regel steuert)' }[m] || m || '–'; }

function renderRooms(s) {
  const rows = [];
  (s.circuits || []).forEach((c, i) => (c.rooms || [{}]).forEach((r) => {
    const rads = r.radiators && r.radiators.length ? r.radiators : [{}];
    rads.forEach((rad, k) => rows.push(h('tr', {},
      h('td', {}, k ? '' : c.name || `HK ${c.id ?? i + 1}`),
      h('td', {}, k ? '' : (r.name || r.id || '–') + (r.window_open ? ' (Fenster offen)' : '')),
      h('td', {}, ({ fussboden: 'Fußboden', heizkoerper: 'Heizkörper' }[rad.type] || rad.type || rad.id || '–') + (isNum(rad.p_nenn) ? ` (${fmt(rad.p_nenn, 1)} kW Nenn)` : '')),
      h('td', { class: 'r num' }, k ? '' : fmt(r.t, 1, '°C')),
      h('td', { class: 'r num' }, k ? '' : fmt(r.target, 1, '°C')),
      h('td', { class: 'r num' }, k ? '' : fmt(pct(r.valve), 0, '%')),
      h('td', { class: 'r num' }, fmt(rad.p_th, 2, 'kW')),
      h('td', { class: 'r num' }, k ? '' : fmt(c.flow, 1, '°C')),
      h('td', { class: 'r num' }, k ? '' : fmt(c.ret, 1, '°C')),
      h('td', { class: 'r num' }, k ? '' : fmt(c.mixer, 1, '°C')),
      h('td', {}, k ? '' : c.pump ? 'an' : 'aus'))));
  }));
  $('rooms').replaceChildren(...rows);
}

const KPI_LABELS = [
  ['strom_kwh', 'Strom', 'kWh', 1], ['kosten_eur', 'Kosten', '€', 2], ['scop', 'SCOP', '', 2], ['waerme_kwh', 'Wärme', 'kWh', 0],
  ['wp_starts', 'WP-Starts', '', 0], ['netz_kwh', 'Netzbezug', 'kWh', 1], ['pv_eigen_kwh', 'PV für Wärme', 'kWh', 1],
  ['einspeisung_kwh', 'Einspeisung', 'kWh', 1], ['heizstab_kwh', 'Heizstab', 'kWh', 1], ['holz_kwh', 'Holz', 'kWh', 0],
  ['komfort_raum_kh', 'Raum zu kalt', 'Kh', 1], ['komfort_ww_min', 'WW zu kalt', 'min', 0], ['kalte_duschen', 'Kalte Duschen', '', 0],
];
// Bei diesen Größen ist weniger besser (für den Vergleich)
const LOWER_IS_BETTER = new Set(['strom_kwh', 'kosten_eur', 'wp_starts', 'netz_kwh', 'heizstab_kwh', 'komfort_raum_kh', 'komfort_ww_min', 'kalte_duschen']);

function renderKpi(k) {
  if (!k) return;
  const tiles = KPI_LABELS.filter(([key]) => k[key] !== undefined).map(([key, name, unit, dig]) =>
    h('div', { class: 'kpi' }, h('div', { class: 'mut small' }, name), h('div', { class: 'v num' }, fmt(k[key], dig, unit))));
  if (k.legionellen_ok !== undefined) tiles.push(h('div', { class: 'kpi' }, h('div', { class: 'mut small' }, 'Legionellenschutz'),
    h('div', { class: 'v', style: `color:var(${k.legionellen_ok ? '--ok' : '--bad'})` }, k.legionellen_ok ? 'ok' : 'fällig')));
  $('kpis').replaceChildren(...tiles);
}

function renderCompare(c) {
  const box = $('compare');
  if (!c || !c.status || c.status === 'none') return;
  if (c.status !== 'done') {
    box.textContent = `Vergleich läuft … ${isNum(c.progress) ? Math.round(pct(c.progress)) + ' %' : ''}`;
    return;
  }
  if (c.status === 'error') { box.textContent = 'Vergleich fehlgeschlagen: ' + (c.message || c.error || 'unbekannter Fehler'); return; }
  const ki = c.ki || {}, fb = c.fallback || {};
  const rows = KPI_LABELS.filter(([key]) => isNum(ki[key]) && isNum(fb[key]) && (ki[key] !== 0 || fb[key] !== 0)).map(([key, name, unit, dig]) => {
    const m = Math.max(Math.abs(ki[key]), Math.abs(fb[key])) || 1;
    const d = c.differenz && c.differenz[key];
    const better = d && typeof d.besser === 'string' ? d.besser === 'ki' : d && typeof d.besser === 'boolean' ? d.besser : (LOWER_IS_BETTER.has(key) ? ki[key] <= fb[key] : ki[key] >= fb[key]);
    return h('div', { class: 'cmp' },
      h('div', { class: 'row small' }, h('span', { style: 'color:var(--text)' }, name + (unit ? ` (${unit})` : '')),
        h('span', { class: 'num' }, h('b', { style: `color:var(${better ? '--ok' : '--warn'})` }, fmt(ki[key], dig)), ` / ${fmt(fb[key], dig)}`)),
      h('div', { class: 'bars' },
        h('div', { style: `width:${(Math.abs(ki[key]) / m) * 100}%;background:var(--hot)` }),
        h('div', { style: `width:${(Math.abs(fb[key]) / m) * 100}%;background:#59606b` })));
  });
  box.replaceChildren(h('div', { class: 'small' }, `Szenario ${c.scenario || '–'}: KI (oben, orange) / Fallback (unten, grau). Grün = KI besser.`), ...rows);
}

function renderPlanStep(p) {
  const el = $('planStep');
  if (!p) { el.textContent = 'Kein Plan-Schritt (Fallback oder Server getrennt).'; return; }
  el.textContent = [
    `WP ${p.wp_enable ? 'an' : 'aus'}${p.wp_mode ? ' · ' + p.wp_mode : ''}`,
    isNum(p.wp_power_kw) ? `${fmt(p.wp_power_kw, 1)} kW` : null,
    isNum(p.wp_flow_setpoint) ? `Vorlauf-Soll ${fmt(p.wp_flow_setpoint, 0)} °C` : null,
    isNum(p.buffer_target) ? `Puffer-Ziel ${fmt(p.buffer_target, 0)} °C` : null,
    isNum(p.dhw_wp_target) ? `WW-Soll ${fmt(p.dhw_wp_target, 0)} °C` : null,
    p.heater_rod ? 'Heizstab an' : null,
    p.valid_until ? `gültig bis ${fmtSim(p.valid_until, false)}` : null,
    p.reason || null,
  ].filter(Boolean).join(' · ');
}

// ------------------------------------------------------------------ Verlauf
function setHistory(hist) {
  state.hist = { t: (hist.t || []).map((x) => new Date(x).getTime() / 1000), s: {} };
  for (const key of Object.keys(SERIES)) {
    const arr = hist.series && hist.series[key];
    state.hist.s[key] = Array.isArray(arr) ? arr.map((v) => (isNum(v) ? v : null)) : state.hist.t.map(() => null);
  }
  drawChart();
}

let lastAppend = 0;
function appendHistory(s) {
  const d = simDate(s.sim_time);
  if (!d) return;
  const t = d.getTime() / 1000;
  const H = state.hist;
  if (H.t.length && t < H.t[H.t.length - 1]) { loadHistory(); return; } // Reset/Zeitsprung
  if (H.t.length && t - H.t[H.t.length - 1] < 60) return; // höchstens ein Punkt je Sim-Minute
  H.t.push(t);
  for (const [key, def] of Object.entries(SERIES)) {
    const v = def.get(s);
    (H.s[key] || (H.s[key] = H.t.slice(0, -1).map(() => null))).push(isNum(v) ? v : null);
  }
  const cut = t - state.hours * 3600;
  while (H.t.length > MAX_POINTS || (H.t.length && H.t[0] < cut)) { H.t.shift(); for (const k in H.s) H.s[k].shift(); }
  const now = performance.now();
  if (now - lastAppend > 1000) { lastAppend = now; drawChart(); }
}

let plot = null;
function drawChart() {
  const tab = TABS.find((x) => x.id === state.tab);
  const H = state.hist;
  let xs = H.t.slice();
  const cols = tab.keys.map((k) => (H.s[k] || []).slice());
  const series = tab.keys.map((k) => SERIES[k]);
  let note = '';
  if (tab.plan && state.plan && Array.isArray(state.plan.steps)) {
    // Zukunft aus dem KI-Plan anhängen (gestrichelt). "into" setzt eine Messreihe fort (z. B. Preis).
    const steps = state.plan.steps.map((st) => ({ ...st, ts: new Date(st.start).getTime() / 1000 }))
      .filter((st) => isFinite(st.ts) && (!xs.length || st.ts > xs[xs.length - 1]));
    const n0 = xs.length;
    const extra = tab.plan.filter((p) => !p.into).map(() => xs.map(() => null));
    for (const st of steps) {
      xs.push(st.ts);
      cols.forEach((c) => c.push(null));
      extra.forEach((c) => c.push(null));
      tab.plan.forEach((p) => {
        const v = isNum(st[p.field]) ? st[p.field] : null;
        if (p.into) cols[tab.keys.indexOf(p.into)][xs.length - 1] = v;
      });
      tab.plan.filter((p) => !p.into).forEach((p, j) => { extra[j][xs.length - 1] = isNum(st[p.field]) ? st[p.field] : null; });
    }
    tab.plan.filter((p) => !p.into).forEach((p, j) => { cols.push(extra[j]); series.push({ ...p, dash: [6, 4] }); });
    note = xs.length > n0 ? `Rechts vom letzten Messpunkt (gestrichelt): KI-Plan vom ${fmtSim(state.plan.created)}.` : 'Kein zukünftiger KI-Plan vorhanden.';
  }
  $('chartNote').textContent = note || (xs.length ? '' : 'Noch keine Verlaufsdaten.');
  const el = $('chart');
  const width = Math.max(300, el.clientWidth);
  const units = [...new Set(series.map((s) => s.unit))];
  const opts = {
    width, height: 300,
    tzDate: (ts) => uPlot.tzDate(new Date(ts * 1000), TZ),
    cursor: { sync: { key: 'sim' } },
    legend: { live: true },
    scales: { x: { time: true } },
    axes: [
      { stroke: '#9aa4b1', grid: { stroke: '#262d36' }, ticks: { stroke: '#262d36' }, space: 60,
        values: (u, splits) => splits.map((v) => {
          const t = fmtSim(new Date(v * 1000), 'time');
          return t === '00:00' ? fmtSim(new Date(v * 1000), 'day') : t;
        }) },
      { stroke: '#9aa4b1', grid: { stroke: '#262d36' }, ticks: { stroke: '#262d36' }, scale: units[0], label: units[0] },
      ...(units[1] !== undefined ? [{ stroke: '#9aa4b1', side: 1, grid: { show: false }, scale: units[1], label: units[1] }] : []),
    ],
    series: [{ label: 'Sim-Zeit', value: (u, v) => (v == null ? '–' : fmtSim(new Date(v * 1000))) },
      ...series.map((s) => ({ label: s.label, stroke: s.color, width: 1.6, dash: s.dash, scale: s.unit, spanGaps: false,
        points: { show: false }, value: (u, v) => (v == null ? '–' : fmt(v, 1, s.unit)) }))],
  };
  if (plot) plot.destroy();
  plot = new uPlot(opts, [xs, ...cols], el);
}

async function loadHistory() {
  try { setHistory(await api(`/api/history?hours=${state.hours}`)); } catch (e) { console.warn(e); state.hist = { t: [], s: {} }; drawChart(); }
}
async function loadPlan() {
  try { state.plan = await api('/api/plan'); if (state.tab === 'plan') drawChart(); } catch (e) { /* kein Plan */ }
}
async function loadCompare() {
  try { renderCompare(await api('/api/compare')); } catch (e) { /* noch keiner */ }
}

// ------------------------------------------------------------------ Steuerung
function banner(msg) {
  const b = $('banner');
  b.hidden = !msg;
  b.textContent = msg || '';
  if (msg) setTimeout(() => { if (b.textContent === msg) b.hidden = true; }, 8000);
}
// Mit KI-Regler rechnet der Optimierer einige Sekunden je Plan; Befehle warten so lange.
let pending = 0;
function busy(delta) {
  pending += delta;
  document.body.classList.toggle('busy', pending > 0);
  $('busy').hidden = pending === 0;
}
async function control(body, text) {
  busy(1);
  try {
    const res = await api('/api/control', body);
    if (text) log(text);
    if (res && res.sim_time) render(res);
    if (body.action === 'reset' || body.scenario) loadHistory();
  } catch (e) { banner(String(e.message || e)); } finally { busy(-1); }
}
async function sendEvent(ev, text) {
  busy(1);
  try { await api('/api/event', ev); log('Eingriff: ' + text, 'warn'); } catch (e) { banner(String(e.message || e)); } finally { busy(-1); }
}

function initControls() {
  $('speeds').replaceChildren(...(state.info?.speeds || SPEEDS).map((v) => h('button', {
    type: 'button', 'data-speed': v, 'aria-pressed': 'false',
    onclick: () => control({ speed: v }, `Zeitraffer ${v ? v + '×' : 'max'}`),
  }, v ? v + '×' : 'max')));
  $('btnRun').onclick = () => control({ action: state.snap?.running ? 'pause' : 'start' }, state.snap?.running ? 'Pause' : 'Start');
  $('btnStep').onclick = () => control({ action: 'step' });
  $('btnExport').href = API + '/api/export';
  $('btnObserve').onclick = () => {
    const on = !state.snap?.observe;
    control({ observe: on }, on ? 'Beobachtermodus an: KI lernt, Regel steuert' : 'Beobachtermodus aus: KI steuert');
  };
  $('btnHousehold').onclick = () => {
    const on = !state.snap?.household?.enabled;
    control({ household: on }, on ? 'Haushalt-Agent an' : 'Haushalt-Agent aus');
  };
  $('btnReset').onclick = () => { if (confirm('Simulation auf den Anfang des Szenarios zurücksetzen?')) control({ action: 'reset' }, 'Zurückgesetzt'); };
  $('scenario').onchange = (e) => control({ scenario: e.target.value }, 'Szenario gewählt: ' + e.target.selectedOptions[0].text);
  $('controller').onchange = (e) => control({ controller: e.target.value });
  $('hours').onchange = (e) => { state.hours = Number(e.target.value); loadHistory(); };
  $('offset').oninput = (e) => { $('offsetLbl').textContent = (e.target.value > 0 ? '+' : '') + e.target.value + ' K'; };

  const events = {
    holz_anheizen: () => [{ type: 'holz_anheizen' }, 'Holzofen angeheizt'],
    dusche: () => [{ type: 'dusche' }, 'Dusche'],
    server_aus: () => [{ type: 'server_aus', dauer_min: Number($('serverMin').value) }, `KI-Server ${$('serverMin').value} min getrennt`],
    sensorfehler: () => [{ type: 'sensorfehler', sensor: $('sensor').value, dauer_min: Number($('sensorMin').value) },
      `Fühler ${$('sensor').selectedOptions[0]?.text} ${$('sensorMin').value} min ausgefallen`],
    fenster_offen: () => [{ type: 'fenster_offen', circuit: $('window').value, dauer_min: Number($('windowMin').value) },
      `Fenster offen (${$('window').selectedOptions[0]?.text}) ${$('windowMin').value} min`],
    aussentemperatur: () => [{ type: 'aussentemperatur', offset_k: Number($('offset').value), dauer_h: Number($('offsetH').value) },
      `Außentemperatur ${$('offset').value} K für ${$('offsetH').value} h`],
  };
  document.querySelectorAll('[data-event]').forEach((b) => {
    b.onclick = (e) => { e.preventDefault(); const [ev, text] = events[b.dataset.event](); sendEvent(ev, text); };
  });

  $('btnCompare').onclick = async () => {
    try {
      await api('/api/compare', { scenario: $('scenario').value });
      log('Vergleichslauf KI ↔ Fallback gestartet');
      $('compare').textContent = 'Vergleich läuft …';
    } catch (e) { banner(String(e.message || e)); }
  };

  $('tabs').replaceChildren(...TABS.map((t) => h('button', {
    type: 'button', role: 'tab', 'aria-selected': String(t.id === state.tab),
    onclick: (e) => { state.tab = t.id; for (const b of $('tabs').children) b.setAttribute('aria-selected', String(b === e.target)); drawChart(); },
  }, t.name)));
  if (!initControls.done) window.addEventListener('resize', () => { if (plot) plot.setSize({ width: Math.max(300, $('chart').clientWidth), height: 300 }); });
  initControls.done = true;
}

function fillInfo(info) {
  state.info = info || {};
  if (state.info.timezone) TZ = state.info.timezone;
  const scen = state.info.scenarios || [];
  $('scenario').replaceChildren(...scen.map((s) => h('option', { value: s.id, title: s.description || '' }, s.name || s.id)));
  $('sensor').replaceChildren(...(state.info.sensors || []).map((s) => h('option', { value: s.id ?? s }, s.name || s.id || s)));
  $('window').replaceChildren(...(state.info.circuits || []).map((c, i) => h('option', { value: c.id ?? i + 1 }, c.name || `Heizkreis ${c.id ?? i + 1}`)));
  const form = $('params');
  const params = state.info.params || [];
  form.replaceChildren(...params.flatMap((p) => [
    h('label', { for: 'p_' + p.path }, `${p.name || p.path}${p.unit ? ' (' + p.unit + ')' : ''}`),
    h('input', { type: 'number', id: 'p_' + p.path, 'data-path': p.path, value: p.value, min: p.min, max: p.max, step: p.step || 'any' }),
  ]), params.length ? h('button', { type: 'submit', class: 'btn', style: 'grid-column: span 2' }, 'Übernehmen') : h('span', { class: 'mut' }, 'Keine Parameter gemeldet.'));
  form.onsubmit = (e) => {
    e.preventDefault();
    const values = {};
    form.querySelectorAll('input[data-path]').forEach((i) => { if (i.value !== '') values[i.dataset.path] = Number(i.value); });
    control({ params: values }, 'Parameter geändert: ' + Object.keys(values).join(', '));
  };
}

// ------------------------------------------------------------------ Verbindung
let ws = null, pollTimer = null, retry = 0;
function setConn(mode) {
  const c = $('conn');
  c.className = 'conn' + (mode === 'ws' ? ' on' : mode === 'poll' ? ' poll' : '');
  c.lastChild.textContent = { ws: 'live', poll: 'Abfrage alle 2 s', off: 'offline' }[mode];
}
function connect() {
  const base = API || location.origin;
  const url = base.replace(/^http/, 'ws') + '/api/ws';
  try { ws = new WebSocket(url); } catch (e) { startPolling(); return; }
  ws.onopen = () => { retry = 0; stopPolling(); setConn('ws'); };
  ws.onmessage = (m) => { try { const s = JSON.parse(m.data); if (s && s.sim_time) render(s); } catch (e) { console.warn(e); } };
  ws.onclose = () => {
    setConn(pollTimer ? 'poll' : 'off');
    startPolling();
    setTimeout(connect, Math.min(30000, 1000 * 2 ** retry++));
  };
}
function startPolling() {
  if (pollTimer) return;
  pollTimer = setInterval(async () => {
    try { render(await api('/api/state')); setConn('poll'); } catch (e) { setConn('off'); }
  }, 2000);
}
function stopPolling() { clearInterval(pollTimer); pollTimer = null; }

async function main() {
  initControls();
  try { fillInfo(await api('/api/info')); initControls(); } catch (e) { banner('Simulator nicht erreichbar: ' + (e.message || e)); fillInfo({}); }
  try { render(await api('/api/state')); } catch (e) { /* kommt per WS */ }
  await loadHistory();
  loadPlan(); loadCompare();
  try { renderKpi(await api('/api/kpi')); } catch (e) { /* steckt auch im Snapshot */ }
  setInterval(loadPlan, 30000);
  setInterval(loadCompare, 5000);
  connect();
}
main();
