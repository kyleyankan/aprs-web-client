// Self-contained Web-Mercator canvas map. No network: draws a Maidenhead
// grid, optional offline raster tiles served by the backend at /tiles, and
// APRS stations/objects.
import { symbolGlyph } from "./symbols.js";

const TILE = 256;
const MAX_LAT = 85.05112878;

export function lonLatToWorld(lon, lat, z) {
  const s = TILE * 2 ** z;
  const la = Math.max(-MAX_LAT, Math.min(MAX_LAT, lat));
  const sin = Math.sin((la * Math.PI) / 180);
  return [((lon + 180) / 360) * s, (0.5 - Math.log((1 + sin) / (1 - sin)) / (4 * Math.PI)) * s];
}

export function worldToLonLat(x, y, z) {
  const s = TILE * 2 ** z;
  const lon = (x / s) * 360 - 180;
  const n = Math.PI - (2 * Math.PI * y) / s;
  const lat = (180 / Math.PI) * Math.atan(0.5 * (Math.exp(n) - Math.exp(-n)));
  return [lon, lat];
}

export function maidenhead(lat, lon, chars = 6) {
  let x = lon + 180, y = lat + 90;
  const A = "A".charCodeAt(0), a = "a".charCodeAt(0);
  let out = String.fromCharCode(A + Math.floor(x / 20)) + String.fromCharCode(A + Math.floor(y / 10));
  x %= 20; y %= 10;
  out += Math.floor(x / 2) + "" + Math.floor(y);
  if (chars >= 6) {
    x %= 2; y %= 1;
    out += String.fromCharCode(a + Math.floor(x * 12)) + String.fromCharCode(a + Math.floor(y * 24));
  }
  return out;
}

// Radio links between stations: how often and how recently each carried a packet.
export const LINK_COLORS = { strong: "#1e9e4a", fair: "#d9a400", weak: "#8a8f98" };

const KIND_COLORS = {
  station: "#2b6cb0",
  object: "#c05621",
  item: "#b7791f",
  local: "#2f855a",
  dead: "#718096",
};

export class MapView {
  constructor(canvas, opts) {
    this.canvas = canvas;
    this.ctx = canvas.getContext("2d");
    this.zoom = opts.zoom ?? 4;
    this.center = [opts.lon ?? 0, opts.lat ?? 0];
    this.layer = null; // tile layer id served at /tiles/<layer>/z/x/y, or null for grid only
    this.minTileZoom = opts.minzoom ?? 0;
    this.maxTileZoom = opts.maxzoom ?? 18;
    this.minZoom = 1;
    this.maxZoom = 19;
    this.stations = new Map();
    this.selected = null;
    this.track = [];
    this.tracks = new Map(); // name -> [{lat, lon, ts}] oldest first
    this.clusters = []; // [{x, y, n}] from the last draw
    this.clustered = new Set(); // names currently folded into a cluster
    this.spokes = null; // {me: {lat, lon, call}, pts: [{lat, lon, call, role, km}]}
    this.pickCallback = null;
    this.onSelect = () => {};
    this.onContextMenu = () => {};
    this.onCursor = () => {};
    this.onView = () => {}; // called after each redraw; app debounces it
    this.areas = []; // [{west,south,east,north,highlight}]
    this.coverage = null; // {z, set: Set("x/y")}
    this.route = null; // pinned: [{call, role: source|digi|you, lat, lon, km_from_prev}]
    this.hoverRoute = null; // shown while the pointer is over a station
    this.hovered = null;
    this.onHover = () => {};
    this.tileCache = new Map();
    this.dirty = true;
    this._setupEvents();
    this._resize();
    new ResizeObserver(() => this._resize()).observe(canvas.parentElement);
    const loop = () => {
      if (this.dirty) { this.dirty = false; this._draw(); }
      requestAnimationFrame(loop);
    };
    requestAnimationFrame(loop);
  }

  // ---------------------------------------------------------------- public
  setStations(list) {
    this.stations = new Map(list.map((s) => [s.name, s]));
    this.redraw();
  }
  upsertStation(st) { this.stations.set(st.name, st); this.redraw(); }
  removeStation(name) { this.stations.delete(name); this.redraw(); }
  setFilter(fn) { this.filter = fn; this.redraw(); }
  setSelected(name) { this.selected = name; this.redraw(); }
  setTrack(points) { this.track = points || []; this.redraw(); }
  setTracks(tracks) { this.tracks = tracks || new Map(); this.redraw(); }
  // Links layer: [{a, b, a_lat, a_lon, b_lat, b_lon, health, packets, a_to_b, b_to_a}] or null for off.
  setLinks(links) { this.links = links && links.length ? links : null; this.redraw(); }
  setSpokes(me, pts) { this.spokes = me && pts.length ? { me, pts } : null; this.redraw(); }
  setLayer(layer) {
    this.layer = layer ? layer.id : null;
    this.minTileZoom = layer ? layer.minzoom : 0;
    this.maxTileZoom = layer ? Math.max(layer.minzoom, layer.maxzoom) : 18;
    this.tileCache = new Map();
    this.redraw();
  }
  // Current view as {west, south, east, north}, clamped to valid ranges.
  getBounds() {
    const [w, n] = this.screenToLonLat(0, 0);
    const [e, s] = this.screenToLonLat(this.width || 800, this.height || 600);
    const c = (v, lo, hi) => Math.max(lo, Math.min(hi, v));
    return { west: c(w, -180, 180), south: c(s, -85, 85), east: c(e, -180, 180), north: c(n, -85, 85) };
  }
  redraw() { this.dirty = true; }

