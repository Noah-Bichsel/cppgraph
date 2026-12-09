/* cppgraph web UI. No dependencies: plain DOM + SVG. */
"use strict";

const $ = (s, r = document) => r.querySelector(s);
const SVGNS = "http://www.w3.org/2000/svg";

function el(tag, attrs = {}, parent = null) {
  const e = document.createElementNS(SVGNS, tag);
  for (const k in attrs) if (attrs[k] !== undefined && attrs[k] !== null) e.setAttribute(k, attrs[k]);
  if (parent) parent.appendChild(e);
  return e;
}
function h(tag, attrs = {}, ...children) {
  const e = document.createElement(tag);
  for (const k in attrs) {
    const v = attrs[k];
    if (v === undefined || v === null || v === false) continue;
    if (k === "class") e.className = v;
    else if (k === "style" && typeof v === "object") for (const [sk, sv] of Object.entries(v)) e.style.setProperty(sk.startsWith("--") ? sk : sk.replace(/[A-Z]/g, (c) => "-" + c.toLowerCase()), sv);
    else if (k.startsWith("on")) e.addEventListener(k.slice(2), v);
    else if (k === "html") e.innerHTML = v;
    else e.setAttribute(k, v === true ? "" : v);
  }
  for (const c of children.flat()) {
    if (c === null || c === undefined || c === false) continue;
    e.appendChild(typeof c === "string" || typeof c === "number" ? document.createTextNode(String(c)) : c);
  }
  return e;
}
const esc = (s) => String(s).replace(/[&<>"]/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c]));
const clamp = (v, a, b) => Math.max(a, Math.min(b, v));
const ease = (t) => (t < 0.5 ? 4 * t * t * t : 1 - Math.pow(-2 * t + 2, 3) / 2);

// ------------------------------------------------------------------ state
const S = {
  meta: null,
  summary: null,
  insights: [],
  view: "files",
  kinds: {},
  show: { libs: true, enums: true, isolated: true, curved: true, labels: false },
  hiddenGroups: {},
  focus: null,
  depth: 1,
  dir: "both",
  graph: null,
  nodeMap: new Map(),
  edgeMap: new Map(),
  adj: new Map(),
  nodeEls: new Map(),
  edgeEls: new Map(),
  selected: null,
  hovered: null,
  multi: null,
  t: { x: 0, y: 0, k: 1 },
  version: 0,
  lastUpdate: Date.now(),
  fitted: {},
  online: false,
  loading: 0,
  theme: localStorage.getItem("cppgraph.theme") || "dark",
  style: "graph", // "graph" | "term"
  back: [],
  fwd: [],
  desktop: !!window.CPPGRAPH_DESKTOP,
};
let storeKey = "cppgraph";

function saveSettings() {
  const data = {
    view: S.view,
    kinds: Object.fromEntries(Object.entries(S.kinds).map(([v, s]) => [v, [...s]])),
    show: S.show,
    style: S.style,
    hiddenGroups: Object.fromEntries(Object.entries(S.hiddenGroups).map(([v, s]) => [v, [...s]])),
  };
  localStorage.setItem(storeKey, JSON.stringify(data));
  clearTimeout(prefsTimer);
  prefsTimer = setTimeout(() => post("/api/prefs", { prefs: data }), 400);
}
let prefsTimer = null;
function loadSettings(fromServer) {
  try {
    const d = fromServer || JSON.parse(localStorage.getItem(storeKey) || "null");
    if (!d) return;
    if (d.view) S.view = d.view;
    if (d.show) Object.assign(S.show, d.show);
    if (d.style === "term" || d.style === "graph") S.style = d.style;
    for (const v in d.kinds || {}) S.kinds[v] = new Set(d.kinds[v]);
    for (const v in d.hiddenGroups || {}) S.hiddenGroups[v] = new Set(d.hiddenGroups[v]);
  } catch (_) { /* ignore corrupt settings */ }
}

// ------------------------------------------------------------------ api
async function api(path, params = {}) {
  const u = new URL(path, location.origin);
  for (const k in params) if (params[k] !== undefined && params[k] !== null && params[k] !== "") u.searchParams.set(k, params[k]);
  const r = await fetch(u);
  if (!r.ok) throw new Error(`${r.status} ${await r.text()}`);
  return r.json();
}
async function post(path, body = {}) {
  const r = await fetch(path, {
    method: "POST",
    headers: { "Content-Type": "application/json", "X-Cppgraph-Token": window.CPPGRAPH_TOKEN },
    body: JSON.stringify(body),
  });
  return r.json().catch(() => ({}));
}

// ------------------------------------------------------------------ colours
function hexToRgb(hex) {
  const v = parseInt(hex.slice(1), 16);
  return [(v >> 16) & 255, (v >> 8) & 255, v & 255];
}
function mix(hex, other, t) {
  const a = hexToRgb(hex), b = hexToRgb(other);
  const c = a.map((x, i) => Math.round(x + (b[i] - x) * t));
  return "#" + c.map((x) => x.toString(16).padStart(2, "0")).join("");
}
function tone(color) {
  if (!color) return "#8b949e";
  return S.theme === "light" ? mix(color, "#000000", 0.3) : color;
}
const kindColor = (k) => tone(S.meta.edge_kinds[k].color);
const groupColor = (g) => tone((S.graph && S.graph.groups[g]) || (S.summary && S.summary.groups[g]) || "#8b949e");
const cssVar = (name) => getComputedStyle(document.documentElement).getPropertyValue(name).trim();

// ------------------------------------------------------------------ markers
function buildMarkers() {
  const defs = $("#defs");
  defs.innerHTML = "";
  const bg = cssVar("--bg");
  for (const [kind, m] of Object.entries(S.meta.edge_kinds)) {
    const c = kindColor(kind);
    if (m.head) addMarker(defs, `h-${kind}`, m.head, c, bg, false);
    if (m.tail) addMarker(defs, `t-${kind}`, m.tail, c, bg, true);
  }
}
function addMarker(defs, id, shape, color, bg, isTail) {
  const specs = {
    arrow: { w: 12, h: 12, ref: [11, 6], d: "M1,1.5 L11,6 L1,10.5 z", fill: color },
    "arrow-small": { w: 10, h: 10, ref: [9, 5], d: "M1,1.5 L9,5 L1,8.5 z", fill: color },
    "triangle-open": { w: 14, h: 14, ref: [13, 7], d: "M1.5,1.5 L13,7 L1.5,12.5 z", fill: bg, stroke: color },
    chevron: { w: 12, h: 12, ref: [10.5, 6], d: "M2,1.5 L10.5,6 L2,10.5", fill: "none", stroke: color },
    diamond: { w: 16, h: 10, ref: [15, 5], d: "M1,5 L8,1 L15,5 L8,9 z", fill: color },
    "diamond-open": { w: 16, h: 10, ref: [15, 5], d: "M1,5 L8,1 L15,5 L8,9 z", fill: bg, stroke: color },
    "circle-plus": { w: 14, h: 14, ref: [13, 7], d: "M7,2.5 a4.5,4.5 0 1,0 0.01,0 M7,4.2 V9.8 M4.2,7 H9.8", fill: bg, stroke: color },
    bar: { w: 8, h: 14, ref: [4, 7], d: "M4,1.5 V12.5", fill: "none", stroke: color },
  };
  const s = specs[shape];
  if (!s) return;
  const mk = el("marker", {
    id, viewBox: `0 0 ${s.w} ${s.h}`, refX: s.ref[0], refY: s.ref[1], markerWidth: s.w, markerHeight: s.h,
    markerUnits: "userSpaceOnUse", orient: isTail ? "auto-start-reverse" : "auto",
  }, defs);
  el("path", { d: s.d, fill: s.fill, stroke: s.stroke || "none", "stroke-width": 1.5, "stroke-linejoin": "round", "stroke-linecap": "round" }, mk);
}

// small sample of an edge kind for legends / lists
function edgeSample(kind, w = 46, hgt = 14) {
  const m = S.meta.edge_kinds[kind];
  const c = kindColor(kind);
  const svg = el("svg", { width: w, height: hgt, viewBox: `0 0 ${w} ${hgt}`, class: "sample" });
  const y = hgt / 2;
  const x0 = m.tail ? 9 : 3, x1 = m.head ? w - 9 : w - 3;
  if (m.double) {
    el("line", { x1: x0, y1: y, x2: x1, y2: y, stroke: c, "stroke-width": 4.2 }, svg);
    el("line", { x1: x0, y1: y, x2: x1, y2: y, stroke: cssVar("--panel"), "stroke-width": 1.5 }, svg);
  } else {
    el("line", { x1: x0, y1: y, x2: x1, y2: y, stroke: c, "stroke-width": Math.min(m.width, 2), "stroke-dasharray": m.dash || null, "stroke-linecap": "round" }, svg);
  }
  const bg = cssVar("--panel");
  const glyph = (shape, x, dir) => {
    const g = el("g", { transform: `translate(${x},${y}) scale(${dir},1)` }, svg);
    const shapes = {
      arrow: ["M-6,-4 L1,0 L-6,4 z", c, null],
      "arrow-small": ["M-5,-3.2 L1,0 L-5,3.2 z", c, null],
      "triangle-open": ["M-8,-4.6 L1,0 L-8,4.6 z", bg, c],
      chevron: ["M-6,-4 L1,0 L-6,4", "none", c],
      diamond: ["M-12,0 L-6,-3.6 L0,0 L-6,3.6 z", c, null],
      "diamond-open": ["M-12,0 L-6,-3.6 L0,0 L-6,3.6 z", bg, c],
      "circle-plus": ["M-4,0 a4,4 0 1,0 -0.01,0 M-4,-2.6 V2.6 M-6.6,0 H-1.4", bg, c],
      bar: ["M-2,-5 V5", "none", c],
    };
    const s = shapes[shape];
    if (s) el("path", { d: s[0], fill: s[1], stroke: s[2] || "none", "stroke-width": 1.4, "stroke-linejoin": "round" }, g);
  };
  if (m.head) glyph(m.head, x1 + 1, 1);
  if (m.tail) glyph(m.tail, x0 - 1, -1);
  return svg;
}

// ------------------------------------------------------------------ chrome
const ICON_SEV = {
  error: '<svg class="sev" viewBox="0 0 16 16" fill="currentColor"><path d="M8 1.2a6.8 6.8 0 1 0 0 13.6A6.8 6.8 0 0 0 8 1.2Zm-.8 3.3h1.6v4.8H7.2Zm.8 7.6a1 1 0 1 1 0-2 1 1 0 0 1 0 2Z"/></svg>',
  warning: '<svg class="sev" viewBox="0 0 16 16" fill="currentColor"><path d="M8.9 1.9a1 1 0 0 0-1.8 0L1 13a1 1 0 0 0 .9 1.5h12.2A1 1 0 0 0 15 13ZM7.2 5.5h1.6v4.2H7.2Zm.8 6.9a1 1 0 1 1 0-2 1 1 0 0 1 0 2Z"/></svg>',
  info: '<svg class="sev" viewBox="0 0 16 16" fill="currentColor"><path d="M8 1.2a6.8 6.8 0 1 0 0 13.6A6.8 6.8 0 0 0 8 1.2Zm.8 10.6H7.2V7h1.6Zm-.8-6.1a1 1 0 1 1 0-2 1 1 0 0 1 0 2Z"/></svg>',
};
const CHECK = '<svg viewBox="0 0 10 10" fill="none" stroke="currentColor" stroke-width="2"><path d="M1.5 5.2 4 7.6 8.6 2.4"/></svg>';

function buildViews() {
  const nav = $("#views");
  nav.innerHTML = "";
  S.meta.views.forEach((v, i) => {
    const count = S.summary ? { modules: S.summary.stats.modules, files: S.summary.stats.files, types: S.summary.stats.types }[v] : "";
    nav.appendChild(h("button", { class: v === S.view ? "active" : "", title: `${S.meta.view_titles[v]} (${i + 1})`, onclick: () => setView(v) },
      S.meta.view_titles[v], h("span", { class: "count" }, count)));
  });
}

function enabledKinds(view = S.view) {
  if (!S.kinds[view]) {
    const off = new Set((S.meta.default_off || {})[view] || []);
    S.kinds[view] = new Set(S.meta.view_kinds[view].filter((k) => !off.has(k)));
  }
  return S.kinds[view];
}

function buildLegend() {
  const box = $("#legend");
  box.innerHTML = "";
  const counts = (S.graph && S.graph.counts) || {};
  for (const kind of S.meta.view_kinds[S.view]) {
    const m = S.meta.edge_kinds[kind];
    const on = enabledKinds().has(kind);
    const row = h("div", {
      class: `legend-row ${on ? "on" : "off"} ${counts[kind] ? "" : "zero"}`,
      style: { "--kc": kindColor(kind) },
      title: on ? "Click to hide" : "Click to show",
      onclick: () => {
        const s = enabledKinds();
        s.has(kind) ? s.delete(kind) : s.add(kind);
        saveSettings();
        buildLegend();
        loadGraph({ animate: true });
      },
    });
    row.appendChild(h("div", { class: "check", html: CHECK }));
    row.appendChild(edgeSample(kind));
    row.appendChild(h("div", { class: "name" }, m.name, h("span", { class: "c" }, String(counts[kind] ?? 0))));
    row.appendChild(h("div", {}));
    row.appendChild(h("div", {}));
    row.appendChild(h("div", { class: "desc" }, m.desc));
    box.appendChild(row);
  }
}

function buildToggles() {
  const box = $("#toggles");
  box.innerHTML = "";
  const items = [];
  items.push(["libs", S.view === "types" ? "External base classes" : "Libraries (std, glm…)", "L"]);
  if (S.view === "types") items.push(["enums", "Enums", ""]);
  items.push(["isolated", "Unconnected nodes", ""]);
  items.push(["labels", "Edge labels", ""]);
  items.push(["curved", "Curved edges", ""]);
  for (const [key, label, hint] of items) {
    box.appendChild(h("div", {
      class: `toggle-row ${S.show[key] ? "on" : ""}`,
      onclick: () => {
        S.show[key] = !S.show[key];
        saveSettings();
        buildToggles();
        if (key === "curved") redrawEdges();
        else if (key === "labels") drawEdgeLabels();
        else loadGraph({ animate: true });
      },
    }, h("div", { class: "sw" }), label, hint ? h("span", { class: "hint" }, h("kbd", {}, hint)) : null));
  }
}

function buildGroups() {
  const box = $("#groups");
  box.innerHTML = "";
  const counts = (S.graph && S.graph.group_counts) || {};
  const hidden = S.hiddenGroups[S.view] || new Set();
  const names = Object.keys(counts).sort((a, b) => (a.startsWith("(") - b.startsWith("(")) || a.localeCompare(b));
  $("#group-count").textContent = names.length;
  for (const g of names) {
    box.appendChild(h("span", {
      class: `chip ${hidden.has(g) ? "off" : ""}`,
      title: "Click to hide or show · Alt-click to show only this group",
      onclick: (ev) => {
        const s = (S.hiddenGroups[S.view] ||= new Set());
        if (ev.altKey) {
          const only = names.filter((n) => n !== g);
          const alreadySolo = only.every((n) => s.has(n)) && !s.has(g);
          s.clear();
          if (!alreadySolo) only.forEach((n) => s.add(n));
        } else s.has(g) ? s.delete(g) : s.add(g);
        saveSettings();
        loadGraph({ animate: true });
      },
    }, h("span", { class: "d", style: { background: tone((S.summary.groups || {})[g] || "#8b949e") } }), g, h("span", { style: { color: "var(--faint)" } }, String(counts[g]))));
  }
}

let insightsExpanded = false;
function buildInsights() {
  const box = $("#insights");
  box.innerHTML = "";
  const list = S.insights;
  const errors = list.filter((i) => i.severity === "error").length;
  const warns = list.filter((i) => i.severity === "warning").length;
  $("#insight-count").textContent = list.length ? `${errors ? errors + "⨯ " : ""}${warns ? warns + "⚠ " : ""}${list.length}` : "";
  if (!list.length) {
    box.appendChild(h("div", { class: "insights-empty", html: `<span style="color:var(--ok)">✔</span> No include cycles, redundant forward declarations or missing headers.` }));
    return;
  }
  const shown = insightsExpanded ? list : list.slice(0, 9);
  for (const ins of shown) {
    box.appendChild(h("div", {
      class: `insight ${ins.severity}`,
      title: ins.detail,
      onclick: () => openInsight(ins),
    }, h("span", { html: ICON_SEV[ins.severity] }), h("span", { class: "t" }, ins.title)));
  }
  if (list.length > 9) {
    box.appendChild(h("div", { class: "more", onclick: () => { insightsExpanded = !insightsExpanded; buildInsights(); } },
      insightsExpanded ? "Show fewer" : `Show all ${list.length}`));
  }
}

async function openInsight(ins) {
  if (ins.view !== S.view) await setView(ins.view, { keepSelection: false });
  if (S.focus) { S.focus = null; await loadGraph({ animate: true }); }
  const present = ins.nodes.filter((n) => S.nodeMap.has(n));
  S.multi = new Set(present);
  if (present.length) {
    await select(present[0], { center: false, insight: ins });
    fitTo(present);
  } else {
    toast(`Those nodes are hidden by the current filters`, true);
  }
  applyHighlight();
}

// ------------------------------------------------------------------ graph loading
async function setView(view, opts = {}) {
  if (!S.meta.views.includes(view)) return;
  const changed = view !== S.view;
  if (changed && opts.user) remember();
  S.view = view;
  if (changed) {
    S.focus = null;
    S.multi = null;
    if (!opts.keepSelection) S.selected = null;
  }
  saveSettings();
  buildViews();
  buildLegend();
  buildToggles();
  await loadGraph({ animate: false, fit: changed || !S.fitted[view] });
  if (!S.selected) showSummary();
}

let loadSeq = 0;
async function loadGraph({ animate = false, fit = false, flash = false } = {}) {
  hideTip();
  const seq = ++loadSeq;
  const params = graphParams();
  setBusy(true);
  let g;
  try {
    g = await api("/api/graph", params);
    if (S.style === "term" && seq === loadSeq) {
      indexGraphData(g);
      await Term.load(params, { flash, fit: fit || !S.fitted[S.view] });
    }
  } catch (err) {
    toast("Could not load the graph: " + err.message, true);
    setBusy(false);
    return;
  }
  setBusy(false);
  if (seq !== loadSeq) return;
  const prev = S.graph && S.graph.view === g.view ? S.graph : null;
  S.graph = g;
  S.version = Math.max(S.version, g.version);
  indexGraph();
  render(prev && animate ? prev : null, flash);
  buildLegend();
  buildGroups();
  updateFocusBar();
  $("#empty").hidden = g.nodes.length > 0;
  if (S.selected && !S.nodeMap.has(S.selected)) {
    S.selected = null;
    showSummary();
  }
  if (S.style !== "term" && (fit || !S.fitted[S.view])) fit_();
  S.fitted[S.view] = true;
  applyHighlight();
  drawMinimap();
  pushState();
}

function graphParams() {
  const hidden = S.hiddenGroups[S.view] || new Set();
  return {
    view: S.view,
    kinds: [...enabledKinds()].join(","),
    libs: S.show.libs ? 1 : 0,
    enums: S.show.enums ? 1 : 0,
    isolated: S.show.isolated ? 1 : 0,
    focus: S.focus || "",
    depth: S.depth,
    dir: S.dir,
    hidden: [...hidden].join("\u0001"),
  };
}

function indexGraphData(g) {
  S.nodeMap = new Map(g.nodes.map((n) => [n.id, n]));
  S.edgeMap = new Map(g.edges.map((e) => [e.id, e]));
  S.adj = new Map();
  for (const n of g.nodes) S.adj.set(n.id, []);
  for (const e of g.edges) {
    S.adj.get(e.s)?.push(e);
    S.adj.get(e.t)?.push(e);
  }
}
function indexGraph() { indexGraphData(S.graph); }

// ------------------------------------------------------------------ rendering
function pathD(pts, curved = S.show.curved) {
  let d = `M${pts[0][0]},${pts[0][1]}`;
  for (let i = 1; i < pts.length; i++) {
    const [x0, y0] = pts[i - 1], [x1, y1] = pts[i];
    if (!curved) { d += `L${x1},${y1}`; continue; }
    const dy = (y1 - y0) * 0.5;
    d += `C${x0},${y0 + dy} ${x1},${y1 - dy} ${x1},${y1}`;
  }
  return d;
}

function edgeWidth(e) {
  const m = S.meta.edge_kinds[e.kind];
  let w = m.width;
  if (S.view === "modules" && e.kind !== "links") w += Math.min(3, Math.log2(e.weight) * 0.7);
  return w;
}

function makeEdge(e) {
  const m = S.meta.edge_kinds[e.kind];
  const c = kindColor(e.kind);
  const flags = new Set(e.flags);
  const g = el("g", { class: `edge k-${e.kind} ${flags.has("unused") ? "unused" : ""}`, "data-id": e.id });
  const w = edgeWidth(e);
  g.style.setProperty("--w", w);
  const d = pathD(e.points);
  if (flags.has("cycle")) el("path", { class: "cyc", d }, g);
  let dash = m.dash || null;
  if (flags.has("via-fwd")) dash = "5 4";
  if (flags.has("unlinked")) dash = "6 3";
  if (flags.has("conditional") && !dash) dash = "10 3";
  const markers = { "marker-end": m.head ? `url(#h-${e.kind})` : null, "marker-start": m.tail ? `url(#t-${e.kind})` : null };
  if (m.double) {
    el("path", { class: "line under", d, stroke: c, "stroke-width": w + 2.8, ...markers }, g);
    el("path", { class: "line gap", d, stroke: cssVar("--bg"), "stroke-width": Math.max(1.2, w - 0.2) }, g);
  } else {
    el("path", { class: "line", d, stroke: c, "stroke-width": w, "stroke-dasharray": dash, ...markers }, g);
  }
  el("path", { class: "hit", d }, g);
  g.addEventListener("mouseenter", (ev) => showEdgeTip(e, ev));
  g.addEventListener("mousemove", moveTip);
  g.addEventListener("mouseleave", hideTip);
  g.addEventListener("click", (ev) => { ev.stopPropagation(); select(e.s === S.selected ? e.t : e.s, { center: true }); });
  return g;
}

function setEdgeD(g, pts) {
  const d = pathD(pts);
  for (const p of g.querySelectorAll("path")) p.setAttribute("d", d);
}

const SHAPES = {
  header: (c) => `<circle r="5" fill="${c}"/>`,
  source: (c) => `<rect x="-4.6" y="-4.6" width="9.2" height="9.2" rx="2.2" fill="${c}"/>`,
  lib: (c) => `<path d="M-5.5,0 L-2.8,-4.8 L2.8,-4.8 L5.5,0 L2.8,4.8 L-2.8,4.8 z" fill="none" stroke="${c}" stroke-width="1.6"/>`,
  external: (c) => `<path d="M-5.5,0 L-2.8,-4.8 L2.8,-4.8 L5.5,0 L2.8,4.8 L-2.8,4.8 z" fill="none" stroke="${c}" stroke-width="1.6" stroke-dasharray="2 1.6"/>`,
  missing: () => `<circle r="6" fill="var(--danger)"/><path d="M0,-3.2 V0.8" stroke="#fff" stroke-width="1.6" stroke-linecap="round"/><circle cy="3" r=".9" fill="#fff"/>`,
  module: (c) => `<rect x="-6" y="-6" width="12" height="12" rx="3" fill="none" stroke="${c}" stroke-width="1.6"/><rect x="-2.6" y="-2.6" width="5.2" height="5.2" rx="1" fill="${c}"/>`,
  class: (c) => `<circle r="5.2" fill="${c}"/>`,
  struct: (c) => `<rect x="-4.6" y="-4.6" width="9.2" height="9.2" rx="2.2" fill="${c}"/>`,
  union: (c) => `<path d="M0,-5.4 L5.2,4.2 L-5.2,4.2 z" fill="${c}"/>`,
  enum: (c) => `<path d="M0,-5.6 L5.6,0 L0,5.6 L-5.6,0 z" fill="${c}"/>`,
  interface: (c) => `<circle r="4.6" fill="none" stroke="${c}" stroke-width="2"/>`,
};

function makeNode(n) {
  const c = groupColor(n.group);
  const flags = new Set(n.flags);
  const cls = ["node", n.kind];
  for (const f of ["cycle", "missing", "abstract"]) if (flags.has(f)) cls.push(f);
  const g = el("g", { class: cls.join(" "), "data-id": n.id });
  const w = n.w, hh = n.h, x0 = -w / 2, y0 = -hh / 2;
  const rx = n.kind === "module" ? 9 : n.kind === "lib" || n.kind === "external" ? 7 : hh / 2;
  el("rect", { class: "sel-halo", x: x0 - 3, y: y0 - 3, width: w + 6, height: hh + 6, rx: rx + 3 }, g);
  if (flags.has("cycle")) el("rect", { class: "alert", x: x0 - 4.5, y: y0 - 4.5, width: w + 9, height: hh + 9, rx: rx + 4.5 }, g);
  el("rect", { class: "body", x: x0, y: y0, width: w, height: hh, rx }, g);
  el("rect", { class: "ring", x: x0 + 0.5, y: y0 + 0.5, width: w - 1, height: hh - 1, rx: rx - 0.5, stroke: c }, g);
  const glyph = el("g", { transform: `translate(${x0 + 17},0)` }, g);
  glyph.innerHTML = (SHAPES[n.kind] || SHAPES.header)(c);
  const label = el("text", { class: "lbl", x: x0 + 30, y: 0.5 }, g);
  label.textContent = n.label;
  if (n.badge) {
    const bw = n.badge.length * 6.2 + 10;
    const bx = w / 2 - 7 - bw;
    el("rect", { class: "badge-bg", x: bx, y: -8.5, width: bw, height: 17, rx: 5, fill: c }, g);
    const bt = el("text", { class: "badge", x: bx + bw / 2, y: 0.5, fill: c }, g);
    bt.textContent = n.badge;
  }
  if (flags.has("no-guard")) el("circle", { class: "warn-dot", cx: w / 2 - 3, cy: y0 + 3, r: 3.5 }, g);
  g.addEventListener("mouseenter", (ev) => { S.hovered = n.id; applyHighlight(); showNodeTip(n, ev); });
  g.addEventListener("mousemove", moveTip);
  g.addEventListener("mouseleave", () => { S.hovered = null; applyHighlight(); hideTip(); });
  g.addEventListener("click", (ev) => {
    ev.stopPropagation();
    if (ev.ctrlKey || ev.metaKey) { openNodeInEditor(n.id); return; }
    S.multi = null;
    select(n.id);
  });
  g.addEventListener("dblclick", (ev) => { ev.stopPropagation(); setFocus(S.focus === n.id ? null : n.id); });
  g.addEventListener("contextmenu", (ev) => { ev.preventDefault(); ev.stopPropagation(); nodeContext(ev, n.id); });
  return g;
}

let tween = null;
function render(prev, flash) {
  const gE = $("#edges"), gN = $("#nodes");
  const oldPos = new Map();
  const oldPts = new Map();
  if (prev) {
    for (const n of prev.nodes) oldPos.set(n.id, [n.x, n.y]);
    for (const e of prev.edges) oldPts.set(e.id, e.points);
  }
  gE.textContent = "";
  gN.textContent = "";
  $("#labels").textContent = "";
  S.nodeEls.clear();
  S.edgeEls.clear();
  const order = (e) => (e.kind === "include-lib" ? 0 : S.meta.edge_kinds[e.kind].weak ? 1 : 2);
  const edges = [...S.graph.edges].sort((a, b) => order(a) - order(b));
  for (const e of edges) {
    const g = makeEdge(e);
    gE.appendChild(g);
    S.edgeEls.set(e.id, g);
  }
  for (const n of S.graph.nodes) {
    const g = makeNode(n);
    g.setAttribute("transform", `translate(${n.x},${n.y})`);
    gN.appendChild(g);
    S.nodeEls.set(n.id, g);
    if (flash && n.changed) {
      g.classList.add("flash");
      setTimeout(() => g.classList.remove("flash"), 2700);
    }
  }
  if (tween) cancelAnimationFrame(tween);
  if (!prev) { drawEdgeLabels(); return; }
  // Animate from the previous layout.
  const nodes = S.graph.nodes.map((n) => ({ n, from: oldPos.get(n.id), g: S.nodeEls.get(n.id) }));
  const eds = S.graph.edges.map((e) => {
    const from = oldPts.get(e.id);
    return { e, from: from && from.length === e.points.length ? from : null, g: S.edgeEls.get(e.id) };
  });
  for (const x of nodes) if (!x.from) x.g.style.opacity = 0;
  for (const x of eds) if (!x.from) x.g.style.opacity = 0;
  const t0 = performance.now(), dur = 460;
  const step = (now) => {
    const t = ease(clamp((now - t0) / dur, 0, 1));
    for (const x of nodes) {
      if (x.from) {
        const px = x.from[0] + (x.n.x - x.from[0]) * t, py = x.from[1] + (x.n.y - x.from[1]) * t;
        x.g.setAttribute("transform", `translate(${px},${py})`);
      } else x.g.style.opacity = t;
    }
    for (const x of eds) {
      if (x.from) setEdgeD(x.g, x.e.points.map((p, i) => [x.from[i][0] + (p[0] - x.from[i][0]) * t, x.from[i][1] + (p[1] - x.from[i][1]) * t]));
      else x.g.style.opacity = t * t;
    }
    if (t < 1) tween = requestAnimationFrame(step);
    else {
      for (const x of nodes) x.g.style.opacity = "";
      for (const x of eds) x.g.style.opacity = "";
      tween = null;
      drawEdgeLabels();
    }
  };
  tween = requestAnimationFrame(step);
}

function redrawEdges() {
  for (const e of S.graph.edges) {
    const g = S.edgeEls.get(e.id);
    if (g) setEdgeD(g, e.points);
  }
  drawEdgeLabels();
}

function midpoint(g) {
  const p = g.querySelector("path.line");
  if (!p) return null;
  const L = p.getTotalLength();
  return p.getPointAtLength(L / 2);
}

function drawEdgeLabels() {
  const box = $("#labels");
  box.textContent = "";
  if (!S.graph) return;
  const active = S.hovered || S.selected;
  const want = [];
  for (const e of S.graph.edges) {
    if (!e.label) continue;
    const incident = active && (e.s === active || e.t === active);
    if (S.show.labels || incident) want.push(e);
  }
  if (want.length > 400) return;
  for (const e of want) {
    const g = S.edgeEls.get(e.id);
    const p = g && midpoint(g);
    if (!p) continue;
    let text = e.label;
    if (text.length > 28) text = text.slice(0, 26) + "…";
    const t = el("text", { class: "edge-label", x: p.x, y: p.y + 3.5, fill: kindColor(e.kind) }, box);
    t.textContent = text;
  }
}

// ------------------------------------------------------------------ highlight
function applyHighlight() {
  applyHighlightSvg();
  if (S.style === "term") Term.draw();
  pushState();
}
function applyHighlightSvg() {
  const svg = $("#svg");
  for (const g of svg.querySelectorAll(".hl")) g.classList.remove("hl");
  for (const g of svg.querySelectorAll(".node.sel")) g.classList.remove("sel");
  if (S.selected && S.nodeEls.has(S.selected)) S.nodeEls.get(S.selected).classList.add("sel");
  const active = S.hovered || (S.multi && !S.hovered ? null : S.selected);
  if (S.multi && !S.hovered) {
    svg.classList.add("dim");
    for (const id of S.multi) S.nodeEls.get(id)?.classList.add("hl");
    for (const e of S.graph.edges) if (S.multi.has(e.s) && S.multi.has(e.t)) S.edgeEls.get(e.id)?.classList.add("hl");
    drawEdgeLabels();
    return;
  }
  if (!active || !S.nodeEls.has(active)) {
    svg.classList.remove("dim");
    drawEdgeLabels();
    return;
  }
  svg.classList.add("dim");
  S.nodeEls.get(active).classList.add("hl");
  const gE = $("#edges");
  for (const e of S.adj.get(active) || []) {
    const g = S.edgeEls.get(e.id);
    if (g) { g.classList.add("hl"); gE.appendChild(g); }
    S.nodeEls.get(e.s === active ? e.t : e.s)?.classList.add("hl");
  }
  drawEdgeLabels();
}

// ------------------------------------------------------------------ tooltip
const tip = () => $("#tooltip");
function showNodeTip(n, ev) {
  const k = S.meta.node_kinds[n.kind] || { name: n.kind };
  const m = n.metrics || {};
  const bits = [];
  if (m.lines) bits.push(`${m.lines} lines`);
  if (m.impact !== undefined && n.kind === "header" && S.summary.stats.translation_units) bits.push(`rebuilds ${m.impact}/${S.summary.stats.translation_units} .cpp`);
  if (m.files) bits.push(`${m.files} files`);
  if (m.fields !== undefined) bits.push(`${m.fields} fields · ${m.methods} methods`);
  if (m.users) bits.push(`used by ${m.users} files`);
  const deg = (S.adj.get(n.id) || []).length;
  bits.push(`${deg} connection${deg === 1 ? "" : "s"} shown`);
  tip().innerHTML = `<div class="tt-title"><span class="tt-kind" style="color:${groupColor(n.group)}">${esc(k.name)}</span>${esc(n.label)}</div>
    <div style="color:var(--muted)">${esc(n.sub || "")}</div><div class="tt-code">${esc(bits.join(" · "))}</div>`;
  tip().classList.add("show");
  moveTip(ev);
}
function showEdgeTip(e, ev) {
  const m = S.meta.edge_kinds[e.kind];
  const flags = e.flags.filter((f) => f !== "included").map((f) => ({
    cycle: "part of a cycle", "via-fwd": "only via forward declaration", unused: "possibly unused",
    conditional: "inside #if", "case-mismatch": "path case mismatch", unlinked: "not linked in CMake",
    "no-include": "no includes", guessed: "path guessed", virtual: "virtual", missing: "file missing",
  }[f] || f));
  tip().innerHTML = `<div class="tt-title"><span class="tt-kind" style="color:${kindColor(e.kind)}">${esc(m.name)}</span></div>
    <div>${esc(e.sentence)}</div>${flags.length ? `<div class="tt-code">${esc(flags.join(" · "))}</div>` : ""}`;
  tip().classList.add("show");
  moveTip(ev);
}
function moveTip(ev) {
  const r = $("#stage").getBoundingClientRect();
  const t = tip();
  let x = ev.clientX - r.left + 14, y = ev.clientY - r.top + 14;
  if (x + t.offsetWidth > r.width - 8) x = ev.clientX - r.left - t.offsetWidth - 14;
  if (y + t.offsetHeight > r.height - 8) y = ev.clientY - r.top - t.offsetHeight - 14;
  t.style.left = x + "px";
  t.style.top = y + "px";
}
function hideTip() { tip().classList.remove("show"); }

let toastTimer = null;
function toast(html, err = false, ms = 3200) {
  const t = $("#toast");
  t.className = "toast" + (err ? " err" : "");
  t.innerHTML = `<span class="ic">${err ? "⨯" : "↻"}</span><span>${html}</span>`;
  requestAnimationFrame(() => t.classList.add("show"));
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => t.classList.remove("show"), ms);
}

// ------------------------------------------------------------------ pan / zoom
function applyT() {
  $("#viewport").setAttribute("transform", `translate(${S.t.x},${S.t.y}) scale(${S.t.k})`);
  scheduleMinimap();
}
function stageSize() {
  const r = $("#stage").getBoundingClientRect();
  return [r.width, r.height];
}
function boundsOf(ids) {
  let x0 = Infinity, y0 = Infinity, x1 = -Infinity, y1 = -Infinity;
  const list = ids ? ids.map((i) => S.nodeMap.get(i)).filter(Boolean) : S.graph.nodes;
  for (const n of list) {
    x0 = Math.min(x0, n.x - n.w / 2); x1 = Math.max(x1, n.x + n.w / 2);
    y0 = Math.min(y0, n.y - n.h / 2); y1 = Math.max(y1, n.y + n.h / 2);
  }
  return list.length ? [x0, y0, x1, y1] : [0, 0, 100, 100];
}
function fitTo(ids, animate = true, maxK = 1.3) {
  if (S.style === "term") return Term.fitTo(ids, animate);
  if (!S.graph || !S.graph.nodes.length) return;
  const [x0, y0, x1, y1] = boundsOf(ids);
  const [W, H] = stageSize();
  const pad = 70;
  const k = clamp(Math.min((W - pad * 2) / Math.max(1, x1 - x0), (H - pad * 2) / Math.max(1, y1 - y0)), 0.12, maxK);
  const t = { k, x: W / 2 - ((x0 + x1) / 2) * k, y: H / 2 - ((y0 + y1) / 2) * k };
  animateT(t, animate ? 380 : 0);
}
const fit_ = () => fitTo(null, false);
let tAnim = null;
function animateT(target, dur = 350) {
  if (tAnim) cancelAnimationFrame(tAnim);
  if (!dur) { S.t = target; applyT(); return; }
  const from = { ...S.t }, t0 = performance.now();
  const step = (now) => {
    const p = ease(clamp((now - t0) / dur, 0, 1));
    S.t = { x: from.x + (target.x - from.x) * p, y: from.y + (target.y - from.y) * p, k: from.k + (target.k - from.k) * p };
    applyT();
    if (p < 1) tAnim = requestAnimationFrame(step);
  };
  tAnim = requestAnimationFrame(step);
}
function centerOn(id, k = null) {
  if (S.style === "term") return Term.centerOn(id, k);
  const n = S.nodeMap.get(id);
  if (!n) return;
  const [W, H] = stageSize();
  const kk = k ?? Math.max(S.t.k, 0.85);
  animateT({ k: kk, x: W / 2 - n.x * kk, y: H / 2 - n.y * kk });
}
function zoomBy(f, cx, cy) {
  if (S.style === "term") return Term.zoomBy(f, cx, cy);
  const [W, H] = stageSize();
  if (cx === undefined) { cx = W / 2; cy = H / 2; }
  const k = clamp(S.t.k * f, 0.06, 4);
  const r = k / S.t.k;
  S.t = { k, x: cx - (cx - S.t.x) * r, y: cy - (cy - S.t.y) * r };
  applyT();
}

function setupPanZoom() {
  const svg = $("#svg");
  let drag = null;
  svg.addEventListener("wheel", (ev) => {
    ev.preventDefault();
    const r = svg.getBoundingClientRect();
    const scale = ev.deltaMode === 1 ? 18 : 1;
    if (ev.ctrlKey || !ev.shiftKey && Math.abs(ev.deltaX) < 1) {
      zoomBy(Math.exp(-ev.deltaY * scale * (ev.ctrlKey ? 0.006 : 0.0016)), ev.clientX - r.left, ev.clientY - r.top);
    } else {
      S.t.x -= (ev.shiftKey ? ev.deltaY : ev.deltaX) * scale;
      S.t.y -= ev.shiftKey ? 0 : 0;
      applyT();
    }
  }, { passive: false });
  svg.addEventListener("pointerdown", (ev) => {
    if (ev.button !== 0 && ev.button !== 1) return;
    drag = { x: ev.clientX, y: ev.clientY, tx: S.t.x, ty: S.t.y, moved: false, id: ev.pointerId, onNode: !!ev.target.closest(".node,.edge") };
  });
  window.addEventListener("pointermove", (ev) => {
    if (!drag || ev.pointerId !== drag.id) return;
    const dx = ev.clientX - drag.x, dy = ev.clientY - drag.y;
    if (!drag.moved && Math.hypot(dx, dy) > 3) {
      drag.moved = true;
      svg.classList.add("panning");
      svg.setPointerCapture(drag.id);
      hideTip();
    }
    if (drag.moved) {
      S.t.x = drag.tx + dx;
      S.t.y = drag.ty + dy;
      applyT();
    }
  });
  window.addEventListener("pointerup", (ev) => {
    if (!drag || ev.pointerId !== drag.id) return;
    const wasClick = !drag.moved && !drag.onNode;
    svg.classList.remove("panning");
    drag = null;
    if (wasClick) {
      S.selected = null;
      S.multi = null;
      applyHighlight();
      showSummary();
    }
  });
  svg.addEventListener("dblclick", (ev) => { if (!ev.target.closest(".node")) fitTo(null); });
  svg.addEventListener("contextmenu", (ev) => { if (!ev.target.closest(".node")) { ev.preventDefault(); nodeContext(ev, null); } });
  $("#zoom-in").onclick = () => zoomBy(1.25);
  $("#zoom-out").onclick = () => zoomBy(0.8);
  $("#zoom-fit").onclick = () => fitTo(null);
  window.addEventListener("resize", scheduleMinimap);
}

// ------------------------------------------------------------------ minimap
let mmPending = false;
function scheduleMinimap() {
  if (mmPending) return;
  mmPending = true;
  requestAnimationFrame(() => { mmPending = false; drawMinimap(); });
}
let mmGeom = null;
function drawMinimap() {
  const c = $("#minimap");
  if (!S.graph) return;
  const dpr = window.devicePixelRatio || 1;
  const W = c.clientWidth, H = c.clientHeight;
  c.width = W * dpr; c.height = H * dpr;
  const ctx = c.getContext("2d");
  ctx.scale(dpr, dpr);
  ctx.clearRect(0, 0, W, H);
  if (S.style === "term") { mmGeom = Term.drawMini(ctx, W, H); return; }
  if (!S.graph.nodes.length) return;
  const [x0, y0, x1, y1] = boundsOf(null);
  const pad = 10;
  const s = Math.min((W - pad * 2) / Math.max(1, x1 - x0), (H - pad * 2) / Math.max(1, y1 - y0));
  const ox = pad + ((W - pad * 2) - (x1 - x0) * s) / 2 - x0 * s;
  const oy = pad + ((H - pad * 2) - (y1 - y0) * s) / 2 - y0 * s;
  mmGeom = { s, ox, oy };
  ctx.globalAlpha = 0.35;
  ctx.lineWidth = 0.8;
  for (const e of S.graph.edges) {
    ctx.strokeStyle = kindColor(e.kind);
    ctx.beginPath();
    e.points.forEach(([x, y], i) => (i ? ctx.lineTo(ox + x * s, oy + y * s) : ctx.moveTo(ox + x * s, oy + y * s)));
    ctx.stroke();
  }
  ctx.globalAlpha = 1;
  for (const n of S.graph.nodes) {
    ctx.fillStyle = groupColor(n.group);
    const w = Math.max(2, n.w * s), hh = Math.max(2, n.h * s);
    ctx.globalAlpha = S.selected === n.id ? 1 : 0.85;
    ctx.fillRect(ox + n.x * s - w / 2, oy + n.y * s - hh / 2, w, hh);
  }
  ctx.globalAlpha = 1;
  const [SW, SH] = stageSize();
  const vx = -S.t.x / S.t.k, vy = -S.t.y / S.t.k, vw = SW / S.t.k, vh = SH / S.t.k;
  ctx.strokeStyle = cssVar("--accent");
  ctx.lineWidth = 1.5;
  ctx.fillStyle = "rgba(110,168,254,.08)";
  ctx.fillRect(ox + vx * s, oy + vy * s, vw * s, vh * s);
  ctx.strokeRect(ox + vx * s, oy + vy * s, vw * s, vh * s);
}
function setupMinimap() {
  const c = $("#minimap");
  let down = false;
  const go = (ev) => {
    if (!mmGeom) return;
    const r = c.getBoundingClientRect();
    const gx = (ev.clientX - r.left - mmGeom.ox) / mmGeom.s, gy = (ev.clientY - r.top - mmGeom.oy) / mmGeom.s;
    if (S.style === "term") { Term.panToGraph(gx, gy); return; }
    const [W, H] = stageSize();
    S.t.x = W / 2 - gx * S.t.k;
    S.t.y = H / 2 - gy * S.t.k;
    applyT();
  };
  c.addEventListener("pointerdown", (ev) => { down = true; c.setPointerCapture(ev.pointerId); go(ev); });
  c.addEventListener("pointermove", (ev) => down && go(ev));
  c.addEventListener("pointerup", () => (down = false));
}

// ------------------------------------------------------------------ selection & details
async function select(id, { center = false, insight = null } = {}) {
  S.selected = id;
  applyHighlight();
  if (center) centerOn(id);
  let d;
  try {
    d = await api("/api/node", { id, view: S.view });
  } catch (err) {
    return;
  }
  if (S.selected !== id) return;
  showDetails(d, insight);
  scheduleMinimap();
}

// Claude asked (through `cppgraph mcp`) to show a node.
async function runRemote(c) {
  if (!c || !c.id) return;
  if (c.action === "focus") {
    if (c.view && c.view !== S.view) await setView(c.view, { keepSelection: true });
    await setFocus(c.id);
  } else {
    await navigate(c.id, c.view);
  }
  const n = S.nodeMap.get(c.id);
  if (n) toast(`Claude is pointing at <code>${esc(n.label)}</code>`);
}

async function copyForClaude(id) {
  try {
    const r = await fetch(`/api/context?id=${encodeURIComponent(id)}&view=${encodeURIComponent(S.view)}`);
    if (!r.ok) throw new Error(r.status);
    await copyText(await r.text());
    toast("Copied this node and all its connections, ready to paste to Claude");
  } catch (e) {
    toast("Could not copy: " + esc(String(e)), true);
  }
}

async function navigate(id, view) {
  remember();
  if (view && view !== S.view) await setView(view, { keepSelection: true, noHistory: true });
  if (!S.nodeMap.has(id)) {
    if (S.focus) {
      await setFocus(id);
      return;
    }
    toast("That node is hidden by the current filters", true);
    return;
  }
  S.multi = null;
  await select(id, { center: true });
}

function actionBtn(label, icon, onclick, primary = false) {
  return h("button", { class: "btn" + (primary ? " primary" : ""), onclick, html: icon + `<span>${esc(label)}</span>` });
}
const IC_FOCUS = '<svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.6"><circle cx="8" cy="8" r="2.4"/><path d="M8 1.5v2.4M8 12.1v2.4M1.5 8h2.4M12.1 8h2.4"/></svg>';
const IC_OPEN = '<svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.6"><path d="M9 2.5h4.5V7M13.5 2.5 7.5 8.5M12 10v3.5H2.5V4H6"/></svg>';

function showDetails(d, insight = null) {
  const box = $("#details");
  box.innerHTML = "";
  const root = h("div", { class: "details" });
  root.appendChild(h("div", { class: "kind-line" },
    h("span", { class: "kchip", style: { color: tone(d.color) } }, d.kind_name),
    d.group && !d.group.startsWith("(") ? h("span", { class: "kchip", style: { color: "var(--muted)" } }, d.group) : null,
    ...d.flags.filter((f) => ["cycle", "template", "abstract", "no-guard", "executable", "missing"].includes(f)).map((f) =>
      h("span", { class: "kchip", style: { color: f === "cycle" || f === "missing" ? "var(--danger)" : f === "no-guard" ? "var(--warn)" : "var(--muted)" } },
        { cycle: "in a cycle", template: "template", abstract: "abstract", "no-guard": "no include guard", executable: "executable", missing: "missing" }[f]))));
  root.appendChild(h("h2", {}, d.label));
  if (d.path) root.appendChild(h("div", { class: "path", title: "Open in editor", onclick: () => openEditor(d.path, d.line) }, d.path + (d.line && d.line > 1 ? `:${d.line}` : "")));
  else if (d.sub) root.appendChild(h("div", { class: "path" }, d.sub));
  const acts = h("div", { class: "actions" });
  acts.appendChild(actionBtn(S.focus === d.id ? "Exit focus" : "Focus", IC_FOCUS, () => (S.focus === d.id ? setFocus(null) : setFocus(d.id)), true));
  if (d.path) acts.appendChild(actionBtn("Open in editor", IC_OPEN, () => openEditor(d.path, d.line)));
  root.appendChild(acts);
  if (d.impact_ratio !== null && d.impact_ratio !== undefined) {
    const imp = d.facts.find((f) => f[0] === "Rebuilds");
    root.appendChild(h("div", { class: "impact" },
      h("div", { class: "txt" }, "Editing this header recompiles ", h("b", {}, imp ? imp[1] : ""), "."),
      h("div", { class: "bar" }, h("div", { style: { width: Math.max(2, d.impact_ratio * 100) + "%", backgroundPosition: `${-(1 - d.impact_ratio) * 150}px 0` } }))));
  }
  const facts = d.facts.filter((f) => f[0] !== "Rebuilds");
  if (facts.length) {
    root.appendChild(h("div", { class: "facts" }, ...facts.map(([k, v]) => h("div", {}, h("div", { class: "k" }, k), h("div", { class: "v" }, String(v))))));
  }
  const ins = insight ? [insight, ...d.insights.filter((i) => i.title !== insight.title)] : d.insights;
  for (const i of ins) {
    root.appendChild(h("div", { class: `callout ${i.severity}` }, h("div", { class: "ct" }, i.title), h("div", { class: "cd" }, i.detail)));
  }
  for (const sec of d.sections) {
    const s = h("div", { class: "sec" });
    const head = h("div", { class: "sec-h" });
    if (S.meta.edge_kinds[sec.kind]) {
      const sample = edgeSample(sec.kind, 30, 12);
      if (sec.dir === "in") sample.style.transform = "scaleX(-1)";
      head.appendChild(sample);
    }
    head.appendChild(document.createTextNode(sec.title));
    head.appendChild(h("span", { class: "n" }, String(sec.items.length)));
    s.appendChild(head);
    const limit = 60;
    sec.items.slice(0, limit).forEach((it) => s.appendChild(detailRow(it, d)));
    if (sec.items.length > limit) s.appendChild(h("div", { class: "more" }, `+ ${sec.items.length - limit} more`));
    root.appendChild(s);
  }
  box.appendChild(root);
}

function detailRow(it, d) {
  const tags = [];
  for (const f of it.flags || []) {
    const t = { cycle: ["cycle", true], unused: ["unused?", true], "via-fwd": ["fwd only", false], conditional: ["#if", false], "case-mismatch": ["case!", true], unlinked: ["not linked", true], missing: ["missing", true], virtual: ["virtual", false] }[f];
    if (t) tags.push(h("span", { class: "tag" + (t[1] ? " bad" : "") }, t[0]));
  }
  const peekBtn = it.path && it.line ? h("button", { class: "peek", title: it.code || "Show code" }, "</>") : null;
  const row = h("div", { class: "row", title: it.sentence || "" },
    h("span", { class: "d", style: { background: tone(it.color || "#8b949e") } }),
    h("span", { class: "l" }, it.label, it.note ? h("span", { class: "nt", style: { marginLeft: "8px" } }, it.note) : null),
    h("span", {}, ...tags),
    peekBtn || h("span"));
  const wrap = h("div", {}, row);
  row.addEventListener("click", (ev) => {
    if (ev.target === peekBtn) return;
    navigate(it.id, it.view || S.view);
  });
  row.addEventListener("mouseenter", () => { if (S.nodeMap.has(it.id)) { S.hovered = it.id; applyHighlight(); } });
  row.addEventListener("mouseleave", () => { S.hovered = null; applyHighlight(); });
  if (peekBtn) {
    peekBtn.addEventListener("click", async (ev) => {
      ev.stopPropagation();
      const existing = wrap.querySelector(".snippet");
      if (existing) { existing.remove(); return; }
      const sn = await api("/api/snippet", { path: it.path, line: it.line });
      if (!sn || !sn.lines) return;
      const box = h("div", { class: "snippet" },
        h("div", { class: "head" }, h("span", {}, `${sn.path.split("/").pop()}:${sn.line}`), h("a", { onclick: () => openEditor(sn.path, sn.line) }, "open ↗")),
        ...sn.lines.map((ln, i) => h("div", { class: "ln" + (sn.start + i === sn.line ? " hit" : "") }, h("span", { class: "no" }, String(sn.start + i)), h("span", {}, ln || " "))));
      wrap.appendChild(box);
    });
  }
  return wrap;
}

function showSummary() {
  const s = S.summary;
  if (!s) return;
  const box = $("#details");
  box.innerHTML = "";
  const root = h("div", { class: "details summary" });
  root.appendChild(h("div", { class: "kind-line" }, h("span", { class: "kchip", style: { color: "var(--accent)" } }, "Project")));
  root.appendChild(h("h2", {}, s.name));
  root.appendChild(h("div", { class: "root" }, s.root));
  const st = s.stats;
  root.appendChild(h("div", { class: "facts" },
    ...[["Files", st.files], ["Lines", st.lines.toLocaleString()], ["Headers", st.headers], ["Sources", st.sources], ["Types", st.types], ["Modules", st.modules], ["Includes", st.includes], ["Libraries", st.libraries]]
      .map(([k, v]) => h("div", {}, h("div", { class: "k" }, k), h("div", { class: "v" }, String(v))))));
  root.appendChild(h("div", { class: "status-line" },
    s.compile_db ? h("span", { class: "ok" }, "●") : h("span", { class: "warn" }, "●"),
    s.compile_db ? `Using compile_commands.json from ${s.build_dir.split("/").pop()} (${st.translation_units} translation units)` : "No compile_commands.json found, include paths are guessed"));
  if (s.heavy.length) {
    const sec = h("div", { class: "sec" }, h("div", { class: "sec-h" }, "Most expensive headers to touch"));
    const max = Math.max(...s.heavy.map((x) => x.impact));
    for (const x of s.heavy) {
      sec.appendChild(h("div", { class: "heavy-row", title: `Editing ${x.label} recompiles ${x.impact} of ${x.of} .cpp files`, onclick: () => navigate(x.id, "files") },
        h("span", { class: "l" }, x.label),
        h("div", { class: "bar" }, h("div", { style: { width: (x.impact / Math.max(1, x.of)) * 100 + "%", background: tone(x.color) } })),
        h("span", { class: "n" }, `${x.impact}/${x.of}`)));
    }
    root.appendChild(sec);
  }
  const keys = h("div", { class: "sec" }, h("div", { class: "sec-h" }, "Shortcuts"));
  const k = h("div", { class: "keys" });
  for (const [key, what] of [["Ctrl+Right-click", "Open in editor"], ["Right-click", "Everything else"], ["1 2 3", "Modules · Files · Types"], ["T", "Terminal look"], ["/", "Search"], ["← ↑ → ↓", "Walk between nodes"], ["Enter", "Focus on the selection"], ["Alt+←", "Back"]]) {
    k.appendChild(h("kbd", {}, key));
    k.appendChild(h("span", {}, what));
  }
  keys.appendChild(k);
  keys.appendChild(h("button", { class: "btn ghost", onclick: showShortcuts }, "All shortcuts  ?"));
  root.appendChild(keys);
  box.appendChild(root);
}

async function openEditor(path, line) {
  const r = await post("/api/open", { path, line: line || 1 });
  if (r && r.ok) toast(`Opened <code>${esc(path.split("/").pop())}:${line || 1}</code> in ${esc(r.editor || "editor")}`);
  else toast(`Could not open an editor${r && r.error ? ": " + esc(r.error) : ""}. <a href="#" onclick="chooseEditor();return false">Choose editor…</a>`, true, 7000);
}

// ------------------------------------------------------------------ focus
async function setFocus(id, { user = true, keepDir = false } = {}) {
  if (user) remember();
  if (id && !keepDir && S.focus !== id) S.dir = "both";
  S.focus = id;
  S.multi = null;
  if (id) S.selected = id;
  await loadGraph({ animate: true, fit: true });
  if (id) { select(id); } else { applyHighlight(); if (S.selected) fitTo(null); }
}
function updateFocusBar() {
  const bar = $("#focus-bar");
  if (!S.focus || !S.nodeMap.has(S.focus)) { bar.hidden = true; return; }
  bar.hidden = false;
  $("#focus-name").textContent = S.nodeMap.get(S.focus).label;
  $("#depth").textContent = S.depth;
  for (const b of $("#focus-dir").children) b.classList.toggle("active", b.dataset.dir === S.dir);
}
function setupFocusBar() {
  $("#focus-close").onclick = () => setFocus(null);
  $("#depth-minus").onclick = () => { if (S.depth > 1) { S.depth--; loadGraph({ animate: true, fit: true }); } };
  $("#depth-plus").onclick = () => { if (S.depth < 9) { S.depth++; loadGraph({ animate: true, fit: true }); } };
  for (const b of $("#focus-dir").children) b.onclick = () => { S.dir = b.dataset.dir; loadGraph({ animate: true, fit: true }); };
}

// ------------------------------------------------------------------ search
function setupSearch() {
  const input = $("#search"), box = $("#search-results");
  let results = [], sel = 0, timer = null;
  const draw = () => {
    box.innerHTML = "";
    if (!input.value.trim()) { box.hidden = true; return; }
    box.hidden = false;
    if (!results.length) { box.appendChild(h("div", { class: "none" }, "No matches")); return; }
    results.forEach((r, i) => {
      const k = S.meta.node_kinds[r.kind] || { badge: r.kind };
      box.appendChild(h("div", { class: "result" + (i === sel ? " sel" : ""), onmousedown: (ev) => { ev.preventDefault(); choose(i); } },
        h("span", { class: "d", style: { width: "8px", height: "8px", borderRadius: "50%", background: groupColor(r.group), flex: "none" } }),
        h("span", { class: "lbl" }, r.label),
        h("span", { class: "view" }, S.meta.view_titles[r.view]),
        h("span", { class: "sub" }, r.sub || "")));
    });
  };
  const choose = (i) => {
    const r = results[i];
    if (!r) return;
    input.value = "";
    box.hidden = true;
    input.blur();
    if (S.focus) S.focus = null;
    navigate(r.id, r.view);
  };
  input.addEventListener("input", () => {
    clearTimeout(timer);
    timer = setTimeout(async () => {
      const q = input.value.trim();
      results = q ? await api("/api/search", { q }) : [];
      sel = 0;
      draw();
    }, 70);
  });
  input.addEventListener("keydown", (ev) => {
    if (ev.key === "ArrowDown") { sel = Math.min(results.length - 1, sel + 1); draw(); ev.preventDefault(); }
    else if (ev.key === "ArrowUp") { sel = Math.max(0, sel - 1); draw(); ev.preventDefault(); }
    else if (ev.key === "Enter") { choose(sel); ev.preventDefault(); }
    else if (ev.key === "Escape") { input.value = ""; box.hidden = true; input.blur(); ev.stopPropagation(); }
  });
  input.addEventListener("blur", () => setTimeout(() => (box.hidden = true), 120));
  input.addEventListener("focus", () => input.value && draw());
}

// ------------------------------------------------------------------ keyboard
function posOf(n) {
  if (S.style === "term") return Term.positionOf(n.id) || [n.x, n.y];
  return [n.x, n.y];
}
function walk(dir) {
  if (!S.graph || !S.graph.nodes.length) return;
  const cur = S.nodeMap.get(S.selected);
  if (!cur) {
    let cx, cy;
    if (S.style === "term") [cx, cy] = Term.viewCenter();
    else { const [W, H] = stageSize(); cx = (W / 2 - S.t.x) / S.t.k; cy = (H / 2 - S.t.y) / S.t.k; }
    const dist = (n) => { const [x, y] = posOf(n); return Math.hypot(x - cx, y - cy); };
    const best = S.graph.nodes.reduce((a, n) => (dist(n) < dist(a) ? n : a));
    select(best.id, { center: true });
    return;
  }
  const v = { left: [-1, 0], right: [1, 0], up: [0, -1], down: [0, 1] }[dir];
  const [curX, curY] = posOf(cur);
  let best = null, bestScore = Infinity;
  for (const n of S.graph.nodes) {
    if (n.id === cur.id) continue;
    const [nx, ny] = posOf(n);
    const dx = nx - curX, dy = ny - curY;
    const along = dx * v[0] + dy * v[1];
    if (along <= 1) continue;
    const across = Math.abs(dx * v[1] - dy * v[0]);
    const score = along + across * (v[0] ? 2.5 : 0.6);
    if (score < bestScore) { bestScore = score; best = n; }
  }
  if (best) select(best.id, { center: true });
}

function setupKeys() {
  window.addEventListener("keydown", (ev) => {
    if ($("#ctx").classList.contains("show") && ev.key === "Escape") { closeContext(); ev.preventDefault(); return; }
    if (!$("#modal").hidden) {
      if (ev.key === "Escape") { closeModal(); ev.preventDefault(); }
      return;
    }
    const typing = ev.target.tagName === "INPUT" || ev.target.tagName === "TEXTAREA";
    const k = ev.key;
    const ctrl = ev.ctrlKey || ev.metaKey;
    // Shortcuts with modifiers work everywhere (in the desktop app most are menu accelerators).
    if (ctrl && !ev.altKey) {
      const lower = k.toLowerCase();
      let cmdName = null, arg;
      if (lower === "f" || lower === "k" || lower === "p") cmdName = "search";
      else if (k === "1" || k === "2" || k === "3") { cmdName = "view"; arg = S.meta.views[+k - 1]; }
      else if (k === "0") cmdName = "fit";
      else if (k === "=" || k === "+") cmdName = "zoom-in";
      else if (k === "-") cmdName = "zoom-out";
      else if (lower === "e" && !ev.shiftKey) cmdName = "open-editor";
      else if (lower === "c" && ev.shiftKey) cmdName = "copy-path";
      else if (lower === "t" && ev.shiftKey) cmdName = "terminal";
      else if (lower === "t") cmdName = "style";
      else if (lower === "i") cmdName = "next-insight";
      else if (k === ",") cmdName = "choose-editor";
      else if (lower === "l") cmdName = "claude";
      else if (k === "/" || k === "?") cmdName = "shortcuts";
      if (cmdName) { ev.preventDefault(); command(cmdName, arg); }
      return;
    }
    if (ev.altKey) {
      if (k === "ArrowLeft") { command("back"); ev.preventDefault(); }
      else if (k === "ArrowRight") { command("forward"); ev.preventDefault(); }
      return;
    }
    if (k === "F1") { command("shortcuts"); ev.preventDefault(); return; }
    if (k === "F5") { command("rescan"); ev.preventDefault(); return; }
    if (typing) return;
    if (k === "/" && !ev.shiftKey) { command("search"); ev.preventDefault(); }
    else if (k === "1" || k === "2" || k === "3") command("view", S.meta.views[+k - 1]);
    else if (k === "Tab") { command("view", S.meta.views[(S.meta.views.indexOf(S.view) + (ev.shiftKey ? 2 : 1)) % 3]); ev.preventDefault(); }
    else if (k === "f" || k === "F") command("fit");
    else if (k === "c") command("center");
    else if (k === "l" || k === "L") command("libs");
    else if (k === "t") command("style");
    else if (k === "T") command("terminal");
    else if (k === "o" || k === "e") command("open-editor");
    else if (k === "i") command("next-insight");
    else if (k === "I") command("prev-insight");
    else if (k === "a") { command("ask"); ev.preventDefault(); }
    else if (k === "+" || k === "=") command("zoom-in");
    else if (k === "-" || k === "_") command("zoom-out");
    else if (k === "Enter" || k === " ") { command("focus"); ev.preventDefault(); }
    else if (k === "]") command("depth", +1);
    else if (k === "[") command("depth", -1);
    else if (k === "d") command("direction");
    else if (k === "ArrowLeft") { walk("left"); ev.preventDefault(); }
    else if (k === "ArrowRight") { walk("right"); ev.preventDefault(); }
    else if (k === "ArrowUp") { walk("up"); ev.preventDefault(); }
    else if (k === "ArrowDown") { walk("down"); ev.preventDefault(); }
    else if (k === "?" || (k === "/" && ev.shiftKey)) command("shortcuts");
    else if (k === "Backspace") command("back");
    else if (k === "Escape") {
      if (S.multi) { S.multi = null; applyHighlight(); }
      else if (S.focus) setFocus(null);
      else if (S.selected) { S.selected = null; applyHighlight(); showSummary(); }
    }
  });
  // Mouse back / forward buttons.
  window.addEventListener("mouseup", (ev) => {
    if (ev.button === 3) { ev.preventDefault(); command("back"); }
    else if (ev.button === 4) { ev.preventDefault(); command("forward"); }
  });
}

// ------------------------------------------------------------------ commands
const COMMANDS = {
  view: (v) => setView(v, { user: true }),
  search: () => { const i = $("#search"); i.focus(); i.select(); },
  fit: () => fitTo(null),
  center: () => (S.selected ? centerOn(S.selected) : fitTo(null)),
  "zoom-in": () => zoomBy(1.25),
  "zoom-out": () => zoomBy(0.8),
  style: (v) => setStyle(v || (S.style === "term" ? "graph" : "term")),
  theme: () => toggleTheme(),
  libs: () => { S.show.libs = !S.show.libs; saveSettings(); buildToggles(); loadGraph({ animate: true }); },
  "open-editor": (id) => openNodeInEditor(id || S.selected),
  "copy-path": (id) => copyNode(id || S.selected, "path"),
  "copy-name": (id) => copyNode(id || S.selected, "name"),
  reveal: (id) => revealNode(id || S.selected),
  terminal: (id) => openTerminal(id || S.focus || S.selected),
  focus: (id) => { const n = id || S.selected; if (n) setFocus(S.focus === n ? null : n, { user: true }); },
  "focus-dir": ([id, dir]) => { S.dir = dir; setFocus(id, { user: true, keepDir: true }); },
  "exit-focus": () => S.focus && setFocus(null, { user: true }),
  depth: (d) => { if (S.focus) { S.depth = clamp(S.depth + d, 1, 9); loadGraph({ animate: true, fit: true }); } },
  direction: () => { if (S.focus) { S.dir = { both: "out", out: "in", in: "both" }[S.dir]; loadGraph({ animate: true, fit: true }); } },
  back: () => goHistory(-1),
  forward: () => goHistory(1),
  rescan: async () => { toast("Rescanning…"); await post("/api/refresh"); },
  "next-insight": () => stepInsight(1),
  "prev-insight": () => stepInsight(-1),
  shortcuts: () => showShortcuts(),
  "choose-editor": () => chooseEditor(),
  select: (id) => navigate(id, null),
};
function command(name, arg) {
  closeContext();
  const fn = COMMANDS[name];
  if (fn) return fn(arg);
}
// The desktop app's menus call in here.
window.cppgraph = { command };

const native = window.webkit && window.webkit.messageHandlers && window.webkit.messageHandlers.cppgraph;
function nativeSend(msg) {
  if (native) native.postMessage(JSON.stringify(msg));
}
let stateTimer = null;
let lastLive = "";
function pushState() {
  if (stateTimer) return;
  stateTimer = setTimeout(() => {
    stateTimer = null;
    const n = S.selected && S.nodeMap.get(S.selected);
    // Tell cppgraph (and through it Claude) what the user is looking at.
    const live = JSON.stringify({ view: S.view, selected: S.selected || null, focus: S.focus || null });
    if (window.Chat) Chat.renderCtx();
    if (live !== lastLive) { lastLive = live; post("/api/state", JSON.parse(live)).catch(() => {}); }
    if (!native) return;
    nativeSend({ type: "state", view: S.view, style: S.style, theme: S.theme, selected: !!n, hasPath: !!(n && n.path),
                 focus: !!S.focus, back: S.back.length > 0, fwd: S.fwd.length > 0, title: S.summary && S.summary.name,
                 chat: !!(window.Chat && Chat.isOpen()) });
  }, 30);
}

// ------------------------------------------------------------------ style switch
async function setStyle(style) {
  if (style === S.style) return;
  S.style = style;
  saveSettings();
  applyStyleClass();
  hideTip();
  await loadGraph({ fit: false });
  if (S.selected) centerOn(S.selected); else fitTo(null, false);
  toast(style === "term" ? "Terminal look · <kbd>T</kbd> switches back" : "Graph look");
}
function applyStyleClass() {
  $("#stage").classList.toggle("term-mode", S.style === "term");
  for (const b of $("#style-switch").children) b.classList.toggle("active", b.dataset.style === S.style);
  pushState();
}

// ------------------------------------------------------------------ history
function snapshot() {
  return { view: S.view, focus: S.focus, depth: S.depth, dir: S.dir, selected: S.selected };
}
function remember() {
  const cur = snapshot();
  const last = S.back[S.back.length - 1];
  if (last && JSON.stringify(last) === JSON.stringify(cur)) return;
  S.back.push(cur);
  if (S.back.length > 60) S.back.shift();
  S.fwd = [];
}
async function goHistory(dir) {
  const from = dir < 0 ? S.back : S.fwd, to = dir < 0 ? S.fwd : S.back;
  if (!from.length) { toast(dir < 0 ? "Nothing to go back to" : "Nothing to go forward to"); return; }
  to.push(snapshot());
  const st = from.pop();
  const viewChanged = st.view !== S.view;
  S.view = st.view; S.focus = st.focus; S.depth = st.depth; S.dir = st.dir; S.selected = st.selected; S.multi = null;
  buildViews(); buildLegend(); buildToggles();
  await loadGraph({ animate: !viewChanged, fit: viewChanged || !!st.focus });
  if (S.selected && S.nodeMap.has(S.selected)) select(S.selected, { center: !st.focus });
  else { S.selected = null; applyHighlight(); showSummary(); }
}

// ------------------------------------------------------------------ node actions
function nodeOf(id) {
  return id && S.nodeMap.get(id);
}
function openNodeInEditor(id) {
  const n = nodeOf(id);
  if (!n) { toast("Select a node first", true); return; }
  if (!n.path) { toast(`${esc(n.label)} has no file to open`, true); return; }
  openEditor(n.path, n.line || 1);
}
async function copyText(text) {
  if (native) { nativeSend({ type: "copy", text }); return true; }
  try { await navigator.clipboard.writeText(text); return true; } catch (_) { /* fall through */ }
  const ta = h("textarea", { style: { position: "fixed", opacity: 0 } }, text);
  document.body.appendChild(ta); ta.select();
  const ok = document.execCommand("copy");
  ta.remove();
  return ok;
}
async function copyNode(id, what) {
  const n = nodeOf(id);
  if (!n) { toast("Select a node first", true); return; }
  const text = what === "path" ? (n.path ? `${S.summary.root}/${n.path}` : n.label) : n.label;
  if (await copyText(text)) toast(`Copied <code>${esc(text.length > 70 ? "…" + text.slice(-68) : text)}</code>`);
}
async function revealNode(id) {
  const n = nodeOf(id);
  const r = await post("/api/reveal", { path: n && n.path ? n.path : "" });
  if (!r.ok) toast("Could not open the file manager", true);
}
async function openTerminal(id) {
  const r = await post("/api/terminal", { view: S.view, focus: id || "" });
  if (r.ok) toast(`Opened the terminal version in ${esc(r.terminal)}`);
  else toast(`Could not open a terminal: ${esc(r.error || "unknown error")}`, true, 6000);
}
function stepInsight(d) {
  if (!S.insights.length) { toast("No insights: nothing suspicious found"); return; }
  S.insightIx = ((S.insightIx ?? -1) + d + S.insights.length) % S.insights.length;
  openInsight(S.insights[S.insightIx]);
}

// ------------------------------------------------------------------ context menu
const KEYHINT = { open: "Ctrl+Right-click", focus: "Enter", copy: "Ctrl+Shift+C", term: "Shift+T", back: "Alt+←" };
function nodeContext(ev, id) {
  if ((ev.ctrlKey || ev.metaKey) && id) { closeContext(); openNodeInEditor(id); return; }
  const n = nodeOf(id);
  if (n && S.selected !== id) { S.multi = null; select(id); }
  const items = [];
  if (n) {
    items.push({ head: n.label, sub: S.meta.node_kinds[n.kind] ? S.meta.node_kinds[n.kind].name : n.kind });
    items.push({ label: "Open in editor", key: KEYHINT.open, icon: "↗", disabled: !n.path, run: () => openNodeInEditor(id) });
    items.push({ label: S.focus === id ? "Exit focus" : "Focus on this", key: KEYHINT.focus, icon: "◎", run: () => setFocus(S.focus === id ? null : id, { user: true }) });
    items.push({ label: "Only what it depends on", icon: "↓", run: () => command("focus-dir", [id, "out"]) });
    items.push({ label: "Only what depends on it", icon: "↑", run: () => command("focus-dir", [id, "in"]) });
    if (n.path && S.view === "types") items.push({ label: "Show its file", icon: "▤", run: () => navigate("f:" + n.path, "files") });
    items.push({ sep: true });
    items.push({ label: "Copy path", key: KEYHINT.copy, icon: "⧉", disabled: !n.path, run: () => copyNode(id, "path") });
    items.push({ label: "Copy name", icon: "⧉", run: () => copyNode(id, "name") });
    items.push({ label: "Ask Claude about this", key: "A", icon: "✳", run: () => command("ask", id) });
    items.push({ label: "Copy for Claude", icon: "⧉", run: () => copyForClaude(id) });
    items.push({ label: "Show in file manager", icon: "▭", disabled: !n.path, run: () => revealNode(id) });
    items.push({ sep: true });
    items.push({ label: "Open in terminal version", key: KEYHINT.term, icon: "▮", run: () => openTerminal(id) });
  } else {
    items.push({ label: "Fit to screen", key: "F", icon: "⤢", run: () => fitTo(null) });
    items.push({ label: S.style === "term" ? "Graph look" : "Terminal look", key: "T", icon: "▤", run: () => command("style") });
    if (S.focus) items.push({ label: "Exit focus", key: "Esc", icon: "◎", run: () => setFocus(null, { user: true }) });
    items.push({ label: "Back", key: KEYHINT.back, icon: "←", disabled: !S.back.length, run: () => command("back") });
    items.push({ sep: true });
    items.push({ label: "Open terminal version", key: KEYHINT.term, icon: "▮", run: () => openTerminal(S.focus) });
    items.push({ label: "Show project folder", icon: "▭", run: () => revealNode(null) });
    items.push({ label: "Rescan now", key: "F5", icon: "↻", run: () => command("rescan") });
    items.push({ sep: true });
    items.push({ label: "Choose editor…", key: "Ctrl+,", icon: "✎", run: () => chooseEditor() });
    items.push({ label: "Keyboard shortcuts", key: "?", icon: "⌨", run: () => showShortcuts() });
  }
  showContext(ev.clientX, ev.clientY, items);
}
function showContext(x, y, items) {
  const m = $("#ctx");
  m.innerHTML = "";
  for (const it of items) {
    if (it.sep) { m.appendChild(h("div", { class: "sep" })); continue; }
    if (it.head) { m.appendChild(h("div", { class: "head" }, h("b", {}, it.head), h("span", {}, it.sub || ""))); continue; }
    const b = h("button", { class: "item", disabled: it.disabled || null },
      h("span", { class: "ic" }, it.icon || ""), h("span", { class: "lb" }, it.label), h("span", { class: "kb" }, it.key || ""));
    b.addEventListener("click", () => { closeContext(); it.run(); });
    m.appendChild(b);
  }
  m.classList.add("show");
  const r = m.getBoundingClientRect();
  m.style.left = Math.min(x, window.innerWidth - r.width - 6) + "px";
  m.style.top = Math.min(y, window.innerHeight - r.height - 6) + "px";
  hideTip();
}
function closeContext() { $("#ctx").classList.remove("show"); }

// ------------------------------------------------------------------ dialogs
function openModal(title, body, { wide = false } = {}) {
  const m = $("#modal");
  const card = $("#modal-card");
  card.classList.toggle("wide", wide);
  card.innerHTML = "";
  card.appendChild(h("div", { class: "modal-head" }, h("h2", {}, title), h("button", { class: "icon-btn", onclick: closeModal, title: "Close (Esc)" }, "✕")));
  card.appendChild(body);
  m.hidden = false;
  requestAnimationFrame(() => m.classList.add("show"));
}
function closeModal() {
  const m = $("#modal");
  m.classList.remove("show");
  m.hidden = true;
}

function shortcutGroups() {
  const mod = "Ctrl";
  return [
    ["Mouse", [
      ["Click", "select a node"], ["Double-click", "focus on it (again: leave focus)"],
      [`${mod}+Right-click`, "open the file in your editor"], [`${mod}+Click`, "open the file in your editor"],
      ["Right-click", "menu with everything you can do"], ["Drag", "pan"], ["Wheel", "zoom"], ["Back / forward buttons", "history"],
    ]],
    ["Views", [
      ["1  2  3", "Modules · Files · Types"], ["Tab", "next view"], ["T", "graph look ⇄ terminal look"],
      ["Shift+T", "open the real terminal version"], ["F  /  " + mod + "+0", "fit everything"], ["+  −", "zoom"], ["L", "show / hide libraries"],
    ]],
    ["Navigate", [
      ["/  " + mod + "+F  " + mod + "+K", "search"], ["← ↑ → ↓", "walk between nodes"], ["Enter  Space", "focus on selection"],
      ["[  ]", "focus depth"], ["D", "focus direction"], ["Alt+←  Alt+→  Backspace", "back / forward"],
      ["I  Shift+I", "next / previous insight"], ["C", "centre on selection"], ["Esc", "leave focus, clear selection"],
    ]],
    ["Selected node", [
      ["O  E  " + mod + "+E", "open in editor"], [mod + "+Shift+C", "copy its path"], [mod + "+,", "choose your editor"],
      ["F5", "rescan the project"], ["?  F1", "this sheet"],
    ]],
    ["Claude", [
      ["A", "ask Claude about the selection"], [mod + "+L", "show / hide the Claude panel"],
      ["Enter  Shift+Enter", "send · new line"], ["Esc", "stop Claude while it answers"], ["↑", "edit your last message (empty box)"],
    ]],
  ];
}
function showShortcuts() {
  const body = h("div", { class: "sheet" });
  for (const [title, rows] of shortcutGroups()) {
    const g = h("div", { class: "sheet-group" }, h("h3", {}, title));
    for (const [k, what] of rows) g.appendChild(h("div", { class: "sheet-row" }, h("span", { class: "keys" }, ...k.split("  ").map((x) => h("kbd", {}, x))), h("span", {}, what)));
    body.appendChild(g);
  }
  openModal("Keyboard & mouse", body, { wide: true });
}

async function chooseEditor() {
  const m = await api("/api/meta");
  const info = m.editor;
  const body = h("div", { class: "editor-pick" });
  body.appendChild(h("p", { class: "muted" }, "Used by Open in editor, Ctrl+right-click and O. The editor window is brought to the front after opening."));
  const opts = [{ id: "auto", label: `Automatic${info.choice === "auto" && info.resolved ? ` (${info.resolved})` : ""}` },
    ...info.available.map((e) => ({ id: e.id, label: e.label, sub: e.exe })), { id: "custom", label: "Custom command" }];
  let choice = info.choice === "env" ? "custom" : info.choice;
  const input = h("input", { type: "text", class: "text", placeholder: "e.g. clion --line {line} {file}", value: info.custom || "", spellcheck: "false" });
  const list = h("div", { class: "radio-list" });
  const draw = () => {
    list.innerHTML = "";
    for (const o of opts) {
      const row = h("label", { class: "radio" + (choice === o.id ? " on" : "") },
        h("span", { class: "dot" }), h("span", { class: "lb" }, o.label), o.sub ? h("span", { class: "sub" }, o.sub) : null);
      row.addEventListener("click", () => { choice = o.id; draw(); if (o.id === "custom") input.focus(); });
      list.appendChild(row);
    }
    input.disabled = choice !== "custom";
  };
  draw();
  body.appendChild(list);
  body.appendChild(input);
  body.appendChild(h("p", { class: "muted small" }, "{file} and {line} are replaced. Terminal editors such as nvim open in a new terminal window."));
  if (info.choice === "env") body.appendChild(h("p", { class: "warn small" }, "CPPGRAPH_EDITOR is set in the environment and takes priority."));
  const save = h("button", { class: "btn primary" }, "Save");
  save.addEventListener("click", async () => {
    const r = await post("/api/editor", { editor: choice, cmd: input.value });
    if (r.ok) { closeModal(); toast(`Editor: ${esc(r.editor.resolved || choice)}`); }
    else toast(esc(r.error || "Could not save"), true);
  });
  body.appendChild(h("div", { class: "modal-actions" }, h("button", { class: "btn", onclick: closeModal }, "Cancel"), save));
  openModal("Editor", body);
}

// ------------------------------------------------------------------ theme
function toggleTheme() {
  S.theme = S.theme === "dark" ? "light" : "dark";
  localStorage.setItem("cppgraph.theme", S.theme);
  post("/api/prefs", { theme: S.theme });
  applyTheme();
  buildMarkers();
  buildLegend();
  buildGroups();
  if (S.graph) { render(null, false); applyHighlight(); drawMinimap(); }
  pushState();
  if (S.selected) select(S.selected); else showSummary();
}
function applyTheme() { document.documentElement.dataset.theme = S.theme; }

// ------------------------------------------------------------------ live updates
function setBusy(b) {
  S.loading += b ? 1 : -1;
  $("#live").classList.toggle("busy", S.loading > 0);
}
function ago(ms) {
  const s = Math.round(ms / 1000);
  if (s < 5) return "just now";
  if (s < 60) return `${s}s ago`;
  const m = Math.round(s / 60);
  if (m < 60) return `${m} min ago`;
  return `${Math.round(m / 60)} h ago`;
}
function tickLive() {
  const live = $("#live");
  live.classList.toggle("offline", !S.online);
  $("#live-text").textContent = S.online ? `Live · updated ${ago(Date.now() - S.lastUpdate)}` : "Disconnected · retrying";
}
async function refreshMeta() {
  const [m, ins] = await Promise.all([api("/api/meta"), api("/api/insights")]);
  S.summary = m.summary;
  S.insights = ins;
  $("#project-name").textContent = S.summary.name;
  document.title = `${S.summary.name} · cppgraph`;
  buildViews();
  buildInsights();
}
function connectEvents() {
  const es = new EventSource("/api/events");
  es.onopen = () => { S.online = true; tickLive(); };
  es.onerror = () => { S.online = false; tickLive(); };
  es.onmessage = async (ev) => {
    const d = JSON.parse(ev.data);
    S.online = true;
    if (d.command) { runRemote(d.command); return; }
    if (d.error) toast(`Parse error, showing the last good graph: <code>${esc(d.error.split("\n").slice(-2).join(" "))}</code>`, true, 8000);
    if (d.version > S.version) {
      S.version = d.version;
      S.lastUpdate = Date.now();
      await refreshMeta();
      await loadGraph({ animate: true, flash: true });
      if (S.selected && S.nodeMap.has(S.selected)) select(S.selected);
      else if (!S.selected) showSummary();
      if (d.changed && d.changed.length) {
        const names = d.changed.slice(0, 4).map((x) => `<code>${esc(x)}</code>`).join(", ");
        toast(`Updated ${names}${d.changed.length > 4 ? ` +${d.changed.length - 4} more` : ""}`);
      }
    }
    tickLive();
  };
}

// ------------------------------------------------------------------ resizable panels
const PANELS = {
  left: { sel: "aside.left", v: "--left-w", def: 272, min: 180, max: 560, side: "right" },
  right: { sel: "#details", v: "--right-w", def: 340, min: 240, max: 720, side: "left" },
  chat: { sel: "#chat", v: "--chat-w", def: 410, min: 300, max: 1000, side: "left" },
};
const MIN_STAGE = 320;
// Widths live in cppgraph's ui.json (the app's port changes every run, so localStorage alone would forget them).
let savedPanels = {}, serverPanels = {};
function panelWidths() { return { ...savedPanels }; }
function savePanelWidths(w) {
  savedPanels = w;
  localStorage.setItem("cppgraph.panels", JSON.stringify(w));
  post("/api/prefs", { panels: { ...serverPanels, ...w } });
}
function applyPanelWidths(w = panelWidths()) {
  const main = $("main");
  for (const [k, p] of Object.entries(PANELS)) {
    const v = w[k];
    if (typeof v === "number") main.style.setProperty(p.v, clamp(v, p.min, p.max) + "px");
    else main.style.removeProperty(p.v);
  }
}
function placeResizers() {
  const main = $("main");
  const mr = main.getBoundingClientRect();
  for (const [k, p] of Object.entries(PANELS)) {
    const handle = $(`.resizer[data-panel="${k}"]`);
    const el = $(p.sel);
    const r = el.getBoundingClientRect();
    const shown = getComputedStyle(el).display !== "none" && r.width > 0;
    handle.hidden = !shown;
    if (shown) handle.style.left = ((p.side === "right" ? r.right : r.left) - mr.left) + "px";
  }
}
function setupResizers() {
  const main = $("main");
  applyPanelWidths();
  for (const [k, p] of Object.entries(PANELS)) {
    const handle = h("div", { class: "resizer", "data-panel": k, title: "Drag to resize · double-click to reset" });
    main.appendChild(handle);
    handle.addEventListener("dblclick", () => {
      const w = panelWidths();
      delete w[k];
      savePanelWidths(w);
      applyPanelWidths(w);
      placeResizers();
    });
    handle.addEventListener("pointerdown", (ev) => {
      if (ev.button !== 0) return;
      ev.preventDefault();
      handle.setPointerCapture(ev.pointerId);
      handle.classList.add("drag");
      document.body.classList.add("resizing");
      const el = $(p.sel);
      const start = ev.clientX, startW = el.getBoundingClientRect().width;
      const stageW = $("#stage").getBoundingClientRect().width;
      // Never squeeze the graph below MIN_STAGE.
      const maxW = Math.min(p.max, startW + Math.max(0, stageW - MIN_STAGE));
      let raf = 0, width = startW;
      const move = (e) => {
        const dx = e.clientX - start;
        width = clamp(Math.round(p.side === "right" ? startW + dx : startW - dx), p.min, Math.max(p.min, maxW));
        if (raf) return;
        raf = requestAnimationFrame(() => { raf = 0; main.style.setProperty(p.v, width + "px"); placeResizers(); });
      };
      const up = () => {
        handle.removeEventListener("pointermove", move);
        handle.removeEventListener("pointerup", up);
        handle.removeEventListener("pointercancel", up);
        handle.classList.remove("drag");
        document.body.classList.remove("resizing");
        const w = panelWidths();
        w[k] = width;
        savePanelWidths(w);
      };
      handle.addEventListener("pointermove", move);
      handle.addEventListener("pointerup", up);
      handle.addEventListener("pointercancel", up);
    });
  }
  // Redraw the graph whenever its area changes size (panel drag, chat opening, window resize).
  new ResizeObserver(() => {
    placeResizers();
    if (S.style === "term") Term.draw();
    scheduleMinimap();
  }).observe($("#stage"));
  new ResizeObserver(placeResizers).observe(main);
  placeResizers();
}

// ------------------------------------------------------------------ boot
async function boot() {
  applyTheme();
  const m = await api("/api/meta");
  S.meta = m.meta;
  S.summary = m.summary;
  storeKey = "cppgraph:" + S.summary.root;
  if (m.prefs && m.prefs.theme) S.theme = m.prefs.theme;
  applyTheme();
  loadSettings(m.prefs && m.prefs.project);
  serverPanels = Object.fromEntries(Object.entries((m.prefs && m.prefs.panels) || {}).filter(([k]) => k.startsWith("tui_")));
  try {
    const sp = Object.fromEntries(Object.entries((m.prefs && m.prefs.panels) || {}).filter(([k]) => k in PANELS));
    savedPanels = Object.keys(sp).length ? sp : JSON.parse(localStorage.getItem("cppgraph.panels") || "{}") || {};
  } catch (_) { savedPanels = {}; }
  S.chatPref = m.prefs ? m.prefs.chat : undefined;
  S.version = 0;
  for (const v of S.meta.views) enabledKinds(v);
  buildMarkers();
  setupPanZoom();
  setupMinimap();
  setupFocusBar();
  setupSearch();
  setupKeys();
  Term.setup($("#term"));
  setupResizers();
  if (typeof S.chatPref === "boolean" && typeof Chat !== "undefined") Chat.toggle(S.chatPref, false);
  for (const b of $("#style-switch").children) b.onclick = () => setStyle(b.dataset.style);
  $("#term-btn").onclick = () => openTerminal(S.focus || S.selected);
  $("#claude-btn").onclick = () => command("claude");
  document.addEventListener("pointerdown", (ev) => { if (!ev.target.closest("#ctx")) closeContext(); }, true);
  window.addEventListener("blur", closeContext);
  $("#modal").addEventListener("pointerdown", (ev) => { if (ev.target.id === "modal") closeModal(); });
  applyStyleClass();
  $("#theme-btn").onclick = toggleTheme;
  $("#live").onclick = async () => { toast("Rescanning…"); await post("/api/refresh"); };
  await refreshMeta();
  await setView(S.view);
  showSummary();
  S.lastUpdate = Date.now();
  S.back = [];
  nativeSend({ type: "ready" });
  connectEvents();
  setInterval(tickLive, 1000);
  tickLive();
}

boot().catch((err) => {
  document.body.innerHTML = `<pre style="padding:20px;color:#f85149">cppgraph failed to start:\n${esc(err.stack || err)}</pre>`;
});
