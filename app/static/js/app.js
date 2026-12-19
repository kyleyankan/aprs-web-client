import { HEARD_LABELS, LINK_COLORS, MapView, maidenhead } from "./map.js";
import { COMMON_SYMBOLS, symbolHtml, symbolName } from "./symbols.js";

const $ = (sel) => document.querySelector(sel);
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c]);

// ----- callsign links: a callsign or object name anywhere on the page opens its Stations page.
// callLink() makes the button; one click handler (below, in the capture phase so a clickable
// row around it does not also act) opens it. Use it for a value known to name a station, object
// or item; for an addressee or path entry that may be an alias, group or service, use
// callOrText() or pathLinks().
function callLink(name, label = name) {
  return `<button type="button" class="link call-link" data-call-link="${esc(name)}" title="Open ${esc(name)} on the Stations page">${esc(label)}</button>`;
}
// Generic path aliases, q-constructs and internet markers (as packet_info._ALIAS_RE on the server).
const PATH_ALIAS_RE = /^(WIDE\d?|TRACE\d?|RELAY|TEMP\d?|ECHO|GATE|NCA|SGATE|RFONLY|NOGATE|NOHOP|TCPIP|TCPXX|Q[A-Z]{2})(-\d{1,2})?$/i;
// Shaped like an amateur callsign with an optional SSID (W1AW, N0TEST-7, 9M2ABC), not a service
// name (ANSRVR), group (HOTG), bulletin (BLN1) or alias (WIDE1-1).
const CALL_RE = /^(?:[A-Z]{1,2}|[0-9][A-Z][A-Z]?|[A-Z][0-9])[0-9][A-Z]{1,4}(?:-(?:1[0-5]|[0-9]))?$/i;
// ...or a name the app knows as a station (a tactical call such as EOC, or a digipeater's alias-free name).
const isCallsign = (s) => !!s && !PATH_ALIAS_RE.test(s) && (CALL_RE.test(s) || !!state?.stations?.has(s));
const callOrText = (s) => (isCallsign(s) ? callLink(s) : esc(s));
// A comma-separated digipeater path with its callsigns as links. "*" (repeated) is kept as text;
// the entry after qAC, qAX, qAS or qAZ is an APRS-IS server, not a station.
function pathLinks(path) {
  let server = false;
  return String(path || "").split(",").map((p) => {
    const call = p.replace(/\*$/, "");
    const html = !server && isCallsign(call) ? callLink(call, p) : esc(p); // the "*" stays with its call
    server = /^qA[CXSZ]$/i.test(call);
    return html;
  }).join(",");
}
// Server-written prose ("via N0TEST-3, W1AW-1", "via internet, gated by W1AW-10") with its
// callsigns as links; everything else escaped.
const textCallLinks = (s) => String(s ?? "").split(/([A-Za-z0-9/-]+)/).map((t, i) => (i % 2 && isCallsign(t) ? callLink(t) : esc(t))).join("");
// The packet inspector's hops: the entry after qAC, qAX, qAS or qAZ is an APRS-IS server.
const isServerHop = (hops, i) => i > 0 && /^qA[CXSZ]$/i.test(hops[i - 1]?.call || "");

const state = {
  status: null,
  stations: new Map(),
  selected: null,
  messages: new Map(), // id -> message
  activePeer: null,
  bulletins: new Map(),
  objects: new Map(),
  packets: [],
  view: "map",
  seenBulletins: Number(localStorage.getItem("seenBulletins") || 0),
};

// Display units, one choice for the whole app, kept in this browser: "us" (miles, °F, mph, in)
// or "metric" (km, °C, km/h, mm). The server always works in km.
state.units = localStorage.getItem("wxUnits") === "metric" ? "metric" : "us";
const metric = () => state.units === "metric";
const KM_PER_MI = 1.609344;
const distUnit = () => (metric() ? "km" : "mi");
const uDist = (km) => (metric() ? km : km / KM_PER_MI);
// "4.7 mi", "18.8 mi", "112 mi"
const fmtDist = (km) => { const v = uDist(km); return `${v < 100 ? v.toFixed(1) : Math.round(v).toLocaleString()} ${distUnit()}`; };
// A setting the server keeps in whole km, shown and typed in the display unit. The field remembers
// the km it was filled from, so one left alone gives back exactly that, not a rounded round trip.
const kmShown = (km) => String(metric() ? km : Math.round(km / KM_PER_MI));
const kmMax = (km) => String(metric() ? km : Math.floor(km / KM_PER_MI)); // the most that still fits
const kmAttrs = (km) => `value="${kmShown(km)}" data-km="${km}" data-shown="${kmShown(km)}"`;
function fillKm(el, km) { el.value = el.dataset.shown = kmShown(km); el.dataset.km = km; }
function readKm(el) {
  if (el.dataset.shown !== undefined && el.value === el.dataset.shown) return Number(el.dataset.km);
  return metric() ? Number(el.value) : Math.round(Number(el.value) * KM_PER_MI);
}

// ------------------------------------------------------------------ utils
async function api(path, opts = {}) {
  const res = await fetch(path, {
    headers: opts.body ? { "Content-Type": "application/json" } : {},
    ...opts,
    body: opts.body ? JSON.stringify(opts.body) : undefined,
  });
  if (!res.ok) {
    let msg = res.statusText;
    try {
      const j = await res.json();
      msg = typeof j.detail === "string" ? j.detail : j.detail?.map((d) => `${d.loc?.slice(-1)[0]}: ${d.msg}`).join("; ") || msg;
    } catch { /* not json */ }
    throw new Error(msg);
  }
  return res.status === 204 ? null : res.json();
}

function toast(msg, err = false) {
  const el = document.createElement("div");
  el.className = "toast" + (err ? " err" : "");
  el.textContent = msg;
  $("#toasts").appendChild(el);
  setTimeout(() => el.remove(), err ? 6000 : 3000);
}

