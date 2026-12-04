/* ATC Ops web app. Plain JS, no build step. Served by adsb_web.py.
 *
 * Every request is relative ("api/…"), so the app works at the root of its
 * own port or mounted under a path by a reverse proxy (Tailscale serve).
 */
'use strict';

const $ = id => document.getElementById(id);
const esc = s => (s == null ? '' : String(s)).replace(/[&<>"']/g,
  m => ({'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'}[m]));
const fmtTime = epoch => { try { return new Date(epoch * 1000)
  .toLocaleTimeString('en-AU', {hour: '2-digit', minute: '2-digit', hour12: false}); } catch (e) { return ''; } };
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
  return `in ${Math.floor(m / 60)} h ${String(m % 60).padStart(2, '0')} min`;
};
async function api(path, opts) {
  const r = await fetch(path, Object.assign({credentials: 'same-origin', cache: 'no-store'}, opts || {}));
  if (r.status === 403) throw new Error('signed out — open the link from #commands again');
  if (!r.ok) throw new Error('HTTP ' + r.status);
  return r.json();
}

const S = {
  board: null, selected: null, timeline: {}, ra: null, notes: [], alerts: [],
  lastAlertId: 0, unseenAlerts: 0, tab: 'aircraft', stations: new Set(), alertsOnly: false,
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
  if (tab === 'map' || window.innerWidth > 820) setTimeout(() => map.invalidateSize(), 50);
}
document.querySelectorAll('#tabs button').forEach(b => b.addEventListener('click', () => setTab(b.dataset.tab)));
$('raBanner').addEventListener('click', () => setTab('areas'));
const mobile = () => window.innerWidth <= 820;

/* ------------------------------------------------------------------- map */
const map = L.map('map', {zoomControl: !('ontouchstart' in window)}).setView([ATC.lat, ATC.lon], 10);
// Esri's dark canvas: free, no API key (CARTO's dark tiles now need one).
const ESRI = 'https://server.arcgisonline.com/ArcGIS/rest/services/Canvas/';
L.tileLayer(ESRI + 'World_Dark_Gray_Base/MapServer/tile/{z}/{y}/{x}', {
  attribution: 'Tiles &copy; Esri &mdash; Esri, HERE, Garmin, &copy; OpenStreetMap contributors', maxZoom: 16,
}).addTo(map);
L.tileLayer(ESRI + 'World_Dark_Gray_Reference/MapServer/tile/{z}/{y}/{x}', {maxZoom: 16, pane: 'shadowPane'}).addTo(map);
L.circleMarker([ATC.lat, ATC.lon], {radius: 5, color: '#58a6ff', fillOpacity: 1})
  .addTo(map).bindTooltip(ATC.icao);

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
      color: hot ? '#ff3b30' : (soon ? '#e67e22' : z.color), weight: hot ? 2.5 : 1.5,
      fillOpacity: hot ? 0.22 : (soon ? 0.12 : 0.05), dashArray: hot ? null : (z.kind === 'ring' ? '2,6' : '5,5'),
    }).addTo(zoneLayer).bindTooltip(`${esc(z.name)} · ${esc(z.alt)}${hot ? ' · ACTIVE' : (soon ? ' · active later today' : '')}`);
  }
}
async function loadZones() {
  try { S.zones = await api('api/zones'); drawZones(); } catch (e) {}
}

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
function svgIcon(a, colour) {
  const s = shapeFor(a);
  if (!s || s.shape.svg) return null;
  const sh = s.shape, sw = 1.2 * (sh.strokeScale || 1), w = sh.w * s.scale, h = sh.h * s.scale;
  let svg = `<svg xmlns="http://www.w3.org/2000/svg" viewBox="${sh.viewBox}" width="${w}" height="${h}">`
    + (sh.transform ? `<g transform="${sh.transform}">` : '<g>');
  for (const d of [].concat(sh.path || []))
    svg += `<path paint-order="stroke" fill="${colour}" stroke="#0b0e13" stroke-width="${2 * sw}" d="${d}"/>`;
  for (const d of [].concat(sh.accent || []))
    svg += `<path fill="none" stroke="#0b0e13" stroke-opacity="0.55" stroke-width="${0.6 * (sh.accentMult || 1) * sw}" d="${d}"/>`;
  return {html: svg + '</g></svg>', w, h, noRotate: !!sh.noRotate};
}
const ROLE_COLOUR = {emergency: '#ff3b30', watch: '#ff2d95', military: '#e67e22', special: '#3498db',
  probable: '#c9d1d9', notable: '#b48ead', anon_fast: '#f1c40f'};
