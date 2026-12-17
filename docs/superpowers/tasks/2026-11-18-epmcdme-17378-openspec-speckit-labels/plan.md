# OpenSpec and Spec Kit Delivery-Framework Labels Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Label current and legacy OpenSpec and Spec Kit skill names in CLI Analytics by widening the two customer-config rules the sessions UI already classifies with on read.

**Architecture:** `classify_delivery_framework` compiles `features:cliAnalytics.deliveryFramework.rules` from `config/customer/customer-config.yaml` and returns the first `re.match`. Sessions list (`cli_analytics_handler.py:1485`), the Framework filter (`:1520`, stored column unread), and Session Detail (`:1741`) already call it on `CLASSIFIER_NAMES_SQL` names. Change only the OpenSpec and Spec Kit regexes in place. Leave labels, order, the classifier, and the readers alone. `CustomerConfig` loads the YAML once at import, so a new pytest process is what picks up the edit.

**Tech Stack:** Python `re`, customer-config YAML, pytest against the shipped YAML (no config mock).

Leave the work uncommitted. Do not commit after this task. The user will ask for one commit when everything is done.

## Acceptance criteria

- `openspec-explore` and `opsx:explore` classify as OpenSpec; `openspecx` stays Pure chat.
- `speckit-specify`, `speckit.specify`, `speckit-checklist`, and `speckit-plan` classify as Spec Kit; `speckits` stays Pure chat.
- A session whose only classifier name is `openspec-propose` is listed for Framework filter OpenSpec and Session Detail shows OpenSpec. The same for `speckit-plan` and Spec Kit.
- CodeMie AI Factory, STLC Factory (QA factory), and BMAD rules and labels are unchanged.
- No backfill and no write to `session_dims.delivery_framework` in this change. List, filter, and detail show the new label because they classify on read.

## Global Constraints

- Production edit is the two `regex` values at `config/customer/customer-config.yaml:135-138`. OpenSpec becomes `^(opsx:|openspec-)`. Spec Kit becomes `^speckit[-.]` — **not** `^speckit[.-]`: a trailing `-` before `]` is literal in Python `re` but Lucene's regexp query (what `framework_regex()` hands to Elasticsearch, see Addendum below) does not parse it the same way, so `-` must lead the class, not trail it. Keep the labels `OpenSpec` and `Spec Kit`. Do not add `$`; `framework_regex()` (`src/codemie/service/usage_attribution/handler.py:155-170`) drops a rule body that contains `$`, and the STLC rule is the in-repo open prefix that Lucene still keeps.
- Do not change `src/codemie/service/analytics/delivery_framework.py`, `CLASSIFIER_NAMES_SQL`, the handler, or the readers.
- Do not add a migration, a refresher backfill, or an update of stored `session_dims.delivery_framework`. A5 counts that column and stays on the stored label until the existing refresher recomputes. That is outside this change.
- Do not edit `DEFAULT_FRAMEWORK_SKILL_REGEX`. It is used only when the YAML rules are missing or skipped.
- Do not edit `scripts/cli_analytics_bench/volume_data.py` or `.ai-run/guides/integration/cli-analytics-storage.md`.
- Merging this branch into main updates `config/customer/customer-config.yaml` in this repository only. Preview and production mount ConfigMap `codemie-customer-config` over `/app/config/customer`. `deploy-templates/values.yaml:1193-1209` only names that mount; the ConfigMap body is not in this repo. A second branch of this repository is not the production deploy path. After the merge, the same regex lines must be applied to ConfigMap `codemie-customer-config` in preview and production, then those processes restarted (`CustomerConfig` loads at import). Do not add an implementation task for another branch or for the ConfigMap.
- `features:cliAnalytics.enabled` stays `false` in the shipped file. Existing classifier tests already run against that file.

---

### Task 1: Widen the OpenSpec and Spec Kit rules

**Files:**
- Modify: `config/customer/customer-config.yaml:135-138`
- Test: `tests/codemie/service/analytics/test_delivery_framework.py` (after `test_speckit`, around line 40)
- Test: `tests/codemie/service/analytics/handlers/test_cli_analytics_handler.py` (next to the framework-filter tests that use `framework_page_reader`, around line 396)

**Interfaces:**
- Consumes: `classify_delivery_framework(skill_names) -> str` from `codemie.service.analytics.delivery_framework`; `framework_page_reader`, `make_handler`, `make_detail_handler`, `make_filter`, `BASE_COST_ROW`, and `DETAIL_SCOPE` already in the handler test module.
- Produces: the same function and the same label strings. No new symbol.

**Test-first: yes —** `classify_delivery_framework(["openspec-explore"])` and `["speckit-specify"]` return Pure chat on the current `^opsx:` and `^speckit\.` rules, and a Framework-filter page for OpenSpec is empty when the only skill-dispatch name is `openspec-propose`.

- [ ] **Step 1: Write the failing tests**

In `test_delivery_framework.py`, add three parametrized tests that call the real `classify_delivery_framework` (no `customer_config` patch, same style as `test_openspec`):

- `test_current_and_legacy_openspec_names`: `openspec-explore` and `opsx:explore` → `OpenSpec`
- `test_hyphen_and_dot_speckit_names`: `speckit-specify`, `speckit.specify`, `speckit-checklist`, and `speckit-plan` → `Spec Kit`
- `test_openspecx_and_speckits_stay_pure_chat`: `openspecx` and `speckits` → `Pure chat`

Leave `test_openspec`, `test_speckit`, and `test_bmad_wins_over_openspec` as they are.

