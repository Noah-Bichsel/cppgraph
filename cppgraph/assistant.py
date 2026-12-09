"""Claude inside cppgraph: chat about the project through the Anthropic API.

The conversation runs here, in Python, so the API key never reaches the web page and every request
is checked against the user's limits before it is sent:

* the key is kept in the system keyring (Secret Service: KWallet / GNOME Keyring) through
  `secret-tool`, or in a 0600 file when no keyring is running; ANTHROPIC_API_KEY and an
  `ant auth login` profile also work;
* every request is logged with its token counts and an estimated cost (list prices), and daily,
  monthly and per-message budgets block (or only warn) once they are used up;
* Claude gets cppgraph's own tools: what the user selected, every connection of a node with the
  file:line behind it, paths between nodes, insights, read-only access to the project's source,
  and a tool to select a node in the user's window.
"""

from __future__ import annotations

import datetime as _dt
import hashlib
import json
import os
import shutil
import subprocess
import threading
import time

from . import claude, graph, system
from .graph import VIEWS

# ----------------------------------------------------------------------------- models & prices

# Prices are US$ per million tokens (Anthropic list prices, first-party API). They only feed the
# estimates shown in cppgraph; the Claude Console is what bills.
MODELS = [
    {"id": "claude-opus-5-5", "name": "Claude Opus 5.5", "short": "Opus 5.5", "in": 4.00, "out": 20.00, "read": 0.20,
     "fallbacks": True, "note": "Best for most questions. The default."},
    {"id": "claude-sonnet-5-5", "name": "Claude Sonnet 5.5", "short": "Sonnet 5.5", "in": 2.00, "out": 10.00, "read": 0.10,
     "fallbacks": True, "note": "Faster, about half the price of Opus."},
    {"id": "claude-haiku-5-5", "name": "Claude Haiku 5.5", "short": "Haiku 5.5", "in": 0.10, "out": 0.50, "read": 0.01,
     "long": (0.50, 2.50, 0.05), "fallbacks": False, "note": "Cheapest and quickest, for simple lookups."},
    {"id": "claude-fable-5-2", "name": "Claude Fable 5.2", "short": "Fable 5.2", "in": 8.00, "out": 40.00, "read": 0.20,
     "fallbacks": True, "note": "Most capable. Twice the price of Opus."},
]
MODEL_BY_ID = {m["id"]: m for m in MODELS}
# Models a declined request can be retried on server-side (fallbacks: "default").
OTHER_PRICES = {"claude-opus-4-8": (5.00, 25.00, 0.50), "claude-opus-5": (5.00, 25.00, 0.50),
                "claude-sonnet-5": (2.00, 10.00, 0.20)}
EFFORTS = ("low", "medium", "high", "xhigh", "max")
FALLBACK_BETA = "server-side-fallback-2026-07-01"

DEFAULTS = {
    "model": "claude-opus-5-5",
    "effort": "medium",
    "show_thinking": True,
    "max_tokens": 16000,      # longest single reply, in tokens
    "max_steps": 12,          # tool calls Claude may chain for one message
    "daily_usd": 2.00,        # 0 = no limit
    "monthly_usd": 20.00,
    "message_usd": 0.50,      # stops a single question that keeps calling tools
    "on_limit": "block",      # block | warn
    "warn_pct": 80,
    "allow_show": True,       # Claude may select nodes in the window
    "allow_read": True,       # Claude may read the project's source files
    "auto_context": True,     # send the selected node's connections with each message
}
LIMITS = {
    "max_tokens": (1024, 128000), "max_steps": (1, 50), "daily_usd": (0, 10000), "monthly_usd": (0, 100000),
    "message_usd": (0, 1000), "warn_pct": (10, 100),
}

USAGE_FILE = os.path.join(system.CONFIG_DIR, "usage.jsonl")
KEY_FILE = os.path.join(system.CONFIG_DIR, "anthropic-key")
CHAT_DIR = os.path.join(system.CACHE_DIR, "chats")
_SECRET_ATTRS = ["service", "cppgraph", "account", "anthropic-api-key"]


def sdk_available() -> bool:
    try:
        import anthropic  # noqa: F401
    except ImportError:
        return False
    return True


def config() -> dict:
    stored = system.settings().get("assistant")
    cfg = dict(DEFAULTS)
    if isinstance(stored, dict):
        for k, v in stored.items():
            if k in DEFAULTS and type(v) is type(DEFAULTS[k]) or (k in DEFAULTS and isinstance(DEFAULTS[k], float) and isinstance(v, int)):
                cfg[k] = v
    if cfg["model"] not in MODEL_BY_ID:
        cfg["model"] = DEFAULTS["model"]
    if cfg["effort"] not in EFFORTS:
        cfg["effort"] = DEFAULTS["effort"]
    if cfg["on_limit"] not in ("block", "warn"):
        cfg["on_limit"] = "block"
    return cfg


def update_config(changes: dict) -> dict:
    cfg = config()
    for k, v in (changes or {}).items():
        if k not in DEFAULTS:
            continue
        d = DEFAULTS[k]
        try:
            if isinstance(d, bool):
                v = bool(v)
            elif isinstance(d, int):
                v = int(v)
            elif isinstance(d, float):
                v = round(float(v), 4)
            else:
                v = str(v)
        except (TypeError, ValueError):
            continue
        if k in LIMITS:
            lo, hi = LIMITS[k]
            v = type(d)(min(max(v, lo), hi))
        if k == "model" and v not in MODEL_BY_ID or k == "effort" and v not in EFFORTS \
                or k == "on_limit" and v not in ("block", "warn"):
            continue
        cfg[k] = v
    system.update_settings(assistant=cfg)
    return cfg


