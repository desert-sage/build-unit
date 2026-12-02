#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 Dan Finster and the Desert Sage Contributors
# SPDX-License-Identifier: BSD-4-Clause OR AGPL-3.0-or-later
"""Pack the rendered build-unit Reference as a release's docs tarball.

    python3 scripts/docs_pack.py HTML_DIR OUT_DIR VERSION

Writes `OUT_DIR/build-unit-docs-VERSION.tar.gz`: the static site docs.build
renders into HTML_DIR (`docs/reference/_build/html`), under one top-level
directory, `build-unit-docs-VERSION/`. A directory with no `index.html` is
refused.

The archive depends only on the files' contents and names: members are in
sorted order, every member's mtime is `$SOURCE_DATE_EPOCH` (0 when unset), its
owner is 0:0 with no names, a directory's mode is 0755 and a file's 0644, or
0755 when its owner may execute it, and the gzip header carries the same time
and no file name.
"""
from __future__ import annotations

import gzip
import os
import sys
import tarfile
from pathlib import Path

NAME = "build-unit-docs-{version}"


def source_date_epoch() -> int:
    raw = os.environ.get("SOURCE_DATE_EPOCH", "").strip()
    return int(raw) if raw else 0


def _member(path: Path, arcname: str, epoch: int) -> tarfile.TarInfo:
    ti = tarfile.TarInfo(arcname)
    st = path.lstat()
    ti.mtime = epoch
    ti.uid = ti.gid = 0
    ti.uname = ti.gname = ""
    if path.is_symlink():
        raise SystemExit(f"docs_pack: {path} is a symlink; a site holds files and directories")
    if path.is_dir():
        ti.type, ti.mode = tarfile.DIRTYPE, 0o755
    else:
        ti.type, ti.size = tarfile.REGTYPE, st.st_size
        ti.mode = 0o755 if st.st_mode & 0o100 else 0o644
    return ti


def pack(html: Path, out_dir: Path, version: str, epoch: int | None = None) -> Path:
    """Write the docs tarball for `version` from `html` into `out_dir`."""
    if not (html / "index.html").is_file():
        raise SystemExit(f"docs_pack: no index.html in {html}; render the book first")
    epoch = source_date_epoch() if epoch is None else epoch
    top = NAME.format(version=version)
    out_dir.mkdir(parents=True, exist_ok=True)
    out = out_dir / f"{top}.tar.gz"
    paths = sorted(p for p in html.rglob("*"))
    with open(out, "wb") as raw:
        with gzip.GzipFile(filename="", mode="wb", fileobj=raw, mtime=epoch) as gz:
            with tarfile.open(fileobj=gz, mode="w", format=tarfile.PAX_FORMAT) as tar:
                tar.addfile(_member(html, top, epoch))
                for p in paths:
                    arc = f"{top}/{p.relative_to(html).as_posix()}"
                    ti = _member(p, arc, epoch)
                    if ti.isdir():
                        tar.addfile(ti)
                    else:
                        with open(p, "rb") as fh:
                            tar.addfile(ti, fh)
    return out


def main(argv: list[str]) -> int:
    if len(argv) != 4:
        print(__doc__.strip().splitlines()[2].strip(), file=sys.stderr)
        return 2
    out = pack(Path(argv[1]), Path(argv[2]), argv[3])
    print(f"=== {out} ===")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
