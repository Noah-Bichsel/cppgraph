"""Project scanning, include resolution, CMake awareness and the resolved model.

The :class:`Project` owns a cache of parsed files keyed by (mtime, size), so a
refresh only re-parses what changed. Every refresh produces a new immutable
:class:`Model` that the views, the web server and the terminal UI read.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import threading
import time
from collections import defaultdict, deque
from dataclasses import dataclass, field

from .parser import FileInfo, parse_file

HEADER_EXT = frozenset({".h", ".hh", ".hpp", ".hxx", ".h++", ".inl", ".ipp", ".tpp", ".tcc", ".ixx"})
SOURCE_EXT = frozenset({".c", ".cc", ".cpp", ".cxx", ".c++", ".cppm", ".m", ".mm", ".cu"})
CODE_EXT = HEADER_EXT | SOURCE_EXT

SKIP_DIRS = frozenset(
    {"build", "builds", "out", "bin", "obj", "_deps", "CMakeFiles", "node_modules", "__pycache__",
     "vcpkg_installed", "Binaries", "Intermediate", "DerivedDataCache", "Saved", "target"}
)
VENDOR_DIRS = frozenset(
    {"third_party", "thirdparty", "3rdparty", "third-party", "thrid_party", "external", "extern",
     "vendor", "vendored", "deps", "dependencies", "submodules"}
)

STD_HEADERS = frozenset(
    """
    algorithm any array atomic barrier bit bitset charconv chrono codecvt compare complex concepts
    condition_variable coroutine deque exception execution expected filesystem flat_map flat_set
    format forward_list fstream functional future generator initializer_list iomanip ios iosfwd
    iostream istream iterator latch limits list locale map mdspan memory memory_resource mutex new
    numbers numeric optional ostream print queue random ranges ratio regex scoped_allocator
    semaphore set shared_mutex source_location span spanstream sstream stack stacktrace
    stdexcept stdfloat stop_token streambuf string string_view strstream syncstream system_error
    text_encoding thread tuple type_traits typeindex typeinfo unordered_map unordered_set utility
    valarray variant vector version cassert cctype cerrno cfenv cfloat cinttypes ciso646 climits
    clocale cmath csetjmp csignal cstdarg cstddef cstdint cstdio cstdlib cstring ctime cuchar
    cwchar cwctype ccomplex cstdalign cstdbool ctgmath
    assert.h ctype.h errno.h fenv.h float.h inttypes.h iso646.h limits.h locale.h math.h setjmp.h
    signal.h stdalign.h stdarg.h stdatomic.h stdbool.h stddef.h stdint.h stdio.h stdlib.h
    stdnoreturn.h string.h tgmath.h threads.h time.h uchar.h wchar.h wctype.h
    """.split()
)
SYSTEM_HEADERS = frozenset(
    """
    unistd.h fcntl.h dlfcn.h pthread.h dirent.h termios.h poll.h signal.h sched.h semaphore.h
    windows.h Windows.h winsock2.h ws2tcpip.h tchar.h shlobj.h io.h direct.h conio.h intrin.h
    immintrin.h xmmintrin.h emmintrin.h malloc.h alloca.h execinfo.h cxxabi.h
    """.split()
)
SYSTEM_PREFIXES = frozenset({"sys", "bits", "linux", "asm", "netinet", "arpa", "net", "mach", "CoreFoundation"})


def lib_name_for(spec: str) -> str:
    s = spec.replace("\\", "/").lstrip("./")
    if "/" in s:
        first = s.split("/", 1)[0]
        if first in SYSTEM_PREFIXES:
            return "system"
        return first
    if s in STD_HEADERS:
        return "std"
    if s in SYSTEM_HEADERS:
        return "system"
    stem = s.rsplit(".", 1)[0] if "." in s else s
    return stem


def link_lib_key(name: str) -> str:
    """Normalise a CMake link name (EnTT::EnTT, glm::glm, glfw) to a library key."""
    base = name.split("::", 1)[0]
    return base.lower()


# ---------------------------------------------------------------------------
# Resolved model
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class Node:
    id: str
    label: str
    kind: str  # header source lib missing module class struct union enum interface external
    group: str  # module name, used for colour
    sub: str = ""  # secondary text: path, namespace, ...
    path: str | None = None
    line: int | None = None
    flags: set = field(default_factory=set)
    metrics: dict = field(default_factory=dict)


@dataclass(slots=True)
class Edge:
    source: str
    target: str
    kind: str
    label: str = ""
    weight: int = 1
    refs: list = field(default_factory=list)  # [(path, line, note)]
    flags: set = field(default_factory=set)


@dataclass(slots=True)
class Insight:
    kind: str  # cycle, redundant-fwd, unused-include, missing-include, case-mismatch, no-guard, missing-link, unused-link, borrowed-file, heavy-header
    severity: str  # error | warning | info
    title: str
    detail: str
    nodes: list  # node ids (view-agnostic ids, f:/t:/m:)
    view: str  # which view the nodes live in
    refs: list = field(default_factory=list)  # [(path, line)]


@dataclass
class Model:
    root: str
    name: str
    version: int
    created: float
    nodes: dict  # id -> Node for every view
    edges: dict  # view -> list[Edge]
    view_nodes: dict  # view -> list[node id]
    insights: list
    changed: set  # node ids touched by the last refresh
    changed_files: list
    stats: dict
    has_compile_db: bool
    build_dir: str | None
    file_types: dict  # file id -> [type ids]
    type_file: dict  # type id -> file id


# ---------------------------------------------------------------------------
# CMake
# ---------------------------------------------------------------------------

_CMAKE_CMD_RE = re.compile(r"([A-Za-z_][A-Za-z0-9_]*)\s*\(((?:[^()]|\((?:[^()]|\([^()]*\))*\))*)\)", re.S)
_CMAKE_COMMENT_RE = re.compile(r"#\[(=*)\[.*?\]\1\]|#[^\n]*", re.S)
_TARGET_KEYWORDS = frozenset(
    {"STATIC", "SHARED", "MODULE", "INTERFACE", "OBJECT", "UNKNOWN", "IMPORTED", "GLOBAL", "WIN32",
     "MACOSX_BUNDLE", "EXCLUDE_FROM_ALL", "PUBLIC", "PRIVATE", "FILE_SET", "HEADERS", "BASE_DIRS",
     "FILES", "TYPE", "CXX_MODULES"}
)
_LINK_SKIP = frozenset({"debug", "optimized", "general", "LINK_PUBLIC", "LINK_PRIVATE", "LINK_INTERFACE_LIBRARIES"})


@dataclass
class CMakeTarget:
    name: str
    kind: str  # library | executable
    dir: str  # relative dir of the CMakeLists.txt
    sources: list = field(default_factory=list)  # relative paths
    links: list = field(default_factory=list)  # (name, visibility)
    line: int = 0
    cmake_file: str = ""


def _cmake_args(text: str) -> list[str]:
    try:
        return shlex.split(text, comments=False, posix=True)
    except ValueError:
        return text.split()


def parse_cmake(root: str, cmake_files: list[str]):
    targets: dict[str, CMakeTarget] = {}
    aliases: dict[str, str] = {}
    for rel in cmake_files:
        absf = os.path.join(root, rel)
        try:
            with open(absf, "r", encoding="utf-8", errors="replace") as fh:
                raw = fh.read()
        except OSError:
            continue
        text = _CMAKE_COMMENT_RE.sub(lambda m: "\n" * m.group(0).count("\n"), raw)
        cdir = os.path.dirname(rel)
        variables: dict[str, list[str]] = {}

        def expand(arg: str) -> list[str]:
            m = re.fullmatch(r"\$\{(\w+)\}", arg)
            if m and m.group(1) in variables:
                return variables[m.group(1)]
            arg = (
                arg.replace("${CMAKE_CURRENT_SOURCE_DIR}", os.path.join(root, cdir))
                .replace("${CMAKE_CURRENT_LIST_DIR}", os.path.join(root, cdir))
                .replace("${PROJECT_SOURCE_DIR}", root)
                .replace("${CMAKE_SOURCE_DIR}", root)
            )
            if "${" in arg or "$<" in arg:
                return []
            return [arg]

        for m in _CMAKE_CMD_RE.finditer(text):
            cmd = m.group(1).lower()
            line = text.count("\n", 0, m.start()) + 1
            if cmd not in ("set", "list", "add_library", "add_executable", "target_sources", "target_link_libraries", "qt_add_executable", "qt_add_library"):
                continue
            args = _cmake_args(m.group(2))
            if not args:
                continue
            if cmd == "set":
                variables[args[0]] = [x for a in args[1:] if a not in ("CACHE", "PARENT_SCOPE") for x in expand(a)]
                continue
            if cmd == "list":
                if len(args) >= 3 and args[0].upper() == "APPEND":
                    variables.setdefault(args[1], []).extend(x for a in args[2:] for x in expand(a))
                continue
            if cmd in ("add_library", "add_executable", "qt_add_executable", "qt_add_library"):
                name = args[0]
                if "ALIAS" in args[1:3]:
                    idx = args.index("ALIAS")
                    if idx + 1 < len(args):
                        aliases[name] = args[idx + 1]
                    continue
                if "IMPORTED" in args[1:4]:
                    continue
                t = targets.get(name) or CMakeTarget(
                    name, "executable" if "executable" in cmd else "library", cdir, line=line, cmake_file=rel
                )
                targets[name] = t
                for a in args[1:]:
                    if a in _TARGET_KEYWORDS:
                        continue
                    for x in expand(a):
                        t.sources.append(_norm_rel(root, cdir, x))
            elif cmd == "target_sources":
                t = targets.get(args[0])
                if t is None:
                    continue
                for a in args[1:]:
                    if a in _TARGET_KEYWORDS:
                        continue
                    for x in expand(a):
                        t.sources.append(_norm_rel(root, cdir, x))
            elif cmd == "target_link_libraries":
                name = args[0]
                vis = "PUBLIC"
                lst = []
                for a in args[1:]:
                    if a in ("PUBLIC", "PRIVATE", "INTERFACE"):
                        vis = a
                        continue
                    if a in _LINK_SKIP or a.startswith("-") or "$<" in a or "${" in a:
                        continue
                    lst.append((a, vis))
                pending = targets.get(name)
                if pending is None:
                    # target_link_libraries before add_* in another file: keep for later
                    pending = targets.setdefault(name, CMakeTarget(name, "library", cdir, line=line, cmake_file=rel))
                    pending.kind = "?"
                pending.links.extend(lst)
    # Drop placeholder targets that never got defined.
    for name in [n for n, t in targets.items() if t.kind == "?"]:
        del targets[name]
    return targets, aliases


def _norm_rel(root: str, cdir: str, p: str) -> str:
    if os.path.isabs(p):
        ap = os.path.normpath(p)
    else:
        ap = os.path.normpath(os.path.join(root, cdir, p))
    try:
        return os.path.relpath(ap, root).replace(os.sep, "/")
    except ValueError:  # Windows: on another drive
        return ap.replace(os.sep, "/")


def path_key(p: str) -> str:
    """A path as a dictionary key: normalised, and case-folded where the file system ignores case (Windows)."""
    return os.path.normcase(os.path.normpath(p))


def _inside(path: str, root: str) -> bool:
    return os.path.normcase(path).startswith(os.path.normcase(root.rstrip(os.sep)) + os.sep)


def _split_windows(cmd: str) -> list[str]:
    """Split a command line the way Windows programs do: quotes group, backslashes stay as they are."""
    out, cur, quoted, has = [], [], False, False
    i, n = 0, len(cmd)
    while i < n:
        c = cmd[i]
        if c == "\\":
            j = i
            while j < n and cmd[j] == "\\":
                j += 1
            if j < n and cmd[j] == '"':  # backslashes before a quote: halve them, odd count escapes it
                cur.append("\\" * ((j - i) // 2))
                if (j - i) % 2:
                    cur.append('"')
                    i = j + 1
                else:
                    i = j
                has = True
                continue
            cur.append(cmd[i:j])
            i = j
            continue
        if c == '"':
            quoted = not quoted
            has = True
        elif c in " \t" and not quoted:
            if cur or has:
                out.append("".join(cur))
            cur, has = [], False
        else:
            cur.append(c)
        i += 1
    if cur or has:
        out.append("".join(cur))
    return out


def split_command(cmd: str) -> list[str]:
    """Split a compile command from compile_commands.json. Windows commands keep their backslashes."""
    if os.name == "nt" or re.match(r'\s*"?[A-Za-z]:\\', cmd) or re.search(r"(^|[\\/\s])cl(\.exe)?\s", cmd):
        return _split_windows(cmd)
    try:
        return shlex.split(cmd)
    except ValueError:
        return cmd.split()


# ---------------------------------------------------------------------------
# Compile database
# ---------------------------------------------------------------------------


def find_compile_db(root: str, build_dir: str | None) -> str | None:
    cands = []
    if build_dir:
        bd = build_dir if os.path.isabs(build_dir) else os.path.join(root, build_dir)
        cands.append(os.path.join(bd, "compile_commands.json"))
    else:
        cands.append(os.path.join(root, "compile_commands.json"))
        try:
            for entry in os.scandir(root):
                if entry.is_dir() and (entry.name.startswith(("build", "cmake-build", "out", "_build")) or entry.name == "Build"):
                    cands.append(os.path.join(entry.path, "compile_commands.json"))
                    if entry.name == "out":
                        for sub in ("build",):
                            p = os.path.join(entry.path, sub)
                            if os.path.isdir(p):
                                for e2 in os.scandir(p):
                                    cands.append(os.path.join(e2.path, "compile_commands.json"))
        except OSError:
            pass
    existing = [c for c in cands if os.path.isfile(c)]
    if not existing:
        return None
    return max(existing, key=lambda p: os.path.getmtime(p))


def _flags_include_dirs(args: list[str], directory: str) -> list[str]:
    dirs = []
    i = 0
    n = len(args)
    while i < n:
        a = args[i]
        val = None
        for flag in ("-I", "-isystem", "-iquote", "-idirafter", "/I", "-external:I", "/external:I", "-imsvc", "/imsvc"):
            if a == flag and i + 1 < n:
                val = args[i + 1]
                i += 1
                break
            if a.startswith(flag) and len(a) > len(flag) and flag != "-idirafter":
                val = a[len(flag):]
                break
        if val is not None:
            if not os.path.isabs(val):
                val = os.path.join(directory, val)
            dirs.append(os.path.normpath(val))
        i += 1
    return dirs


# ---------------------------------------------------------------------------
# Project
# ---------------------------------------------------------------------------


class Project:
    def __init__(self, root: str, build_dir: str | None = None, exclude: list[str] | None = None,
                 include_vendor: bool = False):
        self.root = os.path.realpath(root)
        self.name = os.path.basename(self.root.rstrip(os.sep)) or self.root
        self.build_dir_opt = build_dir
        self.exclude = [e.strip("/") for e in (exclude or [])]
        self.include_vendor = include_vendor
        self.lock = threading.RLock()
        self.cond = threading.Condition(self.lock)
        self.cache: dict[str, tuple[int, int, FileInfo]] = {}
        self.files: dict[str, tuple[int, int]] = {}  # rel -> (mtime_ns, size)
        self.vendor_files: dict[str, str] = {}  # rel -> vendor lib name
        self.cmake_files: dict[str, int] = {}
        self.compile_db: str | None = None
        self.compile_db_mtime = 0
        self.tu_dirs: dict[str, list[str]] = {}
        self.all_dirs: list[str] = []
        self.tus: set[str] = set()
        self.model: Model | None = None
        self.version = 0
        self.last_error: str | None = None

    # -- discovery ------------------------------------------------------------
    def _walk(self):
        files: dict[str, tuple[int, int]] = {}
        vendor: dict[str, str] = {}
        cmake: dict[str, int] = {}
        root = self.root
        for dirpath, dirnames, filenames in os.walk(root):
            rel_dir = os.path.relpath(dirpath, root)
            rel_dir = "" if rel_dir == "." else rel_dir.replace(os.sep, "/")
            in_vendor = None
            parts = rel_dir.split("/") if rel_dir else []
            for idx, p in enumerate(parts):
                if p in VENDOR_DIRS:
                    in_vendor = parts[idx + 1] if idx + 1 < len(parts) else p
                    break
            keep = []
            for d in dirnames:
                if d.startswith(".") or d in SKIP_DIRS or d.startswith("cmake-build") or d.startswith("build-"):
                    continue
                rd = f"{rel_dir}/{d}" if rel_dir else d
                if any(rd == e or rd.startswith(e + "/") for e in self.exclude):
                    continue
                keep.append(d)
            dirnames[:] = keep
            for fn in filenames:
                rel = f"{rel_dir}/{fn}" if rel_dir else fn
                if fn == "CMakeLists.txt" and in_vendor is None:
                    try:
                        cmake[rel] = os.stat(os.path.join(dirpath, fn)).st_mtime_ns
                    except OSError:
                        pass
                    continue
                ext = os.path.splitext(fn)[1].lower()
                if ext not in CODE_EXT:
                    continue
                if in_vendor is not None and not self.include_vendor:
                    vendor[rel] = in_vendor if in_vendor not in VENDOR_DIRS else os.path.splitext(fn)[0]
                    continue
                try:
                    st = os.stat(os.path.join(dirpath, fn))
                except OSError:
                    continue
                files[rel] = (st.st_mtime_ns, st.st_size)
        return files, vendor, cmake

    def _load_compile_db(self):
        path = find_compile_db(self.root, self.build_dir_opt)
        self.compile_db = path
        self.tu_dirs = {}
        self.all_dirs = []
        self.tus = set()
        if not path:
            self.compile_db_mtime = 0
            return
        try:
            self.compile_db_mtime = os.stat(path).st_mtime_ns
            with open(path, "r", encoding="utf-8") as fh:
                db = json.load(fh)
        except (OSError, ValueError):
            return
        seen = {}
        for entry in db:
            directory = entry.get("directory", "")
            f = entry.get("file", "")
            if not os.path.isabs(f):
                f = os.path.join(directory, f)
            f = os.path.realpath(f)
            if not _inside(f, self.root):
                continue
            rel = os.path.relpath(f, self.root).replace(os.sep, "/")
            if "arguments" in entry:
                args = entry["arguments"]
            else:
                args = split_command(entry.get("command", ""))
            dirs = _flags_include_dirs(args, directory)
            self.tu_dirs[rel] = dirs
            self.tus.add(rel)
            for d in dirs:
                if d not in seen:
                    seen[d] = len(seen)
        self.all_dirs = sorted(seen, key=seen.get)

    # -- refresh --------------------------------------------------------------
    def refresh(self, force: bool = False) -> bool:
        """Rescan the tree. Returns True when the model changed."""
        files, vendor, cmake = self._walk()
        db_path = find_compile_db(self.root, self.build_dir_opt)
        db_mtime = 0
        if db_path:
            try:
                db_mtime = os.stat(db_path).st_mtime_ns
            except OSError:
                db_mtime = 0
        config_changed = (
            force
            or self.model is None
            or cmake != self.cmake_files
            or db_path != self.compile_db
            or db_mtime != self.compile_db_mtime
            or set(vendor) != set(self.vendor_files)
        )
        changed = [rel for rel, sig in files.items() if self.files.get(rel) != sig]
        removed = [rel for rel in self.files if rel not in files]
        if not changed and not removed and not config_changed:
            return False

        with self.lock:
            if config_changed:
                self._load_compile_db()
            for rel in removed:
                self.cache.pop(rel, None)
            for rel in changed:
                mtime, size = files[rel]
                info = parse_file(rel, os.path.join(self.root, rel))
                self.cache[rel] = (mtime, size, info)
            self.files = files
            self.vendor_files = vendor
            self.cmake_files = cmake
            first = self.model is None
            self.version += 1
            try:
                self.model = build_model(self, [] if first else changed + removed)
                self.last_error = None
            except Exception as exc:  # keep serving the old model on failure
                import traceback

                self.last_error = "".join(traceback.format_exception(exc))
                if self.model is None:
                    raise
            self.cond.notify_all()
        return True

    def wait_for_change(self, version: int, timeout: float) -> bool:
        with self.cond:
            if self.version != version:
                return True
            self.cond.wait(timeout)
            return self.version != version


class Watcher(threading.Thread):
    """Polls the tree and refreshes the project when anything changes.

    Polling keeps this dependency-free and works on every OS and file system
    (including network mounts, where inotify is unreliable). Stat calls are
    cheap: a few hundred files cost well under a millisecond each pass.
    """

    def __init__(self, project: Project, interval: float = 0.4):
        super().__init__(daemon=True, name="cppgraph-watcher")
        self.project = project
        self.interval = interval
        self.stop_event = threading.Event()

    def run(self):
        while not self.stop_event.wait(self.interval):
            try:
                self.project.refresh()
            except Exception as exc:  # pragma: no cover - keep watching
                self.project.last_error = str(exc)

    def stop(self):
        self.stop_event.set()


# ---------------------------------------------------------------------------
# Model building
# ---------------------------------------------------------------------------


class _Resolver:
    def __init__(self, project: Project):
        self.p = project
        self.root = project.root
        self.project_abs = {path_key(os.path.join(self.root, rel)): rel for rel in project.files}
        self.vendor_abs = {path_key(os.path.join(self.root, rel)): lib for rel, lib in project.vendor_files.items()}
        self.isfile_cache: dict[str, bool] = {}
        tail: dict[str, list[str]] = defaultdict(list)
        tail_lower: dict[str, list[str]] = defaultdict(list)
        for rel in list(project.files) + list(project.vendor_files):
            parts = rel.split("/")
            for k in range(1, min(len(parts), 4) + 1):
                key = "/".join(parts[-k:])
                tail[key].append(rel)
                tail_lower[key.lower()].append(rel)
        self.tail = tail
        self.tail_lower = tail_lower
        self.module_dirs: dict[str, list[str]] = {}
        if not project.all_dirs:
            self.fallback_dirs = self._guess_dirs()
        else:
            self.fallback_dirs = []

    def _guess_dirs(self):
        dirs = {self.root}
        for rel in self.p.files:
            parts = rel.split("/")
            for idx, part in enumerate(parts[:-1]):
                if part in ("include", "inc", "src", "source", "Source", "Public", "Private"):
                    dirs.add(os.path.join(self.root, *parts[: idx + 1]))
        for rel in self.p.vendor_files:
            dirs.add(os.path.join(self.root, os.path.dirname(rel)))
        return sorted(dirs)

    def isfile(self, p):
        r = self.isfile_cache.get(p)
        if r is None:
            r = os.path.isfile(p)
            self.isfile_cache[p] = r
        return r

    def dirs_for(self, rel: str, module_of: dict, module_tus: dict):
        d = self.p.tu_dirs.get(rel)
        if d is not None:
            return d + self.p.all_dirs + self.fallback_dirs
        mod = module_of.get(rel)
        cached = self.module_dirs.get(mod)
        if cached is None:
            seen = {}
            for tu in module_tus.get(mod, ()):
                for x in self.p.tu_dirs.get(tu, ()):
                    seen.setdefault(x, None)
            cached = list(seen)
            self.module_dirs[mod] = cached
        return cached + self.p.all_dirs + self.fallback_dirs

    def resolve(self, spec: str, angled: bool, rel: str, module_of, module_tus):
        """-> (kind, value, flags) where kind is file | lib | missing."""
        spec_n = spec.replace("\\", "/")
        cands = []
        if not angled:
            cands.append(os.path.dirname(os.path.join(self.root, rel)))
        cands.extend(self.dirs_for(rel, module_of, module_tus))
        seen = set()
        for d in cands:
            if d in seen:
                continue
            seen.add(d)
            p = os.path.normpath(os.path.join(d, spec_n))
            k = path_key(p)
            hit = self.project_abs.get(k)
            if hit is not None:
                return "file", hit, set()
            vend = self.vendor_abs.get(k)
            if vend is not None:
                return "lib", vend, set()
            if self.isfile(p):
                if _inside(p, self.root) and "/_deps/" not in p.replace(os.sep, "/"):
                    relp = os.path.relpath(p, self.root).replace(os.sep, "/")
                    return "lib", lib_name_for(relp) if "/" in spec_n else lib_name_for(spec_n), set()
                return "lib", lib_name_for(spec_n), set()
        # Fall back to matching the path tail against project files.
        tail = spec_n.lstrip("./")
        while tail.startswith("../"):
            tail = tail[3:]
        hits = self.tail.get(tail)
        if hits and len(hits) == 1:
            h = hits[0]
            if h in self.p.vendor_files:
                return "lib", self.p.vendor_files[h], {"guessed"}
            return "file", h, {"guessed"}
        hits = self.tail_lower.get(tail.lower())
        if hits and len(hits) == 1:
            h = hits[0]
            if h in self.p.vendor_files:
                return "lib", self.p.vendor_files[h], {"case-mismatch"}
            return "file", h, {"case-mismatch"}
        if angled or "/" in spec_n or spec_n in STD_HEADERS or spec_n in SYSTEM_HEADERS:
            return "lib", lib_name_for(spec_n), set()
        return "missing", spec_n, set()


def _assign_modules(project: Project, targets: dict, files: list[str]):
    """Map every file to a module name. Returns (module_of, module_info, borrowed).

    borrowed maps a file that a target lists from another target's folder (engine's add_library
    naming ../renderer/src/X.cpp) to the module whose folder it sits in."""
    module_of: dict[str, str] = {}
    info: dict[str, dict] = {}
    borrowed: dict[str, str] = {}
    # 1. Explicit target source lists. Prefer the target whose dir is deepest.
    owners: dict[str, CMakeTarget] = {}
    for t in targets.values():
        for s in t.sources:
            cur = owners.get(s)
            if cur is None or len(t.dir) > len(cur.dir):
                owners[s] = t
    target_dirs = sorted(((t.dir, t) for t in targets.values()), key=lambda x: -len(x[0]))
    def by_folder(rel):
        for d, cand in target_dirs:
            if d == "" or rel.startswith(d + "/"):
                # A root-level target only claims files it lists (handled above)
                if d == "" and len(targets) > 1:
                    continue
                return cand
        return None

    for rel in files:
        t = owners.get(rel)
        if t is None:
            t = by_folder(rel)
        else:
            home = by_folder(rel)
            if home is not None and home.name != t.name:
                borrowed[rel] = home.name
        if t is not None:
            module_of[rel] = t.name
            info.setdefault(t.name, {"dir": t.dir, "target": t, "kind": t.kind})
    # 2. Everything else: group by directory.
    rest = [rel for rel in files if rel not in module_of]
    if rest:
        tops = defaultdict(int)
        for rel in rest:
            tops[rel.split("/")[0] if "/" in rel else ""] += 1
        deep = len(tops) == 1 or (max(tops.values()) > 0.8 * len(rest) and len(rest) > 8)
        for rel in rest:
            parts = rel.split("/")
            if len(parts) == 1:
                key = "(root)"
                d = ""
            elif deep and len(parts) > 2:
                key = parts[1] if parts[0] in ("src", "source", "modules", "libs", "lib", "include", "packages", "components") else f"{parts[0]}/{parts[1]}"
                d = f"{parts[0]}/{parts[1]}"
            else:
                key = parts[0]
                d = parts[0]
            module_of[rel] = key
            info.setdefault(key, {"dir": d, "target": None, "kind": "folder"})
    return module_of, info, borrowed


def _tarjan(nodes, adj):
    index = 0
    stack = []
    on = set()
    idx = {}
    low = {}
    out = []
    for v0 in nodes:
        if v0 in idx:
            continue
        work = [(v0, iter(adj.get(v0, ())))]
        idx[v0] = low[v0] = index
        index += 1
        stack.append(v0)
        on.add(v0)
        while work:
            v, it = work[-1]
            advanced = False
            for w in it:
                if w not in idx:
                    idx[w] = low[w] = index
                    index += 1
                    stack.append(w)
                    on.add(w)
                    work.append((w, iter(adj.get(w, ()))))
                    advanced = True
                    break
                elif w in on:
                    low[v] = min(low[v], idx[w])
            if advanced:
                continue
            work.pop()
            if work:
                low[work[-1][0]] = min(low[work[-1][0]], low[v])
            if low[v] == idx[v]:
                comp = []
                while True:
                    w = stack.pop()
                    on.discard(w)
                    comp.append(w)
                    if w == v:
                        break
                if len(comp) > 1:
                    out.append(comp)
    return out


def _resolve_type(chain, ctx, usings, types, by_last):
    """Resolve a name chain from a scope. Returns the qualified tuple or None."""
    for k in range(len(ctx), -1, -1):
        cand = ctx[:k] + chain
        if cand in types:
            return cand
    for u in usings:
        cand = u + chain
        if cand in types:
            return cand
    lst = by_last.get(chain[-1])
    if not lst:
        return None
    n = len(chain)
    matches = [q for q in lst if q[-n:] == chain]
    if not matches:
        return None
    if len(matches) == 1:
        return matches[0]

    def common(q):
        c = 0
        for a, b in zip(q, ctx):
            if a != b:
                break
            c += 1
        return c

    return max(matches, key=common)


def _resolve_prefix(chain, ctx, usings, types, by_last):
    for L in range(len(chain), 0, -1):
        r = _resolve_type(chain[:L], ctx, usings, types, by_last)
        if r is not None:
            return r
    return None


def _usings_for(info: FileInfo, ctx: tuple):
    out = []
    for uctx, chain in info.using_ns:
        # A using-directive applies within the namespace it appears in.
        if ctx[: len(uctx)] == uctx:
            out.append(uctx + chain)
            out.append(chain)
    return out


def build_model(project: Project, changed_files: list[str]) -> Model:
    root = project.root
    infos: dict[str, FileInfo] = {rel: entry[2] for rel, entry in project.cache.items() if rel in project.files}
    files = sorted(infos)
    targets, aliases = parse_cmake(root, sorted(project.cmake_files))
    module_of, module_info, borrowed = _assign_modules(project, targets, files)
    module_tus = defaultdict(list)
    tus = project.tus or {rel for rel in files if os.path.splitext(rel)[1].lower() in SOURCE_EXT}
    tus = {t for t in tus if t in infos}
    for t in tus:
        module_tus[module_of.get(t)].append(t)

    resolver = _Resolver(project)
    nodes: dict[str, Node] = {}
    edges: dict[str, list[Edge]] = {"files": [], "types": [], "modules": []}
    view_nodes: dict[str, list[str]] = {"files": [], "types": [], "modules": []}
    insights: list[Insight] = []

    # ---- file nodes -----------------------------------------------------------
    for rel in files:
        info = infos[rel]
        ext = os.path.splitext(rel)[1].lower()
        kind = "header" if ext in HEADER_EXT else "source"
        n = Node(
            id=f"f:{rel}",
            label=os.path.basename(rel),
            kind=kind,
            group=module_of.get(rel, "(root)"),
            sub=os.path.dirname(rel),
            path=rel,
            line=1,
            metrics={"lines": info.lines, "classes": len([c for c in info.classes if c.name])},
        )
        if info.error:
            n.flags.add("error")
        nodes[n.id] = n
        view_nodes["files"].append(n.id)

    # ---- includes ---------------------------------------------------------------
    inc_adj: dict[str, list[str]] = defaultdict(list)  # rel -> [rel] project includes
    file_edge_map: dict[tuple, Edge] = {}
    lib_display: dict[str, str] = {}
    lib_users: dict[str, set] = defaultdict(set)

    def add_file_edge(src, dst, kind, label, ref, flags=()):
        key = (src, dst, kind)
        e = file_edge_map.get(key)
        if e is None:
            e = Edge(src, dst, kind, label)
            file_edge_map[key] = e
        else:
            e.weight += 1
            if label and label not in e.label.split(", "):
                e.label = f"{e.label}, {label}" if e.label else label
        e.refs.append(ref)
        e.flags.update(flags)
        return e

    for rel in files:
        info = infos[rel]
        src = f"f:{rel}"
        for inc in info.includes:
            kind, value, flags = resolver.resolve(inc.spec, inc.angled, rel, module_of, module_tus)
            fl = set(flags)
            if inc.conditional:
                fl.add("conditional")
            open_q, close_q = ("<", ">") if inc.angled else ('"', '"')
            ref = (rel, inc.line, f"#include {open_q}{inc.spec}{close_q}")
            if kind == "file":
                if value == rel:
                    continue
                inc_adj[rel].append(value)
                add_file_edge(src, f"f:{value}", "include", inc.spec, ref, fl)
                if "case-mismatch" in fl:
                    insights.append(Insight(
                        "case-mismatch", "error", f"Include path case does not match: {inc.spec}",
                        f"{rel}:{inc.line} includes '{inc.spec}' but the file is '{value}'. This only works on case-insensitive file systems (Windows/macOS) and breaks on Linux.",
                        [src, f"f:{value}"], "files", [(rel, inc.line)]))
            elif kind == "lib":
                key = value.lower()
                lib_display.setdefault(key, value)
                lib_users[key].add(rel)
                add_file_edge(src, f"l:{key}", "include-lib", inc.spec, ref, fl)
            else:
                mid = f"?:{value}"
                if mid not in nodes:
                    nodes[mid] = Node(mid, os.path.basename(value), "missing", "(missing)", sub=value, flags={"missing"})
                    view_nodes["files"].append(mid)
                add_file_edge(src, mid, "include", inc.spec, ref, fl | {"missing"})
                insights.append(Insight(
                    "missing-include", "error", f"Include not found: \"{inc.spec}\"",
                    f"{rel}:{inc.line} includes \"{inc.spec}\", which does not exist in the project or the include paths.",
                    [src], "files", [(rel, inc.line)]))

    for key, disp in lib_display.items():
        lid = f"l:{key}"
        nodes[lid] = Node(lid, disp, "lib", "(libraries)", sub="external library",
                          metrics={"users": len(lib_users[key])})
        view_nodes["files"].append(lid)

    # ---- types ------------------------------------------------------------------
    types: dict[tuple, tuple] = {}  # qual -> (rel, ClassDecl)
    for rel in files:
        for c in infos[rel].classes:
            if not c.name:
                continue
            if c.qual in types:
                prev_rel, prev = types[c.qual]
                # Prefer a header definition, then the earliest.
                if prev_rel.endswith(tuple(HEADER_EXT)) or not rel.endswith(tuple(HEADER_EXT)):
                    continue
            types[c.qual] = (rel, c)
    by_last: dict[str, list[tuple]] = defaultdict(list)
    for q in types:
        by_last[q[-1]].append(q)

    def tid(q):
        return "t:" + "::".join(q)

    file_types: dict[str, list[str]] = defaultdict(list)
    type_file: dict[str, str] = {}
    for q, (rel, c) in types.items():
        kind = c.kind
        if kind == "class" and c.is_abstract and c.field_count == 0:
            kind = "interface"
        ns = "::".join(q[:-1]) if c.outer is None else "::".join(c.outer[:-1]) if c.outer else ""
        label = c.name if c.outer is None else "::".join(q[len(c.outer) - 1 :])
        n = Node(
            id=tid(q),
            label=label,
            kind=kind,
            group=module_of.get(rel, "(root)"),
            sub=(ns + "  ·  " if ns else "") + os.path.basename(rel),
            path=rel,
            line=c.line,
            metrics={"fields": c.field_count, "methods": c.method_count},
        )
        if c.is_template:
            n.flags.add("template")
        if c.is_abstract:
            n.flags.add("abstract")
        if c.is_specialization:
            n.flags.add("specialization")
        if c.scoped_enum:
            n.flags.add("scoped")
        nodes[n.id] = n
        view_nodes["types"].append(n.id)
        file_types[f"f:{rel}"].append(n.id)
        type_file[n.id] = f"f:{rel}"

    type_edge_map: dict[tuple, Edge] = {}
    STRENGTH = {"inherits": 5, "owns": 4, "refers": 3, "friend": 2, "uses": 1}

    def add_type_edge(src, dst, kind, label, ref, flags=()):
        if src == dst:
            return
        key = (src, dst, kind)
        e = type_edge_map.get(key)
        if e is None:
            e = Edge(src, dst, kind, label)
            type_edge_map[key] = e
        else:
            e.weight += 1
            if label and label not in e.label.split(", "):
                e.label = f"{e.label}, {label}" if e.label else label
        if ref not in e.refs:
            e.refs.append(ref)
        e.flags.update(flags)

    ext_types: dict[str, Node] = {}
    for q, (rel, c) in types.items():
        info = infos[rel]
        src = tid(q)
        usings = _usings_for(info, c.ctx)
        scope = c.ctx[:-1]
        for b in c.bases:
            r = _resolve_type(b.chain, scope, usings, types, by_last)
            label = b.access + (" virtual" if b.virtual else "")
            if r is None:
                xid = "x:" + "::".join(b.chain)
                if xid not in ext_types:
                    ext_types[xid] = Node(xid, "::".join(b.chain), "external", "(external)", sub="external base class")
                add_type_edge(src, xid, "inherits", label, (rel, b.line, f"base {'::'.join(b.chain)}"),
                              {"virtual"} if b.virtual else ())
            else:
                add_type_edge(src, tid(r), "inherits", label, (rel, b.line, f"base {'::'.join(b.chain)}"),
                              {"virtual"} if b.virtual else ())
        for m in c.members:
            r = _resolve_prefix(m.chain, c.ctx, usings, types, by_last)
            if r is None or r == q:
                continue
            add_type_edge(src, tid(r), m.mode, m.name, (rel, m.line, f"member {m.name}"))
        for chain, line in c.friends:
            r = _resolve_type(chain, scope, usings, types, by_last)
            if r is not None:
                add_type_edge(src, tid(r), "friend", "", (rel, line, "friend"))
        for chain, line in c.uses.items():
            r = _resolve_prefix(chain, c.ctx, usings, types, by_last)
            if r is None or r == q or r[: len(q)] == q:
                continue
            add_type_edge(src, tid(r), "uses", "", (rel, line, "::".join(chain)))
        if c.outer is not None and c.outer in types:
            add_type_edge(tid(c.outer), src, "nested", "", (rel, c.line, "nested type"))

    # Out-of-line method definitions: their bodies count as uses of the class,
    # and the file implements the header that declares the class.
    implements: dict[tuple, list] = defaultdict(list)
    for rel in files:
        info = infos[rel]
        for md in info.methods:
            usings = _usings_for(info, md.ctx)
            r = _resolve_type(md.qualifier, md.ctx, usings, types, by_last)
            if r is None:
                continue
            owner_rel, owner = types[r]
            src = tid(r)
            for chain, line in md.uses.items():
                t = _resolve_prefix(chain, r, usings, types, by_last)
                if t is None or t == r or t[: len(r)] == r:
                    continue
                add_type_edge(src, tid(t), "uses", "", (rel, line, "::".join(chain)))
            if owner_rel != rel:
                implements[(rel, owner_rel)].append((rel, md.line, f"{'::'.join(md.qualifier)}::{md.name}"))

    # Keep only the strongest relationship per ordered pair (nested is separate).
    best: dict[tuple, Edge] = {}
    nested_edges = []
    for e in type_edge_map.values():
        if e.kind == "nested":
            nested_edges.append(e)
            continue
        key = (e.source, e.target)
        cur = best.get(key)
        if cur is None or STRENGTH[e.kind] > STRENGTH[cur.kind]:
            if cur is not None:
                e.refs.extend(r for r in cur.refs if r not in e.refs)
            best[key] = e
        else:
            cur.refs.extend(r for r in e.refs if r not in cur.refs)
    nested_pairs = {(e.source, e.target) for e in nested_edges}
    type_edges = [e for k, e in best.items() if not (e.kind == "uses" and (k in nested_pairs or (k[1], k[0]) in nested_pairs))]
    type_edges.extend(nested_edges)
    for xid, n in ext_types.items():
        nodes[xid] = n
        view_nodes["types"].append(xid)

    # ---- forward declarations & implements -----------------------------------
    trans_cache: dict[str, set] = {}

    def transitive(rel):
        s = trans_cache.get(rel)
        if s is not None:
            return s
        seen = set()
        dq = deque(inc_adj.get(rel, ()))
        while dq:
            x = dq.popleft()
            if x in seen:
                continue
            seen.add(x)
            dq.extend(inc_adj.get(x, ()))
        trans_cache[rel] = seen
        return seen

    fwd_map: dict[str, dict] = defaultdict(dict)  # rel -> {type qual: line}
    for rel in files:
        info = infos[rel]
        direct = set(inc_adj.get(rel, ()))
        for fd in info.fwds:
            usings = _usings_for(info, fd.ctx)
            r = _resolve_type(fd.chain, fd.ctx, usings, types, by_last)
            name = "::".join(fd.chain)
            if r is None:
                continue
            def_rel = types[r][0]
            fwd_map[rel][r] = fd.line
            if def_rel == rel:
                continue
            add_file_edge(f"f:{rel}", f"f:{def_rel}", "forward", name, (rel, fd.line, f"{fd.kind} {name};"))
            if def_rel in direct:
                insights.append(Insight(
                    "redundant-fwd", "warning", f"Redundant forward declaration of {name}",
                    f"{os.path.basename(rel)} forward-declares {name} (line {fd.line}) but also includes {os.path.basename(def_rel)}, which defines it. Drop one of them: keep the forward declaration and move the #include to the .cpp to cut compile times.",
                    [f"f:{rel}", f"f:{def_rel}"], "files", [(rel, fd.line)]))

    for (rel, hdr), refs in implements.items():
        key = (f"f:{rel}", f"f:{hdr}", "include")
        inc_e = file_edge_map.pop(key, None)
        e = Edge(f"f:{rel}", f"f:{hdr}", "implements", ", ".join(sorted({r[2].split('::')[-2] if r[2].count('::') else r[2] for r in refs})))
        e.refs = (inc_e.refs if inc_e else []) + refs[:12]
        e.weight = len(refs)
        if inc_e:
            e.flags.update(inc_e.flags)
            e.flags.add("included")
        file_edge_map[(e.source, e.target, "implements")] = e

    # Types reached only through a forward declaration get a 'fwd' flag.
    for e in type_edges:
        if e.kind not in ("refers", "uses", "owns"):
            continue
        s_rel = type_file.get(e.source, "f:")[2:]
        t_rel = type_file.get(e.target, "f:")[2:]
        if not s_rel or not t_rel or s_rel == t_rel:
            continue
        tq = tuple(e.target[2:].split("::"))
        if tq in fwd_map.get(s_rel, {}) and t_rel not in transitive(s_rel):
            e.flags.add("via-fwd")

    edges["files"] = list(file_edge_map.values())
    edges["types"] = type_edges
    rev: dict[str, list[str]] = defaultdict(list)
    for a, lst in inc_adj.items():
        for b in lst:
            rev[b].append(a)

    # ---- metrics: rebuild impact ------------------------------------------------
    for rel in files:
        n = nodes[f"f:{rel}"]
        n.metrics["includes"] = len(set(inc_adj.get(rel, ())))
        n.metrics["included_by"] = len(set(rev.get(rel, ())))
        if rel in tus:
            n.metrics["pulls_in"] = len(transitive(rel))
    impact: dict[str, int] = {}
    for rel in files:
        seen = set()
        dq = deque([rel])
        while dq:
            x = dq.popleft()
            if x in seen:
                continue
            seen.add(x)
            dq.extend(rev.get(x, ()))
        affected = len([x for x in seen if x in tus])
        impact[rel] = affected
        nodes[f"f:{rel}"].metrics["impact"] = affected

    # ---- cycles -------------------------------------------------------------------
    for comp in _tarjan(files, inc_adj):
        comp_set = set(comp)
        for rel in comp:
            nodes[f"f:{rel}"].flags.add("cycle")
        for e in edges["files"]:
            if e.kind in ("include", "implements") and e.source[2:] in comp_set and e.target[2:] in comp_set:
                e.flags.add("cycle")
        names = ", ".join(sorted(os.path.basename(r) for r in comp))
        insights.append(Insight(
            "cycle", "error", f"Include cycle between {len(comp)} files",
            f"{names} include each other in a loop. #pragma once hides it, but it means none of them can be understood on its own and the order of includes starts to matter. Break it with a forward declaration.",
            [f"f:{r}" for r in sorted(comp)], "files"))

    # ---- possibly unused includes ---------------------------------------------
    names_of: dict[str, set] = {}
    for rel in files:
        info = infos[rel]
        s = set(info.declared)
        for c in info.classes:
            if c.name and c.outer is None:
                s.add(c.name.split("<")[0])
        names_of[rel] = s
    for rel in files:
        info = infos[rel]
        stem = os.path.splitext(os.path.basename(rel))[0]
        for tgt in set(inc_adj.get(rel, ())):
            if os.path.splitext(os.path.basename(tgt))[0] == stem:
                continue
            provided = set(names_of.get(tgt, ()))
            if not provided:
                continue
            for x in transitive(tgt):
                provided |= names_of.get(x, set())
            if provided & info.idents:
                continue
            line = next((i.line for i in info.includes if resolver.resolve(i.spec, i.angled, rel, module_of, module_tus)[1] == tgt), 0)
            declared = f"({', '.join(sorted(names_of[tgt])[:4])}{'…' if len(names_of[tgt]) > 4 else ''})"
            # Who actually needs it? Often the matching .cpp, through this header.
            needers = []
            if os.path.splitext(rel)[1].lower() in HEADER_EXT:
                seen = set()
                dq = deque(rev.get(rel, ()))
                while dq:
                    x = dq.popleft()
                    if x in seen:
                        continue
                    seen.add(x)
                    dq.extend(rev.get(x, ()))
                    if provided & infos[x].idents:
                        needers.append(x)
            if needers:
                names = ", ".join(os.path.basename(x) for x in sorted(needers, key=lambda x: (x not in tus, x))[:3])
                detail = (f"Nothing in {os.path.basename(rel)} uses {os.path.basename(tgt)} {declared}; only {names} "
                          f"{'does' if len(needers) == 1 else 'do'}. Move the #include there so fewer files recompile when it changes.")
                title = f"Include only needed by the .cpp: {os.path.basename(tgt)}"
            else:
                detail = f"{os.path.basename(rel)} includes {os.path.basename(tgt)} (line {line}) but never mentions anything it declares {declared}."
                title = f"Possibly unused include: {os.path.basename(tgt)}"
            insights.append(Insight("unused-include", "info", title, detail, [f"f:{rel}", f"f:{tgt}"], "files", [(rel, line)]))
            for e in edges["files"]:
                if e.source == f"f:{rel}" and e.target == f"f:{tgt}":
                    e.flags.add("unused")

    # ---- sources no target compiles -------------------------------------------
    if project.tus:
        for rel in files:
            if nodes[f"f:{rel}"].kind == "source" and rel not in project.tus:
                nodes[f"f:{rel}"].flags.add("not-compiled")
                insights.append(Insight(
                    "not-compiled", "warning", f"{os.path.basename(rel)} is not compiled",
                    f"{rel} is not in compile_commands.json, so no build target compiles it. Add it to a target's sources, or delete it if it is dead code.",
                    [f"f:{rel}"], "files", [(rel, 1)]))

    # ---- include guards ---------------------------------------------------------
    for rel in files:
        if os.path.splitext(rel)[1].lower() in HEADER_EXT and os.path.splitext(rel)[1].lower() not in (".inl", ".ipp", ".tpp", ".tcc") and not infos[rel].has_guard:
            insights.append(Insight(
                "no-guard", "warning", f"No include guard: {os.path.basename(rel)}",
                f"{rel} has neither #pragma once nor an #ifndef guard, so including it twice redefines everything in it.",
                [f"f:{rel}"], "files", [(rel, 1)]))
            nodes[f"f:{rel}"].flags.add("no-guard")

    # ---- heavy headers ------------------------------------------------------------
    if tus:
        threshold = max(3, -(-len(tus) * 3 // 10))  # at least 30% of the translation units
        heavy = sorted((r for r in files if r not in tus and impact.get(r, 0) >= threshold), key=lambda r: -impact[r])[:5]
        for r in heavy:
            insights.append(Insight(
                "heavy-header", "info", f"{os.path.basename(r)} rebuilds {impact[r]} of {len(tus)} translation units",
                f"Changing {r} recompiles {impact[r]} .cpp files ({impact[r] * 100 // max(1, len(tus))}% of the project). Keep it small and stable, or forward-declare what it provides.",
                [f"f:{r}"], "files"))

    # ---- modules --------------------------------------------------------------------
    mod_files: dict[str, list[str]] = defaultdict(list)
    for rel in files:
        mod_files[module_of[rel]].append(rel)
    resolved_targets = {name: t for name, t in targets.items()}

    def canon_target(name):
        seen = set()
        while name in aliases and name not in seen:
            seen.add(name)
            name = aliases[name]
        return name

    for mod, lst in mod_files.items():
        mi = module_info.get(mod, {})
        t = mi.get("target")
        kind = "module"
        sub = mi.get("dir") or "."
        if t is not None:
            sub = f"{t.kind} · {sub}"
        mid = f"m:{mod}"
        nodes[mid] = Node(mid, mod, kind, mod, sub=sub, path=(t.cmake_file if t else None), line=(t.line if t else None),
                          metrics={"files": len(lst), "lines": sum(infos[r].lines for r in lst),
                                   "classes": sum(len([c for c in infos[r].classes if c.name]) for r in lst)})
        if t is not None and t.kind == "executable":
            nodes[mid].flags.add("executable")
        view_nodes["modules"].append(mid)

    mod_edge: dict[tuple, Edge] = {}
    for e in edges["files"]:
        if e.kind not in ("include", "include-lib", "implements"):
            continue
        a = module_of.get(e.source[2:])
        if a is None:
            continue
        if e.target.startswith("f:"):
            b = module_of.get(e.target[2:])
            if b is None or a == b:
                continue
            key = (f"m:{a}", f"m:{b}", "include")
        elif e.target.startswith("l:"):
            key = (f"m:{a}", e.target, "include-lib")
        else:
            continue
        me = mod_edge.get(key)
        if me is None:
            me = Edge(key[0], key[1], key[2])
            mod_edge[key] = me
        else:
            me.weight += 1
        me.refs.extend(e.refs[:3])
    lib_in_modules = set()
    for (a, b, k), me in mod_edge.items():
        me.label = f"{me.weight} include{'s' if me.weight != 1 else ''}"
        if b.startswith("l:"):
            lib_in_modules.add(b)

    link_adj: dict[str, set] = defaultdict(set)
    link_ext_display = {}
    for name, t in resolved_targets.items():
        if f"m:{name}" not in nodes:
            continue
        for lname, vis in t.links:
            c = canon_target(lname)
            if c in resolved_targets and f"m:{c}" in nodes:
                dst = f"m:{c}"
                link_adj[name].add(c)
            else:
                key = link_lib_key(lname)
                dst = f"l:{key}"
                link_ext_display.setdefault(key, lname)
            ke = (f"m:{name}", dst, "links")
            if ke in mod_edge:
                mod_edge[ke].label += f", {vis.lower()}"
                continue
            mod_edge[ke] = Edge(f"m:{name}", dst, "links", vis.lower(), refs=[(t.cmake_file, t.line, f"target_link_libraries({name} {vis} {lname})")])
    for key, disp in link_ext_display.items():
        lid = f"l:{key}"
        if lid not in nodes:
            if "::" in disp:
                a, b = disp.split("::", 1)
                disp = a if a.lower() == b.lower() else disp
            nodes[lid] = Node(lid, disp, "lib", "(libraries)", sub="external library (CMake)")
            view_nodes["files"].append(lid)  # harmless: no file edges point at it
        lib_in_modules.add(lid)
    # One line per dependency: an include that is also linked is just marked
    # 'linked'; only links without any include stay as separate 'links' edges.
    for (a, b, k) in [key for key in mod_edge if key[2] == "links"]:
        for inc_kind in ("include", "include-lib"):
            inc = mod_edge.get((a, b, inc_kind))
            if inc is not None:
                le = mod_edge.pop((a, b, "links"))
                inc.flags.add("linked")
                inc.refs.extend(le.refs)
                inc.label += f" · linked {le.label}"
                break
    edges["modules"] = list(mod_edge.values())
    view_nodes["modules"].extend(sorted(lib_in_modules))

    # Module-level checks against CMake link dependencies.
    if resolved_targets:
        def link_closure(name):
            seen = set()
            dq = deque(link_adj.get(name, ()))
            while dq:
                x = dq.popleft()
                if x in seen:
                    continue
                seen.add(x)
                dq.extend(link_adj.get(x, ()))
            return seen

        for (a, b, k), me in list(mod_edge.items()):
            if k != "include" or not b.startswith("m:"):
                continue
            an, bn = a[2:], b[2:]
            if an in resolved_targets and bn in resolved_targets and bn not in link_closure(an):
                me.flags.add("unlinked")
                insights.append(Insight(
                    "missing-link", "warning", f"{an} includes {bn} but does not link it",
                    f"Files in {an} include headers from {bn} ({me.weight}×), but {an}'s target_link_libraries never reaches {bn}. It builds today only because something else adds the include path.",
                    [a, b], "modules", [(r[0], r[1]) for r in me.refs[:3]]))
        # Includes of files that sit in one module's folder but are built by another target:
        # (including module, folder module) -> [(path, line, file, owner)]
        via_borrowed = defaultdict(list)
        for e in edges["files"]:
            if e.kind != "include" or not e.target.startswith("f:"):
                continue
            hdr = e.target[2:]
            home = borrowed.get(hdr)
            src_mod = module_of.get(e.source[2:])
            if home and src_mod and src_mod != home:
                r = e.refs[0] if e.refs else (e.source[2:], 1)
                via_borrowed[(src_mod, home)].append((r[0], r[1], hdr, module_of.get(hdr)))
        for (a, b, k), me in list(mod_edge.items()):
            if k != "links" or not b.startswith("m:"):
                continue
            an, bn = a[2:], b[2:]
            me.flags.add("no-include")
            seen = via_borrowed.get((an, bn), [])
            refs = [(r[0], r[1]) for r in me.refs[:1]]
            if seen:
                path, line, hdr, owner = seen[0]
                detail = (f"{an} lists {bn} in target_link_libraries, and {path}:{line} includes "
                          f"{os.path.basename(hdr)} from {bn}'s folder, but that file is built by {owner}, not {bn} "
                          f"(it is listed in {owner}'s add_library). So cppgraph counts that include as {owner}, "
                          f"and no file of {an} includes a header that {bn} itself builds. The link is still "
                          f"needed if {an} uses {bn} directly; it is redundant if {owner} already links {bn} PUBLIC.")
                title = f"{an} links {bn}; its only {bn}-folder include is built by {owner}"
                refs += [(r[0], r[1]) for r in seen[:2]]
            else:
                detail = (f"{an} lists {bn} in target_link_libraries, but no file of {an} directly includes a header "
                          f"from {bn}. That is fine if it is only needed at link time; otherwise the link can be removed.")
                title = f"{an} links {bn} without including it"
            insights.append(Insight("unused-link", "info", title, detail, [a, b], "modules", refs))
    # Files built by a target other than the one whose folder they sit in.
    by_pair = defaultdict(list)
    for rel, home in borrowed.items():
        owner = module_of.get(rel)
        if owner and f"m:{owner}" in nodes and f"m:{home}" in nodes:
            by_pair[(owner, home)].append(rel)
    for (owner, home), rels in sorted(by_pair.items()):
        rels.sort()
        names = ", ".join(os.path.basename(r) for r in rels[:4]) + (f" and {len(rels) - 4} more" if len(rels) > 4 else "")
        folder = (module_info.get(home) or {}).get("dir") or home
        t = (module_info.get(owner) or {}).get("target")
        refs = ([(t.cmake_file, t.line)] if t is not None and t.cmake_file else []) + [(r, 1) for r in rels[:3]]
        insights.append(Insight(
            "borrowed-file", "info", f"{owner} builds {len(rels)} file{'s' if len(rels) != 1 else ''} from {home}'s folder",
            f"{names} {'sit' if len(rels) != 1 else 'sits'} in {folder}/ but {'are' if len(rels) != 1 else 'is'} listed in "
            f"{owner}'s add_library, so cppgraph counts {'them' if len(rels) != 1 else 'it'} as {owner}: including "
            f"{'one' if len(rels) != 1 else 'it'} is a dependency on {owner}, not {home}. Moving the files under "
            f"{owner}'s folder (or into {home}'s target) makes the folders match the build.",
            [f"m:{owner}", f"m:{home}"] + [f"f:{r}" for r in rels], "modules", refs))
    mod_adj: dict[str, list[str]] = defaultdict(list)
    for (a, b, k) in mod_edge:
        if k == "include" and b.startswith("m:"):
            mod_adj[a[2:]].append(b[2:])
    for comp in _tarjan([m[2:] for m in view_nodes["modules"] if m.startswith("m:")], mod_adj):
        for m in comp:
            nodes[f"m:{m}"].flags.add("cycle")
        for e in edges["modules"]:
            if e.kind == "include" and e.source[2:] in comp and e.target[2:] in comp:
                e.flags.add("cycle")
        insights.append(Insight(
            "cycle", "error", f"Module cycle: {' ↔ '.join(sorted(comp))}",
            "These modules include each other's headers, so they cannot be built or reasoned about separately.",
            [f"m:{m}" for m in comp], "modules"))

    # ---- changed nodes (for highlighting) ------------------------------------
    changed = set()
    for rel in changed_files:
        fid = f"f:{rel}"
        if fid in nodes:
            changed.add(fid)
            changed.update(file_types.get(fid, ()))
            m = module_of.get(rel)
            if m:
                changed.add(f"m:{m}")

    order = {"error": 0, "warning": 1, "info": 2}
    insights.sort(key=lambda i: (order[i.severity], i.kind, i.title))
    stats = {
        "files": len(files),
        "headers": sum(1 for r in files if nodes[f"f:{r}"].kind == "header"),
        "sources": sum(1 for r in files if nodes[f"f:{r}"].kind == "source"),
        "types": len(types),
        "modules": len(mod_files),
        "libraries": len([n for n in view_nodes["files"] if n.startswith("l:")]),
        "lines": sum(i.lines for i in infos.values()),
        "translation_units": len(tus),
        "includes": sum(1 for e in edges["files"] if e.kind in ("include", "implements")),
    }
    return Model(
        root=root,
        name=project.name,
        version=project.version,
        created=time.time(),
        nodes=nodes,
        edges=edges,
        view_nodes=view_nodes,
        insights=insights,
        changed=changed,
        changed_files=list(changed_files),
        stats=stats,
        has_compile_db=bool(project.compile_db),
        build_dir=os.path.dirname(project.compile_db) if project.compile_db else None,
        file_types=dict(file_types),
        type_file=type_file,
    )
