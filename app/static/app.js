/* nook — renders live state from /api/events into cozy cards.
 *
 * Adding a tile: add a collector on the server, a <div data-card="x"> in
 * index.html, and an entry in CARDS below: { deps: [keys], render(S) -> html }.
 */
"use strict";

const S = {};                       // key -> {ok, d, err, t}
const D = k => (S[k] ? S[k].d : null);
let range = localGet("nook.range") || "d1";

// ------------------------------------------------------------ utilities
function localGet(k) { try { return localStorage.getItem(k); } catch { return null; } }
function localSet(k, v) { try { localStorage.setItem(k, v); } catch {} }
const esc = s => String(s ?? "").replace(/[&<>"']/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const clamp = (x, a, b) => Math.max(a, Math.min(b, x));
const pct = x => (x == null ? "–" : `${Math.round(x)}<small>%</small>`);

function bytes(n, d = 1) {
  if (n == null || isNaN(n)) return "–";
  const u = ["B", "KB", "MB", "GB", "TB", "PB"];
  let i = 0;
  while (Math.abs(n) >= 1000 && i < u.length - 1) { n /= 1000; i++; }
  return `${n >= 100 || i === 0 ? Math.round(n) : n.toFixed(d)} ${u[i]}`;
}
function ibytes(n) {   // binary units, for RAM
  if (n == null) return "–";
  const u = ["B", "KiB", "MiB", "GiB", "TiB"];
  let i = 0;
  while (n >= 1024 && i < u.length - 1) { n /= 1024; i++; }
  return `${n >= 100 || i === 0 ? Math.round(n) : n.toFixed(1)} ${u[i]}`;
}
const rate = n => (n == null ? "–" : bytes(n) + "/s");

function dur(sec) {
  if (sec == null) return "–";
  sec = Math.max(0, Math.round(sec));
  const d = Math.floor(sec / 86400), h = Math.floor(sec % 86400 / 3600), m = Math.floor(sec % 3600 / 60);
  if (d) return `${d}d ${h}h`;
  if (h) return `${h}h ${m}m`;
  if (m) return `${m}m`;
  return `${sec}s`;
}
const CLOCK_FMT = new Intl.DateTimeFormat([], { hour: "numeric", minute: "2-digit" });   // made once: toLocale*() builds a formatter per call
const clockTime = t => CLOCK_FMT.format(t);
function dayLabel(t) {
  const now = new Date(), a = new Date(now.getFullYear(), now.getMonth(), now.getDate());
  const b = new Date(t.getFullYear(), t.getMonth(), t.getDate());
  const diff = Math.round((b - a) / 86400000);
  if (diff === 0) return "today";
  if (diff === 1) return "tomorrow";
  if (diff === -1) return "yesterday";
  if (diff > 1 && diff < 7) return t.toLocaleDateString([], { weekday: "long" });
  return t.toLocaleDateString([], { weekday: "short", month: "short", day: "numeric" });
}
// full local date + time for tooltips: "Tue, Mar 3, 2026, 2:15 PM"
const FULL_FMT = new Intl.DateTimeFormat([], { weekday: "short", month: "short", day: "numeric", year: "numeric", hour: "numeric", minute: "2-digit" });
const fullTime = t => { const d = t instanceof Date ? t : new Date(t > 1e12 ? t : t * 1000);
  return isNaN(d) ? "" : FULL_FMT.format(d); };
function ago(ts) { return ts ? dur(Date.now() / 1000 - ts) : "–"; }
function uptimeText(s) {   // Glances "23 days, 1:04:19"
  if (!s) return "–";
  const m = /(?:(\d+) days?, )?(\d+):(\d+)/.exec(s);
  if (!m) return s;
  const d = +(m[1] || 0), h = +m[2];
  return d >= 2 ? `${d}d` : d ? `${d}d ${h}h` : `${h}h ${+m[3]}m`;
}
const loadColor = v => (v >= 85 ? "var(--coral)" : v >= 60 ? "var(--peach)" : v >= 35 ? "var(--butter)" : "var(--mint)");
const tempColor = (v, crit = 100) => (v >= crit - 12 ? "var(--coral)" : v >= 70 ? "var(--peach)" : v >= 55 ? "var(--butter)" : "var(--sky)");
const GO = '<svg viewBox="0 0 24 24"><path d="M8 16L16 8M10 8h6v6"/></svg>';
// http(s) links open a new tab; app links (babybuddy://) open in place so no blank tab is left.
const tgt = href => /^https?:/i.test(href) ? ' target="_blank" rel="noopener"' : "";
// Links the page draws: http(s), same-page (#x) and same-site (/x) only, plus the Baby Buddy app's
// babybuddy:// links; anything else (javascript:, data:, …) is drawn as plain text.
const webHref = h => (typeof h === "string" && /^https?:\/\/[^\s]/i.test(h) ? h : "");
const safeHref = h => (typeof h === "string" && (webHref(h) || /^(#|\/(?!\/)|babybuddy:\/\/)/i.test(h)) ? h : "");
const A = (href, cls, inner, extra = "") => (href = safeHref(href))
  ? `<a class="${cls} lnk" href="${esc(href)}"${tgt(href)}${extra}>${inner}</a>`
  : `<div class="${cls}"${extra}>${inner}</div>`;
const link = (href, inner) => (href = safeHref(href)) ? `<a class="lnk" href="${esc(href)}" target="_blank" rel="noopener">${inner}</a>` : inner;
const go = href => ((href = safeHref(href)) ? `<a class="go" href="${esc(href)}"${tgt(href)} title="open">${GO}</a>` : "");

// ------------------------------------------------------------ sparkline
function smooth(vals, n) {   // average down to n points so long histories don't jitter
  if (!vals || vals.length <= n) return vals;
  const out = [], size = vals.length / n;
  for (let i = 0; i < n; i++) {
    const seg = vals.slice(Math.floor(i * size), Math.floor((i + 1) * size)).filter(x => x != null);
    out.push(seg.length ? seg.reduce((a, b) => a + b, 0) / seg.length : null);
  }
  return out;
}

function curve(vals, hi, min, w, h) {           // gentle Catmull-Rom -> Bezier path
  const n = vals.length, step = w / (n - 1);
  const pts = vals.map((x, i) => [i * step, h - 3 - clamp(((x ?? 0) - min) / (hi - min || 1), 0, 1) * (h - 6)]);
  let d = `M${pts[0][0].toFixed(1)},${pts[0][1].toFixed(1)}`;
  for (let i = 1; i < pts.length; i++) {
    const p0 = pts[i - 2] || pts[i - 1], p1 = pts[i - 1], p2 = pts[i], p3 = pts[i + 1] || p2;
    const c1 = [p1[0] + (p2[0] - p0[0]) / 6, p1[1] + (p2[1] - p0[1]) / 6];
    const c2 = [p2[0] - (p3[0] - p1[0]) / 6, p2[1] - (p3[1] - p1[1]) / 6];
    d += ` C${c1[0].toFixed(1)},${c1[1].toFixed(1)} ${c2[0].toFixed(1)},${c2[1].toFixed(1)} ${p2[0].toFixed(1)},${p2[1].toFixed(1)}`;
  }
  return { d, last: pts[pts.length - 1] };
}

/* chart(series, opts): one or more lines sharing an axis, hoverable.
 *   series: [{v: [...], color: "mint", label: "down", dash, dot}]
 *   opts:   {t: [unix times], fmt: "pct"|"rate"|"deg", max, min, h, points}
 * The smoothed values + times ride along in data-* so the tooltip can read them. */
function chart(series, { t = null, fmt = "pct", max = null, min = 0, h = 46, points = 48 } = {}) {
  const w = 200;
  const S = series.map(x => ({ ...x, v: smooth(x.v || [], points) }));
  const all = S.flatMap(x => x.v.filter(y => y != null));
  if (all.length < 2) return `<div class="sparkwrap" style="height:${h}px"></div>`;
  const hi = max ?? (Math.max(...all) * 1.18 || 1);
  const n = S[0].v.length;
  const T = t && t.length ? smooth(t, points).map(Math.round) : null;
  let dots = "";
  for (const x of S) {
    if (x.v.length < 2 || x.dot === false) continue;
    const { last } = curve(x.v, hi, min, w, h);
    dots += `<i class="sparkdot" style="left:100%;top:${(last[1] / h * 100).toFixed(1)}%;--c:var(--${x.color})"></i>`;
  }
  const data = esc(JSON.stringify({ s: S.map(x => ({ c: x.color, l: x.label || "", v: x.v.map(y => y == null ? null : +y.toFixed(1)) })), t: T, f: fmt, n }));
  // the filled area sits in its own <div> so "breathe" animates a plain HTML box (Safari composites
  // that; it repaints for animations on paths inside an svg, and doesn't composite <svg> itself)
  let first = true;
  const box = (cls, inner) => { const o = `<svg class="spark ${cls}${first ? "" : " over"}" viewBox="0 0 ${w} ${h}" preserveAspectRatio="none">${inner}</svg>`; first = false; return o; };
  const areaBox = (cls, inner) => { const o = `<div class="spark-aw${first ? "" : " over"}"><svg class="spark ${cls}" viewBox="0 0 ${w} ${h}" preserveAspectRatio="none">${inner}</svg></div>`; first = false; return o; };
  return `<div class="sparkwrap hov" style="height:${h}px" data-chart="${data}">` +
    S.map(x => {
      if (x.v.length < 2) return box(x.color, "");
      const { d } = curve(x.v, hi, min, w, h);
      return (x.dash || x.area === false ? "" : areaBox(x.color, `<path class="a" d="${d} L${w},${h} L0,${h} Z"/>`)) +
        box(x.color, `<path class="l${x.dash ? " dash" : ""}" d="${d}"/>`);
    }).join("") + dots + `</div>`;
}
const spark = (vals, color, o = {}) => chart([{ v: vals, color, dash: o.dash, dot: o.dot }], o);

function bar(p, color, thin, tip) {
  return `<div class="bar${thin ? " thin" : ""}"${tip ? ` title="${esc(tip)}"` : ""}><i style="width:${clamp(p || 0, 0, 100).toFixed(1)}%;${color ? `background:${color};--acc:${color}` : ""}"></i></div>`;
}

const GAUGE_TIPS = { video: "video engine — hardware decode/encode (busy while Jellyfin transcodes)", "3d": "render/3D engine — tone-mapping, scaling filters",
  enhance: "video enhance — deinterlacing and post-processing", blit: "blitter — copies and overlays (subtitle burn-in)" };
function gauge(v, label, color) {
  const r = 26, c = 2 * Math.PI * r, f = clamp(v || 0, 0, 100) / 100 * c * 0.75;
  return `<div class="gauge" title="${esc(`${Math.round(v || 0)}% · ${GAUGE_TIPS[label] || label}`)}"><svg viewBox="0 0 64 60"><g transform="rotate(135 32 32)">` +
    `<circle class="tr" cx="32" cy="32" r="${r}" stroke-dasharray="${(c * .75).toFixed(1)} ${c.toFixed(1)}" stroke-linecap="round"/>` +
    `<circle class="vl" cx="32" cy="32" r="${r}" stroke="${color}" stroke-dasharray="${Math.max(f, .01).toFixed(1)} ${c.toFixed(1)}"/></g>` +
    `<text x="32" y="37">${Math.round(v || 0)}%</text></svg><span>${label}</span></div>`;
}

// ------------------------------------------------------------ mascots
const FACE = "#1a2040";
function chipMascot(color, cpu, temp, down) {
  const mood = down ? "sleep" : (cpu >= 75 || temp >= 82) ? "hot" : cpu >= 35 ? "busy" : "calm";
  const pins = [18, 27, 36, 45].map(p =>
    `<rect x="${p - 2}" y="3" width="4" height="8" rx="2"/><rect x="${p - 2}" y="53" width="4" height="8" rx="2"/>` +
    `<rect x="3" y="${p - 2}" width="8" height="4" rx="2"/><rect x="53" y="${p - 2}" width="8" height="4" rx="2"/>`).join("");
  let eyes, mouth, extra = "";
  if (mood === "calm") {
    eyes = `<path d="M21 29q4-5 8 0M35 29q4-5 8 0" stroke="${FACE}" stroke-width="3" fill="none" stroke-linecap="round"/>`;
    mouth = `<path d="M27 38q5 5 10 0" stroke="${FACE}" stroke-width="3" fill="none" stroke-linecap="round"/>`;
  } else if (mood === "sleep") {
    eyes = `<path d="M21 29h8M35 29h8" stroke="${FACE}" stroke-width="3" stroke-linecap="round"/>`;
    mouth = `<circle cx="32" cy="39" r="2" fill="${FACE}"/>`;
    extra = `<text class="z" x="50" y="14">z</text><text class="z" x="54" y="8">z</text><text class="z" x="58" y="2">z</text>`;
  } else {
    eyes = `<g class="blink"><circle cx="25" cy="28" r="3.2" fill="${FACE}"/><circle cx="39" cy="28" r="3.2" fill="${FACE}"/>` +
      `<circle cx="26" cy="27" r="1" fill="#fff"/><circle cx="40" cy="27" r="1" fill="#fff"/></g>`;
    mouth = mood === "busy"
      ? `<ellipse cx="32" cy="39" rx="3" ry="2.6" fill="${FACE}"/>`
      : `<path d="M25 40q2.3-2.5 4.6 0t4.6 0t4.6 0" stroke="${FACE}" stroke-width="2.6" fill="none" stroke-linecap="round"/>`;
    extra = `<ellipse cx="20" cy="35" rx="3.6" ry="2.2" fill="#ff8fb0" opacity="${mood === "hot" ? .85 : .45}"/>` +
      `<ellipse cx="44" cy="35" rx="3.6" ry="2.2" fill="#ff8fb0" opacity="${mood === "hot" ? .85 : .45}"/>`;
    if (mood === "hot") extra += `<path class="sweat" d="M48 14q3 5 0 7q-3-2 0-7z" fill="#9fd4ff"/>` +
      `<path class="steam" d="M24 8q-2 -3 0 -6" stroke="#fff" stroke-width="1.6" fill="none" opacity=".6"/>` +
      `<path class="steam" d="M40 8q2 -3 0 -6" stroke="#fff" stroke-width="1.6" fill="none" opacity=".6"/>`;
  }
  return `<svg class="mascot" viewBox="0 0 64 64"><g class="${mood === "hot" ? "wiggle" : "bob"}"><g fill="${color}" opacity=".55">${pins}</g>` +
    `<rect x="11" y="11" width="42" height="42" rx="13" fill="${color}"/>` +
    `<rect x="11" y="11" width="42" height="21" rx="13" fill="#fff" opacity=".13"/>` +
    `${eyes}${mouth}${extra}</g></svg>`;
}

function driveMascot(asleep, spinning, hot, dozing) {
  const body = asleep ? "#9fd4ff" : dozing ? "#c9e7ff" : "#ffe59a";
  const eyes = asleep || dozing
    ? `<path d="M19 25q4 4 8 0M33 25q4 4 8 0" stroke="${FACE}" stroke-width="2.8" fill="none" stroke-linecap="round"/>`
    : `<g class="blink"><circle cx="23" cy="24" r="3" fill="${FACE}"/><circle cx="37" cy="24" r="3" fill="${FACE}"/>` +
      `<circle cx="24" cy="23" r="1" fill="#fff"/><circle cx="38" cy="23" r="1" fill="#fff"/></g>`;
  const mouth = asleep ? `<ellipse cx="30" cy="32" rx="2" ry="1.6" fill="${FACE}"/>`
    : `<path d="M26 31q4 4 8 0" stroke="${FACE}" stroke-width="2.6" fill="none" stroke-linecap="round"/>`;
  const cap = asleep ? `<path d="M14 14q14-16 32 0z" fill="#c6b5ff"/><path d="M15 13q15 4 30 0" stroke="#fff" stroke-width="2" opacity=".5" fill="none"/><circle cx="47" cy="6" r="3.4" fill="#fff"/><path d="M46 14q4-6 1-8" stroke="#c6b5ff" stroke-width="3" fill="none" stroke-linecap="round"/>` : "";
  const zz = asleep ? `<text class="z" x="48" y="24">z</text><text class="z" x="52" y="18">z</text><text class="z" x="56" y="12">z</text>`
    : dozing ? `<text class="z" x="48" y="22">z</text>` : "";
  const blush = hot ? `<ellipse cx="18" cy="30" rx="3" ry="2" fill="#ff8fb0" opacity=".8"/><ellipse cx="42" cy="30" rx="3" ry="2" fill="#ff8fb0" opacity=".8"/>`
    : asleep || dozing ? "" : `<ellipse cx="18" cy="30" rx="3" ry="2" fill="#ff8fb0" opacity=".4"/><ellipse cx="42" cy="30" rx="3" ry="2" fill="#ff8fb0" opacity=".4"/>`;
  return `<svg class="mascot" viewBox="0 -6 64 72"><g class="${asleep ? "" : "bob"}">` +
    `<rect x="8" y="10" width="44" height="52" rx="12" fill="${body}"/>` +
    `<rect x="8" y="10" width="44" height="24" rx="12" fill="#fff" opacity=".14"/>` +
    `<circle cx="30" cy="48" r="9" fill="${FACE}" opacity=".18"/>` +
    `<g class="${spinning ? "spin" : ""}"><circle cx="30" cy="48" r="9" fill="none" stroke="${FACE}" stroke-opacity=".35" stroke-width="2" stroke-dasharray="8 6"/></g>` +
    `<circle cx="30" cy="48" r="2.2" fill="${FACE}" opacity=".5"/>` +
    `${eyes}${mouth}${blush}${cap}${zz}</g></svg>`;
}

function tvMascot(active) {
  const stars = active ? `<path class="spark-star" d="M52 6l1.5 3.5 3.5 1.5-3.5 1.5L52 16l-1.5-3.5L47 11l3.5-1.5z" fill="#ffe59a"/>` +
    `<path class="spark-star" d="M8 10l1 2.4 2.4 1-2.4 1L8 16.8l-1-2.4-2.4-1 2.4-1z" fill="#ffb0cf"/>` +
    `<path class="spark-star" d="M56 34l1 2.4 2.4 1-2.4 1L56 40.8l-1-2.4-2.4-1 2.4-1z" fill="#9ef0c8"/>` : "";
  const eyes = active
    ? `<path d="M21 33q4-5 8 0M35 33q4-5 8 0" stroke="${FACE}" stroke-width="3" fill="none" stroke-linecap="round"/>`
    : `<g class="blink"><circle cx="25" cy="32" r="3" fill="${FACE}"/><circle cx="39" cy="32" r="3" fill="${FACE}"/></g>`;
  const mouth = active ? `<path d="M26 40q6 7 12 0z" fill="${FACE}"/>` : `<path d="M28 41h8" stroke="${FACE}" stroke-width="2.6" stroke-linecap="round"/>`;
  return `<svg class="mascot" viewBox="0 0 64 64"><g class="bob"><path d="M24 6l8 10 8-10" stroke="#c6b5ff" stroke-width="3" fill="none" stroke-linecap="round"/>` +
    `<rect x="8" y="16" width="48" height="38" rx="13" fill="#c6b5ff"/><rect x="8" y="16" width="48" height="19" rx="13" fill="#fff" opacity=".14"/>` +
    `<ellipse cx="18" cy="40" rx="3.4" ry="2" fill="#ff8fb0" opacity=".55"/><ellipse cx="46" cy="40" rx="3.4" ry="2" fill="#ff8fb0" opacity=".55"/>` +
    `${eyes}${mouth}</g>${stars}</svg>`;
}

function celestial() {
  const h = new Date().getHours();
  const night = h >= 19 || h < 6;
  if (night) {
    return `<svg viewBox="0 0 72 72"><g class="float"><circle cx="36" cy="36" r="24" fill="#ffe59a"/><circle cx="36" cy="36" r="24" fill="#fff" opacity=".12"/>` +
      `<circle cx="47" cy="24" r="4" fill="#f3d27f"/><circle cx="25" cy="48" r="3" fill="#f3d27f"/><circle cx="50" cy="44" r="2.2" fill="#f3d27f"/>` +
      `<path d="M25 35q4 4 8 0M39 35q4 4 8 0" stroke="${FACE}" stroke-width="3" fill="none" stroke-linecap="round"/>` +
      `<path d="M33 43q3 2.5 6 0" stroke="${FACE}" stroke-width="2.6" fill="none" stroke-linecap="round"/>` +
      `<ellipse cx="23" cy="41" rx="3.4" ry="2" fill="#ff8fb0" opacity=".6"/><ellipse cx="49" cy="41" rx="3.4" ry="2" fill="#ff8fb0" opacity=".6"/></g>` +
      `<g class="mascot"><text class="z" x="58" y="18" style="font:700 12px var(--display);fill:var(--sky)">z</text></g></svg>`;
  }
  const rays = Array.from({ length: 12 }, (_, i) => `<rect x="34.5" y="1" width="3" height="9" rx="1.5" transform="rotate(${i * 30} 36 36)"/>`).join("");
  return `<svg viewBox="0 0 72 72"><g class="rays" fill="#ffe59a" opacity=".75">${rays}</g><g class="float"><circle cx="36" cy="36" r="21" fill="#ffe59a"/>` +
    `<circle cx="29" cy="34" r="2.8" fill="${FACE}"/><circle cx="43" cy="34" r="2.8" fill="${FACE}"/>` +
    `<path d="M30 42q6 6 12 0" stroke="${FACE}" stroke-width="2.8" fill="none" stroke-linecap="round"/>` +
    `<ellipse cx="24" cy="40" rx="3.4" ry="2" fill="#ff8fb0" opacity=".6"/><ellipse cx="48" cy="40" rx="3.4" ry="2" fill="#ff8fb0" opacity=".6"/></g></svg>`;
}

const skel = '<div class="skel"><i></i><i></i><i></i></div>';

// ------------------------------------------------------------ profiles (per-person preferences)
// /api/me says who's looking (SSO identity headers from an auth proxy on the public URL; LAN/VPN =
// "home") and returns their profile: hidden sections/cards, order, name, weather city, Jellyfin user,
// shortcuts. Everyone gets the same live data; the profile only changes what's drawn.
let ME = { id: "home", profile: {}, home: {} };
const P = () => ME.profile || {};
const wxKey = w => `${(+w.lat).toFixed(2)},${(+w.lon).toFixed(2)}`;
function wxHours(W) {   // next 12 h in 2 h steps: time, temp, rain bar
  return (W.hours || []).length ? `<div class="wx-hours">` + W.hours.filter((_, i) => i % 2 === 0).slice(0, 6).map(x => {
    const t = new Date(x.t);
    return `<div><span>${t.toLocaleTimeString([], { hour: "numeric" }).toLowerCase().replace(" ", "")}</span><b>${Math.round(x.temp)}°</b><i style="height:${Math.max(2, x.rain)}%" title="rain ${x.rain}%"></i></div>`;
  }).join("") + `</div>` : "";
}
function myWeather() {
  const w = P().weather;
  return (w && (D("weather.x") || {})[wxKey(w)]) || D("weather");
}
// ------------------------------------------------------------ features (the server's "meta")
// Only configured integrations run on the server, and meta lists the data keys that exist. A card
// none of whose sources exists is switched off (data-off), and so is a section with no cards left.
const META = () => D("meta") || {};
const hostIds = () => (META().hosts || []).map(h => h.id);
const hostOf = id => (META().hosts || []).find(h => h.id === id) || {};
const hostColor = id => hostOf(id).color || "lilac";
const HEX = { lilac: "#c6b5ff", mint: "#9ef0c8", sky: "#9fd4ff", peach: "#ffbfa0", butter: "#ffe59a", pink: "#ffb0cf" };
function applyFeatures() {
  const m = D("meta");
  if (!m) return;
  const keys = new Set(m.keys || []);
  for (const el of document.querySelectorAll("main section [data-card]")) {
    const c = CARDS[el.dataset.card];
    if (!c || !c.deps.length) continue;
    if (c.deps.some(k => keys.has(k))) delete el.dataset.off; else el.dataset.off = "1";
  }
  for (const sec of document.querySelectorAll("main > section[id]")) {
    if (sec.id === "alerts") continue;
    const cards = [...sec.querySelectorAll(".card[data-card]")];
    if (!cards.length || cards.every(c => c.dataset.off)) sec.dataset.off = "1"; else delete sec.dataset.off;
  }
  const gt = document.getElementById("game-title");
  if (gt && m.game_name) gt.textContent = m.game_name;
}
const SPANS = [3, 4, 6, 8, 12];
function applyLayout() {
  applyFeatures();
  const hidden = new Set(P().hidden || []);
  for (const sec of document.querySelectorAll("main > section[id]")) if (sec.id !== "alerts") sec.hidden = hidden.has(sec.id) || !!sec.dataset.off;
  for (const a of document.querySelectorAll("nav.jump a[href^='#']")) { const id = a.getAttribute("href").slice(1), sec = document.getElementById(id); a.hidden = hidden.has(id) || !!(sec && sec.dataset.off); }
  for (const el of document.querySelectorAll("main section [data-card]")) el.hidden = hidden.has("card:" + el.dataset.card) || !!el.dataset.off;
  // a row that lost cards: let the rest share it (3 x s4 with one hidden -> 2 x s6; s6 + s3 -> s8 + s4),
  // via the span classes so the phone/tablet breakpoints still apply. Rows = runs of cards adding up to 12.
  for (const grid of document.querySelectorAll("main section .grid")) {
    const rows = [];
    let row = [], used = 0;
    for (const c of [...grid.children].filter(c => c.classList.contains("card"))) {
      if (!c.dataset.span) c.dataset.span = (c.className.match(/\bs(\d+)\b/) || [])[1] || "12";
      if (used + +c.dataset.span > 12) { rows.push(row); row = []; used = 0; }
      row.push(c); used += +c.dataset.span;
    }
    if (row.length) rows.push(row);
    for (const r of rows) {
      const vis = r.filter(c => !c.hidden), sum = vis.reduce((a, c) => a + +c.dataset.span, 0);
      for (const c of vis) {
        const want = +c.dataset.span * 12 / sum;
        const to = SPANS.reduce((a, b) => (Math.abs(b - want) < Math.abs(a - want) ? b : a));
        c.className = c.className.replace(/\bs\d+\b/, "s" + to);
      }
    }
  }
  const order = P().order;
  if (order && order.length) {
    let ref = document.getElementById("alerts");
    const nav = document.querySelector("nav.jump");
    for (const id of order) {
      const sec = document.getElementById(id);
      if (sec && sec.tagName === "SECTION") { ref.after(sec); ref = sec; }
      const a = nav.querySelector(`a[href="#${id}"]`);
      if (a) a.parentElement.appendChild(a);   // section chips live in .nav-main
    }
  }
}

// ------------------------------------------------------------ cards
// one card per configured host (hosts: in config.yaml), created when the server's meta arrives
function hostCard(id) {
  const pool = META().storage_host === id;   // the media pool's disks show on this host's card too
  return {
    deps: [`host.${id}.live`, `host.${id}.info`, `host.${id}.gpu`, `host.${id}.egress`, `host.${id}.ci`, ...(pool ? ["storage"] : [])],
    render() {
      const L = D(`host.${id}.live`), I = D(`host.${id}.info`) || {};
      if (!L) return skel;
      const down = S[`host.${id}.live`] && !S[`host.${id}.live`].ok;
      const temp = I.temp, crit = I.temp_crit || 100;
      let html = `<div class="card-h">${chipMascot(HEX[hostColor(id)] || HEX.lilac, L.cpu, temp, down)}<div>` +
        `<div class="t">${esc(I.name || id)}</div><div class="sub">${esc(I.role || "")}${I.uptime ? ` · up ${uptimeText(I.uptime)}` : ""}</div></div>${go(I.href)}</div>`;
      html += `<div class="host-top">${A(I.href, "", `<div class="lbl">cpu</div><div class="big">${pct(L.cpu)}</div>`, ' title="open Glances"')}` +
        `<div>${chart([{ v: L.h_cpu, color: hostColor(id), label: "cpu" }], { t: L.h_t, max: 100, h: 46 })}</div></div>`;
      html += `<div class="cores" title="per-thread load">${(L.cores || []).map(c => `<i><b style="--l:${Math.max(clamp(c, 0, 100), 9) / 100};background:${loadColor(c)}"></b></i>`).join("")}</div>`;
      html += `<div class="muted" style="font-size:12px;font-weight:700">${esc(I.cpu_name || "")}${I.threads ? ` · ${I.threads} threads` : ""} · load ${L.load ?? "–"}</div>`;
      html += `<div class="kv"><div><div class="lbl">memory <b>${pct(L.mem)}</b></div>${bar(L.mem, "var(--lilac)")}` +
        `<div class="muted" style="font-size:12px;font-weight:700;margin-top:5px">${ibytes(I.mem_used)} of ${ibytes(I.mem_total).replace(".0 ", " ")}</div></div>`;
      if (temp != null) {
        html += `<div><div class="lbl">temp <b>${Math.round(temp)}°C</b></div>${bar(temp / crit * 100, tempColor(temp, crit))}` +
          `<div class="muted" style="font-size:12px;font-weight:700;margin-top:5px">${temp >= crit - 12 ? "running hot" : temp >= 70 ? "warm" : "comfy"}${I.temp_cores && I.temp_cores.length ? ` · cores ${Math.min(...I.temp_cores)}–${Math.max(...I.temp_cores)}°` : ""}</div></div>`;
      } else if (I.root) {
        html += `<div><div class="lbl">disk / <b>${Math.round(I.root.pct)}%</b></div>${bar(I.root.pct, "var(--butter)")}` +
          `<div class="muted" style="font-size:12px;font-weight:700;margin-top:5px">${bytes(I.root.used)} of ${bytes(I.root.size, 0)}</div></div>`;
      }
      html += `</div>`;
      html += `<div class="net"><div class="nums"><span>↓ ${rate(L.rx)}</span><span>↑ ${rate(L.tx)}</span></div>` +
        chart([{ v: L.h_rx, color: "sky", label: "↓ in" }, { v: L.h_tx, color: "pink", label: "↑ out", dash: true, dot: false }], { t: L.h_t, fmt: "rate", h: 38 }) + `</div>`;

      const G = D(`host.${id}.gpu`);
      if (G) {
        const active = G.video > 1 || G.render > 1;
        const gdown = S[`host.${id}.gpu`] && !S[`host.${id}.gpu`].ok;
        html += `<div class="subcard"${gdown ? ' style="opacity:.6"' : ""}><div class="card-h">${tvMascot(active && !gdown).replace('class="mascot"', 'class="mascot" style="width:40px;height:40px"')}` +
          `<div title="gauges are a ${G.window_s || 10} s average · peak video ${G.peak_video ?? "–"}%, 3d ${G.peak_render ?? "–"}%"><div class="t">${esc(G.name || "iGPU")}</div><div class="sub">${gdown ? `<span style="color:var(--coral)">exporter unreachable · ${esc(S[`host.${id}.gpu`].err)}</span>` : active ? `busy · ${G.freq_mhz || 0} MHz · ${G.window_s || 10}s avg` : `resting · ${Math.round(G.rc6)}% asleep`}</div></div></div>` +
          `<div class="gauges">${gauge(G.video, "video", "var(--lilac)")}${gauge(G.render, "3d", "var(--sky)")}${gauge(G.enhance, "enhance", "var(--pink)")}${gauge(G.blitter, "blit", "var(--butter)")}</div>` +
          `<div style="margin-top:8px">${chart([{ v: G.h_video, color: "lilac", label: "video" }, { v: G.h_render, color: "sky", label: "3d", dash: true, dot: false }], { t: G.h_t, max: 100, h: 30 })}</div></div>`;
      }
      const C = D(`host.${id}.ci`);
      if (C) html += ciPanel(C, id);
      const T = pool ? D("storage") : null;
      if (T) {
        html += `<div class="subcard"><div class="lbl" style="display:flex;justify-content:space-between;margin-bottom:8px">drives <b style="color:var(--ink);letter-spacing:0">${bytes(T.pool.free)} free</b></div><div class="minidrives">` +
          T.disks.map(d => `<a href="#storage" class="md${d.asleep ? " asleep" : d.dozing ? " dozing" : ""}" title="${esc(d.name)} · ${esc(d.power_raw || (d.asleep ? "asleep" : "awake"))}">` +
            `${driveMascot(d.asleep, !d.asleep && !d.dozing && d.idle_s != null && d.idle_s < 60, d.temp >= 50, d.dozing)}<span>${esc(d.dev)}</span><b>${d.asleep ? "zzz" : d.dozing ? "doze" : d.temp != null ? d.temp + "°" : "awake"}</b></a>`).join("") + `</div></div>`;
      }
      const E = D(`host.${id}.egress`);
      if (E) {
        const p = E.tx_pct || 0;
        html += `<div class="subcard"><div class="lbl" style="display:flex;justify-content:space-between">egress this month <b style="color:var(--ink);letter-spacing:0">${bytes(E.tx)} / ${esc(E.limit)}</b></div>` +
          `<div style="margin-top:7px">${bar(Math.max(p, .6), p > 80 ? "var(--coral)" : p > 50 ? "var(--peach)" : "var(--mint)")}</div>` +
          `<div class="muted" style="font-size:12px;font-weight:700;margin-top:5px">${p}% of the allowance · in ${bytes(E.rx)}</div></div>`;
      }
      const procs = I.procs || [], ctrs = I.top_containers || [];
      if (procs.length || ctrs.length) {
        html += `<details class="more"${openDetails[id] ? " open" : ""} data-det="${id}"><summary>${I.containers ? `${I.containers} containers · ` : ""}busiest things</summary>`;
        // sparklines only while it's open (toggling re-renders the card); ~1 h, one sample per 30 s
        const open = openDetails[id], cpuC = hostColor(id), memC = cpuC === "lilac" ? "sky" : "lilac";
        const minis = (r, memFmt, memFloor) => !open ? "" : `<div class="proc-h">` +
          chart([{ v: r.hc, color: cpuC, label: "cpu", dot: false, area: false }], { t: I.h_t, h: 18, points: 60, max: Math.max(5, Math.max(...(r.hc || []).filter(x => x != null), 0) * 1.18) }) +
          chart([{ v: r.hm, color: memC, label: "mem", dot: false, area: false }], { t: I.h_t, h: 18, points: 60, fmt: memFmt, max: Math.max(memFloor, Math.max(...(r.hm || []).filter(x => x != null), 0) * 1.18) }) + `</div>`;
        if (ctrs.length) html += `<div class="proc h" style="margin-top:8px"><b>container</b><span>cpu</span><span>mem</span></div>` +
          ctrs.map(c => `<div class="proc"><b>${esc(c.name)}</b><span>${c.cpu}%</span><span>${bytes(c.mem, 0)}</span>${minis(c, "bytes", 64 * 2 ** 20)}</div>`).join("");
        if (procs.length) html += `<div class="proc h" style="margin-top:8px"><b>process</b><span>cpu</span><span>mem</span></div>` +
          procs.map(p => `<div class="proc"><b>${esc(p.name)}</b><span>${p.cpu}%</span><span>${p.mem}%</span>${minis(p, "pct", 1)}</div>`).join("");
        html += `</details>`;
      }
      return html;
    },
  };
}

// ---- drive tiles (storage section): one look for every disk on every server
// storage groups: every host, plus the pool's host if it isn't a monitored server itself
const storageHosts = () => { const ids = hostIds(), p = META().storage_host || "pool"; return D("storage") && !ids.includes(p) ? [p, ...ids] : ids; };
function storageGroup(id) {
  const T = D("storage"), poolHere = T && id === (META().storage_host || "pool");
  const F = D(`host.${id}.fs`), I = D(`host.${id}.info`) || {};
  return { id, I, disks: ((F && F.disks) || []).map(fsTile).concat(poolHere ? T.disks.map(poolTile) : []), pool: poolHere ? T.pool : null };
}
const fsName = m => m === "/" ? "system" : m.split("/").filter(Boolean).pop();
function fsTile(d) {   // a filesystem from a host shim (/api/fs)
  return { key: d.mnt, name: fsName(d.mnt), tag: d.kind, title: `${d.mnt} · ${d.dev || ""}${d.model ? ` · ${d.model}` : ""}`,
    state: [d.mnt, d.model].filter(Boolean).join(" · "), pct: d.pct, used: d.used, free: d.free, size: d.size,
    h: d.h, ht: d.ht, d1: d.d1, d7: d.d7, span: d.span };
}
function poolTile(d) {   // a media-pool member (storage: exporters), with real power state + SMART temp
  const spinning = !d.asleep && d.idle_s != null && d.idle_s < 60;
  const quiet = d.idle_s != null && d.idle_s >= 60 ? ` · quiet ${dur(d.idle_s)}` : "";
  const state = d.power_raw === "standby_z" ? `spun down${quiet}` : d.power === "standby" ? `asleep${quiet}`
    : d.power === "idle_c" ? `napping${quiet}` : d.asleep ? `asleep${quiet}` : d.dozing ? `dozing${quiet}` : spinning ? "busy right now" : `awake${quiet}`;
  return { key: d.dev, name: d.name, tag: d.dev, title: `${d.name} · /dev/${d.dev}${d.model ? ` · ${d.model}` : ""}${d.hours ? ` · ${d.hours} h on` : ""}`,
    temp: d.temp, tempAge: d.temp_age, smartBad: d.smart_ok === false, asleep: d.asleep, dozing: d.dozing, spinning, state,
    pct: d.pct, used: d.used, free: d.free, size: d.total, h: d.h, ht: d.ht, d1: d.d1, d7: d.d7, span: d.span };
}
function trendText(d) {
  const g = d.d7 ?? d.d1, span = d.d7 != null ? "7d" : "24h";
  if (g == null) return "";   // trend appears once there's 24 h of hourly history
  if (Math.abs(g) < 2 ** 29) return `<span>steady · ${span}</span>`;
  return `<span class="${g > 0 ? "up" : "dn"}">${g > 0 ? "+" : "−"}${bytes(Math.abs(g))} · ${span}</span>`;
}
function driveTile(d, acc, color) {
  const hot = d.temp != null && d.temp >= 50;
  const fill = d.pct >= 90 ? "var(--coral)" : d.pct >= 75 ? "var(--peach)" : acc;
  const perDay = d.d7 != null ? d.d7 / 7 : d.d1, fullIn = perDay > 0 && d.free ? d.free / perDay : null;
  return `<div class="drive${d.asleep ? " asleep" : d.dozing ? " dozing" : ""}" data-key="${esc(d.key)}" title="${esc(d.title || "")}">` +
    `${driveMascot(d.asleep, d.spinning, hot, d.dozing)}<div style="min-width:0">` +
    `<div class="nm">${esc(d.name)}${d.tag ? `<span class="pill">${esc(d.tag)}</span>` : ""}` +
    (d.temp != null ? `<span class="pill ${hot ? "peach" : "sky"}" title="${d.tempAge != null ? `read ${dur(d.tempAge)} ago` : ""}">${d.temp}°</span>` : "") +
    (d.smartBad ? '<span class="pill coral">SMART!</span>' : "") + `</div>` +
    `<div class="st">${esc(d.state || "")}</div>${bar(d.pct, fill, true)}` +
    `<div class="fill"><span>${Math.round(d.pct)}% · ${bytes(d.free)} free</span>${trendText(d)}</div>` +
    (fullIn != null && fullIn < 60 ? `<div class="fs-w">full in ~${Math.max(1, Math.round(fullIn))} day${Math.round(fullIn) === 1 ? "" : "s"}</div>` : "") +
    (d.h && d.h.length >= 12 && Math.max(...d.h) - Math.min(...d.h) >= (d.size || 0) * .002 ? chart([{ v: d.h, color: color || "butter", label: "used", dot: false }], { t: d.ht, fmt: "bytes", h: 18, points: 36, min: Math.min(...d.h) * .995 }) : "") +
    `</div></div>`;
}

// self-hosted GitHub Actions runners on a host: running jobs in full, idle runners as chips
// coloured by their last result (runner names lose a "<host id>-" prefix)
let runnerHost = "";
const runnerName = n => runnerHost && n.startsWith(runnerHost + "-") ? n.slice(runnerHost.length + 1) : n;
function ciPanel(C, hid) {
  runnerHost = hid || "";
  const now = Date.now() / 1000;
  const busy = C.runners.filter(r => r.busy && r.job), idle = C.runners.filter(r => !(r.busy && r.job));
  let h = `<div class="subcard ci"><div class="lbl" style="display:flex;justify-content:space-between;margin-bottom:8px">ci runners ` +
    `<b style="color:var(--ink);letter-spacing:0">${C.busy ? `${C.busy} of ${C.total} busy` : "all idle"}${C.queued ? ` · ${C.queued} queued` : ""}` +
    `${C.cpu != null && C.cpu >= 1 ? ` · <span title="CPU the runners are adding (share of the whole box)">${Math.round(C.cpu)}% cpu</span>` : ""}</b></div>`;
  h += busy.map(r => {
    const j = r.job;
    return A(j.url, "ci-job", `<div class="ci-top"><span class="pill sky">${esc(runnerName(r.name))}</span><b>${esc(j.workflow || "job")}</b>` +
      (r.cpu != null ? `<span class="ci-cpu" title="CPU this runner adds (share of the whole box)${r.mem ? ` · ${ibytes(r.mem)} memory` : ""}">${Math.round(r.cpu)}% cpu</span>` : "") +
      `<span class="ci-t">${j.started ? dur(now - j.started) : ""}</span></div>` +
      `<div class="ci-sub">${esc(j.job || "")}${j.branch ? ` · ${esc(j.branch)}` : ""}${j.actor ? ` · ${esc(j.actor)}` : ""}</div>` +
      (j.step ? `<div class="ci-step"><i></i>${esc(j.step)}${j.steps ? ` <span>${j.steps[0] + 1}/${j.steps[1]}</span>` : ""}</div>` : ""),
      ` data-key="${esc(r.name)}" title="open the run on GitHub"`);
  }).join("");
  h += `<div class="ci-idle">` + idle.map(r => {
    const l = r.last || {};
    const cls = r.online === false ? "off" : l.result === "succeeded" ? "ok" : l.result === "failed" ? "bad" : l.result ? "meh" : "";
    const tip = `${r.name}${r.online === false ? " · offline" : " · idle"}` +
      (l.workflow ? ` · last: ${l.workflow} / ${l.job || ""} · ${l.result || "?"}${l.ended ? ` ${dur(now - l.ended)} ago` : ""}` : "");
    return A(l.url, `ci-r ${cls}`, `<i></i>${esc(runnerName(r.name))}${r.cpu >= 2 ? ` <small>${Math.round(r.cpu)}%</small>` : ""}`,
      ` data-key="${esc(r.name)}" title="${esc(tip)}${r.cpu != null ? ` · ${r.cpu}% cpu` : ""}${r.mem ? ` · ${ibytes(r.mem)}` : ""}"`);
  }).join("") + `</div></div>`;
  return h;
}

const human = s => String(s || "").replace(/([a-z])([A-Z])/g, "$1 $2").toLowerCase();   // importPending -> import pending

const openDetails = {};
// posters that failed to load -> when. Retried after 5 min (and on reconnect), so a brief nook or
// Jellyfin restart doesn't leave the page showing letters until a reload.
const badImg = new Map();
const isBad = id => badImg.has(id) && Date.now() - badImg.get(id) < 300000;
document.addEventListener("error", e => {
  const id = e.target && e.target.dataset && e.target.dataset.img;
  if (id && !isBad(id)) { badImg.set(id, Date.now()); dirty.add("jellyfin"); dirty.add("jfactivity"); schedule(); }
}, true);

const CARDS = {
  celestial: { deps: [], render: celestial },

  mood: {
    deps: ["uptime", "meta"],
    render() {
      const U = D("uptime"), keys = META().keys;
      if (keys && keys.length <= 1) return `<span class="dot"></span>nothing to watch yet · add your services to config/config.yaml`;
      if (!U || !U.total) return keys ? `<span class="dot"></span>everything's cozy` : "waking up the nook…";
      const down = U.rows.filter(r => r.up === false), nDown = Math.max(down.length, U.down || 0);
      let s = nDown
        ? `<span class="dot bad"></span>${nDown} thing${nDown > 1 ? "s" : ""} need${nDown > 1 ? "" : "s"} a hug${down.length ? ": " + down.map(r => esc(r.name)).slice(0, 3).join(", ") : ""}`
        : `<span class="dot"></span>everything's cozy · ${U.up}/${U.total} services up`;
      return s;
    },
  },

  chips: {
    deps: ["publicip", "qbittorrent", "gluetun"],
    render() {
      const ip = D("publicip"), q = D("qbittorrent"), g = S.gluetun;
      let h = "";
      if (ip) h += `<span class="chip" title="your home internet's public IP address (from ipify)"><i style="background:var(--sky)"></i>home <b>${esc(ip.ip)}</b></span>`;
      if (q) h += A(q.gluetun_href, `chip${g && !g.ok ? " warn" : ""}`, `<i></i>vpn <b>${esc(q.vpn_ip || "?")}</b>${q.port ? ` :${q.port}` : ""}`, ` title="VPN status: the download client's exit IP (shown to signed-in users only)${q.gluetun_href ? " — opens Gluetun" : ""}"`);
      return h;
    },
  },

  jellyfin: {
    deps: ["jellyfin"],
    render() {
      const J = D("jellyfin");
      if (!J) return skel;
      let h = `<div class="card-h"><div><div class="t">Jellyfin</div><div class="sub">${J.playing.length ? `${J.playing.length} watching now` : "now playing"}</div></div>${go(J.href)}</div>`;
      if (J.playing.length) {
        h += `<div class="np-list">` + J.playing.map(p => {
          const prog = p.len ? p.pos / p.len * 100 : null;
          const method = p.method === "Transcode" && p.tx_active === false ? `<span class="pill" title="Jellyfin hasn't started a stream for this yet (paused or still opening)">not started</span>`
            : p.method === "Transcode" && p.remux ? `<span class="pill sky" title="video + audio copied, only the container changes">remux</span>`
            : p.method === "Transcode"
            ? `<span class="pill peach" title="${esc((p.reasons || []).join(", "))}">${p.video_direct ? "audio tx" : "transcode"}${!p.video_direct && p.hw && p.hw !== "none" ? ` · ${esc(p.hw)}` : p.video_direct ? "" : " · cpu"}</span>`
            : p.method === "DirectStream" ? `<span class="pill sky">direct stream</span>` : `<span class="pill mint">direct</span>`;
          const title = esc(p.series || p.title);
          const meta = p.series ? `${esc(p.ep)} · ${esc(p.title)}`
            : [p.year, p.live ? "live tv" : p.type && p.type.toLowerCase()].filter(Boolean).map(esc).join(" · ");
          return `<a class="np lnk" href="${esc(safeHref(p.href || J.href))}" target="_blank" rel="noopener" data-key="${esc(p.user + p.device)}" title="${esc(p.client || "")} on ${esc(p.device || "")}">` +
            (!p.img || isBad(p.img) ? `<div class="poster ph">${p.live ? "TV" : "▶"}</div>` : `<img class="poster" src="/img/jf/${esc(p.img)}" alt="" data-img="${esc(p.img)}">`) +
            `<div class="np-x"><div class="ttl">${title}</div><div class="meta">${meta}</div>` +
            (prog != null ? bar(prog, "var(--lilac)", true) : "") +
            `<div class="row">${p.paused ? '<span class="pill butter">⏸</span>' : ""}${method}<span class="who">${esc(p.user)}</span>` +
            `${p.len ? `<span class="time">${dur(p.len - p.pos)} left</span>` : ""}</div></div></a>`;
        }).join("") + `</div>`;
      } else {
        h += `<div class="empty">${tvMascot(false)}<div><b>nobody's watching</b><span class="muted">the couch is free — go claim it</span></div></div>`;
      }
      if ((J.latest || []).length) {
        h += `<div class="lbl" style="margin:16px 0 8px">fresh on the shelf</div><div class="shelf">` + J.latest.map(i =>
          `<a class="req lnk" href="${esc(safeHref(i.href || J.href))}" target="_blank" rel="noopener" data-key="${esc(i.img)}" title="${esc(i.title)} · ${esc(i.sub || "")}">` +
          (!i.img || isBad(i.img) ? `<div class="poster ph">${esc((i.title || "?")[0])}</div>` : `<img class="poster" src="/img/jf/${esc(i.img)}" alt="" loading="lazy" data-img="${esc(i.img)}">`) +
          `<p>${esc(i.title)}</p><p class="muted" style="margin-top:0">${esc(i.at ? dayLabel(new Date(i.at)) : "")}</p></a>`).join("") + `</div>`;
      }
      const c = J.counts || {};
      h += `<div class="stats"><div class="stat"><b>${c.movies ?? "–"}</b><span>movies</span></div><div class="stat"><b>${c.series ?? "–"}</b><span>shows</span></div>` +
        `<div class="stat"><b>${c.episodes != null ? c.episodes.toLocaleString() : "–"}</b><span>episodes</span></div></div>`;
      return h;
    },
  },

  jfactivity: {
    deps: ["jfactivity"],
    render() {
      const J = D("jfactivity");
      if (!J) return skel;
      const me = P().jellyfin_user || J.me;
      const others = actScope === "others" && me;
      const rows = J.rows.filter(r => !others || r.user !== me);
      let h = `<div class="card-h"><div><div class="t">recently watched</div><div class="sub">${others ? `everyone but ${esc(me)}` : "everyone"}</div></div>` +
        `<span class="seg act-seg"><button data-scope="others" title="hide what ${esc(me || "you")} watched" class="${actScope === "others" ? "on" : ""}">others</button><button title="everyone, including ${esc(me || "you")}" data-scope="all" class="${actScope === "all" ? "on" : ""}">all</button></span></div>`;
      if (!rows.length) return h + `<div class="muted" style="font-weight:700">nobody's watched anything lately</div>`;
      const actTip = r => `${r.user || "someone"} watched ${r.title}${r.sub ? ` — ${r.sub}` : ""}\n${r.minutes} min${r.device ? ` on ${r.device}` : ""}\nfinished ${fullTime(Date.now() - (r.ago || 0) * 1000)}`;
      return h + `<div class="act-list">` + rows.map(r => A(r.href || J.href, "act",
        (!r.img || isBad(r.img) ? `<div class="poster ph">${esc((r.title || "?")[0])}</div>` : `<img class="poster" src="/img/jf/${esc(r.img)}" alt="" loading="lazy" data-img="${esc(r.img)}">`) +
        `<div class="x"><b>${esc(r.title)}</b><span>${r.sub ? esc(r.sub) + " · " : ""}${r.minutes}m${r.device ? ` · ${esc(r.device)}` : ""}</span></div>` +
        `<div class="who">${uchip(r.user)}<time>${dur(r.ago)}</time></div>`,
        ` data-key="${esc(r.user + r.img + r.ago)}" title="${esc(actTip(r))}"`)).join("") + `</div>`;
    },
  },

  jellyseerr: {
    deps: ["jellyseerr"],
    render() {
      const J = D("jellyseerr");
      if (!J) return skel;
      const c = J.count || {};
      const st = { 2: ["pending", "butter"], 3: ["processing", "sky"], 4: ["partial", "lilac"], 5: ["ready", "mint"] };
      let h = `<div class="card-h"><div><div class="t">Requests</div><div class="sub">Jellyseerr · ${c.total ?? 0} all time</div></div>${go(J.href)}</div>`;
      h += `<div class="qtag">${c.pending ? A(J.pending_href, "pill butter", `${c.pending} waiting for ok`, ` title="requests waiting for an admin to approve — opens Jellyseerr"`) : '<span class="pill mint" title="no requests are waiting for approval">nothing to approve</span>'}` +
        A(J.href + "/requests?filter=processing", "pill sky", `${c.processing ?? 0} on the way`, ` title="approved and being searched for or downloaded — opens the list"`) + `</div>`;
      h += `<div class="reqs">` + (J.recent || []).slice(0, 8).map(r => {
        const s = st[r.status] || ["requested", ""];
        const img = r.poster ? `<img src="https://image.tmdb.org/t/p/w185${esc(r.poster)}" alt="" loading="lazy" class="poster">` : `<div class="poster ph">${esc(r.title || "?")}</div>`;
        return A(r.href, "req", `${img}<p><span style="color:var(--${s[1] || "ink-3"})">●</span> ${esc(r.title || "…")}</p>`, ` title="${esc(r.title)} · ${s[0]} · ${esc(r.by || "")}"`);
      }).join("") + `</div>`;
      return h;
    },
  },

  qbit: {
    deps: ["qbittorrent"],
    render() {
      const Q = D("qbittorrent");
      if (!Q) return skel;
      let h = `<div class="card-h"><div><div class="t"><a class="lnk" href="${esc(Q.href)}" target="_blank" rel="noopener">qBittorrent</a></div><div class="sub">${Q.status === "connected" ? "connected" : esc(Q.status)} · ${Q.active} active</div></div>${go(Q.href)}</div>`;
      h += `<div class="speeds"><div><div class="lbl"><span class="arrow" style="background:var(--mint)">↓</span>down</div><div class="big">${rate(Q.dl)}</div></div>` +
        `<div><div class="lbl"><span class="arrow" style="background:var(--pink)">↑</span>up</div><div class="big">${rate(Q.up)}</div></div></div>`;
      h += chart([{ v: Q.h_dl, color: "mint", label: "↓ down" }, { v: Q.h_up, color: "pink", label: "↑ up", dash: true }], { t: Q.h_t, fmt: "rate", h: 50 });
      if (Q.downloading.length) {
        h += `<div class="list">` + Q.downloading.map(t => `<div class="li" data-key="${esc(t.name)}"><div class="top"><b>${esc(t.name)}</b><span>${t.progress}%${t.eta && t.eta < 8640000 ? ` · ${dur(t.eta)}` : ""}</span></div>${bar(t.progress, "var(--mint)", true)}</div>`).join("") + `</div>`;
      } else {
        h += `<div class="muted" style="margin-top:10px;font-weight:700;font-size:13px">nothing downloading · ${Q.seeding_active} uploading</div>`;
      }
      if ((Q.uploading || []).length) {
        h += `<div class="lbl" style="margin:16px 0 0">sharing the most</div><div class="list" style="margin-top:8px">` + Q.uploading.map(t =>
          `<div class="li" data-key="${esc(t.name)}"><div class="top"><b>${esc(t.name)}</b><span style="color:var(--pink)">↑ ${rate(t.speed)}</span></div>` +
          `${bar(clamp(t.ratio / 3 * 100, 2, 100), "var(--pink)", true)}<div class="muted" style="font-size:11.5px;font-weight:700">ratio ${t.ratio}</div></div>`).join("") + `</div>`;
      }
      return h;
    },
  },

  sonarr: { deps: ["sonarr"], render: () => arrCard("sonarr", "Sonarr", "shows") },
  radarr: { deps: ["radarr"], render: () => arrCard("radarr", "Radarr", "movies") },

  dlstack: {
    deps: ["prowlarr", "gluetun", "qbittorrent", "publicip"],
    render() {
      const P = D("prowlarr"), G = S.gluetun, Q = D("qbittorrent");
      let h = `<div class="dlrow">`;
      if (P) {
        const bad = P.failing.length;
        h += `<div><span class="blob" style="background:${bad ? "var(--peach)" : "var(--mint)"}"><svg viewBox="0 0 24 24" fill="${FACE}"><circle cx="11" cy="11" r="6" fill="none" stroke="${FACE}" stroke-width="2.6"/><path d="M15.5 15.5l4 4" stroke="${FACE}" stroke-width="2.6" stroke-linecap="round"/></svg></span>` +
          `<div><div class="k">${link(P.href, "Prowlarr")}</div><div class="v">${link(P.indexers_href, `${P.enabled - bad}/${P.enabled} indexers happy${bad ? ` · resting: ${P.failing.map(f => esc(f.name)).join(", ")}` : ""}`)}</div></div></div>`;
      }
      if (G) {
        h += `<div><span class="blob" style="background:${G.ok ? "var(--mint)" : "var(--coral)"}"><svg viewBox="0 0 24 24"><path d="M12 3l7 3v5c0 4.5-3 8-7 10-4-2-7-5.5-7-10V6z" fill="${FACE}"/></svg></span>` +
          `<div><div class="k">${link((G.d || {}).href, "VPN")}</div><div class="v">${G.ok ? `connected${(G.d || {}).public_ip ? ` · exit IP ${esc(G.d.public_ip)}` : ""}` : "status unavailable"}</div></div></div>`;
      }
      if (Q) {
        h += `<div><span class="blob" style="background:var(--sky)"><svg viewBox="0 0 24 24"><path d="M4 15a8 8 0 0 1 16 0" stroke="${FACE}" stroke-width="2.6" fill="none" stroke-linecap="round"/><path d="M12 15l4-4" stroke="${FACE}" stroke-width="2.6" stroke-linecap="round"/></svg></span>` +
          `<div><div class="k">session totals</div><div class="v">↓ ${bytes(Q.session_dl)} · ↑ ${bytes(Q.session_up)}</div></div></div>`;
      }
      return h + `</div>`;
    },
  },

  storage: {
    // every server's disks as the same drive tile, grouped per server; groups pack into a shared
    // column grid (deps are filled in once the host list is known, see setupHosts)
    deps: ["storage"],
    render() {
      const T = D("storage");
      const groups = storageHosts().map(storageGroup).filter(g => g.disks.length);
      if (!groups.length) return skel;
      return `<div class="stor">` + groups.map(g => {
        const free = g.disks.reduce((a, d) => a + (d.free || 0), 0), size = g.disks.reduce((a, d) => a + (d.size || 0), 0);
        const used = size - free, n = Math.min(g.disks.length, 6), acc = `var(--${hostOf(g.id).color || "butter"})`;
        let h = `<div class="sg n${n}" style="--acc:${acc}" data-key="${g.id}"><div class="sg-h">` +
          `<b>${esc(g.I.name || hostOf(g.id).name || g.id)}</b><span title="${g.disks.length} disk${g.disks.length === 1 ? "" : "s"}">${bytes(free)} free of ${bytes(size, 0)}</span>` +
          (g.I.href ? go(g.I.href) : "") + `</div>`;
        if (g.pool) h += `<div class="sg-pool"><span class="lbl">${esc(T.name || "media pool")}</span><b>${bytes(g.pool.used)} <small>of ${bytes(g.pool.total)}</small></b>` +
          `<span class="sg-free">${bytes(g.pool.free)} free</span>${bar(g.pool.percent, "var(--butter)")}</div>`;
        else h += `<div class="sg-pool slim">${bar(size ? used / size * 100 : 0, acc, true)}</div>`;
        return h + g.disks.map(d => driveTile(d, acc, hostOf(g.id).color)).join("") + `</div>`;
      }).join("") + `</div>`;
    },
  },

  uptime: {
    deps: ["uptime"],
    render() {
      const U = D("uptime");
      if (!U) return skel;
      const groups = {};
      for (const r of U.rows) (groups[r.group] = groups[r.group] || []).push(r);
      const pkey = range === "d1" ? "p1" : "p7";
      const all = U.rows.map(r => r[pkey]).filter(x => x != null);
      const avg = all.length ? all.reduce((a, b) => a + b, 0) / all.length : null;
      const down = U.rows.filter(r => r.up === false), hiddenDown = Math.max(0, (U.down || 0) - down.length);
      let h = `<div class="uhead"><div class="big">${avg != null ? avg.toFixed(avg >= 99.995 ? 0 : 2) : "–"}<small>% avg ${range === "d1" ? "24h" : "7d"}</small></div>` +
        (down.length || hiddenDown ? down.map(r => `<span class="pill coral">${esc(r.name)} down ${ago(r.since)}</span>`).join("") +
          (hiddenDown ? `<span class="pill coral">${hiddenDown} service${hiddenDown > 1 ? "s" : ""} down</span>` : "")
          : `<span class="pill mint" title="every check answered on its last try">all ${U.total} up ♡</span>`) + `</div>`;
      const spanLabel = range === "d1" ? 30 * 60 : 4 * 3600;
      h += `<div class="ugroups">` + Object.entries(groups).map(([g, rows]) => `<div class="ugroup"><span class="lbl">${esc(g)}</span>` +
        rows.map(r => {
          const bars = r[range] || [];
          const n = bars.length;
          const now = Date.now();
          const cells = bars.map((b, i) => {
            const t = new Date(now - (n - 1 - i) * spanLabel * 1000);
            const tip = `${dayLabel(t)} ${clockTime(t)} · ${b == null ? "no data" : (b * 100).toFixed(b === 1 ? 0 : 1) + "% up"}`;
            return `<i class="${b == null ? "n" : b >= .999 ? "" : b >= .95 ? "w" : "b"}" title="${esc(tip)}"></i>`;
          }).join("");
          const p = r[pkey];
          const nm = webHref(r.href) ? `<a href="${esc(r.href)}" target="_blank" rel="noopener">${esc(r.name)}</a>` : esc(r.name);
          return `<div class="urow" data-key="${esc(r.id)}" title="${r.up ? `up · ${r.ms} ms` : `down since ${ago(r.since)} · ${esc(r.code)}`}">` +
            `<span class="udot ${r.up == null ? "unk" : r.up ? "" : "down"}"></span><span class="nm">${nm}${r.up && r.ms != null ? `<small>${r.ms}ms</small>` : ""}</span>` +
            `<span class="ubars">${cells}</span><span class="upct${p != null && p < 99 ? " lo" : ""}">${p == null ? "–" : p.toFixed(p >= 99.995 ? 0 : 1) + "%"}</span></div>`;
        }).join("") + `</div>`).join("") + `</div>`;
      return h;
    },
  },

  conn: {
    deps: [],
    render() {
      return `<span class="conn${connected ? "" : " off"}"><i></i>${connected ? "live" : "reconnecting…"}</span>`;
    },
  },
};

function arrCard(key, title, noun, mini) {   // mini (folded on phones): 2 queue items + the next 3 on the calendar
  const A_ = D(key);
  if (!A_) return skel;
  let h = mini ? "" : `<div class="card-h"><div><div class="t">${title}</div><div class="sub">${link(A_.queue_href, `${A_.queued} in queue`)} · ${link(A_.missing_href, `${A_.missing} ${noun} missing`)}</div></div>${go(A_.href)}</div>`;
  if (A_.queue.length) {
    h += `<div class="list" style="margin-top:0;margin-bottom:6px">` + A_.queue.slice(0, mini ? 2 : 4).map(q =>
      A(q.href || A_.queue_href, "li", `<div class="top"><b>${esc(q.title)} <span class="muted">${esc(q.sub)}</span></b>` +
      `<span${q.warn ? ' style="color:var(--peach)"' : ""}>${q.warn ? esc(human(q.status)) : `${q.progress}%`}</span></div>${bar(q.progress, q.warn ? "var(--peach)" : "var(--acc)", true)}`, ` data-key="${esc(q.title + q.sub)}"`)).join("") + `</div>`;
  }
  const up = (A_.upcoming || []).filter(u => u.at);
  if (up.length) {
    h += `<div class="cal">`;
    let last = "";
    for (const u of up.slice(0, mini ? 3 : A_.queue.length ? 4 : 6)) {
      const t = new Date(u.at), lab = dayLabel(t);
      if (lab !== last) { h += `<div class="day">${esc(lab)}</div>`; last = lab; }
      const img = u.poster ? `<img src="${esc(u.poster)}" alt="" loading="lazy">` : `<div class="poster ph">${esc((u.title || "?")[0])}</div>`;
      h += A(u.href, `ep${u.has ? " has" : ""}`, `${img}<div class="x"><b>${esc(u.title)}</b><span>${esc(u.sub)}</span></div>` +
        `<time>${u.has ? "✓ got it" : key === "sonarr" ? clockTime(t) : ""}</time>`,
        ` title="${esc(`${u.title}${u.sub ? ` — ${u.sub}` : ""}\n${key === "sonarr" ? "airs" : "releases"} ${fullTime(t)}\n${u.has ? "already downloaded" : "not downloaded yet"} · opens ${key === "sonarr" ? "Sonarr" : "Radarr"}`)}"`);
    }
    h += `</div>`;
  } else if (!mini) {
    h += `<div class="muted" style="font-size:13px;font-weight:700">nothing on the calendar</div>`;
  }
  return h;
}

// ------------------------------------------------------------ home + upkeep cards
function weatherIcon(code, day = 1, size = 40) {
  const sun = `<g class="rays-sm" fill="#ffe59a">${Array.from({ length: 8 }, (_, i) => `<rect x="31" y="6" width="2.6" height="6" rx="1.3" transform="rotate(${i * 45} 32 26)"/>`).join("")}</g><circle cx="32" cy="26" r="9.5" fill="#ffe59a"/>`;
  const moon = `<path d="M38 14a12 12 0 1 0 6 18 10 10 0 0 1-6-18z" fill="#ffe59a"/>`;
  const cloud = (y = 0, c = "#e8e6ff") => `<path d="M18 ${44 + y}h28a8 8 0 0 0 0-16 11 11 0 0 0-21-3 8 8 0 0 0-7 19z" fill="${c}"/>`;
  const drops = `<path d="M24 50l-2 6M33 50l-2 6M42 50l-2 6" stroke="#9fd4ff" stroke-width="3" stroke-linecap="round" class="rain"/>`;
  const flakes = `<g fill="#fff" class="rain"><circle cx="23" cy="53" r="2"/><circle cx="33" cy="56" r="2"/><circle cx="43" cy="53" r="2"/></g>`;
  const bolt = `<path d="M34 46l-5 9h5l-3 7 8-11h-5l3-5z" fill="#ffe59a"/>`;
  const fog = `<path d="M16 50h32M20 56h24" stroke="#c6c3e6" stroke-width="3" stroke-linecap="round"/>`;
  let g;
  if (code === 0) g = day ? sun : moon;
  else if (code <= 2) g = (day ? sun : moon) + cloud(4);
  else if (code === 3) g = cloud(-2, "#d9d6f2");
  else if (code <= 48) g = cloud(-4, "#d9d6f2") + fog;
  else if (code <= 67 || (code >= 80 && code <= 82)) g = cloud(-6, "#cfd9f2") + drops;
  else if (code <= 77 || code === 85 || code === 86) g = cloud(-6) + flakes;
  else g = cloud(-6, "#c9c4e8") + bolt;
  return `<svg class="wxi" viewBox="0 0 64 64" width="${size}" height="${size}">${g}</svg>`;
}

function babyMascot() {
  return `<svg class="mascot" viewBox="0 0 64 64"><g class="bob"><circle cx="32" cy="34" r="20" fill="#ffd9c4"/>` +
    `<path d="M30 14q2-6 7-4" stroke="#c99a7a" stroke-width="3" fill="none" stroke-linecap="round"/>` +
    `<path d="M24 33q3 3 6 0M34 33q3 3 6 0" stroke="${FACE}" stroke-width="2.6" fill="none" stroke-linecap="round"/>` +
    `<ellipse cx="22" cy="40" rx="3.6" ry="2.2" fill="#ff8fb0" opacity=".7"/><ellipse cx="42" cy="40" rx="3.6" ry="2.2" fill="#ff8fb0" opacity=".7"/>` +
    `<path d="M29 42q3 3 6 0" stroke="${FACE}" stroke-width="2.4" fill="none" stroke-linecap="round"/></g>` +
    `<path class="spark-star" d="M54 10l1.2 2.8 2.8 1.2-2.8 1.2L54 18l-1.2-2.8-2.8-1.2 2.8-1.2z" fill="#ffb0cf"/></svg>`;
}

// iPhone/iPad (iPadOS reports as Mac with touch): Baby Buddy links open the Companion app.
const IOS = /iPhone|iPad|iPod/.test(navigator.userAgent) || (/Macintosh/.test(navigator.userAgent) && navigator.maxTouchPoints > 1);
// iPhone/iPad: Jellyfin links open the Jellyfin app (org.jellyfin.expo://) and fall back to the website
// when it isn't installed. The app takes no deep links, so it opens where it was, not on the item.
// Each device remembers the answer: "app" once the page got hidden by the app opening, "web" (for 30
// days) once the attempt failed: nothing happened within 2.5 s, or focus came back without the page
// ever hiding (the "address is invalid" alert, or Cancel on Safari's "Open in Jellyfin?").
const JF_APP = "org.jellyfin.expo://";
document.addEventListener("click", e => {
  const a = IOS && !e.defaultPrevented && e.target.closest && e.target.closest("a[href]");
  const jf = a && (D("jellyfin") || {}).href;
  if (!jf || a.href.split("/")[2] !== jf.split("/")[2]) return;
  const seen = localGet("nook.jfApp");
  if (seen && seen !== "app" && Date.now() - +seen < 30 * 864e5) return;   // no app here: normal link
  e.preventDefault();
  if (seen === "app") { location.href = JF_APP; return; }
  const web = a.href;
  let blurred = false;
  const done = ok => {
    clearTimeout(t);
    removeEventListener("blur", onBlur); removeEventListener("focus", onFocus);
    document.removeEventListener("visibilitychange", onVis);
    localSet("nook.jfApp", ok ? "app" : String(Date.now()));
    if (!ok) location.href = web;   // same tab: a new tab from a timer would be popup-blocked
  };
  const onVis = () => { if (document.visibilityState === "hidden") done(true); };
  const onBlur = () => { blurred = true; };
  const onFocus = () => setTimeout(() => { if (document.visibilityState === "visible") done(false); }, 300);
  const t = setTimeout(() => { if (!blurred && document.visibilityState === "visible") done(false); }, 2500);
  document.addEventListener("visibilitychange", onVis);
  addEventListener("blur", onBlur); addEventListener("focus", onFocus);
  location.href = JF_APP;
});
const PASTELS = ["var(--pink)", "var(--sky)", "var(--mint)", "var(--butter)", "var(--peach)", "var(--lilac)"];
const userColor = name => PASTELS[[...String(name)].reduce((a, c) => (a * 31 + c.charCodeAt(0)) >>> 0, 7) % PASTELS.length];
let actScope = localGet("nook.actScope") || "others";
const agoText = s => (s == null ? "–" : s < 60 ? "just now" : `${dur(s)} ago`);
function babyAge(birth) {
  if (!birth) return "";
  const days = Math.floor((Date.now() - new Date(birth + "T00:00:00")) / 86400000);
  return days < 14 ? `${days} days old` : days < 120 ? `${Math.floor(days / 7)} weeks, ${days % 7} days` : `${Math.floor(days / 30.4)} months`;
}

// "this week" items: new episodes (Sonarr) + movie releases (Radarr) (null until there's data)
function agendaList() {
  const items = [];
  for (const u of (D("sonarr") || {}).upcoming || []) if (!u.has) items.push({ at: u.at, kind: "sky", title: u.title, sub: u.sub, href: u.href, img: u.poster });
  for (const u of (D("radarr") || {}).upcoming || []) if (!u.has) items.push({ at: u.at, kind: "butter", title: u.title, sub: u.sub, href: u.href, img: u.poster });
  if (!D("sonarr") && !D("radarr")) return null;
  const now = Date.now(), week = now + 7 * 86400000;
  return items.filter(i => i.at && new Date(i.at) > now - 3 * 3600000 && new Date(i.at) < week).sort((a, b) => new Date(a.at) - new Date(b.at));
}

function containerRow(host, c, canRestart) {
  const bad = c.health === "unhealthy" || c.state === "restarting" || (c.state === "exited" && c.exit);
  const dot = c.state !== "running" ? (bad ? "down" : "unk") : c.health === "unhealthy" ? "down" : "";
  const btn = canRestart && c.state !== "exited" ? `<button class="mini-btn" data-restart="${esc(host)}|${esc(c.name)}" title="restart ${esc(c.name)}">↻</button>` : "";
  const tip = `${c.name} on ${host} — ${c.state}${c.health ? `, ${c.health}` : ""}${c.status ? ` (${c.status})` : ""}${c.image ? `\nimage ${c.image}` : ""}`;
  return `<div class="crow${bad ? " bad" : ""}" data-key="${esc(c.name)}" title="${esc(tip)}"><span class="udot ${dot}"></span><b>${esc(c.name)}</b>` +
    `<span class="muted">${esc(c.health === "unhealthy" ? "unhealthy · " + c.status : c.status)}</span>${btn}</div>`;
}

Object.assign(CARDS, {
  alerts: {
    deps: ["alerts"],
    render() {
      const A_ = D("alerts");
      if (!A_ || !A_.active.length) return "";
      const crit = A_.active.some(a => a.severity === "critical");
      return `<div class="alertbox ${crit ? "crit" : "warn"}"><div class="ab-h">${chipMascot(crit ? "#ff8f9a" : "#ffbfa0", 90, 90)}` +
        `<div><div class="t">${A_.active.length} thing${A_.active.length > 1 ? "s" : ""} need${A_.active.length > 1 ? "" : "s"} a hug</div>` +
        `<div class="sub">${A_.delivery ? "your phone was pinged" : "phone alerts not configured"}</div></div></div>` +
        `<div class="ab-list">` + A_.active.map(a => `<div class="ab-row" data-key="${esc(a.id)}"><span class="pill ${a.severity === "critical" ? "coral" : "peach"}">${a.severity}</span>` +
          `<b>${esc(a.title)}</b><span class="muted">${esc(a.detail || "")} · ${ago(a.since)}</span></div>`).join("") + `</div></div>`;
    },
    after(el) { el.hidden = !el.innerHTML.trim(); },
  },

  "wx-mini": {
    deps: ["weather", "weather.x"],
    render() {
      const W = myWeather();
      if (!W) return "";
      return `<a class="lnk wxm" href="#home" title="${esc(W.place)}: ${esc(W.text)}">${weatherIcon(W.code, W.day, 30)}<span>${Math.round(W.temp)}°</span></a>`;
    },
  },

  baby: {
    deps: ["babybuddy"],
    render(mini) {   // mini (folded on phones): the feeding banner + the three tiles
      const B = D("babybuddy");
      if (!B) return skel;
      const L = IOS && B.app ? B.app : (B.links || {});
      const home = IOS && B.app ? B.app.home : B.href;
      const f = B.feed || {}, c = B.change || {}, sl = B.sleep || {};
      const tile = (href, label, big, sub, color, tip) => A(href, "btile", `<span class="lbl">${label}</span><b style="color:${color}">${big}</b><span class="muted">${sub}</span>`, tip ? ` title="${esc(tip)}"` : "");
      const when = s => (s == null ? "" : fullTime(Date.now() - s * 1000));
      const diaper = [c.wet && "wet", c.solid && "solid"].filter(Boolean).join(" + ") || "dry";
      const Fn = B.feeding, fnFor = Fn && Math.max(0, Date.now() / 1000 - Fn.since);   // running feed timer
      let h = mini ? "" : `<div class="card-h">${babyMascot()}<div><div class="t">${esc(B.child || "baby")}</div><div class="sub">${esc(babyAge(B.birth))}${IOS && B.app ? " · opens the app" : ""}</div></div>${go(home)}</div>`;
      if (Fn) h += A(L.timers, "bfeed", `<span class="bf-dot"></span><span class="bf-x"><b>feeding now</b>` +
          `<span>since ${esc(clockTime(new Date(Fn.since * 1000)))}${Fn.gap ? ` · ${esc(dur(Fn.gap))} after the last feed` : ""}</span></span>` +
          `<span class="bf-t">${fnFor < 60 ? "<1m" : esc(dur(fnFor))}</span>`,
        ` title="${esc(`${Fn.name || "feeding"} timer running since ${fullTime(Fn.since)}`)}"`);
      h += `<div class="btiles">` +
        tile(L.feedings, Fn ? "feed before" : "last fed", agoText(f.ago).replace(" ago", ""),
          `${esc((f.sides || []).join(" → "))}${f.minutes ? ` · ${f.minutes}m` : ""}${f.amount ? ` · ${f.amount}` : ""}`, "var(--pink)",
          `last feed started ${when(f.ago)}${(f.sides || []).length ? `\n${(f.sides || []).join(" → ")}` : ""}${f.minutes ? ` · ${f.minutes} min` : ""}`) +
        tile(L.changes, "last diaper", agoText(c.ago).replace(" ago", ""), esc(diaper), "var(--sky)", `last diaper ${when(c.ago)} · ${diaper}`) +
        tile(L.sleep, sl.asleep ? "sleeping" : "last sleep", sl.asleep ? "now" : agoText(sl.ago).replace(" ago", ""), sl.duration ? `${esc(sl.duration.replace(/^0(\d):/, "$1:").replace(/:\d\d$/, ""))} long` : "", "var(--lilac)",
          sl.asleep ? "asleep right now" : `last sleep ended ${when(sl.ago)}${sl.duration ? ` · ${sl.duration} long` : ""}`) + `</div>`;
      if (mini) return h;
      const T = B.tl || {}, x = a => `${(100 - clamp(a, 0, 86400) / 864).toFixed(2)}%`;
      const nowH = new Date().getHours();
      h += `<div class="btl"><div class="btl-row" title="sleep">${(T.sleeps || []).map(([a, b]) => `<i class="sl" style="left:${x(a)};right:${(clamp(b, 0, 86400) / 864).toFixed(2)}%"></i>`).join("")}</div>` +
        `<div class="btl-row" title="feeds">${(T.feeds || []).map(([a, b]) => `<i class="fd" style="left:${x(a)};width:max(5px,${((a - (b || a)) / 864).toFixed(2)}%)"></i>`).join("")}` +
          `${Fn ? `<i class="fd live" style="left:${x(fnFor)};right:0;min-width:5px"></i>` : ""}</div>` +
        `<div class="btl-row" title="diapers">${(T.changes || []).map(([a, solid]) => `<i class="dp${solid ? " solid" : ""}" style="left:${x(a)}"></i>`).join("")}</div>` +
        `<div class="btl-ax">${[24, 18, 12, 6, 0].map(hh => `<span>${hh ? `${((nowH - hh) % 24 + 24) % 24 % 12 || 12}${(((nowH - hh) % 24 + 24) % 24) < 12 ? "a" : "p"}` : "now"}</span>`).join("")}</div>` +
        // key in row order, with the same shapes + colours as the marks (diapers: wet = sky, dirty = butter)
        `<div class="btl-key"><span><i class="sl"></i>sleep</span><span><i class="fd"></i>feeds</span><span><i class="dp"></i>wet</span><span><i class="dp solid"></i>dirty</span></div></div>`;
      h += `<div class="muted" style="font-size:12.5px;font-weight:700;margin-top:10px">last 24h: ${B.feeds24} feeds${B.sides24 && B.sides24 !== B.feeds24 ? ` (${B.sides24} sides)` : ""} · ${B.changes24} diapers` +
        (B.timers.length ? ` · ⏱ ${B.timers.map(t => `${esc(t.name || "timer")} ${dur(t.ago)}`).join(", ")}` : "") + `</div>`;
      return h;
    },
    after(el) { el.classList.toggle("feeding", !!(D("babybuddy") || {}).feeding); },
  },

  weather: {
    deps: ["weather", "weather.x"],
    render() {
      const W = myWeather();
      if (!W) return skel;
      const today = W.days[0] || {};
      let h = `<div class="card-h"><div><div class="t">${esc(W.place || "weather")}</div><div class="sub">${esc(W.text)} · feels ${Math.round(W.feels)}°</div></div>${go(W.href)}</div>`;
      h += `<div class="wx-now">${weatherIcon(W.code, W.day, 74)}<div><div class="big">${Math.round(W.temp)}<small>${esc(W.unit)}</small></div>` +
        `<div class="muted" style="font-weight:700;font-size:13px">↑ ${Math.round(today.hi)}° ↓ ${Math.round(today.lo)}° · rain ${today.rain ?? 0}%</div></div></div>`;
      h += wxHours(W);
      if (W.sunrise && W.sunset) h += `<div class="muted wx-sun">☀︎ up ${clockTime(new Date(W.sunrise))} · down ${clockTime(new Date(W.sunset))}</div>`;
      h += `<div class="wx-days">` + W.days.slice(1, 6).map(d => {
        const t = new Date(d.date + "T12:00:00");
        return `<div title="${esc(d.text)} · rain ${d.rain}%"><span>${t.toLocaleDateString([], { weekday: "short" }).toLowerCase()}</span>${weatherIcon(d.code, 1, 30)}<b>${Math.round(d.hi)}°</b><span>${Math.round(d.lo)}°</span></div>`;
      }).join("") + `</div>`;
      return h;
    },
  },

  agenda: {
    deps: ["sonarr", "radarr"],
    render(mini) {   // mini (folded on phones): the next 3
      const list = agendaList();
      if (!list) return skel;
      if (mini && !list.length) return "";
      let h = mini ? "" : `<div class="card-h"><div><div class="t">this week</div><div class="sub">new episodes · movie drops</div></div></div>`;
      if (!list.length) return h + `<div class="muted" style="font-weight:700">a quiet week ✿</div>`;
      h += `<div class="cal">`;
      let last = "";
      for (const i of list.slice(0, mini ? 3 : 9)) {
        const t = new Date(i.at), lab = dayLabel(t);
        if (lab !== last) { h += `<div class="day">${esc(lab)}</div>`; last = lab; }
        const img = i.img ? `<img src="${esc(i.img)}" alt="" loading="lazy">` : `<div class="poster ph">${esc((i.title || "?")[0])}</div>`;
        const src = { sky: "new episode · Sonarr", butter: "movie release · Radarr" }[i.kind] || "";
        h += A(i.href, `ep agenda-${i.kind}`, `${img}<div class="x"><b>${esc(i.title)}</b><span>${esc(i.sub || "")}</span></div><time>${i.kind === "butter" ? "" : clockTime(t)}</time>`,
          ` title="${esc(`${i.title}${i.sub ? ` — ${i.sub}` : ""}\n${fullTime(t)}${src ? `\n${src}` : ""}`)}"`);
      }
      return h + `</div>`;
    },
  },

  backups: {
    deps: ["backrest"],
    render() {
      const B = D("backrest");
      if (!B) return skel;
      let h = `<div class="card-h"><div><div class="t">Backups</div><div class="sub">Backrest · restic</div></div>${go(B.href)}</div>`;
      for (const p of B.plans) {
        const ok = p.last_status === "success";
        h += `<div class="bplan" data-key="${esc(p.id)}"><div class="top"><b>${esc(p.id)}</b>` +
          `<span class="pill ${ok ? "mint" : p.last_status ? "coral" : ""}" title="${esc(`last backup ${p.last_status || "never ran"}${p.last_at ? ` · ${fullTime(p.last_at)}` : ""}`)}">${ok ? "✓ " : ""}${esc(p.last_status || "never")}${p.last_at ? ` · ${ago(p.last_at)} ago` : ""}</span></div>` +
          `<div class="bdots">${p.recent.map(r => `<i class="${r === "success" ? "" : "b"}" title="${esc(r)}"></i>`).join("")}</div>` +
          `<div class="muted" style="font-size:12px;font-weight:700">${p.ok30} ok${p.failed30 ? ` · <span style="color:var(--coral)">${p.failed30} failed</span>` : ""} in 30d · ${bytes(p.protected)} protected` +
          `${p.next ? ` · next ${p.next * 1000 > Date.now() ? "in " + dur(p.next - Date.now() / 1000) : "overdue"}` : ""}</div></div>`;
      }
      return h;
    },
  },

  containers: {
    deps: ["containers"],
    render() {
      const C = D("containers");
      if (!C) return skel;
      const names = Object.keys(C.hosts), rs = names.filter(n => C.hosts[n].can_restart);
      let h = `<div class="card-h"><div><div class="t">Containers</div><div class="sub">${esc(names.join(" + "))}${rs.length ? ` · restart works on ${esc(rs.join(", "))}` : ""}</div></div>${go(C.ui)}</div><div class="chosts">`;
      for (const [host, v] of Object.entries(C.hosts)) {
        if (v.error) { h += `<div><div class="lbl">${esc(host)}</div><div class="muted">can't reach its docker proxy</div></div>`; continue; }
        const live = v.list.filter(c => c.state !== "exited" || c.exit);
        const probs = v.list.filter(c => c.health === "unhealthy" || c.state === "restarting" || (c.state === "exited" && c.exit && c.recent));
        const stopped = v.list.length - v.running;
        h += `<div><div class="lbl" style="display:flex;justify-content:space-between">${esc(host)} <b style="color:var(--ink);letter-spacing:0">${v.running} running${stopped ? ` · ${stopped} stopped` : ""}</b></div>`;
        h += probs.length ? `<div class="cprobs">${probs.map(c => containerRow(host, c, v.can_restart)).join("")}</div>`
          : `<div class="pill mint" style="margin:4px 0 8px">all healthy ♡</div>`;
        h += `<details class="more" data-det="ctr-${esc(host)}"${openDetails["ctr-" + host] ? " open" : ""}><summary>all ${v.list.length} containers</summary><div class="clist">` +
          live.concat(v.list.filter(c => !live.includes(c))).map(c => containerRow(host, c, v.can_restart)).join("") + `</div></details></div>`;
      }
      return h + `</div>`;
    },
  },

  pushes: {
    deps: ["alerts"],
    render() {
      const A_ = D("alerts");
      if (!A_) return skel;
      const items = (A_.history || []).slice(0, 8);
      const icon = h => h.event === "resolved" ? "✓ resolved ·" : h.severity === "critical" ? "🔴" : h.severity === "warning" ? "🟠" : "";
      return `<div class="tsrow"><span class="k">recent pushes</span>` +
        (A_.quiet ? '<span class="pill lilac">quiet hours</span>' : "") +
        (items.length ? items.map(h => `<span class="tsdev" title="${esc(new Date(h.at * 1000).toLocaleString())}">${icon(h)}${icon(h) ? " " : ""}${esc(h.title)}<small>${ago(h.at)}</small></span>`).join("")
          : '<span class="muted" style="font-weight:700;font-size:13px">nothing yet — all quiet ♡</span>') + `</div>`;
    },
  },

  tailnet: {
    deps: ["tailscale"],
    render() {
      const T = D("tailscale");
      if (!T) return skel;
      return `<div class="tsrow"><a class="lnk k" href="${esc(T.admin)}" target="_blank" rel="noopener">Tailscale</a>` + T.devices.map(d => {
        const warn = d.key_days != null && d.key_days < 45;
        const tip = `${d.dns}${d.online ? "" : ` · offline ${d.seen_ago ? dur(d.seen_ago) : ""}`}${d.key_days != null ? ` · key expires in ${Math.round(d.key_days)} days` : " · key never expires"}`;
        return `<span class="tsdev${d.online ? "" : " off"}${d.server ? " srv" : ""}" title="${esc(tip)}"><span class="udot ${d.online ? "" : "down"}"></span>${esc(d.name)}` +
          `${!d.online ? `<small>off ${d.seen_ago ? dur(d.seen_ago) : ""}</small>` : warn ? `<small class="${d.key_days < 14 ? "hot" : ""}">key ${Math.round(d.key_days)}d</small>` : ""}</span>`;
      }).join("") + `</div>`;
    },
  },
});

// ------------------------------------------------------------ game server: who's online
// data from a small status sidecar next to the game server (game_server: in config.yaml; format in the README)
Object.assign(CARDS, {
  "game-meta": {
    deps: ["gameserver"],
    render() {
      const W = D("gameserver");
      if (!W || !W.server || W.server.state !== "up") return "";
      return `${W.online_now}${W.capacity ? `/${W.capacity}` : ""} online`;
    },
  },
  gameserver: {
    deps: ["gameserver"],
    render() {
      const W = D("gameserver");
      if (!W) return skel;
      const V = W.server || {}, up = V.state === "up";
      const pill = !up ? `<span class="pill coral">${V.state === "down" ? "server down" : "status unknown"}</span>`
        : W.online_now ? `<span class="pill mint"><span class="udot"></span>${W.online_now} playing</span>`
        : V.status === "paused" ? `<span class="pill lilac" title="paused while nobody is on; the world clock is stopped until someone joins">asleep · world paused</span>`
        : `<span class="pill lilac">nobody on</span>`;
      const ver = V.build ? `build ${esc(V.build)}${V.build_updated ? ` · updated ${ago(V.build_updated)} ago` : ""}` : "";
      let h = `<div class="gs"><div class="gs-h"><div><div class="t">${esc(V.world || W.name || "game server")}</div>` +
        `<div class="sub" title="${esc(ver)}">${esc([W.where, up && V.started ? `up ${dur(Date.now() / 1000 - V.started)}` : "", V.version ? `v${V.version}` : ""].filter(Boolean).join(" · "))}</div></div>${pill}</div>`;
      const ps = W.players || [];
      h += `<div class="gs-ppl">` + (!W.players ? `<span class="muted">${W.online_now || 0} online now</span>` : ps.length ? ps.map(p => {
        const tip = `${p.sessions} session${p.sessions === 1 ? "" : "s"} · ${dur(p.total_s)} total · ${dur(p.week_s)} this week`;
        return p.online
          ? `<span class="tsdev on" title="${esc(`on since ${fullTime(p.since)} · ${tip}`)}"><span class="udot"></span>${esc(p.name)}<small>${dur(Date.now() / 1000 - p.since)}</small></span>`
          : `<span class="tsdev" title="${esc(`last seen ${fullTime(p.last_seen)} · ${tip}`)}"><span class="udot unk"></span>${esc(p.name)}<small>${ago(p.last_seen)} ago</small></span>`;
      }).join("") : `<span class="muted">nobody has played yet</span>`) + `</div>`;
      const bits = [], today = W.today || {};
      if (V.last_save) bits.push(`saved ${ago(V.last_save)} ago`);
      if (today.play_s) bits.push(`${dur(today.play_s)} played today${today.players > 1 ? ` by ${today.players}` : ""}`);
      if (W.peak && W.peak.n > 1) bits.push(`record ${W.peak.n} at once`);
      if (up && V.cpu_pct != null) bits.push(`cpu ${Math.round(V.cpu_pct)}% · ram ${ibytes(V.mem)}`);
      if (ver) bits.push(ver);
      return h + `<div class="gs-meta muted">${bits.join(" · ")}</div></div>`;
    },
  },
});

// ------------------------------------------------------------ folded cards (phones)
// On phones each card has the same top row, closed or open: title · one-line status · key number · open
// link · chevron. Tapping that row opens or closes the card. Closed, a compact layer sits under it
// (MINI: the few things you check most); open, the full card (its own title is hidden, the row has it).
// Each device remembers which cards it opened. Tiny cards (vpn, tailnet, game server) never fold.
// PEEK[id]() → { t, s, v, tone, live, href } or null (no data yet): t title, s status, v the number on
// the right, tone a pastel for v ("coral" = needs a look), live a pulsing dot (happening right now).
const PHONE = matchMedia("(max-width: 720px)");
const openCards = new Set(JSON.parse(localGet("nook.open") || "[]"));
const nowS = () => Date.now() / 1000;
const agoS = s => (s == null ? "–" : s < 60 ? "just now" : `${dur(s)} ago`);
// one compact row: [thumb] title / sub [who chip] right. th, who are html (thumbnails + person chips as on the full cards)
const mrow = (href, title, sub, right, rightColor, th = "", who = "") => A(href, "mrow", `${th}<span class="mr-x"><b>${title}</b>${sub ? `<span>${sub}</span>` : ""}</span>` +
  (right || who ? `<span class="mr-v${who ? " who" : ""}"${rightColor ? ` style="color:${rightColor}"` : ""}>${who}${right ? `<span>${right}</span>` : ""}</span>` : ""));
const uchip = name => name ? `<span class="uchip" style="--u:${userColor(name)}">${esc(name)}</span>` : "";
// Jellyfin poster thumb (falls back to a letter tile, and joins the bad-image retry via data-img)
const jfThumb = (img, logo, title, live) => logo ? `<img class="poster logo" src="${esc(logo)}" alt="" loading="lazy">`
  : !img || isBad(img) ? `<div class="poster ph">${live ? "TV" : esc((title || "?")[0])}</div>` : `<img class="poster" src="/img/jf/${esc(img)}" alt="" loading="lazy" data-img="${esc(img)}">`;
const PEEK = {
  baby() {
    const B = D("babybuddy");
    if (!B) return null;
    const Fn = B.feeding, href = IOS && B.app ? B.app.home : B.href;
    if (Fn) return { t: B.child || "baby", s: `feeding now · since ${clockTime(new Date(Fn.since * 1000))}`, v: dur(Math.max(60, nowS() - Fn.since)), tone: "pink", live: true, href };
    return { t: B.child || "baby", s: `${babyAge(B.birth)} · 24h: ${B.feeds24} feeds, ${B.changes24} diapers`, href };
  },
  weather() {
    const W = myWeather();
    if (!W) return null;
    const d = W.days[0] || {};
    return { t: W.place || "weather", s: `${W.text} · ↑ ${Math.round(d.hi)}° ↓ ${Math.round(d.lo)}° · rain ${d.rain ?? 0}%`, v: `${Math.round(W.temp)}°`, tone: "sky", href: W.href };
  },
  agenda() {
    const L = agendaList();
    if (!L) return null;
    return { t: "this week", s: L.length ? `${L.length} games, episodes + movie drops` : "a quiet week ✿" };
  },
  jellyfin() {
    const J = D("jellyfin");
    if (!J) return null;
    const p = J.playing;
    return { t: "Jellyfin", s: p.length ? `${p.length} watching now` : "nobody's watching",
      v: p.length ? `${p.length} ▶` : "", tone: "lilac", live: p.length > 0, href: J.href };
  },
  jfactivity() {
    const J = D("jfactivity");
    if (!J) return null;
    const me = P().jellyfin_user || J.me;
    return { t: "recently watched", s: actScope === "others" && me ? `everyone but ${me}` : "everyone" };
  },
  jellyseerr() {
    const J = D("jellyseerr");
    if (!J) return null;
    const c = J.count || {};
    return { t: "Requests", s: `${c.pending ? `${c.pending} waiting for ok` : "nothing to approve"} · ${c.processing ?? 0} on the way`,
      v: c.pending ? `${c.pending} to ok` : "", tone: "butter", href: J.href };
  },
  qbit() {
    const Q = D("qbittorrent");
    if (!Q) return null;
    return { t: "qBittorrent", s: `${Q.status === "connected" ? "connected" : Q.status} · ${Q.active} active · ↑ ${rate(Q.up)}`,
      v: Q.dl ? `↓ ${rate(Q.dl)}` : "", tone: Q.status === "connected" ? "mint" : "coral", href: Q.href };
  },
  sonarr: () => arrPeek("sonarr", "Sonarr", "shows"),
  radarr: () => arrPeek("radarr", "Radarr", "movies"),
  storage() {
    const T = D("storage");
    if (!T && !hostIds().some(id => D(`host.${id}.fs`))) return null;
    const full = hostIds().some(id => ((D(`host.${id}.fs`) || {}).disks || []).some(d => d.pct >= 90)) || (T && T.pool.percent >= 90);
    return { t: "disks", s: T ? `${T.name || "media pool"} ${Math.round(T.pool.percent)}% full` : "every server's disks", v: T ? `${bytes(T.pool.free)} free` : "", tone: full ? "coral" : "butter" };
  },
  uptime() {
    const U = D("uptime");
    if (!U) return null;
    const pk = range === "d1" ? "p1" : "p7", all = U.rows.map(r => r[pk]).filter(x => x != null);
    const avg = all.length ? all.reduce((a, b) => a + b, 0) / all.length : null, down = U.rows.filter(r => r.up === false);
    const nDown = Math.max(down.length, U.down || 0);
    return { t: "checks", s: nDown ? (down.length ? down.map(r => `${r.name} down ${ago(r.since)}`).join(" · ") : `${nDown} down`) : `all ${U.total} up ♡ · avg ${range === "d1" ? "24h" : "7d"}`,
      v: nDown ? `${nDown} down` : avg != null ? `${avg.toFixed(avg >= 99.995 ? 0 : 2)}%` : "", tone: nDown ? "coral" : "mint" };
  },
  backups() {
    const B = D("backrest");
    if (!B) return null;
    const plans = B.plans, bad = plans.filter(p => p.last_status && p.last_status !== "success");
    return { t: "Backups", s: bad.length ? `${bad.map(p => p.id).join(", ")} failed` : "Backrest · restic", v: bad.length ? "failed" : "all ok", tone: bad.length ? "coral" : "mint", href: B.href };
  },
  containers() {
    const C = D("containers");
    if (!C) return null;
    let probs = 0;
    const parts = Object.entries(C.hosts).map(([h, v]) => {
      if (v.error) { probs++; return `${h} unreachable`; }
      probs += v.list.filter(c => c.health === "unhealthy" || c.state === "restarting" || (c.state === "exited" && c.exit && c.recent)).length;
      return `${h} ${v.running}`;
    });
    return { t: "Containers", s: `running: ${parts.join(" · ")}`, v: probs ? `${probs} need a look` : "all healthy", tone: probs ? "coral" : "mint", href: C.ui };
  },
  pushes() {
    const A_ = D("alerts");
    return A_ ? { t: "recent pushes", s: A_.quiet ? "quiet hours" : A_.delivery ? "phone alerts on" : "phone alerts not configured" } : null;
  },
};
function hostPeek(id) {
  const L = D(`host.${id}.live`), I = D(`host.${id}.info`) || {};
  if (!L) return null;
  const hot = I.temp != null && I.temp >= (I.temp_crit || 100) - 12;
  return { t: I.name || id, s: [I.role, I.uptime && `up ${uptimeText(I.uptime)}`, `↓ ${rate(L.rx)} ↑ ${rate(L.tx)}`].filter(Boolean).join(" · "),
    v: hot ? "running hot" : L.cpu >= 90 ? "busy" : "", tone: "coral", href: I.href };   // the meters below show cpu/mem/temp
};
function arrPeek(key, title, noun) {
  const A_ = D(key);
  if (!A_) return null;
  const warn = A_.queue.some(q => q.warn);
  return { t: title, s: `${A_.queued} in queue · ${A_.missing} ${noun} missing`, v: warn ? "stuck" : A_.queued ? `${A_.queued} ↓` : "",
    tone: warn ? "peach" : key === "sonarr" ? "sky" : "butter", href: A_.href };
}

// the compact layer under a closed card's row ("" = the row says it all)
const MINI = {
  baby: () => CARDS.baby.render(true),
  weather() { const W = myWeather(); return W ? wxHours(W) : ""; },
  agenda: () => CARDS.agenda.render(true),
  sonarr: () => arrCard("sonarr", "Sonarr", "shows", true),
  radarr: () => arrCard("radarr", "Radarr", "movies", true),
  jellyfin() {
    const J = D("jellyfin");
    if (!J) return "";
    if (J.playing.length) return J.playing.map(p => `<div class="mrow-w">` + mrow(p.href || J.href, esc(p.series || p.title),
      `${p.series ? esc(p.ep) : p.live ? "live tv" : esc(p.year || "")}${p.paused ? " · paused" : ""}${p.len ? ` · ${dur(p.len - p.pos)} left` : ""}`, "", "",
      jfThumb(p.img, null, p.title, p.live), uchip(p.user)) +
      (p.len ? bar(p.pos / p.len * 100, "var(--lilac)", true) : "") + `</div>`).join("");
    const L = (J.latest || []).slice(0, 2);
    return L.length ? `<span class="lbl">fresh on the shelf</span>` + L.map(i => mrow(i.href || J.href, esc(i.title), esc(i.sub || ""),
      i.at ? esc(dayLabel(new Date(i.at))) : "", "", jfThumb(i.img, null, i.title))).join("") : "";
  },
  jfactivity() {
    const J = D("jfactivity");
    if (!J) return "";
    const me = P().jellyfin_user || J.me, others = actScope === "others" && me;
    const rows = J.rows.filter(r => !others || r.user !== me).slice(0, 3);
    return rows.map(r => mrow(r.href || J.href, esc(r.title), `${r.sub ? esc(r.sub) + " · " : ""}${r.minutes}m${r.device ? ` · ${esc(r.device)}` : ""}`, `<time>${dur(r.ago)}</time>`, "",
      jfThumb(r.img, null, r.title), uchip(r.user))).join("") ||
      `<div class="muted mini-more">nobody's watched anything lately</div>`;
  },
  jellyseerr() {
    const J = D("jellyseerr");
    if (!J) return "";
    const st = { 2: ["pending", "butter"], 3: ["processing", "sky"], 4: ["partial", "lilac"], 5: ["ready", "mint"] };
    return (J.recent || []).slice(0, 3).map(r => { const x = st[r.status] || ["requested", "ink-3"];
      return mrow(r.href, esc(r.title || "…"), `<span style="color:var(--${x[1]})">● ${x[0]}</span>`, "", "",
        r.poster ? `<img class="poster" src="https://image.tmdb.org/t/p/w185${esc(r.poster)}" alt="" loading="lazy">` : `<div class="poster ph">${esc((r.title || "?")[0])}</div>`, uchip(r.by)); }).join("");
  },
  qbit() {
    const Q = D("qbittorrent");
    if (!Q) return "";
    if (!Q.downloading.length) return `<div class="muted mini-more">nothing downloading · ${Q.seeding_active} uploading</div>`;
    return `<div class="list">` + Q.downloading.slice(0, 3).map(t => `<div class="li"><div class="top"><b>${esc(t.name)}</b><span>${t.progress}%${t.eta && t.eta < 8640000 ? ` · ${dur(t.eta)}` : ""}</span></div>${bar(t.progress, "var(--mint)", true)}</div>`).join("") +
      `</div>` + (Q.downloading.length > 3 ? `<div class="muted mini-more">+${Q.downloading.length - 3} more</div>` : "");
  },
  storage() {
    const T = D("storage");
    return `<div class="smini">` + storageHosts().map(id => {
      const { I, disks } = storageGroup(id);
      if (!disks.length) return "";
      const free = disks.reduce((a, d) => a + (d.free || 0), 0), size = disks.reduce((a, d) => a + (d.size || 0), 0);
      return `<div><span class="lbl">${esc(I.name || hostOf(id).name || id)} <b>${bytes(free)} free</b></span>${bar(size ? (size - free) / size * 100 : 0, `var(--${hostOf(id).color || "butter"})`, true)}</div>`;
    }).join("") + `</div>`;
  },
  uptime() {
    const U = D("uptime");
    if (!U) return "";
    const groups = {};
    for (const r of U.rows) (groups[r.group] = groups[r.group] || []).push(r);
    return `<div class="umini">` + Object.entries(groups).map(([g, rows]) => `<span class="lbl">${esc(g)}</span><span class="ud">` +
      rows.map(r => `<span class="udot ${r.up == null ? "unk" : r.up ? "" : "down"}" title="${esc(r.name)}"></span>`).join("") + `</span>` +
      `<b${rows.some(r => r.up === false) ? ' style="color:var(--coral)"' : ""}>${rows.filter(r => r.up).length}/${rows.length}</b>`).join("") + `</div>`;
  },
  backups() {
    const B = D("backrest");
    return B ? B.plans.map(p => { const ok = p.last_status === "success";
      return mrow(B.href, esc(p.id), `${bytes(p.protected)} protected${p.next ? ` · next ${p.next * 1000 > Date.now() ? "in " + dur(p.next - nowS()) : "overdue"}` : ""}`,
        `${ok ? "✓ " : ""}${esc(p.last_status || "never")}${p.last_at ? ` · ${ago(p.last_at)} ago` : ""}`, `var(--${ok ? "mint" : "coral"})`); }).join("") : "";
  },
  containers() {
    const C = D("containers");
    if (!C) return "";
    return Object.entries(C.hosts).map(([host, v]) => {
      if (v.error) return "";
      const probs = v.list.filter(c => c.health === "unhealthy" || c.state === "restarting" || (c.state === "exited" && c.exit && c.recent));
      return probs.length ? `<div class="cprobs">${probs.map(c => containerRow(host, c, v.can_restart)).join("")}</div>` : "";
    }).join("");
  },
  pushes() {
    const A_ = D("alerts");
    const items = ((A_ && A_.history) || []).slice(0, 3);
    return items.map(h => mrow(null, `${h.event === "resolved" ? "✓ " : h.severity === "critical" ? "🔴 " : h.severity === "warning" ? "🟠 " : ""}${esc(h.title)}`,
      h.event === "resolved" ? "resolved" : "", `${ago(h.at)} ago`)).join("") || `<div class="muted mini-more">nothing yet — all quiet ♡</div>`;
  },
};
function hostMini(id) {
  const L = D(`host.${id}.live`), I = D(`host.${id}.info`) || {}, G = D(`host.${id}.gpu`), C = D(`host.${id}.ci`);
  if (!L) return "";
  const crit = I.temp_crit || 100;
  const m = (label, p, color, text) => `<div><span class="lbl">${label} <b>${text}</b></span>${bar(p, color, true)}</div>`;
  let h = `<div class="hmini">${m("cpu", L.cpu, `var(--${hostColor(id)})`, `${Math.round(L.cpu)}%`)}${m("memory", L.mem, "var(--lilac)", `${Math.round(L.mem)}%`)}` +
    (I.temp != null ? m("temp", I.temp / crit * 100, tempColor(I.temp, crit), `${Math.round(I.temp)}°C`) : I.root ? m("disk", I.root.pct, "var(--butter)", `${Math.round(I.root.pct)}%`) : "") + `</div>`;
  const extra = [];
  if (G && (G.video > 1 || G.render > 1)) extra.push(`${G.name || "iGPU"} busy · video ${Math.round(G.video)}%`);
  if (C) extra.push(`ci ${C.busy ? `${C.busy} of ${C.total} busy` : "all idle"}${C.queued ? ` · ${C.queued} queued` : ""}`);
  return h + (extra.length ? `<div class="muted mini-more">${esc(extra.join(" · "))}</div>` : "");
};

const isPh = (id, el) => PHONE.matches && PEEK[id] && el.classList.contains("card");
function topRow(id, el, down, open) {
  let p = null;
  try { p = PEEK[id](); } catch (e) { console.error("peek", id, e); }
  const t = p ? p.t : (el.dataset.title || id.replace(/^host-/, ""));
  if (p && p.t) el.dataset.title = p.t;
  const v = down ? "can't reach it" : p && p.v, tone = down ? "coral" : p && p.tone;
  return `<div class="fold-h" role="button" tabindex="0" data-fold="${esc(id)}" aria-expanded="${open}">` +
    `${p && p.live && !down ? '<span class="bf-dot fh-live"></span>' : '<span class="fh-dot"></span>'}` +
    `<span class="fh-x"><b>${esc(t)}</b><span>${esc(p ? p.s || "" : "loading…")}</span></span>` +
    `${v ? `<span class="fh-v"${tone ? ` style="color:var(--${tone})"` : ""}>${esc(v)}</span>` : ""}${p && p.href ? go(p.href) : ""}<span class="fh-c" aria-hidden="true">${open ? "▴" : "▾"}</span></div>`;
}
function phoneCard(id, el, c, down) {   // the phone markup for a foldable card
  const open = openCards.has(id);
  el.classList.toggle("folded", !open);
  if (open) return topRow(id, el, down, true) + liftSvgs(c.render()) + `<button type="button" class="fold-x" data-fold="${esc(id)}" aria-expanded="true">show less ▴</button>`;
  let mini = "";
  try { mini = MINI[id] ? MINI[id]() : ""; } catch (e) { console.error("mini", id, e); }
  return topRow(id, el, down, false) + (mini && mini !== skel ? `<div class="mini">${liftSvgs(mini)}</div>` : "");
}
function setFold(id, open) {
  if (open) openCards.add(id); else openCards.delete(id);
  localSet("nook.open", JSON.stringify([...openCards]));
  dirty.add(id); schedule();
  const el = nodes[id];
  // closing a long card from its bottom: keep it on screen instead of leaving the page scrolled past it
  if (!open && el) requestAnimationFrame(() => { if (el.getBoundingClientRect().top < 0) el.scrollIntoView({ block: "start" }); });
}
document.addEventListener("click", e => {
  const b = e.target.closest && e.target.closest("[data-fold]");
  if (!b || e.target.closest("a")) return;   // the row's open-link opens, it doesn't toggle
  setFold(b.dataset.fold, b.getAttribute("aria-expanded") !== "true");
});
document.addEventListener("keydown", e => {
  const b = (e.key === "Enter" || e.key === " ") && e.target.matches && e.target.matches(".fold-h[data-fold]") && e.target;
  if (b) { e.preventDefault(); setFold(b.dataset.fold, b.getAttribute("aria-expanded") !== "true"); }
});
PHONE.addEventListener("change", () => { for (const id in PEEK) { dirty.add(id); if (nodes[id]) nodes[id].classList.remove("folded", "ph"); } schedule(); });

document.addEventListener("click", e => {
  const b = e.target.closest(".act-seg button");
  if (!b) return;
  actScope = b.dataset.scope; localSet("nook.actScope", actScope);
  dirty.add("jfactivity"); schedule();
});

// restart buttons (containers on docker hosts with restart: true)
document.addEventListener("click", async e => {
  const b = e.target.closest("[data-restart]");
  if (!b) return;
  const [host, name] = b.dataset.restart.split("|");
  if (!confirm(`Restart ${name} on ${host}?`)) return;
  b.disabled = true; b.classList.add("spinning");
  try {
    const r = await fetch("/api/containers/restart", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ host, name }) });
    toast(r.ok ? `${name} restarted ✓` : `couldn't restart ${name}`);
  } catch { toast(`couldn't restart ${name}`); }
  b.disabled = false; b.classList.remove("spinning");
});
function toast(msg) {
  const t = document.getElementById("toast");
  t.textContent = msg; t.hidden = false; t.classList.add("show");
  clearTimeout(toast.t); toast.t = setTimeout(() => { t.classList.remove("show"); setTimeout(() => (t.hidden = true), 300); }, 3200);
}

// ------------------------------------------------------------ DOM morphing
// Patch the live DOM toward new HTML so CSS transitions/animations survive.
const tpl = document.createElement("template");
// Remote posters/logos/character icons from these hosts are 500-2000 px originals shown at 18-64 px;
// a browser keeps each decoded at full size (~1-24 MB of tab memory apiece), so nook serves small copies.
const SMALL_IMG = /src="(https:\/\/(?:artworks\.thetvdb\.com)\/[^"]+)"/g;
const smallImgs = html => html.replace(SMALL_IMG, (_, u) => `src="/img/sm?u=${encodeURIComponent(u.replace(/&amp;/g, "&"))}"`);
function morphInner(el, html) {
  tpl.innerHTML = smallImgs(html);
  patchChildren(el, tpl.content);
}
function patchChildren(a, b) {
  const an = a.childNodes, bn = Array.from(b.childNodes);
  let i = 0;
  for (; i < bn.length; i++) {
    const x = an[i], y = bn[i];
    if (!x) { a.appendChild(y); continue; }
    if (x.nodeType !== y.nodeType || x.nodeName !== y.nodeName ||
        (x.nodeType === 1 && x.getAttribute("data-key") !== y.getAttribute("data-key"))) {
      a.replaceChild(y, x);
      continue;
    }
    if (x.nodeType === 3 || x.nodeType === 8) {
      if (x.nodeValue !== y.nodeValue) x.nodeValue = y.nodeValue;
      continue;
    }
    if (x.nodeName === "DETAILS") y.open = x.open;       // keep user-toggled state
    for (const at of Array.from(x.attributes)) if (!y.hasAttribute(at.name) && at.name !== "open") x.removeAttribute(at.name);
    for (const at of Array.from(y.attributes)) if (x.getAttribute(at.name) !== at.value) x.setAttribute(at.name, at.value);
    if (x.nodeName === "IMG" && x.src !== y.src) x.src = y.src;
    patchChildren(x, y);
  }
  while (an.length > bn.length) a.removeChild(a.lastChild);
}

