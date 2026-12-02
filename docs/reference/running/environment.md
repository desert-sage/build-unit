<!-- SPDX-FileCopyrightText: 2026 Dan Finster and the Desert Sage Contributors -->
<!-- SPDX-License-Identifier: BSD-4-Clause OR AGPL-3.0-or-later -->

# Environment variables

## BUILD_INI

**`BUILD_INI=<path>`**

The `build.ini` a build reads, ahead of `./build.ini` and the build root's.

A value naming no file is passed over, and the search continues. [Remote hosts and build.ini](remote.md) states what the file holds.

*(Source: build_unit/placement.py)*

## BUILD_RUN_ID

**`BUILD_RUN_ID=<id>`**

The build's run id when `--run-id` is not given.

`--run-id` takes precedence, for the build it is given to. The id's form, and the trees it names, are [Run trees](remote.md#run-trees).

*(Source: build_unit/remote.py, build_unit/cli.py)*

## BUILD_STEP_TIMEOUT

**`BUILD_STEP_TIMEOUT=<seconds>`**

How long one step's command may run.

Unset, a step may run for 3600 seconds. A value of 0 or less sets no bound. A step that runs past the bound is stopped and fails with exit status 1024. The bound applies to a local and a remote step alike.

*(Source: build_unit/effects.py)*

## BUILD_UNIT_DSC

**`BUILD_UNIT_DSC=<path>`**

The DS compiler a build compiles with.

Unset, the compiler is the `dsc` the installed `pyds` carries, and, without one, the `dsc` on `PATH`. The compiler's `--version` output is part of the compile cache's key.

*(Source: build_unit/loader.py)*

## BUILD_UNIT_SCRATCH

**`BUILD_UNIT_SCRATCH=<directory>`**

The directory compiles stage the libraries a buildfile imports in.

Unset, it is `$XDG_CACHE_HOME/build-unit/stage`, and `~/.cache/build-unit/stage` when `XDG_CACHE_HOME` is unset.

*(Source: build_unit/loader.py)*

## BUILD_UNIT_STORE

**`BUILD_UNIT_STORE=<directory>`**

An [output store](state.md#the-output-store) the build shares with the builds of other trees.

Unset, the build has none, and its [cache index](state.md#the-cache-index) answers only from the outputs in its own tree.

*(Source: build_unit/cache.py, build_unit/cli.py)*

## DS_IMAGE

**`DS_IMAGE=<image>`**

The name of the image the build runs in, folded into every step's key.

A step key made under one `DS_IMAGE` never matches a key made under another, or under none. Unset, the key carries no image.

*(Source: build_unit/effects.py)*

## PATH

**`PATH`**

Where a tool named without a slash is found.

A step's tool, and any leaf named without a slash, is a file of that name in the build's source tree when there is one, and otherwise the first executable of that name on `PATH`. The file found is what is hashed into the step key.

*(Source: build_unit/effects.py)*

## A step's environment

**`Env{step, name, val}`**

The environment variables a buildfile sets for one step.

A local step runs with the build's own environment, and each of the step's `Env` values set over it. A remote step runs with its `Env` values alone, set by `env` in front of its command on the host. An `Env` value is literal: nothing in it is expanded. A step's `Env` values are part of its key.

*(Source: build_unit/effects.py, build_unit/remote.py, build_unit/rules/scheduler.ds)*
