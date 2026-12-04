/* ATC Ops web app. Plain JS, no build step. Served by adsb_web.py.
 *
 * Every request is relative ("api/…"), so the app works at the root of its
 * own port or mounted under a path by a reverse proxy (Tailscale serve).
 *
 * The look follows Vector: monochrome, square, hairlines, small mono labels,
 * and colour only where it means something (see app.css). Text from the
 * tracker can carry emoji (they suit Discord); clean() strips them here.
 */
'use strict';

/* --------------------------------------------------------------- helpers */
const $ = id => document.getElementById(id);
const esc = s => (s == null ? '' : String(s)).replace(/[&<>"']/g,
  m => ({'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'}[m]));
const PICTO = /[\u{1F000}-\u{1FAFF}\u{2600}-\u{27BF}\u{2B00}-\u{2BFF}\u{23E9}-\u{23FA}\u{FE0F}\u{200D}\u{20E3}]/gu;
const clean = s => (s == null ? '' : String(s)).replace(PICTO, '').replace(/[ \t]{2,}/g, ' ').replace(/^[\s·—-]+/, '').trim();
const pad2 = n => String(n).padStart(2, '0');
const hhmm = (epoch, sec) => {
  if (!epoch) return '';
  const d = new Date(epoch * 1000);
  return `${pad2(d.getHours())}:${pad2(d.getMinutes())}${sec ? ':' + pad2(d.getSeconds()) : ''}`;
};
const ago = epoch => {
  const s = Math.max(0, Math.round(Date.now() / 1000 - epoch));
  if (s < 60) return `${s} s ago`;
  if (s < 3600) return `${Math.round(s / 60)} min ago`;
  return `${Math.floor(s / 3600)} h ${Math.round((s % 3600) / 60)} min ago`;
};
const until = epoch => {
  const m = Math.round((epoch - Date.now() / 1000) / 60);
  if (m <= 0) return 'now';
  if (m < 60) return `in ${m} min`;
  return `in ${Math.floor(m / 60)} h ${pad2(m % 60)} min`;
};
const COMPASS = ['N', 'NNE', 'NE', 'ENE', 'E', 'ESE', 'SE', 'SSE', 'S', 'SSW', 'SW', 'WSW', 'W', 'WNW', 'NW', 'NNW'];
const compass = deg => COMPASS[Math.round((((deg % 360) + 360) % 360) / 22.5) % 16];
const svg = id => `<svg class="ic" aria-hidden="true"><use href="#i-${id}"/></svg>`;
const mobile = () => window.innerWidth <= 820;
const plural = (n, one, many) => `${n} ${n === 1 ? one : (many || one + 's')}`;

async function api(path, opts) {
  const r = await fetch(path, Object.assign({credentials: 'same-origin', cache: 'no-store'}, opts || {}));
  if (r.status === 403) throw new Error('Signed out. Open the link from #commands again.');
  if (!r.ok) throw new Error('HTTP ' + r.status);
  return r.json();
}
const post = (path, body) => api(path, {method: 'POST', headers: {'Content-Type': 'application/json'},
  body: JSON.stringify(body)});

/* -------------------------------------------------------------- stations */
// Each radio position is labelled ICAO + facility ("YBBN TWR") with its full
// name beside it. The server owns the list (config.STREAMS); this is only the
// fallback until it answers.
let STATIONS = [
  {icao: 'YBCG', code: 'YBCG CTR', name: 'Brisbane Centre'},
  {icao: 'YBCG_TWR', code: 'YBCG TWR', name: 'Gold Coast Tower'},
  {icao: 'YSPT', code: 'YSPT CTAF', name: 'Southport'},
  {icao: 'YBBN', code: 'YBBN TWR', name: 'Brisbane Tower'},
];
const station = icao => STATIONS.find(s => s.icao === icao) || {icao, code: (icao || '').replace('_', ' '), name: icao || ''};
const stn = icao => station(icao).code;

const S = {
  board: null, selected: null, timeline: {}, ra: null, notes: [], alerts: [],
  lastAlertId: 0, unseenAlerts: 0, tab: 'traffic', flaggedOnly: false, search: '', alertCat: '',
  sound: localStorage.getItem('atc.sound') === '1', firstAlerts: true, zones: [],
  // Stations switched OFF, so a station added later shows up by default.
  stationsOff: new Set(JSON.parse(localStorage.getItem('atc.stations.off') || '[]')),
};

/* ------------------------------------------------------------------ tabs */
function setTab(tab) {
  S.tab = tab;
  document.querySelectorAll('#tabs button').forEach(b => {
    b.classList.toggle('on', b.dataset.tab === tab);
    b.setAttribute('aria-selected', b.dataset.tab === tab ? 'true' : 'false');
  });
  document.querySelectorAll('.pane').forEach(p => p.classList.toggle('on', p.id === 'pane-' + tab));
  document.body.classList.toggle('maptab', tab === 'map');
  if (tab === 'alerts') { S.unseenAlerts = 0; $('cntAlerts').textContent = ''; }
  if (tab === 'map' || !mobile()) setTimeout(() => map.invalidateSize(), 50);
}
document.querySelectorAll('#tabs button').forEach(b => b.addEventListener('click', () => setTab(b.dataset.tab)));
$('raBanner').addEventListener('click', () => setTab('airspace'));

/* ----------------------------------------------------------------- clock */
function tickClock() {
  const d = new Date();
  $('clkZ').textContent = `${pad2(d.getUTCHours())}:${pad2(d.getUTCMinutes())}Z`;
  $('clkL').textContent = `${pad2(d.getHours())}:${pad2(d.getMinutes())}L`;
}

/* ------------------------------------------------------------- roles */
// Colour means something or it isn't used: red emergency, amber military and
// watched aircraft, white anything else of interest, grey everyone else.
const ROLE = {
  emergency: {word: 'Emergency', cls: 'c-emerg', c: '#ff3b30'},
  watch: {word: 'Watched', cls: 'c-mil', c: '#ffae00'},
  military: {word: 'Military', cls: 'c-mil', c: '#ffae00'},
  special: {word: 'Services', cls: 'c-flag', c: '#edeff2'},
  probable: {word: 'Probably military', cls: 'c-flag', c: '#edeff2'},
  notable: {word: 'Notable', cls: 'c-flag', c: '#edeff2'},
  anon_fast: {word: 'Fast, no ident', cls: 'c-flag', c: '#edeff2'},
};
const ROLE_ORDER = ['emergency', 'watch', 'military', 'special', 'probable', 'notable', 'anon_fast'];
const CIVIL = '#80868e', SELECTED = '#38d5ff';
const topRole = a => ROLE_ORDER.find(r => (a.roles || []).includes(r)) || (a.military ? 'military' : (a.probable ? 'probable' : ''));
const colourFor = a => (ROLE[topRole(a)] || {}).c || CIVIL;
const clsFor = a => (ROLE[topRole(a)] || {}).cls || '';
const name = a => a.ident || a.reg || a.hex.toUpperCase();
const EMERG_SQ = {'7500': 'Hijack', '7600': 'Radio failure', '7700': 'Emergency'};

// Australia's transition altitude is 10,000 ft: flight levels above it.
function fmtAlt(a) {
  if (a.on_ground) return 'GND';
  if (a.alt_ft == null) return '—';
  if (a.alt_ft > 10500) return 'FL' + String(Math.round(a.alt_ft / 100)).padStart(3, '0');
  return a.alt_ft.toLocaleString('en-AU') + ' ft';
}
const vsArrow = a => { const r = a.baro_rate || 0; return a.on_ground ? '' : (r > 300 ? '↑' : (r < -300 ? '↓' : '')); };
const altBlock = a => (a.on_ground ? 'GND' : (a.alt_ft == null ? '---' : String(Math.round(a.alt_ft / 100)).padStart(3, '0')));

/* ------------------------------------------------------------------- map */
const map = L.map('map', {zoomControl: !('ontouchstart' in window), attributionControl: true})
  .setView([ATC.lat, ATC.lon], 10);
// Esri's dark canvas: free, no API key (CARTO's dark tiles now need one).
const ESRI = 'https://server.arcgisonline.com/ArcGIS/rest/services/Canvas/';
L.tileLayer(ESRI + 'World_Dark_Gray_Base/MapServer/tile/{z}/{y}/{x}', {
  attribution: 'Tiles &copy; Esri, HERE, Garmin, &copy; OpenStreetMap', maxZoom: 16,
}).addTo(map);
map.createPane('labels').style.zIndex = 350;
map.getPane('labels').style.pointerEvents = 'none';
L.tileLayer(ESRI + 'World_Dark_Gray_Reference/MapServer/tile/{z}/{y}/{x}', {maxZoom: 16, pane: 'labels'}).addTo(map);

// Range rings round the home aerodrome.
for (const nm of [10, 20, 30, 50]) {
  L.circle([ATC.lat, ATC.lon], {radius: nm * 1852, color: '#edeff2', opacity: nm % 20 ? 0.08 : 0.14, weight: 1,
    fill: false, interactive: false}).addTo(map);
  L.marker([ATC.lat + nm / 60, ATC.lon], {interactive: false, keyboard: false,
    icon: L.divIcon({className: 'rr-lbl', html: `${nm} NM`, iconSize: [40, 12], iconAnchor: [20, 14]})}).addTo(map);
}
L.marker([ATC.lat, ATC.lon], {keyboard: false, icon: L.divIcon({className: 'home-mk', iconSize: [20, 20], iconAnchor: [10, 10],
  html: '<svg viewBox="0 0 20 20" width="20" height="20"><path d="M10 1v6M10 13v6M1 10h6M13 10h6" stroke="currentColor" stroke-width="1.4"/></svg>'})})
  .addTo(map).bindTooltip(ATC.icao, {direction: 'top', offset: [0, -8]});

const zoneLayer = L.layerGroup().addTo(map);
let zoneSig = '';
function drawZones() {
  const raState = S.ra && S.ra.enabled ? S.ra.state : '';
  const sig = JSON.stringify([S.zones.map(z => [z.id, z.enabled]), raState]);
  if (sig === zoneSig) return;
  zoneSig = sig;
  zoneLayer.clearLayers();
  for (const z of S.zones) {
    if (!z.enabled) continue;
    const hot = S.ra && z.id === S.ra.zone && raState === 'active';
    const soon = S.ra && z.id === S.ra.zone && raState === 'today';
    L.polygon(z.outline, {
      color: hot ? '#ff3b30' : (soon ? '#ffae00' : '#edeff2'), weight: hot ? 1.6 : 1,
      opacity: hot || soon ? 0.9 : 0.35, fillOpacity: hot ? 0.12 : (soon ? 0.06 : 0.02),
      dashArray: hot ? null : (z.kind === 'ring' ? '2,6' : '6,5'),
    }).addTo(zoneLayer).bindTooltip(`${esc(z.name)} · ${esc(z.alt)}${hot ? ' · ACTIVE' : (soon ? ' · ACTIVE LATER TODAY' : '')}`,
      {sticky: true});
  }
}
async function loadZones() { try { S.zones = await api('api/zones'); drawZones(); } catch (e) {} }

let MARKERS = null;
fetch('api/markers?v=' + ATC.markerv, {credentials: 'same-origin'}).then(r => r.json())
  .then(m => { MARKERS = m; refreshIcons(); }).catch(() => {});
function shapeFor(a) {
  if (!MARKERS) return null;
  const entry = (a.type && MARKERS.typeDesignators[a.type])
    || (a.category && MARKERS.categories[a.category]) || MARKERS.default;
  const shape = MARKERS.shapes[entry[0]];
  return shape ? {shape, scale: entry[1] || 1} : null;
}
function svgShape(a, colour) {
  const s = shapeFor(a);
  if (!s || s.shape.svg) return null;
  const sh = s.shape, sw = 1.2 * (sh.strokeScale || 1), w = sh.w * s.scale, h = sh.h * s.scale;
  let out = `<svg xmlns="http://www.w3.org/2000/svg" viewBox="${sh.viewBox}" width="${w}" height="${h}">`
    + (sh.transform ? `<g transform="${sh.transform}">` : '<g>');
  for (const d of [].concat(sh.path || []))
    out += `<path paint-order="stroke" fill="${colour}" stroke="#050607" stroke-width="${2 * sw}" d="${d}"/>`;
  for (const d of [].concat(sh.accent || []))
    out += `<path fill="none" stroke="#050607" stroke-opacity="0.55" stroke-width="${0.6 * (sh.accentMult || 1) * sw}" d="${d}"/>`;
  return {html: out + '</g></svg>', w, h, noRotate: !!sh.noRotate};
}
function markerIcon(a) {
  const sel = S.selected === a.hex;
  const colour = sel ? SELECTED : colourFor(a), rot = a.track_deg || 0, built = svgShape(a, colour);
  if (built) {
    const box = Math.ceil(Math.max(built.w, built.h));
    return L.divIcon({className: '', iconSize: [box, box], iconAnchor: [box / 2, box / 2],
      html: `<div style="width:${box}px;height:${box}px;display:flex;align-items:center;`
        + `justify-content:center;transform:rotate(${built.noRotate ? 0 : rot}deg)">${built.html}</div>`});
  }
  return L.divIcon({className: '', iconSize: [20, 20], iconAnchor: [10, 10],
    html: `<svg viewBox="0 0 24 24" width="20" height="20" style="color:${colour};transform:rotate(${rot}deg)">`
      + '<use href="#i-traffic"/></svg>'});
}
// Data block beside a marker: callsign, then altitude (hundreds of feet) and ground speed.
function dataBlock(a) {
  const c = S.selected === a.hex ? SELECTED : colourFor(a);
  return `<span class="dbk" style="--rc:${c}">${esc(name(a))}`
    + `<br><span>${altBlock(a)}${vsArrow(a)} ${a.gs_kt != null ? Math.round(a.gs_kt) : ''}</span></span>`;
}
function trailStyle(a) {
  const flagged = !!topRole(a) || S.selected === a.hex;
  return {color: S.selected === a.hex ? SELECTED : colourFor(a), weight: flagged ? 1.6 : 1, opacity: flagged ? 0.6 : 0.2};
}
function vectorFor(a) {
  if (!topRole(a) || !a.gs_kt || a.gs_kt < 60 || a.track_deg == null || a.on_ground) return null;
  const d = a.gs_kt * 3 / 60, t = a.track_deg * Math.PI / 180;
  return [[a.lat, a.lon], [a.lat + d * Math.cos(t) / 60,
    a.lon + d * Math.sin(t) / (60 * Math.cos(a.lat * Math.PI / 180))]];
}
function popup(a) {
  const c = a.ctx || {};
  return `<div class="pp-h"><b>${esc(name(a))}</b><span>${esc(a.type || '')}${a.reg && a.reg !== name(a) ? ' · ' + esc(a.reg) : ''}</span></div>`
    + (c.where ? `<div class="pp-w">${esc(c.where)}</div>` : '')
    + `<div class="pp-d">${fmtAlt(a)}${vsArrow(a)} · ${a.gs_kt != null ? Math.round(a.gs_kt) + ' kt' : ''}`
    + `${a.track_deg != null ? ' · ' + String(Math.round(a.track_deg)).padStart(3, '0') + '°' : ''}</div>`;
}
const markers = {}, trails = {}, vectors = {};
let lastAll = [];
function refreshIcons() {
  for (const a of lastAll) {
    const m = markers[a.hex];
    if (!m) continue;
    m.setIcon(markerIcon(a));
    if (m.getTooltip()) m.setTooltipContent(dataBlock(a));
    if (trails[a.hex]) trails[a.hex].setStyle(trailStyle(a));
  }
}
function drawAircraft(rows) {
  lastAll = rows;
  const seen = new Set();
  for (const a of rows) {
    if (a.lat == null) continue;
    seen.add(a.hex);
    const flagged = !!topRole(a) || S.selected === a.hex;
    let m = markers[a.hex];
    if (m) {
      m.setLatLng([a.lat, a.lon]).setIcon(markerIcon(a)).setPopupContent(popup(a));
    } else {
      m = markers[a.hex] = L.marker([a.lat, a.lon], {icon: markerIcon(a), zIndexOffset: flagged ? 1000 : 0})
        .addTo(map).bindPopup(popup(a), {closeButton: false, offset: [0, -6]});
      m.on('click', () => select(a.hex));
    }
    if (flagged && !m.getTooltip()) {
      m.bindTooltip(dataBlock(a), {permanent: true, direction: 'right', offset: [12, 0], className: 'dblk'});
    } else if (!flagged && m.getTooltip()) {
      m.unbindTooltip();
    } else if (flagged) {
      m.setTooltipContent(dataBlock(a));
    }
    const tr = a.trail || [];
    if (tr.length >= 2) {
      if (trails[a.hex]) trails[a.hex].setLatLngs(tr).setStyle(trailStyle(a));
      else trails[a.hex] = L.polyline(tr, Object.assign({interactive: false}, trailStyle(a))).addTo(map);
    } else if (trails[a.hex]) { map.removeLayer(trails[a.hex]); delete trails[a.hex]; }
    const vec = vectorFor(a);
    if (vec) {
      const st = {color: colourFor(a), weight: 1.2, opacity: 0.8, dashArray: '2,5', interactive: false};
      if (vectors[a.hex]) vectors[a.hex].setLatLngs(vec).setStyle(st);
      else vectors[a.hex] = L.polyline(vec, st).addTo(map);
    } else if (vectors[a.hex]) { map.removeLayer(vectors[a.hex]); delete vectors[a.hex]; }
  }
  for (const hex of Object.keys(markers)) {
    if (seen.has(hex)) continue;
    map.removeLayer(markers[hex]); delete markers[hex];
    if (trails[hex]) { map.removeLayer(trails[hex]); delete trails[hex]; }
    if (vectors[hex]) { map.removeLayer(vectors[hex]); delete vectors[hex]; }
  }
}

/* -------------------------------------------------------------- traffic */
function interestRows(d) {
  const out = [], seen = new Set();
  for (const a of [].concat(d.military || [], d.flagged || [])) {
    if (seen.has(a.hex)) continue;
    seen.add(a.hex); out.push(a);
  }
  const rank = a => (topRole(a) === 'emergency' ? 0 : a.in_zone ? 1 : a.military ? 2 : 3);
  return out.sort((x, y) => rank(x) - rank(y) || (x.dist_nm || 999) - (y.dist_nm || 999));
}
// What it is doing, in words: "Inbound YBCG, about 6 min, closing 240 kt".
function statusWords(a) {
  const st = (a.ctx || {}).status || '', H = ATC.icao;
  if (st === 'inbound') return [`Inbound ${H}`, a.eta_sec ? `about ${Math.max(1, Math.round(a.eta_sec / 60))} min` : '',
    a.closing_kt ? `closing ${Math.round(a.closing_kt)} kt` : ''].filter(Boolean).join(', ');
  if (st === 'outbound') return `Outbound from ${H}` + (a.closing_kt ? `, opening ${Math.round(-a.closing_kt)} kt` : '');
  if (st === 'crossing') return 'Transiting';
  if (st === 'ground') return 'On the ground';
  if (st === 'slow') return 'Hovering or slow';
  return '';
}
function roleWord(a) {
  const emg = EMERG_SQ[a.squawk];
  if (emg) return `<span class="role c-emerg">${emg}</span>`;
  const r = ROLE[topRole(a)];
  return r ? `<span class="role ${r.cls}">${r.word}</span>` : '';
}
function heardLine(a) {
  const h = a.heard;
  if (!h) return '';
  return `<div class="ac-3"><span class="k">Heard</span>${hhmm(h.at)} on <span title="${esc(station(h.icao).name)}">${esc(stn(h.icao))}</span>: <q>${esc(clean(h.text))}</q></div>`;
}
function acRow(a) {
  const c = a.ctx || {};
  const where = [c.where || 'Position unknown', statusWords(a)].filter(Boolean).join(' · ');
  return `<li class="ac" data-hex="${esc(a.hex)}"><div class="ac-1">`
    + `<span class="cs ${S.selected === a.hex ? '' : clsFor(a)}" ${S.selected === a.hex ? `style="color:${SELECTED}"` : ''}>${esc(name(a))}</span>`
    + `<span class="ty">${esc(a.type || '')}</span>${roleWord(a)}`
    + `<span class="alt">${fmtAlt(a)}${vsArrow(a)}</span></div>`
    + `<div class="ac-2">${esc(where)}</div>${heardLine(a)}</li>`;
}
// Timeline entries arrive with an emoji marker (they are shared with Discord);
// each becomes a short word here.
const TL = {
  '📡': 'Tracked', '🔇': 'Lost', '🎯': 'Zone in', '↗': 'Zone out', '⏱': 'Predict', '🛬': 'Arrival',
  '🛫': 'Departure', '🚨': 'Emergency', '🧭': 'Status', '📻': 'Radio', '📍': 'Position',
};
function timelineHtml(a) {
  const items = S.timeline[a.hex];
  if (items == null) return '<p class="tl-empty">Loading…</p>';
  if (!items.length) return '<p class="tl-empty">Nothing logged for this sortie yet.</p>';
  return '<ol class="tl">' + items.map(i => {
    const icon = (i.icon || '').replace(/️/g, '');
    return `<li class="${icon === '🚨' ? 'emg' : ''}"><time>${hhmm(i.at)}</time><span class="k">${TL[icon] || 'Event'}</span>`
      + `<span class="v">${esc(clean(i.text))}</span></li>`;
  }).join('') + '</ol>';
}
function detail(a) {
  const c = a.ctx || {}, emg = EMERG_SQ[a.squawk];
  const op = clean(a.title || a.desc || '');
  const nums = [
    ['Altitude', `${fmtAlt(a).replace(' ft', '<small>FT</small>')}${vsArrow(a)}`],
    ['Speed', a.gs_kt != null ? `${Math.round(a.gs_kt)}<small>KT</small>` : '—'],
    ['Track', a.track_deg != null ? `${String(Math.round(a.track_deg)).padStart(3, '0')}°` : '—'],
    emg ? ['Squawk', esc(a.squawk), 'emg']
      : ['Range', a.dist_nm != null ? `${Math.round(a.dist_nm)}<small>NM ${a.bearing != null ? compass(a.bearing) : ''}</small>` : '—'],
  ];
  const kv = [];
  const st = statusWords(a);
  if (st) kv.push(['Doing', esc(st)]);
  if (c.next_where) kv.push(['In 3 min', esc(c.next_where)]);
  if ((a.zone_names || []).length) kv.push(['Inside', `<b>${a.zone_names.map(esc).join(', ')}</b>`]);
  if (a.heard) kv.push(['Heard', `${hhmm(a.heard.at)} on ${esc(stn(a.heard.icao))}: <q>${esc(clean(a.heard.text))}</q>`]);
  return `<section class="det" aria-label="${esc(name(a))}, selected">`
    + `<div class="det-h"><div><p class="det-t">${esc(name(a))}<small>${esc(op && op !== a.type ? op : (a.type || ''))}`
    + `${a.reg && a.reg !== name(a) ? ' · ' + esc(a.reg) : ''}</small></p>`
    + `<p class="det-w">${roleWord(a)}${esc(c.where || 'Position unknown')}</p></div>`
    + `<button class="ibtn" data-act="close" aria-label="Close">${svg('x')}</button></div>`
    + `<dl class="nums">${nums.map(([k, v, cls]) => `<div class="${cls || ''}"><dt>${k}</dt><dd>${v}</dd></div>`).join('')}</dl>`
    + (kv.length ? `<div class="det-kv">${kv.map(([k, v]) => `<div class="kv"><span class="k">${k}</span><span>${v}</span></div>`).join('')}</div>` : '')
    + `<p class="sub">Sortie log</p>${timelineHtml(a)}`
    + (a.reasons ? `<p class="why">Flagged because ${esc(clean(a.reasons))}${a.last_seen ? `. Last contact ${ago(a.last_seen)}.` : ''}</p>` : '')
    + `<div class="acts"><button class="btn primary" data-act="centre" data-hex="${esc(a.hex)}">Show on map</button>`
    + `<a class="btn" href="${esc(a.url)}" target="_blank" rel="noopener">ADS-B Exchange</a></div></section>`;
}
function renderSky(d, rows) {
  const total = (d.all || []).length;
  const mil = rows.filter(a => a.military).length;
  const emg = rows.filter(a => topRole(a) === 'emergency' || EMERG_SQ[a.squawk]).length;
  const zone = rows.filter(a => a.in_zone).length;
  const head = emg ? `${plural(emg, 'aircraft', 'aircraft')} squawking emergency`
    : rows.length ? `${plural(rows.length, 'aircraft', 'aircraft')} of interest` : 'Nothing of interest in range';
  const lead = rows[0];
  const detailText = lead ? `${name(lead)}${lead.type ? ' (' + lead.type + ')' : ''}: ${[(lead.ctx || {}).where, statusWords(lead)].filter(Boolean).join(', ')}.`
    : 'No military, emergency or watched aircraft. Everything in range is listed below.';
  $('sky').innerHTML = `<p class="sky-h">${esc(head)}</p><p class="sky-d">${esc(detailText)}</p>`
    + `<p class="sky-c lbl"><span>Military <b>${mil}</b></span><span>In zones <b>${zone}</b></span><span>Tracked <b>${total}</b></span></p>`;
}
function renderTraffic() {
  const d = S.board;
  if (!d) return;
  const rows = interestRows(d);
  renderSky(d, rows);
  $('cntTraffic').textContent = rows.length || '';
  $('intCount').textContent = rows.length || '';
  $('interest').innerHTML = rows.length ? rows.map(acRow).join('') : '';
  const sel = S.selected && (rows.find(a => a.hex === S.selected) || (d.all || []).find(a => a.hex === S.selected));
  $('selWrap').innerHTML = sel ? detail(sel) : '';

  const f = ($('acFilter').value || '').trim().toUpperCase();
  const all = (d.all || []).filter(a => !f || [a.ident, a.reg, a.type, a.hex].some(x => (x || '').toUpperCase().includes(f)))
    .sort((x, y) => (x.dist_nm || 999) - (y.dist_nm || 999));
  $('allCount').textContent = (d.all || []).length;
  $('all').innerHTML = all.length ? `<table class="tbl"><thead><tr><th>Callsign</th><th>Type</th><th class="n">Alt</th>`
    + `<th class="n">GS</th><th>Position</th></tr></thead><tbody>` + all.slice(0, 200).map(a => {
      const c = a.ctx || {};
      return `<tr data-hex="${esc(a.hex)}" class="${S.selected === a.hex ? 'sel' : ''}">`
        + `<td class="c ${clsFor(a)}">${esc(name(a))}</td>`
        + `<td class="t">${esc(a.type || '')}</td><td class="n">${fmtAlt(a).replace(' ft', '')}${vsArrow(a)}</td>`
        + `<td class="n">${a.gs_kt != null ? Math.round(a.gs_kt) : ''}</td><td class="p">${esc(c.where_short || '')}</td></tr>`;
    }).join('') + '</tbody></table>' : `<p class="empty">${f ? 'Nothing matches.' : 'Nothing airborne in range.'}</p>`;
}
$('acFilter').addEventListener('input', renderTraffic);

function select(hex, opts) {
  opts = opts || {};
  S.selected = hex;
  history.replaceState(null, '', '#hex=' + hex);
  if (S.tab !== 'traffic' && !(opts.map && mobile())) setTab('traffic');
  refreshIcons(); renderTraffic(); loadTimeline(hex);
  const m = markers[hex];
  if (opts.map && m) {
    if (mobile()) setTab('map');
    map.setView(m.getLatLng(), Math.max(map.getZoom(), 11));
    m.openPopup();
  }
  if (!opts.map || !mobile()) $('pane-traffic').scrollTo({top: 0, behavior: 'smooth'});
}
function deselect() {
  S.selected = null;
  history.replaceState(null, '', location.pathname + location.search);
  refreshIcons(); renderTraffic();
}
async function loadTimeline(hex) {
  try { S.timeline[hex] = (await api('api/timeline?hex=' + encodeURIComponent(hex))).items || []; }
  catch (e) { S.timeline[hex] = []; }
  if (S.selected === hex) renderTraffic();
}
document.addEventListener('click', e => {
  const act = e.target.closest('[data-act]');
  if (act) {
    if (act.dataset.act === 'centre') select(act.dataset.hex, {map: true});
    else if (act.dataset.act === 'close') deselect();
    return;
  }
  if (e.target.closest('a') || e.target.closest('.det')) return;
  const el = e.target.closest('[data-hex]');
  if (!el || !el.dataset.hex) return;
  select(el.dataset.hex, {map: !mobile()});
});

// A notification tapped while the app is open navigates the existing window
// to ./#hex=… — a same-page hash change, not a reload — so follow it here.
window.addEventListener('hashchange', () => {
  const m = /hex=([0-9a-f~]+)/i.exec(location.hash);
  if (m && m[1].toLowerCase() !== S.selected) select(m[1].toLowerCase(), {map: !mobile()});
});

let deepLinked = false;
async function tickTraffic() {
  try {
    const d = await api('api/aircraft');
    S.board = d;
    drawAircraft(d.all || []);
    renderTraffic();
    renderZones();
    const n = interestRows(d).length;
    $('status').className = 'hstat';
    $('status').innerHTML = `<b>Live</b> · ${d.tracks} tracks${n ? ` · ${n} of interest` : ''}`;
    if (!deepLinked) {
      deepLinked = true;
      const m = /hex=([0-9a-f~]+)/i.exec(location.hash);
      if (m) select(m[1].toLowerCase(), {map: !mobile()});
    }
    if (S.selected && Math.random() < 0.25) loadTimeline(S.selected);
  } catch (e) {
    $('status').className = 'hstat bad';
    $('status').innerHTML = `<b>No data</b> · ${esc(e.message)}`;
  }
}

/* ----------------------------------------------------------------- radio */
const stationOn = icao => !S.stationsOff.has(icao);
function saveStations() { localStorage.setItem('atc.stations.off', JSON.stringify([...S.stationsOff])); }
function renderStations() {
  const on = STATIONS.filter(s => stationOn(s.icao));
  $('stnLbl').textContent = on.length === STATIONS.length ? `All stations`
    : on.length === 0 ? 'No stations' : on.length <= 2 ? on.map(s => s.code).join(', ') : `${on.length} of ${STATIONS.length} stations`;
  $('stnMenu').innerHTML = STATIONS.map(s =>
    `<button class="opt" role="menuitemcheckbox" aria-checked="${stationOn(s.icao)}" data-st="${esc(s.icao)}">`
    + `<span class="box"></span><span class="code">${esc(s.code)}</span><span class="nm">${esc(s.name)}</span></button>`).join('')
    + '<div class="foot"><button class="linkbtn" data-st-all="1">Show all</button><button class="linkbtn" data-st-all="0">Hide all</button></div>';
}
function openStations(open) {
  $('stnMenu').classList.toggle('hidden', !open);
  $('stnBtn').setAttribute('aria-expanded', open ? 'true' : 'false');
}
$('stnBtn').addEventListener('click', e => { e.stopPropagation(); openStations($('stnMenu').classList.contains('hidden')); });
$('stnMenu').addEventListener('click', e => {
  e.stopPropagation();
  const b = e.target.closest('[data-st]'), all = e.target.closest('[data-st-all]');
  if (b) { const st = b.dataset.st; if (S.stationsOff.has(st)) S.stationsOff.delete(st); else S.stationsOff.add(st); }
  else if (all) { if (all.dataset.stAll === '1') S.stationsOff.clear(); else STATIONS.forEach(s => S.stationsOff.add(s.icao)); }
  else return;
  saveStations(); renderStations(); renderNotes();
});
document.addEventListener('click', e => { if (!e.target.closest('#stnDD')) openStations(false); });
document.addEventListener('keydown', e => { if (e.key === 'Escape') openStations(false); });
async function loadStations() {
  try {
    const list = await api('api/stations');
    if (Array.isArray(list) && list.length) STATIONS = list;
  } catch (e) {}
  renderStations(); renderNotes();
}

$('tierSeg').addEventListener('click', e => {
  const b = e.target.closest('[data-tier]');
  if (!b) return;
  S.flaggedOnly = b.dataset.tier === 'flag';
  $('tierSeg').querySelectorAll('button').forEach(x => x.classList.toggle('on', x === b));
  renderNotes();
});
$('radioSearch').addEventListener('input', e => { S.search = e.target.value.trim(); renderNotes(); });
let seenNoteKeys = new Set();
function renderNotes() {
  const q = S.search.toLowerCase();
  const rows = S.notes.filter(n => stationOn(n.icao)
    && (!S.flaggedOnly || n.tier >= 1 || (n.military || []).length || (n.callsigns || []).some(c => c.hex))
    && (!q || (n.text || '').toLowerCase().includes(q) || (n.callsigns || []).some(c => c.callsign.toLowerCase().includes(q))));
  const el = $('notes');
  if (!rows.length) {
    const why = !S.notes.length ? 'No radio calls yet.'
      : STATIONS.every(s => !stationOn(s.icao)) ? 'Every station is hidden. Choose some from Stations.' : 'No calls match.';
    el.innerHTML = `<li class="empty">${why}</li>`;
    return;
  }
  const hl = q ? new RegExp(esc(q).replace(/[.*+?^${}()|[\]\\]/g, '\\$&'), 'ig') : null;
  el.innerHTML = rows.slice(0, 200).map(n => {
    const key = n.at + n.icao;
    const fresh = seenNoteKeys.size && !seenNoteKeys.has(key);
    const mil = (n.military || []).length;
    let tx = esc(clean(n.text));
    if (hl) tx = tx.replace(hl, m => `<mark>${m}</mark>`);
    const calls = (n.callsigns || []).map(c => c.hex
      ? `<button data-hex="${esc(c.hex)}" title="Show on traffic">${esc(c.callsign)}</button>`
      : `<span>${esc(c.callsign)}</span>`).join('');
    const s = station(n.icao);
    return `<li class="tx ${fresh ? 'fresh' : ''}"><div class="tx-m"><time>${hhmm(n.at, true)}</time>`
      + `<span class="stn" title="${esc(s.name)}">${esc(s.code)}</span>`
      + (n.tier >= 2 ? '<span class="c-emerg">Emergency term</span>' : (n.tier >= 1 ? '<span class="c-mil">Flagged</span>' : ''))
      + (mil ? `<span class="c-mil">Military · ${esc(n.military.map(clean).join(', '))}</span>` : '')
      + `</div><div class="tx-t">${tx}</div>${calls ? `<div class="tx-c">${calls}</div>` : ''}</li>`;
  }).join('');
  seenNoteKeys = new Set(S.notes.map(n => n.at + n.icao));
}
async function tickNotes() {
  try {
    S.notes = await api('api/notes?limit=300');
    // A station the list doesn't know yet (added since load): show it too.
    let added = false;
    for (const n of S.notes) if (n.icao && !STATIONS.some(s => s.icao === n.icao)) { STATIONS.push(station(n.icao)); added = true; }
    if (added) renderStations();
    renderNotes();
  } catch (e) {}
}

/* ---------------------------------------------------------------- alerts */
const CAT_LABEL = {emergency: 'Emergency', military: 'Military', restricted: 'Restricted area', airspace: 'Airspace', radio: 'Radio', test: 'Test'};
$('alertCat').addEventListener('change', e => { S.alertCat = e.target.value; renderAlerts(); });
const alertRow = (a, fresh) => `<li class="ev l${a.level} ${fresh ? 'fresh' : ''}" ${a.hex ? `data-hex="${esc(a.hex)}"` : ''}>`
  + `<span class="lbl cat-${esc(a.category)}">${esc(CAT_LABEL[a.category] || a.category)}</span><time>${hhmm(a.at)}</time>`
  + `<div class="ev-t">${esc(clean(a.title))}</div>${a.body ? `<div class="ev-b">${esc(clean(a.body))}</div>` : ''}</li>`;
function renderAlerts(freshIds) {
  const rows = S.alerts.filter(a => !S.alertCat || a.category === S.alertCat);
  $('alerts').innerHTML = rows.length ? rows.slice(0, 200).map(a => alertRow(a, freshIds && freshIds.has(a.id))).join('')
    : `<li class="empty">${S.alerts.length ? 'Nothing in this category yet.'
      : 'No alerts yet. Emergencies, military traffic, restricted-area NOTAMs and flagged radio calls are listed here.'}</li>`;
}
async function tickAlerts() {
  try {
    const items = await api('api/activity?after=' + S.lastAlertId);
    if (!items.length) return;
    const fresh = new Set();
    for (const it of items) {
      S.lastAlertId = Math.max(S.lastAlertId, it.id);
      S.alerts.unshift(it);
      if (!S.firstAlerts) fresh.add(it.id);
    }
    S.alerts = S.alerts.slice(0, 300);
    if (!S.firstAlerts) {
      const top = items.filter(i => i.level >= 1).pop();
      if (top) { toast(top); if (S.sound) beep(top.level); }
      if (S.tab !== 'alerts') {
        S.unseenAlerts += items.filter(i => i.level >= 1).length;
        $('cntAlerts').textContent = S.unseenAlerts || '';
        $('cntAlerts').className = items.some(i => i.level >= 2) ? 'alarm' : '';
      }
    }
    S.firstAlerts = false;
    renderAlerts(fresh);
  } catch (e) {}
}
let toastTimer = null;
function toast(item) {
  const el = $('toast');
  el.className = 'toast l' + item.level;
  el.innerHTML = `<span class="lbl cat-${esc(item.category)}">${esc(CAT_LABEL[item.category] || '')}</span>`
    + `<div class="ev-t">${esc(clean(item.title))}</div>${item.body ? `<div class="ev-b">${esc(clean(item.body.split('\n')[0]))}</div>` : ''}`;
  el.onclick = () => { el.classList.add('hidden'); if (item.hex) select(item.hex, {map: !mobile()}); else setTab('alerts'); };
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => el.classList.add('hidden'), item.level >= 2 ? 15000 : 7000);
}
let audioCtx = null;
function beep(level) {
  try {
    audioCtx = audioCtx || new (window.AudioContext || window.webkitAudioContext)();
    const tones = level >= 2 ? [880, 660, 880, 660] : [740, 990];
    tones.forEach((f, i) => {
      const o = audioCtx.createOscillator(), g = audioCtx.createGain();
      o.frequency.value = f; o.connect(g); g.connect(audioCtx.destination);
      const t = audioCtx.currentTime + i * 0.18;
      g.gain.setValueAtTime(0.0001, t); g.gain.exponentialRampToValueAtTime(0.25, t + 0.02);
      g.gain.exponentialRampToValueAtTime(0.0001, t + 0.16);
      o.start(t); o.stop(t + 0.17);
    });
  } catch (e) {}
}
function paintSound() {
  const b = $('soundBtn');
  b.innerHTML = svg(S.sound ? 'sound' : 'mute');
  b.classList.toggle('on', S.sound);
  b.title = S.sound ? 'Alert sound on' : 'Alert sound off';
}
$('soundBtn').addEventListener('click', () => {
  S.sound = !S.sound; localStorage.setItem('atc.sound', S.sound ? '1' : '0'); paintSound();
  if (S.sound) beep(1);
});

