# Spec: a project's models take priority over the cohort limit (EPMCDME-19241 follow-up)

## Intent

Cohorts (487c1da075) limit a member to models that the platform, the cohort and the project all allow. A project that deliberately offers a model therefore cannot give it to a cohort member. After this change the project's decision wins inside that project, and the cohort is the limit everywhere else.

This supersedes the "platform, then cohort, then project" decision of EPMCDME-19239 (AC22, D1) and EPMCDME-19241 (AC5, D1). The user updates those tickets.

**Terms.** A *limited user* has a cohort limit. The *project list* is the project's allowed models. The *override* is a user's personal model list in one project. The *deciding source* is the one that applies under the rule below.

## Rule

For a limited user in a project they have access to, the first source that exists decides alone:

1. their override in that project;
2. the project list;
3. their cohort limit (several cohorts still intersect).

- Models disabled on the platform, or no longer in the catalog, stay blocked under every source.
- With no list and no override, for a global asset or with no project, the cohort decides exactly as now. A personal project normally has no list, so the cohort decides there too.
- **No list, empty list, dead list.** An empty project list is not the same as no list. It decides and blocks every model, as on main; the API refuses to save one. A list whose models are all disabled or gone also blocks every model.
- **Which project.** In chat, the assistant's own (a sub-assistant uses its own). In a workflow, the workflow's, for everything it runs (a sub-workflow uses its own). On the proxy, the one the chat check uses today.
- **Access.** If the user has no access to the project, the cohort decides, as today. The request is not refused, and who pays and which credentials are used do not change. Access is the platform's existing rule, `User.has_access_to_application`: members, project admins, and platform admins and maintainers for every project. So a limited admin or maintainer can use any project's models on the web by naming it. On the proxy their header still counts only for projects they belong to, as today.
- **Routers.** When an override or project list decides, a router needs only its own name on that list. The cohort is not asked about it or the models it calls. The platform check covers every model a router calls, its classifier included, whichever source decides. An auto-router that does not declare its models is accepted by its own name when a list or override decides. When the cohort decides, today's router rule stays.
- **Default model.** When an override or project list decides: override default, project default, platform default, then the first allowed model in catalog order, each only if the deciding source allows it. Cohort defaults are not used. When the cohort decides, today's order stays, except that the default of a project the user can't access is not tried — user.

| Flags on | Order for a limited user |
|---|---|
| `projectModelOverride` and `userModelOverride` | override, project list, cohort |
| `projectModelOverride` only | project list, cohort |
| `userModelOverride` only | override, cohort (stored project list and default ignored) |
| neither | cohort |

With `cohortsEnabled` off nobody is limited and nothing changes.

## Acceptance criteria

Unless stated otherwise, the user is limited, has access to the project, and both override flags are on. Numbers are stable, so they are not in order.

**Choosing and running**
- AC1: The project list has model A and the cohort does not. The user can select A in that project, and chat, assistants and workflows there run on A.
- AC2: The cohort has model B and the project list does not. B is not offered in that project, and a run configured with B uses an allowed fallback.
- AC3: With an override, only the override's models are offered and run, whatever the project list and cohort say.
- AC4: With no list and no override, for a global asset or with no project, results are the same as before this change.
- AC5: Every model and router a selector offers is one a run keeps, for every row of the flag table. The marked default is the first model in the rule's default order that is offered and not deprecated. Models hidden from the web are not offered, and an assistant with tools still needs a model that supports them.
- AC6: A Switchyard or LiteLLM auto-router on the deciding list is offered and runs, and each Switchyard tier runs as itself, even if the cohort forbids the router or its models.
- AC7: A model disabled on the platform is never offered or run, even when it is on the list or override. The same goes for a router that declares a disabled model as a tier or classifier.
- AC8: An empty project list, or one whose models are all disabled or gone, blocks every model. The run fails with a message naming the project and which of the two it is, also in workflow nodes that otherwise continue after a resolution error.
- AC9: A workflow in project P follows P's deciding source for its assistants, their built-in sub-agents and custom sub-assistants, OCR, SharePoint vision and the file-reading model, even when an assistant belongs to another project or is global.
- AC10: Creating an assistant accepts and refuses models by the same rule. Updating an assistant and saving a workflow stay as they are; the run applies the rule.
- AC11: OCR of an image follows the same rule. For a global assistant the cohort decides.
- AC24: The CodeMinions chat accepts or refuses a picked model by the same rule and never substitutes it. A refusal is 422 `model_not_allowed`, whichever source caused it.
- AC27: A request that names a project the user has no access to is held to the cohort, in selectors and in runs. It is not refused, and its payer and credentials are the same as before. An override or list of that project has no effect.
- AC28: A tool or sub-agent given the agent's own model runs on that model. Setting up File System or Git tools does not end a run whose main model the project allows.

