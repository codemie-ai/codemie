# Spec: Cohort Model Enforcement (EPMCDME-19241)

## Intent
Platform admins assign allowed-models lists to cohorts (EPMCDME-19240). This task makes those lists bind: whenever a cohort member's model is used, on their behalf, and in every model picker they see, so that e.g. the first 1,000 users really are limited to Haiku and Sonnet.

Builds on EPMCDME-19240, which is in this branch's history and merges first: `cohorts_for_user` (`service/cohort/cohort_service.py:572`) already merges a user's Ready custom memberships with live predefined cohorts from `UserEnrichment`; `effective_status` (:76) maps stale Creating to Failed; no assignment row = `models is None`.

## Rule
For a user, the **cohort list** is the intersection of the `models` of every cohort they belong to that is Ready (custom) or predefined, ignoring cohorts with no list. No limited cohort → no cohort list → the cohort step is skipped.

Allowed models are decided in order **platform → cohort → project**:
1. Platform: the existing controls only — platform-disabled models (`llm_service.is_disabled_for_execution`) and, for external users with LiteLLM, `get_user_allowed_models`. On execution paths the platform step is the disabled-model check; the LiteLLM external-user list stays enforced by the proxy, as today.
2. Cohort: the cohort list, matched through `model_aliases` (base name ↔ deployment name). A switchyard router passes when both of its models pass (the rule the router picker already uses, `llm_service.py:421-422`).
3. Project: the user's personal override list when one exists, else the project list (`ProjectModelPolicy`), each under its existing flag and existing None/[] semantics.

A model is allowed only if it passes every step that applies.

## Model access, in one place
One **model-access object**, built once per (user identity, project) inside the request or job scope, holds the platform-disabled filter, the cohort set and the override-or-project set. It offers:
- `allows` — does a model pass every step;
- `choose` — the one swap chain: override default (when an override exists) → project default → platform default → first allowed in catalog order, each taken only if allowed;
- `check` — refuse with the allowed-models message;
- `filter` — pickers and router options.

Every site that today composes override-else-project calls it (`core/dependecies.py:359-364`, `agents/assistant_agent.py:341-348`, `rest_api/routers/assistant/catalog.py:225-232`, `service/assistant_service.py:159-166/683-690/995`, `service/tools/toolkit_service.py:1115-1117`, `model_availability_service.py:424-447`, `llm_service.py:428-431/1389-1391`, `workflows/nodes/base_node.py:151/192`). `get_llm_by_credentials` applies its cohort step with or without `project`, so it is the backstop: a resolver that fails open (`base_node.py:157-167, 198-208`) cannot bypass the limit. `ProjectModelPolicy` stays as the project step inside it.

## Who the step acts for
- A **model-access context** holds `user_id` and email and the per-scope cohort and override entries in one scope. It is set together with identity at the request middleware and at each job entry: datasource processing setup, workflow execution start, scheduled assistant and workflow trigger actors (which run as the owner), assistant and workflow generators, and hedged worker threads (carried with `copy_logging_context`).
- The email comes server-side from the users record by `user_id`; predefined cohorts come from `UserEnrichment` by `user_id`. A login name that differs from the email, or a missing Enrichment row, does not hide custom membership.
- The enforcement read is synchronous on the sync engine and shares one pure membership function (Ready/timeout rule, attribute derivation) with `cohorts_for_user` instead of calling or copying it.
- `None`, `''` and `'-'` all mean no identity. A call with no identity skips the cohort step; every such skip is logged with its call site and counted.
- A failed cohort read skips the cohort step for that call, is logged and counted, and is never cached as "no cohort".
- Cohort lists are read at most once per request or job, with no cache across requests, so a deleted cohort or an Enrichment change applies from the next request; a running job keeps the list it read until it ends.

## Behaviour
- **Not allowed, but an allowed model exists** (any path: the member's chat pick, assistant/workflow configuration, workflow nodes, conversation summaries, datasource indexing summaries, workflow generators, any other call on the user's behalf): switch silently to `choose`'s model, logged and counted like today's fallbacks. This replaces the story's AC1 refusal (see AC1).
- **Nothing allowed** (cohort list ∩ project/override list ∩ platform is empty): refuse on every path, background included, with a message saying the cohort list and the project or override list have no model in common, and naming both lists.
- **Capability-bound calls**: the OCR image model keeps its refusal (`toolkit_service.py:1103-1124`); any call that needs a capability refuses, naming the allowed models, rather than swaps when no allowed model has it.
- **Saving an assistant** with a model the user may not use is refused, as `validate_model_for_asset_creation` does today, now including the cohort step.
- **LLM proxy and integration gateway** (CLI tools such as Claude Code or Codex connected through LiteLLM): the platform → cohort → project steps run on the final model, after the router decision (`proxy_router.py:2472`) and before forwarding, and on the integration-gateway LLM routes (`integration_gateway_llm.py:159-206`); a disallowed model is switched to `choose`'s model, and refused when nothing is allowed. The proxied `/v1/models` list (`proxy_router.py:306`) is filtered the same way.
- **Pickers** (`get_allowed_chat_models`, `get_allowed_router_options`, the `llm_models` router, the LiteLLM external-user list): show only allowed models.