  centerOn(lat, lon, zoom) {
    this.center = [lon, lat];
    if (zoom != null) this.zoom = Math.max(this.zoom, zoom);
    this.redraw();
  }

  fitTo(stations) {
    const pts = stations.filter((s) => s.lat != null && s.lon != null);
    if (!pts.length) return;
    if (pts.length === 1) { this.centerOn(pts[0].lat, pts[0].lon, 11); return; }
    let minLat = 90, maxLat = -90, minLon = 180, maxLon = -180;
    for (const s of pts) {
      minLat = Math.min(minLat, s.lat); maxLat = Math.max(maxLat, s.lat);
      minLon = Math.min(minLon, s.lon); maxLon = Math.max(maxLon, s.lon);
    }
    const w = this.width - 180, h = this.height - 100;
    let z = this.maxZoom;
    for (; z > this.minZoom; z -= 0.25) {
      const [x1, y1] = lonLatToWorld(minLon, maxLat, z);
      const [x2, y2] = lonLatToWorld(maxLon, minLat, z);
      if (x2 - x1 <= w && y2 - y1 <= h) break;
    }
    this.zoom = Math.min(z, 14);
    this.center = [(minLon + maxLon) / 2, (minLat + maxLat) / 2];
    this.redraw();
  }

  zoomBy(delta, sx = this.width / 2, sy = this.height / 2) {
    const [lon, lat] = this.screenToLonLat(sx, sy);
    this.zoom = Math.max(this.minZoom, Math.min(this.maxZoom, this.zoom + delta));
    // keep the point under the cursor fixed
    const [wx, wy] = lonLatToWorld(lon, lat, this.zoom);
    const cx = wx - (sx - this.width / 2);
    const cy = wy - (sy - this.height / 2);
    this.center = worldToLonLat(cx, cy, this.zoom);
    this.redraw();
  }

  pick(callback) {
    this.pickCallback = callback;
    this.canvas.style.cursor = callback ? "crosshair" : "";
  }

  screenToLonLat(sx, sy) {
    const [cx, cy] = lonLatToWorld(this.center[0], this.center[1], this.zoom);
    return worldToLonLat(cx + sx - this.width / 2, cy + sy - this.height / 2, this.zoom);
  }

  lonLatToScreen(lon, lat) {
    const [cx, cy] = lonLatToWorld(this.center[0], this.center[1], this.zoom);
    const [x, y] = lonLatToWorld(lon, lat, this.zoom);
    return [x - cx + this.width / 2, y - cy + this.height / 2];
  }

  // ---------------------------------------------------------------- events
  _resize() {
    const r = this.canvas.parentElement.getBoundingClientRect();
    // Hidden tab (display:none) reports 0×0: keep the last real size so the
    // view (and getBounds) stay valid while another tab is open.
    if (r.width < 1 || r.height < 1) return;
    const dpr = window.devicePixelRatio || 1;
    this.width = r.width; this.height = r.height; this.dpr = dpr;
    this.canvas.width = Math.round(r.width * dpr);
    this.canvas.height = Math.round(r.height * dpr);
    this.canvas.style.width = r.width + "px";
    this.canvas.style.height = r.height + "px";
    this.redraw();
  }

  _setupEvents() {
    const c = this.canvas;
    let drag = null;
    const pointers = new Map();
    let pinch = null;

    c.addEventListener("pointerdown", (e) => {
      c.setPointerCapture(e.pointerId);
      pointers.set(e.pointerId, [e.offsetX, e.offsetY]);
      if (pointers.size === 1) {
        drag = { x: e.offsetX, y: e.offsetY, moved: false, center: lonLatToWorld(this.center[0], this.center[1], this.zoom) };
      } else if (pointers.size === 2) {
        const [a, b] = [...pointers.values()];
        pinch = { dist: Math.hypot(a[0] - b[0], a[1] - b[1]), zoom: this.zoom };
        drag = null;
      }
    });
    c.addEventListener("pointermove", (e) => {
      const [lon, lat] = this.screenToLonLat(e.offsetX, e.offsetY);
      this.onCursor(lat, lon);
      if (pointers.size === 0 && e.pointerType !== "touch") this._hover(this._hit(e.offsetX, e.offsetY));
      if (!pointers.has(e.pointerId)) return;
      pointers.set(e.pointerId, [e.offsetX, e.offsetY]);
      if (pinch && pointers.size === 2) {
        const [a, b] = [...pointers.values()];
        const d = Math.hypot(a[0] - b[0], a[1] - b[1]);
        const target = pinch.zoom + Math.log2(d / pinch.dist);
        this.zoomBy(target - this.zoom, (a[0] + b[0]) / 2, (a[1] + b[1]) / 2);
        return;
      }
      if (!drag) return;
      const dx = e.offsetX - drag.x, dy = e.offsetY - drag.y;
      if (Math.abs(dx) + Math.abs(dy) > 3) drag.moved = true;
      if (drag.moved) {
        this.center = worldToLonLat(drag.center[0] - dx, drag.center[1] - dy, this.zoom);
        this.redraw();
      }
    });
    const end = (e) => {
      pointers.delete(e.pointerId);
      if (pointers.size < 2) pinch = null;
      if (drag && !drag.moved && e.type === "pointerup" && e.button === 0) this._click(e.offsetX, e.offsetY);
      drag = null;
    };
    c.addEventListener("pointerup", end);
    c.addEventListener("pointercancel", end);
    c.addEventListener("pointerleave", () => this._hover(null));
    c.addEventListener("wheel", (e) => {
      e.preventDefault();
      const delta = e.deltaMode === 1 ? -e.deltaY / 3 : -e.deltaY / 240;
      this.zoomBy(Math.max(-1, Math.min(1, delta)), e.offsetX, e.offsetY);
    }, { passive: false });
    c.addEventListener("dblclick", (e) => this.zoomBy(1, e.offsetX, e.offsetY));
    c.addEventListener("contextmenu", (e) => {
      e.preventDefault();
      const [lon, lat] = this.screenToLonLat(e.offsetX, e.offsetY);
      this.onContextMenu(lat, lon, e.clientX, e.clientY);
    });
  }