# ----------------------------------------------------------------------------- the API key


def _secret_tool():
    return shutil.which("secret-tool")


def _keyring_get() -> str | None:
    exe = _secret_tool()
    if not exe:
        return None
    try:
        r = subprocess.run([exe, "lookup", *_SECRET_ATTRS], capture_output=True, text=True, timeout=8)
    except (OSError, subprocess.SubprocessError):
        return None
    key = r.stdout.strip()
    return key if r.returncode == 0 and key else None


def _file_get() -> str | None:
    try:
        with open(KEY_FILE, encoding="utf-8") as fh:
            return fh.read().strip() or None
    except OSError:
        return None


def _ant_profile() -> bool:
    d = os.path.join(os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config"), "anthropic")
    try:
        return any(os.scandir(d))
    except OSError:
        return False


_key_cache: dict = {}


def get_key(refresh=False) -> tuple[str | None, str]:
    """(key, where it came from). A None key with source 'profile' means: let the SDK find it."""
    if _key_cache and not refresh:
        return _key_cache["key"], _key_cache["source"]
    key, source = _keyring_get(), "keyring"
    if not key:
        key, source = _file_get(), "file"
    if not key and os.environ.get("ANTHROPIC_API_KEY"):
        key, source = os.environ["ANTHROPIC_API_KEY"].strip(), "env"
    if not key:
        source = "profile" if (os.environ.get("ANTHROPIC_AUTH_TOKEN") or _ant_profile()) else "none"
    _key_cache.update(key=key, source=source)
    return key, source


def key_info() -> dict:
    key, source = get_key()
    where = {"keyring": "Saved in your system keyring", "file": f"Saved in {KEY_FILE} (only you can read it)",
             "env": "From the ANTHROPIC_API_KEY environment variable",
             "profile": "From your `ant auth login` sign-in", "none": "Not set"}[source]
    hint = (key[:7] + "…" + key[-4:]) if key and len(key) > 16 else ""
    return {"configured": source != "none", "source": source, "where": where, "hint": hint,
            "keyring": bool(_secret_tool())}


def save_key(key: str) -> dict:
    key = (key or "").strip()
    if not key.startswith("sk-ant-") or len(key) < 30 or any(c.isspace() for c in key):
        return {"ok": False, "error": "That doesn't look like an Anthropic API key (they start with sk-ant-)."}
    stored = None
    exe = _secret_tool()
    if exe:
        try:
            r = subprocess.run([exe, "store", "--label=cppgraph: Anthropic API key", *_SECRET_ATTRS],
                               input=key, capture_output=True, text=True, timeout=60)
            if r.returncode == 0 and _keyring_get() == key:
                stored = "keyring"
        except (OSError, subprocess.SubprocessError):
            pass
    if stored == "keyring":
        try:
            os.remove(KEY_FILE)
        except OSError:
            pass
    else:
        os.makedirs(system.CONFIG_DIR, exist_ok=True)
        fd = os.open(KEY_FILE, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(key + "\n")
        os.chmod(KEY_FILE, 0o600)
        stored = "file"
    get_key(refresh=True)
    return {"ok": True, "stored": stored, "key": key_info()}


def remove_key() -> dict:
    exe = _secret_tool()
    if exe:
        try:
            subprocess.run([exe, "clear", *_SECRET_ATTRS], capture_output=True, timeout=8)
        except (OSError, subprocess.SubprocessError):
            pass
    try:
        os.remove(KEY_FILE)
    except OSError:
        pass
    get_key(refresh=True)
    return {"ok": True, "key": key_info()}


def make_client():
    import anthropic

    key, source = get_key()
    if source == "none":
        raise NoKey()
    return anthropic.Anthropic(api_key=key, max_retries=2) if key else anthropic.Anthropic(max_retries=2)


class NoKey(Exception):
    pass


def test_key(model: str | None = None) -> dict:
    """Checks the key with the Models API (free, no tokens used)."""
    if not sdk_available():
        return {"ok": False, "error": "The Anthropic Python SDK is not installed (sudo pacman -S python-anthropic)."}
    import anthropic

    try:
        m = make_client().models.retrieve(model or config()["model"])
        return {"ok": True, "model": getattr(m, "display_name", None) or m.id}
    except NoKey:
        return {"ok": False, "error": "No API key set."}
    except anthropic.AuthenticationError:
        return {"ok": False, "error": "The key was rejected. Check that it is complete and not revoked."}
    except anthropic.PermissionDeniedError:
        return {"ok": False, "error": "This key has no access to that model."}
    except anthropic.NotFoundError:
        return {"ok": False, "error": "The key works, but this model is not available to your account."}
    except anthropic.APIConnectionError:
        return {"ok": False, "error": "Could not reach api.anthropic.com. Check your connection."}
    except anthropic.APIStatusError as exc:
        return {"ok": False, "error": f"API error {exc.status_code}: {exc.message}"}


# ----------------------------------------------------------------------------- usage & limits

_usage_lock = threading.Lock()
_usage_cache = {"mtime": None, "rows": []}


def price_of(model: str, inp: int, out: int, read: int, write: int) -> float:
    m = MODEL_BY_ID.get(model)
    if m:
        pin, pout, pread = m["in"], m["out"], m["read"]
        if m.get("long") and inp + read + write > 100_000:
            pin, pout, pread = m["long"]
    else:
        pin, pout, pread = OTHER_PRICES.get(model, (5.00, 25.00, 0.50))
    return (inp * pin + write * pin * 1.25 + read * pread + out * pout) / 1e6


def _rows():
    try:
        mtime = os.stat(USAGE_FILE).st_mtime_ns
    except OSError:
        return []
    if _usage_cache["mtime"] != mtime:
        rows = []
        with open(USAGE_FILE, encoding="utf-8") as fh:
            for line in fh:
                try:
                    r = json.loads(line)
                    if isinstance(r, dict) and "cost" in r:
                        rows.append(r)
                except ValueError:
                    continue
        _usage_cache.update(mtime=mtime, rows=rows)
    return _usage_cache["rows"]


def record_usage(row: dict):
    row = dict(row, ts=time.time())
    with _usage_lock:
        os.makedirs(system.CONFIG_DIR, exist_ok=True)
        fd = os.open(USAGE_FILE, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        with os.fdopen(fd, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(row, separators=(",", ":")) + "\n")


def usage_summary(detail=False) -> dict:
    cfg = config()
    now = _dt.datetime.now()
    day0 = now.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
    month0 = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0).timestamp()
    with _usage_lock:
        rows = list(_rows())
    today = sum(r["cost"] for r in rows if r.get("ts", 0) >= day0)
    month = sum(r["cost"] for r in rows if r.get("ts", 0) >= month0)
    total = sum(r["cost"] for r in rows)
    out = {"today": today, "month": month, "all": total, "daily_usd": cfg["daily_usd"], "monthly_usd": cfg["monthly_usd"],
           "message_usd": cfg["message_usd"], "on_limit": cfg["on_limit"], "warn_pct": cfg["warn_pct"]}
    out["status"], out["message"] = limit_status(out, cfg)
    if detail:
        days = []
        for i in range(29, -1, -1):
            d = (now - _dt.timedelta(days=i)).date()
            a = _dt.datetime.combine(d, _dt.time()).timestamp()
            b = a + 86400
            days.append({"date": d.isoformat(), "cost": sum(r["cost"] for r in rows if a <= r.get("ts", 0) < b)})
        by_model = {}
        for r in rows:
            if r.get("ts", 0) < month0:
                continue
            m = by_model.setdefault(r.get("model", "?"), {"cost": 0.0, "requests": 0, "input": 0, "output": 0, "cache_read": 0, "cache_write": 0})
            m["cost"] += r["cost"]
            m["requests"] += 1
            for k in ("input", "output", "cache_read", "cache_write"):
                m[k] += int(r.get(k) or 0)
        by_project = {}
        for r in rows:
            if r.get("ts", 0) >= month0:
                by_project[r.get("project") or "?"] = by_project.get(r.get("project") or "?", 0.0) + r["cost"]
        out.update(days=days, by_model=[{"model": k, "name": MODEL_BY_ID.get(k, {}).get("name", k), **v}
                                        for k, v in sorted(by_model.items(), key=lambda kv: -kv[1]["cost"])],
                   by_project=sorted(by_project.items(), key=lambda kv: -kv[1]),
                   requests=len(rows), file=USAGE_FILE)
    return out


def limit_status(u: dict, cfg: dict) -> tuple[str, str]:
    """('ok' | 'warn' | 'over', message)."""
    over, warn = [], []
    for name, spent, limit in (("daily", u["today"], cfg["daily_usd"]), ("monthly", u["month"], cfg["monthly_usd"])):
        if limit <= 0:
            continue
        if spent >= limit:
            over.append(f"the {name} budget (${spent:.2f} of ${limit:.2f})")
        elif spent >= limit * cfg["warn_pct"] / 100:
            warn.append(f"{spent / limit:.0%} of the {name} budget")
    if over:
        verb = "Blocked: you have used" if cfg["on_limit"] == "block" else "Over budget: you have used"
        return "over", f"{verb} {' and '.join(over)}."
    if warn:
        return "warn", "You have used " + " and ".join(warn) + "."
    return "ok", ""


def reset_usage():
    with _usage_lock:
        if os.path.exists(USAGE_FILE):
            os.replace(USAGE_FILE, USAGE_FILE + ".old")
        _usage_cache.update(mtime=None, rows=[])


def worst_case(cfg: dict, context_tokens: int = 12000) -> float:
    """What one reply can cost at most with these settings (a full max_tokens reply on a typical prompt)."""
    return price_of(cfg["model"], context_tokens, cfg["max_tokens"], 0, 0)


# ----------------------------------------------------------------------------- tools

SOURCE_TOOL = {
    "name": "read_source",
    "description": "Read lines of a source file in the project (read-only), numbered. Use it to check what code "
                   "actually does before explaining it: the file:line references from the other tools point here. "
                   "`path` is relative to the project root (or absolute inside it).",
    "inputSchema": {"type": "object", "properties": {
        "path": {"type": "string", "description": "File path, relative to the project root"},
        "start_line": {"type": "integer", "description": "First line (default 1)"},
        "end_line": {"type": "integer", "description": "Last line (default start_line + 199; at most 400 lines per call)"},
    }, "required": ["path"], "additionalProperties": False},
}


def _tool_defs(cfg: dict) -> list[dict]:
    out = []
    for t in claude.TOOLS + [SOURCE_TOOL]:
        if t["name"] == "show_in_cppgraph" and not cfg["allow_show"]:
            continue
        if t["name"] == "read_source" and not cfg["allow_read"]:
            continue
        desc = t["description"]
        if t["name"] == "get_selection":
            desc = ("What the user has selected in cppgraph right now, with all of its connections and the file:line "
                    "behind each. Each user message already says what is selected; call this for the full details "
                    "when they were not included or the selection may have changed.")
        out.append({"name": t["name"], "description": desc, "input_schema": t["inputSchema"],
                    "eager_input_streaming": True})
    return out


def _schema_of(name: str) -> dict | None:
    for t in claude.TOOLS + [SOURCE_TOOL]:
        if t["name"] == name:
            return t["inputSchema"]
    return None


def validate_input(name: str, args) -> str | None:
    """Checks a parsed tool input against its schema (tool input is streamed eagerly, so the API
    does not validate it). Returns an error message or None."""
    schema = _schema_of(name)
    if schema is None:
        return f"Unknown tool {name}"
    if not isinstance(args, dict):
        return "input is not an object"
    props = schema.get("properties", {})
    for r in schema.get("required", []):
        if r not in args:
            return f"missing {r}"
    for k, v in args.items():
        p = props.get(k)
        if p is None:
            return f"unexpected field {k}"
        t = p.get("type")
        if t == "string" and not isinstance(v, str) or t == "boolean" and not isinstance(v, bool) \
                or t == "integer" and (not isinstance(v, int) or isinstance(v, bool)):
            return f"{k} should be a {t}"
        if "enum" in p and v not in p["enum"]:
            return f"{k} must be one of {', '.join(p['enum'])}"
    return None


class Host:
    """What the chat needs from the window it lives in."""

    kind = "app"

    def selection(self) -> dict:  # {"view", "selected", "focus"}
        return {}

    def show(self, nid: str, view: str, focus: bool) -> bool:
        return False


class LocalTools(claude.Server):
    """claude.py's MCP tools, bound to one open project and window."""

    def __init__(self, project, host: Host):
        super().__init__(project.root)
        self.project = project
        self.host = host

    def _model(self):
        return self.project.model

    def get_selection(self) -> str:
        model = self.project.model
        s = self.host.selection() or {}
        view = s.get("view") if s.get("view") in VIEWS else None
        head = [f"The user is looking at {model.name} in the {claude.VIEW_TITLE.get(view or '', 'graph')} view."]
        if s.get("focus") in model.nodes:
            head.append(f"They are focused on {model.nodes[s['focus']].label} (only nodes near it are shown).")
        sel = s.get("selected")
        if not sel or sel not in model.nodes:
            head.append("Nothing is selected right now.")
            return "\n".join(head)
        return "\n".join(head) + "\n\n" + claude.format_node(model, sel, view if sel in model.view_nodes.get(view or "", ()) else None)

    def show(self, model, name, focus) -> str:
        nid = self._resolve(model, name)
        view = claude._view_of(nid)
        if not self.host.show(nid, view, focus):
            raise claude.ToolError("The cppgraph window could not show it.")
        return f"Selected {model.nodes[nid].label} in the user's window ({claude.VIEW_TITLE[view]} view" + (", focused)" if focus else ")")

    def read_source(self, args) -> str:
        root = os.path.realpath(self.project.root)
        rel = str(args.get("path") or "")
        full = os.path.realpath(rel if os.path.isabs(rel) else os.path.join(root, rel))
        if not (full == root or full.startswith(root + os.sep)):
            raise claude.ToolError("That path is outside the project.")
        if not os.path.isfile(full):
            hits = graph.search(self.project.model, os.path.basename(rel), limit=5)
            paths = [self.project.model.nodes[h["id"]].path for h in hits if self.project.model.nodes[h["id"]].path]
            raise claude.ToolError(f"No file {rel!r}." + (f" Did you mean: {', '.join(paths)}?" if paths else ""))
        if os.path.getsize(full) > 4_000_000:
            raise claude.ToolError("File too large to read.")
        with open(full, "rb") as fh:
            data = fh.read()
        if b"\0" in data[:4096]:
            raise claude.ToolError("That is a binary file.")
        lines = data.decode("utf-8", errors="replace").splitlines()
        start = max(1, int(args.get("start_line") or 1))
        end = int(args.get("end_line") or start + 199)
        end = min(len(lines), max(start, min(end, start + 399)))
        if start > len(lines):
            return f"{os.path.relpath(full, root)} has only {len(lines)} lines."
        w = len(str(end))
        body = "\n".join(f"{i:>{w}}  {lines[i - 1]}" for i in range(start, end + 1))
        more = f"\n… {len(lines) - end} more lines (file has {len(lines)})" if end < len(lines) else ""
        return f"{os.path.relpath(full, root)} lines {start}-{end} of {len(lines)}:\n{body}{more}"

    def run(self, name: str, args: dict) -> str:
        if name == "read_source":
            return self.read_source(args)
        return self.call(name, args)


def tool_label(name: str, args: dict) -> str:
    a = args if isinstance(args, dict) else {}
    return {
        "get_selection": "Looked at your selection",
        "describe_node": f"Looked at {a.get('name', '…')}",
        "find_path": f"Traced {a.get('from', '…')} → {a.get('to', '…')}",
        "search_nodes": f"Searched “{a.get('query', '')}”",
        "project_overview": "Read the project overview",
        "list_insights": "Read the insights",
        "show_in_cppgraph": f"Showed you {a.get('name', '…')}",
        "read_source": f"Read {a.get('path', '…')}" + (f":{a['start_line']}" if a.get("start_line") else ""),
    }.get(name, name)


# ----------------------------------------------------------------------------- the conversation

SYSTEM = """You are Claude, built into cppgraph. cppgraph shows a C++ project as a live graph of modules, \
files and types, with the connections between them: includes, inheritance, ownership, pointers and \
references, uses, forward declarations and CMake links. The user is looking at that graph while they talk \
to you, in the cppgraph app or its terminal version.

The project is {name}, at {root}.

Each user message starts with a <cppgraph> block saying what the user is looking at: the view, the node \
they selected and, when the selection changed, all of that node's connections with the file:line behind \
each. "This", "it" and "the selected one" mean that node. Use the tools for anything else: describe_node \
for another file, class or module, find_path for how two things depend on each other, read_source to read \
the code behind a connection before you explain it, list_insights and project_overview for the big picture, \
and show_in_cppgraph to select the node you are talking about in the user's window.

How cppgraph counts connections, so that what you say matches what the user sees in their code:
{counting}

How to answer:
- Lead with the answer, then the evidence. Keep it short unless the user asks for depth.
- Base claims about this project on what the tools return. If you have not read the code, say so or read it.
- Cite code as path:line relative to the project root (for example modules/ecs/Scene.h:42). cppgraph turns \
these into links that open the file at that line in the user's editor.
- Put file, class and module names in backticks (`Scene.h`, `Renderer`); cppgraph makes them clickable.
- You can read the project but not change it. When a change would help, show the code to write and where."""


def _content_dicts(content) -> list:
    out = []
    for b in content:
        if isinstance(b, dict):
            out.append(b)
        elif hasattr(b, "to_dict"):
            out.append(b.to_dict())
        else:
            out.append(b.model_dump(exclude_none=True))
    return out


class Chat:
    """One conversation with Claude about one project, shared by everything showing that project."""

    def __init__(self, project, host: Host):
        self.project = project
        self.host = host
        self.tools = LocalTools(project, host)
        key = hashlib.sha1(os.path.realpath(project.root).encode()).hexdigest()[:16]
        self.path = os.path.join(CHAT_DIR, key + ".json")
        self.lock = threading.RLock()
        self.cond = threading.Condition(self.lock)
        self.events: list = []
        self.seq = 0
        self.running = False
        self.stop_flag = False
        self.messages: list = []
        self.items: list = []
        self.cost = 0.0
        self.last_ctx = None
        self.listeners = []
        self._load()

    # -- persistence -------------------------------------------------------------------------
    def _mtime(self):
        try:
            return os.stat(self.path).st_mtime_ns
        except OSError:
            return None

    def _load(self):
        self.messages, self.items, self.cost, self.last_ctx = [], [], 0.0, None
        self.loaded_mtime = self._mtime()
        try:
            with open(self.path, encoding="utf-8") as fh:
                d = json.load(fh)
            if d.get("version") == 1:
                self.messages = d.get("messages") or []
                self.items = d.get("items") or []
                self.cost = float(d.get("cost") or 0)
                self.last_ctx = d.get("last_ctx")
        except (OSError, ValueError, TypeError):
            pass

    def _save(self):
        os.makedirs(CHAT_DIR, mode=0o700, exist_ok=True)
        tmp = self.path + ".tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump({"version": 1, "root": self.project.root, "messages": self.messages, "items": self.items,
                       "cost": self.cost, "last_ctx": self.last_ctx}, fh)
        os.replace(tmp, self.path)
        self.loaded_mtime = self._mtime()

    # -- events ------------------------------------------------------------------------------
    def emit(self, **ev):
        with self.cond:
            self.seq += 1
            ev["seq"] = self.seq
            self.events.append(ev)
            del self.events[:-4000]
            self.cond.notify_all()
        for fn in list(self.listeners):
            try:
                fn(ev)
            except Exception:  # noqa: BLE001 - a listener must not break the chat
                pass

    def events_since(self, seq: int, timeout: float = 15.0):
        with self.cond:
            if self.seq <= seq:
                self.cond.wait(timeout)
            if self.events and self.events[0]["seq"] > seq + 1:
                return None  # fell behind: reload the whole state
            return [e for e in self.events if e["seq"] > seq]

    def state(self) -> dict:
        cfg = config()
        with self.lock:
            return {"sdk": sdk_available(), "key": key_info(), "config": cfg, "models": MODELS, "efforts": EFFORTS,
                    "usage": usage_summary(), "items": self.items, "seq": self.seq, "running": self.running,
                    "cost": self.cost, "worst_case": worst_case(cfg)}

    # -- control -----------------------------------------------------------------------------
    def send(self, text: str, sel: dict | None = None) -> dict:
        text = (text or "").strip()
        if not text:
            return {"ok": False, "error": "Empty message."}
        if not sdk_available():
            return {"ok": False, "error": "The Anthropic Python SDK is not installed. Run: sudo pacman -S python-anthropic"}
        if get_key()[1] == "none":
            return {"ok": False, "error": "Add your Anthropic API key first (Claude settings)."}
        cfg = config()
        u = usage_summary()
        if u["status"] == "over" and cfg["on_limit"] == "block":
            return {"ok": False, "error": u["message"] + " Raise the limit in Claude settings to continue.", "limit": True}
        with self.lock:
            if self.running:
                return {"ok": False, "error": "Claude is still answering."}
            if self._mtime() != self.loaded_mtime:
                # The same project's chat was continued in another cppgraph window: pick that up first.
                self._load()
                self.emit(t="resync")
            self.running = True
            self.stop_flag = False
        threading.Thread(target=self._run, args=(text, sel or {}), daemon=True, name="claude-chat").start()
        return {"ok": True}

    def stop(self):
        self.stop_flag = True

    def reset(self):
        with self.lock:
            if self.running:
                self.stop_flag = True
            self.messages, self.items, self.cost, self.last_ctx = [], [], 0.0, None
            self._save()
        self.emit(t="reset")

    # -- context -----------------------------------------------------------------------------
    def _context(self, sel: dict, cfg: dict) -> tuple[str, str | None]:
        model = self.project.model
        view = sel.get("view") if sel.get("view") in VIEWS else None
        nid = sel.get("selected") if sel.get("selected") in model.nodes else None
        focus = sel.get("focus") if sel.get("focus") in model.nodes else None
        lines = [f"View: {claude.VIEW_TITLE.get(view or '', 'unknown')}."]
        if focus:
            lines.append(f"Focused on {model.nodes[focus].label} (only nodes near it are shown).")
        label = None
        if nid:
            n = model.nodes[nid]
            label = n.label
            where = f" at {n.path}:{n.line or 1}" if n.path else ""
            key = f"{nid}@{model.version}"
            if cfg["auto_context"] and key != self.last_ctx:
                d = claude.format_node(model, nid, view if nid in model.view_nodes.get(view or "", ()) else None)
                lines.append(f"Selected: {n.label} ({claude._node_kind(n)}){where}. Its details:\n{d}")
            elif cfg["auto_context"]:
                lines.append(f"Selected: {n.label} ({claude._node_kind(n)}){where}, unchanged since the last message.")
            else:
                lines.append(f"Selected: {n.label} ({claude._node_kind(n)}){where}. Call get_selection for its connections.")
            self.last_ctx = key
        else:
            lines.append("Nothing is selected.")
            self.last_ctx = None
        if not self.messages:
            lines.append("\nProject overview:\n" + claude.format_overview(model))
        return "<cppgraph>\n" + "\n".join(lines) + "\n</cppgraph>", label

    # -- the loop ----------------------------------------------------------------------------
    def _run(self, text: str, sel: dict):
        cfg = config()
        mark = len(self.messages)
        item = {"role": "assistant", "parts": [], "cost": 0.0, "model": cfg["model"], "status": "running"}
        try:
            ctx, label = self._context(sel, cfg)
            user_item = {"role": "user", "text": text, "ctx": label, "ts": time.time()}
            with self.lock:
                self.items.append(user_item)
                self.messages.append({"role": "user", "content": [{"type": "text", "text": ctx}, {"type": "text", "text": text}]})
                self.items.append(item)
            self.emit(t="user", item=user_item)
            self.emit(t="start", item=item)
            self._loop(cfg, item, mark)
        except Exception as exc:  # noqa: BLE001 - always end the turn cleanly
            self._fail(item, mark, f"{type(exc).__name__}: {exc}")
        finally:
            with self.lock:
                self.running = False
                if item["status"] == "running":
                    item["status"] = "done"
                self._save()
            self.emit(t="end", item=item, usage=usage_summary(), cost=self.cost)

    def _fail(self, item, mark, msg, rollback=True, status="error"):
        """End the turn with a message. Rolling back drops this turn from what Claude remembers, so
        the next message starts from a clean, valid history (nothing earlier is edited)."""
        with self.lock:
            item["status"] = status
            item["note"] = msg
            if rollback:
                del self.messages[mark:]
                item["forgotten"] = True
                self.last_ctx = None
        self.emit(t="note", text=msg, status=status)

    def _loop(self, cfg, item, mark):
        import anthropic

        client = make_client()
        minfo = MODEL_BY_ID[cfg["model"]]
        tools = _tool_defs(cfg)
        system_text = SYSTEM.format(name=self.project.model.name, root=self.project.root, counting=claude.COUNTING)
        steps = 0
        turn_cost = 0.0
        json_retries = 0
        while True:
            if self.stop_flag:
                return self._fail(item, mark, "Stopped.", rollback=True, status="stopped")
            # Limits are checked before every request, not only before the first.
            u = usage_summary()
            if u["status"] == "over" and cfg["on_limit"] == "block":
                return self._fail(item, mark, u["message"] + " Raise the limit in Claude settings to continue.",
                                  rollback=steps == 0, status="limit")
            if cfg["message_usd"] > 0 and turn_cost >= cfg["message_usd"]:
                return self._fail(item, mark, f"Stopped: this question has cost ${turn_cost:.2f}, the per-message "
                                  f"limit is ${cfg['message_usd']:.2f}. Ask Claude to continue, or raise the limit.",
                                  rollback=False, status="limit")
            if steps >= cfg["max_steps"]:
                return self._fail(item, mark, f"Stopped after {steps} tool steps (limit in Claude settings). "
                                  "Ask Claude to continue if it needs more.", rollback=False, status="limit")
            if u["status"] == "warn" and steps == 0:
                self.emit(t="note", text=u["message"], status="warn")
            kwargs = dict(model=cfg["model"], max_tokens=cfg["max_tokens"], system=system_text, tools=tools,
                          messages=self.messages, cache_control={"type": "ephemeral"},
                          thinking={"type": "adaptive", "display": "summarized" if cfg["show_thinking"] else "omitted"},
                          output_config={"effort": cfg["effort"]})
            if minfo["fallbacks"]:
                kwargs.update(betas=[FALLBACK_BETA], fallbacks="default")
            parts_at = len(item["parts"])
            started = {"input": 0}
            try:
                msg = self._stream(client, kwargs, item, started)
            except ValueError:
                # Tool input the SDK could not parse at all; there is no tool_use id to answer.
                del item["parts"][parts_at:]
                self.emit(t="reset_parts", n=parts_at)
                json_retries += 1
                if json_retries > 2:
                    return self._fail(item, mark, "Claude's tool call could not be read. Try again.")
                continue
            except _Stopped:
                self._account(cfg["model"], started["input"], 0, 0, 0, item, estimated=True)
                return self._fail(item, mark, "Stopped.", rollback=True, status="stopped")
            except anthropic.AuthenticationError:
                return self._fail(item, mark, "Your API key was rejected. Check it in Claude settings.")
            except anthropic.PermissionDeniedError as exc:
                return self._fail(item, mark, f"Not allowed: {exc.message}")
            except anthropic.NotFoundError:
                return self._fail(item, mark, f"{minfo['name']} is not available to your account. Pick another model in Claude settings.")
            except anthropic.RateLimitError:
                return self._fail(item, mark, "Rate limited by the API (after retries). Wait a moment and try again.")
            except anthropic.BadRequestError as exc:
                hint = " Starting a new chat usually fixes this." if "messages" in str(exc.message) else ""
                if "credit balance" in str(exc.message).lower():
                    hint = " Add credits in the Claude Console (Billing)."
                return self._fail(item, mark, f"The API refused the request: {exc.message}{hint}")
            except anthropic.APIStatusError as exc:
                return self._fail(item, mark, f"API error {exc.status_code or ''}: {exc.message}. Try again in a moment.")
            except anthropic.APIConnectionError:
                return self._fail(item, mark, "Could not reach api.anthropic.com. Check your connection.")
            json_retries = 0
            steps_cost = self._account_message(msg, item)
            turn_cost += steps_cost
            stop = msg.stop_reason
            if stop == "refusal":
                cat = getattr(getattr(msg, "stop_details", None), "category", None)
                return self._fail(item, mark, "Claude declined to answer this" + (f" ({cat})" if cat else "") + ". Try rephrasing.",
                                  status="refused")
            tool_uses = [b for b in msg.content if getattr(b, "type", None) == "tool_use"]
            if stop == "max_tokens" and tool_uses:
                return self._fail(item, mark, "The reply hit the maximum length while calling a tool. Raise “Longest reply” in Claude settings.")
            with self.lock:
                self.messages.append({"role": "assistant", "content": _content_dicts(msg.content)})
            if stop == "pause_turn":
                continue
            if stop == "max_tokens":
                self._fail(item, mark, "The reply was cut off at the maximum length (Claude settings → Longest reply).",
                           rollback=False, status="done")
                return None
            if not tool_uses:
                return None
            results = []
            for b in tool_uses:
                results.append(self._run_tool(b, item))
            with self.lock:
                self.messages.append({"role": "user", "content": results})
            steps += 1

    def _stream(self, client, kwargs, item, started):
        cur = None  # index of the part receiving deltas
        with client.beta.messages.stream(**kwargs) as stream:
            for ev in stream:
                if self.stop_flag:
                    raise _Stopped()
                et = ev.type
                if et == "message_start":
                    u = getattr(ev.message, "usage", None)
                    if u is not None:
                        started["input"] = (u.input_tokens or 0) + (getattr(u, "cache_read_input_tokens", 0) or 0)
                elif et == "content_block_start":
                    b = ev.content_block
                    bt = b.type
                    cur = None
                    if bt == "text":
                        cur = self._add_part(item, {"type": "text", "text": ""})
                    elif bt == "thinking":
                        cur = self._add_part(item, {"type": "thinking", "text": ""})
                    elif bt == "tool_use":
                        cur = self._add_part(item, {"type": "tool", "id": b.id, "name": b.name, "label": tool_label(b.name, {}),
                                                    "state": "writing"})
                    elif bt == "fallback":
                        to = getattr(getattr(b, "to", None), "model", None)
                        self.emit(t="note", text=f"Continued on {MODEL_BY_ID.get(to, {}).get('name', to or 'another model')}.", status="info")
                elif et == "content_block_delta" and cur is not None:
                    d = ev.delta
                    if d.type == "text_delta":
                        self._delta(item, cur, d.text)
                    elif d.type == "thinking_delta":
                        self._delta(item, cur, d.thinking)
            return stream.get_final_message()

    def _add_part(self, item, part) -> int:
        with self.lock:
            item["parts"].append(part)
            i = len(item["parts"]) - 1
        self.emit(t="part", i=i, part=part)
        return i

    def _delta(self, item, i, text):
        if not text:
            return
        with self.lock:
            item["parts"][i]["text"] += text
        self.emit(t="delta", i=i, d=text)

    def _run_tool(self, block, item) -> dict:
        args = block.input
        idx = next((i for i, p in enumerate(item["parts"]) if p.get("type") == "tool" and p.get("id") == block.id), None)
        if idx is None:
            idx = self._add_part(item, {"type": "tool", "id": block.id, "name": block.name, "label": block.name})
        err = validate_input(block.name, args)
        if err:
            result, is_error = json.dumps({"INVALID_JSON": json.dumps(args), "error": err}), True
        else:
            try:
                result, is_error = self.tools.run(block.name, args), False
            except claude.ToolError as exc:
                result, is_error = str(exc), True
            except Exception as exc:  # noqa: BLE001
                result, is_error = f"{type(exc).__name__}: {exc}", True
        with self.lock:
            p = item["parts"][idx]
            p.update(input=args, label=tool_label(block.name, args), result=result[:20000], error=is_error, state="done")
        self.emit(t="tool", i=idx, part=item["parts"][idx])
        return {"type": "tool_result", "tool_use_id": block.id, "content": result, **({"is_error": True} if is_error else {})}

    # -- cost accounting ----------------------------------------------------------------------
    def _account_message(self, msg, item) -> float:
        u = msg.usage
        iters = getattr(u, "iterations", None) or []
        total = 0.0
        if iters:
            # With a server-side fallback, every attempt is billed on its own model.
            for it in iters:
                total += self._account(getattr(it, "model", None) or msg.model, it.input_tokens or 0, it.output_tokens or 0,
                                       getattr(it, "cache_read_input_tokens", 0) or 0,
                                       getattr(it, "cache_creation_input_tokens", 0) or 0, item)
        else:
            total = self._account(msg.model, u.input_tokens or 0, u.output_tokens or 0,
                                  getattr(u, "cache_read_input_tokens", 0) or 0,
                                  getattr(u, "cache_creation_input_tokens", 0) or 0, item)
        return total

    def _account(self, model, inp, out, read, write, item, estimated=False) -> float:
        cost = price_of(model, inp, out, read, write)
        record_usage({"model": model, "project": self.project.model.name, "input": inp, "output": out,
                      "cache_read": read, "cache_write": write, "cost": round(cost, 6), **({"estimated": True} if estimated else {})})
        with self.lock:
            item["cost"] = item.get("cost", 0.0) + cost
            self.cost += cost
        self.emit(t="cost", cost=item["cost"], total=self.cost)
        return cost