function ago(ts) {
  const s = (Date.now() - new Date(ts).getTime()) / 1000;
  if (s < 60) return `${Math.max(0, Math.floor(s))}s`;
  if (s < 3600) return `${Math.floor(s / 60)}m`;
  if (s < 86400) return `${Math.floor(s / 3600)}h`;
  return `${Math.floor(s / 86400)}d`;
}
const fmtTime = (ts) => new Date(ts).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", second: "2-digit" });
const fmtDateTime = (ts) => new Date(ts).toLocaleString([], { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit" });
const fmtCoord = (lat, lon) => `${Math.abs(lat).toFixed(5)}°${lat >= 0 ? "N" : "S"} ${Math.abs(lon).toFixed(5)}°${lon >= 0 ? "E" : "W"}`;

// In-page confirmation. Native confirm() is suppressed in some embedded
// browsers (it returns false without showing anything), so never use it.
function askConfirm(message, okLabel = "OK", danger = false) {
  return new Promise((resolve) => {
    const overlay = document.createElement("div");
    overlay.className = "modal-overlay";
    overlay.innerHTML = `<div class="modal" role="dialog" aria-modal="true">
      <p></p>
      <div class="modal-actions">
        <button type="button" data-a="cancel">Cancel</button>
        <button type="button" data-a="ok" class="${danger ? "danger-solid" : "primary"}"></button>
      </div></div>`;
    overlay.querySelector("p").textContent = message;
    overlay.querySelector("[data-a=ok]").textContent = okLabel;
    const done = (v) => { overlay.remove(); document.removeEventListener("keydown", onKey, true); resolve(v); };
    const onKey = (e) => {
      if (e.key === "Escape") { e.stopPropagation(); done(false); }
      else if (e.key === "Enter") { e.preventDefault(); done(true); }
    };
    overlay.addEventListener("click", (e) => {
      if (e.target === overlay || e.target.dataset.a === "cancel") done(false);
      else if (e.target.dataset.a === "ok") done(true);
    });
    document.addEventListener("keydown", onKey, true);
    document.body.appendChild(overlay);
    overlay.querySelector("[data-a=ok]").focus();
  });
}

// ---------------------------------------------------------- source filter
// Limit every page to what was heard on (or sent through) chosen connections.
// state.sources: null = all, else a Set of connection ids.
state.sources = (() => {
  try { const v = JSON.parse(localStorage.getItem("sources") || "null"); return v ? new Set(v) : null; } catch { return null; }
})();
const connections = () => state.status?.tncs || [];
const connName = (id) => (connections().find((t) => t.id === id) || {}).name || id;
// Does a comma-separated "via" list (or heard_on map) include a selected source?
function viaMatch(via) {
  if (!state.sources) return true;
  if (via == null || via === "") return false;
  const ids = typeof via === "string" ? via.split(",") : Object.keys(via);
  return ids.some((id) => state.sources.has(id));
}
const viaLabel = (via) => (via || "").split(",").filter(Boolean).map(connName).join(", ");
// "heard on VHF, APRS-IS" for a message or bulletin: said only when there is more than one
// connection to tell apart.
const viaNote = (via, verb = "heard on") => (connections().length > 1 && via ? `${verb} ${viaLabel(via)}` : "");
const sourcesParam = () => (state.sources ? `&via=${encodeURIComponent([...state.sources].join(","))}` : "");

function renderSourceFilter() {
  const list = connections();
  const wrap = $("#src-filter");
  wrap.hidden = list.length < 2;
  if (list.length < 2) { if (state.sources) { state.sources = null; localStorage.removeItem("sources"); } return; }
  // Forget ids of connections that no longer exist.
  if (state.sources) {
    const valid = [...state.sources].filter((id) => list.some((t) => t.id === id));
    state.sources = valid.length && valid.length < list.length ? new Set(valid) : null;
  }
  const sel = state.sources;
  $("#src-btn").textContent = `Sources: ${sel ? [...sel].map(connName).join(", ") : "All"} ▾`;
  $("#src-btn").classList.toggle("filtered", !!sel);
  $("#src-menu").innerHTML = list.map((t) => `
    <label><input type="checkbox" data-src="${esc(t.id)}" ${!sel || sel.has(t.id) ? "checked" : ""}>
      ${esc(t.name)} <span class="small muted">${t.kind === "aprsis" ? "APRS-IS" : "KISS"}${t.enabled ? "" : " · disabled"}</span></label>`).join("")
    + `<button type="button" class="link" data-src-all>Show all</button>`;
}
$("#src-btn").addEventListener("click", (e) => { e.stopPropagation(); $("#src-menu").hidden = !$("#src-menu").hidden; });
document.addEventListener("click", (e) => { if (!e.target.closest("#src-filter")) $("#src-menu").hidden = true; });
$("#src-menu").addEventListener("change", () => {
  const checked = [...document.querySelectorAll("#src-menu [data-src]")].filter((c) => c.checked).map((c) => c.dataset.src);
  setSources(checked.length === connections().length || !checked.length ? null : new Set(checked));
});
$("#src-menu").addEventListener("click", (e) => { if (e.target.dataset.srcAll !== undefined) setSources(null); });
function setSources(sel) {
  state.sources = sel;
  if (sel) localStorage.setItem("sources", JSON.stringify([...sel])); else localStorage.removeItem("sources");
  renderSourceFilter();
  applyFilter(); renderConversations(); renderBulletins(); renderPackets();
  if (state.view === "stations") { renderStationsList(); stpRefreshSoon(0); }
  if (state.view === "stats") loadStats();
  if ($("#show-links").checked) loadLinks();
}

// ------------------------------------------------------------ path picker
// A compact "which digipeater path" control. value(): null = station default,
// "" = direct (no digis), otherwise a comma-separated path.
const PATH_PRESETS = ["WIDE1-1", "WIDE1-1,WIDE2-1", "WIDE2-1", "WIDE2-2"];
function makePathPicker(el, { allowDefault = true } = {}) {
  el.innerHTML = `<select></select><input placeholder="e.g. WIDE1-1,WIDE2-1" hidden maxlength="80">`;
  const sel = el.querySelector("select"), inp = el.querySelector("input");
  const fill = () => {
    const def = state.status?.path ?? "";
    sel.innerHTML = (allowDefault ? `<option value="__default">Default (${esc(def || "direct")})</option>` : "")
      + `<option value="">Direct (no digipeaters)</option>`
      + PATH_PRESETS.map((p) => `<option value="${p}">${p}</option>`).join("")
      + `<option value="__custom">Custom…</option>`;
  };
  fill();
  const picker = {
    refresh() { const v = picker.value(); fill(); picker.set(v); },
    value() {
      if (sel.value === "__default") return null;
      if (sel.value === "__custom") return inp.value.split(",").map((x) => x.trim().toUpperCase()).filter(Boolean).join(",");
      return sel.value;
    },
    set(v) {
      if (v == null && allowDefault) { sel.value = "__default"; inp.hidden = true; return; }
      v = v ?? "";
      if ([...sel.options].some((o) => o.value === v)) { sel.value = v; inp.hidden = true; }
      else { sel.value = "__custom"; inp.value = v; inp.hidden = false; }
    },
  };
  sel.addEventListener("change", () => { inp.hidden = sel.value !== "__custom"; if (!inp.hidden) inp.focus(); el.dispatchEvent(new Event("input", { bubbles: true })); });
  inp.addEventListener("input", () => el.dispatchEvent(new Event("input", { bubbles: true })));
  pathPickers.push(picker);
  return picker;
}
const pathPickers = [];

// Which connection to transmit on. value(): null = all with Transmit ticked, else a connection id.
function makeConnPicker(el) {
  el.innerHTML = `<select></select>`;
  const sel = el.querySelector("select");
  const picker = {
    refresh() {
      const v = sel.value;
      const tx = connections().filter((t) => t.enabled && t.transmit);
      sel.innerHTML = `<option value="">All${tx.length ? ` (${tx.map((t) => esc(t.name)).join(" + ")})` : ""}</option>`
        + tx.map((t) => `<option value="${esc(t.id)}">${esc(t.name)} only</option>`).join("");
      sel.value = [...sel.options].some((o) => o.value === v) ? v : "";
      el.hidden = tx.length < 2; // nothing to choose with a single transmitter
    },
    value() { return sel.value || null; },
    set(v) { sel.value = v && [...sel.options].some((o) => o.value === v) ? v : ""; },
  };
  sel.addEventListener("change", () => el.dispatchEvent(new Event("input", { bubbles: true })));
  pathPickers.push(picker);
  return picker;
}
const pathLabel = (p) => (p == null ? "default path" : p === "" ? "direct" : p);

// ------------------------------------------------------------------- tabs
const isPhone = () => window.matchMedia("(max-width: 760px)").matches;

// ---------------------------------------------------------------- plugins
// The Plugins page: what was found, what is running, and what each one says about itself.
let pluginsTimer = null;
const PLUGIN_STATE = {
  running: '<span class="pill ok">running</span>',
  failed: '<span class="pill bad">not running</span>',
  off: '<span class="pill">off</span>',
};
const PLUGIN_INTERNET = {
  required: '<span class="pill warn" title="This plugin does nothing without an internet connection">🌐 needs internet</span>',
  optional: '<span class="pill" title="This plugin does more with an internet connection, and still works without one">🌐 uses internet</span>',
  none: '<span class="pill ok" title="This plugin works on a station with no internet connection">📻 no internet needed</span>',
  unknown: '<span class="pill bad" title="This plugin does not say whether it uses the internet, so it is not started">❔ internet use not stated</span>',
};
// A plugin that reaches past the plugin API (ctx.station) says so by being marked.
const PLUGIN_INTERNALS = '<span class="pill warn" title="This plugin uses the app\'s internals (ctx.station), which are not part of the plugin API: an update of the app can break it. See docs/plugins.md">⚠ uses app internals</span>';
async function loadPlugins() {
  let data;
  try { data = await api("/api/plugins"); } catch { return; }
  $("#plugins-list").innerHTML = data.plugins.length ? data.plugins.map((p) => {
    const facts = Object.entries(p.status || {}).map(([k, v]) => `<div><span class="muted">${esc(k)}:</span> ${esc(String(v))}</div>`).join("");
    const trouble = [
      p.error && `<div class="bad-text">${esc(p.error)}</div>`,
      p.last_error && `<div class="bad-text">Last error: ${esc(p.last_error)}${p.errors > 1 ? ` (${p.errors} in all)` : ""}</div>`,
      p.dropped ? `<div class="bad-text">${p.dropped} events dropped: the plugin is not keeping up</div>` : "",
    ].filter(Boolean).join("");
    const how = p.state === "off" ? `<div class="muted">Add <code>${esc(p.name)}</code> to <code>PLUGINS=</code> in <code>.env</code> to switch it on.</div>` : "";
    const net = PLUGIN_INTERNET[p.internet] || "";
    return `<div class="plugin">
      <div class="plugin-head"><b>${esc(p.title)}</b> <code>${esc(p.name)}</code> ${PLUGIN_STATE[p.state] || ""} ${net} ${p.internals ? PLUGIN_INTERNALS : ""}
        <span class="small muted">${esc(p.source)}</span></div>
      ${p.description ? `<div class="small">${esc(p.description)}</div>` : ""}
      ${p.internet_note ? `<div class="small muted">🌐 ${esc(p.internet_note)}</div>` : ""}
      <div class="small plugin-facts">${facts}${trouble}${how}</div></div>`;
  }).join("") : '<span class="muted">No plugins found.</span>';
}

function showView(name) {
  state.view = name;
  document.querySelectorAll(".tab[data-view]").forEach((t) => t.classList.toggle("active", t.dataset.view === name));
  syncMoreBtn();
  document.querySelector(".tabs").classList.remove("open");
  document.querySelectorAll(".view").forEach((v) => v.classList.toggle("active", v.id === `view-${name}`));
  if (name === "map") map.redraw();
  if (name === "messages" && state.activePeer) markRead(state.activePeer);
  if (name === "bulletins") {
    state.seenBulletins = Date.now();
    localStorage.setItem("seenBulletins", String(state.seenBulletins));
    updateBulletinBadge();
  }
  if (name === "packets") renderPackets();
  if (name === "stations") stpShow();
  if (name === "settings" && !cfgDirty()) loadConfig();
  clearInterval(pluginsTimer);
  if (name === "plugins") { loadPlugins(); pluginsTimer = setInterval(loadPlugins, 15000); }
  clearInterval(statsTimer);
  if (name === "stats") { loadStats(); statsTimer = setInterval(loadStats, 30000); }
  clearInterval(wxTimer);
  if (name === "weather") { loadWeather(); wxTimer = setInterval(loadWeather, 60000); }
  if (name === "offline") { loadLayers(); if (!$("#dl-north").value) useMapView(); }
}
document.querySelectorAll(".tab[data-view]").forEach((t) => t.addEventListener("click", () => showView(t.dataset.view)));
// "More" stands in for whichever page from its menu is open: the sheet of the phone's bottom
// bar, or on a desktop the tabs that did not fit across the header.
function syncMoreBtn() {
  const menu = isPhone() ? "#tabs-more" : "#tabs-spill";
  const inMore = document.querySelector(`${menu} .tab[data-view="${state.view}"]`);
  $("#more-btn").classList.toggle("active", !!inMore);
  const label = inMore ? inMore.textContent.replace(/[^\p{L}\p{N} ]/gu, "").trim().split("  ")[0] : "More";
  if ($("#more-label").textContent === label) return;
  $("#more-label").textContent = label;
  queueFitTabs(); // a longer name on the button leaves less room for the tabs
}

// Desktop header: keep as many tabs in the row as fit, and move the rest, from the right,
// into the "More" menu.  Nothing is ever cut off or left to scroll out of sight.
const TAB_ORDER = [...document.querySelectorAll(".tabs .tab[data-view]")].map((tab) => ({ tab, extra: !!tab.closest("#tabs-more") }));
function fitTabs() {
  const tabs = document.querySelector(".tabs"), more = $("#tabs-more"), spill = $("#tabs-spill"), btn = $("#more-btn");
  for (const { tab, extra } of TAB_ORDER) { if (extra) more.appendChild(tab); else tabs.insertBefore(tab, more); } // as written in the page
  tabs.classList.remove("spilled", "tight");
  if (!isPhone()) {
    const inRow = TAB_ORDER.map((t) => t.tab);
    const edge = () => tabs.getBoundingClientRect().right + 0.5;
    const last = () => (tabs.classList.contains("spilled") ? btn : inRow.at(-1)).getBoundingClientRect().right;
    while (inRow.length && last() > edge()) {
      tabs.classList.add("spilled");
      spill.prepend(inRow.pop());
    }
    tabs.classList.toggle("tight", !inRow.length);
    spill.style.left = `${btn.offsetLeft}px`;
  }
  if (!tabs.classList.contains("spilled")) tabs.classList.remove("open");
  syncMoreBtn();
}
let fitQueued = false;
function queueFitTabs() {
  if (fitQueued) return;
  fitQueued = true;
  setTimeout(() => { fitQueued = false; fitTabs(); }, 30); // a timer, not a frame: it also runs in a background tab
}
// The room for tabs changes with the window, and with what sits beside them in the header
// (the connection status text, the Sources button); a tab's own width changes with its badge.
new ResizeObserver(queueFitTabs).observe(document.querySelector(".tabs"));
for (const badge of document.querySelectorAll(".tabs .badge")) {
  new MutationObserver(queueFitTabs).observe(badge, { attributes: true, attributeFilter: ["hidden"], childList: true, characterData: true, subtree: true });
}
window.addEventListener("resize", queueFitTabs);
document.fonts?.ready.then(queueFitTabs);
fitTabs(); // now, not at the next frame: a page opened in a background tab draws no frames

$("#more-btn").addEventListener("click", (e) => { e.stopPropagation(); document.querySelector(".tabs").classList.toggle("open"); });
document.addEventListener("click", (e) => { if (!e.target.closest(".tabs")) document.querySelector(".tabs").classList.remove("open"); });

// Phone: the station list is a drawer over the map, the layer controls a pop-out.
function setDrawer(open) {
  $("#map-side").classList.toggle("open", open);
  $("#side-handle").setAttribute("aria-expanded", String(open));
}
$("#side-handle").addEventListener("click", () => setDrawer(!$("#map-side").classList.contains("open")));
$("#map-opts-btn").addEventListener("click", (e) => {
  e.stopPropagation();
  const open = $("#map-opts").classList.toggle("open");
  $("#map-opts-btn").setAttribute("aria-expanded", String(open));
});
document.addEventListener("click", (e) => { if (!e.target.closest("#map-opts")) $("#map-opts").classList.remove("open"); });
$("#map").addEventListener("pointerdown", () => { if (isPhone()) setDrawer(false); });

// ----------------------------------------------------------------- status
// A warning hidden by the operator stays hidden until the problem goes away and comes back.
const warningKey = (w) => `${w.kind}:${w.conn}:${w.since}`;
const hiddenWarnings = () => JSON.parse(localStorage.getItem("hiddenWarnings") || "[]");
$("#health-hide").addEventListener("click", () => {
  localStorage.setItem("hiddenWarnings", JSON.stringify((state.status?.warnings || []).map(warningKey)));
  renderStatus();
});

function renderStatus() {
  const s = state.status;
  if (!s) return;
  $("#mycall").textContent = s.mycall;
  if (/^(N0CALL|NOCALL)$/i.test(s.mycall || "")) { delete $("#mycall").dataset.callLink; $("#mycall").removeAttribute("title"); }
  else { $("#mycall").dataset.callLink = s.mycall; $("#mycall").title = `Open ${s.mycall} on the Stations page`; }
  document.title = `APRS · ${s.mycall}`;
  const el = $("#tnc-status");
  el.classList.toggle("up", s.tnc_connected);
  el.classList.toggle("down", !s.tnc_connected);
  const many = (s.tncs_enabled || 0) > 1;
  if (many) {
    el.classList.toggle("up", s.tncs_up === s.tncs_enabled);
    el.classList.toggle("down", s.tncs_up === 0);
    el.querySelector(".label").textContent = `TNCs ${s.tncs_up}/${s.tncs_enabled} connected`;
  } else {
    el.querySelector(".label").textContent = s.tnc_connected
      ? `TNC ${s.tnc_host}:${s.tnc_port}`
      : (s.tncs_enabled === 0 ? "No TNC enabled" : `TNC offline (${s.tnc_host}:${s.tnc_port})`);
  }
  el.title = (s.tncs || []).map((t) => `${t.name}: ${t.host}:${t.port} ch ${t.kiss_port} — ${!t.enabled ? "disabled" : t.connected ? "connected" : "offline" + (t.error ? ` (${t.error})` : "")}${t.enabled && !t.transmit ? ", receive only" : ""}`).join("\n");
  // Connected is not the same as working: a radio gone quiet, or nobody repeating us.
  const warnings = s.warnings || [];
  if (warnings.length) {
    el.classList.remove("up");
    el.querySelector(".label").textContent += ` · ⚠ ${warnings.map((w) => (w.kind === "quiet" ? `${w.name} quiet` : "not repeated")).join(", ")}`;
    el.title += `\n\n${warnings.map((w) => w.text).join("\n")}`;
  }
  renderDisplayBar();
  const shown = warnings.filter((w) => !hiddenWarnings().includes(warningKey(w)));
  $("#health-banner").hidden = !shown.length;
  $("#health-text").textContent = shown.map((w) => w.text).join(" ");
  const configured = s.tx_configured ?? s.tx_enabled;
  $("#tx-banner").hidden = configured;
  pathPickers.forEach((p) => p.refresh());
  renderSourceFilter();
  if (fillHeardControls()) loadHeardCells(); // the radios are known now, or have changed
  if (state.cfg) updateCfgDerived();
  renderBeaconBtn();
  $("#tx-off-banner").hidden = !configured || !s.tx_paused;
  document.body.classList.toggle("tx-off", configured && !!s.tx_paused);
  const btn = $("#tx-toggle");
  btn.disabled = !configured;
  btn.classList.toggle("on", configured && !s.tx_paused);
  btn.classList.toggle("off", configured && !!s.tx_paused);
  if (!configured) {
    btn.textContent = "TX: no callsign";
    btn.title = "Set MYCALL in .env to enable transmitting";
  } else if (s.tx_paused) {
    btn.innerHTML = "⏻ TX OFF <span>· click to enable</span>";
    btn.title = "Transmit is off. Click to turn it back on.";
  } else {
    btn.innerHTML = "● TX ON <span>· click to disable</span>";
    btn.title = `Transmitting as ${s.mycall}. Click to stop all transmissions immediately.`;
  }
}

$("#tx-toggle").addEventListener("click", async () => {
  const s = state.status;
  if (!s) return;
  const enable = !!s.tx_paused;
  // Turning TX off is instant; turning it back on asks first.
  if (enable && !(await askConfirm(`Turn transmit back ON as ${s.mycall}? Anything queued (message retries, object and bulletin beacons) will start sending.`, "Turn TX on"))) return;
  const btn = $("#tx-toggle");
  btn.disabled = true;
  try {
    state.status = { ...state.status, ...(await api("/api/tx", { method: "POST", body: { enabled: enable } })) };
    renderStatus();
    toast(enable ? "Transmit ON" : "Transmit OFF: nothing will be sent");
  } catch (err) {
    toast(`Could not change TX: ${err.message}`, true);
  } finally {
    btn.disabled = !(state.status.tx_configured ?? state.status.tx_enabled);
  }
});

// -------------------------------------------------------------------- map
const map = new MapView($("#map"), { lat: 39.8, lon: -98.6, zoom: 4 });
map.fmtDist = fmtDist;

function stationFilter() {
  const q = $("#station-search").value.trim().toUpperCase();
  const span = ageHours() * 3600e3; // Infinity for "All"
  const showSt = $("#show-stations").checked, showObj = $("#show-objects").checked, showDead = $("#show-dead").checked;
  const showWx = $("#show-wx").checked, showDigis = $("#show-digis").checked, showHidden = $("#show-hidden").checked;
  const hide = hideMatcher();
  return (st) => {
    if (!showHidden && !st.local && hide(st)) return false;
    if (!showWx && (st.weather || st.symbol_code === "_")) return false;
    if (!showDigis && st.kind === "station" && (st.symbol_code === "#" || st.symbol_code === "&")) return false;
    if (q && !st.name.toUpperCase().includes(q) && !st.comment.toUpperCase().includes(q)) return false;
    // Checked against the clock each time, so things age off a map that is left open.
    if (!st.local && new Date(st.last_heard).getTime() < Date.now() - span) return false;
    if (st.kind === "station" ? !showSt : !showObj) return false;
    if (!st.local && !viaMatch(st.heard_on || "")) return false;
    if (!st.alive && !showDead) return false;
    return true;
  };
}

// Hide rules from Settings: wildcard patterns matched against name and sender.
function hideMatcher() {
  const pats = (state.cfg?.hide_patterns || "").split("\n").filter(Boolean)
    .map((p) => new RegExp("^" + p.replace(/[.+?^${}()|[\]\\]/g, "\\$&").replace(/\*/g, ".*") + "$", "i"));
  return pats.length ? (st) => pats.some((re) => re.test(st.name) || re.test(st.source)) : () => false;
}
async function addHideRule(pattern) {
  if (!state.cfg) return;
  const lines = (state.cfg.hide_patterns || "").split("\n").filter(Boolean);
  if (lines.includes(pattern.toUpperCase())) return;
  try {
    state.cfg = await api("/api/config", { method: "PUT", body: { ...state.cfg, hide_patterns: [...lines, pattern].join("\n") } });
    if (!cfgDirty()) fillCfgForm(state.cfg);
    cfgChanged();
    toast(`Hiding ${pattern}. Undo in Settings → Map clutter.`);
  } catch (err) { toast(err.message, true); }
}

function applyFilter() {
  const hide = hideMatcher();
  const n = [...state.stations.values()].filter((st) => !st.local && hide(st)).length;
  $("#hidden-count").textContent = n ? `(${n})` : "";
  map.setFilter(stationFilter());
  renderStationList();
}
["#station-search", "#age-filter", "#show-stations", "#show-objects", "#show-dead", "#show-wx", "#show-digis", "#show-hidden"].forEach((s) =>
  $(s).addEventListener("input", applyFilter));

// "Last heard", in the map's Layers: how long ago a station or object may have been heard and
// still be shown. Only what it can show is loaded (a busy server knows thousands); widening it
// fetches the older ones.
let stationsLoadedHours = 0;
function ageHours() { return Number($("#age-filter").value) || Infinity; }
{
  const saved = localStorage.getItem("lastHeard");
  if (saved !== null && [...$("#age-filter").options].some((o) => o.value === saved)) $("#age-filter").value = saved;
}
async function fetchStations() {
  const hours = ageHours();
  const list = await api(`/api/stations${Number.isFinite(hours) ? `?hours=${hours}` : ""}`);
  stationsLoadedHours = hours;
  return list;
}
$("#age-filter").addEventListener("change", async () => {
  localStorage.setItem("lastHeard", $("#age-filter").value);
  if (ageHours() <= stationsLoadedHours) return;
  try {
    for (const st of await fetchStations()) if (!state.stations.has(st.name)) state.stations.set(st.name, st);
    map.setStations([...state.stations.values()]);
    applyFilter();
  } catch (err) { toast(`Could not load older stations: ${err.message}`, true); }
});

let listTimer = null;
function scheduleStationList() {
  if (listTimer) return;
  listTimer = setTimeout(() => { listTimer = null; renderStationList(); }, 300);
}

function renderStationList() {
  const f = stationFilter();
  const list = [...state.stations.values()].filter(f).sort((a, b) => new Date(b.last_heard) - new Date(a.last_heard));
  $("#station-count").textContent = list.length;
  const age = $("#age-filter");
  $("#station-window").textContent = age.value ? `, last ${age.selectedOptions[0].textContent}` : "";
  renderDisplayBar();
  $("#side-handle-text").textContent = state.selected && state.stations.has(state.selected)
    ? `${state.selected} · ${list.length} heard` : `${list.length} heard · tap for list`;
  $("#station-list").innerHTML = list.slice(0, 300).map((st) => `
    <li data-name="${esc(st.name)}" class="${st.name === state.selected ? "sel" : ""} ${st.lat == null ? "nopos" : ""}">
      ${symbolHtml(st.symbol_table, st.symbol_code)}
      <div class="grow">
        <div class="name">${esc(st.name)}${st.kind !== "station" ? ` <span class="pill">${st.local ? "mine" : st.kind}</span>` : ""}${!st.alive ? ' <span class="pill bad">killed</span>' : ""}</div>
        <div class="meta">${(st.weather && esc(wxSummary(st.weather))) || esc(st.comment || st.status) || (st.kind !== "station" ? `by ${callLink(st.source)}` : "")}</div>
      </div>
      <span class="age">${ago(st.last_heard)}</span>
    </li>`).join("");
  renderStationDetail();
}

$("#station-list").addEventListener("click", (e) => {
  const li = e.target.closest("li");
  if (!li) return;
  selectStation(li.dataset.name, true);
});

async function selectStation(name, center = false) {
  state.selected = name;
  map.setSelected(name);
  let st = state.stations.get(name);
  if (!st && name) {
    // Heard longer ago than the list goes back: ask for it by name.
    try { st = await api(`/api/stations/${encodeURIComponent(name)}`); upsertStation(st); } catch { /* never heard */ }
    if (state.selected !== name) return;
  }
  if (center && st && st.lat != null) map.centerOn(st.lat, st.lon, 10);
  document.querySelectorAll("#station-list li").forEach((li) => li.classList.toggle("sel", li.dataset.name === name));
  if (name && isPhone()) {
    setDrawer(true); $("#map-side").scrollTop = 0;
    // The drawer covers the lower two-thirds: put the station in the part still visible.
    if (center && st && st.lat != null && map.height) {
      map.center = map.screenToLonLat(map.width / 2, map.height / 2 + map.height * 0.33);
      map.redraw();
    }
  }
  renderStationDetail();
}
map.onSelect = (name) => selectStation(name);

// "green dashed polygon, 19 points · 163 × 130 mi"
function areaText(a) {
  if (a.format === "storm") {
    const s = a.storm, bits = [esc(s.type_name)];
    if (s.wind_kt != null) bits.push(`winds ${s.wind_kt} kt${s.gust_kt != null ? `, gusts ${s.gust_kt} kt` : ""}`);
    if (s.pressure_mb != null) bits.push(`${s.pressure_mb} mb`);
    const rings = (a.rings || []).map((r) => `<div><span class="swatch" style="background:${esc(r.color)}"></span>${esc(r.label)} out to ${r.nm} nm (${fmtDist(r.nm * 1.852)})</div>`).join("");
    return bits.join(" · ") + rings;
  }
  const lats = a.points.map((p) => p[0]), lons = a.points.map((p) => p[1]);
  const n = Math.max(...lats), s = Math.min(...lats), w = Math.min(...lons), e = Math.max(...lons);
  const h = (n - s) * 111.2, wd = (e - w) * 111.2 * Math.cos(((n + s) / 2) * Math.PI / 180);
  const size = (km) => { const v = uDist(km); return v < 10 ? v.toFixed(1) : Math.round(v); };
  const what = a.format === "multiline" ? `${a.shape}, ${a.points.length} points` : a.shape;
  return `<span class="swatch" style="background:${esc(a.color)}"></span>${esc(a.color_name)} ${a.style !== "solid" ? esc(a.style) + " " : ""}${a.filled ? "filled " : ""}${esc(what)} · ${size(h)} × ${size(wd)} ${distUnit()}`
    + (a.corridor_mi ? ` · corridor ${a.corridor_mi} mi each side` : "");
}

// One station's radio links: who it reached or was heard by, how often, how recently.
function linksHtml(name, list) {
  const rows = list.slice().sort((p, q) => q.packets - p.packets).slice(0, 12).map((l) => {
    const other = l.a === name ? l.b : l.a;
    const out = l.a === name ? l.a_to_b : l.b_to_a, back = l.a === name ? l.b_to_a : l.a_to_b;
    const dir = out && back ? `heard both ways (${out} out, ${back} back)` : out ? `${esc(other)} heard it ${out}×` : `it heard ${esc(other)} ${back}×`;
    return `<div class="link-row"><span class="swatch" style="background:${LINK_COLORS[l.health]}"></span>${callLink(other)}
      <span class="small muted">${l.health} · ${dir}${l.km != null ? ` · ${fmtDist(l.km)}` : ""} · last ${ago(l.last_heard)} ago</span></div>`;
  }).join("");
  return rows + (list.length > 12 ? `<div class="small muted">and ${list.length - 12} more</div>` : "");
}

// What the map's station panel and the Stations page both show about a station: [label, html].
function stationRows(st) {
  const rows = [];
  rows.push(["Type", `${st.kind}${st.kind !== "station" ? ` by ${callLink(st.source)}` : ""} · ${esc(symbolName(st.symbol_table, st.symbol_code))}`]);
  if (st.lat != null) rows.push(["Position", `${fmtCoord(st.lat, st.lon)}<br><span class="mono">${maidenhead(st.lat, st.lon)}</span>`]);
  if (st.speed_knots != null && (st.speed_knots > 0 || st.course)) {
    rows.push(["Motion", `${Math.round(st.speed_knots * 1.15078)} mph / ${Math.round(st.speed_knots * 1.852)} km/h${st.course ? ` @ ${st.course}°` : ""}`]);
  }
  if (st.altitude_ft != null) rows.push(["Altitude", `${Math.round(st.altitude_ft)} ft`]);
  if (st.comment) rows.push(["Comment", esc(st.comment)]);
  if (st.area) rows.push([st.area.format === "storm" ? "Storm" : "Area", areaText(st.area)]);
  if (st.status) rows.push(["Status", esc(st.status)]);
  if (st.path) rows.push(["Path", `<span class="mono">${pathLinks(st.path)}</span>`]);
  if (st.device) rows.push(["Device", esc(st.device)]);
  const myLinks = (state.links || []).filter((l) => l.a === st.name || l.b === st.name);
  if (myLinks.length) rows.push(["Radio links", linksHtml(st.name, myLinks)]);
  if (st.heard_on && connections().length > 1) rows.push(["Heard on", Object.entries(st.heard_on).map(([id, ts]) => `${esc(connName(id))} (${ago(ts)} ago)`).join(", ")]);
  rows.push(["Heard", `${fmtDateTime(st.last_heard)} (${ago(st.last_heard)} ago) · ${st.packet_count} pkts`]);
  return rows;
}

function renderStationDetail() {
  const el = $("#station-detail");
  const st = state.selected && state.stations.get(state.selected);
  if (!st) { el.hidden = true; return; }
  el.hidden = false;
  const rows = stationRows(st);
  const msgTarget = st.kind === "station" ? st.name : st.source;
  el.innerHTML = `
    <h3>${symbolHtml(st.symbol_table, st.symbol_code)} ${callLink(st.name)}</h3>
    <dl>${rows.map(([k, v]) => `<dt>${k}</dt><dd>${v}</dd>`).join("")}</dl>
    <div class="actions">
      <button data-act="msg">✉️ Message ${esc(msgTarget)}</button>
      <button data-act="details" title="Everything kept about ${esc(st.name)}: track, telemetry, messages, packets">📇 Details</button>
      ${st.local ? `<button data-act="edit">Edit object</button>` : ""}
      ${st.kind !== "station" && !st.local ? `<button data-act="copyobj">Copy as my object</button>` : ""}
      ${!st.local ? `<button data-act="hide" title="Hide ${esc(st.name)} from the map and list">Hide</button>` : ""}
      ${!st.local && st.kind !== "station" ? `<button data-act="hide-sender" title="Hide everything announced by ${esc(st.source)}">Hide all from ${esc(st.source)}</button>` : ""}
      <button data-act="close">Close</button>
    </div>
    <div id="station-extra">${state.stExtra?.name === st.name ? state.stExtra.html : ""}</div>
    <div id="station-pkts-wrap">${state.stPkts?.name === st.name ? state.stPkts.html : '<div class="small muted" style="margin-top:8px">Loading packets…</div>'}</div>`;
  if ((st.weather || st.telemetry) && (state.stExtra?.name !== st.name || state.stExtra.count !== st.packet_count)) {
    state.stExtra = { name: st.name, count: st.packet_count, html: state.stExtra?.name === st.name ? state.stExtra.html : "" };
    loadStationExtra(st);
  } else if (!st.weather && !st.telemetry) state.stExtra = null;
  if (state.stPkts?.name !== st.name || state.stPkts.count !== st.packet_count) {
    state.stPkts = { name: st.name, count: st.packet_count, html: state.stPkts?.name === st.name ? state.stPkts.html : "" };
    loadStationPackets(st.name);
  }
  el.querySelector("[data-act=msg]").onclick = () => { openConversation(msgTarget); showView("messages"); };
  el.querySelector("[data-act=details]").onclick = () => openStationPage(st.name);
  el.querySelector("[data-act=close]").onclick = () => { state.selected = null; map.setSelected(null); renderStationList(); };
  const hideBtn = el.querySelector("[data-act=hide]");
  if (hideBtn) hideBtn.onclick = () => { state.selected = null; map.setSelected(null); addHideRule(st.name); };
  const hideSender = el.querySelector("[data-act=hide-sender]");
  if (hideSender) hideSender.onclick = () => { state.selected = null; map.setSelected(null); addHideRule(st.source); };
  const ed = el.querySelector("[data-act=edit]");
  if (ed) ed.onclick = () => { const o = [...state.objects.values()].find((x) => x.name === st.name); if (o) { fillObjectForm(o); showView("objects"); } };
  const cp = el.querySelector("[data-act=copyobj]");
  if (cp) cp.onclick = () => { fillObjectForm({ ...st, interval_s: 600, tx_remaining: null }); showView("objects"); };
}

// ---- tracks: where stations and objects have been
const TRACK_STEPS = [0, 0.25, 0.5, 1, 2, 6, 12, 24, 72, 168]; // hours; 0 = off
const trackLabel = (h) => (h === 0 ? "off" : h < 1 ? `${h * 60} min` : h < 48 ? `${h} h` : `${h / 24} days`);
state.trackHours = (() => {
  const v = Number(localStorage.getItem("trackHours"));
  return TRACK_STEPS.includes(v) && localStorage.getItem("trackHours") !== null ? v : 1;
})();
$("#track-range").max = TRACK_STEPS.length - 1;
$("#track-range").value = TRACK_STEPS.indexOf(state.trackHours);
$("#track-label").textContent = trackLabel(state.trackHours);

let trackSeq = 0;
async function loadTracks() {
  const seq = ++trackSeq;
  if (!state.trackHours) { map.setTracks(new Map()); return; }
  try {
    const data = await api(`/api/tracks?hours=${state.trackHours}`);
    if (seq !== trackSeq) return; // the slider moved again meanwhile
    map.setTracks(new Map(Object.entries(data).map(([name, pts]) => [name, pts.map(([lat, lon, ts]) => ({ lat, lon, ts }))])));
  } catch (err) { toast(`Tracks: ${err.message}`, true); }
}
let trackTimer = null;
$("#track-range").addEventListener("input", () => {
  state.trackHours = TRACK_STEPS[Number($("#track-range").value)];
  $("#track-label").textContent = trackLabel(state.trackHours);
  localStorage.setItem("trackHours", String(state.trackHours));
  clearTimeout(trackTimer);
  trackTimer = setTimeout(loadTracks, 250);
});
// Re-read now and then so points older than the chosen window drop off.
setInterval(() => { if (state.trackHours) loadTracks(); }, 5 * 60 * 1000);

$("#fit-btn").onclick = () => map.fitTo([...state.stations.values()].filter(stationFilter()));
$("#zoom-in").onclick = () => map.zoomBy(1);
$("#zoom-out").onclick = () => map.zoomBy(-1);
map.onCursor = (lat, lon) => { $("#map-cursor").textContent = `${fmtCoord(lat, lon)}  ${maidenhead(lat, lon)}`; };

// Right-click context menu
let ctxLatLon = null;
map.onContextMenu = (lat, lon, x, y) => {
  ctxLatLon = [lat, lon];
  const m = $("#ctx-menu");
  m.style.left = `${x}px`; m.style.top = `${y}px`; m.hidden = false;
};
document.addEventListener("click", (e) => { if (!e.target.closest("#ctx-menu")) $("#ctx-menu").hidden = true; });
$("#ctx-menu").addEventListener("click", async (e) => {
  const act = e.target.dataset.act;
  $("#ctx-menu").hidden = true;
  if (!ctxLatLon) return;
  const [lat, lon] = ctxLatLon;
  if (act === "object") {
    resetObjectForm();
    $("#obj-lat").value = lat.toFixed(5); $("#obj-lon").value = lon.toFixed(5);
    showView("objects"); $("#obj-name").focus();
  } else if (act === "copy") {
    const text = `${lat.toFixed(5)}, ${lon.toFixed(5)}`;
    try { await navigator.clipboard.writeText(text); toast("Copied " + text); } catch { toast(text); }
  }
});

function upsertStation(st) {
  const prev = state.stations.get(st.name);
  state.stations.set(st.name, st);
  map.upsertStation(st);
  // Extend its track live when it has moved (same threshold as the server).
  if (state.trackHours && st.lat != null && prev && prev.lat != null
      && (Math.abs(prev.lat - st.lat) > 1e-4 || Math.abs(prev.lon - st.lon) > 1e-4)) {
    const pts = map.tracks.get(st.name) || [{ lat: prev.lat, lon: prev.lon, ts: prev.last_heard }];
    pts.push({ lat: st.lat, lon: st.lon, ts: st.last_heard });
    map.tracks.set(st.name, pts);
    map.redraw();
  }
  scheduleStationList();
  stpOnStation(st);
}

// --------------------------------------------------------------- messages
// Muted and blocked callsigns (Settings): wildcard patterns, as the server matches them.
function callMatcher(patterns) {
  const pats = (patterns || "").split("\n").filter(Boolean)
    .map((p) => new RegExp("^" + p.replace(/[.+?^${}()|[\]\\]/g, "\\$&").replace(/\*/g, ".*") + "$", "i"));
  return (call) => !!call && call.toUpperCase() !== state.cfg?.mycall && pats.some((re) => re.test(call));
}
const isBlocked = (call) => callMatcher(state.cfg?.block_calls)(call);
const isMuted = (call) => isBlocked(call) || callMatcher(state.cfg?.mute_calls)(call);
const isUnread = (m) => m.direction === "in" && !m.read && !isMuted(m.source);

// Add a callsign to the mute or block list, or take it off both.
async function setQuiet(call, how) {
  if (!state.cfg) return;
  call = call.toUpperCase();
  const lines = (key) => (state.cfg[key] || "").split("\n").filter((p) => p && p !== call);
  const mute = lines("mute_calls"), block = lines("block_calls");
  if (how === "mute") mute.push(call);
  if (how === "block") block.push(call);
  try {
    state.cfg = await api("/api/config", { method: "PUT", body: { ...state.cfg, mute_calls: mute.join("\n"), block_calls: block.join("\n") } });
    if (!cfgDirty()) fillCfgForm(state.cfg);
    cfgChanged();
    renderConversations();
    const still = isBlocked(call) ? "blocked" : isMuted(call) ? "muted" : "";
    toast(how === "mute" ? `Muted ${call}: no more notifications from them.`
      : how === "block" ? `Blocked ${call}: their messages are now ignored.`
      : still ? `${call} is still ${still} by a wildcard rule in Settings.` : `${call} is no longer muted or blocked.`);
  } catch (err) { toast(err.message, true); }
}

function conversations() {
  const showOvh = $("#show-overheard").checked;
  const convos = new Map();
  for (const m of [...state.messages.values()].sort((a, b) => new Date(a.ts) - new Date(b.ts))) {
    if (m.direction === "ovh" && !showOvh) continue;
    // The Sources filter narrows what was overheard.  A message for this station always shows,
    // whichever connection heard it: hiding it left an unread count with nothing to open.
    if (m.direction === "ovh" && !viaMatch(m.via)) continue;
    const key = m.direction === "ovh" ? `${m.source}>${m.addressee}` : m.peer;
    const c = convos.get(key) || { key, peer: m.direction === "ovh" ? null : m.peer, ovh: m.direction === "ovh", msgs: [], unread: 0 };
    c.msgs.push(m);
    if (isUnread(m)) c.unread++;
    convos.set(key, c);
  }
  for (const c of convos.values()) c.quiet = !c.peer ? "" : isBlocked(c.peer) ? "blocked" : isMuted(c.peer) ? "muted" : "";
  if (state.activePeer && !convos.has(state.activePeer)) {
    convos.set(state.activePeer, { key: state.activePeer, peer: state.activePeer, msgs: [], unread: 0 });
  }
  return [...convos.values()].sort((a, b) => {
    if (!a.quiet !== !b.quiet) return a.quiet ? 1 : -1; // muted and blocked sink to the bottom
    const ta = a.msgs.length ? new Date(a.msgs.at(-1).ts) : Date.now();
    const tb = b.msgs.length ? new Date(b.msgs.at(-1).ts) : Date.now();
    return tb - ta;
  });
}

function renderConversations() {
  const list = conversations();
  $("#convo-list").innerHTML = list.length ? list.map((c) => {
    const last = c.msgs.at(-1);
    return `<li data-key="${esc(c.key)}" class="${c.key === state.activePeer ? "sel" : ""}${c.quiet ? " quiet" : ""}">
      <div class="grow">
        <div class="name">${esc(c.key)}${c.ovh ? ' <span class="pill">overheard</span>' : ""}${c.quiet ? ` <span class="pill">${c.quiet}</span>` : ""}</div>
        <div class="meta">${last ? (last.direction === "out" ? "You: " : "") + esc(last.text) : "New conversation"}</div>
      </div>
      ${c.unread ? `<span class="unread">${c.unread}</span>` : last ? `<span class="age small muted">${ago(last.ts)}</span>` : ""}
    </li>`;
  }).join("") : '<li class="muted" style="cursor:default">No messages yet</li>';
  const unread = [...state.messages.values()].filter(isUnread).length;
  $("#unread-badge").hidden = !unread;
  $("#unread-badge").textContent = unread;
  renderThread();
}

$("#convo-list").addEventListener("click", (e) => {
  const li = e.target.closest("li[data-key]");
  if (li) openConversation(li.dataset.key);
});
$("#show-overheard").addEventListener("change", async () => {
  await loadMessages();
});
$("#new-convo").addEventListener("submit", (e) => {
  e.preventDefault();
  const call = $("#new-convo-call").value.trim().toUpperCase();
  if (!/^[A-Z0-9-]{1,9}$/.test(call)) { toast("Enter a valid callsign", true); return; }
  $("#new-convo-call").value = "";
  openConversation(call);
});

function openConversation(key) {
  const switched = state.activePeer !== key;
  state.activePeer = key;
  renderConversations();
  if (switched) $("#thread").scrollTop = $("#thread").scrollHeight;
  markRead(key);
  $("#view-messages").classList.add("show-thread"); // phone: switch from the list to the thread
  if (!isPhone()) $("#compose-text").focus(); // don't pop the keyboard up on phones
}

async function markRead(peer) {
  const has = [...state.messages.values()].some((m) => m.peer === peer && m.direction === "in" && !m.read);
  if (!has) return;
  for (const m of state.messages.values()) if (m.peer === peer && m.direction === "in") m.read = true;
  renderConversations();
  try { await api("/api/messages/read", { method: "POST", body: { peer } }); } catch { /* ignore */ }
}

const STATUS_LABEL = {
  pending: (m) => `<span class="pill warn" title="Waiting for ack">⏳ ${m.tries ? `try ${m.tries}` : "queued"}</span>`,
  acked: () => '<span class="pill ok" title="Acknowledged">✓ acked</span>',
  rejected: () => '<span class="pill bad">rejected</span>',
  failed: () => '<span class="pill bad" title="No ack after all retries">✗ no ack</span>',
  cancelled: () => '<span class="pill" title="Retries stopped by you">stopped</span>',
  sent: () => '<span class="pill" title="Sent once; no acknowledgement is expected">sent</span>',
};

function renderThread() {
  const key = state.activePeer;
  const head = $("#thread-head"), thread = $("#thread"), compose = $("#compose");
  if (!key) {
    head.innerHTML = '<span class="muted">Select a conversation, type a callsign to start one, or use <b>Groups &amp; services</b> to check in to a net or reach a bot.</span>';
    thread.innerHTML = ""; compose.hidden = true; $("#group-hint").hidden = true; return;
  }
  const c = conversations().find((x) => x.key === key);
  const isOvh = c?.ovh;
  const st = state.stations.get(key);
  const isGroup = msgGroups().includes(key);
  head.innerHTML = `<button type="button" class="link back-btn" data-back>‹ Back</button>${st ? symbolHtml(st.symbol_table, st.symbol_code) : ""} ${isOvh && key.includes(">") ? key.split(">").map((c) => callOrText(c)).join(" → ") : st || isCallsign(key) ? callLink(key) : esc(key)} ${isGroup ? '<span class="pill">group · no acks</span>' : ""} ${st ? `<span class="muted small">heard ${ago(st.last_heard)} ago</span>` : ""}`;
  if (!isOvh && !isGroup && key !== state.cfg?.mycall) {
    const quiet = isBlocked(key) ? "blocked" : isMuted(key) ? "muted" : "";
    head.insertAdjacentHTML("beforeend", `<span class="quiet-ctl">${quiet ? `<span class="pill">${quiet}</span>` : ""}
      ${quiet ? `<button type="button" class="link small" data-quiet="none" title="Take ${esc(key)} off the muted and blocked lists">Un${quiet === "blocked" ? "block" : "mute"}</button>` : ""}
      ${quiet !== "muted" && quiet !== "blocked" ? `<button type="button" class="link small" data-quiet="mute" title="Keep their messages, but without notifications or an unread count">Mute</button>` : ""}
      ${quiet !== "blocked" ? `<button type="button" class="link small" data-quiet="block" title="Ignore their messages: nothing is acknowledged, answered or kept">Block</button>` : ""}</span>`);
  }
  compose.hidden = !!isOvh;
  const canned = (state.cfg?.canned_replies || "").split("\n").filter(Boolean);
  renderServiceBar(key, !!isOvh);
  renderGroupHint(key, !!isOvh);
  if (!isOvh) { head.insertAdjacentHTML("beforeend", heardNote(key)); checkHeard(key); }
  $("#canned").hidden = !!isOvh || !canned.length;
  $("#canned").innerHTML = canned.map((t) => `<button type="button" data-canned="${esc(t)}">${esc(t)}</button>`).join("");
  const atBottom = thread.scrollHeight - thread.scrollTop - thread.clientHeight < 40;
  let lastDay = "";
  thread.innerHTML = (c?.msgs || []).map((m) => {
    const day = new Date(m.ts).toDateString();
    const sep = day !== lastDay ? `<div class="day-sep">${new Date(m.ts).toLocaleDateString([], { weekday: "short", month: "short", day: "numeric" })}</div>` : "";
    lastDay = day;
    const cls = m.direction === "out" ? "out" : m.direction === "ovh" ? "ovh" : "in";
    const status = m.direction === "out" ? (STATUS_LABEL[m.status]?.(m) || "") : "";
    const resend = m.direction === "out" && ["failed", "rejected", "cancelled"].includes(m.status)
      ? ` <button class="link small" data-resend="${m.id}">resend</button>` : "";
    const stop = m.direction === "out" && m.status === "pending"
      ? ` <button class="link small stop-retry" data-cancel="${m.id}" title="Stop retrying this message">stop</button>` : "";
    const on = viaNote(m.via, m.direction === "out" ? "sent on" : "heard on");
    return `${sep}<div class="bubble ${cls}">
      ${m.direction === "ovh" ? `<div class="from">${callLink(m.source)} → ${callOrText(m.addressee)}</div>` : isGroup && m.direction === "in" ? `<div class="from">${callLink(m.source)}</div>` : ""}
      <div>${esc(m.text)}</div>
      <div class="when">${fmtTime(m.ts)}${m.direction === "out" && m.path != null ? ` · ${esc(pathLabel(m.path))}` : ""}${on ? ` · ${esc(on)}` : ""} ${status}${stop}${resend}</div></div>`;
  }).join("") || '<div class="empty" style="align-self:center">No messages yet. Say hello!</div>';
  if (atBottom) thread.scrollTop = thread.scrollHeight;
}

$("#thread").addEventListener("click", async (e) => {
  const { resend, cancel } = e.target.dataset;
  if (cancel) {
    try { upsertMessage(await api(`/api/messages/${cancel}/cancel`, { method: "POST" })); }
    catch (err) { toast(`Could not stop: ${err.message}`, true); }
    return;
  }
  if (!resend) return;
  const m = state.messages.get(Number(resend));
  if (m) await sendMessage(m.addressee, m.text, m.path ?? null, m.tx_on ?? null);
});

$("#thread-head").addEventListener("click", (e) => {
  const quiet = e.target.closest("[data-quiet]");
  if (quiet && state.activePeer) { setQuiet(state.activePeer, quiet.dataset.quiet); return; }
  if (e.target.closest("[data-back]")) $("#view-messages").classList.remove("show-thread");
  const other = e.target.closest("[data-open]");
  if (other) { const typed = $("#compose-text").value; openConversation(other.dataset.open); $("#compose-text").value = typed; updateComposeCounter(); }
});
const msgGroups = () => (state.cfg?.msg_groups || "").split(",").filter(Boolean);

// Message services ("bots"): robots on the APRS internet side that you use by
// sending them an ordinary message. <words> in a template are blanks to fill in.
// Syntax and status were read from each service's own documentation (the `doc`
// link) in November 2026, except where `note` says otherwise.
const SERVICES = [
  { group: "Groups and nets" },
  { call: "ANSRVR", name: "Announcement groups", doc: "https://newenglanddigitalradio.com/wordpress/index.php/what-to-do-with-aprs/",
    about: "Message everyone in a named group (e.g. POTA, ISS, JOTA). Sending to a group also joins it for 12 hours; members' messages then reach you from their own callsigns, starting N: and the group.",
    templates: [["#APRSThursday check-in", "CQ HOTG <message>"], ["Message a group", "CQ <group> <message>"], ["Leave a group", "U <group>"], ["My groups", "L"], ["All groups", "?"], ["Who's in a group", "? <group>"], ["Stay joined quietly", "K <group>"]] },
  { call: "CQSRVR", name: "CQ groups", doc: "https://aprs-is.net/CQSrvr.aspx",
    about: "The original group server. One CQ per group per 30 minutes; you are dropped after 12 hours of inactivity.",
    templates: [["Message a group", "CQ <group> <message>"], ["Join quietly", "J <group>"], ["Leave a group", "U <group>"], ["My groups", "L"], ["All groups", "?"]] },
  { call: "APRSPH", name: "APRSPH daily net", doc: "https://aprsph.net/",
    about: "A daily check-in net run from the Philippines and open worldwide over APRS-IS. The net resets at 0000Z.",
    templates: [["Check in and greet everyone", "CQ <message>"], ["Check in quietly", "NET <message>"], ["Who's checked in", "LIST"], ["Recent messages", "LAST"], ["Help", "HELP"], ["Check out", "U"]] },

  { group: "Weather and information" },
  { call: "WXBOT", name: "Weather forecast (US)", doc: "https://sites.google.com/site/ki6wjp/wxbot",
    about: "US National Weather Service forecasts. Give a place, a day and brief/full in any order; a blank-ish message uses your last position.",
    note: "Outside the US only METAR and CWOP queries are useful.",
    templates: [["Forecast for a city", "<City,ST>"], ["Tomorrow by ZIP", "tomorrow <zip code>"], ["Full forecast for a day", "<City,ST> <weekday> full"], ["Airport METAR", "<ICAO code> metar"], ["Help", "help"]] },
  { call: "MPAD", name: "MPAD multi-purpose bot", doc: "https://github.com/joergschultzelutter/mpad/blob/master/docs/USAGE.md",
    about: "Worldwide weather, METAR, where-is, nearest repeaters, satellite passes and more. Weather is the default if you just name a place.",
    note: "A hobby service; its author says not to rely on its availability.",
    templates: [["Weather for a city", "<city>; <country code>"], ["Weather by ZIP", "zip <zip code>"], ["Nearest airport METAR", "metar full"], ["Where is a station", "whereis <callsign>"], ["Nearest repeaters", "repeater <mode> <band> top3"], ["Next ISS pass", "satpass iss"], ["Help", "help"]] },
  { call: "9M2PJU-4", name: "9M2PJU bot", doc: "https://hamradio.my/9m2pju-aprs-bot",
    about: "Weather, METAR/TAF, sun and moon times, propagation, satellite passes, SOTA/POTA alerts and station lookups. Metric by default.",
    note: "Wait for the ack before sending the next command.",
    templates: [["Today's weather", "today"], ["Airport METAR", "metar <ICAO code>"], ["Where is a station", "whereis <callsign>"], ["Distance to a station", "distance <callsign>"], ["Band conditions", "prop <band>"], ["Next ISS pass", "satpass iss"], ["Sunrise and sunset", "riseset"]] },
  { call: "REPEAT", name: "Nearest repeaters", doc: "https://github.com/hemna/aprsd-repeat-plugins",
    about: "Lists the repeaters nearest your last beaconed position. Optional count (up to 10), band (2m by default) and a filter such as +dmr, +dstar, +echolink or +skywarn.",
    note: "It needs a recent position beacon from you to know where you are.",
    templates: [["Nearest repeater", "n"], ["Several on a band", "n <count> <band>"], ["With a filter", "n <count> <band> +<filter>"], ["As map objects", "o <count> <band>"]] },

  { group: "Lookups" },
  { call: "WHO-IS", name: "Callsign lookup", doc: "https://hamradio.my/top-aprs-bots-in-the-aprs-network-enhance-your-ham-radio-experience/",
    about: "Replies with the licence details on record for a callsign.",
    note: "No documentation of its own was found; the syntax is from a community list.",
    templates: [["Look up a callsign", "<callsign>"]] },
  { call: "FIND", name: "Find a station", doc: "https://hamradio.my/top-aprs-bots-in-the-aprs-network-enhance-your-ham-radio-experience/",
    about: "Replies with where a station was last heard.",
    note: "No documentation of its own was found; the syntax is from a community list.",
    templates: [["Find a station", "<callsign>"]] },

  { group: "Gateways to phones and email" },
  { call: "SMS", name: "Text a phone (SMS)", doc: "https://aprs.wiki/howto/",
    about: "Sends a text message to a phone. The phone's owner must opt in first on the service's website. Numbers: 10 digits for the US and Canada, 11 for Australia, 12 for the UK.",
    note: "This replaced SMSGTE, which shut down in 2023.",
    templates: [["Text a number", "@<phone number> <message>"], ["Save a number as a name", "#alias #add <name> <phone number>"], ["Text a saved name", "@<name> <message>"], ["Check missed texts", "APRSM"]] },
  { call: "WTSAPP", name: "WhatsApp message", doc: "https://wtsapp.org/",
    about: "Sends a WhatsApp message. Use the international form of the number (+ and country code). For an hour afterwards, messages without @ go to the same person.",
    note: "Its site shows it online but also calls it a closed beta, so it may not answer.",
    templates: [["Message a number", "@<+number> <message>"], ["Save a number as a name", "#SET <name> <+number>"], ["Message a saved name", "@<name> <message>"], ["Remove a name", "#RM <name>"]] },
  { call: "EMAIL-2", name: "Send an email", doc: "https://www.aprs-is.net/email.aspx",
    about: "Sends a one-line email. You first save the address under a short name, then send to that name. For interactive use only, not automated mail.",
    templates: [["Save an address", "<shortcut> <email address>"], ["Email a saved address", "<shortcut> <message>"], ["List saved addresses", "<shortcut> L"], ["Remove one", "<shortcut> R"]] },
  { call: "WLNK-1", name: "Winlink email", doc: "https://www.winlink.org/APRSLink",
    about: "Reads and sends Winlink email over APRS. You need a Winlink account and have to log in first; the commands are in its documentation.",
    templates: [] },
  { call: "NTSGTE", name: "Radiogram gateway (US)", doc: "https://nts2.arrl.org/ntsgte-an-aprs-nts-gateway/",
    about: "Files a radiogram into the US National Traffic System. Send INFO for instructions; the full format is in its documentation.",
    templates: [["Get instructions", "INFO"]] },

  { group: "Spotting" },
  { call: "APSPOT", name: "Self-spot (POTA, SOTA, WWFF)", doc: "https://apspot.radio/",
    about: "Posts a spot for your activation. Frequency is in MHz.",
    note: "The syntax is from a write-up about the service; its own site could not be read to confirm it.",
    templates: [["Post a spot", "! <POTA|SOTA|WWFF> <reference> <frequency MHz> <mode> <comment>"]] },
];
const serviceFor = (call) => SERVICES.find((s) => s.call === call);

// A group is reached through its server, not by its own name: a message addressed to HOTG goes
// to a station called HOTG, which does not exist. Every amateur callsign has a digit in it, so
// a name without one that is not a known service is taken to be a group too.
const KNOWN_GROUPS = { HOTG: "the #APRSThursday weekly net" };
const hintDismissed = new Set(); // names the operator says really are stations
function groupHintFor(key) {
  if (!key || hintDismissed.has(key) || serviceFor(key) || msgGroups().includes(key)) return null;
  if (KNOWN_GROUPS[key]) return { known: KNOWN_GROUPS[key] };
  if (/\d/.test(key) || state.stations.has(key)) return null;
  return [...state.messages.values()].some((m) => m.direction === "in" && m.source === key) ? null : {};
}
function renderGroupHint(key, hide) {
  const h = hide ? null : groupHintFor(key);
  $("#group-hint").hidden = !h;
  if (!h) return;
  $("#group-hint").innerHTML = `<div class="small">${h.known
    ? `<b>${esc(key)}</b> is ${esc(h.known)}, a group on the ANSRVR server, not a station.`
    : `<b>${esc(key)}</b> doesn't look like a callsign (they all contain a digit). If it is a group, it is reached through the ANSRVR server.`}
    To reach a group, send <span class="mono">CQ ${esc(key)} your message</span> to <b>ANSRVR</b>. The group's messages then reach you from each sender's own callsign, starting <span class="mono">N:${esc(key)}</span>.</div>
    <div class="canned-row"><button type="button" class="primary" data-hint="group">Message the group through ANSRVR</button>
    <button type="button" data-hint="station">No, ${esc(key)} is a station</button></div>`;
}
$("#group-hint").addEventListener("click", (e) => {
  const act = e.target.dataset.hint, key = state.activePeer;
  if (!act || !key) return;
  if (act === "station") { hintDismissed.add(key); renderThread(); $("#compose-text").focus(); return; }
  // Carry what was typed over to ANSRVR as a group message, ready to send.
  const typed = $("#compose-text").value.trim();
  openConversation("ANSRVR");
  const box = $("#compose-text"), text = `CQ ${key} ${typed || "<message>"}`;
  box.value = text; updateComposeCounter(); box.focus();
  if (!typed) box.setSelectionRange(text.length - "<message>".length, text.length);
});

// Has the addressee ever been heard, and under which SSIDs? A message to the wrong SSID is the
// usual reason one is never acknowledged.
const heardAs = new Map(); // callsign -> [names heard with that base callsign]
async function checkHeard(key) {
  if (heardAs.has(key) || serviceFor(key) || msgGroups().includes(key) || !/^[A-Z0-9]{1,9}(-[A-Z0-9]{1,2})?$/.test(key) || !/\d/.test(key)) return;
  heardAs.set(key, null);
  try {
    heardAs.set(key, (await api(`/api/stations?call=${encodeURIComponent(key.split("-")[0])}`)).map((s) => s.name));
    if (state.activePeer === key) renderThread();
  } catch { heardAs.delete(key); }
}
function heardNote(key) {
  const names = heardAs.get(key);
  if (!names || names.includes(key)) return "";
  const others = names.slice(0, 6).map((n) => `<button type="button" class="link" data-open="${esc(n)}">${esc(n)}</button>`).join(", ");
  return `<div class="small muted heard-note">${esc(key)} has not been heard by this station${others ? `, but ${others} ${names.length === 1 ? "has" : "have"}` : ""}. `
    + `${others ? "Check the SSID (the part after the dash)." : "A message can still get there if an iGate near them passes it on."}</div>`;
}
$("#services").innerHTML = SERVICES.map((s) => s.group
  ? `<h4>${esc(s.group)}</h4>`
  : `<button type="button" data-service="${s.call}"><b>${esc(s.name)}</b><span class="mono">${s.call}</span></button>`).join("")
  + '<p class="hint">These live on the APRS internet side. From radio they need an iGate in range; an APRS-IS connection that can transmit reaches them directly. They are run by volunteers and can be offline.</p>';
$("#services-btn").onclick = () => {
  const open = $("#services").hidden;
  $("#services").hidden = !open;
  $("#services-btn").setAttribute("aria-expanded", String(open));
};
$("#services").addEventListener("click", (e) => {
  const b = e.target.closest("[data-service]");
  if (!b) return;
  $("#services").hidden = true; $("#services-btn").setAttribute("aria-expanded", "false");
  openConversation(b.dataset.service);
});
function renderServiceBar(key, hide) {
  const s = !hide && key ? serviceFor(key) : null;
  $("#service-bar").hidden = !s;
  if (!s) return;
  $("#service-bar").innerHTML = `<div class="small"><b>${esc(s.name)}</b> · ${esc(s.about)}${s.note ? ` <span class="muted">${esc(s.note)}</span>` : ""}
    <a href="${esc(s.doc)}" target="_blank" rel="noopener noreferrer">Documentation ↗</a></div>${s.templates.length ? `<div class="canned-row">${
    s.templates.map(([label, tpl]) => `<button type="button" data-template="${esc(tpl)}" title="${esc(tpl)}">${esc(label)}</button>`).join("")}</div>` : ""}`;
}
// Put the template in the box and select its first blank, ready to type over.
$("#service-bar").addEventListener("click", (e) => {
  const tpl = e.target.dataset.template;
  if (tpl == null) return;
  const box = $("#compose-text");
  box.value = tpl; updateComposeCounter(); box.focus();
  const m = /<[^>]+>/.exec(tpl);
  if (m) box.setSelectionRange(m.index, m.index + m[0].length);
});
$("#canned").addEventListener("click", (e) => {
  const t = e.target.dataset.canned;
  if (t == null) return;
  const box = $("#compose-text");
  box.value = box.value ? `${box.value} ${t}` : t;
  updateComposeCounter(); box.focus();
});

function updateComposeCounter() {
  const n = $("#compose-text").value.length;
  const parts = Math.max(1, Math.ceil(n / 67));
  const el = $("#compose-counter");
  el.textContent = parts > 1 ? `${n} · ${parts} msgs` : `${n}/67`;
  el.classList.toggle("over", parts > 1);
}
$("#compose-text").addEventListener("input", updateComposeCounter);
$("#compose-text").addEventListener("keydown", (e) => {
  if (e.key === "Enter" && !e.shiftKey) { e.preventDefault(); $("#compose").requestSubmit(); }
});
$("#compose").addEventListener("submit", async (e) => {
  e.preventDefault();
  const text = $("#compose-text").value.trim();
  if (!text || !state.activePeer) return;
  if (groupHintFor(state.activePeer)) {
    // Not sent: the operator chooses above whether this is a group or really a station.
    const bar = $("#group-hint");
    bar.classList.add("flash"); setTimeout(() => bar.classList.remove("flash"), 1500);
    toast(`${state.activePeer} looks like a group. Choose above how to send this.`, true);
    return;
  }
  const blank = serviceFor(state.activePeer) && /<[^>]+>/.exec(text);
  if (blank) {
    toast(`Fill in ${blank[0]} before sending.`, true);
    $("#compose-text").focus(); $("#compose-text").setSelectionRange(blank.index, blank.index + blank[0].length);
    return;
  }
  if (await sendMessage(state.activePeer, text, composePath.value(), composeTxOn.value())) { $("#compose-text").value = ""; updateComposeCounter(); }
});

async function sendMessage(to, text, path = null, txOn = null) {
  try {
    const msgs = await api("/api/messages", { method: "POST", body: { to, text, path, tx_on: txOn } });
    msgs.forEach(upsertMessage);
    return true;
  } catch (err) { toast(`Send failed: ${err.message}`, true); return false; }
}

function upsertMessage(m) {
  const isNew = !state.messages.has(m.id);
  state.messages.set(m.id, m);
  if (isNew && m.direction === "in" && !isMuted(m.source)) {
    if (state.view === "messages" && state.activePeer === m.peer && document.hasFocus()) {
      m.read = true; markReadRemote(m.peer);
    } else {
      toast(`✉️ ${m.source}: ${m.text}`);
      notify(`Message from ${m.source}`, m.text);
    }
  }
  renderConversations();
  if (state.stp?.selected && [m.source, m.addressee].includes(state.stp.selected)) stpRefreshSoon();
}
async function markReadRemote(peer) { try { await api("/api/messages/read", { method: "POST", body: { peer } }); } catch { /* ignore */ } }

function notify(title, body) {
  if (!("Notification" in window)) return;
  if (Notification.permission === "granted" && document.hidden) new Notification(title, { body });
}
document.addEventListener("click", () => {
  if ("Notification" in window && Notification.permission === "default") Notification.requestPermission();
}, { once: true });

async function loadMessages() {
  const list = await api(`/api/messages?include_overheard=${$("#show-overheard").checked}`);
  state.messages = new Map(list.map((m) => [m.id, m]));
  renderConversations();
}

// -------------------------------------------------------------- bulletins
const BLN_IDS = [..."0123456789", ..."ABCDEFGHIJKLMNOPQRSTUVWXYZ"];
// Kinds per the spec: BLN0-9 general bulletins, BLNA-Z announcements, BLNn+name group bulletins.
const BLN_KINDS = {
  bulletin: { ids: [..."0123456789"], every: 20, hint: "Bulletins are for news that matters for a few hours. Lines 0–9 are read in order, so a longer notice can span several lines. Sending the same line again replaces it." },
  announcement: { ids: [..."ABCDEFGHIJKLMNOPQRSTUVWXYZ"], every: 60, hint: "Announcements are for notices that stay true for days (a net schedule, a meeting). Send them less often than bulletins. Sending the same letter again replaces it." },
  group: { ids: [..."0123456789"], every: 20, hint: "Group bulletins reach only stations that follow the group name (up to 5 letters or digits), e.g. WX or SKYWN." },
};
const blnKindOf = (b) => (b.group ? "group" : /\d/.test(b.bln_id) ? "bulletin" : "announcement");
const followedBlnGroups = () => (state.cfg?.bulletin_groups || "").split(",").filter(Boolean);
const blnFollowed = (b) => !b.group || !followedBlnGroups().length || followedBlnGroups().includes(b.group);
function setBlnKind(kind, keepInterval = false) {
  const k = BLN_KINDS[kind];
  $("#bln-kind").value = kind;
  const cur = $("#bln-id").value;
  $("#bln-id").innerHTML = k.ids.map((c) => `<option value="${c}">BLN${c}</option>`).join("");
  if (k.ids.includes(cur)) $("#bln-id").value = cur;
  $("#bln-group-wrap").hidden = kind !== "group";
  $("#bln-group").required = kind === "group";
  if (kind !== "group") $("#bln-group").value = "";
  if (!keepInterval) $("#bln-interval").value = k.every;
  $("#bln-hint").textContent = k.hint;
}
$("#bln-kind").addEventListener("change", () => setBlnKind($("#bln-kind").value));
setBlnKind("bulletin");

function renderBulletins() {
  const hours = $("#bln-age").value;
  const cutoff = hours ? Date.now() - Number(hours) * 3600e3 : 0;
  const all = [...state.bulletins.values()];
  const heard = all.filter((b) => !b.local && new Date(b.last_heard).getTime() >= cutoff && viaMatch(b.via));
  const table = (rows) => rows.length ? `<table>
    <thead><tr><th>ID</th><th>From</th><th>Text</th><th>Heard</th></tr></thead>
    <tbody>${rows.sort((a, b) => a.bln_id.localeCompare(b.bln_id) || new Date(b.last_heard) - new Date(a.last_heard)).map((b) => `
      <tr><td class="mono">BLN${esc(b.bln_id)}${esc(b.group)}</td>
      <td>${callLink(b.source)} <button type="button" class="link small" data-call="${esc(b.source)}" title="Message ${esc(b.source)}">✉️</button></td>
      <td>${esc(b.text)}</td>
      <td class="small muted" title="first ${fmtDateTime(b.first_heard)}">${ago(b.last_heard)} ago${b.heard_count > 1 ? ` ×${b.heard_count}` : ""}${viaNote(b.via, "on") ? `<div>${esc(viaNote(b.via, "on"))}</div>` : ""}</td></tr>`).join("")}
    </tbody></table>` : '<div class="empty">Nothing heard.</div>';
  $("#bln-heard").innerHTML = table(heard.filter((b) => blnKindOf(b) === "bulletin"));
  $("#ann-heard").innerHTML = table(heard.filter((b) => blnKindOf(b) === "announcement"));
  // Group bulletins: one chip per group heard (and per group followed); click to follow or unfollow.
  const grouped = heard.filter((b) => b.group);
  const followed = followedBlnGroups();
  const names = [...new Set([...followed, ...grouped.map((b) => b.group)])].sort();
  $("#bln-groups").innerHTML = names.length
    ? names.map((g) => {
        const on = followed.includes(g), n = grouped.filter((b) => b.group === g).length;
        return `<button type="button" class="chip${on ? " on" : ""}" data-follow="${esc(g)}" title="${on ? "Following: click to stop" : "Click to follow this group"}">${on ? "★" : "☆"} ${esc(g)} <span class="muted">${n}</span></button>`;
      }).join("") + `<span class="hint">${followed.length ? "Showing followed groups (★)." : "Following none in particular, so every group is shown. Star one to narrow it down."}</span>`
    : "";
  $("#grp-heard").innerHTML = table(grouped.filter(blnFollowed));

  const mine = all.filter((b) => b.local).sort((a, b) => a.bln_id.localeCompare(b.bln_id));
  $("#bln-mine").innerHTML = mine.length ? `<table><tbody>${mine.map((b) => `
    <tr><td class="mono">BLN${esc(b.bln_id)}${esc(b.group)}</td>
    <td>${esc(b.text)}<div class="small muted">${b.active ? `<span class="pill ok">active</span> every ${Math.round(b.interval_s / 60)} min${b.tx_remaining != null ? `, ${b.tx_remaining} left` : ""}` : '<span class="pill">stopped</span>'} · sent ${b.tx_count}×${b.last_tx ? `, last ${ago(b.last_tx)} ago` : ""}</div></td>
    <td class="actions">
      <button data-edit="${b.id}">Edit</button>
      ${b.active ? `<button data-stop="${b.id}">Stop</button>` : ""}
      <button class="danger" data-del="${b.id}">Delete</button>
    </td></tr>`).join("")}</tbody></table>` : '<div class="empty">None.</div>';
  updateBulletinBadge();
}

function updateBulletinBadge() {
  const n = [...state.bulletins.values()].filter((b) => !b.local && blnFollowed(b) && new Date(b.first_heard).getTime() > state.seenBulletins).length;
  $("#bln-badge").hidden = !n || state.view === "bulletins";
  $("#bln-badge").textContent = n;
}

$("#bln-age").addEventListener("change", renderBulletins);
$("#view-bulletins").addEventListener("click", async (e) => {
  const t = e.target;
  const chip = t.closest("[data-follow]");
  if (chip && state.cfg) {
    const g = chip.dataset.follow, cur = followedBlnGroups();
    const next = cur.includes(g) ? cur.filter((x) => x !== g) : [...cur, g];
    try {
      state.cfg = await api("/api/config", { method: "PUT", body: { ...state.cfg, bulletin_groups: next.join(",") } });
      renderBulletins();
    } catch (err) { toast(`Could not save: ${err.message}`, true); }
    return;
  }
  try {
    if (t.dataset.call) { openConversation(t.dataset.call); showView("messages"); }
    else if (t.dataset.stop) upsertBulletin(await api(`/api/bulletins/${t.dataset.stop}/stop`, { method: "POST" }));
    else if (t.dataset.del) {
      if (!(await askConfirm("Delete this bulletin? It stops being transmitted.", "Delete", true))) return;
      await api(`/api/bulletins/${t.dataset.del}`, { method: "DELETE" });
      state.bulletins.delete(Number(t.dataset.del)); renderBulletins();
    } else if (t.dataset.edit) {
      const b = state.bulletins.get(Number(t.dataset.edit));
      setBlnKind(blnKindOf(b), true);
      $("#bln-id").value = b.bln_id; $("#bln-group").value = b.group; $("#bln-text").value = b.text;
      $("#bln-interval").value = Math.round(b.interval_s / 60) || 10;
      $("#bln-count").value = ""; blnPath.set(b.path ?? null); blnTxOn.set(b.tx_on ?? null); updateBlnCounter(); $("#bln-text").focus();
    }
  } catch (err) { toast(err.message, true); }
});

function updateBlnCounter() { $("#bln-counter").textContent = `${$("#bln-text").value.length}/67`; }
$("#bln-text").addEventListener("input", updateBlnCounter);
$("#bln-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const count = $("#bln-count").value;
  try {
    const b = await api("/api/bulletins", {
      method: "POST",
      body: {
        bln_id: $("#bln-id").value,
        group: $("#bln-group").value.trim().toUpperCase(),
        text: $("#bln-text").value.trim(),
        interval_s: Math.max(60, Number($("#bln-interval").value || 10) * 60),
        count: count ? Number(count) : null,
        path: blnPath.value(),
        tx_on: blnTxOn.value(),
      },
    });
    upsertBulletin(b);
    toast(`BLN${b.bln_id}${b.group} queued for transmit`);
    $("#bln-text").value = ""; updateBlnCounter();
  } catch (err) { toast(err.message, true); }
});

function upsertBulletin(b) { state.bulletins.set(b.id, b); renderBulletins(); }

// ---------------------------------------------------------------- objects
$("#obj-symbols").innerHTML = COMMON_SYMBOLS.map(([t, c]) =>
  `<button type="button" data-t="${esc(t)}" data-c="${esc(c)}" title="${esc(symbolName(t, c))}">${symbolHtml(t, c)}</button>`).join("");
$("#obj-symbols").addEventListener("click", (e) => {
  const b = e.target.closest("button");
  if (!b) return;
  $("#obj-table").value = b.dataset.t; $("#obj-code").value = b.dataset.c; highlightSymbol();
});
function highlightSymbol() {
  document.querySelectorAll("#obj-symbols button").forEach((b) =>
    b.classList.toggle("sel", b.dataset.t === $("#obj-table").value && b.dataset.c === $("#obj-code").value));
}
["#obj-table", "#obj-code"].forEach((s) => $(s).addEventListener("input", highlightSymbol));
// Area objects (APRS 1.0.1 ch. 11): a 7-character descriptor leads the comment
// and the symbol is \\l. Sizes are sent as square roots, so they round.
const AREA_COLOR_NAMES = ["Black", "Blue", "Green", "Cyan", "Red", "Violet", "Yellow", "Gray"];
const AREA_TYPES = { circle: 0, line: 1, ellipse: 2, triangle: 3, box: 4, "line-left": 6 };
const AREA_DESC_RE = /^(\d)(\d\d)(\/\d|1[0-5])(\d\d)/;
$("#obj-area-color").innerHTML = AREA_COLOR_NAMES.map((n, i) => `<option value="${i}"${i === 4 ? " selected" : ""}>${n}</option>`).join("");
function areaDescriptor() {
  const shape = $("#obj-area").value;
  if (!shape) return null;
  const lat = Number($("#obj-lat").value) || 0;
  const root = (km, perDeg) => Math.max(1, Math.min(99, Math.round(Math.sqrt((km / perDeg) * 100))));
  const unitKm = metric() ? 1 : KM_PER_MI; // the sizes are typed in the display unit
  const yy = root((Number($("#obj-area-h").value) || 1) * unitKm, 111.2);
  const kmLon = 111.2 * Math.max(0.05, Math.cos((lat * Math.PI) / 180));
  const xx = root((Number($("#obj-area-w").value) || 1) * unitKm, kmLon);
  const isLine = shape.startsWith("line");
  const type = AREA_TYPES[shape] + (!isLine && $("#obj-area-fill").checked ? 5 : 0);
  const p2 = (v) => String(v).padStart(2, "0");
  return { code: `${type}${p2(yy)}/${$("#obj-area-color").value}${p2(xx)}`, h: (yy * yy) / 100 * 111.2, w: (xx * xx) / 100 * kmLon };
}
function objCommentMax() { return $("#obj-area").value ? 36 : 43; }
function refreshObjArea() {
  const d = areaDescriptor();
  $("#obj-area-opts").hidden = !d;
  $("#obj-comment").maxLength = objCommentMax();
  if ($("#obj-comment").value.length > objCommentMax()) $("#obj-comment").value = $("#obj-comment").value.slice(0, objCommentMax());
  $("#obj-counter").textContent = `${$("#obj-comment").value.length}/${objCommentMax()}`;
  if (!d) return;
  $("#obj-table").value = "\\"; $("#obj-code").value = "l"; highlightSymbol();
  $("#obj-area-fill").disabled = $("#obj-area").value.startsWith("line");
  const size = (km) => { const v = uDist(km); return `${v.toFixed(v < 10 ? 1 : 0)} ${distUnit()}`; };
  $("#obj-area-note").textContent = `Sends ${d.code}: about ${size(d.h)} tall × ${size(d.w)} wide (sizes round to what the format can express). Uses 7 of the comment's 43 characters and the area symbol.`;
}
["#obj-area", "#obj-area-h", "#obj-area-w", "#obj-area-color", "#obj-area-fill", "#obj-lat"].forEach((s) => $(s).addEventListener("input", refreshObjArea));
// Split a stored comment back into the area controls and the plain text.
function loadObjArea(o) {
  const m = o.symbol_table === "\\" && o.symbol_code === "l" ? AREA_DESC_RE.exec(o.comment || "") : null;
  let text = o.comment || "";
  $("#obj-area").value = "";
  if (m) {
    const type = Number(m[1]);
    const base = type === 1 || type === 6 ? type : type % 5;
    $("#obj-area").value = Object.keys(AREA_TYPES).find((k) => AREA_TYPES[k] === base) || "";
    $("#obj-area-fill").checked = type !== 6 && type >= 5;
    const lat = Number(o.lat) || 0;
    $("#obj-area-h").value = Math.max(1, Math.round(uDist((Number(m[2]) ** 2 / 100) * 111.2)));
    $("#obj-area-w").value = Math.max(1, Math.round(uDist((Number(m[4]) ** 2 / 100) * 111.2 * Math.max(0.05, Math.cos((lat * Math.PI) / 180)))));
    $("#obj-area-color").value = String(Number(m[3].replace("/", "")) % 8);
    text = text.slice(7);
  }
  $("#obj-comment").value = text;
  refreshObjArea();
}
$("#obj-comment").addEventListener("input", () => { $("#obj-counter").textContent = `${$("#obj-comment").value.length}/${objCommentMax()}`; });

// Let the user click a point on the map, then return to `returnView`.
let pickReturnView = null;
function pickOnMap(hint, returnView, onPick) {
  pickReturnView = returnView;
  showView("map");
  $("#map-hint").textContent = `${hint} (Esc to cancel)`;
  $("#map-hint").hidden = false;
  map.pick((lat, lon) => {
    $("#map-hint").hidden = true;
    onPick(lat, lon);
    showView(returnView);
  });
}
$("#obj-pick").onclick = () => pickOnMap("Click the map to place the object", "objects", (lat, lon) => {
  $("#obj-lat").value = lat.toFixed(5); $("#obj-lon").value = lon.toFixed(5);
});
document.addEventListener("keydown", (e) => {
  if (e.key === "Escape" && map.pickCallback) { map.pick(null); $("#map-hint").hidden = true; showView(pickReturnView || "map"); }
});

function resetObjectForm() {
  $("#obj-form").reset();
  $("#obj-form-title").textContent = "New object";
  $("#obj-name").readOnly = false;
  $("#obj-table").value = "/"; $("#obj-code").value = "/";
  refreshObjArea();
  objPath.set(null);
  objTxOn.set(null);
  highlightSymbol();
}
$("#obj-reset").onclick = resetObjectForm;

function fillObjectForm(o) {
  $("#obj-form-title").textContent = state.objects.has(o.id) ? `Edit ${o.name}` : "New object";
  $("#obj-name").value = o.name;
  $("#obj-lat").value = Number(o.lat).toFixed(5); $("#obj-lon").value = Number(o.lon).toFixed(5);
  $("#obj-table").value = o.symbol_table; $("#obj-code").value = o.symbol_code;
  loadObjArea(o);
  $("#obj-interval").value = o.killed ? 10 : Math.round((o.interval_s || 600) / 60);
  $("#obj-count").value = "";
  objPath.set(o.path ?? null);
  objTxOn.set(o.tx_on ?? null);
  highlightSymbol();
}

$("#obj-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const count = $("#obj-count").value;
  try {
    const o = await api("/api/objects", {
      method: "POST",
      body: {
        name: $("#obj-name").value,
        lat: Number($("#obj-lat").value),
        lon: Number($("#obj-lon").value),
        symbol_table: $("#obj-table").value,
        symbol_code: $("#obj-code").value,
        comment: (areaDescriptor()?.code || "") + $("#obj-comment").value,
        interval_s: Math.max(60, Number($("#obj-interval").value || 10) * 60),
        count: count ? Number(count) : null,
        path: objPath.value(),
        tx_on: objTxOn.value(),
      },
    });
    upsertObject(o);
    toast(`Object ${o.name} queued for transmit`);
    resetObjectForm();
  } catch (err) { toast(err.message, true); }
});

function renderObjects() {
  const list = [...state.objects.values()].sort((a, b) => a.name.localeCompare(b.name));
  $("#obj-list").innerHTML = list.length ? `<table>
    <thead><tr><th></th><th>Name</th><th>Position</th><th>Beacon</th><th></th></tr></thead>
    <tbody>${list.map((o) => `<tr>
      <td>${symbolHtml(o.symbol_table, o.symbol_code)}</td>
      <td><strong>${callLink(o.name)}</strong><div class="small muted">${esc(o.comment)}</div></td>
      <td class="small mono">${fmtCoord(o.lat, o.lon)}<br>${maidenhead(o.lat, o.lon)}</td>
      <td class="small">${o.killed ? (o.active ? '<span class="pill warn">killing…</span>' : '<span class="pill bad">killed</span>')
        : o.active ? `<span class="pill ok">every ${Math.round(o.interval_s / 60)} min</span>${o.tx_remaining != null ? ` ${o.tx_remaining} left` : ""}` : '<span class="pill">stopped</span>'}
        <div class="muted">sent ${o.tx_count}×${o.last_tx ? `, last ${ago(o.last_tx)} ago` : ""} · ${esc(pathLabel(o.path))}</div></td>
      <td class="actions">
        <button data-show="${o.id}">Map</button>
        <button data-edit="${o.id}">${o.killed ? "Revive" : "Edit"}</button>
        ${!o.killed ? `<button class="danger" data-kill="${o.id}" title="Transmit a kill so other stations remove it">Kill</button>` : ""}
        <button class="danger" data-del="${o.id}" title="Forget locally (no kill sent)">Delete</button>
      </td></tr>`).join("")}</tbody></table>` : '<div class="empty">No objects yet. Create one here, or right-click the map.</div>';
}

$("#obj-list").addEventListener("click", async (e) => {
  const t = e.target.closest("button");
  if (!t) return;
  const id = Number(t.dataset.show || t.dataset.edit || t.dataset.kill || t.dataset.del);
  const o = state.objects.get(id);
  try {
    if (t.dataset.show) { showView("map"); selectStation(o.name, true); }
    else if (t.dataset.edit) fillObjectForm(o);
    else if (t.dataset.kill) {
      if (!(await askConfirm(`Kill object ${o.name}? A kill is transmitted 3× so other stations remove it.`, "Kill", true))) return;
      upsertObject(await api(`/api/objects/${id}/kill`, { method: "POST" }));
    } else if (t.dataset.del) {
      if (!(await askConfirm(`Delete ${o.name} locally? No kill will be transmitted${o.killed ? "" : " — other stations will keep showing it until it ages out"}.`, "Delete", true))) return;
      await api(`/api/objects/${id}`, { method: "DELETE" });
      removeObject(id, o.name);
    }
  } catch (err) { toast(err.message, true); }
});

function upsertObject(o) { state.objects.set(o.id, o); renderObjects(); }
function removeObject(id, name) {
  state.objects.delete(id); renderObjects();
  const st = state.stations.get(name);
  if (st && st.local) { state.stations.delete(name); map.removeStation(name); scheduleStationList(); }
  if (state.stp?.all.get(name)?.local) {
    state.stp.all.delete(name);
    if (state.stp.selected === name) stpSelect(null);
    if (state.view === "stations") renderStationsList();
  }
}



// ------------------------------------------------- weather & telemetry panels
state.stExtra = null;
const compass = (d) => ["N", "NE", "E", "SE", "S", "SW", "W", "NW"][Math.round(((d % 360) / 45)) % 8];
// Weather readings in the display units (state.units, near the top).
const uTemp = (f) => (metric() ? (f - 32) / 1.8 : f);
const uSpeed = (mph) => (metric() ? mph * 1.609344 : mph);
const uRain = (inch) => (metric() ? inch * 25.4 : inch);
const tempUnit = () => (metric() ? "°C" : "°F");
const speedUnit = () => (metric() ? "km/h" : "mph");
const rainUnit = () => (metric() ? "mm" : "in");
const fmtRainV = (inch) => uRain(inch).toFixed(metric() ? 1 : 2);

function wxSummary(w) {
  const parts = [];
  if (w.temp_f != null) parts.push(`${Math.round(uTemp(w.temp_f))}${tempUnit()}`);
  if (w.wind_mph != null) parts.push(`wind ${Math.round(uSpeed(w.wind_mph))} ${speedUnit()}${w.wind_dir != null && w.wind_mph > 0 ? " " + compass(w.wind_dir) : ""}`);
  if (w.humidity != null) parts.push(`${Math.round(w.humidity)}%`);
  return parts.join(" · ");
}
function wxCells(w) {
  const cell = (k, v, unit = "") => `<div><div class="k">${k}</div><div class="v">${v}<small> ${unit}</small></div></div>`;
  const out = [];
  if (w.temp_f != null) out.push(cell("Temp", uTemp(w.temp_f).toFixed(metric() ? 1 : 0), tempUnit()));
  if (w.humidity != null) out.push(cell("Humidity", Math.round(w.humidity), "%"));
  if (w.pressure_mb != null) out.push(cell("Pressure", w.pressure_mb.toFixed(1), "mb"));
  if (w.wind_mph != null) out.push(cell("Wind", Math.round(uSpeed(w.wind_mph)), `${speedUnit()}${w.wind_dir != null && w.wind_mph > 0 ? " " + compass(w.wind_dir) : ""}`));
  if (w.gust_mph != null) out.push(cell("Gust", Math.round(uSpeed(w.gust_mph)), speedUnit()));
  if (w.rain_1h_in != null) out.push(cell("Rain 1 h", fmtRainV(w.rain_1h_in), rainUnit()));
  if (w.rain_24h_in != null) out.push(cell("Rain 24 h", fmtRainV(w.rain_24h_in), rainUnit()));
  if (w.rain_midnight_in != null) out.push(cell("Rain today", fmtRainV(w.rain_midnight_in), rainUnit()));
  if (w.luminosity != null) out.push(cell("Sun", Math.round(w.luminosity), "W/m²"));
  return out.join("");
}

// Small single-series line chart (SVG string). Points: [{t: ms, v: number}].
// Hover is handled by one delegated listener through data-tip attributes.
// The tooltip shows data-tip as HTML, so text in it is escaped twice: once for the HTML inside the
// tooltip and once for the attribute. Telemetry names and units come from the air.
function miniLine(points, { unit = "", label = "" }) {
  const pts = points.filter((p) => p.v != null && !Number.isNaN(p.v));
  if (pts.length < 2) return "";
  const W = 270, H = 64, padL = 30, padB = 12, padT = 4;
  let lo = Math.min(...pts.map((p) => p.v)), hi = Math.max(...pts.map((p) => p.v));
  if (hi - lo < 1e-9) { lo -= 1; hi += 1; }
  const t0 = pts[0].t, t1 = pts.at(-1).t || t0 + 1;
  const x = (t) => padL + ((t - t0) / Math.max(1, t1 - t0)) * (W - padL - 4);
  const y = (v) => padT + (1 - (v - lo) / (hi - lo)) * (H - padB - padT);
  const fmt = (v) => (Math.abs(v) >= 100 ? v.toFixed(0) : v.toFixed(1)).replace(/\.0$/, "");
  const d = pts.map((p, i) => `${i ? "L" : "M"}${x(p.t).toFixed(1)},${y(p.v).toFixed(1)}`).join(" ");
  const bw = (W - padL - 4) / pts.length;
  const hits = pts.map((p, i) => `<rect class="hit" x="${(x(p.t) - bw / 2).toFixed(1)}" y="0" width="${Math.max(2, bw).toFixed(1)}" height="${H}" fill="transparent" data-tip="${esc(`${esc(label)} <strong>${fmt(p.v)}${esc(unit)}</strong><br>${new Date(p.t).toLocaleString([], { weekday: "short", hour: "numeric", minute: "2-digit" })}`)}"/>`).join("");
  const last = pts.at(-1);
  return `<div class="mini-title"><span>${esc(label)}</span><span>${fmt(lo)}–${fmt(hi)}${esc(unit)}</span></div>
    <div class="mini-chart viz"><svg viewBox="0 0 ${W} ${H}" preserveAspectRatio="none" role="img" aria-label="${esc(label)}">
      <g class="grid"><line x1="${padL}" x2="${W}" y1="${y(lo)}" y2="${y(lo)}"/><line x1="${padL}" x2="${W}" y1="${y(hi)}" y2="${y(hi)}"/></g>
      <g class="axis"><text x="${padL - 3}" y="${y(hi) + 3}" text-anchor="end">${fmt(hi)}</text><text x="${padL - 3}" y="${y(lo) + 3}" text-anchor="end">${fmt(lo)}</text>
        <text x="${padL}" y="${H - 1}">${new Date(t0).toLocaleTimeString([], { hour: "numeric" })}</text><text x="${W - 4}" y="${H - 1}" text-anchor="end">${new Date(t1).toLocaleTimeString([], { hour: "numeric" })}</text></g>
      <path d="${d}" fill="none" stroke="var(--series-rx)" stroke-width="2" stroke-linejoin="round" vector-effect="non-scaling-stroke"/>
      <circle cx="${x(last.t).toFixed(1)}" cy="${y(last.v).toFixed(1)}" r="3" fill="var(--series-rx)" stroke="var(--panel)" stroke-width="2"/>
      ${hits}</svg></div>`;
}

// Weather and telemetry charts for a station over the last `hours` (at most 168). Throws if a
// request fails.
async function stationChartsHtml(st, hours) {
  const name = st.name, span = hours >= 48 ? `${hours / 24} days` : `${hours} h`;
  let html = "";
  {
    if (st.weather) {
      const w = await api(`/api/stations/${encodeURIComponent(name)}/weather?hours=${hours}`);
      const series = (key, conv = (v) => v) => w.series.map((r) => ({ t: new Date(r.ts).getTime(), v: r[key] == null ? null : conv(r[key]) }));
      html += `<div class="sec-h">Weather · ${ago(st.weather.ts)} ago</div><div class="wx-grid">${wxCells(w.latest || st.weather)}</div>`
        + miniLine(series("temp_f", uTemp), { unit: tempUnit(), label: `Temperature, ${span}` })
        + miniLine(series("wind_mph", uSpeed), { unit: " " + speedUnit(), label: `Wind, ${span}` })
        + miniLine(series("pressure_mb"), { unit: " mb", label: `Pressure, ${span}` });
    }
    if (st.telemetry) {
      const t = await api(`/api/stations/${encodeURIComponent(name)}/telemetry?hours=${hours}`);
      const live = t.channels.filter((c) => c.value != null);
      html += `<div class="sec-h">Telemetry${t.title ? " · " + esc(t.title) : ""} · ${ago(st.telemetry.ts)} ago</div>
        <div class="wx-grid">${live.map((c) => `<div><div class="k">${esc(c.name)}</div><div class="v">${c.value}<small> ${esc(c.unit)}</small></div></div>`).join("")}</div>
        <div class="bit-row">${t.bits.filter((b) => t.defined ? b.name && !/^B\d$/.test(b.name) : true).map((b) => `<span class="pill ${b.on ? "ok" : ""}" title="${esc(b.label || "")}">${esc(b.name)} ${b.on ? "on" : "off"}</span>`).join("")}</div>`
        + (t.defined ? "" : '<div class="small muted">No labels heard yet for this station (raw values shown).</div>')
        + t.channels.map((c, i) => miniLine(t.series.map((r) => ({ t: new Date(r.ts).getTime(), v: r.values[i] })), { unit: c.unit ? " " + c.unit : "", label: `${c.name}, ${span}` })).join("");
    }
  }
  return html;
}

async function loadStationExtra(st) {
  const name = st.name;
  let html;
  try { html = await stationChartsHtml(st, 24); } catch { return; }
  if (state.stExtra?.name === name) state.stExtra.html = html;
  const wrap = $("#station-extra");
  if (wrap && state.selected === name) wrap.innerHTML = html;
}

// One tooltip for every chart; anything with data-tip shows it on hover.
document.body.appendChild($("#chart-tip"));
document.addEventListener("mousemove", (e) => {
  const el = e.target.closest?.("[data-tip]");
  const tip = $("#chart-tip");
  if (!el) { if (tip.dataset.auto) { tip.hidden = true; delete tip.dataset.auto; } return; }
  tip.innerHTML = el.dataset.tip; tip.hidden = false; tip.dataset.auto = "1";
  tip.style.left = `${Math.min(e.clientX + 12, window.innerWidth - 200)}px`; tip.style.top = `${e.clientY + 12}px`;
});

// ------------------------------------------------------- packet inspector
state.pktSel = null;
state.stPkts = null;
$("#pkt-body").addEventListener("click", (e) => {
  const tr = e.target.closest("tr[data-pkt]");
  if (tr) openPacket(Number(tr.dataset.pkt));
});

async function openPacket(id, { panel = "#pkt-detail" } = {}) {
  let d;
  try { d = await api(`/api/packets/${id}`); } catch (err) { toast(err.message, true); return; }
  const own = panel === "#pkt-detail"; // the Packets page's panel; others leave its selection alone
  if (own) {
    state.pktSel = id;
    document.querySelectorAll("#pkt-body tr").forEach((tr) => tr.classList.toggle("sel", Number(tr.dataset.pkt) === id));
  }
  const el = $(panel);
  el.hidden = false;
  el.innerHTML = packetDetailHtml(d);
  el.querySelector("[data-route]")?.addEventListener("click", () => showRoute(d));
  el.querySelector("[data-close]")?.addEventListener("click", () => {
    el.hidden = true;
    if (own) { state.pktSel = null; renderPackets(); }
  });
  el.querySelectorAll("[data-station]").forEach((b) => b.addEventListener("click", () => {
    showView("map"); selectStation(b.dataset.station, true);
  }));
}

function packetDetailHtml(d) {
  const dec = d.decoded || {};
  const kv = [];
  kv.push(["When", `${fmtDateTime(d.ts)} (${ago(d.ts)} ago)`]);
  kv.push(["Direction", d.direction === "tx" ? "Sent by you" : "Received"]);
  kv.push(["From", callLink(d.source)]);
  if (d.tnc || d.via) kv.push([d.direction === "tx" ? "Sent via" : "Heard on", esc(viaLabel(d.via) || d.tnc) + (d.duplicate ? ' <span class="pill" title="Another TNC heard it first; this copy was logged but not acted on">duplicate</span>' : "")]);
  kv.push(["Type", esc(dec.type) + (dec.third_party ? " (third-party)" : "")]);
  if (d.device) kv.push(["Device", esc(d.device)]);
  if (dec.name) kv.push([d.ptype === "item" ? "Item" : "Object", `${callLink(dec.name)}${dec.alive === false ? ' <span class="pill bad">killed</span>' : ""}`]);
  const pos = dec.position;
  if (pos) {
    kv.push(["Position", `${fmtCoord(pos.lat, pos.lon)} · ${maidenhead(pos.lat, pos.lon)}`]);
    kv.push(["Symbol", `${symbolHtml(pos.symbol_table, pos.symbol_code)} ${esc(symbolName(pos.symbol_table, pos.symbol_code))} <code>${esc(pos.symbol_table + pos.symbol_code)}</code>`]);
    if (pos.course || pos.speed_knots) kv.push(["Motion", `${pos.course ?? "—"}° · ${Math.round((pos.speed_knots || 0) * 1.15078)} mph`]);
    if (pos.altitude_ft != null) kv.push(["Altitude", `${Math.round(pos.altitude_ft)} ft`]);
  }
  if (dec.area) kv.push([dec.area.format === "storm" ? "Storm" : "Area", areaText(dec.area)]);
  if (pos && pos.phg) kv.push(["PHG", `${pos.phg.power_w} W, ${pos.phg.height_ft} ft, ${pos.phg.gain_db} dBi${pos.phg.dir_deg ? `, ${compass(pos.phg.dir_deg)}` : ", omni"} · range ≈ ${pos.phg.range_mi} mi`]);
  if (dec.weather) kv.push(["Weather", `<div class="wx-grid">${wxCells(dec.weather)}</div>`]);
  if (dec.telemetry && dec.telemetry.analog) kv.push(["Telemetry", `#${esc(dec.telemetry.seq)} · analog ${dec.telemetry.analog.join(", ")} · bits <code>${esc(dec.telemetry.bits)}</code>`]);
  if (dec.telemetry && dec.telemetry.def) kv.push(["Telemetry labels", `${esc(dec.telemetry.def)} for ${callOrText(dec.addressee)}: ${esc(dec.telemetry.values.join(", "))}`]);
  if (dec.type === "query") kv.push(["Query", `?${esc(dec.text)}?`]);
  if (dec.addressee && !(dec.telemetry && dec.telemetry.def)) kv.push(["To", callOrText(dec.addressee)]);
  if (dec.text != null) kv.push(["Text", esc(dec.text)]);
  if (dec.msgno) kv.push(["Msg #", esc(dec.msgno) + (dec.reply_ack ? ` (acks ${esc(dec.reply_ack)})` : "")]);
  if (dec.bulletin_id) kv.push(["Bulletin", `BLN${esc(dec.bulletin_id)}${esc(dec.bulletin_group || "")}`]);
  if (dec.status) kv.push(["Status", esc(dec.status)]);
  if (dec.comment) kv.push(["Comment", esc(dec.comment)]);
  if (dec.error) kv.push(["Decode error", `<span class="bad-text">${esc(dec.error)}</span>`]);

  const hops = d.hops.length ? `<ul class="hops">${d.hops.map((h, i) => `
    <li><span class="n">${i + 1}</span><span class="grow"><strong>${!h.alias && !isServerHop(d.hops, i) && isCallsign(h.call) ? callLink(h.call) : esc(h.call)}</strong>
      ${h.alias ? '<span class="small muted">alias</span>' : h.device ? `<span class="small muted">${esc(h.device)}</span>` : ""}
      ${!h.alias && h.used ? (h.lat != null ? `<div class="small muted">${fmtCoord(h.lat, h.lon)}</div>` : '<div class="small muted">position unknown</div>') : ""}</span>
      ${d.direction === "tx" ? '<span class="pill">requested</span>' : h.used ? '<span class="pill ok">✓ relayed</span>' : '<span class="pill">unused</span>'}</li>`).join("")}</ul>`
    : '<div class="small muted">No digipeaters in the path.</div>';

  const r = d.route || [];
  const servers = new Set(d.hops.filter((h, i) => isServerHop(d.hops, i)).map((h) => h.call));
  const linkable = (c) => !servers.has(c) && isCallsign(c);
  const routeTxt = r.length > 1 ? `${r.map((p, i) => (i === 0 || linkable(p.call) ? callLink(p.call) : esc(p.call))).join(" → ")}${d.route_km ? ` · ${fmtDist(d.route_km)}` : ""}` : "";
  const routeNote = d.direction === "rx" && !d.receiver_known ? '<p class="hint">Set your location in Settings to draw the last hop to you.</p>' : "";
  const unk = d.unlocated_digis?.length ? `<p class="hint">No known position for ${d.unlocated_digis.map((c) => (linkable(c) ? callLink(c) : esc(c))).join(", ")} yet, so that hop is skipped on the map.</p>` : "";
  return `
    <div style="display:flex;justify-content:space-between;align-items:center">
      <strong>Packet #${d.id}</strong><button class="link" data-close>Close</button></div>
    <div class="raw" style="margin-top:6px">${esc(d.raw)}</div>
    <h3>Decoded</h3><dl>${kv.map(([k, v]) => `<dt>${k}</dt><dd>${v}</dd>`).join("")}</dl>
    <h3>Path · ${textCallLinks(d.how)}</h3>${hops}
    <h3>Route</h3>
    ${routeTxt ? `<div>${routeTxt}</div><button data-route style="margin-top:6px">Show route on map</button>` : '<div class="small muted">Not enough known positions to draw a route.</div>'}
    ${unk}${routeNote}
    <p style="margin-top:10px"><button class="link" data-station="${esc(dec.name || d.source)}">Open ${esc(dec.name || d.source)} on the map</button></p>`;
}

function showRoute(d) {
  const pts = d.route || [];
  if (pts.length < 1) return;
  map.setRoute(pts);
  showView("map");
  const lats = pts.map((p) => p.lat), lons = pts.map((p) => p.lon);
  const pad = 0.02;
  map.fitBounds({ west: Math.min(...lons) - pad, east: Math.max(...lons) + pad, south: Math.min(...lats) - pad, north: Math.max(...lats) + pad });
  const box = $("#route-box");
  box.hidden = false;
  box.innerHTML = `<span><strong>Packet #${d.id}</strong> · ${esc(d.how)}${d.route_km ? ` · ${fmtDist(d.route_km)}` : ""}</span><button class="link" data-clear>Clear route</button>`;
  box.querySelector("[data-clear]").onclick = () => { map.setRoute(null); box.hidden = true; };
}

// ---- hover traces: how a station's latest packet reached you
const traceCache = new Map(); // name -> {count, route, how, km}
let traceSeq = 0, traceTimer = null;
async function hoverTrace(name) {
  const seq = ++traceSeq;
  const info = $("#hover-info");
  if (!name) { map.setHoverRoute(null); info.hidden = true; return; }
  const st = state.stations.get(name);
  let entry = traceCache.get(name);
  if (!entry || entry.count !== st?.packet_count) {
    try {
      const d = await api(`/api/stations/${encodeURIComponent(name)}/route`);
      entry = { count: st?.packet_count, route: d?.route || [], how: d?.how || "no packets stored", km: d?.route_km, ts: d?.ts };
      traceCache.set(name, entry);
    } catch { return; }
  }
  if (seq !== traceSeq) return; // pointer already moved on
  map.setHoverRoute(entry.route);
  info.hidden = false;
  info.textContent = `${name} · ${entry.how}${entry.km ? ` · ${fmtDist(entry.km)}` : ""}${entry.ts ? ` · ${ago(entry.ts)} ago` : ""}`
    + (entry.route.length < 2 && entry.how !== "no packets stored" ? " (not enough known positions to draw)" : "");
}
function scheduleTrace(name) {
  clearTimeout(traceTimer);
  traceTimer = setTimeout(() => hoverTrace(name), name ? 80 : 0);
}
map.onHover = scheduleTrace;
$("#station-list").addEventListener("mouseover", (e) => {
  const li = e.target.closest("li[data-name]");
  if (li) scheduleTrace(li.dataset.name);
});
$("#station-list").addEventListener("mouseleave", () => scheduleTrace(null));

async function loadStationPackets(name) {
  let list;
  try { list = await api(`/api/stations/${encodeURIComponent(name)}/packets?limit=25`); } catch { return; }
  if (state.selected !== name) return;
  const via = {};
  list.filter((p) => p.direction === "rx").forEach((p) => { via[p.how] = (via[p.how] || 0) + 1; });
  const viaTxt = Object.entries(via).sort((a, b) => b[1] - a[1]).map(([k, n]) => `${textCallLinks(k)} (${n})`).join(", ");
  const html = list.length ? `
    <h4 style="margin:10px 0 2px;font-size:12px;color:var(--muted)">HEARD</h4>
    <div class="small">${viaTxt || "—"}</div>
    <h4 style="margin:10px 0 2px;font-size:12px;color:var(--muted)">RECENT PACKETS · click to see the route</h4>
    <ul class="station-pkts">${list.slice(0, 12).map((p) => `
      <li data-pkt="${p.id}"><span class="muted">${fmtTime(p.ts)}</span><span>${p.direction === "tx" ? "⬆" : "⬇"} ${textCallLinks(p.how)}</span></li>`).join("")}</ul>`
    : '<div class="small muted" style="margin-top:8px">No packets stored.</div>';
  if (state.stPkts?.name === name) state.stPkts.html = html;
  const wrap = $("#station-pkts-wrap");
  if (wrap) wrap.innerHTML = html;
}
$("#station-detail").addEventListener("click", async (e) => {
  const li = e.target.closest("li[data-pkt]");
  if (!li) return;
  try { showRoute(await api(`/api/packets/${li.dataset.pkt}`)); } catch (err) { toast(err.message, true); }
});

// ---------------------------------------------------------- stations page
// Every station, object and item the app knows, with one page of details each: what it is,
// where it has been, its weather and telemetry, its messages, bulletins, alerts and packets.
const ST_LIST_MAX = 300;
const ST_RANGES = [6, 24, 168]; // hours; the packet log (and so tracks and charts) keeps 7 days by default
state.stp = {
  all: new Map(), loaded: 0, selected: localStorage.getItem("stationsSel") || null, st: null, ov: null,
  seq: 0, trackHours: 24, chartHours: 24, listTimer: null, refreshTimer: null, fitted: "",
};
let stMap = null;
(() => {
  const age = localStorage.getItem("stationsAge");
  $("#st-age").value = age !== null && [...$("#st-age").options].some((o) => o.value === age) ? age : "24";
})();


// Open a station, object or item on the Stations page, from anywhere. A name with no entry of
// its own (a digipeater heard only in paths, a station that has only sent messages) leaves you
// where you are with a note. Names are used exactly as stored: object names may start or end
// with a space.
const stpBack = []; // pages left by a callsign link, for the browser's Back button
async function openStationPage(name) {
  if (name == null || name === "" || displayMode()) return;
  name = String(name);
  if (!$("#bell-menu").hidden) { $("#bell-menu").hidden = true; renderAlerts(); }
  for (const id of ["#map-opts", ".tabs"]) document.querySelector(id).classList.remove("open");
  for (const id of ["#src-menu", "#ctx-menu"]) $(id).hidden = true;
  if (!state.stations.has(name) && !state.stp.all.has(name)) {
    try { await api(`/api/stations/${encodeURIComponent(name)}`); } catch (err) {
      toast(/not found/.test(err.message)
        ? `${name} has no page of its own: it has been heard only in paths or messages, or has been forgotten`
        : err.message, true);
      return;
    }
  }
  stpSelect(name); // first, so stpShow sees it loading and does not start another
  if (state.view !== "stations") {
    stpBack.push(state.view);
    history.pushState({ stationPage: name }, "");
    showView("stations");
  }
}
window.addEventListener("popstate", () => { if (stpBack.length && !displayMode()) showView(stpBack.pop()); });
// Capture phase: runs before a clickable row's own handler (open the packet, the conversation),
// and stops it.
document.addEventListener("click", (e) => {
  const b = e.target.closest?.("[data-call-link]");
  if (!b) return;
  e.preventDefault();
  e.stopPropagation();
  openStationPage(b.dataset.callLink);
}, true);

const rangeLabel = (h) => (h >= 48 ? `${h / 24} days` : `${h} h`);
const rangeButtons = (which, cur) => ST_RANGES.map((h) =>
  `<button type="button" data-range="${which}" data-h="${h}" class="${h === cur ? "active" : ""}">${rangeLabel(h)}</button>`).join("");
function kmBetween(a, b) {
  const rad = Math.PI / 180, p1 = a.lat * rad, p2 = b.lat * rad, dl = (b.lon - a.lon) * rad;
  const x = Math.sin((p2 - p1) / 2) ** 2 + Math.cos(p1) * Math.cos(p2) * Math.sin(dl / 2) ** 2;
  return 2 * 6371.0088 * Math.asin(Math.sqrt(x));
}

function stpShow() {
  if (!state.stp.loaded || Date.now() - state.stp.loaded > 60000) loadStationsList();
  else renderStationsList();
  const sel = state.stp.selected;
  if (sel && sel === state.stp.loading) { /* already on its way (openStationPage) */ }
  else if (sel && state.stp.st?.name !== sel) stpSelect(sel, { quiet: true });
  else if (sel) stpRefreshSoon(0);
  if (stMap) stMap.redraw();
}

async function loadStationsList() {
  const h = $("#st-age").value;
  try {
    const list = await api(`/api/stations${h ? `?hours=${h}` : ""}`);
    state.stp.all = new Map(list.map((st) => [st.name, st]));
    state.stp.loaded = Date.now();
  } catch (err) { toast(`Stations: ${err.message}`, true); return; }
  renderStationsList();
}

// A search: W1AW* or W1AW-? match callsigns; anything else is looked for in the name,
// sender, comment, status and device.
function stpMatcher(q) {
  q = q.trim().toUpperCase();
  if (!q) return () => true;
  if (/[*?]/.test(q)) {
    const re = new RegExp("^" + q.replace(/[.+^${}()|[\]\\]/g, "\\$&").replace(/\*/g, ".*").replace(/\?/g, ".") + "$");
    return (st) => re.test(st.name.toUpperCase()) || (st.kind !== "station" && re.test(st.source.toUpperCase()));
  }
  return (st) => [st.name, st.source, st.comment, st.status, st.device].some((v) => (v || "").toUpperCase().includes(q));
}
function stpKindOk(st, kind) {
  switch (kind) {
    case "station": return st.kind === "station";
    case "object": return st.kind !== "station";
    case "weather": return !!st.weather;
    case "telemetry": return !!st.telemetry;
    case "moving": return (st.speed_knots || 0) > 0;
    case "mine": return stpMine(st);
    default: return true;
  }
}

// Your station (any SSID of your callsign) or one of your objects.
function stpMine(st) {
  const me = (state.status?.mycall || "").split("-")[0];
  return st.local || (st.kind === "station" && !!me && st.name.split("-")[0] === me);
}

function renderStationsList() {
  const match = stpMatcher($("#st-search").value), kind = $("#st-kind").value, sort = $("#st-sort").value;
  const h = Number($("#st-age").value) || 0, now = Date.now();
  const where = new Map();
  const dist = (st) => {
    if (!where.has(st.name)) where.set(st.name, st.lat == null ? null : fromHere(st.lat, st.lon));
    return where.get(st.name);
  };
  const rows = [...state.stp.all.values()].filter((st) => (st.local || viaMatch(st.heard_on)) && stpKindOk(st, kind)
    && match(st) && (!h || st.local || now - Date.parse(st.last_heard) <= h * 3600e3));
  const order = {
    heard: (a, b) => Date.parse(b.last_heard) - Date.parse(a.last_heard),
    name: (a, b) => a.name.localeCompare(b.name, undefined, { numeric: true }),
    pkts: (a, b) => b.packet_count - a.packet_count,
    dist: (a, b) => {
      const x = dist(a)?.km ?? Infinity, y = dist(b)?.km ?? Infinity;
      return x === y ? 0 : x - y;
    },
  }[sort] || (() => 0);
  rows.sort(order);
  const notes = [rows.length > ST_LIST_MAX
    ? `${rows.length} found · showing the first ${ST_LIST_MAX}; narrow the search for the rest`
    : `${rows.length} found`];
  if (state.stp.all.size >= 5000) notes.push("only the 5000 heard most recently are loaded: choose a shorter time to search the rest");
  if (sort === "dist" && !state.cfg?.beacon_lat) notes.push("set your location in Settings, My beacon, to sort by distance");
  $("#st-count").textContent = notes.join(" · ");
  $("#st-list").innerHTML = rows.slice(0, ST_LIST_MAX).map((st) => {
    const d = dist(st);
    const sub = st.kind !== "station" ? `${esc(st.kind)} by ${callLink(st.source)}` : esc(st.comment || st.status || st.device || "");
    return `<li data-name="${esc(st.name)}" class="${st.name === state.stp.selected ? "sel" : ""}">
      <span class="sym">${symbolHtml(st.symbol_table, st.symbol_code)}</span>
      <span class="nm"><span class="name">${esc(st.name)}</span><span class="small muted">${sub}</span></span>
      <span class="meta small muted">${ago(st.last_heard)} ago${d ? `<br>${fmtDist(d.km)} ${d.dir}` : ""}</span></li>`;
  }).join("") || stpNoMatch();
}
// Nothing in the list matches: a typed callsign may still be known (older, or past the 5000).
function stpNoMatch() {
  const q = $("#st-search").value.trim();
  return /^[A-Za-z0-9/-]{3,9}$/.test(q)
    ? `<li class="empty">Nothing in this list matches. <button type="button" class="link" data-open="${esc(q.toUpperCase())}">Look up ${esc(q.toUpperCase())}</button></li>`
    : '<li class="empty">Nothing matches.</li>';
}
$("#st-search").addEventListener("input", () => {
  clearTimeout(state.stp.listTimer); state.stp.listTimer = null;
  renderStationsList();
});
for (const id of ["#st-kind", "#st-sort"]) $(id).addEventListener("change", renderStationsList);
$("#st-age").addEventListener("change", () => { localStorage.setItem("stationsAge", $("#st-age").value); loadStationsList(); });
$("#st-list").addEventListener("click", (e) => {
  const open = e.target.closest("[data-open]");
  if (open) { stpSelect(open.dataset.open); return; }
  const li = e.target.closest("li[data-name]");
  if (li) stpSelect(li.dataset.name);
});

async function stpSelect(name, { quiet = false } = {}) {
  const changed = name !== state.stp.st?.name, before = state.stp.selected;
  state.stp.selected = name;
  if (name) localStorage.setItem("stationsSel", name); else localStorage.removeItem("stationsSel");
  document.querySelectorAll("#st-list li[data-name]").forEach((li) => li.classList.toggle("sel", li.dataset.name === name));
  if (!name) { $("#st-body").hidden = true; $("#st-empty").hidden = false; state.stp.st = null; return; }
  if (!quiet) { clearTimeout(state.stp.refreshTimer); state.stp.refreshTimer = null; }
  const seq = ++state.stp.seq, enc = encodeURIComponent(name);
  state.stp.loading = name;
  let st, ov, msgs, pkts;
  try {
    [st, ov, msgs, pkts] = await Promise.all([
      api(`/api/stations/${enc}`), api(`/api/stations/${enc}/overview`),
      api(`/api/stations/${enc}/messages?limit=100`), api(`/api/stations/${enc}/packets?limit=50`)]);
  } catch (err) {
    if (seq !== state.stp.seq) return;
    state.stp.loading = null;
    if (!quiet) toast(/not found/.test(err.message) ? `${name} has not been heard, or has been forgotten` : err.message, true);
    if (state.stp.st?.name !== name) {
      state.stp.selected = state.stp.st?.name || (before !== name ? before : null);
      if (state.stp.selected) localStorage.setItem("stationsSel", state.stp.selected); else localStorage.removeItem("stationsSel");
      renderStationsList();
    }
    return;
  }
  if (seq !== state.stp.seq) return;
  state.stp.loading = null;
  state.stp.st = st; state.stp.ov = ov; state.stp.msgs = msgs; state.stp.pkts = pkts;
  if (state.stp.all.has(st.name)) state.stp.all.set(st.name, st);
  if (changed) { $("#st-pkt").hidden = true; state.stp.fitted = ""; }
  $("#st-empty").hidden = true; $("#st-body").hidden = false;
  renderStpHead(st, ov);
  renderStpMessages(st, msgs);
  renderStpBulletins(ov.bulletins);
  renderStpAlerts(ov.alerts);
  renderStpPackets(st, ov, pkts);
  loadStpTrack(st);
  loadStpCharts(st);
  if (changed && !quiet) $("#st-detail").scrollIntoView({ block: isPhone() ? "start" : "nearest" });
}

// Reload the open station soon (a packet or message about it arrived), at most every 10 s.
function stpRefreshSoon(ms = 10000) {
  if (!state.stp.selected || state.view !== "stations") return;
  if (state.stp.refreshTimer && ms) return;
  clearTimeout(state.stp.refreshTimer);
  state.stp.refreshTimer = setTimeout(() => {
    state.stp.refreshTimer = null;
    if (state.view === "stations" && state.stp.selected) stpSelect(state.stp.selected, { quiet: true });
  }, ms);
}
function stpOnStation(st) {
  if (!state.stp.loaded) return;
  state.stp.all.set(st.name, st);
  if (state.view !== "stations") return;
  if (!state.stp.listTimer) state.stp.listTimer = setTimeout(() => { state.stp.listTimer = null; renderStationsList(); }, 1000);
  if (st.name === state.stp.selected) stpRefreshSoon();
}

function renderStpHead(st, ov) {
  const rows = stationRows(st);
  const d = st.lat != null ? fromHere(st.lat, st.lon) : null;
  if (d) rows.splice(rows.findIndex((r) => r[0] === "Position") + 1, 0, ["From you", `${fmtDist(d.km)} ${d.dir}`]);
  if (st.kind !== "station") rows.push(["Sent by", callLink(ov.sender)]);
  rows.push(["First heard", `${fmtDateTime(st.first_heard)} (${ago(st.first_heard)} ago)`]);
  const p = ov.packets;
  const rx = p.by_via.filter((r) => r.direction === "rx").map((r) => `${esc(connName(r.via))} ${r.count}`);
  const tx = p.by_via.filter((r) => r.direction === "tx").reduce((n, r) => n + r.count, 0);
  const sent = tx ? ` · ${tx} sent by you` : "";
  rows.push(["In the log", p.received || tx
    ? `${p.received} packets from ${esc(ov.sender)}${p.first ? ` since ${fmtDateTime(p.first)}` : ""}`
      + (connections().length > 1 ? `<br><span class="small muted">heard on ${rx.join(", ") || "none"}${sent}</span>` : sent)
    : `<span class="muted">none in the packet log, which keeps ${ov.kept_days.packets} days</span>`]);
  if (ov.other_ssids.length) {
    rows.push([st.kind === "station" ? "Same callsign" : "Sender's callsign",
      ov.other_ssids.map((o) => `${callLink(o.name)} <span class="small muted">${ago(o.last_heard)} ago</span>`).join(" · ")]);
  }
  if (ov.objects.length) {
    rows.push([st.kind === "station" ? "Objects and items" : "Also sent",
      ov.objects.slice(0, 40).map((o) => callLink(o.name)).join(" · ")
        + (ov.objects.length > 40 ? ` <span class="small muted">and ${ov.objects.length - 40} more</span>` : "")]);
  }
  const call = st.kind === "station" ? st.name : st.source;
  const watched = callMatcher(state.cfg?.watch_calls)(st.name) || callMatcher(state.cfg?.watch_calls)(call);
  const pills = [`<span class="pill">${esc(st.kind)}</span>`];
  if (stpMine(st)) pills.push('<span class="pill ok">yours</span>');
  if (!st.alive) pills.push('<span class="pill bad">killed</span>');
  if (watched) pills.push('<span class="pill warn">watched</span>');
  if (isBlocked(call)) pills.push('<span class="pill bad">blocked</span>');
  else if (isMuted(call)) pills.push('<span class="pill">muted</span>');
  const mine = call === state.status?.mycall;
  $("#st-head").innerHTML = `
    <div class="st-title"><h2>${symbolHtml(st.symbol_table, st.symbol_code)} ${esc(st.name)}</h2>${pills.join("")}</div>
    <div class="actions">
      ${st.lat != null ? '<button type="button" data-act="map">🗺️ Show on map</button>' : ""}
      ${!mine ? `<button type="button" data-act="msg">✉️ Message ${esc(call)}</button>` : ""}
      ${!mine && st.kind === "station" ? `<button type="button" data-act="watch">${watched ? "Stop watching" : "👀 Watch"}</button>` : ""}
      ${!mine && st.kind === "station" ? `<button type="button" data-act="mute">${isBlocked(call) ? "Unblock" : isMuted(call) ? "Unmute" : "🔕 Mute"}</button>` : ""}
    </div>
    <dl class="st-facts">${rows.map(([k, v]) => `<dt>${k}</dt><dd>${v}</dd>`).join("")}</dl>`;
}

async function stpToggleWatch(name) {
  if (!state.cfg) return;
  const lines = (state.cfg.watch_calls || "").split("\n").filter(Boolean);
  const has = lines.some((l) => l.toUpperCase() === name.toUpperCase());
  if (!has && callMatcher(state.cfg.watch_calls)(name)) { toast(`${name} is watched by a wildcard rule: change it in Settings.`); return; }
  const next = has ? lines.filter((l) => l.toUpperCase() !== name.toUpperCase()) : [...lines, name];
  try {
    state.cfg = await api("/api/config", { method: "PUT", body: { ...state.cfg, watch_calls: next.join("\n") } });
    if (!cfgDirty()) fillCfgForm(state.cfg);
    cfgChanged();
    toast(has ? `No longer watching ${name}.` : `Watching ${name}: you get an alert when it is heard.`);
  } catch (err) { toast(err.message, true); }
}

async function loadStpTrack(st) {
  const sec = $("#st-track"), seq = state.stp.seq, h = state.stp.trackHours;
  $("#st-track-range").innerHTML = rangeButtons("track", h);
  if (st.lat == null) { sec.hidden = true; return; }
  sec.hidden = false;
  let pts = [];
  try { pts = await api(`/api/stations/${encodeURIComponent(st.name)}/track?hours=${h}`); } catch { /* shown as no track */ }
  if (seq !== state.stp.seq || h !== state.stp.trackHours) return; // another station or range since
  if (!stMap) { stMap = new MapView($("#st-map"), { lat: st.lat, lon: st.lon, zoom: 10, wheelNeedsKey: true }); stMap.fmtDist = fmtDist; }
  const layer = (state.layers || []).find((l) => l.id === map.layer) || null;
  if (stMap.layer !== (layer ? layer.id : null)) stMap.setLayer(layer);
  stMap.setDarkTiles(map.darkTiles);
  const track = pts.map((p) => ({ lat: p.lat, lon: p.lon, ts: p.ts }));
  stMap.setStations([st]);
  stMap.setSelected(st.name);
  stMap.setTracks(new Map(track.length >= 2 ? [[st.name, track]] : []));
  stMap._resize();
  const key = `${st.name}|${h}`;
  if (stMap.width && state.stp.fitted !== key) { // no size while the page is hidden: fit when shown
    if (track.length < 2) stMap.zoom = 11; // fitTo's one-point case never zooms out
    stMap.fitTo([...track, st]);
    state.stp.fitted = key;
  }
  let km = 0;
  for (let i = 1; i < track.length; i++) km += kmBetween(track[i - 1], track[i]);
  $("#st-track-note").textContent = track.length >= 2
    ? `${track.length} positions in the last ${rangeLabel(h)} · ${fmtDist(km)} traveled · ${fmtDateTime(track[0].ts)} to ${fmtDateTime(track.at(-1).ts)}`
    : `No movement in the last ${rangeLabel(h)}; shown where it was last heard.`;
  $("#st-track-note").textContent += " · Hold Ctrl or ⌘ and scroll to zoom.";
}

async function loadStpCharts(st) {
  const el = $("#st-charts"), seq = state.stp.seq;
  if (!st.weather && !st.telemetry) { el.innerHTML = ""; return; }
  let html;
  const h = state.stp.chartHours;
  try { html = await stationChartsHtml(st, h); } catch { html = '<p class="empty">The charts could not be loaded.</p>'; }
  if (seq !== state.stp.seq || h !== state.stp.chartHours) return;
  el.innerHTML = `<div class="st-sec-h"><h3>Charts</h3><span class="seg">${rangeButtons("chart", state.stp.chartHours)}</span></div>${html}`;
}

function renderStpMessages(st, msgs) {
  const me = state.status?.mycall;
  const who = (c) => (c === me ? "you" : callOrText(c));
  const peer = st.kind === "station" ? st.name : st.source;
  const withMe = msgs.some((m) => m.direction !== "ovh" && m.peer === peer);
  msgs = msgs.filter((m) => m.direction !== "ovh" || viaMatch(m.via));
  const kept = state.stp.ov?.kept_days?.overheard;
  $("#st-msgs").innerHTML = `<div class="st-sec-h"><h3>Messages</h3>
      ${withMe ? `<button type="button" class="link" data-act="convo">Open your conversation with ${esc(peer)}</button>` : ""}</div>`
    + (msgs.length ? `<ul class="st-rows">${msgs.map((m) => `<li>
        <span class="when">${fmtDateTime(m.ts)}</span>
        <span>${who(m.source)} → ${who(m.addressee)}</span>
        <span class="txt">${esc(m.text)}</span>
        ${m.direction === "out" ? `<span class="pill">${esc(m.status)}</span>` : m.direction === "ovh" ? '<span class="small muted">overheard</span>' : ""}
      </li>`).join("")}</ul>${msgs.length >= 100 ? '<div class="small muted">The newest 100.</div>' : ""}`
      : `<p class="empty">No messages to or from ${esc(peer)}${kept ? `; overheard ones are kept ${kept} days` : ""}.</p>`);
}

function renderStpBulletins(list) {
  list = list.filter((b) => viaMatch(b.via));
  $("#st-blns").innerHTML = list.length ? `<h3>Bulletins</h3><ul class="st-rows">${list.map((b) => `<li>
      <span class="when">${fmtDateTime(b.last_heard)}</span>
      <span class="mono">BLN${esc(b.bln_id)}${esc(b.group || "")}</span>
      <span class="txt">${esc(b.text)}</span>
      <span class="small muted">heard ${b.heard_count}×</span></li>`).join("")}</ul>` : "";
}

function renderStpAlerts(list) {
  $("#st-alerts").innerHTML = list.length ? `<h3>Alerts</h3><ul class="st-rows">${list.map((a) => `<li>
      <span class="when">${fmtDateTime(a.ts)}</span>
      <span>${ALERT_ICON[a.kind] || "🔔"}</span>
      <span class="txt">${esc(alertText(a))}</span></li>`).join("")}</ul>` : "";
}

function renderStpPackets(st, ov, list) {
  list = list.filter((p) => p.direction === "tx" || viaMatch(p.via));
  const about = st.kind !== "station" ? ` from ${callLink(ov.sender)} about ${esc(st.name)}` : "";
  $("#st-pkts").innerHTML = `<h3>Packets${about} · click one to inspect it</h3>`
    + (list.length ? `<ul class="st-rows">${list.map((p) => `<li data-pkt="${p.id}">
        <span class="when">${fmtDateTime(p.ts)}</span>
        <span>${p.direction === "tx" ? "⬆" : "⬇"} ${textCallLinks(p.how)}${connections().length > 1 && p.via ? ` · ${esc(viaLabel(p.via))}` : ""}</span>
        <span class="txt mono">${esc(p.info)}</span></li>`).join("")}</ul>${list.length >= 50 ? '<div class="small muted">The newest 50.</div>' : ""}`
      : '<p class="empty">No packets kept.</p>');
}

// After a save, redraw the head only if the same station is still open.
function stpRedrawHead(name) {
  if (state.stp.st?.name === name) renderStpHead(state.stp.st, state.stp.ov);
}

$("#st-body").addEventListener("click", async (e) => {
  const st = state.stp.st;
  const pkt = e.target.closest("li[data-pkt]");
  if (pkt) {
    await openPacket(Number(pkt.dataset.pkt), { panel: "#st-pkt" });
    if (!$("#st-pkt").hidden) $("#st-pkt").scrollIntoView({ block: "nearest", behavior: "smooth" });
    return;
  }
  const range = e.target.closest("[data-range]");
  if (range && st) {
    const h = Number(range.dataset.h);
    if (range.dataset.range === "track") { state.stp.trackHours = h; loadStpTrack(st); }
    else { state.stp.chartHours = h; loadStpCharts(st); }
    return;
  }
  const act = e.target.closest("[data-act]")?.dataset.act;
  if (!act || !st) return;
  const call = st.kind === "station" ? st.name : st.source;
  if (act === "map") { showView("map"); selectStation(st.name, true); }
  else if (act === "msg" || act === "convo") { openConversation(call); showView("messages"); }
  else if (act === "watch") { await stpToggleWatch(st.name); stpRedrawHead(st.name); }
  else if (act === "mute") {
    // A blocked call is muted too (isMuted), so ask before "none" lifts a block.
    if (isBlocked(call) && !(await askConfirm(`Unblock ${call}? Their messages will be accepted, and acked on the air, again.`, "Unblock", true))) return;
    await setQuiet(call, isMuted(call) ? "none" : "mute");
    stpRedrawHead(st.name);
  }
});

// ---------------------------------------------------------------- packets
function packetRow(p) {
  return `<tr data-pkt="${p.id}" class="${p.direction} ${p.error ? "err" : ""} ${state.pktSel === p.id ? "sel" : ""}">
    <td class="small">${fmtTime(p.ts)}</td>
    <td>${p.direction === "tx" ? "⬆" : "⬇"}</td>
    <td>${callLink(p.source)}</td>
    <td>${esc(p.dest)}${p.path ? "," + pathLinks(p.path) : ""}</td>
    <td class="type" title="${esc(p.error || "")}">${esc(p.ptype)}</td>
    <td class="tnc small">${esc(viaLabel(p.via) || p.tnc || "")}${p.duplicate ? ' <span class="pill" title="Also heard on another TNC; handled once">dup</span>' : ""}</td>
    <td class="info">${esc(p.info)}</td></tr>`;
}
function renderPackets() {
  if ($("#pkt-pause").checked) return;
  const q = $("#pkt-filter").value.trim().toUpperCase();
  const bySource = state.sources ? state.packets.filter((p) => viaMatch(p.via)) : state.packets;
  const rows = q ? bySource.filter((p) => `${p.source} ${p.dest} ${p.path} ${p.ptype} ${viaLabel(p.via) || p.tnc || ""} ${p.info}`.toUpperCase().includes(q)) : bySource;
  $("#pkt-body").innerHTML = rows.slice(0, 500).map(packetRow).join("");
}
$("#pkt-filter").addEventListener("input", renderPackets);
$("#pkt-pause").addEventListener("change", renderPackets);
let pktTimer = null;
function addPacket(p) {
  state.packets.unshift(p);
  if (state.packets.length > 2000) state.packets.length = 2000;
  if (state.view === "packets" && !pktTimer) pktTimer = setTimeout(() => { pktTimer = null; renderPackets(); }, 250);
}



// --------------------------------------------------------------- settings
state.cfg = null;

const cfgFields = {
  mycall: ["#cfg-mycall", (v) => v.trim().toUpperCase()],
  aprs_path: ["#cfg-path", (v) => v.trim().toUpperCase()],
  beacon_enabled: ["#cfg-bcn-on", null],
  beacon_lat: ["#cfg-bcn-lat", (v) => (v === "" ? null : Number(v))],
  beacon_lon: ["#cfg-bcn-lon", (v) => (v === "" ? null : Number(v))],
  beacon_symbol_table: ["#cfg-bcn-table", (v) => v],
  beacon_symbol_code: ["#cfg-bcn-code", (v) => v],
  beacon_comment: ["#cfg-bcn-comment", (v) => v],
  beacon_interval_s: ["#cfg-bcn-interval", Number],
  beacon_phg: ["#cfg-phg-on", null],
  beacon_power_w: ["#cfg-phg-power", Number],
  beacon_height_ft: ["#cfg-phg-height", Number],
  beacon_gain_db: ["#cfg-phg-gain", Number],
  beacon_dir_deg: ["#cfg-phg-dir", Number],
  status_enabled: ["#cfg-status-on", null],
  status_text: ["#cfg-status-text", (v) => v],
  status_interval_s: ["#cfg-status-interval", Number],
  answer_queries: ["#cfg-queries", null],
  hide_patterns: ["#cfg-hide", (v) => v.trim()],
  watch_calls: ["#cfg-watch", (v) => v.trim()],
  mute_calls: ["#cfg-mute", (v) => v.trim()],
  block_calls: ["#cfg-block", (v) => v.trim()],
  alert_range_km: ["#cfg-alert-range", Number],
  alert_emergency: ["#cfg-alert-emerg", null],
  canned_replies: ["#cfg-canned", (v) => v.trim()],
  msg_groups: ["#cfg-groups", (v) => v.trim().toUpperCase()],
  bulletin_groups: ["#cfg-bln-groups", (v) => v.trim().toUpperCase()],
  away_enabled: ["#cfg-away-on", null],
  away_text: ["#cfg-away-text", (v) => v.trim()],
};
const beaconPathKey = "beacon_path";

function readCfgForm() {
  const out = {};
  for (const [k, [sel, conv]] of Object.entries(cfgFields)) {
    const el = $(sel);
    out[k] = conv ? conv(el.value) : el.checked;
  }
  out.alert_range_km = readKm($("#cfg-alert-range")) || 0;
  out[beaconPathKey] = bcnPath.value();
  out.beacon_tx_on = bcnTxOn.value() || "";
  out.tncs = readTncList();
  return out;
}

function fillCfgForm(c) {
  for (const [k, [sel, conv]] of Object.entries(cfgFields)) {
    const el = $(sel);
    if (!conv) el.checked = !!c[k];
    else el.value = c[k] == null ? "" : (k.startsWith("beacon_l") ? Number(c[k]).toFixed(5) : c[k]);
  }
  fillKm($("#cfg-alert-range"), c.alert_range_km || 0);
  bcnPath.set(c.beacon_path ?? "");
  bcnTxOn.set(c.beacon_tx_on || null);
  renderTncList(c.tncs || []);
  // Interval not in the preset list (e.g. from .env): add it.
  const iv = $("#cfg-bcn-interval");
  if (![...iv.options].some((o) => Number(o.value) === c.beacon_interval_s)) {
    iv.insertAdjacentHTML("beforeend", `<option value="${c.beacon_interval_s}">${Math.round(c.beacon_interval_s / 60)} minutes</option>`);
    iv.value = String(c.beacon_interval_s);
  }
  updateCfgDerived();
}

function cfgDirty() {
  if (!state.cfg) return false;
  const f = readCfgForm();
  if (JSON.stringify(f.tncs) !== JSON.stringify(normTncs(state.cfg.tncs))) return true;
  return [...Object.keys(cfgFields), beaconPathKey, "beacon_tx_on"].some((k) => {
    const a = f[k], b = state.cfg[k];
    if (typeof a === "number" && typeof b === "number") return Math.abs(a - b) > 1e-6;
    return (a ?? "") !== (b ?? "");
  });
}

function updateCfgDerived() {
  const f = readCfgForm();
  $("#cfg-tocall").textContent = state.cfg ? state.cfg.aprs_tocall : "";
  $("#cfg-bcn-counter").textContent = `${f.beacon_comment.length}/${f.beacon_phg ? 36 : 43}`;
  $("#cfg-status-counter").textContent = `${f.status_text.length}/62`;
  $("#cfg-phg-row").style.opacity = f.beacon_phg ? "" : ".5";
  const phg = phgCode(f);
  $("#cfg-phg-note").textContent = f.beacon_phg
    ? `Sends ${phg.code}: ${phg.power} W, ${phg.height} ft, ${phg.gain} dBi (values round to what PHG can express). Estimated range ≈ ${phgRangeMi(phg).toFixed(0)} mi. PHG uses 7 of the comment's 43 characters.`
    : "";
  $("#cfg-bcn-symname").textContent = symbolName(f.beacon_symbol_table || "/", f.beacon_symbol_code || "?");
  document.querySelectorAll("#cfg-symbols button").forEach((b) =>
    b.classList.toggle("sel", b.dataset.t === f.beacon_symbol_table && b.dataset.c === f.beacon_symbol_code));
  const havePos = f.beacon_lat != null && f.beacon_lon != null && !Number.isNaN(f.beacon_lat) && !Number.isNaN(f.beacon_lon);
  $("#cfg-bcn-grid").textContent = havePos ? `${fmtCoord(f.beacon_lat, f.beacon_lon)} · grid ${maidenhead(f.beacon_lat, f.beacon_lon)}` : "No location set.";
  $("#cfg-bcn-preview").textContent = havePos
    ? beaconPacket(f)
    : "—";
  const s = state.status;
  updateTncStatusLines();
  const c = state.cfg;
  $("#cfg-bcn-status").textContent = !c ? "" : !c.beacon_enabled ? "Beacon is off." :
    `Beacon is on${c.last_beacon ? `; last sent ${fmtDateTime(c.last_beacon)}` : ""}${c.next_beacon ? `; next ${fmtTime(c.next_beacon)}` : ""}${state.status && state.status.tx_paused ? " (held: TX is off)" : ""}.`;
  const dirty = cfgDirty();
  $("#cfg-dirty").textContent = dirty ? "You have unsaved changes." : "All changes saved.";
  $("#cfg-dirty").className = "small " + (dirty ? "bad-text" : "muted");
  $("#cfg-save").disabled = !dirty;
  $("#cfg-revert").disabled = !dirty;
  $("#cfg-bcn-now").disabled = !havePos || !(s && s.tx_enabled);
  $("#cfg-bcn-now").title = !(s && s.tx_enabled) ? "Transmit is off or no callsign" : "Send one beacon now using the values in this form";
}

$("#cfg-symbols").innerHTML = COMMON_SYMBOLS.map(([t, c]) =>
  `<button type="button" data-t="${esc(t)}" data-c="${esc(c)}" title="${esc(symbolName(t, c))}">${symbolHtml(t, c)}</button>`).join("");
$("#cfg-symbols").addEventListener("click", (e) => {
  const b = e.target.closest("button");
  if (!b) return;
  $("#cfg-bcn-table").value = b.dataset.t; $("#cfg-bcn-code").value = b.dataset.c; updateCfgDerived();
});
$("#cfg-form").addEventListener("input", updateCfgDerived);
$("#cfg-form").addEventListener("change", updateCfgDerived);

// Things outside the Settings form that depend on the saved settings.
function cfgChanged() {
  renderBeaconBtn();
  applyFilter();
  renderConversations();
}
async function loadConfig() {
  try { state.cfg = await api("/api/config"); fillCfgForm(state.cfg); cfgChanged(); }
  catch (err) { toast(`Could not load settings: ${err.message}`, true); }
}

function onConfig(c) {
  const dirty = cfgDirty();
  state.cfg = c;
  if (!dirty) fillCfgForm(c); else updateCfgDerived();
  cfgChanged();
}

$("#cfg-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const body = readCfgForm();
  const old = state.cfg || {};
  const notes = [];
  if (old.mycall && body.mycall !== old.mycall) notes.push(`change your callsign from ${old.mycall} to ${body.mycall}`);
  if (old.tncs && JSON.stringify(body.tncs) !== JSON.stringify(normTncs(old.tncs))) notes.push("apply the TNC connection changes (changed connections reconnect)");
  if (!body.tncs.some((t) => t.enabled && t.transmit)) notes.push("leave no TNC able to transmit");
  if (body.beacon_enabled && state.status?.tx_enabled) notes.push("transmit your position beacon now");
  if (notes.length && !(await askConfirm(`Saving will ${notes.join(", and ")}. Continue?`, "Save"))) return;
  try {
    state.cfg = await api("/api/config", { method: "PUT", body });
    fillCfgForm(state.cfg);
    cfgChanged();
    toast("Settings saved");
  } catch (err) { toast(err.message, true); }
});
$("#cfg-revert").onclick = () => state.cfg && fillCfgForm(state.cfg);