/* ------------------------------------------------------------- airspace */
function renderRA() {
  const r = S.ra, banner = $('raBanner');
  if (!r || !r.enabled) {
    banner.classList.add('hidden');
    $('ra').innerHTML = '<li class="empty">Restricted-area watch is off (it needs NAIPS credentials).</li>';
    $('raWins').innerHTML = ''; $('cntAirspace').textContent = '';
    return;
  }
  const now = Date.now() / 1000;
  const activeRow = r.areas.find(a => a.active && a.until);
  const w0 = (r.windows || [])[0];
  if (r.state === 'active' || r.state === 'today') {
    const cd = r.state === 'active' ? (activeRow ? `Ends ${hhmm(activeRow.until)}, ${until(activeRow.until)}` : 'Active')
      : (w0 ? `Starts ${until(w0.start)}` : '');
    banner.className = 'ann ' + r.state;
    banner.innerHTML = `<span class="lbl">${esc(r.group || 'Restricted')} · ${r.state === 'active' ? 'Active' : 'Active later today'}</span>`
      + `<span class="txt">${esc(clean(r.headline))}</span><span class="cd">${esc(cd)}</span>`;
    $('cntAirspace').textContent = r.state === 'active' ? 'ON' : '1';
    $('cntAirspace').className = r.state === 'active' ? 'alarm' : 'warn';
  } else { banner.className = 'ann hidden'; $('cntAirspace').textContent = ''; }

  $('raSrc').textContent = `NAIPS${r.checked ? ' ' + hhmm(r.checked) : ''} · ${r.watch_hours} h ahead`;
  $('ra').innerHTML = r.areas.map(a => {
    const w = (r.windows || []).find(x => x.areas.includes(a.area));
    const soon = !a.active && w && w.start - now < 86400;
    const cls = !a.known ? 'unk' : (a.active ? 'on' : (soon ? 'soon' : 'off'));
    const st = !a.known ? 'No data' : a.active ? `Active<small>until ${hhmm(a.until)}</small>`
      : soon ? `${esc(w.start_text.split(' ').pop())}–${esc(w.end_text)}<small>${until(w.start)}</small>` : 'Inactive';
    const detail = a.active ? [a.limits, a.notam ? 'NOTAM ' + a.notam : ''].filter(Boolean).join(' · ')
      : (w ? [w.limits[a.area], w.notams.length ? 'NOTAM ' + w.notams.join(', ') : ''].filter(Boolean).join(' · ') : (a.conditional || ''));
    return `<li class="ra-row ${cls}"><span class="ra-id">${esc(a.area)}</span>`
      + `<span class="ra-nm">${esc(a.label || '')}${detail ? `<small>${esc(detail)}</small>` : ''}</span>`
      + `<span class="ra-st">${st}</span></li>`;
  }).join('');
  $('raWins').innerHTML = (r.windows || []).length ? '<h2 class="hd">Scheduled activations</h2>'
    + r.windows.map(w => `<div class="win"><b>${esc(w.name)}</b><span class="cd">${until(w.start)}</span>`
      + `<span class="w">${esc(w.start_text)} – ${esc(w.end_text)}${w.notams.length ? ' · NOTAM ' + esc(w.notams.join(', ')) : ''}</span></div>`).join('') : '';
  drawZones();
}
async function tickRA() { try { S.ra = await api('api/ra'); renderRA(); } catch (e) {} }

