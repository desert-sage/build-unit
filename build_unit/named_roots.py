# SPDX-FileCopyrightText: 2026 Dan Finster and the Desert Sage Contributors
# SPDX-License-Identifier: BSD-4-Clause OR AGPL-3.0-or-later
"""Named source roots beside the build root.

A build reads from ONE tree, the build root, unless build.ini names others:

    [roots]
    tools = ../tools                 # a checkout on the coordinator

    [roots.tools]
    rev = git -C {root} rev-parse HEAD     # as [repo] rev; this is the default

    [roots.tools.hosts]
    arm64-box = /srv/build/tools     # per ssh alias, as [hosts]

A buildfile names a file in one as `@tools/<path>`: a leaf it `reads`, or the
buildfile itself (`build @tools/ci.build TARGET`). A recipe names the root's tree
as `{root:tools}` (written `{{root:tools}}` in step sugar, like every harness
token). The NAME is what the graph, the step key and the record carry, so no
machine's path enters a key; the leaf's digest is the file's, so editing a
script moves every step that reads it.

Read as the build root is read. In a deployment — the build root reads its own
committed ref (slots.py) — a root is read from a ref view of ITS committed ref,
`<checkout>.slots/ref`, so an uncommitted file does not resolve. Anywhere else
(a scratch tree, the harness's own tests) it is read in place.

A root contributes nothing to the build root: its products and outputs stay
the build root's, and its buildfiles' imports resolve against the build root and
`-L`, never against the root they were read from.
"""
from __future__ import annotations

import configparser
import re
import subprocess
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

from . import placement, slots
from .remote import ConfigError

SECTION = "roots"
_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\Z")
# `@tools/scripts/x.py`: a root's name, then a path inside it.
_REF = re.compile(r"@([A-Za-z_][A-Za-z0-9_]*)/(.+)\Z", re.S)
# `{root:tools}` in a recipe: the root's tree, where the step runs.
TOKEN = re.compile(r"\{root:([A-Za-z_][A-Za-z0-9_]*)\}")
DEFAULT_REV = "git -C {root} rev-parse HEAD"


def container_path(name: str) -> str:
    """Where a container step sees root `name`: mounted read-only."""
    return f"/ds-{name}"


@dataclass(frozen=True)
class Root:
    name: str
    checkout: Path               # as configured, on the coordinator
    tree: Path                   # where its files are read: the ref view, or the checkout
    ref: str                     # the commit read; "" when the checkout is not in git
    hosts: dict[str, str] = field(default_factory=dict)   # ssh alias -> checkout there


def split(name: str) -> tuple[str, str] | None:
    """`@NAME/path` -> (NAME, path), or None for any other name.

    A path that climbs out of its root (`..`) or is absolute is not one: it
    would let a leaf named in a root be read from anywhere."""
    m = _REF.match(name)
    if m is None:
        return None
    rest = m.group(2)
    parts = PurePosixPath(rest).parts
    if rest.startswith("/") or ".." in parts or not parts:
        return None
    return m.group(1), rest


def is_rooted(name: str) -> bool:
    return name.startswith("@") and "/" in name


def file_of(name: str, roots: dict[str, Root]) -> Path | None:
    """The file `@NAME/path` names, or None (no such root, or a bad path)."""
    got = split(name)
    if got is None or got[0] not in roots:
        return None
    return roots[got[0]].tree / got[1]


def why_not(name: str, roots: dict[str, Root]) -> str:
    """Why `@NAME/path` names nothing, or "" when it names a root's file."""
    got = split(name)
    if got is None:
        return (f"{name}: a rooted name is `@NAME/path`, its path inside the root "
                f"and not climbing out of it")
    if got[0] not in roots:
        return (f"{name}: build.ini names no root `{got[0]}` "
                f"(its [{SECTION}] section has {', '.join(sorted(roots)) or 'none'})")
    return ""


def _rev(raw: str, checkout: Path, name: str) -> str:
    """`rev` as [repo] rev reads it: one word is a commit, more is a command
    run in the checkout with {root} filled in (remote.repo_ref)."""
    if not raw.split():
        raise ConfigError(f"build.ini: [{SECTION}.{name}] rev is empty")
    if len(raw.split()) == 1:
        return raw
    out = subprocess.run(raw.format(root=str(checkout)), shell=True, cwd=checkout,
                         capture_output=True, text=True)
    ref = out.stdout.strip()
    if out.returncode or not ref:
        raise ConfigError(f"build.ini: [{SECTION}.{name}] rev failed "
                          f"({out.returncode}): {out.stderr.strip() or raw!r}")
    return ref


def load(root: Path, *, deployed: bool) -> dict[str, Root]:
    """The roots build.ini names, each with the tree its files are read from.

    `deployed`: the build root reads its committed ref, so every root does too,
    and a root that is not a git checkout is refused rather than read in place.
    """
    ini = placement.ini_path(root)
    if ini is None:
        return {}
    cp = configparser.ConfigParser(interpolation=None)
    cp.read(ini, encoding="utf-8")
    if not cp.has_section(SECTION):
        return {}
    out: dict[str, Root] = {}
    for name in cp.options(SECTION):
        if not _NAME.match(name):
            raise ConfigError(f"build.ini: [{SECTION}] {name!r} is not a root name: "
                              f"a letter or `_`, then letters, digits and `_`")
        given = Path(cp.get(SECTION, name).strip()).expanduser()
        checkout = (given if given.is_absolute() else Path(root) / given).resolve()
        if not checkout.is_dir():
            raise ConfigError(f"build.ini: [{SECTION}] {name} = {given}: "
                              f"no directory at {checkout}")
        own = f"{SECTION}.{name}"
        raw = cp.get(own, "rev", fallback="").strip() if cp.has_section(own) else ""
        hosts_sec = f"{own}.hosts"
        hosts = ({a: cp.get(hosts_sec, a).strip() for a in cp.options(hosts_sec)}
                 if cp.has_section(hosts_sec) else {})
        top = slots.toplevel(checkout)
        if deployed:
            if top is None:
                raise ConfigError(
                    f"build.ini: [{SECTION}] {name} = {checkout} is not in a git "
                    f"work tree, and this build reads committed content only")
            ref = _rev(raw or DEFAULT_REV, checkout, name)
            rel = checkout.relative_to(top.resolve())
            tree = slots.ref_view(top, rel, ref)
        else:
            ref = _rev(raw or DEFAULT_REV, checkout, name) if top is not None else ""
            tree = checkout
        out[name] = Root(name, checkout, tree, ref, hosts)
    return out


def used_by(command: str) -> list[str]:
    """The roots a command names with `{root:NAME}`, sorted."""
    return sorted(set(TOKEN.findall(command)))


def substitute(command: str, paths: dict[str, str]) -> str:
    """`{root:NAME}` -> `paths[NAME]`. A name missing from `paths` is left as
    it is; callers check `used_by` against what they hold first."""
    return TOKEN.sub(lambda m: paths.get(m.group(1), m.group(0)), command)
