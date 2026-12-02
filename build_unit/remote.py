# SPDX-FileCopyrightText: 2026 Dan Finster and the Desert Sage Contributors
# SPDX-License-Identifier: BSD-4-Clause OR AGPL-3.0-or-later
"""Transport — the commands that put a step on another host.

`placement.py` answers WHICH target; this answers WHAT TO RUN to get a step
there and its artifacts back. Nothing here executes anything: every function
returns an argv, so the whole surface is testable without a fleet, a network or
an ssh key. Execution wires these into `exec.run` and is the part that cannot be
proven from CI — see the module note at the bottom.

## The three commands

    sync    make the target's checkout be the ref under test
    run     execute the recipe there, in that checkout
    fetch   bring a declared Output back, so it can be hashed HERE

Hashing stays local, deliberately. A digest computed on the machine that
produced the artifact proves the artifact was produced; a digest computed where
the graph is scheduled proves the bytes arrived. The second is what the record
is for, and it is the one that catches a truncated copy.

## Targets

A target is `alias` or `alias|image:tag`. The bare form runs over ssh in the
host's checkout; the image form runs inside a container on that host, which is
how a step gets a specific environment. They are not interchangeable: the
right machine is not the right environment.
"""
from __future__ import annotations

import atexit
import configparser
import os
import posixpath
import re
import shlex
import subprocess
from dataclasses import dataclass
from pathlib import Path

from .placement import INI_NAME, ini_path


@dataclass(frozen=True, slots=True)
class Target:
    """Where a step runs. `image` is "" for a bare host."""

    alias: str
    image: str = ""

    @property
    def containerized(self) -> bool:
        return bool(self.image)


def parse_target(target: str) -> Target:
    alias, _, image = target.partition("|")
    return Target(alias=alias, image=image)


class ConfigError(RuntimeError):
    """build.ini cannot answer a question transport must have answered.

    Raised rather than defaulted. Every field here decides where bytes are read
    from or written to on another machine, and a guess could put a build in
    `$HOME` or sync the wrong checkout.
    """


def load(root: Path) -> configparser.ConfigParser:
    path = ini_path(root)
    if path is None:
        raise ConfigError(
            f"no {INI_NAME} (looked at $BUILD_INI and {root / INI_NAME}) — a "
            f"remote step cannot be placed without one")
    cp = configparser.ConfigParser(interpolation=None)  # build.ini uses {root}/{ref}
    cp.read(path, encoding="utf-8")
    # The control sockets belong to the build, so they are rooted where the
    # build is, and torn down when the process ends however it ends.
    # atexit runs on a normal exit and on SystemExit — which is how `fail()`
    # leaves — so the common failure paths are covered; a SIGKILL is not, and
    # ControlPersist is what bounds the leak in that case.
    global _sock_root
    _sock_root = root
    _register_teardown(cp, root)
    return cp


_teardown_registered = False


def _register_teardown(cp: configparser.ConfigParser, root: Path) -> None:
    global _teardown_registered
    if _teardown_registered:
        return
    _teardown_registered = True
    atexit.register(teardown, cp, root)


def _get(cp: configparser.ConfigParser, section: str, option: str) -> str:
    if not cp.has_option(section, option):
        raise ConfigError(f"build.ini: [{section}] {option} is not set")
    return cp.get(section, option).strip()


def host_root(cp: configparser.ConfigParser, target: Target) -> str:
    """The checkout on the target that its slot clones are made from.

    Steps do not run here — they run in `slot_root` — but this checkout is the
    clone source, so a new slot is a local copy rather than a network fetch.
    Per-alias and required: `[hosts]` exists because the roots genuinely differ
    (`/srv/build/src` on a Linux host, `/Volumes/build/src` on a macOS one), and
    a default would put the build somewhere nobody declared.
    """
    if not cp.has_option("hosts", target.alias):
        raise ConfigError(
            f"build.ini: [hosts] has no root for {target.alias!r}, so there is "
            f"nowhere to run its steps")
    return cp.get("hosts", target.alias).strip()


def host_slots(cp: configparser.ConfigParser) -> dict[str, int]:
    """`[slots]`: how many steps each HOST may run at once.

        [slots]
        amd64-box = 4
        arm64-box = 2

    Keyed by ssh ALIAS, not by caps row: the limit is a machine's CPU, memory
    and disk, so `amd64-box|build:latest` and `amd64-box|musl:latest` draw from
    amd64-box's 4. An alias the section does not name has 1 slot.

    A value that is not a whole number of at least 1 is refused rather than read
    as 1: a typo would otherwise quietly run a 4-runner host one step at a time,
    or a 0 make it a host nothing can ever be placed on.
    """
    if not cp.has_section("slots"):
        return {}
    out: dict[str, int] = {}
    for alias in cp.options("slots"):
        raw = cp.get("slots", alias).strip()
        try:
            n = int(raw)
        except ValueError:
            n = 0
        if n < 1:
            raise ConfigError(
                f"build.ini: [slots] {alias} = {raw!r} — a host's slots are a "
                f"whole number of steps, 1 or more")
        out[alias] = n
    return out


