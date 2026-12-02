# SPDX-FileCopyrightText: 2026 Dan Finster and the Desert Sage Contributors
# SPDX-License-Identifier: BSD-4-Clause OR AGPL-3.0-or-later
"""Transport command construction.

Every function under test returns an argv, so all of it is checkable without a
fleet, a network or a key. What is NOT checkable here is that these commands do
the right thing when actually run — that is shown only against real hosts,
reading the answer rather than the exit code.

## Read the tail, never a fixed index

Indexing the argv positionally (`argv[2]` for the host, `argv[3]` for the
command) would pin the argv's length; the multiplex options sit between them.
`alias(argv)` and `command(argv)` read from the end, so adding or removing an
`-o` cannot break a test about what command runs on which host, and
`assert_multiplexed` pins the options.
"""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from build_unit import effects, remote                            # noqa: E402


def alias(argv: list[str]) -> str:
    """The target an ssh/scp argv addresses — always second from the end."""
    return argv[-2]


def command(argv: list[str]) -> str:
    """The remote command an ssh argv runs — always last."""
    return argv[-1]


def assert_multiplexed(argv: list[str]) -> None:
    """Every connection this harness opens rides the multiplex.

    A required property, not an optimization. `%C` is checked by name: the
    spelled-out path overruns the ~108-byte unix socket limit on a deep root,
    and ssh then refuses to connect.
    """
    opts = [argv[i + 1] for i, a in enumerate(argv) if a == "-o"]
    assert "ControlMaster=auto" in opts, argv
    assert any(o.startswith("ControlPath=") and o.endswith("/%C") for o in opts), argv
    assert any(o.startswith("ControlPersist=") for o in opts), argv
    assert "BatchMode=yes" in opts, argv


INI = """
[tools]
ssh = /usr/bin/ssh
scp = /usr/bin/scp
docker = /usr/bin/docker

[docker]
run-opts = --rm

[repo]
sync = git -C {root} fetch --quiet origin {ref} && git -C {root} reset --quiet --hard {ref}

[hosts]
host-arm64-linux = /ds-build/ds
host-arm64-darwin = /Volumes/build/ds-build

[caps]
host-arm64-linux = arm64 linux
"""


@pytest.fixture
def cp(tmp_path, monkeypatch):
    (tmp_path / "build.ini").write_text(INI)
    monkeypatch.delenv(remote.INI_NAME.upper(), raising=False)
    monkeypatch.setenv("BUILD_INI", str(tmp_path / "build.ini"))
    return remote.load(tmp_path)


def test_a_bare_target_and_an_image_target_are_different_things():
    """`localhost` and `localhost|ds-build:latest` are the same machine and not
    the same environment."""
    assert remote.parse_target("host-arm64-darwin") == remote.Target("host-arm64-darwin", "")
    qualified = remote.parse_target("host-arm64-linux|ds-build:latest")
    assert qualified.containerized and qualified.image == "ds-build:latest"


def test_sync_fills_in_the_deployments_own_template(cp):
    """The sync command belongs to the fleet, not to the harness — it is in
    build.ini so a deployment can change how it syncs without a harness release."""
    got = remote.sync_command(cp, "/srv/ds", "abc123")
    assert got == ("git -C /srv/ds fetch --quiet origin abc123 && "
                   "git -C /srv/ds reset --quiet --hard abc123")


def test_sync_and_recipe_share_one_connection(cp):
    """Two ssh calls leave a window for another build's sync to land between
    them — the shared-working-tree hazard, over the network."""
    argv = remote.run_argv(cp, remote.Target("host-arm64-darwin"), "make all", ref="deadbeef")
    assert argv[0] == "/usr/bin/ssh" and argv[1] == "-n"
    assert alias(argv) == "host-arm64-darwin"
    assert command(argv).startswith("test -d /Volumes/build/ds-build.slots/1/.git || ")
    assert "git -C /Volumes/build/ds-build.slots/1 fetch" in command(argv)
    assert command(argv).endswith("&& cd /Volumes/build/ds-build.slots/1 && make all")
    assert_multiplexed(argv)


def test_a_later_step_on_the_same_host_does_not_resync(cp):
    """`[repo] sync` ends in `reset --hard` + `clean -qfdx`, and a slot's
    tree is shared by every step that runs in it, so a sync per step would
    delete what the previous step produced: an archive a later step links, a
    version stamp.
    """
    argv = remote.run_argv(cp, remote.Target("host-arm64-darwin"), "make all",
                           ref="deadbeef", sync=False)
    assert command(argv) == "cd /Volumes/build/ds-build.slots/1 && make all", (
        "a step after the first on a host must run against the checkout as the "
        "previous step left it, with no sync in front of it")
    assert "git" not in command(argv), "no git command may run before a later step"


def test_one_lock_per_host_alias():
    """Two steps on one host must contend on ONE lock; steps on
    different hosts must not contend at all.

    A second lock for the same alias would let both threads acquire and both
    hold the host, and the sync would race the step it excludes.
    """
    a1 = effects._host_lock("host-arm64-darwin")
    a2 = effects._host_lock("host-arm64-darwin")
    b = effects._host_lock("host-arm64-linux")
    assert a1 is a2, "two calls for one alias returned different locks"
    assert a1 is not b, "two aliases share a lock — unrelated hosts would serialise"


