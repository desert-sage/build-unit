# SPDX-FileCopyrightText: 2026 Dan Finster and the Desert Sage Contributors
# SPDX-License-Identifier: BSD-4-Clause OR AGPL-3.0-or-later
"""The built-in effects — the only code here allowed to touch the world.

`handlers.py` is the mechanism (bind a callable to a declared service); this is
the set the scheduler actually calls. Everything below either hashes a file or
runs a program, which is precisely why it lives behind a declared effect instead
of inside a rule.

Two things come from `pyds`:

* **the toolchain fingerprint.** Every step key folds in the kernel, libc and
  architecture. `Engine.platform_signature()` states them ([LDET.2.3]), and it
  reports the *engine's* view rather than whatever `uname` said in some
  subprocess.
* **default-deny is structural.** A step declaring no `Consumes` keys on argv +
  tool + target + toolchain and nothing else, so nothing you edit can invalidate
  it. Its key is not eligible for reuse and the caller is told why.

`argv` is split with `shlex` and exec'd directly: **there is no shell**, so a
step that needs a pipeline runs `sh -c` or a script.
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from . import machine, placement, remote, slots
from . import jobs as _jobs
from . import named_roots as _roots
from .handlers import EffectError, Registry
from .session import Deferred

# Guards the check-and-mark on `session.synced`. Module-level and the
# set is not: the LOCK is about threads in this process, the SET is about one
# build, and giving the set module scope would let one build's sync satisfy
# another's in a long-lived process.
_SYNC_LOCK = threading.Lock()

# One lock per (host alias, slot), held across each remote step's whole run
# (see `host_turn`). Per SLOT: a sync wipes one slot's tree and no other, so
# steps in other slots have nothing to wait out. Module-level for the same reason
# `_SYNC_LOCK` is: locks are about threads in this process. Created under
# `_SYNC_LOCK` so two threads cannot mint two locks for one slot.
_HOST_LOCKS: dict[tuple[str, int], threading.Lock] = {}

# The slot a caller that names none means: slot 1, the only one a host with one
# slot has. A remote step always names its own (`placement.SlotTable`).
REMOTE_SLOT = 1


def _host_lock(alias: str, slot: int = REMOTE_SLOT) -> threading.Lock:
    with _SYNC_LOCK:
        lock = _HOST_LOCKS.get((alias, slot))
        if lock is None:
            lock = _HOST_LOCKS[(alias, slot)] = threading.Lock()
        return lock


_ROOT_LOCKS: dict[tuple[str, str], threading.Lock] = {}


def _root_lock(alias: str, name: str) -> threading.Lock:
    """The lock on a host's copy of a named root: one sync at a time,
    and no step reading it while it syncs."""
    with _SYNC_LOCK:
        lock = _ROOT_LOCKS.get((alias, name))
        if lock is None:
            lock = _ROOT_LOCKS[(alias, name)] = threading.Lock()
        return lock


_PREPARE_LOCKS: dict[str, threading.Lock] = {}

# How many of a failed preparation's last lines its steps' failure quotes.
PREPARE_TAIL = 20


def _prepare_lock(target: str) -> threading.Lock:
    """The lock on a container target's preparation: one run of its
    `[docker] prepare`, and its other steps wait for the result."""
    with _SYNC_LOCK:
        lock = _PREPARE_LOCKS.get(target)
        if lock is None:
            lock = _PREPARE_LOCKS[target] = threading.Lock()
        return lock


def prepare_failed(session, target: str) -> bool:
    """Whether this build prepared `target` and the preparation failed."""
    with _SYNC_LOCK:
        got = session.prepared.get(target)
    return got is not None and got[0] != 0


def prepare_target(session, target: str, command: str,
                   logfh=None) -> tuple[int, str, int | None]:
    """Make a container target usable before a step runs there:
    (exit, what the command said, milliseconds), the milliseconds None when
    another step of this build prepared it.

    `command` is `remote.target_prepare`'s, "" when there is nothing to do. It
    runs once per build per target, on this machine, under the target's lock:
    the first step placed there runs it, and every other step placed there waits
    for it and takes its result. Steps placed elsewhere carry on meanwhile, so
    one host's slow preparation holds only the steps that can run nowhere else.

    It is NOT bounded by `BUILD_STEP_TIMEOUT`: a preparation is no step, and
    building a host's images from source takes as long as it takes. Its output
    goes to the step's log under `--step-logs`, and the last `PREPARE_TAIL`
    lines of a failed one into that failure."""
    if not command:
        return 0, "", None
    with _prepare_lock(target):
        with _SYNC_LOCK:
            done = session.prepared.get(target)
        if done is not None:
            return done[0], done[1], None
        session.progress.preparing(target, command)
        began = time.monotonic()
        r = subprocess.run(["/bin/sh", "-c", command], stdout=subprocess.PIPE,
                           stderr=subprocess.STDOUT)
        took = time.monotonic() - began
        said = r.stdout.decode(errors="replace") if r.stdout else ""
        if logfh is not None:
            logfh.write(r.stdout or b"")
            logfh.flush()
        tail = "\n".join(said.splitlines()[-PREPARE_TAIL:])
        with _SYNC_LOCK:
            session.prepared[target] = (r.returncode, tail)
        session.progress.prepared(target, r.returncode, took)
        return r.returncode, tail, int(took * 1000)


_PROBE_LOCK = threading.Lock()


def _host_resources(session, cp, tgt: remote.Target,
                    timeout: float | None) -> _jobs.Resources:
    """A placed step's host's cores and memory, for `{jobs}`: read there
    with `jobs.PROBE` once per build, on the bare host whatever image the step
    runs in, and kept on the session. A host whose cores cannot be read fails
    the step that asked, saying so: a count made up for it is a guess."""
    with _PROBE_LOCK:
        got = session.host_resources.get(tgt.alias)
        if got is not None:
            return got
        out, why = "", ""
        try:
            r = subprocess.run(remote.ssh_argv(cp, remote.Target(tgt.alias), _jobs.PROBE),
                               capture_output=True, text=True, timeout=timeout)
            out, why = r.stdout, (r.stderr.strip() or f"exit {r.returncode}")
            got = _jobs.parse(out) if r.returncode == 0 else None
        except subprocess.TimeoutExpired:
            why = f"no answer in {timeout:.0f}s"
        except ValueError as e:
            why = str(e)
        if got is None:
            raise EffectError(
                f"{{jobs}}: {tgt.alias}'s cores could not be read with "
                f"`{_jobs.PROBE}`: {why}")
        session.host_resources[tgt.alias] = got
        return got


@contextlib.contextmanager
def host_turn(alias: str, slot: int = REMOTE_SLOT):
    """A remote step's turn on its host's slot, held for the WHOLE step.

    Two steps in one slot share a tree, and the second's recipe would race the
    first's. Holding the lock for the whole step, not only across the slot's
    sync, makes a SLOT take one step at a time at any `--jobs`.

    The `SlotTable` already hands a slot to one step at a time, so in a build
    this lock is never contended. It is still needed because it is per process
    and the table is per session: two sessions in one process must not share a
    tree either.
    """
    lock = _host_lock(alias, slot)
    with lock:
        yield

# ── the harness's own exit codes ─────────────────────────────────────────────
#
# A real process exits 0-255, so build-unit's OWN conditions live above that and
# an operator can tell "the recipe failed" from "the harness stopped waiting for
# it". A remote step runs as `ssh host 'cd root && cmd'` and its outputs are
# fetched separately, so a failure to spawn, to change directory or to connect
# surfaces as the shell's or ssh's own exit code; the timeout is the one
# condition the harness itself decides. The reference's Failures and
# diagnostics page documents it.
BUILD_RC_TIMEOUT = 1024

STEP_TIMEOUT_ENV = "BUILD_STEP_TIMEOUT"
DEFAULT_STEP_TIMEOUT = 3600.0


def step_timeout() -> float | None:
    """Seconds a single step may run, or None to wait forever.

    Without a bound, a hung step — a guest that stopped answering, an ssh that
    neither returns nor drops — holds the drain loop for as long as anyone is
    willing to watch it, and produces no diagnostic at all, because there is
    nothing to see: the loop is waiting, correctly, forever.

    Non-positive disables the bound.

    A value that does not parse is an error, not a fallback: a step bounded at
    a number nobody chose (`BUILD_STEP_TIMEOUT=1h` read as 3600) looks like
    one that worked.
    """
    raw = os.environ.get(STEP_TIMEOUT_ENV, "").strip()
    if not raw:
        return DEFAULT_STEP_TIMEOUT
    try:
        secs = float(raw)
    except ValueError:
        raise EffectError(
            f"{STEP_TIMEOUT_ENV}={raw!r} is not a number of seconds. Unset it "
            f"for the {DEFAULT_STEP_TIMEOUT:.0f}s default, or set 0 for no bound."
        ) from None
    return secs if secs > 0 else None


OBJS_TOKEN = "{objs}"
# Where a configured build's artifacts live, relative to the build root. Under
# `.build/` so it is already gitignored and already understood as regenerable
# state, alongside the record and the index.
VARIANT_DIR = ".build/var"


def variant_tag(params: dict[str, str]) -> str:
    """A short, stable digest of a build's `-D` parameters — "" when there are
    none.

    Empty for a default build: no tag means no overlay, so an ordinary
    `build libds.a` writes at its declared pathname, and nothing in the tree
    moves until someone passes a flag.

    A digest rather than a slug because a value can be anything — a full CFLAGS
    line, a path, a version — and none of that belongs in a directory name. It
    does not need to be readable: the `Parameter` facts that produced it sit in
    the same record as the `Variant` fact, so the record explains its own tag.
    """
    if not params:
        return ""
    h = hashlib.sha256()
    for name in sorted(params):
        h.update(f"{name}={params[name]}\0".encode())
    return h.hexdigest()[:12]


def overlay(base: Path, tag: str) -> Path | None:
    """The directory a variant build writes into, or None for a default build."""
    return (Path(base) / VARIANT_DIR / tag) if tag else None


def relocated(pathname: str, tag: str) -> str:
    """A declared Output pathname, with the variant prefix — still ROOT-RELATIVE.

    The ONE place a declared pathname becomes the path a variant build uses,
    which is what keeps the overlay from being a rule applied in six places and
    forgotten in a seventh. It stays relative because that is what the cache
    index stores and re-verifies against a root, and what a recipe running with
    the root as its cwd can use directly. Everything downstream — the digest,
    `StepOutput.pathname`, and so the `Product` and the cache entry — carries
    what this returned.
    """
    if not tag:
        return pathname
    if escapes(pathname):
        raise ValueError(
            f"{pathname!r} climbs out of the build root, so a variant build "
            "cannot isolate it: `..` would normalise two variants onto one "
            "file, which is the collision the overlay exists to prevent. "
            "Declare the output inside the root, or leave this graph without "
            "`Isolated`.")
    return f"{VARIANT_DIR}/{tag}/{pathname}"


def escapes(pathname: str) -> bool:
    """Does a declared pathname climb out of the build root?

    A step that writes `../../x/y`, prefixed with the overlay, writes
    `.build/var/<tag>/../../x/y`, which the filesystem normalises to
    `.build/x/y`: the same path for every tag, so two variants would land on
    one file. It is refused rather than resolved.
    """
    return any(part == ".." for part in PurePosixPath(pathname).parts)


def resolve(name: str, base: Path, tag: str = "",
            source: Path | None = None, roots=None) -> Path | None:
    """A leaf product's name → the file to hash, or None if there isn't one.

    A path-like name is a source and is taken verbatim under the build root. A
    **bare** name is resolved the way a shell resolves a command: a local file
    of that name wins, otherwise the first executable on `$PATH`. That is how
    `tool: "cc"` becomes a hash of `/usr/bin/cc`, which is what makes a compiler
    upgrade invalidate everything built with it — a leaf that only ever hashed
    `./cc` would find nothing and call the step unsatisfiable.

    **The overlay is searched first**, so a variant build composes across
    invocations: an archive one run built under a tag is, to the next run under
    that tag, a leaf in the overlay, not the base tree's copy. Reads fall
    through to the base tree for everything the variant has not produced,
    which is every source file.

    **`source`, when given, is the ref view**: a source leaf is read from THERE
    and from nowhere else. An uncommitted
    edit in the checkout has no effect, and a file that is not in the ref does
    not resolve at all — the step is unsatisfiable and says so.

    A leaf absent from the ref is NOT read out of the checkout. A build output
    is a PRODUCT: it comes from a step in the graph, or from the cache, and
    never from whatever an earlier invocation happened to leave in the tree.
    `cli` turns the None this returns into a diagnostic that names the file and
    says whether it is merely uncommitted.

    **A rooted name, `@NAME/path`, is read from that root's tree**
    (named_roots.py), and from nowhere else: not the overlay, not $PATH. A root
    build.ini does not name, or a path that climbs out of its root, resolves to
    nothing.
    """
    if _roots.is_rooted(name):
        found = _roots.file_of(name, roots or {})
        return _readable(found) if found is not None else None
    over = overlay(base, tag)
    if over is not None:
        found = _readable(over / name)
        if found is not None:
            return found
    # The ref view ALONE when there is one. `base` stays the tree for a build
    # with no ref (a scratch directory, the harness's own tests), which is the
    # same tree, read in place.
    tree = source if source is not None else base
    if "/" in name:
        return _readable(tree / name)
    local = _readable(tree / name)
    if local is not None:
        return local
    found = shutil.which(name)
    return Path(found) if found else None


def _readable(p: Path) -> Path | None:
    return p if os.access(p, os.R_OK) else None


def workdir(tape, step: str) -> str:
    """The directory a step runs in, relative to the build root ("" = the root)."""
    w = tape["Workdir"].one(step=step)
    return (w.slots.get("dir") or "") if w is not None else ""


def from_workdir(root_relative: str, wd: str) -> str:
    """A root-relative path, rewritten for a recipe running in `wd`.

    Pathnames are root-relative because a Product is global; a recipe is not,
    and one running in `src/libds` needs `libds.a`, not `src/libds/libds.a`.
    `relpath` rather than stripping a prefix, because an input can perfectly
    well live *above* the step's directory and `../../include/libds.h` is the
    right answer there.
    """
    return os.path.relpath(root_relative, wd) if wd else root_relative


def hash_file(path: str | Path) -> str | None:
    """sha256 of a file's bytes, or None if it is not readable."""
    try:
        h = hashlib.sha256()
        with open(path, "rb") as fh:
            for chunk in iter(lambda: fh.read(1 << 16), b""):
                h.update(chunk)
        return h.hexdigest()
    except OSError:
        return None