// ------------------------------------------------------------ SVG lift (cheap animation in Safari)
// Safari/WebKit repaints a whole <svg> every frame while any element inside it animates. To keep that
// repaint cost low, every animated part of a mascot/icon is lifted into its own stacked <svg> layer inside a <span>, and the
// CSS animation moves to that span (transform/opacity on an HTML box = composited, no repaint).
// Paint order, pivot points (measured once per markup, cached), timing and delays are preserved.
const LIFT_RE = /class="[^"]*\b(?:blink|sweat|bob|wiggle|z|spin|spark-star|steam|rays|rays-sm|rain|float)\b/;
const LIFT_SEL = ".blink,.sweat,.bob,.wiggle,.z,.spin,.spark-star,.steam,.rays,.rays-sm,.rain,.float";
const liftCache = new Map();
let liftHost = null;
function liftSvgs(html) {
  if (!LIFT_RE.test(html)) return html;
  const t = document.createElement("template");
  t.innerHTML = html;
  let changed = false;
  for (const svg of t.content.querySelectorAll("svg:not(.spark)")) {
    if (!svg.querySelector(LIFT_SEL)) continue;
    const src = svg.outerHTML;
    let out = liftCache.get(src);
    if (out === undefined) {
      try { out = liftOne(svg, src); } catch (e) { console.warn("nook lift", e); out = null; }
      if (liftCache.size > 300) liftCache.delete(liftCache.keys().next().value);
      liftCache.set(src, out);
    }
    if (out) {
      const tt = document.createElement("template");
      tt.innerHTML = out;
      svg.replaceWith(tt.content);
      changed = true;
    }
  }
  return changed ? t.innerHTML : html;
}
function liftOne(svg0, src) {
  if (!liftHost) {   // hidden measuring room; class "celestial" so `.celestial .rays` rules apply too
    liftHost = document.createElement("div");
    liftHost.className = "celestial";
    liftHost.setAttribute("aria-hidden", "true");
    liftHost.style.cssText = "position:fixed;left:-3000px;top:0;width:1000px;height:1000px;overflow:hidden;visibility:hidden;pointer-events:none";
    document.body.appendChild(liftHost);
  }
  liftHost.innerHTML = src;
  const svg = liftHost.firstElementChild;
  const vbAttr = svg.getAttribute("viewBox");
  if (!vbAttr) return null;
  const vb = vbAttr.split(/[\s,]+/).map(Number);
  svg.style.cssText += `;width:${vb[2]}px;height:${vb[3]}px;`;   // 1 px per unit: % below = viewBox %
  const info = new Map();
  for (const el of svg.querySelectorAll(LIFT_SEL)) {
    const cs = getComputedStyle(el);
    if (!cs.animationName || cs.animationName === "none") continue;
    const props = new Set(el.getAnimations().flatMap(a => a.effect.getKeyframes().flatMap(k => Object.keys(k))));
    const anim = [cs.animationDuration, cs.animationTimingFunction, cs.animationDelay, cs.animationIterationCount,
      cs.animationDirection, cs.animationFillMode, cs.animationName].join(" ");
    const font = el.tagName === "text" ? `;font-size:${cs.fontSize}` : "";
    el.style.animation = "none";   // measure the pivot without the animation's own transform
    const [ox, oy] = cs.transformOrigin.split(" ").map(parseFloat);
    let pt;
    if (cs.transformBox === "fill-box") {
      const b = el.getBBox();
      pt = new DOMPoint(b.x + ox, b.y + oy).matrixTransform(el.getScreenCTM());
    } else {
      pt = new DOMPoint(ox, oy).matrixTransform(svg.getScreenCTM());
    }
    const r = svg.getBoundingClientRect();
    info.set(el, { anim, font, fade: props.has("opacity"), x: (pt.x - r.left) / r.width * 100, y: (pt.y - r.top) / r.height * 100 });
  }
  if (!info.size) return null;
  const par = svg.getAttribute("preserveAspectRatio");
  const layer = inner => `<svg viewBox="${vbAttr}"${par ? ` preserveAspectRatio="${par}"` : ""}>${inner}</svg>`;
  const open = (el, extra = "") => {
    let a = "";
    for (const at of el.attributes) if (at.name !== "style") a += ` ${at.name}="${esc(at.value)}"`;
    const st = (el.getAttribute("style") || "").replace(/animation:\s*none;?/, "").trim() + extra;
    return `<${el.tagName}${a}${st ? ` style="${esc(st)}"` : ""}>`;
  };
  const animated = [...info.keys()];
  function walk(node, chain) {
    const out = [];
    let run = "";
    const flushRun = () => {
      if (!run.trim()) { run = ""; return; }
      out.push(layer(chain.map(c => c[0]).join("") + run + chain.map(c => c[1]).reverse().join("")));
      run = "";
    };
    for (const ch of node.childNodes) {
      if (ch.nodeType === 3) { run += esc(ch.textContent); continue; }
      if (ch.nodeType !== 1) continue;
      const inf = info.get(ch);
      if (inf) {
        flushRun();
        const me = [open(ch, `;animation:none${inf.fade ? ";opacity:1" : ""}${inf.font}`), `</${ch.tagName}>`];
        out.push(`<span class="ly" style="animation:${inf.anim};transform-origin:${inf.x.toFixed(2)}% ${inf.y.toFixed(2)}%">` +
          walk(ch, chain.concat([me])).join("") + `</span>`);
      } else if (animated.some(k => ch.contains(k))) {
        flushRun();
        out.push(...walk(ch, chain.concat([[open(ch), `</${ch.tagName}>`]])));
      } else {
        run += ch.outerHTML;
      }
    }
    flushRun();
    return out;
  }
  const cls = svg0.getAttribute("class"), w = svg0.getAttribute("width"), h = svg0.getAttribute("height");
  const style = (w ? `width:${w}px;` : "") + (h ? `height:${h}px;` : "") + (svg0.getAttribute("style") || "");
  const body = walk(svg, []).join("");
  liftHost.innerHTML = "";
  return `<span class="lift${cls ? " " + cls : ""}"${style ? ` style="${esc(style)}"` : ""} aria-hidden="true">${body}</span>`;
}