// ---- TNC connections editor
const TNC_KEYS = ["id", "kind", "name", "host", "port", "kiss_port", "enabled", "transmit", "passcode", "filter", "expect_per_hour", "band", "range_km"];
const normTncs = (list) => (list || []).map((t) => Object.fromEntries(TNC_KEYS.map((k) => [k, t[k]])));

function renderTncList(list) {
  $("#cfg-tncs").innerHTML = list.length ? list.map((t) => `
    <div class="tnc-card ${t.enabled ? "" : "off"}" data-id="${esc(t.id)}" data-kind="${esc(t.kind || "kiss")}">
      <div class="row">
        <span class="pill">${t.kind === "aprsis" ? "APRS-IS" : "KISS"}</span>
        <label>Name <input data-k="name" value="${esc(t.name)}" maxlength="32"></label>
        <label>${t.kind === "aprsis" ? "Server" : "Host / IP"} <input data-k="host" value="${esc(t.host)}" autocomplete="off" placeholder="${t.kind === "aprsis" ? "rotate.aprs2.net" : "10.0.0.5"}"></label>
        <label>Port <input data-k="port" type="number" min="1" max="65535" value="${t.port}"></label>
        ${t.kind === "aprsis" ? "" : `<label title="KISS port / radio channel on that TNC">Ch <input data-k="kiss_port" type="number" min="0" max="15" value="${t.kiss_port}"></label>`}
      </div>
      ${t.kind === "aprsis" ? `<div class="row">
        <label title="Your APRS-IS passcode. -1 = receive only.">Passcode <input data-k="passcode" value="${esc(t.passcode ?? "-1")}" maxlength="6" autocomplete="off" style="width:80px"></label>
        <label style="flex:1" title="A number is a radius in ${metric() ? "km" : "miles"} around your beacon location (empty = ${kmShown(50)}). Or APRS-IS filter syntax, e.g. r/40.1/-75.3/100 p/K3: a distance inside a filter is always km">Range ${distUnit()}, or filter <input data-k="filter" ${/^\d+$/.test(t.filter ?? "") ? kmAttrs(t.filter) : `value="${esc(t.filter ?? "")}"`} maxlength="120" placeholder="${kmShown(50)}" style="width:100%"></label>
      </div>` : ""}
      <div class="row">
        <label class="check"><input type="checkbox" data-k="enabled" ${t.enabled ? "checked" : ""}> Enabled</label>
        <label class="check" title="Send outgoing packets through this TNC"><input type="checkbox" data-k="transmit" ${t.transmit ? "checked" : ""}> Transmit</label>
        ${t.kind === "aprsis" ? "" : `<label title="Warn when this radio hears fewer packets an hour than this. 0 = compare it with what it heard over the last week.">Warn below (per hour) <input data-k="expect_per_hour" type="number" min="0" max="100000" value="${t.expect_per_hour || 0}" style="width:110px"></label>`}
        ${t.kind === "aprsis" ? "" : `<label title="What this radio receives, for the Heard list: a packet an iGate reports counts as missed only by a radio that could have received it. Auto = LoRa if the name says LoRa, otherwise packet.">Band <select data-k="band">
          ${[["auto", "Auto"], ["packet", "Packet (AFSK, 9600)"], ["lora", "LoRa"]].map(([v, l]) => `<option value="${v}" ${(t.band || "auto") === v ? "selected" : ""}>${l}</option>`).join("")}</select></label>
        <label title="The furthest this radio can believably hear. A station heard from further away is set aside as probably relayed, and packets from beyond it are not counted as missed.">Believable range (${distUnit()}) <input data-k="range_km" type="number" min="1" max="${kmMax(20000)}" ${kmAttrs(t.range_km || 150)} style="width:80px"></label>`}
        <span class="st"><span class="dot"></span><span class="txt"></span></span>
        <span class="actions">
          <button type="button" data-act="test">Test</button>
          <button type="button" class="danger" data-act="remove">Remove</button>
        </span>
      </div>
      <div class="small test-result"></div>
    </div>`).join("") : '<div class="empty">No connections. Add one to start receiving.</div>';
  updateTncStatusLines();
}

