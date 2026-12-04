# EPMCDME-7804 Implementation Plan: user input for code_executor workflow states

Spec: `spec.md` (same dir). Research: `technical-analysis.md`. Commit per task using the repository's existing convention. Prior branch `origin/EPMCDME-7804_tool-node-prompt-context-v2` is reference only (no cherry-pick). Paths below are under `src/` unless stated; tests under `tests/`.

Design in one line: `WorkflowTool.pass_user_input` -> ToolNode assigns `tool.user_input` (runtime-only field) -> `CodeExecutorTool` sanitizes, size-checks, rejects JOBS, then delivers `USER_INPUT` in the env of that call's script process only.

## Task 1: Settle the open risks (characterization tests + decision)

Files: `codemie_tools/data_management/code_executor/code_executor_tool.py` (read), `default_security_policies.yaml:160`, installed `llm_sandbox` session `run` (read), tests `tests/codemie_tools/data_management/code_executor/test_code_executor_tool.py` (add).

- [ ] Inspect the installed `llm_sandbox` session `run(...)` signature used at `code_executor_tool.py:756`. Decide delivery: (A) it accepts a per-call env, use it and leave `sandbox_guard` untouched; (B) it does not, Task 3 adds an optional builder keyword. Write the decision as a short comment above `_execute_code_sandbox`.
- [ ] Find whether `session.is_safe` / `_validate_code_security` (l.652) matches `os\.environ\[` on regex text or an AST. Confirm `os.environ.get("USER_INPUT")` and `os.getenv("USER_INPUT")` pass at the default HIGH threshold and `os.environ["USER_INPUT"]` is blocked. Do not change the policy.
- [ ] Determine the exec channel env size limit with a 32 KB value (only if (A), or if (B) puts the value in the script text, check the script-size path instead). If 32 KB does not fit, stop and return the finding to the caller; do not lower the bound silently.

Test-first: yes — a test asserting the policy check accepts the documented sample (`os.environ.get`/`os.getenv`) and still blocks `os.environ[`; fails until the sample/helper exists, and pins the policy unchanged.

## Task 2: Sanitize, size bound, JOBS rejection in CodeExecutorTool

Files: `code_executor_tool.py` (add field near `input_files`; new helper; call at the top of `_execute_sandbox` l.483, before `_sandbox_session`/pool slot and before the `SandboxMode.JOBS` branch l.497); tests in `test_code_executor_tool.py`.

- [ ] Add runtime-only field `user_input: Optional[str] = Field(default=None, exclude=True)`. It must not appear in `get_code_executor_input_schema` (l.110) or `execute()`'s signature. `None` means not requested.
- [ ] Add helper `_user_input_env() -> dict[str, str] | None`: returns None when the field is None; JOBS mode raises `ToolException` (clear, no value); else `str()` coerce, remove `\x00` and surrogate code points (U+D800-DFFF), then if UTF-8 length > 32768 raise `ToolException` naming the limit and byte count only. Empty string yields `{"USER_INPUT": ""}`. Error text never contains the value.

Test-first: yes — tests for: None -> no env; null bytes and surrogates stripped; sanitize happens before size check (value just over the bound that shrinks under it passes); exactly 32768 passes, 32769 fails; JOBS raises and no session is acquired; non-string coerced; empty string; no error message contains a sentinel prompt string; agent-facing input schema unchanged.

## Task 3: Per-call delivery of USER_INPUT

Files: `code_executor_tool.py:486-491, 716-756`; only if Task 1 chose (B): `sandbox_guard.py:27-49`; tests `test_code_executor_tool.py`, `test_sandbox_guard.py`.

- [ ] Branch A: pass the env from `_user_input_env()` into the session run call.
- [ ] Branch B: `build_guarded_python_script` gains `extra_env: Mapping[str, str] | None = None`. When set, the wrapper (not the customer code) sets the vars via `os.environ` from a `repr`'d literal before `exec`, and removes them in a `finally`. With None the output is byte-identical to today. `build_guarded_workspace_script` (l.67) passes nothing and its output stays unchanged. The value is never user-code source, a file, or pod-level env.
- [ ] `_execute_sandbox` passes the env only on the SHARED path.

Test-first: yes — tests: guard output byte-identical with `extra_env=None` for both builders (compare against a stored literal of the current output); flagged call's script sees `USER_INPUT`; an unflagged call after a flagged one in the same session does not (run the built wrapper in a subprocess or assert the cleanup, whichever the prelude allows); unflagged execution is identical to today (env arg absent).

## Task 4: Workflow config flag and ToolNode assignment

Files: `codemie/core/workflow_models/workflow_models.py:112` (add `pass_user_input: bool = False` to `WorkflowTool`); `codemie/workflows/nodes/tool_node.py` after l.243 (assign); `codemie/workflows/execution_config_schema.yaml` and `workflows/config_yaml_validation.py` if they enumerate tool keys; tests `tests/codemie/workflows/test_tool_node_user_input.py` (new, pattern of `test_tool_node_context.py`).

- [ ] When `self._tool_config.pass_user_input` is true: read `state_schema.get(USER_INPUT)` (constant `workflows/constants.py:60`; same access as `transform_node.py:269`), map None to `""`, and assign `tool.user_input = value`. If the tool has no `user_input` field (no `hasattr` skip), raise `ValueError` with a message that does not include the value. Flag false: no code path touched.
- [ ] No logging of the value. Do not touch `process_values`, `_get_tool_args`, MCP path, or TransformNode.

Test-first: yes — tests: flag true assigns the run's user input to the tool (real ToolNode seam, fake tool); flag false leaves `user_input` None; None input becomes empty string; tool without the field fails the state and the error omits the prompt; flag defaults false in YAML; existing `test_tool_node_*.py` still pass; state completes with no LLM invocation (assert the LLM factory/agent is never called).

## Task 5: Documentation

Files: `.ai-run/guides/workflows/langgraph-workflows.md`, `src/codemie_tools/data_management/code_executor/README.md` (near the ToolNode/script step mention, ~l.413).

- [ ] Sample YAML for a tokenless step (`tool: code_executor`, `tool_args.code`, `pass_user_input: true`, `os.environ.get("USER_INPUT")`, a `next` condition/switch on the output) and an AI step (agent state) that consumes it.
- [ ] State: `os.environ["USER_INPUT"]` is blocked by the default security policy; SHARED only (JOBS fails); 32 KB bound, null bytes and surrogates removed, no truncation; tokenless steps consume executor pool slots and the per-pod lock (default pool 5, 30 s wait); reusable logic vs AI steps is the state type (tool state vs agent state); TransformNode remains the no-code extractor.

Test-first: no — documentation only; the sample's policy acceptance is covered by Task 1.

## Self-review

- Coverage: AC1/AC9 T1, T3; AC2, AC3, AC6 T3, T4; AC4, AC5 T2; AC7 T1-T4; AC8 T5. Arch-review plan_notes: single owner and pre-session check (T2), fail on missing field (T4), pool-slot docs (T5), empty/None/non-string (T2, T4) - all placed.
- negative-constraints: JOBS injection - T2 rejects, never injects; `$prompt` substitution / command argument - none, env only (T3); relaxing `os\.environ\[` - T1 pins it unchanged; truncation or configurable bound - T2 fails at fixed 32768; other tools/MCP/workspace scripts - T4 touches only the regular path, T3 leaves the workspace builder unchanged; TransformNode and `process_values` - untouched (T4); other state values - only `USER_INPUT`; flag on agents - none (field is `exclude=True`, off the schema); data migration - none.