## Switch
New customer flag `features:cohortModelAccess`, **off by default**, in `config/customer/customer-config.yaml` next to `projectModelOverride` / `userModelOverride` (:278-288) and independent of both. Off → the cohort step is skipped and nothing is read. While it is off, the cohort admin API responses (19240's cohorts router) say that cohort model enforcement is disabled on this deployment.

## Acceptance criteria
- AC1: A user in one limited cohort who picks a model outside the list is switched to an allowed model; they are refused, with a message naming the allowed models, only when no model is allowed. (Changed from the story's AC1, which refused every such pick.)
- AC2: That user's model pickers offer only the cohort's models (narrowed further by the platform and project steps); a switchyard router is offered when both its models are allowed.
- AC3: A user in several limited cohorts, predefined or custom, may use only models in every one of those lists.
- AC10: A limited predefined cohort applies to whoever holds that Enrichment value now; after a sync changes the value, the old list stops applying and any new one starts, with no admin action.
- AC4: A cohort with no models places no limit, including in the intersection.
- AC5: A model must pass platform, then cohort, then project (personal override or project list) to be used.
- AC6: A user in no limited cohort, or any user while the flag is off, sees behaviour unchanged from today.
- AC7: A deleted custom cohort stops limiting its former members from their next request; clearing a predefined cohort's list lifts its limit.
- AC8: A deployment with no Enrichment data behaves as today and raises no error.
- AC9a: A Creating or Failed cohort limits no one.
- AC9: (a) With the flag on and no cohort list assigned anywhere, a model request makes no cohort query beyond one existence check. (b) For a user in no limited cohort, the cohort step adds at most one read per request or job, using indexed lookups by `user_id`, and no blocking bridge on the event loop.
- AC11: A model coming from configuration or a system task that the cohort does not allow is switched to an allowed model, not refused.
- AC12: Background calls made on a user's behalf (datasource indexing summaries, workflow generators, workflow nodes, including scheduled assistant and workflow runs, which run as their owner) follow AC11; when no model is allowed at all, they fail with the no-common-model message, even where a resolver fails open.
- AC13: With `features:cohortModelAccess` off, no cohort is read and no cohort limit applies, and the cohort admin API responses say enforcement is disabled.
- AC14: A limited member calling a non-allowed model through the LLM proxy or the integration gateway is served by an allowed model, or refused when none is allowed; their `/v1/models` lists only allowed models.
- AC15: A custom-cohort member whose login differs from their email, or who has no Enrichment row, is limited by that cohort.

## Non-goals
- Storing cohorts, membership, assignments or the admin API; the admin page. (19240) The only admin API change is the enforcement-disabled indication.
- Budgets.
- A new platform-wide allowed-models list or admin setting.
- Changing how project lists and personal overrides behave among themselves (the override still replaces the project list).
- Limiting embedding models.
- Any cache of cohort lists kept across requests.
- CodeMinions sandboxes.

## Decisions
- Build on EPMCDME-19240 and merge after it, over waiting for it or building on a stand-in — user
- Cohort list still applies to users with a personal override (cohort ∩ override, else cohort ∩ project) over letting the override bypass the cohort — user
- Platform step = existing platform-disabled models + LiteLLM external-user list, over a new platform allowed-list — user
- New per-deployment flag `features:cohortModelAccess`, off by default and independent of the other two, over no flag or reusing `projectModelOverride` — user
- Cover every call made on the user's behalf, background jobs included, over interactive calls only — user
- Switch a disallowed model to an allowed one on every path, the member's own pick included, over refusing the member's pick — user, answers AR-4
- Tell admins through the cohort admin API responses that enforcement is disabled while the flag is off, over a silent no-op — user, answers AR-9
- Enforce on the LLM proxy and integration-gateway routes and filter their model lists, over leaving CLI tools out — user, answers AR-3
- Leave CodeMinions sandboxes out of scope, over covering them — user, answers AR-3
- When nothing is allowed, refuse on every path over leaving the model unchecked on background paths
- Calls with no user identity skip the cohort step, over refusing them
- Choosing a model when creating or saving an assistant counts as the member choosing it (refuse), over treating it as configuration
- Embedding models are not limited, over applying cohort lists to them
- Per-request read with no cache across requests, over a time-based cache (it would break AC7/AC10)
- One model-access object called by every composition site, with `get_llm_by_credentials` as the backstop, over adding the cohort step at each site
- One swap chain, override default → project default → platform default → first allowed, over a separate cohort chain
- A model-access context set at the request middleware and each job entry, over reading identity from the logging variable
- Custom membership by email from the users record and predefined cohorts by `user_id`, over mapping through `UserEnrichment` email
- A synchronous reader sharing a pure membership function with `cohorts_for_user`, over bridging to the async reader
- A failed cohort read skips the step, logged and counted, over refusing the call
- A switchyard router passes the cohort step when both its models pass, over hiding routers from limited members
- Calls needing a capability no allowed model has are refused, over swapping to an incapable model
- On the proxy, a disallowed model is switched like elsewhere, over refusing it

## Left to the builder
- Move `_catalog_entry` / `model_aliases` to a catalog-helpers module that both `cohort_service` and `model_availability_service` import, so the cohort → model-policy import cycle (`cohort_service.py:42`) does not close; keep the enforcement-side reader free of `service/llm` imports.
- A test per background path (datasource summaries, workflow nodes and parallel branches, generators, scheduled assistant and workflow runs, docs generation, KB tools) asserting a real `user_id` reaches `get_llm_by_credentials`.
- Carry the model-access scope into hedged worker threads with `copy_logging_context` (`logger.py:207-225`) so a hedged chat makes one cohort read.
- The cheap existence check behind AC9(a), and indexes needed for the `user_id` lookups.
