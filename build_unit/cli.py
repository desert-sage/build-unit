# SPDX-FileCopyrightText: 2026 Dan Finster and the Desert Sage Contributors
# SPDX-License-Identifier: BSD-4-Clause OR AGPL-3.0-or-later
"""`build` — the command line.

The sequence the two seeds (`Graph`, `BuildRequested`) make possible, in one
engine:

    assert Graph          -> pump -> the graph exists, globs expanded
    read Output/Consumes  -> derive roots (a set difference, closure.py)
    closure(roots)        -> hash the needed leaves into Product facts
    assert BuildRequested -> pump -> schedule

With rules keyed on `BuildRequested` alone, expanding the graph would require
already demanding something from it — a second engine with a sentinel probe
root just to learn its own roots, and glob expansion written twice.

**Only the flags that do something are accepted.**
"""
from __future__ import annotations

import argparse
import hashlib
import os
import subprocess
import sys
import time
from collections import Counter, defaultdict
from pathlib import Path

from .cache import Cache, Entry, Store
from .carry import Carry
from .closure import demand, roots
from . import effects
from .effects import (builtin_registry, escapes, hash_file, resolve,
                      variant_tag)
from . import expand as sugar
from .loader import BuildFileError, compile_file, find_build_files
from .migrate import migrate_source
from .partner import PartnerError, Plugin, plugins
from . import named_roots, placement, remote, slots
from .record import Recorder, fan_out, latest
from .progress import Progress
from .session import Session
from . import verdict
from .why import Prior, check, explain, prior_tape

DIALECT = "build_unit"
# How wide a graph that declares itself `Concurrent` runs when nobody said
# otherwise. The default is one step at a time, and a graph that has been
# checked gets four. Four rather than the CPU count because a build host is
# usually shared with other work, and four lanes already take most of what
# parallelism has to give.
CONCURRENT_JOBS = 4
STATE_DIR = ".build"
CACHE_FILE = "cache.json"
DSC_DIR = "dsc"
# The root a build file keyed on `BuildRequested` is expanded under (see
# `_expand_legacy`). Not a
# product and never produced by a step, so `complete` cannot fire on it.
LEGACY_SEED = "__expand__"
# Package data. The ruleset and the dialect are the scheduler, and `build`
# cannot compile a buildfile without them. Inside the package and addressed
# from `__file__`'s own directory, they are carried by the wheel and found the
# same way whether it is installed, on PYTHONPATH, or checked out.
DIALECT_FILE = Path(__file__).resolve().parent / "dialect" / "build_unit.yaml"
RULES_DIR = Path(__file__).resolve().parent / "rules"
# The graph of a run given only a partner's file (partner.py): no steps but the
# ones the partner asks for.
EMPTY_BUILD = RULES_DIR / "empty.build"


def _restore_env(name: str, value: str | None) -> None:
    if value is None:
        os.environ.pop(name, None)
    else:
        os.environ[name] = value


def _settle_run_trees(root: Path, session, ok: bool) -> None:
    """A run's own trees on each host it used (`--run-id`): dropped when the
    build succeeded, kept for inspection when it did not.

    Dropping is advisory — a host that cannot be reached, or a tree that will
    not go, is said and does not turn a green build red; the tree is the run's
    alone, so nothing else depends on it being gone.
    """
    if not remote.run_id():
        return
    hosts = sorted({alias for alias, _slot, _ref in session.synced})
    if not hosts:
        return
    cp = remote.load(root)
    for alias in hosts:
        target = remote.Target(alias)
        where = f"{alias}:{remote.run_root(cp, target)}"
        if not ok:
            print(f"  run trees kept for inspection: {where}", file=sys.stderr)
            continue
        # And the run's copies of named roots on that host.
        also = tuple(sorted(remote.root_run_dir(cp, target, session.roots[name])
                            for a, name, _ref in session.synced_roots
                            if a == alias and name in session.roots))
        argv = remote.drop_run_argv(cp, target, also)
        done = subprocess.run(argv, capture_output=True, text=True) if argv else None
        if done is not None and done.returncode != 0:
            print(f"  run trees NOT dropped on {where}: "
                  f"{(done.stderr or done.stdout).strip()[:200]}", file=sys.stderr)