// The APRS-IS range: a plain number is a radius, typed in the display unit and kept in km. Filter
// syntax goes through as written.
function readFilter(el) {
  if (el.dataset.shown !== undefined && el.value === el.dataset.shown) return el.dataset.km;
  const raw = el.value.trim();
  return /^\d+(\.\d+)?$/.test(raw) && !metric() ? String(Math.round(Number(raw) * KM_PER_MI)) : raw;
}

function readTncList() {
  return [...document.querySelectorAll("#cfg-tncs .tnc-card")].map((card) => {
    const v = (k) => card.querySelector(`[data-k=${k}]`);
    return {
      id: card.dataset.id,
      kind: card.dataset.kind || "kiss",
      name: v("name").value.trim(),
      host: v("host").value.trim(),
      port: Number(v("port").value),
      kiss_port: v("kiss_port") ? Number(v("kiss_port").value) : 0,
      enabled: v("enabled").checked,
      transmit: v("transmit").checked,
      passcode: v("passcode") ? v("passcode").value.trim() || "-1" : "-1",
      filter: v("filter") ? readFilter(v("filter")) : "",
      expect_per_hour: v("expect_per_hour") ? Number(v("expect_per_hour").value) || 0 : 0,
      band: v("band") ? v("band").value : "auto",
      range_km: v("range_km") ? readKm(v("range_km")) || 150 : 150,
    };
  });
}

