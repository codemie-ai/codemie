# EPMCDME-12619 Implementation Plan

**Goal:** Item and file text must not affect context-variable resolution in `AgentNode.get_task`, and each resolution is traceable in the log.

**Spec:** `docs/superpowers/tasks/2026-12-04-EPMCDME-12619/spec.md`. Commit per task using the repository's existing convention. Do not touch `dynamic_value_utils.py` semantics, `tool_node.py`, or the shared-context race (NG1-NG5).

Tests go in `tests/codemie/workflows/test_agent_node_context.py`, reusing the TC_ANC fixtures and AgentNode construction (L157-197).

## Task 1 — Render the task template before appending item and file lines

**Files:** `src/codemie/workflows/nodes/agent_node.py:128-146` (modify), `tests/codemie/workflows/test_agent_node_context.py` (add)

- [ ] Write tests first. Setup: `resolve_dynamic_values_in_prompt=True`, `current_task_key` set, task `"Hello {{name}} {{other}}"`, context store `{name: "Ann", other: "Bob"}`. Define one module-level list `HOSTILE_TEXTS` of `pytest.param(text, id=...)` and reuse it in every matrix below. Contents:
  - Broken syntax: `{{ x` (unclosed), `}}` stray, `{{}}`, `{{ 1 + }}`, `{{ a b }}`, `{{ foo( }}`, `{{TI: In Progress}}`, `{{{ x }}}`, `\{{ x }}`.
  - Valid but undefined or odd: `{{Applied}}`, `{{ a | nofilter }}`, `{{ a.b.c }}`.
  - Must not evaluate: `{{ 7*7 }}` (no `49` introduced), `{{ ''.__class__ }}`, `{{ ''.__class__.__mro__ }}`, `{{ range(10**9) }}`, `{{ config }}`, `{{ self }}`.
  - Block and comment tags: `{% x %}`, `{% if %}`, `{%` (unclosed), `{% endif %}` alone, `{% raw %}` and `{%- raw %}` unclosed, `{# x` unclosed, `{# x #}`.
  - Text shapes: unicode and emoji, a very long text (about 100 KB, mixed with `{{`), and multiline Jira wiki markup using `h2.`, `{code}`, `{noformat}`, `{panel}`, `[~user]`, `||table||` and a `{{` inside the code block.