// ------------------------------------------------------------ rendering
const nodes = {};
for (const el of document.querySelectorAll("[data-card]")) nodes[el.dataset.card] = el;
const dirty = new Set(Object.keys(CARDS));
let raf = 0;

function markDeps(key) {
  for (const [id, c] of Object.entries(CARDS)) if (c.deps.includes(key)) dirty.add(id);
  schedule();
}
function schedule() { if (!raf) raf = requestAnimationFrame(flush); }
function flush() {
  raf = 0;
  for (const id of dirty) {
    const el = nodes[id], c = CARDS[id];
    if (!el || !c) continue;
    // down badge: a card is "down" if its primary source failed
    const primary = c.deps[0], st = primary && S[primary];
    try {
      const ph = isPh(id, el);
      el.classList.toggle("ph", !!ph);
      morphInner(el, ph ? phoneCard(id, el, c, st && !st.ok) : liftSvgs(c.render()));
      if (c.after) c.after(el);
    } catch (e) {
      console.error(id, e);
    }
    if (el.classList.contains("card")) {
      if (st && !st.ok) { el.classList.add("is-down"); el.dataset.down = `can't reach it · ${st.err || "offline"}`; }
      else el.classList.remove("is-down");
    }
  }
  dirty.clear();
}

// ------------------------------------------------------------ live stream
let connected = false, es;
function apply(p) {
  S[p.k] = p;
  if (p.k === "meta") { setupHosts(); applyLayout(); greet(); }
  markDeps(p.k);
}
// host cards: one per configured server, in config order
function setupHosts() {
  const grid = document.getElementById("hosts"), ids = hostIds();
  if (!grid || grid.dataset.ids === ids.join(",")) return;
  grid.dataset.ids = ids.join(",");
  const span = ids.length <= 4 ? 12 / Math.max(ids.length, 1) : 4;
  grid.innerHTML = "";
  for (const id of ids) {
    const key = `host-${id}`, el = document.createElement("div");
    CARDS[key] = hostCard(id);
    PEEK[key] = () => hostPeek(id);
    MINI[key] = () => hostMini(id);
    el.className = `card c-${hostColor(id)} s${span} host`;
    el.dataset.card = key;
    grid.appendChild(el);
    nodes[key] = el;
    dirty.add(key);
  }
  CARDS.storage.deps = ["storage", ...ids.flatMap(id => [`host.${id}.fs`, `host.${id}.info`])];
  dirty.add("storage");
}
function connect() {
  es = new EventSource("/api/events");
  es.addEventListener("snapshot", e => { badImg.clear(); JSON.parse(e.data).forEach(apply); setConn(true); });
  es.onmessage = e => apply(JSON.parse(e.data));
  es.onopen = () => setConn(true);
  es.onerror = () => setConn(false);   // EventSource retries on its own
}
function setConn(v) { if (connected !== v) { connected = v; dirty.add("conn"); schedule(); } }