# Per-slot clones, beside the checkout. A step does not run in the host's
# `[hosts]` checkout, which every step placed there would share — it runs in its
# SLOT's tree, `<host root>.slots/<n>`, an independent clone of that checkout.
# Two steps in different slots cannot race on a file, which is what makes a slot
# count above one safe, and what lets a graph's same-host steps be ordered by
# their data dependencies alone.
#
# Beside the root, never inside it: `[repo] sync` ends in `clean -qfdx`, and a
# slot tree inside another tree would be deleted by that tree's sync.
SLOTS_SUFFIX = ".slots"

# How a missing slot is created. An independent clone of the host's own checkout
# — local, so a slow host does not fetch the whole repo over the network — with
# `origin` pointed at the checkout's real remote, so `[repo] sync` fetches from
# the same place the checkout does. `--no-hardlinks` is what makes it independent:
# a corrupted object store in one slot is not every slot's. Overridable as
# `[repo] clone` with {slot} and {checkout}.
DEFAULT_CLONE = ("test -d {slot}/.git || {{ mkdir -p {parent} && "
                 "git clone -q --no-hardlinks {checkout} {slot} && "
                 "git -C {slot} remote set-url origin "
                 "\"$(git -C {checkout} remote get-url origin)\"; }}")


# Per-run trees. Two builds on one host — two people's runs, a release and a
# gate — would sync and clean the same `.slots/<n>`, so each could delete the
# other's work. A build that names a run id works in
# `<[hosts] root>.runs/<id>/<slot>` instead: cloned from the host checkout like
# any slot, and dropped when the build succeeds. Set by `--run-id`, read here
# from the environment as BUILD_INI and BUILD_STEP_TIMEOUT are.
RUNS_SUFFIX = ".runs"
RUN_ID_ENV = "BUILD_RUN_ID"
# A plain name: it becomes a directory on another machine and, at the end of
# the run, an `rm -rf` argument.
_RUN_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")


def run_id() -> str:
    """This build's run id, or "" when it names none."""
    value = os.environ.get(RUN_ID_ENV, "").strip()
    if value and not _RUN_ID.fullmatch(value):
        raise ConfigError(
            f"${RUN_ID_ENV}={value!r} is not a usable run id: letters, digits, "
            f"'.', '_' and '-', starting with a letter or digit, at most 64")
    return value


def run_root(cp: configparser.ConfigParser, target: Target) -> str | None:
    """`<[hosts] root>.runs/<id>` on this host, or None without a run id."""
    rid = run_id()
    return f"{host_root(cp, target).rstrip('/')}{RUNS_SUFFIX}/{rid}" if rid else None


def slot_root(cp: configparser.ConfigParser, target: Target, slot: int) -> str:
    """The tree a step in `slot` runs in: `<[hosts] root>.slots/<slot>`, or the
    run's own `<[hosts] root>.runs/<id>/<slot>` when the build names a run."""
    own = run_root(cp, target)
    if own is not None:
        return f"{own}/{slot}"
    return f"{host_root(cp, target).rstrip('/')}{SLOTS_SUFFIX}/{slot}"


def drop_run_argv(cp: configparser.ConfigParser, target: Target,
                  also: tuple[str, ...] = ()) -> list[str] | None:
    """Remove this run's trees on the target's host — healed first, so a
    root-owned leftover cannot keep them — or None without a run id. `also`:
    the run's trees of named roots on that host (`root_run_dir`)."""
    own = run_root(cp, target)
    if own is None:
        return None
    dirs = [own, *also]
    cmd = "rm -rf -- " + " ".join(shlex.quote(d) for d in dirs)
    heal = "; ".join(h for h in (heal_command(cp, d) for d in dirs) if h)
    return ssh_argv(cp, target, f"{heal}; {cmd}" if heal else cmd)


# ── named roots on a host ─────────────────────────────────────────────
#
# A step placed on a host reads a named root (named_roots.py) from that host's
# own copy of it, at the ref the coordinator read: `[roots.NAME.hosts] alias` is
# the checkout there, and the step reads `<checkout>.slots/ref`, a clone of it
# synced to the ref once per build — as a slot tree is, for a tree no step
# writes. One per host rather than per slot, because
# nothing writes it: every slot on the host reads the same bytes. A build that
# names a run reads its own, `<checkout>.runs/<id>/ref`, dropped with its slots.
ROOT_REF_TREE = "ref"


def root_checkout(cp: configparser.ConfigParser, target: Target, root) -> str:
    """The root's checkout on the target's host. Required, as [hosts] is."""
    path = (root.hosts or {}).get(target.alias, "")
    if not path:
        raise ConfigError(
            f"build.ini: [roots.{root.name}.hosts] has no checkout for "
            f"{target.alias!r}, so a step placed there cannot read @{root.name}/")
    return path