// Live state of each saved connection, shown under its row.
function updateTncStatusLines() {
  const live = Object.fromEntries((state.status?.tncs || []).map((t) => [t.id, t]));
  document.querySelectorAll("#cfg-tncs .tnc-card").forEach((card) => {
    const t = live[card.dataset.id], el = card.querySelector(".st"), txt = el.querySelector(".txt");
    el.classList.remove("up", "down");
    if (!t) { txt.textContent = "not saved yet"; return; }
    if (!t.enabled) { txt.textContent = "disabled"; return; }
    el.classList.add(t.connected ? "up" : "down");
    txt.textContent = t.connected
      ? `connected ${fmtDur(Date.now() / 1000 - t.connected_since)} · ${t.frames_in} in · ${t.frames_out} out`
        + (t.quiet ? " · ⚠ gone quiet" : "")
        + (t.transmit && !t.can_transmit ? " · receive only (no valid passcode)" : "")
        + (t.kind === "aprsis" && t.server ? ` · server ${t.server}` : "")
        + (t.kind === "aprsis" ? (t.effective_filter ? ` · filter ${t.effective_filter}` : " · no filter: set your beacon location or a filter to receive anything") : "")
      : `not connected${t.error ? ` (${t.error})` : ""}`;
  });
}

function addConnection(kind) {
  const list = readTncList();
  const prefix = kind === "aprsis" ? "is" : "tnc";
  let n = 1;
  while (list.some((t) => t.id === `${prefix}${n}`)) n++;
  const id = `${prefix}${n}`;
  list.push(kind === "aprsis"
    ? { id, kind, name: "APRS-IS", host: "rotate.aprs2.net", port: 14580, kiss_port: 0, enabled: true, transmit: false, passcode: "-1", filter: "", expect_per_hour: 0, band: "auto", range_km: 150 }
    : { id, kind: "kiss", name: `TNC ${n}`, host: "", port: 8001, kiss_port: 0, enabled: true, transmit: true, passcode: "-1", filter: "", expect_per_hour: 0, band: "auto", range_km: 150 });
  renderTncList(list);
  updateCfgDerived();
  document.querySelector(`#cfg-tncs .tnc-card[data-id="${id}"] [data-k=${kind === "aprsis" ? "passcode" : "host"}]`)?.focus();
}
$("#cfg-tnc-add").onclick = () => addConnection("kiss");
$("#cfg-is-add").onclick = () => addConnection("aprsis");