function greet() {
  const h = new Date().getHours();
  const part = h < 5 ? "up late" : h < 12 ? "good morning" : h < 17 ? "good afternoon" : h < 22 ? "good evening" : "good night";
  const name = P().name || (D("meta") || {}).greeting_name;
  document.getElementById("hello").innerHTML = `${part}${name ? `, <b>${esc(name)}</b>` : ""}`;
}
const DATE_FMT = new Intl.DateTimeFormat([], { weekday: "long", month: "long", day: "numeric" });
let tickLast = "";
function tick() {   // every second, but only touches the DOM when the minute changes (no per-second restyle/layout)
  const now = new Date();
  const t = clockTime(now);
  if (t !== tickLast) {
    const first = !tickLast;
    tickLast = t;
    const m = /^(.*?)(\s?[AP]M)$/i.exec(t);
    document.getElementById("clock").innerHTML = m ? `${esc(m[1])}<small>${esc(m[2].trim().toLowerCase())}</small>` : esc(t);
    document.getElementById("date").textContent = DATE_FMT.format(now);
    if (!first) { greet(); ["celestial", "uptime", "baby"].forEach(k => dirty.add(k)); schedule(); }
  }
}

document.querySelectorAll(".seg button").forEach(b => {
  b.classList.toggle("on", b.dataset.range === range);
  b.addEventListener("click", () => {
    range = b.dataset.range; localSet("nook.range", range);
    document.querySelectorAll(".seg button").forEach(x => x.classList.toggle("on", x === b));
    dirty.add("uptime"); schedule();
  });
});
document.addEventListener("toggle", e => {
  const d = e.target;
  if (!d.dataset || !d.dataset.det || openDetails[d.dataset.det] === d.open) return;
  openDetails[d.dataset.det] = d.open;
  const card = d.closest("[data-card]")?.dataset.card;   // cards may draw more inside while open
  if (card && CARDS[card]) { dirty.add(card); schedule(); }
}, true);

