# SPDX-FileCopyrightText: 2026 Dan Finster and the Desert Sage Contributors
# SPDX-License-Identifier: BSD-4-Clause OR AGPL-3.0-or-later
"""`build.manifest` and `build.pack`, the builtins.

A release's final step is `tool: "build.manifest"`, a tool build-unit runs
itself rather than spawning: its input is build-unit's Product table, and the
digests it writes are the ones the build recorded, so the manifest cannot
disagree with the `.buildstate`.

Pinned here:

1. **`exec.run` does not spawn it.** The step's argv is `builds/SHA256SUMS
   builds/manifest.json 1.0.0`, arguments with no command.
2. **The tool leaf resolves.** `build.manifest` is not a file and not on
   `$PATH`; its builtin Product keeps it from landing as `Unsatisfiable`.
"""
import json
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "build_unit"))
from build_unit import effects                                    # noqa: E402
from build_unit.progress import Progress                          # noqa: E402


def test_a_builtin_leaf_has_a_versioned_identity():
    """It is in the step key like a compiler's digest, so it moves when the
    implementation does."""
    got = effects.builtin_digest("build.manifest")
    assert len(got) == 64 and got == effects.builtin_digest("build.manifest")
    assert got != effects.builtin_digest("build.pack"), \
        "two builtins must not share an identity"
    # It folds effects.py, which is where the behaviour lives.
    assert got != effects.builtin_digest("build.manifest" + "\0")


def test_the_prefix_is_what_cli_and_effects_agree_on():
    """cli.py routes leaves by this prefix and effects.py dispatches tools by
    it: one constant."""
    assert effects.BUILTIN_PREFIX == "build."


@pytest.fixture
def manifest(tmp_path, monkeypatch):
    """Drive `_manifest` directly with a hand-built tape.

    Direct rather than through a whole build: what is under test is the
    projection and the byte format. The Deferred's `work` is called as the
    session calls it.
    """
    class _Rel:
        def __init__(self, rows): self._rows = rows
        def where(self, **kw):
            return [r for r in self._rows
                    if all(getattr(r, k, None) == v for k, v in kw.items())]
        def one(self, **kw):
            hits = self.where(**kw)
            return hits[0] if hits else None

    class _F:
        def __init__(self, **slots):
            self.slots = slots
            for k, v in slots.items():
                setattr(self, k, v)

    def build(consumed, products, version="1.2.3", commit=None,
              outputs=(), carries=()):
        tape = {
            "Consumes": _Rel([_F(step="m", product=c) for c in consumed]),
            "Product": _Rel([_F(name=n, pathname=p, digest=d)
                             for n, p, d in products]),
            "Output": _Rel([_F(name=n, step=s) for n, s in outputs]),
            "Provenance": _Rel([_F(kind="carry", subject=s, attr=a, val=v)
                                for s, a, v in carries]),
        }

        class _S:
            variant = ""
            progress = Progress(enabled=False)
        sess = _S()
        sess.tape = tape
        monkeypatch.setattr(effects, "_finish",
                            lambda *a, **k: None, raising=False)
        argv = f"builds/SHA256SUMS builds/manifest.json {version}"
        if commit is not None:
            argv += f" {commit}"
        d = effects._manifest(sess, "m", argv, tmp_path, "key")
        rc = d.work()
        return rc, tmp_path / "builds/SHA256SUMS", tmp_path / "builds/manifest.json"
    return build


def test_the_digests_are_the_RECORDED_ones_not_a_rehash(manifest, tmp_path):
    """The file on disk says one thing and the Product table another; the
    manifest reports the table.
    """
    art = tmp_path / "builds" / "ds-libds-1.2.3-linux-glibc-amd64.tar.gz"
    art.parent.mkdir(parents=True, exist_ok=True)
    art.write_bytes(b"the bytes on disk")
    recorded = "f" * 64

    rc, sums, js = manifest(
        ["tarball"],
        [("tarball", "builds/ds-libds-1.2.3-linux-glibc-amd64.tar.gz", recorded)])
    assert rc == 0
    assert recorded in sums.read_text(), \
        "the manifest re-hashed the file instead of projecting the record"