def _parse(argv: list[str], partners: list[Plugin]) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        prog="build", description="Build products from a buildfile's graph.")
    p.add_argument("targets", nargs="*", metavar="TARGET",
                   help="build file and/or product names (default: every root)")
    p.add_argument("-L", dest="search", action="append", default=[],
                   metavar="DIR", help="import search path (repeatable)")
    p.add_argument("-D", dest="params", action="append", default=[],
                   metavar="NAME=VALUE", help="set a Parameter (repeatable)")
    p.add_argument("--dry-run", action="store_true",
                   help="print the command stream; run nothing")
    p.add_argument("--why", action="store_true",
                   help="explain what each step in the target's closure would "
                        "do and why (ran / reused / external / UNCACHEABLE); "
                        "build nothing")
    p.add_argument("--check", action="store_true",
                   help="exit non-zero if any step in the graph declares no "
                        "Consumes — --why's finding, made a guard")
    p.add_argument("--leaves", action="store_true",
                   help="print the target's demand-closure leaves, one per line "
                        "-- every source and tool its steps read, transitively, "
                        "globs resolved; build and hash nothing")
    p.add_argument("--replay", metavar="RECORD",
                   help="reconstruct a .buildstate into a fresh engine and "
                        "report its counters; build nothing")
    p.add_argument("--import-record", dest="import_record", metavar="RECORD",
                   help="seed the cache index from a prior run's .buildstate; "
                        "build nothing")
    p.add_argument("--migrate", action="store_true",
                   help="rewrite the named build files' rules from the "
                        "BuildRequested seed to the Graph seed; build nothing")
    p.add_argument("--expand", action="store_true",
                   help="print the named build files with their step sugar "
                        "expanded to DS; build nothing")
    p.add_argument("--compare-graph", dest="compare_graph", nargs=2,
                   metavar=("OLD", "NEW"),
                   help="exit 0 iff two build files describe the same graph — "
                        "the same facts after expansion and the same dry-run "
                        "plan; build nothing")
    p.add_argument("--ignore", default="", metavar="SCHEMA,...",
                   help="with --compare-graph: schemas to leave out, for marker "
                        "facts a port makes unnecessary")
    p.add_argument("--verdict", metavar="PATH",
                   help="after the build, replay its record and write the "
                        "outcome there as JSON (so a driver can read the "
                        "verdict structurally instead of scraping a log)")
    # No default: unset means "let the graph decide" (1, or
    # CONCURRENT_JOBS if it declares `Concurrent`), and a number given here is an
    # operator overriding that. A default of 1 could not express the difference
    # between "the user asked for one" and "nobody said".
    p.add_argument("--jobs", type=int, default=None, metavar="N",
                   help=f"run up to N steps at once (default: 1, or "
                        f"{CONCURRENT_JOBS} for a graph that declares itself "
                        f"Concurrent — most share a working tree and do not)")
    p.add_argument("--profile", action="store_true",
                   help="after the build, print the slowest steps by subprocess "
                        "time (a total cannot say WHICH step)")
    p.add_argument("--serial", action="store_true",
                   help="one step at a time and no concurrent hashing "
                        "(== --jobs 1: the escape hatch when independent steps "
                        "on one host share a tree)")
    p.add_argument("--revision", metavar="NAME",
                   help="the -D parameter that names the tree's git revision. "
                        "A step whose key misses only on it may be CARRIED from "
                        "an entry at an ancestor revision, with the proof in the "
                        "record, when the diff touches none of its inputs or "
                        "guards (carry.py)")
    p.add_argument("--carry-guard", dest="carry_guard", action="append",
                   default=[], metavar="GLOB",
                   help="with --revision: a path no key folds whose change "
                        "between two revisions forbids every carry (repeatable)")
    p.add_argument("--no-carry", dest="no_carry", action="store_true",
                   help="with --revision: carry nothing. Every step whose key "
                        "misses runs at this revision, which is still recorded, "
                        "so a later build may carry from it")
    p.add_argument("--protect", action="append", default=[], metavar="GLOB",
                   help="an output matching GLOB may be reused or carried, never "
                        "rebuilt: a step that would run fails without running and "
                        "the build dispatches nothing after it (repeatable)")
    p.add_argument("--run-id", dest="run_id", metavar="ID",
                   help="work on each remote host in a tree of this run's own, "
                        "<[hosts] root>.runs/ID/<slot>, dropped when the build "
                        "succeeds and kept when it fails (or $BUILD_RUN_ID)")
    p.add_argument("--step-logs", dest="step_logs", metavar="DIR",
                   help="write each step's stdout and stderr to its own file "
                        "in DIR instead of the build's output; a failed step's "
                        "last lines are still printed")
    p.add_argument("--root", default=".", metavar="DIR",
                   help="directory to build in (default: .)")
    # Each installed partner's own flags (partner.py), and none when none is.
    for plugin in partners:
        plugin.add_arguments(p)
    # argparse already accepts flags anywhere among positionals.
    return p.parse_args(argv)


def _split_targets(targets: list[str], root: Path) -> tuple[list[Path], list[str]]:
    """Separate build files from product names.

    A target is a build file if it looks like one on disk; everything else is a
    product. Deciding by suffix alone would misread a product that happens to
    end in `.build`.
    """
    files, products = [], []
    for t in targets:
        # `@NAME/x.build`: a buildfile in a named root. Kept as the name
        # it was given and read from the root once the roots are known.
        if named_roots.is_rooted(t) and t.endswith(".build"):
            files.append(Path(t))
            continue
        p = root / t
        if p.is_file() and p.suffix in (".build", ".bu"):
            files.append(p)
        else:
            products.append(t)
    return files, products


def _harvest(tape, cache: Cache) -> None:
    """Fold this run's `Cached` facts back into the index, grouped by step key.

    `put` over a loaded index rather than a rebuild: an entry this build never
    asked about survives because nothing touched it, so the index never
    shrinks to the last target's closure.
    """
    by_key: dict[str, list[Entry]] = defaultdict(list)
    for c in tape["Cached"]:
        key = c.slots.get("step_key", "")
        if key:
            by_key[key].append(Entry(name=c.name,
                                     pathname=c.slots.get("pathname", ""),
                                     digest=c.slots.get("digest", "")))
    for key, entries in by_key.items():
        cache.put(key, tuple(sorted(entries, key=lambda e: e.name)))


def _migrate(files: list[Path], root: Path, dry_run: bool) -> int:
    """The mechanical pass over the named build files: the seed rewrite,
    `BuildRequested` to `Graph`.

    `rc` is 1 when a file is refused (`Migration.refused`: one with step
    sugar, which the tree cannot write back), and 0 otherwise.
    """
    rc = 0
    for path in files:
        result = migrate_source(path.read_text())
        if result.refused:
            print(f"{path.name}: not migrated: {result.refused}", file=sys.stderr)
            rc = 1
            continue

        what = []
        if result.seeds:
            what.append(f"{len(result.seeds)} rule(s) → Graph: "
                        f"{', '.join(result.seeds)}")
        if result.kept:
            what.append(f"{len(result.kept)} left on BuildRequested (reads the "
                        f"request): {', '.join(result.kept)}")
        if not what:
            print(f"{path.name}: already migrated")
            continue

        print(f"{path.name}: " + "; ".join(what))
        if dry_run:
            continue
        if result.changed:
            path.write_text(result.text)
    if not dry_run:
        print("build: `effect` marking and the ParamDefault collapse are the "
              "human half — not done here.", file=sys.stderr)
    return rc


