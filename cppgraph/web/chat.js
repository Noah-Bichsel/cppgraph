/* Claude chat panel. The page never sees the API key: it talks to cppgraph's own server, which holds the
   key, runs the conversation, enforces the limits and streams the reply back over Server-Sent Events. */
"use strict";

const Chat = (() => {
  const C = { open: false, st: null, items: [], seq: 0, es: null, running: false, excludeCtx: false, history: [], hIdx: -1, frame: 0, notice: null };
  const T = () => "t=" + encodeURIComponent(window.CPPGRAPH_TOKEN);
  const money = (v) => (v >= 100 ? "$" + v.toFixed(0) : v >= 1 ? "$" + v.toFixed(2) : v >= 0.01 ? "$" + v.toFixed(2) : v > 0 ? "<$0.01" : "$0.00");
  const money3 = (v) => "$" + (v < 0.1 ? v.toFixed(3) : v.toFixed(2));
  const modelName = (id) => { const m = C.st && C.st.models.find((x) => x.id === id); return m ? m.short : id; };

  async function get(path) {
    const r = await fetch(path + (path.includes("?") ? "&" : "?") + T());
    if (!r.ok) throw new Error(`${r.status}`);
    return r.json();
  }

  // ---------------------------------------------------------------- panel
  function setup() {
    const p = $("#chat");
    p.innerHTML = "";
    p.append(
      h("div", { class: "chat-head" },
        h("div", { class: "chat-title" }, h("span", { class: "spark", html: SPARK }), "Claude"),
        h("button", { class: "meter", id: "chat-meter", title: "Spending against your limits. Click for usage and limits.", onclick: () => settings("usage") }),
        h("div", { class: "spacer" }),
        h("button", { class: "icon-btn", title: "New chat (Claude forgets this conversation)", onclick: newChat, html: IC_NEW }),
        h("button", { class: "icon-btn", title: "Claude settings, limits and usage", onclick: () => settings(), html: IC_GEAR }),
        h("button", { class: "icon-btn", title: "Close (Ctrl+L)", onclick: () => toggle(false) }, "✕")),
      h("div", { class: "chat-banner", id: "chat-banner", hidden: true }),
      h("div", { class: "chat-log", id: "chat-log" }),
      h("div", { class: "chat-compose" },
        h("div", { class: "chat-ctx", id: "chat-ctx" }),
        h("div", { class: "chat-input" },
          h("textarea", { id: "chat-text", rows: "1", placeholder: "Ask about the project or what you selected…", spellcheck: "true" }),
          h("button", { class: "send", id: "chat-send", title: "Send (Enter)", html: IC_SEND })),
        h("div", { class: "chat-foot" },
          h("select", { id: "chat-model", title: "Model for the next message" }),
          h("span", { class: "chat-cost", id: "chat-cost" }),
          h("span", { class: "spacer" }),
          h("span", { class: "hint" }, h("kbd", {}, "Enter"), " send ", h("kbd", {}, "Shift+Enter"), " new line"))));
    const ta = $("#chat-text");
    ta.addEventListener("input", grow);
    ta.addEventListener("keydown", (ev) => {
      if (ev.key === "Enter" && !ev.shiftKey && !ev.isComposing) { ev.preventDefault(); send(); }
      else if (ev.key === "Escape") { ev.preventDefault(); if (C.running) stop(); else ta.blur(); }
      else if (ev.key === "ArrowUp" && !ta.value && C.history.length) { ev.preventDefault(); ta.value = C.history[C.history.length - 1]; grow(); }
    });
    $("#chat-send").onclick = () => (C.running ? stop() : send());
    $("#chat-model").onchange = (ev) => saveSettings({ model: ev.target.value });
    $("#chat-log").addEventListener("click", onLogClick);
    if (localStorage.getItem("cppgraph.chat") === "open") toggle(true, false);
  }

  function grow() {
    const ta = $("#chat-text");
    ta.style.height = "auto";
    ta.style.height = Math.min(ta.scrollHeight, 220) + "px";
  }

  function toggle(force, focusInput = true) {
    const open = force === undefined ? !C.open : !!force;
    if (open === C.open) { if (open && focusInput) $("#chat-text").focus(); return; }
    C.open = open;
    document.body.classList.toggle("chat-open", open);
    localStorage.setItem("cppgraph.chat", open ? "open" : "closed");
    if (typeof S !== "undefined" && S.summary) post("/api/prefs", { chat: open });
    window.dispatchEvent(new Event("resize"));
    if (typeof pushState === "function") pushState();
    if (open) {
      load();
      if (focusInput) setTimeout(() => $("#chat-text").focus(), 30);
    }
  }

  async function load() {
    try {
      C.st = await get("/api/assistant/state");
    } catch (e) {
      $("#chat-log").innerHTML = `<div class="chat-card err">Could not reach cppgraph: ${esc(e.message)}</div>`;
      return;
    }
    C.items = C.st.items || [];
    C.seq = C.st.seq;
    C.running = C.st.running;
    C.history = C.items.filter((i) => i.role === "user").map((i) => i.text);
    renderAll();
    connect();
  }

  function connect() {
    if (C.es) C.es.close();
    const es = new EventSource(`/api/assistant/events?since=${C.seq}&${T()}`);
    C.es = es;
    es.onmessage = (ev) => apply(JSON.parse(ev.data));
    es.onerror = () => {
      es.close();
      if (C.es === es) C.es = null;
      setTimeout(() => { if (!C.es) load(); }, 2000);
    };
  }

  // ---------------------------------------------------------------- live events
  function current() {
    for (let i = C.items.length - 1; i >= 0; i--) if (C.items[i].role === "assistant") return C.items[i];
    return null;
  }
  function apply(ev) {
    if (ev.seq) C.seq = ev.seq;
    const cur = current();
    switch (ev.t) {
      case "resync": load(); return;
      case "reset": C.items = []; C.running = false; renderAll(); return;
      case "user": C.items.push(ev.item); C.history.push(ev.item.text); renderAll(); return;
      case "start": C.items.push(JSON.parse(JSON.stringify(ev.item))); C.running = true; C.notice = null; renderAll(); return;
      case "part": if (cur) cur.parts[ev.i] = ev.part; break;
      case "delta": if (cur && cur.parts[ev.i]) cur.parts[ev.i].text += ev.d; break;
      case "tool": if (cur) cur.parts[ev.i] = ev.part; break;
      case "reset_parts": if (cur) cur.parts.length = ev.n; break;
      case "cost": if (cur) cur.cost = ev.cost; if (C.st) C.st.cost = ev.total; renderFoot(); break;
      case "note":
        if (ev.status === "warn") { C.notice = ev.text; renderBanner(); return; }
        if (ev.status === "info") { toast(esc(ev.text)); return; }
        break;
      case "end":
        if (cur) Object.assign(cur, ev.item);
        C.running = false;
        if (C.st) { C.st.usage = ev.usage; C.st.cost = ev.cost; }
        renderAll();
        return;
    }
    scheduleLast();
  }
  function scheduleLast() {
    if (C.frame) return;
    C.frame = requestAnimationFrame(() => {
      C.frame = 0;
      const log = $("#chat-log");
      const stick = log.scrollHeight - log.scrollTop - log.clientHeight < 60;
      const cur = current();
      const el = log.querySelector(".msg.assistant:last-of-type");
      if (cur && el) el.replaceWith(renderItem(cur, C.running));
      else renderAll();
      if (stick) log.scrollTop = log.scrollHeight;
    });
  }

  // ---------------------------------------------------------------- rendering
  function renderAll() {
    if (!C.st) return;
    if (C.frame) { cancelAnimationFrame(C.frame); C.frame = 0; }
    renderBanner();
    renderFoot();
    renderCtx();
    const log = $("#chat-log");
    log.innerHTML = "";
    if (!C.st.sdk) { log.appendChild(sdkCard()); return; }
    if (!C.st.key.configured) { log.appendChild(keyCard()); return; }
    if (!C.items.length) log.appendChild(welcome());
    let lastAssistant = null;
    C.items.forEach((it) => { const e = renderItem(it, it === current() && C.running); log.appendChild(e); if (it.role === "assistant") lastAssistant = e; });
    log.scrollTop = log.scrollHeight;
  }

  function renderItem(it, live) {
    if (it.role === "user") {
      return h("div", { class: "msg user" },
        it.ctx ? h("div", { class: "about" }, "about ", h("code", { class: "ref", "data-ref": it.ctx }, it.ctx)) : null,
        h("div", { class: "bubble" }, it.text));
    }
    const box = h("div", { class: "msg assistant" + (it.forgotten ? " forgotten" : "") });
    const parts = it.parts || [];
    parts.forEach((p, i) => {
      const isLast = i === parts.length - 1;
      if (p.type === "text") {
        if (p.text) box.appendChild(h("div", { class: "md", html: md(p.text) + (live && isLast ? '<span class="caret"></span>' : "") }));
      } else if (p.type === "thinking") {
        const running = live && isLast;
        if (!p.text && !running) return;
        const d = h("details", { class: "think" + (running ? " running" : "") }, h("summary", {}, running ? "Thinking…" : "Thought about it"),
          h("div", { class: "md", html: md(p.text || "…") }));
        box.appendChild(d);
      } else if (p.type === "tool") {
        const busy = p.state !== "done";
        const d = h("details", { class: "tool" + (p.error ? " error" : "") + (busy ? " busy" : "") },
          h("summary", {}, h("span", { class: "ti", html: busy ? SPIN : p.error ? "!" : TOOL_ICON[p.name] || "•" }), h("span", {}, p.label || p.name)),
          p.result ? h("pre", {}, p.result) : null);
        box.appendChild(d);
      }
    });
    if (live && !parts.length) box.appendChild(h("div", { class: "pending", html: SPIN + "<span>Claude is reading…</span>" }));
    if (it.note) {
      const cls = { limit: "warn", stopped: "muted", done: "muted", refused: "warn" }[it.status] || "err";
      const n = h("div", { class: "note " + cls }, it.note);
      if (it.forgotten) {
        const prev = C.items[C.items.indexOf(it) - 1];
        if (prev && prev.role === "user") n.appendChild(h("button", { class: "link", onclick: () => send(prev.text) }, "Try again"));
      }
      box.appendChild(n);
    }
    if (!live && it.cost) box.appendChild(h("div", { class: "meta" }, `${money3(it.cost)} · ${modelName(it.model)}`));
    return box;
  }

  function renderBanner() {
    const b = $("#chat-banner");
    const u = C.st && C.st.usage;
    let html = "";
    if (u && u.status === "over") html = `<b>${esc(u.message)}</b> ${u.on_limit === "block" ? "" : "Claude keeps working because limits only warn."} <a href="#" data-act="limits">Limits…</a>`;
    else if (C.notice || (u && u.status === "warn")) html = `${esc(C.notice || u.message)} <a href="#" data-act="limits">Limits…</a>`;
    b.hidden = !html;
    b.className = "chat-banner " + (u && u.status === "over" ? "over" : "warn");
    b.innerHTML = html;
    const a = b.querySelector("a");
    if (a) a.onclick = (e) => { e.preventDefault(); settings("limits"); };
    // Meter in the header.
    const m = $("#chat-meter");
    if (!u) { m.innerHTML = ""; return; }
    const lim = u.daily_usd > 0 ? u.daily_usd : 0;
    const frac = lim ? Math.min(1, u.today / lim) : 0;
    m.className = "meter " + (u.status || "ok");
    m.innerHTML = `<span class="bar"><i style="width:${(frac * 100).toFixed(1)}%"></i></span><span>${money(u.today)}${lim ? " / " + money(lim) : ""} today</span>`;
  }

  function renderFoot() {
    if (!C.st) return;
    const sel = $("#chat-model");
    sel.innerHTML = "";
    for (const m of C.st.models) sel.appendChild(h("option", { value: m.id, selected: m.id === C.st.config.model }, `${m.short}  ·  $${m.in}/$${m.out}`));
    $("#chat-cost").textContent = C.st.cost ? `this chat ${money3(C.st.cost)}` : "";
    const send = $("#chat-send");
    send.classList.toggle("stop", C.running);
    send.innerHTML = C.running ? IC_STOP : IC_SEND;
    send.title = C.running ? "Stop (Esc)" : "Send (Enter)";
  }

  function renderCtx() {
    const box = $("#chat-ctx");
    if (!box) return;
    const n = S.selected && S.nodeMap.get(S.selected);
    box.innerHTML = "";
    if (!n || !C.st || !C.st.key.configured) { box.hidden = true; return; }
    box.hidden = false;
    const kind = S.meta.node_kinds[n.kind] ? S.meta.node_kinds[n.kind].name.toLowerCase() : n.kind;
    box.classList.toggle("off", C.excludeCtx);
    box.append(
      h("span", { class: "pin", html: IC_PIN }),
      h("span", {}, C.excludeCtx ? "Not sending the selection" : "Claude sees "),
      C.excludeCtx ? null : h("code", {}, n.label),
      C.excludeCtx ? null : h("span", { class: "k" }, kind),
      h("button", { class: "x", title: C.excludeCtx ? "Send the selection with the next message" : "Don't send the selection with the next message",
        onclick: () => { C.excludeCtx = !C.excludeCtx; renderCtx(); } }, C.excludeCtx ? "include" : "✕"));
  }

  function welcome() {
    const n = S.selected && S.nodeMap.get(S.selected);
    const ideas = n
      ? [`Explain what ${n.label} is for and why it's connected the way it is`, `What would break if I changed ${n.label}?`, `Is anything wrong with how ${n.label} is structured?`]
      : ["Give me a tour of this project's architecture", "What are the biggest structural problems here?", "Which headers slow down the build the most, and how do I fix that?"];
    return h("div", { class: "chat-card welcome" },
      h("div", { class: "big", html: SPARK + "<span>Ask Claude about your project</span>" }),
      h("p", { class: "muted" }, "Claude sees what you select in the graph, can follow every connection to the line that causes it, read your code, and point you at nodes. It can't change your files."),
      ...ideas.map((t) => h("button", { class: "idea", onclick: () => send(t) }, t)),
      h("p", { class: "muted small" }, `${modelName(C.st.config.model)} · about ${money3(C.st.worst_case)} at most per reply · `, h("a", { href: "#", onclick: (e) => { e.preventDefault(); settings("limits"); } }, "limits")));
  }

  function sdkCard() {
    return h("div", { class: "chat-card" },
      h("div", { class: "big", html: SPARK + "<span>One more step</span>" }),
      h("p", { class: "muted" }, "Claude needs the Anthropic Python SDK. Install it in a terminal:"),
      h("pre", { class: "cmd" }, "sudo pacman -S python-anthropic"),
      h("p", { class: "muted small" }, "Then restart cppgraph."),
      h("button", { class: "btn", onclick: load }, "Check again"));
  }

  function keyCard() {
    const input = h("input", { class: "text", type: "password", placeholder: "sk-ant-…", autocomplete: "off", spellcheck: "false" });
    const status = h("div", { class: "small muted" });
    const save = async () => {
      status.textContent = "Saving and checking…";
      const r = await post("/api/assistant/key", { key: input.value });
      input.value = "";
      if (!r.ok) { status.innerHTML = `<span class="err">${esc(r.error)}</span>`; return; }
      if (r.test && !r.test.ok) status.innerHTML = `<span class="err">Saved, but: ${esc(r.test.error)}</span>`;
      await load();
    };
    input.addEventListener("keydown", (e) => { if (e.key === "Enter") save(); });
    return h("div", { class: "chat-card" },
      h("div", { class: "big", html: SPARK + "<span>Connect your Anthropic account</span>" }),
      h("p", { class: "muted" }, "cppgraph talks to Claude with your own API key and bills your Anthropic account. You set the spending limits."),
      h("ol", { class: "steps" },
        h("li", {}, "Open ", h("a", { href: "https://console.anthropic.com/settings/keys", target: "_blank", rel: "noopener" }, "console.anthropic.com → API keys"), " and create a key."),
        h("li", {}, "Paste it here. It is saved in your system’s password store (Keychain, Credential Manager or keyring), never in the page.")),
      h("div", { class: "row" }, input, h("button", { class: "btn primary", onclick: save }, "Save")),
      status,
      h("p", { class: "muted small" }, "Already signed in with ", h("code", {}, "ant auth login"), " or set ", h("code", {}, "ANTHROPIC_API_KEY"), "? Restart cppgraph and it is used automatically."),
      h("p", { class: "muted small" }, "Defaults: $2 a day, $20 a month, $0.50 per question. ", h("a", { href: "#", onclick: (e) => { e.preventDefault(); settings("limits"); } }, "Change limits")));
  }

  // ---------------------------------------------------------------- markdown (small, safe: everything is escaped first)
  const SRC_RE = /\b((?:[\w.+-]+\/)*[\w.+-]+\.(?:h|hh|hpp|hxx|inl|ipp|tpp|c|cc|cpp|cxx|cmake|txt|glsl|hlsl|vert|frag|comp))(?::(\d+)(?:-\d+)?)?\b/g;
  function inline(s) {
    // s is raw text; returns HTML.
    const out = [];
    let i = 0;
    const re = /`([^`\n]+)`|\*\*([^*\n]+)\*\*|\[([^\]\n]+)\]\((https?:\/\/[^)\s]+)\)/g;
    let m;
    while ((m = re.exec(s))) {
      out.push(plain(s.slice(i, m.index)));
      if (m[1] !== undefined) out.push(codeSpan(m[1]));
      else if (m[2] !== undefined) out.push(`<b>${plain(m[2])}</b>`);
      else out.push(`<a href="${esc(m[4])}" target="_blank" rel="noopener">${esc(m[3])}</a>`);
      i = re.lastIndex;
    }
    out.push(plain(s.slice(i)));
    return out.join("");
  }
  function plain(s) {
    let html = "", i = 0, m;
    SRC_RE.lastIndex = 0;
    while ((m = SRC_RE.exec(s))) {
      if (!m[2] && !m[1].includes("/")) continue; // bare "Scene.h" stays text unless it has a line
      html += esc(s.slice(i, m.index)) + `<a class="src" data-path="${esc(m[1])}" data-line="${m[2] || 1}" title="Open in your editor">${esc(m[0])}</a>`;
      i = SRC_RE.lastIndex;
    }
    return (html + esc(s.slice(i))).replace(/(^|[\s(])\*([^*\s][^*\n]*?)\*(?=[\s).,;:!?]|$)/g, "$1<i>$2</i>");
  }
  function codeSpan(c) {
    SRC_RE.lastIndex = 0;
    const m = SRC_RE.exec(c);
    if (m && m.index === 0 && m[0].length === c.length) return `<a class="src code" data-path="${esc(m[1])}" data-line="${m[2] || 1}" title="Open in your editor"><code>${esc(c)}</code></a>`;
    if (/^[A-Za-z_~][\w:<>.,/\- ]{0,80}$/.test(c) && !/\s{2}/.test(c) && c.split(" ").length <= 2) return `<code class="ref" data-ref="${esc(c)}" title="Show in the graph">${esc(c)}</code>`;
    return `<code>${esc(c)}</code>`;
  }
  function md(text) {
    const lines = text.split("\n");
    const out = [];
    let list = null, para = [];
    const flush = () => {
      if (para.length) { out.push(`<p>${inline(para.join("\n")).replace(/\n/g, "<br>")}</p>`); para = []; }
      if (list) { out.push(`</${list}>`); list = null; }
    };
    for (let i = 0; i < lines.length; i++) {
      const l = lines[i];
      const fence = l.match(/^\s*```(\S*)/);
      if (fence) {
        flush();
        const body = [];
        i++;
        while (i < lines.length && !/^\s*```/.test(lines[i])) body.push(lines[i++]);
        out.push(`<pre class="code"><span class="lang">${esc(fence[1] || "")}</span><button class="copy" title="Copy">Copy</button><code>${esc(body.join("\n"))}</code></pre>`);
        continue;
      }
      const hd = l.match(/^(#{1,4})\s+(.*)$/);
      if (hd) { flush(); out.push(`<h4>${inline(hd[2])}</h4>`); continue; }
      const li = l.match(/^\s*([-*•]|\d+[.)])\s+(.*)$/);
      if (li) {
        if (para.length) { out.push(`<p>${inline(para.join("\n")).replace(/\n/g, "<br>")}</p>`); para = []; }
        const kind = /\d/.test(li[1]) ? "ol" : "ul";
        if (list !== kind) { if (list) out.push(`</${list}>`); out.push(`<${kind}>`); list = kind; }
        out.push(`<li>${inline(li[2])}</li>`);
        continue;
      }
      if (/^\s*$/.test(l)) { flush(); continue; }
      if (/^\s*(---|\*\*\*)\s*$/.test(l)) { flush(); out.push("<hr>"); continue; }
      if (list && /^\s{2,}\S/.test(l)) { out[out.length - 1] = out[out.length - 1].replace(/<\/li>$/, " " + inline(l.trim()) + "</li>"); continue; }
      if (list) { out.push(`</${list}>`); list = null; }
      para.push(l);
    }
    flush();
    return out.join("");
  }

  async function onLogClick(ev) {
    const src = ev.target.closest("a.src");
    if (src) { ev.preventDefault(); openEditor(src.dataset.path, +src.dataset.line || 1); return; }
    const ref = ev.target.closest("code.ref");
    if (ref) { ev.preventDefault(); showRef(ref.dataset.ref, ev.ctrlKey || ev.metaKey); return; }
    const copy = ev.target.closest("pre.code .copy");
    if (copy) { copyText(copy.parentElement.querySelector("code").textContent); copy.textContent = "Copied"; setTimeout(() => (copy.textContent = "Copy"), 1200); }
  }
  async function showRef(name, edit) {
    let hits = [];
    try { hits = await api("/api/search", { q: name }); } catch (_) { /* offline */ }
    const base = name.split(/[/:]/).pop();
    const hit = hits.find((x) => x.label === name) || hits.find((x) => x.id.endsWith("::" + name) || x.id.endsWith("/" + name))
      || hits.find((x) => x.label === base) || hits.find((x) => x.label.toLowerCase() === name.toLowerCase());
    if (!hit) { toast(`Nothing called <code>${esc(name)}</code> in the graph`, true); return; }
    if (edit) { openNodeInEditor(hit.id); return; }
    navigate(hit.id, hit.view);
  }

  // ---------------------------------------------------------------- actions
  async function send(text) {
    const ta = $("#chat-text");
    text = (text !== undefined ? text : ta.value).trim();
    if (!text || C.running) return;
    if (!C.open) toggle(true);
    const body = { text, view: S.view, selected: C.excludeCtx ? null : S.selected || null, focus: S.focus || null };
    const r = await post("/api/assistant/send", body);
    if (!r.ok) {
      toast(esc(r.error || "Could not send"), true, 6000);
      if (r.limit) settings("limits");
      return;
    }
    ta.value = "";
    grow();
    C.excludeCtx = false;
    renderCtx();
  }
  async function stop() { await post("/api/assistant/stop"); }
  async function newChat() {
    if (C.running) await stop();
    await post("/api/assistant/new");
    $("#chat-text").focus();
  }
  async function saveSettings(changes) {
    const r = await post("/api/assistant/settings", { settings: changes });
    if (r.ok && C.st) { C.st.config = r.config; C.st.usage = r.usage; C.st.worst_case = r.worst_case; renderBanner(); renderFoot(); }
    return r;
  }
  function ask(id) {
    if (id && id !== S.selected) navigate(id, null);
    toggle(true);
    const ta = $("#chat-text");
    if (!ta.value) ta.value = "";
    ta.focus();
  }

  // ---------------------------------------------------------------- settings dialog
  async function settings(section) {
    const [st, usage] = await Promise.all([get("/api/assistant/state"), get("/api/assistant/usage")]);
    C.st = st;
    const cfg = st.config;
    const body = h("div", { class: "csettings" });
    const saved = h("span", { class: "saved" });
    const save = async (changes) => {
      const r = await saveSettings(changes);
      if (r.ok) { Object.assign(cfg, r.config); worst.textContent = `One reply can cost at most about ${money3(r.worst_case)} with these settings.`; saved.textContent = "Saved"; setTimeout(() => (saved.textContent = ""), 1200); }
    };
    const worst = h("p", { class: "muted small" }, `One reply can cost at most about ${money3(st.worst_case)} with these settings.`);

    // Account
    const k = st.key;
    const keyIn = h("input", { class: "text", type: "password", placeholder: k.configured ? "Paste a new key to replace it" : "sk-ant-…", autocomplete: "off" });
    const keyMsg = h("div", { class: "small muted" });
    const saveKey = async () => {
      keyMsg.textContent = "Saving and checking…";
      const r = await post("/api/assistant/key", { key: keyIn.value });
      keyIn.value = "";
      keyMsg.innerHTML = !r.ok ? `<span class="err">${esc(r.error)}</span>` : r.test && !r.test.ok ? `<span class="err">Saved, but: ${esc(r.test.error)}</span>` : `<span class="okc">Saved and working.</span>`;
      if (r.ok) { C.st.key = r.key; keyLine.textContent = r.key.where + (r.key.hint ? ` (${r.key.hint})` : ""); load(); }
    };
    keyIn.addEventListener("keydown", (e) => { if (e.key === "Enter") saveKey(); });
    const keyLine = h("b", {}, k.where + (k.hint ? ` (${k.hint})` : ""));
    body.appendChild(section_("Account", "account",
      h("div", { class: "kv" }, h("span", {}, "API key"), keyLine),
      h("div", { class: "row" }, keyIn, h("button", { class: "btn primary", onclick: saveKey }, "Save")),
      keyMsg,
      h("div", { class: "row gap" },
        h("button", { class: "btn", onclick: async () => { keyMsg.textContent = "Checking…"; const r = await post("/api/assistant/test", {}); keyMsg.innerHTML = r.ok ? `<span class="okc">Works (${esc(r.model)}). Checking is free.</span>` : `<span class="err">${esc(r.error)}</span>`; } }, "Test key"),
        k.source === "keyring" || k.source === "file" ? h("button", { class: "btn", onclick: async () => { const r = await post("/api/assistant/key", { remove: true }); C.st.key = r.key; keyLine.textContent = r.key.where; keyMsg.textContent = "Removed."; load(); } }, "Remove key") : null,
        h("a", { class: "btn", href: "https://console.anthropic.com/settings/keys", target: "_blank", rel: "noopener" }, "Manage keys ↗"),
        h("a", { class: "btn", href: "https://console.anthropic.com/settings/limits", target: "_blank", rel: "noopener", title: "Hard spending limits on your Anthropic account itself" }, "Account limits ↗"))));

    // Model
    const models = h("div", { class: "radio-list" });
    for (const m of st.models) {
      const r = h("div", { class: "radio" + (m.id === cfg.model ? " on" : "") }, h("span", { class: "dot" }),
        h("span", {}, h("b", {}, m.name), h("div", { class: "small muted0" }, m.note)), h("span", { class: "sub" }, `$${m.in} in · $${m.out} out / M tokens`));
      r.onclick = () => { models.querySelectorAll(".radio").forEach((x) => x.classList.remove("on")); r.classList.add("on"); save({ model: m.id }); };
      models.appendChild(r);
    }
    const effort = seg(st.efforts, cfg.effort, (v) => save({ effort: v }));
    body.appendChild(section_("Model", "model", models,
      field("Effort", effort, "How hard Claude thinks before answering. Higher is slower and costs more; medium suits most questions."),
      check("Show Claude's thinking", cfg.show_thinking, (v) => save({ show_thinking: v }), "A short summary of its reasoning, folded under each answer.")));

    // Limits
    body.appendChild(section_("Limits", "limits",
      h("p", { class: "muted small" }, "Checked before every request Claude makes, including each tool step. Costs are estimated from token counts and list prices; your Anthropic Console is what bills."),
      h("div", { class: "grid2" },
        num("Daily budget", "$", cfg.daily_usd, 0.5, (v) => save({ daily_usd: v }), "0 = no limit"),
        num("Monthly budget", "$", cfg.monthly_usd, 1, (v) => save({ monthly_usd: v }), "0 = no limit"),
        num("Per question", "$", cfg.message_usd, 0.05, (v) => save({ message_usd: v }), "stops a question that keeps calling tools"),
        num("Warn at", "%", cfg.warn_pct, 5, (v) => save({ warn_pct: v }), "of the daily or monthly budget"),
        num("Longest reply", "tokens", cfg.max_tokens, 1000, (v) => save({ max_tokens: v }), "1,024–128,000"),
        num("Tool steps", "per question", cfg.max_steps, 1, (v) => save({ max_steps: v }), "lookups Claude may chain")),
      field("When a budget is used up", seg(["block", "warn"], cfg.on_limit, (v) => save({ on_limit: v }), { block: "Stop Claude", warn: "Only warn" })),
      worst));

    // Permissions
    body.appendChild(section_("What Claude can do", "perm",
      check("Send what I select", cfg.auto_context, (v) => save({ auto_context: v }), "The selected node's connections go with each message, so Claude knows what “this” is."),
      check("Read source files", cfg.allow_read, (v) => save({ allow_read: v }), "Read-only, inside this project. Needed to explain what code does."),
      check("Select nodes in the graph", cfg.allow_show, (v) => save({ allow_show: v }), "Claude can point you at what it is talking about."),
      h("p", { class: "muted small" }, "Claude can never change files, run commands or reach anything outside this project.")));

    // Usage
    body.appendChild(section_("Usage", "usage", usageView(usage)));
    body.appendChild(h("div", { class: "modal-actions" }, saved, h("button", { class: "btn primary", onclick: closeModal }, "Done")));
    openModal("Claude", body, { wide: true });
    if (section) {
      const s = body.querySelector(`[data-sec="${section}"]`);
      if (s) { s.scrollIntoView({ block: "start" }); s.classList.add("flash"); }
    }
  }
  function section_(title, id, ...children) {
    return h("section", { class: "cs", "data-sec": id }, h("h3", {}, title), ...children);
  }
  function field(label, control, help) {
    return h("div", { class: "field" }, h("label", {}, label), control, help ? h("div", { class: "small muted0" }, help) : null);
  }
  function seg(values, value, on, names = {}) {
    const s = h("div", { class: "seg pick" });
    for (const v of values) {
      const b = h("button", { class: v === value ? "active" : "" }, names[v] || v);
      b.onclick = () => { s.querySelectorAll("button").forEach((x) => x.classList.remove("active")); b.classList.add("active"); on(v); };
      s.appendChild(b);
    }
    return s;
  }
  function check(label, value, on, help) {
    const box = h("input", { type: "checkbox", checked: value || null });
    box.onchange = () => on(box.checked);
    return h("label", { class: "checkrow" }, box, h("span", {}, h("b", {}, label), help ? h("div", { class: "small muted0" }, help) : null));
  }
  function num(label, unit, value, step, on, help) {
    const i = h("input", { class: "text", type: "number", min: "0", step: String(step), value: String(value) });
    let t = null;
    i.oninput = () => { clearTimeout(t); t = setTimeout(() => i.value !== "" && on(+i.value), 500); };
    return h("div", { class: "field" }, h("label", {}, label), h("div", { class: "unit" }, i, h("span", {}, unit)), help ? h("div", { class: "small muted0" }, help) : null);
  }
  function usageView(u) {
    const box = h("div", { class: "usage" });
    const tile = (label, v, lim) => h("div", { class: "tile" }, h("span", {}, label), h("b", {}, money3(v)),
      lim > 0 ? h("div", { class: "bar" + (v >= lim ? " over" : "") }, h("i", { style: { width: Math.min(100, (v / lim) * 100).toFixed(1) + "%" } })) : null,
      h("small", {}, lim > 0 ? `of ${money(lim)}` : "no limit"));
    box.appendChild(h("div", { class: "tiles" }, tile("Today", u.today, u.daily_usd), tile("This month", u.month, u.monthly_usd), tile("All time", u.all, 0)));
    const top = Math.max(0.001, ...u.days.map((d) => d.cost));
    const chart = h("div", { class: "days", title: "Last 30 days" });
    for (const d of u.days) chart.appendChild(h("div", { class: "day", title: `${d.date}: ${money3(d.cost)}` }, h("i", { style: { height: Math.max(d.cost > 0 ? 3 : 0, (d.cost / top) * 100).toFixed(1) + "%" } })));
    box.appendChild(h("div", { class: "chart" }, h("div", { class: "small muted0" }, "Last 30 days"), chart));
    if (u.by_model.length) {
      const tb = h("table", { class: "ut" }, h("tr", {}, h("th", {}, "This month"), h("th", {}, "Requests"), h("th", {}, "Tokens in"), h("th", {}, "Cached"), h("th", {}, "Out"), h("th", {}, "Cost")));
      for (const m of u.by_model) tb.appendChild(h("tr", {}, h("td", {}, m.name), h("td", {}, m.requests.toLocaleString()), h("td", {}, (m.input + m.cache_write).toLocaleString()), h("td", {}, m.cache_read.toLocaleString()), h("td", {}, m.output.toLocaleString()), h("td", {}, money3(m.cost))));
      box.appendChild(tb);
    } else box.appendChild(h("p", { class: "muted small" }, "Nothing spent this month."));
    const reset = h("button", { class: "btn" }, "Clear usage history");
    reset.onclick = async () => {
      if (!reset.dataset.armed) { reset.dataset.armed = "1"; reset.textContent = "Click again to clear (budgets start from $0)"; return; }
      const r = await post("/api/assistant/usage/reset", {});
      if (r.ok) box.replaceWith(usageView(r.usage));
    };
    box.appendChild(h("div", { class: "row gap" }, reset, h("span", { class: "small muted0" }, `Log: ${u.file}`)));
    return box;
  }

  // ---------------------------------------------------------------- icons
  const SPARK = '<svg viewBox="0 0 16 16" fill="currentColor"><path d="M8 0.8l1.5 4.6 4.7 1.4-4.7 1.5L8 13l-1.5-4.7L1.8 6.8l4.7-1.4z"/><path d="M13 10.5l.6 1.8 1.8.6-1.8.6-.6 1.8-.6-1.8-1.8-.6 1.8-.6z" opacity=".7"/></svg>';
  const IC_SEND = '<svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M8 13V3M3.5 7.5 8 3l4.5 4.5"/></svg>';
  const IC_STOP = '<svg viewBox="0 0 16 16" fill="currentColor"><rect x="4" y="4" width="8" height="8" rx="1.5"/></svg>';
  const IC_NEW = '<svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5"><path d="M13.5 8.5v4a1 1 0 0 1-1 1h-9a1 1 0 0 1-1-1v-9a1 1 0 0 1 1-1h4"/><path d="M11.5 2.5l2 2-5.5 5.5H6V8z"/></svg>';
  const IC_GEAR = '<svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.4"><circle cx="8" cy="8" r="2.2"/><path d="M8 1.5v1.8M8 12.7v1.8M1.5 8h1.8M12.7 8h1.8M3.4 3.4l1.3 1.3M11.3 11.3l1.3 1.3M3.4 12.6l1.3-1.3M11.3 4.7l1.3-1.3"/></svg>';
  const IC_PIN = '<svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5"><circle cx="8" cy="8" r="2.5"/><circle cx="8" cy="8" r="6" opacity=".45"/></svg>';
  const SPIN = '<span class="spin"></span>';
  const TOOL_ICON = { get_selection: "◎", describe_node: "◇", find_path: "⇢", search_nodes: "⌕", project_overview: "▦", list_insights: "!", show_in_cppgraph: "➚", read_source: "≡" };

  return { setup, toggle, ask, send, settings, renderCtx, load, isOpen: () => C.open };
})();

COMMANDS.claude = () => Chat.toggle();
COMMANDS["claude-settings"] = () => Chat.settings();
COMMANDS["claude-usage"] = () => Chat.settings("usage");
COMMANDS["claude-new"] = () => post("/api/assistant/new");
COMMANDS.ask = (id) => Chat.ask(id);
Chat.setup();
