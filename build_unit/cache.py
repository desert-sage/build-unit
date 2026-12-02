# SPDX-FileCopyrightText: 2026 Dan Finster and the Desert Sage Contributors
# SPDX-License-Identifier: BSD-4-Clause OR AGPL-3.0-or-later
"""The cache — a keyed index of what a step key produced.

It answers one question: *has this exact step — this argv, these input digests,
this tool, this toolchain — already produced outputs that are still on disk?*

**An index, not evidence.** The `.buildstate` record is the ordered, replayable
account of a run; this is a mutable lookup table consulted at random. The index
is loaded whole and saved whole, so an entry the build never asks about survives
unchanged, with no carry-forward pass.

**Verify before trusting.** A recorded digest is a claim about a mutable tree:
someone may have deleted the `.o`, or edited it. `verified()` re-hashes before
answering, which is what makes the cache *disposable* — deleting it costs time,
never correctness, and a corrupt entry degrades to a rebuild.

It is not the engine's cache: `cache_seed` is setup-phase only, and a lookup
happens when a step is keyed, after the first pump.
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import tempfile
from dataclasses import dataclass
from pathlib import Path

from .effects import hash_file

FORMAT = 1

STORE_ENV = "BUILD_UNIT_STORE"


@dataclass(frozen=True, slots=True)
class Entry:
    """One output a step key produced."""

    name: str
    pathname: str
    digest: str


def _atomic_copy(src: Path, dest: Path) -> None:
    """`src` to `dest`, mode bits and all, by rename into place: a reader of
    `dest` sees the old file or the whole new one, never a partial copy."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(dest.parent), prefix=".", suffix=".tmp")
    os.close(fd)
    try:
        shutil.copy2(src, tmp)
        os.replace(tmp, dest)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


class Store:
    """Outputs by digest, and each step key's entries, shared by the builds of
    many trees: `$BUILD_UNIT_STORE`.

    The index answers a step only when its outputs are on disk, and a fresh
    tree has none, so on its own the index carries nothing from one tree to
    the next. The store is what does: when an entry's outputs are not in the
    tree, `fetch` puts them there from here, and the index verifies them as it
    verifies any output. A build that runs a step `keep`s its outputs here.

        objects/<d[:2]>/<d>       an output's bytes, `d` its sha256
        keys/<h[:2]>/<h>.json     a step key's entries, `h` the key's sha256

    One file per object and one per key, each written by rename into place:
    builds sharing a store need no lock, and the last to write a key wins with
    an entry as good as any other's. Every entry is re-verified where it is
    used, so a store that is damaged or pruned costs time, never correctness.
    An object read is touched, so pruning by age keeps what builds still use.
    """

    __slots__ = ("root",)

    def __init__(self, root: Path) -> None:
        self.root = Path(root)

    @classmethod
    def from_env(cls, env: dict[str, str] | None = None) -> "Store | None":
        value = (os.environ if env is None else env).get(STORE_ENV, "")
        return cls(Path(value)) if value else None

    def _object(self, digest: str) -> Path:
        return self.root / "objects" / digest[:2] / digest

    def _key(self, key: str) -> Path:
        h = hashlib.sha256(key.encode("utf-8")).hexdigest()
        return self.root / "keys" / h[:2] / f"{h}.json"

    def get(self, key: str) -> tuple[Entry, ...] | None:
        try:
            raw = json.loads(self._key(key).read_text())
            if raw.get("format") != FORMAT or raw.get("key") != key:
                return None
            return tuple(Entry(**e) for e in raw["entries"])
        except (OSError, ValueError, TypeError, KeyError):
            return None

    def fetch(self, entries: tuple[Entry, ...], root: Path) -> bool:
        """Put each entry's output into `root` from the store, where the tree
        does not already hold it. True when every output is then in place."""
        try:
            for e in entries:
                dest = Path(root) / e.pathname
                if hash_file(dest) == e.digest:
                    continue
                src = self._object(e.digest)
                if hash_file(src) != e.digest:
                    return False
                _atomic_copy(src, dest)
                os.utime(src)
            return True
        except OSError:
            return False

    def keep(self, key: str, entries: tuple[Entry, ...], root: Path) -> None:
        """Each output into the store by its digest, then the key's entries.
        Only an output whose bytes in `root` are its digest is kept, and the
        key only when every output was: the store never holds a half result.
        A store that cannot be written is passed over; it is an optimisation."""
        try:
            for e in entries:
                obj = self._object(e.digest)
                if obj.exists():
                    os.utime(obj)
                    continue
                src = Path(root) / e.pathname
                if hash_file(src) != e.digest:
                    return
                _atomic_copy(src, obj)
            target = self._key(key)
            target.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp = tempfile.mkstemp(dir=str(target.parent), prefix=".", suffix=".tmp")
            with os.fdopen(fd, "w") as fh:
                json.dump({"format": FORMAT, "key": key, "entries": [
                    {"name": e.name, "pathname": e.pathname, "digest": e.digest}
                    for e in entries]}, fh, sort_keys=True)
            os.replace(tmp, target)
        except OSError:
            return