@dataclass(frozen=True, slots=True)
class Key:
    """A step's content address, and whether it may be answered from cache."""

    digest: str
    cacheable: bool
    reason: str = ""
    # (kind, digest-of-that-section's-bytes), in fold order. Carried OUT rather
    # than asserted where it is computed: `step_key` is called against a dozen
    # minimal rulesets in the tests, and having it write facts would make every
    # one of them carry the KeyPart schema to compute a digest. Computing and
    # recording are two jobs; the handler that runs in the real ruleset does the
    # recording. The tuple is what keeps them from drifting — one list, folded
    # here, recorded there.
    parts: tuple[tuple[str, str], ...] = ()


def step_key(session, step: str, *, tag: str | None = None) -> Key:
    """digest(argv ⊕ tool ⊕ inputs ⊕ toolchain ⊕ env ⊕ capture ⊕ variant ⊕ image
    ⊕ placement ⊕ workdir ⊕ outputs ⊕ verification). Twelve sections; `parts` names them in
    fold order and the account below is emitted from the same list.

    Every section is sorted, so the key does not depend on the order the rules
    emitted facts in: the same step with the same inputs keys the same on
    every machine.

    ## The outputs section

    With the `{outputs}` token, two steps can have byte-identical argv and
    inputs and differ only in what they declare they produce. This section
    keeps them on two keys.

    ## Env and Capture

    Two steps differing only in their environment are two keys. Both sections
    are omitted when empty, so a step that uses neither keys as if they did
    not exist.
    """
    tape = session.tape
    s = tape["Step"].one(id=step)
    if s is None:
        raise LookupError(f"cache.key: no Step {step!r}")

    consumed = [c.product for c in tape["Consumes"].where(step=step)]
    digests = sorted(
        d for d in (_product_digest(tape, name) for name in consumed) if d)

    # Built as a list, then folded from it. The KeyPart facts below are
    # emitted from these exact bytes, so the key cannot contain a section the
    # record does not show.
    #
    # The bytes are exact. The prologue frames differently from `_section`
    # (argv bare, then \0 before the tool digest, then \0 before each input
    # digest, then a \0tc\0 label), so each entry carries its own framing.
    # test_v2_p6.py::test_the_env_section_is_omitted_when_empty folds the whole
    # composition by hand and compares; a change to these bytes moves every
    # cache key.
    # `tag` given: the key this step WOULD have under that configuration — the
    # carry (carry.py) asks for the key at an earlier revision. Never recorded.
    if tag is None:
        tag = (v.slots.get("tag", "") if (v := tape["Variant"].one(id="variant"))
               else "")
    img = os.environ.get("DS_IMAGE", "")
    wd = workdir(tape, step)
    parts: list[tuple[str, bytes]] = [
        ("argv", s.slots.get("argv", "").encode()),
        ("tool", b"\0" + (_product_digest(tape, s.slots.get("tool", "")) or "").encode()),
        ("in",   b"".join(b"\0" + d.encode() for d in digests)),
        ("tc",   b"\0tc\0" + _toolchain(session).encode()),
        ("env",  _section_bytes(b"env", env_pairs(tape, step))),
        ("cap",  _section_bytes(b"cap", capture_pairs(tape, step))),
    # The variant, for the same reason Env is here: without it one
    # configuration's entry answers another's lookup and hands back a pathname
    # from the wrong build. Omitted when empty, so a default build's keys are
    # untouched by configuration existing.
    #
    # Read off the tape, not off `session.variant`. `session.variant` is set
    # only when the graph declares `Isolated`, which is about where outputs are
    # written; identity is about what was built. The `Variant` fact is asserted
    # on every build, so a graph that configures without relocating does not
    # key like its default build.
        ("var",  _section_bytes(b"var", [tag] if tag else [])),
    # The image, the declared environment, as against the toolchain signature
    # above, the machine that ran it. The same recipe in two images is two
    # keys, so a result established under one image never answers a lookup
    # made under another.
    #
    # Omitted when `DS_IMAGE` is unset, so a build that names no image keys as
    # if the section did not exist.
        ("img",  _section_bytes(b"img", [img] if img else [])),
    # Where a non-local step may run. `tc` and `img` above describe the
    # coordinator (`machine.signature()` polls this host, and `$DS_IMAGE` is
    # this process's), so the key folds the step's `require` tokens and the
    # images of every eligible target.
    #
    # The eligible set, not the chosen target: placement is decided at
    # dispatch, after the key, and two hosts satisfying the same caps row are
    # interchangeable. A bare host contributes "img=".
    #
    # Omitted for a local step (empty `require`), so no local key moves.
        ("place", _section_bytes(b"place", place_items(tape, step))),
    # Two steps identical but for where they run are two different steps: the
    # same `cc -c -o x.o x.c` in two directories compiles two different files.
        ("wd",   _section_bytes(b"wd", [wd] if wd else [])),
    # NOT omitted when empty: a step declaring no outputs and a step declaring
    # one must not key alike, and "" is a value the section has to distinguish.
        ("out",  _section_bytes(b"out", output_names(tape, step),
                                omit_empty=False)),
    # The verification demanded on this step's inputs, as Env: a step that
    # consumes a tarball verified against keyring A and one that consumes the
    # same bytes verified against keyring B are two different builds, so an
    # entry cached before a keyring rotation does not answer a lookup after it.
    #
    # Omitted when empty, so a step with no `Verify` keys as if it did not exist.
        ("sig",  _section_bytes(b"sig", sig_pairs(tape, step))),
    ]

    h = hashlib.sha256()
    # One entry per SECTION, not per item: a step with seventy inputs would
    # otherwise put seventy facts in the record for one key. The digest is of
    # the exact bytes folded, so it is verifiable rather than descriptive, and
    # an empty section still gets an entry — "contributed nothing" and "was
    # never consulted" are different findings and the record has to tell them
    # apart.
    account = []
    for kind, blob in parts:
        h.update(blob)
        account.append((kind, hashlib.sha256(blob).hexdigest()))
    account_t = tuple(account)

    # External first: an external step is never answered from cache, with
    # inputs or without -- its result is the world's, which no input declares
    # (tests/test_v2_external.py).
    if (s.slots.get("effect") or "") == "external":
        return Key(h.hexdigest(), cacheable=False,
                   reason="effect: external — it acts on the world, which no "
                          "input declares, so it is never answered from cache",
                   parts=account_t)
    if not consumed:
        return Key(h.hexdigest(), cacheable=False,
                   reason="declares no Consumes — nothing can invalidate a "
                          "cache entry, so it will not reuse one",
                   parts=account_t)
    return Key(h.hexdigest(), cacheable=True, parts=account_t)


def place_items(tape, step: str) -> list[str]:
    """The `place` section's items: the step's sorted `require` tokens, then the
    image of each eligible target, deduplicated and sorted. [] for a local step.

    Eligible targets come from the `Eligible` join, so a dry run — which asserts
    no caps — folds the require tokens alone."""
    s = tape["Step"].one(id=step)
    tokens = sorted(set(((s.slots.get("require", "") if s else "") or "").split()))
    if not tokens:
        return []
    images = sorted({remote.parse_target(e.slots.get("target", "")).image
                     for e in tape["Eligible"].where(step=step)})
    return ["req=" + " ".join(tokens)] + [f"img={i}" for i in images]


def _section_bytes(label: bytes, items: list[str], *,
                   omit_empty: bool = True) -> bytes:
    """One sorted, `\\0`-delimited section's exact contribution to the key.

    Returns the bytes rather than folding them, so `step_key` can both hash them
    and record their digest from one source.

    Omitted entirely when empty (unless told otherwise), so a section a step
    does not use moves none of its key. An omitted section still gets a
    KeyPart, carrying the digest of b"", so the record shows it contributed
    nothing.
    """
    if not items and omit_empty:
        return b""
    return b"\0" + label + b"\0" + b"".join(i.encode() + b"\0" for i in items)


def _section(h, label: bytes, items: list[str], *, omit_empty: bool = True) -> None:
    """Fold a section into `h`, for a caller outside this module; `step_key`
    folds from `_section_bytes`."""
    h.update(_section_bytes(label, items, omit_empty=omit_empty))


def sig_pairs(tape, step: str) -> list[str]:
    """The verification demanded on a step's inputs, as sorted strings.

    Joined through `Consumes`, because a demand is made against a product and
    the key is a property of a step: what belongs in this step's identity is
    the verification required of the things this step reads.

    Keyed on the declaration (product, method, keyring), never on the verdict,
    which does not exist when the key is computed: the order is key, then look
    for a cache entry, then dispatch.

    `\\0`-framed rather than `k=v`, and unambiguous because none of the three
    fields can contain a NUL: two different demand sets cannot fold to the same
    bytes.
    """
    consumed = {c.product for c in tape["Consumes"].where(step=step)}
    return sorted(
        "\0".join((p, v.slots.get("method", ""), v.slots.get("keyring", "")))
        for v in tape["Verify"]
        if (p := v.slots.get("product", "")) in consumed)


