<!-- SPDX-FileCopyrightText: 2026 Dan Finster and the Desert Sage Contributors -->
<!-- SPDX-License-Identifier: BSD-4-Clause OR AGPL-3.0-or-later -->

# Build state on disk

## The state directory

**`.build/`**

The directory under the build root a build keeps its state in.

| Path | What it holds | Deleting it |
|---|---|---|
| `.build/cache.json` | The cache index. | Safe: the next build reruns what the index would have answered. |
| `.build/dsc/` | The compile cache. | Safe: the next build recompiles. |
| `.build/<buildfile>.<time>.buildstate` | The [records](verdict.md#the-record) of earlier builds. | Loses those builds' accounts, and `--why`'s comparison with the previous run. |
| `.build/revisions.json` | The revisions earlier builds ran at, for [carry](carry.md). | Safe: no earlier revision is carried from until a build at it runs again. |
| `.build/var/<tag>/` | A [variant build's](variants.md#isolated-graphs) outputs. | Safe: the next build of that variant reruns what made them. |
| `.build/ssh/` | The control sockets of the build's [shared ssh connections](remote.md#connections). | Safe when no build is running. |

*(Source: build_unit/cli.py, build_unit/cache.py, build_unit/loader.py, build_unit/record.py, build_unit/carry.py, build_unit/effects.py, build_unit/remote.py)*

## The cache index

**`.build/cache.json`**

Each step key a build has completed, and the outputs it produced.

The file is a JSON object with `format` (`1`) and `entries`, a map from a step key to a list of outputs, each `{"name", "pathname", "digest"}`. A build answers a step from the index only when every output of the entry still hashes to its recorded digest on disk. An index that is missing or cannot be read is an empty one. The index is written whole, replacing the file, at the end of every build, failed or not, and holds every entry it held before the build as well as the build's own.

*(Source: build_unit/cache.py, build_unit/cli.py)*

## The output store

**`$BUILD_UNIT_STORE`**

Outputs by digest, and each step key's outputs, shared by the builds of many trees.

A step whose key has an entry, in the index or in the store, and whose outputs are not in the tree takes them from the store: each is copied into the tree at its pathname, and the step is answered only when every output then hashes to its recorded digest. A step that runs keeps its outputs in the store, and the store keeps a key only when every one of its outputs was kept.

| Path | What it holds |
|---|---|
| `objects/<d[:2]>/<d>` | An output's bytes, with its mode, `d` the bytes' sha256. |
| `keys/<h[:2]>/<h>.json` | A step key's outputs, as an index entry is, `h` the key's sha256. |

Every file is written to a temporary name and renamed into place, so builds sharing a store need no lock, and a key written by two builds holds one build's entries whole. A build that reads an object touches it, so removing the objects and keys least recently used prunes the store. Removing any of it is safe: a step whose outputs are not there runs.

The location is [BUILD_UNIT_STORE](environment.md#build_unit_store).

*(Source: build_unit/cache.py)*

## The compile cache

**`.build/dsc/`**

The compiled buildfiles, one `.dsc` and its `.json` description per key.

The key covers the buildfile as written and the name it is compiled under, every `.ds` and `.build` file in each directory of the [import search path](invoking.md#import-search-path), the dialect file, the step sugar expander's version and the compiler's `--version` output. A build whose key is cached loads the `.dsc` instead of compiling.

*(Source: build_unit/loader.py, build_unit/expand.py)*

## Trees beside the checkout

Trees a build makes beside the git work tree its build root is in, never inside it.

| Path | What it is |
|---|---|
| `<work tree>.slots/ref` | The [ref view](remote.md#the-ref-view). |
| `<work tree>.slots/<n>` | A local slot tree. |

On a remote host, a build makes `<checkout>.slots/<n>` and `<checkout>.runs/<id>/<n>` beside the host's checkout ([Running a step on a host](remote.md#running-a-step-on-a-host), [Run trees](remote.md#run-trees)).

*(Source: build_unit/slots.py, build_unit/remote.py)*

## The stage directory

**`$BUILD_UNIT_SCRATCH`**, **`~/.cache/build-unit/stage`**

Where a compile stages the libraries a buildfile imports, outside the build root.

The location is [BUILD_UNIT_SCRATCH](environment.md#build_unit_scratch).

*(Source: build_unit/loader.py)*
