# SPDX-FileCopyrightText: 2026 Dan Finster and the Desert Sage Contributors
# SPDX-License-Identifier: BSD-4-Clause OR AGPL-3.0-or-later
"""The run-time machine poll.

Two build-host families: glibc-linux and darwin. musl is a cross-compile
target and never a host, so nothing here detects it: the musl tarball's libc
version belongs to the toolchain being invoked, which is a hashed input to the
step that invokes it.
"""
import os
import platform
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from build_unit import machine                                    # noqa: E402


def test_the_kernel_release_is_the_running_one():
    """The kernel release is the running host's, not a compile-time
    constant."""
    assert machine.kernel() == os.uname().release
    assert machine.kernel(), "a build host must be able to name its kernel"


def test_libc_names_a_flavour_and_a_version():
    """The libc version is named with its family: `2.41` alone cannot be
    compared across families."""
    got = machine.libc()
    assert "-" in got, got
    flavour, _, version = got.partition("-")
    assert flavour in ("glibc", "apple", "unknown"), got
    assert version, f"{got} carries no version"


def test_libc_agrees_with_confstr_where_confstr_answers():
    """On glibc, the module reports what `confstr` reports."""
    try:
        got = os.confstr("CS_GNU_LIBC_VERSION")
    except (ValueError, OSError, AttributeError):
        got = None
    if not got:
        return                       # darwin, or a host without confstr
    assert machine.libc() == got.strip().replace(" ", "-")


def test_an_unknown_host_says_unknown(monkeypatch):
    """A host that is neither family reads as unknown, naming its system,
    not a blank and not a default.
    """
    machine.libc.cache_clear()
    monkeypatch.setattr(os, "confstr", lambda _: None)
    monkeypatch.setattr(platform, "system", lambda: "Plan9")
    try:
        assert machine.libc() == "unknown-plan9"
    finally:
        machine.libc.cache_clear()   # or every later test sees Plan 9


def test_the_signature_carries_both_and_is_stable():
    """Stable within a process: it is in every step key, so two steps of
    one build key on the same value."""
    first = machine.signature()
    assert first == machine.signature()
    assert "kernel=" in first and "libc=" in first