def root_run_dir(cp: configparser.ConfigParser, target: Target, root) -> str | None:
    rid = run_id()
    checkout = root_checkout(cp, target, root).rstrip("/")
    return f"{checkout}{RUNS_SUFFIX}/{rid}" if rid else None


def root_tree(cp: configparser.ConfigParser, target: Target, root) -> str:
    """Where a step on the target's host reads root `root` from."""
    own = root_run_dir(cp, target, root)
    if own is not None:
        return f"{own}/{ROOT_REF_TREE}"
    checkout = root_checkout(cp, target, root).rstrip("/")
    return f"{checkout}{SLOTS_SUFFIX}/{ROOT_REF_TREE}"


def root_prepare_argv(cp: configparser.ConfigParser, target: Target, root) -> list[str]:
    """Clone the host's copy of a root if needed and make it be the root's ref:
    `[repo] clone` and `[repo] sync`, as for a slot, healed first."""
    tree = root_tree(cp, target, root)
    template = cp.get("repo", "clone", fallback=DEFAULT_CLONE)
    clone = template.format(slot=shlex.quote(tree),
                            checkout=shlex.quote(root_checkout(cp, target, root)),
                            parent=shlex.quote(posixpath.dirname(tree)))
    cmd = f"{clone} && {sync_command(cp, tree, root.ref)}"
    heal = heal_command(cp, tree)
    return ssh_argv(cp, target, f"{heal}; {cmd}" if heal else cmd)


def clone_command(cp: configparser.ConfigParser, target: Target, slot: int) -> str:
    """Create the slot's clone if it does not exist yet; a no-op if it does."""
    checkout = host_root(cp, target)
    root = slot_root(cp, target, slot)
    template = cp.get("repo", "clone", fallback=DEFAULT_CLONE)
    # Quoted, because a remote `sh` re-parses this line and a root with a space
    # would otherwise clone into two arguments.
    return template.format(slot=shlex.quote(root), checkout=shlex.quote(checkout),
                           parent=shlex.quote(posixpath.dirname(root)))


def prepare_command(cp: configparser.ConfigParser, target: Target, slot: int,
                    ref: str) -> str:
    """Clone the slot if needed, then make it be the ref under test."""
    return (f"{clone_command(cp, target, slot)} && "
            f"{sync_command(cp, slot_root(cp, target, slot), ref)}")


def sync_command(cp: configparser.ConfigParser, root: str, ref: str) -> str:
    """`[repo] sync` with {root}/{ref} filled in.

    The template is the deployment's, not ours — typically `git fetch && reset
    --hard && clean -qfdx` — and it is in build.ini precisely so a fleet can
    change how it syncs without a harness release.
    """
    return _get(cp, "repo", "sync").format(root=root, ref=ref)


def repo_ref(cp: configparser.ConfigParser, root: Path) -> str:
    """The commit every target syncs to.

    `[repo] rev` takes two forms, depending on who wrote the file:

      rev = git -C {root} rev-parse HEAD     a repo's own build.ini: a COMMAND,
                                             so an interactive build syncs the
                                             fleet to whatever is checked out
      rev = 4a91c0f...                       what a CI writes: a
                                             LITERAL, because CI already knows
                                             the ref under test and the clone it
                                             runs in is not what should decide

    Told apart by whitespace: a git object name cannot contain any, and every
    command form must. A value that yields no commit raises.
    """
    raw = _get(cp, "repo", "rev")
    if not raw.split():
        raise ConfigError("build.ini: [repo] rev is empty — nothing to sync to")
    if len(raw.split()) == 1:
        return raw
    out = subprocess.run(raw.format(root=str(root)), shell=True, cwd=root,
                         capture_output=True, text=True)
    ref = out.stdout.strip()
    if out.returncode or not ref:
        raise ConfigError(
            f"build.ini: [repo] rev command failed ({out.returncode}): "
            f"{out.stderr.strip() or raw!r}")
    return ref


# ── the connection multiplex ─────────────────────────────────────────────────
#
# Required, not an optimization. The first ssh to a host masters a connection;
# every later step on that host reuses it instead of re-authenticating.
#
# The socket is named by `%C`, ssh's short hash of the connection parameters. A
# unix socket path is capped near 108 bytes, `<root>/.build/ssh/<user>@<host>:
# <port>` exceeds that on a deep root, and ssh then refuses to connect at all
# (`ControlPath too long`, exit 255).
#
# Client-side, so `.build/ssh` is safe: control sockets live on the coordinator,
# not on the build host, and are therefore untouched by `[repo] sync`'s
# `clean -qfdx` over a remote checkout. `.build/` is also where the reaper keeps
# pgid files, so a run's transient state stays in one place. Not TMPDIR: `/tmp`
# is shared, and a build's state belongs to the build.
SOCK_DIR = ".build/ssh"
CONNECT_TIMEOUT = 15
CONTROL_PERSIST = 30

