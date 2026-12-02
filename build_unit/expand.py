# SPDX-FileCopyrightText: 2026 Dan Finster and the Desert Sage Contributors
# SPDX-License-Identifier: BSD-4-Clause OR AGPL-3.0-or-later
"""Step sugar: expand a buildfile's sugar blocks to DS.

The reference's Step sugar page documents the forms. The short version: nine
head words at column 0 —
`step extend each table param fileset graph buildunit imports` — open blocks
that expand, in place, to the DS rules a hand-written buildfile would contain.
Every other line is DS and is copied through byte for byte, so a file with no
sugar expands to itself.

`buildunit` is the one that contains other blocks rather than keyword lines:
it names a SCOPE for the params and table-declared schemas written inside it,
and `imports` binds another buildunit's parameters. A file with neither
expands as if the two forms did not exist.

DS is built as nodes, never as text. What a block expands to is `ds_ast`
nodes — `Rule`, `Schema`, `Emit`, `PatternBody`, `JoinedStr` — each carrying
the buildfile line that caused it, and its text is `ds_ast.unparse`'s. The
buildfile's own DS is parsed, not copied into the program: the sugar lines are
blanked so every parsed node keeps its buildfile line. An author's `where` or
`with` pattern is parsed too, all of a file's in one `dsc` run, and its nodes
moved to the line and column the author wrote. So a compile diagnostic lands on
a node, and the node names the line in the buildfile.

What this module refuses is only what DS cannot see — a sugar line that means
nothing, or one that would expand to DS that means something other than what
was written. The compiler judges the rest.

A file with no sugar is not parsed here: `expand` returns its text as given,
and `program` parses it when a compile needs its nodes.
"""
from __future__ import annotations

import copy
import re
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Mapping

import ds_ast as A

# Changes whenever `expand` would produce different text for any input: it is
# in the compile cache key, so a stale `.dsc` cannot outlive the
# expander that made it.
VERSION = "6"

HEADS = ("step", "extend", "each", "table", "param", "fileset", "graph",
         "buildunit", "imports")

_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\Z")
_SCHEMA = re.compile(r"[A-Z][A-Za-z0-9_]*\Z")
_SITE = re.compile(r"\{([A-Za-z_][A-Za-z0-9_]*)(?:\.([A-Za-z_][A-Za-z0-9_]*))?\}")
_GLOB_CHARS = frozenset("*?[")

_ESC = {"\\": "\\", '"': '"', "n": "\n", "t": "\t", "r": "\r", "0": "\0"}
_HEX = {"x": 2, "u": 4, "U": 8}

# the keywords a step accepts, and which of them may appear once only.
_STEP_KWS = ("run", "tool", "require", "effect", "reads", "makes", "stamp",
             "env", "cwd", "stdout", "stderr", "report")
_ONCE = frozenset({"run", "tool", "require", "effect", "stamp", "cwd",
                   "stdout", "stderr"})
# what an `extend` may add, and what would define a step instead.
_EXTEND_KWS = ("reads", "makes", "env", "cwd", "stdout", "stderr", "report")
_DEFINING = frozenset({"run", "tool", "require", "effect", "stamp"})
_EVERY_KWS = ("env", "reads", "report")


@dataclass(frozen=True)
class Expansion:
    text: str
    line_map: tuple[int, ...]           # expanded line i+1 -> source line
    generated: frozenset[int]           # expanded line numbers that are generated
    params: Mapping[str, tuple[str, str, str]]   # name -> (value, prefix, suffix)
    has_sugar: bool
    source: str = ""                    # the buildfile as given, for `from` notes
    label: str = ""
    # The program's declarations, in buildfile order, each node at its
    # buildfile line: the DS the file wrote, parsed, and what its sugar expands
    # to. None for a file with no sugar, which `program` parses on demand.
    decls: tuple | None = None
    # The buildfile lines inside sugar blocks: a diagnostic on one of them is
    # in generated DS (a `from` note), anywhere else in DS the author wrote.
    sugar_lines: frozenset[int] = field(default_factory=frozenset)


@dataclass(frozen=True)
class Diag:
    code: str
    line: int
    col: int
    message: str


class ExpandError(Exception):
    """A buildfile that does not expand, with its report rendered."""

    def __init__(self, label: str, report: str, summary: str):
        self.label, self.report = label, report
        super().__init__(summary)


class SugarError(ExpandError):
    """Every step-sugar error in one buildfile, rendered."""

    def __init__(self, label: str, diags: list[Diag], lines: list[str]):
        self.diags = tuple(sorted(diags, key=lambda d: (d.line, d.col, d.code)))
        super().__init__(label,
                         "\n\n".join(_render(label, d, lines) for d in self.diags),
                         f"{len(self.diags)} step-sugar error(s) in {label}")


class DSError(ExpandError):
    """DS the buildfile wrote that `dsc` cannot parse, at the buildfile line."""

    def __init__(self, label: str, err: A.DSSyntaxError, lines: list[str]):
        self.error = err
        super().__init__(label, render_ds(err, label, lines),
                         f"{label} is not DS that parses")


def _render(label: str, d: Diag, lines: list[str]) -> str:
    src = lines[d.line - 1].rstrip("\r") if 0 < d.line <= len(lines) else ""
    return (f"{label}:{d.line}:{d.col}: BU_SUGAR_{d.code}: {d.message}\n"
            f"    {src}\n    {' ' * max(d.col - 1, 0)}^")


def render_ds(err: A.DSSyntaxError, label: str, lines: list[str],
              sugar_lines: frozenset[int] = frozenset()) -> str:
    """Each of a refusal's diagnostics, at the node `ds_ast` reported it on.

    A diagnostic on a sugar line is in generated DS, and says which line of
    sugar made it (`from`); one elsewhere is in DS the author wrote
    (`at`). One with no line is in what the loader puts before the buildfile:
    the `use` line and the scheduler import.
    """
    out = []
    for d in (getattr(err, "diagnostics", None) or (err,)):
        code = getattr(d, "code", None) or "DS"
        line, col = getattr(d, "lineno", None), getattr(d, "offset", None)
        file = getattr(d, "filename", None) or label
        if line is None:
            out.append(f'File "{file}", in the header the loader adds\n{code}: {d.msg}')
            continue
        block = f'File "{file}", line {line}, column {col or 1}\n{code}: {d.msg}'
        if file == label and 0 < line <= len(lines):
            src = lines[line - 1].rstrip("\r")
            if line in sugar_lines:
                block += f"\n  from {label}:{line}: {src.strip()}"
            elif sugar_lines:
                block += f"\n  at {label}:{line}"
            else:
                block += f"\n    {src}\n    {' ' * max((col or 1) - 1, 0)}^"
        out.append(block)
    return "\n\n".join(out)


def expand(source: str, *, label: str, dsc: str | None = None) -> Expansion:
    """Expand a buildfile's sugar. `dsc` parses the DS it holds; by default the
    loader's (`loader.dsc_path`), which is the compiler the program is built
    with."""
    return _Expander(source, label, dsc).run()


def program(exp: Expansion, *, dsc: str | None = None) -> list:
    """The declarations to compile, as fresh nodes at their buildfile lines.

    A file with sugar has them already. A file without is parsed here — the
    one place a sugar-free buildfile meets `ds_ast` — so `expand` can still
    return it untouched without running the compiler.
    """
    if exp.decls is not None:
        return [copy.deepcopy(d) for d in exp.decls]
    try:
        return list(A.parse(exp.source, exp.label or "<buildfile>",
                            dsc=_dsc(dsc)).body)
    except A.DSSyntaxError as e:
        raise DSError(exp.label, e, exp.source.split("\n")) from None


def _dsc(dsc: str | None) -> str:
    if dsc is not None:
        return dsc
    from .loader import dsc_path          # the loader imports this module
    return dsc_path()


def has_sugar(source: str) -> bool:
    """Whether a buildfile contains any sugar block — the region scan and
    nothing more, so a warm compile-cache hit can still ask it for the cost of
    reading the file."""
    return any(kind == "sugar" for kind, _, _ in _Expander(source, "")._regions())


# ── tokens and templates ─────────────────────────────────────────────────────

@dataclass
class _Tok:
    value: str          # decoded
    bare: bool
    line: int
    col: int            # 1-based
    end: int            # index just past the token in its line


@dataclass
class _KwLine:
    kw: str
    line: int
    col: int
    toks: list[_Tok]
    raw: str | None = None          # `run`'s raw text


@dataclass(eq=False)
class _Frag:
    """An author's DS pattern — an `each`'s row with its `where`, or a `with` —
    parsed with every other fragment of the file in one `dsc` run (`_parse_frags`).

    `col` is the 0-based column, in buildfile line `line`, at which `text[at:]`
    was written; the parsed nodes are moved there, so a diagnostic in the
    author's expression points into the line they wrote.
    """
    text: str
    line: int
    col: int
    at: int = 0
    node: object = None


@dataclass
class _Ctx:
    schema: str | None = None
    var: str | None = None
    where: _Frag | None = None
    conds: tuple[tuple[str, str], ...] = ()
    every_step: bool = False
    # `each glob PATTERN VAR` — the row is a GlobMatch rather than a table
    # row, so the pattern carries the glob it matches instead of a schema name.
    glob: str | None = None
    every_stamp: bool = False
    # `with` — the author's DS patterns, in written order, appended after
    # the row pattern in every rule the block generates. `extra_vars` are the
    # row names they bind, which `{var.field}` may then read; a `no` pattern
    # binds nothing a template can reach, because its binding exists only
    # inside its own `where`.
    extra: tuple[_Frag, ...] = ()
    extra_vars: tuple[str, ...] = ()


