<!-- SPDX-FileCopyrightText: 2026 Dan Finster and the Desert Sage Contributors -->
<!-- SPDX-License-Identifier: BSD-4-Clause OR AGPL-3.0-or-later -->

# Carry and protect

## Carrying an output

**`--revision NAME`**

Names the `-D` parameter that holds the build's git revision, and lets a step whose key misses only on that parameter take an earlier revision's outputs without running.

A step is carried from revision `X` to the build's revision `Y` when every condition holds:

- the cache index holds an entry for the step's key with `NAME` set to `X`;
- `X` is an ancestor of `Y` in the build root's git repository;
- `git diff --name-only X Y` names none of the step's source inputs and no path a [guard](#carry-guards) matches;
- the entry's outputs verify on disk.

A carried step's outputs are recorded under its new key, and the record holds a `Provenance` fact of kind `carry` for the step, with the attributes `from` (`X`), `to` (`Y`), `from_key` and `checked`. The build prints `carry[<step>] <time>: from <X>: only the revision moved, and none of the <n> changed path(s) is one of its inputs or a guard`.

The revisions a carry is looked for at are the ones earlier builds in this root ran at, newest first, kept in `.build/revisions.json`. A build with `--revision` puts its own revision at the front of that list when it starts. Without `--revision`, nothing is carried. With `--revision NAME` and no `-D NAME`, nothing is carried and `--why` says `no -D <NAME> was given, so there is nothing to carry across`.

*(Source: build_unit/carry.py, build_unit/cli.py)*

## Carry guards

**`--carry-guard GLOB`**

A path pattern whose change between two revisions forbids every carry between them.

A guard names what no step key folds, such as the definition of an image a step runs in. Patterns match the paths `git diff --name-only X Y` prints, by shell-style matching. `--carry-guard` is repeatable, and applies with `--revision`.

A guard `@NAME/GLOB` is on the [named root](remote.md#named-roots) `NAME`: it matches the paths `git diff --name-only` prints, in the root's checkout, between the commit the root was read at by the build of `X` and the commit it is read at now. Each build that names a `--revision` keeps the commits its roots were read at in `.build/revision-roots.json`. When the root's commit for `X` is not recorded there, the guard refuses the carry. A step that reads a file in a root needs no guard on it: the file's digest is in the step's key.

`--why` names what a guard refused:

```text
  out.txt  ran      parameter commit eda887d8de20… → 71a0fb34803c…; an entry built at eda887d8de20 exists, but eda887d8de20..71a0fb34803c changes other.txt
```

*(Source: build_unit/carry.py, build_unit/cli.py)*

## No carry

**`--no-carry`**

With `--revision`, carries nothing: every step whose key misses runs at the build's revision.

The build's revision is still recorded in `.build/revisions.json`, and a later build may carry from it.

*(Source: build_unit/carry.py, build_unit/cli.py)*

## Protecting outputs

**`--protect GLOB`**

An output matching `GLOB` may be reused or carried, and is never rebuilt.

A step about to run whose declared output matches a pattern, by its pathname or its name, fails without running, with exit status 1, and the build dispatches no step after it. The pathname matched is the one the output is written at, under the [variant overlay](variants.md#isolated-graphs) when there is one. `--protect` is repeatable. A dry run refuses nothing.

```text
  REFUSED[out.txt] 11:40:43: out.txt: would rebuild out.txt, which --protect 'out.*' allows only to be reused or carried
```

A step not dispatched after a refusal fails with `<step>: not run — the build stopped at <step>, which --protect refused`.

*(Source: build_unit/effects.py, build_unit/session.py, build_unit/cli.py)*