def test_the_host_lock_is_taken_before_the_first_check():
    """The host lock is taken before the check-and-mark.

    Deciding `first` and then reaching for the lock would leave a window: a
    later step sees a free lock because the syncing step has not claimed it
    yet, and starts into a tree `reset --hard` + `clean -qfdx` is about to wipe.

    Asserted on the source, since the runtime path needs --jobs > 1 and a live
    fleet. It shows the order, not that the lock is effective.
    """
    src = (Path(effects.__file__)).read_text(encoding="utf-8")
    # `host_turn`: the same lock, held for the whole step.
    acquire = src.find("with host_turn(")
    check = src.find("not in session.synced")
    assert acquire >= 0, "the per-host lock acquire is gone"
    assert check >= 0, "the synced check-and-mark is gone"
    assert acquire < check, (
        "the host lock is acquired AFTER the first-step check. A later step can "
        "then test a free lock before the syncing step claims it, which is the "
        "race the lock exists to close"
    )


def test_a_later_container_step_does_not_resync_either(cp):
    """The container path composes the sync separately, so it needs its own
    assertion."""
    argv = remote.run_argv(cp, remote.parse_target("host-arm64-linux|ds-build:latest"),
                           "python3 -m build wheel", ref="cafe", sync=False, handle="build-test")
    inner = command(argv)
    assert inner.startswith("/usr/bin/docker run --rm"), (
        f"a later container step must start with docker run, got: {inner[:60]}")
    assert "git" not in inner
    assert "sh -c 'python3 -m build wheel'" in inner


def test_the_first_step_still_syncs(cp):
    """The control. If `sync=True` stopped emitting the sync, the two tests
    above would pass while nothing ever synced."""
    for target in (remote.Target("host-arm64-darwin"),
                   remote.parse_target("host-arm64-linux|ds-build:latest")):
        inner = command(remote.run_argv(cp, target, "make all", ref="deadbeef", handle="build-test"))
        assert inner.startswith("test -d ") and "git -C " in inner, (
            f"the first step on {target.alias} must sync, got: {inner[:60]}")


HEAL_INI = INI.replace(
    "[repo]\n", '[repo]\nheal = sudo -n chown -R "$(id -un)" {root} || true\n')


@pytest.fixture
def healing_cp(tmp_path, monkeypatch):
    """A fleet that configures `[repo] heal`. Separate from `cp` so the other
    tests keep asserting the no-heal shape, which is what a deployment without
    the key still gets."""
    (tmp_path / "build.ini").write_text(HEAL_INI)
    monkeypatch.setenv("BUILD_INI", str(tmp_path / "build.ini"))
    return remote.load(tmp_path)


def test_the_heal_runs_before_every_step_including_ones_that_do_not_sync(healing_cp):
    """The heal and the once-per-slot sync, together.

    A container step runs as root and leaves root-owned outputs; a later BARE
    step in that slot then cannot write beside them. The chown fixes that and is
    idempotent, so it can run every time — while the sync resets and cleans, so
    it must not. As ONE command, the chown would become once-per-slot with the
    sync, and a later step could not mkdir a temp dir inside a root-owned
    builds/.
    """
    for sync in (True, False):
        inner = command(remote.run_argv(healing_cp, remote.Target("host-arm64-darwin"), "make all",
                                ref="deadbeef", sync=sync))
        assert inner.startswith("sudo -n chown -R"), (
            f"sync={sync}: the heal must precede the step, got: {inner[:50]}")
    # And on the container path, which composes its command separately.
    inner = command(remote.run_argv(healing_cp,
                            remote.parse_target("host-arm64-linux|ds-build:latest"),
                            "pip wheel .", ref="cafe", sync=False, handle="build-test"))
    assert inner.startswith("sudo -n chown -R")
    assert "/usr/bin/docker run --rm" in inner


def test_a_fleet_without_a_heal_key_gets_exactly_what_it_had(cp):
    """The control, and the compatibility promise. `[repo] heal` is optional;
    a deployment that sets none must see no stray `;` and no shell noise."""
    inner = command(remote.run_argv(cp, remote.Target("host-arm64-darwin"), "make all",
                            ref="deadbeef", sync=False))
    assert inner == "cd /Volumes/build/ds-build.slots/1 && make all"
    assert remote.heal_command(cp, "/srv/ds") == ""


def test_a_remote_step_carries_its_declared_env(cp):
    """A remote step's declared `Env` reaches the process. `Env` rides in the
    step key, so an environment applied on the local path only would have the
    record assert an environment the process never had.
    """
    inner = command(remote.run_argv(cp, remote.Target("host-arm64-darwin"), "make all",
                            ref="deadbeef", sync=False,
                            env={"SOURCE_DATE_EPOCH": "1785758121"}))
    assert "env SOURCE_DATE_EPOCH=1785758121 make all" in inner, (
        f"the declared Env is missing from the remote command: {inner}")


def test_the_container_path_carries_env_too(cp):
    """The container path wraps the command in `sh -c`, so the prefix has to be
    inside it rather than outside."""
    inner = command(remote.run_argv(cp, remote.parse_target("host-arm64-linux|ds-build:latest"),
                            "pip wheel .", ref="cafe", sync=False,
                            env={"SOURCE_DATE_EPOCH": "1785758121"}, handle="build-test"))
    assert "sh -c 'env SOURCE_DATE_EPOCH=1785758121 pip wheel .'" in inner, (
        f"env must be inside the container's sh -c, got: {inner}")