_sock_root: Path | None = None
_mastered: set[str] = set()


def sock_dir(root: Path | None = None) -> Path:
    """The run's control-socket directory, created on first use."""
    base = root if root is not None else (_sock_root or Path("."))
    d = base / SOCK_DIR
    d.mkdir(parents=True, exist_ok=True)
    return d


def mux_opts(root: Path | None = None) -> list[str]:
    """The `-o` options every remote ssh and scp shares.

    Beyond the multiplex itself: `BatchMode` so a missing key fails instead of
    prompting into a build that nobody is watching, and `ServerAlive*` so a
    session whose host went away is dropped rather than hanging the drain loop —
    the same failure the step timeout bounds from the other side.
    """
    return [
        "-o", "BatchMode=yes",
        "-o", "StrictHostKeyChecking=accept-new",
        "-o", f"ConnectTimeout={CONNECT_TIMEOUT}",
        "-o", "ServerAliveInterval=15",
        "-o", "ServerAliveCountMax=4",
        "-o", "ControlMaster=auto",
        "-o", f"ControlPath={sock_dir(root)}/%C",
        "-o", f"ControlPersist={CONTROL_PERSIST}",
    ]


def teardown_argv(cp: configparser.ConfigParser, alias: str,
                  root: Path | None = None) -> list[str]:
    """Close a mastered connection. `-O exit` tells the master to go, rather
    than leaving it to ControlPersist and a socket nobody owns."""
    return [_get(cp, "tools", "ssh"), "-o", f"ControlPath={sock_dir(root)}/%C",
            "-O", "exit", alias]


def teardown(cp: configparser.ConfigParser, root: Path | None = None) -> None:
    """Close every connection this run mastered. Best-effort: a master that
    already exited makes `-O exit` fail, which is the state asked for."""
    for alias in sorted(_mastered):
        subprocess.run(teardown_argv(cp, alias, root),
                       capture_output=True, check=False)
    _mastered.clear()


def ssh_argv(cp: configparser.ConfigParser, target: Target, command: str) -> list[str]:
    """Run `command` on the target's host, through its own shell.

    `-n` because a remote step must never consume this process's stdin: without
    it, ssh drains it, and a build with several remote steps loses whatever the
    next one was going to read.

    Carries the multiplex options, so the first call to a host masters a
    connection and the rest ride it.
    """
    _mastered.add(target.alias)
    return [_get(cp, "tools", "ssh"), "-n", *mux_opts(), target.alias, command]


def prepare_argv(cp: configparser.ConfigParser, target: Target, slot: int,
                 ref: str) -> list[str]:
    """A slot's clone-and-sync as its own ssh call, healed first.

    For a step that stages coordinator-built inputs: the sync must land before
    the staging and the recipe after it, so it cannot share the recipe's
    command. It still runs `clean -qfdx`, so it needs the heal in front of it
    exactly as `run_argv` puts one in front of every step.
    """
    cmd = prepare_command(cp, target, slot, ref)
    heal = heal_command(cp, slot_root(cp, target, slot))
    return ssh_argv(cp, target, f"{heal}; {cmd}" if heal else cmd)


def target_prepare(cp: configparser.ConfigParser, target: Target) -> str:
    """`[docker] prepare` for a container target, with `{alias}` and `{image}`
    filled in, each shell-quoted: the command that makes the target usable.
    "" for a bare host, and when build.ini sets none.

    build-unit gives the command no meaning. It runs once per build per target,
    on this machine, before the first step that runs there (`effects._remote`).
    A placeholder other than the two is refused here, so a typo is the build's
    error before anything runs rather than a preparation that does the wrong
    thing on a host."""
    template = cp.get("docker", "prepare", fallback="").strip()
    if not template or not target.containerized:
        return ""
    try:
        return template.format(alias=shlex.quote(target.alias),
                               image=shlex.quote(target.image))
    except (KeyError, IndexError, ValueError) as e:
        raise ValueError(f"build.ini [docker] prepare = {template!r}: the only "
                         f"placeholders are {{alias}} and {{image}} ({e!r})") from None


# `[docker] run-as`: who a step's container runs as. Absent: root.
RUN_AS_SSH_USER = "ssh-user"
# Where a container running as the ssh user keeps $HOME: under the slot's own
# state directory, so it is the run's and goes with the next sync's clean. With
# no passwd entry for the uid inside the image, $HOME would otherwise be `/`.
CONTAINER_HOME = "/ds/.build/home"


def run_as(cp: configparser.ConfigParser) -> str:
    """`[docker] run-as`, checked: "" (root) or `ssh-user`. Anything else is
    refused rather than guessed at — a typo here would otherwise mean root."""
    value = cp.get("docker", "run-as", fallback="").strip()
    if value not in ("", RUN_AS_SSH_USER):
        raise ValueError(f"build.ini [docker] run-as = {value!r}: the only value "
                         f"is {RUN_AS_SSH_USER!r} (absent: root)")
    return value


