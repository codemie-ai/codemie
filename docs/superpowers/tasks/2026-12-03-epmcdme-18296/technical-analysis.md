# Technical Research

**Task**: workflow contracts simulate iteration transform
**Generated**: 2026-12-03
**Research path**: codegraph

---

## 1. Original Context

https://jiraeu.epam.com/browse/EPMCDME-18296
EPMCDME-18296 (Sub-Bug): Workflow contracts: iterated first-node transform reports missing field UNVERIFIED, not ERROR

Context: Found by QA of EPMCDME-16500 (save-time contract validation; sub-tasks EPMCDME-16503 linker, EPMCDME-16504 API). Reproduced on preview with workflow contract linking enabled.

Steps to reproduce:
1. Workflow contract linking enabled (GET /v1/config shows features:workflowContracts enabled).
2. Build workflow A: seeder (output `doc`) -> iteration source (`iter_key: items`, `include_in_iterator_context: [doc]`) -> transform `branch` as the FIRST node of the iteration (input_schema requires `missing_field`; mapping extracts only `doc`) -> after. No node produces `missing_field`.
3. POST /v1/workflows/validate with workflow A (non-saving dry run).
4. Build control workflow B: same graph without the iteration.
5. POST /v1/workflows/validate with workflow B.

Expected: A returns HTTP 400 with outcome ERROR on `branch`: "'missing_field' needed by state 'branch' is not guaranteed by the contracts: no source on the path produces it" — same as B. Per AC-9 of EPMCDME-16500 a transform does not see the iteration item; runtime agrees (transform_node.py:208 never overlays the item).

Actual: A returns HTTP 200 with outcome UNVERIFIED on `branch`: "'missing_field' needed by state 'branch' cannot be verified: a source on the path has no output contract. Sources checked: 'initial_input', 'seeder', 'source', 'iteration_item'." Control B correctly returns 400 ERROR (sources checked: 'initial_input', 'seeder').

Root cause (backend), introduced in squash commit 7d19986b8, still on main d4b35fb856:
- src/codemie/workflows/contracts/simulate.py:429-433 correctly excludes TRANSFORM from item_may_supply,
- but simulate.py:314-316 still passes the first-node arrival through mark_item_unknown (unknown_contribution=True, unknown_sources=iteration_item),
- so simulate_outcomes.py _absent returns UNVERIFIED / REASON_UNKNOWN_SOURCE_ON_PATH, and simulate.py:474 _sources lists iteration_item.

Impact: A workflow whose iterated transform requires a field nobody produces saves with only a notice and fails at runtime.
Test coverage: an automated test asserting ERROR is being added to codemie-test-harness, xfail(strict=True) until fixed.

Note also: the reported "Sources checked" includes 'source' (the iteration source node) — check whether that is correct for a transform first node or is also an artifact of the same bug.

---

## 2. Codebase Findings

### Existing Implementations

