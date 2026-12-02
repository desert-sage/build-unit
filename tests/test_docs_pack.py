# SPDX-FileCopyrightText: 2026 Dan Finster and the Desert Sage Contributors
# SPDX-License-Identifier: BSD-4-Clause OR AGPL-3.0-or-later
"""scripts/docs_pack.py: the release's docs tarball.

The archive depends on the site's file names and contents only: the same site
written at another time, with other modes, packs to the same bytes, and a
change to one file's contents does not.
"""
import hashlib
import os
import sys
import tarfile
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import docs_pack  # noqa: E402


def _site(root: Path, stamp: int, mode: int = 0o644) -> Path:
    html = root / "html"
    for rel, body in (("index.html", "<h1>build-unit</h1>"),
                      ("running/carry.html", "carry"),
                      ("_static/s.css", "body{}"),
                      ("searchindex.js", "Search.setIndex({})")):
        p = html / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(body)
        p.chmod(mode)
        os.utime(p, (stamp, stamp))
    return html


def _digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_the_same_site_packs_to_the_same_bytes(tmp_path):
    a = docs_pack.pack(_site(tmp_path / "a", 1_000_000), tmp_path / "out-a", "1.2.3", epoch=1700000000)
    b = docs_pack.pack(_site(tmp_path / "b", 2_000_000, mode=0o664), tmp_path / "out-b", "1.2.3",
                       epoch=1700000000)
    assert a.name == b.name == "build-unit-docs-1.2.3.tar.gz"
    assert _digest(a) == _digest(b)


def test_a_changed_page_changes_the_bytes(tmp_path):
    a = docs_pack.pack(_site(tmp_path / "a", 1), tmp_path / "out-a", "1.2.3", epoch=0)
    site = _site(tmp_path / "b", 1)
    (site / "running" / "carry.html").write_text("carried")
    b = docs_pack.pack(site, tmp_path / "out-b", "1.2.3", epoch=0)
    assert _digest(a) != _digest(b)


def test_members_are_sorted_under_one_top_directory_and_owned_by_nobody(tmp_path):
    out = docs_pack.pack(_site(tmp_path, 5), tmp_path / "out", "1.2.3", epoch=42)
    with tarfile.open(out) as tar:
        members = tar.getmembers()
    names = [m.name for m in members]
    assert names[0] == "build-unit-docs-1.2.3"
    assert all(n == names[0] or n.startswith(names[0] + "/") for n in names)
    assert names == sorted(names)
    assert "build-unit-docs-1.2.3/running/carry.html" in names
    for m in members:
        assert (m.mtime, m.uid, m.gid, m.uname, m.gname) == (42, 0, 0, "", "")
        assert m.mode == (0o755 if m.isdir() else 0o644)


def test_a_directory_with_no_index_is_refused(tmp_path):
    (tmp_path / "html").mkdir()
    with pytest.raises(SystemExit, match="no index.html"):
        docs_pack.pack(tmp_path / "html", tmp_path / "out", "1.2.3", epoch=0)
    assert not (tmp_path / "out" / "build-unit-docs-1.2.3.tar.gz").exists()
