# Technical Research

**Task**: cohort project model access override
**Generated**: 2026-12-23
**Research path**: filesystem

---

## 1. Original Context

Title: EPMCDME-19241 follow-up - a project's own model list, or a user's personal model override in a project, takes priority over the user's cohort limit.

Today a cohort-limited user's model must pass platform, then cohort, then project (personal override, else the project list). Lists are intersected. The new rule: within a given project, the FIRST of these that exists decides, alone:
  1. the user's personal model override in that project (userModelOverride feature);
  2. the project's own model list (projectModelOverride feature, allowed_models set);
  3. the user's cohort limit.
Models disabled on the platform stay blocked everywhere.

Consequences agreed:
- A project with no model list (allowed_models NULL, the default), a personal project, a global asset, or no project at all: the cohort applies exactly as now.
- If a project (or override) allows a model, a cohort member can select it and run it there, even though their cohort forbids it. This includes routers (Switchyard and LiteLLM auto-routers): a router the project list or override includes works there even if the cohort forbids the models it calls.
- It applies to chat, assistants, workflows, model selectors and the LLM proxy.
- The LLM proxy must keep enforcing the project list or override for cohort-limited users. Users without a cohort are not held to the project list on the proxy today (existing behaviour, stays unchanged). Simply skipping the cohort step for cohort users whose project has a list would let them call any model through the proxy by naming such a project, so that must not happen.
- The error "Your cohort's models and the models of project 'X' have no model in common" should no longer be reachable, as the two lists are no longer combined.
- Users with no cohort limit see no change at all. Users in several cohorts still get the intersection of their cohorts where the cohort applies.

Explicitly accepted / out of scope:
- Saving a project list or an override is NOT checked against anyone's cohort. Everyone who manages a project (project admins included, in a cohort or not) sees the full model list there, as today. It is knowingly accepted that a cohort-limited user can create a project, add any model to it and use it there.
- Image generation (service/tools/toolkit_settings_service.py) checks only the cohort and passes no project today; leave it as is.
- No database migration is expected.

Please verify these claims in the code instead of taking them as given, and pay special attention to:
- every place that reads the cohort limit directly (cohort_list, cohort_limit, cohort_defaults, cohort_default_models, cohort_model_access) as opposed to going through ModelAccess: which of them need to know the project for the new rule. Known starting points: src/codemie/service/llm/model_access.py, model_access_context.py, model_access_pickers.py, model_availability_service.py, enterprise/litellm/proxy_cohort_access.py and proxy_router.py, core/dependecies.py, agents/assistant_agent.py, workflows/nodes/base_node.py, rest_api/routers/llm_models.py and routers/assistant/catalog.py, service/assistant_service.py, service/tools/toolkit_service.py, datasource/loader/file_extraction_utils.py, rest_api/handlers/hedged_handler.py;
- the fallback/default chain (override default, project default, platform default, cohort defaults, first allowed) when the project list or override decides;
- user-facing refusal and substitution messages (NoCommonModelException, ModelNotWhitelistedException, substitution_reason) that assume both lists apply;
- /v1/models on the proxy: a known, unfixed bug there is that budget attribution replaces the project in request_info before the list is narrowed, so the list may be computed for a different project than the chat check. State how it interacts with the new rule;
- compressed or unreadable proxy bodies, which are refused for cohort-limited users: what should happen when the project list, not the cohort, decides;
- places where the "no cohort limit" path and the "ModelAccess" path resolve differently, since a cohort user in a project with a list could go down either;
- which existing tests encode the old intersection rule and will need to change;
- the feature flags being off, a deny-all (empty) project list, and an override whose models all left the catalog.

---

## 2. Codebase Findings

Paths are under `src/codemie/`. "Limited" = `cohort_list()` is not None. "Unlimited" = it is None.

### Existing Implementations

**Purpose A: decide which models one user may use in one project**
- `ModelAccess` (`service/llm/model_access.py:105`) is the central rule. `_allows` (~:189-202): limited = platform AND cohort AND project step; unlimited = project step only. `_project_allows` already implements "override if a row exists, else project policy".
- `ProjectModelPolicy` (`service/llm/model_availability_service.py:123`) is the project list: UNRESTRICTED (flag off, no project, global, `allowed_models` NULL, unknown project name), DENY_ALL (`[]`), WHITELIST.
- `resolve_user_override_model` / `user_override_allows_model` (same file :259, :370) are the unlimited override path.
- `cohort_model_access` (same file :91) returns a `ModelAccess` only when limited, else None and the caller uses the older chain. It turns a global asset into `project=None`.

