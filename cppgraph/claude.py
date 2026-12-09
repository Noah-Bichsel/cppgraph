"""Claude integration: an MCP server (`cppgraph mcp`) and the text Claude reads.

Claude Code starts `cppgraph mcp` and talks JSON-RPC over stdin/stdout. The tools give it what
the user sees in cppgraph: the node they have selected in an open window (app or terminal
version), every connection of a node with the file and line that causes it, paths between two
nodes, the project overview and the insights. `show_in_cppgraph` goes the other way and selects
a node in the user's open window.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import threading
from collections import deque

from . import __version__, graph, live
from .graph import EDGE_KINDS, NODE_KINDS, VIEW_KINDS, VIEWS

PROTOCOL_VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
VIEW_TITLE = {"modules": "Modules", "files": "Files", "types": "Types"}
FLAG_WORDS = {
    "via-fwd": "only through a forward declaration",
    "unused": "this include looks unused",
    "cycle": "part of an include cycle",
    "unlinked": "not linked in CMake",
    "linked": "linked in CMake",
    "virtual": "virtual inheritance",
    "included": "also #includes it",
}

# How cppgraph counts connections; shared by the MCP server and the built-in assistant.
COUNTING = """\
- A module is a CMake target. A file belongs to the target whose add_library/add_executable lists it, \
which is not always the target whose folder it sits in (a borrowed-file insight says when). An include \
of such a file counts as a dependency on the target that builds it, even though the path names the \
other folder.
- Module connections count direct includes only. "Links X without including it" means no file of the \
module directly includes a header that X builds; X can still be used through other headers, or only at \
link time.
- Say exactly what cppgraph measured ("no file of the editor directly includes a header that renderer \
builds"), not absolute claims ("nothing includes renderer"). When that could look wrong next to the \
code (an #include <renderer/...> line, a folder name), explain the difference.
- Before advising CMake changes, read the CMakeLists.txt files involved: a link can be redundant only \
because another target already links it PUBLIC."""

INSTRUCTIONS = """cppgraph shows the user's C++ project as a graph of modules, files and types, \
with the connections between them (includes, inheritance, ownership, forward declarations, uses...). \
The user looks at it in the cppgraph app or its terminal version while talking to you.

When the user refers to something on screen ("this", "this node", "what I selected", "why is this \
connected", "what does this line mean"), call get_selection first: it returns what they have \
selected right now and all of its connections. Every connection comes with the file and line that \
causes it, so read that code before explaining. Use describe_node for any other file, class or \
module, find_path for "how does A depend on B", and show_in_cppgraph to point the user at a node \
in their open window.

How cppgraph counts connections, so that what you say matches what the user sees in their code:
""" + COUNTING


def _node_kind(n) -> str:
    return NODE_KINDS.get(n.kind, {}).get("name", n.kind).lower()


def _view_of(nid: str) -> str:
    return "files" if nid[:2] in ("f:", "l:", "?:") else "types" if nid[:2] in ("t:", "x:") else "modules"


def format_node(model, nid: str, view: str | None = None) -> str:
    d = graph.describe(model, nid, view)
    if d is None:
        return f"No node {nid!r} in {model.name}."
    n = model.nodes[nid]
    lines = []
    where = f"{d['path']}:{d['line'] or 1}" if d["path"] else "outside the project"
    head = f"{d['label']} ({d['kind_name'].lower()}"
    if d["group"] and not d["group"].startswith("(") and n.kind != "module":
        head += f", module {d['group']}"
    head += ")"
    lines.append(f"## {head}")
    lines.append(f"File: {where}" if d["path"] else where)
    if d["facts"]:
        lines.append(" · ".join(f"{k} {v}" for k, v in d["facts"]))
    if n.flags:
        lines.append("Flags: " + ", ".join(sorted(n.flags)))
    lines.append(f"Node id: {nid}  ·  {VIEW_TITLE[d['view']]} view  ·  project root {model.root}")
    for sec in d["sections"]:
        items = sec["items"]
        lines.append("")
        lines.append(f"### {sec['title']} ({len(items)})")
        for it in items[:60]:
            if it.get("sentence"):
                text = it["sentence"]
            else:
                text = f"{it['label']}" + (f" ({it['note']})" if it.get("note") else "")
            extra = [FLAG_WORDS.get(f, f) for f in it.get("flags", []) if f in FLAG_WORDS]
            if extra:
                text += f" [{'; '.join(extra)}]"
            if it.get("path"):
                text += f" — {it['path']}:{it.get('line') or 1}"
                if it.get("code"):
                    text += f"  `{it['code']}`"
            lines.append(f"- {text}")
        if len(items) > 60:
            lines.append(f"- … and {len(items) - 60} more")
    if not d["sections"]:
        lines.append("")
        lines.append("No connections in this view.")
    if d["insights"]:
        lines.append("")
        lines.append("### Insights about it")
        for i in d["insights"]:
            refs = ", ".join(f"{r[0]}:{r[1]}" for r in (i.get("refs") or [])[:4] if isinstance(r, (list, tuple)) and len(r) >= 2)
            lines.append(f"- [{i['severity']}] {i['title']}: {i['detail']}" + (f" ({refs})" if refs else ""))
    other = []
    if nid.startswith("f:"):
        for t in model.file_types.get(nid, ())[:20]:
            other.append(t)
    if other:
        lines.append("")
        lines.append("Tip: its types are in the Types view: " + ", ".join(f"{model.nodes[t].label} ({t})" for t in other))
    return "\n".join(lines)


def format_overview(model) -> str:
    s = graph.summary_json(model)
    st = model.stats
    out = [f"## {model.name}", f"Root: {model.root}",
           f"{st.get('files', 0)} files ({st.get('headers', 0)} headers, {st.get('sources', 0)} sources), "
           f"{st.get('types', 0)} types, {st.get('modules', 0)} modules, {st.get('lines', 0)} lines",
           ("Using compile_commands.json from " + (s.get("build_dir") or "?")
            + f" ({st.get('translation_units', 0)} translation units)") if s["compile_db"]
           else "No compile_commands.json, include paths are guessed"]
    out.append("")
    out.append("### Modules and how they depend on each other")
    for e in model.edges["modules"]:
        out.append(f"- {graph.sentence(model, e)}")
    if s["heavy"]:
        out.append("")
        out.append("### Headers whose change rebuilds the most .cpp files")
        for h in s["heavy"]:
            out.append(f"- {h['label']}: {h['impact']} of {h['of']}")
    if model.insights:
        out.append("")
        out.append(f"### Insights ({len(model.insights)}), see list_insights")
        for i in model.insights[:6]:
            out.append(f"- [{i.severity}] {i.title}")
    return "\n".join(out)


def format_insights(model) -> str:
    if not model.insights:
        return "No insights: no include cycles, redundant forward declarations, missing guards or unused includes found."
    out = []
    for i in model.insights:
        refs = ", ".join(f"{r[0]}:{r[1]}" for r in (i.refs or [])[:5] if isinstance(r, (list, tuple)) and len(r) >= 2)
        out.append(f"- [{i.severity}] {i.title}\n  {i.detail}" + (f"\n  at {refs}" if refs else "")
                   + (f"\n  nodes: {', '.join(i.nodes[:6])}" if i.nodes else ""))
    return "\n".join(out)


def find_path(model, a: str, b: str, view: str) -> str:
    edges = model.edges[view]
    out_adj, in_adj = {}, {}
    for e in edges:
        out_adj.setdefault(e.source, []).append(e)
        in_adj.setdefault(e.target, []).append(e)

    def bfs(start, goal, directed):
        prev = {start: None}
        q = deque([start])
        while q:
            cur = q.popleft()
            if cur == goal:
                break
            steps = [(e, e.target) for e in out_adj.get(cur, ())]
            if not directed:
                steps += [(e, e.source) for e in in_adj.get(cur, ())]
            for e, nxt in steps:
                if nxt not in prev:
                    prev[nxt] = (cur, e)
                    q.append(nxt)
        if goal not in prev:
            return None
        chain = []
        cur = goal
        while prev[cur] is not None:
            p, e = prev[cur]
            chain.append(e)
            cur = p
        return list(reversed(chain))

    la, lb = model.nodes[a].label, model.nodes[b].label
    for start, goal, directed, title in ((a, b, True, f"{la} depends on {lb}"),
                                         (b, a, True, f"{lb} depends on {la}"),
                                         (a, b, False, f"{la} and {lb} are only connected indirectly")):
        chain = chain_ = bfs(start, goal, directed)
        if chain_:
            lines = [f"{title} ({len(chain)} step{'s' if len(chain) != 1 else ''}, {VIEW_TITLE[view]} view):"]
            for e in chain:
                ref = e.refs[0] if e.refs else None
                where = f" — {ref[0]}:{ref[1]}" + (f"  `{ref[2]}`" if len(ref) > 2 and ref[2] else "") if ref else ""
                lines.append(f"- {graph.sentence(model, e)}{where}")
            return "\n".join(lines)
    return f"{la} and {lb} are not connected in the {VIEW_TITLE[view]} view."


# ---------------------------------------------------------------------- the MCP server

TOOLS = [
    {
        "name": "get_selection",
        "description": "What the user has selected right now in cppgraph (the app window or the terminal version), "
                       "with all of its connections and the file:line behind each. Call this whenever the user "
                       "says 'this', 'the selected node' or asks about what they are looking at.",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
        "annotations": {"title": "What the user selected", "readOnlyHint": True},
    },
    {
        "name": "describe_node",
        "description": "All connections of a file, class/struct/enum or module: what it includes, inherits, owns, "
                       "points to, uses, and what depends on it, each with the file:line that causes it. "
                       "`name` can be a file name (Scene.h), a type name (Scene, Window::Desc), a module name "
                       "or a node id from another tool.",
        "inputSchema": {"type": "object", "properties": {
            "name": {"type": "string", "description": "File, type or module name, or a node id"},
            "view": {"type": "string", "enum": list(VIEWS), "description": "Which graph (default: the one the node belongs to)"},
        }, "required": ["name"], "additionalProperties": False},
        "annotations": {"title": "Describe a node", "readOnlyHint": True},
    },
    {
        "name": "find_path",
        "description": "How two nodes are connected: the shortest chain of connections from one to the other, "
                       "with the code that causes each step (e.g. why does Renderer.h end up including Window.h).",
        "inputSchema": {"type": "object", "properties": {
            "from": {"type": "string"}, "to": {"type": "string"},
            "view": {"type": "string", "enum": list(VIEWS), "description": "default: the view of `from`"},
        }, "required": ["from", "to"], "additionalProperties": False},
        "annotations": {"title": "Path between two nodes", "readOnlyHint": True},
    },
    {
        "name": "search_nodes",
        "description": "Find files, types and modules by name (fuzzy).",
        "inputSchema": {"type": "object", "properties": {"query": {"type": "string"}},
                        "required": ["query"], "additionalProperties": False},
        "annotations": {"title": "Search", "readOnlyHint": True},
    },
    {
        "name": "project_overview",
        "description": "The project at a glance: size, modules and how they depend on each other, the headers "
                       "that rebuild the most when touched, and the main insights.",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
        "annotations": {"title": "Project overview", "readOnlyHint": True},
    },
    {
        "name": "list_insights",
        "description": "Problems cppgraph found: include cycles, redundant forward declarations, missing include "
                       "guards, unused includes, files not compiled, heavy headers…",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
        "annotations": {"title": "Insights", "readOnlyHint": True},
    },
    {
        "name": "show_in_cppgraph",
        "description": "Select a node in the user's open cppgraph window (and optionally focus on it), to point "
                       "them at what you are talking about.",
        "inputSchema": {"type": "object", "properties": {
            "name": {"type": "string", "description": "File, type or module name, or a node id"},
            "focus": {"type": "boolean", "description": "Also hide everything not directly connected to it"},
        }, "required": ["name"], "additionalProperties": False},
        "annotations": {"title": "Show in cppgraph", "readOnlyHint": False, "destructiveHint": False},
    },
]


class ToolError(Exception):
    pass


class Server:
    def __init__(self, project_path: str | None = None):
        self.project_path = project_path
        self.projects = {}
        self.lock = threading.Lock()

    # -- projects ------------------------------------------------------------
    def _project(self, root):
        from .project import Project

        root = os.path.realpath(root)
        with self.lock:
            p = self.projects.get(root)
            if p is None:
                p = Project(root)
                p.refresh()
                self.projects[root] = p
            else:
                try:
                    p.refresh()
                except Exception:  # noqa: BLE001 - keep the last good model
                    pass
            return p

    def _root(self):
        if self.project_path:
            return self.project_path
        s = live.sessions()
        if s:
            return s[0]["root"]
        from .cli import find_project_root

        root = find_project_root(os.getcwd())
        if root:
            return root
        raise ToolError("No cppgraph window is open and the current folder is not a C++ project. "
                        "Ask the user to open their project in cppgraph (`cppgraph` or `cppgraph app`).")

    def _model(self):
        return self._project(self._root()).model

    def _resolve(self, model, name: str, view: str | None = None) -> str:
        name = (name or "").strip()
        if name in model.nodes:
            return name
        for prefix in ("t:", "f:", "m:", "x:", "l:"):
            if prefix + name in model.nodes:
                return prefix + name
        hits = graph.search(model, name, limit=12)
        if not hits:
            raise ToolError(f"Nothing called {name!r} in {model.name}. Try search_nodes.")
        exact_case = [h for h in hits if h["label"] == name or h["id"].endswith("::" + name)]
        exact = [h for h in hits if h["label"].lower() == name.lower() or h["id"].lower().endswith("::" + name.lower())]
        pool = exact_case or exact or hits
        if view:
            pool = [h for h in pool if h["view"] == view] or pool
        return pool[0]["id"]

    # -- tools ---------------------------------------------------------------
    def call(self, name: str, args: dict) -> str:
        if name == "get_selection":
            return self.get_selection()
        model = self._model()
        if name == "describe_node":
            view = args.get("view")
            nid = self._resolve(model, args.get("name", ""), view)
            return format_node(model, nid, view if view and nid in model.view_nodes.get(view, ()) else None)
        if name == "find_path":
            a = self._resolve(model, args.get("from", ""), args.get("view"))
            view = args.get("view") or _view_of(a)
            b = self._resolve(model, args.get("to", ""), view)
            if b not in model.view_nodes[view] or a not in model.view_nodes[view]:
                raise ToolError(f"{model.nodes[a].label} and {model.nodes[b].label} are not both in the {view} view.")
            return find_path(model, a, b, view)
        if name == "search_nodes":
            hits = graph.search(model, args.get("query", ""), limit=25)
            if not hits:
                return "No matches."
            return "\n".join(f"- {h['label']} ({_node_kind(model.nodes[h['id']])}, {VIEW_TITLE[h['view']]} view"
                             + (f", {model.nodes[h['id']].path}" if model.nodes[h['id']].path else "") + f") id={h['id']}"
                             for h in hits)
        if name == "project_overview":
            return format_overview(model)
        if name == "list_insights":
            return format_insights(model)
        if name == "show_in_cppgraph":
            return self.show(model, args.get("name", ""), bool(args.get("focus")))
        raise ToolError(f"Unknown tool {name}")

    def get_selection(self) -> str:
        sess = live.sessions()
        if self.project_path:
            want = os.path.realpath(self.project_path)
            sess = [s for s in sess if s["root"] == want] or sess
        if not sess:
            return ("No cppgraph window is open. The user can open one with `cppgraph` (terminal version) or "
                    "`cppgraph app` in their project folder. Meanwhile describe_node and project_overview work on "
                    "the project in the current folder.")
        s = sess[0]
        model = self._project(s["root"]).model
        where = {"app": "the app window", "browser": "the browser", "tui": "the terminal version"}.get(s["kind"], s["kind"])
        head = [f"The user is looking at {s['name']} in {where}, {VIEW_TITLE.get(s.get('view') or '', s.get('view'))} view."]
        if s.get("focus") and s["focus"] in model.nodes:
            head.append(f"They are focused on {model.nodes[s['focus']].label} (only nodes near it are shown).")
        others = [f"{o['name']} ({o['kind']})" for o in sess[1:4]]
        if others:
            head.append("Other open cppgraph windows: " + ", ".join(others) + ".")
        sel = s.get("selected")
        if not sel or sel not in model.nodes:
            head.append("Nothing is selected right now.")
            return "\n".join(head) + "\n\n" + format_overview(model)
        head.append("Selected:")
        view = s.get("view") if sel in model.view_nodes.get(s.get("view") or "", ()) else None
        return "\n".join(head) + "\n\n" + format_node(model, sel, view)

    def show(self, model, name, focus) -> str:
        sess = [s for s in live.sessions() if s["root"] == os.path.realpath(model.root)]
        if not sess:
            raise ToolError("No cppgraph window has this project open.")
        nid = self._resolve(model, name)
        view = _view_of(nid)
        ok = live.send_command(sess[0]["id"], {"action": "focus" if focus else "select", "id": nid, "view": view})
        if not ok:
            raise ToolError("The cppgraph window closed.")
        return f"Selected {model.nodes[nid].label} in the user's cppgraph window ({VIEW_TITLE[view]} view" + (", focused)" if focus else ")")

    # -- JSON-RPC over stdio ---------------------------------------------------
    def handle(self, msg: dict):
        method = msg.get("method")
        mid = msg.get("id")
        if mid is None:  # notification
            return None
        params = msg.get("params") or {}
        try:
            if method == "initialize":
                asked = params.get("protocolVersion")
                return self._ok(mid, {
                    "protocolVersion": asked if asked in PROTOCOL_VERSIONS else PROTOCOL_VERSIONS[1],
                    "capabilities": {"tools": {"listChanged": False}},
                    "serverInfo": {"name": "cppgraph", "title": "cppgraph", "version": __version__},
                    "instructions": INSTRUCTIONS,
                })
            if method == "ping":
                return self._ok(mid, {})
            if method == "tools/list":
                return self._ok(mid, {"tools": TOOLS})
            if method == "tools/call":
                name = params.get("name")
                args = params.get("arguments") or {}
                try:
                    text = self.call(name, args)
                    return self._ok(mid, {"content": [{"type": "text", "text": text}], "isError": False})
                except ToolError as exc:
                    return self._ok(mid, {"content": [{"type": "text", "text": str(exc)}], "isError": True})
            if method in ("resources/list", "prompts/list"):
                return self._ok(mid, {method.split("/")[0]: []})
            return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": f"Method not found: {method}"}}
        except Exception as exc:  # noqa: BLE001
            return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32603, "message": f"{type(exc).__name__}: {exc}"}}

    @staticmethod
    def _ok(mid, result):
        return {"jsonrpc": "2.0", "id": mid, "result": result}

    def serve_stdio(self):
        out = sys.stdout
        sys.stdout = sys.stderr  # nothing but protocol messages may reach the real stdout
        for line in sys.stdin:
            line = line.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except ValueError:
                out.write(json.dumps({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}}) + "\n")
                out.flush()
                continue
            batch = msg if isinstance(msg, list) else [msg]
            replies = [r for r in (self.handle(m) for m in batch if isinstance(m, dict)) if r is not None]
            if replies:
                out.write(json.dumps(replies if isinstance(msg, list) else replies[0]) + "\n")
                out.flush()


def serve(project_path: str | None = None) -> int:
    Server(project_path).serve_stdio()
    return 0


# ---------------------------------------------------------------------- linking Claude Code


def mcp_command() -> list[str]:
    here = os.path.dirname(os.path.abspath(__file__))
    launcher = os.path.join(os.path.dirname(here), "cppgraph-run")
    if os.path.isfile(launcher) and os.access(launcher, os.X_OK):
        return [launcher, "mcp"]
    return [sys.executable, "-m", "cppgraph", "mcp"]


def link(remove=False, scope="user") -> int:
    cmd = mcp_command()
    claude = shutil.which("claude")
    if not claude:
        print("Claude Code (`claude`) is not on your PATH. Add cppgraph to any MCP client with this command:")
        print("  " + " ".join(cmd))
        print("Claude Desktop: add to claude_desktop_config.json under \"mcpServers\":")
        print(json.dumps({"cppgraph": {"command": cmd[0], "args": cmd[1:]}}, indent=2))
        return 1
    subprocess.run([claude, "mcp", "remove", "--scope", scope, "cppgraph"],
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    if remove:
        print("Removed cppgraph from Claude Code.")
        return 0
    r = subprocess.run([claude, "mcp", "add", "--scope", scope, "cppgraph", "--", *cmd])
    if r.returncode == 0:
        print("\nClaude Code can now see cppgraph. In a new Claude Code session, select something in cppgraph and "
              "ask e.g. “why is this connected to Window?”. `/mcp` in Claude Code shows the connection.")
    return r.returncode