def with_ownership_guard(command: str, root: str) -> str:
    """Run `command`, then fail if anything under `root` is owned by someone
    other than the user running this — and say what.

    The step's own exit code is kept: a step that failed still fails with its
    code, and the guard adds its finding; a step that passed and left a foreign
    file fails with 1. `-xdev` keeps the scan on the checkout's filesystem.
    """
    q = shlex.quote(root)
    return (f"{command}; rc=$?; "
            f"bad=$(find {q} -xdev ! -user \"$(id -u)\" -print 2>/dev/null | head -n 20); "
            f"if [ -n \"$bad\" ]; then "
            f"echo \"build-unit: after this step these are not owned by $(id -un):\" >&2; "
            f"echo \"$bad\" >&2; "
            f"if [ $rc -eq 0 ]; then rc=1; fi; "
            f"fi; exit $rc")


def heal_command(cp: configparser.ConfigParser, root: str) -> str:
    """`[repo] heal` with {root} filled in — "" when the fleet configures none.

    Optional. A deployment whose steps never run as root, or that
    grants no passwordless sudo, wants nothing here and gets no heal.
    """
    return cp.get("repo", "heal", fallback="").format(root=root)


def with_env(command: str, env: dict[str, str] | None) -> str:
    """Prefix a remote command with its declared `Env`.

    `Env` is in the step key, so a remote step that did not get it would have
    a record and a key asserting an environment the process never had.

    `env(1)` rather than ssh's SendEnv or docker's `-e`: it is POSIX, so the same
    string works on Linux, the BSDs and macOS, through a bare-host shell and
    inside `sh -c` in a container alike. SendEnv additionally needs the server's
    AcceptEnv to list the name, which is sshd config on someone else's machine.

    Sorted so the command is stable — it is materialized into the record, and
    an unordered dict would make two identical runs differ there.
    """
    if not env:
        return command
    pairs = " ".join(f"{k}={shlex.quote(v)}" for k, v in sorted(env.items()))
    return f"env {pairs} {command}"


def output_dirs_prefix(dirs) -> str:
    """`mkdir -p -- <dirs> && `, or "" when there are none.

    The remote counterpart of the local path's `mkdir` (effects.exec_run): a recipe
    writes where it is told and does not create directories, so `cc -o
    out/a.o` fails on a host whose slot has no `out/`. The local path makes
    each Output's parent; without this a placed step would need a wrapper that
    does nothing but this.

    Sorted, so the command — materialized into the record — is stable.
    A parent that is a glob is left to the recipe: nothing names it yet."""
    want = sorted({d for d in dirs if d not in ("", ".") and not is_glob(d)})
    if not want:
        return ""
    return "mkdir -p -- " + " ".join(shlex.quote(d) for d in want) + " && "


def run_argv(cp: configparser.ConfigParser, target: Target, command: str,
             *, ref: str, sync: bool = True, handle: str | None = None,
             env: dict[str, str] | None = None, slot: int = 1,
             out_dirs=(), cwd: str = "",
             roots: dict[str, str] | None = None) -> list[str]:
    """The remote invocation: optionally sync the checkout, then run.

    `sync=False` for every step after the first in a slot: `[repo] sync` ends
    in `reset --hard` + `clean -qfdx`, and a slot's tree is shared by every
    step that runs in it, so a sync per step would delete what the last one
    produced.

    Making the tree be the ref under test is a property of the build, not of
    each step, so it happens once. The first step in a slot shares its
    connection with the sync; later ones have nothing to sync.

    `cwd` is the step's `Workdir`, root-relative ("" = the root), and the recipe
    runs THERE, as the local path runs it in `base / workdir`. `exec_run`
    materializes the argv relative to it, so a placed step run at the root
    would get paths written for a directory it was not in. Everything
    else stays at the root: the outputs' directories are root-relative
    pathnames, and the pgid is recorded where `_reap_bare` reads it.

    `roots`: each named root the step reads, by name, and its tree on
    this host (`root_tree`). `{root:NAME}` becomes that tree on a bare host, and
    `/ds-NAME` in a container, which mounts the tree there READ-ONLY: a step
    that writes into a root fails, because the root is the tooling the build is
    read from, never what it builds.
    """
    from . import named_roots                 # named_roots imports this module
    roots = dict(roots or {})
    mounts = []
    if target.containerized:
        mounts = [(roots[n], named_roots.container_path(n)) for n in sorted(roots)]
        command = named_roots.substitute(
            command, {n: named_roots.container_path(n) for n in roots})
    else:
        command = named_roots.substitute(command, roots)
    # The SLOT's tree, not the host checkout. `sync` also clones a slot that
    # does not exist yet, so the first step in a fresh slot creates it.
    root = slot_root(cp, target, slot)
    command = with_env(command, env)
    sync_cmd = prepare_command(cp, target, slot, ref) if sync else ""
    # The outputs' directories, made where the recipe runs and as whoever runs
    # it: after the `cd` and before the pgid record and its `exec` on a bare
    # host, inside the container (as `run-as`'s user) for a container step.
    dirs = output_dirs_prefix(out_dirs)
    body = f"cd {shlex.quote(root)} && {dirs}{_recorded(command, handle, cwd)}"
    inner = f"{sync_cmd} && {body}" if sync_cmd else body
    if target.containerized:
        inner = _docker_wrap(cp, target, root, f"{dirs}{_in_dir(cwd, command)}",
                             sync_cmd, handle, mounts=mounts)
    # The heal goes in front of EVERY step, sync or not. It is idempotent and
    # destroys nothing, so frequency costs only a chown; the sync is
    # destructive, so it runs once. Kept apart for that reason: a heal that ran
    # only with the sync would let a container step write a root-owned builds/
    # that the next BARE step in that slot could not create a temp dir in.
    heal = heal_command(cp, root)
    return ssh_argv(cp, target, f"{heal}; {inner}" if heal else inner)


