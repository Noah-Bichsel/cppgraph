"""What each open cppgraph window is showing, so Claude (through `cppgraph mcp`) can see it.

Every app window and terminal version writes a small JSON file with its project, view and
selection. `cppgraph mcp` reads the most recent one, and can drop a command (select / focus a
node) into a window's inbox file, which the window picks up within a fraction of a second.
Files live in $XDG_RUNTIME_DIR (private to the user, cleared on logout).
"""

from __future__ import annotations

import json
import os
import threading
import time

_BASE = os.environ.get("XDG_RUNTIME_DIR") or os.path.join(
    os.environ.get("XDG_CACHE_HOME") or os.path.expanduser("~/.cache"), "cppgraph")
LIVE_DIR = os.path.join(_BASE, "cppgraph-live") if os.environ.get("XDG_RUNTIME_DIR") else os.path.join(_BASE, "live")
_counter = 0
_counter_lock = threading.Lock()


def _ensure_dir():
    os.makedirs(LIVE_DIR, mode=0o700, exist_ok=True)


def _write(path: str, data):
    _ensure_dir()
    tmp = f"{path}.{os.getpid()}.{threading.get_ident()}.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(data, fh)
    os.replace(tmp, path)


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


class LiveSession:
    """One window (app window or terminal version) showing one project."""

    def __init__(self, root: str, kind: str, name: str = ""):
        global _counter
        with _counter_lock:
            _counter += 1
            n = _counter
        self.id = f"{os.getpid()}-{n}"
        self.path = os.path.join(LIVE_DIR, f"{self.id}.json")
        self.inbox = os.path.join(LIVE_DIR, f"{self.id}.inbox")
        self.data = {"id": self.id, "pid": os.getpid(), "kind": kind, "root": os.path.realpath(root),
                     "name": name or os.path.basename(root), "view": None, "selected": None, "focus": None,
                     "started": time.time(), "updated": time.time()}
        self._last = None
        self._lock = threading.Lock()
        self.closed = False
        try:
            _write(self.path, self.data)
        except OSError:
            pass

    def update(self, **state):
        """Record what the user is looking at (only writes when something changed)."""
        with self._lock:
            if self.closed:
                return
            key = tuple(sorted((k, json.dumps(v, sort_keys=True)) for k, v in state.items()))
            if key == self._last:
                return
            self._last = key
            self.data.update(state)
            self.data["updated"] = time.time()
            try:
                _write(self.path, self.data)
            except OSError:
                pass

    def take_commands(self) -> list:
        """Commands Claude sent to this window since the last call."""
        try:
            os.replace(self.inbox, self.inbox + ".taking")
        except FileNotFoundError:
            return []
        except OSError:
            return []
        out = []
        try:
            with open(self.inbox + ".taking", encoding="utf-8") as fh:
                for line in fh:
                    line = line.strip()
                    if line:
                        try:
                            out.append(json.loads(line))
                        except ValueError:
                            pass
        finally:
            try:
                os.unlink(self.inbox + ".taking")
            except OSError:
                pass
        return out

    def close(self):
        with self._lock:
            self.closed = True
            for p in (self.path, self.inbox):
                try:
                    os.unlink(p)
                except OSError:
                    pass


def sessions() -> list[dict]:
    """Open windows, most recently used first. Files of windows that are gone are removed."""
    out = []
    try:
        names = os.listdir(LIVE_DIR)
    except OSError:
        return out
    for name in names:
        if not name.endswith(".json"):
            continue
        path = os.path.join(LIVE_DIR, name)
        try:
            with open(path, encoding="utf-8") as fh:
                d = json.load(fh)
        except (OSError, ValueError):
            continue
        if not _alive(int(d.get("pid", 0))):
            for p in (path, path[:-5] + ".inbox"):
                try:
                    os.unlink(p)
                except OSError:
                    pass
            continue
        out.append(d)
    out.sort(key=lambda d: d.get("updated", 0), reverse=True)
    return out


def send_command(session_id: str, command: dict) -> bool:
    if not any(s["id"] == session_id for s in sessions()):
        return False
    _ensure_dir()
    with open(os.path.join(LIVE_DIR, f"{session_id}.inbox"), "a", encoding="utf-8") as fh:
        fh.write(json.dumps(command) + "\n")
    return True
