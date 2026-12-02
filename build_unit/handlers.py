# SPDX-FileCopyrightText: 2026 Dan Finster and the Desert Sage Contributors
# SPDX-License-Identifier: BSD-4-Clause OR AGPL-3.0-or-later
"""The handler registry — effects, declared and bound.

Rules decide; handlers effect. A rule performs an effect by `call`ing a
declared service; exactly one handler is bound to it, and the result re-enters
the computation as a fact. There is one dispatch, and adding an effect means
registering a handler.

**The registry is checked against the ruleset.** A handler with no matching
`service` declaration is an error; a declared service with no handler is an
error. A decision made quietly inside a handler is one no rule can see, so an
effect is only reachable through a declared service.

DS enforces the other half: `call`ing an undeclared service is a compile error
(`DS_VALIDATE_UNKNOWN_SERVICE`).
"""
from __future__ import annotations

from typing import Any, Callable, Iterable

Handler = Callable[..., None]


class EffectError(RuntimeError):
    """The handler registry and the ruleset disagree about the effect surface."""


class Registry:
    """Service name → the single handler bound to it."""

    __slots__ = ("_handlers",)

    def __init__(self) -> None:
        self._handlers: dict[str, Handler] = {}

    def handler(self, service: str) -> Callable[[Handler], Handler]:
        """Bind a handler to a declared service.

            @registry.handler("cache.key")
            def cache_key(session, step): ...

        The kwargs a rule passes arrive as keyword arguments, so a handler's
        signature *is* its effect signature and a mismatch is a TypeError at the
        call, naming both sides.
        """
        def bind(fn: Handler) -> Handler:
            if service in self._handlers:
                raise EffectError(
                    f"service {service!r} already has a handler "
                    f"({self._handlers[service].__name__}); an effect has exactly one")
            self._handlers[service] = fn
            return fn
        return bind

    def __contains__(self, service: object) -> bool:
        return service in self._handlers

    def __len__(self) -> int:
        return len(self._handlers)

    def names(self) -> frozenset[str]:
        return frozenset(self._handlers)

    def verify(self, declared: Iterable[str]) -> None:
        """The registry must match the ruleset's `service` declarations.

        Both directions are errors, and for different reasons. A handler with no
        declaration is an effect the rules cannot see, and therefore one the
        record cannot explain. A declaration with no handler is a rule that
        `call`s into nothing and waits forever.
        """
        declared = frozenset(declared)
        bound = self.names()
        undeclared = sorted(bound - declared)
        unbound = sorted(declared - bound)
        if not undeclared and not unbound:
            return
        parts = []
        if undeclared:
            parts.append(
                "handlers with no `service` declaration in the ruleset "
                f"(declare the effect, or delete the handler): {undeclared}")
        if unbound:
            parts.append(
                "declared services with no handler (a rule calling one would "
                f"wait forever): {unbound}")
        raise EffectError("; ".join(parts))

    def dispatch(self, session: Any, service: str,
                 args: dict[str, Any] | None) -> Any:
        """Service one captured call, and hand back whatever it returned.

        Almost every handler asserts its facts and returns None. One — `exec.run`
        — returns a `Deferred` instead, because the slow part of its effect is a
        subprocess that can run off-thread while its siblings do the same; the
        drain loop then applies the results at a barrier, in canonical order.
        A return value is how a handler says "the answer is not ready yet"
        without the registry needing to know which handlers those are.

        An unknown service is an error: after `verify`, reaching one means the
        ruleset and the registry diverged after the check.

        `args` is the call's kwargs by name, as the engine reports them; a
        kwarg the call omits is absent, and the handler's default stands."""
        fn = self._handlers.get(service)
        if fn is None:
            raise EffectError(
                f"no handler for {service!r} (registered: {sorted(self.names())})")
        kwargs = {} if args is None else args
        if not isinstance(kwargs, dict):
            raise EffectError(f"{service!r}: call args are {type(kwargs).__name__}, "
                              "expected a mapping of kwargs")
        return fn(session, **kwargs)
