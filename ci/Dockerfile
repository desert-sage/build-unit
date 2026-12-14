# SPDX-FileCopyrightText: 2026 Dan Finster and the Desert Sage Contributors
# SPDX-License-Identifier: BSD-4-Clause OR AGPL-3.0-or-later
#
# The CI image: a stock Python, the pinned DS substrate, and this tree.
#
# `pyds` is a native extension; its wheel is tagged `manylinux_2_39_x86_64`
# and cp312-abi3 (the `ds_lang` distribution), so it needs glibc 2.39 or later
# and CPython 3.12 or later. This is `python:3.12-slim`: Debian 13, glibc 2.41,
# CPython 3.12.15. The suite installs the published wheel into this image, with
# no toolchain, and imports it. The base is a public image, pinned by digest.
FROM python:3.12-slim@sha256:2259debdc6af85626058a15a7bf44ad6a68b8c98c9ae82a02cf5cdb92f096d47

# Never /tmp: the pip cache and pip's build directories both land in TMPDIR,
# which is pointed at a directory this image owns.
ENV PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_ROOT_USER_ACTION=ignore \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    TMPDIR=/bu-tmp
RUN mkdir -p /bu-tmp

# What the suite execs: five tests compile a real C file with `cc` and one
# archives with `ar`; without them those tests fail with exit 127.
#
# `openssh-client` is for `remote.py`: its atexit teardown runs `ssh`.
#
# `git` is for the carry (carry.py) and the slot tests (tests/test_slots.py),
# which ask a real repository about ancestry and diffs, and skip without it.
#
# `gcc` and `libc6-dev`, not `build-essential`: Debian's gcc does not depend on
# the C library's headers, and `build-essential` also pulls in make, dpkg-dev
# and documentation. `--no-install-recommends` leaves out gcc's documentation.
RUN apt-get -qq update \
 && apt-get -qq install -y --no-install-recommends \
        gcc libc6-dev binutils openssh-client git \
 && rm -rf /var/lib/apt/lists/*

# The C compiler is checked by compiling a file that includes `<stdio.h>`; the
# other tools, which the suite only execs, by presence.
RUN printf '#include <stdio.h>\nint main(void){return puts("ok")<0;}\n' > /bu-tmp/probe.c \
 && cc /bu-tmp/probe.c -o /bu-tmp/probe && /bu-tmp/probe && rm /bu-tmp/probe.c /bu-tmp/probe \
 && for t in ar ssh cp printenv echo git; do \
        command -v "$t" >/dev/null || { echo "ci/Dockerfile: no $t in this image; the suite shells out to it" >&2; exit 1; }; \
    done

# The test runner, on its own layer, outside the substrate's pin.
RUN pip install pytest

# What renders The build-unit Reference (docs.build): jupyter-book, from the
# book's own requirements. COPYed on its own, before the tree, so only an edit
# to the requirements invalidates the layer.
COPY docs/reference/requirements.txt /bu-ci/docs-requirements.txt
RUN pip install -r /bu-ci/docs-requirements.txt

# The substrate, pinned by digest (`ci/substrate.py`). COPYed on its own and
# before the tree, so the wheel download is a cached layer that only a change to
# the pin invalidates.
COPY ci/substrate.py /bu-ci/substrate.py
RUN python3 /bu-ci/substrate.py

# COPYed, not bind-mounted: the CI runner is a container that talks to the
# host's docker daemon, so a `-v` naming a path inside the runner would resolve
# against the host filesystem.
COPY . /bu
WORKDIR /bu