def _replay(record: Path, dsc: bytes) -> int:
    """`--replay` — reconstruct a recorded run's working memory.

    **Read, not re-run.** The stream carries the results of host-side effects —
    what `cache.key` computed, what `exec.run` produced — beside the facts the
    rules derived from them, so the run's working memory is all in it, and
    `record.read` reconstructs it verbatim without a rule firing again.

    The **header is still verified**, and that is what this exits on. A record
    carries the `dsc_hash` of the ruleset that produced it, so reading it
    against a different graph is refused.

    The file is mapped, never held: a record of a real build is the whole
    account of that build, and the reader is built not to need it in memory.
    """
    from .record import read
    if not record.is_file():
        print(f"build: no such record: {record}", file=sys.stderr)
        return 1
    try:
        got = read(record, dsc)
    except Exception as e:                       # noqa: BLE001 — reported, not raised
        print(f"build: replay failed: {e}", file=sys.stderr)
        return 1
    counters = {**got.counts, "facts": len(got.tape),
                "header_verified": got.header_verified,
                "tail_bytes": got.tail_bytes}
    print("replay: " + " ".join(f"{k}={counters[k]}" for k in sorted(counters)))
    if not got.header_verified:
        print("build: replay did not verify the record's header "
              "(it was written by a different ruleset)", file=sys.stderr)
        return 1
    return 0


def _import_record(record: Path, dsc: bytes, cache: Cache) -> int:
    """Rebuild the cache index from a prior run's `.buildstate`.

    The index is disposable and the record is not, so the record can always
    reconstruct it: replay the stream, read the `Cached` facts it wrote, put
    them back. That is what makes deleting `cache.json` cost nothing but time
    even when the tree it describes is still warm.

    It goes through the same `_harvest` as a normal build, so an imported entry
    and a harvested one cannot differ in shape.

    The record is READ (`record.read`), not re-run: the `Cached` facts are in
    the stream because the run that wrote it recorded them; re-deriving them is
    neither possible nor wanted.

    A record is readable only by a harness on the DS runtime whose fact-stream
    format wrote it ([LDET.1.10]); adopting a tree built by another costs one
    cold build.
    """
    from .record import read
    if not record.is_file():
        print(f"build: no such record: {record}", file=sys.stderr)
        return 1
    try:
        tape = read(record, dsc).tape
    except Exception as e:                       # noqa: BLE001 — reported, not raised
        print(f"build: cannot read {record.name}: {e}", file=sys.stderr)
        return 1
    before = len(cache)
    _harvest(tape, cache)
    cache.save()
    print(f"build: imported {len(cache) - before} new key(s) from "
          f"{record.name} ({len(cache)} total)")
    return 0


def _expand_legacy(session, eng) -> bool:
    """Expand a build file still keyed on `BuildRequested`.

    A build file written `BuildRequested r -> emit Step …` conflates *describe
    the build* with *build this product* — the conflation `Graph` exists to
    undo. Unmigrated (`--migrate`), it emits nothing from a `Graph` seed, so
    the closure would run over an empty tape and report "no root product".

    So: seed one, but only when the `Graph` pump produced no graph. A migrated
    file never sees this.

    **The seed cannot schedule anything**, which is what makes one engine
    enough. A probe seed would otherwise start building; here `ready` joins
    `NeededStep`, and no `NeededStep` exists until the harness asserts the
    closure. The seed expands the description and stops.

    It does stay asserted — the graph is `logical`, so retracting the seed would
    retract the graph with it — and the failure rules (`abort`, `unsat_fail`,
    `stalled_on_input`) join *any* `BuildRequested`. A failing legacy build
    therefore derives one extra `BuildFailed` under this root and logs each
    diagnosis twice; `main` dedupes the messages and reads its verdict from
    `BuildOk` on the roots actually requested, so neither is load-bearing.
    """
    if session.tape["Step"]:
        return False
    eng.assert_("BuildRequested", root=LEGACY_SEED)
    session.engine.pump()
    return True


def _write_verdict(path: Path, record: Path | None, dsc: bytes) -> None:
    """`--verdict` — replay the record just written and summarise it.

    Not from the live tape: a record that was not written, is truncated or
    cannot be replayed gives no verdict (verdict.py). A replay that fails is
    reported in place of the verdict.
    """
    from .verdict import from_record, render, write
    if record is None or not record.is_file():
        print(f"build: no record to derive a verdict from ({path})",
              file=sys.stderr)
        return
    try:
        doc = from_record(record, dsc)
    except Exception as e:                       # noqa: BLE001 — reported, not raised
        print(f"build: the record {record.name} did not replay, so no verdict "
              f"could be derived: {e}", file=sys.stderr)
        return
    write(path, doc)
    for line in render(doc):
        print(line, file=sys.stderr)


def _discard(recorder: Recorder, partner_run=None) -> None:
    """Close and remove the record of a run that built nothing.

    A `--dry-run` leaves no `.buildstate`. The file is an account of what a run
    DID, and a plan that ran nothing did nothing; a header-only record would
    make `latest()` hand back an account of a build that never happened. Nor the
    record of a partner that ran beside it (partner.py), for the same reason.
    """
    try:
        path = recorder.close()
    except RuntimeError:
        path = recorder.path                     # being discarded either way
    if path is not None:
        path.unlink(missing_ok=True)
    if partner_run is not None:
        if partner_run.recorder is not None:
            _discard(partner_run.recorder)
        partner_run.close()


def _cpus() -> int:
    import os
    return os.cpu_count() or 1


def _hash_leaves(leaves: list[str], root: Path, workers: int, tag: str = "",
                 source_root: Path | None = None, roots=None):
    """Resolve and hash every leaf of the closure, concurrently.

    Unconditionally parallel (and so NOT what `Concurrent` governs): this only
    reads source files and executables, so no two workers can collide and the
    digests do not depend on the order they were computed in. `pool.map`
    preserves input order, so the Products are asserted in the same sequence at
    any width and the recorded stream is unchanged.

    It is also where a cold plan spends its time — a large graph's closure is
    thousands of source files, and hashing them one at a time would be most of
    the wall-clock before the first step ever ran.
    """
    def one(name: str):
        path = resolve(name, root, tag, source=source_root, roots=roots)
        return name, path, (hash_file(path) if path is not None else None)

    if workers <= 1 or len(leaves) < 2:
        return [one(n) for n in leaves]
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=min(workers, len(leaves))) as pool:
        return list(pool.map(one, leaves))


