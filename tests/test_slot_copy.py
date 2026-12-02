# SPDX-FileCopyrightText: 2026 Dan Finster and the Desert Sage Contributors
# SPDX-License-Identifier: BSD-4-Clause OR AGPL-3.0-or-later
"""A file a slot stages in can be executed at once, while siblings stage theirs.

A graph's tests may link a binary in one slot and run it in another, so the
harness copies the binary in and a step execs it at once. The copy holds no
write descriptor in the harness process that a sibling worker forking in the
same instant could inherit, so the kernel runs it rather than refusing with
`[Errno 26] Text file busy`.
"""
import subprocess
import sys
import threading
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from build_unit import slots                                      # noqa: E402

THREADS = 8
ROUNDS = 10


def test_staged_executables_are_never_text_file_busy(tmp_path):
    src = tmp_path / "prog"
    # Large enough that a copy takes long enough for a sibling to fork inside it.
    src.write_bytes(b"#!/bin/sh\nexit 0\n" + b"#" * 2_000_000)
    src.chmod(0o755)
    errors: list[OSError] = []
    done = threading.Event()
    # A harness process is large (the engine), and every sibling is spawning
    # compilers while one worker copies.
    ballast = bytearray(256 * 1024 * 1024)  # noqa: F841

    def worker(i: int) -> None:
        for j in range(ROUNDS):
            dst = tmp_path / f"slot{i}" / f"prog{j}"
            slots.copy_file(src, dst)
            try:
                subprocess.run([str(dst)], check=True, cwd=dst.parent)
            except OSError as e:
                errors.append(e)

    def spawner() -> None:
        while not done.is_set():
            subprocess.run(["true"], cwd=tmp_path)

    spawners = [threading.Thread(target=spawner) for _ in range(THREADS)]
    threads = [threading.Thread(target=worker, args=(i,)) for i in range(THREADS)]
    for t in spawners + threads:
        t.start()
    for t in threads:
        t.join()
    done.set()
    for t in spawners:
        t.join()
    assert errors == []


def test_copy_keeps_mode_and_makes_parents(tmp_path):
    src = tmp_path / "prog"
    src.write_bytes(b"#!/bin/sh\nexit 0\n")
    src.chmod(0o755)
    dst = tmp_path / "a" / "b" / "prog"
    slots.copy_file(src, dst)
    assert dst.read_bytes() == src.read_bytes()
    assert dst.stat().st_mode & 0o777 == 0o755