def test_env_pairs_are_sorted_and_quoted(cp):
    """Sorted because the command is materialized into the record and an
    unordered dict would make two identical runs differ there. Quoted because a
    value can contain anything — a CFLAGS line with spaces is the obvious case."""
    inner = command(remote.run_argv(cp, remote.Target("host-arm64-darwin"), "true", ref="r",
                            sync=False, env={"B": "2", "A": "a b", "C": "3"}))
    assert "env A='a b' B=2 C=3 true" in inner, inner


def test_no_declared_env_means_no_prefix(cp):
    """The control: a step with no Env facts gets no `env` prefix."""
    for empty in (None, {}):
        inner = command(remote.run_argv(cp, remote.Target("host-arm64-darwin"), "make all",
                                ref="deadbeef", sync=False, env=empty))
        assert inner == "cd /Volumes/build/ds-build.slots/1 && make all"


def test_a_bare_placed_step_makes_its_outputs_directories_first(cp):
    """A placed step makes each Output's parent before the recipe, as the
    local path does. After the `cd`, before the pgid record and its `exec`:
    an `exec mkdir` would end the recipe."""
    inner = command(remote.run_argv(cp, remote.Target("host-arm64-darwin"), "make all",
                                    ref="r", sync=False, handle="h",
                                    out_dirs=[".build/b", ".build/a", ".build/a"]))
    assert inner.startswith("cd /Volumes/build/ds-build.slots/1 && "
                            "mkdir -p -- .build/a .build/b && "), inner
    assert inner.endswith("exec make all"), inner


def test_a_container_step_makes_its_outputs_directories_inside_the_container(cp):
    """Inside `sh -c`, as the recipe's own user, so `run-as = ssh-user` owns
    them like everything else the step writes."""
    inner = command(remote.run_argv(cp, remote.parse_target("host-arm64-linux|ds-build:latest"),
                                    "emcc -o out/x.o x.c", ref="r", sync=False,
                                    out_dirs=["out"], handle="build-test"))
    assert "sh -c 'mkdir -p -- out && emcc -o out/x.o x.c'" in inner, inner


def test_the_remote_dispatch_hands_run_argv_its_outputs_directories():
    """The other half: `run_argv` can make the directories only if the step's
    dispatch names them. Read from the call, because the dispatch is reached
    only through a live ssh target."""
    import ast
    import inspect
    from build_unit import effects
    tree = ast.parse(inspect.getsource(effects))
    calls = [n for n in ast.walk(tree) if isinstance(n, ast.Call)
             and ast.unparse(n.func) == "remote.run_argv"]
    assert calls, "effects.py no longer calls remote.run_argv"
    for call in calls:
        kw = {k.arg: ast.unparse(k.value) for k in call.keywords}
        assert "out_dirs" in kw and "outputs" in kw["out_dirs"], (
            f"remote.run_argv is called without the step's outputs: {ast.unparse(call)}")


def test_a_bare_placed_step_runs_in_its_cwd(cp):
    """The recipe runs in the step's `cwd`, as the local path runs it in
    `base / workdir`. The outputs' directories are root-relative and the pgid is
    read from the root, so both happen before the `cd`, and the shell then
    moves and execs."""
    inner = command(remote.run_argv(cp, remote.Target("host-arm64-darwin"), "mmc --make dsc_cli",
                                    ref="r", sync=False, handle="h",
                                    out_dirs=[".build/w/mdsc"], cwd=".build/w/mdsc"))
    root = "cd /Volumes/build/ds-build.slots/1 && mkdir -p -- .build/w/mdsc && "
    assert inner.startswith(root), inner
    record = inner.index("echo $$ > .build/run/h.pgid")
    assert inner.endswith("cd .build/w/mdsc && exec mmc --make dsc_cli"), inner
    assert record < inner.index("cd .build/w/mdsc && exec"), inner


def test_a_bare_placed_step_without_a_handle_runs_in_its_cwd(cp):
    inner = command(remote.run_argv(cp, remote.Target("host-arm64-darwin"), "make all",
                                    ref="r", sync=False, cwd="sub dir"))
    assert inner == "cd /Volumes/build/ds-build.slots/1 && cd 'sub dir' && make all", inner


def test_a_container_step_runs_in_its_cwd_inside_the_container(cp):
    """Inside `sh -c`, after the outputs' directories, which are made from
    `/ds`, the slot's root."""
    inner = command(remote.run_argv(cp, remote.parse_target("host-arm64-linux|ds-build:latest"),
                                    "mmc --make dsc_cli", ref="r", sync=False,
                                    out_dirs=[".build/w/mdsc"], cwd=".build/w/mdsc", handle="build-test"))
    assert ("sh -c 'mkdir -p -- .build/w/mdsc && cd .build/w/mdsc && "
            "mmc --make dsc_cli'") in inner, inner
    assert "-w /ds " in inner, inner


def test_a_step_at_the_root_gets_exactly_the_command_it_had(cp):
    """No `cwd`, no `cd` beyond the root's."""
    for target in (remote.Target("host-arm64-darwin"),
                   remote.parse_target("host-arm64-linux|ds-build:latest")):
        with_cwd = command(remote.run_argv(cp, target, "make all", ref="r",
                                           sync=False, handle="h", cwd=""))
        without = command(remote.run_argv(cp, target, "make all", ref="r",
                                          sync=False, handle="h"))
        assert with_cwd == without


