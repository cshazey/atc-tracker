/* ATC Ops web app. Plain JS, no build step. Served by adsb_web.py.
 *
 * Every request is relative ("api/…"), so the app works at the root of its
 * own port or mounted under a path by a reverse proxy (Tailscale serve).
 *
 * Text from the tracker can carry emoji (they suit Discord); this UI uses
 * its own icon set and colour code instead, so clean() strips them.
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
  if (s < 60) return `${s}s ago`;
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
const svg = (id, cls) => `<svg class="ic ${cls || ''}" aria-hidden="true"><use href="#i-${id}"/></svg>`;
const mobile = () => window.innerWidth <= 820;

async function api(path, opts) {
  const r = await fetch(path, Object.assign({credentials: 'same-origin', cache: 'no-store'}, opts || {}));
  if (r.status === 403) throw new Error('Signed out. Open the link from #commands again.');
  if (!r.ok) throw new Error('HTTP ' + r.status);
  return r.json();
}
const post = (path, body) => api(path, {method: 'POST', headers: {'Content-Type': 'application/json'},
  body: JSON.stringify(body)});

// Short radio-position names, the way a controller would say them.
const STN = {YBCG: 'BN CTR', YBCG_TWR: 'GC TWR', YSPT: 'SPT CTAF', YBBN: 'BN TWR'};
const stn = icao => STN[icao] || icao || '';

const S = {
  board: null, selected: null, timeline: {}, ra: null, notes: [], alerts: [],
  lastAlertId: 0, unseenAlerts: 0, tab: 'traffic', stations: new Set(), flaggedOnly: false,
  search: '', alertCats: new Set(), sound: localStorage.getItem('atc.sound') === '1',
  firstAlerts: true, zones: [],
};

/* ------------------------------------------------------------------ tabs */
function setTab(tab) {
  S.tab = tab;
  document.querySelectorAll('#tabs button').forEach(b => b.classList.toggle('on', b.dataset.tab === tab));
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
const ROLE = {
  emergency: {tag: 'EMERG', c: '#ff4d4f'},
  watch: {tag: 'WATCH', c: '#f472d0'},
  military: {tag: 'MIL', c: '#ffb020'},
  special: {tag: 'SVC', c: '#4da3ff'},
  probable: {tag: 'PROB MIL', c: '#c8d3de'},
  notable: {tag: 'NOTABLE', c: '#a78bfa'},
  anon_fast: {tag: 'FAST', c: '#f5d90a'},
};
const ROLE_ORDER = ['emergency', 'watch', 'military', 'special', 'probable', 'notable', 'anon_fast'];
const CIVIL = '#6f8aa6';
const topRole = a => ROLE_ORDER.find(r => (a.roles || []).includes(r)) || (a.military ? 'military' : (a.probable ? 'probable' : ''));
const colourFor = a => (ROLE[topRole(a)] || {}).c || CIVIL;
const name = a => a.ident || a.reg || a.hex.toUpperCase();
const EMERG_SQ = {'7500': 'HIJACK', '7600': 'RADIO FAIL', '7700': 'EMERGENCY'};

// Australia's transition altitude is 10,000 ft: flight levels above it.
function fmtAlt(a) {
  if (a.on_ground) return 'GND';
  if (a.alt_ft == null) return '—';
  if (a.alt_ft > 10500) return 'FL' + String(Math.round(a.alt_ft / 100)).padStart(3, '0');
  return a.alt_ft.toLocaleString('en-AU');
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

// Range rings round the home aerodrome, as on a radar display.
for (const nm of [10, 20, 30, 50]) {
  L.circle([ATC.lat, ATC.lon], {radius: nm * 1852, color: '#2b3d51', weight: 1, fill: false,
    dashArray: nm % 20 ? '2,6' : null, interactive: false}).addTo(map);
  L.marker([ATC.lat + nm / 60, ATC.lon], {interactive: false, keyboard: false,
    icon: L.divIcon({className: 'rr-lbl', html: `${nm} NM`, iconSize: [40, 12], iconAnchor: [20, 14]})}).addTo(map);
}
L.marker([ATC.lat, ATC.lon], {keyboard: false, icon: L.divIcon({className: 'home-mk', iconSize: [22, 22], iconAnchor: [11, 11],
  html: '<svg viewBox="0 0 22 22" width="22" height="22"><circle cx="11" cy="11" r="5" fill="none" stroke="currentColor" stroke-width="1.6"/>'
    + '<path d="M11 1v5M11 16v5M1 11h5M16 11h5" stroke="currentColor" stroke-width="1.6"/></svg>'})})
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
      color: hot ? '#ff4d4f' : (soon ? '#ffb020' : z.color), weight: hot ? 2 : 1.2,
      fillOpacity: hot ? 0.18 : (soon ? 0.1 : 0.04), dashArray: hot ? null : (z.kind === 'ring' ? '2,6' : '6,5'),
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
    out += `<path paint-order="stroke" fill="${colour}" stroke="#05080c" stroke-width="${2 * sw}" d="${d}"/>`;
  for (const d of [].concat(sh.accent || []))
    out += `<path fill="none" stroke="#05080c" stroke-opacity="0.55" stroke-width="${0.6 * (sh.accentMult || 1) * sw}" d="${d}"/>`;
  return {html: out + '</g></svg>', w, h, noRotate: !!sh.noRotate};
}
function markerIcon(a) {
  const sel = S.selected === a.hex;
  const colour = sel ? '#3cc8f4' : colourFor(a), rot = a.track_deg || 0, built = svgShape(a, colour);
  const glow = sel ? 'filter:drop-shadow(0 0 5px rgba(60,200,244,.9));' : '';
  if (built) {
    const box = Math.ceil(Math.max(built.w, built.h));
    return L.divIcon({className: '', iconSize: [box, box], iconAnchor: [box / 2, box / 2],
      html: `<div style="width:${box}px;height:${box}px;display:flex;align-items:center;`
        + `justify-content:center;${glow}transform:rotate(${built.noRotate ? 0 : rot}deg)">${built.html}</div>`});
  }
  return L.divIcon({className: '', iconSize: [20, 20], iconAnchor: [10, 10],
    html: `<svg viewBox="0 0 24 24" width="20" height="20" style="color:${colour};${glow}transform:rotate(${rot}deg)">`
      + '<use href="#i-traffic"/></svg>'});
}
// ATC-style data block: callsign, then altitude (hundreds of feet) and ground speed.
function dataBlock(a) {
  const sel = S.selected === a.hex;
  return `<span class="dbk ${sel ? 'sel' : ''}" style="--rc:${colourFor(a)}">${esc(name(a))}`
    + `<br><span>${altBlock(a)}${vsArrow(a)} ${a.gs_kt != null ? Math.round(a.gs_kt) : ''}</span></span>`;
}
function trailStyle(a) {
  const flagged = !!topRole(a);
  return {color: colourFor(a), weight: flagged ? 2 : 1.2, opacity: flagged ? 0.7 : 0.25};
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
    + `<div class="pp-d">${fmtAlt(a)}${vsArrow(a)} · ${a.gs_kt != null ? Math.round(a.gs_kt) + ' KT' : ''}`
    + `${a.track_deg != null ? ' · ' + pad2(Math.round(a.track_deg)).padStart(3, '0') + '°' : ''}</div>`;
}
const markers = {}, trails = {}, vectors = {};
let lastAll = [];
function refreshIcons() {
  for (const a of lastAll) {
    const m = markers[a.hex];
    if (!m) continue;
    m.setIcon(markerIcon(a));
    if (m.getTooltip()) m.setTooltipContent(dataBlock(a));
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
      m.on('click', () => select(a.hex, {scroll: true}));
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
      const st = {color: colourFor(a), weight: 1.4, opacity: 0.85, dashArray: '2,5', interactive: false};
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
function statusInfo(a) {
  const st = (a.ctx || {}).status || '', H = ATC.icao;
  if (st === 'inbound') return {cls: 'in', tag: 'INBOUND', txt: [H, a.eta_sec ? `ETA ${Math.max(1, Math.round(a.eta_sec / 60))} MIN` : '',
    a.closing_kt ? `closing ${Math.round(a.closing_kt)} kt` : ''].filter(Boolean).join(' · ')};
  if (st === 'outbound') return {cls: 'out', tag: 'OUTBOUND', txt: `from ${H}` + (a.closing_kt ? ` · opening ${Math.round(-a.closing_kt)} kt` : '')};
  if (st === 'crossing') return {cls: 'x', tag: 'TRANSIT', txt: a.dist_nm != null ? `${Math.round(a.dist_nm)} NM ${compass(a.bearing || 0)} of ${H}` : ''};
  if (st === 'ground') return {cls: 'gnd', tag: 'ON GROUND', txt: ''};
  if (st === 'slow') return {cls: 'gnd', tag: 'HOVER / SLOW', txt: ''};
  return null;
}
// Timeline entries arrive with an emoji marker (they are shared with Discord);
// map each to a short label and a colour.
const TL = {
  '📡': ['TRACK', 'k-trk'], '🔇': ['LOST', 'k-lost'], '🎯': ['ZONE IN', 'k-zone'], '↗': ['ZONE OUT', 'k-exit'],
  '⏱': ['PREDICT', 'k-pred'], '🛬': ['ARRIVAL', 'k-arr'], '🛫': ['DEPART', 'k-dep'], '🚨': ['EMERG', 'k-emg'],
  '🧭': ['STATUS', 'k-stat'], '📻': ['RADIO', 'k-radio'], '📍': ['POSITION', 'k-trk'],
};
function timelineHtml(a) {
  const items = S.timeline[a.hex];
  if (items == null) return '<div class="empty">Loading sortie log</div>';
  if (!items.length) return '<div class="empty">Nothing logged for this sortie yet.</div>';
  return '<ol class="tl">' + items.map(i => {
    const [k, cls] = TL[(i.icon || '').replace(/️/g, '')] || ['EVENT', ''];
    return `<li class="${cls}"><time>${hhmm(i.at)}</time><span class="k">${k}</span><span class="v">${esc(clean(i.text))}</span></li>`;
  }).join('') + '</ol>';
}
function strip(a) {
  const c = a.ctx || {}, sel = S.selected === a.hex, role = ROLE[topRole(a)], st = statusInfo(a), h = a.heard;
  const emg = EMERG_SQ[a.squawk];
  // Operator / classification line ("ADF · TROJAN · C130"), or the type name.
  const op = clean(a.title || a.desc || '');
  const cells = [
    ['ALT', `${fmtAlt(a)}${vsArrow(a) ? `<small>${vsArrow(a)}</small>` : ''}`],
    ['GS', a.gs_kt != null ? `${Math.round(a.gs_kt)}<small>KT</small>` : '—'],
    ['TRK', a.track_deg != null ? `${String(Math.round(a.track_deg)).padStart(3, '0')}°` : '—'],
    emg ? ['SQUAWK', `${esc(a.squawk)}`, 'emg']
      : ['RNG', a.dist_nm != null ? `${Math.round(a.dist_nm)}<small>${a.bearing != null ? compass(a.bearing) : ''}</small>` : '—'],
  ];
  const zones = (a.zone_names || []).map(z => `<span class="zt">${esc(z)}</span>`).join('');
  let more = '';
  if (sel) {
    more = `<div class="more">${timelineHtml(a)}`
      + (a.reasons ? `<p class="why">Flagged because: ${esc(clean(a.reasons))}${a.last_seen ? ` · last contact ${ago(a.last_seen)}` : ''}</p>` : '')
      + `<div class="acts"><button class="btn" data-act="centre" data-hex="${esc(a.hex)}">${svg('target')}Show on map</button>`
      + `<a class="btn" href="${esc(a.url)}" target="_blank" rel="noopener">${svg('ext')}ADS-B Exchange</a></div></div>`;
  }
  return `<article class="strip ${sel ? 'sel' : ''}" data-hex="${esc(a.hex)}" style="--rc:${role ? role.c : CIVIL}">
    <div class="strip-band"></div><div class="strip-body">
    <header class="strip-head"><span class="cs">${esc(name(a))}</span><span class="ty">${esc(a.type || '')}</span>`
    + (a.reg && a.reg !== name(a) ? `<span class="rg">${esc(a.reg)}</span>` : '')
    + `<span class="sp"></span>${emg ? `<span class="rtag" style="--rc:#ff4d4f">${emg}</span>` : ''}`
    + (role ? `<span class="rtag">${role.tag}</span>` : '') + `</header>`
    + (op && op !== a.type ? `<div class="op">${esc(op)}</div>` : '')
    + `<div class="pos">${esc(c.where || 'Position unknown')}</div>`
    + `<dl class="data">${cells.map(([k, v, cls]) => `<div class="${cls || ''}"><dt>${k}</dt><dd>${v}</dd></div>`).join('')}</dl>`
    + (st ? `<div class="stat"><span class="stag ${st.cls}">${st.tag}</span><span>${esc(st.txt)}</span></div>` : '')
    + (c.next_where ? `<div class="kv"><span>+3 min</span><span>${esc(c.next_where)}</span></div>` : '')
    + (zones ? `<div class="kv"><span>Inside</span><span>${zones}</span></div>` : '')
    + (h ? `<div class="kv"><span>Radio</span><span>${hhmm(h.at)} ${esc(stn(h.icao))} <span class="q">“${esc(clean(h.text))}”</span></span></div>` : '')
    + more + '</div></article>';
}
function renderTraffic() {
  const d = S.board;
  if (!d) return;
  const rows = interestRows(d);
  $('cntTraffic').textContent = rows.length || '';
  $('intCount').textContent = rows.length ? `${rows.length} TRACKED` : '';
  $('interest').innerHTML = rows.length ? rows.map(strip).join('')
    : '<div class="empty">No military or flagged traffic in range.</div>';
  // A civil aircraft picked from the table or the map gets its own strip on top.
  const sel = S.selected && !rows.some(a => a.hex === S.selected) && (d.all || []).find(a => a.hex === S.selected);
  $('selWrap').innerHTML = sel ? `<div class="sec-h"><span>Selected</span></div>${strip(sel)}` : '';

  const f = ($('acFilter').value || '').trim().toUpperCase();
  const all = (d.all || []).filter(a => !f || [a.ident, a.reg, a.type, a.hex].some(x => (x || '').toUpperCase().includes(f)))
    .sort((x, y) => (x.dist_nm || 999) - (y.dist_nm || 999));
  $('allCount').textContent = `${(d.all || []).length} AIRBORNE`;
  $('all').innerHTML = all.length ? `<table class="tbl"><thead><tr><th>Callsign</th><th>Type</th><th class="n">Alt</th>`
    + `<th class="n">GS</th><th>Position</th></tr></thead><tbody>` + all.slice(0, 200).map(a => {
      const c = a.ctx || {};
      return `<tr data-hex="${esc(a.hex)}" class="${S.selected === a.hex ? 'sel' : ''}">`
        + `<td class="c" style="--rc:${topRole(a) ? colourFor(a) : 'transparent'}"><i></i>${esc(name(a))}</td>`
        + `<td class="t">${esc(a.type || '')}</td><td class="n">${fmtAlt(a)}${vsArrow(a)}</td>`
        + `<td class="n">${a.gs_kt != null ? Math.round(a.gs_kt) : ''}</td><td class="p">${esc(c.where_short || '')}</td></tr>`;
    }).join('') + '</tbody></table>' : '<div class="empty">Nothing airborne in range.</div>';
}
$('acFilter').addEventListener('input', renderTraffic);

function select(hex, opts) {
  opts = opts || {};
  S.selected = hex;
  history.replaceState(null, '', '#hex=' + hex);
  if (opts.tab) setTab('traffic');
  refreshIcons(); renderTraffic(); loadTimeline(hex);
  const m = markers[hex];
  if (opts.map && m) {
    if (mobile()) setTab('map');
    map.setView(m.getLatLng(), Math.max(map.getZoom(), 11));
    m.openPopup();
  }
  if (opts.scroll) requestAnimationFrame(() => {
    const el = document.querySelector(`.strip[data-hex="${CSS.escape(hex)}"]`);
    if (el) el.scrollIntoView({block: 'nearest', behavior: 'smooth'});
  });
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
  if (act) { if (act.dataset.act === 'centre') select(act.dataset.hex, {map: true}); return; }
  if (e.target.closest('a')) return;
  const el = e.target.closest('[data-hex]');
  if (!el || !el.dataset.hex) return;
  const hex = el.dataset.hex;
  if (el.classList.contains('strip')) {
    // Tapping the header of the open strip closes it; anywhere else in it is reading.
    if (S.selected === hex) { if (e.target.closest('.strip-head')) deselect(); return; }
    select(hex, {map: !mobile()});
    return;
  }
  // From the table, the radio log, alerts or the zone board.
  select(hex, {tab: true, map: !mobile(), scroll: true});
});

// A notification tapped while the app is open navigates the existing window
// to ./#hex=… — a same-page hash change, not a reload — so follow it here.
window.addEventListener('hashchange', () => {
  const m = /hex=([0-9a-f~]+)/i.exec(location.hash);
  if (m && m[1].toLowerCase() !== S.selected) select(m[1].toLowerCase(), {tab: true, map: true, scroll: true});
});

let deepLinked = false;
async function tickTraffic() {
  try {
    const d = await api('api/aircraft');
    S.board = d;
    drawAircraft(d.all || []);
    renderTraffic();
    renderZones();
    $('dot').className = 'dot live';
    const n = interestRows(d).length;
    $('status').textContent = `LIVE · ${d.tracks} TGT${n ? ` · ${n} FLAGGED` : ''}`;
    if (!deepLinked) {
      deepLinked = true;
      const m = /hex=([0-9a-f~]+)/i.exec(location.hash);
      if (m) select(m[1].toLowerCase(), {tab: true, map: true, scroll: true});
    }
    if (S.selected && Math.random() < 0.25) loadTimeline(S.selected);
  } catch (e) {
    $('dot').className = 'dot bad';
    $('status').textContent = e.message.toUpperCase();
  }
}

/* ----------------------------------------------------------------- radio */
const STATIONS = [];
function renderStations() {
  $('stations').innerHTML = ['ALL'].concat(STATIONS).map(s =>
    `<button class="chip ${(s === 'ALL' ? S.stations.size === 0 : S.stations.has(s)) ? 'on' : ''}" data-st="${esc(s)}">`
    + `${s === 'ALL' ? 'ALL' : esc(stn(s))}</button>`).join('');
}
$('stations').addEventListener('click', e => {
  const b = e.target.closest('[data-st]');
  if (!b) return;
  const st = b.dataset.st;
  if (st === 'ALL') S.stations.clear();
  else if (S.stations.has(st)) S.stations.delete(st); else S.stations.add(st);
  renderStations(); renderNotes();
});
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
  const rows = S.notes.filter(n => (S.stations.size === 0 || S.stations.has(n.icao))
    && (!S.flaggedOnly || n.tier >= 1 || (n.military || []).length || (n.callsigns || []).some(c => c.hex))
    && (!q || (n.text || '').toLowerCase().includes(q) || (n.callsigns || []).some(c => c.callsign.toLowerCase().includes(q))));
  const el = $('notes');
  if (!rows.length) { el.innerHTML = `<div class="empty">${S.notes.length ? 'No calls match.' : 'No radio calls yet.'}</div>`; return; }
  const hl = q ? new RegExp(esc(q).replace(/[.*+?^${}()|[\]\\]/g, '\\$&'), 'ig') : null;
  el.innerHTML = rows.slice(0, 200).map(n => {
    const key = n.at + n.icao;
    const fresh = seenNoteKeys.size && !seenNoteKeys.has(key);
    const mil = (n.military || []).length;
    const cls = n.tier >= 2 ? 't2' : (n.tier >= 1 ? 't1' : (mil ? 'mil' : ''));
    let tx = esc(clean(n.text));
    if (hl) tx = tx.replace(hl, m => `<mark>${m}</mark>`);
    const chips = (n.callsigns || []).map(c => c.hex
      ? `<button class="csb ln" data-hex="${esc(c.hex)}">${esc(c.callsign)}${svg('link')}</button>`
      : `<span class="csb">${esc(c.callsign)}</span>`).join('');
    return `<div class="tx ${cls} ${fresh ? 'fresh' : ''}"><div class="tx-m"><time>${hhmm(n.at, true)}</time>`
      + `<span class="stn">${esc(stn(n.icao))}</span>`
      + (mil ? `<span class="mtag">MIL · ${esc(n.military.map(clean).join(', '))}</span>` : '')
      + (n.tier >= 2 ? '<span class="mtag" style="color:var(--red)">EMERGENCY TERM</span>' : '')
      + `</div><div class="tx-t">${tx}</div>${chips ? `<div class="tx-c">${chips}</div>` : ''}</div>`;
  }).join('');
  seenNoteKeys = new Set(S.notes.map(n => n.at + n.icao));
}
async function tickNotes() {
  try {
    S.notes = await api('api/notes?limit=300');
    let changed = false;
    for (const n of S.notes) if (n.icao && !STATIONS.includes(n.icao)) { STATIONS.push(n.icao); changed = true; }
    if (changed) { STATIONS.sort(); renderStations(); }
    renderNotes();
  } catch (e) {}
}

/* ---------------------------------------------------------------- alerts */
const CAT = {emergency: 'EMERG', military: 'MIL', restricted: 'RESTR', airspace: 'AIRSPACE', radio: 'RADIO', test: 'TEST'};
const CAT_LABEL = {emergency: 'Emergency', military: 'Military', restricted: 'Restricted areas', airspace: 'Airspace', radio: 'Radio'};
function renderAlertCats() {
  $('alertCats').innerHTML = ['all'].concat(Object.keys(CAT_LABEL)).map(c =>
    `<button class="chip ${(c === 'all' ? S.alertCats.size === 0 : S.alertCats.has(c)) ? 'on' : ''}" data-cat="${c}">`
    + `${c === 'all' ? 'ALL' : CAT[c]}</button>`).join('');
}
$('alertCats').addEventListener('click', e => {
  const b = e.target.closest('[data-cat]');
  if (!b) return;
  const c = b.dataset.cat;
  if (c === 'all') S.alertCats.clear(); else if (S.alertCats.has(c)) S.alertCats.delete(c); else S.alertCats.add(c);
  renderAlertCats(); renderAlerts();
});
const alertRow = (a, fresh) => `<div class="ev l${a.level} ${fresh ? 'fresh' : ''}" ${a.hex ? `data-hex="${esc(a.hex)}"` : ''}>`
  + `<span class="cat cat-${esc(a.category)}">${CAT[a.category] || esc(a.category).toUpperCase()}</span>`
  + `<div><div class="ev-t">${esc(clean(a.title))}</div>${a.body ? `<div class="ev-b">${esc(clean(a.body))}</div>` : ''}</div>`
  + `<time>${hhmm(a.at)}</time></div>`;
function renderAlerts(freshIds) {
  const rows = S.alerts.filter(a => S.alertCats.size === 0 || S.alertCats.has(a.category));
  $('alerts').innerHTML = rows.length ? rows.slice(0, 200).map(a => alertRow(a, freshIds && freshIds.has(a.id))).join('')
    : '<div class="empty">No alerts yet. Emergencies, military traffic, restricted-area NOTAMs and flagged radio calls are listed here.</div>';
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
  el.innerHTML = `<span class="cat cat-${esc(item.category)}">${CAT[item.category] || ''}</span>`
    + `<div><div class="ev-t">${esc(clean(item.title))}</div>${item.body ? `<div class="ev-b">${esc(clean(item.body.split('\n')[0]))}</div>` : ''}</div>`;
  el.onclick = () => { el.classList.add('hidden'); if (item.hex) select(item.hex, {tab: true, map: !mobile(), scroll: true}); else setTab('alerts'); };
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
    $('ra').innerHTML = '<div class="empty">Restricted-area watch is off (it needs NAIPS credentials).</div>';
    $('raWins').innerHTML = ''; $('cntAirspace').textContent = '';
    return;
  }
  const now = Date.now() / 1000;
  const activeRow = r.areas.find(a => a.active && a.until);
  const w0 = (r.windows || [])[0];
  if (r.state === 'active' || r.state === 'today') {
    const cd = r.state === 'active' ? (activeRow ? `ENDS ${hhmm(activeRow.until)} · ${until(activeRow.until).toUpperCase()}` : 'ACTIVE')
      : (w0 ? `STARTS ${until(w0.start).toUpperCase()}` : '');
    banner.className = 'ann ' + r.state;
    banner.innerHTML = `<span class="lamp"></span><span class="lbl">${esc(r.group || 'Restricted')}</span>`
      + `<span class="txt">${esc(clean(r.headline))}</span><span class="cd">${esc(cd)}</span>`;
    $('cntAirspace').textContent = r.state === 'active' ? 'ON' : '1';
    $('cntAirspace').className = r.state === 'active' ? 'alarm' : 'warn';
  } else { banner.className = 'ann hidden'; $('cntAirspace').textContent = ''; }

  $('raSrc').textContent = `NAIPS${r.checked ? ' · ' + hhmm(r.checked) : ''} · ${r.watch_hours} H AHEAD`;
  $('ra').innerHTML = r.areas.map(a => {
    const w = (r.windows || []).find(x => x.areas.includes(a.area));
    const soon = !a.active && w && w.start - now < 86400;
    const cls = !a.known ? 'unk' : (a.active ? 'on' : (soon ? 'soon' : 'off'));
    const st = !a.known ? 'NO DATA' : a.active ? `ACTIVE<small>until ${hhmm(a.until)}</small>`
      : soon ? `${esc(w.start_text.split(' ').pop())}–${esc(w.end_text)}<small>${until(w.start)}</small>` : 'INACTIVE';
    const detail = a.active ? [a.limits, a.notam ? 'NOTAM ' + a.notam : ''].filter(Boolean).join(' · ')
      : (w ? [w.limits[a.area], w.notams.length ? 'NOTAM ' + w.notams.join(', ') : ''].filter(Boolean).join(' · ') : (a.conditional || ''));
    return `<div class="ra-row ${cls}"><span class="lampd"></span><span class="ra-id">${esc(a.area)}</span>`
      + `<span class="ra-nm">${esc(a.label || '')}${detail ? `<small>${esc(detail)}</small>` : ''}</span>`
      + `<span class="ra-st">${st}</span></div>`;
  }).join('');
  $('raWins').innerHTML = (r.windows || []).length ? '<div class="sec-h"><span>Scheduled activations</span></div>'
    + r.windows.map(w => `<div class="win"><b>${esc(w.name)}</b><span class="cd">${until(w.start).toUpperCase()}</span>`
      + `<span class="w">${esc(w.start_text)} – ${esc(w.end_text)}${w.notams.length ? ' · NOTAM ' + esc(w.notams.join(', ')) : ''}</span></div>`).join('') : '';
  drawZones();
}
async function tickRA() { try { S.ra = await api('api/ra'); renderRA(); } catch (e) {} }