def env_pairs(tape, step: str) -> list[str]:
    """A step's `Env` as sorted `name=value` strings."""
    return sorted(f"{e.slots.get('name', '')}={e.slots.get('val', '')}"
                  for e in tape["Env"].where(step=step))


def capture_pairs(tape, step: str) -> list[str]:
    """A step's `Capture` as sorted `stream>output` strings."""
    return sorted(f"{c.slots.get('stream', '')}>{c.slots.get('output', '')}"
                  for c in tape["Capture"].where(step=step))


def output_names(tape, step: str) -> list[str]:
    """The Output NAMES a step declares, sorted. Names, not pathnames: the name
    is the handle the graph wires by, and two steps writing the same path under
    different names are two different steps."""
    return sorted(o.name for o in tape["Output"].where(step=step))


def _product_digest(tape, name: str) -> str | None:
    p = tape["Product"].one(name=name) if name else None
    return p.slots.get("digest") if p else None


def _toolchain(session) -> str:
    """The platform signature, flattened deterministically.

    A kernel or libc upgrade moves every key, so this is in every key. The
    engine's signature is built from preprocessor constants, so it describes
    the machine libds was compiled on and carries no kernel version; it is
    joined by `machine.signature()`, which reads the running host. The
    engine's carries the compiler and the backend set, and the host's the
    kernel and the running libc.
    """
    import dataclasses
    parts = [machine.signature()]
    try:
        sig = session.engine.platform_signature
    except Exception:
        return parts[0]
    # `pyds.PlatformSignature`, a dataclass: every field by name, sorted, the
    # backend set joined in its registration order.
    fields = {f.name: getattr(sig, f.name) for f in dataclasses.fields(sig)}
    parts.append(";".join(
        f"{k}={','.join(v) if isinstance(v, tuple) else v}"
        for k, v in sorted(fields.items())))
    return ";".join(parts)


def materialize(argv: str, session, step: str) -> str:
    """Expand the fan-in tokens in a step's argv.

    The variable-arity cases (`ar`/`ld` over N objects) that string
    interpolation cannot express. A SUBSTITUTION, not an append: text after a
    token survives, and a recipe with no token is returned verbatim.

    | token             | expands to                                        |
    |-------------------|---------------------------------------------------|
    | `{inputs}`        | the step's `Consumes` product PATHNAMES, sorted   |
    | `{inputs:names}`  | the same, as Product names                        |
    | `{outputs}`       | the step's `Output` pathnames, sorted             |
    | `{tool}`          | the step's tool, as a runnable path               |
    | `{objs}`          | deprecated alias for `{inputs:names}`             |

    An author writes these ESCAPED — `{{outputs}}` — because a single brace is
    DS interpolation and wants a binding of that name. The compiled argv then
    carries the literal token for this to substitute.

    A named vocabulary resolved from facts. `{inputs}` and `{inputs:names}`
    differ: a Product's name is the handle the graph wires by and its pathname
    is where the bytes are, and the two differ when a step produces a file
    somewhere other than its own name (see `scheduler.ds`'s opening note).
    `{objs}` resolves to names.

    `{outputs}` is why the step key folds output names: with it, two steps can
    have byte-identical argv and inputs and differ only in what they declare
    they produce.

    Execution only. The key hashes the unmaterialized argv: a fan-in's members
    enter the key through their input digests, so adding a source to a glob
    changes the `Consumes` set and therefore the key.
    """
    if "{" not in argv:
        return argv
    tape, tag = session.tape, session.variant
    wd = workdir(tape, step)
    for token, resolve_fn in _TOKENS.items():
        if token in argv:
            argv = argv.replace(
                token, " ".join(resolve_fn(tape, step, tag, wd)), 1)
    # `{root:NAME}`: a root's tree. Every name must be a root build.ini
    # names, or the step would run with the token as a literal path. A LOCAL
    # step gets the tree it read the root's leaves from; a placed step keeps
    # the token, and `remote.run_argv` fills it in for the host or container it
    # runs on, which is not known until a worker has a slot.
    roots = getattr(session, "roots", None) or {}
    unknown = [n for n in _roots.used_by(argv) if n not in roots]
    if unknown:
        raise EffectError(
            f"{step}: its recipe names {', '.join(f'{{root:{n}}}' for n in unknown)}, "
            f"and build.ini's [{_roots.SECTION}] has "
            f"{', '.join(sorted(roots)) or 'no roots'}")
    if not _is_remote(tape, step):
        argv = _roots.substitute(argv, {n: str(r.tree) for n, r in roots.items()})
        # `{jobs}`: this machine's count, shared among the steps the
        # build runs here at once. A placed step keeps the token, and its host
        # answers it (`_remote`).
        if _jobs.used(argv):
            argv = _jobs.substitute(
                argv, _jobs.count(_jobs.local(), getattr(session, "jobs", 1)))
    return argv


def _is_remote(tape, step: str) -> bool:
    placed = tape["Placement"].one(step=step)
    return placed is not None and not placement.is_local(placed.slots.get("target", ""))


def _placed_leaf(name: str) -> str:
    """A rooted leaf as a placed step names it: `{root:NAME}/path`, which the
    host's own copy of the root answers (`remote.run_argv`)."""
    got = _roots.split(name)
    return f"{{root:{got[0]}}}/{got[1]}" if got else name


def _input_paths(tape, step: str, tag: str = "", wd: str = "") -> list[str]:
    """Consumed products' resolved pathnames, sorted, relative to the step's
    working directory. Falls back to the name for a product that is not (yet) a
    Product fact — a step whose input is missing should fail on the missing
    input, not on a KeyError in argv expansion.

    On a placed step a leaf is its name. A source leaf's pathname is the
    file the coordinator hashed, under its ref view in a deployment
    (`<checkout>.slots/ref/...`), and no host has that path: a placed step runs
    in the host's own tree at the same commit, where git put the source at its
    root-relative name. `staged_inputs` reads a leaf the same way, as "git put
    it there". A product a step made keeps its pathname, which is root-relative
    and where staging or the step itself put it. Dry runs place nothing, so a
    plan reads every leaf as before."""
    remote_step = _is_remote(tape, step)
    out = []
    for c in tape["Consumes"].where(step=step):
        name = c.slots.get("product", "")
        if remote_step and tape["Output"].one(name=name) is None:
            if _roots.is_rooted(name):
                out.append(_placed_leaf(name))       # the host's copy of the root
                continue
            out.append(name if os.path.isabs(name) else from_workdir(name, wd))
            continue
        p = tape["Product"].one(name=name)
        path = (p.slots.get("pathname") or name) if p is not None else name
        # An ABSOLUTE path is a resolved leaf (a tool on $PATH, a source under
        # the root) and is already correct from anywhere; only root-relative
        # ones move with the cwd.
        out.append(path if os.path.isabs(path) else from_workdir(path, wd))
    return sorted(out)


def _input_names(tape, step: str, tag: str = "", wd: str = "") -> list[str]:
    return sorted(c.slots.get("product", "")
                  for c in tape["Consumes"].where(step=step))


def _tool_path(tape, step: str, tag: str = "", wd: str = "") -> list[str]:
    """The step's tool, as something exec can actually run.

    A run step names its binary twice — `tool: t.name` for the dependency edge
    and `./{t.name}` in the argv — and the second copy is a literal path that
    relocation cannot follow. `{tool}` removes the copy: it resolves through the
    tool's `Product`, so it is `/usr/bin/cc` for a system tool and the overlay
    path for one this build just produced.

    `./` when the result has no directory component, because exec searches PATH
    for a bare name and would find another program of that name, or nothing,
    rather than the one in the working directory that was hashed.
    """
    s = tape["Step"].one(id=step)
    name = s.slots.get("tool", "") if s is not None else ""
    if _roots.is_rooted(name) and _is_remote(tape, step):
        return [_placed_leaf(name)]
    p = tape["Product"].one(name=name) if name else None
    path = (p.slots.get("pathname") or name) if p is not None else name
    if path and not os.path.isabs(path):
        path = from_workdir(path, wd)
    return [path if "/" in path else f"./{path}"] if path else []


def _output_paths(tape, step: str, tag: str, wd: str = "") -> list[str]:
    """Where the step's outputs go — through the overlay and relative to the
    step's working directory, so a recipe written `-o {outputs}` writes into
    the right place without knowing either exists."""
    return sorted(from_workdir(relocated(o.slots.get("pathname") or o.name, tag), wd)
                  for o in tape["Output"].where(step=step))


def _output_dir(tape, step: str, tag: str, wd: str = "") -> list[str]:
    """The DIRECTORY the step's outputs go in, through the overlay.

    For the recipes that are handed a destination rather than a filename —
    `protoc-c --c_out=<dir>`, `javac -d`, anything that decides its own output
    names. Without it they must spell the path, which `Isolated` forbids: a
    configured build relocates declared Outputs into `.build/var/<tag>/`, and a
    spelled path does not move with them.

    One directory or it refuses: a step whose outputs span two directories has
    no single `{outputs:dir}`, and a guess would write somewhere nobody
    declared.
    """
    dirs = {str(PurePosixPath(p).parent)
            for p in _output_paths(tape, step, tag, wd)}
    if len(dirs) != 1:
        raise EffectError(
            f"{step}: {{outputs:dir}} needs exactly one output directory, "
            f"got {sorted(dirs) or ['none']} — name the outputs individually "
            f"with {{outputs}}, or split the step")
    return sorted(dirs)


# Ordered longest-first so `{inputs:names}` is matched before `{inputs}` would
# swallow its prefix and leave a stray `:names}` in the command line.
_TOKENS = {
    "{inputs:names}": _input_names,
    "{inputs}": _input_paths,
    "{outputs:dir}": _output_dir,
    "{outputs}": _output_paths,
    "{tool}": _tool_path,
    OBJS_TOKEN: _input_names,
}