def test_the_remote_dispatch_hands_run_argv_its_cwd():
    """The other half of a placed step's `cwd`: `run_argv` runs the recipe in its `cwd` only if
    the step's dispatch names it, and names it as the local path does."""
    import ast
    import inspect
    from build_unit import effects
    tree = ast.parse(inspect.getsource(effects))
    calls = [n for n in ast.walk(tree) if isinstance(n, ast.Call)
             and ast.unparse(n.func) == "remote.run_argv"]
    assert calls, "effects.py no longer calls remote.run_argv"
    src = inspect.getsource(effects._remote)
    assert "wd = workdir(session.tape, step)" in src, "_remote no longer reads Workdir"
    for call in calls:
        kw = {k.arg: ast.unparse(k.value) for k in call.keywords}
        assert kw.get("cwd") == "wd", (
            f"remote.run_argv is called without the step's cwd: {ast.unparse(call)}")


def test_outputs_at_the_root_or_behind_a_glob_make_no_directory(cp):
    """A step whose outputs sit in the slot's root gets no `mkdir`. A glob
    parent names nothing yet."""
    for dirs in ((), (".",), ("",), ("builds/*",)):
        inner = command(remote.run_argv(cp, remote.Target("host-arm64-darwin"), "make all",
                                        ref="deadbeef", sync=False, out_dirs=dirs))
        assert inner == "cd /Volumes/build/ds-build.slots/1 && make all", (dirs, inner)


def test_a_plain_output_pathname_is_not_touched(cp):
    """Output resolution's cheap half: only a PATTERN gets resolved, so the ordinary
    Output — every tarball, every stamp — costs no extra ssh."""
    assert not remote.is_glob("builds/ds-libds-0.10.0-darwin-arm64.tar.gz")
    assert remote.resolve_output(cp, remote.Target("host-arm64-darwin"),
                                 "builds/x.tar.gz") == ["builds/x.tar.gz"]


def test_a_glob_output_is_recognised_as_one():
    """The control. If `is_glob` stopped matching, resolve_output would return
    the pattern, fetch_argv would scp to it, and the file would arrive named
    with the asterisk."""
    for pattern in ("dist/pyds-0.10.0-*macosx*.whl", "dist/ds_compiler-0.10.0-*.whl",
                    "out/report-?.json", "out/[abc].txt"):
        assert remote.is_glob(pattern), f"{pattern} must be treated as a pattern"


def test_ssh_never_consumes_this_process_stdin(cp):
    """Without -n ssh drains stdin, and the next remote step reads nothing."""
    assert "-n" in remote.ssh_argv(cp, remote.Target("host-arm64-darwin"), "true")


def test_a_container_step_is_always_named_for_its_step(cp):
    """Every container a build starts carries its step's handle, and a caller
    with no handle is refused."""
    target = remote.parse_target("host-arm64-linux|ds-build:latest")
    inner = command(remote.run_argv(cp, target, "make all", ref="r",
                                    handle="build-a_o-0123456789ab"))
    assert "/usr/bin/docker run --rm --name build-a_o-0123456789ab " in inner
    for handle in (None, ""):
        with pytest.raises(ValueError, match="needs a handle"):
            remote.run_argv(cp, target, "make all", ref="r", handle=handle)


def test_a_container_step_syncs_on_the_host_not_inside(cp):
    """A --rm container has no git identity and no key for the fetch. The
    checkout is bind-mounted, so the sync belongs outside it."""
    argv = remote.run_argv(cp, remote.parse_target("host-arm64-linux|ds-build:latest"),
                           "python3 -m build wheel", ref="cafe", handle="build-test")
    inner = command(argv)
    assert inner.startswith("test -d /ds-build/ds.slots/1/.git || ")
    assert "git -C /ds-build/ds.slots/1 fetch" in inner
    assert "/usr/bin/docker run --rm" in inner
    assert "-v /ds-build/ds.slots/1:/ds -w /ds ds-build:latest" in inner
    assert "sh -c 'python3 -m build wheel'" in inner


def test_a_container_step_writes_no_bytecode_into_the_hosts_checkout(cp):
    """A container step runs with PYTHONDONTWRITEBYTECODE.

    The container runs as root in a tree owned by the ssh user, and CPython
    writes `__pycache__/*.pyc` beside every module it imports. `[repo] sync`'s
    `clean -qfdx` cannot remove a file the ssh user does not own, so a later
    bare-host step's sync in that slot would fail. A `--rm` container never
    reuses the bytecode.
    """
    argv = remote.run_argv(cp, remote.parse_target("host-arm64-linux|ds-build:latest"),
                           "python3 -m build wheel", ref="cafe", handle="build-test")
    assert "-e PYTHONDONTWRITEBYTECODE=1" in command(argv)


def test_a_placed_step_runs_unbuffered(cp):
    """A remote step's stdout is not block-buffered.

    Block-buffered stdout discards its last partial block when a process dies
    abruptly (an OOM kill, SIGSEGV, a timeout that reaps the container).

    Asserted on the constructed argv, so it pins what the step runs with. The
    environment rather than `-u`, so it reaches child processes: compilers,
    pytest, a nested harness.
    """
    argv = remote.run_argv(cp, remote.parse_target("host-arm64-linux|ds-build:latest"),
                           "python3 -m build wheel", ref="cafe", handle="build-test")
    assert "-e PYTHONUNBUFFERED=1" in command(argv)