document.addEventListener("keydown", e => {
  if (e.key !== "Escape" || document.fullscreenElement || !pal.hidden) return;
  // Esc closes the innermost open thing: a nav menu, then the customize panel
  const menus = [document.getElementById("sc-menu"), document.getElementById("pf-menu")].filter(m => m && !m.hidden);
  if (menus.length) menus.forEach(m => (m.hidden = true));
  else if (!document.getElementById("cz").hidden) document.getElementById("cz").hidden = true;
});

// ------------------------------------------------------------ tooltips
// One nook-styled tooltip for every [title] on the page: appears fast next to the pointer, keeps line
// breaks, and opens on long-press on phones. Links without a title say where they go; the native
// tooltip is suppressed while ours shows (the title is parked in data-tip and put back after).
const tipEl = Object.assign(document.createElement("div"), { className: "ntip", hidden: true });
document.body.appendChild(tipEl);
let tipFor = null, tipT = 0;
// only when it says something you can't already see on the element
const tipWords = t => (String(t).toLowerCase().normalize("NFKD").match(/[a-z0-9]{2,}/g) || []);
function tipText(el) {
  const t = el.getAttribute("title") || el.dataset.tip || "";
  if (!t) return "";
  const seen = new Set(tipWords(el.innerText || el.textContent || ""));
  const words = tipWords(t);
  const fresh = words.filter(w => !seen.has(w) && !["the", "of", "on", "in", "at", "and", "for", "to"].includes(w));
  return fresh.length >= Math.max(1, words.length * 0.2) ? t : "";
}
function tipShow(el, x, y) {
  const t = tipText(el);
  if (!t) return;
  if (el.hasAttribute("title")) { el.dataset.tip = el.getAttribute("title"); el.removeAttribute("title"); }
  tipFor = el;
  tipEl.textContent = t;
  tipEl.hidden = false;
  const r = tipEl.getBoundingClientRect();
  tipEl.style.left = `${Math.max(8, Math.min(x + 14, innerWidth - r.width - 8))}px`;
  tipEl.style.top = `${y + 18 + r.height > innerHeight - 8 ? y - r.height - 10 : y + 18}px`;
}
function tipHide() {
  clearTimeout(tipT);
  if (tipFor && tipFor.dataset.tip && !tipFor.hasAttribute("title")) tipFor.setAttribute("title", tipFor.dataset.tip);
  tipFor = null;
  tipEl.hidden = true;
}
const tipTarget = el => el && el.closest && el.closest("[title], [data-tip]");
document.addEventListener("mouseover", e => {
  const el = tipTarget(e.target);
  if (el === tipFor) return;
  tipHide();
  if (!el || el.closest(".sparkwrap.hov")) return;   // charts have their own hover readout
  const { clientX: x, clientY: y } = e;
  if (el.hasAttribute("title")) { el.dataset.tip = el.getAttribute("title"); el.removeAttribute("title"); }   // no native tooltip
  tipFor = el;
  tipT = setTimeout(() => tipFor === el && tipShow(el, x, y), 180);
});
document.addEventListener("mousemove", e => {
  if (tipFor && !tipEl.hidden) {
    const r = tipEl.getBoundingClientRect();
    tipEl.style.left = `${Math.max(8, Math.min(e.clientX + 14, innerWidth - r.width - 8))}px`;
    tipEl.style.top = `${e.clientY + 18 + r.height > innerHeight - 8 ? e.clientY - r.height - 10 : e.clientY + 18}px`;
  }
}, { passive: true });
document.addEventListener("mouseout", e => { if (tipFor && !tipFor.contains(e.relatedTarget)) tipHide(); });
document.addEventListener("scroll", tipHide, { passive: true, capture: true });
let lpT = 0, lpEl = null;
document.addEventListener("touchstart", e => {   // long-press on phones
  tipHide();
  const el = tipTarget(e.target), t = e.touches[0];
  if (!el || !tipText(el)) return;
  lpEl = el;
  lpT = setTimeout(() => { tipShow(el, t.clientX, t.clientY - 40); el.dataset.lp = "1"; }, 500);
}, { passive: true });
document.addEventListener("touchmove", () => clearTimeout(lpT), { passive: true });
document.addEventListener("touchend", e => {
  clearTimeout(lpT);
  if (lpEl && lpEl.dataset.lp) { delete lpEl.dataset.lp; e.preventDefault(); setTimeout(tipHide, 2500); }   // a long-press shows info, doesn't follow the link
  lpEl = null;
});

