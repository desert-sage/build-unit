# SPDX-FileCopyrightText: 2026 Dan Finster and the Desert Sage Contributors
# SPDX-License-Identifier: BSD-4-Clause OR AGPL-3.0-or-later
"""build_unit — deterministic, repeatable and auditable builds, run
concurrently across hosts and platforms.

Rules decide; handlers effect. The scheduler in `rules/scheduler.ds` makes every
build decision; this package supplies the effects it calls out to, and nothing
else. The reference, docs/reference, documents what it does.
"""

from .cache import Cache, Entry
from .cli import main
from .closure import Demand, demand, roots
from .effects import builtin_registry, hash_file, resolve
from .handlers import EffectError, Registry
from .record import SUFFIX, Recorder, fan_out, latest
from .loader import Compiled, compile_file, compile_source, find_build_files
from .session import Session, Stalled
from .tape import Fact, Relation, Tape

__all__ = [
    "Compiled", "Demand", "EffectError", "Fact", "Registry", "Relation",
    "Cache", "Entry", "Session", "SUFFIX", "builtin_registry", "demand",
    "hash_file", "resolve", "roots", "Recorder", "fan_out", "latest", "main",
    "Stalled", "Tape", "compile_file", "compile_source", "find_build_files",
]
