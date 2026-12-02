# SPDX-FileCopyrightText: 2026 Dan Finster and the Desert Sage Contributors
# SPDX-License-Identifier: BSD-4-Clause OR AGPL-3.0-or-later
"""Live progress — one line when a step is decided, one when it starts, one
when it ends.

The record accounts for a build after the fact. A build of several hours across
several hosts also has to say what it is doing WHILE it does it, to whoever is
reading its log: which step, on which host, and — for every step that runs —
why it was not reused.

    run[hello.o] 14:02:11: input hello.c digest 3f2a… → 9c81…
    queued[tar] 14:02:11: for arm64-box|build    (a remote step, waiting for its host)
    start[hello.o] 14:02:11: on local
    exited[hello.o] 14:02:12: rc 0 after 0.4s
    done[hello.o] 14:02:12: ok after 0.4s
    reuse[hello] 14:02:12: key e19c… unchanged, outputs verified in place

`exited` is said by the worker the moment a step's process ends; `done` or
`FAILED` when its result is applied, which with `--jobs > 1` waits for the
round's slowest step (`Session._settle`). A reader asking what is still running
reads `exited`; one asking what the build has accepted reads `done`. Both give
the step's own duration, start to exit.

Lines go to stderr, so stdout stays the build's result. They are progress, not
evidence: everything they say is also in the record or derivable from it.

`--step-logs DIR` sends each step's stdout and stderr to a file of its own,
so a long build's log is its progress lines and a
failed step can be read after the fact instead of reproduced. Without it, a
step's output streams into the build's own.
"""
from __future__ import annotations

import hashlib
import re
import sys
import threading
import time
from pathlib import Path

# How much of a failed step's log is repeated into the build's own output. Enough
# to show the error and what led to it; the whole thing is in the file.
TAIL_LINES = 40

_UNSAFE = re.compile(r"[^A-Za-z0-9._-]+")


def log_name(step: str) -> str:
    """A file name for a step's log: readable, and unique per step id.

    Step ids hold spaces, slashes and braces (`render docs/specs`), so they are
    flattened — and flattening can map two ids to one name, which the short
    digest of the id keeps apart.
    """
    flat = _UNSAFE.sub("_", step).strip("_")[:80] or "step"
    return f"{flat}-{hashlib.sha256(step.encode()).hexdigest()[:8]}.log"


class Progress:
    """Where a build's progress lines go, and where its step logs are kept."""

    def __init__(self, stream=None, *, log_dir: Path | None = None,
                 enabled: bool = True) -> None:
        self.stream = stream
        self.log_dir = Path(log_dir) if log_dir else None
        self.enabled = enabled
        self._began: dict[str, float] = {}
        self._took: dict[str, float] = {}
        # A remote step's start can be reported from a worker; one line must
        # never interleave with another.
        self._lock = threading.Lock()

    def _say(self, kind: str, step: str, text: str) -> None:
        if not self.enabled:
            return
        out = self.stream if self.stream is not None else sys.stderr
        with self._lock:
            print(f"  {kind}[{step}] {time.strftime('%H:%M:%S')}: {text}",
                  file=out, flush=True)

    def log_path(self, step: str) -> Path | None:
        """This step's log file under `--step-logs`, or None without it."""
        if self.log_dir is None:
            return None
        return self.log_dir / log_name(step)

    # ---- the events ----
    def reused(self, step: str, key: str) -> None:
        self._say("reuse", step, f"key {key[:8]}… unchanged, outputs verified "
                                 "in place")

    def carried(self, step: str, source: str, changed: int) -> None:
        self._say("carry", step, f"from {source[:12]}: only the revision moved, "
                                 f"and none of the {changed} changed path(s) is "
                                 "one of its inputs or a guard")

    def will_run(self, step: str, why: str) -> None:
        self._say("run", step, why)

    def refused(self, step: str, why: str) -> None:
        self._say("REFUSED", step, why)

    def queued(self, step: str, where: str) -> None:
        """Dispatched to a remote host, waiting for its turn there."""
        self._say("queued", step, f"for {where}")

    def preparing(self, target: str, command: str) -> None:
        """A container target's `[docker] prepare` has started."""
        self._say("prepare", target, command)

    def prepared(self, target: str, code: int, secs: float) -> None:
        if code == 0:
            self._say("prepared", target, f"ok after {secs:.1f}s")
        else:
            self._say("PREPARE FAILED", target, f"exit {code} after {secs:.1f}s")

    def started(self, step: str, where: str) -> None:
        self._began[step] = time.monotonic()
        self._say("start", step, f"on {where or 'local'}")

    def exited(self, step: str, code: int | None) -> None:
        """The step's process has ended; its result is not applied yet. Said
        from the worker. `code` is None when the work raised instead."""
        began = self._began.get(step)
        if began is not None:
            self._took[step] = time.monotonic() - began
        took = f" after {self._took[step]:.1f}s" if step in self._took else ""
        rc = "raised" if code is None else f"rc {code}"
        self._say("exited", step, f"{rc}{took}")

    def finished(self, step: str, code: int) -> None:
        began = self._began.pop(step, None)
        seconds = self._took.pop(step, None)
        if seconds is None and began is not None:
            seconds = time.monotonic() - began
        took = f" after {seconds:.1f}s" if seconds is not None else ""
        if code == 0:
            self._say("done", step, f"ok{took}")
            return
        log = self.log_path(step)
        where = f", log {log}" if log is not None and log.is_file() else ""
        self._say("FAILED", step, f"exit {code}{took}{where}")
        if where and self.enabled:
            self._tail(log)

    def _tail(self, log: Path) -> None:
        try:
            lines = log.read_text(errors="replace").splitlines()
        except OSError:
            return
        out = self.stream if self.stream is not None else sys.stderr
        with self._lock:
            for line in lines[-TAIL_LINES:]:
                print(f"    | {line}", file=out)
            out.flush()