  _click(sx, sy) {
    if (this.pickCallback) {
      const [lon, lat] = this.screenToLonLat(sx, sy);
      const cb = this.pickCallback;
      this.pick(null);
      cb(lat, lon);
      return;
    }
    const cl = this.clusters.find((c) => Math.hypot(c.x - sx, c.y - sy) < 18);
    if (cl) { this.zoomBy(2, cl.x, cl.y); return; } // open a cluster by zooming into it
    const best = this._hit(sx, sy);
    this.onSelect(best ? best.name : null);
  }

  // Station marker under a screen point (16px hit radius), or null.
  _hit(sx, sy) {
    let best = null, bestD = 16;
    for (const st of this._visible()) {
      if (this.clustered.has(st.name)) continue;
      const [x, y] = this.lonLatToScreen(st.lon, st.lat);
      const d = Math.hypot(x - sx, y - sy);
      if (d < bestD) { best = st; bestD = d; }
    }
    return best;
  }

  _hover(st) {
    const name = st ? st.name : null;
    if (!this.pickCallback) this.canvas.style.cursor = name ? "pointer" : "";
    if (name === this.hovered) return;
    this.hovered = name;
    this.onHover(name);
  }

  setHoverRoute(points) {
    this.hoverRoute = points && points.length > 1 ? points : null;
    this.redraw();
  }

  _visible() {
    const out = [];
    for (const st of this.stations.values()) {
      if (st.lat == null || st.lon == null) continue;
      if (this.filter && !this.filter(st)) continue;
      out.push(st);
    }
    return out;
  }

  // ----------------------------------------------------------------- draw
  _theme() {
    const cs = getComputedStyle(document.documentElement);
    return {
      bg: cs.getPropertyValue("--map-bg").trim() || "#e8eef3",
      grid: cs.getPropertyValue("--map-grid").trim() || "rgba(0,0,0,.15)",
      gridLabel: cs.getPropertyValue("--map-grid-label").trim() || "rgba(0,0,0,.35)",
      text: cs.getPropertyValue("--map-text").trim() || "#1a202c",
      halo: cs.getPropertyValue("--map-halo").trim() || "rgba(255,255,255,.85)",
      accent: cs.getPropertyValue("--accent").trim() || "#3182ce",
      // Over darkened tiles the grid, the labels and their outlines use the dark theme's colours,
      // whatever the page's own theme is.
      ...(this._darkNow() ? { grid: "rgba(160, 190, 230, .14)", gridLabel: "rgba(160, 190, 230, .4)",
                              text: "#e6e9ee", halo: "rgba(15, 20, 27, .88)" } : {}),
    };
  }

  _draw() {
    const ctx = this.ctx;
    const t = this._theme();
    ctx.setTransform(this.dpr, 0, 0, this.dpr, 0, 0);
    ctx.fillStyle = t.bg;
    ctx.fillRect(0, 0, this.width, this.height);
    if (this.layer) this._drawTiles();
    this._drawCoverage();
    this._drawGrid(t);
    this._drawAreas(t);
    this._drawShapes(t);
    this._drawLinks(t);
    this._drawTrack(t);
    this._drawStations(t);
    this._drawSpokes(t);
    this._drawRoute(t);
    if (this.width) this.onView();
  }

  // Tile zoom the map is currently drawing from (what offline coverage means).
  tileZoom() {
    return Math.max(this.minTileZoom, Math.min(this.maxTileZoom, Math.round(this.zoom)));
  }

  // One line per pair of stations that reached each other by radio. Colour is the link's health,
  // thickness how many packets it carried; a one-way link has an arrow towards who heard it.
  // With a station selected or hovered, its own links stand out and the rest fade.
  _drawLinks(t) {
    if (!this.links) return;
    const ctx = this.ctx;
    const focus = this.hovered || this.selected;
    const focused = focus ? focus.toUpperCase() : null;
    const hasFocus = focused && this.links.some((l) => l.a === focused || l.b === focused);
    const order = { weak: 0, fair: 1, strong: 2 };
    const list = [...this.links].sort((p, q) => order[p.health] - order[q.health]);
    ctx.lineCap = "round";
    for (const l of list) {
      const [x1, y1] = this.lonLatToScreen(l.a_lon, l.a_lat);
      const [x2, y2] = this.lonLatToScreen(l.b_lon, l.b_lat);
      if (Math.max(x1, x2) < 0 || Math.max(y1, y2) < 0 || Math.min(x1, x2) > this.width || Math.min(y1, y2) > this.height) continue;
      const mine = hasFocus && (l.a === focused || l.b === focused);
      const w = Math.min(5, 1.5 + Math.log2(l.packets + 1) * 0.6) + (mine ? 1 : 0);
      const color = LINK_COLORS[l.health] || LINK_COLORS.weak;
      ctx.globalAlpha = hasFocus ? (mine ? 1 : 0.18) : 0.85;
      ctx.setLineDash([]);
      ctx.lineWidth = w + 2.5; ctx.strokeStyle = t.halo;
      ctx.beginPath(); ctx.moveTo(x1, y1); ctx.lineTo(x2, y2); ctx.stroke();
      ctx.setLineDash(l.health === "weak" ? [5, 6] : []);
      ctx.lineWidth = w; ctx.strokeStyle = color;
      ctx.beginPath(); ctx.moveTo(x1, y1); ctx.lineTo(x2, y2); ctx.stroke();
      ctx.setLineDash([]);
      if (!(l.a_to_b && l.b_to_a) && Math.hypot(x2 - x1, y2 - y1) > 60) {
        // Heard one way only: an arrowhead part-way along, pointing at the station that heard.
        const [fx, fy, tx, ty] = l.a_to_b ? [x1, y1, x2, y2] : [x2, y2, x1, y1];
        const ang = Math.atan2(ty - fy, tx - fx), mx = fx + (tx - fx) * 0.6, my = fy + (ty - fy) * 0.6, r = 5 + w;
        ctx.fillStyle = color;
        ctx.beginPath();
        ctx.moveTo(mx + Math.cos(ang) * r, my + Math.sin(ang) * r);
        ctx.lineTo(mx + Math.cos(ang + 2.5) * r, my + Math.sin(ang + 2.5) * r);
        ctx.lineTo(mx + Math.cos(ang - 2.5) * r, my + Math.sin(ang - 2.5) * r);
        ctx.closePath(); ctx.fill();
      }
    }
    ctx.globalAlpha = 1;
  }