$("#cfg-tncs").addEventListener("click", async (e) => {
  const b = e.target.closest("button[data-act]");
  if (!b) return;
  const card = b.closest(".tnc-card");
  if (b.dataset.act === "remove") {
    renderTncList(readTncList().filter((t) => t.id !== card.dataset.id));
    updateCfgDerived();
    return;
  }
  const out = card.querySelector(".test-result");
  out.textContent = "Testing…"; out.className = "small test-result muted";
  try {
    const host = card.querySelector("[data-k=host]").value.trim(), port = Number(card.querySelector("[data-k=port]").value);
    const r = await api("/api/config/test-tnc", { method: "POST", body: { host, port } });
    out.textContent = r.ok ? `✓ ${host}:${port} is accepting connections` : `✗ ${r.error}`;
    out.className = "small test-result " + (r.ok ? "ok-text" : "bad-text");
  } catch (err) { out.textContent = `✗ ${err.message}`; out.className = "small test-result bad-text"; }
});
$("#cfg-tncs").addEventListener("change", (e) => {
  if (e.target.dataset.k === "enabled") e.target.closest(".tnc-card").classList.toggle("off", !e.target.checked);
});

$("#cfg-bcn-pick").onclick = () => pickOnMap("Click the map to set your beacon location", "settings", (lat, lon) => {
  $("#cfg-bcn-lat").value = lat.toFixed(5); $("#cfg-bcn-lon").value = lon.toFixed(5); updateCfgDerived();
});
$("#cfg-bcn-geo").onclick = () => {
  if (!navigator.geolocation) { toast("This browser can't share its location", true); return; }
  navigator.geolocation.getCurrentPosition(
    (p) => { $("#cfg-bcn-lat").value = p.coords.latitude.toFixed(5); $("#cfg-bcn-lon").value = p.coords.longitude.toFixed(5); updateCfgDerived(); },
    (err) => toast(`Location unavailable: ${err.message}`, true),
    { timeout: 10000 });
};
// The exact packet a beacon from these form values would be (source is the saved callsign).
function aprsLat(lat) {
  const t = Math.round(Math.abs(lat) * 6000), d = Math.floor(t / 6000), r = t % 6000;
  return `${String(d).padStart(2, "0")}${String(Math.floor(r / 100)).padStart(2, "0")}.${String(r % 100).padStart(2, "0")}${lat >= 0 ? "N" : "S"}`;
}
function aprsLon(lon) {
  const t = Math.round(Math.abs(lon) * 6000), d = Math.floor(t / 6000), r = t % 6000;
  return `${String(d).padStart(3, "0")}${String(Math.floor(r / 100)).padStart(2, "0")}.${String(r % 100).padStart(2, "0")}${lon >= 0 ? "E" : "W"}`;
}
// PHG data extension, same rounding as the server (see aprs.phg_encode).
function phgCode(f) {
  const p = Math.min(9, Math.max(0, Math.round(Math.sqrt(Math.max(f.beacon_power_w || 0, 0)))));
  const h = Math.max(0, Math.round(Math.log2(Math.max(f.beacon_height_ft || 10, 10) / 10)));
  const g = Math.min(9, Math.max(0, Math.round(f.beacon_gain_db || 0)));
  const d = f.beacon_dir_deg ? Math.min(8, Math.max(0, Math.round(f.beacon_dir_deg / 45))) : 0;
  return { code: `PHG${p}${String.fromCharCode(48 + h)}${g}${d}`, power: p * p, height: 10 * 2 ** h, gain: g };
}
function phgRangeMi({ power, height, gain }) {
  return Math.sqrt(2 * height * Math.sqrt((power / 10) * (10 ** (gain / 10) / 2)));
}
function beaconPacket(f) {
  const call = state.cfg?.mycall || f.mycall;
  const path = f.beacon_path ? "," + f.beacon_path : "";
  const comment = f.beacon_phg ? phgCode(f).code + f.beacon_comment.slice(0, 36) : f.beacon_comment;
  return `${call}>${state.cfg?.aprs_tocall || "APZWEB"}${path}:=${aprsLat(f.beacon_lat)}${f.beacon_symbol_table}${aprsLon(f.beacon_lon)}${f.beacon_symbol_code}${comment}`;
}

$("#cfg-bcn-now").onclick = async () => {
  const f = readCfgForm();
  const note = cfgDirty() ? "\n\nThis uses the values in the form; they are not saved." : "";
  if (!(await askConfirm(`Transmit this beacon now?\n\n${beaconPacket(f)}${note}`, "Beacon now"))) return;
  try {
    const r = await api("/api/beacon", {
      method: "POST",
      body: {
        beacon_lat: f.beacon_lat, beacon_lon: f.beacon_lon,
        beacon_symbol_table: f.beacon_symbol_table, beacon_symbol_code: f.beacon_symbol_code,
        beacon_comment: f.beacon_comment, beacon_path: f.beacon_path ?? "",
        beacon_phg: f.beacon_phg, beacon_power_w: f.beacon_power_w, beacon_height_ft: f.beacon_height_ft,
        beacon_gain_db: f.beacon_gain_db, beacon_dir_deg: f.beacon_dir_deg,
        beacon_tx_on: f.beacon_tx_on || "",
      },
    });
    onConfig(r);
    toast(`Beacon sent: ${r.sent}`);
  } catch (err) { toast(err.message, true); }
};
// The header's "Beacon now": one position beacon from the saved settings, whether or not the
// timed beacon is on.
function renderBeaconBtn() {
  const btn = $("#beacon-now"), s = state.status, c = state.cfg;
  const why = !s || !c ? "Loading…"
    : !(s.tx_configured ?? s.tx_enabled) ? "Set your callsign to transmit"
    : s.tx_paused ? "Transmit is off"
    : c.beacon_lat == null || c.beacon_lon == null ? "Set your location in Settings → My beacon first"
    : "";
  btn.disabled = !!why || btn.classList.contains("busy");
  btn.title = why || `Send your position beacon now${c.last_beacon ? ` (last sent ${fmtDateTime(c.last_beacon)})` : ""}`;
}
$("#beacon-now").onclick = async () => {
  const c = state.cfg, btn = $("#beacon-now");
  if (!c) return;
  const note = cfgDirty() ? "\n\nThis sends your saved settings, not the unsaved changes in Settings." : "";
  if (!(await askConfirm(`Transmit your beacon now?\n\n${beaconPacket(c)}${note}`, "Beacon now"))) return;
  btn.classList.add("busy");
  btn.disabled = true;
  try {
    const r = await api("/api/beacon", { method: "POST" });
    onConfig(r);
    toast(`Beacon sent: ${r.sent}`);
  } catch (err) {
    toast(err.message, true);
  } finally {
    btn.classList.remove("busy");
    renderBeaconBtn();
  }
};
document.addEventListener("click", (e) => {
  const g = e.target.closest("[data-goto]");
  if (g) { e.preventDefault(); showView(g.dataset.goto); }
});

// ----------------------------------------------------------- offline maps
const fmtBytes = (n) => n >= 1e9 ? `${(n / 1e9).toFixed(1)} GB` : n >= 1e6 ? `${(n / 1e6).toFixed(0)} MB` : `${Math.round(n / 1e3)} KB`;
state.layers = [];
state.job = null;

async function loadLayers() {
  try { state.layers = await api("/api/tiles/layers"); } catch (err) { toast(err.message, true); return; }
  // Basemap picker
  const sel = $("#basemap");
  const current = localStorage.getItem("basemap");
  sel.innerHTML = '<option value="">Grid only</option>' + state.layers.map((l) =>
    `<option value="${esc(l.id)}">${esc(l.name)}${l.downloadable ? ` (${l.tiles ? fmtBytes(l.bytes) + " saved" : "none saved"})` : ""}</option>`).join("");
  // Default: the user's own tiles if present, else the first downloadable source.
  const fallback = (state.layers.find((l) => l.id === "local") || state.layers[0] || {}).id || "";
  const pick = current === "" ? "" : current && state.layers.some((l) => l.id === current) ? current : fallback;
  sel.value = pick;
  applyBasemap();
  // Download form
  const prov = $("#dl-provider");
  const prev = prov.value;
  prov.innerHTML = state.layers.filter((l) => l.downloadable).map((l) =>
    `<option value="${esc(l.id)}">${esc(l.name)} (max zoom ${l.provider_maxzoom})</option>`).join("");
  if (prev) prov.value = prev;
  renderLayers();
}

function applyBasemap() {
  const id = $("#basemap").value;
  const layer = state.layers.find((l) => l.id === id) || null;
  if (map.layer !== (layer ? layer.id : null)) { map.setLayer(layer); lastViewKey = ""; }
  applyAreas();
  refreshCoverage();
  $("#map-attrib").textContent = layer
    ? `${layer.name}${layer.attribution ? " · " + layer.attribution : ""}${layer.autocache ? " · tiles you view are saved for offline use" : ""}`
    : "Grid only (Maidenhead). Pick a basemap at top left, or download one in Offline maps.";
}
$("#basemap").addEventListener("change", () => { localStorage.setItem("basemap", $("#basemap").value); applyBasemap(); });

function renderLayers() {
  const rows = state.layers.filter((l) => l.downloadable);
  $("#dl-layers").innerHTML = rows.length ? rows.map((l) => {
    const z = Object.keys(l.zooms || {}).map(Number).sort((a, b) => a - b);
    const areas = l.areas || [];
    return `<div class="card" style="margin-bottom:10px;padding:10px">
      <div class="row" style="display:flex;gap:8px;align-items:center">
        <div style="flex:1"><strong>${esc(l.name)}</strong>
          <div class="small muted">${(l.tiles || 0).toLocaleString()} tiles · ${fmtBytes(l.bytes || 0)}${z.length ? ` · zoom ${z[0]}–${z.at(-1)}` : ""}</div></div>
        ${l.tiles ? `<button data-show-coverage="${esc(l.id)}" title="Open the map with saved tiles highlighted">Show saved on map</button>
          <button class="danger" data-del-layer="${esc(l.id)}">Delete all</button>` : ""}
      </div>
      ${areas.length ? `<ul class="area-list">${areas.map((a) => {
        const st = a.state === "done" ? "" : ` <span class="pill ${a.state === "running" ? "warn" : "bad"}">${a.state === "running" ? "downloading" : a.state === "cancelled" ? "cancelled" : "incomplete"}</span>`;
        return `<li><div class="grow"><div>${areaLabel(a)}${st}</div>
          <div class="small muted">zoom ${a.zmin}–${a.zmax} · ${a.tiles.toLocaleString()} tiles · ${fmtDateTime(a.created * 1000)}</div></div>
          <button data-show-area="${esc(l.id)}:${a.id}">Show on map</button>
          <button data-forget-area="${esc(l.id)}:${a.id}" title="Remove from this list; the tiles stay saved">Forget</button></li>`;
      }).join("")}</ul>` : l.tiles ? '<div class="small muted" style="margin-top:6px">Saved automatically while viewing the map; no downloaded areas yet.</div>' : ""}
    </div>`;
  }).join("") : '<div class="empty">No downloadable sources.</div>';
  const local = state.layers.find((l) => l.id === "local");
  const auto = rows.some((l) => l.autocache);
  $("#dl-autocache").textContent = (auto ? "While online, tiles you view on the map are also saved automatically. " : "")
    + (local ? "Your own tiles from ./tiles are also available as “My tiles”." : "")
    + " Everything is stored under ./tiles/cache on this machine.";
}

// Human description of a downloaded area: its corners' grid squares and size.
function areaLabel(a) {
  const km = (dLat, dLon, lat) => [Math.abs(dLat) * 111, Math.abs(dLon) * 111 * Math.cos((lat * Math.PI) / 180)];
  const [h, w] = km(a.north - a.south, a.east - a.west, (a.north + a.south) / 2).map(uDist);
  const sw = maidenhead(a.south, a.west, 4), ne = maidenhead(a.north, a.east, 4);
  const grids = sw === ne ? sw : `${sw} – ${ne}`;
  const size = w > 1000 || h > 1000 ? `${Math.round(w / 100) * 100} × ${Math.round(h / 100) * 100} ${distUnit()}` : `${Math.round(w)} × ${Math.round(h)} ${distUnit()}`;
  return `<strong>${grids}</strong> <span class="small muted">${size} around ${fmtCoord((a.north + a.south) / 2, (a.east + a.west) / 2)}</span>`;
}

$("#dl-layers").addEventListener("click", async (e) => {
  const b = e.target.closest("button");
  if (!b) return;
  if (b.dataset.showArea || b.dataset.forgetArea) {
    const [layerId, areaId] = (b.dataset.showArea || b.dataset.forgetArea).split(":");
    const layer = state.layers.find((l) => l.id === layerId);
    const area = layer && (layer.areas || []).find((a) => String(a.id) === areaId);
    if (!area) return;
    if (b.dataset.showArea) {
      $("#basemap").value = layerId; localStorage.setItem("basemap", layerId);
      $("#show-areas").checked = true;
      state.highlightArea = area.id;
      applyBasemap();
      showView("map");
      map.fitBounds(area);
    } else {
      try { await api(`/api/tiles/layers/${encodeURIComponent(layerId)}/areas/${area.id}`, { method: "DELETE" }); } catch (err) { toast(err.message, true); }
      await loadLayers();
    }
    return;
  }
  if (b.dataset.showCoverage) {
    $("#basemap").value = b.dataset.showCoverage; localStorage.setItem("basemap", b.dataset.showCoverage);
    $("#show-coverage").checked = true;
    applyBasemap();
    showView("map");
    return;
  }
  const id = b.dataset.delLayer;
  if (!id) return;
  const l = state.layers.find((x) => x.id === id);
  if (!(await askConfirm(`Delete all ${l.tiles.toLocaleString()} saved ${l.name} tiles (${fmtBytes(l.bytes)})? You'd need internet to download them again.`, "Delete", true))) return;
  try { await api(`/api/tiles/layers/${encodeURIComponent(id)}`, { method: "DELETE" }); toast(`${l.name} tiles deleted`); }
  catch (err) { toast(err.message, true); }
  await loadLayers();
});