- [ ] Matrix A (dict item, `{"text": <hostile>}`) and Matrix B (plain string item `<hostile>`), over all `HOSTILE_TEXTS`. Each asserts: (a) the prompt starts with `Hello Ann Bob`; (b) the item text appears verbatim after `Current task:` (the exact `str(item)` form, so for the dict case the dict's repr); (c) no exception; (d) the rendered part never contains evaluated output (`49`, `__class__`-derived text, a range). This settles the unverified `{%`/`{#` triggers (AC1, AC2, AC3).
- [ ] Matrix C (non-string and nested items): dict item with nested dict and list values holding hostile text (`{"a": {"b": "{{TI: In Progress}}"}, "c": ["{% x %}"]}`), item that is a bare list, `None`, `0`, `42`, `True`, empty string and empty dict. Same assertions (a) and (b), with the expected suffix built as `f"\nCurrent task: {item}"`. A non-dict item must not be merged into the context.
- [ ] Matrix D (file-attachment suffix): `current_task_key` unset, `file_names` holding encoded files whose names come from `HOSTILE_TEXTS` where the name is representable (skip with a reason otherwise). Assert (a), and that each `File attached: <name>` line appears verbatim after the rendered task. One more case with several files, one hostile and one plain.
- [ ] Matrix E (`resolve_dynamic_values_in_prompt=False`): over a reduced set (one from each group above, dict item and file name). Assert the prompt equals the task plus suffix with no rendering at all, so `{{name}}` stays literal in the task and the hostile text is unchanged.
- [ ] Add an AC6 test with a task ending in `\n` that asserts the prompt equals the pre-change output (blank line before `Current task:` kept). Add a test where the task itself is `-` or empty with an item present, asserting the pre-change output.
- [ ] Run the new tests and confirm that the matrix cases containing a parse-breaking or block-tag item (`{{TI: In Progress}}`, `{{ x`, `{% x %}`, `{# x` and similar) fail on current code. Record which hostile texts fail before the change, so the review can see which ones are real regressions rather than guards.
- [ ] In `get_task`, build the suffix (`Current task:` or `File attached:` lines) separately from the task. Render only the task template, keeping the `ctx.update(current_task)` merge and the `task != "-"` guard. Then append the suffix. If Jinja stripped a trailing newline from the rendered task (the original ended with `\n`), restore it before appending (AR-2). Output without markup must stay identical (TC_ANC_001-004 unedited).
- [ ] Run the new tests plus `test_agent_node_context.py`.

Test-first: yes — a dict item containing `{{TI: In Progress}}` makes `get_task` leave `{{name}}` literal on current code; the matrix test expects `Ann`, and every other hostile case is parametrized in the same tests.

## Task 2 — Log context-variable substitution per resolution

**Files:** `src/codemie/workflows/nodes/agent_node.py` (modify `get_task`, add one private helper), `tests/codemie/workflows/test_agent_node_context.py` (add)

- [ ] Plan note: confirm `codemie.workflows.contracts.jinja_analysis` can be imported from `workflows/nodes` without an import cycle (module imports only jinja2 and stdlib; check the `contracts/__init__.py` chain). If it cycles, move `extract_context_names` to a neutral module and re-export it. Reuse `extract_context_names` for names; do not write a second extractor.
- [ ] Write tests first, patching `codemie.workflows.nodes.agent_node.logger`. Resolved case: one info line with the node name, iteration number and total, the names present in the context, and an empty absent list. Missing case: `{{name}} {{ghost}}` gives one warning listing `ghost` as absent. Parse-failure case (AC5): task `"{{TI: In Progress}}"` gives a warning naming the node and iteration, and the prompt stays unrendered. Assert that values (e.g. `Ann`) are not in any log message.
- [ ] Add a small parametrized test over the broken-syntax subset of `HOSTILE_TEXTS` used as the task template: `get_task` never raises, one warning is logged, and no value appears in the log. Hostile item text must not change the log lines (same names present and absent as without it).
- [ ] In `get_task`, when resolution runs, compute names from the task template. Define present = name in the merged context, absent = not in it (AR-1). Word the line "present in context / absent from context", not "resolved". Detect a parse failure by trying `jinja2.Template(task)` (same class the renderer uses), not from an empty `extract_context_names` result. Log once through `codemie.configs.logger` with f-strings: warning when anything is absent or parsing fails, info otherwise. Take the iteration number and total from `ITERATION_NODE_NUMBER_KEY` and `TOTAL_ITERATIONS_KEY` in `state_schema` (omit when missing) and the node name from `get_node_name`.
- [ ] Add one test (AR-3 note) for an item field value holding markup: other placeholders still resolve, and the log does not claim more than "present in context". Do not change the recursive resolver.
- [ ] Run `test_agent_node_context.py`, `test_dynamic_value_resolution.py`, `test_dynamic_value_utils.py` and `test_iteration_map_reduce.py` to confirm AC6.

Test-first: yes — no substitution log line exists today, so the test asserting node name, iteration, present and absent names fails before the change.

## Negative-constraint pass

- NG1 race: no task touches the shared context store or concurrency. Honored.
- NG2 renderer semantics: no task edits `dynamic_value_utils.py`; Task 2 only adds a parse try in the node. The hostile matrix only observes behavior. Honored.
- NG3 `tool_node.py`, MCP and hedging: untouched. Honored.
- NG4 recursive context-value rendering: untouched; the Task 2 field-value test only observes it. Honored.
- NG5 `ctx.update(current_task)` mutation: kept as is. Honored.
- NG6 UI and other repos: none.
- Values never logged: Task 2 tests assert it.
- Arch-review follow-up (filing tickets for tool output and field values, AR-3) is a requester action, not a plan task.