  // "Who hears me": lines from this station to each relay that passed its packets on.
  _drawSpokes(t) {
    if (!this.spokes) return;
    const ctx = this.ctx, { me, pts } = this.spokes;
    const [mx, my] = this.lonLatToScreen(me.lon, me.lat);
    ctx.save();
    for (const p of pts) {
      const [x, y] = this.lonLatToScreen(p.lon, p.lat);
      for (const [w, c] of [[5, t.halo], [2.5, p.role === "igate" ? KIND_COLORS.object : t.accent]]) {
        ctx.lineWidth = w; ctx.strokeStyle = c; ctx.lineCap = "round";
        ctx.beginPath(); ctx.moveTo(mx, my); ctx.lineTo(x, y); ctx.stroke();
      }
      const label = `${p.role === "igate" ? "🌐" : "⇄"} ${p.call}${p.km != null ? ` · ${p.km} km` : ""} · ${p.packets}×`;
      ctx.font = "700 12px system-ui, sans-serif"; ctx.textAlign = "left"; ctx.textBaseline = "middle";
      ctx.lineWidth = 3; ctx.strokeStyle = t.halo; ctx.strokeText(label, x + 14, y - 14);
      ctx.fillStyle = t.text; ctx.fillText(label, x + 14, y - 14);
    }
    ctx.beginPath(); ctx.arc(mx, my, 9, 0, Math.PI * 2); ctx.fillStyle = t.halo; ctx.fill();
    ctx.lineWidth = 3; ctx.strokeStyle = t.accent; ctx.stroke();
    ctx.restore();
  }

  setRoute(points) { this.route = points && points.length ? points : null; this.redraw(); }

  _drawRoute(t) {
    if (this.hoverRoute && this.hoverRoute !== this.route) this._drawTrace(t, this.hoverRoute, true);
    if (this.route) this._drawTrace(t, this.route, false);
  }

  // hover = lighter dashed trace; otherwise the solid pinned route.
  _drawTrace(t, pts, hover) {
    const ctx = this.ctx;
    const xy = pts.map((p) => this.lonLatToScreen(p.lon, p.lat));
    ctx.save();
    if (hover) ctx.globalAlpha = 0.9;
    // Segments with a halo so they read on any basemap, plus mid-arrows for direction.
    for (const [w, c] of [[hover ? 5 : 6, t.halo], [hover ? 2.5 : 3, t.accent]]) {
      ctx.lineWidth = w; ctx.strokeStyle = c; ctx.lineJoin = "round"; ctx.lineCap = "round";
      ctx.setLineDash(hover && c === t.accent ? [8, 6] : []);
      ctx.beginPath();
      xy.forEach(([x, y], i) => (i ? ctx.lineTo(x, y) : ctx.moveTo(x, y)));
      ctx.stroke();
    }
    ctx.setLineDash([]);
    ctx.fillStyle = t.accent;
    for (let i = 1; i < xy.length; i++) {
      const [x1, y1] = xy[i - 1], [x2, y2] = xy[i];
      const len = Math.hypot(x2 - x1, y2 - y1);
      if (len < 30) continue;
      const a = Math.atan2(y2 - y1, x2 - x1), mx = (x1 + x2) / 2, my = (y1 + y2) / 2;
      ctx.beginPath();
      ctx.moveTo(mx + Math.cos(a) * 8, my + Math.sin(a) * 8);
      ctx.lineTo(mx + Math.cos(a + 2.5) * 8, my + Math.sin(a + 2.5) * 8);
      ctx.lineTo(mx + Math.cos(a - 2.5) * 8, my + Math.sin(a - 2.5) * 8);
      ctx.closePath(); ctx.fill();
      if (pts[i].km_from_prev != null) {
        const label = `${pts[i].km_from_prev} km`;
        ctx.font = "600 11px system-ui, sans-serif"; ctx.textAlign = "center"; ctx.textBaseline = "bottom";
        ctx.lineWidth = 3; ctx.strokeStyle = t.halo; ctx.strokeText(label, mx, my - 8);
        ctx.fillStyle = t.text; ctx.fillText(label, mx, my - 8); ctx.fillStyle = t.accent;
      }
    }
    pts.forEach((p, i) => {
      const [x, y] = xy[i];
      ctx.beginPath(); ctx.arc(x, y, p.role === "digi" ? 7 : 9, 0, Math.PI * 2);
      ctx.fillStyle = p.role === "you" ? t.halo : t.accent; ctx.fill();
      ctx.lineWidth = 3; ctx.strokeStyle = t.accent; ctx.stroke();
      const tag = p.role === "digi" ? `⇄ ${p.call}` : p.role === "you" ? `📻 ${p.call} (you)` : p.call;
      ctx.font = "700 12px system-ui, sans-serif"; ctx.textAlign = "left"; ctx.textBaseline = "middle";
      ctx.lineWidth = 3; ctx.strokeStyle = t.halo; ctx.strokeText(tag, x + 13, y + (p.role === "you" ? 14 : -12));
      ctx.fillStyle = t.text; ctx.fillText(tag, x + 13, y + (p.role === "you" ? 14 : -12));
    });
    ctx.restore();
  }

