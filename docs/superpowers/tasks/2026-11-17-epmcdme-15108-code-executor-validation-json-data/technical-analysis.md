# Technical Research

**Task**: code_executor workflow security validation jinja (EPMCDME-15108)
**Generated**: 2026-11-17
**Research path**: filesystem

---

## 1. Original Context

EPMCDME-15108
Code Executor security validation scans Jinja-rendered JSON data as executable code

Summary
Code Executor security validation scans Jinja-rendered JSON data as executable code.

Description
The pre-execution security validation for a code_executor workflow node runs after Jinja renders the node's code. Text injected as a JSON literal is therefore scanned as Python source code.

This creates false-positive policy violations when untrusted data contains strings resembling restricted operations. The values are data, not executable instructions: they are serialized with tojson and consumed with json.loads.

Examples of text that can trigger the validation: subprocess.run(...), eval(, exec(, os.environ[, requests.get, __builtins__
The issue blocks the code-review orchestration workflow at build-dispatch-payload. Pull-request diffs and prior review comments can legitimately quote restricted APIs. In philips-internal/ri-vue-pacs pull request #21414, subprocess.run(...) occurs inside a rendered JSON string literal and triggers the subprocess\.(run|call|Popen|check_output) policy pattern, although the node does not execute a restricted operation.

The validator reports only the policy description and does not identify the matched text or location, making the false positive difficult to diagnose.

Code failed security validation (1 violation(s) detected):
  • [HIGH] Process execution - LOW severity (allows git and system tools)
Preconditions
A user can create and execute workflows containing a code_executor node.
The node injects a context value safely as JSON, for example:
import json

data = json.loads(r""" {{ data | default(none) | tojson }} """)
print(json.dumps({"length": len(data)}))
The injected context value contains text matching a restricted-policy pattern, for example: subprocess.run("ls")
Steps to Reproduce
1. Create a workflow with a code_executor node containing the code shown in Preconditions.
2. Provide data as plain text containing the example subprocess.run("ls") call.
3. Execute the workflow.
4. Observe that pre-execution security validation rejects the node with a process-execution violation.
5. Replace data with text that does not match a restricted-policy pattern.
6. Observe that the same node executes successfully.
Expected Result
Security validation distinguishes executable code from JSON string literals and other injected data. A code_executor node can process untrusted text safely injected via tojson and parsed with json.loads. Validation either runs against stored pre-rendered node code or uses syntax-aware analysis of rendered Python code that excludes string literals from restricted-call and module checks. Every reported violation includes the matched fragment and its line and column.
Actual Result
Security validation scans fully Jinja-rendered text using regular expressions. Restricted-operation text inside JSON string literals is treated as executable code. The node is rejected and the workflow cannot complete. The error identifies the policy rule but not the matched fragment or source location.
Affected Areas
Backend code_executor pre-execution security validation; Jinja template rendering for workflow-node code; Default security-policy pattern matching and restricted-module checks; Code-review orchestration workflows and workflows processing untrusted diffs/review comments/Jira descriptions/commit messages; Validation error diagnostics
Acceptance Criteria
- A code_executor node that injects data using tojson and parses it with json.loads executes successfully when the data contains restricted-policy text inside a JSON string literal, including subprocess.run(...), eval(, exec(, os.environ[, requests.get, or __builtins__.
- Validation continues to block actual restricted imports, calls, and operations expressed by the workflow author's executable code.
- The implementation validates stored pre-rendered node code, or performs AST-aware validation of rendered Python that evaluates imports and executable call expressions without treating string literals as code.
- The solution applies consistently to all default security-policy patterns and restricted-module rules, not only the subprocess pattern.
- Every reported validation violation includes the matched fragment and line/column location.
- Automated regression tests cover JSON-injected subprocess.run("ls") text and confirm that an actual subprocess.run(...) call remains blocked.
- Existing workflow security-validation behavior is regression-tested for real policy violations.

---

## 2. Codebase Findings

Paths relative to `C:/Users/NargizMamedova/Projects/codemie`. Python 3.12 / FastAPI / Poetry; `llm-sandbox` 0.3.31 (upstream validator in site-packages). No guide under `.ai-run/guides/` mentions code_executor; only `src/codemie_tools/data_management/code_executor/README.md` documents the policy.

### Existing Implementations

**Purpose A: validate the code of a code_executor node before it runs.** Two parallel validators, chosen by `CODE_EXECUTOR_SANDBOX_MODE` (default `sandbox-jobs`, `models.py:414`).
- JOBS path (default): `CodeExecutorTool._execute_sandbox` calls `_validate_code_security_policy(code)` (`code_executor_tool.py:498`, defined `:682-699`) -> `check_security_policy(policy, code)` (`security_policies.py:305-375`).
  - Layer 1: `check_code_with_ast` (`ast_security_checker.py:132`) parses the code with `ast.parse` and flags only `__import__()`, `exec/eval/compile()` calls, `getattr(__builtins__, ..)` and `__builtins__.<attr>`. These checks are AST-based, so string literals are not matched. It runs at every threshold and returns early on any hit. A `SyntaxError` becomes a HIGH violation "Invalid Python syntax".
  - Layer 2: regex over `PythonHandler.filter_comments(code)` (`security_policies.py:349-359`). Patterns come from `policy.patterns` plus, for each restricted module, `handler.get_import_patterns(name)` (an upstream import-statement regex). It uses `re.search` on the whole text, so string contents match.
  - Early return is False only when `SAFE < threshold <= pattern.severity` (`:367`). Lower-severity matches are returned with `is_safe=True`.
- SHARED path: `_validate_code_security(session, code, ...)` (`code_executor_tool.py:516`, `:651-680`) calls upstream `session.is_safe(code)`. In `llm_sandbox/core/session_base.py:135-227` this is `filter_comments` followed by `re.search` of every pattern, plus restricted-module patterns added by the session. It is regex-only and has no AST layer (README `:46-52` documents this). The policy object is passed in at `code_executor_tool.py:638` via `session_manager.get_session(security_policy=...)`.
- Also reused: `workspace_script_runner.py:200` (`_validate_code_security`) and `:219` (`_validate_code_security_policy`). It validates script file content from `_get_script_content`, with no Jinja step.

**Purpose B: render the node's `code` argument from workflow context (Jinja).** `ToolNode._execute_tool_with_args` (`src/codemie/workflows/nodes/tool_node.py:256-327`) takes `tool_args = workflow_state.tool_args or _tool_config.tool_args`. `_get_tool_args` (`:466-494`) calls `process_values(tool_args, dynamic_vals_context)`. `process_values` (`src/codemie/service/tools/dynamic_value_utils.py:410-444`) goes through `_resolve_source_values` -> `_resolve_dynamic_values` (`:447-466`), which does `jinja2.Template(value).render(dynamic_values)` (import at `:22`, plain non-sandboxed `Template`). A render failure keeps the original string. The rendered dict goes to `tool.args_schema(**tool_input)` and then `tool.execute(**tool_input)` (`tool_node.py:324`). So `CodeExecutorTool.execute(code=<rendered>)` only ever sees rendered text. The un-rendered template exists only in `ToolNode._tool_config.tool_args` / `workflow_state.tool_args`. `CodeExecutorTool.execute(code, export_files)` is at `code_executor_tool.py:415`.
- Other Jinja renderers exist (`RestrictedSandboxEnvironment` in `src/codemie/core/template_security.py:76,648`; `transform_node.py:424 _render_template`). These are not on the code_executor path.
- Existing `tojson` usage is in prompt templates only (`src/codemie/templates/agents/assistant_generator_prompt.py`).

**Purpose C: policy content (what is blocked).** `src/codemie_tools/data_management/code_executor/default_security_policies.yaml`, loaded by `_SecurityPolicyLoader` (`security_policies.py:36-147`). `CODE_EXECUTOR_YAML_POLICY_PATH` can override the file (`models.py:199,409`). Only the YAML is loaded by default, and the default is not hardcoded elsewhere.
- Regex patterns (`yaml:122-167`), all matched against raw text:
  - `os\.system\s*\(` (HIGH)
  - `subprocess\.(run|call|Popen|check_output)` (HIGH, description "Process execution - LOW severity (allows git and system tools)", the string in the ticket)
  - `os\.(remove|rmdir|unlink)` (HIGH)
  - `socket\.socket\s*\(` (HIGH)
  - `requests\.(get|post|put|delete)` (MEDIUM)
  - `\beval\s*\(` (HIGH)
  - `\bexec\s*\(` (HIGH)
  - `os\.environ\[` (HIGH)
  - `__builtins__` (HIGH)
- Restricted modules (`yaml:26-118`): subprocess, sys, shutil, socket, urllib, httpx, eval, exec, compile, threading, multiprocessing, pip (HIGH); glob, tempfile, requests, inspect, importlib (MEDIUM). Each expands to the upstream `get_import_patterns(name)` regex (import statements). `os` is deliberately not a module (YAML comment `:28-30`).
- Threshold: `CODE_EXECUTOR_SECURITY_THRESHOLD` (default HIGH, `models.py:408`), translated by `translate_security_threshold` (`security_policies.py:150`). The user-facing HIGH/strict maps to internal cutoff LOW.
- Custom YAML policies may add any regex. `SecurityPattern.pattern` is a free-form regex string (`llm_sandbox/security.py:18`).

**Purpose D: report violations to the user.** Two near-identical blocks build the message: `code_executor_tool.py:668-673` (SHARED) and `:688-693` (JOBS). Format: `  • [{v.severity.name}] {v.description}`, preceded by "Code failed security validation (N violation(s) detected):" and followed by "Please review your code and remove any restricted operations.". A WARNING log carries the first 3 descriptions (`:675-679`, `:694-698`). The error is raised as `SandboxFailure(msg, RunOutcome.POLICY_DENIED)`. Violations are `llm_sandbox.security.SecurityPattern` (fields `pattern`, `description`, `severity` only). It has no matched text, line or column field. `ast_security_checker.SecurityViolation` does carry `line_number` and `node_type`, but `check_code_with_ast` (`:162-169`) converts it to `SecurityPattern(pattern=node_type, ...)`, so the line is dropped and no column is captured anywhere.

**Other touched code:** `code_executor/models.py` (config), `code_executor/session_manager.py` (passes policy to sessions), `code_executor/run_observer.py:43` (`POLICY_DENIED`).

### Decisions Already in the Code
- Validation takes a plain `code: str` at the tool boundary (`execute`, `_validate_code_security*`). The tool has no knowledge of templates or of how the string was produced. Rendering happens one layer up in `ToolNode` (`tool_node.py:286`, `:494`). Recorded reason: none found.
- Regex is the primary matching mechanism with comment stripping only (`filter_comments`). The AST layer was added as a bypass catcher and is deliberately limited to hardcoded escape detections (`ast_security_checker.py:116-121`, YAML header `:17-21`). Alternative: AST for all rules (not chosen; reason none found).
- The SHARED path uses upstream `is_safe()`, which is regex-only. The README (`:46-52`) records this asymmetry as known and does not say to unify the two.
- Threshold semantics were inverted and fixed under EPMCDME-13877 (`security_policies.py:150-162`). Tests under `test_security_config.py` rely on the translated cutoff.
- Convention: violations are carried as `SecurityPattern` instances for both layers, and tests assert `v.description` and `v.severity`. `test_sandbox_dispatch.py:293-324` builds `MagicMock` violations with only `.severity.name` and `.description`.
- Jinja rendering uses a non-sandboxed `jinja2.Template` with the default (lenient) undefined behaviour (`dynamic_value_utils.py:460`). A render failure silently returns the raw template (`:464-466`).

### Task Statements Checked Against the Code
- "validation runs after Jinja renders the node's code": holds (`tool_node.py:286,324` render before `tool.execute`; validation is inside `execute`).
- "scans fully rendered text using regular expressions": holds for the Layer 2 regex (`security_policies.py:359`) and for upstream `is_safe` (`session_base.py:176`). Contradicted in part: the JOBS path also runs an AST layer first (`security_policies.py:327`), but it only has the 4 hardcoded checks and is not string-sensitive.
- "error reports only the policy description": holds (`code_executor_tool.py:669,688`). No matched text or location exists on `SecurityPattern`.
- "subprocess.run(...) in a JSON literal triggers `subprocess\.(run|call|Popen|check_output)`": holds (`yaml:129`, pattern has no word boundary or call context).
- The ticket's examples `eval(`, `exec(`, `os.environ[`, `requests.get`, `__builtins__`: each corresponds to a YAML pattern (`yaml:146-167`). `eval(`/`exec(`/`__builtins__` in a string would not be flagged by Layer 1 AST, but would by the Layer 2 regex. Both modules (e.g. `requests`) and patterns apply regex on whole text.
- "Validation either runs against stored pre-rendered node code or uses syntax-aware analysis": the stored template is not reachable inside `CodeExecutorTool` (it receives only the rendered string). It is reachable in `ToolNode` (`_tool_config.tool_args`, `workflow_state.tool_args`). Whether the template text itself passes `ast.parse` is unverified: a `{{ ... }}` expression outside a string literal is not valid Python, and `{% ... %}` blocks also break parsing. The example in the ticket has `{{ }}` only inside a string literal.
- "Rendered code cannot be parsed": the ticket's own example (`json.loads(r""" ... """)`) is valid Python after render. But note `tojson` in Jinja escapes `<`, `>`, `&`, `'` to `\uXXXX` (`htmlsafe_json_dumps`), and JSON string text containing `"""` could end the triple-quoted literal early. Unverified here; nothing in the repo tests it.
- "Applies consistently to all default policy patterns and restricted-module rules": restricted-module patterns come from upstream `PythonHandler.get_import_patterns`, which the repo does not control. The SHARED path builds them inside the upstream session (`session_base.py:_add_restricted_module_patterns`).

### Consumers of Changed Contracts
- `check_security_policy(policy, code) -> (bool, list[SecurityPattern])` (`security_policies.py:305`): callers `code_executor_tool.py:686`; tests `test_security_config.py:189,252,340`; tests that patch it at `test_sandbox_dispatch.py:316,653`.
- `check_code_with_ast(code, threshold) -> (bool, list[SecurityPattern])`: only `security_policies.py:327` and `tests/.../test_ast_security_checker.py` (about 94 matching lines).
- `session.is_safe(code)` (upstream): `code_executor_tool.py:666`, `workspace_script_runner.py:200` (via `_validate_code_security`). Mocked as `(True, [])` in `test_code_executor_tool.py:232`, `test_execution_modes.py:207`, `test_sandbox_dispatch.py:71,296,453`, `test_execute_workspace_script_tool.py:207`.
- Violation object shape (`SecurityPattern`: `.pattern`, `.description`, `.severity`): read in `code_executor_tool.py:669,677,688,696`. `MagicMock` violations in `test_sandbox_dispatch.py:293-321`.
- Error message text: `test_run_observer.py:116` asserts the str form of `SandboxFailure("Code failed security validation", ...)`. No test asserts the bullet format.
- Policy YAML `default_security_policies.yaml`: loaded by `get_codemie_security_policy` and `get_restricted_module_names` (`security_policies.py:165,252`; the latter feeds the tool description via `code_executor_tool.py:143,277`). Tests: `test_security_config.py` (TestSecurityPolicyThreshold, TestRequestsSecurityPatterns, TestOsModulePolicy, TestPipModulePolicy, TestGetRestrictedModuleNames). Custom YAML via `CODE_EXECUTOR_YAML_POLICY_PATH`.
- `execute(code, export_files)` consumers: `ToolNode._execute_tool_with_args` (`tool_node.py:324`), and agent tool-call path (code supplied by the LLM, no Jinja). Both go through the same validators.

### Architecture and Layers Affected
- Workflow node layer: `codemie/workflows/nodes/tool_node.py` (renders args).
- Service util: `codemie/service/tools/dynamic_value_utils.py` (Jinja rendering, shared by all tool args and MCP args).
- Tool layer: `codemie_tools/data_management/code_executor/` (validators, policy loader, YAML, error formatting).
- Third-party: `llm_sandbox` (SecurityPolicy/SecurityPattern/session `is_safe`).

### Integration Points
- ToolNode -> `ToolsService.find_tool_from_config` -> `CodeExecutorTool.execute`.
- Kubernetes sandbox (jobs or shared pod) after validation; config via `CodeExecutorConfig.from_env` (`models.py:408-414`).

### Patterns and Conventions
- Policy is data-driven from YAML; severities compared via the translated threshold.
- Two duplicated validation/error-format blocks (SHARED vs JOBS) and unittest-style plus pytest-style tests.

---

## 3. Documentation Findings

### Guides and Architecture Docs
No `.ai-run/guides/` file covers code_executor. `src/codemie_tools/data_management/code_executor/README.md` covers the policy: threshold migration (`:25-52`), env vars (`:63-75`), "Security" (`:466-492`).

### Architectural Decisions
README `:46-52` records the SHARED (regex-only) vs JOBS (AST+regex) asymmetry. EPMCDME-13877 threshold inversion (commit `c77d323e2f`, `599fc2d1b8`). No ADR about Jinja/validation order.

### Derived Conventions
Violation reporting is by policy description only. Feature work follows a ticket-prefixed commit style.

---

## 4. Testing Landscape

### Existing Coverage
`tests/codemie_tools/data_management/code_executor/`:
- `test_ast_security_checker.py` covers AST checks.
- `test_security_config.py` covers thresholds, requests/os/pip policy, restricted-module names, loader severity map.
- `test_sandbox_dispatch.py:288-324,640-659` covers validation-block logging and POLICY_DENIED with mocks.
- `test_code_executor_tool.py`, `test_execution_modes.py` mock `is_safe`.

Workflow side: `tests/codemie/workflows/test_tool_node_script_step.py` (patches `_validate_code_security_policy`). No test of Jinja-rendered code reaching the validator.

### Testing Framework and Patterns
pytest 8.x with `unittest.TestCase` classes and `MagicMock`/`patch`. Real policy via `get_codemie_security_policy(SecurityIssueSeverity.X)` then `check_security_policy`, as in `test_security_config.py:248-255`.

### Coverage Gaps
- No test where a restricted-looking string literal appears in otherwise safe code (the false-positive case).
- No test of the SHARED-path `is_safe()` against real code with the default YAML.
- No test of violation location (no such field exists).
- No end-to-end ToolNode + CodeExecutorTool test with `tojson` rendering.

---

## 5. Configuration and Environment

### Environment Variables
`CODE_EXECUTOR_SECURITY_THRESHOLD` (default HIGH), `CODE_EXECUTOR_YAML_POLICY_PATH`, `CODE_EXECUTOR_SANDBOX_MODE` (default `sandbox-jobs`), all in `models.py:408-414`.

### Configuration Files
`default_security_policies.yaml` (patterns and modules). Deployment manifests are not relevant here.

### Feature Flags and Deployment Concerns
`dynamicCodeInterpreter` customer flag gates the executor in standalone mode (`code_executor_tool.py:566-570`). `ENABLE_RECURSIVE_RESOLUTION` in `dynamic_value_utils.py:348` controls dynamic-value resolution (not code validation). Deployments with a custom YAML policy file carry their own regexes.

---

## 6. Risk Indicators

- The validators exist twice (JOBS in-repo, SHARED upstream `is_safe`). The upstream one cannot be changed from this repo. Any fix applied only to `check_security_policy` leaves SHARED-mode behaviour unchanged (`code_executor_tool.py:516` vs `:498`).
- Regex patterns, including custom YAML ones, are matched against whole-text input. A syntax-aware approach has to decide how to treat each regex pattern and each restricted-module import regex (consumers: `default_security_policies.yaml`, `CODE_EXECUTOR_YAML_POLICY_PATH`).
- `SecurityPattern` has no location fields and is an upstream class used by both layers and by `MagicMock` tests. Speculative: adding fragment and line/column needs a new violation type or a description change, which touches every consumer listed in "Consumers of Changed Contracts".
- The stored template is only reachable in `ToolNode`, not in `CodeExecutorTool`. Speculative: validating stored code would require passing it across the tool boundary and would still need handling for `{% %}` or `{{ }}` outside strings.
- Rendered code may fail `ast.parse` (e.g. a payload with `"""` inside a triple-quoted string); the AST layer already reports syntax errors as HIGH violations (`ast_security_checker.py:150-157`).
- `__builtins__`, `eval(`, `exec(`: the AST layer already treats these structurally, but the regex layer duplicates them (`yaml:151-167`), so both must be consistent.
- `workspace_script_runner.py` shares the validators (`:200`, `:219`) and gets any change.
- Test gap: no real-policy test covering string literals or the SHARED path.
- Task statement "applies to all default patterns" keeps the regex mechanism for restricted modules (upstream `get_import_patterns`) in place unless replaced; see Consumers.

---

## 7. Summary for Complexity Assessment

Layers: tool layer (`code_executor_tool.py`, `security_policies.py`, `ast_security_checker.py`, YAML), with a possible touch of the workflow node (`tool_node.py`) and shared Jinja util (`dynamic_value_utils.py`). Validation currently receives only the rendered string. Two validators exist: in-repo `check_security_policy` (JOBS, default mode) and upstream `llm_sandbox` `session.is_safe` (SHARED). Violation objects (`SecurityPattern`) carry no matched text or location, so line/column reporting cannot be derived from what is stored today.

Technical novelty is moderate: an AST layer already exists with a visitor pattern to extend, but the YAML-driven regex patterns and module import regexes are text-based and the SHARED path is in a third-party library. Tests are strong for policy thresholds and the AST checker but have no coverage for string-literal false positives, the SHARED path against real code, or Jinja-rendered code reaching the validator.

Key risks: the SHARED/JOBS split, the upstream `SecurityPattern` shape and its many mock-based consumers, custom YAML policies, and rendered code that fails to parse. The change surface is concentrated in about 4-6 source files plus new tests.

---

## 8. External References

None named by the task. (The ticket mentions `philips-internal/ri-vue-pacs` PR #21414 and the build-dispatch-payload node; neither is in this repository or reachable, so claims about their content are unverified.)