function useMapView() {
  const b = map.getBounds();
  $("#dl-north").value = b.north.toFixed(4); $("#dl-south").value = b.south.toFixed(4);
  $("#dl-west").value = b.west.toFixed(4); $("#dl-east").value = b.east.toFixed(4);
  $("#dl-zmax").value = Math.min(16, Math.max(Math.round(map.zoom) + 3, 8));
  scheduleEstimate();
}
$("#dl-use-view").onclick = useMapView;
$("#dl-show-map").onclick = () => showView("map");

function dlBody() {
  return {
    provider: $("#dl-provider").value,
    north: Number($("#dl-north").value), south: Number($("#dl-south").value),
    west: Number($("#dl-west").value), east: Number($("#dl-east").value),
    zmin: Number($("#dl-zmin").value), zmax: Number($("#dl-zmax").value),
  };
}

let estTimer = null;
function scheduleEstimate() { clearTimeout(estTimer); estTimer = setTimeout(estimate, 250); }
["#dl-provider", "#dl-north", "#dl-south", "#dl-west", "#dl-east", "#dl-zmin", "#dl-zmax"].forEach((s) => $(s).addEventListener("input", scheduleEstimate));

async function estimate() {
  const el = $("#dl-estimate");
  try {
    const est = await api("/api/tiles/estimate", { method: "POST", body: dlBody() });
    const over = est.tiles > est.max_tiles;
    el.innerHTML = `${est.tiles.toLocaleString()} tiles, about ${fmtBytes(est.bytes)}`
      + (Number($("#dl-zmax").value) > est.zmax ? ` (capped at this source's max zoom ${est.zmax})` : "")
      + (over ? ` — <strong>over the ${est.max_tiles.toLocaleString()}-tile limit</strong>; shrink the area or lower max zoom.` : "");
    el.classList.toggle("over", over);
    $("#dl-start").disabled = over || (state.job && state.job.state === "running");
  } catch (err) { el.textContent = err.message; $("#dl-start").disabled = true; }
}

$("#dl-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  try { onTileJob(await api("/api/tiles/download", { method: "POST", body: dlBody() })); }
  catch (err) { toast(err.message, true); }
});

function onTileJob(job) {
  state.job = job;
  renderJob();
  if (job.state !== "running") { loadLayers(); scheduleEstimate(); }
}

function renderJob() {
  const j = state.job;
  const badge = $("#dl-badge");
  if (!j) { $("#dl-job").innerHTML = '<div class="empty">No download yet.</div>'; badge.hidden = true; return; }
  const pct = j.total ? Math.floor((j.processed / j.total) * 100) : 100;
  const elapsed = ((j.finished || Date.now() / 1000) - j.started);
  const rate = elapsed > 0 ? j.processed / elapsed : 0;
  const eta = j.state === "running" && rate > 0 ? Math.round((j.total - j.processed) / rate) : null;
  const fmtDur = (s) => s >= 3600 ? `${Math.floor(s / 3600)}h ${Math.round((s % 3600) / 60)}m` : s >= 60 ? `${Math.floor(s / 60)}m ${Math.round(s % 60)}s` : `${Math.round(s)}s`;
  const label = { running: '<span class="pill warn">downloading</span>', done: '<span class="pill ok">done</span>',
    cancelled: '<span class="pill">cancelled</span>', error: '<span class="pill bad">stopped</span>' }[j.state];
  const name = (state.layers.find((l) => l.id === j.provider) || {}).name || j.provider;
  $("#dl-job").innerHTML = `
    <div>${label} <strong>${esc(name)}</strong>, zoom ${j.zmin}–${j.zmax} · ${pct}%</div>
    <div class="progress"><div style="width:${pct}%"></div></div>
    <div class="dl-stats">
      <div><span>Downloaded</span>${j.fetched.toLocaleString()}</div>
      <div><span>Already saved</span>${j.skipped.toLocaleString()}</div>
      <div><span>No data there</span>${j.missing.toLocaleString()}</div>
      <div><span>Failed</span>${j.failed.toLocaleString()}</div>
      <div><span>Data</span>${fmtBytes(j.bytes)}</div>
      <div><span>${j.state === "running" ? "Time left" : "Took"}</span>${j.state === "running" ? (eta != null ? "~" + fmtDur(eta) : "…") : fmtDur(elapsed)}</div>
    </div>
    ${j.error ? `<p class="hint" style="color:var(--bad)">${esc(j.error)}</p>` : ""}
    ${j.failed && j.state !== "running" ? '<p class="hint">Some tiles failed. Run the same download again to retry just those.</p>' : ""}
    ${j.state === "running" ? '<button id="dl-cancel" class="danger">Cancel</button>' : ""}`;
  const c = $("#dl-cancel");
  if (c) c.onclick = async () => { try { onTileJob(await api("/api/tiles/download/cancel", { method: "POST" })); } catch (err) { toast(err.message, true); } };
  badge.hidden = j.state !== "running" || state.view === "offline";
  badge.textContent = `${pct}%`;
  $("#dl-start").disabled = j.state === "running";
}

// ---- areas, coverage and saving what you look at
state.highlightArea = null;
function applyAreas() {
  const layer = state.layers.find((l) => l.id === map.layer);
  const areas = $("#show-areas").checked && layer ? (layer.areas || []) : [];
  map.setAreas(areas.map((a) => ({ ...a, highlight: a.id === state.highlightArea, label: `z${a.zmin}–${a.zmax}` })));
}
$("#show-areas").addEventListener("change", applyAreas);
$("#show-shapes").addEventListener("change", () => map.setShowShapes($("#show-shapes").checked));
// Links layer: which stations reached each other by radio, from the paths of the packets heard.
async function loadLinks() {
  if (!$("#show-links").checked) { state.links = null; map.setLinks(null); $("#links-note").textContent = ""; renderStationDetail(); return; }
  try {
    const d = await api(`/api/links?hours=${$("#links-hours").value}${sourcesParam()}`);
    state.links = d.links;
    map.setLinks(d.links.filter((l) => l.a_lat != null));
    const b = d.by_health;
    $("#links-note").textContent = d.count
      ? `${b.strong} strong · ${b.fair} fair · ${b.weak} weak${d.unplaced ? ` · ${d.unplaced} not on the map` : ""}`
      : "none seen";
    renderStationDetail();
  } catch (err) { $("#links-note").textContent = "could not load"; }
}
$("#show-links").checked = localStorage.getItem("showLinks") === "1";
if (["1", "6", "24", "72"].includes(localStorage.getItem("linksHours"))) $("#links-hours").value = localStorage.getItem("linksHours");
$("#show-links").addEventListener("change", () => { localStorage.setItem("showLinks", $("#show-links").checked ? "1" : "0"); loadLinks(); });
$("#links-hours").addEventListener("change", () => { localStorage.setItem("linksHours", $("#links-hours").value); loadLinks(); });
setInterval(() => { if ($("#show-links").checked && state.view === "map") loadLinks(); }, 60000);
loadLinks();

// Heard from layer and the Heard list: which transmitters each radio hears, from where, and
// what it misses (counted by the server from the packet log, kept by month).
const radioConns = () => connections().filter((t) => t.kind === "kiss");
const heardPrefs = {
  conn: localStorage.getItem("heardConn") || "",
  mode: ["share", "count", "recent", "heat"].includes(localStorage.getItem("heardMode")) ? localStorage.getItem("heardMode") : "share",
  months: ["1", "3", "12", "0"].includes(localStorage.getItem("heardMonths")) ? localStorage.getItem("heardMonths") : "12",
};
const heardConn = () => { const r = radioConns(); return (r.find((t) => t.id === heardPrefs.conn) || r[0] || {}).id || ""; };
function setHeardPref(key, value) {
  heardPrefs[key] = value;
  localStorage.setItem(`heard${key[0].toUpperCase()}${key.slice(1)}`, value);
  fillHeardControls();
  loadHeardCells(true);
  if (state.view === "stats") loadHeardStats(true);
}
let heardControlsKey = "";
function fillHeardControls() {
  const r = radioConns(), conn = heardConn();
  const key = JSON.stringify([r.map((t) => [t.id, t.name]), conn, heardPrefs.mode, heardPrefs.months]);
  if (key === heardControlsKey) return false;
  heardControlsKey = key;
  const options = r.map((t) => `<option value="${esc(t.id)}">${esc(t.name)}</option>`).join("");
  for (const id of ["#heard-conn", "#hs-conn"]) { $(id).innerHTML = options; $(id).value = conn; $(id).hidden = r.length < 2; }
  $("#heard-mode").value = heardPrefs.mode;
  $("#heard-months").value = $("#hs-months").value = heardPrefs.months;
  $("#heard-months").hidden = heardPrefs.mode === "heat"; // the heat map is of everything ever heard
  $("#show-heard").disabled = !r.length;
  $("#heard-card").hidden = !r.length;
  return true;
}
const HEARD_STEPS = [1, 2, 5, 10, 20, 50, 100];
// Merge squares until one is at least 14 px across at this zoom: big enough to find at a glance.
// The heat map blurs them together, so it takes them much finer.
const heardStepFor = (zoom, px = 14) => HEARD_STEPS.find((n) => (n * 256 * 2 ** zoom) / 36000 >= px) || 100;
let heardFetched = null, heardSeq = 0, heardTimer = null, heardLegendKey = "";
async function loadHeardCells(force = false) {
  const on = $("#show-heard").checked, conn = heardConn();
  $("#heard-opts").hidden = !on;
  if (!on || !conn) { heardFetched = null; map.setHeard(null); renderHeardLegend(); return; }
  if (state.view !== "map") return;
  const heat = heardPrefs.mode === "heat", months = heat ? "0" : heardPrefs.months;
  const b = map.getBounds(), step = heardStepFor(map.zoom, heat ? 4 : 14), f = heardFetched;
  if (!(b.east > b.west && b.north > b.south)) return;
  if (!force && f && f.conn === conn && f.months === months && f.step === step
    && b.west >= f.west && b.east <= f.east && b.south >= f.south && b.north <= f.north) {
    if (map.heard && map.heard.mode !== heardPrefs.mode) map.setHeard({ ...map.heard, mode: heardPrefs.mode });
    renderHeardLegend();
    return;
  }
  // Ask for half a screen more on every side, so small moves need no new request.
  const px = (b.east - b.west) / 2, py = (b.north - b.south) / 2;
  const box = { west: Math.max(-180, b.west - px), east: Math.min(180, b.east + px), south: Math.max(-90, b.south - py), north: Math.min(90, b.north + py) };
  const seq = ++heardSeq;
  try {
    const d = await api(`/api/heard/cells?conn=${encodeURIComponent(conn)}&months=${months}&step=${step}`
      + `&west=${box.west.toFixed(4)}&south=${box.south.toFixed(4)}&east=${box.east.toFixed(4)}&north=${box.north.toFixed(4)}`);
    if (seq !== heardSeq || !$("#show-heard").checked) return;
    heardFetched = { conn, months, step, ...box };
    map.setHeard({ step, size: d.size_deg, cells: d.cells, mode: heardPrefs.mode });
    const heardSquares = d.cells.filter((c) => c[2] > 0).length;
    $("#heard-note").textContent = !d.cells.length ? "nothing here yet"
      : `${heardSquares} square${heardSquares === 1 ? "" : "s"} heard${heat ? "" : ` · ${d.cells.length - heardSquares} not`}${d.truncated ? " · zoom in for all" : ""}`;
  } catch (err) { $("#heard-note").textContent = "could not load"; }
  renderHeardLegend();
}
function renderHeardLegend() {
  const el = $("#heard-legend"), on = $("#show-heard").checked && !!map.heard;
  const mode = heardPrefs.mode, colors = map.heardColors();
  const key = on ? `${heardConn()}/${mode}/${colors[0]}` : "";
  el.hidden = !on;
  if (key === heardLegendKey) return;
  heardLegendKey = key;
  if (!on) return;
  const title = { share: "share of packets heard", count: "packets heard", recent: "last heard", heat: "everything ever heard" }[mode];
  const swatch = (color, label) => `<span><i style="background:${color}"></i>${esc(label)}</span>`;
  el.innerHTML = `<div class="t">${esc(connName(heardConn()))}: ${title}</div><div class="keys">`
    + (mode === "heat" ? `<span>fewer packets</span><b class="heat" style="background:linear-gradient(90deg, ${map.heatGradient()})"></b><span>more</span>`
      : (mode === "share" ? `<span><i class="none"></i>none</span>` : "") + HEARD_LABELS[mode].map((label, i) => swatch(colors[i], label)).join(""))
    + `</div>`;
}
// Distance and compass direction from your own position (Settings → My beacon) to a place.
function fromHere(lat, lon) {
  const c = state.cfg;
  if (!c || c.beacon_lat == null || c.beacon_lon == null) return null;
  const rad = Math.PI / 180, p1 = c.beacon_lat * rad, p2 = lat * rad, dl = (lon - c.beacon_lon) * rad;
  const a = Math.sin((p2 - p1) / 2) ** 2 + Math.cos(p1) * Math.cos(p2) * Math.sin(dl / 2) ** 2;
  const deg = (Math.atan2(Math.sin(dl) * Math.cos(p2), Math.cos(p1) * Math.sin(p2) - Math.sin(p1) * Math.cos(p2) * Math.cos(dl)) / rad + 360) % 360;
  return { km: 2 * 6371.0088 * Math.asin(Math.sqrt(a)), dir: ["N", "NE", "E", "SE", "S", "SW", "W", "NW"][Math.round(deg / 45) % 8] };
}
map.onHeardHover = (cell, x, y) => {
  const tip = $("#heard-tip"), h = map.heard;
  if (!cell || !h || state.view !== "map") { tip.hidden = true; return; }
  const heard = cell[2], missed = cell[3], total = heard + missed;
  const lines = [heard
    ? (missed ? `Heard <strong>${heard.toLocaleString()}</strong> of ${total.toLocaleString()} packets sent from here (${Math.round((100 * heard) / total)}%)`
      : `Heard <strong>${heard.toLocaleString()}</strong> packet${heard === 1 ? "" : "s"} from here`)
    : `<strong>None</strong> of ${missed.toLocaleString()} packet${missed === 1 ? "" : "s"} sent from here ${missed === 1 ? "was" : "were"} heard`];
  if (cell[4]) lines.push(`Last heard ${fmtDateTime(cell[4] * 1000)}`);
  const at = fromHere((cell[0] + 0.5) * h.size - 90, (cell[1] + 0.5) * h.size - 180);
  const where = [at ? `${fmtDist(at.km)} ${at.dir} of you` : "", h.step > 1 ? `square about ${Math.max(1, Math.round(uDist(h.size * 111)))} ${distUnit()} across` : ""].filter(Boolean);
  if (where.length) lines.push(`<span class="muted">${where.join(" · ")}</span>`);
  tip.innerHTML = lines.join("<br>");
  tip.hidden = false;
  tip.style.left = `${Math.max(8, Math.min(x + 14, window.innerWidth - tip.offsetWidth - 8))}px`;
  tip.style.top = `${Math.min(y + 14, window.innerHeight - tip.offsetHeight - 8)}px`;
};
$("#show-heard").checked = localStorage.getItem("showHeard") === "1";
$("#show-heard").addEventListener("change", () => { localStorage.setItem("showHeard", $("#show-heard").checked ? "1" : "0"); loadHeardCells(true); });
$("#heard-conn").addEventListener("change", () => setHeardPref("conn", $("#heard-conn").value));
$("#heard-mode").addEventListener("change", () => setHeardPref("mode", $("#heard-mode").value));
$("#heard-months").addEventListener("change", () => setHeardPref("months", $("#heard-months").value));
setInterval(() => { if ($("#show-heard").checked && state.view === "map") loadHeardCells(true); }, 120000);

// Dark map: on or off as last chosen; before any choice it follows the device's dark setting.
{
  const saved = localStorage.getItem("darkMap");
  $("#dark-map").checked = saved === null ? matchMedia("(prefers-color-scheme: dark)").matches : saved === "1";
  map.setDarkTiles($("#dark-map").checked);
  $("#dark-map").addEventListener("change", () => {
    localStorage.setItem("darkMap", $("#dark-map").checked ? "1" : "0");
    map.setDarkTiles($("#dark-map").checked);
  });
}

let covTimer = null, covKey = "";
function refreshCoverage(force = false) {
  clearTimeout(covTimer);
  if (!$("#show-coverage").checked || !map.layer || map.layer === "local") {
    covKey = ""; map.setCoverage(null); return;
  }
  covTimer = setTimeout(async () => {
    const b = map.getBounds(), z = map.tileZoom();
    const key = `${map.layer}/${z}/${b.west.toFixed(3)}/${b.south.toFixed(3)}/${b.east.toFixed(3)}/${b.north.toFixed(3)}`;
    if (key === covKey && !force) return;
    covKey = key;
    try {
      const q = new URLSearchParams({ layer: map.layer, z, ...Object.fromEntries(Object.entries(b).map(([k, v]) => [k, v.toFixed(5)])) });
      const r = await api(`/api/tiles/coverage?${q}`);
      map.setCoverage({ z: r.z, set: new Set(r.tiles.map(([x, y]) => `${x}/${y}`)) });
    } catch { /* view outside valid range; ignore */ }
  }, 400);
}
$("#show-coverage").addEventListener("change", () => refreshCoverage(true));

// Tell the server what's on screen (after you stop moving) so it saves the
// area, a margin around it and a couple of deeper zoom levels for offline use.
let viewTimer = null, lastViewKey = "";
map.onView = () => {
  if ($("#show-coverage").checked) refreshCoverage();
  if ($("#show-heard").checked) { clearTimeout(heardTimer); heardTimer = setTimeout(() => loadHeardCells(), 250); }
  clearTimeout(viewTimer);
  viewTimer = setTimeout(() => {
    const layer = state.layers.find((l) => l.id === map.layer);
    if (state.view !== "map" || !layer || !layer.autocache) return;
    const b = map.getBounds(), z = map.tileZoom();
    if (!(b.east > b.west && b.north > b.south)) return;
    const key = `${layer.id}/${z}/${b.west.toFixed(2)}/${b.south.toFixed(2)}/${b.east.toFixed(2)}/${b.north.toFixed(2)}`;
    if (key === lastViewKey) return;
    lastViewKey = key;
    api("/api/tiles/viewed", { method: "POST", body: { layer: layer.id, zoom: z, ...b } }).catch(() => {});
  }, 1500);
};

let prefetchHide = null;
function onPrefetch(p) {
  const el = $("#map-prefetch");
  clearTimeout(prefetchHide);
  if (p.active && p.total > 0) {
    el.hidden = false;
    el.textContent = `Saving this area for offline… ${p.done.toLocaleString()} / ${p.total.toLocaleString()}`;
  } else if (!p.active && p.saved > 0) {
    el.hidden = false;
    el.textContent = `Saved ${p.saved.toLocaleString()} tiles for offline use`;
    prefetchHide = setTimeout(() => { el.hidden = true; }, 4000);
    if ($("#show-coverage").checked) refreshCoverage(true);
    loadLayers(); // refresh sizes in the basemap picker and Offline maps tab
  } else {
    el.hidden = true;
  }
}

async function loadJob() {
  try { const j = await api("/api/tiles/download"); if (j) { state.job = j; renderJob(); } } catch { /* ignore */ }
}



// ----------------------------------------------------------------- alerts
state.alerts = [];
const soundOn = () => localStorage.getItem("alertSound") === "1";
$("#pref-sound").checked = soundOn();
$("#pref-sound").addEventListener("change", (e) => {
  localStorage.setItem("alertSound", e.target.checked ? "1" : "0");
  if (e.target.checked) beep();
});
let audioCtx = null;
function beep(urgent = false) {
  try {
    audioCtx = audioCtx || new (window.AudioContext || window.webkitAudioContext)();
    const now = audioCtx.currentTime;
    (urgent ? [0, 0.25, 0.5] : [0]).forEach((t) => {
      const o = audioCtx.createOscillator(), g = audioCtx.createGain();
      o.frequency.value = urgent ? 880 : 660; o.connect(g); g.connect(audioCtx.destination);
      g.gain.setValueAtTime(0.15, now + t); g.gain.exponentialRampToValueAtTime(0.001, now + t + 0.2);
      o.start(now + t); o.stop(now + t + 0.2);
    });
  } catch { /* audio not available */ }
}
const ALERT_ICON = { emergency: "🚨", watch: "👀", range: "📍", quiet: "🔇", unheard: "📡", comeback: "🎈", digest: "📊", coverage: "📉", digiwatch: "🗼", unusual: "🧐" };
const HEALTH_ALERTS = ["quiet", "unheard", "coverage"]; // about a connection, not a station: they open Stats
// The server writes a range alert in km: show it in the display unit.
const alertText = (a) => (a.kind === "range" && !metric()
  ? a.text.replace(/(\d+(?:\.\d+)?) km\b/g, (_, km) => fmtDist(Number(km))) : a.text);
function renderAlerts() {
  const unread = state.alerts.filter((a) => !a.read).length;
  $("#bell-badge").hidden = !unread; $("#bell-badge").textContent = unread;
  $("#bell-menu").innerHTML = `<div class="head"><span>Alerts</span>
      <span>${state.alerts.length ? '<button class="link small" data-clear>Clear all</button>' : ""}</span></div>`
    + (state.alerts.length ? state.alerts.slice(0, 50).map((a) => `
      <div class="item ${a.read ? "" : "unread"} ${a.kind}" data-station="${esc(a.station)}" data-kind="${esc(a.kind)}">
        <div>${ALERT_ICON[a.kind] || "🔔"} ${esc(alertText(a))}</div><div class="when">${fmtDateTime(a.ts)} · ${ago(a.ts)} ago</div></div>`).join("")
      : '<div class="item" style="cursor:default"><span class="muted">No alerts. Set up a watch list or a range alert in Settings.</span></div>');
}
async function loadAlerts() {
  try { state.alerts = await api("/api/alerts"); renderAlerts(); } catch { /* ignore */ }
}
$("#bell-btn").addEventListener("click", async (e) => {
  e.stopPropagation();
  const menu = $("#bell-menu");
  menu.hidden = !menu.hidden;
  if (!menu.hidden && state.alerts.some((a) => !a.read)) {
    try { await api("/api/alerts/read", { method: "POST" }); } catch { /* ignore */ }
    // Keep them highlighted while the menu is open; clear the badge.
    $("#bell-badge").hidden = true;
    setTimeout(() => { state.alerts.forEach((a) => { a.read = true; }); }, 0);
  }
});
document.addEventListener("click", (e) => { if (!e.target.closest("#bell")) { if (!$("#bell-menu").hidden) { $("#bell-menu").hidden = true; renderAlerts(); } } });
$("#bell-menu").addEventListener("click", async (e) => {
  if (e.target.dataset.clear !== undefined) {
    try { await api("/api/alerts", { method: "DELETE" }); state.alerts = []; renderAlerts(); } catch (err) { toast(err.message, true); }
    return;
  }
  const item = e.target.closest("[data-station]");
  if (!item) return;
  $("#bell-menu").hidden = true; renderAlerts();
  if (HEALTH_ALERTS.includes(item.dataset.kind) || item.dataset.kind === "digest") showView("stats");
  else openStationPage(item.dataset.station);
});
function onAlert(a) {
  state.alerts.unshift(a);
  renderAlerts();
  const el = document.createElement("div");
  el.className = `toast alert ${a.kind}`;
  el.textContent = `${ALERT_ICON[a.kind] || "🔔"} ${alertText(a)}`;
  $("#toasts").appendChild(el);
  setTimeout(() => el.remove(), a.kind === "emergency" ? 15000 : 7000);
  notify(a.kind === "emergency" ? "APRS EMERGENCY" : "APRS alert", alertText(a));
  if (soundOn()) beep(a.kind === "emergency");
}

// ---------------------------------------------------------------- weather
let wxTimer = null;
// Units: the same choice on the Weather page and in Settings.
function applyUnits() {
  for (const id of ["#wx-units", "#pref-units"]) $(id).value = state.units;
  document.querySelectorAll(".u-dist").forEach((el) => { el.textContent = distUnit(); });
  $("#cfg-alert-range").max = kmMax(500);
}
function setUnits(units) {
  // What the settings form holds, read in the old unit, so it can be shown again in the new one.
  const alertKm = readKm($("#cfg-alert-range")) || 0, tncs = readTncList();
  state.units = units === "metric" ? "metric" : "us";
  localStorage.setItem("wxUnits", state.units);
  applyUnits();
  fillKm($("#cfg-alert-range"), alertKm);
  renderTncList(tncs);
  updateCfgDerived();
  state.stExtra = null; heardStatsKey = ""; // station panels and the heard list are kept in the old units
  refreshObjArea(); renderStationList(); renderAlerts(); map.redraw();
  if (state.view === "weather") loadWeather();
  if (state.view === "stats") loadStats();
  if (state.view === "offline") loadLayers();
  if (state.view === "stations") { renderStationsList(); stpRefreshSoon(0); }
}
for (const id of ["#wx-units", "#pref-units"]) $(id).addEventListener("change", (e) => setUnits(e.target.value));
applyUnits();
async function loadWeather() {
  let d;
  try { d = await api("/api/weather?hours=24"); } catch (err) { toast(`Weather: ${err.message}`, true); return; }
  const rows = d.stations.filter((r) => viaMatch(r.heard_on || ""));
  const num = (v, f) => (v == null ? "—" : f(v));
  $("#wx-table").innerHTML = rows.length ? `<div style="overflow-x:auto"><table class="wx-table">
    <thead><tr><th>Station</th><th>Distance</th><th>Temp</th><th>Humidity</th><th>Pressure</th><th>Wind</th><th>Gust</th><th>Rain 1 h</th><th>Rain 24 h</th><th>Updated</th></tr></thead>
    <tbody>${rows.map((r) => { const w = r.weather; return `<tr>
      <td>${callLink(r.name)}</td>
      <td>${r.km == null ? "—" : fmtDist(r.km)}</td>
      <td><strong>${num(w.temp_f, (v) => `${uTemp(v).toFixed(metric() ? 1 : 0)}${tempUnit()}`)}</strong></td>
      <td>${num(w.humidity, (v) => `${Math.round(v)}%`)}</td>
      <td>${num(w.pressure_mb, (v) => `${v.toFixed(1)} mb`)}</td>
      <td>${num(w.wind_mph, (v) => `${Math.round(uSpeed(v))} ${speedUnit()}${w.wind_dir != null && v > 0 ? " " + compass(w.wind_dir) : ""}`)}</td>
      <td>${num(w.gust_mph, (v) => `${Math.round(uSpeed(v))} ${speedUnit()}`)}</td>
      <td>${num(w.rain_1h_in, (v) => `${fmtRainV(v)} ${rainUnit()}`)}</td>
      <td>${num(w.rain_24h_in, (v) => `${fmtRainV(v)} ${rainUnit()}`)}</td>
      <td class="small muted">${ago(w.ts || r.last_heard)} ago</td></tr>`; }).join("")}</tbody></table></div>`
    : '<div class="empty">No weather stations heard in the last 24 hours.</div>';
  const alerts = d.alerts.filter((a) => viaMatch(a.via));
  $("#wx-alerts-card").hidden = !alerts.length;
  $("#wx-alerts").innerHTML = alerts.map((a) => `<div class="wx-alert"><strong>${esc(a.addressee)}</strong> <span class="small muted">from ${callOrText(a.source)} · ${fmtDateTime(a.ts)}</span><div>${esc(a.text)}</div></div>`).join("");
  $("#wx-updated").textContent = `${rows.length} station${rows.length === 1 ? "" : "s"} · updated ${fmtTime(new Date())}`;
}