  setShowShapes(on) { this.showShapes = on; this.redraw(); }

  // Dark map: draw the saved tiles with their lightness flipped (white paper becomes dark, dark
  // lines become light) while each colour keeps its hue, so water stays blue and woods green.
  setDarkTiles(on) { this.darkTiles = !!on; this.redraw(); }
  // Photographs are dark already and look wrong flipped.
  _darkNow() { return this.darkTiles && this.layer && !/imagery/i.test(this.layer); }

  // The tile to draw: the image itself, or its darkened copy (made once per tile and kept).
  _shade(img) {
    if (!this._darkNow()) return img;
    if (img._dark !== undefined) return img._dark || img;
    img._dark = null; // null = could not be made; draw the original
    try {
      const c = document.createElement("canvas");
      c.width = img.naturalWidth; c.height = img.naturalHeight;
      const g = c.getContext("2d", { willReadFrequently: true });
      g.drawImage(img, 0, 0);
      const px = g.getImageData(0, 0, c.width, c.height), d = px.data;
      for (let i = 0; i < d.length; i += 4) {
        const r = d[i], gr = d[i + 1], b = d[i + 2];
        const flip = 255 - Math.max(r, gr, b) - Math.min(r, gr, b); // new lightness, same hue
        const grey = (r + gr + b) / 3 + flip;
        // Mute the colours a little, keep them off pure black, and tint towards the app's dark blue.
        d[i] = 20 + (grey + (r + flip - grey) * 0.75) * 0.80;
        d[i + 1] = 25 + (grey + (gr + flip - grey) * 0.75) * 0.80;
        d[i + 2] = 33 + (grey + (b + flip - grey) * 0.75) * 0.80;
      }
      g.putImageData(px, 0, 0);
      img._dark = c;
    } catch { /* a tile the browser will not let us read: leave it as it is */ }
    return img._dark || img;
  }

  // Area objects and multiline polygons/lines that stations and objects carry.
  _drawShapes(t) {
    if (this.showShapes === false) return;
    const ctx = this.ctx;
    const vis = this._visible().filter((st) => st.area && st.area.points && st.area.points.length > 1);
    if (!vis.length) return;
    const isStrong = (st) => st.name === this.selected || st.name === this.hovered;
    vis.sort((a, b) => isStrong(a) - isStrong(b));
    ctx.lineJoin = "round"; ctx.lineCap = "round";
    for (const st of vis) {
      const a = st.area, strong = isStrong(st);
      if (a.rings) {
        // Storm wind radii: widest first so the inner rings sit on top.
        for (const r of [...a.rings].sort((p, q) => q.nm - p.nm)) {
          const pts = r.points.map(([lat, lon]) => this.lonLatToScreen(lon, lat));
          const ring = () => { ctx.beginPath(); pts.forEach(([x, y], i) => (i ? ctx.lineTo(x, y) : ctx.moveTo(x, y))); ctx.closePath(); };
          const color = st.alive ? r.color : KIND_COLORS.dead;
          ring(); ctx.globalAlpha = strong ? 0.2 : 0.12; ctx.fillStyle = color; ctx.fill();
          ctx.globalAlpha = 0.8; ctx.lineWidth = strong ? 5 : 4; ctx.strokeStyle = t.halo; ring(); ctx.stroke();
          ctx.globalAlpha = 1; ctx.lineWidth = strong ? 3 : 2; ctx.strokeStyle = color; ring(); ctx.stroke();
        }
        continue;
      }
      const xy = a.points.map(([lat, lon]) => this.lonLatToScreen(lon, lat));
      const xs = xy.map((p) => p[0]), ys = xy.map((p) => p[1]);
      if (Math.max(...xs) < 0 || Math.max(...ys) < 0 || Math.min(...xs) > this.width || Math.min(...ys) > this.height) continue;
      const color = st.alive ? a.color : KIND_COLORS.dead;
      const closed = a.kind === "polygon";
      const trace = () => {
        ctx.beginPath();
        xy.forEach(([x, y], i) => (i ? ctx.lineTo(x, y) : ctx.moveTo(x, y)));
        if (closed) ctx.closePath();
      };
      if (closed) {
        trace();
        ctx.globalAlpha = (a.filled ? 0.3 : 0.1) + (strong ? 0.1 : 0);
        ctx.fillStyle = color; ctx.fill();
      }
      ctx.globalAlpha = 0.8; ctx.setLineDash([]);
      ctx.lineWidth = strong ? 6 : 4.5; ctx.strokeStyle = t.halo; trace(); ctx.stroke();
      ctx.globalAlpha = 1;
      ctx.setLineDash(!st.alive ? [3, 6] : a.style === "dashed" ? [9, 6] : a.style === "double" ? [12, 5, 3, 5] : []);
      ctx.lineWidth = strong ? 3.5 : 2.5; ctx.strokeStyle = color; trace(); ctx.stroke();
      ctx.setLineDash([]);
    }
    ctx.globalAlpha = 1;
  }