def _docker_wrap(cp: configparser.ConfigParser, target: Target, root: str,
                 command: str, sync: str, handle: str | None = None,
                 mounts=()) -> str:
    """Sync on the HOST, run the recipe in the container.

    The checkout is bind-mounted, so the sync must happen outside: a container
    started `--rm` has no git identity, no ssh key for the fetch, and nothing to
    leave behind.

    ## PYTHONDONTWRITEBYTECODE

    A container running as root in a tree owned by the ssh user makes every
    file it creates root-owned, and CPython writes `__pycache__/*.pyc` beside
    every module it imports. `[repo] sync`'s `clean -qfdx` cannot remove a file
    the ssh user does not own, so a later bare-host step's sync in that slot
    would fail. A `--rm` container never reuses the bytecode it writes, so
    none is written. Root-owned outputs a recipe writes are `[docker] run-as`'s.
    """
    docker = _get(cp, "tools", "docker")
    opts = cp.get("docker", "run-opts", fallback="--rm").split()
    # `--name` is what makes a timed-out step REACHABLE. Without it the
    # container is anonymous, so when the ssh client dies there is nothing on the
    # coordinator that can name the thing still running. This is a foreground
    # `docker run` inside the ssh command, NOT `run -d` + `exec`, so a dead client
    # orphans it exactly as it orphans a bare-host recipe — it only looks like the
    # self-limiting case.
    # PYTHONUNBUFFERED: block-buffered stdout drops its last partial block when
    # a process dies abruptly (an OOM kill, SIGSEGV, a timeout that reaps the
    # container). Set in the environment, not as `-u`, so it reaches child
    # processes: compilers, pytest, a nested harness.
    # Every container a build starts is named for its step (`step_handle`).
    # One with no name gets a generated one from docker, which says nothing
    # about what it is for, so a caller that has no handle is refused here
    # rather than given an anonymous container.
    if not handle:
        raise ValueError(f"a container step on {target.alias} needs a handle: "
                         f"build-unit starts no unnamed container")
    named = ["--name", shlex.quote(handle)]
    # `[docker] run-as = ssh-user`: the container runs as
    # the user who owns the checkout, so it writes nothing that user cannot
    # clean, and the guard below proves it after every step. The uid is read on
    # the host by the remote shell — it differs between hosts.
    as_user = run_as(cp) == RUN_AS_SSH_USER
    user = (['--user', '"$(id -u):$(id -g)"', "-e", f"HOME={CONTAINER_HOME}"]
            if as_user else [])
    if as_user:
        # A tool that writes under $HOME expects it to exist.
        command = f'mkdir -p "$HOME" && {command}'
    # Named roots, each READ-ONLY at /ds-NAME: writing into one fails.
    ro = [a for tree, at in mounts for a in ("-v", shlex.quote(f"{tree}:{at}:ro"))]
    run = " ".join([shlex.quote(docker), "run", *opts, *named, *user,
                    "-e", "PYTHONDONTWRITEBYTECODE=1",
                    "-e", "PYTHONUNBUFFERED=1",
                    "-v", shlex.quote(f"{root}:/ds"), *ro, "-w", "/ds",
                    shlex.quote(target.image), "sh", "-c",
                    shlex.quote(command)])
    if as_user:
        run = with_ownership_guard(run, root)
    # `sync` is empty for every step after the first in this slot.
    return f"{sync} && {run}" if sync else run


def is_glob(pathname: str) -> bool:
    """Whether a declared Output pathname is a PATTERN rather than a name."""
    return any(c in pathname for c in "*?[")