// ----------------------------------------------------------- who hears me
state.heardMe = null;
async function loadHeardMe() {
  let d;
  try { d = await api(`/api/heard-me?hours=${$("#stats-hours").value}`); } catch { return; }
  state.heardMe = d;
  $("#hm-summary").textContent = d.sent
    ? `You sent ${d.sent} packet${d.sent === 1 ? "" : "s"} in this window. ${d.heard_back} cop${d.heard_back === 1 ? "y was" : "ies were"} heard back from digipeaters or the internet${d.gated ? `, ${d.gated} of them gated to APRS-IS` : ""}.`
    : "You haven't transmitted in this window.";
  $("#hm-table").innerHTML = d.relays.length ? `<table>
    <thead><tr><th>Station</th><th>Role</th><th>Relayed</th><th>Heard you directly</th><th>Distance</th><th>Seen on</th><th>Last</th></tr></thead>
    <tbody>${d.relays.map((r) => `<tr>
      <td>${callLink(r.call)}</td>
      <td>${r.role === "igate" ? "iGate (to internet)" : "Digipeater"}</td>
      <td>${r.packets}</td><td>${r.role === "digi" ? r.first_hop : "—"}</td>
      <td>${r.km == null ? "position unknown" : fmtDist(r.km)}</td>
      <td>${esc(r.via.map(connName).join(", "))}</td>
      <td class="small muted">${ago(r.last)} ago</td></tr>`).join("")}</tbody></table>`
    : `<div class="empty">${d.sent ? "Nothing has been heard relaying your packets yet. Digipeaters only show up if you can hear them repeat you; iGates need an APRS-IS connection." : ""}</div>`;
  $("#hm-map").hidden = !d.relays.some((r) => r.lat != null) || d.me.lat == null;
}
$("#hm-map").onclick = () => {
  const d = state.heardMe;
  if (!d) return;
  const pts = d.relays.filter((r) => r.lat != null);
  map.setSpokes({ lat: d.me.lat, lon: d.me.lon, call: d.me.call }, pts);
  showView("map");
  const lats = [d.me.lat, ...pts.map((p) => p.lat)], lons = [d.me.lon, ...pts.map((p) => p.lon)];
  map.fitBounds({ west: Math.min(...lons) - 0.05, east: Math.max(...lons) + 0.05, south: Math.min(...lats) - 0.05, north: Math.max(...lats) + 0.05 });
  const box = $("#route-box");
  box.hidden = false;
  box.innerHTML = `<span><strong>Who hears ${esc(d.me.call)}</strong> · ${pts.length} relay${pts.length === 1 ? "" : "s"}</span><button class="link" data-clear>Clear</button>`;
  box.querySelector("[data-clear]").onclick = () => { map.setSpokes(null, []); box.hidden = true; };
};

// ------------------------------------------------------------------ stats
let statsTimer = null;
async function loadStats() {
  try {
    const d = await api(`/api/stats?hours=${$("#stats-hours").value}${sourcesParam()}`);
    renderStats(d);
    loadHeardMe();
    loadHeardStats();
    $("#stats-updated").textContent = `Updated ${fmtTime(new Date())} · refreshes every 30 s`
      + (state.sources ? ` · showing only: ${[...state.sources].map(connName).join(", ")}` : "");
  } catch (err) { toast(`Stats: ${err.message}`, true); }
}
$("#stats-hours").addEventListener("change", loadStats);

const fmtPct = (v, d = 1) => (v == null ? "—" : `${v.toFixed(d)}`);
const fmtRate = (v) => (v > 0 && v < 0.1 ? "<0.1" : v >= 10 ? Math.round(v) : v.toFixed(1).replace(/\.0$/, ""));
const fmtDur = (s) => s >= 86400 ? `${Math.floor(s / 86400)}d ${Math.floor((s % 86400) / 3600)}h` : s >= 3600 ? `${Math.floor(s / 3600)}h ${Math.floor((s % 3600) / 60)}m` : `${Math.max(0, Math.floor(s / 60))}m`;

function tile(k, v, unit, sub, status) {
  return `<div class="tile"><div class="k">${k}</div><div class="v">${status ? `<span class="pill ${status}">${v}</span>` : `${v}${unit ? `<span class="unit">${unit}</span>` : ""}`}</div>${sub ? `<div class="s">${sub}</div>` : ""}</div>`;
}

function renderStats(d) {
  const h = d.health, a = d.airtime, w = d.window_hours;
  const win = w >= 24 ? `${w / 24 === 1 ? "24 h" : `${w / 24} days`}` : `${w} h`;
  const tncs = d.tncs || [];
  const hasRadio = a.radio_connections.length > 0;
  const byRadio = (b) => (b.rx_radio !== b.rx ? ` (${b.rx_radio.toLocaleString()} by radio)` : "");
  const enabledTncs = tncs.filter((t) => t.enabled);
  const upTncs = enabledTncs.filter((t) => t.connected);
  const tncSub = enabledTncs.length === 1
    ? (upTncs.length ? `${esc(upTncs[0].host)}:${upTncs[0].port} · up ${fmtDur(Date.now() / 1000 - upTncs[0].connected_since)}` : esc(enabledTncs[0].error || "offline"))
    : enabledTncs.map((t) => `${esc(t.name)} ${t.connected ? "✓" : "✗"}`).join(" · ");
  $("#stats-tiles").innerHTML = [
    tile(enabledTncs.length > 1 ? "TNCs" : "TNC",
      enabledTncs.length > 1 ? `${upTncs.length}/${enabledTncs.length} connected` : upTncs.length ? "✓ Connected" : "✗ Offline", "",
      tncSub || "none enabled", upTncs.length === enabledTncs.length && upTncs.length ? "ok" : upTncs.length ? "warn" : "bad"),
    // Airtime is the radio's: a packet from the internet took none of the channel.
    hasRadio ? tile("Radio channel use", fmtPct(a.util_pct, 2), "%", `estimated, last ${win} · busiest 10 min ${fmtPct(a.peak_10m_pct)}%`)
      : tile("Radio channel use", "—", "", "no radio connection in this view"),
    tile("Your airtime", hasRadio ? fmtPct(a.tx_share_pct) : "—", hasRadio ? "%" : "", `of radio airtime · ${a.tx_s} s sent`),
    tile("Packets heard", fmtRate(d.rates.rx_per_hour), "/h", `${d.packets.rx.toLocaleString()} in ${win}${byRadio(d.packets)} · ${d.rates.rx_last_10m} in last 10 min`),
    tile("Packets sent", fmtRate(d.rates.tx_per_hour), "/h", `${d.packets.tx.toLocaleString()} in ${win}`),
    tile("Stations heard", d.stations_heard, "", `in ${win}`),
    tile("Heard direct", fmtPct(d.direct_pct, 0), d.direct_pct == null ? "" : "%", d.direct_pct == null ? "nothing heard by radio" : `of radio packets · ${fmtPct(d.digipeated_pct, 0)}% via digipeaters`),
    tile("Message acks", d.messages.ack_rate_pct == null ? "—" : fmtPct(d.messages.ack_rate_pct, 0), d.messages.ack_rate_pct == null ? "" : "%", `${d.messages.sent} sent · ${d.messages.acked} acked · ${d.messages.failed} no ack`),
    tile("Last packet heard", d.last_rx ? ago(d.last_rx) : "—", d.last_rx ? " ago" : "", d.last_rx ? fmtTime(d.last_rx) : "nothing in this window"),
  ].join("");

  // Hourly stacked bars (received + sent)
  const now = Date.now();
  barChart($("#chart-hourly"), d.hourly.map((b, i) => ({
    label: new Date(now - (d.hourly.length - 1 - i) * 3600e3).toLocaleTimeString([], { hour: "numeric" }),
    tip: `${new Date(now - (d.hourly.length - 1 - i) * 3600e3).toLocaleString([], { weekday: "short", hour: "numeric" })}<br>Received <strong>${b.rx}</strong>${byRadio(b)} · Sent <strong>${b.tx}</strong><br>Radio channel use ${b.util_pct}%`,
    parts: [{ v: b.rx, cls: "rx" }, { v: b.tx, cls: "tx" }],
  })), { unit: "" });
  barChart($("#chart-minutes"), d.minutes.map((b, i) => ({
    label: i % 10 === 0 ? `-${60 - i}m` : "",
    tip: `${60 - i} min ago<br>Radio channel use <strong>${b.util_pct}%</strong><br>${b.rx} heard${byRadio(b)} · ${b.tx} sent`,
    parts: [{ v: b.util_pct, cls: "rx" }],
  })), { unit: "%" });
  $("#util-note").textContent = `Packets heard and sent by radio only; packets from the internet take no airtime. Estimated from packet sizes at ${d.assumptions.baud} baud with ${d.assumptions.txdelay_ms} ms TX delay (AIRTIME_BAUD / AIRTIME_TXDELAY_MS). Above ~50–60% a 1200-baud APRS channel is congested.`;

  const rank = (items, key, fmt = (x) => x.toLocaleString(), click = true) => {
    if (!items.length) return '<div class="empty">Nothing yet.</div>';
    const max = Math.max(...items.map((x) => x[key]));
    return `<ul class="rank">${items.map((x) => `<li><span>${click ? callLink(x.call) : esc(x.call ?? x.label)}</span><span class="n">${fmt(x[key])}</span><span class="bar" style="width:${Math.max(2, (100 * x[key]) / max)}%"></span></li>`).join("")}</ul>`;
  };
  const mis = d.misconfigured || [];
  $("#stats-misconf").innerHTML = mis.length ? `<table>
    <thead><tr><th>Station</th><th>What's wrong</th><th>How it reached you</th><th>Packets</th><th>Last heard</th></tr></thead>
    <tbody>${mis.map((m) => `<tr>
      <td>${callLink(m.call)}<div class="small muted mono">${esc(m.dest)}</div></td>
      <td>${m.problems.map((x) => `<div>${esc(x)}</div>`).join("")}<div class="small muted mono" title="Latest packet">${esc(m.example || "")}</div></td>
      <td>${esc(viaLabel(m.via) || "")}${m.relayed_by.length ? ` · via ${m.relayed_by.map((c) => callOrText(c)).join(", ")}` : m.digipeated ? " · digipeated (relay didn't add its callsign)" : " · direct"}</td>
      <td>${m.packets}</td>
      <td class="small muted">${ago(m.last)} ago</td></tr>`).join("")}
    </tbody></table>` : '<div class="empty">None heard in this window.</div>';
  $("#stats-top").innerHTML = rank(d.top_stations, "packets");
  $("#stats-digis").innerHTML = rank(d.top_digis, "packets");
  $("#stats-rf").innerHTML = rank(d.heard_on_rf, "packets");
  const haveLoc = state.cfg && state.cfg.beacon_lat != null;
  $("#stats-range").innerHTML = d.longest_direct.length ? rank(d.longest_direct, "km", (v) => fmtDist(v))
    : `<div class="empty">${haveLoc ? "No positions heard direct (without a digipeater) in this window." : "Set your location in Settings to measure range."}</div>`;
  $("#stats-types").innerHTML = rank(Object.entries(d.types).map(([t, n]) => ({ label: t, n })), "n", undefined, false);
  $("#stats-devices").innerHTML = rank(d.devices.map((x) => ({ label: x.device, n: x.stations })), "n", undefined, false);

  const upSince = new Date(h.app_started);
  const rows = [
    ["App running", `${fmtDur((Date.now() - upSince) / 1000)} (since ${fmtDateTime(upSince)})`],
    ...tncs.map((t) => [esc(t.name), `${esc(t.host)}:${t.port} ch ${t.kiss_port} · ${!t.enabled ? "disabled"
      : t.connected ? `connected ${fmtDur(Date.now() / 1000 - t.connected_since)}` : `offline${t.error ? ` (${esc(t.error)})` : ""}`}`
      + `${t.enabled && !t.transmit ? " · receive only" : ""} · ${t.rx_packets} heard in window · ${t.frames_in} in / ${t.frames_out} out since connect${t.server ? ` · server ${esc(t.server)}` : ""}`
      + (t.quiet ? `<div><span class="pill warn">gone quiet</span> ${esc(t.quiet)}</div>` : "")]),
    ...(state.status?.warnings || []).filter((x) => x.kind === "unheard").map((x) => ["Not repeated", `<span class="pill warn">check</span> ${esc(x.text)}`]),
    ["Duplicates", `${d.duplicates_dropped} packet${d.duplicates_dropped === 1 ? "" : "s"} heard on more than one TNC (counted once)`],
    ["Transmit", h.tx_paused ? '<span class="pill">TX off</span>' : h.tx_enabled ? '<span class="pill ok">on</span>' : '<span class="pill bad">no callsign</span>'],
    ["Beacon", h.beacon_enabled ? `on${h.last_beacon ? ` · last ${ago(h.last_beacon)} ago` : ""}` : "off"],
    ["Decode errors", `${d.packets.decode_errors} of ${d.packets.rx} received`],
    ["Packets stored", `${h.packets_stored.toLocaleString()} (kept ${h.retention_days} days)`],
    ["Offline map tiles", `${h.tiles_saved.toLocaleString()} · ${fmtBytes(h.tiles_bytes)}`],
    ["Internet (tiles)", h.internet_for_tiles ? "reachable" : "unreachable (retrying)"],
    ["Browsers connected", h.browsers_connected],
  ];
  $("#stats-health").innerHTML = `<dl class="health">${rows.map(([k, v]) => `<dt>${k}</dt><dd>${v}</dd>`).join("")}</dl>`;
}


// ----------------------------------------------------------- heard by radio
// The slower-changing half of the Stats page: asked for when the page opens or a choice
// changes, and again every couple of minutes while it stays open.
let heardStatsAt = 0, heardStatsKey = "";
async function loadHeardStats(force = false) {
  const conn = heardConn();
  if (!conn) return;
  const key = `${conn}/${heardPrefs.months}`;
  if (!force && key === heardStatsKey && Date.now() - heardStatsAt < 120000) return;
  let d;
  try { d = await api(`/api/heard?conn=${encodeURIComponent(conn)}&months=${heardPrefs.months}`); } catch { $("#hs-note").textContent = "could not load"; return; }
  heardStatsAt = Date.now(); heardStatsKey = key;
  renderHeardStats(d);
}
function renderHeardStats(d) {
  const t = d.totals, n = (v) => v.toLocaleString();
  const period = { 1: "this month", 3: "the last 3 months", 12: "the last 12 months", 0: "everything kept" }[d.months] || `${d.months} months`;
  $("#hs-note").textContent = d.catching_up ? `still counting the packet log · done up to ${fmtDateTime(d.tracked_until)}`
    : d.tracked_until ? `counted up to ${fmtTime(d.tracked_until)}` : "";
  const any = d.stations.length > 0 || d.rings.some((r) => r.heard + r.missed > 0);
  $("#hs-body").hidden = !any;
  $("#hs-summary").textContent = !any
    ? `${d.name} has not heard anything in ${period}${d.catching_up ? " so far" : ""}. Packets it hears are counted here within a few minutes.`
    : `In ${period}, ${d.name} heard ${n(t.stations)} transmitter${t.stations === 1 ? "" : "s"} and ${n(t.heard)} packet${t.heard === 1 ? "" : "s"}: `
      + `${n(t.direct)} straight from the sender and ${n(t.relayed)} from a digipeater.`
      + (t.furthest ? ` The furthest was ${t.furthest.call} at ${fmtDist(t.furthest.km)}.` : "")
      + (t.furthest_relayed ? ` The furthest packet to come by way of a digipeater was from ${t.furthest_relayed.call}, ${fmtDist(t.furthest_relayed.km)} away.` : "")
      + (d.located ? "" : " Set your location in Settings → My beacon to get distances.");
  if (!any) return;

  const rings = d.rings.filter((r, i) => r.heard + r.missed > 0 || i < d.rings.length - 1);
  const ringName = (r) => `${Math.round(uDist(r.from_km))}–${Math.round(uDist(r.to_km))} ${distUnit()}`;
  barChart($("#chart-heard-rings"), rings.map((r) => ({
    label: ringName(r),
    value: r.share_pct == null ? "" : `${r.share_pct}%`,
    tip: `${ringName(r)} from you<br>` + (r.share_pct == null ? "Nothing was sent from this distance"
      : `Heard <strong>${n(r.heard)}</strong> of ${n(r.heard + r.missed)} packets (${r.share_pct}%)`),
    parts: [{ v: r.share_pct || 0, cls: "rx" }],
  })), { unit: "%", headroom: 1.15 });
  $("#chart-heard-rings").hidden = !rings.length;

  const good = d.stations.filter((x) => !x.doubtful), doubt = d.stations.filter((x) => x.doubtful);
  const dist = (x) => (x.km == null ? '<span class="muted">unknown</span>' : `${fmtDist(x.km)} ${x.bearing}`);
  $("#hs-table").innerHTML = good.length ? `<table>
    <thead><tr><th>Station</th><th>Heard direct</th><th>Heard relaying</th><th>Missed</th><th>Share heard</th><th>Last position</th><th>Furthest heard</th><th>First</th><th>Last</th></tr></thead>
    <tbody>${good.map((x) => `<tr>
      <td>${callLink(x.call)}</td>
      <td>${n(x.direct)}</td><td>${x.relayed ? n(x.relayed) : "—"}</td><td>${x.missed ? n(x.missed) : "—"}</td>
      <td>${x.missed ? `${x.share_pct}%` : "—"}</td>
      <td>${dist(x)}</td><td>${x.far_km == null ? "—" : fmtDist(x.far_km)}</td>
      <td class="small muted">${x.first_heard ? fmtDateTime(x.first_heard) : ""}</td>
      <td class="small muted">${x.last_heard ? `${ago(x.last_heard)} ago` : ""}</td></tr>`).join("")}</tbody></table>`
    : '<div class="empty">Nothing within range yet.</div>';
  $("#hs-never").innerHTML = d.never_heard.length ? `<table>
    <thead><tr><th>Station</th><th>Last position</th><th>Packets missed</th><th>Last</th></tr></thead>
    <tbody>${d.never_heard.map((x) => `<tr>
      <td>${callLink(x.call)}</td>
      <td>${dist(x)}</td><td>${n(x.missed)}</td>
      <td class="small muted">${x.last_missed ? `${ago(x.last_missed)} ago` : ""}</td></tr>`).join("")}</tbody></table>`
    : `<div class="empty">${d.located ? "None. Either every station known to be on the air nearby has been heard at least once, or nothing is reporting them: that takes an APRS-IS connection." : "Set your location in Settings → My beacon to find them."}</div>`;
  $("#hs-doubt").innerHTML = doubt.length ? `<h3>Set aside <span class="hint">further than the ${n(Math.round(uDist(d.range_km)))} ${distUnit()} this radio is set to believe (Settings → Connections), so most likely relayed without saying so</span></h3>
    <p class="small">${doubt.map((x) => `${callLink(x.call)} ${fmtDist(x.far_km)} · ${n(x.heard)} packet${x.heard === 1 ? "" : "s"}`).join(" &nbsp;·&nbsp; ")}</p>` : "";
}
$("#hs-conn").addEventListener("change", () => setHeardPref("conn", $("#hs-conn").value));
$("#hs-months").addEventListener("change", () => setHeardPref("months", $("#hs-months").value));
$("#hs-map").addEventListener("click", () => {
  $("#show-heard").checked = true;
  localStorage.setItem("showHeard", "1");
  showView("map");
  loadHeardCells(true);
});

// Minimal bar chart in SVG: stacked parts, 4px rounded tops, recessive grid, hover tooltip.
function barChart(el, data, { unit, headroom = 1 }) {
  const W = el.clientWidth || 600, H = el.clientHeight || 190, padL = 34, padB = 18, padT = 6;
  const max = Math.max(1, ...data.map((d) => d.parts.reduce((s, p) => s + p.v, 0))) * headroom; // room for a label above the tallest bar
  const nice = (m) => { const p = 10 ** Math.floor(Math.log10(m)); return Math.ceil(m / p) * p; };
  const top = nice(max), ih = H - padB - padT, iw = W - padL;
  const bw = iw / data.length, gap = Math.min(2, bw * 0.2);
  const y = (v) => padT + ih - (v / top) * ih;
  const ticks = [0, top / 2, top];
  let svg = `<svg viewBox="0 0 ${W} ${H}" role="img"><g class="grid">${ticks.map((t) => `<line x1="${padL}" x2="${W}" y1="${y(t)}" y2="${y(t)}"/>`).join("")}</g>`;
  svg += `<g class="axis">${ticks.map((t) => `<text x="${padL - 4}" y="${y(t) + 3}" text-anchor="end">${+t.toFixed(2)}${unit}</text>`).join("")}`;
  const every = Math.ceil(data.length / 8);
  data.forEach((d, i) => { if (d.label && (data.length <= 60 ? (i % every === 0 || d.label.startsWith("-")) : false)) svg += `<text x="${padL + i * bw + bw / 2}" y="${H - 4}" text-anchor="middle">${esc(d.label)}</text>`; });
  svg += `</g>`;
  data.forEach((d, i) => {
    let acc = 0;
    const x = padL + i * bw + gap / 2, w = Math.max(1, bw - gap);
    const visible = d.parts.filter((p) => p.v > 0);
    visible.forEach((p, j) => {
      const y0 = y(acc), y1 = y(acc + p.v);
      const hgt = Math.max(1, y0 - y1 - (j > 0 ? 2 : 0)); // 2px surface gap between stacked parts
      const r = j === visible.length - 1 ? Math.min(4, w / 2, hgt) : 0; // round only the data end
      svg += `<path class="bar" fill="var(--series-${p.cls})" d="M${x},${y1 + hgt + (j > 0 ? 0 : 0)} V${y1 + r} Q${x},${y1} ${x + r},${y1} H${x + w - r} Q${x + w},${y1} ${x + w},${y1 + r} V${y1 + hgt} Z"/>`;
      acc += p.v;
    });
    if (d.value != null) svg += `<text class="val" x="${x + w / 2}" y="${Math.max(padT + 10, y(acc) - 5)}" text-anchor="middle">${esc(d.value)}</text>`;
    svg += `<rect class="hit" x="${padL + i * bw}" y="${padT}" width="${bw}" height="${ih}" data-i="${i}"/>`;
  });
  svg += `</svg>`;
  el.innerHTML = svg;
  const tip = $("#chart-tip");
  el.querySelectorAll("rect.hit").forEach((r) => {
    r.addEventListener("mousemove", (e) => {
      tip.innerHTML = data[Number(r.dataset.i)].tip; tip.hidden = false;
      tip.style.left = `${Math.min(e.clientX + 12, window.innerWidth - 220)}px`; tip.style.top = `${e.clientY + 12}px`;
      r.style.fill = "color-mix(in srgb, var(--text) 6%, transparent)";
    });
    r.addEventListener("mouseleave", () => { tip.hidden = true; r.style.fill = ""; });
  });
}

// -------------------------------------------------------------- websocket
let ws = null, wsRetry = 1000;
function connectWs() {
  ws = new WebSocket(`${location.protocol === "https:" ? "wss" : "ws"}://${location.host}/ws`);
  ws.onopen = async () => {
    wsRetry = 1000;
    await loadAll(); // catch up on anything missed while disconnected
  };
  ws.onmessage = (e) => {
    const { type, data } = JSON.parse(e.data);
    switch (type) {
      case "status": state.status = { ...state.status, ...data }; renderStatus(); break;
      case "station": upsertStation(data); break;
      case "message": upsertMessage(data); break;
      case "bulletin": upsertBulletin(data); break;
      case "bulletin_deleted": state.bulletins.delete(data.id); renderBulletins(); break;
      case "object": upsertObject(data); break;
      case "object_deleted": removeObject(data.id, data.name); break;
      case "packet": addPacket(data); break;
      case "tile_job": onTileJob(data); break;
      case "tile_prefetch": onPrefetch(data); break;
      case "alert": onAlert(data); break;
      case "config": onConfig(data); break;
    }
  };
  ws.onclose = () => {
    const el = $("#tnc-status");
    el.classList.remove("up"); el.classList.add("down");
    el.querySelector(".label").textContent = "Server disconnected…";
    setTimeout(connectWs, wsRetry);
    wsRetry = Math.min(wsRetry * 2, 15000);
  };
}
setInterval(() => { if (ws && ws.readyState === 1) ws.send("ping"); }, 25000);

// A page left open keeps running the code it loaded. The server says which build it serves;
// when that changes, offer a reload (a display left on its own just reloads).
let pageBuild = null;
function checkBuild(status) {
  if (!status?.build) return;
  if (pageBuild === null) { pageBuild = status.build; return; }
  if (status.build === pageBuild) return;
  if (displayMode()) { location.reload(); return; }
  $("#update-banner").hidden = false;
}
$("#update-reload").addEventListener("click", () => location.reload());

// ---- Display mode: just the map, for a screen that is left on. "#display" in the address
// keeps it across reloads, so a kiosk can be pointed straight at it.
const displayMode = () => document.body.classList.contains("display-mode");
function renderDisplayBar() {
  if (!displayMode()) return;
  const s = state.status || {};
  const warn = (s.warnings || []).map((w) => (w.kind === "quiet" ? `${w.name} quiet` : "not repeated")).join(", ");
  const down = (s.tncs_enabled || 0) - (s.tncs_up || 0);
  const clock = new Date().toLocaleTimeString([], { hour: "numeric", minute: "2-digit" });
  $("#display-text").innerHTML = `<b>${esc(s.mycall || "")}</b> · ${clock} · ${$("#station-count").textContent} heard`
    + (down > 0 ? ` · <span class="warn">${down} connection${down === 1 ? "" : "s"} offline</span>` : "")
    + (warn ? ` · <span class="warn">⚠ ${esc(warn)}</span>` : "");
}
function setDisplayMode(on, fullscreen = false) {
  document.body.classList.toggle("display-mode", on);
  $("#display-bar").hidden = !on;
  history.replaceState(null, "", on ? "#display" : location.pathname + location.search);
  if (on) {
    showView("map"); $("#map-opts").classList.remove("open");
    if (fullscreen) document.documentElement.requestFullscreen?.().catch(() => {});
  } else if (document.fullscreenElement) document.exitFullscreen?.();
  renderDisplayBar();
  map.redraw();
}
$("#display-btn").addEventListener("click", () => setDisplayMode(true, true));
$("#display-exit").addEventListener("click", () => setDisplayMode(false));
document.addEventListener("keydown", (e) => { if (e.key === "Escape" && displayMode()) setDisplayMode(false); });
// Leaving full screen (Esc does that first) leaves display mode too.
let wasFullscreen = false;
document.addEventListener("fullscreenchange", () => {
  if (wasFullscreen && !document.fullscreenElement && displayMode()) setDisplayMode(false);
  wasFullscreen = !!document.fullscreenElement;
});
document.addEventListener("touchstart", () => document.body.classList.add("display-touch"), { once: true, passive: true });
// Typing or removing "#display" in the address of a page that is already open.
window.addEventListener("hashchange", () => {
  const want = location.hash === "#display";
  if (want !== displayMode()) setDisplayMode(want);
});
setInterval(renderDisplayBar, 20000);

async function loadAll() {
  try {
    const [status, stations, bulletins, objects, packets] = await Promise.all([
      api("/api/status"), fetchStations(), api("/api/bulletins"), api("/api/objects"), api("/api/packets?limit=500"),
    ]);
    state.status = status; renderStatus(); checkBuild(status);
    state.stations = new Map(stations.map((s) => [s.name, s]));
    map.setStations(stations);
    applyFilter();
    state.bulletins = new Map(bulletins.map((b) => [b.id, b])); renderBulletins();
    state.objects = new Map(objects.map((o) => [o.id, o])); renderObjects();
    state.packets = packets; renderPackets();
    await loadMessages();
    await loadAlerts();
    await loadTracks();
    await loadJob();
    if (!cfgDirty()) await loadConfig();
  } catch (err) { toast(`Load failed: ${err.message}`, true); }
}

const composePath = makePathPicker($("#compose-path"));
const blnPath = makePathPicker($("#bln-path"));
const objPath = makePathPicker($("#obj-path"));
const bcnPath = makePathPicker($("#cfg-bcn-path"), { allowDefault: false });
const composeTxOn = makeConnPicker($("#compose-txon"));
const blnTxOn = makeConnPicker($("#bln-txon"));
const objTxOn = makeConnPicker($("#obj-txon"));
const bcnTxOn = makeConnPicker($("#cfg-bcn-txon"));

async function init() {
  try {
    const status = await api("/api/status");
    state.status = status; checkBuild(status);
    await loadLayers();
    const saved = JSON.parse(localStorage.getItem("mapView") || "null");
    if (saved) map.centerOn(saved.lat, saved.lon, null), (map.zoom = saved.zoom);
    else map.centerOn(status.map_default_lat, status.map_default_lon, null), (map.zoom = status.map_default_zoom);
    renderStatus();
    if (location.hash === "#display") setDisplayMode(true);
  } catch (err) { toast(`Server unreachable: ${err.message}`, true); }
  setInterval(() => {
    localStorage.setItem("mapView", JSON.stringify({ lat: map.center[1], lon: map.center[0], zoom: map.zoom }));
  }, 5000);
  setInterval(() => {
    scheduleStationList(); map.redraw(); // also drops what "Last heard" has aged off
    if (state.view === "bulletins") renderBulletins();
    renderObjects();
  }, 30000);
  highlightSymbol();
  connectWs();
}
init();