def test_a_path_with_a_space_survives_the_remote_shell(tmp_path, monkeypatch):
    """The property the previous test cannot state on its own.

    These strings are pasted into a command line that a remote `sh` re-parses,
    so an unquoted root containing a space (`/Volumes/Macintosh HD/...`)
    becomes two arguments.
    """
    (tmp_path / "build.ini").write_text(
        INI.replace("host-arm64-darwin = /Volumes/build/ds-build",
                    "host-arm64-darwin = /Volumes/Macintosh HD/ds"))
    monkeypatch.setenv("BUILD_INI", str(tmp_path / "build.ini"))
    cp = remote.load(tmp_path)

    inner = command(remote.run_argv(cp, remote.parse_target("host-arm64-darwin|img:1"),
                            "true", ref="f00", handle="build-test"))
    assert "'/Volumes/Macintosh HD/ds.slots/1:/ds'" in inner, inner
    assert "'/Volumes/Macintosh HD/ds.slots/1'" in inner, "the clone must quote the slot path too"


def test_outputs_come_back_one_by_one(cp):
    """Per declared Output, not a directory sweep: copying back anything else
    lets an undeclared file become a Product, which is the failure exec.run's
    output contract exists to prevent."""
    argv = remote.fetch_argv(cp, remote.Target("host-arm64-darwin"),
                             "out/release.tar.gz", Path("/tmp/x.tar.gz"))
    assert argv[0] == "/usr/bin/scp"
    # scp's last two are source then destination, so `alias()` names the remote
    # side here exactly as it does for ssh.
    assert alias(argv) == "host-arm64-darwin:/Volumes/build/ds-build.slots/1/out/release.tar.gz"
    assert argv[-1] == "/tmp/x.tar.gz"
    assert_multiplexed(argv)


def test_every_remote_command_multiplexes(cp):
    """Required, not an optimization.

    One connection per host, mastered and shared; without it every step pays
    a full TCP + auth round trip. Asserted on all three call sites, which are
    three separate argv builders.
    """
    ssh = remote.ssh_argv(cp, remote.Target("host-arm64-darwin"), "true")
    fetch = remote.fetch_argv(cp, remote.Target("host-arm64-darwin"), "o.tar",
                              Path("/here/o.tar"))
    _mkdir, send = remote.stage_argvs(cp, remote.Target("host-arm64-darwin"),
                                      Path("/here/i.tar"), "i.tar")
    for name, argv in (("ssh", ssh), ("fetch", fetch), ("stage", send)):
        joined = " ".join(argv)
        assert "ControlMaster=auto" in joined, f"{name} does not multiplex"
        assert "ControlPersist=" in joined, f"{name} has no persist"
        assert "ControlPath=" in joined, f"{name} has no control path"


def test_the_control_path_uses_ssh_s_own_hash_token(cp):
    """`%C` names the control socket.

    A unix socket path is capped near 104 bytes, and spelling the path out,
    `<root>/.build/ssh/<user>@<host>:<port>`, overruns that on a deep root.
    `%C` is ssh's short hash of the connection parameters.
    """
    joined = " ".join(remote.ssh_argv(cp, remote.Target("host-arm64-darwin"), "true"))
    assert "/%C" in joined, joined
    assert "@" not in joined.split("ControlPath=")[1].split()[0], (
        "the control path spells out the connection instead of hashing it")


def test_teardown_closes_the_master_rather_than_waiting_it_out(cp):
    """`-O exit`. ControlPersist would eventually drop it, but a build that
    ends should not leave a socket alive holding an authenticated session to a
    build host for the persist window."""
    argv = remote.teardown_argv(cp, "host-arm64-darwin")
    assert "-O" in argv and "exit" in argv, argv
    assert argv[-1] == "host-arm64-darwin"


def test_an_input_is_staged_to_the_pathname_the_graph_names_it_by(cp):
    """Staging's copy half. The store IS the filesystem — outputs persist at
    their pathnames, not in a content store — so the bytes must land
    where a consumer on that host will look for them, which is the same
    repo-relative pathname the coordinator holds them at."""
    argvs = remote.stage_argvs(cp, remote.Target("host-arm64-darwin"),
                               Path("/here/out/keys.tar"), "out/keys.tar")
    assert len(argvs) == 2, argvs
    mkdir, copy = argvs
    # scp will not create the destination's parent, and a graph naming a
    # subdirectory the checkout does not have is ordinary.
    assert "mkdir -p" in " ".join(mkdir)
    assert "/Volumes/build/ds-build.slots/1/out" in " ".join(mkdir)
    assert copy[0] == "/usr/bin/scp"
    assert copy[-2] == "/here/out/keys.tar"
    assert copy[-1] == "host-arm64-darwin:/Volumes/build/ds-build.slots/1/out/keys.tar"


def test_staging_makes_the_parent_before_it_copies(cp):
    """Order, not just presence. scp into a missing directory fails with scp's
    own message, which names the path and not the reason."""
    mkdir, copy = remote.stage_argvs(cp, remote.Target("host-arm64-darwin"),
                                     Path("/here/a/b/c.bin"), "a/b/c.bin")
    assert "mkdir" in " ".join(mkdir) and "scp" not in mkdir[0]
    assert copy[0].endswith("scp")