def builtin_registry(*, root: Path | None = None, cache=None,
                     dry_run: bool = False, source_root: Path | None = None,
                     local_slots=None) -> Registry:
    """The effects the scheduler declares, bound to local implementations.

    `cache` is optional: without one every step is a miss and the build is
    cold, which is what `--dry-run` and most tests want.

    `dry_run` simulates `exec.run` rather than short-circuiting the schedule:
    the handler asserts the facts a successful run would have produced, so the
    scheduler advances through its lifecycle and the plan comes out in
    dependency order with materialized argv, as a captured command stream is
    executed.
    """
    reg = Registry()
    base = Path(root) if root else Path.cwd()
    # Where sources are READ: the ref view in a
    # deployment, the root otherwise. Globs expand here; outputs stay in `base`.
    source = Path(source_root) if source_root else base

    @reg.handler("cache.key")
    def cache_key(session, step: str) -> None:
        """Key the step, and look it up while we are here.

        The lookup is LAZY — one key at a time, at the moment the step is keyed
        — rather than a hydration pass over the whole index at startup. An index
        holding a year of a tree's builds would otherwise be re-hashed in full to
        answer a two-step build.

        `Cached` is asserted BEFORE `StepKey`: rule `reuse` joins them and rule
        `run` negates on the same join, so both facts must be in hand for the
        pump that decides between them.

        **Default-deny is a decline at the lookup**, not a mangled key. A step
        declaring no `Consumes` keys on argv + tool + toolchain and nothing else,
        so no edit could invalidate it; it is told why and it is not offered an
        entry.
        """
        # Placement resolves HERE, inside the key, and its RESULT becomes a
        # fact. Before the key, because a non-local step's target is part of its
        # identity.
        #
        # Not on a dry run: `Unplaceable` fails the build, and a dry run checks
        # a graph that places on a fleet from a host with no fleet config.
        if not dry_run:
            _place(session, step, base)

        key = step_key(session, step)
        hit = None
        if not key.cacheable:
            session.uncacheable.append((step, key.reason))
        elif cache is not None:
            hit = cache.verified(key.digest, base)
            for e in hit or ():
                session.engine.assert_("Cached", name=e.name, step_key=key.digest,
                                       pathname=e.pathname, digest=e.digest)
        # A miss that differs from an entry only in the revision may be carried
        # across with its proof instead of run (carry.py). Never on a dry run,
        # which takes no cache.
        carried, refused = None, ""
        if key.cacheable and not hit and not dry_run and session.carry is not None:
            from . import carry as _carry              # carry.py imports this module
            carried, refused = _carry.find(session, cache, base, step)
            if carried is not None:
                _carry.apply(session, cache, step, key.digest, carried)
        # Said HERE, where the decision is made, and with the reason for every
        # step that will run (progress.py). Not on a dry run: a plan has no
        # cache, so every step "runs", and the plan is its own output.
        if session.progress.enabled and not dry_run:
            if hit:
                session.progress.reused(step, key.digest)
            elif carried is not None:
                session.progress.carried(step, carried.source, carried.changed)
            else:
                from .why import miss_reason      # why.py imports this module
                why = miss_reason(session, cache, base, step, key, session.prior)
                session.progress.will_run(step, f"{why}; {refused}" if refused else why)
        # The key's ACCOUNT, recorded next to the key itself. The digest is one
        # number: it can say a step's identity changed and never which of its
        # sections moved. These facts answer that, and they are
        # emitted from the same list `step_key` folded, so the record cannot
        # disagree with the hash.
        for kind, digest in key.parts:
            session.engine.assert_("KeyPart", step=step, kind=kind,
                                   digest=digest)
        session.engine.assert_("StepKey", step=step, step_key=key.digest)

    @reg.handler("glob.expand")
    def glob_expand(session, pattern: str) -> None:
        """Enumerate a source glob and DESUGAR each match into a GlobMatch.

        The fileset becomes explicit, content-addressed facts — the author's
        pattern rule then emits per-file Step/Output/Consumes exactly as a
        hand-written graph would, so step keys, the closure and replay see no
        difference. A glob is never a hidden shell expansion in an argv.

        Sorted, because the fileset is part of what the build hashes and a
        readdir-order-dependent graph is not reproducible. `**` recurses.

        ## A pattern that matches nothing is an error

        A graph turns each match into a `Consumes` edge, and those edges are the
        step key's `in` section. A pattern that matched nothing would remove its
        files from the consumer's key without a word, and a cached result would
        answer for them. No fact records a pattern that matched zero files, so
        it is refused here.

        Generated files are declared rather than globbed, so no pattern depends
        on a build having run.
        """
        if session.tape["GlobExpanded"].one(pattern=pattern) is not None:
            return                                  # sent-once guard
        session.engine.assert_("GlobExpanded", pattern=pattern)
        matched = 0
        # `@NAME/<pattern>` globs in that root's tree, and each match is
        # named `@NAME/<path>`, so it resolves there as a leaf.
        tree, glob, prefix = source, pattern, ""
        if _roots.is_rooted(pattern):
            why = _roots.why_not(pattern, getattr(session, "roots", None) or {})
            if why:
                raise LookupError(f"glob.expand: {why}")
            name, glob = _roots.split(pattern)
            tree, prefix = session.roots[name].tree, f"@{name}/"
        for path in sorted(tree.glob(glob)):
            if not path.is_file():
                continue
            matched += 1
            rel = path.relative_to(tree)
            session.engine.assert_(
                "GlobMatch", pattern=pattern, name=prefix + str(rel),
                stem=rel.stem,
                dir=(prefix + str(rel.parent) if rel.parent != Path(".")
                     else prefix.rstrip("/")),
                ext=rel.suffix.lstrip("."))
        if not matched:
            raise LookupError(
                f"glob.expand: the pattern {pattern!r} matched no files under "
                f"{source}. A declared fileset that expands to nothing is an "
                f"authoring error, not an empty set: whatever the author's "
                f"pattern rule derives from it — Step, Output, or the Consumes "
                f"edges that put these files in a step key — is silently absent, "
                f"so edits to the intended files stop invalidating any cache. "
                f"If the group moved, fix the pattern; if it is genuinely gone, "
                f"delete the `emit Glob` with it.")

    @reg.handler("exec.run")
    def exec_run(session, step: str, argv: str = "", step_key: str = "",
                 **_ignored) -> Deferred:
        """Run the recipe, hash what it declared, report all of it as facts.

        The failure contract is the load-bearing part: **exiting 0 while
        producing nothing is a failure.** A missing declared output is not a
        warning to be noticed later; it fails the step.

        Reports are held to the same contract: a declared `Report` that is
        missing or unparseable fails the step
        exactly as a missing Output does, and a report naming failing cases
        fails it whatever the exit code said.

        `step_key` is the rule's kwarg (scheduler.ds `run`), named so because
        `key` is a reserved word ([LLEX.9.5]). `**_ignored` would swallow a
        misspelt one silently, so the name is held to the scheduler's by
        tests/test_reserved_renames.py.
        """
        key = step_key
        session.engine.assert_("Dispatched", step=step)
        # Everything that reads the tape happens HERE, on the main thread:
        # `work` below runs in a worker and may not touch the engine, the tape
        # or the session.
        command = materialize(argv, session, step)
        # The command that RAN, in the record — not the template that generated
        # it. At dispatch, so a build that dies mid-step still accounts
        # for what it was doing.
        session.engine.assert_("Materialized", step=step, argv=command)

        if dry_run:
            # Assert what a SUCCESSFUL run would have produced, so the scheduler
            # keeps going and the next step becomes Ready in the order it really
            # would. Nothing touches the filesystem — no directories, no stamps,
            # no hashing — which is what lets a plan be taken of a tree that has
            # never been built.
            session.plan.append((step, command))
            tag = session.variant
            for o in session.tape["Output"].where(step=step):
                # A DISTINCT placeholder per output. One shared constant would
                # make every downstream step key identical, and a plan in which
                # two different objects hash alike is not the plan that would
                # run.
                session.engine.assert_(
                    "StepOutput", name=o.name, step=step,
                    pathname=relocated(o.slots.get("pathname") or o.name, tag),
                    digest=f"dry-run:{o.name}")
            session.engine.assert_("StepResult", step=step, exit=0)
            return None

        # After the dry-run return: a dry run executes nothing, so there is
        # nothing to refuse, and it checks graphs whose steps land on hosts it
        # cannot see.
        #
        # `--protect`: a step making a protected output may be reused or
        # carried, never rebuilt, and reaching here means it was neither. It
        # fails without running, and nothing is dispatched after it.
        refusal = _refusal(session, step)
        if refusal:
            session.errors_out.append(refusal)
            session.progress.refused(step, refusal)
            session.engine.assert_("StepResult", step=step, exit=1)
            return None

        # A step that belongs on another target never runs on this one: a
        # recipe for another architecture can succeed here and produce a
        # correctly named, wrong artifact.
        # Unplaceable first. `_place` asserts exactly one of Placement or
        # Unplaceable, so "no Placement" means the step could not be placed,
        # not the empty, local target. The rules say a build with an
        # unplaceable step has failed; this stops it running first.
        if session.tape["Unplaceable"].one(step=step) is not None:
            raise EffectError(
                f"{step}: no target's capabilities cover its `require`, so it "
                f"cannot run anywhere — least of all here")
        p = session.tape["Placement"].one(step=step)
        target = p.slots.get("target", "") if p else ""
        if not placement.is_local(target):
            # Queued, not started: a remote step waits for its host's turn,
            # behind whatever that host is running, and `start` is said when
            # it gets it (`_remote`).
            session.progress.queued(step, target)
            return _remote(session, step, command, target, base, key)
        session.progress.started(step, "local")

        # A recipe writes where it is told and does not create directories:
        # `cc -o out/a.o` and `cp x .build/var/<tag>/out.txt` both fail if the
        # parent is missing. In the base tree outputs usually land beside
        # sources that already exist; the overlay is a directory nothing has
        # created yet, so the harness makes the room it asked the recipe to
        # write into.
        for o in session.tape["Output"].where(step=step):
            p = base / relocated(o.slots.get("pathname") or o.name,
                                 session.variant)
            p.parent.mkdir(parents=True, exist_ok=True)
        # build-unit as a tool. A step whose `tool` is a `build.*` name is run by the
        # harness itself rather than spawned, because its input IS build-unit's own
        # Product table: it needs the {pathname, digest} join the build already
        # holds, and no external program can be handed that.
        #
        # After placement and after the output directories exist, so a builtin
        # gets the same treatment as a recipe up to the point of execution. It
        # is local-only: the Product table it reads is the coordinator's.
        s = session.tape["Step"].one(id=step)
        tool = s.slots.get("tool", "") if s else ""
        if tool.startswith(BUILTIN_PREFIX):
            return _builtin(session, step, tool, command, base, key)

        env = _environment(session.tape, step)
        caps = _captures(session.tape, step, base, session.variant)

        # Where the recipe runs — the root unless the step says otherwise. The
        # tokens above already expanded relative to this, so a graph mounted in
        # a subdirectory needs no edits to its recipes.
        cwd = base / workdir(session.tape, step)

        # Read on the MAIN thread: `step_timeout` raises on a malformed value,
        # and an EffectError raised in a worker becomes this step's result
        # instead of the whole build's error — so a typo in the variable would
        # fail one step and look like that step's problem.
        timeout = step_timeout()

        elapsed: list[float] = []
        span: list[int] = []           # began and ended, wall-clock ns

        # LOCAL SLOTS. With a ref view a local step runs in a slot clone of the
        # committed ref, not in this checkout: its inputs are staged in, it runs
        # there, and its declared outputs are copied back here, where `_finish`
        # hashes them. Everything the plan needs is read HERE, on the main thread.
        plan = (local_inputs(session, step, base,
                             slots.slots_dir(local_slots.top) / slots.REF_VIEW)
                if local_slots is not None else [])
        ran_in = dict(session.slot_of)
        out_rel = [relocated(o.slots.get("pathname") or o.name, session.variant)
                   for o in session.tape["Output"].where(step=step)]
        wd = workdir(session.tape, step)
        slot_used: list[int] = []
        # `--step-logs`: whatever the step does not capture goes to its own log
        # file rather than into the build's output.
        log = session.progress.log_path(step)

        def work() -> int:
            """The slow half, off-thread. Nothing but the subprocess.

            Exceptions escape: `Session._guard` turns them into a value `apply`
            sees, so a worker that dies cannot take its siblings' results down
            with it through `Future.result()`.
            """
            if local_slots is None:
                return run_in(cwd)
            n = local_slots.acquire()
            slot_used.append(n)
            try:
                tree = local_slots.prepare(n)
                for src, pathname, producer in plan:
                    if producer and ran_in.get(producer) == (placement.LOCAL, n):
                        continue           # ran in this slot; already there
                    slots.copy_file(src, tree / pathname)
                for rel in out_rel:
                    (tree / rel).parent.mkdir(parents=True, exist_ok=True)
                rc = run_in(tree / wd)
                if rc == 0:
                    # Only after success, as on the remote path: copying back a
                    # failed step's outputs would hand `_finish` a stale file.
                    for rel in out_rel:
                        found = (sorted(tree.glob(rel)) if remote.is_glob(rel)
                                 else [tree / rel])
                        for f in found:
                            if f.is_file():
                                slots.copy_file(f, base / f.relative_to(tree))
                return rc
            finally:
                local_slots.release(n)

        def run_in(where: Path) -> int:
            handles = {s: open(p, "wb") for s, p in caps.items()}
            if log is not None and len(handles) < 2:
                handles["log"] = open(log, "wb")
            started = time.monotonic()
            span.append(time.time_ns())
            try:
                return subprocess.run(
                    shlex.split(command), cwd=where, env=env,
                    timeout=timeout,
                    stdout=handles.get("stdout", handles.get("log")),
                    stderr=handles.get("stderr", handles.get("log"))).returncode
            except subprocess.TimeoutExpired:
                # `run` has already killed the child and reaped it. Local, so
                # there is nothing left running — unlike the remote path, which
                # has to say so.
                print(f"  run[{step}]: TIMEOUT after {timeout:.0f}s "
                      f"({STEP_TIMEOUT_ENV}) — killed", flush=True)
                return BUILD_RC_TIMEOUT
            finally:
                # Timed here and not around `apply`: with `--jobs > 1` a round's
                # applies are serialized behind the barrier, so anything measured
                # there would count queueing as work. A list because a worker
                # thread may not touch the session; the main thread reads it in
                # `apply`.
                elapsed.append(time.monotonic() - started)
                span.append(time.time_ns())
                for fh in handles.values():
                    fh.close()

        def apply(result) -> None:
            if slot_used:
                session.slot_of[step] = (placement.LOCAL, slot_used[0])
            if elapsed:
                session.engine.assert_("Timing", step=step,
                                       ms=int(elapsed[0] * 1000))
            if len(span) == 2:
                # When, not how long: on the wall clock a partner's record keeps,
                # so it can say which steps shared a window.
                session.engine.assert_("Ran", step=step, began=span[0], ended=span[1])
            _finish(session, step, command, result, base, key)

        return Deferred(key=step, work=_says_exit(session.progress, step, work),
                        apply=apply)

    return reg


