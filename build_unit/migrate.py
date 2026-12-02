# SPDX-FileCopyrightText: 2026 Dan Finster and the Desert Sage Contributors
# SPDX-License-Identifier: BSD-4-Clause OR AGPL-3.0-or-later
"""`build --migrate` — the part of a buildfile's migration a program can do
correctly. One transform:

* **the seed.** `BuildRequested r -> emit Step …` conflates *describe the
  build* with *build this product*. A rule that binds `BuildRequested` purely as
  a seed — never reading the bound variable — becomes `Graph`.

Not done here: `effect` marking. Whether a step's result is a function of its
declared inputs is a claim about the world, not about the text, and is made per
file by a person.

Nor a `ParamDefault` rewrite: it has to decide which `Cfg` name each pair of
rules feeds and what the fallback is, and a wrong choice changes what a build
compiles with without an error.

The file is parsed with `ds_ast`, the seed's pattern is
replaced with a `Graph` pattern, and the file is written by `unparse` — only
when something changed, so a file with nothing to migrate is returned exactly as
given. Text in, text out, no engine and no filesystem; the parse runs `dsc`.

A file with step sugar is refused, not migrated: writing it back from the tree
would drop its sugar blocks, and sugar writes `Graph` itself.
"""
from __future__ import annotations

from dataclasses import dataclass, field

import ds_ast as A

from . import expand as sugar


@dataclass
class Migration:
    """What migrating one file would change."""

    text: str
    """The rewritten source."""
    seeds: list[str] = field(default_factory=list)
    """Rules whose seed became `Graph`."""
    kept: list[str] = field(default_factory=list)
    """Rules left on `BuildRequested` because they read the request."""
    refused: str = ""
    """Why the file was not migrated at all, or ""."""

    @property
    def changed(self) -> bool:
        return bool(self.seeds)


def _seed(clause) -> str | None:
    """The variable a premise binds `BuildRequested` to, when that is all it
    does: a plain binding, no `where`, not negated. Anything fancier is reading
    the request, not seeding on it, and is left alone."""
    p = getattr(clause, "pattern", None)
    if not isinstance(p, A.Simple):
        return None
    body = p.body
    if not (isinstance(body.type, A.TypeName) and body.type.name == "BuildRequested"):
        return None
    if body.where is not None or getattr(body, "within", None) or getattr(body, "captures", None):
        return None
    return body.binding or None


def _reads(rule: A.Rule, var: str) -> bool:
    """Whether anything in the rule reads `var`: a `Name` of it anywhere — a
    later premise's `where`, an action's slot, an interpolation. A binding is
    not a `Name`, and neither is the rule's own name or a string's text, so a
    rule named `r` or an argv saying `root` does not count."""
    return any(isinstance(n, A.Name) and n.id == var for n in A.walk(rule))


def migrate_source(text: str, *, dsc: str | None = None) -> Migration:
    """Rewrite pure-seed `BuildRequested` premises to `Graph`.

    A binding is a *seed* when the bound variable is never used again in the
    rule — no `r.root`, no join on it. A rule that reads the request depends
    on it and keeps its `BuildRequested`; one that does not says "when a build
    starts", which is what `Graph` says.
    """
    result = Migration(text=text)
    if sugar.has_sugar(text):
        result.refused = ("it has step sugar, and writing it back from the tree "
                          "would drop its sugar blocks; sugar writes `Graph` itself")
        return result
    tree = A.parse(text, "<migrate>", dsc=sugar._dsc(dsc))
    for rule in (d for d in tree.body if isinstance(d, A.Rule)):
        for clause in rule.lhs or ():
            var = _seed(clause)
            if var is None:
                continue
            if _reads(rule, var):
                result.kept.append(rule.name)       # reads the request; leave it
                continue
            # No binding name: the variable is unused, and DS rejects a written
            # binding nothing references (DS_VALIDATE_UNREFERENCED_BINDING, [LGRA.8.6]).
            # `Graph` alone is well-formed ([LGRA.8.1]). The clause keeps its
            # place and its comments; only its pattern changes.
            clause.pattern = A.Simple(body=A.PatternBody(type=A.TypeName(name="Graph")))
            result.seeds.append(rule.name)
    if result.seeds:
        out = A.unparse(tree)
        result.text = out if out.endswith("\n") or not text.endswith("\n") else out + "\n"
    return result


# A buildfile names another as a plain string, so renaming one has to move the
# other; nothing here does it.
