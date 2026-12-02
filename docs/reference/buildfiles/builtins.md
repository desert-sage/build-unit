<!-- SPDX-FileCopyrightText: 2026 Dan Finster and the Desert Sage Contributors -->
<!-- SPDX-License-Identifier: BSD-4-Clause OR AGPL-3.0-or-later -->

# Builtin tools

## Builtins

**`build.<name>`**

A step tool that `build` implements itself, in place of running a program.

A step whose `tool` is `build.pack` or `build.manifest` runs the builtin of that name, with the step's `argv` as its arguments. A builtin has no file to hash, so its identity in the step key is the SHA-256 of its name and of the `build_unit/effects.py` it is implemented in. It works from the products the step consumes, by the digests the build recorded for them, and reads nothing it does not consume. A consumed product with no recorded pathname or digest is left out. A builtin prints `  run[<step>]: build.<name> …` when it runs.

*(Source: build_unit/effects.py)*

## build.pack

**`build.pack OUT`**

Writes the products the step consumes to `OUT` as a gzip-compressed tar archive whose bytes depend only on the products.

Each product is one member, named by its basename, in basename order, with mode 0644, owner and group 0, and time 0. The gzip header holds no time and no file name. Two builds of the same products write the same bytes. `OUT` is under the [variant overlay](../running/variants.md#isolated-graphs) when there is one.

*(Source: build_unit/effects.py)*

## build.manifest

**`build.manifest SUMS JSON VERSION [COMMIT | @PATH]`**

Writes a checksum list and a JSON manifest of the products the step consumes, from the digests the build recorded.

`SUMS` gets one line per product, `<digest>  <basename>`, in basename order. `JSON` gets an object:

| Key | Value |
|---|---|
| `version` | `VERSION`. |
| `commit` | The release commit, when one is given. |
| `signed` | `false`. |
| `artifacts` | One object per product: `name` (its basename), `digest`, `bytes` (its size, or `-1` when it cannot be read), and, when a commit is given, `built_at`. |

`COMMIT` is 40 hexadecimal digits. `@PATH` takes the commit from a product the step consumes, named by its pathname or its name, holding 40 hexadecimal digits and a newline; that product is not listed. `built_at` is the commit the product's bytes were built at: the release commit, or, for a product a step [carried](../running/carry.md#carrying-an-output), the revision it was carried from. A manifest whose release commit is not the revision a carried product was carried to is refused.

*(Source: build_unit/effects.py)*