def test_a_host_with_no_declared_root_is_an_error_not_a_guess(cp):
    """The roots differ per host, so a missing one is refused, not
    defaulted."""
    with pytest.raises(remote.ConfigError, match="no root"):
        remote.host_root(cp, remote.Target("some-new-box"))


def test_a_missing_ini_is_an_error_for_a_remote_step(tmp_path, monkeypatch):
    """Local steps do not need build.ini; a remote step cannot be placed
    without one, and says so."""
    monkeypatch.delenv("BUILD_INI", raising=False)
    # The lookup falls back to ./build.ini before <root>/build.ini, and pytest runs
    # from the repo root — which has the real fleet config. Without the chdir
    # this asserts against the deployment instead of against an empty tree.
    monkeypatch.chdir(tmp_path)
    with pytest.raises(remote.ConfigError, match="no build.ini"):
        remote.load(tmp_path)


# ── per-slot clones ─────────────────────────────────────────────────────────

def test_a_slot_lives_beside_the_checkout_not_inside_it(cp):
    """Beside the checkout, not inside it: `[repo] sync` ends in
    `clean -qfdx`, and a slot nested in the checkout would be deleted by the
    checkout's sync."""
    root = remote.slot_root(cp, remote.Target("host-arm64-darwin"), 2)
    assert root == "/Volumes/build/ds-build.slots/2"
    assert not root.startswith("/Volumes/build/ds-build/")


def test_a_slot_is_an_independent_clone_of_the_hosts_checkout(cp):
    """Independent clones. `--no-hardlinks` is what makes
    it independent — a corrupted object store in one slot is not every slot's —
    and cloning from the host's own checkout keeps it a LOCAL copy, so a slow
    board never fetches the whole repo over the network. `origin` is reset to the
    checkout's real remote so `[repo] sync` fetches from where the checkout does."""
    got = remote.clone_command(cp, remote.Target("host-arm64-darwin"), 1)
    assert got.startswith("test -d /Volumes/build/ds-build.slots/1/.git || "), got
    assert ("git clone -q --no-hardlinks /Volumes/build/ds-build "
            "/Volumes/build/ds-build.slots/1") in got
    assert "remote set-url origin" in got
    assert "git -C /Volumes/build/ds-build remote get-url origin" in got


def test_the_first_step_in_a_slot_clones_before_it_syncs(cp):
    """Order: a fresh slot has no tree to fetch into."""
    inner = command(remote.run_argv(cp, remote.Target("host-arm64-darwin"), "make all",
                                    ref="deadbeef", slot=3))
    clone = inner.find("git clone")
    fetch = inner.find("git -C /Volumes/build/ds-build.slots/3 fetch")
    assert 0 <= clone < fetch, inner
    assert inner.endswith("cd /Volumes/build/ds-build.slots/3 && make all")


def test_one_lock_per_slot():
    """A sync wipes ONE slot's tree, so it must exclude that slot's steps and no
    other slot's — two slots on one host contend on nothing."""
    a1 = effects._host_lock("host-arm64-darwin", 1)
    a2 = effects._host_lock("host-arm64-darwin", 1)
    b = effects._host_lock("host-arm64-darwin", 2)
    assert a1 is a2 and a1 is not b


def test_a_bare_reap_reads_the_pgid_from_the_slot_tree(cp, monkeypatch):
    """`_recorded` writes the pgid relative to the tree `run_argv` cd'd into; a
    reap reading it relative to the ssh login directory would never find it.
    Asserted on the command the reap sends."""
    sent = []

    class Done:
        returncode, stdout, stderr = 0, "GONE\n", ""

    def fake_run(argv, **_kw):
        sent.append(argv)
        return Done()

    monkeypatch.setattr(remote.subprocess, "run", fake_run)
    gone, _detail = remote.reap(cp, remote.Target("host-arm64-darwin"), "build-s-abc", slot=2)
    assert gone
    assert "/Volumes/build/ds-build.slots/2/.build/run/build-s-abc.pgid" in command(sent[0])


# ── per-run checkouts ─────────────────────────────────
#
# Two builds on one host would sync and clean the same `<root>.slots/1`. With
# a run id a build works in a tree of its own.

def test_a_run_id_gives_a_build_its_own_trees(cp, monkeypatch):
    monkeypatch.setenv(remote.RUN_ID_ENV, "rel-0.15.0")
    t = remote.Target("host-arm64-darwin")
    assert remote.slot_root(cp, t, 1) == "/Volumes/build/ds-build.runs/rel-0.15.0/1"
    inner = command(remote.run_argv(cp, t, "make all", ref="cafe"))
    assert "cd /Volumes/build/ds-build.runs/rel-0.15.0/1 && make all" in inner, inner
    # Still cloned from the host's own checkout: a local copy, not a fetch.
    assert "git clone -q --no-hardlinks /Volumes/build/ds-build " in inner, inner


def test_two_runs_never_share_a_tree(cp, monkeypatch):
    t = remote.Target("host-arm64-darwin")
    monkeypatch.setenv(remote.RUN_ID_ENV, "a")
    one = remote.slot_root(cp, t, 1)
    monkeypatch.setenv(remote.RUN_ID_ENV, "b")
    assert remote.slot_root(cp, t, 1) != one


