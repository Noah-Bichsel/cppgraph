"""A small, fast C++ lexer.

It is not a compiler front end. It produces just enough structure for the
parser: identifiers, punctuation, literals and preprocessor directives, with
comments removed and ``#if 0`` blocks skipped. One master regular expression
does the work, so even large single-header libraries lex quickly.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

# Token kinds
IDENT = "i"
OP = "o"
STRING = "s"
CHAR = "c"
NUMBER = "n"

_TOKEN_RE = re.compile(
    r"""
     (?P<nl>\n)
    |(?P<ws>[ \t\r\f\v]+|\\\r?\n)
    |(?P<lc>//(?:[^\n\\]|\\.)*)
    |(?P<bc>/\*.*?(?:\*/|\Z))
    |(?P<raw>(?:u8|[uUL])?R"(?P<delim>[^()\\\s]{0,16})\(.*?\)(?P=delim)")
    |(?P<str>(?:u8|[uUL])?"(?:[^"\\\n]|\\.)*"?)
    |(?P<chr>(?:u8|[uUL])?'(?:[^'\\\n]|\\.)*'?)
    |(?P<num>\.?\d(?:[eEpP][+-]|[\w.'])*)
    |(?P<id>[A-Za-z_$][\w$]*)
    |(?P<op>::|->|\.\.\.|&&|\|\||[^\s])
    """,
    re.S | re.X,
)

# The remainder of a preprocessor line, honouring backslash continuations.
_DIRECTIVE_REST_RE = re.compile(r"(?:[^\n\\]|\\.)*", re.S)
_INCLUDE_RE = re.compile(r'\s*(include|include_next|import)\s*([<"])([^>"\n]+)[>"]')
_DIRECTIVE_NAME_RE = re.compile(r"\s*([A-Za-z_]\w*)\s*(.*)", re.S)
_COMMENT_RE = re.compile(r"/\*.*?\*/|//[^\n]*", re.S)


@dataclass(slots=True)
class Directive:
    line: int
    name: str
    arg: str


@dataclass(slots=True)
class Include:
    spec: str
    angled: bool
    line: int
    conditional: bool


@dataclass(slots=True)
class LexResult:
    tokens: list  # list of (kind, text, line)
    directives: list[Directive] = field(default_factory=list)
    includes: list[Include] = field(default_factory=list)
    macros: list[tuple[str, int]] = field(default_factory=list)
    has_guard: bool = False
    line_count: int = 0


def _clean_directive(text: str) -> str:
    text = text.replace("\\\r\n", " ").replace("\\\n", " ")
    return _COMMENT_RE.sub(" ", text).strip()


def _condition_value(name: str, arg: str) -> bool | None:
    """Return True/False when a condition is a literal constant, else None."""
    if name in ("if", "elif"):
        a = arg.strip()
        if a in ("0", "false", "(0)"):
            return False
        if a in ("1", "true", "(1)"):
            return True
    return None


def lex(text: str) -> LexResult:
    tokens: list = []
    res = LexResult(tokens)
    append = tokens.append
    match = _TOKEN_RE.match
    pos = 0
    n = len(text)
    line = 1
    at_line_start = True

    # Conditional compilation stack. Each entry: [skipping, branch_taken, is_guard]
    cond: list[list] = []
    skipping = False
    real_cond_depth = 0  # non-guard conditionals currently open
    first_directive_seen = False
    guard_candidate: str | None = None
    prev_directive: Directive | None = None

    while pos < n:
        m = match(text, pos)
        if m is None:  # pragma: no cover - the op group matches any char
            pos += 1
            continue
        kind = m.lastgroup
        tok = m.group()
        end = m.end()

        if kind == "nl":
            line += 1
            at_line_start = True
            pos = end
            continue
        if kind == "ws":
            if "\n" in tok:
                line += 1
            pos = end
            continue
        if kind in ("lc", "bc"):
            line += tok.count("\n")
            pos = end
            continue

        if kind == "op" and tok == "#" and at_line_start:
            rest_m = _DIRECTIVE_REST_RE.match(text, end)
            rest = rest_m.group()
            pos = rest_m.end()
            dline = line
            line += rest.count("\n")
            # Block comments that start on the directive line and run on.
            clean = _clean_directive(rest)
            dm = _DIRECTIVE_NAME_RE.match(clean)
            name, arg = (dm.group(1), dm.group(2).strip()) if dm else ("", "")
            d = Directive(dline, name, arg)

            # --- conditional compilation -----------------------------------
            if name in ("if", "ifdef", "ifndef"):
                is_guard = False
                if name == "ifndef" and not first_directive_seen and not tokens:
                    guard_candidate = arg.split()[0] if arg else None
                    is_guard = True
                val = _condition_value(name, arg)
                parent_skip = skipping
                if not parent_skip and val is False:
                    skipping = True
                cond.append([parent_skip, val is not False, is_guard, val])
                if not is_guard:
                    real_cond_depth += 1
            elif name in ("elif", "else", "elifdef", "elifndef"):
                if cond:
                    entry = cond[-1]
                    parent_skip, taken, _g, prev_val = entry
                    if parent_skip:
                        skipping = True
                    elif name == "else":
                        # Only skip an #else whose #if was a literal true.
                        skipping = bool(taken and prev_val is True)
                    else:
                        val = _condition_value("elif", arg)
                        if taken and prev_val is True:
                            skipping = True
                        else:
                            skipping = val is False
                            entry[1] = taken or val is not False
                            entry[3] = val
            elif name == "endif":
                if cond:
                    entry = cond.pop()
                    skipping = entry[0]
                    if not entry[2]:
                        real_cond_depth = max(0, real_cond_depth - 1)

            first_directive_seen = True
            if not skipping or name in ("if", "ifdef", "ifndef", "elif", "else", "endif"):
                res.directives.append(d)

            if not skipping:
                if name in ("include", "include_next", "import"):
                    im = _INCLUDE_RE.match(clean)
                    if im:
                        res.includes.append(
                            Include(im.group(3).strip(), im.group(2) == "<", dline, real_cond_depth > 0)
                        )
                elif name == "define":
                    mm = re.match(r"([A-Za-z_]\w*)", arg)
                    if mm:
                        if guard_candidate and mm.group(1) == guard_candidate and prev_directive and prev_directive.name == "ifndef":
                            res.has_guard = True
                        else:
                            res.macros.append((mm.group(1), dline))
                elif name == "pragma" and arg.startswith("once"):
                    res.has_guard = True
            prev_directive = d
            at_line_start = False
            continue

        at_line_start = False
        pos = end
        if kind in ("raw", "bc"):
            line_inc = tok.count("\n")
        else:
            line_inc = 0
        if skipping:
            line += line_inc
            continue
        if kind == "id":
            append((IDENT, tok, line))
        elif kind == "op":
            append((OP, tok, line))
        elif kind in ("str", "raw"):
            append((STRING, tok if len(tok) < 64 else tok[:64], line))
        elif kind == "chr":
            append((CHAR, tok, line))
        else:
            append((NUMBER, tok, line))
        line += line_inc

    res.line_count = line
    return res