// ------------------------------------------------------------ offscreen pause
// The compositor keeps ticking looping animations even when they're scrolled out of view; pause
// whole sections (and the header) while they're off screen, once the entrance pop has played.
setTimeout(() => {
  if (!("IntersectionObserver" in window)) return;
  const io = new IntersectionObserver(es => es.forEach(e => e.target.classList.toggle("offscreen", !e.isIntersecting)), { rootMargin: "200px 0px" });
  document.querySelectorAll("header.hero, section").forEach(el => io.observe(el));
}, 2000);

async function boot() {
  try {
    const r = await fetch("/api/me", { cache: "no-store" });
    if (r.ok) ME = await r.json();
  } catch { /* offline / old server: home layout */ }
  applyLayout();
  scRender();
  pfLabel();
  greet();
  tick();
  setInterval(tick, 1000);
  schedule();
  connect();
}
boot();

// ------------------------------------------------------------ customize panel ("make it yours")
const cz = { el: document.getElementById("cz"), body: document.getElementById("cz-body"), draft: null };
const SECTION_NAMES = { home: "home", game: "game server", media: "media", downloads: "downloads",
  servers: "servers", storage: "storage", upkeep: "upkeep", uptime: "uptime" };
function czSections() {
  const all = [...document.querySelectorAll("main > section[id]")].filter(x => !x.dataset.off).map(x => x.id).filter(id => SECTION_NAMES[id]);
  const order = (cz.draft.order || []).filter(id => all.includes(id));
  return order.concat(all.filter(id => !order.includes(id)));
}
function czCardName(el) {
  const t = el.querySelector(".card-h .t, .t");
  return (t && t.textContent.trim()) || el.dataset.card;
}
function czRender() {
  const d = cz.draft, hidden = new Set(d.hidden || []);
  const secs = czSections();
  let h = ME.id === "guest" ? `<div class="muted" style="font-weight:700">You're editing the guest view — pick or add your own profile from the ☺ menu first.</div>` : "";
  h += `<label class="cz-row"><span class="lbl">your name</span><input id="cz-name" value="${esc(d.name || "")}" placeholder="for the greeting"></label>`;
  h += `<div class="cz-grp"><span class="lbl">sections · show, hide, reorder</span>` + secs.map((id, i) => {
    const cards = [...document.querySelectorAll(`#${id} .card[data-card]`)];
    return `<div class="cz-sec"><label><input type="checkbox" data-sec="${id}"${hidden.has(id) ? "" : " checked"}> <b>${SECTION_NAMES[id]}</b></label>` +
      `<span class="cz-mv"><button type="button" data-up="${i}" ${i ? "" : "disabled"}>↑</button><button type="button" data-down="${i}" ${i < secs.length - 1 ? "" : "disabled"}>↓</button></span>` +
      (cards.length > 1 ? `<div class="cz-cards">${cards.map(c => `<label><input type="checkbox" data-card="${c.dataset.card}"${hidden.has("card:" + c.dataset.card) ? "" : " checked"}> ${esc(czCardName(c))}</label>`).join("")}</div>` : "") + `</div>`;
  }).join("") + `</div>`;
  h += `<div class="cz-grp"><span class="lbl">weather · ${esc((d.weather && d.weather.name) || "house city")}</span><input id="cz-city" placeholder="search a city" autocomplete="off"><div class="cz-res" id="cz-city-res"></div>` +
    (d.weather ? `<button type="button" class="gbtn" id="cz-city-house">use the house city</button>` : "") + `</div>`;
  if ((d.shortcuts || []).length) h += `<div class="cz-grp"><span class="lbl">shortcuts · the + in the nav adds more</span><div class="cz-chips">` +
    d.shortcuts.map((x, i) => `<span class="chip">${x.icon ? `<img src="${esc(x.icon)}" alt="">` : ""}${esc(x.name)}<button type="button" data-rmsc="${i}" aria-label="remove">✕</button></span>`).join("") + `</div></div>`;
  h += `<label class="cz-row"><span class="lbl">your jellyfin user</span><select id="cz-jf"><option value="">—</option></select></label>`;
  cz.body.innerHTML = h;
  fetch("/api/jf-users").then(r => r.ok ? r.json() : []).then(us => {
    const sel = document.getElementById("cz-jf");
    if (sel) sel.innerHTML = `<option value="">—</option>` + us.map(u => `<option${u === d.jellyfin_user ? " selected" : ""}>${esc(u)}</option>`).join("");
  }).catch(() => {});
}
function czCollect() {   // inputs -> draft (text fields; checkboxes update the draft as they change)
  const v = id => (document.getElementById(id) || {}).value;
  cz.draft.name = (v("cz-name") || "").trim() || undefined;
  const jf = v("cz-jf"); cz.draft.jellyfin_user = jf || undefined;
}
function czOpen() {
  cz.draft = JSON.parse(JSON.stringify(P()));
  document.getElementById("cz-who").textContent = ME.id === "home" ? "home profile" : ME.id === "guest" ? "guest" : `${P().name || ME.id}`;
  document.getElementById("cz-msg").innerHTML = "";
  document.getElementById("cz-msg").textContent = "";
  czRender();
  cz.el.hidden = false;
}
let czT = 0;
cz.el.addEventListener("input", e => {
  const id = e.target.id;
  if (id !== "cz-city") return;
  clearTimeout(czT);
  czT = setTimeout(async () => {
    const q = e.target.value.trim();
    const res = document.getElementById(id + "-res");
    if (q.length < 2) { res.innerHTML = ""; return; }
    const g = await (await fetch("https://geocoding-api.open-meteo.com/v1/search?count=6&name=" + encodeURIComponent(q))).json();
    cz.cities = g.results || [];
    res.innerHTML = cz.cities.map((c, i) => `<button type="button" data-city="${i}">${esc(c.name)} <small>${esc([c.admin1, c.country].filter(Boolean).join(", "))}</small></button>`).join("") || `<span class="muted">no city found</span>`;
  }, 250);
});
cz.el.addEventListener("change", e => {
  const t = e.target, hidden = new Set(cz.draft.hidden || []);
  if (t.dataset.sec) t.checked ? hidden.delete(t.dataset.sec) : hidden.add(t.dataset.sec);
  else if (t.dataset.card) t.checked ? hidden.delete("card:" + t.dataset.card) : hidden.add("card:" + t.dataset.card);
  else return;
  cz.draft.hidden = [...hidden];
});
cz.el.addEventListener("click", e => {
  const b = e.target.closest("button");
  if (e.target === cz.el || (b && b.id === "cz-x")) { cz.el.hidden = true; return; }
  if (!b) return;
  czCollect();
  const secs = czSections();
  if (b.dataset.up || b.dataset.down) {
    const i = +(b.dataset.up || b.dataset.down), j = b.dataset.up ? i - 1 : i + 1;
    [secs[i], secs[j]] = [secs[j], secs[i]];
    cz.draft.order = secs;
  } else if (b.dataset.rmsc) {
    cz.draft.shortcuts = cz.draft.shortcuts.filter((_, i) => i !== +b.dataset.rmsc);
  } else if (b.dataset.city) {
    const c = cz.cities[+b.dataset.city];
    cz.draft.weather = { name: c.name, lat: c.latitude, lon: c.longitude };
  } else if (b.id === "cz-city-house") {
    cz.draft.weather = undefined;
  } else return;
  czRender();
});
async function czPut(patch) {
  const r = await fetch("/api/me", { method: "PUT", headers: { "Content-Type": "application/json" }, body: JSON.stringify(patch) });
  if (!r.ok) throw new Error(r.status);
}
document.getElementById("cz-save").addEventListener("click", async () => {
  czCollect();
  const d = cz.draft, patch = {};
  for (const k of ["name", "hidden", "order", "weather", "jellyfin_user", "shortcuts"]) patch[k] = d[k] === undefined ? null : d[k];
  document.getElementById("cz-msg").textContent = "saving…";
  try { await czPut(patch); location.reload(); } catch { document.getElementById("cz-msg").textContent = "couldn't save — try again"; }
});
document.getElementById("cz-reset").addEventListener("click", async () => {
  if (!confirm("Reset your layout and picks to the defaults?")) return;
  try {
    await czPut({ hidden: ME.id === "home" ? [] : null, order: null, weather: null, jellyfin_user: null });
    location.reload();
  } catch { document.getElementById("cz-msg").textContent = "couldn't reset — try again"; }
});
// ------------------------------------------------------------ shortcuts (nav, after the sections)
// per profile: + -> paste a link -> nook fetches its title + icon (/api/linkinfo) -> name it -> save
const sc = { list: document.getElementById("sc-list"), btn: document.getElementById("sc-add"), menu: document.getElementById("sc-menu"), draft: null };
function scRender() {
  const items = P().shortcuts || [];
  sc.list.innerHTML = items.map((x, i) => !webHref(x.url) ? "" : `<a class="sc" href="${esc(x.url)}" target="_blank" rel="noopener" title="${esc(x.url)}">` +
    (/^data:image\//.test(x.icon || "") ? `<img src="${esc(x.icon)}" alt="">` : `<i>${esc((x.name || "?")[0])}</i>`) + `<span>${esc(x.name)}</span>` +
    `<button type="button" class="sc-x" data-rm="${i}" aria-label="remove ${esc(x.name)}" title="remove">✕</button></a>`).join("");
}
async function scSave(items) {
  const r = await fetch("/api/me", { method: "PUT", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ shortcuts: items }) });
  if (!r.ok) throw new Error(r.status);
  ME.profile = (await r.json()).profile;
  scRender();
}
function scMenu(body) {
  sc.menu.innerHTML = body;
  const r = sc.btn.getBoundingClientRect();
  sc.menu.style.top = `${r.bottom}px`;
  sc.menu.style.left = `${Math.max(8, Math.min(r.left, innerWidth - 300))}px`;
  sc.menu.style.right = "auto";
  sc.menu.hidden = false;
}
function scManage() {   // the + menu lists your shortcuts with a ✕ each: the only way to remove one on a touch screen
  const items = P().shortcuts || [];
  return items.length ? `<span class="lbl">your shortcuts</span><div class="sc-manage">` + items.map((x, i) =>
    `<div class="sc-row">${x.icon ? `<img src="${esc(x.icon)}" alt="">` : `<i>${esc((x.name || "?")[0])}</i>`}<span>${esc(x.name)}</span>` +
    `<button type="button" data-rmsc="${i}" aria-label="remove ${esc(x.name)}" title="remove">✕</button></div>`).join("") + `</div>` : "";
}
// The guest (anonymous, on a public host) is shared and read-only. Only where the operator allows
// profiles on the public host (ME.can_choose) can a guest pick or add one from the profile menu.
const GUEST_NOTE = `<span class="lbl">public view</span><span class="muted sc-hint">this is the shared, read-only view: profiles and shortcuts are only available on your own network</span>`;
const GUEST_PICK = `<span class="lbl">who's adding it?</span><span class="muted sc-hint">pick or add your profile from the profile menu first: shortcuts are saved to it, so they show up on all your devices</span>`;
function scStart(focus = true) {
  if (ME.id === "guest") return scMenu(ME.can_choose ? GUEST_PICK : GUEST_NOTE);
  scMenu(`<span class="lbl">add a shortcut</span><input id="sc-url" placeholder="paste a link" autocomplete="off"><span class="muted sc-hint" id="sc-hint">paste a link, then press enter</span>` + scManage());
  const inp = document.getElementById("sc-url");
  if (focus) inp.focus();   // not after a removal: on a phone that would pop the keyboard
  const go = async () => {
    const url = inp.value.trim();
    if (!url) return;
    document.getElementById("sc-hint").textContent = "fetching its icon…";
    let info = { url, name: url.replace(/^https?:\/\//, "").split("/")[0], icon: null };
    try { const r = await fetch("/api/linkinfo?url=" + encodeURIComponent(url)); if (r.ok) info = await r.json(); } catch { /* keep defaults */ }
    sc.draft = info;
    scMenu(`<span class="lbl">add a shortcut</span><div class="sc-prev">${info.icon ? `<img src="${esc(info.icon)}" alt="">` : "<i>?</i>"}<small>${esc(info.url)}</small></div>` +
      `<input id="sc-name" value="${esc(info.name)}" placeholder="what is it?" autocomplete="off"><div class="sc-btns"><button type="button" class="gbtn" id="sc-cancel">cancel</button><button type="button" class="gbtn cz-save" id="sc-ok">save</button></div>`);
    const n = document.getElementById("sc-name");
    n.focus(); n.select();
    n.addEventListener("keydown", e => { if (e.key === "Enter") document.getElementById("sc-ok").click(); });
  };
  inp.addEventListener("keydown", e => { if (e.key === "Enter") go(); });
  inp.addEventListener("paste", () => setTimeout(go, 50));
}
sc.btn.addEventListener("click", e => { e.stopPropagation(); if (!sc.menu.hidden) { sc.menu.hidden = true; return; } scStart(); });
sc.menu.addEventListener("click", async e => {
  e.stopPropagation();
  const b = e.target.closest("button");
  if (!b) return;
  if (b.id === "sc-cancel") sc.menu.hidden = true;
  if (b.dataset.pick) return pfSelect({ id: b.dataset.pick });
  if (b.dataset.rmsc !== undefined) {
    const items = [...(P().shortcuts || [])], it = items[+b.dataset.rmsc];
    if (it && confirm(`Remove the "${it.name}" shortcut?`)) {
      items.splice(+b.dataset.rmsc, 1);
      try { await scSave(items); scStart(false); } catch { b.textContent = "!"; }
    }
    return;
  }
  if (b.id === "sc-ok" && sc.draft) {
    const name = (document.getElementById("sc-name").value || "").trim() || sc.draft.name;
    try { await scSave([...(P().shortcuts || []), { url: sc.draft.url, name, icon: sc.draft.icon }]); sc.menu.hidden = true; }
    catch { b.textContent = "couldn't save"; }
  }
});
sc.list.addEventListener("click", async e => {
  const x = e.target.closest(".sc-x");
  if (!x) return;
  e.preventDefault(); e.stopPropagation();
  const items = [...(P().shortcuts || [])], it = items[+x.dataset.rm];
  if (it && confirm(`Remove the "${it.name}" shortcut?`)) { items.splice(+x.dataset.rm, 1); await scSave(items); }
});
document.addEventListener("click", e => { if (!sc.menu.hidden && !e.target.closest(".scwrap")) sc.menu.hidden = true; });
// shortcuts live on the server with the profile: when the tab comes back (phone unlocked, laptop tab
// switched to), pick up anything changed on another device without a reload
document.addEventListener("visibilitychange", async () => {
  if (document.hidden) return;
  try {
    const r = await fetch("/api/me", { cache: "no-store" });
    if (!r.ok) return;
    const m = await r.json();
    if (m.id !== ME.id || JSON.stringify(m.profile.shortcuts || []) !== JSON.stringify(P().shortcuts || [])) {
      ME.id = m.id; ME.profile = m.profile;
      scRender(); pfLabel();
    }
  } catch { /* offline */ }
});

// profile menu (nav, right): who's here — pick a profile, add one, or customize the current one
const pf = { btn: document.getElementById("cz-open"), menu: document.getElementById("pf-menu") };
function pfLabel() { document.getElementById("pf-name").textContent = ME.id === "guest" ? "who's here?" : (P().name || "profile"); }
async function pfToggle() {
  if (!pf.menu.hidden) { pf.menu.hidden = true; return; }
  if (ME.id === "guest" && !ME.can_choose) { pf.menu.innerHTML = GUEST_NOTE; pfPlace(); return; }
  let list = [];
  try { list = await (await fetch("/api/profiles", { cache: "no-store" })).json(); } catch { /* offline */ }
  pf.menu.innerHTML = `<span class="lbl">who's here?</span>` +
    list.map(p => `<button type="button" role="menuitem" data-pick="${esc(p.id)}" class="${p.id === ME.id ? "on" : ""}">${p.id === ME.id ? "✓ " : ""}${esc(p.name)}</button>`).join("") +
    `<button type="button" role="menuitem" data-new="1">+ new profile</button>` +
    (ME.id === "guest" ? "" : `<hr><button type="button" role="menuitem" data-custom="1">⚙ customize ${esc(P().name || "")}…</button>`);
  pfPlace();
}
function pfPlace() {
  const r = pf.btn.getBoundingClientRect();   // the nav scrolls sideways on phones: place the menu by the button
  pf.menu.style.top = `${r.bottom}px`;
  pf.menu.style.right = `${Math.max(8, innerWidth - r.right)}px`;
  pf.menu.hidden = false;
}
async function pfSelect(body) {
  const r = await fetch("/api/profile/select", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });
  if (r.ok) location.reload();
}
pf.btn.addEventListener("click", e => { e.stopPropagation(); pfToggle(); });
pf.menu.addEventListener("click", e => {
  const b = e.target.closest("button");
  if (!b) return;
  if (b.dataset.pick) pfSelect({ id: b.dataset.pick });
  else if (b.dataset.new) { const n = prompt("Name for the new profile?"); if (n && n.trim()) pfSelect({ new: n.trim() }); }
  else if (b.dataset.custom) { pf.menu.hidden = true; czOpen(); }
});
document.addEventListener("click", e => { if (!pf.menu.hidden && !e.target.closest(".pfwrap")) pf.menu.hidden = true; });

// ------------------------------------------------------------ search palette (/ or Ctrl+K)
const pal = document.getElementById("palette"), palQ = document.getElementById("pal-q"), palList = document.getElementById("pal-list");
let palItems = [], palSel = 0;
function palIndex() {
  const out = [], seen = new Set();
  const add = (name, sub, href, kind, local) => { if (!local) href = webHref(href); if (href && !seen.has(name + href)) { seen.add(name + href); out.push({ name, sub, href, kind, local }); } };
  for (const a of document.querySelectorAll(".jump a")) add(a.textContent, "jump to section", a.getAttribute("href"), "section", true);
  for (const r of (D("uptime") || {}).rows || []) add(r.name, r.group, r.href, r.up === false ? "down" : "app");
  for (const id of hostIds()) { const I = D(`host.${id}.info`); if (I) add(`${I.name} glances`, "server stats", I.href, "server"); }
  const ts = D("tailscale"); if (ts) add("Tailscale admin", "devices + keys", ts.admin, "app");
  const C = D("containers"); if (C) add(C.ui_name || "containers", "containers", C.ui, "app");
  return out;
}
function fuzzy(q, s) {   // subsequence match; lower score is better, -1 = no match
  q = q.toLowerCase(); s = s.toLowerCase();
  if (s.startsWith(q)) return 0;
  const i = s.indexOf(q); if (i >= 0) return 1 + i / 100;
  let j = 0, gaps = 0;
  for (const ch of s) { if (ch === q[j]) j++; else if (j) gaps++; if (j === q.length) return 2 + gaps / 50; }
  return -1;
}
function palRender() {
  const q = palQ.value.trim();
  const base = palIndex();
  const score = x => { const f = fuzzy(q, x.name); return f >= 0 ? f : (x.sub || "").toLowerCase().includes(q.toLowerCase()) ? 3 : -1; };
  let list = q ? base.map(x => [score(x), x]).filter(([s]) => s >= 0).sort((a, b) => a[0] - b[0]).map(([, x]) => x).slice(0, 8) : base.filter(x => x.kind === "section");
  if (q) {
    const jf = (D("jellyfin") || {}).href, js = (D("jellyseerr") || {}).href;
    if (jf) list.push({ name: `search Jellyfin for “${q}”`, sub: "movies, shows, channels", href: `${jf}/web/#/search?query=${encodeURIComponent(q)}`, kind: "search" });
    if (js) list.push({ name: `request “${q}”`, sub: "Jellyseerr", href: `${js}/search?query=${encodeURIComponent(q)}`, kind: "search" });
    list.push({ name: `search Google for “${q}”`, sub: "google.com", href: `https://www.google.com/search?q=${encodeURIComponent(q)}`, kind: "search" });
  }
  palItems = list; palSel = Math.min(palSel, list.length - 1);
  palList.innerHTML = list.map((x, i) => `<a class="pal-item${i === palSel ? " sel" : ""} k-${x.kind}" href="${esc(x.href)}" ${x.local ? "" : 'target="_blank" rel="noopener"'} data-i="${i}">` +
    `<i></i><b>${esc(x.name)}</b><span>${esc(x.sub || "")}</span></a>`).join("") || `<div class="muted" style="padding:14px">nothing matches</div>`;
}
function palOpen() { pal.hidden = false; palQ.value = ""; palSel = 0; palQ.focus(); palRender(); }
function palClose() { pal.hidden = true; }
function palGo(i) {
  const x = palItems[i]; if (!x) return;
  palClose();
  if (x.local) location.hash = x.href; else window.open(x.href, "_blank", "noopener");
}
document.addEventListener("keydown", e => {
  const typing = /INPUT|TEXTAREA|SELECT/.test(document.activeElement.tagName);
  if (!pal.hidden) {
    if (e.key === "Escape") { palClose(); e.preventDefault(); }
    else if (e.key === "ArrowDown") { palSel = Math.min(palSel + 1, palItems.length - 1); palRender(); e.preventDefault(); }
    else if (e.key === "ArrowUp") { palSel = Math.max(palSel - 1, 0); palRender(); e.preventDefault(); }
    else if (e.key === "Enter") { palGo(palSel); e.preventDefault(); }
    return;
  }
  if (e.key === "/" && !typing) { e.preventDefault(); gq.focus(); gq.select(); }
  else if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "k") { e.preventDefault(); palOpen(); }
});
palQ.addEventListener("input", () => { palSel = 0; palRender(); });
pal.addEventListener("click", e => { if (e.target === pal) palClose(); });
palList.addEventListener("click", e => { const a = e.target.closest(".pal-item"); if (a) { e.preventDefault(); palGo(+a.dataset.i); } });
document.querySelector(".searchbtn").addEventListener("click", palOpen);

