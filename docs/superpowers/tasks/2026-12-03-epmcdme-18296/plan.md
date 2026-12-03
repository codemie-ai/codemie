# EPMCDME-18296 Transform Iteration Head Absent-Field Outcome Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** A transform at the head of an iteration branch that needs a field nobody produces gets ERROR, not UNVERIFIED.

**Architecture:** Today `_Simulation._arrival` marks the iteration item as an unknown contribution on the arriving context (`simulate.py:313-316`), so the transform head is evaluated as if it saw the item. Move the mark from the arrival to the point: the arrival carries the unmarked branch context (still `first_in_iteration=True`), and `_walk` builds the marked context after merge/cycle. The marked context is used for the transition of every head (runtime writes the item into the store on the first node, `base_node.py:752-756`) and for evaluation of every head except a transform (`transform_node.py:207-209` never reads it).

**Tech Stack:** Python, pytest.

**Spec:** none (requirements inline, EPMCDME-18296). Research: `technical-analysis.md` in this directory.

Commit per task using the repository's existing convention.

## Acceptance criteria

- Workflow seeder -> iteration source (`include_in_iterator_context: [doc]`) -> transform head `branch` requiring `missing_field` -> after: `branch`'s `input_schema.missing_field` is ERROR / `REASON_NOT_GUARANTEED`.
- `iteration_item` is not in that finding's `sources_checked`.
- The producers of whitelist-hidden fields (`source`) still appear in `sources_checked`; tests at `test_contract_simulate.py:747,852` unchanged and green.
- A node after a transform head that requires an item-only field stays UNVERIFIED / `REASON_UNKNOWN_SOURCE_ON_PATH`.
- Agent and tool heads keep their current outcomes.
- No API, schema, migration or config change. Code changes stay in `src/codemie/workflows/contracts/`.

## Global Constraints

- Only `src/codemie/workflows/contracts/simulate.py` changes in source; tests go in `tests/codemie/workflows/validation/test_contract_simulate.py` (AC-9 block, ~700-880).
- `mark_item_unknown`, `_sources`, `_branch_context`, `requirement_outcome` keep their signatures and behaviour.
- `transitions.py` is not touched, so its stale `base_node.py:633-639` docstring reference stays.

## Review Focus

- Nested iteration with a transform inner head: the outer item already sits in the parent store (unknown contribution carried in), so an absent field must stay UNVERIFIED. Pinned in Task 1.
- Node after a transform head reading an item key: must stay UNVERIFIED (not false ERROR). Pinned in Task 1.
- Cycle-collection walk (`emit=False`): transition must still see the marked context, so cycle summaries are unchanged. Covered by keeping the transition on the marked point in Task 2.
- Head reached by both an iteration edge and a normal edge: `Point.first_in_iteration` is `any(...)`, marking after merge yields the same `unknown_contribution` as before.

---

### Task 1: Regression guards for neighbouring AC-9 outcomes

**Files:**
- Test: `tests/codemie/workflows/validation/test_contract_simulate.py` (after `test_ac9_requirement_on_an_item_field_is_unverified_on_the_first_node`, ~:853)

Test-first: no — guards that pass before and after the fix; they pin the behaviour Task 2 must not regress.

- [ ] Add two tests, run `pytest tests/codemie/workflows/validation/test_contract_simulate.py -k ac9 -v`, expect PASS:
  - `test_ac9_node_after_a_transform_head_still_sees_the_item`: states from `_filtered_field_states(WorkflowState(id="branch", custom_node_id="transform-1", next={"state_id": "second"}))` with `states[-1]` replaced by `_needs("second", {"title": "string"}, {"state_id": "after"})` plus `_state("after")`; transform config `{"mappings": [{"output_field": "out", "type": "extract", "source_path": "doc"}]}`. Assert `_findings(result, "second", "input_schema.title")[0]` is `(Outcome.UNVERIFIED, REASON_UNKNOWN_SOURCE_ON_PATH)` and `ITERATION_ITEM_SOURCE in ...sources_checked`.
  - `test_ac9_nested_transform_head_absent_field_stays_unverified`: as `test_ac9_nested_iteration_sees_the_parent_context_unfiltered` (:855), but `inner` is `WorkflowState(id="inner", custom_node_id="transform-1", input_schema=_schema({"missing_field": "string"}), next={"state_id": "after"})` with the doc-extract config above. Assert `_findings(result, "inner", "input_schema.missing_field")[0].record.outcome is Outcome.UNVERIFIED`.

### Task 2: Evaluate a transform head without the iteration item

**Files:**
- Modify: `src/codemie/workflows/contracts/simulate.py:263-283` (`_walk`), `:309-316` (`_arrival`)
- Test: `tests/codemie/workflows/validation/test_contract_simulate.py` (AC-9 block)

**Interfaces:**
- Consumes: `mark_item_unknown(context) -> AbstractContext` (`simulate_context.py:283`), `Point.first_in_iteration`, `_Facts.effect.kind`, `NodeKind.TRANSFORM`.

Test-first: yes — `test_ac9_transform_first_node_absent_field_is_an_error` fails today with UNVERIFIED / `REASON_UNKNOWN_SOURCE_ON_PATH`.

- [ ] **Step 1: Write the failing test** `test_ac9_transform_first_node_absent_field_is_an_error`, parametrized over `unknown_initial_input` like :768. First node: `WorkflowState(id="branch", custom_node_id="transform-1", input_schema=_schema({"missing_field": "string"}), next={"state_id": "after"})`; states via `_filtered_field_states`; transform config extracts `doc`.

```python
finding = _findings(result, "branch", "input_schema.missing_field")[0]
assert (finding.record.outcome, finding.reason) == (Outcome.ERROR, REASON_NOT_GUARANTEED)
assert ITERATION_ITEM_SOURCE not in finding.record.provenance.sources_checked
```

- [ ] **Step 2: Run** `pytest tests/codemie/workflows/validation/test_contract_simulate.py::test_ac9_transform_first_node_absent_field_is_an_error -v` — expect FAIL (UNVERIFIED).
- [ ] **Step 3: Implement.** In `_arrival` (:314) pass `result.iteration_context or result.context` unmarked. In `_walk`, after the merge and `apply_cycle` (:268-270) and once `facts` is known, build `item_point = dataclasses.replace(point, context=mark_item_unknown(point.context)) if point.first_in_iteration else point`. Pass `point` to `_evaluate_state` when `facts.effect.kind is NodeKind.TRANSFORM`, else `item_point`; pass `item_point` to `_transition` and `_fan_out` on both walks. Add a one-line comment citing AC-9, `transform_node.py:207-209` (no read) and `base_node.py:752-756` (write). Update the `ITERATION_ITEM_SOURCE` comment at `simulate_model.py:43-44` only if it now misdescribes where the mark is applied.
- [ ] **Step 4: Run** `pytest tests/codemie/workflows/validation/test_contract_simulate.py tests/codemie/workflows/validation/test_contract_engine_parity.py -v` — expect all PASS, including Task 1 guards and the tests at :747, :852.