def _says_exit(progress, step: str, work):
    """`work`, saying `exited` the moment it returns or raises.

    Off-thread, beside the process, and so before the round's barrier: `done`
    waits for every sibling in the round (`Session._settle`), so without this a
    step that had ended would read as running until the slowest one did.
    `progress` is captured on the main thread; it locks its own output."""
    def wrapped():
        code = None
        try:
            code = work()
            return code
        finally:
            progress.exited(step, code if isinstance(code, int) else None)
    return wrapped


def _refusal(session, step: str) -> str:
    """Why this step may not run under `--protect`, or "" if it may."""
    if session.halted is not None:
        return (f"{step}: not run — the build stopped at {session.halted}, "
                f"which --protect refused")
    if not session.protect:
        return ""
    import fnmatch
    tag = session.variant
    for o in session.tape["Output"].where(step=step):
        path = relocated(o.slots.get("pathname") or o.name, tag)
        for glob in session.protect:
            if fnmatch.fnmatchcase(path, glob) or fnmatch.fnmatchcase(o.name, glob):
                session.halted = step
                return (f"{step}: would rebuild {path}, which --protect {glob!r} "
                        f"allows only to be reused or carried")
    return ""


def local_inputs(session, step: str, base: Path,
                 ref_clone: Path) -> list[tuple[Path, str, str]]:
    """What a local slot needs copied in: (file here, root-relative pathname,
    producing step or "").

    ONE KIND OF INPUT: a PRODUCED one — the caller skips one whose producer
    ran in the same slot. A source leaf needs nothing staged, because the slot is
    a clone of the same ref the leaf was read from, and a leaf absent from the
    ref does not resolve at all (`resolve`), so an earlier invocation's output
    cannot reach a step that never declared it.
    """
    tape = session.tape
    plan: list[tuple[Path, str, str]] = []
    # The ref view's whole CLONE, not the build root inside it: a leaf may be
    # named outside its own root (`../../src/libds/libds.a`) and still be in the
    # ref.
    ref_clone = ref_clone.resolve()
    for c in tape["Consumes"].where(step=step):
        product = c.product
        p = tape["Product"].one(name=product)
        out = tape["Output"].one(name=product)
        if out is not None:
            pathname = (p.slots.get("pathname") if p else None) or product
            plan.append((base / pathname, pathname, out.slots.get("step", "")))
            continue
        # Everything else is a source leaf, and a source leaf resolves from the
        # ref view — which is what this slot is a clone of. Nothing to copy.
    return sorted(plan, key=lambda t: t[1])


def _within(path: Path, tree: Path) -> bool:
    try:
        path.relative_to(tree)
        return True
    except ValueError:
        return False


def staged_inputs(session, step: str, base: Path) -> list[tuple[Path, str]]:
    """The consumed inputs a remote step needs COPIED to it, as (local, pathname).

    A remote step's inputs arrive by `[repo] sync` and nothing else, so an input
    the coordinator BUILT is simply absent on the far host. This selects exactly
    those.

    TWO KINDS OF INPUT need no copy:

    * a repo source — `git` already put it there. Recognised by having no
      producing `Output`: the harness hashed it from the tree as a leaf.
    * a product that RAN IN THIS SAME SLOT earlier in this build — already at its
      pathname in the slot's tree, because the slot is synced once per build.

    EVERY OTHER PRODUCT IS COPIED from the coordinator: one built on the
    coordinator, one built in another slot or on a third host, and one a cache
    hit supplied without running anywhere. A remote producer is never trusted to
    have left its output "already there": every remote output is fetched back to
    the coordinator and every cache hit is on the coordinator, so the
    coordinator always holds the bytes, and "where did it run" is the only
    question.

    Pure: it reads the tape and returns a plan. The moving is `stage_argvs`'s,
    and the split is what makes this testable without a host.

    Asks `session.slot_of` where THIS step runs; a step with no entry matches no
    producer, and is staged everything. The remote path itself cannot ask that
    on the main thread — a step's slot is chosen by its worker — so it takes
    `staged_plan` and filters it with `still_to_stage` once the slot is known,
    as the local path does.
    """
    return still_to_stage(staged_plan(session, step, base),
                          session.slot_of.get(step), session.slot_of)


def staged_plan(session, step: str, base: Path) -> list[tuple[Path, str, str]]:
    """Every PRODUCED input of a remote step, as (local, pathname, producer):
    the candidates for staging before it is known which slot the step runs in.
    A repo source is not one — `git` put it there."""
    tape = session.tape
    plan: list[tuple[Path, str, str]] = []
    for c in tape["Consumes"].where(step=step):
        product = c.product
        out = tape["Output"].one(name=product)
        if out is None:
            continue                       # a repo source; git put it there
        p = tape["Product"].one(name=product)
        pathname = (p.slots.get("pathname") if p else None) or product
        plan.append((base / pathname, pathname, out.slots.get("step", "")))
    return sorted(plan, key=lambda t: t[1])


def still_to_stage(plan: list[tuple[Path, str, str]], here: tuple[str, int] | None,
                   ran_in: dict[str, tuple[str, int]]) -> list[tuple[Path, str]]:
    """The part of `plan` a step running in `here` (alias, slot) needs copied.

    `ran_in` is `session.slot_of`, or a copy of it taken on the main thread.
    `slot_of` rather than Placement: Placement says where a step was SCHEDULED,
    including a step a cache hit satisfied without running, and a
    coordinator-built product carries `target="localhost"`, which must not be
    read as "built on a host". Only a step that ran in this build
    has an entry, so a cache hit is always staged."""
    return [(local, pathname) for local, pathname, producer in plan
            if not (here is not None and producer and ran_in.get(producer) == here)]


