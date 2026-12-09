/* cppgraph: terminal-style rendering of the graph inside the app.
 *
 * The server lays the view out on a character grid (the same renderer as the
 * real terminal UI). Here it is drawn on a canvas. Box-drawing characters are
 * drawn as strokes instead of font glyphs, like modern terminals do, so lines
 * join perfectly at every zoom level.
 */
"use strict";

const Term = (() => {
  const FONT = '"JetBrains Mono", "Cascadia Mono", "Fira Code", "Hack", "DejaVu Sans Mono", "Noto Sans Mono", monospace';
  const FS = 13; // font size at zoom 1
  const LINE = 1.3; // cell height / font size
  const BG = "#0b0f16";
  const DIM = "#2f3644";
  const FAINT = "#566070";
  const DARK = "#0a0e14";
  const FLASH = "#3fb950";

  const T = {
    data: null,
    t: { x: 0, y: 0, k: 1 },
    adv: 0.6,
    canvas: null,
    ctx: null,
    thumb: null,
    flashUntil: 0,
    flashSet: new Set(),
    pending: false,
    fitted: {},
  };

  function measure() {
    const c = document.createElement("canvas").getContext("2d");
    c.font = `100px ${FONT}`;
    T.adv = c.measureText("MMMMMMMMMM").width / 1000 || 0.6;
  }
  const cw = () => T.adv * FS * T.t.k;
  const chh = () => FS * LINE * T.t.k;

  // ---------------------------------------------------------------- loading
  async function load(params, { flash = false, fit = false } = {}) {
    const d = await api("/api/term", params);
    T.data = d;
    T.rowRuns = d.runs;
    buildThumb();
    if (flash && d.changed && d.changed.length) {
      T.flashSet = new Set(d.changed);
      T.flashUntil = performance.now() + 2700;
      const tick = () => { draw(); if (performance.now() < T.flashUntil) requestAnimationFrame(tick); else draw(); };
      requestAnimationFrame(tick);
    }
    if (fit || !T.fitted[S.view]) {
      fitTo(null, false);
      T.fitted[S.view] = true;
    } else {
      schedule();
    }
  }

  function buildThumb() {
    const d = T.data;
    const c = document.createElement("canvas");
    c.width = Math.max(1, d.w);
    c.height = Math.max(1, d.h);
    const x = c.getContext("2d");
    const img = x.createImageData(c.width, c.height);
    const rgb = (hex) => [parseInt(hex.slice(1, 3), 16), parseInt(hex.slice(3, 5), 16), parseInt(hex.slice(5, 7), 16)];
    const cache = new Map();
    for (let y = 0; y < d.h; y++) {
      const row = d.rows[y];
      for (const [x0, len, si] of d.runs[y]) {
        const st = d.styles[si];
        const col = st[1] || st[0];
        if (!col) continue;
        let c3 = cache.get(col);
        if (!c3) { c3 = rgb(col); cache.set(col, c3); }
        for (let i = x0; i < x0 + len; i++) {
          if (row[i] === " ") continue;
          const p = (y * d.w + i) * 4;
          img.data[p] = c3[0]; img.data[p + 1] = c3[1]; img.data[p + 2] = c3[2]; img.data[p + 3] = 255;
        }
      }
    }
    x.putImageData(img, 0, 0);
    T.thumb = c;
  }

  // ---------------------------------------------------------------- styling
  function activeInfo() {
    const active = S.hovered || (S.multi ? null : S.selected);
    if (S.multi && !S.hovered) return { multi: S.multi };
    if (!active || !T.data || !T.data.boxes[active]) return null;
    const near = new Set([active]);
    for (const e of S.adj.get(active) || []) near.add(e.s === active ? e.t : e.s);
    return { active, near };
  }

  function cellStyle(si, oi, info) {
    const st = T.data.styles[si];
    let fg = st[0], bg = st[1], bold = st[2], strong = false;
    if (oi < 0) return { fg, bg, bold, strong };
    const o = T.data.owners[oi];
    const kind = o[0];
    const flashing = T.flashUntil > performance.now();
    if (kind === "e") {
      const [, s, t] = o;
      if (info) {
        const inc = info.multi ? info.multi.has(s) && info.multi.has(t) : s === info.active || t === info.active;
        if (inc) strong = true;
        else fg = DIM;
      }
      return { fg, bg, bold, strong };
    }
    const nid = o[1];
    const box = T.data.boxes[nid];
    const isSel = nid === S.selected;
    let dim = false;
    if (info) dim = info.multi ? !info.multi.has(nid) : !info.near.has(nid);
    if (kind === "l") {
      if (flashing && T.flashSet.has(nid)) return { fg: DARK, bg: FLASH, bold: true };
      if (isSel || (info && nid === info.active)) return { fg: DARK, bg: box[4], bold: true };
      if (dim) return { fg: FAINT, bg: null, bold: false };
      return { fg, bg, bold };
    }
    if (kind === "b") {
      if (isSel) return { fg: box[5] ? "#f85149" : box[4], bg: null, bold: true, strong: true };
      return { fg: dim ? DIM : fg, bg: null, bold: false };
    }
    return { fg: dim ? DIM : fg, bg, bold };
  }

  // ---------------------------------------------------------------- drawing
  function schedule() {
    if (T.pending) return;
    T.pending = true;
    requestAnimationFrame(() => { T.pending = false; draw(); });
  }

  function resize() {
    const c = T.canvas;
    const r = c.parentElement.getBoundingClientRect();
    const dpr = window.devicePixelRatio || 1;
    const W = Math.round(r.width * dpr), H = Math.round(r.height * dpr);
    if (c.width !== W || c.height !== H) { c.width = W; c.height = H; }
    return [r.width, r.height, dpr];
  }

  function draw() {
    if (!T.canvas || S.style !== "term") return;
    const [W, H, dpr] = resize();
    const ctx = T.ctx;
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    ctx.fillStyle = BG;
    ctx.fillRect(0, 0, W, H);
    const d = T.data;
    if (!d) return;
    const CW = cw(), CH = chh(), t = T.t;
    const c0 = Math.max(0, Math.floor(-t.x / CW)), c1 = Math.min(d.w, Math.ceil((W - t.x) / CW));
    const r0 = Math.max(0, Math.floor(-t.y / CH)), r1 = Math.min(d.h, Math.ceil((H - t.y) / CH));
    const info = activeInfo();
    const fs = FS * t.k;
    ctx.textBaseline = "middle";
    let curFont = "";
    const showText = fs >= 3.2;
    for (let y = r0; y < r1; y++) {
      const row = d.rows[y];
      const Y = t.y + y * CH;
      for (const [x0, len, si, oi] of d.runs[y]) {
        if (x0 + len <= c0 || x0 >= c1) continue;
        const st = cellStyle(si, oi, info);
        const a = Math.max(x0, c0), b = Math.min(x0 + len, c1);
        if (st.bg) {
          ctx.fillStyle = st.bg;
          ctx.fillRect(t.x + a * CW, Y, (b - a) * CW + 0.5, CH + 0.5);
        }
        if (!st.fg) continue;
        let seg = "", segX = 0;
        const flush = () => {
          if (!seg) return;
          if (showText) ctx.fillText(seg, t.x + segX * CW, Y + CH / 2 + 0.5);
          seg = "";
        };
        const font = `${st.bold ? 650 : 450} ${fs}px ${FONT}`;
        if (font !== curFont) { ctx.font = font; curFont = font; }
        ctx.fillStyle = st.fg;
        for (let x = a; x < b; x++) {
          const ch = row[x];
          const spec = d.box[ch];
          if (spec) {
            flush();
            drawBox(ctx, spec, t.x + x * CW, Y, CW, CH, st.fg, st.strong, dpr);
            ctx.fillStyle = st.fg;
          } else if (ch === " ") {
            flush();
          } else if (ch.charCodeAt(0) > 126) {
            flush();
            if (showText) {
              ctx.textAlign = "center";
              ctx.fillText(ch, t.x + (x + 0.5) * CW, Y + CH / 2 + 0.5);
              ctx.textAlign = "left";
            }
          } else {
            if (!seg) segX = x;
            seg += ch;
          }
        }
        flush();
      }
    }
    if (typeof scheduleMinimap === "function") scheduleMinimap();
  }

  function snap(v, w, dpr) {
    // Put a line of device width w on pixel boundaries so it stays sharp.
    const px = Math.round(w * dpr);
    return (Math.round(v * dpr - (px % 2) / 2) + (px % 2) / 2) / dpr;
  }

  function drawBox(ctx, sp, X, Y, CW, CH, color, strong, dpr) {
    const base = Math.max(1 / dpr, Math.min(CW, CH) * 0.095);
    const light = strong ? base * 1.7 : base;
    const heavy = light * 2.1;
    const gap = Math.max(light * 1.25, Math.min(CW, CH) * 0.15);
    const cx = snap(X + CW / 2, light, dpr), cy = snap(Y + CH / 2, light, dpr);
    const R = X + CW, B = Y + CH;
    ctx.strokeStyle = color;
    ctx.lineCap = "butt";
    const { n, e, s, w } = sp;
    const line = (x0, y0, x1, y1, lw, dash, along) => {
      ctx.lineWidth = lw;
      if (dash) {
        const segLen = along / dash;
        ctx.setLineDash([segLen * 0.6, segLen * 0.4]);
        ctx.lineDashOffset = -segLen * 0.2;
      }
      ctx.beginPath();
      ctx.moveTo(x0, y0);
      ctx.lineTo(x1, y1);
      ctx.stroke();
      if (dash) ctx.setLineDash([]);
    };
    if (sp.arc) {
      const r = Math.min(CW, CH) * 0.5;
      ctx.lineWidth = light;
      ctx.beginPath();
      const ex = e ? R : X, sy = s ? B : Y;
      ctx.moveTo(ex, cy);
      ctx.arcTo(cx, cy, cx, sy, Math.min(r, Math.abs(ex - cx), Math.abs(sy - cy)));
      ctx.lineTo(cx, sy);
      ctx.stroke();
      return;
    }
    const wOf = (k) => (k === 2 ? heavy : light);
    // Straight-through dashed lines are drawn in one stroke so the dashes stay even.
    if (sp.dash) {
      if (e && w) line(X, cy, R, cy, wOf(e), sp.dash, CW);
      else if (e || w) line(e ? cx : X, cy, e ? R : cx, cy, wOf(e || w), sp.dash, CW);
      if (n && s) line(cx, Y, cx, B, wOf(n), sp.dash, CH);
      else if (n || s) line(cx, n ? Y : cy, cx, n ? cy : B, wOf(n || s), sp.dash, CH);
      return;
    }
    const N3 = n === 3, S3 = s === 3, E3 = e === 3, W3 = w === 3;
    const vHalf = Math.max(n === 2 || s === 2 ? heavy / 2 : 0, n === 1 || s === 1 ? light / 2 : 0);
    const hHalf = Math.max(e === 2 || w === 2 ? heavy / 2 : 0, e === 1 || w === 1 ? light / 2 : 0);
    const vDouble = N3 || S3, hDouble = E3 || W3;
    // Horizontal arms.
    for (const [dir, k] of [["e", e], ["w", w]]) {
      if (!k) continue;
      const toEdge = dir === "e" ? R : X;
      const sign = dir === "e" ? 1 : -1;
      if (k === 3) {
        const top = N3 ? cx + sign * gap : S3 ? cx - sign * gap : cx;
        const bot = S3 ? cx + sign * gap : N3 ? cx - sign * gap : cx;
        line(top, cy - gap, toEdge, cy - gap, light);
        line(bot, cy + gap, toEdge, cy + gap, light);
      } else {
        const from = vDouble ? cx + sign * gap : cx - sign * vHalf;
        line(from, cy, toEdge, cy, wOf(k));
      }
    }
    // Vertical arms.
    for (const [dir, k] of [["s", s], ["n", n]]) {
      if (!k) continue;
      const toEdge = dir === "s" ? B : Y;
      const sign = dir === "s" ? 1 : -1;
      if (k === 3) {
        const left = W3 ? cy + sign * gap : E3 ? cy - sign * gap : cy;
        const right = E3 ? cy + sign * gap : W3 ? cy - sign * gap : cy;
        line(cx - gap, left, cx - gap, toEdge, light);
        line(cx + gap, right, cx + gap, toEdge, light);
      } else {
        const from = hDouble ? cy + sign * gap : cy - sign * hHalf;
        line(cx, from, cx, toEdge, wOf(k));
      }
    }
  }

  // ---------------------------------------------------------------- geometry
  function cellAt(clientX, clientY) {
    const r = T.canvas.getBoundingClientRect();
    return [Math.floor((clientX - r.left - T.t.x) / cw()), Math.floor((clientY - r.top - T.t.y) / chh())];
  }
  function ownerAt(clientX, clientY) {
    const d = T.data;
    if (!d) return null;
    const [x, y] = cellAt(clientX, clientY);
    if (y < 0 || y >= d.h || x < 0 || x >= d.w) return null;
    for (const [x0, len, , oi] of d.runs[y]) {
      if (x >= x0 && x < x0 + len) return oi >= 0 ? d.owners[oi] : null;
    }
    return null;
  }
  function nodeAt(clientX, clientY) {
    const o = ownerAt(clientX, clientY);
    return o && o[0] !== "e" ? o[1] : null;
  }
  function centerOfNode(id) {
    const b = T.data && T.data.boxes[id];
    if (!b) return null;
    return [(b[0] + b[2] / 2) * T.adv * FS, (b[1] + 1.5) * FS * LINE];
  }
  function bounds(ids) {
    const d = T.data;
    let x0 = Infinity, y0 = Infinity, x1 = -Infinity, y1 = -Infinity;
    const list = ids ? ids.filter((i) => d.boxes[i]) : Object.keys(d.boxes);
    for (const id of list) {
      const b = d.boxes[id];
      x0 = Math.min(x0, b[0]); y0 = Math.min(y0, b[1]);
      x1 = Math.max(x1, b[0] + b[2]); y1 = Math.max(y1, b[1] + b[3]);
    }
    if (!list.length) { x0 = 0; y0 = 0; x1 = d.w; y1 = d.h; }
    const U = T.adv * FS, V = FS * LINE;
    return [x0 * U, y0 * V, x1 * U, y1 * V];
  }

  let anim = null;
  function animateTo(target, dur = 320) {
    if (anim) cancelAnimationFrame(anim);
    if (!dur) { T.t = target; schedule(); return; }
    const from = { ...T.t }, t0 = performance.now();
    const step = (now) => {
      const p = ease(clamp((now - t0) / dur, 0, 1));
      T.t = { x: from.x + (target.x - from.x) * p, y: from.y + (target.y - from.y) * p, k: from.k + (target.k - from.k) * p };
      draw();
      if (p < 1) anim = requestAnimationFrame(step);
    };
    anim = requestAnimationFrame(step);
  }
  function fitTo(ids, animate = true) {
    if (!T.data) return;
    const [x0, y0, x1, y1] = bounds(ids);
    const [W, H] = stageSize();
    const pad = 40;
    const k = clamp(Math.min((W - pad * 2) / Math.max(1, x1 - x0), (H - pad * 2) / Math.max(1, y1 - y0)), 0.18, 1.6);
    animateTo({ k, x: W / 2 - ((x0 + x1) / 2) * k, y: H / 2 - ((y0 + y1) / 2) * k }, animate ? 320 : 0);
  }
  function centerOn(id, k = null) {
    const c = centerOfNode(id);
    if (!c) return;
    const [W, H] = stageSize();
    const kk = k ?? Math.max(T.t.k, 0.9);
    animateTo({ k: kk, x: W / 2 - c[0] * kk, y: H / 2 - c[1] * kk });
  }
  function zoomBy(f, cx, cy) {
    const [W, H] = stageSize();
    if (cx === undefined) { cx = W / 2; cy = H / 2; }
    const k = clamp(T.t.k * f, 0.1, 5);
    const r = k / T.t.k;
    T.t = { k, x: cx - (cx - T.t.x) * r, y: cy - (cy - T.t.y) * r };
    schedule();
  }
  function positionOf(id) {
    return centerOfNode(id);
  }
  function viewCenter() {
    const [W, H] = stageSize();
    return [(W / 2 - T.t.x) / T.t.k, (H / 2 - T.t.y) / T.t.k];
  }

  // ---------------------------------------------------------------- minimap
  function drawMini(ctx, W, H) {
    const d = T.data;
    if (!d || !T.thumb) return null;
    const U = T.adv * FS, V = FS * LINE;
    const gw = d.w * U, gh = d.h * V;
    const pad = 8;
    const s = Math.min((W - pad * 2) / gw, (H - pad * 2) / gh);
    const ox = (W - gw * s) / 2, oy = (H - gh * s) / 2;
    ctx.fillStyle = BG;
    ctx.fillRect(ox - 2, oy - 2, gw * s + 4, gh * s + 4);
    ctx.imageSmoothingEnabled = true;
    ctx.globalAlpha = 0.95;
    ctx.drawImage(T.thumb, ox, oy, gw * s, gh * s);
    ctx.globalAlpha = 1;
    const [SW, SH] = stageSize();
    const vx = -T.t.x / T.t.k, vy = -T.t.y / T.t.k;
    ctx.strokeStyle = cssVar("--accent");
    ctx.lineWidth = 1.5;
    ctx.fillStyle = "rgba(110,168,254,.10)";
    ctx.fillRect(ox + vx * s, oy + vy * s, (SW / T.t.k) * s, (SH / T.t.k) * s);
    ctx.strokeRect(ox + vx * s, oy + vy * s, (SW / T.t.k) * s, (SH / T.t.k) * s);
    return { s, ox, oy };
  }
  function panToGraph(gx, gy) {
    const [W, H] = stageSize();
    T.t.x = W / 2 - gx * T.t.k;
    T.t.y = H / 2 - gy * T.t.k;
    schedule();
  }

  // ---------------------------------------------------------------- input
  function setup(canvas) {
    measure();
    T.canvas = canvas;
    T.ctx = canvas.getContext("2d");
    let drag = null;
    let lastHover = null;
    canvas.addEventListener("wheel", (ev) => {
      ev.preventDefault();
      const r = canvas.getBoundingClientRect();
      const scale = ev.deltaMode === 1 ? 18 : 1;
      if (ev.ctrlKey || (!ev.shiftKey && Math.abs(ev.deltaX) < 1)) {
        zoomBy(Math.exp(-ev.deltaY * scale * (ev.ctrlKey ? 0.006 : 0.0016)), ev.clientX - r.left, ev.clientY - r.top);
      } else {
        T.t.x -= (ev.shiftKey ? ev.deltaY : ev.deltaX) * scale;
        schedule();
      }
    }, { passive: false });
    canvas.addEventListener("pointerdown", (ev) => {
      if (ev.button !== 0 && ev.button !== 1) return;
      drag = { x: ev.clientX, y: ev.clientY, tx: T.t.x, ty: T.t.y, moved: false, id: ev.pointerId, node: nodeAt(ev.clientX, ev.clientY) };
    });
    window.addEventListener("pointermove", (ev) => {
      if (S.style !== "term") return;
      if (drag && ev.pointerId === drag.id) {
        const dx = ev.clientX - drag.x, dy = ev.clientY - drag.y;
        if (!drag.moved && Math.hypot(dx, dy) > 3) {
          drag.moved = true;
          canvas.classList.add("panning");
          canvas.setPointerCapture(drag.id);
          hideTip();
        }
        if (drag.moved) { T.t.x = drag.tx + dx; T.t.y = drag.ty + dy; schedule(); }
        return;
      }
      if (ev.target !== canvas) return;
      const o = ownerAt(ev.clientX, ev.clientY);
      const key = o ? o.join("|") : null;
      if (key !== lastHover) {
        lastHover = key;
        const nid = o && o[0] !== "e" ? o[1] : null;
        if (nid !== S.hovered) { S.hovered = nid; applyHighlight(); }
        canvas.style.cursor = o ? "pointer" : "";
        if (nid && S.nodeMap.has(nid)) showNodeTip(S.nodeMap.get(nid), ev);
        else if (o && o[0] === "e") {
          const e = S.edgeMap.get(`${o[1]}|${o[3]}|${o[2]}`);
          if (e) showEdgeTip(e, ev); else hideTip();
        } else hideTip();
      } else if (o) moveTip(ev);
    });
    canvas.addEventListener("pointerleave", () => { lastHover = null; if (S.hovered) { S.hovered = null; applyHighlight(); } hideTip(); });
    window.addEventListener("pointerup", (ev) => {
      if (!drag || ev.pointerId !== drag.id) return;
      const d0 = drag;
      drag = null;
      canvas.classList.remove("panning");
      if (d0.moved || ev.button !== 0) return;
      if (ev.ctrlKey && d0.node) { openNodeInEditor(d0.node); return; }
      if (d0.node) { S.multi = null; select(d0.node); return; }
      const o = ownerAt(ev.clientX, ev.clientY);
      if (o && o[0] === "e") { select(o[1] === S.selected ? o[2] : o[1], { center: true }); return; }
      S.selected = null; S.multi = null; applyHighlight(); showSummary();
    });
    canvas.addEventListener("dblclick", (ev) => {
      const nid = nodeAt(ev.clientX, ev.clientY);
      if (nid) setFocus(S.focus === nid ? null : nid);
      else fitTo(null);
    });
    canvas.addEventListener("contextmenu", (ev) => {
      ev.preventDefault();
      const nid = nodeAt(ev.clientX, ev.clientY);
      nodeContext(ev, nid);
    });
    new ResizeObserver(() => schedule()).observe(canvas.parentElement);
  }

  return { T, setup, load, draw: schedule, drawNow: draw, fitTo, centerOn, zoomBy, positionOf, viewCenter, drawMini, panToGraph, nodeAt };
})();