class Cache:
    """A step key → the outputs it produced. Disposable by construction."""

    __slots__ = ("path", "_index", "store", "root")

    def __init__(self, path: Path | None = None,
                 index: dict[str, tuple[Entry, ...]] | None = None,
                 store: Store | None = None, root: Path | None = None) -> None:
        self.path = Path(path) if path else None
        self._index: dict[str, tuple[Entry, ...]] = dict(index or {})
        self.store = store
        self.root = Path(root) if root else None

    # ---- persistence ----
    @classmethod
    def load(cls, path: Path, store: Store | None = None,
             root: Path | None = None) -> "Cache":
        """Read the index, or start empty.

        A missing, unreadable or malformed file is an empty cache, never an
        error: the cache is an optimisation.

        `store` and `root`: a shared output store (`Store`), and the build
        root the entries' pathnames are under, for `put` to keep what a build
        made in it.
        """
        p = Path(path)
        try:
            raw = json.loads(p.read_text())
            if raw.get("format") != FORMAT:
                return cls(p, store=store, root=root)
            index = {
                key: tuple(Entry(**e) for e in entries)
                for key, entries in raw.get("entries", {}).items()
            }
            return cls(p, index, store, root)
        except (OSError, ValueError, TypeError):
            return cls(p, store=store, root=root)

    def save(self, path: Path | None = None) -> None:
        """Write the index atomically.

        Atomically because a build interrupted mid-write would otherwise leave a
        truncated index — which `load` tolerates, but silently as a total cache
        miss. Rename-into-place means the file is always one whole generation.
        """
        target = Path(path or self.path or "")
        if not str(target):
            raise ValueError("cache has no path to save to")
        target.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "format": FORMAT,
            "entries": {
                key: [{"name": e.name, "pathname": e.pathname,
                       "digest": e.digest} for e in entries]
                for key, entries in sorted(self._index.items())
            },
        }
        fd, tmp = tempfile.mkstemp(dir=str(target.parent), suffix=".tmp")
        try:
            with os.fdopen(fd, "w") as fh:
                json.dump(payload, fh, indent=1, sort_keys=True)
            os.replace(tmp, target)
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise

    # ---- the memo ----
    def __len__(self) -> int:
        return len(self._index)

    def __contains__(self, key: object) -> bool:
        return key in self._index

    def get(self, key: str) -> tuple[Entry, ...] | None:
        """The recorded entries for a key, unverified."""
        return self._index.get(key)

    def put(self, key: str, entries: tuple[Entry, ...]) -> None:
        self._index[key] = tuple(entries)
        if self.store is not None and self.root is not None:
            self.store.keep(key, self._index[key], self.root)

    def verified(self, key: str, root: Path) -> tuple[Entry, ...] | None:
        """Entries for `key`, but only if the bytes on disk still match.

        All or nothing: a step's outputs are one result, and a Product whose
        siblings do not exist is not one.

        With a store, an entry the tree does not hold is fetched from it first
        (`Store.fetch`): the index's own entry, or the store's for a key this
        tree never built. What is fetched is verified as anything on disk is.
        """
        entries = self._index.get(key)
        if self.store is not None:
            if not entries:
                entries = self.store.get(key)
            if entries and not self._match(entries, root):
                self.store.fetch(entries, root)
        if not entries or not self._match(entries, root):
            return None
        self._index[key] = entries
        return entries

    @staticmethod
    def _match(entries: tuple[Entry, ...], root: Path) -> bool:
        return all(hash_file(Path(root) / e.pathname) == e.digest for e in entries)

    def unverified(self, key: str, root: Path) -> str | None:
        """The first recorded output of `key` whose bytes on disk no longer match,
        or None — when there is no entry, or when every output still matches.

        The other half of `verified`, for saying WHY a step that has an entry
        still runs: something rewrote or deleted one of its outputs since.
        """
        for e in self._index.get(key) or ():
            if hash_file(Path(root) / e.pathname) != e.digest:
                return e.pathname
        return None