def _remote(session, step: str, command: str, target: str, base: Path,
            key: str) -> Deferred:
    """Run a step on another host and bring its declared Outputs back.

    Three commands, one connection for the first two (`remote.run_argv`), then
    one fetch per declared Output. Everything after that is the local path
    unchanged: `_finish` hashes what arrived, checks the output contract, writes
    the stamps. A digest computed here shows the bytes arrived.

    The step is Deferred like any other, so a remote step and a local one settle
    through the same loop: `drain`'s barrier, or `run`'s pipelining.

    ## Where it runs is decided when it is ready to run

    `target` is the step's HOME: the hash pick `_place` recorded when it was
    keyed. The step asks the session's `SlotTable` for a host and a slot among
    every eligible remote target — home first if its host has a slot free, else
    the host with the most free. Under `run`'s pipelining it asks in its
    `claim`, on the main thread, before it has a worker, and while all of them
    are full it is kept back rather than started: a step waiting inside a
    worker would hold one an idle host's step needs (the pool is `--jobs`
    wide). Under `drain`'s barrier the worker asks, and waits. The slot is given
    back the moment the work ends. `apply` records where the step ran:
    `slot_of`, and `Placement` re-asserted if it ran somewhere other than home.

    Only REMOTE targets are candidates. A step whose home is this machine took
    the local path before reaching here, and one homed on a host does not move
    to this machine: the two paths materialize leaves differently, and
    the argv is materialized before the choice.

    ## An image target is prepared before its first step runs
    With build.ini's `[docker] prepare`, the worker that has a slot runs the
    target's preparation first (`prepare_target`), once per build per target;
    the target's other steps wait for it in their slots, and every other
    target's steps run meanwhile. A failed preparation fails that target for the
    build: the step gives its slot back and is placed on another of its targets
    that has not failed, and with none left it fails saying why. `claim` offers
    no failed target.
    """
    cp = remote.load(base)
    ref = remote.repo_ref(cp, base)
    if session.fleet is None:
        session.fleet = placement.SlotTable(remote.host_slots(cp))
    fleet = session.fleet
    candidates = sorted(
        t for t in (e.slots.get("target", "")
                    for e in session.tape["Eligible"].where(step=step))
        if t and not placement.is_local(t)) or [target]
    outputs = [(o.name, relocated(o.slots.get("pathname") or o.name,
                                  session.variant))
               for o in session.tape["Output"].where(step=step)]
    # Main thread — same reason as the local path: a malformed value should be
    # the build's error, not one step's result.
    timeout = step_timeout()
    # Named before the recipe runs, because a handle invented AFTER the timeout
    # would name nothing. The container is otherwise anonymous, and a dead ssh
    # client would leave the coordinator unable to say what is still running,
    # let alone stop it. The worker names it again with its slot; this call is here so a bad run
    # id is the build's error, raised on the main thread.
    remote.step_handle(step, key)
    # Main thread, like `timeout` and `handle` above: reading the tape from a
    # worker while other steps assert into it is the race those two avoid, and a
    # staging plan is just as much a decision made from the graph. What depends
    # on the SLOT — whether a product already sits in its tree — is decided by
    # the worker once it has one, from this copy of where steps ran.
    plan = staged_plan(session, step, base)
    ran_in = dict(session.slot_of)
    env = declared_env(session.tape, step)
    # The named roots the step reads: `materialize` left `{root:NAME}`
    # in a placed step's command, for the host it lands on to answer. Every
    # host it may land on must have the root, which is the build's error and so
    # said here, on the main thread.
    used = [session.roots[n] for n in _roots.used_by(command)]
    for t in candidates:
        for r in used:
            remote.root_checkout(cp, remote.parse_target(t), r)
    # Each candidate's `[docker] prepare`, "" for none: read here, so a
    # bad placeholder is the build's error, on the main thread.
    prepare = {t: remote.target_prepare(cp, remote.parse_target(t)) for t in candidates}
    # Where the recipe runs, as the local path runs it (`base / workdir`): the
    # argv was materialized relative to it.
    wd = workdir(session.tape, step)
    # `{jobs}`: the host the step lands on answers it, from its own
    # cores and memory shared among its `[slots]`. `ran` is the command with
    # the count in it, for the record (`apply`).
    host_slots = remote.host_slots(cp) if _jobs.used(command) else {}
    ran: list[str] = []
    # `--step-logs`: the sync, the staging and the recipe's output, all of what
    # the host said for this step, in its own file.
    log = session.progress.log_path(step)
    # (target, slot) the worker was given; read by `apply` on the main thread.
    placed: list[tuple[str, int]] = []
    # What `claim` took on the main thread before the step got a worker: its
    # (target, slot), or why it can run nowhere (every eligible slot blocked).
    claimed: list[tuple[str, int]] = []
    refused: list[placement.SlotsBlocked] = []
    # (target, command, exit, ms) for a preparation this step's worker ran;
    # `apply` records it.
    prepared_here: list[tuple[str, str, int, int]] = []

    def live() -> list[str]:
        """The candidates whose preparation has not failed in this build."""
        return [t for t in candidates if not prepare_failed(session, t)]

    def unprepared() -> int:
        """Fail the step: every target it could run on failed to prepare. Its
        exit status is the first one's."""
        with _SYNC_LOCK:
            failed = [(t, *session.prepared[t]) for t in candidates]
        why = "; ".join(f"{t}: exit {rc}" + (f"\n{said}" if said else "")
                        for t, rc, said in failed)
        session.errors_out.append(
            f"{step}: no target it can run on could be prepared "
            f"(build.ini [docker] prepare) — {why}")
        return failed[0][1]

    def claim() -> bool:
        """Main thread, before a worker (`Session._offer`): hold a slot now, or
        say not yet, so a step that would only wait for its host does not hold
        a worker while it waits. A step with every eligible slot blocked, or
        every eligible target failed to prepare, is let start, and its work
        fails it saying why."""
        here = live()
        if not here:
            return True
        try:
            got = fleet.try_acquire(step, here)
        except placement.SlotsBlocked as e:
            refused.append(e)
            return True
        if got is None:
            return False
        claimed.append(got)
        return True

    def ready_target(where: str, slot: int, logfh) -> tuple[str, int] | None:
        """(target, slot) the step runs in once its target is prepared,
        or None when no target it could run on prepares. A step whose target
        fails to prepare gives the slot back and moves to another of its
        targets that has not failed, if it has one."""
        while True:
            try:
                got = prepare_target(session, where, prepare.get(where, ""), logfh)
            except BaseException:
                # Before `work`'s try/finally holds the slot: give it back.
                fleet.release(remote.parse_target(where).alias, slot)
                raise
            if got[2] is not None:
                prepared_here.append((where, prepare.get(where, ""), got[0], got[2]))
            if got[0] == 0:
                return where, slot
            fleet.release(remote.parse_target(where).alias, slot)
            others = live()
            if not others:
                return None
            where, slot = fleet.acquire(step, others)

    def work() -> int:
        logfh = open(log, "wb") if log is not None else None
        try:
            if refused:
                raise refused[0]
            if not claimed and not live():
                return unprepared()
            # Taken by `claim` under `run`'s pipelining; under `drain`'s barrier
            # nothing claimed, and the worker waits for a slot itself.
            where, slot = claimed[0] if claimed else fleet.acquire(step, live())
            ready = ready_target(where, slot, logfh)
            if ready is None:
                return unprepared()
            where, slot = ready
            placed.append((where, slot))
            tgt = remote.parse_target(where)
            try:
                staged = still_to_stage(plan, (tgt.alias, slot), ran_in)
                handle = remote.step_handle(step, key, slot=slot)
                # The slot's turn, for the whole step: sync, staging, recipe and
                # the fetch of its outputs, which another step in the slot could
                # otherwise overwrite before they arrive.
                with host_turn(tgt.alias, slot):
                    session.progress.started(step, where)
                    return _remote_work(logfh, tgt, slot, staged, handle)
            finally:
                # A no-op for a slot the step BLOCKED (below).
                fleet.release(tgt.alias, slot)
        finally:
            if logfh is not None:
                logfh.close()

    def _remote_work(logfh, tgt, slot: int, staged, handle: str) -> int:
        # The FIRST step in a slot syncs its tree; the rest run against what
        # that sync (and the steps since) left. Syncing per step would let
        # `reset --hard` + `clean -qfdx` delete the previous step's work in that
        # same tree.
        #
        # Marked before the run and left marked if the run fails: a failed step
        # is reported as a failure, and re-syncing on the next one would wipe
        # what the steps before it left.
        #
        # `_SYNC_LOCK` makes check-and-mark atomic, so two steps cannot both
        # claim to be first. That alone is not enough: it does not hold across
        # the RUN, and `sync=first` means the first step's run is where
        # `[repo] sync`'s `reset --hard` + `clean -qfdx` happens. At --jobs > 1 a
        # second step in the same slot could start into a tree being wiped
        # underneath it.
        #
        # The slot's turn is taken first (`work`, above), before the
        # check-and-mark: deciding `first` and then reaching for the lock would
        # leave a window where a later step sees a free lock because the
        # syncing step has not claimed it yet.
        #
        # It is held for the whole step, every step, not only a slot's first:
        # two later steps in one slot would otherwise share a tree.
        with _SYNC_LOCK:
            first = (tgt.alias, slot, ref) not in session.synced
            session.synced.add((tgt.alias, slot, ref))
        # The host's copy of each named root the step reads, synced to the
        # root's ref once per build per host, under that tree's own
        # lock: steps in other slots read it, and none may start while it syncs.
        here = {r.name: remote.root_tree(cp, tgt, r) for r in used}
        try:
            for r in used:
                with _root_lock(tgt.alias, r.name):
                    if (tgt.alias, r.name, r.ref) not in session.synced_roots:
                        subprocess.run(remote.root_prepare_argv(cp, tgt, r),
                                       check=True, timeout=timeout,
                                       stdout=logfh, stderr=logfh)
                        session.synced_roots.add((tgt.alias, r.name, r.ref))
        except subprocess.TimeoutExpired:
            print(f"  run[{step}]: TIMEOUT after {timeout:.0f}s "
                  f"({STEP_TIMEOUT_ENV}) syncing a named root on {tgt.alias}",
                  flush=True)
            return BUILD_RC_TIMEOUT
        here_cmd = command
        if _jobs.used(command):
            here_cmd = _jobs.substitute(command, _jobs.count(
                _host_resources(session, cp, tgt, timeout),
                host_slots.get(tgt.alias, 1)))
        ran.append(here_cmd)
        try:
            # Inputs the coordinator built are copied over before the recipe
            # runs.
            #
            # The order: `[repo] sync` ends in `clean -qfdx`, so anything
            # staged before it is deleted by it, and the sync is normally
            # issued inside the recipe's remote command (`sync=first`). So
            # when a step both syncs and stages, the sync is issued as its own
            # command first and the recipe then runs with `sync=False`.
            #
            # `session.synced` was already marked under the lock above, so
            # the split changes when the sync happens, never whether.
            sync_in_run = first
            if staged:
                if first:
                    # Healed first, as every step is: this sync's
                    # `clean -qfdx` meets whatever the last run left.
                    subprocess.run(
                        remote.prepare_argv(cp, tgt, slot, ref),
                        check=True, timeout=timeout,
                        stdout=logfh, stderr=logfh)
                    sync_in_run = False
                for stage_cmd in (argv for local, pathname in staged
                                  for argv in remote.stage_argvs(
                                      cp, tgt, local, pathname, slot=slot)):
                    subprocess.run(stage_cmd, check=True, timeout=timeout,
                                   stdout=logfh, stderr=logfh)
            r = subprocess.run(
                remote.run_argv(cp, tgt, here_cmd, ref=ref, sync=sync_in_run,
                                handle=handle, slot=slot, env=env,
                                out_dirs=[str(PurePosixPath(p).parent)
                                          for _, p in outputs],
                                cwd=wd, roots=here),
                timeout=timeout, stdout=logfh, stderr=logfh)
        except subprocess.TimeoutExpired:
            # The ssh client is dead; the remote process may not be: ssh does
            # not forward a signal to the far side. The timeout bounds the
            # build; the reap below is separate, and says whether it worked.
            #
            # Not a remote `timeout(1)` prefix: it is absent from macOS base,
            # so it would not apply on a macOS host.
            gone, detail = remote.reap(cp, tgt, handle, slot=slot)
            verdict = "reaped" if gone else "NOT REAPED"
            print(f"  run[{step}]: TIMEOUT after {timeout:.0f}s "
                  f"({STEP_TIMEOUT_ENV}) on {tgt.alias} — {verdict}: "
                  f"{detail}", flush=True)
            if not gone:
                # The reap did not work, so something may still be running
                # in this slot's tree. The slot is blocked for the rest of the
                # build; the host's other slots carry on. Reported as an error.
                fleet.block(tgt.alias, slot, f"{step} timed out unreaped")
                session.errors_out.append(
                    f"{step}: timed out on {tgt.alias} slot {slot} and the step "
                    f"could not be reaped — {detail}. Nothing more runs in that "
                    f"slot in this build; check its tree before the next.")
            return BUILD_RC_TIMEOUT
        if r.returncode:
            return r.returncode
        # Only after the recipe succeeded: fetching the outputs of a failed step
        # would hand `_finish` a stale artifact from a previous run and let the
        # output contract pass on it.
        # Bounded too: bringing an artifact back is inside the step, and an scp
        # over a wedged connection hangs as a recipe would. One runs per
        # declared Output.
        try:
            for _, pathname in outputs:
                # A declared Output may be a PATTERN (a wheel cannot name its
                # own ABI tag), and it is resolved on the host that produced the
                # file so each match arrives under its REAL name. Fetching the
                # pattern itself would ship a file literally named
                # `*macosx*.whl`.
                for real in remote.resolve_output(cp, tgt, pathname,
                                                  timeout=timeout, slot=slot):
                    local = base / real
                    local.parent.mkdir(parents=True, exist_ok=True)
                    got = subprocess.run(remote.fetch_argv(cp, tgt, real, local, slot=slot),
                                         timeout=timeout)
                    if got.returncode:
                        return got.returncode
        except subprocess.TimeoutExpired:
            print(f"  run[{step}]: TIMEOUT after {timeout:.0f}s "
                  f"({STEP_TIMEOUT_ENV}) fetching outputs from {tgt.alias}. The "
                  f"recipe SUCCEEDED; the artifact did not arrive.", flush=True)
            return BUILD_RC_TIMEOUT
        return 0

    def apply(result) -> None:
        for target_, command_, exit_, ms_ in prepared_here:
            session.engine.assert_("Prepared", target=target_, command=command_,
                                   exit=exit_, ms=ms_)
        if placed:
            where, slot = placed[0]
            # So a later step's staging can ask whether this one ran in its
            # slot — recorded whether the step passed or failed.
            session.slot_of[step] = (remote.parse_target(where).alias, slot)
            # The record says where the step RAN. Only when it differs from
            # home: `_place` already recorded home.
            if where != target:
                session.engine.assert_("Placement", step=step, target=where)
        # The command that ran, `{jobs}` answered by its host, replaces the one
        # dispatch recorded with the token in it.
        if ran and ran[0] != command:
            session.engine.assert_("Materialized", step=step, argv=ran[0])
        _finish(session, step, command, result, base, key)

    return Deferred(key=step, work=_says_exit(session.progress, step, work),
                    apply=apply, claim=claim)


BUILTIN_PREFIX = "build."


def builtin_digest(name: str) -> str:
    """The identity of a `build.*` builtin, for the step key.

    A builtin is a leaf like any tool — `tool: "cc"` hashes /usr/bin/cc, which is
    what makes a compiler upgrade invalidate everything built with it. A builtin
    has no file to hash, so this stands in for one.

    It folds this module's bytes, not only the name: the builtin's behaviour
    lives here, so a change to how the manifest is written moves the key of
    every step that uses it, as a compiler's upgrade does.

    Any edit to effects.py re-keys builtin steps. For
    `build.manifest` that is nearly free: it is a projection of digests the build
    already holds, so redoing it is two file writes.
    """
    h = hashlib.sha256()
    h.update(name.encode())
    h.update(b"\0")
    try:
        h.update(Path(__file__).read_bytes())
    except OSError:                      # installed without source; name-only
        h.update(b"<no source>")
    return h.hexdigest()


