# SPDX-FileCopyrightText: 2026 Dan Finster and the Desert Sage Contributors
# SPDX-License-Identifier: BSD-4-Clause OR AGPL-3.0-or-later
"""Dispatch order.

A step is dispatched after the steps that produce its inputs. These pin that
order on a miniature of libds's shape (codegen -> compiles -> partial-link ->
archive), driven through pyds, so they need no toolchain: codegen before any
compile, the partial-link after all its members, the archive last, and the
build completes.
"""
import pytest

# A miniature of the libds shape: one codegen step emitting two generated
# sources, three compiles (two generated + one plain), a partial-link over the
# three objects, and an archive over the combined object.
SUBSET = """
rule gen:
    BuildRequested
->
    emit Step     logical id: "gen" tool: "protoc" argv: "protoc a.proto"
    emit Output   logical name: "a.pb.c" step: "gen" pathname: "a.pb.c"
    emit Output   logical name: "b.pb.c" step: "gen" pathname: "b.pb.c"
    emit Consumes logical step: "gen" product: "a.proto"

schema Obj scope logical:
    obj: String key
    src: String key
rule sources:
    BuildRequested
->
    emit Obj logical obj: "a.pb.o" src: "a.pb.c"
    emit Obj logical obj: "b.pb.o" src: "b.pb.c"
    emit Obj logical obj: "main.o"  src: "main.c"
rule compile:
    Obj o
->
    emit Step     logical id: o.obj tool: "cc" argv: "cc -c {o.src}"
    emit Output   logical name: o.obj step: o.obj pathname: o.obj
    emit Consumes logical step: o.obj product: o.src

rule combine:
    BuildRequested
->
    emit Step     logical id: "grp.o" tool: "ld" argv: "ld -r -o grp.o a.pb.o b.pb.o main.o"
    emit Output   logical name: "grp.o" step: "grp.o" pathname: "grp.o"
    emit Consumes logical step: "grp.o" product: "a.pb.o"
    emit Consumes logical step: "grp.o" product: "b.pb.o"
    emit Consumes logical step: "grp.o" product: "main.o"

rule archive:
    BuildRequested
->
    emit Step     logical id: "lib.a" tool: "ar" argv: "ar rcs lib.a grp.o"
    emit Output   logical name: "lib.a" step: "lib.a" pathname: "lib.a"
    emit Consumes logical step: "lib.a" product: "grp.o"
"""


def test_subset_graph_dispatch_order(sched):
    s = sched(SUBSET).run("lib.a", leaves=["a.proto", "main.c", "protoc", "cc", "ld", "ar"])
    order = s.dispatch_order
    assert s.build_ok("lib.a"), "subset build did not complete"

    def idx(step):
        assert step in order, f"{step} never dispatched; order={order}"
        return order.index(step)

    # codegen precedes the compiles that consume its generated sources
    assert idx("gen") < idx("a.pb.o")
    assert idx("gen") < idx("b.pb.o")
    # the partial-link follows every one of its members
    assert idx("grp.o") > max(idx("a.pb.o"), idx("b.pb.o"), idx("main.o"))
    # the archive is dispatched last
    assert idx("lib.a") == len(order) - 1, f"archive not last; order={order}"

# Order is read from the record, by step name, not from rendered command
# lines, so it does not depend on how a recipe is written.