def _print_profile(tape, wall_ms: int, top: int = 12) -> None:
    """The slowest steps by subprocess time.

    A total cannot say which step is the critical path; this does.

    Reported against wall so the ratio is visible: a step at 90% of a parallel
    build is the thing to fix, and the same step at 5% of a serial one is not.
    """
    rows = sorted(((int(r.slots.get("ms", 0)), r.slots.get("step", ""))
                   for r in tape["Timing"]), reverse=True)
    if not rows:
        print("profile: no step ran (everything was cached, or nothing was "
              "dispatched)")
        return
    total = sum(ms for ms, _ in rows)
    print(f"profile: {len(rows)} steps ran, {total} ms of subprocess in "
          f"{wall_ms} ms of build")
    for ms, step in rows[:top]:
        share = (100.0 * ms / wall_ms) if wall_ms else 0.0
        print(f"  {ms:>8} ms  {share:5.1f}%  {step}")


def _record_timing(eng, **ms: int) -> None:
    """Put the run's wall-clock into the record, as Provenance.

    Warm-start latency is recorded, every run, rather than gated: interpreter
    start-up is most of it. As `Provenance`, which is what the harness records
    and the scheduler never reads.
    """
    for attr, value in sorted(ms.items()):
        eng.assert_("Provenance", kind="timing", subject="build", attr=attr,
                    val=str(value))


def _source_trees(root: Path) -> tuple[Path, "slots.LocalSlots | None"]:
    """Where this build READS from, and the local slot pool it RUNS in.

    A build reads everything from the committed ref and every local step runs
    in a slot clone, when the root is in a git work tree AND build.ini names a
    `[repo] rev`. Anything else (a scratch directory, the
    harness's own tests) reads and runs in place: `(root, None)`.

    The pool is created with size 1 and resized to the session's width once the
    graph has said whether it may run wide.
    """
    ini = placement.ini_path(root)
    top = slots.toplevel(root)
    if ini is None or top is None:
        return root, None
    # A plain read, NOT `remote.load`: that also registers the ssh teardown,
    # which needs `[tools]` — and a build that places nothing remotely must not
    # require a fleet's transport config just to read its ref.
    import configparser
    cp = configparser.ConfigParser(interpolation=None)
    cp.read(ini, encoding="utf-8")
    if not cp.has_option("repo", "rev"):
        return root, None
    ref = remote.repo_ref(cp, root)
    rel = root.resolve().relative_to(top.resolve())
    return slots.ref_view(top, rel, ref), slots.LocalSlots(top, rel, ref, 1)


def _say_if_unrooted(leaf: str, roots: dict) -> None:
    """Why a rooted leaf did not resolve, when it is not plain absence:
    a root build.ini does not name, or a file the root's checkout holds and its
    committed ref does not."""
    why = named_roots.why_not(leaf, roots)
    if why:
        print(f"build: {why}", file=sys.stderr)
        return
    name, rest = named_roots.split(leaf)
    r = roots[name]
    if r.tree != r.checkout and os.access(r.checkout / rest, os.R_OK):
        print(f"build: {leaf} is in root {name}'s checkout but not in the ref "
              f"this build reads ({r.ref[:12]}).\n"
              f"    A root is read from its committed ref, as the build root is. "
              f"Commit it there.", file=sys.stderr)


def _say_if_uncommitted(leaf: str, root: Path, source_root: Path | None,
                        roots=None) -> None:
    """Name the one cause a `stuck` message cannot: the file is in the checkout.

    An unsatisfiable leaf reads as "not produced by any step and is not a
    source". When the file exists in the checkout, it did not resolve because a
    build reads its sources from the committed ref, and it is not in the ref:
    untracked, or committed on another branch.

    Says nothing when there is no ref view (a scratch tree), and nothing when
    the file is absent: the ordinary message describes those.
    """
    if named_roots.is_rooted(leaf):
        _say_if_unrooted(leaf, roots or {})
        return
    if source_root is None or source_root == root:
        return
    # No `/` test: a source at the build root has none either. A bare tool name
    # that is not installed has no file here, so the ordinary message stands.
    here = root / leaf
    if not os.access(here, os.R_OK):
        return
    print(f"build: {leaf} is in this checkout but not in the ref this build "
          f"reads.\n"
          f"    A build takes its sources from the committed ref, and its "
          f"outputs from the graph — never from what an earlier run left in "
          f"the tree.\n"
          f"    Commit it, or declare it as a step's output.",
          file=sys.stderr)


def _assert_closure(eng, need, root: Path, workers: int, variant: str,
                    source_root: Path | None = None, roots=None) -> None:
    """The demand closure as facts: Products for its leaves, NeededStep for its
    steps. One function because `main` and `--compare-graph` must derive a plan
    the same way, or the comparison would measure the difference between them."""
    builtin = sorted(n for n in need.leaves
                     if n.startswith(effects.BUILTIN_PREFIX))
    for name in builtin:
        eng.assert_("Product", name=name, pathname=f"<builtin:{name}>",
                    digest=effects.builtin_digest(name))
    rest = sorted(n for n in need.leaves
                  if not n.startswith(effects.BUILTIN_PREFIX))
    for leaf, path, digest in _hash_leaves(rest, root, workers, variant,
                                           source_root or root, roots):
        if digest is None:
            _say_if_uncommitted(leaf, root, source_root, roots)
            eng.assert_("Unsatisfiable", name=leaf)
            continue
        eng.assert_("Product", name=leaf, pathname=str(path), digest=digest)
    for step in sorted(need.steps):
        eng.assert_("NeededStep", step=step,
                    needed_by=need.needed_by.get(step, ""),
                    depth=need.depth.get(step, 0))


def _record_source(eng, path: Path, root: Path, label: str | None = None) -> None:
    """Say what a sugared buildfile was expanded from.

    The record's `dsc_hash` already attests the expanded text — it is embedded in
    the `.dsc` — so these facts add only what that cannot: the file as written,
    and which expander turned it into DS. A buildfile without sugar records
    no `source` facts.
    """
    raw = path.read_bytes()
    if not sugar.has_sugar(raw.decode()):
        return
    label = label or str(path.relative_to(root))
    eng.assert_("Provenance", kind="source", subject=label, attr="sha256",
                val=hashlib.sha256(raw).hexdigest())
    eng.assert_("Provenance", kind="source", subject=label, attr="expander",
                val=sugar.VERSION)


