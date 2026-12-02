# SPDX-FileCopyrightText: 2026 Dan Finster and the Desert Sage Contributors
# SPDX-License-Identifier: BSD-4-Clause OR AGPL-3.0-or-later
"""Compile a build file with the DS compiler, `dsc`, and report what it declared.

The compiler is the Mercury `dsc` the `pyds` wheel carries (`dsc_path`), run as
a subprocess, as `make` runs `cc`. `dsc` reads its libraries from disk, so
every library a compile can import is staged: written into one fresh directory
as `<name>.ds`, which `dsc` searches as `-L .` from inside it. Two things follow
from staging rather than pointing `-L` at the search path itself:

  * `dsc` records a library under the path it was read from ([RDSC.14.2.3]),
    and `./scheduler.ds` names no checkout, so `dsc_hash` does not move with
    the tree's location.
  * `dsc` walks each `-L` directory recursively and refuses an import that two
    directories answer ([LIMP.3.1.3]). One staged directory holds exactly one
    answer per name, chosen here by the harness's precedence.

What the ruleset declares -- its services and its schemas, the imported
scheduler's included -- is read back from the artefact (`surface_of`), so
the handler registry check reads what the compiler actually lowered.

`label` is a chosen repo-relative name, given to `dsc` as `--filename`, so
`dsc_hash` does not depend on where the file was read from either.

`.build` is the extension, and the only one.
"""
from __future__ import annotations

import functools
import hashlib
import json
import os
import re
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path

import ds_ast as A

from . import expand as sugar

# A tuple of one: every call site says `p.suffix in BUILD_SUFFIXES`.
BUILD_SUFFIXES = (".build",)

# The vocabulary every build file may emit bare, injected before compiling, so
# an author writes `emit Step`
# rather than restating the scheduler surface at the top of every graph.
# Unused names compile fine, so a fixed set is safe. Injected as an `ImportFrom`
# node (`header`); `IMPORT_HEADER` is that node as `unparse` writes it.
IMPORT_NAMES = (
    "Step", "Output", "Consumes", "Product", "BuildRequested",
    "Parameter", "Glob", "GlobMatch", "ParamDefault", "Cfg", "Graph", "Stamp", "Report",
    "CaseFailed", "Env", "Capture", "Materialized", "Isolated", "Concurrent", "Workdir",
    # BuildFailed lets a graph refuse itself: declare a well-formedness
    # condition and fail the build when it does not hold, in the shape
    # `unplaceable_fail` uses inside the scheduler. A lane whose input glob
    # matched nothing, for one, fails rather than running over an empty
    # directory and exiting 0.
    "BuildFailed",
    # `Verify` is a demand an author makes ("these bytes must verify against
    # this keyring"), and `Unverified` the negative a graph states about its
    # own inputs: a vendoring graph asserts one per pinned dependency, so
    # "pinned" and "verified against upstream" do not read alike.
    #
    # `Verified` is absent: it is the positive verdict, which only the harness
    # asserts, so a buildfile emitting it does not compile (test_v2_sig.py).
    "Verify", "Unverified")


def header() -> A.ImportFrom:
    """`from scheduler import …` every buildfile is compiled with, as a node."""
    return A.ImportFrom(path=["scheduler"],
                        names=[A.alias(name=n) for n in IMPORT_NAMES])


IMPORT_HEADER = A.unparse(header()).rstrip("\n") + "\n"


class BuildFileError(Exception):
    """A build file did not compile, with the diagnostics already rendered.

    `report` is what `dsc` printed, each diagnostic followed by the buildfile
    line it came from when step sugar produced the text (`_rendered`). An
    exception whose message is a count and nothing else fails a build while
    saying nothing about why, so the report is the whole value and travels
    with the exception.

    The mapping happens here, where the expansions that were compiled are in
    scope; the text includes an injected header, so it is not the file on
    disk.
    """

    def __init__(self, label: str, report: str) -> None:
        self.label, self.report = label, report
        super().__init__(f"{label} did not compile")


@dataclass(frozen=True, slots=True)
class Compiled:
    """A compiled build file and what it told us about itself."""

    dsc: bytes
    services: frozenset[str]
    """Every effect the file can `call` — its own and its imports' (`surface`)."""
    schemas: frozenset[str]
    label: str