**Final check**
- AC12: A model or router tier chosen under a project's deciding source is not swapped by the final check, including in worker threads, workflow workers and scheduled runs.
- AC13: A model call made without a project is still held to the cohort, even in the same request as a project-allowed run.
- AC14: Passing a project to the final check never admits a model that project's deciding source does not allow.

**Proxy**
- AC15: A model allowed by the project list or override is forwarded unchanged, even if the cohort forbids it.
- AC16: A model the deciding source does not allow is switched, or refused with 403 where the proxy cannot rewrite it, even if the cohort allows it.
- AC17: Compressed or unreadable bodies are still refused, whichever source decides. Fallback models in the body are still removed.
- AC18: `/v1/models` lists the models for the same project the chat check would use, including when another project or the personal budget pays.

**Budgets and spend reports**
- AC25: On the proxy, the same request with the same model is charged to the same budget and project as before. `request_info[PROJECT]`, `SPEND_ATTRIBUTION_PROJECT`, `SPEND_SCOPE`, the budget fallback fields and the attribution headers sent to LiteLLM keep the values they have today. This includes model listing.
- AC26: On the web, the same run with the same model is charged to the same budget and project as before, including a workflow whose assistant belongs to another project.

**Web UI**
- AC29: The model selector of a project chat offers every router the project response contains, even one missing from the list loaded without a project. A stored pick of such a router is kept.
- AC30: The assistant form and the workflow's assistant form take temperature and effort limits from the project's list. For a global asset they use the list without a project.

**Everyone else and failures**
- AC19: A user with no cohort limit sees no change in selectors, runs, messages or the proxy, which still does not apply project lists to them.
- AC20: When the cohort cannot be read and an override or project list exists, web selectors and runs in that project use it, and the proxy forwards a model that source allows. The call is refused with 503 where the cohort would decide, or when the project access, override or project list cannot be read either: a source that cannot be read is never treated as absent. `/v1/models` answers 503. Image tools built with the agent are left out instead of ending the run.
- AC21: An override whose models have all left the catalog is ignored in selectors, runs, saving, OCR, CodeMinions and the proxy. The project list decides, or the cohort when there is none.

**Messages**
- AC22: A refusal or substitution names its cause: platform, personal model list, project, cohort, or missing tool support. The cohort is never blamed when a list or override decided.
- AC23: "Your cohort's models and the models of project 'X' have no model in common", and its override variant, no longer appear. The messages for cohorts that share no model, or whose models are unusable or deprecated, stay.

## Design

### One gate, one rule

`ModelAccess` stays the one place that decides. Two things go in front of it or into it, so that no site handles them on its own.

- **The gate.** "Is this user limited?" has three answers: limited, not limited, unknown (the cohort could not be read). One gate reads it and is called first at every site. "Not limited" goes to today's code unchanged. "Limited" and "unknown" go to `ModelAccess` only. It raises 503 when the answer is unknown and the cohort would decide, and it remembers a failed read for its own lifetime, so filtering a list does not repeat it. This replaces the separate cohort reads in the selectors, the workflow nodes, the proxy, hedged chat and `cohort_model_access`.
- **Project access.** `ModelAccess` checks access before it looks at the override or the list. Routes need no check of their own, and a new route is covered from the start. The model-access scope keeps the acting user, not only the id; where a job knows only the id, the existing `load_user_by_id` supplies it.

