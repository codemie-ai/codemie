# EPMCDME-16507 ticket (verbatim from Jira via assistant)
## EPMCDME-16507: Runtime Contract Checks, Retry and Findings (codemie)

**Type:** Sub-task
**Status:** In Progress
**Assignee:** Oleksandr Cherevach
**Link:** https://jiraeu.epam.com/browse/EPMCDME-16507

### Parent Epic

The parent is **EPMCDME-16501**, "Workflow Node Contract Validation — 3. Runtime Validation". Its issue type is **Story**, not Epic. The Epic Link field (`customfield_14500`) is empty.

### Linked Issues

| Relation | Key | Summary | Type | Status |
|---|---|---|---|---|
| depends on | EPMCDME-16503 | Save-time Contract Linker: Model, Simulation and Outcomes (codemie) | Sub-task | Ready for Review |
| is required by | EPMCDME-16508 | Runtime Contract Findings in the Execution View (codemie-ui) | Sub-task | Open |
| is required by | EPMCDME-16509 | Runtime Contract Validation User Documentation (codemie-docs) | Sub-task | Open |

### Comments

No comments (total: 0).

### Description and Acceptance Criteria

The description has no separate Acceptance Criteria field. The Acceptance Criteria section is part of the description. Below is the raw description exactly as stored in Jira (wiki markup), including the Acceptance Criteria section.