In `test_cli_analytics_handler.py`, add `test_a_skill_dispatch_only_session_is_listed_and_detailed_under_its_framework`, parametrized over `(openspec-propose, OpenSpec)` and `(speckit-plan, Spec Kit)`. Use `framework_page_reader` so the handler's real matcher runs: window `[(sid, [skill_name]), ("other", ["openspecx"])]`, `get_sessions(..., framework=framework)`, assert the page trace ids are exactly `[sid]` and that row's `delivery_framework` is the label. Stub `get_skill_names_by_session` to `[{"session_id": sid, "skill_names": [skill_name]}]` so the list column classifies that one name. Then `make_detail_handler` for the same id, the same skill-name stub, `get_session_detail(sid, scope=DETAIL_SCOPE)`, assert `delivery_framework`. Do not mock `classify_delivery_framework`. Do not add a live Postgres test; kind-2 names are already what `get_skill_names_by_session` returns.

- [ ] **Step 2: Run the tests and confirm they fail**

Run: `poetry run pytest tests/codemie/service/analytics/test_delivery_framework.py tests/codemie/service/analytics/handlers/test_cli_analytics_handler.py -k "current_and_legacy_openspec or hyphen_and_dot_speckit or openspecx_and_speckits or skill_dispatch_only" -v`

Expected: FAIL (pytest non-zero). `openspec-explore`, `speckit-specify`, `speckit-checklist`, `speckit-plan`, and both filter/detail cases (`openspec-propose`, `speckit-plan`) get `Pure chat`. `opsx:explore` and `speckit.specify` already match the old rules, and `openspecx` and `speckits` already return `Pure chat`, so those parameters pass.

- [ ] **Step 3: Widen the two regexes**

In `config/customer/customer-config.yaml:135-138`, set the OpenSpec `regex` to `"^(opsx:|openspec-)"` and the Spec Kit `regex` to `"^speckit[-.]"` (the `-` leads the class — see the Addendum). Do not change either `label`, the earlier rules (`^sdlc-factory:`, `^(stlc-factory:|stlc-feature)`, `^superpowers:`, `^bmad-`), or `fallbackLabel`.

- [ ] **Step 4: Re-run the tests**

Run, in a new process: `poetry run pytest tests/codemie/service/analytics/test_delivery_framework.py tests/codemie/service/analytics/handlers/test_cli_analytics_handler.py::test_a_skill_dispatch_only_session_is_listed_and_detailed_under_its_framework tests/codemie/service/usage_attribution/test_handler.py::TestSettingsChecks::test_framework_regex_from_real_config_matches_stlc -v`

Expected: PASS. The new cases match OpenSpec and Spec Kit, `openspecx` and `speckits` stay Pure chat, the existing OpenSpec, Spec Kit, BMAD, SDLC, and STLC tests in `test_delivery_framework.py` still pass, and the real-config Lucene regexp still full-matches the STLC and SDLC names.

## Negative constraints

- No backfill: Task 1 does not add a migration, job, or `UPDATE` of `session_dims.delivery_framework`. List, filter, and detail already classify on read.
- No ConfigMap and no other branch: Task 1 edits only the in-repo YAML and the two test modules. Merging into main updates this repository only. A second branch is not the deploy path. After the merge, the same regex lines must be applied to ConfigMap `codemie-customer-config` in preview and production, then those processes restarted. No task does that.
- `openspecx` and `speckits` stay Pure chat: the third unit test asserts the fallback. The filter window includes `openspecx` and expects it off the OpenSpec page.
- CodeMie AI Factory, STLC Factory, and BMAD stay: Task 1 does not edit their regexes or labels. Existing priority tests stay.
- No `$` on the new rules: Step 3 forbids it so `framework_regex()` does not drop them.
- `DEFAULT_FRAMEWORK_SKILL_REGEX`, the bench seed, and the storage guide are untouched.

## Addendum: Lucene-unsafe character class caught in review (2026-11-20)

The shipped Spec Kit rule was `^speckit[.-]`, matching Task 1's original wording. That is valid Python `re` — a
trailing `-` right before `]` is literal there — but it broke `features:cliAnalytics` user attribution: Lucene's
regexp query (what `framework_regex()`, `src/codemie/service/usage_attribution/handler.py:155-170`, builds and
Elasticsearch runs for the `framework` session-count aggregation, `src/codemie/service/usage_attribution/queries.py:407-413`)
does not accept a trailing `-` the same way, so the whole joined `(a|b|...|speckit[.-]).* ` pattern failed and took
every framework's count down with it, not just Spec Kit's. `technical-analysis.md` (lines 161, 191) had already
flagged "nothing asserts the Lucene form of a character-class rule" as a risk; Task 1 did not act on it.

Fix applied directly to this branch, pre-merge:
- `config/customer/customer-config.yaml:137`: `^speckit[.-]` → `^speckit[-.]` (same two characters matched, `-`
  leading the class instead of trailing it — safe for both Python `re` and Lucene's regexp).
- `src/codemie/service/usage_attribution/handler.py:framework_regex()`: added `"-]"` to the "not portable to Lucene
  regexp" skip-list, so a future rule shaped like this is dropped from the joined pattern instead of invalidating
  it for every other framework.
- Tests: `tests/codemie/service/usage_attribution/test_handler.py` gained a regression guard asserting the real
  config's `framework_regex()` output contains no `-]`, a parametrized full-match check for `speckit-specify`/
  `speckit.specify`/`speckit-plan` against that same real-config regexp, and a unit test proving the handler drops
  a `-]`-shaped rule rather than passing it through.
- `classify_delivery_framework` (Python `re`) needed no change: `[-.]` and `[.-]` match the same two characters
  there, so `test_hyphen_and_dot_speckit_names` et al. were unaffected.