def test_sha256sums_is_the_sha256sum_dash_c_format(manifest, tmp_path):
    """`<digest>  <basename>` — TWO spaces, and the basename, not the path.
    `sha256sum -c` is the consumer and it is picky about both."""
    for name in ("a.tar.gz", "b.tar.gz"):
        p = tmp_path / "builds" / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(b"x")
    rc, sums, _ = manifest(["a", "b"],
                           [("a", "builds/a.tar.gz", "a" * 64),
                            ("b", "builds/b.tar.gz", "b" * 64)])
    lines = sums.read_text().splitlines()
    assert lines == [f"{'a' * 64}  a.tar.gz", f"{'b' * 64}  b.tar.gz"]


def test_artifacts_are_sorted_by_basename(manifest, tmp_path):
    """Sorted, so the file is stable across runs whatever order the tape
    yields Consumes in."""
    for name in ("zeta.tar.gz", "alpha.tar.gz"):
        p = tmp_path / "builds" / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(b"x")
    _, sums, js = manifest(["z", "a"],
                           [("z", "builds/zeta.tar.gz", "1" * 64),
                            ("a", "builds/alpha.tar.gz", "2" * 64)])
    assert [ln.split("  ")[1] for ln in sums.read_text().splitlines()] == \
        ["alpha.tar.gz", "zeta.tar.gz"]
    assert [a["name"] for a in json.loads(js.read_text())["artifacts"]] == \
        ["alpha.tar.gz", "zeta.tar.gz"]


def test_manifest_json_carries_version_digest_and_size(manifest, tmp_path):
    art = tmp_path / "builds" / "one.tar.gz"
    art.parent.mkdir(parents=True, exist_ok=True)
    art.write_bytes(b"0123456789")
    _, _, js = manifest(["o"], [("o", "builds/one.tar.gz", "c" * 64)],
                        version="9.9.9")
    doc = json.loads(js.read_text())
    assert doc["version"] == "9.9.9"
    assert doc["artifacts"] == [
        {"name": "one.tar.gz", "digest": "c" * 64, "bytes": 10}]


def test_a_product_without_a_digest_is_skipped(manifest, tmp_path):
    """Only products having BOTH a pathname and a digest are kept. A handle
    that resolves to products on another host has neither, and gets no row."""
    art = tmp_path / "builds" / "real.tar.gz"
    art.parent.mkdir(parents=True, exist_ok=True)
    art.write_bytes(b"x")
    _, sums, _ = manifest(
        ["real", "handle", "nopath"],
        [("real", "builds/real.tar.gz", "d" * 64),
         ("handle", "builds/absent.tar.gz", ""),      # no digest
         ("nopath", "", "e" * 64)])                   # no pathname
    assert sums.read_text().splitlines() == [f"{'d' * 64}  real.tar.gz"]


def test_an_unknown_builtin_fails_by_name(tmp_path):
    """A `build.*` tool that is no builtin fails naming it, rather than falling
    through to exec and reporting the step's first argument as not
    executable."""
    class _S:
        variant = ""
        tape = {}
    with pytest.raises(effects.EffectError, match="build.nope"):
        effects._builtin(_S(), "s", "build.nope", "args", tmp_path, "k")


def test_the_unknown_builtin_message_names_the_builtins_and_the_stamp(tmp_path):
    """The message names the builtins there are, and that a check is a step
    declared as a stamp."""
    class _S:
        variant = ""
        tape = {}
    with pytest.raises(effects.EffectError) as exc:
        effects._builtin(_S(), "s", "build.nope", "args", tmp_path, "k")
    msg = str(exc.value)
    assert "build.manifest and build.pack" in msg and "stamp" in msg, msg


def test_manifest_refuses_an_argv_that_is_not_sums_json_version(tmp_path):
    class _S:
        variant = ""
        tape = {}
    with pytest.raises(effects.EffectError, match="SUMS JSON VERSION"):
        effects._manifest(_S(), "m", "only-two args", tmp_path, "k")


# ── build.pack ───────────────────────────────────────────────────────────────