Purpose A: "A transform at the head of an iteration branch must be judged on the context store alone, because it never sees the item."
- `_Simulation._record_requirement` — `src/codemie/workflows/contracts/simulate.py:426-447`. Computes `item_may_supply = (point.first_in_iteration or point.iteration_depth > 0) and facts.effect.kind is not NodeKind.TRANSFORM` (:431-433). It only feeds `requirement_outcome(..., item_may_supply=)`, and that flag is read only for a field that is REMOVED by `Mechanism.ITERATION_FILTER` (`simulate_outcomes.py:141-142`). An absent field never reaches that branch.
- `mark_item_unknown` — `src/codemie/workflows/contracts/simulate_context.py:283-292`. Sets `unknown_contribution=True` and adds `ITERATION_ITEM_SOURCE` (`"iteration_item"`, `simulate_model.py:45`) to `unknown_sources`. Its only caller is `_Simulation._arrival` (`simulate.py:314`), on every `EdgeKind.ITERATION` edge, whatever kind the target node is. `_arrival` runs from `_fan_out` (:302) on both walks: emit and the cycle-collection walk (`emit=False`).
- `_absent` — `src/codemie/workflows/contracts/simulate_outcomes.py:154-159`. Checks in this order: `context.unknown_contribution` → UNVERIFIED/`REASON_UNKNOWN_SOURCE_ON_PATH`, then suppressions → ERROR/`REASON_WRITE_SUPPRESSED`, then ERROR/`REASON_NOT_GUARANTEED`. Called from `requirement_outcome` (:120-121) when the field is not in `context.fields`.
- `_branch_context` — `src/codemie/workflows/contracts/transitions.py:324-340`. Builds `result.iteration_context`. On a first-level whitelist it hides the non-whitelisted fields (`_hidden` → REMOVED/ITERATION_FILTER with `hidden=` the main state, :356-361). It clears `unknown_contribution`/`unknown_sources` unless the whitelist names a key the context does not model (:333-337). Before `mark_item_unknown` runs, the branch context in workflow A is therefore fully known.
- `_Simulation._provenance` / `_sources` — `simulate.py:449-474`. For a problem outcome, `sources_checked` is `join_names(*producers of every field in context.fields, context.unknown_sources)`. That includes fields with status REMOVED/hidden, because `_branch_context` keeps them in `fields`.
- Runtime, transform: `TransformNode._readable_input_context` (`src/codemie/workflows/nodes/transform_node.py:207-209`) returns the context store only, and `_extract_source_data` (:211-239) reads store/messages/user_input/state_schema, never `TASK_KEY`.
- Runtime, everyone else: `BaseNode._readable_input_context` (`src/codemie/workflows/nodes/base_node.py:412-424`) overlays `TASK_KEY` when `FIRST_STATE_IN_ITERATION`. `AgentNode` overrides it at `agent_node.py:148`. The tool node reads the item at `tool_node.py:489`.
- Runtime write, every node including transform: `BaseNode._collect_new_values` (`base_node.py:738-764`) adds the item dict (`TASK_KEY`) to the context-store update when `FIRST_STATE_IN_ITERATION`. `TransformNode` does not override it. A transform at the head of the branch therefore does not read the item, but it does write the item into the store that later branch nodes read. `FIRST_STATE_IN_ITERATION` is set in `workflow.py:884`.
- Abstract write: `apply_transition(first_state_in_iteration=...)` (`transitions.py:169-223`). Item fields are written only through `iteration_item_fields`. `simulate.py:335-341` never passes them, so the item reaches later nodes only through the `unknown_contribution` flag that `mark_item_unknown` set. `_prior_fields` (:231-247) carries it through.

Other touched code: `policy.py:132-155` holds the `MESSAGE_TEMPLATES` for `not_guaranteed`, `iteration_item_may_supply` and `unknown_source_on_path`. `policy.py:121` (`_NOT_GUARANTEED_REASONS`) and `policy.py:123` (`_REJECTING_KINDS`, where DECLARED rejects) decide the 400 vs 200 in the issue.

### Decisions Already in the Code
- The item is modelled as an unknown contribution on the branch arrival (`simulate.py:314`), not as a per-node overlay. Alternative: apply it per consumer kind at evaluation time. Recorded reason: the `mark_item_unknown` docstring "keys cannot be known at save time (AC-9)". The engine-parity test `test_only_first_iteration_node_spreads_the_item_into_context` (`test_contract_engine_parity.py:326-348`) pins that a node after the first one sees item keys as UNVERIFIED.
- The transform exclusion was placed only on the REMOVED/ITERATION_FILTER path (`simulate.py:429-433`, `simulate_outcomes.py:109-111` docstring). Reason for not covering the absent path: none found.
- Convention: the comments on the contract modules cite runtime lines (`transitions.py:181-182` cites `base_node.py:633-639`). Note that the item spread now lives at `base_node.py:752-756`.