def surface_of(dsc: bytes) -> tuple[frozenset[str], frozenset[str]]:
    """The service and schema names a compiled build file can reach — its own
    AND its imports'.

    A build file declares no service itself: it imports `scheduler`, and
    `scheduler.ds` declares `cache.key`, `exec.run` and `glob.expand`.

    Read from the artefact: one `ServiceDef` atom per service declared in any
    module the compile loaded ([RDSC.6a]), and one `SchemaDef` per schema
    ([RDSC.5.8]). The service's `name` is its dotted path, the name a handler
    binds and a call names, so it is taken as it stands.
    """
    from pyds import AtomKind
    from pyds.atoms import iter_atoms

    services, schemas = set(), set()
    for atom in iter_atoms(dsc):
        if atom.kind is AtomKind.SERVICE_DEF:
            services.add(atom.message().name)
        elif atom.kind is AtomKind.SCHEMA_DEF:
            schemas.add(atom.message().schema_name)
    return frozenset(services), frozenset(schemas)


def libraries(search_paths: list[Path] | None) -> dict[str, str]:
    """Every build file on the search path, as an importable library.

    A buildfile that opens with `import pyds` / `import docs` imports the
    libraries `pyds.build` and `docs.build`. The
    compiler looks for `<name>.ds` and nothing else, so each is staged under
    that name (`stage_libraries`), its expansion standing for the buildfile.

    Each carries the scheduler import (`header`) for the same reason the
    top-level does — a library build file emits `Step` and `Output` bare too.
    None
    carries a `use` line: a source without one is a library ([LDIA.2.10.8]),
    compiled under the settings of the program that imports it. Each is a
    `ds_ast` module, written by `unparse` (`library_module`).

    Non-recursive: a search path is a directory of libraries, not a tree to
    crawl.
    """
    good, _ = library_expansions(search_paths)
    return {stem: A.unparse(library_module(sugar.program(x)))
            for stem, x in good.items()}


def library_module(decls: list) -> A.Module:
    """A buildfile library as the module it is staged as: no `use`, the
    scheduler import, then its declarations."""
    return A.Module(use=None, body=[header(), *decls])


def library_expansions(search_paths: list[Path] | None, *, dsc: str | None = None
                       ) -> tuple[dict[str, sugar.Expansion], dict[str, str]]:
    """Every build file on the search path, expanded (step sugar).

    Two maps: the expansions, and the rendered sugar errors of the files that
    did not expand. A broken buildfile is NOT an error here. The search path is
    a directory, and a sibling nobody imports must not stop an unrelated build —
    `compile_source` raises a broken library's errors only when an import
    actually reaches it.

    First on the path wins, as for `.ds`.
    """
    good: dict[str, sugar.Expansion] = {}
    broken: dict[str, str] = {}
    for d in (search_paths or ()):
        for p in sorted(Path(d).glob("*")):
            if not (p.is_file() and p.suffix in BUILD_SUFFIXES):
                continue
            if p.stem in good or p.stem in broken:
                continue
            try:
                good[p.stem] = sugar.expand(p.read_text(), label=p.name, dsc=dsc)
            except sugar.ExpandError as e:
                broken[p.stem] = e.report
    return good, broken


def _imports(decls: list) -> list[str]:
    """The libraries a module's `import X` and `from X import …` name, by
    their first name — a buildfile library's is its stem. A `.ds` library (the
    scheduler) is not a buildfile, and the lookup skips it, not this."""
    return [d.path[0] for d in decls
            if isinstance(d, (A.Import, A.ImportFrom)) and d.path]


def _imported(decls: list, good: dict[str, sugar.Expansion],
              broken: dict[str, str], body) -> set[str]:
    """The buildfile libraries a program's imports reach, transitively.
    `body(stem)` is a reached library's declarations."""
    reached: set[str] = set()
    todo = [decls]
    while todo:
        for stem in _imports(todo.pop()):
            if stem in reached or (stem not in good and stem not in broken):
                continue
            reached.add(stem)
            if stem in good:
                todo.append(body(stem))
    return reached


def _param_conflicts(label: str, top: sugar.Expansion,
                     libs: dict[str, sugar.Expansion]) -> list[str]:
    """Step sugar's parameters. `ParamDefault` is keyed by name, so two files declaring
    one parameter with different defaults would resolve to whichever the engine
    asserted last — silently, and differently if the import order changed."""
    first: dict[str, tuple[str, tuple[str, str, str]]] = {}
    out = []
    for owner, exp in [(label, top)] + [(f"{s}.build", x) for s, x in libs.items()]:
        for name, value in exp.params.items():
            if name in first and first[name][1] != value:
                other, theirs = first[name]
                out.append(
                    f"{label}: BU_SUGAR_PARAM_CONFLICT: param `{name}` is declared "
                    f"{value!r} (value, prefix, suffix) in {owner} and {theirs!r} "
                    f"in {other}; ParamDefault is keyed by name, so one would "
                    f"silently replace the other")
            first.setdefault(name, (owner, value))
    return out


