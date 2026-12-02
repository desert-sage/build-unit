# SPDX-FileCopyrightText: 2026 Dan Finster and the Desert Sage Contributors
# SPDX-License-Identifier: BSD-4-Clause OR AGPL-3.0-or-later
"""The coordinator's own trees: the ref view and the local slots.

A build reads everything from the COMMITTED REF, not from the checkout it was
invoked in, and every local step runs in a slot of its own:

    <checkout>.slots/ref     a clone synced to the ref: the buildfile is
                             compiled, globs are expanded and source leaves are
                             hashed from here
    <checkout>.slots/<n>     an independent clone per local slot, synced to the
                             ref, that local steps run in

Beside the checkout, never inside it: a tree nested in
the checkout would be deleted by any `git clean` of the checkout, and the ref
view would be hashed as part of the source it describes.

Every clone is `--no-hardlinks`, independent of the others, and syncs FROM THE
CHECKOUT'S OWN GIT DIRECTORY, not from `origin`, so a build of a commit that has
not been pushed works locally exactly as it does in CI.

Only in effect when the build root is inside a git work tree AND the fleet config
names a `[repo] rev`. A build without both (a scratch directory, the harness's
own tests) runs in place.
"""
from __future__ import annotations

import subprocess
import threading
from pathlib import Path

SLOTS_SUFFIX = ".slots"
REF_VIEW = "ref"


def git(*args: str, cwd: Path | None = None) -> str:
    """Run git and return its stdout, raising with git's own message on failure."""
    got = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True)
    if got.returncode:
        raise RuntimeError(f"git {' '.join(args)} failed: {got.stderr.strip()}")
    return got.stdout.strip()


def toplevel(root: Path) -> Path | None:
    """The git work tree the build root is in, or None if it is in none — or if
    there is no git at all, which is the same answer: nothing to read a ref from,
    so the build runs in place."""
    try:
        got = subprocess.run(["git", "-C", str(root), "rev-parse", "--show-toplevel"],
                             capture_output=True, text=True)
    except FileNotFoundError:
        return None
    return Path(got.stdout.strip()) if got.returncode == 0 else None


def slots_dir(top: Path) -> Path:
    return Path(f"{top}{SLOTS_SUFFIX}")


def ensure_clone(top: Path, dest: Path) -> None:
    """Create `dest` as an independent clone of `top` if it is not one already."""
    if (dest / ".git").exists():
        return
    dest.parent.mkdir(parents=True, exist_ok=True)
    git("clone", "-q", "--no-hardlinks", str(top), str(dest))
    # `origin` of the clone is the checkout path; point it where the checkout's
    # own origin points, so anything run inside a slot that talks to origin
    # reaches the real remote. A checkout with no origin keeps the path.
    try:
        url = git("-C", str(top), "remote", "get-url", "origin")
    except RuntimeError:
        return
    git("-C", str(dest), "remote", "set-url", "origin", url)


def sync(top: Path, dest: Path, ref: str) -> None:
    """Make `dest` be exactly `ref`: fetched from the checkout, reset, cleaned.

    Fetches the checkout's HEAD and its branches rather than `ref` by SHA: a
    local fetch of a bare SHA needs `uploadpack.allowReachableSHA1InWant` on the
    checkout, and the ref under test is HEAD (or reachable from a branch) in
    every deployment's `[repo] rev`."""
    git("-C", str(dest), "fetch", "-q", str(top), "HEAD",
        "+refs/heads/*:refs/checkout/heads/*")
    git("-C", str(dest), "reset", "-q", "--hard", ref)
    git("-C", str(dest), "clean", "-qfdx")


def ref_view(top: Path, rel: Path, ref: str) -> Path:
    """The build root as it is at `ref`. Created and synced on every call — a
    build asks once, and the sync is what guarantees the view IS the ref."""
    dest = slots_dir(top) / REF_VIEW
    ensure_clone(top, dest)
    sync(top, dest, ref)
    return dest / rel


class LocalSlots:
    """A pool of local slot trees, `<checkout>.slots/1..size`.

    `acquire` blocks until a slot is free and returns its number; `prepare`
    syncs a slot to the ref the first time it is used in this build, and never
    again in it — later steps in the slot must find what earlier ones produced
    (the same property a remote slot has).
    """

    def __init__(self, top: Path, rel: Path, ref: str, size: int) -> None:
        self.top, self.rel, self.ref = top, rel, ref
        self.size = max(1, size)
        self._free = list(range(1, self.size + 1))
        self._cond = threading.Condition()
        self._prepared: set[int] = set()
        self._prep_locks = {n: threading.Lock() for n in self._free}

    def resize(self, size: int) -> None:
        """Set the pool's size. Only before the first `acquire`."""
        with self._cond:
            self.size = max(1, size)
            self._free = list(range(1, self.size + 1))
            self._prep_locks = {n: threading.Lock() for n in self._free}

    def acquire(self) -> int:
        with self._cond:
            while not self._free:
                self._cond.wait()
            return self._free.pop(0)

    def release(self, n: int) -> None:
        with self._cond:
            self._free.append(n)
            self._free.sort()
            self._cond.notify()

    def tree(self, n: int) -> Path:
        """The build root inside slot `n`."""
        return slots_dir(self.top) / str(n) / self.rel

    def prepare(self, n: int) -> Path:
        with self._prep_locks[n]:
            if n not in self._prepared:
                dest = slots_dir(self.top) / str(n)
                ensure_clone(self.top, dest)
                sync(self.top, dest, self.ref)
                self._prepared.add(n)
        return self.tree(n)


def copy_file(src: Path, dst: Path) -> None:
    """Copy one file, making the destination's parent first.

    In a child process, not `shutil.copy2`. A step may exec what was just
    staged, a test binary linked in another slot, and a copy made in the
    harness holds a write descriptor while it runs. A sibling worker forking in
    that window inherits the descriptor until its own exec, and the kernel
    refuses to run a file open for writing (`[Errno 26] Text file busy`). `cp`
    holds the descriptor in a process no worker forks from;
    tests/test_slot_copy.py holds it there.
    """
    dst.parent.mkdir(parents=True, exist_ok=True)
    got = subprocess.run(["cp", "-p", str(src), str(dst)],
                         capture_output=True, text=True)
    if got.returncode:
        raise RuntimeError(f"cp {src} {dst} failed: {got.stderr.strip()}")
