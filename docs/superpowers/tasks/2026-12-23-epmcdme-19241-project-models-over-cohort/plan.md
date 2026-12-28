# Project Models Over Cohort: Backend Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Inside a project a cohort-limited user can access, their override or else the project list decides alone which models they may use; the cohort decides everywhere else.

**Architecture:** `ModelAccess` works out one deciding source and stays the only place that decides; `cohort_model_access` is the one gate in front of it. A small value, `ModelCheck`, tells the final check in `get_llm_by_credentials` which project and router a model was resolved for. It never touches billing.

**Tech Stack:** Python 3.12, FastAPI, SQLModel, LangChain/LangGraph, pytest.

**Spec:** `docs/superpowers/tasks/2026-12-23-epmcdme-19241-project-models-over-cohort/spec.md`. UI work is in `plan-ui.md`.

## Global Constraints

- "Limited" below also covers "unknown" (the cohort could not be read). Users with no cohort limit keep today's code path, results and messages (AC19). `TestNoCohortUnchanged` is never edited.
- The model-check project is never written to `request_info[PROJECT]`, the LLM context or an assistant. Existing budget and attribution tests are not edited.
- No database migration. No refactoring beyond the listed changes.
- No new comments except for a genuine non-obvious edge case; docstrings of one or two lines; `X | None` typing; line length 120; cognitive complexity at most 15 per function. Update docstrings that describe the old "platform, cohort, project" order in the code you change.
- In steps, test paths are under `tests/codemie/` unless they start with `tests/`.
- Tests: `.venv/Scripts/python.exe -m pytest <files> -q`, one process at a time, all files of a step in one command.
- Commit per task as `EPMCDME-19241: <summary>`, ending with "Generated with AI" and the trailer `Co-Authored-By: codemie-ai <codemie.ai@gmail.com>`. Add files by explicit path.
- Never commit or change: `.codemie/codemie-cli.config.json`, `config/customer/customer-config.yaml`, `litellm_config.yaml`, `src/codemie/datasource/loader/git_loader.py`, `src/codemie/repository/hosted_applications/filesystem.py`, `NUL`. Never open `.env` files.
- Feature flags are off in the local customer config, so tests patch `customer_config` in `model_access`, `model_availability_service` and `model_access_context`.

## Review Focus

1. The list's default was disabled while other listed models are live: the next default is used, not an error (Task 3).
2. The list stores deployment names, the request uses base names, auto-routers included (Task 3).
3. Only a user id is known and its row is missing or inactive: the cohort decides, no error (Task 2).
4. One chat spans projects, an assistant in P with a custom sub-assistant in Q: each follows its own project (Task 5).
5. A paused chat is resumed: the rebuilt agent still follows the assistant's project (Task 5).

---

### Task 1: Pin billing before anything changes

Test-first: no - characterisation tests; they pass on the current code and must pass unedited after Task 12.

**Files:**
- Test: `tests/enterprise/litellm/test_model_check_billing.py`
- Test: `tests/codemie/service/budget/test_model_check_billing_web.py`

- [ ] **Step 1: Write both files with literal expected values, run them (expected: PASS), commit.**

Rules for both: use only names that exist today; the caller is limited and every source (cohort, project list) allows the model, so the model never changes. Patch `codemie.service.user.user_by_id_loader.load_user_by_id` to return `UserLookup(user, True)` and `codemie.clients.postgres.get_session`, so later access reads need no database.

Proxy (AC25): drive `_proxy_to_llm_proxy` with a fake `get_llm_proxy_client`, following the request and patch helpers of `TestCohortModelAccess` (`test_proxy_router.py:4701`) and the funding patches in `test_cli_attribution_chain.py:269-450`. Read `request_info` from `track_proxy_metrics` and headers from `client.build_request`. Parametrise `/v1/chat/completions` and `/v1/models` over: header project funded; header project unfunded, so the default project pays; nothing funded, so the personal budget pays; personal LiteLLM key. Assert `PROJECT`, `SPEND_ATTRIBUTION_PROJECT`, `SPEND_ATTRIBUTION_CATEGORY`, `SPEND_SCOPE`, `BUDGET_FALLBACK_FROM`, `BUDGET_FALLBACK_KIND`, `BUDGET_FUNDING_UNKNOWN` and the attribution headers. Repeat one case with no cohort limit and assert equal values.

Web (AC26): with the funded probe of `_context` in `test_attribution_matrix_end_to_end.py:41`, build a chat agent in `team-a`, a workflow in `team-w` running a saved assistant of `team-a`, and a global workflow running it. Assert `current_project`, `budget_fallback_from`, `budget_fallback_kind`, `credentials`, and `HEADER_CODEMIE_TAGGING_PROJECT` on the built model.

---

