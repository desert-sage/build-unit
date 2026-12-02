# SPDX-FileCopyrightText: 2026 Dan Finster and the Desert Sage Contributors
# SPDX-License-Identifier: BSD-4-Clause OR AGPL-3.0-or-later
"""`{jobs}`: the parallel jobs a step may take on the host it runs on.

A recipe that runs its own parallel build (`make -j`, `mmc --make --jobs`,
`ninja -j`) needs a number, and none of the ways a buildfile could give one is
right:

  * a `-D` is in the key of every step that names it, so the count would move
    keys, and a build with another count would be answered from no cache and
    carried from no revision;
  * a constant is right for one host: `-j <cores>` on a host with little
    memory per core runs a large compile out of memory;
  * the host's environment does not reach a step in a container.

So build-unit fills it in where the step runs, as it fills in `{root:NAME}`,
after the key is made from the argv that still says `{jobs}`. The number:

    min(cores, physical memory / GIB_PER_JOB), divided among the steps the
    host runs at once, and never less than 1.

The steps a host runs at once are its `[slots]` count for a placed step, and
the build's `--jobs` width for a local one. Each slot's step gets its share
whether the other slots are busy or not, so a step's count does not depend on
what else happened to be running.

Physical memory, not what is free when the step starts: the count is the
host's, the same at every run, and the record states it. A host whose memory
cannot be read is counted by its cores alone.

Every occurrence is replaced, as `{root:NAME}`'s are.
"""
from __future__ import annotations

import os
from dataclasses import dataclass

TOKEN = "{jobs}"

# What one job of a large C or C++ compile may take.
GIB_PER_JOB = 1.5
_GIB = 1 << 30

# Run on a placed step's host, once per build: its online cores, then its
# physical pages and their size. POSIX `getconf`, on every host build-unit
# reaches; the two memory lines may be missing, and are then not counted.
PROBE = ("getconf _NPROCESSORS_ONLN; getconf _PHYS_PAGES 2>/dev/null; "
         "getconf PAGESIZE 2>/dev/null")


@dataclass(frozen=True)
class Resources:
    """A host's online cores, and its physical memory in bytes (None when it
    cannot be read)."""
    cores: int
    memory: int | None


def count(host: Resources, steps: int) -> int:
    """The jobs one step may take on HOST, which runs STEPS steps at once."""
    n = max(1, host.cores)
    if host.memory:
        n = min(n, max(1, int(host.memory // (GIB_PER_JOB * _GIB))))
    return max(1, n // max(1, steps))


def local() -> Resources:
    """This machine's."""
    try:
        memory = os.sysconf("SC_PHYS_PAGES") * os.sysconf("SC_PAGE_SIZE")
    except (ValueError, OSError, AttributeError):
        memory = None
    return Resources(cores=os.cpu_count() or 1,
                     memory=memory if memory and memory > 0 else None)


def parse(probe_output: str) -> Resources:
    """A host's resources from what PROBE printed there. Raises ValueError
    when the cores cannot be read: a count made up for a host is a guess."""
    lines = [ln.strip() for ln in probe_output.splitlines() if ln.strip()]
    if not lines or not lines[0].isdigit() or int(lines[0]) < 1:
        raise ValueError(f"no core count in {probe_output!r}")
    memory = None
    if len(lines) >= 3 and lines[1].isdigit() and lines[2].isdigit():
        memory = int(lines[1]) * int(lines[2]) or None
    return Resources(cores=int(lines[0]), memory=memory)


def used(command: str) -> bool:
    return TOKEN in command


def substitute(command: str, jobs: int) -> str:
    return command.replace(TOKEN, str(jobs))