def _rooted_files(files: list[Path], roots: dict) -> tuple[list[Path], list[str]]:
    """Each buildfile target as (the file to read, the label it compiles under).

    `@NAME/x.build` is read from root NAME's tree and compiled as
    `@NAME/x.build`: the label is in `dsc_hash`, so it is the name and
    never a path on this machine. Any other file keeps its own label (None,
    for the caller to derive). Raises ValueError naming a
    root build.ini does not have."""
    paths, labels = [], []
    for f in files:
        name = str(f)
        if not named_roots.is_rooted(name):
            paths.append(f)
            labels.append(None)
            continue
        why = named_roots.why_not(name, roots)
        found = named_roots.file_of(name, roots)
        if why or found is None or not found.is_file():
            raise ValueError(why or f"{name}: no such buildfile in root "
                                    f"`{name[1:].split('/', 1)[0]}` ({found})")
        paths.append(found)
        labels.append(name)
    return paths, labels


def _expand_files(files: list[Path], root: Path, labels=None) -> int:
    """`--expand`: print each buildfile with its step sugar expanded to DS."""
    rc = 0
    for i, path in enumerate(files):
        label = (labels[i] if labels and labels[i] else None) or str(path.relative_to(root))
        try:
            exp = sugar.expand(path.read_text(), label=label)
        except sugar.ExpandError as e:
            print(e.report, file=sys.stderr)
            rc = 1
            continue
        if len(files) > 1:
            print(f"# ==== {label} ====")
        sys.stdout.write(exp.text if exp.text.endswith("\n") else exp.text + "\n")
    return rc


def _graph_of(dsc: bytes, root: Path, params: dict[str, str]):
    """A compiled graph's facts after expansion, and its dry-run plan."""
    import pyds
    with pyds.Engine() as eng:
        eng.load_dsc(dsc)
        session = Session(eng, builtin_registry(root=root, cache=None, dry_run=True))
        session.attach()
        eng = session.engine               # asserts by harness names (names.py)
        tag = variant_tag(params)
        for name, value in params.items():
            eng.assert_("Parameter", name=name, val=value)
        eng.assert_("Variant", id="variant", tag=tag)
        eng.assert_("Graph", id="graph")
        session.engine.pump()
        _expand_legacy(session, eng)
        session.drain()
        session.engine.pump()
        if tag and session.tape["Isolated"].one(id="graph") is not None:
            session.variant = tag
        facts = {schema: Counter(tuple(sorted((k, str(v)) for k, v in f.slots.items()))
                                 for f in session.tape.exact(schema))
                 for schema in session.tape.schemas()}
        plan: list[tuple[str, str]] = []
        wanted = sorted(roots(session.tape))
        if wanted:
            _assert_closure(eng, demand(session.tape, wanted), root, _cpus(),
                            session.variant)
            for target in wanted:
                eng.assert_("BuildRequested", root=target)
            session.run()
            plan = list(session.plan)
        return facts, plan


def _compare_graph(old: str, new: str, *, root: Path, params: dict[str, str],
                   search: list[Path], ignore: set[str]) -> int:
    """`--compare-graph OLD NEW`: do two buildfiles describe the same build?
    The acceptance test for porting a buildfile to sugar.

    Reads the checkout, not the ref, unlike a build or a dry run: it compares
    two descriptions and runs nothing, and NEW is a draft that need not be
    committed."""
    graphs = []
    for name in (old, new):
        path = Path(name) if Path(name).is_absolute() else root / name
        label = str(path.relative_to(root)) if path.is_relative_to(root) else str(path)
        try:
            compiled = compile_file(path, dialect_name=DIALECT,
                                    dialect_file=DIALECT_FILE,
                                    search_paths=search, label=label)
        except BuildFileError as e:
            print(f"build: {e.label} did not compile:\n", file=sys.stderr)
            print(e.report, file=sys.stderr)
            return 1
        graphs.append(_graph_of(compiled.dsc, root, params))
    (old_facts, old_plan), (new_facts, new_plan) = graphs

    rc = 0
    for schema in sorted(set(old_facts) | set(new_facts)):
        # `--ignore` names a schema as a person does: by its own name
        # (`scheduler.Glob`) or by its NAME (`Glob`).
        if schema in ignore or schema.rpartition(".")[2] in ignore:
            continue
        a, b = old_facts.get(schema, Counter()), new_facts.get(schema, Counter())
        for label, rows in ((old, a - b), (new, b - a)):
            for row in sorted(rows.elements()):
                slots = " ".join(f"{k}: {v!r}" for k, v in row)
                print(f"  only in {label}: {schema} {slots}")
                rc = 1
    if old_plan != new_plan:
        rc = 1
        i = next((i for i, (x, y) in enumerate(zip(old_plan, new_plan)) if x != y),
                 min(len(old_plan), len(new_plan)))
        print(f"  the dry-run plans differ at step {i + 1}:")
        for label, plan in ((old, old_plan), (new, new_plan)):
            print(f"    {label}: " + (f"{plan[i][0]}: {plan[i][1]}" if i < len(plan)
                                       else "(ends)"))
    if rc:
        print(f"build: {old} and {new} describe different graphs", file=sys.stderr)
    else:
        print(f"build: {old} and {new} describe the same graph "
              f"({sum(sum(c.values()) for c in new_facts.values())} facts, "
              f"{len(new_plan)} planned steps)")
    return rc