class _Uses:
    def __init__(self, unit: str | None = None) -> None:
        self.params: dict[str, None] = {}
        self.rows: set[str] = set()
        # the buildunit whose scope these sites were written in, or None
        # for a file-scope block. It rides here rather than being passed to
        # `_enc` separately because every site a `_Uses` collects was written in
        # exactly one scope, so the two can never disagree.
        self.unit = unit

    def binding(self, name: str) -> str:
        """The DS binding name for a parameter site."""
        return f"bu_{name}" if self.unit is None else f"bu_{self.unit}__{name}"

    def fact_name(self, name: str) -> str:
        """The `name` slot the Cfg/Parameter fact is keyed on.

        Mangled inside a buildunit and NOT unmangled anywhere:
        `pyds_wheel.version` is what the fact is keyed on, so it is what the
        expansion, the record and any diagnostic quoting it should say.
        """
        return name if self.unit is None else f"{self.unit}.{name}"


def _field(name: str, attr: str) -> A.Attribute:
    return A.Attribute(value=A.Name(id=name), attr=attr)


def _enc(parts: list[tuple], uses: _Uses) -> A.expr:
    """A template as the string an emit slot takes: a `Constant` when
    nothing in it is interpolated, else a `JoinedStr`. `unparse` writes the
    quotes, the escapes and a literal brace doubled; nothing here does."""
    values: list = []
    for p in parts:
        if p[0] == "lit":
            if values and isinstance(values[-1], A.Constant):
                values[-1] = A.Constant(value=values[-1].value + p[1])
            else:
                values.append(A.Constant(value=p[1]))
            continue
        if p[0] == "param":
            uses.params.setdefault(p[1])
            ref = _field(uses.binding(p[1]), "val")
        elif p[0] == "row":
            uses.rows.add(p[1])
            ref = _field(p[1], p[2])
        else:                       # ("ref", binding, slot): the expansion's own
            ref = _field(p[1], p[2])
        values.append(A.FormattedValue(value=ref))
    if all(isinstance(v, A.Constant) for v in values):
        return A.Constant(value="".join(v.value for v in values))
    return A.JoinedStr(values=values)


def _str(s: str) -> A.Constant:
    return A.Constant(value=s)


def _pat(schema: str, binding: str | None = None, where=None,
         negated: bool = False) -> A.PatternClause:
    body = A.PatternBody(type=A.TypeName(name=schema), binding=binding, where=where)
    return A.PatternClause(pattern=A.Negated(body=body, parenthesised=False)
                           if negated else A.Simple(body=body))


def _eq(binding: str, slot: str, value) -> A.Compare:
    """`binding.slot == value`, `value` a string or a node."""
    rhs = _str(value) if isinstance(value, str) else value
    return A.Compare(left=_field(binding, slot), ops=[A.Eq()], comparators=[rhs])


def _line_of(nodes, default: int) -> int:
    """The buildfile line of one line of `unparse`'s text: the last node
    written on it that has a line, which is the innermost (`unparse`'s
    `line_map` lists the declaration first, then what is written on the line)."""
    for n in reversed(nodes):
        line = getattr(n, "lineno", None)
        if line is not None:
            return line
    return default


def _at(node, line: int):
    """`node` and every node under it that carries a location, at `line`."""
    for n in A.walk(node):
        if "lineno" in getattr(n, "_attributes", ()):
            n.lineno = line
    return node


def _lit_parts(s: str) -> list[tuple]:
    return [("lit", s)] if s else []


def _interpolated(parts: list[tuple]) -> bool:
    return any(p[0] != "lit" for p in parts)


# ── the expander ─────────────────────────────────────────────────────────────