function renderZones() {
  const zones = (S.board && S.board.zones) || [];
  $('zones').innerHTML = zones.length ? zones.map(z => {
    const occ = z.occupants.map(a => `<button class="csb ln" data-hex="${esc(a.hex)}">${esc(name(a))}</button>`).join('');
    const inc = z.incoming.map(i => `<div class="inb" data-hex="${esc(i.hex)}">${esc(clean(i.label))} inbound, ~${Math.max(1, Math.round((i.eta_sec || 0) / 60))} min</div>`).join('');
    return `<div class="zn" style="--zc:${esc(z.color)}"><span class="sw"></span><span class="nm">${esc(z.name)}</span>`
      + `<span class="al">${esc(z.alt)}</span><div class="oc">${occ || inc ? occ + inc : 'Clear'}</div></div>`;
  }).join('') : '<div class="empty">No zones enabled.</div>';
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
    `<label class="sw-row"><span class="cat cat-${esc(k)}" style="width:74px">${CAT[k] || esc(k)}</span>`
    + `<span class="t"><b>${esc(CAT_LABEL[k] || k)}</b><span>${esc(clean(v).replace(/^[^—]*—\s*/, ''))}</span></span>`
    + `<input type="checkbox" value="${esc(k)}" ${chosen.has(k) ? 'checked' : ''}><span class="tg"></span></label>`).join('') : '';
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
paintSound(); renderStations(); renderAlertCats();
tickClock(); setInterval(tickClock, 1000);
tickTraffic(); setInterval(tickTraffic, 5000);
tickNotes(); setInterval(tickNotes, 6000);
tickAlerts(); setInterval(tickAlerts, 5000);
tickRA(); setInterval(tickRA, 30000); setInterval(renderRA, 30000);
loadZones(); setInterval(loadZones, 60000);
document.addEventListener('visibilitychange', () => { if (!document.hidden) { tickTraffic(); tickNotes(); tickAlerts(); tickRA(); } });
window.addEventListener('resize', () => map.invalidateSize());