def resolve_output(cp: configparser.ConfigParser, target: Target,
                   pathname: str, *, timeout: float | None = None,
                   slot: int = 1) -> list[str]:
    """The real root-relative name(s) a declared Output pathname stands for.

    A wheel step cannot name its own product: the ABI and platform tags are the
    build's to choose, so it declares `dist/pyds-{v}-*macosx*.whl`. Copied to a
    local path built from that literal pathname, the file would arrive named
    with the asterisk, and a wheel's filename is its metadata. So the pattern
    is resolved on the host that produced the file, and each match is fetched
    under its real name.

    Exactly one match is required: the graph declared one Output, and two
    matches (two ABI tags for one version, a stale wheel beside a fresh one)
    would make the result depend on readdir order. Zero is left to the
    caller's output contract (`_finish`).
    """
    if not is_glob(pathname):
        return [pathname]
    root = slot_root(cp, target, slot)
    # Unquoted: the remote shell expands it. -d so a match
    # that is a directory lists as itself instead of its contents.
    # Bounded like the recipe itself: this is an ssh to the same host, inside
    # the same step, and the drain loop waits on it. Bounding only the recipe
    # would leave the identical hang one call further down.
    got = subprocess.run(ssh_argv(cp, target, f"ls -1d {root}/{pathname}"),
                         capture_output=True, text=True, timeout=timeout)
    names = [ln.strip() for ln in got.stdout.splitlines() if ln.strip()]
    prefix = root.rstrip("/") + "/"
    rel = [n[len(prefix):] if n.startswith(prefix) else n for n in names]
    if len(rel) > 1:
        raise ConfigError(
            f"{pathname!r} matched {len(rel)} files on {target.alias} "
            f"({', '.join(sorted(rel))}). A declared Output names one product; "
            f"tighten the pattern.")
    return rel


def fetch_argv(cp: configparser.ConfigParser, target: Target, pathname: str,
               local: Path, *, slot: int = 1) -> list[str]:
    """Copy one declared Output back, so it can be hashed here.

    Per-output rather than a directory sweep: the graph declared exactly what
    the step produces, and copying anything else back would let an undeclared
    file become a Product — which is the failure `exec.run`'s output contract
    exists to prevent, arriving by a different route.

    This is the COLLECT half of the seam described on `stage_argvs`.
    """
    root = slot_root(cp, target, slot)
    _mastered.add(target.alias)
    return [_get(cp, "tools", "scp"), "-q", *mux_opts(),
            f"{target.alias}:{root}/{pathname}", str(local)]


def stage_argvs(cp: configparser.ConfigParser, target: Target, local: Path,
                pathname: str, *, slot: int = 1) -> list[list[str]]:
    """Put one coordinator-produced input on `target`, at the pathname the graph
    names it by. The commands to run, in order.

    ## What this is for

    A remote step's inputs arrive by `[repo] sync` and nothing else, so without
    this a product BUILT on the coordinator would be unreachable from a step on
    another host.

    ## A filesystem store

    The bytes land at the repo-relative pathname the coordinator holds them
    at, which is where a consumer looks for them: outputs persist at their
    pathnames.

    ## The seam

    `stage_argvs` and `fetch_argv` are the only two places bytes move between
    hosts, so a caller says "put this input there" / "bring that output back"
    rather than composing scp itself.

    ## mkdir first

    `scp` does not create the destination's parent, and a graph may name
    `builds/x/y.tar.gz` on a host whose checkout has no `builds/x`.
    """
    root = slot_root(cp, target, slot)
    parent = posixpath.dirname(f"{root}/{pathname}")
    _mastered.add(target.alias)
    return [
        ssh_argv(cp, target, f"mkdir -p {shlex.quote(parent)}"),
        [_get(cp, "tools", "scp"), "-q", *mux_opts(), str(local),
         f"{target.alias}:{root}/{pathname}"],
    ]


# Every function above returns an argv and is unit-tested as such, which shows
# the argv is the one intended, not that it works: that is shown against real
# hosts.


# ── reaping a timed-out step ─────────────────────────────────────────────────

# Docker's rule for a container name, verbatim from the daemon's own refusal:
#   only [a-zA-Z0-9][a-zA-Z0-9_.-] are allowed
# Everything outside the tail set becomes `_`, by the rule rather than by a
# list of characters.
_HANDLE_ILLEGAL = re.compile(r"[^A-Za-z0-9_.-]")


def step_handle(step: str, key: str, slot: int | None = None) -> str:
    """The name a step's container is given, so a timeout can address it.

    `build-`, then the step id and its key: a step id alone is not unique
    across concurrent builds on one host, and each would reap the other's
    container. The literal prefix also satisfies docker's first-character
    rule, which is stricter than the rest of the name.

    Every character docker refuses is replaced: a step id may hold a space
    (`render docs/references/author`), and docker refuses such a name with
    exit 125 before the step runs.

    The run id is in it when the build names one: two runs whose step has the
    same inputs have the same key, and each runs it in its own tree
    (`run_root`). A build that names no run works in the host's shared slots.

    The slot is in it when the caller knows it, `-s<n>`, so a reap names the
    slot it is clearing, and a handle left on a host says which slot's tree it
    held.
    """
    rid = run_id()
    return _HANDLE_ILLEGAL.sub("_", f"build-{step}-{key[:12]}"
                               + (f"-{rid}" if rid else "")
                               + (f"-s{slot}" if slot is not None else ""))