### Task 2: The model-access scope knows the user and answers project access

Test-first: yes - `has_project_access` does not exist, and the scope keeps only an id.

**Files:**
- Modify: `src/codemie/service/llm/model_access_context.py:54-100`
- Modify: `src/codemie/core/exceptions.py:528-536`
- Modify: `src/codemie/rest_api/security/authentication.py:137`
- Modify: `src/codemie/datasource/base_datasource_processor.py:235`
- Modify: `src/codemie/datasource/file/file_datasource_update_processor.py:182`
- Modify: `src/codemie/workflows/workflow.py:1224`
- Modify: `src/codemie/enterprise/litellm/proxy_cohort_access.py:113-121,185`
- Test: `tests/codemie/service/llm/test_model_access_context.py`
- Test: `tests/codemie/service/llm/test_model_access_wiring.py`

**Interfaces (produces):**
- `model_access_scope(user: User | str | None)`, `set_scope_user(user: User | str | None)`, `model_access_for(user: User | str | None)`; `ModelAccessScope.user: User | None`. `current_user_id()` is unchanged.
- `has_project_access(user_id: str | None, project_name: str) -> bool`; `None` means the scope's user.
- `CohortAccessUnavailableException(what: str = "cohort model lists")`, details `"The {what} could not be read. Please try again shortly."`

- [ ] **Step 1: Failing tests**
  - Member, project admin and platform admin get True, a non-member False, all through `User.has_access_to_application`.
  - A scope opened with a `User` never calls `load_user_by_id`; one opened with an id loads the user once for two checks.
  - `UserLookup(None, ...)` gives False (Review Focus 3); an exception from the loader propagates.
  - `set_scope_user` with another user replaces the stored user and the cohort.
  - Authentication, a datasource job and a workflow run leave the user in `current_scope().user`.
- [ ] **Step 2:** Run both files. Expected: the new tests FAIL.
- [ ] **Step 3:** Implement. Import `load_user_by_id` and `get_session` inside the function. The listed callers pass the user object instead of its id; `file_processor_pool.py:162` keeps passing an id.
- [ ] **Step 4:** Run both files plus `agents/test_agent_spend_origin.py` and `service/llm/test_user_override_cache.py`. Expected: PASS. Commit.

---

### Task 3: One gate and one rule in ModelAccess

Test-first: yes - a model on the project list but outside the cohort is refused today.

**Files:**
- Modify: `src/codemie/service/llm/model_access.py`
- Modify: `src/codemie/service/llm/model_availability_service.py:91-104`
- Modify: `src/codemie/core/exceptions.py:464-518`
- Modify: `src/codemie/workflows/nodes/base_node.py:33,102-126,187,231`
- Modify: `src/codemie/service/assistant_service.py:45,205`
- Test: `tests/codemie/service/llm/test_model_access.py`
- Test: `tests/codemie/service/llm/test_model_availability_service.py`
- Test: `tests/codemie/service/assistant/test_model_resolution_chain.py`
- Test: `tests/codemie/service/test_user_override_wiring.py`
- Test: `tests/codemie/core/test_dependecies.py`
- Test: `tests/codemie/workflows/test_nodes_user_model_override.py`
- Test: `tests/codemie/rest_api/handlers/test_execution_model.py`
- Test: `tests/enterprise/litellm/test_proxy_router.py`

**Interfaces (produces):**

```python
class DecidingSource(StrEnum):
    OVERRIDE = "override"
    PROJECT = "project"
    COHORT = "cohort"

class ModelAccess:
    source: DecidingSource                                  # cached; limited users only
    def is_unlimited(self, call_site: str) -> bool: ...     # False when the cohort could not be read
    def ensure_cohort_known(self, call_site: str) -> None: ...  # raises the 503 when it could not be read
    def default_order(self) -> list[str]: ...               # base names, the rule's default chain
    def runs_in_router(self, router: str | None, model: str) -> bool: ...
    def choose(self, candidates, *, context, require=None, unmet: str = "") -> str: ...

class NoAllowedModelException(ModelAvailabilityException):  # code 400, keeps .source
    def __init__(self, source: str, *, project_name: str = "", empty: bool = False,
                 unselectable: Iterable[str] = (), reason: str = ""): ...

def cohort_model_access(user_id, project: Application | str | None, is_global=False, *, context) -> ModelAccess | None
```