class _Expander:
    def __init__(self, source: str, label: str, dsc: str | None = None) -> None:
        self.source = source
        self.label = label
        self.dsc = dsc
        self.lines = source.split("\n")
        self.frags: list[_Frag] = []
        # Each pattern clause waiting for a fragment's nodes, and the fragment.
        self.frag_uses: list[tuple[A.PatternClause, _Frag]] = []
        self.diags: list[Diag] = []
        self.stem = re.sub(r"[^A-Za-z0-9_]", "_", Path(label).stem) or "build"
        self.n = 0
        self.params: dict[str, tuple[str, str, str]] = {}
        self.param_lines: dict[int, tuple[str, str, str, str] | None] = {}
        self.filesets: dict[str, tuple[int, list[tuple]]] = {}
        self.fileset_used: set[str] = set()
        self.ds_schemas: dict[str, dict[str, str]] = {}
        self.tables: set[str] = set()
        self.literal_steps: dict[str, int] = {}
        self.graph_seen: set[str] = set()
        self.glob_facts: set[str] = set()
        # Buildunits. `units` is name -> its own param map, prescanned like
        # the file's; `cur_unit` is the scope a block is being expanded in, and
        # is None outside every buildunit — which is what makes buildunits
        # inert for a file that has none.
        self.units: dict[str, dict[str, tuple[str, str, str]]] = {}
        self.unit_lines: dict[str, int] = {}
        self.cur_unit: str | None = None
        self.imported: dict[str, int] = {}

    def err(self, code: str, line: int, col: int, message: str) -> None:
        self.diags.append(Diag(code, line, col, message))

    # ─────────────────────────────────────────────────────────────────────
    def run(self) -> Expansion:
        regions = self._regions()
        if not any(kind == "sugar" for kind, _, _ in regions):
            return Expansion(self.source, tuple(range(1, len(self.lines) + 1)),
                             frozenset(), {}, False, self.source, self.label)

        written = self._parse_ds(regions)
        for d in written:
            self._scan_ds(d)
        for kind, s, e in regions:
            if kind == "sugar":
                self._prescan(s, e)

        blocks = {s: self._block(s, e) for kind, s, e in regions if kind == "sugar"}

        for name, (line, _) in self.filesets.items():
            if name not in self.fileset_used:
                self.err("FILESET_UNUSED", line, 9,
                         f"fileset `{name}` is declared and no `reads` uses it")
        if self.diags:
            raise SugarError(self.label, self.diags, self.lines)
        self._parse_frags()
        if self.diags:
            raise SugarError(self.label, self.diags, self.lines)

        texts: list[str] = []
        lmap: list[int] = []
        gen: set[int] = set()
        decls: list = []
        sugar_lines: set[int] = set()

        def add(text: str, src: int, generated: bool) -> None:
            texts.append(text)
            lmap.append(src)
            if generated:
                gen.add(len(texts))

        for kind, s, e in regions:
            if kind == "ds":
                # The author's DS: its text as written, its nodes as parsed.
                for idx in range(s, e):
                    add(self.lines[idx], idx + 1, False)
                decls += [d for d in written if s < d.lineno <= e]
                continue
            sugar_lines.update(range(s + 1, e + 1))
            nodes = blocks[s]
            for i, node in enumerate(nodes):
                if i:
                    add("", node.lineno, True)
                text, where = A.unparse(node, line_map=True)
                for line, at in zip(text.rstrip("\n").split("\n"), where):
                    add(line, _line_of(at, node.lineno), True)
            decls += nodes
            if nodes:
                add("", s + 1, True)

        return Expansion("\n".join(texts), tuple(lmap), frozenset(gen),
                         dict(self.params), True, self.source, self.label,
                         tuple(decls), frozenset(sugar_lines))

    def _parse_ds(self, regions) -> list:
        """The DS the buildfile wrote, parsed, each node at its buildfile line.

        The sugar lines are blanked rather than removed, which is what keeps
        the lines: the parse sees the file with its sugar erased and nothing
        moved. A file whose DS regions hold no declaration is not parsed.
        """
        keep = [""] * len(self.lines)
        for kind, s, e in regions:
            if kind == "ds":
                keep[s:e] = self.lines[s:e]
        if not any(t.strip() and not t.lstrip().startswith("#") for t in keep):
            return []
        try:
            return list(A.parse("\n".join(keep), self.label,
                                dsc=_dsc(self.dsc)).body)
        except A.DSSyntaxError as e:
            raise DSError(self.label, e, self.lines) from None

    def _frag(self, text: str, line: int, col: int, at: int = 0) -> _Frag:
        f = _Frag(text, line, col, at)
        self.frags.append(f)
        return f

    def _use(self, frag: _Frag, line: int) -> A.PatternClause:
        """A pattern clause the fragment's nodes will fill (`_parse_frags`)."""
        clause = A.PatternClause(pattern=None)
        clause.lineno = line
        self.frag_uses.append((clause, frag))
        return clause

    def _parse_frags(self) -> None:
        """Every author pattern in the file, parsed in one `dsc` run.

        `ds_ast.parse` takes whole declarations, so each fragment is the one
        pattern of a rule of its own, five lines apiece; rule `i`'s pattern is
        line `5i + 2`, at column 4. The nodes then move to the buildfile line
        and column the author wrote them at, and each clause that uses a
        fragment gets a copy of its own.
        """
        if not self.frags:
            return
        src = "".join(f"rule bu_frag{i}:\n    {f.text}\n->\n    emit Graph logical\n\n"
                      for i, f in enumerate(self.frags))
        try:
            parsed = A.parse(src, self.label, dsc=_dsc(self.dsc))
        except A.DSSyntaxError as e:
            i = max(0, min(((e.lineno or 2) - 2) // 5, len(self.frags) - 1))
            f = self.frags[i]
            col = f.col + max((e.offset or 5) - 5 - f.at, 0) + 1
            self.err("PATTERN", f.line, col,
                     f"`{f.text[f.at:]}` is not a DS pattern: {e.msg}")
            return
        for f, rule in zip(self.frags, parsed.body):
            node = rule.lhs[0].pattern
            for n in A.walk(node):
                if getattr(n, "lineno", None) is not None:
                    n.lineno = f.line
                    if getattr(n, "end_lineno", None) is not None:
                        n.end_lineno = f.line
                    if getattr(n, "col_offset", None) is not None:
                        n.col_offset += f.col - f.at - 4
                    if getattr(n, "end_col_offset", None) is not None:
                        n.end_col_offset += f.col - f.at - 4
            f.node = node
        for clause, f in self.frag_uses:
            clause.pattern = copy.deepcopy(f.node)

    def _is_head(self, line: str) -> bool:
        if not line or line[0].isspace():
            return False
        word = line.split(" ", 1)[0].rstrip("\r")
        return word in HEADS and (len(line.rstrip("\r")) == len(word)
                                  or line[len(word)] == " ")

    def _regions(self) -> list[tuple[str, int, int]]:
        """Split into DS and sugar regions, as half-open line-index ranges."""
        lines, n = self.lines, len(self.lines)
        regions: list[tuple[str, int, int]] = []
        triple, depth, ds_start, i = False, 0, 0, 0
        while i < n:
            if not triple and depth == 0 and self._is_head(lines[i]):
                if ds_start < i:
                    regions.append(("ds", ds_start, i))
                j = i + 1
                while j < n and (not lines[j].strip() or lines[j][0] in " \t#"):
                    j += 1
                # trailing empty and comment lines go back to DS, so the
                # comment above the next DS rule stays with it.
                while j > i + 1 and (not lines[j - 1].strip()
                                     or lines[j - 1].lstrip(" \t").startswith("#")):
                    j -= 1
                regions.append(("sugar", i, j))
                i = ds_start = j
                continue
            triple, depth = _ds_scan(lines[i], triple, depth)
            i += 1
        if ds_start < n:
            regions.append(("ds", ds_start, n))
        return regions

    def _scan_ds(self, d) -> None:
        """Collect DS schemas (for `table`'s roles) and refuse `sugar__` rules,
        from the parsed declarations."""
        if isinstance(d, A.Rule) and d.name.startswith("sugar__"):
            self.err("RESERVED_RULE", d.lineno, 6,
                     f"`{d.name}`: rule names beginning `sugar__` are "
                     f"reserved for expanded step sugar")
        elif isinstance(d, A.Schema):
            self.ds_schemas[d.name] = {
                s.name: getattr(s.type, "name", s.type) for s in (d.slots or ())}

    # ─────────────────────────────────────────────────────────────────────
    def _entries(self, start: int, end: int) -> list[tuple[int, int, str]]:
        out = []
        for idx in range(start, end):
            text = self._nocr(idx)
            stripped = text.lstrip(" \t")
            if not stripped or stripped.startswith("#"):
                continue
            lead = text[: len(text) - len(stripped)]
            if "\t" in lead:
                self.err("TAB", idx + 1, lead.index("\t") + 1,
                         "indentation is spaces; DS refuses tabs ([LGRA.2.2.1])")
                continue
            out.append((idx + 1, len(lead), text))
        return out

    def _nocr(self, idx: int) -> str:
        text = self.lines[idx]
        if text.endswith("\r"):
            self.err("CR", idx + 1, len(text), "carriage return at end of line")
            return text[:-1]
        return text

    def _token(self, text: str, ln: int, i: int) -> tuple[_Tok | None, int]:
        n = len(text)
        if text[i] == '"':
            buf: list[str] = []
            j = i + 1
            while j < n:
                c = text[j]
                if c == '"':
                    return _Tok("".join(buf), False, ln, i + 1, j + 1), j + 1
                if c == "\\" and j + 1 < n:
                    e = text[j + 1]
                    if e in _ESC:
                        buf.append(_ESC[e])
                        j += 2
                        continue
                    k = _HEX.get(e)
                    h = text[j + 2: j + 2 + k] if k else ""
                    if k and len(h) == k and all(ch in "0123456789abcdefABCDEF" for ch in h):
                        try:
                            buf.append(chr(int(h, 16)))
                        except ValueError:
                            self.err("ESCAPE", ln, j + 1, f"`\\{e}{h}` is not a code point")
                        j += 2 + k
                        continue
                    self.err("ESCAPE", ln, j + 1,
                             f"unknown escape `\\{e}` in a quoted token ([LGRA.2.9.1])")
                    j += 2
                    continue
                buf.append(c)
                j += 1
            self.err("UNTERMINATED", ln, i + 1,
                     "a quoted token has no closing `\"` on its line")
            return None, n
        j = i
        while j < n and text[j] != " ":
            if text[j] == '"':
                self.err("QUOTE", ln, j + 1,
                         "a `\"` inside a bare token; quote the whole token")
            j += 1
        return _Tok(text[i:j], True, ln, i + 1, j), j

    def _tokens(self, text: str, ln: int, i: int,
                stop_at_where: bool = False) -> tuple[list[_Tok], str | None]:
        """Tokens from index `i`; `#` at a token's start ends the line.
        With `stop_at_where`, a bare `where` ends tokenizing and the rest of the
        line is returned raw."""
        toks: list[_Tok] = []
        n = len(text)
        while True:
            while i < n and text[i] == " ":
                i += 1
            if i >= n or text[i] == "#":
                return toks, None
            tok, i = self._token(text, ln, i)
            if tok is None:
                return toks, None
            if stop_at_where and tok.bare and tok.value == "where":
                return toks, text[i:].strip()
            toks.append(tok)

    def _template(self, s: str, ln: int, col: int, ctx: _Ctx) -> list[tuple]:
        """A template: literal text, `{name}` and `{row.field}` sites."""
        parts: list[tuple] = []
        lit: list[str] = []
        i = 0
        while i < len(s):
            c = s[i]
            if c == "{" and s.startswith("{{", i):
                lit.append("{")
                i += 2
                continue
            if c == "}" and s.startswith("}}", i):
                lit.append("}")
                i += 2
                continue
            if c == "{":
                m = _SITE.match(s, i)
                if m:
                    if lit:
                        parts.append(("lit", "".join(lit)))
                        lit = []
                    if m.group(2):
                        parts.append(("row", m.group(1), m.group(2)))
                        known = (ctx.var,) + ctx.extra_vars if ctx.var else ()
                        if not known:
                            self.err("ROW_OUTSIDE_EACH", ln, col + i,
                                     f"`{m.group(0)}` reads a row, and there is "
                                     f"no enclosing `each`")
                        elif m.group(1) not in known:
                            self.err("ROW_UNKNOWN", ln, col + i,
                                     f"`{m.group(0)}`: the enclosing `each` binds "
                                     f"{' and '.join('`' + k + '`' for k in known)}, "
                                     f"not `{m.group(1)}`")
                    else:
                        # a buildunit's interface is CLOSED. Inside one,
                        # `{x}` must name a `param x` that buildunit declares; it
                        # may not reach a top-level param, because that would be
                        # a back door around the binding its importer is required
                        # to supply, and the header would stop being the whole
                        # interface.
                        if (self.cur_unit is not None
                                and m.group(1) not in self.units.get(self.cur_unit, {})):
                            self.err("BUILDUNIT_UNDECLARED", ln, col + i,
                                     f"`{m.group(0)}` names no `param` of buildunit "
                                     f"`{self.cur_unit}`. A buildunit reads only its "
                                     f"own parameters — declare it and let the "
                                     f"`imports` block bind it")
                        parts.append(("param", m.group(1)))
                    i = m.end()
                    continue
            if c in "{}":
                self.err("BRACE", ln, col + i,
                         f"a lone `{c}`; interpolation is `{{name}}` or "
                         f"`{{row.field}}`, and a literal brace is written `{c}{c}`")
            lit.append(c)
            i += 1
        if lit:
            parts.append(("lit", "".join(lit)))
        return parts

    def _declared_template(self, s: str, ln: int, col: int, what: str) -> list[tuple]:
        """A template in a position whose only binding is file-global.

        `table` cells and `fileset` members are written where no row is in
        scope and, for a fileset, where the USE SITE is not known — a fileset is
        prescanned and expanded wherever a `reads` names it. A `param` is the
        one thing that means the same in all of those places, being
        file-global, so it is the one thing that resolves here.

        Declared only, unlike a `step` body. An
        undeclared `{NAME}` becomes a `Parameter` pattern, and a rule carrying
        one fires only under `-D NAME`. For a step that is the documented
        meaning — the step exists when you ask for it. For a table row it is a
        different thing: the row is DATA other rules join against, so a missing
        `-D` would not omit something the author asked for, it would silently
        shrink every join over that table, and quietly drop whatever the
        missing row would have built. So a declared `param`'s `Cfg` is allowed
        and an undeclared `Parameter` is BU_SUGAR_PARAM_UNDECLARED.

        A row reference is already refused by `_template` with no `each` in
        scope (ROW_OUTSIDE_EACH), which is the right answer and needs nothing
        here.
        """
        parts = self._template(s, ln, col, _Ctx())
        for p in parts:
            if p[0] == "param" and p[1] not in self.params:
                self.err("PARAM_UNDECLARED", ln, col,
                         f"`{{{p[1]}}}` in {what} must be declared with `param "
                         f"{p[1]} = …` in this file: an undeclared parameter "
                         f"exists only under `-D {p[1]}`, and a row that comes "
                         f"and goes with a flag is a join that silently shrinks")
        return parts

    def _block_doc(self, entries: list[tuple[int, int, str]], form: str
                   ) -> tuple[str | None, list[tuple[int, int, str]] | None]:
        """A block's docstring, when its first body line opens one, and the
        lines after it, or None for them when the docstring is not closed. A
        `\"\"\"` docstring may run over several lines, taken as written; a
        `"..."` one is one line, its escapes those of a quoted word."""
        if not entries:
            return None, entries
        ln, ind, text = entries[0]
        body = text[ind:].rstrip()
        if body.startswith('"""'):
            if body.endswith('"""') and len(body) >= 6:
                return body[3:-3], entries[1:]
            lines = [body]
            for k in range(1, len(entries)):
                lines.append(entries[k][2].rstrip())
                if lines[-1].endswith('"""'):
                    return "\n".join(lines)[3:-3], entries[k + 1:]
            self.err("UNTERMINATED", ln, ind + 1,
                     f"this `{form}`'s docstring is not closed by `\"\"\"`")
            return None, None
        if body.startswith('"'):
            toks, _ = self._tokens(text, ln, ind)
            if len(toks) == 1 and not toks[0].bare:
                return toks[0].value, entries[1:]
        return None, entries

    def _kwlines(self, entries: list[tuple[int, int, str]], head_indent: int) -> list[_KwLine]:
        if not entries:
            return []
        kw_indent = entries[0][1]
        if kw_indent <= head_indent:
            self.err("INDENT", entries[0][0], kw_indent + 1,
                     "a block's body is indented more than its head line")
            return []
        out: list[_KwLine] = []
        for ln, ind, text in entries:
            if ind == kw_indent:
                word = text[ind:].split(" ", 1)[0]
                if word == "run":
                    out.append(_KwLine("run", ln, ind + 1, [], text[ind + 3:].strip()))
                else:
                    toks, _ = self._tokens(text, ln, ind)
                    kw = toks[0].value if toks and toks[0].bare else ""
                    out.append(_KwLine(kw, ln, ind + 1, toks[1:]))
            elif ind > kw_indent and out:
                last = out[-1]
                if last.kw == "run":
                    last.raw = f"{last.raw} {text.strip()}".strip()
                else:
                    last.toks.extend(self._tokens(text, ln, ind)[0])
            else:
                self.err("INDENT", ln, ind + 1,
                         "indented less than this block's keyword lines")
        return out

    def _collect(self, kws: list[_KwLine], allowed: tuple[str, ...],
                 form: str) -> dict[str, list[_KwLine]]:
        got: dict[str, list[_KwLine]] = {}
        for k in kws:
            if k.kw not in allowed:
                if form.startswith("extend") and k.kw in _DEFINING:
                    self.err("EXTEND_DEFINES", k.line, k.col,
                             f"`{k.kw}` defines a step; `extend` only attaches to one")
                else:
                    self.err("KEYWORD", k.line, k.col,
                             f"`{k.kw}` is not a `{form}` keyword "
                             f"(expected one of: {', '.join(allowed)})")
                continue
            if k.kw in _ONCE and k.kw in got:
                self.err("REPEATED", k.line, k.col, f"`{k.kw}` may appear once")
                continue
            got.setdefault(k.kw, []).append(k)
        return got

    def _conds(self, toks: list[_Tok]) -> tuple[tuple[str, str], ...]:
        conds = []
        i = 0
        while i < len(toks):
            t = toks[i]
            if t.bare and t.value in ("when", "unless") and i + 1 < len(toks) \
                    and toks[i + 1].bare and _NAME.match(toks[i + 1].value):
                conds.append((t.value, toks[i + 1].value))
                i += 2
                continue
            self.err("HEADER", t.line, t.col,
                     f"`{t.value}`: expected `when NAME` or `unless NAME`")
            return tuple(conds)
        return tuple(conds)

    # prescan: params and filesets are file-global ─────────────
    def _groups(self, entries):
        """A block body split into (head, its deeper lines) at the body indent.

        `each` does this inline for its nested `step`/`extend`/`row`; a
        `buildunit` needs the same shape for the whole-block forms it contains,
        so the logic is named once here rather than written twice.
        """
        if not entries:
            return []
        kw_indent = entries[0][1]
        groups: list[tuple[tuple[int, int, str], list]] = []
        for ent in entries:
            if ent[1] == kw_indent:
                groups.append((ent, []))
            elif ent[1] > kw_indent and groups:
                groups[-1][1].append(ent)
            else:
                self.err("INDENT", ent[0], ent[1] + 1,
                         "indented less than this block's body")
        return groups

    def _schema_ref(self, name: str) -> str:
        """A schema NAME as written, resolved to the name the DS carries.

        Scoped to the buildunit if one declared a `table` of that name; global
        otherwise, so a buildunit may still pattern over a schema the file or
        the scheduler declares (`Step`, `Proto`, `GlobMatch`).
        """
        if self.cur_unit is None:
            return name
        scoped = f"{self.cur_unit}__{name}"
        return scoped if scoped in self.tables else name

    def _unit_head(self, head: str, s: int, declaring: bool = False) -> str | None:
        """`buildunit NAME`, validated. None on a bad header.

        `declaring` is the prescan, which is the one pass that may report a
        duplicate: the expansion pass sees the same header a second time and
        would otherwise report every buildunit as a redeclaration of itself.
        """
        toks, _ = self._tokens(head, s + 1, 0)
        if len(toks) != 2 or not toks[1].bare or not _NAME.match(toks[1].value):
            self.err("HEADER", s + 1, 1, "expected `buildunit NAME`")
            return None
        name = toks[1].value
        if declaring and name in self.units:
            self.err("BUILDUNIT_DUPLICATE", s + 1, toks[1].col,
                     f"buildunit `{name}` is already declared on line "
                     f"{self.unit_lines[name]}")
            return None
        return name

    def _prescan(self, s: int, e: int) -> None:
        head = self._nocr(s)
        word = head.split(" ", 1)[0]
        if word == "buildunit":
            # A buildunit's params are prescanned into ITS map, not the file's:
            # that is the scope, and it is why two buildunits may both
            # declare `cc` where two files may not.
            name = self._unit_head(head, s, declaring=True)
            if name is None:
                return
            self.units[name] = {}
            self.unit_lines[name] = s + 1
            outer, self.cur_unit = self.cur_unit, name
            for (hln, hind, htext), body in self._groups(self._entries(s + 1, e)):
                inner = htext[hind:].split(" ", 1)[0]
                if inner == "buildunit":
                    self.err("NESTED", hln, hind + 1,
                             "a `buildunit` may not contain a `buildunit`: the "
                             "namespace is flat, so a scoped name is a pair")
                elif inner == "param":
                    toks, _ = self._tokens(htext, hln, hind)
                    self.param_lines[hln - 1] = self._param(toks, hln)
            self.cur_unit = outer
            return
        if word == "param":
            toks, _ = self._tokens(head, s + 1, 0)
            self.param_lines[s] = self._param(toks, s + 1)
        elif word == "fileset":
            toks, _ = self._tokens(head, s + 1, 0)
            if len(toks) != 2 or not toks[1].bare or not _NAME.match(toks[1].value):
                self.err("HEADER", s + 1, 1, "expected `fileset NAME`")
                return
            name = toks[1].value
            if name in self.filesets:
                self.err("HEADER", s + 1, toks[1].col,
                         f"fileset `{name}` is already declared on line "
                         f"{self.filesets[name][0]}")
                return
            members = []
            entries = self._entries(s + 1, e)
            for ln, ind, text in entries:
                for t in self._tokens(text, ln, ind)[0]:
                    members.append((t, ln))
            if not members:
                self.err("HEADER", s + 1, 1, f"fileset `{name}` has no members")
            self.filesets[name] = (s + 1, members)

    def _param(self, toks: list[_Tok], ln: int) -> tuple[str, str, str, str] | None:
        # `param NAME` with NO `=` is a REQUIRED parameter, and is legal
        # only inside a buildunit. It emits no ParamDefault of its own: the
        # importing `imports` block is what gives it a value.
        # At file scope `param NAME` with no `=` is not this form, because a
        # top-level param IS the file's `-D` surface and an undeclared `{x}` already means required
        # without a declaration saying so.
        if (self.cur_unit is not None and len(toks) == 2 and toks[1].bare
                and _NAME.match(toks[1].value)):
            name = toks[1].value
            if name in self.units[self.cur_unit]:
                self.err("PARAM_DUPLICATE", ln, toks[1].col,
                         f"param `{name}` is already declared in buildunit "
                         f"`{self.cur_unit}`")
                return None
            self.units[self.cur_unit][name] = (None, "", "")
            return (name, None, "", "")
        ok = (len(toks) >= 4 and toks[1].bare and _NAME.match(toks[1].value)
              and toks[2].bare and toks[2].value == "=")
        if not ok:
            self.err("HEADER", ln, 1,
                     "expected `param NAME = VALUE [prefix VALUE] [suffix VALUE]`"
                     + ("" if self.cur_unit is None else " or `param NAME`"))
            return None
        name, value = toks[1].value, toks[3].value
        extra = {"prefix": "", "suffix": ""}
        rest = toks[4:]
        order = ["prefix", "suffix"]
        while rest:
            if len(rest) < 2 or not rest[0].bare or rest[0].value not in order:
                self.err("HEADER", ln, rest[0].col,
                         f"`{rest[0].value}`: expected `prefix VALUE` then `suffix VALUE`")
                return None
            order = order[order.index(rest[0].value) + 1:]
            extra[rest[0].value] = rest[1].value
            rest = rest[2:]
        # THE SCOPE, in two lines: inside a buildunit the declaration lands in
        # that buildunit's map, so two buildunits may both declare `cc` — which
        # two files may not, and BU_SUGAR_PARAM_CONFLICT exists to say so.
        scope = self.params if self.cur_unit is None else self.units[self.cur_unit]
        where = "this file" if self.cur_unit is None else f"buildunit `{self.cur_unit}`"
        if name in scope:
            self.err("PARAM_DUPLICATE", ln, toks[1].col,
                     f"param `{name}` is already declared in {where}")
            return None
        scope[name] = (value, extra["prefix"], extra["suffix"])
        return (name, value, extra["prefix"], extra["suffix"])

    # ─────────────────────────────────────────────────────────────────
    def _next_name(self) -> str:
        self.n += 1
        return f"sugar__{self.stem}__{self.n}"

    def _block(self, s: int, e: int) -> list:
        """The declarations one block expands to, as nodes."""
        head = self._nocr(s)
        word = head.split(" ", 1)[0]
        entries = self._entries(s + 1, e)
        ln = s + 1
        if word == "step":
            return self._step(head, ln, 0, entries, _Ctx())
        if word == "extend":
            return self._extend(head, ln, 0, entries, _Ctx(), top=True)
        if word == "each":
            return self._each(head, ln, entries)
        if word == "table":
            return self._table(head, ln, entries)
        if word == "param":
            return self._param_rule(ln, entries)
        if word == "graph":
            return self._graph(head, ln, entries)
        if word == "fileset":
            return []
        if word == "buildunit":
            return self._buildunit(head, s, e)
        if word == "imports":
            return self._imports(ln, entries)
        raise AssertionError(word)

    def _sub_block(self, hln: int, hind: int, htext: str,
                   body) -> list:
        """One whole-block form written inside a `buildunit`.

        The forms are the file's own, at the buildunit's body indentation rather
        than column 0 — so "top level only" means "top level of a file OR of a
        buildunit".
        """
        word = htext[hind:].split(" ", 1)[0]
        if word == "step":
            return self._step(htext, hln, hind, body, _Ctx())
        if word == "extend":
            return self._extend(htext, hln, hind, body, _Ctx(), top=True)
        if word == "each":
            return self._each(htext, hln, body, indent=hind)
        if word == "table":
            return self._table(htext, hln, body, indent=hind)
        if word == "param":
            return self._param_rule(hln, body, indent=hind)
        if word == "graph":
            return self._graph(htext, hln, body, indent=hind)
        if word == "buildunit":
            return []                      # already reported by the prescan
        self.err("HEADER", hln, hind + 1,
                 f"`{word}` is not a form a `buildunit` may contain")
        return []

    def _buildunit(self, head: str, s: int, e: int) -> list:
        """A named scope. It emits nothing of its own.

        Everything a buildunit produces is produced by the blocks inside it; the
        header only says which names those blocks' params and tables are scoped
        under. That is why this returns its children's rules concatenated and
        adds nothing between them.
        """
        name = self._unit_head(head, s)
        entries = self._entries(s + 1, e)
        if name is None or name not in self.units:
            return []
        if not entries:
            self.err("HEADER", s + 1, 1, f"`buildunit {name}` has no body")
            return []
        outer, self.cur_unit = self.cur_unit, name
        rules: list = []
        for (hln, hind, htext), body in self._groups(entries):
            rules.extend(self._sub_block(hln, hind, htext, body))
        self.cur_unit = outer
        return rules

    def _imports(self, ln: int, entries) -> list:
        """`imports` — bind each named buildunit's parameters.

        Plural, and a block. The DS region's singular `import` resolves a file
        stem; this resolves a buildunit name. Two tokens, two namespaces, so
        there is no precedence rule and no shadowing.

        What a binding EMITS is the buildunit's `ParamDefault`, carrying the
        importer's value: the buildunit declared `param version` and no default,
        so the only fact on `pyds_wheel.version` is the one made here. The value
        is a template in the IMPORTER's scope, so `version {version}` threads a
        top-level param — bound by an ordinary `-D` — through to the buildunit
        without `-D` ever naming a scoped key.
        """
        if not entries:
            self.err("HEADER", ln, 1, "`imports` names no buildunit")
            return []
        rules: list = []
        for (hln, hind, htext), body in self._groups(entries):
            toks, _ = self._tokens(htext, hln, hind)
            if len(toks) != 1 or not toks[0].bare or not _NAME.match(toks[0].value):
                self.err("HEADER", hln, hind + 1,
                         "expected a buildunit name, alone on its line")
                continue
            name = toks[0].value
            if name in self.imported:
                # a buildunit is IMPORTED, not called. Its step ids are
                # global, so a second import would emit them twice.
                self.err("BUILDUNIT_DUPLICATE", hln, hind + 1,
                         f"buildunit `{name}` is already imported on line "
                         f"{self.imported[name]}; a buildunit is imported once, "
                         f"not instantiated")
                continue
            self.imported[name] = hln
            if name not in self.units:
                self.err("BUILDUNIT_UNKNOWN", hln, hind + 1,
                         f"no `buildunit {name}` in this file")
                continue
            bound = set()
            for bln, bind, btext in body:
                btoks, _ = self._tokens(btext, bln, bind)
                if not btoks or not btoks[0].bare or not _NAME.match(btoks[0].value):
                    self.err("HEADER", bln, bind + 1,
                             "expected `PARAM VALUE` inside an `imports` entry")
                    continue
                pname = btoks[0].value
                if pname not in self.units[name]:
                    self.err("BUILDUNIT_UNKNOWN", bln, bind + 1,
                             f"buildunit `{name}` declares no `param {pname}`")
                    continue
                if len(btoks) < 2:
                    self.err("HEADER", bln, bind + 1,
                             f"`{pname}` is bound to nothing")
                    continue
                bound.add(pname)
                # The value is read in the IMPORTER's scope — cur_unit is None
                # here — so `{version}` is the file's own top-level param.
                uses = _Uses(self.cur_unit)
                parts: list[tuple] = []
                for t in btoks[1:]:
                    if parts:
                        parts.append(("lit", " "))
                    parts.extend(self._template(t.value, bln, t.col, _Ctx()))
                slots = [("name", _str(f"{name}.{pname}")),
                         ("val", _enc(parts, uses)),
                         ("prefix", _str("")), ("suffix", _str(""))]
                rules.append(self._rule(
                    self._next_name(),
                    self._patterns(_Ctx(), uses, graph=True),
                    [self._emit("ParamDefault", slots, bln)], bln))
            required = {p for p, v in self.units[name].items() if v[0] is None}
            missing = sorted(required - bound)
            if missing:
                self.err("BUILDUNIT_UNBOUND", hln, hind + 1,
                         f"buildunit `{name}` needs "
                         f"{', '.join('`' + m + '`' for m in missing)} bound here. "
                         f"A buildunit's parameters are required and do not fall "
                         f"through to a top-level `-D`")
        return rules

    def _rule(self, name: str, pats: list, emits: list, head_ln: int,
              doc: str | None = None) -> A.Rule:
        for p in pats:
            if getattr(p, "lineno", None) is None:
                _at(p, head_ln)
        rule = A.Rule(name=name, docstring=doc, lhs=pats, actions=emits)
        rule.lineno = head_ln
        return rule

    def _patterns(self, ctx: _Ctx, uses: _Uses, graph: bool,
                  keep: tuple[str, ...] = ()) -> list:
        """A generated rule's patterns: the row it stands for (a `Step`,
        `Stamp`, `GlobMatch`, table schema or `Graph`), the `with` patterns,
        the `when`/`unless` conditions, and a `Cfg` or `Parameter` for each
        param it reads."""
        pats: list = []
        if ctx.every_step:
            pats.append(_pat("Step", "bu_s"))
        elif ctx.every_stamp:
            pats.append(_pat("Stamp", "bu_s"))
        elif ctx.glob is not None:
            # BOUND ONLY WHERE IT IS READ. DS refuses a pattern binding nothing
            # references ([LGRA.8.6]), and a block's `extend` may use the row
            # while its sibling `row` does not — so the binding takes the
            # author's name when this rule reads it and `bu_m` when it does not,
            # which the `where` always references either way.
            b = ctx.var if ctx.var in uses.rows else "bu_m"
            pats.append(_pat("GlobMatch", b, _eq(b, "pattern", ctx.glob)))
        elif ctx.schema:
            if ctx.where:
                pats.append(self._use(ctx.where, ctx.where.line))
            elif ctx.var in uses.rows:
                pats.append(_pat(ctx.schema, ctx.var))
            else:
                pats.append(_pat(ctx.schema))
        elif graph:
            pats.append(_pat("Graph"))
        # the `with` patterns, in written order, after the row and before
        # the CONDs: they qualify the row, and a reader follows the same order
        # the author wrote.
        pats.extend(self._use(f, f.line) for f in ctx.extra)
        for kind, name in ctx.conds:
            b = f"bu_{kind}_{name}"
            pats.append(_pat("Parameter", b, _eq(b, "name", name),
                             negated=kind == "unless"))
        for name in list(uses.params) + [k for k in keep if k not in uses.params]:
            # Inside a buildunit the declaration is the buildunit's, and
            # a buildunit's param ALWAYS has one — an undeclared `{x}` there is
            # refused by `_template`, because the interface must be readable off
            # the header. So the pattern is always `Cfg`, never the required
            # `Parameter`: `-D` cannot reach into a buildunit at all.
            if uses.unit is not None:
                scope = self.units.get(uses.unit, {})
            else:
                scope = self.params
            schema = "Cfg" if name in scope else "Parameter"
            b, key = uses.binding(name), uses.fact_name(name)
            pats.append(_pat(schema, b, _eq(b, "name", key)))
        return pats

    def _emit(self, schema: str, slots: list[tuple[str, object]], ln: int) -> A.Emit:
        args = [A.keyword(arg="logical")] + [A.keyword(arg=k, value=v) for k, v in slots]
        return _at(A.Emit(schema=A.TypeName(name=schema), args=args), ln)

    # — reads —
    def _reads(self, lines: list[_KwLine], ctx: _Ctx):
        """Returns (literals, globs): literals as (parts, line) and
        globs as ("lit", pattern, line) or ("row", var, field, line), each
        de-duplicated in first-seen order."""
        literals: list[tuple[list[tuple], int]] = []
        globs: list[tuple] = []
        seen_lit: set = set()
        seen_glob: set = set()

        def add_lit(parts, line):
            key = tuple(parts)
            if key not in seen_lit:
                seen_lit.add(key)
                literals.append((parts, line))

        def add_glob(g):
            key = g[:-1]
            if key not in seen_glob:
                seen_glob.add(key)
                globs.append(g)

        def member(tok: _Tok, line: int, literal_only: bool, stack: tuple[str, ...]):
            v = tok.value
            # `@NAME/path` is a file in a named root, not a fileset: a
            # fileset's name has no `/`. It is a path like any other from here.
            if tok.bare and v.startswith("@") and len(v) > 1 and "/" not in v:
                name = v[1:]
                if name not in self.filesets:
                    self.err("FILESET_UNKNOWN", line, tok.col, f"no `fileset {name}` in this file")
                    return
                if name in stack:
                    self.err("FILESET_CYCLE", line, tok.col,
                             f"fileset cycle: {' -> '.join(stack + (name,))}")
                    return
                self.fileset_used.add(name)
                for mtok, mline in self.filesets[name][1]:
                    member(mtok, mline, True, stack + (name,))
                return
            if tok.bare and _GLOB_CHARS & set(v):
                if "{" in v or "}" in v:
                    if literal_only:
                        add_glob(("lit", v, line))
                        return
                    self.err("GLOB_COMPOSITE", line, tok.col,
                             "a glob pattern cannot interpolate: a DS `where` "
                             "string is not interpolation-eligible ([LGRA.2.9.6.8])")
                    return
                add_glob(("lit", v, line))
                return
            if literal_only:
                # A fileset MEMBER, reached through `@name`. A plain
                # member becomes a `Consumes product:` slot, which interpolates,
                # so a declared `{param}` resolves — the glob branch above is
                # the one that cannot, because a glob lands in a DS `where`
                # string ([LGRA.2.9.6.8]) and that is not a position sugar can
                # fix. Declared only, and no row: a fileset is prescanned and
                # expanded at whatever `reads` names it, so a file-global
                # parameter is the only thing that means the same at every use.
                add_lit(self._declared_template(v, line, tok.col, "a fileset"), line)
            else:
                add_lit(self._template(v, line, tok.col, ctx), line)

        for k in lines:
            toks = k.toks
            if not toks:
                self.err("HEADER", k.line, k.col, "`reads` needs at least one item")
            i = 0
            while i < len(toks):
                t = toks[i]
                if t.bare and t.value == "glob":
                    if i + 1 >= len(toks):
                        self.err("HEADER", k.line, t.col, "`glob` needs a pattern")
                        break
                    p = toks[i + 1]
                    if "{" not in p.value and "}" not in p.value:
                        add_glob(("lit", p.value, k.line))
                    else:
                        parts = self._template(p.value, k.line, p.col, ctx)
                        if len(parts) == 1 and parts[0][0] == "row":
                            add_glob(("row", parts[0][1], parts[0][2], k.line))
                        else:
                            self.err("GLOB_COMPOSITE", k.line, p.col,
                                     "a glob from a row must be exactly one "
                                     "`{row.field}`: a DS `where` string is not "
                                     "interpolation-eligible ([LGRA.2.9.6.8])")
                    i += 2
                    continue
                member(t, k.line, False, ())
                i += 1
        return literals, globs

    def _one_tok(self, k: _KwLine, n: int) -> list[_Tok] | None:
        if len(k.toks) != n:
            self.err("HEADER", k.line, k.col,
                     f"`{k.kw}` takes {n} token{'s' if n != 1 else ''}")
            return None
        return k.toks

    def _attach(self, got: dict[str, list[_KwLine]], ctx: _Ctx, target: list[tuple],
                uses: _Uses, emits: list, outputs_first: list, stamp_line: int | None):
        """Output, Stamp, Workdir, Env, Capture, Report, Consumes, Glob.
        Returns the globs, for `_glob_rules`."""
        tgt = lambda: _enc(target, uses)            # noqa: E731
        emits.extend(outputs_first)
        for k in got.get("makes", []):
            toks = k.toks
            if not toks:
                self.err("HEADER", k.line, k.col, "`makes` needs at least one output")
                continue
            if len(toks) == 3 and toks[1].bare and toks[1].value == "=":
                name = self._template(toks[0].value, k.line, toks[0].col, ctx)
                path = self._template(toks[2].value, k.line, toks[2].col, ctx)
                emits.append(self._emit("Output", [("name", _enc(name, uses)),
                                                   ("step", tgt()),
                                                   ("pathname", _enc(path, uses))], k.line))
                continue
            for t in toks:
                if t.bare and t.value == "=":
                    self.err("HEADER", k.line, t.col,
                             "`makes NAME = PATH` takes exactly those three tokens")
                    break
                p = self._template(t.value, k.line, t.col, ctx)
                emits.append(self._emit("Output", [("name", _enc(p, uses)), ("step", tgt()),
                                                   ("pathname", _enc(p, uses))], k.line))
        if stamp_line is not None:
            emits.append(self._emit("Stamp", [("step", tgt())], stamp_line))
        for k in got.get("cwd", []):
            toks = self._one_tok(k, 1)
            if toks:
                d = self._template(toks[0].value, k.line, toks[0].col, ctx)
                emits.append(self._emit("Workdir", [("step", tgt()), ("dir", _enc(d, uses))], k.line))
        for k in got.get("env", []):
            toks = self._one_tok(k, 1)
            if not toks:
                continue
            name, eq, value = toks[0].value.partition("=")
            if not eq or not _NAME.match(name):
                self.err("HEADER", k.line, toks[0].col, "`env` takes one `NAME=VALUE` token")
                continue
            v = self._template(value, k.line, toks[0].col + len(name) + 1, ctx)
            emits.append(self._emit("Env", [("step", tgt()), ("name", _enc(_lit_parts(name), uses)),
                                            ("val", _enc(v, uses))], k.line))
        for stream in ("stdout", "stderr"):
            for k in got.get(stream, []):
                toks = self._one_tok(k, 1)
                if toks:
                    o = self._template(toks[0].value, k.line, toks[0].col, ctx)
                    emits.append(self._emit("Capture", [("step", tgt()), ("stream", _str(stream)),
                                                        ("output", _enc(o, uses))], k.line))
        for k in got.get("report", []):
            toks = self._one_tok(k, 2)
            if toks:
                f = self._template(toks[0].value, k.line, toks[0].col, ctx)
                o = self._template(toks[1].value, k.line, toks[1].col, ctx)
                emits.append(self._emit("Report", [("step", tgt()), ("format", _enc(f, uses)),
                                                   ("output", _enc(o, uses))], k.line))
        literals, globs = self._reads(got.get("reads", []), ctx)
        for parts, line in literals:
            emits.append(self._emit("Consumes", [("step", tgt()), ("product", _enc(parts, uses))], line))
        for g in globs:
            if g[0] == "lit":
                emits.append(self._emit("Glob", [("pattern", _str(g[1]))], g[-1]))
            else:
                emits.append(self._emit("Glob", [("pattern", _enc([("row", g[1], g[2])], uses))], g[-1]))
        return globs

    def _glob_rules(self, base: str, ctx: _Ctx, target: list[tuple], parent: _Uses,
                    globs: list[tuple], head_ln: int, doc: str | None = None) -> list:
        """The rules a `reads glob` expands to: one per glob, matching each
        `GlobMatch` into a `Consumes` of the step."""
        rules = []
        required = tuple(p for p in parent.params if p not in self.params)
        for k, g in enumerate(globs, 1):
            uses = _Uses(self.cur_unit)
            product = _enc([("ref", "bu_m", "name")], uses)
            emit = self._emit("Consumes", [("step", _enc(target, uses)), ("product", product)], g[-1])
            if g[0] == "lit":
                match = _pat("GlobMatch", "bu_m", _eq("bu_m", "pattern", g[1]))
            else:
                uses.rows.add(g[1])
                match = _pat("GlobMatch", "bu_m", _eq("bu_m", "pattern", _field(g[1], g[2])))
            pats = self._patterns(ctx, uses, graph=False, keep=required) + [match]
            rules.append(self._rule(f"{base}__glob{k}", pats, [emit], head_ln, doc))
        return rules

    # — step —
    def _head(self, text: str, ln: int, indent: int, where: bool = False):
        return self._tokens(text, ln, indent, stop_at_where=where)

    def _step(self, head: str, ln: int, indent: int,
              entries: list[tuple[int, int, str]], ctx: _Ctx) -> list:
        toks, _ = self._head(head, ln, indent)
        if len(toks) < 2:
            self.err("HEADER", ln, indent + 1, "expected `step ID [when NAME|unless NAME]...`")
            return []
        idtok = toks[1]
        ctx = replace(ctx, conds=ctx.conds + self._conds(toks[2:]))
        id_parts = self._template(idtok.value, ln, idtok.col, ctx)
        if not _interpolated(id_parts):
            prev = self.literal_steps.get(idtok.value)
            if prev is not None:
                self.err("DUPLICATE_STEP", ln, idtok.col,
                         f"step `{idtok.value}` is already declared on line {prev}")
            else:
                self.literal_steps[idtok.value] = ln

        doc, entries = self._block_doc(entries, "step")
        if entries is None:
            return []
        got = self._collect(self._kwlines(entries, indent), _STEP_KWS, "step")
        if "run" not in got or not got["run"][0].raw:
            where_ = got["run"][0] if "run" in got else None
            self.err("NO_RUN", where_.line if where_ else ln,
                     where_.col if where_ else idtok.col,
                     "a step needs `run` with a command")
            return []
        run = got["run"][0]
        uses = _Uses(self.cur_unit)
        name = self._next_name()

        argv = self._template(run.raw, run.line, run.col + 4, ctx)
        if "tool" in got:
            t = self._one_tok(got["tool"][0], 1)
            tool = self._template(t[0].value, t[0].line, t[0].col, ctx) if t else []
        else:
            tool = self._template(run.raw.split(" ", 1)[0], run.line, run.col + 4, ctx)
        slots = [("id", _enc(id_parts, uses)), ("tool", _enc(tool, uses))]
        if "require" in got:
            k = got["require"][0]
            if not k.toks:
                self.err("HEADER", k.line, k.col, "`require` needs at least one capability")
            parts: list[tuple] = []
            for i, t in enumerate(k.toks):
                if i:
                    parts.append(("lit", " "))
                parts.extend(self._template(t.value, k.line, t.col, ctx))
            slots.append(("require", _enc(parts, uses)))
        if "effect" in got:
            k = got["effect"][0]
            t = self._one_tok(k, 1)
            if t and t[0].value not in ("pure", "external"):
                self.err("EFFECT", k.line, t[0].col, "`effect` is `pure` or `external`")
            elif t:
                slots.append(("effect", _str(t[0].value)))
        slots.append(("argv", _enc(argv, uses)))
        emits = [self._emit("Step", slots, run.line)]

        stamp_line = None
        first: list = []
        if "stamp" in got:
            k = got["stamp"][0]
            if k.toks:
                self.err("HEADER", k.line, k.col, "`stamp` takes no arguments")
            stamp_line = k.line
            if "makes" not in got:
                first = [self._emit("Output", [("name", _enc(id_parts, uses)),
                                               ("step", _enc(id_parts, uses)),
                                               ("pathname", _enc(id_parts, uses))], k.line)]
        globs = self._attach(got, ctx, id_parts, uses, emits, first, stamp_line)
        rule = self._rule(name, self._patterns(ctx, uses, graph=True), emits, ln, doc)
        return [rule] + self._glob_rules(name, ctx, id_parts, uses, globs, ln, doc)

    # — extend —
    def _extend(self, head: str, ln: int, indent: int, entries, ctx: _Ctx,
                top: bool) -> list:
        toks, _ = self._head(head, ln, indent)
        every_word = (toks[2].value if len(toks) >= 3 and toks[1].bare
                      and toks[1].value == "every" and toks[2].bare else None)
        every = every_word in ("step", "stamp")
        if every:
            if not top:
                self.err("NESTED", ln, indent + 1,
                         f"`extend every {every_word}` is top level only")
                return []
            # `every stamp` attaches to the receipt steps and nothing else. Its
            # pattern binds `Stamp`, whose slot is `step` — so the target is
            # `{bu_s.step}` where `every step` reads `{bu_s.id}`.
            stamp = every_word == "stamp"
            ctx = _Ctx(every_step=not stamp, every_stamp=stamp,
                       conds=self._conds(toks[3:]))
            target: list[tuple] = [("ref", "bu_s", "step" if stamp else "id")]
            allowed, form = _EVERY_KWS, f"extend every {every_word}"
        else:
            if len(toks) < 2:
                self.err("HEADER", ln, indent + 1, "expected `extend ID` or `extend every step`")
                return []
            ctx = replace(ctx, conds=ctx.conds + self._conds(toks[2:]))
            target = self._template(toks[1].value, ln, toks[1].col, ctx)
            allowed, form = _EXTEND_KWS, "extend"
        doc, entries = self._block_doc(entries, form)
        if entries is None:
            return []
        got = self._collect(self._kwlines(entries, indent), allowed, form)
        if not got:
            self.err("HEADER", ln, indent + 1, "`extend` attaches nothing")
            return []
        uses = _Uses(self.cur_unit)
        name = self._next_name()
        emits: list = []
        globs = self._attach(got, ctx, target, uses, emits, [], None)
        rule = self._rule(name, self._patterns(ctx, uses, graph=not every), emits, ln, doc)
        return [rule] + self._glob_rules(name, ctx, target, uses, globs, ln, doc)

    # — each —
    def _each(self, head: str, ln: int, entries, indent: int = 0) -> list:
        toks, where = self._head(head, ln, indent, where=True)
        glob_form = len(toks) >= 2 and toks[1].bare and toks[1].value == "glob"
        if glob_form:
            # `each glob PATTERN VAR`. `glob` is lowercase and a SCHEMA is
            # not, so the two headers cannot be confused.
            ok = (len(toks) >= 4 and toks[2].bare and toks[3].bare
                  and _NAME.match(toks[3].value))
            if not ok:
                self.err("HEADER", ln, 1,
                         "expected `each glob PATTERN VAR [when NAME|unless NAME]...`")
                return []
            pattern, var, rest = toks[2].value, toks[3].value, toks[4:]
            if "{" in pattern or "}" in pattern:
                # The pattern lands in a DS `where` string, which is not
                # interpolation-eligible ([LGRA.2.9.6.8]) — the same reason
                # `reads` refuses a composite glob.
                self.err("GLOB_COMPOSITE", ln, toks[2].col,
                         "an `each glob` pattern is literal: a DS `where` "
                         "string is not interpolation-eligible ([LGRA.2.9.6.8])")
                return []
            # No metacharacter is required. A pattern without `*`, `?` or `[`
            # is accepted, as `reads glob FILE` accepts one (it asks only that
            # it not be composite).
            #
            # Such a header is not a `reads`: a graph may glob one file so that
            # a `-D` switches that source in and out by the mechanism every
            # other source in the file uses, where a `reads` would consume it
            # unconditionally.
            schema = None
        else:
            if (len(toks) < 3 or not toks[1].bare or not _SCHEMA.match(toks[1].value)
                    or not toks[2].bare or not _NAME.match(toks[2].value)):
                self.err("HEADER", ln, 1,
                         "expected `each SCHEMA VAR [when NAME|unless NAME]... [where EXPR]`"
                         " or `each glob PATTERN VAR`")
                return []
            pattern, schema, var, rest = (None, self._schema_ref(toks[1].value),
                                          toks[2].value, toks[3:])
        if var.startswith("bu_"):
            self.err("RESERVED_VAR", ln, toks[2].col,
                     "row variables beginning `bu_` are reserved for expansion")
        if where is not None and not where:
            self.err("HEADER", ln, 1, "`where` needs an expression")
        if where and glob_form:
            # A GlobMatch row already carries a `where` comparing the pattern;
            # a second one would have to be conjoined into it, and `with` is the
            # form that says so.
            self.err("HEADER", ln, 1,
                     "`each glob` takes no `where` — its row pattern already has "
                     "one; add `with` for a further pattern")
            return []
        row = None
        if where:
            # The author's `where`, parsed as the row pattern it qualifies: the
            # expression's nodes land on this line, at the column it starts.
            prefix = f"{schema} {var} where "
            row = self._frag(prefix + where, ln, head.rfind(where), len(prefix))
        ctx = _Ctx(schema=schema, var=var, where=row,
                   conds=self._conds(rest), glob=pattern)
        if not entries:
            self.err("HEADER", ln, 1, "`each` has no body")
            return []
        kw_indent = entries[0][1]
        groups: list[tuple[tuple[int, int, str], list]] = []
        for e in entries:
            if e[1] == kw_indent:
                groups.append((e, []))
            elif e[1] > kw_indent and groups:
                groups[-1][1].append(e)
            else:
                self.err("INDENT", e[0], e[1] + 1, "indented less than this block's body")

        # `with` lines come first, and every nested block gets them.
        extra: list[_Frag] = []
        extra_vars: list[str] = []
        seen_block = False
        for (hln, hind, htext), body in groups:
            if htext[hind:].split(" ", 1)[0] != "with":
                seen_block = True
                continue
            if seen_block:
                self.err("HEADER", hln, hind + 1,
                         "`with` lines come before the blocks they apply to")
                continue
            if body:
                self.err("HEADER", body[0][0], body[0][1] + 1, "`with` takes no body")
            pat, bound = self._with(htext, hln, hind)
            if pat:
                extra.append(pat)
            if bound:
                extra_vars.append(bound)
        ctx = replace(ctx, extra=tuple(extra), extra_vars=tuple(extra_vars))

        rules: list = []
        if glob_form and pattern not in self.glob_facts:
            # The Glob fact itself, once per pattern per file however many blocks
            # name it: `Glob` is keyed by pattern, so a duplicate emit would be
            # the same fact, but one rule reads better than three.
            self.glob_facts.add(pattern)
            rules.append(self._rule(
                self._next_name(), [_pat("Graph")],
                [self._emit("Glob", [("pattern", _str(pattern))], ln)],
                ln))
        for (hln, hind, htext), body in groups:
            word = htext[hind:].split(" ", 1)[0]
            if word == "with":
                continue
            if word == "step":
                rules += self._step(htext, hln, hind, body, ctx)
            elif word == "extend":
                rules += self._extend(htext, hln, hind, body, ctx, top=False)
            elif word == "row":
                rules += self._row(htext, hln, hind, body, ctx)
            else:
                self.err("NESTED", hln, hind + 1,
                         f"`{word}` cannot appear inside `each`; its body holds "
                         f"`step`, `extend` and `row` blocks")
        return rules

    def _with(self, head: str, ln: int, indent: int) -> tuple[_Frag | None, str | None]:
        """`with [no] SCHEMA VAR [where EXPR]`, as a DS pattern.

        The `where` is DS the author wrote, exactly as `each`'s is, and is
        parsed as DS: this form exists so a join, a negated join or a `Cfg`
        value test can be written without the expander growing a second
        expression language."""
        toks, where = self._head(head, ln, indent, where=True)
        rest = toks[1:]
        neg = bool(rest) and rest[0].bare and rest[0].value == "no"
        if neg:
            rest = rest[1:]
        ok = (len(rest) == 2 and rest[0].bare and _SCHEMA.match(rest[0].value)
              and rest[1].bare and _NAME.match(rest[1].value))
        if not ok:
            self.err("HEADER", ln, indent + 1,
                     "expected `with [no] SCHEMA VAR [where EXPR]`")
            return None, None
        if rest[1].value.startswith("bu_"):
            self.err("RESERVED_VAR", ln, rest[1].col,
                     "row variables beginning `bu_` are reserved for expansion")
            return None, None
        if where is not None and not where:
            self.err("HEADER", ln, indent + 1, "`where` needs an expression")
            return None, None
        pat = f"{'no ' if neg else ''}{self._schema_ref(rest[0].value)} {rest[1].value}"
        if where:
            frag = self._frag(f"{pat} where {where}", ln, head.rfind(where),
                              len(pat) + len(" where "))
        else:
            frag = self._frag(pat, ln, toks[1].col - 1)
        return frag, None if neg else rest[1].value

    # — row —
    def _row(self, head: str, ln: int, indent: int, entries, ctx: _Ctx) -> list:
        """One fact per row of the enclosing `each`.

        The rule this generates is the `each`'s patterns and a single emit,
        `Schema x -> emit Other ...`: one fact derived from another."""
        toks, _ = self._head(head, ln, indent)
        if len(toks) != 2 or not toks[1].bare or not _SCHEMA.match(toks[1].value):
            self.err("HEADER", ln, indent + 1, "expected `row SCHEMA`")
            return []
        schema = self._schema_ref(toks[1].value)
        kws = self._kwlines(entries, indent)
        if not kws:
            self.err("HEADER", ln, indent + 1, f"`row {schema}` sets no slots")
            return []
        uses = _Uses(self.cur_unit)
        slots: list[tuple[str, object]] = []
        seen: set[str] = set()
        for k in kws:
            if not _NAME.match(k.kw):
                self.err("HEADER", k.line, k.col, f"`{k.kw}` is not a slot name")
                continue
            if k.kw in seen:
                self.err("REPEATED", k.line, k.col,
                         f"slot `{k.kw}` is set more than once")
                continue
            seen.add(k.kw)
            if not k.toks:
                self.err("HEADER", k.line, k.col, f"slot `{k.kw}` has no value")
                continue
            parts: list[tuple] = []
            for i, t in enumerate(k.toks):
                if i:
                    parts.append(("lit", " "))
                parts.extend(self._template(t.value, k.line, t.col, ctx))
            slots.append((k.kw, _enc(parts, uses)))
        if not slots:
            return []
        name = self._next_name()
        return [self._rule(name, self._patterns(ctx, uses, graph=False),
                           [self._emit(schema, slots, ln)], ln)]

    # — table —
    def _table(self, head: str, ln: int, entries, indent: int = 0) -> list:
        toks, _ = self._head(head, ln, indent)
        if len(toks) != 2 or not toks[1].bare or not _SCHEMA.match(toks[1].value):
            self.err("HEADER", ln, 1, "expected `table SCHEMA`")
            return []
        # The name the AUTHOR writes, and the name the DS carries. In a
        # buildunit they differ: the schema is declared and referenced as
        # `<buildunit>__<Schema>`, so two buildunits may both have a `Test`,
        # and one file can hold two tables of one name. Safe only because the
        # expander owns the whole schema namespace — a DS-region `schema` in a buildunit is refused
        # below, since the expander cannot rewrite what it did not write.
        written = toks[1].value
        schema = written if self.cur_unit is None else f"{self.cur_unit}__{written}"
        if schema in self.tables:
            self.err("TABLE_DUPLICATE", ln, toks[1].col,
                     f"a second `table {written}` in "
                     + ("this file" if self.cur_unit is None
                        else f"buildunit `{self.cur_unit}`"))
            return []
        self.tables.add(schema)
        if not entries:
            self.err("TABLE_EMPTY", ln, 1, f"`table {schema}` has no header")
            return []
        kw_indent = entries[0][1]
        doc: tuple[list[str], int] | None = None
        doc_open = False
        rows_src = []
        for eln, ind, text in entries:
            body = text[ind:].rstrip()
            if doc_open:
                # A multi-line docstring, its lines taken verbatim: it is the
                # clause the schema carries, and may be paragraphs. Indentation
                # is not checked inside it.
                doc[0].append(text.rstrip())
                if body.endswith('"""'):
                    doc_open = False
                continue
            if ind != kw_indent:
                self.err("INDENT", eln, ind + 1, "table lines share one indentation")
                continue
            if doc is None and not rows_src and body.startswith('"""'):
                if body.endswith('"""') and len(body) >= 6:
                    doc = ([body], eln)
                else:
                    doc, doc_open = ([body], eln), True
                continue
            rows_src.append((eln, self._tokens(text, eln, ind)[0]))
        if doc_open:
            self.err("UNTERMINATED", doc[1], kw_indent + 1,
                     f"`table {schema}`'s docstring is not closed by `\"\"\"`")
            return []
        if not rows_src:
            self.err("TABLE_EMPTY", ln, 1, f"`table {schema}` has no header")
            return []
        hln, header = rows_src[0]
        cols: list[str] = []
        roles: list[str] = []
        for t in header:
            # `NAME` or `NAME:mutable`. The role is the schema's, not the
            # cell's: a `mutable` column is still a String, and not part of the
            # key.
            name, _, role = t.value.partition(":")
            if (not t.bare or not _NAME.match(name) or name in cols
                    or role not in ("", "key", "mutable")):
                self.err("TABLE_HEADER", hln, t.col, f"`{t.value}` is not a column name")
                return []
            cols.append(name)
            roles.append(role or "key")
        rows = rows_src[1:]
        declared = self.ds_schemas.get(schema)
        if not rows and declared is not None:
            # A table with no rows and no schema to declare asserts nothing and
            # says nothing; that stays an error.
            self.err("TABLE_EMPTY", ln, 1, f"`table {schema}` has no rows")
            return []
        out: list = []
        if declared is not None:
            if set(cols) != set(declared):
                self.err("TABLE_HEADER", hln, header[0].col if header else 1,
                         f"the columns must be exactly `schema {schema}`'s slots: "
                         f"{', '.join(sorted(declared))}")
            bad = sorted(s for s, t in declared.items() if t != "String")
            if bad:
                self.err("TABLE_TYPE", ln, toks[1].col,
                         f"`schema {schema}` has non-String slots ({', '.join(bad)}); "
                         f"table cells are strings")
            if doc:
                self.err("TABLE_DOC", doc[1], kw_indent + 1,
                         f"`schema {schema}` is declared in DS; its docstring lives there")
        else:
            # The docstring's lines as written, its first without its leading
            # `"""` and its last without its closing one: `unparse` writes the
            # quotes and the first line's indentation, and the lines after it
            # stand as they were written.
            text = "\n".join(doc[0])[3:-3] if doc else None
            slots = []
            for c, r in zip(cols, roles):
                slot = A.Slot(name=c, type="String", nullable=False,
                              markers=[A.Key() if r == "key" else A.Mutable()])
                slots.append(_at(slot, hln))
            decl = A.Schema(name=schema, scope=A.Logical(ambient=False),
                            docstring=text, slots=slots)
            decl.lineno = ln
            out.append(decl)
        if not rows:
            # HEADER-ONLY: the table IS the schema declaration, for a schema
            # whose every fact comes from a rule. A rule with no emits would not
            # be DS at all.
            return out
        name = self._next_name()
        # A cell lands in an emit slot, which is interpolation-eligible, so a
        # `{param}` resolves here rather than being escaped to a literal: a
        # step reading `jar {alloy_jar}` reads the parameter's value, not a
        # file named `{alloy_jar}`.
        uses = _Uses(self.cur_unit)
        emits = []
        for rln, cells in rows:
            if len(cells) != len(cols):
                self.err("TABLE_ARITY", rln, cells[0].col if cells else 1,
                         f"{len(cells)} cells for {len(cols)} columns")
                continue
            emits.append(self._emit(
                schema,
                [(c, _enc(self._declared_template(t.value, rln, t.col,
                                                  f"`table {schema}`"), uses))
                 for c, t in zip(cols, cells)], rln))
        out.append(self._rule(name, self._patterns(_Ctx(), uses, graph=True),
                              emits, ln))
        return out

    # — param, graph —
    def _param_rule(self, ln: int, entries, indent: int = 0) -> list:
        if entries:
            self.err("HEADER", entries[0][0], entries[0][1] + 1, "`param` takes no body")
        p = self.param_lines.get(ln - 1)
        if p is None:
            return []
        name, value, prefix, suffix = p
        if value is None:
            # A required buildunit parameter. Its ParamDefault is
            # emitted by the `imports` block that binds it, not here — emitting
            # one here too would be a second fact on the same key.
            return []
        # the fact carries the SCOPED name, so `pyds_wheel.version` and
        # a top-level `version` are two keys and cannot resolve to each other.
        key = _Uses(self.cur_unit).fact_name(name)
        slots = [("name", _str(key)), ("val", _str(value)),
                 ("prefix", _str(prefix)), ("suffix", _str(suffix))]
        return [self._rule(self._next_name(), [_pat("Graph")],
                           [self._emit("ParamDefault", slots, ln)], ln)]

    def _graph(self, head: str, ln: int, entries, indent: int = 0) -> list:
        toks, _ = self._head(head, ln, indent)
        if entries:
            self.err("HEADER", entries[0][0], entries[0][1] + 1, "`graph` takes no body")
        if len(toks) != 2 or toks[1].value not in ("concurrent", "isolated"):
            self.err("GRAPH", ln, 1, "expected `graph concurrent` or `graph isolated`")
            return []
        arg = toks[1].value
        if arg in self.graph_seen:
            self.err("REPEATED", ln, toks[1].col, f"`graph {arg}` may appear once")
            return []
        self.graph_seen.add(arg)
        schema = "Concurrent" if arg == "concurrent" else "Isolated"
        return [self._rule(self._next_name(), [_pat("Graph")],
                           [self._emit(schema, [("id", _str("graph"))], ln)], ln)]


def _ds_scan(line: str, triple: bool, depth: int) -> tuple[bool, int]:
    """Just enough DS lexing to not find a head word inside DS."""
    i, n = 0, len(line)
    while i < n:
        if triple:
            j = line.find('"""', i)
            if j < 0:
                return True, depth
            triple, i = False, j + 3
            continue
        if line.startswith('"""', i):
            triple, i = True, i + 3
            continue
        c = line[i]
        if c == '"':
            i += 1
            while i < n and line[i] != '"':
                i += 2 if line[i] == "\\" else 1
            i += 1
            continue
        if c == "#":
            break
        if c == "(":
            depth += 1
        elif c == ")":
            depth = max(0, depth - 1)
        i += 1
    return triple, depth