const ROLE_ORDER = ['emergency', 'watch', 'military', 'special', 'probable', 'notable', 'anon_fast'];
const topRole = a => ROLE_ORDER.find(r => (a.roles || []).includes(r)) || (a.military ? 'military' : (a.probable ? 'probable' : ''));
const colourFor = a => ROLE_COLOUR[topRole(a)] || '#4d94d6';
const name = a => a.ident || a.reg || a.hex.toUpperCase();
function icon(a) {
  const colour = colourFor(a), rot = a.track_deg || 0, built = svgIcon(a, colour);
  const sel = S.selected === a.hex ? 'filter:drop-shadow(0 0 6px #58a6ff);' : '';
  if (built) {
    const box = Math.ceil(Math.max(built.w, built.h));
    return L.divIcon({className: '', iconSize: [box, box], iconAnchor: [box / 2, box / 2],
      html: `<div style="width:${box}px;height:${box}px;display:flex;align-items:center;`
        + `justify-content:center;${sel}transform:rotate(${built.noRotate ? 0 : rot}deg)">${built.html}</div>`});
  }
  return L.divIcon({className: '', iconSize: [19, 19], iconAnchor: [9, 9],
    html: `<div class="plane" style="color:${colour};${sel}transform:rotate(${rot}deg)">&#9992;</div>`});
}
function trailStyle(a) {
  const flagged = !!topRole(a);
  return {color: colourFor(a), weight: flagged ? 2.5 : 1.5, opacity: flagged ? 0.75 : 0.3};
}
function vectorFor(a) {
  if (!topRole(a) || !a.gs_kt || a.gs_kt < 60 || a.track_deg == null || a.on_ground) return null;
  const d = a.gs_kt * 3 / 60, t = a.track_deg * Math.PI / 180;
  return [[a.lat, a.lon], [a.lat + d * Math.cos(t) / 60,
    a.lon + d * Math.sin(t) / (60 * Math.cos(a.lat * Math.PI / 180))]];
}
function popup(a) {
  const c = a.ctx || {}, h = a.heard;
  return `<b>${esc(name(a))}</b> ${esc(a.desc || a.type || '')}<br>`
    + (c.where ? `📍 <b>${esc(c.where)}</b><br>` : '')
    + `${esc(c.alt || '')}${c.motion ? ' · ' + esc(c.motion) : ''}<br>`
    + (c.status_text ? `🧭 ${esc(c.status_text)}<br>` : '')
    + ((a.zone_names || []).length ? `🛡 In ${esc(a.zone_names.join(', '))}<br>` : '')
    + (h ? `📻 ${esc(h.icao)} ${fmtTime(h.at)}: “${esc(h.text)}”<br>` : '')
    + `<a href="${esc(a.url)}" target="_blank" rel="noopener">globe.adsbexchange.com</a>`;
}
const markers = {}, trails = {}, vectors = {};
let lastAll = [];
function refreshIcons() { for (const a of lastAll) if (markers[a.hex]) markers[a.hex].setIcon(icon(a)); }
function drawAircraft(rows) {
  lastAll = rows;
  const seen = new Set();
  for (const a of rows) {
    if (a.lat == null) continue;
    seen.add(a.hex);
    const flagged = !!topRole(a);
    if (markers[a.hex]) {
      markers[a.hex].setLatLng([a.lat, a.lon]).setIcon(icon(a)).setPopupContent(popup(a));
    } else {
      markers[a.hex] = L.marker([a.lat, a.lon], {icon: icon(a), zIndexOffset: flagged ? 1000 : 0})
        .addTo(map).bindPopup(popup(a));
      markers[a.hex].on('click', () => select(a.hex, false));
    }
    // Callsign labels on the aircraft that matter, so the map reads at a glance.
    if (flagged && !markers[a.hex].getTooltip()) {
      markers[a.hex].bindTooltip(esc(name(a)), {permanent: true, direction: 'right', offset: [10, 0], className: 'lbl'});
    } else if (!flagged && markers[a.hex].getTooltip()) {
      markers[a.hex].unbindTooltip();
    } else if (flagged) {
      markers[a.hex].setTooltipContent(esc(name(a)));
    }
    const tr = a.trail || [];
    if (tr.length >= 2) {
      if (trails[a.hex]) trails[a.hex].setLatLngs(tr).setStyle(trailStyle(a));
      else trails[a.hex] = L.polyline(tr, trailStyle(a)).addTo(map);
    } else if (trails[a.hex]) { map.removeLayer(trails[a.hex]); delete trails[a.hex]; }
    const vec = vectorFor(a);
    if (vec) {
      const st = {color: colourFor(a), weight: 1.5, opacity: 0.8, dashArray: '3,5'};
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

/* -------------------------------------------------------------- aircraft */
function interestRows(d) {
  const out = [], seen = new Set();
  for (const a of [].concat(d.military || [], d.flagged || [])) {
    if (seen.has(a.hex)) continue;
    seen.add(a.hex); out.push(a);
  }
  const rank = a => (topRole(a) === 'emergency' ? 0 : a.in_zone ? 1 : a.military ? 2 : 3);
  return out.sort((x, y) => rank(x) - rank(y) || (x.dist_nm || 999) - (y.dist_nm || 999));
}
function cardClass(a) {
  return {emergency: 'emg', watch: 'watch', military: 'mil', special: 'spec', probable: 'prob', notable: 'note'}[topRole(a)] || '';
}
function acCard(a) {
  const c = a.ctx || {}, h = a.heard, sel = S.selected === a.hex;
  const pills = [];
  if (c.status && ['inbound', 'outbound', 'ground'].includes(c.status))
    pills.push(`<span class="pill ${c.status}">${c.status === 'ground' ? 'on ground' : c.status}</span>`);
  for (const z of (a.zone_names || [])) pills.push(`<span class="pill zone">${esc(z)}</span>`);
  if (a.squawk && ['7500', '7600', '7700'].includes(a.squawk)) pills.push(`<span class="pill zone">SQ ${esc(a.squawk)}</span>`);
  const seen = a.last_seen ? ago(a.last_seen) : '';
  let tl = '';
  if (sel) {
    const items = S.timeline[a.hex];
    tl = `<div class="tl">${items == null ? '<div class="muted">Loading timeline…</div>'
      : items.length ? items.map(i => `<div><span class="tm">${fmtTime(i.at)}</span>${esc(i.icon || '')} ${esc(i.text)}</div>`).join('')
      : '<div class="muted">Nothing logged yet for this sortie.</div>'}</div>`
      + `<div class="links"><a href="${esc(a.url)}" target="_blank" rel="noopener">globe.adsbexchange.com ↗</a></div>`;
  }
  return `<div class="ac ${cardClass(a)} ${sel ? 'sel' : ''}" data-hex="${esc(a.hex)}">
    <div class="hd"><span class="cs">${esc(name(a))}</span><span class="ty">${esc(a.desc || a.type || 'unidentified')}</span>${pills.join('')}</div>
    <div class="where">📍 <b>${esc(c.where || 'position unknown')}</b>${c.alt ? ' · ' + esc(c.alt) : ''}</div>
    ${c.motion ? `<div class="meta">${esc(c.motion)}</div>` : ''}
    ${c.status_text ? `<div class="meta">🧭 ${esc(c.status_text)}</div>` : ''}
    ${c.next ? `<div class="next">⏩ ${esc(c.next)}</div>` : ''}
    ${h ? `<div class="heard">📻 ${esc(h.icao)} ${fmtTime(h.at)}: “${esc(h.text)}”</div>` : ''}
    ${a.title || a.reasons ? `<div class="why">${esc(a.title || '')}${a.title && a.reasons ? ' · ' : ''}${esc(a.reasons || '')}${seen ? ' · seen ' + seen : ''}</div>` : ''}
    ${tl}</div>`;
}
function renderAircraft() {
  const d = S.board;
  if (!d) return;
  const rows = interestRows(d);
  $('cntAircraft').textContent = rows.length || '';
  $('interest').innerHTML = rows.length ? rows.map(acCard).join('')
    : '<div class="empty">Nothing military or unusual in range right now.</div>';
  const f = ($('acFilter').value || '').trim().toUpperCase();
  const all = (d.all || []).filter(a => !f || [a.ident, a.reg, a.type, a.hex].some(x => (x || '').toUpperCase().includes(f)));
  $('allCount').textContent = `(${(d.all || []).length})`;
  $('all').innerHTML = all.slice(0, 150).map(a => {
    const c = a.ctx || {};
    return `<div class="row-ac" data-hex="${esc(a.hex)}"><span class="l">${esc(name(a))} <span class="muted">${esc(a.type || '')}</span></span>`
      + `<span class="r">${esc(c.alt || '')}${c.where_short ? ' · ' + esc(c.where_short) : ''}</span></div>`;
  }).join('') || '<div class="empty">Nothing airborne in range.</div>';
}
$('acFilter').addEventListener('input', renderAircraft);

async function select(hex, focusMap = true) {
  S.selected = hex;
  history.replaceState(null, '', '#hex=' + hex);
  refreshIcons();
  renderAircraft();
  const m = markers[hex];
  if (focusMap && m) {
    if (mobile()) setTab('map');
    map.setView(m.getLatLng(), Math.max(map.getZoom(), 11));
    m.openPopup();
  }
  loadTimeline(hex);
}
async function loadTimeline(hex) {
  try {
    const d = await api('api/timeline?hex=' + encodeURIComponent(hex));
    S.timeline[hex] = d.items || [];
  } catch (e) { S.timeline[hex] = []; }
  if (S.selected === hex) renderAircraft();
}
document.addEventListener('click', e => {
  const el = e.target.closest('[data-hex]');
  if (!el || !el.dataset.hex || e.target.closest('a')) return;
  if (el.classList.contains('ac') && S.selected === el.dataset.hex && !mobile()) {
    S.selected = null; history.replaceState(null, '', '#'); refreshIcons(); renderAircraft(); return;
  }
  select(el.dataset.hex, true);
});

// A notification tapped while the app is open navigates the existing window
// to ./#hex=… — a same-page hash change, not a reload — so follow it here.
window.addEventListener('hashchange', () => {
  const m = /hex=([0-9a-f~]+)/i.exec(location.hash);
  if (m && m[1].toLowerCase() !== S.selected) { setTab('aircraft'); select(m[1].toLowerCase(), true); }
});

let deepLinked = false;
async function tickAircraft() {
  try {
    const d = await api('api/aircraft');
    S.board = d;
    drawAircraft(d.all || []);
    renderAircraft();
    $('dot').className = 'dot live';
    $('status').textContent = `${d.tracks} tracked · ${interestRows(d).length} of interest · ${d.source}`;
    if (!deepLinked) {
      deepLinked = true;
      const m = /hex=([0-9a-f~]+)/i.exec(location.hash);
      if (m) { setTab('aircraft'); select(m[1].toLowerCase(), true); }
    }
    if (S.selected && Math.random() < 0.25) loadTimeline(S.selected);
  } catch (e) {
    $('dot').className = 'dot bad';
    $('status').textContent = e.message;
  }
}

/* ----------------------------------------------------------------- radio */
const STATIONS = [];
function renderStations() {
  $('stations').innerHTML = ['ALL'].concat(STATIONS).map(s =>
    `<span class="chip ${(s === 'ALL' ? S.stations.size === 0 : S.stations.has(s)) ? 'on' : ''}" data-st="${esc(s)}">${esc(s)}</span>`).join('');
}
$('stations').addEventListener('click', e => {
  const st = e.target.dataset && e.target.dataset.st;
  if (!st) return;
  if (st === 'ALL') S.stations.clear();
  else if (S.stations.has(st)) S.stations.delete(st); else S.stations.add(st);
  renderStations(); renderNotes();
});
$('alertsOnly').addEventListener('change', e => { S.alertsOnly = e.target.checked; renderNotes(); });
$('radioSearch').addEventListener('input', e => { S.search = e.target.value.trim(); renderNotes(); });
let seenNoteKeys = new Set();
function renderNotes() {
  const q = S.search.toLowerCase();
  const rx = q ? new RegExp(q.replace(/[.*+?^${}()|[\]\\]/g, '\\$&'), 'ig') : null;
  const rows = S.notes.filter(n => (S.stations.size === 0 || S.stations.has(n.icao))
    && (!S.alertsOnly || n.tier >= 1 || (n.military || []).length)
    && (!q || (n.text || '').toLowerCase().includes(q) || (n.callsigns || []).some(c => c.callsign.toLowerCase().includes(q))));
  const el = $('notes');
  if (!rows.length) { el.innerHTML = `<div class="empty">${S.notes.length ? 'No calls match.' : 'No radio calls yet.'}</div>`; return; }
  const fresh = new Set();
  el.innerHTML = rows.slice(0, 200).map(n => {
    const key = n.at + n.icao;
    if (seenNoteKeys.size && !seenNoteKeys.has(key)) fresh.add(key);
    const cls = n.tier >= 2 ? 'emg' : (n.tier >= 1 ? 'int' : '');
    let tx = esc(n.text);
    if (rx) tx = tx.replace(new RegExp(esc(q).replace(/[.*+?^${}()|[\]\\]/g, '\\$&'), 'ig'), m => `<mark>${m}</mark>`);
    const mil = (n.military || []).length ? `<span class="mil">🎖 ${esc(n.military.join(', '))}</span>` : '';
    const chips = (n.callsigns || []).map(c => c.hex
      ? `<span class="cchip ln" data-hex="${esc(c.hex)}">${esc(c.callsign)} → ✈</span>`
      : `<span class="cchip">${esc(c.callsign)}</span>`).join('');
    return `<div class="note ${cls} ${fresh.has(key) ? 'fresh' : ''}"><span class="tm">${fmtTime(n.at)}</span>`
      + `<span class="st">${esc(n.icao)}</span>${mil}<span class="tx">${tx}</span>${chips}</div>`;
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
const CAT_ICON = {emergency: '🚨', military: '🎖️', restricted: '🛡️', airspace: '🎯', radio: '📻'};
const CAT_LABEL = {emergency: 'Emergency', military: 'Military', restricted: 'Restricted', airspace: 'Airspace', radio: 'Radio'};
function renderAlertCats() {
  $('alertCats').innerHTML = ['all'].concat(Object.keys(CAT_LABEL)).map(c =>
    `<span class="chip ${(c === 'all' ? S.alertCats.size === 0 : S.alertCats.has(c)) ? 'on' : ''}" data-cat="${c}">${c === 'all' ? 'All' : CAT_ICON[c] + ' ' + CAT_LABEL[c]}</span>`).join('');
}
$('alertCats').addEventListener('click', e => {
  const c = e.target.dataset && e.target.dataset.cat;
  if (!c) return;
  if (c === 'all') S.alertCats.clear(); else if (S.alertCats.has(c)) S.alertCats.delete(c); else S.alertCats.add(c);
  renderAlertCats(); renderAlerts();
});
function renderAlerts(freshIds) {
  const rows = S.alerts.filter(a => S.alertCats.size === 0 || S.alertCats.has(a.category));
  $('alerts').innerHTML = rows.length ? rows.slice(0, 200).map(a =>
    `<div class="al l${a.level} ${freshIds && freshIds.has(a.id) ? 'fresh' : ''}" ${a.hex ? `data-hex="${esc(a.hex)}"` : ''}>`
    + `<div class="ic">${CAT_ICON[a.category] || '•'}</div><div class="bd"><div class="t">${esc(a.title)}</div>`
    + (a.body ? `<div class="b">${esc(a.body)}</div>` : '') + `</div><div class="tm">${fmtTime(a.at)}</div></div>`).join('')
    : '<div class="empty">Nothing yet. Emergencies, military aircraft, restricted-area NOTAMs and flagged radio calls appear here.</div>';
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
      if (S.tab !== 'alerts') { S.unseenAlerts += items.filter(i => i.level >= 1).length; $('cntAlerts').textContent = S.unseenAlerts || ''; }
    }
    S.firstAlerts = false;
    renderAlerts(fresh);
  } catch (e) {}
}
let toastTimer = null;
function toast(item) {
  const el = $('toast');
  el.className = 'toast l' + item.level;
  el.innerHTML = `<b>${esc(item.title)}</b>${item.body ? '<br><span class="muted">' + esc(item.body.split('\n')[0]) + '</span>' : ''}`;
  el.onclick = () => { el.classList.add('hidden'); if (item.hex) select(item.hex, true); else setTab('alerts'); };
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
function paintSound() { $('soundBtn').textContent = S.sound ? '🔊' : '🔕'; }
$('soundBtn').addEventListener('click', () => {
  S.sound = !S.sound; localStorage.setItem('atc.sound', S.sound ? '1' : '0'); paintSound();
  if (S.sound) beep(1);
});

/* ------------------------------------------------------ restricted areas */
function renderRA() {
  const r = S.ra, banner = $('raBanner');
  if (!r || !r.enabled) {
    banner.classList.add('hidden');
    $('ra').innerHTML = '<div class="empty">Restricted-area watch is off (needs NAIPS credentials).</div>';
    return;
  }
  const now = Date.now() / 1000;
  if (r.state === 'active' || r.state === 'today') {
    const w = (r.windows || [])[0];
    const cd = r.state === 'today' && w ? `starts ${until(w.start)}`
      : (r.areas.find(a => a.active && a.until) ? `ends ${until(r.areas.find(a => a.active && a.until).until)}` : '');
    banner.className = 'ra ' + r.state;
    banner.innerHTML = `🛡️ <span>${esc(r.group)}: ${esc(r.headline)}</span><span class="cd">${esc(cd)}</span>`;
  } else banner.className = 'ra hidden';
  const areas = r.areas.map(a => {
    const w = (r.windows || []).find(x => x.areas.includes(a.area));
    const soon = !a.active && w && w.start - now < 86400;
    return `<div class="raa ${a.active ? 'on' : (soon ? 'soon' : '')}"><span class="s">${a.active ? '🔴 ACTIVE' : (soon ? '🟠 later' : '🟢 off')}</span>`
      + `<span class="n">${esc(a.area)}</span> <span class="muted">${esc(a.label)} ${a.conditional ? '(' + esc(a.conditional) + ')' : ''}</span>`
      + `<div class="d">${a.active ? `until ${fmtTime(a.until)} · ${esc(a.limits)}${a.notam ? ' · NOTAM ' + esc(a.notam) : ''}`
        : (w ? `next ${esc(w.start_text)} → ${esc(w.end_text)} · ${esc(w.limits[a.area] || '')}` : 'nothing NOTAM\'d')}</div></div>`;
  }).join('');
  const wins = (r.windows || []).map(w => `<div class="win"><span class="cd">${until(w.start)}</span>`
    + `<b>${esc(w.name)}</b><br>${esc(w.start_text)} → ${esc(w.end_text)}${w.notams.length ? ' · NOTAM ' + esc(w.notams.join(', ')) : ''}</div>`).join('');
  $('ra').innerHTML = `<div class="muted" style="margin-bottom:6px">${esc(r.headline)}${r.checked ? ' · checked ' + fmtTime(r.checked) : ''} · looking ${esc(r.watch_hours)} h ahead</div>`
    + areas + (wins ? `<h2>NOTAM'd activations</h2>${wins}` : '');
  drawZones();
}
async function tickRA() { try { S.ra = await api('api/ra'); renderRA(); } catch (e) {} }

async function tickZoneBoard() {
  try {
    const d = S.board;
    const zones = (d && d.zones) || [];
    $('zones').innerHTML = zones.length ? zones.map(z => {
      const occ = z.occupants.map(a => `<span class="cchip ln" data-hex="${esc(a.hex)}">${esc(name(a))}</span>`).join('');
      const inc = z.incoming.map(i => `<div class="in" data-hex="${esc(i.hex)}">↘ ${esc(i.label)} inbound ~${Math.max(1, Math.round((i.eta_sec || 0) / 60))} min</div>`).join('');
      return `<div class="zn" style="--c:${esc(z.color)}"><span class="al2">${esc(z.alt)} · ${z.count} ac</span><span class="nm">${esc(z.name)}</span>`
        + (occ || inc ? `<div class="oc">${occ}</div>${inc}` : '<div class="clr">clear</div>') + '</div>';
    }).join('') : '<div class="empty">No zones enabled.</div>';
  } catch (e) {}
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
    ? (standalone() ? 'Installed ✓ — running as a home-screen app.'
      : 'In Safari tap <b>Share</b> → <b>Add to Home Screen</b>, then open ATC Ops from the home screen. iPhone only allows notifications from an installed app.')
    : 'In Chrome or Edge use <b>Install app</b> in the address bar (or menu → Install). Notifications also work from a normal tab.';
  try { PUSH = await api('api/push/config'); } catch (e) { PUSH = null; }
  const sub = await currentSub();
  let mine = null;
  if (sub) { try { mine = await api('api/push/status', {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({endpoint: sub.endpoint})}); } catch (e) {} }
  const chosen = new Set((mine && mine.subscribed ? mine.categories : (PUSH && PUSH.defaults)) || []);
  $('pushCats').innerHTML = PUSH ? Object.entries(PUSH.categories).map(([k, v]) =>
    `<label><input type="checkbox" value="${esc(k)}" ${chosen.has(k) ? 'checked' : ''}> ${CAT_ICON[k] || ''} <b>${esc(CAT_LABEL[k] || k)}</b> — <span class="muted">${esc(v)}</span></label>`).join('') : '';
  let intro = '', can = true;
  if (!PUSH || !PUSH.enabled) { intro = PUSH && PUSH.reason ? PUSH.reason : 'Push notifications are not available on this server.'; can = false; }
  else if (!window.isSecureContext) { intro = 'Notifications need the app opened over HTTPS — use the Tailscale https:// address (see README → Web app).'; can = false; }
  else if (!('serviceWorker' in navigator) || !('PushManager' in window)) {
    intro = isIOS && !standalone() ? 'Add ATC Ops to your home screen first (below), then open it from there.' : 'This browser does not support web push.'; can = false;
  } else intro = sub && mine && mine.subscribed ? 'This device is subscribed. Choose what to be told about:' : 'Choose what to be told about, then turn notifications on.';
  $('pushIntro').textContent = intro;
  $('pushOn').disabled = !can; $('pushTest').disabled = !(sub && mine && mine.subscribed); $('pushOff').disabled = !sub;
  $('pushOn').textContent = sub && mine && mine.subscribed ? 'Save choices' : 'Turn on notifications';
  $('pushMsg').textContent = '';
}
$('bellBtn').addEventListener('click', openSheet);
$('sheetClose').addEventListener('click', () => $('sheet').classList.add('hidden'));
$('sheet').addEventListener('click', e => { if (e.target.id === 'sheet') $('sheet').classList.add('hidden'); });
const chosenCats = () => Array.from(document.querySelectorAll('#pushCats input:checked')).map(i => i.value);
$('pushOn').addEventListener('click', async () => {
  try {
    const perm = await Notification.requestPermission();
    if (perm !== 'granted') { $('pushMsg').textContent = 'Notifications were not allowed. Enable them in Settings for this app.'; return; }
    let sub = await currentSub();
    if (!sub) sub = await swReg.pushManager.subscribe({userVisibleOnly: true, applicationServerKey: b64uToBytes(PUSH.publicKey)});
    await api('api/push/subscribe', {method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({subscription: sub.toJSON(), categories: chosenCats(), label: (isIOS ? 'iPhone' : navigator.platform || 'browser')})});
    $('pushMsg').textContent = '✅ Saved. You will be notified about: ' + chosenCats().map(c => CAT_LABEL[c] || c).join(', ');
    $('pushTest').disabled = false; $('pushOff').disabled = false; $('pushOn').textContent = 'Save choices';
  } catch (e) { $('pushMsg').textContent = '⚠ ' + e.message; }
});
$('pushTest').addEventListener('click', async () => {
  const sub = await currentSub();
  if (!sub) return;
  try {
    await api('api/push/test', {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({endpoint: sub.endpoint})});
    $('pushMsg').textContent = 'Test sent — it should arrive within a few seconds.';
  } catch (e) { $('pushMsg').textContent = '⚠ ' + e.message; }
});
$('pushOff').addEventListener('click', async () => {
  const sub = await currentSub();
  if (sub) {
    try { await api('api/push/unsubscribe', {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({endpoint: sub.endpoint})}); } catch (e) {}
    try { await sub.unsubscribe(); } catch (e) {}
  }
  $('pushMsg').textContent = 'Notifications turned off on this device.';
  $('pushTest').disabled = true; $('pushOff').disabled = true; $('pushOn').textContent = 'Turn on notifications';
});
if ('serviceWorker' in navigator && window.isSecureContext) {
  navigator.serviceWorker.register('sw.js').then(r => { swReg = r; }).catch(() => {});
}

/* ------------------------------------------------------------------ boot */
paintSound(); renderStations(); renderAlertCats();
if (!mobile()) setTab('aircraft');
tickAircraft(); setInterval(tickAircraft, 5000);
tickNotes(); setInterval(tickNotes, 6000);
tickAlerts(); setInterval(tickAlerts, 5000);
tickRA(); setInterval(tickRA, 30000); setInterval(renderRA, 30000);
loadZones(); setInterval(loadZones, 60000);
setInterval(tickZoneBoard, 5000); setTimeout(tickZoneBoard, 1500);
document.addEventListener('visibilitychange', () => { if (!document.hidden) { tickAircraft(); tickNotes(); tickAlerts(); tickRA(); } });
window.addEventListener('resize', () => map.invalidateSize());