def find_build_files(directory: Path) -> list[Path]:
    """Every build file in a directory, sorted.

    Sorted because the generated top-level's content — and therefore `dsc_hash`
    — depends on the order, and a build that hashes differently depending on
    readdir order is not reproducible.
    """
    d = Path(directory)
    return sorted(p for p in d.iterdir()
                  if p.is_file() and p.suffix in BUILD_SUFFIXES)


DIALECT_DIR = Path(__file__).resolve().parent / "dialect"

# Each dialect file a caller named, by the name it declares. `dsc` keeps no
# registry between runs -- every compile is handed its dialect file with `-d`
# -- so this is only how a later compile that names a dialect by name alone
# finds the file an earlier call registered.
_DIALECT_FILES: dict[str, Path] = {}
_DIALECT_NAME = re.compile(r"^name:\s*([A-Za-z_][A-Za-z0-9_]*)\s*$", re.M)


def register_dialect(path: Path) -> str:
    """Note a dialect YAML for later compiles and return the name it declares.

    The name is the file's `name:` ([NDLC.2.1]), which is what a program's
    `use` line names; the file's stem stands in only for a file that declares
    none, and `dsc` then refuses the file with its own diagnostic.

    A name already noted keeps its first file: re-pointing it would silently
    redefine a dialect another compile in the same process is using.
    """
    p = Path(path).resolve()
    m = _DIALECT_NAME.search(p.read_text(encoding="utf-8"))
    name = m.group(1) if m else p.stem
    _DIALECT_FILES.setdefault(name, p)
    return name


def _dialect_file(name: str, given: Path | None) -> Path | None:
    """The dialect file a compile under `name` hands `dsc`: the one given, the
    one registered under `name`, or build-unit's own `dialect/<name>.yaml`."""
    if given is not None:
        return Path(given).resolve()
    if name in _DIALECT_FILES:
        return _DIALECT_FILES[name]
    own = DIALECT_DIR / f"{name}.yaml"
    return own if own.is_file() else None


def dsc_path() -> str:
    """The `dsc` a compile runs: `BUILD_UNIT_DSC` if set, else the one the
    imported `pyds` wheel carries, else `dsc` on `PATH`.

    The compiler and the runtime are one harness. The `.dsc` this compiles is
    loaded by the `pyds` this process imported, and a runtime loads only the
    artefacts of its own `<major>.<minor>.` ([LDET.1.10]); the `dsc` that wheel
    carries was built from the same commit as its libds. It comes before
    `PATH`, which may hold another release's.

    Not `DS_MERCURY_DSC`, which `pyds.compile()` reads first: in a DS checkout
    that variable can name the branch's own `dsc` under test, while build-unit
    runs on a pinned substrate, and a runtime refuses another series'
    artefacts. `BUILD_UNIT_DSC` is the harness's own choice, for a source
    checkout whose pyds carries none.
    """
    explicit = os.environ.get("BUILD_UNIT_DSC")
    if explicit:
        return explicit
    try:
        import pyds
        bundled = Path(pyds.__file__).resolve().parent / "bin" / "dsc"
        if bundled.is_file():
            return str(bundled)
    except ImportError:
        pass
    return "dsc"


@functools.cache
def _dsc_version(dsc: str) -> str:
    try:
        proc = subprocess.run([dsc, "--version"], capture_output=True, text=True,
                              check=False)
    except OSError:
        return "unknown"
    return proc.stdout.strip() if proc.returncode == 0 and proc.stdout.strip() \
        else "unknown"


def compiler_identity() -> str:
    """Which compiler is about to produce the `.dsc`: what `dsc --version` says.

    It is a cache-key component (`compile_key`): the compile cache at
    `root/.build/dsc` never serves one compiler's bytes to another.

    `dsc` stamps its own version into the artefact's header, so there is
    nothing here to pass in. A `dsc` that cannot be run or will not say yields
    `"unknown"`.

    Asked once per `dsc` per process: the binary does not change under a
    running build.
    """
    return _dsc_version(dsc_path())


