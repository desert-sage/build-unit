<!-- SPDX-FileCopyrightText: 2026 Dan Finster and the Desert Sage Contributors -->
<!-- SPDX-License-Identifier: BSD-4-Clause OR AGPL-3.0-or-later -->

# Remote hosts and build.ini

## build.ini

**`build.ini`**

The file that names the hosts a build places steps on, what each host offers, and how a host's checkout is synced to the revision under build.

`build` reads the first of `$BUILD_INI`, `./build.ini` in the current directory, and `build.ini` in the build root that exists. A build with no `build.ini` runs every step locally. Its values are read literally: `{root}`, `{ref}`, `{slot}`, `{checkout}` and `{parent}` are placeholders `build` fills, and no other interpolation applies.

*(Source: build_unit/placement.py, build_unit/remote.py)*

## repo

**`[repo]`**

How the revision under build is named, and how a tree is made to be that revision.

| Key | Value | Required |
|---|---|---|
| `rev` | A commit name, or a shell command that prints one. A value with no whitespace is a commit name; any other value is run as a command in the build root, with `{root}` replaced by the build root. | For the ref view, and for any remote step. |
| `sync` | A shell command, run on a host, that makes the tree at `{root}` be the commit `{ref}`. | For any remote step. |
| `clone` | A shell command, run on a host, that creates the slot tree `{slot}` from the host's checkout `{checkout}`, `{parent}` being the slot tree's parent directory. It runs before every sync of a slot, and makes nothing when the slot exists. | No. |
| `heal` | A shell command run on a host before every remote step, with `{root}` replaced by the step's slot tree. | No. |

The default `clone` is:

```text
test -d {slot}/.git || { mkdir -p {parent} && git clone -q --no-hardlinks {checkout} {slot} && git -C {slot} remote set-url origin "$(git -C {checkout} remote get-url origin)"; }
```

An empty `rev` stops the build with `build: cannot prepare the ref view: build.ini: [repo] rev is empty — nothing to sync to`, and a `rev` command that fails with `build: cannot prepare the ref view: build.ini: [repo] rev command failed (<status>): <its stderr>`. Both exit 1.

*(Source: build_unit/remote.py, build_unit/cli.py)*

## hosts

**`[hosts]`**

Each host's checkout: `<alias> = <path>`, where `<alias>` is the name `ssh` reaches the host by.

A host's slot trees and run trees are made beside its checkout, cloned from it. A remote step placed on an alias with no `[hosts]` entry fails with exit status 127 and `<step>: cannot run '<command>': build.ini: [hosts] has no root for '<alias>', so there is nowhere to run its steps`.

*(Source: build_unit/remote.py, build_unit/effects.py)*

## slots

**`[slots]`**

How many steps each host runs at once: `<alias> = <n>`.

A host `[slots]` does not name has one slot. Every target on a host, bare or image, draws from the host's slots. `<n>` is a whole number, 1 or more.

*(Source: build_unit/remote.py, build_unit/placement.py)*

## caps

**`[caps]`**

What each target offers: `<target> = <token> <token> …`.

A token is an opaque string, matched literally against a step's `require`. Each target becomes a `Target` fact and each of its tokens a `Cap` fact. The target that is this machine is `localhost`.

*(Source: build_unit/placement.py, build_unit/cli.py, build_unit/rules/scheduler.ds)*

## tools

**`[tools]`**

The commands `build` runs to reach a host: `ssh`, `scp` and `docker`.

`ssh` and `scp` are required for any remote step, and `docker` for a step placed on an image target. A remote step that needs a key not set fails with exit status 127 and `<step>: cannot run '<command>': build.ini: [tools] <key> is not set`.

*(Source: build_unit/remote.py, build_unit/effects.py)*

## docker

**`[docker]`**

How a step placed on an image target is run.

| Key | Value | Default |
|---|---|---|
| `run-opts` | Options for `docker run`, split on whitespace. | `--rm` |
| `run-as` | `ssh-user`: the container runs as the user `ssh` logs in as, and the step fails when it leaves a file under the slot tree owned by anyone else. | The container runs as root. |
| `prepare` | A shell command that makes an image target usable, with `{alias}` and `{image}` replaced by the target's alias and image, each shell-quoted ([Preparing a target](#preparing-a-target)). | No preparation. |