def main(argv: list[str] | None = None,
         partners: list[Plugin] | None = None) -> int:
    """`partners` is every installed partner (partner.py) unless given; a test
    gives the ones it means, so what it runs does not depend on what is
    installed beside it."""
    started = time.monotonic()
    try:
        partners = plugins() if partners is None else partners
    except RuntimeError as e:
        print(e, file=sys.stderr)
        return 1
    args = _parse(sys.argv[1:] if argv is None else argv, partners)
    root = Path(args.root).resolve()
    # The partner this run asked for, and the name it runs under alone.
    chosen = [(p, alone) for p in partners
              if (alone := p.selected(args)) is not None]
    if len(chosen) > 1:
        print(f"build: {' and '.join(p.name for p, _ in chosen)} were both "
              "asked for; a build runs beside one partner at a time",
              file=sys.stderr)
        return 1
    plugin, alone = chosen[0] if chosen else (None, None)
    if args.compare_graph:
        return _compare_graph(*args.compare_graph, root=root,
                              params=dict(s.partition("=")[::2] for s in args.params),
                              search=[root, RULES_DIR] + [Path(s) for s in args.search],
                              ignore={s for s in args.ignore.split(",") if s})
    files, products = _split_targets(args.targets, root)
    if not files:
        files = find_build_files(root)
    if not files and plugin is not None:
        files = [EMPTY_BUILD]
    if not files:
        print(f"build: no build file in {root}", file=sys.stderr)
        return 1

    if args.expand:
        # Before the one-file limit: expanding is per file, and several at once
        # is the useful way to read a directory's sugar. A rooted buildfile is
        # expanded as its root's checkout holds it, as any file here is.
        try:
            paths, labels = _rooted_files(
                files, named_roots.load(root, deployed=False)
                if any(named_roots.is_rooted(str(f)) for f in files) else {})
        except (ValueError, remote.ConfigError) as e:
            print(f"build: {e}", file=sys.stderr)
            return 1
        return _expand_files(paths, root, labels)

    if len(files) > 1:
        # A graph split across files is not implemented, and is refused.
        print(f"build: {len(files)} build files; multi-file graphs are not "
              "implemented yet — name one explicitly", file=sys.stderr)
        return 1

    if args.migrate:
        # Before the compile: a file may not compile *because* it is unmigrated,
        # and refusing to migrate it then would be exactly backwards.
        if any(named_roots.is_rooted(str(f)) for f in files):
            print("build: --migrate rewrites a buildfile in this checkout; "
                  "migrate a rooted one in its own", file=sys.stderr)
            return 1
        return _migrate(files, root, args.dry_run)

    # The configuration, resolved once. A dict rather than the raw `-D` list so
    # a repeated `-D name=` is last-wins rather than two Parameter asserts and a
    # tag that depends on which order they were typed in.
    params = dict(s.partition("=")[::2] for s in args.params)
    tag = variant_tag(params)

    # Where this build READS from and the slots its local steps RUN in. With a
    # ref view the buildfile, its
    # imports and every source leaf come from a clone of the committed ref, so
    # an uncommitted edit in this checkout has no effect on the build; outputs,
    # the record and the cache stay here. Without one, both are `root`.
    try:
        source_root, local_slots = _source_trees(root)
    except (RuntimeError, remote.ConfigError) as e:
        print(f"build: cannot prepare the ref view: {e}", file=sys.stderr)
        return 1
    # The named roots, read as the build root is: from their committed
    # refs with a ref view, in place otherwise.
    try:
        roots_ = named_roots.load(root, deployed=local_slots is not None)
        files, labels = _rooted_files(files, roots_)
    except (RuntimeError, remote.ConfigError, ValueError) as e:
        print(f"build: {e}", file=sys.stderr)
        return 1
    if source_root != root and files[0] != EMPTY_BUILD and not labels[0]:
        files = [source_root / f.resolve().relative_to(root.resolve())
                 for f in files]

    search = [source_root, RULES_DIR] + [Path(s) for s in args.search]

    # The compile cache lives beside the record and the index, and is disposable
    # in the same way: deleting it costs one compile.
    compile_started = time.monotonic()
    try:
        compiled = compile_file(files[0], dialect_name=DIALECT,
                                dialect_file=DIALECT_FILE, search_paths=search,
                                label=(files[0].name if files[0] == EMPTY_BUILD
                                       else labels[0]
                                       or str(files[0].relative_to(source_root))),
                                cache_dir=root / STATE_DIR / DSC_DIR)
    except BuildFileError as e:
        # A build file that does not compile is an ordinary, reportable
        # outcome: its diagnostics are printed, not a traceback.
        print(f"build: {e.label} did not compile:\n", file=sys.stderr)
        print(e.report, file=sys.stderr)
        return 1
    compile_ms = int((time.monotonic() - compile_started) * 1000)

    if args.replay:
        # Before the cache and the engine: replaying reads a past run, it does
        # not start one, and it must not touch the index either.
        return _replay(Path(args.replay), compiled.dsc)

    state = root / STATE_DIR
    # $BUILD_UNIT_STORE: outputs shared by the builds of many trees (cache.Store).
    cache = Cache.load(state / CACHE_FILE, store=Store.from_env(), root=root)

    if args.import_record:
        return _import_record(Path(args.import_record), compiled.dsc, cache)

    # Read before the recorder opens: `latest()` picks the newest record by
    # name, and this run's own is about to become that. `--why` wants the run
    # before this one.
    # A partner's run alone is recorded under its file's name, so its two
    # records -- the build of what it asked for, and its own -- pair by name.
    entry = alone if files[0] == EMPTY_BUILD and alone else files[0].name
    prior_record = latest(state, entry)

    import pyds
    with pyds.Engine() as eng:
        eng.load_dsc(compiled.dsc)
        # Not `variant=tag`: whether this build relocates is the graph's call,
        # and the graph does not exist yet. Set below, once it has said so.
        # A dry run gets no cache: the plan is the whole command stream, and a
        # warm entry would drop the steps it covers from it.
        session = Session(eng,
                          builtin_registry(root=root, source_root=source_root,
                                           cache=None if args.dry_run else cache,
                                           dry_run=args.dry_run, local_slots=local_slots),
                          jobs=1 if args.serial or args.jobs is None
                               else max(1, args.jobs))
        session.attach()
        session.roots = roots_
        # From here the build asserts by the names the harness spells, which the
        # session's engine resolves to this program's own names (names.py).
        eng = session.engine

        # The handlers must match the effects the ruleset declares. At
        # load, so a missing binding is a startup error rather than a step that
        # calls into nothing and waits forever. Before the record is opened:
        # a build refused at startup should leave no account of itself.
        session.registry.verify(compiled.services)
        # Before `--why` as well as a build: `--why` reports a carry it would
        # make. Only a real build records its revision (below).
        if args.revision:
            session.carry = Carry(root, args.revision, args.carry_guard, state,
                                  enabled=not args.no_carry, roots=roots_)

        # Opened before the first fact, because the record is streamed rather
        # than assembled: a build that dies half way still leaves the account
        # up to where it died.
        recorder = Recorder(entry, eng)
        recorder.open(state)
        partner_run = None

        for name, value in params.items():
            eng.assert_("Parameter", name=name, val=value)
        # In the record beside the Parameters that produced it, so the record
        # explains its own tag — and so a replayed run can still say which
        # configuration it was.
        eng.assert_("Variant", id="variant", tag=tag)
        _record_source(eng, files[0], source_root, labels[0])
        # The commits this build READ: the build root's ref view's, as `.`,
        # and each named root's, as `@NAME`. Provenance,
        # recorded and not keyed: a step's key already folds the digest of
        # every file it reads from either.
        if local_slots is not None:
            eng.assert_("Provenance", kind="root", subject=".", attr="ref",
                        val=local_slots.ref)
        for r in sorted(roots_.values(), key=lambda r: r.name):
            if r.ref:
                eng.assert_("Provenance", kind="root", subject=f"@{r.name}",
                            attr="ref", val=r.ref)

        # A partner runs beside the build, in its own engine (partner.py).
        # Nothing of the partner's is in this engine, so this
        # record stays the build's alone; the partner records its own. What each
        # needs of the other is published, and carried across between pumps.
        # Joined BEFORE the graph exists, so what the graph publishes as it is
        # expanded -- its own steps, for the partner to act around -- is seen; the
        # partner says what it needs once the graph is expanded, below, and its
        # steps arrive here before the demand closure is walked. A partner that
        # refuses (a file of its that does not compile, a model it cannot take)
        # refuses the build by name, before anything runs.
        if plugin is not None:
            try:
                partner_run = plugin.start(args, root, [Path(s) for s in args.search])
            except PartnerError as e:
                print(f"build: {e}", file=sys.stderr)
                _discard(recorder)
                return 1
            partner_run.open(state, beside=recorder)
            partner = partner_run.join(session)
            eng.on_event = fan_out(session.tape._on_event, partner.build_side.observe)

        eng.assert_("Graph", id="graph")
        session.engine.pump()
        _expand_legacy(session, eng)
        session.drain()                    # glob.expand, before the closure
        session.engine.pump()

        if partner_run is not None:
            try:
                partner_run.begin()
            except PartnerError as e:
                print(f"build: {e}", file=sys.stderr)
                _discard(recorder, partner_run)
                return 1
            session.engine.pump()

        # After the graph exists, because only the graph can say whether its
        # recipes address outputs by token — and BEFORE the leaves are hashed,
        # because that is the first thing that reads through the overlay.
        if tag and session.tape["Isolated"].one(id="graph") is not None:
            session.variant = tag

        # Concurrency, for the same reason: only the graph can say whether its
        # steps may run at once, and it does not exist until it has been
        # expanded. Nothing has been dispatched yet. One at a time until a
        # graph says otherwise.
        if not args.serial and args.jobs is None:
            session.jobs = (CONCURRENT_JOBS
                            if session.tape["Concurrent"].one(id="graph") is not None
                            else 1)
        # One local slot per lane of width, so two steps running at once never
        # share a tree. Before anything is dispatched, which is the only time the
        # pool may change size.
        if local_slots is not None:
            local_slots.resize(session.jobs)

        # Before the closure, so it covers the whole graph, not only the
        # targets' closure. It needs no keys and hashes nothing.
        if args.check:
            rc, lines = check(session.tape)
            for line in lines:
                print(line, file=sys.stderr if rc else sys.stdout)
            _discard(recorder, partner_run)
            return rc

        wanted = products or sorted(roots(session.tape))
        if not wanted:
            print("build: no root product (nothing is built)", file=sys.stderr)
            _discard(recorder, partner_run)
            return 1

        need = demand(session.tape, wanted)
        # What the target reads, from the closure the build itself walks: the
        # leaves are every needed product no step produces. Before anything is
        # hashed or placed, so it costs the expansion and no I/O. A driver that
        # decides which changes should run a target (a CI's selection) reads
        # its inputs here rather than restating them.
        if args.leaves:
            for leaf in sorted(need.leaves):
                print(leaf)
            _discard(recorder, partner_run)
            return 0
        # Scoped to the CLOSURE, not the graph: a graph may declare one output
        # at `../../examples/…`, outside its own root, and refusing every
        # variant build of that graph because of a step nobody asked for would
        # be the wrong answer. Refused rather than resolved, because `..` under
        # the overlay normalises two variants onto one file — see `escapes`.
        if session.variant:
            bad = sorted(o.name for step in need.steps
                         for o in session.tape["Output"].where(step=step)
                         if escapes(o.slots.get("pathname") or o.name))
            if bad:
                print("build: this configuration cannot be isolated — these "
                      "outputs climb out of the build root, so two variants "
                      f"would collide on one file: {', '.join(bad)}",
                      file=sys.stderr)
                _discard(recorder, partner_run)
                return 1

        # A leaf is a source OR a tool, and `resolve` is what tells them apart:
        # `hello.c` is a file under the root, `cc` is on $PATH. The Product
        # carries the RESOLVED path, so the digest is of what actually ran.
        # `build.*` leaves are builtins, not files: `resolve` would find
        # neither a file under the root nor a name on $PATH. They get a
        # Product, so the builtin's identity is in the step key as a
        # compiler's is.
        _assert_closure(eng, need, root, 1 if args.serial else _cpus(),
                        session.variant, source_root, roots_)

        # Config and `require` become facts, so eligibility is a join.
        # Splitting a space-separated string is the harness's job — a rule
        # cannot take a string apart — but once split, matching is what the
        # engine is for.
        #
        # Not on a dry run, for the reason `_place` documents: a dry run checks
        # a graph from a host that may have no fleet config at all, and making a
        # cheap authoring guard depend on caps would raise what it costs to run.
        if not args.dry_run:
            if session.caps is None:
                session.caps = placement.load_caps(root)
            for target, tokens in sorted(session.caps.items()):
                eng.assert_("Target", name=target)
                for token in sorted(tokens):
                    eng.assert_("Cap", target=target, token=token)
            for s in session.tape["Step"]:
                for token in sorted(set((s.slots.get("require", "") or "").split())):
                    eng.assert_("Requires", step=s.slots.get("id", ""),
                                token=token)

        # After the leaves are hashed — a step key folds its input digests, so
        # there is nothing to explain until the Products exist — and before
        # anything is dispatched, because `--why` answers what a build WOULD do.
        if args.why:
            for line in explain(session, cache, root, need.steps,
                                prior=prior_tape(prior_record, compiled.dsc)):
                print(line)
            _discard(recorder, partner_run)
            return 0

        if args.dry_run:
            # Through the scheduler, with a simulating exec.run, not a sorted
            # walk of the closure: the order is the product, since a captured
            # command stream is executed as a script, and the scheduler knows
            # it.
            for target in wanted:
                eng.assert_("BuildRequested", root=target)
            session.run()
            for step, command in session.plan:
                print(f"  {step}: {command}")
            for message in dict.fromkeys(session.errors()):
                print(f"  {message}", file=sys.stderr)
            if args.verdict:
                # Said, not skipped without a word.
                print("build: --dry-run leaves no record, so there is no "
                      "verdict to derive", file=sys.stderr)
            _discard(recorder, partner_run)
            # An empty plan is a failure. A dry run takes no cache (`cache=None`
            # above), so every step in the closure must dispatch, and an empty
            # plan means nothing was dispatchable: the target reaches no step,
            # or everything in its closure is blocked.
            if not session.plan:
                print(f"build: --dry-run planned NO steps for "
                      f"{' '.join(wanted)} — nothing was dispatchable (a dry "
                      f"run takes no cache, so this is never 'already built')",
                      file=sys.stderr)
                return 1
            # A non-empty plan is not a pass. The loop above prints
            # `unsatisfiable`/`stuck`; `Unsatisfiable` and `Stalled` are facts
            # in the tape, and the exit status comes from them, through the
            # summariser the verdict document uses.
            summary = verdict.summarize(session.tape)
            if summary["unsatisfiable"] or summary["stalled"]:
                for name in summary["unsatisfiable"]:
                    print(f"build: --dry-run: unsatisfiable input: {name}",
                          file=sys.stderr)
                for name in summary["stalled"]:
                    print(f"build: --dry-run: stalled: {name}", file=sys.stderr)
                print(f"build: --dry-run planned {len(session.plan)} step(s) for "
                      f"{' '.join(wanted)} but the graph does not resolve — a "
                      f"plan that cannot run is not a pass", file=sys.stderr)
                return 1
            return 0

        # A real build says what it is doing as it does it (progress.py): which
        # step, where, and for each one that runs, why it was not reused —
        # against the previous run, which is what lets the reason name the
        # input or parameter that moved rather than report a bare miss.
        step_logs = None
        if args.step_logs:
            step_logs = Path(args.step_logs)
            if not step_logs.is_absolute():
                step_logs = root / step_logs
            step_logs.mkdir(parents=True, exist_ok=True)
        session.progress = Progress(log_dir=step_logs)
        session.prior = Prior.of(prior_tape(prior_record, compiled.dsc))
        session.protect = list(args.protect)
        previous_run_id = os.environ.get(remote.RUN_ID_ENV)
        if args.run_id:
            # For this build only: restored below, so an in-process caller's
            # next build does not inherit it.
            os.environ[remote.RUN_ID_ENV] = args.run_id
        try:
            remote.run_id()                      # refused here, before anything runs
        except remote.ConfigError as e:
            print(f"build: {e}", file=sys.stderr)
            _restore_env(remote.RUN_ID_ENV, previous_run_id)
            _discard(recorder, partner_run)
            return 1
        if session.carry is not None and params.get(args.revision):
            session.carry.record(params[args.revision])

        for target in wanted:
            eng.assert_("BuildRequested", root=target)
        try:
            session.run()
        finally:
            # The partner is told the build is over on every ending: what it
            # started around a step that then failed (Wey's probes) has no other
            # moment to be stopped.
            if partner_run is not None:
                partner_run.finish()

        for step, why in session.uncacheable:
            print(f"  uncacheable[{step}]: {why}", file=sys.stderr)
        for err in session.errors_out:
            print(f"  {err}", file=sys.stderr)
        # dict.fromkeys, not set: order is the order things went wrong, and the
        # expansion seed of a buildfile keyed on BuildRequested makes each
        # diagnosis derive twice (one per BuildRequested).
        for message in dict.fromkeys(session.errors()):
            print(f"  {message}", file=sys.stderr)

        # BuildFailed is checked as well as BuildOk. The two are not
        # exclusive: `unplaceable_fail` emits BuildFailed for a root whose
        # other steps all completed, so that root carries both facts, and a
        # failure fact outranks a success fact.
        failed = [t for t in wanted
                  if session.tape["BuildFailed"].one(root=t) is not None]
        ok = (not failed and
              all(session.tape["BuildOk"].one(root=t) is not None for t in wanted))
        wall_ms = int((time.monotonic() - started) * 1000)
        # Before close, so it lands in the record rather than beside it.
        _record_timing(eng, wall_ms=wall_ms, compile_ms=compile_ms)
        # Both artefacts of the run, finished whether it passed or failed: the
        # record accounts for what happened, and the steps that DID succeed are
        # still worth not repeating.
        #
        # A record that could not be written whole fails the build, as the
        # steps it accounts for would: it is what everything downstream reads.
        try:
            record = recorder.close()
        except RuntimeError as e:
            print(f"build: {e}", file=sys.stderr)
            record, ok = recorder.path, False
        if partner_run is not None:
            try:
                partner_run.close()
            except RuntimeError as e:
                print(f"build: {e}", file=sys.stderr)
                ok = False
        _harvest(session.tape, cache)
        cache.save()
        try:
            _settle_run_trees(root, session, ok)
        finally:
            _restore_env(remote.RUN_ID_ENV, previous_run_id)
        if args.profile:
            _print_profile(session.tape, wall_ms)
        if args.verdict:
            _write_verdict(Path(args.verdict), record, compiled.dsc)
        if not ok:
            print(f"build: FAILED ({' '.join(wanted)}) in {wall_ms} ms",
                  file=sys.stderr)
            return 1
        print(f"build: OK ({' '.join(wanted)}) in {wall_ms} ms")
        return 0


if __name__ == "__main__":
    sys.exit(main())