# ── compiling a program of one's own ────────────────────────────────────────
#
# `stage_root`, `stage_libraries` and `run_dsc` are how a buildfile is compiled,
# and they are public because a partner (partner.py) compiles its own program
# the same way: under its own dialect, against its own libraries and
# partner.ds, with build-unit's compiler, stage and library precedence.

def stage_root() -> Path:
    """Where compiles stage their libraries: `BUILD_UNIT_SCRATCH`, else the
    user's cache directory. Never `/tmp`, which on a build host can be a small
    tmpfs shared with the CI runner and every other job."""
    explicit = os.environ.get("BUILD_UNIT_SCRATCH")
    if explicit:
        return Path(explicit)
    cache = os.environ.get("XDG_CACHE_HOME") or str(Path.home() / ".cache")
    return Path(cache) / "build-unit" / "stage"


def stage_libraries(directory: Path, search_paths: list[Path] | None,
                    buildfiles: dict[str, str], libraries: dict[str, str]) -> None:
    """Write every library a compile may import into `directory`, one answer
    per name.

    Precedence: a library handed over
    by name (`libraries`) over a buildfile library, and a buildfile library
    over a `.ds` on the search path; between search-path directories, the first
    wins. Written lowest first so a higher one overwrites.
    """
    found: dict[str, Path] = {}
    for d in (search_paths or ()):
        for p in sorted(Path(d).glob("*.ds")):
            if p.is_file():
                found.setdefault(p.stem, p)
    for stem, p in found.items():
        (directory / f"{stem}.ds").write_bytes(p.read_bytes())
    for stem, text in {**buildfiles, **libraries}.items():
        (directory / f"{stem}.ds").write_text(text, encoding="utf-8")


def run_dsc(text: str, *, label: str, stage: Path,
            dialect_file: Path | None) -> tuple[int, bytes, str]:
    """`dsc compile`, the source on stdin and the artefact on stdout, run in
    the stage so `-L .` names it by a relative path."""
    argv = [dsc_path(), "compile", "-", "-o", "-", "--filename", label]
    if dialect_file is not None:
        argv += ["-d", str(dialect_file)]
    argv += ["-L", "."]
    try:
        proc = subprocess.run(argv, input=text.encode("utf-8"),
                              capture_output=True, cwd=stage, check=False)
    except OSError as e:
        raise RuntimeError(
            f"cannot run the DS compiler {argv[0]!r}: {e} -- install the pyds "
            f"wheel, which carries it, or set BUILD_UNIT_DSC") from e
    return proc.returncode, proc.stdout, proc.stderr.decode("utf-8", "replace")


def compile_source(source: str, *, label: str, dialect_name: str,
                   dialect_file: Path | None = None,
                   search_paths: list[Path] | None = None,
                   libraries: dict[str, str] | None = None) -> Compiled:
    """Compile DS source in the given dialect; report its declarations.

    The program is a `ds_ast` tree: `use <dialect>`, the scheduler import
    (`header`) and the file's declarations at their buildfile lines
    (`expand.program`). `dsc` compiles `unparse`'s text of it, and every library
    it can import is staged beside it (`stage_libraries`), so `import
    scheduler` resolves.

    `libraries` supplies library sources DIRECTLY, name -> text, instead of
    letting them be found on the search path. The text is staged untouched — no
    `IMPORT_HEADER` — because what it is for is `.ds` libraries like the
    scheduler, which are not build files and do not get the buildfile vocabulary
    prepended.

    `dsc` exits 1 when it refuses the source, and anything else that is not 0
    is a compiler that could not run as asked; both raise, the first as the
    `BuildFileError` a caller reports and the second as `RuntimeError`.
    """
    if dialect_file is not None:
        dialect_name = register_dialect(dialect_file)
    dfile = _dialect_file(dialect_name, dialect_file)
    dsc_bin = dsc_path()
    # Step sugar: the file and the libraries its
    # imports reach are expanded first, and DS only ever sees the expansions.
    # A file without sugar expands to itself, byte for byte.
    try:
        top = sugar.expand(source, label=label, dsc=dsc_bin)
    except sugar.ExpandError as e:
        raise BuildFileError(label, e.report) from None
    # THE PROGRAM IS A TREE: `use`, the scheduler import, and the file's
    # declarations, each at its buildfile line. `dsc` compiles `unparse`'s text
    # of it, and `where` carries each line of that text back to its nodes.
    try:
        body = sugar.program(top, dsc=dsc_bin)
    except sugar.ExpandError as e:
        raise BuildFileError(label, e.report) from None
    good, broken = library_expansions(search_paths, dsc=dsc_bin)
    # Each buildfile library the program reaches, as declarations: found by
    # their `Import` and `ImportFrom` nodes, parsed once.
    bodies: dict[str, list] = {}

    def lib_body(stem: str) -> list:
        if stem not in bodies:
            try:
                bodies[stem] = sugar.program(good[stem], dsc=dsc_bin)
            except sugar.ExpandError as e:
                broken[stem] = e.report
                bodies[stem] = []
        return bodies[stem]

    reached = _imported(body, good, broken, lib_body)
    problems = [broken[s] for s in sorted(reached) if s in broken]
    problems += _param_conflicts(label, top,
                                 {s: good[s] for s in sorted(reached) if s in good})
    if problems:
        raise BuildFileError(label, "\n\n".join(problems))
    text, where = A.unparse(
        A.Module(use=A.Use(dialect=dialect_name), body=[header(), *body]),
        line_map=True)
    # Each reached library as a module too, written by `unparse`, with the map
    # that carries a diagnostic in it back to its buildfile line.
    staged = {s: A.unparse(library_module(lib_body(s)), line_map=True)
              for s in sorted(reached) if s in good}
    root = stage_root()
    root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="dsc-", dir=root) as d:
        stage = Path(d)
        stage_libraries(stage, search_paths,
                        {s: t for s, (t, _) in staged.items()},
                        dict(libraries or {}))
        rc, dsc, err = run_dsc(text, label=label, stage=stage,
                               dialect_file=dfile)
    if rc == 1:
        raise BuildFileError(label, _rendered(
            err, label, top, where,
            {s: (good[s], w) for s, (_, w) in staged.items()}))
    if rc != 0 or not dsc:
        raise RuntimeError(f"dsc exited {rc} on {label}:\n{err.strip()}")
    services, schemas = surface_of(dsc)
    return Compiled(dsc=dsc, services=services, schemas=schemas, label=label)