@pytest.fixture
def pack(tmp_path, monkeypatch):
    """Drive `_pack` directly, same shape as the `manifest` fixture above."""
    class _Rel:
        def __init__(self, rows): self._rows = rows
        def where(self, **kw):
            return [r for r in self._rows
                    if all(getattr(r, k, None) == v for k, v in kw.items())]
        def one(self, **kw):
            hits = self.where(**kw)
            return hits[0] if hits else None

    class _F:
        def __init__(self, **slots):
            self.slots = slots
            for k, v in slots.items():
                setattr(self, k, v)

    def build(consumed, products, out="builds/bundle.tar.gz"):
        tape = {
            "Consumes": _Rel([_F(step="p", product=c) for c in consumed]),
            "Product": _Rel([_F(name=n, pathname=pn, digest=d)
                             for n, pn, d in products]),
        }

        class _S:
            variant = ""
            progress = Progress(enabled=False)
        sess = _S()
        sess.tape = tape
        monkeypatch.setattr(effects, "_finish", lambda *a, **k: None,
                            raising=False)
        d = effects._pack(sess, "p", out, tmp_path, "key")
        return d.work(), tmp_path / out
    return build


def _members(archive):
    """(name, mode, uid, gid, mtime, uname, gname) for each member."""
    import tarfile
    with tarfile.open(archive) as tf:
        return [(m.name, m.mode, m.uid, m.gid, m.mtime, m.uname, m.gname)
                for m in tf.getmembers()]


def test_two_packs_of_one_input_are_byte_identical(pack, tmp_path):
    """Two runs produce the same tarball, so an archive compares across
    machines and across time."""
    src = tmp_path / "builds" / "a.txt"
    src.parent.mkdir(parents=True, exist_ok=True)
    src.write_bytes(b"contents")

    rc1, out1 = pack(["a"], [("a", "builds/a.txt", "d" * 64)],
                     out="builds/one.tar.gz")
    first = out1.read_bytes()
    rc2, out2 = pack(["a"], [("a", "builds/a.txt", "d" * 64)],
                     out="builds/two.tar.gz")
    assert rc1 == 0 and rc2 == 0
    assert first == out2.read_bytes(), "two packs of one input differed"


def test_the_member_metadata_is_v1s_and_carries_nothing_about_this_machine(
        pack, tmp_path):
    """mode 0644, uid/gid 0, mtime 0, empty uname/gname, BASENAME arcname.

    Each would otherwise differ between a container running as root and a
    bare host running as its ssh user.
    """
    src = tmp_path / "deep" / "nested" / "thing.bin"
    src.parent.mkdir(parents=True, exist_ok=True)
    src.write_bytes(b"x" * 700)          # >512 so padding is exercised

    rc, out = pack(["t"], [("t", "deep/nested/thing.bin", "a" * 64)])
    assert rc == 0
    assert _members(out) == [("thing.bin", 0o644, 0, 0, 0, "", "")], _members(out)


def test_the_payload_survives_the_round_trip(pack, tmp_path):
    """The bytes are right, not only stable: 700 bytes is not a multiple of
    512, so a miscomputed padding fails."""
    import tarfile
    src = tmp_path / "a.bin"
    src.write_bytes(bytes(range(256)) * 3)          # 768 bytes
    rc, out = pack(["a"], [("a", "a.bin", "b" * 64)])
    assert rc == 0
    with tarfile.open(out) as tf:
        got = tf.extractfile("a.bin").read()
    assert got == bytes(range(256)) * 3


def test_members_are_sorted_by_basename_not_by_fact_order(pack, tmp_path):
    """Members are sorted, so two runs agree whatever the fact iteration
    order."""
    for name in ("zebra.txt", "alpha.txt", "middle.txt"):
        (tmp_path / name).write_bytes(name.encode())
    rc, out = pack(
        ["z", "a", "m"],
        [("z", "zebra.txt", "1" * 64),
         ("a", "alpha.txt", "2" * 64),
         ("m", "middle.txt", "3" * 64)])
    assert rc == 0
    assert [m[0] for m in _members(out)] == ["alpha.txt", "middle.txt", "zebra.txt"]


def test_a_product_with_no_recorded_digest_is_skipped(pack, tmp_path):
    """As `build.manifest` does: a handle that resolves to products on another
    host is skipped, so SHA256SUMS lists what the archive holds."""
    (tmp_path / "real.txt").write_bytes(b"real")
    rc, out = pack(["real", "handle"],
                   [("real", "real.txt", "c" * 64),
                    ("handle", "elsewhere.whl", "")])
    assert rc == 0
    assert [m[0] for m in _members(out)] == ["real.txt"]


def test_a_missing_input_fails_rather_than_writing_a_short_archive(pack, tmp_path):
    """An unreadable input fails the pack, rather than leaving a valid
    archive missing a file."""
    (tmp_path / "here.txt").write_bytes(b"here")
    rc, _out = pack(["here", "gone"],
                    [("here", "here.txt", "e" * 64),
                     ("gone", "not-on-disk.txt", "f" * 64)])
    assert rc == 1, "a missing input was packed as success"


