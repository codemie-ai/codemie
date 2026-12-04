# EPMCDME-7804: Workflow prompt for code_executor states (tokenless steps)

> **Amendment after MR review (!4924):** JOBS mode is supported. JOBS is the default sandbox mode, so the
> SHARED-only rule made the feature unusable on default deployments. In JOBS the value travels inside the guarded
> `script.py`, streamed into the Job pod as a tar over exec stdin (`BatchJobRunner._upload_payload`); the Job
> manifest (`_build_manifest`) takes no code, so the value is never in the Job spec, argv or etcd. The SHARED-only
> and JOBS-error lines below are superseded.

## Problem

A workflow state that runs deterministic code (inspect an object, extract a value, validate) cannot see the user's prompt. Designers fall back to an AI agent state, which costs tokens. `ToolNode` (`src/codemie/workflows/nodes/tool_node.py`) never reads `USER_INPUT` (`workflows/constants.py:60`, seeded at `workflow.py:1234,1239`). `CodeExecutorTool` (`codemie_tools/data_management/code_executor/code_executor_tool.py`) has no per-run input channel.

## Behavior

- A `code_executor` tool in a workflow may set `pass_user_input: true`. Default is false, and then nothing changes.
- When true, the workflow run's user input is available to the script as the environment variable `USER_INPUT`. The supported, documented spelling is `os.environ.get("USER_INPUT")` (or `os.getenv("USER_INPUT")`). `os.environ["USER_INPUT"]` is NOT supported: the default security policy blocks the pattern `os\.environ\[` at HIGH (`default_security_policies.yaml:160`; the check scans customer code, `code_executor_tool.py:516`). The policy is not changed. The script text is not modified; there is no `$prompt` substitution.
- The ticket's "command argument or environment variable" is satisfied by the environment variable alone.
- Before injection the value is sanitized: null bytes removed, UTF-8 surrogate code points removed. Then the UTF-8 encoded size is checked against a fixed 32 KB (32768 bytes) bound. Over the bound, the state fails with a clear error (no truncation). The error never contains the prompt text (`tool_node.py` logging convention). Empty string is injected as an empty `USER_INPUT`; None is treated as empty; a non-string value is converted with `str()` before sanitizing.
- SHARED sandbox mode only. If the executor is in JOBS mode and the flag is true, the state fails with a clear error. No silent omission.
- One owner: `CodeExecutorTool` performs sanitization, the size check and the JOBS check, before a sandbox session or pool slot is taken. ToolNode only assigns.
- ToolNode hands the value to the executor as a runtime-only field set by assignment after tool creation, like `tool.input_files` (`tool_node.py` ~l.208-213). If `pass_user_input` is true and the tool has no such field, the state fails (no silent skip). It is not a new `execute()` parameter and not part of `get_code_executor_input_schema` (`code_executor_tool.py:110`), so agent-facing schemas are unchanged.
- Delivery: the value exists only in the environment of that call's script process. First check whether the sandbox session accepts a per-call env and use it if so, leaving `sandbox_guard` untouched. Otherwise `build_guarded_python_script` (`sandbox_guard.py:27`) gains one optional keyword (default None; output byte-identical when None; `build_guarded_workspace_script` output unchanged). The value is never written to a file or pod-level env and never becomes user-code source. A following unflagged call in the same SHARED session cannot see `USER_INPUT`.
- Pooled pods: tokenless steps take executor pool slots and the per-pod lock (default pool 5, 30 s wait). The docs say so; slot wait is to be measured after rollout.
- Workflow YAML uses the real names: tool `code_executor`, argument `code` (the ticket's `python_repl_code_interpreter` and `python_script` are stale; see alembic `k5l6m7n8o9p0`).
- Differentiation of reusable logic vs AI steps (AC3 of the ticket) is the state's own type: a tool state with `code_executor` makes no LLM call; an agent state does.

## Acceptance criteria

1. A `code_executor` tool with `pass_user_input: true` exposes the run's user input as `os.environ.get("USER_INPUT")` in SHARED mode, and the documented sample passes the default security policy check unchanged.
2. Such a state completes without any LLM call, and its output can feed `next` conditions or switches or a later AI state.
3. Without the flag, the script environment and tool behavior are identical to today.
4. Null bytes and UTF-8 surrogates never reach the sandbox; input over 32 KB fails the state with an error that does not echo the prompt.
5. With the flag in JOBS mode, the state fails with a clear error.
6. `CodeExecutorTool` input schema as seen by agents and `execute_workspace_script` behavior are unchanged; existing ToolNode, code_executor and sandbox_guard tests pass.
7. Tests cover: flag on and off, sanitization, size bound (at, under and over), JOBS error, no prompt text in any error, flag true on a tool without the runtime field fails, empty/None/non-string input, the policy check on the documented sample, and byte-identical guard output when no env is given (both builders).
8. Documentation (`.ai-run/guides/workflows/langgraph-workflows.md`, and `code_executor/README.md`) gives sample YAML for a tokenless step and an AI step, using `code_executor` and `code` and the `os.environ.get` spelling, including the JOBS limit, the 32 KB bound, the pool-slot cost, and that reusable logic vs AI steps is the state type (tool state vs agent state).
9. The value lives only in the env of that call's script process: never in a file or pod-level env, and a following unflagged call in the same SHARED session cannot see `USER_INPUT` (test).

## Non-goals

- JOBS-mode injection (ARG_MAX and etcd size limits cited in the ticket).
- `$prompt` token substitution into script text, and a command-line argument (the env var satisfies the ticket's "or").
- Relaxing the `os\.environ\[` security pattern.
- Truncating oversize prompts, or a configurable size bound.
- Exposing the prompt to other tools, MCP tools or `execute_workspace_script`.
- Changing TransformNode or `process_values`.
- Injecting other state values (only `USER_INPUT`).
- Adding the flag to agents/assistants using the code executor.
- A data migration (the old tool name is already migrated).

## Decisions

- TransformNode stays as the no-code extractor; code-based deterministic steps get the new flag, over reusing TransformNode (it is not a Python executor) — answers the ticket's open question.
- Env var `USER_INPUT` over `$prompt` substitution into the script, so untrusted text never becomes source — user
- Opt-in per tool via `pass_user_input` over always-on, so existing workflows and scripts see no change — user
- SHARED mode only, JOBS with the flag fails with an error over silent omission — user
- Oversize prompt fails the state over truncation, with a fixed 32 KB bound over a configurable one — user
- Sanitize (null bytes, surrogates) before the size check, over after.
- Runtime-assigned field on the tool over a new `execute()` parameter, to keep the agent-facing schema unchanged.
- The prior branch `origin/EPMCDME-7804_tool-node-prompt-context-v2` is reference only, over cherry-picking, because the base has diverged.
- Flag lives on the workflow tool config (`WorkflowTool`, `workflow_models.py:112`) over the state config.
- `os.environ.get` / `os.getenv` as the documented read over relaxing the `os\.environ\[` security pattern, which protects a shared multi-tenant policy.
- Per-call process env (session env, else one optional builder keyword) over pod-level env or files, so the prompt cannot outlive the call.
- Sanitize, size check and JOBS check owned by `CodeExecutorTool` over ToolNode, so they run before a pool slot is taken.
- Boolean flag now over a map of env names; a later `pass_env` mapping would accept the boolean as shorthand.

## Risks

- Not verified: whether the sandbox session takes a per-call env, its env size limit, and whether the security check runs on regex text or an AST (the plan settles these first).
- The prior branch's `sandbox_guard` approach may conflict with current HEAD.
- `CodeExecutorTool` and `sandbox_guard` are shared with agents and workspace scripts.
- The ARG_MAX/etcd rationale for the JOBS descope is unverified in code.