What follows for the callers:

- **Older checks.** Workflow nodes, assistant creation, OCR and `resolve_requested_model` run the no-cohort checks first (`base_node.py:181`, `model_availability_service.py:415`, `toolkit_service.py:1195`, `assistant_service.py:197`). Behind the gate a limited user skips them, so a dead override no longer decides.
- **Selectors.** For a limited user, filter the models and routers visible to them by the rule with the real project. Today the router filter gets no project, and both filters drop it when `projectModelOverride` is off (`llm_service.py:411, 1402`). The default marker in `llm_models.py:57-94` is a separate chain; it uses `ModelAccess`'s default order instead, and its cohort-default step goes.
- **Nothing allowed.** One exception type means "the deciding source allows no model" and carries that source. It replaces `NoCommonModelException`, and every place that handles a model refusal must know it: `base_node.py` (three places), `assistant_service.py:205`, `turn_sender.py:471`, `toolkit_service.py:1166`.
- **CodeMinions chat.** A refused default is a 400 today, because `turn_sender.py:471` misses one type; it becomes the 422 of AC24. The 503 passes through unchanged.
- **Routers.** The disabled-model check of a router's tiers and classifier sits inside the cohort step today (`model_access.py:165-182`). It moves to the platform step.

### Routes that take a project from the request

| Route | Check today | Effect without the access rule |
|---|---|---|
| `POST /inference/virtual` (`ide.py:150`) | none | the run uses the named project's list |
| `POST /v1/tools/{tool_name}/invoke` (`tool_execution_service.py:262-266`) | none | tools with a model of their own, such as OCR and Git, use it |
| `GET /v1/llm_models`, `GET /v1/default_models/{category_id}` (`llm_models.py:116-139`) | only with `userModelOverride` on, then 403 | the selector shows the named project's list |

Creating or updating assistants, and creating, updating or validating workflows, already check access. `POST /assistants/refine` and data source indexing also take a project, but their model calls stay on the cohort.

### The final check

`get_llm_by_credentials` re-checks every model against the cohort alone, because no caller tells it the project (`dependecies.py:343-357`). It would undo AC1 and AC6.

| Approach | For | Against |
|---|---|---|
| **A. Fill in the existing `project` argument** | No new concept | Applies project lists to users with no limit; router tiers still fail |
| **B. Remember approved models in the request scope** | Few edits | Approvals leak to unrelated calls and are lost when a worker opens a new scope |
| **C. Callers say which project the model was resolved for, and which router a tier belongs to; the check decides again** | Nothing is trusted or stored; a forgotten caller falls back to the stricter cohort | More callers to change; a missed one shows up as an unexpected swap |

**Recommended: C**, for limited users only. A tier passes when its router passes and the router really calls that model, compared by all of the model's names, since a tier arrives under its deployment name. Otherwise it is checked as an ordinary model. The unused `project` argument of `get_llm_by_credentials` is removed, or documented as not being this value.

**How the project travels.** One model-check value goes through the whole build, in `SubagentBuildContext` and `collect_agent_tools`. It has three states: not set (the assistant's own project, as in chat), a project (the workflow's), or cohort only (a global asset). It is never written onto the assistant or into the LLM context.

**Who passes it.** A call given the agent's own resolved model passes the project. A call that picks its own model stays on the cohort.

- *Passes the project:* the main model of both agent classes and Switchyard candidates; the state processor, result finalizer and summarizer nodes; built-in sub-agents and custom sub-assistants; File System and Git tools; knowledge base and code tools given the agent's model; the file-reading model when it is the agent's own; history compaction when it reuses the chat's model. OCR and SharePoint vision also pass it, because they check the model against the project themselves.
- *Cohort only:* chat naming, history compaction on its own model, conversation analysis, data source indexing, the generators, the platform-picked image-reading model, and direct tool calls that use the model named in the request.