Decisions:
- **Gate.** `cohort_model_access` builds the `ModelAccess` and returns None only when `is_unlimited`. The instance remembers its cohort read, a failed one included, and raises that same exception when the cohort is needed. `model_access.py` keeps reading through its module-level `cohort_list` and `cohort_defaults`, which tests patch.
- **Source.** In order: no project, both flags off, or no access gives COHORT (skip the access read when both flags are off); an override with at least one live model gives OVERRIDE; a policy mode other than UNRESTRICTED gives PROJECT; else COHORT. Errors while reading access, override or project list become `CohortAccessUnavailableException("project access" | "personal model list" | "project model list")`, for limited users only.
- **Platform step.** A name is live when it is known, not disabled, and every model it calls as a router, classifier included, is known and not disabled. `_cohort_allows` keeps only cohort membership and the undeclared-tiers refusal. Under OVERRIDE or PROJECT a router needs only its own name.
- **Order in `_allows`.** When the source is COHORT, read the cohort before the platform step, so a failed read is a 503 and never "not allowed".
- **Defaults.** Override default (source OVERRIDE only), project default, platform default, cohort defaults (source COHORT only), catalog order.
- **Tier check.** `runs_in_router` is true when the router is allowed and one of its called models shares a name with `model` through `model_aliases`.
- **Nothing allowed.** `NoAllowedModelException` replaces `NoCommonModelException` everywhere, tests included. Messages:

| source | empty | none usable | all deprecated |
|---|---|---|---|
| cohort | unchanged | unchanged | unchanged |
| project | `Project 'X' allows no models: its model list is empty` | `Project 'X' allows no models: every model on its list is disabled or no longer available` | `The models of project 'X' are all deprecated` |
| override | n/a | n/a | `Your personal models in project 'X' are all deprecated` |

  Project details end with "Ask a project administrator to update the project's model list."; override details with "Ask a project administrator to update your personal model list."
- **Causes (AC22).** `ModelNotWhitelistedException.cause`: platform `is disabled or no longer available`; a router with dead models `cannot be used because these models are disabled or no longer available: a, b`; override `is not in your personal model list for project 'X'`; project and cohort as today; `unmet` when a model passes the rule but fails `require`. `_report_fallback` logs the same cause as `reason`. `substitution_reason` gains the override text `The configured model is not in your personal model list for this project. An available fallback is used.`

- [ ] **Step 1: Failing tests** in `test_model_access.py`:
  - Order and all four flag rows of the spec; `userModelOverride` alone ignores the stored list and default.
  - No access: list and override have no effect. An access, override or list read that raises: 503. Both flags off: access is not read.
  - Dead override (removed models, disabled models): the list decides, or the cohort without one. Empty list and list of dead models: `NoAllowedModelException`, source `project`, exact messages above.
  - A listed Switchyard or auto-router outside the cohort is allowed; an undeclared auto-router too; one with a disabled tier or classifier is not.
  - Failed cohort read: a listed model is allowed and `choose` works; with no list 503; `filter` over the catalog reads the cohort once.
  - Review Focus 1 and 2; `default_order` per source; `runs_in_router` with a tier's deployment name, a foreign model and a disallowed router; one refusal message per cause.
- [ ] **Step 2: Change the tests that encode the old rule.** Fixtures `env`, `_cohort_scope` (two files), `cohort_env`, `_env` and `cohort` (proxy) patch `codemie.service.llm.model_access.has_project_access` to True.

| Test | New expectation |
|---|---|
| `test_model_access.py:162` | opus and sonnet allowed; gpt and old refused |
| `:172` | opus and sonnet allowed; haiku refused |
| `:194` | `["haiku", "gpt"]` |
| `:287` | override default `opus` |
| `:293`, `:300` | the override default is a disabled model; the chain goes on to platform default, then first allowed |
| `:312`, `:323` | the project, then the override, allows opus although the cohort does not |
| `:358` | cohort defaults are not used when an override decides |
| `:379` | list decides, so `haiku`; add the same case with `allowed=None` for the cohort default |
| `:462` | `choose(["sy-judged"])` returns `opus` |
| `:480` | returns `haiku` |
| `:496` (`platform` case) | `Model 'old' is disabled or no longer available` |
| `:538` | `check("opus")` passes |
| `test_model_availability_service.py:1136` | `NoAllowedModelException` naming the project's empty list |
| `test_model_resolution_chain.py:281` | list [D, M] decides: runs on D |
| `test_dependecies.py:386,415` | cohort `frozenset({"retired"})`, no project: `NoAllowedModelException`, source `cohort` |
| `test_nodes_user_model_override.py:209` | list `["retired"]`: `NoAllowedModelException` despite `fail_open` |
| `test_nodes_user_model_override.py:247` | `CohortAccessUnavailableException` instead of `NotFoundException` |
| `test_proxy_router.py:4877` | the listed model is forwarded unchanged (AC15) |
| `test_proxy_router.py:5517` | `["haiku", "opus"]` |