# The head of each of `dsc`'s pointed blocks (`dsc.render`):
#     File "t.build", line 4, column 18
#     related: File "./scheduler.ds", line 9, column 5
_BLOCK_HEAD = re.compile(r'^(?:related: )?File "(?P<file>[^"]*)", line (?P<line>\d+)')


def _rendered(report: str, label: str, top: sugar.Expansion, where: list,
              libs: dict[str, tuple[sugar.Expansion, list]]) -> str:
    """`dsc`'s report, each diagnostic followed by the buildfile line it is on.

    `dsc` names lines of the text it compiled, and that text is `unparse`'s: of
    the program, and of each buildfile library it reaches (`./<stem>.ds` in the
    stage). Its line map holds the nodes each line was written for, and the
    innermost with a line is the buildfile line (the `from` when it is in a
    sugar block, `at` when it is DS the author wrote). A line with no such node
    is what the loader adds: the `use` line and the scheduler import.
    """
    out = []
    for block in report.strip().split("\n\n"):
        notes = []
        for line in block.split("\n"):
            m = _BLOCK_HEAD.match(line)
            if m is None:
                continue
            file, n = m.group("file"), int(m.group("line"))
            if file == label:
                note = _program_note(label, n, where, top)
            elif Path(file).stem in libs:
                exp, lib_where = libs[Path(file).stem]
                note = _program_note(exp.label, n, lib_where, exp)
            else:
                note = ""
            if note:
                notes.append(note)
        out.append(block + "".join(f"\n{n}" for n in notes))
    return "\n\n".join(out)


def _program_note(label: str, n: int, where: list, exp: sugar.Expansion) -> str:
    if not 1 <= n <= len(where):
        return ""
    line = sugar._line_of(where[n - 1], 0)
    if not line:
        return "  in the header the loader adds: `use` and the scheduler import"
    if line in exp.sugar_lines:
        lines = exp.source.split("\n")
        what = lines[line - 1].strip() if 0 < line <= len(lines) else ""
        return f"  from {label}:{line}: {what}"
    return f"  at {label}:{line}"


