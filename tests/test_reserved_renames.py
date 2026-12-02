# SPDX-FileCopyrightText: 2026 Dan Finster and the Desert Sage Contributors
# SPDX-License-Identifier: BSD-4-Clause OR AGPL-3.0-or-later
"""The rules name nothing DS reserves, and the handlers take what the rules
pass.

`value` and `key` are reserved words (LLEX.9.5), and `dsc` refuses them as a
slot, a kwarg or a rule name (DS_VALIDATE_HARD_KEYWORD_NAME). The scheduler
says `val`, `step_key` and `compute_key`.

`exec.run`'s handler takes `**_ignored`, so a kwarg the rules pass under a name
the handler does not declare is dropped, not a TypeError; the second test holds
every kwarg a service declares to a named parameter of its handler.
"""
from __future__ import annotations

import inspect
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from build_unit.effects import builtin_registry                    # noqa: E402

RULES = ROOT / "build_unit" / "rules"

# The words [LLEX.9.5] reserves that a slot or kwarg here is likeliest to
# use; `dsc` enforces the whole list.
RESERVED = {"value", "key"}

_SLOT = re.compile(r"^    (\w+):\s+\w", re.M)
_KWARG = re.compile(r"^    kwarg (\w+):", re.M)
_RULE = re.compile(r"^rule (\w+):", re.M)
_SERVICE = re.compile(r"^service ([\w.]+):\n((?:    .*\n|\n)*?)(?=\S|\Z)", re.M)


def test_no_slot_kwarg_or_rule_is_named_a_reserved_word():
    found = []
    for path in sorted(RULES.glob("*.ds")):
        text = path.read_text()
        for kind, pattern in (("slot", _SLOT), ("kwarg", _KWARG), ("rule", _RULE)):
            found += [(path.name, kind, n) for n in pattern.findall(text)
                      if n in RESERVED]
    assert not found, found


def test_every_kwarg_a_service_declares_is_a_named_parameter_of_its_handler(tmp_path):
    services = {name: _KWARG.findall(body)
                for name, body in _SERVICE.findall((RULES / "scheduler.ds").read_text())}
    assert {"cache.key", "exec.run", "glob.expand"} <= set(services), services
    assert services["exec.run"], "exec.run declares no kwarg: the pattern stopped matching"
    registry = builtin_registry(root=tmp_path)
    for service, kwargs in services.items():
        # The registry keeps no public accessor for a handler: dispatch is its
        # only use, and this is the one question dispatch cannot answer.
        params = inspect.signature(registry._handlers[service]).parameters
        named = {n for n, p in params.items() if p.kind is not p.VAR_KEYWORD}
        missing = [k for k in kwargs if k not in named]
        assert not missing, (service, missing, sorted(named))
