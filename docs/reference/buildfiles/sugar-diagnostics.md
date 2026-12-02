<!-- SPDX-FileCopyrightText: 2026 Dan Finster and the Desert Sage Contributors -->
<!-- SPDX-License-Identifier: BSD-4-Clause OR AGPL-3.0-or-later -->

# Step sugar diagnostics

## The report

**`<buildfile>:<line>:<column>: BU_SUGAR_<CODE>: <message>`**

One error in a buildfile's step sugar, followed by the line it is on and a caret under the column.

The expander reports every error in the buildfile, sorted by line, column and code, before the DS compiler runs, and the build exits 1. A buildfile with a step sugar error is not compiled. `build` heads the errors `build: <buildfile> did not compile:`, and `--expand` prints them alone.

```text
build: bad.build did not compile:

bad.build:4:10: BU_SUGAR_EFFECT: `effect` is `pure` or `external`
      effect sometimes
             ^
```

*(Source: build_unit/expand.py, build_unit/cli.py)*

## Codes

Every code, and the messages raised under it, `…` standing for a value from the buildfile.

```{include} ../_generated/sugar-codes.md
```

*(Source: build_unit/expand.py)*
