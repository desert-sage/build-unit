<!-- SPDX-FileCopyrightText: 2026 Dan Finster and the Desert Sage Contributors -->
<!-- SPDX-License-Identifier: BSD-4-Clause OR AGPL-3.0-or-later -->

# Step sugar

## Sugar blocks

A shorter form of a buildfile's rules, which `build` expands to DS before compiling.

A sugar block begins at a line whose first word, at column 0, is one of `step`, `extend`, `each`, `table`, `param`, `fileset`, `graph`, `buildunit` and `imports`, and runs to the next line at column 0. Every other line is DS and is kept as written, so a buildfile with no sugar block expands to itself. Indentation is spaces. `--expand` prints the expansion ([Expanding step sugar](../running/inspecting.md#expanding-step-sugar)). A build of a buildfile with sugar records its SHA-256 and the expander's version as `Provenance` facts of kind `source`.

*(Source: build_unit/expand.py, build_unit/cli.py)*

## Tokens

A sugar line is words separated by spaces.

A word in double quotes may hold spaces, and takes the escapes `\\`, `\"`, `\n`, `\t`, `\r`, `\0`, `\xHH`, `\uHHHH` and `\UHHHHHHHH`. A `#` at the start of a word ends the line. The text after `run` is taken as written, to the end of the line.

*(Source: build_unit/expand.py)*

## Templates

**`{name}`**, **`{row.field}`**, **`{{`**, **`}}`**

The places in a word that take a value when the build runs.

`{name}` is the value of the parameter `name`, which a `param` in the same file declares. `{row.field}` is a slot of the row an enclosing `each` binds. `{{` and `}}` are a literal brace, as an [argument token](model.md#argument-tokens) is written.

*(Source: build_unit/expand.py)*

## step

**`step ID [when NAME | unless NAME]...`**

A step, and the outputs, inputs and settings its keyword lines give it.

`ID` is the step's id. With `when NAME`, the step exists only when the build is given `-D NAME`; with `unless NAME`, only when it is not. The first line under the head may be a docstring, a quoted word or a `"""` string over one or more lines; it is the docstring of every rule the step expands to. The keyword lines are indented under the head:

| Keyword | Arguments | Gives the step |
|---|---|---|
| `run` | the command, to the end of the line | its `argv`. Required, once. |
| `tool` | one word | its `tool`. Once. Without it, the tool is the command's first word. |
| `require` | one or more tokens | its `require`. Once. |
| `effect` | `pure` or `external` | its `effect`. Once. |
| `reads` | one or more items | a `Consumes` for each item. |
| `makes` | one or more names, or `NAME = PATH` | an `Output` for each name, at the path of the same name, or `NAME` at `PATH`. |
| `stamp` | none | a `Stamp`, and, without `makes`, an output named by the step's id. Once. |
| `env` | one `NAME=VALUE` word | an `Env`. |
| `cwd` | one directory | a `Workdir`. Once. |
| `stdout`, `stderr` | one output name | a `Capture` of that stream. Once each. |
| `report` | a format and an output name | a `Report`. |

An item of `reads` is a product name; a word holding `*`, `?` or `[`, which becomes a `Glob` and a `Consumes` of each file it matches; `glob PATTERN`, the same with the pattern written apart; or `@NAME`, every member of the [fileset](#fileset) `NAME`. An item `@NAME/<path>`, with a `/`, is a file in a [named root](../running/remote.md#named-roots), or a glob of its files, and a `run` line names the root's tree `{{root:NAME}}`. The facts a step expands to are [The build model](model.md).

*(Source: build_unit/expand.py)*

## extend

**`extend ID`**, **`extend every step`**, **`extend every stamp`**

Adds keyword lines to a step another block defines.

Its first line may be a docstring, as a [step](#step)'s may. `extend ID` takes `reads`, `makes`, `env`, `cwd`, `stdout`, `stderr` and `report`, and a keyword that defines a step (`run`, `tool`, `require`, `effect`, `stamp`) is refused. `extend every step` adds to every step in the graph, and `extend every stamp` to every step with a `Stamp`; both take `env`, `reads` and `report` only, accept `when NAME` and `unless NAME`, and are written at column 0 only.

*(Source: build_unit/expand.py)*

## each

**`each SCHEMA VAR [when NAME | unless NAME]... [where EXPR]`**, **`each glob PATTERN VAR`**

Repeats the blocks indented under it once for each fact of `SCHEMA`, or once for each file `PATTERN` matches.

`VAR` names the row, and `{VAR.field}` reads a slot of it. `where EXPR` is a DS condition on the row. In `each glob`, the row is the file's `GlobMatch`, with the slots `name`, `stem`, `dir` and `ext`, and `where` is not taken. The body holds `step`, `extend` and `row` blocks, and `with` lines before them.

*(Source: build_unit/expand.py)*

## with

**`with [no] SCHEMA VAR [where EXPR]`**

A further fact the rows of an enclosing `each` are joined with, or, with `no`, one they must not match.

`with` lines come before the blocks of the `each`, and apply to every block after them. The slots of a `with` row are read as `{VAR.field}`; a `with no` row binds nothing a template can read.

*(Source: build_unit/expand.py)*

## row

**`row SCHEMA`**

Inside `each`, emits one fact of `SCHEMA` per row, with the slots its indented lines set.

Each line is a slot name and its value. A slot set twice is refused.

*(Source: build_unit/expand.py)*

## table

**`table SCHEMA`**

A schema and its facts, written as rows.

The first line under the head may be a docstring. The next line names the columns, and each further line is one row, a word per column. A schema `table` declares itself has a `String` slot per column, a `key` slot unless the column is written `NAME:mutable`, and the docstring. A table for a schema the buildfile declares in DS names exactly that schema's slots, all `String`, and carries no docstring. Each row becomes a fact of the schema.

*(Source: build_unit/expand.py)*

## param

**`param NAME = VALUE [prefix VALUE] [suffix VALUE]`**

A build parameter with a default: a [`ParamDefault`](../running/variants.md#defaults), read in templates as `{NAME}`.

A template reads a parameter only once a `param` in the same file declares it.

*(Source: build_unit/expand.py)*

## fileset

**`fileset NAME`**

A named list of `reads` items, used as `@NAME`.

Each indented line holds members: product names, glob patterns and `@OTHER`, another fileset. A fileset that no `reads` uses is refused, and so is one that includes itself.

*(Source: build_unit/expand.py)*

## graph

**`graph concurrent`**, **`graph isolated`**

Declares the graph [`Concurrent`](../running/concurrency.md#concurrent-graphs) or [`Isolated`](../running/variants.md#isolated-graphs). Each may appear once.

*(Source: build_unit/expand.py)*

## buildunit

**`buildunit NAME`**

A named scope for the parameters and tables written inside it.

The body holds `param`, `step`, `extend`, `each`, `table` and `graph` blocks, at the body's indentation. A `param` inside is the buildunit's own: it is named `NAME.PARAM` in the `Parameter`, `ParamDefault` and `Cfg` facts, and a `param` with no `= VALUE` is required. Step ids are not scoped. A buildunit's steps exist only when its required parameters are bound.

*(Source: build_unit/expand.py)*

## imports

**`imports`**

Binds the parameters of buildunits.

Each line names a buildunit, and the lines indented under it give `PARAM VALUE` for its parameters. A required parameter the binding does not give is refused.

*(Source: build_unit/expand.py)*

## Reserved names

The expander names its rules `sugar__<buildfile>__<n>`, and refuses a DS rule whose name begins `sugar__`. A row variable may not begin `bu_`.

*(Source: build_unit/expand.py)*