- [ ] **Step 3:** Run the eight files. Expected: new and changed tests FAIL.
- [ ] **Step 4:** Implement. In `base_node.py` and `assistant_service.py` only swap the exception name here.
- [ ] **Step 5:** Run the eight files plus `service/tools/test_toolkit_service.py`, `service/tools/test_disabled_image_model_fallback.py` and `service/test_llm_service.py`. Expected: PASS, `TestNoCohortUnchanged` unedited. Commit.

---

### Task 4: The final check accepts the project and router

Test-first: yes - `get_llm_by_credentials` swaps a project-allowed model to a cohort one.

**Files:**
- Create: `src/codemie/service/llm/model_check.py`
- Modify: `src/codemie/core/dependecies.py:343-393`
- Modify: `src/codemie/core/router_chat_model.py:295-345`
- Test: `tests/codemie/core/test_dependecies.py`
- Test: `tests/codemie/core/test_router_chat_model.py`
- Test: `tests/codemie/core/test_prompt_caching.py:125`
- Test: `tests/codemie/core/test_model_check_call_sites.py`

**Interfaces (produces):**

```python
@dataclass(frozen=True)
class ModelCheck:
    """The project a model was resolved for (None: the cohort decides) and the router it may be a tier of."""
    project: str | None = None
    router: str | None = None

    @classmethod
    def for_asset(cls, project: str | None, is_global: bool | None) -> ModelCheck: ...  # global gives project=None

def model_check_kwargs(check: ModelCheck | None) -> dict[str, ModelCheck]: ...  # {} when None
```

`get_llm_by_credentials(..., model_check: ModelCheck | None = None)`, `enforce_allowed_model(requested_model, project=None, require=None, model_check=None)`, `build_chat_model_for(router, *, model_name, request_id, llm_params, model_check=None)`.

- [ ] **Step 1: Failing tests**
  - Limited, `ModelCheck("proj")`: a listed model is kept, one off the list is swapped inside the list (AC14), and in the same scope a call without `model_check` still gets the cohort model (AC13).
  - Fresh `model_access_scope` for the same user on a new thread: the listed model is kept (AC12).
  - A tier under its deployment name passes with `ModelCheck("proj", router="sy")` and is swapped without a router. Use a router whose base and deployment names differ.
  - Unlimited: `model_check` changes nothing, and the project list is not applied.
  - `build_chat_model_for` passes `model_check` to every candidate.
  - `test_model_check_call_sites.py`: walk the AST of `src/`, collect each `get_llm_by_credentials` call as `(path, enclosing function)` with counts, and compare with two tables, `PASSES_PROJECT` and `COHORT_ONLY`. A call belongs to the first when it has the `model_check` keyword or unpacks `model_check_kwargs(...)`. Any difference fails and names the call. There are 47 calls. Start with only the two in `build_chat_model_for` under `PASSES_PROJECT`; Tasks 5 to 8 move the rest.
- [ ] **Step 2:** Run the four files. Expected: FAIL.
- [ ] **Step 3:** Implement. For a limited user: gate with `model_check.project`, return the model when `runs_in_router`, else `choose`. For anyone else: today's `ModelAccess.for_user(current_user_id(), project)`. Say in the docstring that `project` is not the model-check project. The assertion at `test_dependecies.py:407` becomes "the first `for_user` call is `("user-1", None)`"; the lambda at `test_prompt_caching.py:125` takes a fourth argument.
- [ ] **Step 4:** Run the four files. Expected: PASS. Commit.

---

### Task 5: Assistants and sub-agents carry the project

Test-first: yes - an assistant in a project offering A is built on a cohort model.

**Files:**
- Modify: `src/codemie/service/assistant/subagent_build.py:57-87`
- Modify: `src/codemie/service/assistant_service.py:169-187,704-847,1033-1194`
- Modify: `src/codemie/agents/assistant_agent.py:174-250,323-397`
- Modify: `src/codemie/agents/langgraph_agent.py:215-300,789-801`
- Modify: `src/codemie/rest_api/handlers/hedged_handler.py:488-491`
- Test: `tests/codemie/service/assistant/test_model_check_build.py`
- Test: `tests/codemie/service/test_user_override_wiring.py`
- Test: `tests/codemie/service/llm/test_model_access_wiring.py`
- Test: `tests/codemie/agents/test_assistant_agent/test_initialize_llm.py`
- Test: `tests/codemie/agents/test_langgraph_agent_initialize_llm.py`
- Test: `tests/codemie/rest_api/routers/test_ide_model_selection.py`
- Test: `tests/codemie/core/test_model_check_call_sites.py`