def _builtin(session, step: str, tool: str, command: str, base: Path,
             key: str) -> Deferred:
    """Dispatch a `build.*` tool to its implementation.

    There are two:

      * `build.manifest` — a release's final step, and nothing else can
        produce it.
      * `build.pack` — deterministic archiving keyed on DECLARED Products. As a
        builtin its inputs are the Products build-unit already holds digests
        for, so what goes in the archive is a graph fact, not something a
        script decides from paths it globs.

    Any other name fails, naming the tool. Exec'ing it would run the step's
    arguments as a program, and the error would name the first argument.
    """
    if tool == "build.manifest":
        return _manifest(session, step, command, base, key)
    if tool == "build.pack":
        return _pack(session, step, command, base, key)
    raise EffectError(
        f"{step}: tool {tool!r} is not a build-unit builtin. The builtins are "
        f"build.manifest and build.pack; a check is a step declared as a "
        f"stamp, which honours `require`.")


def _manifest(session, step: str, command: str, base: Path,
              key: str) -> Deferred:
    """`build.manifest SUMS JSON VERSION [COMMIT | @PATH]` — SHA256SUMS +
    manifest.json.

    COMMIT is the release commit, as an argument; `@PATH` reads it from a file
    the step consumes (`_commit_from`), so the commit need not
    be a build-wide `-D` that moves every step's key.

    A projection of build-unit's Product table, not a re-hash: the digests
    written are the ones the build recorded, so the manifest cannot disagree
    with the `.buildstate`.

    The author declares only `Consumes`; there is no file list to keep in step.
    A consumed product with no recorded pathname or digest is SKIPPED: a handle
    that resolves to products on another host.

    Everything that reads the tape happens here, on the main thread; `work`
    below only writes bytes.
    """
    args = shlex.split(command)
    if len(args) < 3:
        raise EffectError(
            f"{step}: build.manifest needs `SUMS JSON VERSION [COMMIT | @PATH]`, "
            f"got {command!r}")
    tag = session.variant
    sums = base / relocated(args[0], tag)
    jsonp = base / relocated(args[1], tag)
    version = args[2]
    # Optional, and ABSENT rather than empty in the output when it is not
    # supplied: a `"commit": ""` would satisfy a reader checking for the key and
    # tell it nothing, an inert check.
    commit = args[3] if len(args) > 3 else ""
    # `@<path>`: the commit is the content of a file the step CONSUMES. As an
    # argument it must be a build-wide `-D`, and every `-D` is in every step's
    # key, so a new commit would miss every key of a release; as a consumed
    # file it is in this step's key alone, through its digest, which is all
    # that must follow the commit.
    via = ""
    if commit.startswith("@"):
        commit, via = _commit_from(session, step, commit[1:], base)

    # (basename, digest, path), sorted — shared with build.pack, because the two
    # must agree about what the release contains (see _consumed_artifacts). The
    # commit file is an input of the manifest, not an asset of the release.
    arts = _consumed_artifacts(session, step, base)
    if via:
        arts = [a for a in arts if a[2] != base / relocated(via, tag)]
    # `built_at` per artifact, only when the commit is known: the revision the
    # bytes were built at, which a carried artifact's is not this one. Raises
    # here, on the main thread, when a carry chain does not reach `commit`.
    built = _built_at(session, step, commit, skip=via) if commit else {}

    def work() -> int:
        sums.parent.mkdir(parents=True, exist_ok=True)
        jsonp.parent.mkdir(parents=True, exist_ok=True)
        print(f"  run[{step}]: build.manifest {len(arts)} artifact(s) -> "
              f"{args[0]}, {args[1]} (v{version})", flush=True)
        # Two spaces between digest and name: the `sha256sum -c` format.
        sums.write_text("".join(f"{d}  {n}\n" for n, d, _ in arts),
                        encoding="utf-8")
        rows = []
        for name, digest, path in arts:
            try:
                size = path.stat().st_size
            except OSError:
                size = -1                       # -1 when stat fails
            rows.append(f'    {{"name": {json.dumps(name)}, '
                        f'"digest": {json.dumps(digest)}, "bytes": {size}'
                        + (f', "built_at": {json.dumps(built[name])}' if commit else "")
                        + "}")
        # `signed: false`, written rather than omitted. Signing happens
        # afterwards, on another host, so a build writes false, and the
        # signer rewrites it to true with the fingerprint once a signature
        # exists and verifies.
        #
        # `commit`: the source this release was cut from, which a provenance
        # check reads.
        jsonp.write_text(
            "{\n  " + f'"version": {json.dumps(version)}' + ",\n"
            + (f'  "commit": {json.dumps(commit)},\n' if commit else "")
            + '  "signed": false,\n'
            + '  "artifacts": [\n' + ",\n".join(rows) + "\n  ]\n}\n",
            encoding="utf-8")
        return 0

    def apply(result) -> None:
        _finish(session, step, command, result, base, key)

    return Deferred(key=step, work=_says_exit(session.progress, step, work),
                    apply=apply)


_COMMIT = re.compile(r"[0-9a-fA-F]{40}")


def _commit_from(session, step: str, ref: str, base: Path) -> tuple[str, str]:
    """`build.manifest`'s `@<path>`: the commit in a file the
    step consumes, and that Product's pathname.

    `<path>` names one of the step's consumed Products, by its pathname or its
    name, and nothing else: a file the step does not declare would be read
    without being in its key, so a new commit would not move the manifest's key
    and a warm store could answer with an old commit's manifest. The content,
    less its trailing newline, is the commit, and must be 40 hex characters.

    Main thread, before a byte is written, like the carry-chain refusal: a bad
    commit stops the step by name rather than writing a manifest that names it.
    """
    if not ref:
        raise EffectError(f"{step}: build.manifest's `@` names no file")
    tape = session.tape
    pathname = None
    for c in tape["Consumes"].where(step=step):
        p = tape["Product"].one(name=c.product)
        have = (p.slots.get("pathname") if p is not None else None) or c.product
        if ref in (c.product, have):
            pathname = have
            break
    if pathname is None:
        raise EffectError(
            f"{step}: build.manifest takes its commit from @{ref}, which is not one "
            f"of the step's consumed Products. Declare it in the step's `reads`, so "
            f"the manifest's key follows the commit.")
    path = base / relocated(pathname, session.variant)
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as e:
        raise EffectError(f"{step}: cannot read the commit from @{ref}: {e}") from None
    commit = text.removesuffix("\n")
    if not _COMMIT.fullmatch(commit):
        raise EffectError(
            f"{step}: @{ref} holds {commit[:60]!r}, which is not a commit: "
            f"build.manifest takes 40 hex characters and a trailing newline")
    return commit, pathname


def _built_at(session, step: str, commit: str, *, skip: str = "") -> dict[str, str]:
    """For each product the manifest step consumes, the revision its bytes were
    built at, by basename.

    A product's producing step either ran or was reused at this build's
    revision -- its key folds the revision, so a hit is a build at it -- or it
    was CARRIED, and carry.py recorded `Provenance kind: "carry"` with the
    revision X the entry came from and the revision Y it was moved to. `built_at`
    is X for a carried product and the manifest's commit for every other.

    THE REFUSAL. A carry is proved against the build's revision, so its `to` is
    the revision every step keyed on. The manifest's commit is a separate
    argument, and an operator can pass one that is not that revision; a manifest
    would then name a commit no asset answers for, with `built_at` values the
    reader cannot chain to it. That is refused here, by the step, before a byte
    is written.

    `skip` is the pathname of the file the commit was read from (`@<path>`): an
    input of the manifest, not an asset of the release.
    """
    tape = session.tape
    out: dict[str, str] = {}
    for c in tape["Consumes"].where(step=step):
        p = tape["Product"].one(name=c.product)
        if p is None or not (p.slots.get("digest") and p.slots.get("pathname")):
            continue
        if skip and p.slots["pathname"] == skip:
            continue
        name = PurePosixPath(p.slots["pathname"]).name
        o = tape["Output"].one(name=c.product)
        producer = o.slots.get("step", "") if o is not None else ""
        src = to = ""
        if producer:
            for pv in tape["Provenance"].where(kind="carry", subject=producer):
                if pv.slots.get("attr") == "from":
                    src = pv.slots.get("val", "")
                elif pv.slots.get("attr") == "to":
                    to = pv.slots.get("val", "")
        if src:
            if to != commit:
                raise EffectError(
                    f"{step}: {name} was carried from {src[:12]} to {to[:12]}, "
                    f"but the manifest names {commit[:12]}; the carry chain does "
                    f"not reach the release commit")
            out[name] = src
        else:
            out[name] = commit
    return out


def _consumed_artifacts(session, step: str, base: Path) -> list[tuple[str, str, Path]]:
    """The step's Consumed Products as `(basename, digest, path)`, sorted.

    Shared by `build.manifest` and `build.pack` because the two must agree:
    `SHA256SUMS` lists what the archive contains.

    A product with no recorded pathname or digest is SKIPPED: a handle that
    resolves to products on another host. Sorted by BASENAME, which is also the
    archive's member order: the sort is what makes the bytes stable across two
    runs whose fact iteration happened to differ.
    """
    tag = session.variant
    arts: list[tuple[str, str, Path]] = []
    for c in session.tape["Consumes"].where(step=step):
        p = session.tape["Product"].one(name=c.product)
        if p is None:
            continue
        digest = p.slots.get("digest") or ""
        pathname = p.slots.get("pathname") or ""
        if not digest or not pathname:
            continue
        arts.append((PurePosixPath(pathname).name, digest,
                     base / relocated(pathname, tag)))
    arts.sort(key=lambda a: a[0])
    return arts


# A ustar member, field by field. Kept as constants rather than magic numbers inline because the checksum below sums the
# whole header, so a wrong offset produces a VALID archive with wrong metadata —
# it would extract fine and differ in bytes, which is the failure this tool
# exists to prevent.
_TAR_BLOCK = 512


def _ustar_header(name: str, size: int) -> bytes:
    """One deterministic POSIX ustar header: mode 0644, uid/gid 0, mtime 0.

    mtime is 0, not `SOURCE_DATE_EPOCH`: a constant makes the archive a pure
    function of its contents.

    The arcname is the basename, so an archive does not encode the build root.
    """
    h = bytearray(_TAR_BLOCK)
    encoded = name.encode()[:99]
    h[0:len(encoded)] = encoded
    h[100:107] = b"0000644"                      # mode
    h[108:115] = b"0000000"                      # uid
    h[116:123] = b"0000000"                      # gid
    h[124:135] = f"{size:011o}".encode()         # size, 11 octal digits
    h[136:147] = f"{0:011o}".encode()            # mtime 0
    h[148:156] = b" " * 8                        # checksum field spaces while summing
    h[156] = ord("0")                            # typeflag: regular file
    h[257:262] = b"ustar"                        # magic "ustar\0" (263 stays NUL)
    h[263:265] = b"00"                           # version
    checksum = sum(h)
    h[148:154] = f"{checksum:06o}".encode()      # 6 octal digits, then NUL...
    h[154] = 0
    h[155] = ord(" ")                            # ...then a space
    return bytes(h)


