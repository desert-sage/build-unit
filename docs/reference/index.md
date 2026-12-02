<!-- SPDX-FileCopyrightText: 2026 Dan Finster and the Desert Sage Contributors -->
<!-- SPDX-License-Identifier: BSD-4-Clause OR AGPL-3.0-or-later -->

# The build-unit Reference

## build-unit

build-unit is a build system for deterministic, repeatable and auditable builds, run concurrently across hosts and platforms. Its command is `build`, and its buildfiles are written in DS.

*(Source: pyproject.toml)*

## Desert Sage

DS is the short form of Desert Sage, the language a buildfile is written in.

*(Spec: [LSCO.1.13])*

## What this book covers

This book covers build-unit as shipped: the `build` command and its options, its configuration and environment, the state it keeps on disk, its diagnostics, the buildfile model and step sugar, the scheduler's schemas, rules and services, and the contract a partner implements.

## Covered elsewhere

The DS language is [The DS Author's Reference](inv:author:std:doc#index). The normative definition of DS is [The DS Specifications](inv:specs:std:doc#README).

## Installing

Installing begins at [Installing](running/installing.md).

## Reading an entry

An entry is a signature or syntax, a one-sentence definition, its behaviour, at most one fragment, and a citation. A citation names a shipped source file of build-unit, relative to its repository root, or a clause of the DS specification, written `[LSCO.1.13]`.

## Contents

```{tableofcontents}
```