def test_the_gzip_header_carries_no_timestamp_or_filename(pack, tmp_path):
    """GzipFile writes `time.time()` into the header unless given mtime, so
    the header's fields are read directly: the tar-level assertions above
    cannot see them."""
    import struct
    (tmp_path / "a.txt").write_bytes(b"a")
    rc, out = pack(["a"], [("a", "a.txt", "9" * 64)])
    assert rc == 0
    head = out.read_bytes()[:10]
    assert head[:2] == b"\037\213", "not a gzip stream"
    mtime = struct.unpack("<I", head[4:8])[0]
    assert mtime == 0, f"gzip header carries a timestamp: {mtime}"
    assert head[3] & 0x08 == 0, "gzip header carries the output filename"


def test_manifest_json_carries_the_release_commit(manifest, tmp_path):
    """The commit is a fourth argument: build-unit folds a step's command
    into its key, so two commits are two steps, and a warm store never answers
    with a manifest naming an earlier commit.
    """
    (tmp_path / "a.tar.gz").write_bytes(b"a")
    sha = "1" * 40
    rc, _sums, js = manifest(["a"], [("a", "a.tar.gz", "a" * 64)], commit=sha)
    assert rc == 0
    assert json.loads(js.read_text())["commit"] == sha


def test_no_commit_argument_means_no_commit_KEY(manifest, tmp_path):
    """Absent, not empty: a `"commit": ""` would satisfy a reader checking
    for the key and tell it nothing. The field is a commit or not there.
    """
    (tmp_path / "a.tar.gz").write_bytes(b"a")
    rc, _sums, js = manifest(["a"], [("a", "a.tar.gz", "a" * 64)])
    assert rc == 0
    assert "commit" not in json.loads(js.read_text())


# ── built_at: the revision each asset's bytes were built at

_X = "1111111111111111111111111111111111111111"
_Y = "2222222222222222222222222222222222222222"
_Z = "3333333333333333333333333333333333333333"


def test_without_a_commit_there_is_no_built_at(manifest, tmp_path):
    (tmp_path / "a.tar.gz").write_bytes(b"a")
    rc, _, jsonp = manifest(["a"], [("a", "a.tar.gz", "d" * 64)])
    assert rc == 0
    data = json.loads(jsonp.read_text())
    assert "built_at" not in data["artifacts"][0]


def test_a_ran_or_reused_asset_was_built_at_the_commit(manifest, tmp_path):
    (tmp_path / "a.tar.gz").write_bytes(b"a")
    rc, _, jsonp = manifest(["a"], [("a", "a.tar.gz", "d" * 64)], commit=_Y,
                            outputs=[("a", "build-a")])
    assert rc == 0
    data = json.loads(jsonp.read_text())
    assert data["commit"] == _Y
    assert data["artifacts"][0]["built_at"] == _Y


def test_a_carried_asset_was_built_at_the_revision_it_came_from(manifest, tmp_path):
    (tmp_path / "a.tar.gz").write_bytes(b"a")
    (tmp_path / "b.tar.gz").write_bytes(b"b")
    rc, _, jsonp = manifest(
        ["a", "b"], [("a", "a.tar.gz", "d" * 64), ("b", "b.tar.gz", "e" * 64)],
        commit=_Y, outputs=[("a", "build-a"), ("b", "build-b")],
        carries=[("build-a", "from", _X), ("build-a", "to", _Y)])
    assert rc == 0
    by = {r["name"]: r["built_at"] for r in json.loads(jsonp.read_text())["artifacts"]}
    assert by == {"a.tar.gz": _X, "b.tar.gz": _Y}


def test_a_carry_chain_that_does_not_reach_the_commit_is_refused(manifest, tmp_path):
    """The one refusal: the manifest names Y, the asset was carried to Z. Raised
    before a byte is written, by the step, naming the asset and both commits."""
    (tmp_path / "a.tar.gz").write_bytes(b"a")
    with pytest.raises(effects.EffectError) as e:
        manifest(["a"], [("a", "a.tar.gz", "d" * 64)], commit=_Y,
                 outputs=[("a", "build-a")],
                 carries=[("build-a", "from", _X), ("build-a", "to", _Z)])
    msg = str(e.value)
    assert "a.tar.gz" in msg and _Z[:12] in msg and _Y[:12] in msg
    assert not (tmp_path / "builds/manifest.json").exists()