  setAreas(areas) { this.areas = areas || []; this.redraw(); }
  setCoverage(cov) { this.coverage = cov; this.redraw(); }

  fitBounds(b) {
    const w = (this.width || 800) - 80, h = (this.height || 600) - 80;
    let z = this.maxZoom;
    for (; z > this.minZoom; z -= 0.25) {
      const [x1, y1] = lonLatToWorld(b.west, b.north, z);
      const [x2, y2] = lonLatToWorld(b.east, b.south, z);
      if (x2 - x1 <= w && y2 - y1 <= h) break;
    }
    this.zoom = z;
    this.center = [(b.west + b.east) / 2, (b.south + b.north) / 2];
    this.redraw();
  }

  _drawCoverage() {
    const cov = this.coverage;
    if (!cov) return;
    const ctx = this.ctx;
    const n = 2 ** cov.z;
    const [cx, cy] = lonLatToWorld(this.center[0], this.center[1], this.zoom);
    const scale = 2 ** (this.zoom - cov.z);
    const size = TILE * scale;
    const ox = cx - this.width / 2, oy = cy - this.height / 2;
    const tx0 = Math.max(0, Math.floor(ox / size)), ty0 = Math.max(0, Math.floor(oy / size));
    const tx1 = Math.min(n - 1, Math.floor((ox + this.width) / size));
    const ty1 = Math.min(n - 1, Math.floor((oy + this.height) / size));
    if ((tx1 - tx0 + 1) * (ty1 - ty0 + 1) > 20000) return;
    for (let ty = ty0; ty <= ty1; ty++) {
      for (let tx = tx0; tx <= tx1; tx++) {
        const saved = cov.set.has(`${tx}/${ty}`);
        const sx = tx * size - ox, sy = ty * size - oy;
        // Saved: green tint. Not saved: grey hatch so gaps stand out.
        ctx.fillStyle = saved ? "rgba(47,133,90,.22)" : "rgba(120,120,120,.28)";
        ctx.fillRect(sx, sy, size, size);
        if (saved) {
          ctx.strokeStyle = "rgba(47,133,90,.6)";
          ctx.lineWidth = 1;
          ctx.strokeRect(sx + 0.5, sy + 0.5, size - 1, size - 1);
        }
      }
    }
  }

  _drawAreas(t) {
    if (!this.areas.length) return;
    const ctx = this.ctx;
    for (const a of this.areas) {
      const [x1, y1] = this.lonLatToScreen(a.west, a.north);
      const [x2, y2] = this.lonLatToScreen(a.east, a.south);
      ctx.setLineDash(a.highlight ? [] : [8, 5]);
      ctx.lineWidth = a.highlight ? 3 : 2;
      ctx.strokeStyle = a.highlight ? t.accent : "rgba(47,133,90,.9)";
      ctx.strokeRect(x1, y1, x2 - x1, y2 - y1);
      if (a.label && x2 - x1 > 60) {
        ctx.font = "600 11px system-ui, sans-serif";
        ctx.textAlign = "left"; ctx.textBaseline = "top";
        ctx.lineWidth = 3; ctx.strokeStyle = t.halo; ctx.setLineDash([]);
        ctx.strokeText(a.label, x1 + 4, y1 + 4);
        ctx.fillStyle = a.highlight ? t.accent : "rgb(47,133,90)";
        ctx.fillText(a.label, x1 + 4, y1 + 4);
      }
    }
    ctx.setLineDash([]);
  }

  _drawTiles() {
    const ctx = this.ctx;
    const tz = Math.max(this.minTileZoom, Math.min(this.maxTileZoom, Math.round(this.zoom)));
    const scale = 2 ** (this.zoom - tz);
    const [cx, cy] = lonLatToWorld(this.center[0], this.center[1], tz);
    const size = TILE * scale;
    const x0 = cx - this.width / 2 / scale, y0 = cy - this.height / 2 / scale;
    const n = 2 ** tz;
    const tx0 = Math.floor(x0 / TILE), ty0 = Math.max(0, Math.floor(y0 / TILE));
    const tx1 = Math.floor((x0 + this.width / scale) / TILE);
    const ty1 = Math.min(n - 1, Math.floor((y0 + this.height / scale) / TILE));
    for (let ty = ty0; ty <= ty1; ty++) {
      for (let tx = tx0; tx <= tx1; tx++) {
        const sx = (tx * TILE - x0) * scale, sy = (ty * TILE - y0) * scale;
        const wx = ((tx % n) + n) % n;
        if (!this._drawTile(tz, wx, ty, sx, sy, size)) {
          // Fall back to a scaled-up ancestor while the tile loads (or if missing).
          for (let up = 1; up <= 4 && tz - up >= this.minTileZoom; up++) {
            const pz = tz - up, f = 2 ** up;
            const px = Math.floor(wx / f), py = Math.floor(ty / f);
            const img = this._tile(pz, px, py, false);
            if (img) {
              const sub = TILE / f;
              ctx.drawImage(this._shade(img), (wx % f) * sub, (ty % f) * sub, sub, sub, sx, sy, size, size);
              break;
            }
          }
        }
      }
    }
  }

  _drawTile(z, x, y, sx, sy, size) {
    const img = this._tile(z, x, y, true);
    if (!img) return false;
    this.ctx.drawImage(this._shade(img), sx, sy, size + 0.5, size + 0.5);
    return true;
  }

