# SPDX-FileCopyrightText: 2026 Dan Finster and the Desert Sage Contributors
# SPDX-License-Identifier: BSD-4-Clause OR AGPL-3.0-or-later
"""The machine a build runs on: its kernel and C library, read when it runs.

`effects._toolchain` folds these into every step key, so a kernel or libc
upgrade moves every key.

    kernel   uname release — "6.12.74+deb13+1-amd64", "24.3.0"
    libc     "glibc-2.41", "apple-15.3"

## Two build-host families

Builds run on glibc Linux and on Darwin. musl is a cross-compile target, not a
build host: a musl artefact is made on one of the two with a musl toolchain, and
that toolchain is a hashed input of the step that runs it. Both families answer
from the standard library, with no subprocess.

## An unknown

A host that is neither returns `unknown-<system>`, never a blank or a default,
so a key made on it shows what could not be read.
"""
from __future__ import annotations

import functools
import os
import platform


def kernel() -> str:
    """The running kernel's release string.

    `os.uname()` covers both families.
    """
    try:
        return os.uname().release
    except AttributeError:                 # no os.uname: neither family
        return f"unknown-{platform.system().lower() or 'system'}"


@functools.lru_cache(maxsize=1)
def libc() -> str:
    """The running C library, flavour and version.

    glibc answers through `confstr`, its own report of itself. On Darwin it is
    the OS release, `apple-15.3`.

    Cached: it cannot change within a process, and it rides in every step key.
    """
    try:
        got = os.confstr("CS_GNU_LIBC_VERSION")      # "glibc 2.41"
        if got:
            return got.strip().replace(" ", "-")
    except (ValueError, OSError, AttributeError):
        pass                                          # not glibc

    if platform.system() == "Darwin":
        release = platform.mac_ver()[0]
        return f"apple-{release}" if release else "apple-unknown-version"

    # A host neither family covers.
    return f"unknown-{platform.system().lower() or 'system'}"


def signature() -> str:
    """`kernel=…;libc=…`, the shape `_toolchain` flattens to."""
    return f"kernel={kernel()};libc={libc()}"