function renderZones() {
  const zones = (S.board && S.board.zones) || [];
  $('zones').innerHTML = zones.length ? zones.map(z => {
    const occ = z.occupants.map(a => `<button data-hex="${esc(a.hex)}">${esc(name(a))}</button>`).join('');
    const inc = z.incoming.map(i => `<div class="inb" data-hex="${esc(i.hex)}">${esc(clean(i.label))} inbound, about ${Math.max(1, Math.round((i.eta_sec || 0) / 60))} min</div>`).join('');
    return `<li class="zn"><span class="nm">${esc(z.name)}</span><span class="al">${esc(z.alt)}</span>`
      + `<div class="oc">${occ || inc ? occ + inc : 'Clear'}</div></li>`;
  }).join('') : '<li class="empty">No zones enabled.</li>';
}

/* --------------------------------------------------------- notifications */
const standalone = () => window.matchMedia('(display-mode: standalone)').matches || navigator.standalone;
const isIOS = /iPhone|iPad|iPod/.test(navigator.userAgent);
let PUSH = null, swReg = null;
function b64uToBytes(s) {
  const pad = '='.repeat((4 - s.length % 4) % 4);
  const raw = atob((s + pad).replace(/-/g, '+').replace(/_/g, '/'));
  return Uint8Array.from(raw, c => c.charCodeAt(0));
}
async function currentSub() {
  if (!swReg || !swReg.pushManager) return null;
  try { return await swReg.pushManager.getSubscription(); } catch (e) { return null; }
}
async function openSheet() {
  $('sheet').classList.remove('hidden');
  $('installHelp').innerHTML = isIOS
    ? (standalone() ? 'Running as a home-screen app.'
      : 'In Safari tap <b>Share</b>, then <b>Add to Home Screen</b>, and open ATC Ops from the home screen. iPhone only allows notifications from an installed app.')
    : 'In Chrome or Edge choose <b>Install app</b> from the address bar or menu. Notifications also work in a normal tab.';
  try { PUSH = await api('api/push/config'); } catch (e) { PUSH = null; }
  const sub = await currentSub();
  let mine = null;
  if (sub) { try { mine = await post('api/push/status', {endpoint: sub.endpoint}); } catch (e) {} }
  const subscribed = !!(sub && mine && mine.subscribed);
  const chosen = new Set((subscribed ? mine.categories : (PUSH && PUSH.defaults)) || []);
  $('pushCats').innerHTML = PUSH ? Object.entries(PUSH.categories).map(([k, v]) =>
    `<label class="sw-row"><span class="t"><b>${esc(CAT_LABEL[k] || k)}</b><span>${esc(clean(v).replace(/^[^—]*—\s*/, ''))}</span></span>`
    + `<input type="checkbox" role="switch" value="${esc(k)}" ${chosen.has(k) ? 'checked' : ''}><span class="tg"></span></label>`).join('') : '';
  let intro = '', can = true;
  if (!PUSH || !PUSH.enabled) { intro = PUSH && PUSH.reason ? PUSH.reason : 'Push notifications are not available on this server.'; can = false; }
  else if (!window.isSecureContext) { intro = 'Notifications need the HTTPS address (the Tailscale https:// link).'; can = false; }
  else if (!('serviceWorker' in navigator) || !('PushManager' in window)) {
    intro = isIOS && !standalone() ? 'Add ATC Ops to your home screen first (see below), then open it from there.' : 'This browser does not support web push.'; can = false;
  } else intro = subscribed ? 'This device is subscribed. Choose what you want to be told about.' : 'Choose what you want to be told about, then enable notifications.';
  $('pushIntro').textContent = intro;
  $('pushOn').disabled = !can; $('pushTest').disabled = !subscribed; $('pushOff').disabled = !sub;
  $('pushOn').textContent = subscribed ? 'Save choices' : 'Enable notifications';
  $('pushMsg').textContent = '';
}
$('bellBtn').addEventListener('click', openSheet);
$('sheetClose').addEventListener('click', () => $('sheet').classList.add('hidden'));
$('sheet').addEventListener('click', e => { if (e.target.id === 'sheet') $('sheet').classList.add('hidden'); });
document.addEventListener('keydown', e => { if (e.key === 'Escape') $('sheet').classList.add('hidden'); });
const chosenCats = () => Array.from(document.querySelectorAll('#pushCats input:checked')).map(i => i.value);
$('pushOn').addEventListener('click', async () => {
  try {
    const perm = await Notification.requestPermission();
    if (perm !== 'granted') { $('pushMsg').textContent = 'Notifications were not allowed. Enable them for ATC Ops in Settings.'; return; }
    let sub = await currentSub();
    if (!sub) sub = await swReg.pushManager.subscribe({userVisibleOnly: true, applicationServerKey: b64uToBytes(PUSH.publicKey)});
    await post('api/push/subscribe', {subscription: sub.toJSON(), categories: chosenCats(), label: isIOS ? 'iPhone' : (navigator.platform || 'browser')});
    $('pushMsg').textContent = 'Saved. Notifying this device about: ' + chosenCats().map(c => CAT_LABEL[c] || c).join(', ') + '.';
    $('pushTest').disabled = false; $('pushOff').disabled = false; $('pushOn').textContent = 'Save choices';
  } catch (e) { $('pushMsg').textContent = 'Could not enable: ' + e.message; }
});
$('pushTest').addEventListener('click', async () => {
  const sub = await currentSub();
  if (!sub) return;
  try { await post('api/push/test', {endpoint: sub.endpoint}); $('pushMsg').textContent = 'Test sent. It should arrive within a few seconds.'; }
  catch (e) { $('pushMsg').textContent = 'Test failed: ' + e.message; }
});
$('pushOff').addEventListener('click', async () => {
  const sub = await currentSub();
  if (sub) {
    try { await post('api/push/unsubscribe', {endpoint: sub.endpoint}); } catch (e) {}
    try { await sub.unsubscribe(); } catch (e) {}
  }
  $('pushMsg').textContent = 'Notifications are off on this device.';
  $('pushTest').disabled = true; $('pushOff').disabled = true; $('pushOn').textContent = 'Enable notifications';
});
if ('serviceWorker' in navigator && window.isSecureContext) {
  navigator.serviceWorker.register('sw.js').then(r => { swReg = r; }).catch(() => {});
}

/* ------------------------------------------------------------------ boot */
paintSound(); renderStations(); loadStations();
tickClock(); setInterval(tickClock, 1000);
tickTraffic(); setInterval(tickTraffic, 5000);
tickNotes(); setInterval(tickNotes, 6000);
tickAlerts(); setInterval(tickAlerts, 5000);
tickRA(); setInterval(tickRA, 30000); setInterval(renderRA, 30000);
loadZones(); setInterval(loadZones, 60000);
document.addEventListener('visibilitychange', () => { if (!document.hidden) { tickTraffic(); tickNotes(); tickAlerts(); tickRA(); } });
window.addEventListener('resize', () => map.invalidateSize());
