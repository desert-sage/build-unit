<!-- SPDX-FileCopyrightText: 2026 Dan Finster and the Desert Sage Contributors -->
<!-- SPDX-License-Identifier: BSD-4-Clause OR AGPL-3.0-or-later -->

# Services

## Services

The services the scheduler calls and `build` implements, with their keyword arguments.

```{include} ../_generated/services.md
```

A service gives no response: `build` answers a call by asserting facts. DS services are [Services](inv:author:std:doc#calls/services).

*(Source: build_unit/rules/scheduler.ds, build_unit/effects.py)*