```
h2. Context

* A node with a schema-form output contract already gets structured-output enforcement at runtime, but nothing today checks the node's actual input or actual output against a declared contract.
* Both runtime checks must run inside the node's own execution attempt — after its execution-state record exists and before it is marked succeeded — never in the pre-execution hook, so a failure can be recorded as FAILED with failure callbacks firing.
* Contract failures must never be retried, in any mode; execution errors (tool errors, timeouts, model errors) keep the node's existing retry policy unchanged.
* Execution-state records keep only a status and an output today; runtime findings need new, queryable storage linked to the execution and the execution-state record, separate from the output, and each execution must record the identity of the configuration it started with so a missing-input finding can reference save-time provenance for that exact configuration.
* Two independent platform flags gate this feature; this child owns the runtime-checks flag, on in development and off in production for the first release.

----

h2. Story
*As a* workflow author, *I want* the platform to check each node's actual input and output against its declared contracts while the workflow runs, *so that* a node that did not receive or did not produce what it declared fails or is flagged at the point of cause, and I can trace a missing-input failure back to the node that should have produced it.

----

h2. Background

Save-time validation, owned by a sibling child, proves only that declarations are internally consistent; it cannot prove that a model or tool actually returns what it promised. Spec FR-20261006-001 v6.0 §5 adds two runtime checks, placed inside each node's own execution attempt, with a consequence that follows the node's validation mode and a fixed rule that contract failures are never retried. This story also gives each runtime finding somewhere to live and a way to point back at the save-time cause.

----

h2. Acceptance Criteria

* ☐ Given the runtime-checks platform flag on and a node with a declared input contract, when the node is about to execute (for the entry node, against the context formed from the initial input), then the data the node can read is checked against the contract, and a missing required field or a present field of the wrong top-level type is recorded as a finding with execution id, execution-state id, state id, check, field, expected, actual, mode and message \[AC-23, §5.4\].
* ☐ Given the first node of an iteration with a declared input contract, when the input check runs, then it reads the context with the item's fields laid over it where that node type reads them (a tool; an agent with placeholder resolution enabled; not a transform), so a declared item field such as {{name}} is satisfied by the item, and a tool's {{input_key}} does not change what the declared contract describes \[AC-23, spec §5.2, DEC-3\].
* ☐ Given a transform as the first node of an iteration whose declared input contract lists an item field that the context does not hold, when the input check runs, then the field is reported missing, because a transform does not read the item (negative) \[AC-23, spec §2.3, §5.2\].
* ☐ Given that input finding in {{warn}} mode, when the node is reached, then it still executes with the finding recorded; in {{strict}} mode the node is FAILED before executing, is never retried, and execution does not continue from it \[AC-23, AC-26\].
* ☐ Given a node with a schema-form output contract, when it completes an execution attempt without an execution error, then its output is checked against the contract before it is written to the context or the node is marked succeeded, and a missing required field or wrong type is recorded as a finding \[AC-24, §5.1\].
* ☐ Given that output finding in {{warn}} mode, when the node completes, then the finding is recorded, the output is written unchanged and execution continues; in {{strict}} mode the node is FAILED on the first non-conforming output, is never retried, its output is not written, and it is never shown as succeeded before the FAILED state is recorded \[AC-24, AC-26\].
* ☐ Given an attempt that fails with an execution error (tool error, timeout or model error) rather than a contract mismatch, when the node runs, then today's retry policy applies unchanged, and the output check runs only on an attempt that completed without an execution error (negative) \[AC-26\].
* ☐ Given a {{strict}} contract failure (input or output), when the node fails, then FAILED is recorded once on the node's execution state with the finding, the failure callbacks fire once and the retry policy is not invoked; verified for an agent node, a tool node whose tool writes to an external system (after an output failure the write has happened exactly once) and a sub-workflow node (the child workflow has run exactly once) \[AC-26\].
* ☐ Given a node with no declared input contract, when it runs, then no runtime input check runs for it; given a node whose output contract is example-form, list-form (a plain list or an array-root schema), invalid or absent, when it runs, then no runtime output check runs for it. The two are decided separately: a node with only one eligible contract still gets that one check. Extra context keys or output fields outside the contract are never a finding (negative) \[AC-25\].
* ☐ Given the runtime-checks platform flag off, when any workflow runs, then no input or output check runs, no finding is stored, the execution API response is the same as today with no findings field, and execution behaves as today, whatever contracts and modes the workflow declares (negative) \[AC-39 runtime half\].
* ☐ Given the runtime-checks platform flag on and the save-time linker flag off, when a workflow runs, then the runtime checks run as they do with both flags on, and a missing-input finding still gets its provenance; the linker flag governs save and dry-run only \[AC-39, spec §6.5, D12\].
* ☐ Given a runtime finding, when the execution is read through the execution API, then the finding is stored as a record linked to the execution and the execution-state record, separate from the node's output \[AC-42, §5.4\].
* ☐ Given the runtime-checks platform flag on, when an execution starts, then the execution record holds a hash of the effective workflow YAML it started with, and editing and saving the workflow afterwards does not change it; the hash is only stored, it is not added to the execution API response; with the flag off no hash is recorded (negative) \[AC-42, AC-39, D12\].
* ☐ Given a runtime missing-input finding, when it occurs, then the save-time analysis is run on the configuration the run is executing, and the finding is stored and returned by the execution API with the result — the node expected to produce the field, or the node that removed

## Remainder (AC tail, Out of Scope, Decisions, Constraints)
**EPMCDME-16507** (Runtime Contract Checks, Retry and Findings (codemie))

```text
☐ Given a runtime missing-input finding, when it occurs, then the save-time analysis is run on the configuration the run is executing, and the finding is stored and returned by the execution API with the result — the node expected to produce the field, or the node that removed it — or with an explicit statement that none is available; editing and saving the workflow afterwards does not change what the finding shows (negative on the stale-edit case); computing provenance uses only that configuration and makes no service call, such as a tool-schema lookup \[AC-42, D12\]
☐ Given an execution that is paused, whose workflow is then edited and saved, and that is resumed, when a missing-input finding occurs after the resume, then its provenance is computed from the configuration the resumed run is executing, and the execution's hash still names the configuration the execution started with; the hash is not updated on resume \[AC-42, D12\]
☐ Given an existing workflow without the new contract keys, when it runs with both platform flags on, then its behaviour is unchanged except for warn-level output findings from the output conformance check on any schema-form output contract it already has \[AC-22\]

----

h2. Out of Scope

