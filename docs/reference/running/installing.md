<!-- SPDX-FileCopyrightText: 2026 Dan Finster and the Desert Sage Contributors -->
<!-- SPDX-License-Identifier: BSD-4-Clause OR AGPL-3.0-or-later -->

# Installing

## The wheel

**`build_unit-<version>-py3-none-any.whl`**

build-unit is distributed as one pure-Python wheel of the distribution `build-unit`, which installs the package `build_unit`.

The wheel requires Python 3.12 or later and two distributions, `ds-lang` and `ds-lang-ast`. `ds-lang` installs the package `pyds`, the DS engine build-unit runs a buildfile in, and carries the DS compiler `dsc` build-unit compiles a buildfile with. `ds-lang-ast` installs the package `ds_ast`, in which build-unit builds the DS program it compiles.

*(Source: pyproject.toml)*

## Installing the wheel

**`pip install build_unit-<version>-py3-none-any.whl`**

Installs build-unit from a release's wheel, and `ds-lang` and `ds-lang-ast` from the package index.

The wheel is an asset of each release, beside `SHA256SUMS`, its detached signature `SHA256SUMS.asc`, and `manifest.json`. `sha256sum --ignore-missing -c SHA256SUMS`, run in the directory holding them, checks the wheel's digest before it is installed.

*(Release: build_unit-<version>-py3-none-any.whl, SHA256SUMS)*

## The build command

**`build`**

Installing the wheel installs the command `build`, which runs `build_unit.cli:main`.

```{note}
The distribution `build`, from the Python Packaging Authority, installs a command of the same name. An environment holds one `build` command, and it is the one the distribution installed last put there.
```

*(Source: pyproject.toml)*

## Running without an install

**`python3 -m build_unit`**

Runs the same `main` as the `build` command, with the same options, from a tree holding the `build_unit` package, without installing the wheel.

*(Source: build_unit/__main__.py)*

## Package data

The wheel carries the files the package reads at run time beside its Python modules:

| File | What it is |
|---|---|
| `build_unit/rules/scheduler.ds` | The scheduler every buildfile is compiled with. |
| `build_unit/rules/partner.ds` | The schemas a build and a [partner](../partners/contract.md) exchange. |
| `build_unit/dialect/build_unit.yaml` | The [dialect](../tables/dialect.md) a buildfile is compiled under. |
| `build_unit/rules/empty.build` | The graph of a run with no buildfile, beside a partner. |

*(Source: pyproject.toml, build_unit/cli.py)*
