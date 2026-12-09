"""Heuristic C++ structure parser.

Works on the token stream from :mod:`lexer`. It tracks namespaces and class
bodies and skips function bodies quickly, while recording what they refer to.
It is tolerant by design: macros, partial code and anything it does not
understand never stop it, they only cost a little precision.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from .lexer import IDENT, OP, STRING, Include, lex

CLASS_KEYS = frozenset({"class", "struct", "union"})
ACCESS = frozenset({"public", "private", "protected"})

KEYWORDS = frozenset(
    """
    alignas alignof and and_eq asm auto bitand bitor bool break case catch char char8_t
    char16_t char32_t class compl concept const consteval constexpr constinit const_cast
    continue co_await co_return co_yield decltype default delete do double dynamic_cast
    else enum explicit export extern false float for friend goto if inline int long
    mutable namespace new noexcept not not_eq nullptr operator or or_eq private protected
    public register reinterpret_cast requires return short signed sizeof static
    static_assert static_cast struct switch template this thread_local throw true try
    typedef typeid typename union unsigned using virtual void volatile wchar_t while xor
    xor_eq override final size_t int8_t int16_t int32_t int64_t uint8_t uint16_t uint32_t
    uint64_t ptrdiff_t intptr_t uintptr_t NULL
    """.split()
)

DECL_SPECIFIERS = frozenset(
    {"static", "inline", "constexpr", "consteval", "constinit", "mutable", "thread_local",
     "extern", "register", "volatile", "virtual", "explicit"}
)

# Template wrappers whose arguments are owned by value-ish semantics.
REF_WRAPPERS = frozenset(
    {"shared_ptr", "weak_ptr", "observer_ptr", "reference_wrapper", "span", "string_view",
     "function", "not_null", "WeakRef", "Ref", "SharedPtr", "WeakPtr", "TSharedPtr",
     "TWeakPtr", "TObjectPtr", "TSoftObjectPtr", "TWeakObjectPtr", "ComPtr", "intrusive_ptr"}
)


@dataclass(slots=True)
class Base:
    chain: tuple
    access: str
    virtual: bool
    line: int


@dataclass(slots=True)
class Member:
    chain: tuple
    mode: str  # "owns" | "refers" | "uses"
    line: int
    name: str


@dataclass(slots=True)
class ClassDecl:
    name: str  # short name as written (specialisations keep their <args>)
    qual: tuple  # fully qualified parts
    kind: str  # class | struct | union | enum
    line: int
    ctx: tuple  # scope used for name lookup inside the class
    end_line: int = 0
    outer: tuple | None = None
    bases: list = field(default_factory=list)
    members: list = field(default_factory=list)
    uses: dict = field(default_factory=dict)  # chain -> line
    friends: list = field(default_factory=list)  # (chain, line)
    is_template: bool = False
    is_specialization: bool = False
    is_abstract: bool = False
    has_virtual: bool = False
    field_count: int = 0
    method_count: int = 0
    scoped_enum: bool = False


@dataclass(slots=True)
class FwdDecl:
    chain: tuple
    kind: str
    ctx: tuple
    line: int


@dataclass(slots=True)
class MethodDef:
    qualifier: tuple  # e.g. ("Scene",) for Scene::Destroy
    name: str
    line: int
    ctx: tuple
    uses: dict


@dataclass(slots=True)
class FileInfo:
    path: str
    includes: list[Include] = field(default_factory=list)
    classes: list[ClassDecl] = field(default_factory=list)
    fwds: list[FwdDecl] = field(default_factory=list)
    methods: list[MethodDef] = field(default_factory=list)
    using_ns: list = field(default_factory=list)  # (ctx, chain)
    idents: frozenset = frozenset()
    declared: set = field(default_factory=set)
    has_guard: bool = False
    lines: int = 0
    error: str | None = None


class _Scope:
    __slots__ = ("kind", "names", "cls", "access")

    def __init__(self, kind, names=(), cls=None, access="private"):
        self.kind = kind  # file | ns | class | extern
        self.names = names  # tuple of name parts this scope adds
        self.cls = cls
        self.access = access


def _match(toks, i, hi, open_t, close_t):
    """Index of the token closing the group opened at i, or None."""
    depth = 0
    for j in range(i, hi):
        t = toks[j][1]
        if t == open_t:
            depth += 1
        elif t == close_t:
            depth -= 1
            if depth == 0:
                return j
    return None


def _match_angle(toks, i, hi):
    """Match a template angle group starting at toks[i] == '<'."""
    depth = 0
    j = i
    while j < hi:
        k, t, _ = toks[j]
        if k == OP:
            if t == "<":
                depth += 1
            elif t == ">":
                depth -= 1
                if depth == 0:
                    return j
            elif t in ("(", "["):
                c = _match(toks, j, hi, t, ")" if t == "(" else "]")
                if c is None:
                    return None
                j = c
            elif t in (";", "{", "}"):
                return None
        j += 1
    return None


def _split_commas(toks, lo, hi):
    """Split toks[lo:hi] on top-level commas, honouring (), [] and <>."""
    parts = []
    start = lo
    depth = 0
    angle = 0
    for j in range(lo, hi):
        t = toks[j][1]
        if t in ("(", "[", "{"):
            depth += 1
        elif t in (")", "]", "}"):
            depth -= 1
        elif t == "<":
            angle += 1
        elif t == ">":
            angle = max(0, angle - 1)
        elif t == "," and depth == 0 and angle == 0:
            parts.append((start, j))
            start = j + 1
    parts.append((start, hi))
    return parts


def type_refs(toks, lo, hi, mode, out):
    """Collect (chain, mode, line) for every type name in a declaration's type."""
    i = lo
    while i < hi:
        k, t, ln = toks[i]
        if k == IDENT and t not in KEYWORDS:
            chain = [t]
            j = i + 1
            while j + 1 < hi and toks[j][1] == "::" and toks[j + 1][0] == IDENT:
                chain.append(toks[j + 1][1])
                j += 2
            args = None
            if j < hi and toks[j][1] == "<":
                c = _match_angle(toks, j, hi)
                if c is None:
                    args = (j + 1, hi)
                    j = hi
                else:
                    args = (j + 1, c)
                    j = c + 1
                while j + 1 < hi and toks[j][1] == "::" and toks[j + 1][0] == IDENT:
                    j += 2
            m = mode
            q = j
            while q < hi and toks[q][1] in ("*", "&", "&&", "const", "volatile", "^"):
                if toks[q][1] in ("*", "&", "&&", "^"):
                    m = "refers"
                q += 1
            out.append((tuple(chain), m, ln))
            if args:
                am = "refers" if (chain[-1] in REF_WRAPPERS or m == "refers") else mode
                for a, b in _split_commas(toks, args[0], args[1]):
                    type_refs(toks, a, b, am, out)
            i = max(q, i + 1)
        else:
            i += 1