### Task Statements Checked Against the Code
- "simulate.py:429-433 correctly excludes TRANSFORM from item_may_supply": **holds** (`simulate.py:431-433`).
- "simulate.py:314-316 still passes the first-node arrival through mark_item_unknown": **holds** (`simulate.py:313-316`, unconditional on target kind).
- "_absent returns UNVERIFIED / REASON_UNKNOWN_SOURCE_ON_PATH": **holds** (`simulate_outcomes.py:155-156`).
- "_sources lists iteration_item" (simulate.py:474): **holds**. It comes from `context.unknown_sources`.
- "transform_node.py:208 never overlays the item": **holds** for reads (`transform_node.py:207-209`). The transform still **writes** the item into the store on the first node (`base_node.py:752-756`, not overridden), so nodes after it do see item keys.
- "'source' in Sources checked — correct or artifact?": **holds as a separate cause, not the item flag**. `_branch_context` resets `unknown_sources` (`transitions.py:337`), so 'source' cannot come from there. It comes from `_sources` listing the producers of every field in `context.fields`, including the fields the whitelist hid (REMOVED/ITERATION_FILTER, e.g. `items` produced by `source`) (`simulate.py:473`, `transitions.py:331`). Whether workflow B's `source` node writes any field is **unverified** from the ticket. The ticket's exact YAML would settle it.
- "Control B correctly returns 400 ERROR": consistent with `_absent` reaching `REASON_NOT_GUARANTEED` when `unknown_contribution` is False.

### Consumers of Changed Contracts
Searched for `mark_item_unknown`, `first_in_iteration`, `ITERATION_ITEM_SOURCE`, `iteration_item_fields` and `unknown_contribution` readers.
- `mark_item_unknown`: single caller `simulate.py:314`.
- `Point.first_in_iteration` / `Arrival.first_in_iteration` (`simulate_context.py:75,116,142`): read at `simulate.py:340` (transition) and `simulate.py:432` (item_may_supply).
- `AbstractContext.unknown_contribution`: read by `_absent` (`simulate_outcomes.py:155`), `_branch_context` (`transitions.py:333`), `_prior_fields` (`transitions.py:237`) and `_merge_parts` (`simulate_context.py:228`).
- `unknown_sources`: read by `_sources` (`simulate.py:474`), `_merge_parts` (:229) and `_branch_context` (:337).
- Tests asserting `ITERATION_ITEM_SOURCE` in `sources_checked`: `test_contract_simulate.py:747,852`.

### Architecture and Layers Affected
- Save-time contract linker (`src/codemie/workflows/contracts/`): `simulate.py`, `simulate_context.py`, `simulate_outcomes.py`, `transitions.py`.
- Reached through `POST /v1/workflows/validate` and save, behind `WORKFLOW_CONTRACT_LINKING_ENABLED`.
- Runtime nodes (`workflows/nodes/`) are the behaviour the linker mirrors. They are read only.

### Integration Points
`context_rules.py` (`iteration_filter_keys`, `iteration_branch_context`) is shared between the runtime and the linker. `policy.py` maps reasons to outcomes, messages and rejection.

### Patterns and Conventions
Frozen dataclasses changed through `dataclasses.replace`. Every operation is charged through `_spend`. Reasons are string constants in `simulate_model.py`. The linker mirrors runtime behaviour and is pinned by engine-parity tests.

---

## 3. Documentation Findings

### Guides and Architecture Docs
`.ai-run/guides/workflows/langgraph-workflows.md` exists. It has no AC-9 or iteration-item content for contracts.

### Architectural Decisions
AC-9 / AC-23 of EPMCDME-16500 are cited inline (`simulate.py:429-430`, `simulate_outcomes.py:109-111`, `simulate_context.py:284`). No ADR file was found.

### Derived Conventions
Each outcome change is pinned in `test_contract_simulate.py` with a reason constant and `provenance` assertions.

---

## 4. Testing Landscape

