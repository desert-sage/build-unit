#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 Dan Finster and the Desert Sage Contributors
# SPDX-License-Identifier: BSD-4-Clause OR AGPL-3.0-or-later
"""Install the pinned DS substrate: `pyds` and `ds_ast`, from PyPI.

    python3 ci/substrate.py

build-unit is a DS program: `loader.py` compiles a buildfile with the Mercury
`dsc` and `session.py` runs the result in a `pyds` engine. Both come in one
wheel: `pyds` carries the `dsc` it was released with at `pyds/bin/dsc`, built
from the same commit as the libds it links, so the compiler and the runtime
agree about the version series ([LDET.1.10]). `pyproject.toml` declares `pyds`
with no version bound, for a consumer installing from an index; here it is
named by URL and by digest.

Nothing here reaches a DS source tree: the wheels are the ones DS publishes on
PyPI.

The digest is checked here, with `hashlib`, on the wheels this pins, and pip
resolves the rest of their dependencies.
"""
from __future__ import annotations

import hashlib
import platform
import subprocess
import sys
import urllib.request
from pathlib import Path

# The pin: each wheel's PyPI file URL and its sha256. To move it: change
# DS_VERSION, and take every URL and digest from PyPI's JSON for that version
# (https://pypi.org/pypi/ds-lang/<version>/json, and ds-lang-ast's); the
# digests are the ones in the DS release's own SHA256SUMS. A version changed
# without its URLs and digests fails: the download does not match.
DS_VERSION = "1.1.2"
FILES = "https://files.pythonhosted.org/packages/"

# `pyds` is a native extension and its wheel carries a platform tag, so it is
# chosen by machine, from a list, so an unknown architecture fails by name here.
# The distribution is `ds-lang`, which installs the package `pyds`; its wheels
# are cp312-abi3, one per machine, on CPython 3.12 and later.
PYDS = {
    "x86_64": (f"ds_lang-{DS_VERSION}-cp312-abi3-manylinux_2_39_x86_64.whl",
               FILES + "c1/27/da4194bff5f0758ac4fbc2c2363e1c3e285b11fd21c08af0138a992987b3/",
               "a474fb605c1585d7b394d19a251d6c29ff320b52418036860cf2f7bf625a905f"),
    "aarch64": (f"ds_lang-{DS_VERSION}-cp312-abi3-manylinux_2_39_aarch64.whl",
                FILES + "ee/71/3982888f54b2ff45a81991ec56f857aa03c9487f65e4b42a794022be28de/",
                "122a1d7a8399c65d69ec4896033a99fc046a157d82979af6760c6b3ce7f0f66b"),
    "riscv64": (f"ds_lang-{DS_VERSION}-cp312-abi3-manylinux_2_39_riscv64.whl",
                FILES + "ee/e8/4837f747ee7c8a9a1d9e01ba4f0cf37a6647fbdf1f7fe3b144b0b885512b/",
                "84535673c47b02d3e1bb3717968e5dda698b7885ef937277600ac48b64d8a611"),
}

# `ds_ast`, from `ds-lang-ast` at the same version: the expander and the loader
# build the DS they compile as `ds_ast` nodes. Pure Python, so one wheel for
# every machine.
AST = (f"ds_lang_ast-{DS_VERSION}-py3-none-any.whl",
       FILES + "ba/1b/ff089f27fb620e0dfb6515998e7ccc2b8f663c66ffba1c3cd9b4ceed1a4b/",
       "1b3a2a3a046a7a0ece1b47e08f0ab2c7e0af0ac8b82a110b8238640cc955c9b5")

# Never /tmp, in a container or out of it. urllib and pip both default there.
DEST = Path(__file__).resolve().parent / ".substrate"


def fetch(name: str, base: str, want: str) -> Path:
    """Download one wheel and refuse it unless the bytes are the pinned ones."""
    out = DEST / name
    print(f"=== {name} <- {base} ===", flush=True)
    with urllib.request.urlopen(base + name, timeout=120) as r:
        body = r.read()
    got = hashlib.sha256(body).hexdigest()
    if got != want:
        raise SystemExit(
            f"substrate: {name} does not match its pin\n"
            f"  expected {want}\n  got      {got}\n"
            f"A release asset's bytes do not change. Either the pin is wrong or "
            f"the asset was replaced, and neither should be worked around here.")
    out.write_bytes(body)
    return out


def main() -> int:
    machine = platform.machine()
    if machine not in PYDS:
        raise SystemExit(
            f"substrate: no pinned pyds wheel for {machine!r} "
            f"(have: {', '.join(sorted(PYDS))})")
    DEST.mkdir(parents=True, exist_ok=True)
    wheels = [fetch(*PYDS[machine]), fetch(*AST)]
    subprocess.run([sys.executable, "-m", "pip", "install", *map(str, wheels)],
                   check=True)
    # Reported, not asserted: the digest has settled which bytes these are;
    # the version strings are what those bytes say about themselves.
    import importlib
    importlib.invalidate_caches()
    import pyds
    import ds_ast
    print("pyds", pyds.__version__, flush=True)
    print("ds_ast", ds_ast.__file__, flush=True)
    subprocess.run([pyds._dsc(), "--version"], check=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