  _tile(z, x, y, load) {
    const key = `${z}/${x}/${y}`;
    const entry = this.tileCache.get(key);
    if (entry) return entry.ok ? entry.img : null;
    if (!load) return null;
    const img = new Image();
    const rec = { img, ok: false };
    this.tileCache.set(key, rec);
    img.onload = () => { rec.ok = true; this.redraw(); };
    img.onerror = () => { rec.ok = false; };
    img.src = `/tiles/${this.layer}/${key}`;
    if (this.tileCache.size > 1500) {
      const first = this.tileCache.keys().next().value;
      this.tileCache.delete(first);
    }
    return null;
  }

  _drawGrid(t) {
    const ctx = this.ctx;
    // Pick the Maidenhead level that gives a readable cell size.
    const levels = [
      { dlon: 20, dlat: 10, label: (lon, lat) => maidenhead(lat, lon, 2).slice(0, 2) },
      { dlon: 2, dlat: 1, label: (lon, lat) => maidenhead(lat, lon, 4) },
      { dlon: 1 / 12, dlat: 1 / 24, label: (lon, lat) => maidenhead(lat, lon, 6) },
    ];
    const pxPerDeg = (TILE * 2 ** this.zoom) / 360;
    let level = levels[0];
    for (const l of levels) if (l.dlon * pxPerDeg >= 90) level = l;
    const [lonA, latA] = this.screenToLonLat(0, 0);
    const [lonB, latB] = this.screenToLonLat(this.width, this.height);
    const lon0 = Math.max(-180, Math.floor((lonA + 180) / level.dlon) * level.dlon - 180);
    const lat0 = Math.max(-90, Math.floor((latB + 90) / level.dlat) * level.dlat - 90);
    ctx.strokeStyle = t.grid;
    ctx.lineWidth = 1;
    ctx.beginPath();
    for (let lon = lon0; lon <= Math.min(180, lonB + level.dlon); lon += level.dlon) {
      const [x] = this.lonLatToScreen(lon, 0);
      ctx.moveTo(Math.round(x) + 0.5, 0); ctx.lineTo(Math.round(x) + 0.5, this.height);
    }
    for (let lat = lat0; lat <= Math.min(90, latA + level.dlat); lat += level.dlat) {
      const [, y] = this.lonLatToScreen(0, Math.min(lat, MAX_LAT));
      ctx.moveTo(0, Math.round(y) + 0.5); ctx.lineTo(this.width, Math.round(y) + 0.5);
    }
    ctx.stroke();
    // Labels
    ctx.fillStyle = t.gridLabel;
    ctx.font = "600 12px system-ui, sans-serif";
    ctx.textAlign = "center";
    ctx.textBaseline = "middle";
    let count = 0;
    for (let lon = lon0; lon < Math.min(180, lonB + level.dlon) && count < 400; lon += level.dlon) {
      for (let lat = lat0; lat < Math.min(90, latA + level.dlat) && count < 400; lat += level.dlat) {
        const [x, y] = this.lonLatToScreen(lon + level.dlon / 2, lat + level.dlat / 2);
        if (x < -40 || y < -20 || x > this.width + 40 || y > this.height + 20) continue;
        ctx.fillText(level.label(lon + level.dlon / 2, lat + level.dlat / 2), x, y);
        count++;
      }
    }
    // Equator / prime meridian emphasis to orient yourself without a basemap
    ctx.strokeStyle = t.gridLabel;
    ctx.setLineDash([6, 6]);
    ctx.beginPath();
    const [, ey] = this.lonLatToScreen(0, 0);
    const [px] = this.lonLatToScreen(0, 0);
    ctx.moveTo(0, ey); ctx.lineTo(this.width, ey);
    ctx.moveTo(px, 0); ctx.lineTo(px, this.height);
    ctx.stroke();
    ctx.setLineDash([]);
  }

  // Where each visible station or object has been. The selected (or hovered)
  // one is drawn heavier, with a dot per reported position.
  _drawTrack(t) {
    if (!this.tracks.size) return;
    const ctx = this.ctx;
    const draw = (st, strong) => {
      const pts = this.tracks.get(st.name);
      if (!pts || pts.length < 2) return;
      const color = !st.alive ? KIND_COLORS.dead : st.local ? KIND_COLORS.local : KIND_COLORS[st.kind] || KIND_COLORS.station;
      const xy = pts.map((p) => this.lonLatToScreen(p.lon, p.lat));
      // Skip tracks that are entirely off screen.
      if (!xy.some(([x, y]) => x > -50 && y > -50 && x < this.width + 50 && y < this.height + 50)) return;
      ctx.lineJoin = "round"; ctx.lineCap = "round";
      for (const [w, c, a] of [[strong ? 6 : 4, t.halo, strong ? 0.9 : 0.6], [strong ? 3 : 2, color, strong ? 1 : 0.75]]) {
        ctx.globalAlpha = a; ctx.lineWidth = w; ctx.strokeStyle = c;
        ctx.beginPath();
        xy.forEach(([x, y], i) => (i ? ctx.lineTo(x, y) : ctx.moveTo(x, y)));
        ctx.stroke();
      }
      ctx.globalAlpha = 1;
      if (strong) {
        ctx.fillStyle = color; ctx.strokeStyle = t.halo; ctx.lineWidth = 1.5;
        for (const [x, y] of xy.slice(0, -1)) {
          ctx.beginPath(); ctx.arc(x, y, 3, 0, Math.PI * 2); ctx.fill(); ctx.stroke();
        }
      }
    };
    const vis = this._visible();
    const isStrong = (st) => st.name === this.selected || st.name === this.hovered;
    for (const st of vis) if (!isStrong(st) && !this.clustered.has(st.name)) draw(st, false);
    for (const st of vis) if (isStrong(st)) draw(st, true);
  }