The supervisor node is left as it is: it is built without a workflow or user, and running its workflows is refused.

**Threads, processes and jobs.** The value travels with the agent or node. Agent threads re-enter the captured scope, and workflow workers open a new one for the same user (`workflow.py:1224`). Either way the check reads the sources again, so no approval is carried over. File-processing worker processes make only cohort-only calls.

### Proxy

Being limited stays the condition for any enforcement; only the deciding source changes. Skipping the step when a project has a list would let any model through.

An unreadable body hides the model from every list, so it stays refused. When the cohort could not be read, the caller may not be limited at all. The proxy then answers 503 for an unreadable body and for a model the list does not allow, instead of refusing or switching.

**`/v1/models`.** Attribution replaces the project before the list is narrowed (`proxy_router.py:2401`, against the chat check at `:2545`), so the list can belong to another project. The project is worked out once with `proxy_access_project`, before attribution, and handed to the listing step as its own value.

### Budgets must not change

The model-check project only reads what is already known. It never decides who pays.

- **Proxy.** It is never written back to `request_info[PROJECT]`. Attribution still runs for `/v1/models`, although listing is not billed, and rewrites that field for metrics (`proxy_router.py:1062, 1320`).
- **Web.** The payer comes from the LLM context that `set_llm_context` builds from the billed asset, and model construction walks it again (`llm_factory.py:688-699, 904`). The model-check value reaches neither.
- **Spend reports.** The BigQuery jobs in `codemie-chargeback` read `project_spend_tracking` and, in v3, `litellm_spend_logs`, whose project comes from the attribution headers. The tables, their writers and the headers do not change.

A limited user can now run a more expensive model where a project allows it, so spend may rise. It is charged by the normal rules, the premium budget included.

### Web UI (`codemie-ui`)

A separate MR. The backend does not depend on it, but both should be released together: until then a listed router outside the cohort cannot be picked in web chat.

- **Chat.** `store/chats.ts:1552` keeps only the routers that are also in the list loaded without a project. It takes them from the project response instead, with their tiers.
- **Model parameters.** `useModelParamsFields.ts:44` reads the list without a project. It takes the project's list instead. The assistant form and the workflow's assistant form share this hook, so both are fixed.
- **Same cause, smaller:** the premium-model tip and the model name on the assistant page also look only in the list without a project (`usePremiumModelTip.ts:52`, `appInfo.ts:632`). The New Workflow page puts back only the models when it closes, so the project's routers stay in the shared list (`NewWorkflowPage.tsx:159`).

The model selectors in the assistant form and the workflow nodes already use the project's list. The data source form does not, which matches indexing being cohort-only.

## Non-goals

- Checking project lists or overrides against a cohort when they are saved, or hiding models from people who manage a project.
- Preventing a limited user from creating a project, adding any model and using it there. Knowingly accepted.
- Special handling of a personal project that has its own model list.
- Image generation models: still checked against the cohort only.
- Applying project lists on the proxy to users with no cohort limit, or changing any of their behaviour.
- Refusing requests that name a project the user has no access to.
- Changing which project or budget pays, or anything in the spend tables and jobs.
- Database migration and embedding models.

## Decisions