def test_without_a_run_id_the_slots_are_as_before(cp, monkeypatch):
    monkeypatch.delenv(remote.RUN_ID_ENV, raising=False)
    assert remote.slot_root(cp, remote.Target("host-arm64-darwin"), 1) == \
        "/Volumes/build/ds-build.slots/1"
    assert remote.drop_run_argv(cp, remote.Target("host-arm64-darwin")) is None


@pytest.mark.parametrize("bad", ["../x", "a/b", "", " ", "x" * 65, "-rf"])
def test_a_run_id_that_is_not_a_plain_name_is_refused(cp, monkeypatch, bad):
    """It becomes a directory on someone else's machine and an `rm -rf`
    argument at the end of the run."""
    if not bad.strip():
        monkeypatch.setenv(remote.RUN_ID_ENV, bad)
        assert remote.slot_root(cp, remote.Target("host-arm64-darwin"), 1).endswith(".slots/1")
        return
    monkeypatch.setenv(remote.RUN_ID_ENV, bad)
    with pytest.raises(remote.ConfigError, match="run id"):
        remote.slot_root(cp, remote.Target("host-arm64-darwin"), 1)


def test_dropping_a_run_heals_then_removes_that_run_only(healing_cp, monkeypatch):
    monkeypatch.setenv(remote.RUN_ID_ENV, "r1")
    argv = remote.drop_run_argv(healing_cp, remote.Target("host-arm64-darwin"))
    inner = command(argv)
    assert inner.startswith("sudo -n chown -R"), inner
    assert inner.endswith("rm -rf -- /Volumes/build/ds-build.runs/r1"), inner
    assert_multiplexed(argv)


def test_a_successful_build_drops_its_run_trees_and_a_failed_one_keeps_them():
    src = Path(effects.__file__).with_name("cli.py").read_text(encoding="utf-8")
    assert "drop_run_argv(" in src
    assert "kept for inspection" in src


# ── a staged step's standalone sync heals first ─────────────────────────────

def test_a_staged_steps_standalone_prepare_heals_first(healing_cp):
    """A step that stages coordinator-built inputs syncs in its OWN ssh
    call, before staging; without a heal, that call's `clean -qfdx` would meet
    root-owned leftovers and fail."""
    argv = remote.prepare_argv(healing_cp, remote.Target("host-arm64-darwin"), 1, "cafe")
    inner = command(argv)
    assert inner.startswith("sudo -n chown -R"), inner[:60]
    assert "git -C /Volumes/build/ds-build.slots/1 fetch" in inner
    assert_multiplexed(argv)


def test_the_staged_path_uses_the_healing_prepare():
    """`_remote` uses the function above, not a bare prepare of its own."""
    src = Path(effects.__file__).read_text(encoding="utf-8")
    assert "remote.prepare_argv(" in src
    assert "remote.ssh_argv(cp, tgt, remote.prepare_command(" not in src


# ── one step at a time in a remote slot, whatever --jobs is ─────────────────

def test_a_host_takes_one_step_at_a_time():
    """Every remote step runs in its host's slot 1, so two steps there at
    once share a tree. `host_turn` is held for a step's whole run: a second
    step on the same host waits for it; a step on another host does not."""
    import threading
    import time

    inside: list[str] = []
    overlap: list[bool] = []
    gate = threading.Lock()

    def step(alias: str, name: str) -> None:
        with effects.host_turn(alias):
            with gate:
                overlap.append(any(a == alias for a, _ in
                                   [x.split(":") for x in inside]))
                inside.append(f"{alias}:{name}")
            time.sleep(0.2)
            with gate:
                inside.remove(f"{alias}:{name}")

    threads = [threading.Thread(target=step, args=("host-a", "one")),
               threading.Thread(target=step, args=("host-a", "two")),
               threading.Thread(target=step, args=("host-b", "three"))]
    started = time.monotonic()
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    took = time.monotonic() - started
    assert not any(overlap), "two steps ran on one host at once"
    # host-a's two steps take 0.4 s in a row; host-b's runs beside them.
    assert 0.35 < took < 0.6, f"hosts did not run side by side: {took:.2f}s"


def test_the_remote_path_holds_the_host_for_the_whole_step():
    """A lock released straight away by every step but a host's first would
    leave two later steps free to share slot 1."""
    src = Path(effects.__file__).read_text(encoding="utf-8")
    body = src[src.index("def _remote("):src.index("def _remote_work(") + 4000]
    assert "host_turn(" in body, "the remote path does not take the host's turn"
    assert "host_lock.release()" not in body, \
        "a step still gives the host up before its recipe has finished"


def test_a_remote_step_starts_when_it_has_its_host_and_is_queued_before():
    """`start` is said inside the host's turn; until then
    the step is `queued`, so a reader of the log can tell a step running on a
    host from one waiting for it."""
    src = Path(effects.__file__).read_text(encoding="utf-8")
    body = src[src.index("def _remote("):src.index("def _remote_work(")]
    turn = body.index("with host_turn(")
    assert "progress.started(" in body[turn:], \
        "a remote step is not reported started once it has its host"
    assert "progress.started(" not in body[:turn], \
        "a remote step is reported started before it has its host"
    dispatch = src[src.index("session.tape[\"Placement\"].one(step=step)"):
                   src.index("return _remote(session")]
    assert "progress.queued(" in dispatch
    assert "progress.started(" not in dispatch