  _drawStations(t) {
    const ctx = this.ctx;
    const vis = this._visible();
    const showLabels = vis.length < 400 || this.zoom > 9;
    const drawn = [];
    // Selected last so it's on top.
    vis.sort((a, b) => (a.name === this.selected) - (b.name === this.selected));
    // When zoomed out and crowded, fold markers that would overlap into a
    // count bubble (click it to zoom in). Your own and the selected one stay.
    this.clusters = [];
    this.clustered = new Set();
    if (this.zoom < 12 && vis.length > 25) {
      // Greedy grouping: each marker joins the first group whose centre is
      // within 40px, so one crowded spot becomes one bubble.
      const groups = [];
      for (const st of vis) {
        if (st.name === this.selected || st.name === this.hovered || st.local) continue;
        const [x, y] = this.lonLatToScreen(st.lon, st.lat);
        if (x < -50 || y < -50 || x > this.width + 50 || y > this.height + 50) continue;
        const g = groups.find((c) => Math.hypot(c.x - x, c.y - y) < 40);
        if (g) {
          g.x = (g.x * g.members.length + x) / (g.members.length + 1);
          g.y = (g.y * g.members.length + y) / (g.members.length + 1);
          g.members.push(st.name);
        } else groups.push({ x, y, members: [st.name] });
      }
      for (const g of groups) {
        if (g.members.length < 4) continue;
        this.clusters.push({ x: g.x, y: g.y, n: g.members.length });
        g.members.forEach((n) => this.clustered.add(n));
      }
    }
    for (const c of this.clusters) {
      const r = 13 + Math.min(8, Math.log2(c.n) * 2);
      ctx.beginPath(); ctx.arc(c.x, c.y, r, 0, Math.PI * 2);
      ctx.fillStyle = t.halo; ctx.fill();
      ctx.lineWidth = 2; ctx.strokeStyle = KIND_COLORS.station; ctx.stroke();
      ctx.fillStyle = t.text; ctx.font = "700 12px system-ui, sans-serif";
      ctx.textAlign = "center"; ctx.textBaseline = "middle";
      ctx.fillText(String(c.n), c.x, c.y + 0.5);
    }
    for (const st of vis) {
      if (this.clustered.has(st.name)) continue;
      const [x, y] = this.lonLatToScreen(st.lon, st.lat);
      if (x < -50 || y < -50 || x > this.width + 50 || y > this.height + 50) continue;
      const color = !st.alive ? KIND_COLORS.dead : st.local ? KIND_COLORS.local : KIND_COLORS[st.kind] || KIND_COLORS.station;
      // Heading vector for moving stations
      if (st.course && st.speed_knots && st.speed_knots > 1) {
        const r = ((st.course - 90) * Math.PI) / 180;
        const len = 14 + Math.min(30, st.speed_knots / 2);
        ctx.strokeStyle = color; ctx.lineWidth = 2;
        ctx.beginPath(); ctx.moveTo(x, y); ctx.lineTo(x + Math.cos(r) * len, y + Math.sin(r) * len); ctx.stroke();
      }
      if (st.name === this.selected) {
        ctx.strokeStyle = t.accent; ctx.lineWidth = 3;
        ctx.beginPath(); ctx.arc(x, y, 15, 0, Math.PI * 2); ctx.stroke();
      }
      const glyph = symbolGlyph(st.symbol_table, st.symbol_code);
      ctx.fillStyle = t.halo;
      ctx.beginPath(); ctx.arc(x, y, 11, 0, Math.PI * 2); ctx.fill();
      ctx.strokeStyle = color; ctx.lineWidth = 2; ctx.stroke();
      ctx.textAlign = "center"; ctx.textBaseline = "middle";
      if (glyph) {
        ctx.font = "14px 'Apple Color Emoji','Segoe UI Emoji','Noto Color Emoji',sans-serif";
        ctx.fillStyle = t.text;
        ctx.fillText(glyph, x, y + 1);
      } else {
        ctx.fillStyle = color;
        ctx.beginPath(); ctx.arc(x, y, 8, 0, Math.PI * 2); ctx.fill();
        ctx.fillStyle = "#fff";
        ctx.font = "bold 11px ui-monospace, monospace";
        ctx.fillText(st.symbol_code, x, y + 0.5);
      }
      // Overlay character for alternate-table symbols
      if (st.symbol_table !== "/" && st.symbol_table !== "\\") {
        ctx.font = "bold 9px ui-monospace, monospace";
        ctx.fillStyle = color;
        ctx.fillText(st.symbol_table, x + 9, y + 9);
      }
      if (showLabels) {
        const label = st.name;
        ctx.font = "600 12px system-ui, sans-serif";
        const w = ctx.measureText(label).width;
        const lx = x + 15, ly = y;
        const box = [lx - 2, ly - 8, lx + w + 2, ly + 8];
        if (st.name === this.selected || !drawn.some((b) => box[0] < b[2] && box[2] > b[0] && box[1] < b[3] && box[3] > b[1])) {
          drawn.push(box);
          ctx.textAlign = "left";
          ctx.lineWidth = 3; ctx.strokeStyle = t.halo;
          ctx.strokeText(label, lx, ly);
          ctx.fillStyle = !st.alive ? KIND_COLORS.dead : t.text;
          ctx.fillText(label, lx, ly);
        }
      }
    }
  }
}