- Override, then project list, then cohort, the first that exists deciding alone, over intersecting them — user
- The cohort applies as now with no list or override, for global assets and with no project, over any new default — user
- A personal project with its own model list gets no special handling, over a rule of its own — user
- A listed router works even if the cohort forbids it or its models, over checking its models against the cohort — user
- One rule for selectors, chat, assistants, workflows and the proxy, over a web-only change — user
- The proxy keeps enforcing the list or override for limited users, over skipping the check — user
- Users with no cohort limit keep today's behaviour, over aligning them — user
- Saving lists and overrides is not checked against cohorts, and the self-made project route is accepted, over mitigating it — user
- Image generation stays cohort-only, over adding a project — user
- An override whose models have all left the catalog is ignored, over refusing every call — user. Users without a limit get this in selectors; their runs go straight to the project default, and that stays
- A failed cohort read does not block a call that a list or override decides, over always refusing — user
- An empty project list blocks all models, over treating it as no list — user
- Defaults come from the override or project when they decide, over keeping cohort defaults in that chain — user
- The `/v1/models` project mismatch is fixed here, over leaving it as a known limit — user
- The workflow's project decides for its assistants, over each assistant's own project — user
- The project used for model checks never affects billing or spend reports, over sharing one project value — user
- Higher spend from limited users running costlier project models is accepted, over limiting it — user
- A project named in a request decides only when the user has access to it, over letting any named project decide — user, answers AR-3
- A small `codemie-ui` change is included, over a backend-only change — user, answers AR-2
- The access rule sits in `ModelAccess` and so also covers saved assets, over checking only request-named projects — proposed, to confirm. Someone given a single assistant or workflow of a project they cannot access is held to their cohort
- Approach C for the final check, over A or B — proposed, to confirm
- Calls given the agent's own model pass the project and calls that pick their own model stay on the cohort, over keeping all helper calls on the cohort — proposed, to confirm
- One gate with three answers, over handling a failed read at each site — proposed, to confirm
- Platform-disabled models count as gone in a dead override, over only removed ones — proposed, to confirm. While the only model of a narrow override is disabled, that user gets the whole project list
- A project list whose models are all gone blocks everything, over falling back to the cohort — proposed, to confirm
- On the proxy, a failed cohort read plus a model off the list gives 503, over switching it — proposed, to confirm
- Every CodeMinions model refusal is 422, over leaving one case as 400 — proposed, to confirm
- The three smaller UI fixes go into the same MR, over leaving them — proposed, to confirm

## Risks

- A missed caller silently runs a cohort model. The call-site test below is the guard.
- Cohort-only calls still need the cohort. If it cannot be read, a run that depends on one can fail even though its main model was allowed.
- A limited proxy user who names no project is governed by their default project's list, which may surprise them.
- For limited users, access now depends on who manages a project. This follows from the accepted decision.
- Only the model pick of the CodeMinions chat was checked. If its sandbox names another project on the proxy, the proxy can switch the accepted model.

## Test approach

- **Rule:** order, flags, defaults, routers (disabled tier or classifier, undeclared models), dead override, empty list, list whose models are all gone, project access for a member, a non-member and an admin, and messages.
- **Failed reads:** each site behind the gate; one read per decision while filtering a list; an unreadable override, list or project access.
- **Call sites:** one test lists every `get_llm_by_credentials` call and requires each to be marked "passes the project" or "cohort only", so a new one cannot be missed.
- **Final check:** a resolved model taken through to it for each kind of caller and in a fresh worker scope. Tiers use a router whose base and deployment names differ.
- **Workflows:** a project that differs from its assistant's, for the main agent, a built-in sub-agent, a custom sub-assistant and OCR.
- **Routes:** each route in the table, naming a project without access.
- **Proxy:** chat, overrides, unreadable bodies, failed reads, and `/v1/models` when another project or the personal budget pays.
- **Billing:** the same call with the same model gives the same payer, project and attribution headers as before, on proxy and web. Existing budget and attribution tests pass without edits.
- **UI:** a project router missing from the list without a project is offered and kept; parameters follow the project's list in both forms.

Run only the related tests.

These tests encode the old rule and change (under `tests/codemie/` unless noted):
- `service/llm/test_model_access.py`: lines 162, 172, 194, 287, 293, 300, 312, 323, 358, 379, 462, 480, 538
- `core/test_dependecies.py`: 386, 415, and the assertion at 399
- `service/test_llm_service.py`: 2048
- `service/llm/test_model_availability_service.py`: 1136
- `service/assistant/test_model_resolution_chain.py`: 281
- `workflows/test_nodes_user_model_override.py`: `test_fail_open_resolver_still_raises_when_nothing_is_allowed`
- `tests/enterprise/litellm/test_proxy_router.py`: 4877, 5517

Tests that import `NoCommonModelException` follow its replacement. `TestNoCohortUnchanged` must pass without edits; it guards AC19.
