# SPDX-FileCopyrightText: 2026 Dan Finster and the Desert Sage Contributors
# SPDX-License-Identifier: BSD-4-Clause OR AGPL-3.0-or-later
"""The cache — a keyed index, separate from the record.

Real files throughout: the cache answers whether bytes on disk still match a
recorded digest.
"""
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from build_unit.cache import Cache, Entry                        # noqa: E402


def _built(root: Path, name: str, text: str = "hello") -> Entry:
    p = root / name
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text)
    from build_unit.effects import hash_file
    return Entry(name=name, pathname=name, digest=hash_file(p))


def test_round_trips_through_a_file(tmp_path):
    c = Cache(tmp_path / "idx")
    c.put("k1", (_built(tmp_path, "a.o"),))
    c.save()
    again = Cache.load(tmp_path / "idx")
    assert again.get("k1") == c.get("k1")


def test_an_untouched_entry_survives_without_carry_forward_code(tmp_path):
    """The index is loaded whole and saved whole, so an entry a build never
    asked about survives it.
    """
    first = Cache(tmp_path / "idx")
    first.put("k-a", (_built(tmp_path, "a.o"),))
    first.put("k-b", (_built(tmp_path, "b.o"),))
    first.save()

    narrow = Cache.load(tmp_path / "idx")       # a build that only wants a.o
    assert narrow.verified("k-a", tmp_path)
    narrow.save()                                # never asked about k-b

    assert Cache.load(tmp_path / "idx").get("k-b") is not None


def test_verify_rejects_an_edited_output(tmp_path):
    """An entry whose output no longer matches its digest is a miss."""
    c = Cache(tmp_path / "idx")
    c.put("k1", (_built(tmp_path, "a.o"),))
    assert c.verified("k1", tmp_path) is not None
    (tmp_path / "a.o").write_text("EDITED")
    assert c.verified("k1", tmp_path) is None


def test_verify_rejects_a_deleted_output(tmp_path):
    """With the tree deleted, every entry is a miss."""
    c = Cache(tmp_path / "idx")
    c.put("k1", (_built(tmp_path, "a.o"),))
    (tmp_path / "a.o").unlink()
    assert c.verified("k1", tmp_path) is None


def test_verify_is_all_or_nothing(tmp_path):
    """A step's outputs are one result: an entry with one output missing is
    a miss, though the others verify."""
    c = Cache(tmp_path / "idx")
    c.put("k1", (_built(tmp_path, "a.o"), _built(tmp_path, "a.h")))
    (tmp_path / "a.h").unlink()
    assert c.verified("k1", tmp_path) is None


def test_a_corrupt_index_is_an_empty_cache_not_an_error(tmp_path):
    """A corrupt index loads as an empty one: the build rebuilds."""
    bad = tmp_path / "idx"
    bad.write_text("{not json at all")
    assert len(Cache.load(bad)) == 0


def test_an_unknown_format_is_ignored_rather_than_misread(tmp_path):
    p = tmp_path / "idx"
    p.write_text(json.dumps({"format": 999, "entries": {"k": []}}))
    assert len(Cache.load(p)) == 0


def test_a_missing_index_is_an_empty_cache(tmp_path):
    assert len(Cache.load(tmp_path / "never-written")) == 0


def test_save_is_atomic(tmp_path):
    """The index is written to a temporary file and renamed, so an
    interrupted write leaves no truncated index and no temporary file."""
    c = Cache(tmp_path / "sub" / "idx")
    c.put("k1", (_built(tmp_path, "a.o"),))
    c.save()
    assert (tmp_path / "sub" / "idx").is_file()
    assert not list((tmp_path / "sub").glob("*.tmp")), "left a temp file behind"


def test_a_miss_is_none_not_an_empty_tuple(tmp_path):
    """A miss is `None`, distinct from a step that produced nothing."""
    assert Cache(tmp_path / "idx").get("nope") is None
    assert Cache(tmp_path / "idx").verified("nope", tmp_path) is None