Any other `run-as` value is refused. A `prepare` value with any other placeholder stops the build before its first remote step, with `build.ini [docker] prepare = '<value>': the only placeholders are {alias} and {image}`.

*(Source: build_unit/remote.py)*

## Preparing a target

**`[docker] prepare`**

The command a build runs once for each image target, before the first step that runs there.

The command runs on this machine with `/bin/sh -c`, when the first step placed on an image target is about to run, while steps on other targets run. Each other step placed on that target waits in its slot for the result. A bare host is not prepared. The command is not bounded by [`BUILD_STEP_TIMEOUT`](environment.md#build_step_timeout). Its output goes to the step's log under `--step-logs`, and is otherwise discarded unless it fails.

A preparation that exits non-zero fails, for the rest of the build. A step placed on that target gives its slot back and runs on another target eligible for it that has not failed. A step with no such target fails with the preparation's exit status, and the build prints `<step>: no target it can run on could be prepared (build.ini [docker] prepare) — <target>: exit <status>` followed by the preparation's last 20 lines of output.

The record holds a `Prepared` fact for each target prepared, with the command, its exit status and its time in milliseconds.

*(Source: build_unit/effects.py, build_unit/remote.py, build_unit/rules/scheduler.ds)*

## roots

**`[roots]`**, **`[roots.NAME]`**, **`[roots.NAME.hosts]`**

Checkouts beside the build root that a build reads from: `NAME = <path>`, the path absolute or relative to the build root. A buildfile names a file in one as `@NAME/<path>` ([Named roots](#named-roots)).

| Section | Key | Value |
|---|---|---|
| `[roots.NAME]` | `rev` | The commit the root is read at: a commit name, or a shell command that prints one, run in the root's checkout with `{root}` replaced by it. Default: `git -C {root} rev-parse HEAD`. |
| `[roots.NAME.hosts]` | `<alias>` | The root's checkout on that host, required for a step placed there that reads the root. |

`NAME` is a letter or `_`, then letters, digits and `_`. A root whose path is not a directory stops the build before it compiles, with `build: build.ini: [roots] <NAME> = <path>: no directory at <path>`.

*(Source: build_unit/named_roots.py, build_unit/remote.py)*

## Named roots

**`@NAME/<path>`**, **`{root:NAME}`**

A file in the root `NAME`, and the root's tree in a recipe.

`@NAME/<path>` is a leaf a step reads, a glob of the root's files, or the buildfile to build ([Targets](invoking.md#targets)). It resolves in the root and nowhere else, and a path that climbs out of the root resolves to nothing. The name is what the step's key and the record carry, and the file's digest enters the key, so editing it moves the key of every step that reads it and of no other. A root `build.ini` does not name leaves the step unsatisfiable, and the build says `build: @<NAME>/<path>: build.ini names no root `<NAME>` (its [roots] section has <names>)`.

`{root:NAME}` in a step's `argv` is replaced with the root's tree. A buildfile writes it with doubled braces, `{{root:NAME}}`, as every [argument token](../buildfiles/model.md#argument-tokens). A recipe naming a root `build.ini` does not name fails the build before the step runs.

A root is read as the build root is. With a [ref view](#the-ref-view), it is read from a clone of its checkout at `<checkout>.slots/ref`, synced to its `rev`, and a file that is not committed there does not resolve:

```text
build: @tools/late.txt is in root tools's checkout but not in the ref this build reads (1a2b3c4d5e6f).
    A root is read from its committed ref, as the build root is. Commit it there.
```

Without one, it is read in place.

A step placed on a host reads the host's copy of the root, `<[roots.NAME.hosts] checkout>.slots/ref`, or `<checkout>.runs/<ID>/ref` under a [run id](#run-trees). Before the first step on that host that reads the root, `build` runs `[repo] heal`, creates the copy with `[repo] clone` if it does not exist, and syncs it to the root's commit with `[repo] sync`; it does this once per host per build. A rooted input of a placed step is the file in the host's copy. On a bare host `{root:NAME}` is the copy's path. In a container the copy is mounted read-only at `/ds-NAME`, and `{root:NAME}` is `/ds-NAME`, so a step that writes into the root fails.

*(Source: build_unit/named_roots.py, build_unit/effects.py, build_unit/remote.py, build_unit/cli.py)*

## Targets

**`<alias>`**, **`<alias>|<image>:<tag>`**

Where a step runs: a host, or an image on a host.

A step on `<alias>` runs over `ssh` in a slot tree of the host's checkout. A step on `<alias>|<image>:<tag>` runs in a container of that image on that host, started with `docker run`, with the slot tree mounted at `/ds` as its working directory, after the slot is synced on the host. `localhost` is this machine, and a step placed on it runs locally.

*(Source: build_unit/remote.py, build_unit/placement.py)*

## Placement

A step with no `require` runs locally. A step with a `require` runs on a target whose `[caps]` hold every token it names.

The targets whose tokens include every token the step requires are eligible for it. Of those, one is the step's home: the same target on every run, chosen by the SHA-256 of the step's id. When the step is ready to run, it runs at home if the home's host has a free slot, and otherwise on the eligible target whose host has the most free slots; with none free, it waits. It takes the lowest free slot on that host.

The facts placement leaves in the record are `Requires` (each token a step asks for), `Unmet` (each token a target lacks for a step), `Eligible`, and `Placement` (the target a step was placed on, `""` for local).

*(Source: build_unit/placement.py, build_unit/effects.py, build_unit/rules/scheduler.ds)*

## Running a step on a host

A remote step runs in its slot tree, `<checkout>.slots/<n>`, one step at a time per slot.

For each remote step, `build`:

1. runs `[repo] heal`, when set;
2. the first time the build uses the slot, creates the slot tree with `[repo] clone` if it does not exist, and syncs it to the revision with `[repo] sync`;
3. copies each input produced by a step that did not run in this slot to the same pathname in the slot tree, with `ssh mkdir -p` and `scp`;
4. makes each declared output's directory, then runs the command in the slot tree, or in the step's `Workdir` under it, with the step's `Env` set by `env`;
5. copies each declared output back with `scp`, and hashes it locally.

*(Source: build_unit/remote.py, build_unit/effects.py)*

## Run trees

**`--run-id ID`**

Gives the build its own trees on each host, `<checkout>.runs/<ID>/<n>`, in place of the slot trees.

`ID` is 1 to 64 letters, digits, `.`, `_` and `-`, starting with a letter or digit, and is read from `$BUILD_RUN_ID` when `--run-id` is not given. Any other value stops the build before it starts, with `build: $BUILD_RUN_ID='<ID>' is not a usable run id: letters, digits, '.', '_' and '-', starting with a letter or digit, at most 64`. When the build succeeds, each host's `<checkout>.runs/<ID>`, and the run's copy of each [named root](#named-roots) on that host, is removed, after `[repo] heal`. When it fails, they are kept, and the build prints `  run trees kept for inspection: <alias>:<checkout>.runs/<ID>` for each. A removal that fails is printed and does not fail the build.

*(Source: build_unit/remote.py, build_unit/cli.py)*

## Connections

The first `ssh` to a host opens a shared connection, and every later `ssh` and `scp` to it in the build uses it.

Every `ssh` and `scp` runs with `BatchMode=yes`, `StrictHostKeyChecking=accept-new`, `ConnectTimeout=15`, `ServerAliveInterval=15`, `ServerAliveCountMax=4`, `ControlMaster=auto`, `ControlPersist=30`, and its control socket in `.build/ssh/` under the build root. The build closes the shared connections when it exits.

*(Source: build_unit/remote.py)*

## The ref view

When the build root is in a git work tree and `build.ini` sets `[repo] rev`, a build reads its sources from the revision `rev` names, not from the checkout.

The ref view is a clone of the work tree at `<work tree>.slots/ref`, synced to the revision before the build compiles. The buildfile, its imports and every source a step reads come from it. A file in the checkout that is not in the revision does not resolve, and the build says so:

```text
build: new.txt is in this checkout but not in the ref this build reads.
    A build takes its sources from the committed ref, and its outputs from the graph — never from what an earlier run left in the tree.
    Commit it, or declare it as a step's output.
```

Local steps then run in local slot trees, `<work tree>.slots/<n>`, one per step the build may run at once. The outputs, the record and the cache index stay in the build root.

*(Source: build_unit/slots.py, build_unit/cli.py, build_unit/effects.py)*
