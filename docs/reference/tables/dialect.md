<!-- SPDX-FileCopyrightText: 2026 Dan Finster and the Desert Sage Contributors -->
<!-- SPDX-License-Identifier: BSD-4-Clause OR AGPL-3.0-or-later -->

# The build_unit dialect

## The build_unit dialect

**`build_unit/dialect/build_unit.yaml`**

The capabilities a buildfile is compiled with.

`build` supplies the buildfile's `use build_unit` line, and the buildfile does not write it. Every capability is set, to `true` or `false`:

```{include} ../_generated/dialect.md
```

Dialects and each capability are [Dialects](inv:author:std:doc#capabilities/dialects).

*(Source: build_unit/dialect/build_unit.yaml, build_unit/loader.py)*