def _pack(session, step: str, command: str, base: Path, key: str) -> Deferred:
    """`build.pack OUT` — the Consumed Products as a deterministic .tar.gz.

    Identical inputs give identical bytes: the `tar --sort --mtime=0 --owner=0 |
    gzip -n` equivalent, done from build-unit's own fact store rather than from a
    directory walk. What goes in is DECLARED — the step's Consumes edges — so
    adding a file to the archive means adding an edge, and the graph knows.

    The member format is fixed field for field: mode 0644, uid/gid 0, mtime 0,
    basename arcname, typeflag '0', ustar magic, two zero blocks to close.
    Written by hand rather than through `tarfile`, which writes uname/gname
    from the running process unless filtered and records a
    `devmajor`/`devminor` this leaves NUL.

    The gzip wrapper is Python's, which writes OS=255 in the header, so it is
    not byte-identical to zlib's `gzopen` (OS=3). The property being bought is
    that TWO RUNS agree. `mtime=0` and `filename=""` are set explicitly, because GzipFile otherwise records
    `time.time()` and the output path in the header and the archive differs when
    every byte of the tar inside it is the same.
    """
    args = shlex.split(command)
    if len(args) < 1:
        raise EffectError(f"{step}: build.pack needs `OUT`, got {command!r}")
    out = base / relocated(args[0], session.variant)
    arts = _consumed_artifacts(session, step, base)

    def work() -> int:
        import gzip
        out.parent.mkdir(parents=True, exist_ok=True)
        print(f"  run[{step}]: build.pack {len(arts)} file(s) -> {args[0]}",
              flush=True)
        # Level 9 and mtime 0; the compression level is part of the output bytes, so it is part of the
        # contract rather than a tuning knob.
        with open(out, "wb") as raw:
            with gzip.GzipFile(filename="", mode="wb", fileobj=raw, mtime=0,
                               compresslevel=9) as gz:
                for name, _digest, path in arts:
                    try:
                        payload = path.read_bytes()
                    except OSError as exc:
                        print(f"build.pack: cannot add {path}: {exc}",
                              file=sys.stderr, flush=True)
                        return 1
                    gz.write(_ustar_header(name, len(payload)))
                    gz.write(payload)
                    pad = (-len(payload)) % _TAR_BLOCK
                    if pad:
                        gz.write(b"\0" * pad)
                # Two zero blocks, 1024 bytes, close the archive.
                gz.write(b"\0" * (2 * _TAR_BLOCK))
        return 0

    def apply(result) -> None:
        _finish(session, step, command, result, base, key)

    return Deferred(key=step, work=_says_exit(session.progress, step, work),
                    apply=apply)


def _place(session, step: str, base: Path) -> None:
    """Resolve the step's `require` and put the answer in the record.

    Every step gets a `Placement` — an empty `require` is the local target — so
    the record says where each step was scheduled to run, which is what makes
    `--replay` able to answer "where did this artifact come from".

    `Unplaceable` when nothing covers it: a build failure, not a wait. The rules
    turn it into one.
    """
    s = session.tape["Step"].one(id=step)
    require = (s.slots.get("require", "") if s else "") or ""
    if session.caps is None:
        session.caps = placement.load_caps(base)
    # Eligibility is a join in the rules, not a subset test in Python.
    # `rule unmet_token` emits one Unmet per MISSING token and `rule eligible`
    # negates over them, which is block_input's shape and the reason no
    # aggregation is needed.
    #
    # What is left here is the CHOICE among eligible targets: a fold over a set,
    # which is handler work by the same line that sends glob fan-out to rules and
    # {objs} fan-in to a handler. The index is a hash of the step's name, so a
    # step places on the same target on every run.
    eligible = sorted(e.slots.get("target", "")
                      for e in session.tape["Eligible"].where(step=step))
    if not require:
        target = placement.LOCAL          # no Requires facts, nothing to join
    elif eligible:
        target = eligible[placement.index(step, len(eligible))]
    else:
        target = None
    if target is None:
        session.engine.assert_("Unplaceable", step=step, require=require)
        return
    session.engine.assert_("Placement", step=step, target=target)


def _environment(tape, step: str) -> dict[str, str] | None:
    """A step's `Env` as a subprocess environment, or None to inherit.

    Merged over the harness's own environment rather than replacing it: a
    recipe still needs PATH, HOME and the rest. `Env` names what the step
    adds, and the key folds that, not what was exported when the build ran.
    """
    declared = declared_env(tape, step)
    if not declared:
        return None
    return {**os.environ, **declared}


def declared_env(tape, step: str) -> dict[str, str]:
    """Just what the GRAPH declared, unmerged with this process's environment.

    Split out for the remote path. `_environment` merges over
    `os.environ` because a local recipe still needs PATH and HOME; a remote step
    must not be handed the coordinator's environment at all — the target has its
    own, and shipping ours across would be both wrong and enormous. What travels
    is exactly the pairs the graph asked for.
    """
    return {r.slots.get("name", ""): r.slots.get("val", "")
            for r in tape["Env"].where(step=step)}


def _captures(tape, step: str, base: Path, tag: str) -> dict[str, Path]:
    """`{stream: path}` for a step's `Capture` rows, resolved through Output.

    Through the Output rather than straight to a path, because the redirect has
    to land somewhere the graph declared: an undeclared destination is written,
    never hashed, never a Product, and the step passes having produced nothing
    anyone can consume. `_finish` refuses that case; this one just skips it, so
    the diagnosis is reported once rather than raised from a worker thread.
    """
    out: dict[str, Path] = {}
    for c in tape["Capture"].where(step=step):
        stream = c.slots.get("stream", "")
        o = tape["Output"].one(name=c.slots.get("output", ""))
        if stream in ("stdout", "stderr") and o is not None:
            p = base / relocated(o.slots.get("pathname") or o.name, tag)
            p.parent.mkdir(parents=True, exist_ok=True)
            out[stream] = p
    return out


def _materialized(base: Path, path: str) -> str:
    """The real name a declared Output pathname resolved to.

    The recorded `StepOutput.pathname` is what the manifest names, what
    SHA256SUMS lists and what a release uploads, so it has to be the file that
    exists rather than the pattern that found it. A wheel step declares
    `dist/pyds-{v}-*macosx*.whl` because the ABI tag is the build's to choose;
    recording that verbatim would publish an asset with an asterisk in its
    name.

    A non-glob path is returned unchanged, which is every other Output in the
    tree. A pattern matching nothing is returned unchanged too, so `_finish`'s
    "exited 0 but produced no <path>" names the pattern the graph declared.
    """
    if not remote.is_glob(path):
        return path
    hits = sorted(p.relative_to(base).as_posix() for p in base.glob(path))
    return hits[0] if len(hits) == 1 else path


def _finish(session, step: str, command: str, result, base: Path,
            key: str = "") -> None:
    """Everything after the recipe returns: the facts. Main thread, always."""
    tag = session.variant
    if isinstance(result, BaseException):
        session.errors_out.append(f"{step}: cannot run {command!r}: {result}")
        code = 127
    else:
        code = int(result)

    # An authoring error that would otherwise be silent: the bytes are written,
    # never declared, never hashed, never a Product — and the step passes having
    # produced nothing anything can consume. Same contract as Report's.
    for c in session.tape["Capture"].where(step=step):
        name = c.slots.get("output", "")
        if session.tape["Output"].one(name=name) is None:
            session.errors_out.append(
                f"{step}: Capture sends {c.slots.get('stream', '')} to output "
                f"{name!r}, which the graph does not declare as an Output")
            code = code or 1

    # The report is read FIRST — before any receipt is written and before
    # anything is hashed — because it can turn a green step red, and everything
    # below is what a green step earns: a written stamp, hashed outputs,
    # `StepOutput` facts and therefore a cache entry. Parsing it afterwards
    # would hand a failed check its receipt and cache it.
    #
    # Whatever the exit code, too. A report exists to explain a FAILURE, so
    # reading it only on success would leave the record silent in the one case
    # it was built for.
    report = session.tape["Report"].one(step=step)
    if report is not None:
        code = _harvest(session, step, report, code, base)

    outputs = session.tape["Output"].where(step=step)
    if code == 0:
        # A `Stamp` step produces no artifact of its own — its outputs are
        # receipts, so the harness writes them, and what it writes is the step
        # KEY (see below). A check that passes twice over the same inputs
        # writes the same bytes, so it does not re-key its dependents; a check
        # passing over DIFFERENT inputs writes different bytes.
        #
        # EXCEPT anything the RUNNER wrote: the document a `Report` names, and
        # any stream a `Capture` redirected. Materializing those would erase the
        # evidence.
        written = {c.slots.get("output", "")
                   for c in session.tape["Capture"].where(step=step)}
        if report is not None:
            written.add(report.slots.get("output"))
        if session.tape["Stamp"].one(step=step) is not None:
            for o in outputs:
                if o.name in written:
                    continue
                p = base / relocated(o.slots.get("pathname") or o.name, tag)
                p.parent.mkdir(parents=True, exist_ok=True)
                # THE STEP KEY, not nothing. Empty stamps would all share one
                # digest, so an aggregate folding its inputs' digests would fold
                # the empty hash every time and its identity would record no
                # evidence at all — a check whose recipe changed but still
                # passed would leave the aggregate byte-identical. A stamp is a
                # proposition, not an artifact:
                # writing the key in makes the file say what it proved, and
                # `cat lint.stamp` shows you. Still constant across two passing
                # runs of the same recipe over the same inputs, because that is
                # what a step key IS.
                p.write_text(f"{key}\n" if key else "")
        for o in outputs:
            # The RELOCATED path is what gets hashed and what gets recorded, so
            # a Product — and therefore the cache entry, and therefore every
            # consumer's `{inputs}` — carries where the bytes really are.
            path = _materialized(base, relocated(o.slots.get("pathname") or o.name, tag))
            digest = hash_file(base / path)
            if digest is None:
                session.errors_out.append(
                    f"{step}: exited 0 but produced no {path!r} "
                    "(declared as an Output)")
                code = 1
                break
            session.engine.assert_("StepOutput", name=o.name, step=step,
                                   pathname=path, digest=digest)
    session.engine.assert_("StepResult", step=step, exit=code)
    session.progress.finished(step, code)


def _harvest(session, step: str, report, code: int, base: Path) -> int:
    """Parse a step's declared result document into `CaseFailed` facts.

    Returns the step's exit code, which this can only ever make WORSE — a report
    turns a green step red, never the other way round. Three ways it does:

    * the document is missing (the runner died before writing it),
    * it does not parse (the runner died half way through writing it),
    * it names failing cases.

    That last one covers a wrapper that swallows failures and exits 0. When
    the exit code and the document disagree, the document decides: it is what
    the runner measured.
    """
    from . import report as report_mod
    from .report import ReportError, parse
    fmt = report.slots.get("format", "")
    name = report.slots.get("output", "")

    out = session.tape["Output"].one(name=name) if name else None
    if out is None:
        # An authoring error, and a silent one without this: the document would
        # be written, never declared, never captured, and never parsed.
        session.errors_out.append(
            f"{step}: Report names output {name!r}, which the graph does not "
            "declare as an Output of this step")
        return code or 1

    path = base / relocated(out.slots.get("pathname") or name, session.variant)
    try:
        data = path.read_bytes()
    except OSError:
        session.errors_out.append(
            f"{step}: declared a {fmt!r} Report at {path.name} and did not "
            "write one")
        return code or 1
    # An attestation rather than a result document: the same declaration, the
    # same "declared, written, digested, parsed" path, and the same contract
    # that a missing or unparseable one fails the step. Only the facts differ.
    #
    # `format` is Report's variation point, so this needs no new DS
    # vocabulary in `scheduler.ds`, whose `Verify` schemas and rules consume
    # it.
    if fmt == report_mod.ATTEST:
        try:
            attests = report_mod.parse_attest(data)
        except ReportError as e:
            session.errors_out.append(f"{step}: attestation {path.name}: {e}")
            return code or 1
        for a in attests:
            if a.verified:
                session.engine.assert_("Verified", product=a.product,
                                       method=a.method, keyring=a.keyring,
                                       identity=a.detail)
            else:
                session.engine.assert_("Unverified", product=a.product,
                                       reason=a.detail)
        # Not a failure on its own: an `Unverified` is fatal only where a
        # `Verify` demanded otherwise, and `verify_failed` is the rule that
        # decides it.
        return code

    try:
        cases = parse(data, fmt)
    except ReportError as e:
        session.errors_out.append(f"{step}: report {path.name}: {e}")
        return code or 1

    for c in cases:
        session.engine.assert_("CaseFailed", step=step, name=c.name,
                               message=c.message)
    if cases and code == 0:
        session.errors_out.append(
            f"{step}: exited 0 but its report names {len(cases)} failing "
            "case(s) — the evidence decides")
        return 1
    return code