def compile_file(path: Path, *, dialect_name: str,
                 dialect_file: Path | None = None,
                 search_paths: list[Path] | None = None,
                 label: str | None = None,
                 compiler_version: str | None = None,
                 cache_dir: Path | None = None) -> Compiled:
    """Compile a build file from disk, or load a cached `.dsc`.

    `label` defaults to the path as given — pass a repo-relative one so the
    recorded `dsc_hash` describes the source, not the checkout location.

    `compiler_version` defaults to `compiler_identity()` — see there. It keys
    the cache, so it is resolved BEFORE the key is computed, or a warm entry
    would be keyed on one compiler and hold another's bytes.

    `cache_dir` enables the compile cache: a warm run loads bytes instead of
    compiling, which is most of a no-op build's time. Off by default: a
    caller asks for it.
    """
    p = Path(path)
    if p.suffix not in BUILD_SUFFIXES:
        raise ValueError(
            f"{p} is not a build file (expected one of {list(BUILD_SUFFIXES)})")
    source = p.read_text()
    label = label or str(path)
    if compiler_version is None:
        compiler_version = compiler_identity()
    kw = dict(label=label, dialect_file=dialect_file, dialect_name=dialect_name,
              search_paths=search_paths)
    if cache_dir is None:
        return compile_source(source, **kw)

    key = compile_key(source, label=label,
                      dialect_file=_dialect_file(dialect_name, dialect_file),
                      search_paths=search_paths,
                      compiler_version=compiler_version)
    hit = _cached(Path(cache_dir), key)
    if hit is not None:
        return hit
    return _store(Path(cache_dir), key, compile_source(source, **kw))


def compile_key(source: str, *, label: str, dialect_file: Path | None,
                search_paths: list[Path] | None,
                compiler_version: str) -> str:
    """Everything a compile's OUTPUT depends on, hashed.

    The imported modules are inputs: a key over the build file alone would
    serve a stale `.dsc` after a change to the ruleset. Each search path's
    `*.ds` files are hashed by name and content, which is what
    `stage_libraries` resolves `import X` against.

    The dialect file is the one the compile will be handed (`_dialect_file`),
    so a compile that names its dialect by name is keyed on that file's bytes
    and not on its absence.

    `label` rides in because it is compiled INTO the artifact: `dsc_hash` covers
    it, and a record is refused on a dsc_hash mismatch, so two labels are two
    different `.dsc` files and must not share an entry.
    """
    h = hashlib.sha256()
    # The key's format: a change to how a compile's text is made moves it.
    h.update(b"build-unit-dsc-4\0")
    # The expander is part of the compile (step sugar). The key still
    # hashes the RAW source, so a warm hit costs no expansion — and a changed
    # expander still misses, because its version is here.
    h.update(f"expander={sugar.VERSION}\0".encode())
    for part in (label, compiler_version, source):
        h.update(part.encode())
        h.update(b"\0")
    h.update(_digest_file(dialect_file))
    for d in (search_paths or ()):
        # `*.ds` and the build files: both are importable (`libraries`), so
        # both are compile inputs.
        for mod in sorted(p for p in Path(d).glob("*")
                          if p.suffix == ".ds" or p.suffix in BUILD_SUFFIXES):
            h.update(mod.name.encode())
            h.update(b"\0")
            h.update(_digest_file(mod))
    return h.hexdigest()


def _digest_file(path: Path | None) -> bytes:
    if path is None:
        return b"\0"
    try:
        return hashlib.sha256(Path(path).read_bytes()).digest()
    except OSError:
        return b"\0"


def _cached(cache_dir: Path, key: str) -> Compiled | None:
    """A stored compile, or None. Any problem reading it is a miss, never an
    error, as for the step index (`Cache.load`)."""
    try:
        meta = json.loads((cache_dir / f"{key}.json").read_text())
        dsc = (cache_dir / f"{key}.dsc").read_bytes()
    except (OSError, ValueError):
        return None
    if not dsc or not isinstance(meta, dict):
        return None
    return Compiled(dsc=dsc, services=frozenset(meta.get("services", ())),
                    schemas=frozenset(meta.get("schemas", ())),
                    label=str(meta.get("label", "")))


def _store(cache_dir: Path, key: str, compiled: Compiled) -> Compiled:
    """Write a compile to the cache, best effort.

    The `.dsc` lands first and the `.json` second, so a run interrupted between
    them leaves an entry `_cached` reads as a miss rather than one it reads as
    a compile with no declared services — which would fail the handler
    registry check with a message about the ruleset instead of about the cache.
    """
    try:
        cache_dir.mkdir(parents=True, exist_ok=True)
        (cache_dir / f"{key}.dsc").write_bytes(compiled.dsc)
        (cache_dir / f"{key}.json").write_text(json.dumps({
            "label": compiled.label,
            "services": sorted(compiled.services),
            "schemas": sorted(compiled.schemas),
        }, indent=1, sort_keys=True))
    except OSError:
        pass
    return compiled