# ── the commit from a consumed file: `@PATH` ───────────────
#
# As an argument the commit is a build-wide `-D`, which is in every step's
# key. Read from a file the manifest step consumes, it is in that step's key
# alone.

def _commit_file(tmp_path, text):
    p = tmp_path / "builds" / "commit"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text)
    return ("commit", "builds/commit", "c" * 64)


def test_the_file_form_writes_what_the_argv_form_does(manifest, tmp_path):
    """Same commit, same bytes: the file is where the commit comes from, and it
    is no asset of the release, so it is in neither SHA256SUMS nor the artifact
    list."""
    (tmp_path / "a.tar.gz").write_bytes(b"a")
    asset = ("a", "a.tar.gz", "d" * 64)
    rc, sums, js = manifest(["a"], [asset], commit=_Y, outputs=[("a", "build-a")])
    assert rc == 0
    by_argv = (sums.read_bytes(), js.read_bytes())
    sums.unlink()
    js.unlink()

    commit = _commit_file(tmp_path, _Y + "\n")
    rc, sums, js = manifest(["a", "commit"], [asset, commit], commit="@builds/commit",
                            outputs=[("a", "build-a")])
    assert rc == 0
    assert (sums.read_bytes(), js.read_bytes()) == by_argv
    assert json.loads(js.read_text())["commit"] == _Y


def test_the_file_may_be_named_by_its_product(manifest, tmp_path):
    (tmp_path / "a.tar.gz").write_bytes(b"a")
    commit = _commit_file(tmp_path, _Y + "\n")
    rc, _, js = manifest(["a", "commit"], [("a", "a.tar.gz", "d" * 64), commit],
                         commit="@commit")
    assert rc == 0 and json.loads(js.read_text())["commit"] == _Y


def test_a_file_that_is_not_a_commit_is_refused(manifest, tmp_path):
    (tmp_path / "a.tar.gz").write_bytes(b"a")
    for text in ("main\n", _Y[:39] + "\n", _Y + "x\n", "\n", _Y + "\n\n"):
        commit = _commit_file(tmp_path, text)
        with pytest.raises(effects.EffectError, match="not a commit"):
            manifest(["a", "commit"], [("a", "a.tar.gz", "d" * 64), commit],
                     commit="@builds/commit")
        assert not (tmp_path / "builds/manifest.json").exists()


def test_a_file_the_step_does_not_consume_is_refused(manifest, tmp_path):
    """Read without being declared, the file would not be in the step's key, and
    a warm store could answer a new commit with an old commit's manifest."""
    (tmp_path / "a.tar.gz").write_bytes(b"a")
    _commit_file(tmp_path, _Y + "\n")
    with pytest.raises(effects.EffectError, match="not one of the step's consumed Products"):
        manifest(["a"], [("a", "a.tar.gz", "d" * 64)], commit="@builds/commit")
    assert not (tmp_path / "builds/manifest.json").exists()


def test_built_at_and_the_carry_check_mean_the_same_from_a_file(manifest, tmp_path):
    (tmp_path / "a.tar.gz").write_bytes(b"a")
    (tmp_path / "b.tar.gz").write_bytes(b"b")
    commit = _commit_file(tmp_path, _Y + "\n")
    rc, _, js = manifest(
        ["a", "b", "commit"],
        [("a", "a.tar.gz", "d" * 64), ("b", "b.tar.gz", "e" * 64), commit],
        commit="@builds/commit", outputs=[("a", "build-a"), ("b", "build-b")],
        carries=[("build-a", "from", _X), ("build-a", "to", _Y)])
    assert rc == 0
    by = {r["name"]: r["built_at"] for r in json.loads(js.read_text())["artifacts"]}
    assert by == {"a.tar.gz": _X, "b.tar.gz": _Y}
    (tmp_path / "builds/manifest.json").unlink()
    with pytest.raises(effects.EffectError, match="carry chain"):
        manifest(["a", "commit"], [("a", "a.tar.gz", "d" * 64), commit],
                 commit="@builds/commit", outputs=[("a", "build-a")],
                 carries=[("build-a", "from", _X), ("build-a", "to", _Z)])
