# SPDX-FileCopyrightText: 2026 Dan Finster and the Desert Sage Contributors
# SPDX-License-Identifier: BSD-4-Clause OR AGPL-3.0-or-later
"""A schema's name, as an engine knows it ([LIMP.13], [NFCT.1.4.2]).

DS gives every schema ONE OWN NAME ([LIMP.13.1]): a schema declared in the file
being compiled is its `NAME`; a schema declared in a LIBRARY is the library's
dotted import path, a `.`, and its `NAME`. Past the source that is its only
name ([LIMP.13.2]): the artefact, a recording and every host call name it so,
and an engine refuses `assert_("Graph")` when what it holds is
`scheduler.Graph`.

The harness spells the schemas it knows by `NAME` — `assert_("Graph")`,
`tape["Output"]` — throughout the package. Whether that name is
`Graph` or `scheduler.Graph` is not the call site's to know: it depends on how
THIS program was built. A buildfile reaches the scheduler as `import
scheduler`, so its schemas are `scheduler.*`; a test that compiles
`scheduler.ds` itself as the program sees bare names; a partner's program (a
weyfile, for Wey) imports `partner` and the partner's own modules.

So the name is resolved in ONE place, here, and applied in two: the engine
wrapper below (what the harness asserts by) and `Tape.__getitem__` (what it
reads by). Every call site keeps its spelling.

## The rule

Each schema the harness knows is DECLARED BY a module of `build_unit/rules/`,
or of a partner's rules directory (`declare`), read from those files' own
`schema` lines — no table to drift from them. For a
harness `NAME`, the engine's schemas are searched for one that is that NAME in a
library whose path ends in a module declaring it: `scheduler.Graph`,
`partner.BuildStep`. Exactly one such schema is that name's own name. None means
the module is not a library of this program — it is the program, or the program
does not hold the schema at all — and the name is the bare `NAME`, which the
engine either holds or refuses. Two is an error: `Quiescent` is declared by
`scheduler` and by Wey's `weystate`, and an engine holding both libraries' is
asked which one it means.

That is a property of the PROGRAM, decided once per engine, not a lookup that
tries one spelling and then another: a name resolves one way, or the call
stops.

A name already carrying a `.` is an own name and passes through unchanged — what
a partner carries between engines is read off the other's stream, and is one.
"""
from __future__ import annotations

import functools
from pathlib import Path
from typing import Any, Iterable

RULES_DIR = Path(__file__).resolve().parent / "rules"

def _schemas(path: Path) -> list[str]:
    """The schemas a rules module declares, from its parsed `Schema` nodes:
    top-level declarations only, as the compiler reads them."""
    import ds_ast
    from .loader import dsc_path              # the loader's compiler, as every parse
    tree = ds_ast.parse(path.read_text(encoding="utf-8"), str(path), dsc=dsc_path())
    return [d.name for d in tree.body if isinstance(d, ds_ast.Schema)]

# Rules directories besides build-unit's own whose modules the harness names
# schemas from: a partner's (partner.py), which `declare` adds. In order of
# declaration, each once.
_DECLARED: list[Path] = []


def declare(rules_dir: Path) -> None:
    """Name schemas from the `*.ds` modules in `rules_dir` too.

    A partner's harness spells its own schemas by `NAME` as build-unit's does
    (`tape["Model"]`, `assert_("World")`), and they resolve here only if this
    module knows which library declares them. A partner calls this once, when
    it is imported, with the directory its rules ship in. Declaring a
    directory again changes nothing."""
    d = Path(rules_dir).resolve()
    if d != RULES_DIR and d not in _DECLARED:
        _DECLARED.append(d)
        declared.cache_clear()


@functools.cache
def declared() -> dict[str, tuple[str, ...]]:
    """Each schema `NAME` the harness's rules declare -> the modules declaring
    it (a module is a rules file's stem: `scheduler`, `partner`, and any a
    partner declares -- Wey's `wey` and `weystate`)."""
    out: dict[str, list[str]] = {}
    for d in (RULES_DIR, *_DECLARED):
        for f in sorted(d.glob("*.ds")):
            for name in _schemas(f):
                if f.stem not in out.setdefault(name, []):
                    out[name].append(f.stem)
    return {n: tuple(ms) for n, ms in out.items()}


class AmbiguousSchema(LookupError):
    """A harness NAME that two of this program's libraries both declare."""


class Names:
    """The own name of each harness schema in one program."""

    __slots__ = ("_own",)

    def __init__(self, held: Iterable[str]) -> None:
        by_name: dict[str, list[str]] = {}
        for own in held:
            _path, dot, name = own.rpartition(".")
            if dot:
                by_name.setdefault(name, []).append(own)
        self._own: dict[str, str | tuple[str, ...]] = {}
        for name, modules in declared().items():
            hits = sorted(o for o in by_name.get(name, ())
                          if o.rpartition(".")[0].rpartition(".")[2] in modules)
            if len(hits) == 1:
                self._own[name] = hits[0]
            elif hits:
                self._own[name] = tuple(hits)

    def own(self, schema: str) -> str:
        """`schema` as this program names it. A name with a `.` is already
        one; a name no library of the program declares is the program's own
        (or unknown to it, which the engine says)."""
        if "." in schema:
            return schema
        got = self._own.get(schema, schema)
        if isinstance(got, tuple):
            raise AmbiguousSchema(
                f"schema {schema!r} is declared by more than one library of this "
                f"program ({', '.join(got)}); name the one you mean")
        return got


class Engine:
    """A pyds engine the harness asserts into by the names it spells.

    Everything but `assert_` and `load_dsc` is the engine's own, read and set
    straight through, so a callback assigned here (`on_event`) is the engine's.
    `load_dsc` forgets the names: they are a property of the loaded program.
    """

    __slots__ = ("_raw", "_names")

    def __init__(self, raw: Any) -> None:
        object.__setattr__(self, "_raw", raw)
        object.__setattr__(self, "_names", None)

    @property
    def raw(self) -> Any:
        """The pyds engine itself."""
        return self._raw

    @property
    def names(self) -> Names:
        if self._names is None:
            object.__setattr__(self, "_names", Names(self._raw.schemas))
        return self._names

    def own(self, schema: str) -> str:
        return self.names.own(schema)

    def assert_(self, schema: str, /, **slots: Any) -> Any:
        return self._raw.assert_(self.own(schema), **slots)

    def load_dsc(self, *args: Any, **kwargs: Any) -> Any:
        got = self._raw.load_dsc(*args, **kwargs)
        object.__setattr__(self, "_names", None)
        return got

    def __getattr__(self, name: str) -> Any:
        return getattr(self._raw, name)

    def __setattr__(self, name: str, value: Any) -> None:
        setattr(self._raw, name, value)

    def __enter__(self) -> "Engine":
        self._raw.__enter__()
        return self

    def __exit__(self, *exc: object) -> Any:
        return self._raw.__exit__(*exc)

    def __repr__(self) -> str:
        return f"<build_unit.names.Engine {self._raw!r}>"


def wrap(engine: Any) -> Engine:
    """`engine`, asserting by harness names: itself if it already does."""
    return engine if isinstance(engine, Engine) else Engine(engine)