* Changes to the save-time availability analysis and its rules — save-validation-codemie-linker (EPMCDME-16503); this child reuses that analysis to compute provenance (D12).
* Displaying findings in the execution view — runtime-validation-codemie-ui (EPMCDME-16508).
* Exposing findings or coverage as typed SDK results — sdk-codemie-sdk (EPMCDME-16510).
* Documenting the runtime checks — runtime-validation-codemie-docs (EPMCDME-16509).
* Fixing the full-reset-plus-output-key engine defect — bug-fix-codemie (EPMCDME-16514) (lands first; this child depends on it through save-validation-codemie-linker).
* An output repair loop that feeds a failed check back to the model; cycle-aware availability; nested and constraint validation (parent Out of Scope).
* A CLI command that runs or reports an execution — sdk-codemie-code (EPMCDME-16511) waits on it; CLI printing of runtime findings stays deferred.

----

h2. Decisions

* D1 (parent): Four stories in delivery order — bug fix, save validation, runtime validation, SDK work — each split into single-repository subtasks run as its own sdlc-factory run; this child is the runtime-validation subtask for codemie — user.
* D9 (parent): Every story gets a codemie-docs subtask, including runtime validation — proposed by PO: user asked for codemie-docs subtasks per story.
* D11 (parent): Runtime findings surface in the UI execution view (runtime-validation-codemie-ui) and as typed SDK entries (sdk-codemie-sdk); this child is the sole producer of the finding record both of them read — user (story mapping in the request), detail proposed by PO.
* D12 (parent): How does a runtime missing-input finding get its provenance (AC-42)? → With the runtime-checks flag on, each execution records a hash of the workflow YAML it started with; with the flag off nothing is recorded. Provenance is not stored at save time. When a missing-input finding occurs, the save-time analysis is run on the configuration the run is executing, and the result (the node expected to produce the field, or the node that removed it) is stored with the finding. If it cannot be computed, the finding says none is available — user, 2026-11-12 (spec §5.4 allows stored or recomputed and prefers recomputation)
* D13: Which mechanism carries the runtime-checks flag? → A settings boolean in the backend configuration, beside the save-time linker flag added by EPMCDME-16504; off by default and enabled per environment — user, 2026-11-12 (the EPMCDME-16504 implementation settled what {{technical-analysis.md}} §6 left open)

----

h2. Open Questions

* None

----

h2. Constraints

* Depends on save-validation-codemie-linker and lands after it: the runtime checks reuse the flat-model type/presence rules, the output-contract form classification and the validation-mode resolution the linker introduces, and a runtime missing-input finding references the provenance that child's analysis computes. Source: parent story {{Constraints}}; {{technical-analysis.md}} §2 Story 3, §6.
* Produces the runtime finding record ({{execution_id}}, {{execution_state_id}}, {{state_id}}, {{check}}, {{field}}, {{expected}}, {{actual}}, {{mode}}, {{message}}), with the provenance result on a missing-input finding (D12), and the per-execution configuration hash. The finding record is consumed, by reference only, by runtime-validation-codemie-ui (execution view) and sdk-codemie-sdk (typed execution results). Source: spec §5.4, AC-32, AC-42.
* Configuration identity (AC-42) is a hash on the execution record (D12). Past configurations already live in {{yaml_config_history}}; do not add a second history. Source: {{technical-analysis.md}} §2, §6.
* New storage for runtime findings and the configuration-hash column (D12) need an Alembic migration; it runs in every environment on deploy, including production where the runtime-checks flag is off. Source: {{technical-analysis.md}} §5, §6.
* {{technical-analysis.md}} was written on 2026-10-28, before EPMCDME-16503 and EPMCDME-16504 were implemented; its file and line references and its open flag-mechanism question predate that code. Where it differs from this description, this description applies.
* Remotes and review: codemie uses EPAM GitLab merge requests with {{EPMCDME-####: Description}} commits.
```

Source: https://jiraeu.epam.com/browse/EPMCDME-16507 (raw `description` field, returned verbatim as Jira wiki markup; no changes made).