**Purpose B: hold every web-side model call to the rule (the backstop)**
- `get_llm_by_credentials` -> `enforce_allowed_model` (`core/dependecies.py:341-358, 377`) builds `ModelAccess.for_user(current_user_id(), project)` and swaps the model.
- **No production caller passes `project`.** An AST scan of `src/` found about 45 call sites, none with `project=`. For a limited user every one is therefore a cohort-only check, run after the project-aware resolver has chosen.
- Sites that build a model already resolved for a project, where the backstop swaps a project-allowed model back to a cohort model: `agents/assistant_agent.py:390`; `core/router_chat_model.py:319, 338` (LangGraph agents, including **each tier of a Switchyard router**, checked by the tier's own name); `workflows/nodes/{state_processor_node:163, result_finalizer_node:87, summarize_conversation_node:168,297,328, supervisor_node:96}`; `service/tools/toolkit_service.py:1207` (OCR, after its own project check).
- Other sites, never project-checked today:
  - Tools and KB: `agents/tools/kb/search_kb.py:328`, `chains/kb_sources_selector_chain.py:51`, `service/search_and_rerank/kb.py:296`, `agents/tools/code/{base_tools:94, read_files_tools:47, tools:113}`, `toolkit_service.py:1058,1834,1842`, `toolkit_settings_service.py:165,240,370,409`, `tool_execution_service.py:235,531`, `codemie_tools/git/gitlab/gitlab_openai_tools.py:247,273`, `codemie_tools/.../inspect_workspace_image_tool.py:110`.
  - Conversation: `history_compaction_service.py:242,352`, `chat_naming_service.py:74`, `conversation_analysis_service.py:382`.
  - Datasources: `code_summary_datasource_processor.py:62`, `docs_generation_service.py:88`, Azure DevOps wiki and work item `:110`, `file_extraction_utils.py:114`.
  - Generators: `assistant_generator_service.py:802`, `skill_generator_service.py:114`, `skill_service.py:1676`, `workflow_output_change_request_service.py:37`, `workflows/assistant_generator/.../base_validation_node.py:74`, five `workflows/workflow_generator/nodes/*`.

**Purpose C: show only selectable models**
- `get_allowed_chat_models` and `get_allowed_router_options` (`service/llm_service/llm_service.py:1367, 394`) apply override-or-project first, then `narrow_models_by_cohort` (:1415) and `narrow_router_options_by_cohort` (:441) from `model_access_pickers.py`.
- The router narrowing takes no project and uses `ModelAccess.for_user(user.id, None)`.
- Both methods set `project = None` when `projectModelOverride` is off (:412, :1403), after reading the override. With only `userModelOverride` on, the narrowing therefore receives no project and cannot see the override.
- `rest_api/routers/llm_models.py:42-65` marks the default. `cohort_default_models(user)` has no project, but a cohort default is marked only if it is in the list.

**Purpose D: LLM proxy and gateway** (`enterprise/litellm/proxy_cohort_access.py`)
- `enforce_cohort_model` (:145) returns at once for an unlimited user (:187), then refuses an unreadable body, then checks through `ModelAccess` with the project. `narrow_models_to_cohort` (:207) does the same for `/v1/models`. These are the only place where the project list is enforced on the proxy.
- `proxy_access_project` (:100): the header project, else the user's default project; None for a project named after the username or email. A header project is honoured only for members (`proxy_router.py:691-692, 758-762`; gateway: `integration_gateway_llm_attribution.py:122`). An admin naming a project they are not a member of gets their default project.

**Every direct reader of the cohort limit**

| Site | Has the project? | What it does with the limit |
|---|---|---|
| `model_access.py:127` and uses | yes | the rule, fallback chain, messages |
| `model_availability_service.py:99` (`cohort_model_access`) | yes | gate only; ignores the project when deciding whether to return an object |
| `model_access_pickers.py:37` (models) | yes, but see flag note in C | gate |
| `model_access_pickers.py:42, 52` (default, routers) | **no** | gate / cohort defaults |
| `proxy_cohort_access.py:187, 215` | yes | gate |
| `core/dependecies.py:356` | parameter exists, **never passed** | backstop |
| `workflows/nodes/base_node.py:112` (`_apply_cohort`) | yes, None for global | gate, then `choose` |
| `assistant_agent.py:346`, `assistant_service.py:177, 1002`, `catalog.py:242`, `model_availability_service.py:416, 476` | yes, and pass `is_global` except :416 | via `cohort_model_access` |
| `model_availability_service.py:549` (`resolve_assistant_model`) | yes, but passes `user_id=None` | override not seen; its one service caller reaches it only when unlimited |
| `toolkit_service.py:1204` (OCR) | yes, but **no `is_global`** | a global assistant's project list is treated as deciding |
| `toolkit_settings_service.py:96` (images) | no, by design (out of scope) | cohort only |
| `file_extraction_utils.py:101`, `hedged_handler.py:491` | no | preload the catalog / prime the cohort read; decide nothing |

### Decisions Already in the Code
- **Intersection was a recorded user decision**: "cohort ∩ override, else cohort ∩ project, over letting the override bypass the cohort" (`docs/superpowers/tasks/2026-12-18-https-jiraeu-epam-com-browse-epmcdme-19241/spec.md`, Decisions and AC5). The task reverses it. The same spec records the backstop's purpose: a resolver that fails open must not bypass the limit.
- **The project is not in the model-access scope.** `ModelAccessScope` (`model_access_context.py:56`) holds user, cohort and overrides per (user, project). One scope serves a whole request, which can span several projects: a sub-assistant resolves under its own project (`service/tools/assistant_factory.py:122-128`). `LiteLLMContext.current_project` names the payer, while `routing_project` names the project the request runs for (`rest_api/models/settings.py:203-228`).
- **The platform step runs only for limited users inside `ModelAccess`** (module docstring :24-26). Unlimited users get it from `resolve_disabled_model`.
- **A router is judged by the project by its own name only**, and by the cohort by its name plus every model it calls (`_cohort_allows`, `_project_allows`).
- **A failed cohort read refuses with 503** before any project or override is consulted (`model_access_context.py:132-141`).
- **The cohort default sits after the platform default** in `_fallback_chain` (:312-320) and in the picker.

**Where the unlimited chain and `ModelAccess` differ in the same project**

| Case | Unlimited chain | `ModelAccess` when limited |
|---|---|---|
| Model outside the override, override default unusable | project default even if the override omits it, then platform default unchecked | only models the override lists, else first in catalog order |
| Override whose models all left the catalog, execution | same: project default, then platform default | nothing allowed, `NoCommonModelException` |
| Same, chat picker (`llm_service.py:1408-1410`) | falls back to the project list | project list is then filtered by the override: empty picker |
| Same, routers | none offered | none offered |
| Deny-all list, execution | `ModelNotWhitelistedException` "Project has no allowed models" | `NoCommonModelException` naming cohort and project |
| List without a default | `NoDefaultModelException` (500) | continues to the platform default, cohort defaults, first allowed |
| Last resort in a list | first entry of `allowed_models` | first in catalog order, routers included |
| Listed name not in the catalog | allowed | refused by the platform step |
| Unknown project in workflow or asset creation | `NotFoundException` (`strict=True`) | treated as unrestricted, so the cohort applies |
| `resolve_model_for_execution` | ignores the override (the node checks it separately) | includes the override, never falls back to a deprecated model |
| Agent with tools | no tool-support check | requires tool support (`assistant_agent.py:349-354`) |

### Task Statements Checked Against the Code
- "Lists are intersected today": **holds** (`model_access.py` `_allows`).
- "Users without a cohort are not held to the project list on the proxy": **holds** (`proxy_cohort_access.py:187`).
- "Skipping the cohort step would let them call any model": **holds**; the same early return skips the project step.
- "Global asset or no project: cohort applies": **holds**, except OCR, which passes the project of a global assistant.
- "Personal project: cohort applies": **holds on the proxy by name**. On web paths nothing exempts it; it holds only while its `allowed_models` is NULL. No guard against setting a list on a personal project was found in `project_service.py`.
- "The 'no model in common' error is no longer reachable": **depends on every raise site**. `_no_common_model` also covers three other messages that remain relevant where the cohort decides: cohorts sharing no model, none of the cohort's models usable, all deprecated (`core/exceptions.py:479-518`).
- "Everyone who manages a project sees the full list": **holds** (`apply_cohort_limit=false`, `llm_models.py:150`; UI `store/appInfo.ts:545`, `store/cohorts.ts:376`).
- "Image generation checks only the cohort": **holds**, both execution (`toolkit_settings_service.py:96`) and picker (`llm_service.py:1481`).
- "No migration": **holds**; every input is already stored.
- "`/v1/models` uses a different project than the chat check": **holds**. The chat check runs before attribution (`proxy_router.py:2493`). Attribution then overwrites `request_info[PROJECT]` with the charged project, or the email when the personal budget pays (:1062, :1320), and the list is narrowed afterwards (:2401). The personal-key bypass (:1360-1375) leaves PROJECT unchanged, so the two agree there.
- "Unreadable bodies are refused for cohort-limited users": **holds**. The refusal comes before the project is looked at, because the model cannot be read; neither list could be checked. Unlimited callers pass unchanged.
- "Deny-all list": **holds as a state the code handles**, but the API rejects `[]` (`project_service.py:897`). An override cannot be empty (DB check, `user_model_override.py:66`).

### Consumers of Changed Contracts
- `ModelAccess`: `core/dependecies.py`, `model_access_pickers.py`, `proxy_cohort_access.py`, `base_node.py`, `toolkit_settings_service.py` (type and `choose`), and all `cohort_model_access` callers above.
- `NoCommonModelException` is caught by name in `base_node.py:117, 187, 231` (always re-raised, even with `fail_open`) and `assistant_service.py:205`. `management.py:325` and `toolkit_service.py:1166` (SharePoint vision) catch only `ModelNotWhitelistedException`. A changed exception type for deny-all therefore changes fail-open behaviour in workflow nodes.
- `substitution_reason`: only `catalog.py` (assistant details), shown by the UI from `effective_llm_model_reason`.
- `normalize_workflow_model_ids` (`service/workflow/save_validation.py:304`) reads `get_allowed_chat_models` with the cohort applied; models outside the list keep their base name.
- **Frontend**: no cohort message text or rule is hard-coded. Chat, assistant and workflow selectors request `/v1/llm_models?project_id=...` (`store/appInfo.ts:505, 565`, `pages/workflows/NewWorkflowPage.tsx:147`). The datasource form loads its summarization models without a project (`DataSourceForm.tsx:290`), so it shows the cohort list whatever the project.

### Architecture and Layers Affected
Service (`service/llm`, `service/llm_service`, `assistant_service`, `toolkit_service`), core (`dependecies`, `router_chat_model`, `exceptions`), agents, workflow nodes, enterprise LLM proxy, API routers (`llm_models`, `assistant/catalog`).

### Integration Points
Postgres reads for cohort, override and `Application`, all synchronous; the proxy runs them through `asyncio.to_thread`. LiteLLM is downstream of the proxy. Overrides are cached per scope; `Application.get_by_id` is read per `ModelAccess` instance when the project is a name.

### Patterns and Conventions
Build `ModelAccess.for_user(user, project)` once per decision; use `cohort_model_access` as the gate; match names through `model_aliases`; import `llm_service` and `model_access` at call time to avoid cycles.

---

## 3. Documentation Findings

### Guides and Architecture Docs
No guide in `.ai-run/guides/` covers cohorts, the project list or overrides. `budget-attribution.md` covers which project pays.

### Architectural Decisions
See the 2026-12-18 spec cited above, and its review decision CR-005/006: "proxy project = budget-attributed project".

### Derived Conventions
Docstrings in `model_access.py`, `model_access_pickers.py`, `proxy_cohort_access.py`, `_resolve_build_model`, `_build_ocr_model`, `resolve_model_for_execution` and `_augment_models_list_response` describe the platform, cohort, project order.

---

## 4. Testing Landscape

### Existing Coverage
Tests that assert the old combined result (under `tests/`):
- `codemie/service/llm/test_model_access.py`: `test_order_platform_then_cohort_then_project` (162), `test_cohort_intersects_the_override_not_the_project` (172), `test_override_default_outside_cohort_skips_to_project_default` (287), `test_then_platform_default` (293), `test_then_first_allowed_in_catalog_order` (300), `test_empty_intersection_*` (312, 323), `test_cohort_default_replaces_the_first_catalog_model` (358), `test_refused_router_names_its_models_when_nothing_is_allowed` (462), `test_cohort_router_the_project_does_not_allow_is_not_blamed` (480), `test_nothing_allowed_raises_no_common` (538). `test_several_cohorts_take_the_first_default...` (379) depends on whether cohort defaults stay in the chain when a list decides.
- `codemie/core/test_dependecies.py`: 386, 415. Line 399 asserts `for_user("user-1", None)`.
- `codemie/service/test_llm_service.py`: `test_limited_user_list_is_cohort_intersect_project` (2048).
- `codemie/service/llm/test_model_availability_service.py`: 1136 (deny-all gives `NoCommonModelException`).
- `codemie/service/assistant/test_model_resolution_chain.py`: 281.
- `codemie/workflows/test_nodes_user_model_override.py`: `test_fail_open_resolver_still_raises_when_nothing_is_allowed`.
- `enterprise/litellm/test_proxy_router.py`: 4877, 5517.

`TestNoCohortUnchanged` in `test_model_access.py` pins the unlimited behaviour.

### Testing Framework and Patterns
pytest with `unittest.mock`. Fixtures patch the cohort reader, `customer_config`, the catalog and `default_llm_model`: `env` in `test_model_access.py`, `_cohort_scope` in `test_user_override_wiring.py` and `test_model_availability_service.py`, `cohort` and `projects` in `test_proxy_router.py`.

### Coverage Gaps
- No test takes a project-resolved model through to `get_llm_by_credentials`; the wiring tests mock it or use an unrestricted project.
- None for Switchyard tiers built by `build_chat_model_for` under a cohort.
- None for the router picker with a cohort and a project list, or with `projectModelOverride` off and `userModelOverride` on.
- None for `/v1/models` after attribution has changed the project.
- None for an override whose models left the catalog, for a limited user.
- None for OCR on a global assistant whose project has a list.

---

## 5. Configuration and Environment

### Environment Variables
None specific to this rule.

### Configuration Files
`config/customer/customer-config.yaml` (locally modified by the user) holds the three flags.

### Feature Flags and Deployment Concerns
`features:projectModelOverride`, `features:userModelOverride` and `features:cohortsEnabled` are independent, all `false` in the working copy.
- `cohortsEnabled` off: `cohort_limit` returns None without a read, so everyone is unlimited.
- `projectModelOverride` off: a stored list is ignored (UNRESTRICTED) and the cohort applies. The stored `default_model` is then also ignored by `ModelAccess`, but `llm_models.py:61` still uses it to mark the picker default.
- `userModelOverride` off: override rows are not read.

---

## 6. Risk Indicators

- **The backstop undoes the new rule.** `get_llm_by_credentials` re-checks against the cohort alone at every call site, so changing only `ModelAccess` would show a project model in the picker and then run a cohort model.
- **Speculative:** passing `project=` to the backstop would also affect unlimited users. `_choose_unlimited` would start applying the project list to about 30 calls that never had it (KB, naming, compaction, datasources), against "no change for users with no cohort". `get_model_details` narrows by project too.
- **Router tiers.** Even with the project known, tiers are checked by their own names. A project list holding only the router would not contain them. Both cohort and project checks in the backstop can break an allowed router.
- **Speculative:** storing one project in the request scope would be wrong for sub-assistants or datasources from another project.
- **Switching a limited user to the unlimited chain** where a list decides would lose the platform and tool-support checks, allow an unchecked platform default outside the override, and on the proxy enforce nothing.
- **`/v1/models` mismatch gets more visible.** Today a wrong project makes the list too wide or too narrow, but always within the cohort. Under the new rule the two projects can yield unrelated lists: project models missing, cohort models listed that the chat check then swaps. When the personal budget pays, the list falls back to cohort-only.
- **Default project on the proxy.** A limited user who sends no header is governed by their default project's list, if it has one.
- **Unreadable proxy bodies.** Speculative: letting them through where a project list decides would leave that list unenforced, the bypass the task forbids.
- **Flag combination** `userModelOverride` on and `projectModelOverride` off: both pickers drop the project before the cohort narrowing.
- **Global assistants**: OCR ignores `is_global`, so a project list would override the cohort there.
- **Messages**: `_refusing_step`, `_router_refusal*`, `_no_common_model` and `substitution_reason` test the cohort first. They would blame the cohort for a model the project list refused.
- **Exception type for deny-all or a dead override** affects `fail_open` in workflow nodes.
- **Cohort read failure (503)** would still block calls where a project list decides; the task does not say which is wanted.
- **Unspecified**: what a limited user gets when every model in the override has left the catalog. Execution and picker disagree for unlimited users as well.

---

## 7. Summary for Complexity Assessment

The rule itself sits in one class, `ModelAccess`, which already knows the override and the project policy. The surface is wider because the cohort limit is also read as a gate in about ten places. Most of those already hold the project. The router picker and the picker default do not, and the pickers drop the project when `projectModelOverride` is off. Layers touched: service, core, agents, workflow nodes, LLM proxy and two API routers. No migration, new dependency or frontend change was found to be needed; the datasource form's unscoped model list is an existing gap.

The main difficulty is the backstop in `get_llm_by_credentials`. None of its roughly 45 callers passes a project, so it re-applies the cohort alone after the project-aware choice, including to each tier of a Switchyard router. Making it project-aware without changing behaviour for users who have no cohort limit is the central design question. The proxy is the second sensitive area: its early return for unlimited users is also the only gate to project enforcement, and `/v1/models` is computed after budget attribution has replaced the project.

Test coverage is strong for the old rule: about 17 tests in 7 files assert the intersection and would change. It is thin where the new rule is most likely to fail: end-to-end model construction, router tiers, mixed flags, and the models list after attribution. Behaviour for a deny-all list, an override whose models are gone, and a failed cohort read differs between the two existing chains and needs an explicit decision.

---

## 8. External References

None named by the task as a source of truth. `codemie-ui` was read only to check for UI impact (see Consumers of Changed Contracts).

## Facts Added by Review

Researched for the names the spec relies on, after the analysis above was written. Read like the facts layer; where a line here contradicts one above, this one was read later.

- `_pick_model` catches only `ModelNotWhitelistedException` and `NoDefaultModelException` (`turn_sender.py:471`). For a limited user, `NoCommonModelException` (code 400) passes through instead of becoming the 422.
- `codeminions_chat/model_pick.py:45` catches every exception and reports the stored or configured name. It feeds `ConversationResponse.effective_model` (`rest_api/routers/conversation/retrieval.py:239, 346`).
- `agent_node.py:347-363` resolves the node's model with the workflow's project, `fail_open=True`. It is skipped when the node sets no model.
- `assistant_service.py:1047` (`_workflow_user_model`, `:998-1008`) resolves again with the workflow's project and `is_global`.
- `assistant_service.py:1049-1051` then calls `resolve_disabled_model` with **the assistant's own** project.
- `supervisor_workflow.py:134-144` builds `SupervisorNode` without `workflow_config` and without `user`. `resolve_user_override_model` then returns None (`base_node.py:177`) and `resolve_execution_model` returns the requested model (`:221`), so neither the project nor the cohort step runs there.
- Running an autonomous workflow is refused with 403 (`workflow_executions.py:291`; the same mode check is at `:500` and `automatic_resume.py:58`). The node is marked `@deprecated` (`nodes/supervisor_node.py:53`).
- `resolve_requested_model` is strict on purpose: it refuses where chat would substitute, and its override pre-check exists because the resolver could fall to a project default equal to the refused model (comment at `assistant_service.py:196`).
- `_apply_cohort` lets `NoCommonModelException` escape `fail_open`, while `ModelNotWhitelistedException` and `NotFoundException` honour it (`base_node.py:102-126`).
- Spec: "workflow workers open a new [scope] for the same user (`workflow.py:1224`)": **holds**.
- Spec: "asset saving, OCR and `resolve_requested_model` run the no-cohort checks before the cohort one": **holds** for `resolve_requested_model` (`:197`) and asset saving (`model_availability_service.py:415`). OCR was not re-read here.
- Spec's list of tests that encode the old rule: **one more was found**, `service/llm/test_model_access.py:194` (see section 4).