def _chains(toks, lo, hi, into: dict):
    """Collect identifier chains (A::B::C) in toks[lo:hi], skipping member access."""
    j = lo
    while j < hi:
        k, t, ln = toks[j]
        if k == IDENT and t not in KEYWORDS:
            p = toks[j - 1][1] if j > 0 else ""
            if p in (".", "->"):
                j += 1
                continue
            chain = [t]
            m = j + 1
            while m + 1 < hi and toks[m][1] == "::" and toks[m + 1][0] == IDENT:
                chain.append(toks[m + 1][1])
                m += 2
            key = tuple(chain)
            if key not in into:
                into[key] = ln
            j = m
            continue
        j += 1


class Parser:
    def __init__(self, path: str, text: str):
        self.path = path
        lx = lex(text)
        self.toks = lx.tokens
        self.info = FileInfo(
            path=path,
            includes=lx.includes,
            has_guard=lx.has_guard,
            lines=lx.line_count,
        )
        self.info.declared.update(name for name, _ in lx.macros)
        self.stack: list[_Scope] = [_Scope("file")]
        self.free_uses: dict = {}
        self.pending_typedef_anon: ClassDecl | None = None
        self._typedef_anon: set = set()

    # -- scope helpers --------------------------------------------------------
    @property
    def top(self) -> _Scope:
        for s in reversed(self.stack):
            if s.kind != "extern":
                return s
        return self.stack[0]

    def ctx(self) -> tuple:
        parts = []
        for s in self.stack:
            parts.extend(s.names)
        return tuple(parts)

    def current_class(self) -> ClassDecl | None:
        for s in reversed(self.stack):
            if s.kind == "class":
                return s.cls
            if s.kind == "ns":
                return None
        return None

    # -- main loop ------------------------------------------------------------
    def run(self) -> FileInfo:
        toks = self.toks
        n = len(toks)
        i = 0
        stmt: list = []
        while i < n:
            k, t, ln = toks[i]
            if k == OP:
                if t == "{":
                    i, stmt = self.open_brace(stmt, i)
                    continue
                if t == "}":
                    self.close_scope(ln)
                    stmt = []
                    i += 1
                    continue
                if t == ";":
                    if stmt:
                        try:
                            self.end_stmt(stmt)
                        except (IndexError, ValueError):
                            pass
                    stmt = []
                    i += 1
                    continue
                if t == ":" and stmt and stmt[0][1] in ACCESS and len(stmt) <= 2 and self.top.kind == "class":
                    self.top.access = stmt[0][1]
                    stmt = []
                    i += 1
                    continue
                if t in ("(", "["):
                    c = _match(toks, i, n, t, ")" if t == "(" else "]")
                    if c is None:
                        c = n - 1
                    # Paren groups may hold lambdas with braces; keep them inline.
                    stmt.extend(toks[i : c + 1])
                    i = c + 1
                    continue
            stmt.append(toks[i])
            i += 1
        self.info.idents = frozenset(t for k, t, _ in toks if k == IDENT)
        return self.info

    # -- braces ---------------------------------------------------------------
    def skip_block(self, i, uses: dict | None):
        """Skip the {...} starting at toks[i]; collect chains into uses."""
        toks = self.toks
        n = len(toks)
        depth = 0
        j = i
        while j < n:
            k, t, ln = toks[j]
            if k == OP:
                if t == "{":
                    depth += 1
                elif t == "}":
                    depth -= 1
                    if depth == 0:
                        if uses is not None:
                            _chains(toks, i + 1, j, uses)
                        return j + 1
            j += 1
        if uses is not None:
            _chains(toks, i + 1, n, uses)
        return n

    def open_brace(self, stmt, i):
        toks = self.toks
        ln = toks[i][2]
        top = self.top
        if not stmt:
            return self.skip_block(i, self._uses_sink()), []

        first = stmt[0][1]
        # namespace [inline] name[::name] {
        lead = 1 if first == "inline" else 0
        if len(stmt) > lead and stmt[lead][1] == "namespace":
            names = tuple(tk[1] for tk in stmt[lead + 1 :] if tk[0] == IDENT and not tk[1].startswith("__"))
            if top.kind in ("file", "ns"):
                self.stack.append(_Scope("ns", names))
                return i + 1, []
        if first == "extern" and len(stmt) == 2 and stmt[1][0] == STRING:
            self.stack.append(_Scope("extern"))
            return i + 1, []

        if top.kind in ("file", "ns", "class"):
            head = self._class_head(stmt)
            if head is not None:
                self._begin_class(stmt, head, ln)
                return i + 1, []
            enum = self._enum_head(stmt)
            if enum is not None:
                return self._enum(stmt, enum, i), []

        kind = self._brace_kind(stmt)
        if kind == "function":
            uses: dict = {}
            _chains(stmt, 0, len(stmt), uses)
            j = self.skip_block(i, uses)
            self._function(stmt, uses, ln)
            return j, []
        # An initializer or something we do not model: skip it, keep the statement.
        j = self.skip_block(i, self._uses_sink())
        return j, stmt + [(OP, "{}", ln)]

    def _uses_sink(self):
        cls = self.current_class()
        return cls.uses if cls is not None else self.free_uses

    def _brace_kind(self, stmt):
        """Decide whether '{' after stmt starts a function body or an initializer."""
        angle = 0
        saw_paren = False
        close_paren_then_colon = False
        prev = ""
        for idx, (k, t, _) in enumerate(stmt):
            if t == "<" and prev not in ("operator",) and k == OP:
                angle += 1
            elif t == ">" and k == OP:
                angle = max(0, angle - 1)
            elif t == "=" and angle == 0 and prev != "operator" and not saw_paren:
                return "init"
            elif t == "(" and angle == 0:
                saw_paren = True
            elif t == ":" and saw_paren and prev == ")":
                close_paren_then_colon = True
            prev = t
        if not saw_paren:
            return "init"
        last = stmt[-1]
        if close_paren_then_colon and (last[0] == IDENT or last[1] == ">"):
            # Constructor member initializer using braces: member{...}
            return "init"
        return "function"

    def close_scope(self, ln):
        if len(self.stack) <= 1:
            return
        s = self.stack.pop()
        if s.kind == "class" and s.cls is not None:
            s.cls.end_line = ln
            if not s.cls.name and id(s.cls) in self._typedef_anon:
                self.pending_typedef_anon = s.cls

    # -- classes ----------------------------------------------------------------
    def _skip_template_prefix(self, stmt, j=0):
        while j < len(stmt) and stmt[j][1] == "template":
            j += 1
            if j < len(stmt) and stmt[j][1] == "<":
                c = _match_angle(stmt, j, len(stmt))
                if c is None:
                    return None
                j = c + 1
        return j

    def _class_head(self, stmt):
        """Parse 'class X : bases' heads. Returns dict or None."""
        j = self._skip_template_prefix(stmt)
        if j is None:
            return None
        n = len(stmt)
        while j < n and stmt[j][1] in ("typedef", "friend", "export", "inline", "static", "constexpr"):
            j += 1
        if j >= n or stmt[j][1] not in CLASS_KEYS:
            return None
        if j > 0 and stmt[j - 1][1] == "enum":
            return None
        key = stmt[j][1]
        key_line = stmt[j][2]
        j += 1
        names = []
        bases_at = None
        final = False
        while j < n:
            k, t, ln = stmt[j]
            if t == "[":
                c = _match(stmt, j, n, "[", "]")
                if c is None:
                    return None
                j = c + 1
            elif t in ("alignas", "__declspec", "__attribute__", "DECLSPEC_ALIGN"):
                j += 1
                if j < n and stmt[j][1] == "(":
                    c = _match(stmt, j, n, "(", ")")
                    if c is None:
                        return None
                    j = c + 1
            elif k == IDENT and t not in ("final", "sealed"):
                chain = [t]
                line = ln
                j += 1
                while j + 1 < n and stmt[j][1] == "::" and stmt[j + 1][0] == IDENT:
                    chain.append(stmt[j + 1][1])
                    j += 2
                targs = None
                if j < n and stmt[j][1] == "<":
                    c = _match_angle(stmt, j, n)
                    if c is None:
                        return None
                    targs = (j + 1, c)
                    j = c + 1
                if j < n and stmt[j][1] == "(":
                    # MACRO(args) before the real name, e.g. ALIGN(16)
                    c = _match(stmt, j, n, "(", ")")
                    if c is None:
                        return None
                    j = c + 1
                    continue
                names.append((tuple(chain), targs, line))
            elif t == "::":
                j += 1
            elif t in ("final", "sealed"):
                final = True
                j += 1
            elif t == ":":
                bases_at = j + 1
                break
            else:
                return None
        return {
            "key": key,
            "line": names[-1][2] if names else key_line,
            "name": names[-1] if names else None,
            "bases_at": bases_at,
            "template": stmt[0][1] == "template",
            "typedef": any(tk[1] == "typedef" for tk in stmt[:3]),
            "final": final,
        }

    def _begin_class(self, stmt, head, ln):
        ctx = self.ctx()
        outer_cls = self.current_class()
        if head["name"] is not None:
            chain, targs, line = head["name"]
            name = chain[-1]
            spec = False
            if targs is not None:
                spec = True
                inner = " ".join(tk[1] for tk in stmt[targs[0] : targs[1]])
                inner = inner.replace(" :: ", "::").replace(" ,", ",")
                name = f"{name}<{inner}>"
            qual = ctx + chain[:-1] + (name,)
        else:
            name = ""
            qual = ctx + ("(anonymous)",)
            line = head["line"]
            spec = False
        cls = ClassDecl(
            name=name,
            qual=qual,
            kind=head["key"],
            line=line,
            ctx=qual,
            outer=outer_cls.qual if outer_cls is not None else None,
            is_template=head["template"],
            is_specialization=spec,
        )
        if head["bases_at"] is not None:
            default_access = "private" if head["key"] == "class" else "public"
            for a, b in _split_commas(stmt, head["bases_at"], len(stmt)):
                access = default_access
                virtual = False
                j = a
                while j < b and stmt[j][1] in ("virtual", "public", "private", "protected"):
                    if stmt[j][1] == "virtual":
                        virtual = True
                    else:
                        access = stmt[j][1]
                    j += 1
                if j < b and stmt[j][1] == "::":
                    j += 1
                if j < b and stmt[j][0] == IDENT:
                    chain = [stmt[j][1]]
                    bl = stmt[j][2]
                    j += 1
                    while j + 1 < b and stmt[j][1] == "::" and stmt[j + 1][0] == IDENT:
                        chain.append(stmt[j + 1][1])
                        j += 2
                    cls.bases.append(Base(tuple(chain), access, virtual, bl))
                    if j < b and stmt[j][1] == "<":
                        # Template arguments of a base (CRTP etc.) are uses.
                        _chains(stmt, j, b, cls.uses)
        if name:
            self.info.classes.append(cls)
            if outer_cls is None:
                self.info.declared.add(name.split("<")[0])
        elif head["typedef"]:
            self.info.classes.append(cls)
            self._typedef_anon.add(id(cls))
        access = "private" if head["key"] == "class" else "public"
        self.stack.append(_Scope("class", (name or "(anonymous)",), cls, access))

    def _enum_head(self, stmt):
        j = self._skip_template_prefix(stmt) or 0
        n = len(stmt)
        while j < n and stmt[j][1] in ("typedef", "export"):
            j += 1
        if j >= n or stmt[j][1] != "enum":
            return None
        j += 1
        scoped = False
        if j < n and stmt[j][1] in ("class", "struct"):
            scoped = True
            j += 1
        name = None
        line = stmt[j - 1][2]
        while j < n:
            k, t, ln = stmt[j]
            if t == "[":
                c = _match(stmt, j, n, "[", "]")
                j = (c if c is not None else n) + 1
                continue
            if k == IDENT:
                name = t
                line = ln
                j += 1
                continue
            if t == ":":
                break
            if t == "::":
                j += 1
                continue
            return None
        return {"name": name, "line": line, "scoped": scoped}

    def _enum(self, stmt, enum, i):
        toks = self.toks
        j = self.skip_block(i, None)
        outer_cls = self.current_class()
        # Enumerators: identifiers right after '{' or ','.
        enumerators = []
        prev = "{"
        for k, t, _ in toks[i + 1 : j - 1]:
            if k == IDENT and prev in ("{", ","):
                enumerators.append(t)
            if k == OP:
                prev = t
            else:
                prev = "x"
        if enum["name"]:
            ctx = self.ctx()
            cls = ClassDecl(
                name=enum["name"],
                qual=ctx + (enum["name"],),
                kind="enum",
                line=enum["line"],
                ctx=ctx + (enum["name"],),
                end_line=toks[j - 1][2] if j - 1 < len(toks) else enum["line"],
                outer=outer_cls.qual if outer_cls is not None else None,
                scoped_enum=enum["scoped"],
            )
            self.info.classes.append(cls)
            if outer_cls is None:
                self.info.declared.add(enum["name"])
        if outer_cls is None and not enum["scoped"]:
            self.info.declared.update(enumerators)
        return j

    # -- functions ------------------------------------------------------------
    def _function_chain(self, stmt):
        """The qualified declarator name of a function head, e.g. ('Scene','Destroy')."""
        angle = 0
        prev = None
        for idx, (k, t, _) in enumerate(stmt):
            if k == OP and t == "<" and prev not in ("operator",):
                angle += 1
            elif k == OP and t == ">" and angle:
                angle -= 1
            elif k == IDENT and t == "operator" and angle == 0:
                chain = ["operator"]
                j = idx - 1
                while j - 1 >= 0 and stmt[j][1] == "::" and stmt[j - 1][0] == IDENT:
                    chain.insert(0, stmt[j - 1][1])
                    j -= 2
                return tuple(chain)
            elif t == "(" and angle == 0:
                j = idx - 1
                if j >= 0 and stmt[j][1] == ">":
                    depth = 0
                    while j >= 0:
                        if stmt[j][1] == ">":
                            depth += 1
                        elif stmt[j][1] == "<":
                            depth -= 1
                            if depth == 0:
                                j -= 1
                                break
                        j -= 1
                if j < 0 or stmt[j][0] != IDENT:
                    return None
                name = stmt[j][1]
                if j - 1 >= 0 and stmt[j - 1][1] == "~":
                    name = "~" + name
                    j -= 1
                chain = [name]
                while j - 2 >= 0 and stmt[j - 1][1] == "::":
                    q = j - 2
                    if stmt[q][1] == ">":
                        depth = 0
                        while q >= 0:
                            if stmt[q][1] == ">":
                                depth += 1
                            elif stmt[q][1] == "<":
                                depth -= 1
                                if depth == 0:
                                    q -= 1
                                    break
                            q -= 1
                    if q < 0 or stmt[q][0] != IDENT:
                        break
                    chain.insert(0, stmt[q][1])
                    j = q
                return tuple(chain)
            prev = t
        return None

    def _function(self, stmt, uses, ln):
        chain = self._function_chain(stmt)
        cls = self.current_class()
        if cls is not None:
            for key, line in uses.items():
                cls.uses.setdefault(key, line)
            cls.method_count += 1
            return
        if chain is None:
            self.free_uses.update(uses)
            return
        if len(chain) >= 2:
            self.info.methods.append(
                MethodDef(chain[:-1], chain[-1], stmt[0][2], self.ctx(), uses)
            )
        else:
            self.info.declared.add(chain[0])
            self.free_uses.update(uses)

    # -- statements -------------------------------------------------------------
    def end_stmt(self, stmt):
        top = self.top
        first = stmt[0][1]

        if self.pending_typedef_anon is not None:
            anon = self.pending_typedef_anon
            self.pending_typedef_anon = None
            idents = [tk for tk in stmt if tk[0] == IDENT]
            if idents and not anon.name:
                anon.name = idents[-1][1]
                anon.qual = anon.qual[:-1] + (anon.name,)
                anon.ctx = anon.qual
                if anon.outer is None:
                    self.info.declared.add(anon.name)
                return

        if first == "using":
            if len(stmt) >= 3 and stmt[1][1] == "namespace":
                chain = tuple(tk[1] for tk in stmt[2:] if tk[0] == IDENT)
                if top.kind in ("file", "ns"):
                    self.info.using_ns.append((self.ctx(), chain))
                return
            if len(stmt) >= 3 and stmt[2][1] == "=":
                if top.kind == "class":
                    _chains(stmt, 3, len(stmt), top.cls.uses)
                else:
                    self.info.declared.add(stmt[1][1])
                return
            if top.kind in ("file", "ns"):
                idents = [tk[1] for tk in stmt if tk[0] == IDENT]
                if idents:
                    self.info.declared.add(idents[-1])
            return

        if first == "typedef":
            idents = [tk for tk in stmt if tk[0] == IDENT]
            if top.kind == "class":
                _chains(stmt, 1, len(stmt), top.cls.uses)
            elif idents:
                self.info.declared.add(idents[-1][1])
            return

        if first in ("static_assert", "template") and top.kind != "class":
            if first == "static_assert":
                return

        if first == "friend" and top.kind == "class":
            cls = top.cls
            body = [tk for tk in stmt[1:] if tk[1] not in CLASS_KEYS]
            if not any(tk[1] == "(" for tk in body):
                chain = tuple(tk[1] for tk in body if tk[0] == IDENT)
                if chain:
                    cls.friends.append((chain, stmt[0][2]))
            else:
                _chains(stmt, 1, len(stmt), cls.uses)
            return

        # Forward declarations: [template<..>] class|struct|union Name ;
        fwd = self._forward(stmt)
        if fwd is not None:
            self.info.fwds.append(fwd)
            return

        if top.kind == "class":
            self._member(top.cls, stmt)
            return

        # Namespace-level declaration: function prototype or variable.
        chain = self._function_chain(stmt) if any(tk[1] == "(" for tk in stmt) else None
        if chain:
            self.info.declared.add(chain[-1])
        else:
            cut = len(stmt)
            for idx, tk in enumerate(stmt):
                if tk[1] in ("=", "{}", "["):
                    cut = idx
                    break
            idents = [tk[1] for tk in stmt[:cut] if tk[0] == IDENT and tk[1] not in KEYWORDS]
            if idents:
                self.info.declared.add(idents[-1])
        _chains(stmt, 0, len(stmt), self.free_uses)

    def _forward(self, stmt):
        j = self._skip_template_prefix(stmt)
        if j is None:
            return None
        n = len(stmt)
        if j < n and stmt[j][1] == "enum":
            # Opaque enum declaration: enum class X : int;
            k = j + 1
            if k < n and stmt[k][1] in ("class", "struct"):
                k += 1
            if k < n and stmt[k][0] == IDENT and (k + 1 == n or stmt[k + 1][1] == ":"):
                return FwdDecl((stmt[k][1],), "enum", self.ctx(), stmt[k][2])
            return None
        if j >= n or stmt[j][1] not in CLASS_KEYS:
            return None
        key = stmt[j][1]
        j += 1
        chain = []
        line = stmt[j - 1][2]
        while j < n:
            k, t, ln = stmt[j]
            if t == "[":
                c = _match(stmt, j, n, "[", "]")
                if c is None:
                    return None
                j = c + 1
                continue
            if k == IDENT:
                if chain and stmt[j - 1][1] != "::":
                    chain = []  # previous identifier was a macro
                chain.append(t)
                line = ln
            elif t == "::":
                pass
            else:
                return None  # 'class Foo* ptr;' and friends are not forward declarations
            j += 1
        if not chain:
            return None
        return FwdDecl(tuple(chain), key, self.ctx(), line)

    def _member(self, cls: ClassDecl, stmt):
        # Find the first top-level '=' and '(' to tell methods from fields.
        angle = 0
        eq = paren = None
        prev = ""
        for idx, (k, t, _) in enumerate(stmt):
            if k == OP:
                if t == "<" and prev != "operator":
                    angle += 1
                elif t == ">" and angle:
                    angle -= 1
                elif t == "=" and angle == 0 and prev != "operator" and eq is None:
                    eq = idx
                elif t == "(" and angle == 0 and paren is None:
                    paren = idx
            prev = t
        if stmt[0][1] == "static_assert":
            return
        is_operator = any(tk[1] == "operator" for tk in stmt)
        if is_operator or (paren is not None and (eq is None or paren < eq)):
            # Method declaration.
            cls.method_count += 1
            if any(tk[1] in ("virtual", "override") for tk in stmt):
                cls.has_virtual = True
            if len(stmt) >= 2 and stmt[-1][1] == "0" and stmt[-2][1] == "=":
                cls.is_abstract = True
                cls.has_virtual = True
            _chains(stmt, 0, len(stmt), cls.uses)
            return

        # Field declaration.
        cut = len(stmt)
        for idx, tk in enumerate(stmt):
            if (eq is not None and idx == eq) or tk[1] == "{}" or (tk[1] == ":" and tk[0] == OP):
                cut = idx
                break
        if cut < len(stmt):
            _chains(stmt, cut, len(stmt), cls.uses)
        lo = 0
        is_static = False
        while lo < cut and stmt[lo][1] in DECL_SPECIFIERS:
            if stmt[lo][1] == "static":
                is_static = True
            lo += 1
        if lo >= cut:
            return
        a, b = _split_commas(stmt, lo, cut)[0]
        # Strip trailing array extents.
        while b > a and stmt[b - 1][1] == "]":
            o = b - 1
            depth = 0
            while o >= a:
                if stmt[o][1] == "]":
                    depth += 1
                elif stmt[o][1] == "[":
                    depth -= 1
                    if depth == 0:
                        break
                o -= 1
            b = o
        if b - a < 2 or stmt[b - 1][0] != IDENT:
            _chains(stmt, lo, cut, cls.uses)
            return
        fname = stmt[b - 1][1]
        refs: list = []
        type_refs(stmt, a, b - 1, "owns", refs)
        cls.field_count += 1
        for chain, mode, line in refs:
            cls.members.append(Member(chain, "uses" if is_static else mode, line, fname))


def parse_text(path: str, text: str) -> FileInfo:
    p = Parser(path, text)
    try:
        return p.run()
    except RecursionError as exc:  # pragma: no cover - pathological input
        p.info.error = str(exc)
        return p.info


def parse_file(path: str, abspath: str) -> FileInfo:
    try:
        with open(abspath, "r", encoding="utf-8", errors="replace") as fh:
            text = fh.read()
    except OSError as exc:
        info = FileInfo(path=path)
        info.error = str(exc)
        return info
    return parse_text(path, text)