def test_the_queued_line_is_a_progress_line():
    import io

    from build_unit.progress import Progress
    out = io.StringIO()
    Progress(out).queued("pyds-wheel", "host-arm64-linux|ds-build:arm64-x")
    line = out.getvalue()
    assert line.startswith("  queued[pyds-wheel] ")
    assert line.rstrip().endswith(": for host-arm64-linux|ds-build:arm64-x")


def test_a_step_says_exited_from_its_worker_before_its_result_is_applied():
    """`done` is said when the round's results are applied,
    after its slowest step; `exited` is said by the worker as the process ends,
    so a reader of the log sees which steps are still running."""
    import io

    from build_unit.progress import Progress
    out = io.StringIO()
    progress = Progress(out)
    progress.started("a.o", "local")
    work = effects._says_exit(progress, "a.o", lambda: 0)
    assert work() == 0
    assert "  exited[a.o] " in out.getvalue()
    assert "done[a.o]" not in out.getvalue()
    assert ": rc 0 after " in out.getvalue()
    took = out.getvalue().rsplit("after ", 1)[1].strip()
    progress.finished("a.o", 0)
    assert out.getvalue().rstrip().endswith(f": ok after {took}"), \
        "done does not report the duration measured at exit"


def test_a_worker_that_raises_still_says_exited():
    import io

    from build_unit.progress import Progress
    out = io.StringIO()

    def boom():
        raise OSError("ssh went away")

    with pytest.raises(OSError):
        effects._says_exit(Progress(out), "b.o", boom)()
    assert "  exited[b.o] " in out.getvalue()
    assert ": raised" in out.getvalue()


def test_every_step_path_wraps_its_work():
    """Every Deferred a step returns says `exited`: a recipe run locally or
    remotely, and the `build.manifest` and `build.pack` builtins."""
    src = Path(effects.__file__).read_text(encoding="utf-8")
    assert src.count("Deferred(") == 4
    assert src.count("work=_says_exit(session.progress, step, work)") == 4


# ── running containers as the ssh user, and proving it ─

RUN_AS_INI = INI.replace("[docker]\nrun-opts = --rm\n",
                         "[docker]\nrun-opts = --rm\nrun-as = ssh-user\n")


@pytest.fixture
def run_as_cp(tmp_path, monkeypatch):
    (tmp_path / "build.ini").write_text(RUN_AS_INI)
    monkeypatch.setenv("BUILD_INI", str(tmp_path / "build.ini"))
    return remote.load(tmp_path)


def test_run_as_ssh_user_runs_the_container_as_the_ssh_user(run_as_cp):
    inner = command(remote.run_argv(run_as_cp,
                                    remote.parse_target("host-arm64-linux|ds-build:latest"),
                                    "pip wheel .", ref="cafe", sync=False, handle="build-test"))
    assert '--user "$(id -u):$(id -g)"' in inner, inner
    # With no passwd entry for the uid, $HOME would be / and unwritable.
    assert "HOME=/ds/.build/home" in inner, inner


def test_run_as_ssh_user_checks_ownership_after_the_step(run_as_cp):
    """A step that leaves anything not owned by the ssh user fails, naming the
    paths, at the step that did it."""
    inner = command(remote.run_argv(run_as_cp,
                                    remote.parse_target("host-arm64-linux|ds-build:latest"),
                                    "pip wheel .", ref="cafe", sync=False, handle="build-test"))
    assert "find /ds-build/ds.slots/1" in inner, inner
    assert '! -user "$(id -u)"' in inner, inner


def test_without_run_as_a_container_runs_as_before(cp):
    """The control: no key, no --user, no guard."""
    inner = command(remote.run_argv(cp, remote.parse_target("host-arm64-linux|ds-build:latest"),
                                    "pip wheel .", ref="cafe", sync=False, handle="build-test"))
    assert "--user" not in inner and "! -user" not in inner, inner


def test_an_unknown_run_as_is_refused(tmp_path, monkeypatch):
    (tmp_path / "build.ini").write_text(RUN_AS_INI.replace("ssh-user", "nobody"))
    monkeypatch.setenv("BUILD_INI", str(tmp_path / "build.ini"))
    cp = remote.load(tmp_path)
    with pytest.raises(ValueError, match="run-as"):
        remote.run_argv(cp, remote.parse_target("host-arm64-linux|ds-build:latest"),
                        "true", ref="cafe", sync=False, handle="build-test")


def test_the_ownership_guard_fires(tmp_path):
    """Run the guard itself, on a tree with one file owned by someone else.
    Needs root to make that file, which the CI image is; anywhere else it
    skips, saying why."""
    import os
    import subprocess
    if os.geteuid() != 0:
        pytest.skip("needs root to make a file another user owns")
    (tmp_path / "mine").write_text("x")
    theirs = tmp_path / "theirs"
    theirs.write_text("x")
    os.chown(theirs, 12345, 12345)
    script = remote.with_ownership_guard("true", str(tmp_path))
    got = subprocess.run(["sh", "-c", script], capture_output=True, text=True)
    assert got.returncode != 0, got
    assert "theirs" in got.stderr and "mine" not in got.stderr, got.stderr
    os.chown(theirs, os.getuid(), os.getgid())
    clean = subprocess.run(["sh", "-c", script], capture_output=True, text=True)
    assert clean.returncode == 0, clean
    failed = subprocess.run(["sh", "-c", remote.with_ownership_guard("exit 7", str(tmp_path))],
                            capture_output=True, text=True)
    assert failed.returncode == 7, "the guard replaced the step's own exit code"