def reap(cp: configparser.ConfigParser, target: Target, handle: str,
         *, timeout: float | None = 60.0, slot: int = 1) -> tuple[bool, str]:
    """Kill a timed-out step's container and check. Returns (gone, detail).

    Over a fresh connection: the one that timed out is dead.

    `docker rm -f` rather than a signal: the daemon tears down the whole
    process tree, a compiler a `make` spawned included, where a signal to the
    ssh client reaches nothing. Then `docker ps -q` says whether it worked.

    Never raises: it runs on a path that is already failing, and the step's
    timeout stays the reason. The caller reports what came back.
    """
    if not target.containerized:
        return _reap_bare(cp, target, handle, timeout, slot)
    docker = cp.get("tools", "docker", fallback="docker")
    q = f"{shlex.quote(docker)} ps -q -f name={shlex.quote(handle)}"
    try:
        subprocess.run(ssh_argv(cp, target, f"{shlex.quote(docker)} rm -f "
                                            f"{shlex.quote(handle)}"),
                       capture_output=True, text=True, timeout=timeout)
        still = subprocess.run(ssh_argv(cp, target, q), capture_output=True,
                               text=True, timeout=timeout)
    except (subprocess.TimeoutExpired, OSError) as exc:
        return (False, f"could not reach {target.alias} to reap {handle}: {exc}")
    if still.stdout.strip():
        return (False, f"{handle} is STILL RUNNING on {target.alias}")
    return (True, f"{handle} reaped on {target.alias}")


PGID_DIR = ".build/run"


def _in_dir(cwd: str, command: str) -> str:
    """`cd <cwd> && <command>`, or the command alone at the root."""
    return f"cd {shlex.quote(cwd)} && {command}" if cwd else command


def _recorded(command: str, handle: str | None, cwd: str = "") -> str:
    """A bare-host recipe, with its process group written down first.

    `$$` is the pid of the shell sshd started for this command, and sshd starts
    it as a session leader, so on Linux, the BSDs and macOS that pid is the
    process group id. Recording it and then `exec`ing the recipe keeps the id
    valid: exec replaces the shell rather than forking under it.

    That makes `kill -TERM -<pgid>` possible: the negative pgid reaches the
    compilers a `make` spawned, not only the process ssh started.

    `mkdir -p` and `|| true`, so this is never the reason a step fails: a host
    where the recording does not work cannot be reaped, and the reap says so
    when it finds no pgid.

    The record is made before the `cd` into the step's `cwd`, so it lands
    where `_reap_bare` reads it; the shell then moves and execs.
    """
    if handle is None:
        return _in_dir(cwd, command)
    f = shlex.quote(f"{PGID_DIR}/{handle}.pgid")
    return (f"{{ mkdir -p {shlex.quote(PGID_DIR)} && echo $$ > {f}; }} || true; "
            f"{_in_dir(cwd, 'exec ' + command)}")


def _reap_bare(cp: configparser.ConfigParser, target: Target, handle: str,
               timeout: float | None, slot: int = 1) -> tuple[bool, str]:
    """Kill a bare-host step's process GROUP, then check it is gone.

    The pgid file is read FROM THE SLOT'S TREE: `_recorded` writes it relative
    to the directory `run_argv` cd'd into, not the ssh login directory.
    """
    f = f"{shlex.quote(slot_root(cp, target, slot))}/{PGID_DIR}/{shlex.quote(handle)}.pgid"
    # One connection: read the pgid, TERM the group, give it a moment, KILL,
    # then report whether anything still answers signal 0.
    script = (f'p=$(cat {f} 2>/dev/null) || exit 97; '
              f'[ -n "$p" ] || exit 97; '
              f'kill -TERM -"$p" 2>/dev/null; sleep 2; '
              f'kill -KILL -"$p" 2>/dev/null; sleep 1; '
              f'if kill -0 -"$p" 2>/dev/null; then echo ALIVE; else echo GONE; fi')
    try:
        out = subprocess.run(ssh_argv(cp, target, script), capture_output=True,
                             text=True, timeout=timeout)
    except (subprocess.TimeoutExpired, OSError) as exc:
        return (False, f"could not reach {target.alias} to reap {handle}: {exc}")
    if out.returncode == 97:
        return (False, f"no pgid recorded for {handle} on {target.alias} — the "
                       f"step may never have started, or the recording failed")
    if "GONE" in out.stdout:
        return (True, f"process group for {handle} killed on {target.alias}")
    return (False, f"process group for {handle} is STILL ALIVE on {target.alias}")