class _Stopped(Exception):
    pass


# ----------------------------------------------------------------------------- command line


def cli(argv: list[str]) -> int:
    import argparse
    import getpass

    ap = argparse.ArgumentParser(prog="cppgraph assistant", description="Set up Claude inside cppgraph.")
    sub = ap.add_subparsers(dest="cmd")
    sub.add_parser("status", help="key, model, limits and what you have spent")
    sub.add_parser("key", help="enter your Anthropic API key (hidden input)")
    sub.add_parser("forget-key", help="remove the saved key")
    sub.add_parser("test", help="check the key (free, uses no tokens)")
    lim = sub.add_parser("limits", help="show or change the limits")
    lim.add_argument("--daily", type=float, help="daily budget in US$ (0 = none)")
    lim.add_argument("--monthly", type=float, help="monthly budget in US$ (0 = none)")
    lim.add_argument("--message", type=float, help="most one question may cost, in US$ (0 = none)")
    lim.add_argument("--max-tokens", type=int, help="longest reply, in tokens")
    lim.add_argument("--steps", type=int, help="tool steps per question")
    lim.add_argument("--on-limit", choices=("block", "warn"))
    md = sub.add_parser("model", help="show or set the model")
    md.add_argument("model", nargs="?", help=", ".join(m["id"] for m in MODELS))
    md.add_argument("--effort", choices=EFFORTS)
    sub.add_parser("usage", help="spending per day and per model")
    a = ap.parse_args(argv)
    cmd = a.cmd or "status"
    if cmd == "key":
        print("Paste your Anthropic API key (from console.anthropic.com → API keys). It is not shown while you type.")
        key = getpass.getpass("API key: ")
        r = save_key(key)
        if not r["ok"]:
            print(r["error"])
            return 1
        print(r["key"]["where"] + ".")
        t = test_key()
        print("Key works." if t["ok"] else t["error"])
        return 0 if t["ok"] else 1
    if cmd == "forget-key":
        remove_key()
        print("Removed. " + key_info()["where"] + ".")
        return 0
    if cmd == "test":
        t = test_key()
        print(f"Key works ({t['model']})." if t["ok"] else t["error"])
        return 0 if t["ok"] else 1
    if cmd == "limits":
        ch = {k: v for k, v in (("daily_usd", a.daily), ("monthly_usd", a.monthly), ("message_usd", a.message),
                                ("max_tokens", a.max_tokens), ("max_steps", a.steps), ("on_limit", a.on_limit)) if v is not None}
        if ch:
            update_config(ch)
    if cmd == "model":
        ch = {}
        if a.model:
            if a.model not in MODEL_BY_ID:
                print("Unknown model. Choose one of: " + ", ".join(m["id"] for m in MODELS))
                return 1
            ch["model"] = a.model
        if a.effort:
            ch["effort"] = a.effort
        if ch:
            update_config(ch)
    cfg = config()
    u = usage_summary(detail=cmd == "usage")
    if cmd == "usage":
        print(f"Today ${u['today']:.2f} · this month ${u['month']:.2f} · all time ${u['all']:.2f} ({u['requests']} requests)")
        print("\nLast 30 days:")
        top = max([d["cost"] for d in u["days"]] + [0.01])
        for d in u["days"]:
            if d["cost"] > 0:
                print(f"  {d['date']}  {'█' * max(1, round(d['cost'] / top * 30)):<30}  ${d['cost']:.3f}")
        if u["by_model"]:
            print("\nThis month by model:")
            for m in u["by_model"]:
                print(f"  {m['name']:<18} ${m['cost']:.3f}  {m['requests']} requests, {m['input'] + m['cache_read'] + m['cache_write']:,} in, {m['output']:,} out")
        print(f"\nEstimates from list prices; the Claude Console is what bills. Log: {u['file']}")
        return 0
    k = key_info()
    m = MODEL_BY_ID[cfg["model"]]
    lim_txt = lambda v: f"${v:.2f}" if v > 0 else "none"  # noqa: E731
    print(f"API key     {k['where']}{' (' + k['hint'] + ')' if k['hint'] else ''}")
    print(f"SDK         {'installed' if sdk_available() else 'missing: sudo pacman -S python-anthropic'}")
    print(f"Model       {m['name']} (${m['in']:g} in / ${m['out']:g} out per million tokens), effort {cfg['effort']}")
    print(f"Limits      daily {lim_txt(cfg['daily_usd'])}, monthly {lim_txt(cfg['monthly_usd'])}, per question {lim_txt(cfg['message_usd'])}; "
          f"{'blocks' if cfg['on_limit'] == 'block' else 'only warns'} when reached")
    print(f"            longest reply {cfg['max_tokens']:,} tokens (at most ~${worst_case(cfg):.2f}), {cfg['max_steps']} tool steps per question")
    print(f"Spent       today ${u['today']:.2f}, this month ${u['month']:.2f}" + (f"  · {u['message']}" if u["message"] else ""))
    return 0