**Interfaces:**
- Consumes: `ModelCheck`, `cohort_model_access`, `choose(unmet=)`.
- Produces: `SubagentBuildContext.model_check: ModelCheck | None = None` (None: the assistant's own project), copied by `child()` and accepted by `root(..., model_check=None)`; `model_check: ModelCheck | None = None` as constructor argument and class-level default on both agent classes, because tests build agents without `__init__`.

- [ ] **Step 1: Failing tests** (`test_model_check_build.py` takes each resolved model through the real final check)
  - Chat, AC1 to AC3; global assistant and no project use the cohort (AC4); both agent classes; each Switchyard tier built as itself (AC6).
  - Workflow in P with an assistant of Q: main agent, a built-in and a custom sub-agent all follow P; in a global workflow the cohort decides (AC9). Assert `assistant.project` and the LLM context are untouched.
  - Review Focus 4, and 5 through `SubagentBuildContext.root(BuildChannel.RESUME)`.
  - `/inference/virtual` naming a project without access runs on a cohort model and is not refused (AC27).
  - Failed cohort read: chat in a project with a list builds; a hedged chat too; without a list 503 (AC20).
  - `AIToolsAgent` with tools and only models without tool support: the refusal says `cannot call tools, which this assistant needs`.
- [ ] **Step 2:** Run the test files. Expected: FAIL.
- [ ] **Step 3:** Implement.
  - `_resolve_build_model(..., model_check=None)` gates on `model_check or ModelCheck.for_asset(assistant.project, assistant.is_global)`. The no-limit branch is unchanged.
  - `build_agent_handle` passes `build_context.model_check` and gives the agent `replace(check, router=llm_model)`. `build_agent_for_workflow` uses `ModelCheck.for_asset(project_name, is_global)` for its root context and agent.
  - `AIToolsAgent._resolve_llm_model` gates on its `model_check`, else the assistant's project, and passes `unmet`.
  - `hedged_handler.py:491` suppresses `CohortAccessUnavailableException` while priming the read.
  - Move `_initialize_llm` in the call-site table and update the exact-call assertions in `test_initialize_llm.py`.
- [ ] **Step 4:** Run the test files plus `service/assistant/test_create_subagent_executors.py`, `service/budget/test_attribution_matrix_end_to_end.py` and `service/budget/test_model_check_billing_web.py`. Expected: PASS. Commit.

---

### Task 6: Workflow nodes use the gate first

Test-first: yes - a state processor in a project offering A builds a cohort model.

**Files:**
- Modify: `src/codemie/workflows/nodes/base_node.py:102-126,169-258`
- Modify: `src/codemie/workflows/nodes/state_processor_node.py:163`
- Modify: `src/codemie/workflows/nodes/result_finalizer_node.py:87`
- Modify: `src/codemie/workflows/nodes/summarize_conversation_node.py:168,297,328`
- Test: `tests/codemie/workflows/test_nodes_user_model_override.py`
- Test: `tests/codemie/workflows/nodes/test_model_selection.py`
- Test: `tests/codemie/core/test_model_check_call_sites.py`

**Interfaces:** Produces `BaseNode.model_check -> ModelCheck | None`, a property from `workflow_config`; None without one.

- [ ] **Step 1: Failing tests.** Rewrite `TestCohortBackstopInNodes` (seven test functions) to run the real `ModelAvailabilityService`:
  - A listed model outside the cohort is kept; one outside the list gets the project default; a dead override is ignored; a global workflow uses the cohort; no cohort limit leaves the result unchanged.
  - With `fail_open`, an empty list and a list of dead models still raise `NoAllowedModelException` naming project `demo` and the state (AC8).
  - A broken project gives the 503 without `fail_open`, and the requested model with it.
  - Each node passes `model_check=ModelCheck("demo")` to `get_llm_by_credentials`.
- [ ] **Step 2:** Run the three files. Expected: FAIL.
- [ ] **Step 3:** Implement. Delete `_apply_cohort`. `BaseNode.resolve_user_override_model` returns None for a limited user, so `resolve_execution_model` decides alone through the gate already in `resolve_model_for_execution`. Keep re-raising `NoAllowedModelException` despite `fail_open`. Update the exact calls at `test_model_selection.py:94,114`. Leave `supervisor_node.py` as it is. Move the five calls in the table.
- [ ] **Step 4:** Run the three files. Expected: PASS. Commit.

---

### Task 7: Tool assembly follows the project

Test-first: yes - building File System or Git tools ends a run whose cohorts share no model.

**Files:**
- Modify: `src/codemie/service/tools/toolkit_service.py:196-248,571-907,1026-1089,1157-1207,1354-1427,1495-1554,1579-1725,1757-1849,2133-2180`
- Modify: `src/codemie/service/tools/toolkit_settings_service.py:204-240,265-289,356-371,374-409`
- Modify: `src/codemie/service/assistant_service.py:762-774,1102-1116`
- Modify: `src/codemie/service/tools/tool_service.py:146-153`
- Test: `tests/codemie/service/tools/test_toolkit_model_check.py`
- Test: `tests/codemie/service/tools/test_toolkit_service.py`
- Test: `tests/codemie/service/tools/test_toolkit_settings_service.py:445`
- Test: `tests/codemie/service/tools/test_disabled_image_model_fallback.py`
- Test: `tests/codemie/service/test_user_override_wiring.py`
- Test: `tests/codemie/core/test_model_check_call_sites.py`

**Interfaces:** Produces an optional keyword `model_check: ModelCheck | None = None` on `collect_agent_tools`, `get_toolkit_methods`, `get_core_tools` and its callees, `add_context_tools`, `add_file_tools`, `get_per_call_git_tools`, `_build_ocr_model`, and the three `ToolkitSettingService` builders. When None, `collect_agent_tools` uses the assistant's own project and `router=llm_model`, OCR uses `ModelCheck(project_name)`, and every other callee is cohort only.

- [ ] **Step 1: Failing tests**
  - Cohorts with no common model, project offering A: File System, Git with a data source, and per-call Git tools are built on A (AC28).
  - OCR and SharePoint vision: a listed model outside the cohort is accepted, one off the list refused, a dead override ignored (AC11, AC21); a global assistant uses the cohort; in a workflow, P decides for an assistant of Q (AC9). A workflow tool step in a global workflow uses the cohort.
  - `POST /v1/tools/{tool_name}/invoke` with an OCR tool naming a project without access is held to the cohort (AC27).
  - File-reading model: the agent's own follows the project, a platform-picked one the cohort. The agent on a Switchyard router: a file model that is one of its tiers is kept.
  - Failed cohort read: image generator and platform-picked vision model are left out, the build goes on (AC20).
  - `project_name` passed for credentials is the same as before in every builder.
- [ ] **Step 2:** Run the test files. Expected: FAIL.
- [ ] **Step 3:** Implement.
  - Both callers in `assistant_service.py` pass the agent's `ModelCheck` from Task 5.
  - `get_toolkit_methods` closes over `model_check` for the File System entry; the lambdas keep their five arguments, because other callers use them.
  - `_instantiate_tool` passes `model_check` only when it injects the agent's own model, not `multimodal_llms[0]`.
  - `_build_ocr_model` calls the gate first and then only `access.check(name)`; the older override and project checks run for unlimited users. `_build_sharepoint_vision_model` also skips a name on `NoAllowedModelException`.
  - `_build_file_vision_model` returns None on `CohortAccessUnavailableException` too. `_resolve_image_generation_model` needs no change behind the new gate; the test proves it.
  - `ToolsService.find_tool_from_config` passes `ModelCheck.for_asset(assistant.project, assistant.is_global)` to `get_core_tools`.
  - Move six calls in the table: `_instantiate_tool`, `_build_ocr_model`, `_initialize_llm_for_files` and the three settings builders. Update the exact-call assertions in `test_toolkit_service.py` (3575-3728) and `test_toolkit_settings_service.py:445`.
- [ ] **Step 4:** Run the test files plus `service/tools/test_toolkit_service_git_per_call.py`, `service/tools/test_toolkit_service_file_tools.py`, `service/tools/test_tool_service_git_per_call.py` and `service/tools/test_tool_execution_service.py`. Expected: PASS. Commit.

---

### Task 8: Tools and compaction that build a model during the run

Test-first: yes - a knowledge base tool given the agent's model runs on a cohort model beside it.

**Files:**
- Modify: `src/codemie/agents/assistant_agent.py:426-458,506-517`
- Modify: `src/codemie/agents/langgraph_agent.py:302-309,1707-1732`
- Modify: `src/codemie/agents/tools/code/base_tools.py:27-34,94`
- Modify: `src/codemie/agents/tools/code/read_files_tools.py:46-49,91-127`
- Modify: `src/codemie/agents/tools/code/tools.py:113`
- Modify: `src/codemie/agents/tools/kb/search_kb.py:134,194,328`
- Modify: `src/codemie/service/search_and_rerank/kb.py:77-103,296`
- Modify: `src/codemie/chains/kb_sources_selector_chain.py:31-51`
- Modify: `src/codemie/service/conversation/history_compaction_service.py:45-369`
- Modify: `src/codemie_tools/git/gitlab/gitlab_openai_tools.py:209-274`
- Modify: `src/codemie_tools/data_management/workspace/inspect_workspace_image_tool.py:71,110`
- Test: `tests/codemie/agents/tools/test_tool_model_check.py`
- Test: `tests/codemie/agents/tools/kb/test_search_kb.py`
- Test: `tests/codemie/service/conversation/test_history_compaction_service.py`
- Test: `tests/codemie/core/test_model_check_call_sites.py`

**Interfaces:** Produces a tool field `model_check: ModelCheck | None`, default None, excluded from serialisation. Both `_configure_tools` set it to the agent's value when the tool has the attribute, next to `throw_truncated_error`. It is not put in `tool.metadata`, which goes to tracing.

- [ ] **Step 1: Failing tests**
  - Parametrised over the KB tool (selector chain and `llm_routing`), the code search, repo tree and read-with-summary tools, both GitLab update tools and the workspace image tool: configured by an agent, each builds its model with the agent's `model_check`; built by a direct tool call, with none.
  - A KB tool run through `with_captured_origin` on a plain thread keeps the project's model.
  - Compaction passes `model_check` when it reuses the chat's model and omits it on its own summarisation model, in the sync and async paths.
- [ ] **Step 2:** Run the four files. Expected: FAIL.
- [ ] **Step 3:** Implement. The two GitLab calls use `**model_check_kwargs(self.model_check)`, because `test_gitlab_budget_attribution.py` pins their exact arguments and must not be edited. Move the last eleven calls. The table then holds 25 `PASSES_PROJECT` and 22 `COHORT_ONLY` calls; the cohort-only ones are chat naming, conversation analysis, data source indexing and file extraction, the assistant, skill and workflow generators, workflow output changes, assistant validation, the supervisor node, image generation, the platform-picked file vision model, and the two direct tool calls.
- [ ] **Step 4:** Run the four files plus `tests/codemie_tools/git/test_gitlab_budget_attribution.py`, `tests/codemie_tools/data_management/workspace/test_inspect_workspace_image_tool.py`, `chains/test_kb_sources_selector_chain.py` and `service/search_and_rerank/test_kb.py`. Expected: PASS. Commit.

---

### Task 9: Selectors offer and mark what a run keeps

Test-first: yes - a listed router outside the cohort is not offered.

**Files:**
- Modify: `src/codemie/service/llm/model_access_pickers.py`
- Modify: `src/codemie/service/llm_service/llm_service.py:395-449,1367-1426,1473-1481`
- Modify: `src/codemie/rest_api/routers/llm_models.py:42-94`
- Test: `tests/codemie/service/test_llm_service.py`
- Test: `tests/codemie/rest_api/routers/test_llm_models.py`

**Interfaces:** Produces `picker_access(user: User | None, project: Application | None, context: str) -> ModelAccess | None`, which replaces the three functions in `model_access_pickers.py`.

- [ ] **Step 1: Failing tests**
  - `test_llm_service.py:2048` becomes "the project list decides": `["m-a", "m-b"]`, with the flags on in `model_access` too.
  - Models and routers for every flag row, `userModelOverride` alone included (AC5); web-hidden models stay hidden; a router with a disabled classifier is not offered (AC7); dead override; empty list gives nothing.
  - Failed cohort read: the list of a project that has one, else 503.
  - `/v1/llm_models` and `/v1/default_models/{category_id}` naming a project without access, `userModelOverride` off: the cohort list (AC27). With it on, today's 403 stays (`get_project_from_id`, for every user).
  - `TestCohortDefaultInPickers`: patch `picker_access` with a stub whose `default_order` returns the names. The marked default is the first name offered and not deprecated. `apply_cohort_limit=false` never calls it.
- [ ] **Step 2:** Run both files. Expected: FAIL.
- [ ] **Step 3:** Implement. When `apply_cohort_limit` is set and `picker_access` returns an access, computed before `project` is set to None for the flag, apply only visibility and then the access; otherwise today's filters. In `llm_models.py` a limited user's default comes from `_apply_project_default(models, *access.default_order())`; drop the `cohort_defaults` parameter. Image generation calls `picker_access(user, None, ...)`.
- [ ] **Step 4:** Run both files plus `rest_api/routers/test_project_model_availability.py`. Expected: PASS. Commit.

---

### Task 10: Asset creation, assistant details and CodeMinions

Test-first: yes - a dead override still refuses a listed model at creation, and a refused CodeMinions default is a 400.

**Files:**
- Modify: `src/codemie/service/llm/model_availability_service.py:383-418`
- Modify: `src/codemie/service/assistant_service.py:189-211`
- Modify: `src/codemie/service/codeminions_chat/turn_sender.py:70,456-473`
- Test: `tests/codemie/service/llm/test_model_availability_service.py`
- Test: `tests/codemie/service/assistant/test_model_resolution_chain.py`
- Test: `tests/codemie/service/codeminions_chat/test_turn_sender_model.py`
- Test: `tests/codemie/service/test_user_override_wiring.py`

- [ ] **Step 1: Failing tests**
  - Creation: listed model outside the cohort accepted; cohort model off the list refused; dead override ignored (AC10, AC21). The validation metric is still sent as `allowed` or `blocked`.
  - CodeMinions: a picked model follows the rule and is never substituted, a dead override is ignored; a default refused with `NoAllowedModelException`, for each source, is 422 `model_not_allowed`; a 503 stays 503 (AC24).
  - `_resolve_effective_llm_model`: the reason names platform, personal list, project or cohort (AC22). No change is expected in `catalog.py`.
- [ ] **Step 2:** Run the four files. Expected: FAIL.
- [ ] **Step 3:** Implement. `validate_model_for_asset_creation` calls the gate first and runs `_validate_override_or_project` only for unlimited users. `resolve_requested_model` skips its override pre-check for limited users. Catch the new type in `turn_sender.py:471`.
- [ ] **Step 4:** Run the four files. Expected: PASS. Commit.

---

### Task 11: The proxy handles failed reads and lists the right project

Test-first: yes - `/v1/models` lists the paying project's models, and a failed cohort read refuses a listed model.

**Files:**
- Modify: `src/codemie/enterprise/litellm/proxy_cohort_access.py:15-23,133-225`
- Modify: `src/codemie/enterprise/litellm/proxy_router.py:338-377,2376-2409,2475-2504,2540-2547,2636-2648`
- Test: `tests/enterprise/litellm/test_proxy_router.py`

**Interfaces:** `narrow_models_to_cohort(data, routers, user: User | str | None, project=None)` and `_augment_models_list_response(body, user=None, project=None)` take the user. `_build_proxy_response(..., access_project: str | None = None)` and `_apply_cohort_step(..., access_project: str | None)` take the project worked out once.

- [ ] **Step 1: Failing tests**
  - Off-list but in the cohort: switched, or 403 for path, form and header models (AC16). Override decides over the list. A listed router outside the cohort is kept.
  - Gzip and unreadable bodies are refused although a list decides; body fallbacks are removed (AC17).
  - Failed cohort read: a listed model is forwarded with its fallbacks removed; an off-list model, an unreadable body, an unreadable form and `/v1/models` give 503.
  - `/v1/models` through `_proxy_to_llm_proxy` lists the header project's models when the default project pays and when the personal budget pays (AC18), and `request_info[PROJECT]` still names the payer.
  - No cohort limit: the project list is still not applied.
- [ ] **Step 2:** Run the file. Expected: the failed-read and `/v1/models` tests FAIL.
- [ ] **Step 3:** Implement. `enforce_cohort_model` uses `cohort_model_access(user.id, project, context="llm_proxy")` and returns the request unchanged when it is None. It calls `ensure_cohort_known` before refusing an unreadable body or form, and before checking or switching a model that `allows` rejects. The models list calls `ensure_cohort_known` first. `_proxy_to_llm_proxy` computes `proxy_access_project(request_info, user)` once before the cohort step.
- [ ] **Step 4:** Run the file plus `tests/enterprise/litellm/test_model_check_billing.py`, `tests/enterprise/litellm/test_cli_attribution_chain.py` and `rest_api/routers/test_integration_gateway_llm.py`. Expected: PASS. Commit.

---

### Task 12: Leftover wording and the billing proof

Test-first: no - wording only; the behaviour is covered by the tasks above.

**Files:**
- Modify: `src/codemie/rest_api/handlers/execution_model.py:64-67`
- Modify: `src/codemie/service/tools/assistant_factory.py:120-136`
- Modify: `src/codemie/service/assistant/assistant_engine_builder.py:177-185,251-252`

- [ ] **Step 1:** Update these docstrings and comments to the new rule. Search `src/` for `NoCommonModel`, `no common`, `model in common`, `intersect` and `_apply_cohort`; about model access, only the text for several cohorts sharing no model may remain (AC23). Run the two billing files from Task 1, `service/budget/test_attribution_matrix_end_to_end.py`, `tests/enterprise/litellm/test_llm_factory.py` and `core/test_model_check_call_sites.py`. Expected: PASS with no edits to the billing and attribution files. Commit.

---

## Negative constraints checked

| Constraint | Honoured by |
|---|---|
| Users with no limit see no change | Gate in Task 3; an unlimited case in Tasks 4, 6, 9, 11 |
| Payer, spend fields and headers do not change | Task 1 pins them, Tasks 5, 11 and 12 re-run them; no task writes `request_info[PROJECT]` or the LLM context |
| A named project without access is not refused | Tasks 5, 7, 9; the existing 403 in `get_project_from_id` is untouched |
| The proxy must not let any model through | Tasks 3 and 11 keep the limit as the condition |
| Approvals are not stored or trusted | `ModelCheck` carries names only; Task 4 decides again |
| Image generation stays cohort only; no extra check on saving lists, updating assistants or saving workflows | Not touched; Task 7 passes no project to image models |
| No migration, no embedding changes | No task |