// ------------------------------------------------------------ installable app
if ("serviceWorker" in navigator && window.isSecureContext) navigator.serviceWorker.register("/sw.js").catch(() => {});

// ------------------------------------------------------------ chart hover tooltips
const tip = document.createElement("div");
tip.className = "charttip"; tip.hidden = true; document.body.appendChild(tip);
const tipLine = document.createElement("div");
tipLine.className = "chartline"; tipLine.hidden = true; document.body.appendChild(tipLine);
const fmtVal = (v, f) => v == null ? "–" : f === "rate" ? rate(v) : f === "bytes" ? bytes(v) : f === "deg" ? `${Math.round(v)}°` : `${v.toFixed(v < 10 ? 1 : 0)}%`;
function chartHover(e) {
  const pt = e.touches ? e.touches[0] : e;
  const wrap = document.elementFromPoint(pt.clientX, pt.clientY)?.closest?.(".sparkwrap.hov");
  if (!wrap) { tip.hidden = tipLine.hidden = true; return; }
  let C; try { C = JSON.parse(wrap.dataset.chart); } catch { return; }
  const r = wrap.getBoundingClientRect();
  const i = clamp(Math.round((pt.clientX - r.left) / r.width * (C.n - 1)), 0, C.n - 1);
  const when = C.t && C.t[i] ? (() => { const s = Date.now() / 1000 - C.t[i]; return s < 15 ? "now" : `${dur(s)} ago · ${clockTime(new Date(C.t[i] * 1000))}`; })() : "";
  tip.innerHTML = (when ? `<b>${esc(when)}</b>` : "") + C.s.map(x => `<span><i style="background:var(--${x.c})"></i>${esc(x.l)} ${esc(fmtVal(x.v[i], C.f))}</span>`).join("");
  const x = r.left + (C.n > 1 ? i / (C.n - 1) : 1) * r.width;
  tipLine.hidden = tip.hidden = false;
  Object.assign(tipLine.style, { left: `${x}px`, top: `${r.top + scrollY}px`, height: `${r.height}px` });
  const tw = tip.offsetWidth;
  Object.assign(tip.style, { left: `${clamp(x - tw / 2, 8, innerWidth - tw - 8)}px`, top: `${r.top + scrollY - tip.offsetHeight - 8}px` });
}
document.addEventListener("mousemove", chartHover, { passive: true });
document.addEventListener("touchstart", chartHover, { passive: true });
document.addEventListener("touchmove", chartHover, { passive: true });
document.addEventListener("touchend", () => setTimeout(() => (tip.hidden = tipLine.hidden = true), 1800));
document.addEventListener("scroll", () => (tip.hidden = tipLine.hidden = true), { passive: true });

// ------------------------------------------------------------ Google box (new-tab page)
const gq = document.querySelector(".gsearch input");
// On a desktop new tab, start typing straight away; phones would pop the keyboard, so skip.
if (matchMedia("(pointer: fine)").matches) gq.focus({ preventScroll: true });
