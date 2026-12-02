<!-- SPDX-FileCopyrightText: 2026 Dan Finster and the Desert Sage Contributors -->
<!-- SPDX-License-Identifier: BSD-4-Clause OR AGPL-3.0-or-later -->

# build-unit

build-unit is a build system for deterministic, repeatable and auditable
builds, run concurrently across many hosts and platforms.

## Deterministic and repeatable

A step's identity is its key: the digest of its command, its tool, the content
of every file it reads, the host's toolchain, its environment and where it
runs. A step whose key is unchanged is answered from the cache without
running, and a change rebuilds the steps it reaches and nothing else. When
`build.ini` names a commit, a build reads its sources from that commit, not
from whatever the working tree holds.

## Auditable

Every build writes a record of each decision it made and each result it got,
as it goes, with every output named by its digest. The record says which
commits the build read, what each step ran and where, and the sections of each
step's key. `build --why` says why each step would run or be reused, naming
the input that changed.

## Concurrent, across hosts and platforms

Steps run at once, on this machine and on remote hosts over ssh, on a bare
host or in a container image on it. Each host declares its capabilities in
`build.ini` and each step the ones it requires; a step runs on a host that has
them, as many at a time as the host has slots.

## Buildfiles

A buildfile describes the graph: the steps, the files each reads and writes,
and the order between them. It is written in DS, the Desert Sage language, or
in build-unit's shorter step sugar.

## Installing

```sh
pip install build_unit-<version>-py3-none-any.whl
```

The wheel is an asset of each release. It needs Python 3.12 or later, and
installs the `build` command.

## Documentation

The build-unit Reference is in `docs/reference`, and each release carries it
rendered, as `build-unit-docs-<version>.tar.gz`.

## Licence

`BSD-4-Clause OR AGPL-3.0-or-later`, either at your choice; `LICENSE` carries
both texts. Contributing is `docs/CONTRIBUTING.md`.