### Existing Coverage
- `tests/codemie/workflows/validation/test_contract_simulate.py:700-880` (AC-9). It covers: agent/tool first node reading a filtered field → UNVERIFIED (:733, :751), transform first node reading a **filtered** field → ERROR/REMOVED (:769), second node → UNVERIFIED (:785, :807), and an item-only field on the first agent node → UNVERIFIED/`REASON_UNKNOWN_SOURCE_ON_PATH` with `iteration_item` in `sources_checked` (:847).
- `test_contract_engine_parity.py:303-412`: iteration dispatch parity and item spreading.
- `test_contract_policy.py:714`: the message for iteration-item-may-supply.

### Testing Framework and Patterns
pytest, with parametrize over `unknown_initial_input`. Helpers `_state`, `_needs`, `_transform`, `_schema`, `_findings`, `_row` and `_filtered_field_states` live in `test_contract_simulate.py`.

### Coverage Gaps
- A transform first node requiring a field that is **absent**, not filtered (the bug), has no test.
- No test covers what a node after a transform first node sees (the item keys the transform wrote).
- No test covers the contents of `sources_checked` for a transform first node.

---

## 5. Configuration and Environment

### Environment Variables
`WORKFLOW_CONTRACT_LINKING_ENABLED` (`src/codemie/configs/config.py:1106`, default False). `WORKFLOW_CONTRACT_RUNTIME_CHECKS_ENABLED` (:1107).

### Configuration Files
None specific.

### Feature Flags and Deployment Concerns
Linking is shown as `features:workflowContracts` on `/v1/config`. No migrations or deployment artefacts are involved.

---

## 6. Risk Indicators

- Speculative: if `mark_item_unknown` is skipped on the arrival for a transform head, the context after the transform's transition loses the unknown item contribution, but at runtime the transform does write the item into the store (`base_node.py:752-756`). Later branch nodes could then wrongly get ERROR. `test_contract_engine_parity.py:326-348` and `test_contract_simulate.py:785` guard nearby cases only.
- The arrival is built per edge, before the target's facts are known (`simulate.py:302,309-316`). The target kind is available through `_state_facts(edge.target)`, which is cached and could raise or cap.
- `_arrival` also runs on the cycle-collection walk (`emit=False`), so an iteration inside a cycle takes the same path.
- `_sources` lists producers of hidden (REMOVED/ITERATION_FILTER) fields (`simulate.py:473`). That is the 'source' entry the ticket asks about, and it is independent of the item flag. Existing tests at :747 and :852 assert on `sources_checked`.
- The runtime line cited in the `transitions.py:181-182` docstring (`base_node.py:633-639`) is stale. The item spread is at `base_node.py:752-756`.
- The test harness (codemie-test-harness) has an `xfail(strict=True)` for this case, so the fix will flip it to XPASS there.

---

## 7. Summary for Complexity Assessment

The defect is confined to the save-time contract linker in `src/codemie/workflows/contracts/`. The iteration edge marks every branch head's context as carrying the unknown item (`mark_item_unknown`, `simulate.py:314`). The transform exception was applied only to the filter-removed path (`simulate.py:431-433` → `simulate_outcomes.py:141`), not to the absent-field path (`_absent`, `simulate_outcomes.py:155`). So a transform head that needs a field nobody produces gets UNVERIFIED instead of ERROR. The change surface is one or two linker modules plus `test_contract_simulate.py`. No API, schema, migration or config changes are involved.

The code needs care in one place. The runtime transform does not read the item but does write it into the store on the first node (`base_node.py:752-756`). The unknown-item contribution must therefore not reach the transform's own evaluation, yet must still reach the nodes after it. Today one context flag carries both. The 'source' entry in "Sources checked" has a separate cause: `_sources` includes producers of whitelist-hidden fields. This is a provenance-text question, not an outcome one.

Coverage of AC-9 is dense (`test_contract_simulate.py:700-880`, engine parity tests). The exact bug case (absent field, transform head) and the node after a transform head are uncovered. There is no novel pattern and no external integration. Risk lies in regressions to neighbouring AC-9 outcomes.

---

## 8. External References

None named by the task. The Jira URL is the ticket itself, and its content is pasted in Section 1. The codemie-test-harness test is mentioned but not given a path.
