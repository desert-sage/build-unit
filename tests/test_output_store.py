# SPDX-FileCopyrightText: 2026 Dan Finster and the Desert Sage Contributors
# SPDX-License-Identifier: BSD-4-Clause OR AGPL-3.0-or-later
"""The output store, `$BUILD_UNIT_STORE` (cache.Store): outputs by digest,
shared by the builds of many trees.

A fresh tree holds no outputs, so its index alone answers nothing. With a
store, a step another tree built is answered by fetching its outputs, and
what is fetched is verified as anything on disk is. Real files throughout, as
test_v2_cache.py: the store is about bytes on disk.

Negative fixtures: a damaged object, a pruned object, a store that cannot be
written, an output that is not its digest when kept, and a key file naming
another key. Each costs a rebuild, never a wrong answer or an error.
"""
import json
import os
import stat
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from build_unit.cache import STORE_ENV, Cache, Entry, Store      # noqa: E402
from build_unit.effects import hash_file                         # noqa: E402


def _built(root: Path, name: str, text: str = "hello", mode: int = 0o644) -> Entry:
    p = root / name
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text)
    p.chmod(mode)
    return Entry(name=name, pathname=name, digest=hash_file(p))


@pytest.fixture
def trees(tmp_path):
    a, b, store = tmp_path / "a", tmp_path / "b", tmp_path / "store"
    a.mkdir()
    b.mkdir()
    return a, b, Store(store)


def _build_in(root: Path, store: Store, key: str, *entries: Entry) -> None:
    c = Cache(root / ".build" / "cache.json", store=store, root=root)
    c.put(key, tuple(entries))
    c.save()


def test_another_tree_s_step_is_answered_from_the_store(trees):
    a, b, store = trees
    e = _built(a, "out/lib.a", "archive")
    _build_in(a, store, "k1", e)
    fresh = Cache(b / ".build" / "cache.json", store=store, root=b)
    assert fresh.verified("k1", b) == (e,)
    assert (b / "out/lib.a").read_text() == "archive"
    assert fresh.get("k1") == (e,), "the answer joins this tree's index"


def test_a_fetched_output_keeps_its_mode(trees):
    a, b, store = trees
    e = _built(a, "bin/dsc", "#!/bin/sh\n", mode=0o755)
    _build_in(a, store, "k1", e)
    assert Cache(store=store, root=b).verified("k1", b)
    assert stat.S_IMODE((b / "bin/dsc").stat().st_mode) & 0o111


def test_the_index_s_own_entry_is_fetched_when_its_output_was_overwritten(trees):
    """The index knows the key, and another variant of the build rewrote the
    output in place."""
    a, _, store = trees
    e = _built(a, "x.o", "v1")
    _build_in(a, store, "k-v1", e)
    (a / "x.o").write_text("v2")
    c = Cache.load(a / ".build" / "cache.json", store=store, root=a)
    assert c.verified("k-v1", a) == (e,)
    assert (a / "x.o").read_text() == "v1"


def test_all_or_nothing_across_the_store(trees):
    a, b, store = trees
    o, h = _built(a, "a.o", "o"), _built(a, "a.h", "h")
    _build_in(a, store, "k1", o, h)
    (store.root / "objects" / h.digest[:2] / h.digest).unlink()
    assert Cache(store=store, root=b).verified("k1", b) is None


def test_a_damaged_object_is_a_rebuild(trees):
    a, b, store = trees
    e = _built(a, "a.o", "good")
    _build_in(a, store, "k1", e)
    (store.root / "objects" / e.digest[:2] / e.digest).write_text("bad")
    assert Cache(store=store, root=b).verified("k1", b) is None
    assert not (b / "a.o").exists() or hash_file(b / "a.o") != e.digest


def test_a_key_file_naming_another_key_is_no_answer(trees):
    a, b, store = trees
    e = _built(a, "a.o")
    _build_in(a, store, "k1", e)
    f = store._key("k1")
    raw = json.loads(f.read_text())
    raw["key"] = "k-other"
    f.write_text(json.dumps(raw))
    assert Cache(store=store, root=b).verified("k1", b) is None


def test_an_output_that_is_not_its_digest_is_not_kept(trees):
    a, b, store = trees
    e = _built(a, "a.o", "made")
    (a / "a.o").write_text("rewritten before the harvest")
    _build_in(a, store, "k1", e)
    assert store.get("k1") is None, "the store never holds a half or a wrong result"
    assert Cache(store=store, root=b).verified("k1", b) is None


def test_a_store_that_cannot_be_written_is_passed_over(trees, monkeypatch):
    a, _, store = trees
    e = _built(a, "a.o")

    def refuse(*_a, **_k):
        raise PermissionError("read-only store")
    monkeypatch.setattr("build_unit.cache._atomic_copy", refuse)
    _build_in(a, store, "k1", e)                         # no exception
    c = Cache.load(a / ".build" / "cache.json", store=store, root=a)
    assert c.verified("k1", a) == (e,), "the tree's own index still answers"


def test_without_a_store_nothing_changes(tmp_path):
    a, b = tmp_path / "a", tmp_path / "b"
    a.mkdir()
    b.mkdir()
    e = _built(a, "a.o")
    c = Cache(a / "idx", root=a)
    c.put("k1", (e,))
    assert c.verified("k1", a) == (e,)
    assert Cache(root=b).verified("k1", b) is None


def test_reading_an_object_touches_it(trees):
    a, b, store = trees
    e = _built(a, "a.o")
    _build_in(a, store, "k1", e)
    obj = store.root / "objects" / e.digest[:2] / e.digest
    os.utime(obj, (1, 1))
    assert Cache(store=store, root=b).verified("k1", b)
    assert obj.stat().st_mtime > 1


def test_the_store_is_named_by_the_environment(tmp_path):
    assert Store.from_env({}) is None
    assert Store.from_env({STORE_ENV: ""}) is None
    assert Store.from_env({STORE_ENV: str(tmp_path)}).root == tmp_path
