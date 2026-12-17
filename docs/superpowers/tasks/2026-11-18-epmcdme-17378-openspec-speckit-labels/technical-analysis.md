# Technical Research

**Task**: cli-analytics delivery-framework customer-config
**Generated**: 2026-11-18
**Research path**: filesystem

---

## 1. Original Context

Analyze and implement EPMCDME-17378 (https://jiraeu.epam.com/browse/EPMCDME-17378).

Environment: Preview, backend features:cliAnalytics.deliveryFramework rules as in config/customer/customer-config.yaml (main), CLI main fdaf147a (0.16.8), Claude Code 2.1.325 with codemie proxy connect --claude-code-otlp, project klstarproj, macOS, 2026-11-17. Frameworks installed with their current installers: OpenSpec v2.1.0 (npx @fission-ai/openspec@latest init --tools claude), Spec Kit aafd34f1 (specify init --here --integration claude), BMAD 6.12.4 (npx bmad-method install).

Steps to reproduce:
1. Install OpenSpec and Spec Kit for Claude Code with the commands above, each in its own Git folder of a CodeMie work project.
2. In each folder, start Claude Code and run one framework command: /openspec-explore What is in this repository? and /speckit-checklist List three checks for the constitution.
3. Open the sessions in CLI Analytics (Sessions list, Framework column and filter; Session Detail).

Actual result:
OpenSpec session 0984dde6-eac2-4b7e-8075-305699ce0d27, command/skill openspec-explore, labelled Pure chat.
Spec Kit session e912710a-5dcc-4355-b840-190f797c1b8d, command/skill speckit-checklist, labelled Pure chat.
The rules match only the old names: ^opsx: for OpenSpec and ^speckit\. for Spec Kit. The current versions install Claude Code skills named openspec-<name> (OpenSpec 2.x has no /opsx:* commands any more) and speckit-<name> (Spec Kit now installs skills by default, hyphen instead of dot). So no current OpenSpec or Spec Kit session gets its framework label. The Framework filter has no sessions for them either.

Other frameworks are labelled correctly with the same setup:
CodeMie AI Factory session 9b051da5-8e00-4df5-8900-51320dcac1ec name sdlc-factory:sdlc-status label CodeMie AI Factory.
STLC Factory session dc22c82a-6104-4bd9-91b0-0cd1f2e14034 name stlc-factory:stlc-status label STLC Factory (QA factory).
BMAD session 48e981fb-c268-42a5-9a2e-2ff8bb1ae1c4 name bmad-help label BMAD.

Expected result:
OpenSpec sessions are labelled OpenSpec and Spec Kit sessions Spec Kit, for both the current and the old names: for example ^(opsx:|openspec-) and ^speckit[.-].

Notes:
- The CLI sends the names correctly (slash command and skill dispatch); only the backend rules need to change.
- Sessions already stored keep Pure chat unless the label is computed again when the data is read.
- The user believes this is a simple change in customer-config.yaml. Other branches might also need the same change so preview and production pick it up; the research should note where those rules live and how they are deployed (mention, not a second implementation), at least so the plan can mention it.

Tests to add:
- Unit, classify_delivery_framework: openspec-explore and opsx:explore → OpenSpec; speckit-specify and speckit.specify → Spec Kit; openspecx and speckits stay at the fallback label.
- Integration: a session with only an openspec-propose skill dispatch is listed under the Framework filter OpenSpec and shows OpenSpec in Session Detail; the same for speckit-plan and Spec Kit.

---

## 2. Codebase Findings

### Existing Implementations

**Label a CLI Analytics session with its delivery framework (OpenSpec, Spec Kit, or Pure chat).**

- `config/customer/customer-config.yaml:119-139` — `features:cliAnalytics` (`enabled: false` in the shipped file). `deliveryFramework.rules`, first match wins: `^sdlc-factory:` → CodeMie AI Factory; `^(stlc-factory:|stlc-feature)` → STLC Factory (QA factory); `^superpowers:` → Superpowers; `^bmad-` → BMAD; `^opsx:` → OpenSpec; `^speckit\.` → Spec Kit; `fallbackLabel: "Pure chat"`. No other copy of these rules in this repo (searched `opsx:`, `speckit`, `deliveryFramework` under `src`, `config`, `tests`, `deploy-templates`).
- `src/codemie/service/analytics/delivery_framework.py:43-91` — `classify_delivery_framework(skill_names)` loads that setting, compiles each `regex` with `re.compile`, and returns the label of the first rule for which `pattern.match(name)` succeeds on any name. `re.error` drops that rule (`:28-40`). Empty or unmatched input returns `fallbackLabel`, or `"Pure chat"` when the setting is missing (`:22-26`, `:46-47`). `get_framework_labels()` is the rule labels in order plus the fallback (`:62-65`). `get_rule_framework_labels()` drops the fallback and duplicate labels (`:68-73`).
- `Python re.match` is already start-anchored. Shipped rules also start with `^`. Against the current rules, `openspec-explore` and `speckit-checklist` match nothing (they are not `opsx:` or `speckit.`). `opsx:explore` and `speckit.specify` match OpenSpec and Spec Kit. `openspecx` and `speckits` match nothing.
- Names the classifier sees, one SQL constant `CLASSIFIER_NAMES_SQL` (`src/codemie/repository/cli_analytics/postgres/session_derived.py:45-58`): `session_skills.skill_name`; `invocations_hourly.name` for kind 2 (skill dispatch) and kind 4 (slash-command prompt); keys of `session_dims.skills` and `session_dims.agents`; string elements of `session_dims.commands`. Empty names dropped, ordered `COLLATE "C"`. Kind 2 and 4 are bounded below by one hour before `started_at` and have no upper bound (`:36-39`). The same expression is what the list and detail readers use (`reader.py:1950-1965` `get_skill_names_by_session`).
- Sessions list column: `cli_analytics_handler.py:1485` sets `delivery_framework` from `classify_delivery_framework` on those names. It does not read `session_dims.delivery_framework`.
- Framework filter: `GET /v1/analytics/cli-analytics/sessions?framework=` (`cli_analytics.py:928-935`). The handler (`cli_analytics_handler.py:1514-1524`) asks `get_framework_page` to keep name-sets for which `classify_delivery_framework(names) == framework`. `reader.py:2814-2848` and `:2863-2868`: the stored column is never read; matching is the Python callback. Filter options: `GET .../frameworks` returns `get_framework_labels()` (`cli_analytics.py:910-919`). Response field `delivery_framework` is already on `LocalAnalyticsSessionRow` (`cli_analytics.py` models, `rest_api/models/cli_analytics.py:336`).
- Session Detail: `cli_analytics_handler.py:1740-1741` classifies `get_skill_names_by_session` the same way.
- Stored column: `session_dims.delivery_framework` (Alembic `a1c1a0000006_cli_analytics_schema_extension.py:56`). The refresher writes it only when a classifier is injected (`cli_analytics_jobs.py:149-162` calls `runtime.set_classifier(classify_delivery_framework)` if the feature is enabled; `session_derived.py:121-132`, `:152-171`). A null classifier does not write the column. An empty name list does not write it (`_framework` returns None). A failing classifier keeps the stored value. A backfill `--now` passes no classifier, so the column stays NULL until the refresher (`backfill.py:101`). The guide says a stored label updates on the next recompute and existing labels are not backfilled (`.ai-run/guides/integration/cli-analytics-storage.md`, `delivery_framework` row).

**Count framework sessions for usage attribution (sibling of the same rules).**

- `usage_attribution/handler.py:155-170` `framework_regex()` turns the same YAML rules into one Lucene regexp: strip a leading `^`, skip a body containing `(?`, `\d`, `\w`, `\s`, `$`, or `\b`, join the rest as `(a|b).*`. No parts → `DEFAULT_FRAMEWORK_SKILL_REGEX` (`constants.py:85-86`), which still lists `opsx:` and `speckit\.` and not `openspec-` or `speckit-`. The current YAML has usable rules, so that constant is not what Preview runs. The STLC rule `^(stlc-factory:|stlc-feature)` is the existing alternation that this function keeps (test `test_framework_regex_from_real_config_matches_stlc`). A body `speckit[.-]` contains none of the skip tokens, so it would be included. This regexp filters Elasticsearch skill keys (`queries.py:407-413`), which are installed skills, not used ones.
- Person recent sessions classify at read time: Postgres classifier names replace Elasticsearch keys when Postgres knows the session (`postgres_sources.py:110-118` `postgres_names_win`), then `classify_delivery_framework` (`handler.py:1048-1098`).
- A5 framework-session counts do not recompute: `postgres_sources.py:60-77` `pg_framework_rows` loads `get_rule_framework_labels()` and `reader.get_framework_sessions` (`reader.py:2971-3000`) counts rows whose stored `delivery_framework` is one of those labels.

**Other touched code.** `scripts/cli_analytics_bench/volume_data.py:52-59` seeds old names `opsx:apply` and `speckit.plan` only. `customer_config_declarations.py:242-254` exposes `corporateOrganizations` on `features:cliAnalytics`, not `deliveryFramework`. Admin overrides overlay declared fields and leave the rest on YAML (`component_resolution.py:68-78`).

### Decisions Already in the Code

- Rules are an ordered list of `{regex, label}` in customer config, first `re.match` wins — `delivery_framework.py:76-91`. Alternative of a hardcoded list was the original 2026-08-24 spec; the code moved the list into YAML. Reason recorded in the module docstring: priority is positional in customer config.
- Fallback label is config `fallbackLabel`, else `"Pure chat"` — `delivery_framework.py:22-26`. The six labels above are the shipped set.
- List, filter, and detail classify from live names. The stored column is for the refresher and for A5 — `reader.py:2867` versus `:2990`.
- A rule that does not compile is omitted, not an error — `delivery_framework.py:37-40`.
- `features:cliAnalytics` ships `enabled: false`. `FEATURE_CLI_ANALYTICS` (the env name from `customer_config.py:143-159`) overrides only `enabled` and keeps the other settings, including `deliveryFramework`. The flag is not runtime-togglable after process start (`cli_analytics_jobs.py:145-147`).
- `CustomerConfig()` loads the YAML once at import (`customer_config.py:97-98`, `:581`). No reload of the file was found. `CUSTOMER_CONFIG_CACHE_TTL_SECONDS` (`config.py:1057`) is the dynamic-override snapshot TTL (`customer_config_service.py:115`), not a re-read of this YAML.
- OpenSpec and Spec Kit rules sit after SDLC, STLC, Superpowers, and BMAD. A session that also has an earlier prefix keeps the earlier label (`test_bmad_wins_over_openspec`).

### Task Statements Checked Against the Code

- "The rules match only `^opsx:` and `^speckit\.`" — **holds** (`customer-config.yaml:135-138`). `re.match` of those patterns does not accept `openspec-explore` or `speckit-checklist`.
- "No current OpenSpec or Spec Kit session gets its framework label" and "the Framework filter has no sessions for them" — **holds** for names shaped `openspec-<name>` and `speckit-<name>`, because list, filter, and detail all call `classify_delivery_framework`. The four Preview session ids are not in this repo.
- "Other frameworks are labelled correctly" for `sdlc-factory:`, `stlc-factory:`, and `bmad-` — **holds** for those prefixes (`customer-config.yaml:127-134`; `test_delivery_framework.py`). The three named Preview sessions are not in this repo.
- "The CLI sends the names correctly; only the backend rules need to change" — **unverified** for the CLI (commit `fdaf147a` is not in this checkout). **Holds** that this backend stores slash-command and skill-dispatch names as plain strings with no leading slash (`.ai-run/guides/integration/cli-analytics-events.md` rule 9; `skill_name` / `command_name`) and feeds them to the YAML rules unchanged. Nothing here rewrites `openspec-` or `speckit-`.
- "OpenSpec 2.x has no `/opsx:*` commands; current installs use `openspec-<name>` and `speckit-<name>`" — **unverified**. No installer output, skill file, or stored sample of those strings in this repo.
- "Sessions already stored keep Pure chat unless the label is computed again when the data is read" — **holds** for Sessions list, Framework filter, and Session Detail (they recompute). **Keeps** `classify_delivery_framework` and the Pure chat fallback. **Does not hold** for `session_dims.delivery_framework` or A5: those keep the stored value until the refresher recomputes, and stored labels are not backfilled.
- "A simple change in `customer-config.yaml`" — **holds** for the rules the sessions UI reads: they live only in that file, and the classifier, filter, and detail already consume them. **Keeps** that classifier in place. The deployed file Preview and production actually read is the external ConfigMap (below), not this path, until that ConfigMap is updated.
- Example patterns `^(opsx:|openspec-)` and `^speckit[.-]` — proposed approach, not current config. Both are valid Python `re` (`-` at the end of `[.-]` is literal). Old names `opsx:` and `speckit.` still match those examples; `openspecx` and `speckits` do not. Widening in place keeps the labels `OpenSpec` and `Spec Kit`, so `get_framework_labels()` and A5's label list do not gain new strings.

### Consumers of Changed Contracts

The shared contract is `features:cliAnalytics.deliveryFramework` (regexes and labels).

- `classify_delivery_framework` — sessions list (`cli_analytics_handler.py:1485`), framework filter (`:1520`), Session Detail (`:1741`), person recent sessions (`usage_attribution/handler.py:1056-1098`), refresher (`cli_analytics_jobs.py:162`). A wider regex changes the label these return for `openspec-*` / `speckit-*` / `speckit.*` on the next call. Callers compare or display that string; they do not parse the regex.
- `get_framework_labels` — `GET .../frameworks` (`cli_analytics.py:919`). Unchanged if the label strings stay `OpenSpec` and `Spec Kit`.
- `get_rule_framework_labels` → `get_framework_sessions` (`reader.py:2990`). Still matches stored rows labelled `OpenSpec` or `Spec Kit`. Rows stored as `Pure chat` stay out until rewritten.
- `framework_regex()` (`usage_attribution/handler.py:155-170`) — Elasticsearch framework-skill filter. A YAML edit changes this string on the next `effective_settings` build. Tests that read the real config (`test_handler.py:461-463`) assert STLC/SDLC names still full-match; they do not snapshot the whole regexp.
- `DEFAULT_FRAMEWORK_SKILL_REGEX` — not read while the YAML rules are usable.
- `tests/codemie/service/analytics/test_delivery_framework.py` — calls the real shipped YAML (no mock). Existing OpenSpec/Spec Kit cases use `opsx:something` and `speckit.something` only.

### Architecture and Layers Affected

- Configuration: `config/customer/customer-config.yaml` (`features:cliAnalytics.deliveryFramework`).
- Analytics service: `delivery_framework.py`; `LocalAnalyticsHandler` list, filter, and detail (already call the classifier).
- CLI Analytics HTTP API: existing `delivery_framework` field, `?framework=`, and `/frameworks`. No second mapping from label to display name was found.
- CLI Analytics repository: `CLASSIFIER_NAMES_SQL` supplies the names; the refresher writes `session_dims.delivery_framework`. The list path does not read that column.
- Usage attribution: same rules, two uses (read-time classify, stored-label counts, Lucene regexp).

### Integration Points

- Customer config singleton, path `config.CUSTOMER_CONFIG_DIR / customer-config.yaml` (`config.py:141`, default `<repo>/config/customer`).
- PostgreSQL CLI analytics (`session_dims`, `invocations_hourly`, `session_skills`). Kind 2 is the skill-dispatch rollup (`rollups.py:1197-1200`).
- Elasticsearch usage-attribution queries via `framework_regex()` only.
- No call to the OpenSpec, Spec Kit, or BMAD installers from this backend.

### Patterns and Conventions

- One ordered rule list, `{regex, label}`, Python `re`, first match, configured fallback. New prefixes have been added by editing a rule in place (STLC is `^(stlc-factory:|stlc-feature)`, comment in `test_delivery_framework.py:71`: no `$`, because `$` would drop the rule from `framework_regex()`).
- Classifier stays in the service layer. The repository receives it as a callable (`cli_analytics_jobs.py:161-162`).
- Tests of `classify_delivery_framework` hit the shipped YAML, not a fixture copy of the rules.

---

## 3. Documentation Findings

### Guides and Architecture Docs

- `.ai-run/guides/integration/cli-analytics-storage.md` — `delivery_framework` row: classifier input, "a stored label updates on the next recompute; existing stored labels are not backfilled", A5 reads the stored column. The same row still gives `opsx:*` and `speckit.*` as the namespaced examples.
- `.ai-run/guides/integration/cli-analytics-events.md` — command names have no leading slash; `agent.skill.dispatch` stores `skill_name` and `command_name`.
- `standalone/README.md:67-147` — bundled file versus an external `customer-config.yaml` that fully replaces it; restart required.
- No guide describes the current `openspec-` or `speckit-` skill names.

### Architectural Decisions

- Read-time classification for the sessions UI, stored column for the refresher and A5, recorded in `reader.py:2867` and the storage guide. No ADR file for the regex list.

### Derived Conventions

- Widen a prefix by editing its `regex` in `customer-config.yaml` and extending `test_delivery_framework.py`, which imports the real config. The STLC alternation is the in-repo example of one label covering two prefixes, written so `framework_regex()` can keep it.

---

## 4. Testing Landscape

### Existing Coverage

- `tests/codemie/service/analytics/test_delivery_framework.py` — real YAML. Covers `opsx:something` → OpenSpec, `speckit.something` → Spec Kit, BMAD over `opsx:`, empty and unknown → Pure chat, SDLC / STLC / Superpowers / BMAD priority, built-in agent types stay Pure chat, `get_framework_labels()` ends with Pure chat. No `openspec-`, `speckit-`, `openspecx`, or `speckits` case.
- `tests/codemie/service/analytics/handlers/test_cli_analytics_handler.py` — mocked reader. List and detail classify names the reader returns (`:629-638`, `:1955-1985` for SDLC, STLC, Pure chat). Framework-filter tests (`:371-538`) stub `get_framework_page`; they do not run the regex.
- `tests/codemie/service/usage_attribution/test_handler.py:448-463` — `framework_regex()` from a fake rule list, and a full-match of the real-config regexp against STLC/SDLC names. `test_default_framework_regex_matches_stlc_and_sdlc` locks `DEFAULT_FRAMEWORK_SKILL_REGEX` to those names only.
- `tests/codemie/repository/cli_analytics/postgres/test_live_session_stored_paths.py:911-965` — live Postgres framework page. Its matcher is a local `re.compile(r"spec")` over `session_dims.skills` keys, not customer config and not a skill-dispatch row.
- `tests/codemie/repository/cli_analytics/postgres/test_live_route_pricing.py` — inserts `invocations_hourly` and calls `LocalAnalyticsHandler.get_session_detail`. It does not assert `delivery_framework`.
- No test was found that puts a kind-2 name through the framework filter and Session Detail together.

### Testing Framework and Patterns

- pytest, `pytest.mark.asyncio`, `AsyncMock` for the handler, live tests against Postgres in `tests/codemie/repository/cli_analytics/postgres/test_live_*.py`.
- `classify_delivery_framework` tests do not patch `customer_config`; they depend on `config/customer/customer-config.yaml`.

### Coverage Gaps

- The four name shapes the ticket names for the unit test are untested.
- No live or handler test shows an `openspec-*` or `speckit-*` skill dispatch (kind 2 only) under the Framework filter and on Session Detail.
- Nothing asserts the Lucene form of a character-class rule.

---

## 5. Configuration and Environment

### Environment Variables

- `FEATURE_CLI_ANALYTICS` — overrides `features:cliAnalytics.settings.enabled` only (`customer_config.py:143-159`). Does not replace `deliveryFramework`.
- `CUSTOMER_CONFIG_DIR` — directory of `customer-config.yaml` (`config.py:141`). Default is the repo `config/customer` (image: `/app/config/customer` for the main `Dockerfile`, `/app/backend/config/customer` for standalone).

### Configuration Files

- `config/customer/customer-config.yaml` — the only in-repo source of the rules.
- Main image copies that tree: `Dockerfile:41-42` `COPY ./config /app/config`.
- Standalone image copies it to `/app/backend/config` and keeps `.customer-config.bundled.yaml` (`standalone/Dockerfile:101-112`). `standalone/docker/entrypoint.sh:26-38` resets the live file from that copy, then fully replaces it when `/app/external-config/customer-config.yaml` exists. No merge.

### Feature Flags and Deployment Concerns

- `features:cliAnalytics.enabled` gates the HTTP API (404 when off) and whether the refresher starts. Classification rules are read whenever something calls the classifier; the shipped default is off.
- Non-standalone chart mounts ConfigMap `codemie-customer-config` at `/app/config/customer` (`deploy-templates/values.yaml:1193-1209`; `deploy-templates/README.md:82-83`). That mount replaces the image directory. The ConfigMap body is not in this repo. The same ConfigMap is where `config/customer/managed-mcp-epam-servers.yaml:1-3` says to copy catalog content. A change to the repo YAML is what the next image bakes in. A deployment that mounts the ConfigMap keeps its own `customer-config.yaml` until that ConfigMap is edited and the process starts again (`CustomerConfig` loads at import).
- Standalone: bundled file, or a full external replacement, picked at container start. Restart after an edit (`standalone/README.md:135-136`).
- `deliveryFramework` is not a dynamic-config declaration, so the admin settings UI does not edit these rules.

---

## 6. Risk Indicators

- A5 and `session_dims.delivery_framework` stay Pure chat until the refresher; list, filter, and detail recompute. Stored labels are not backfilled.
- Preview and production read ConfigMap `codemie-customer-config` (`deploy-templates/values.yaml`), not the repo file, until that ConfigMap changes and the process restarts.
- `framework_regex()` passes a body such as `speckit[.-]` through to Elasticsearch. No test checks it as Lucene.
  **Materialized 2026-11-20:** the shipped rule used exactly this shape and broke the Elasticsearch `framework`
  aggregation for every framework, not just Spec Kit. Fixed pre-merge by reordering to `speckit[-.]` and by
  dropping any `-]`-shaped rule body in `framework_regex()`'s portability filter; see `plan.md`'s Addendum.
- `DEFAULT_FRAMEWORK_SKILL_REGEX` (`constants.py:86`) still lists only the old prefixes, and only when the YAML rules are unusable.
- The new skill names and CLI `fdaf147a` are outside this checkout.
- No live test covers a kind-2 `openspec-*` or `speckit-*` row on the filter and Session Detail. A regex that fails `re.compile` is dropped with no error.

---

## 7. Summary for Complexity Assessment

Labelling already exists. `classify_delivery_framework` compiles `deliveryFramework.rules` in `customer-config.yaml` and returns the first `re.match`. The rules are `^opsx:` (OpenSpec) and `^speckit\.` (Spec Kit), so `openspec-explore` and `speckit-checklist` are Pure chat. List (`cli_analytics_handler.py:1485`), filter (`:1520`, stored column unread), and detail (`:1741`) classify `CLASSIFIER_NAMES_SQL` names. Both labels are already filter options. `test_delivery_framework.py` asserts this YAML with no mock.

The same rules feed `framework_regex()` (Elasticsearch) and the refresher write to `session_dims.delivery_framework`. List, filter, and detail do not wait for that write. Usage-attribution A5 counts the stored label and keeps Pure chat until a recompute; nothing backfills it. `DEFAULT_FRAMEWORK_SKILL_REGEX` repeats the old prefixes and is used only when the YAML rules are missing or skipped. The new skill names are not recorded in this repo.

The main image copies `config/` to `/app/config`. Helm mounts ConfigMap `codemie-customer-config` over `/app/config/customer`; the ConfigMap is not in this repo. Standalone uses the bundled file unless an external file fully replaces it at start. The process loads the file once, so Preview and production keep the old rules until that mounted file changes and the process restarts. No live test places one skill-dispatch row under the Framework filter and on Session Detail for these labels.

---

## 8. External References

- `config/customer/customer-config.yaml` — in this repo (`:125-139`).
- https://jiraeu.epam.com/browse/EPMCDME-17378 — not fetched; Section 1 is the task text.
- CLI `fdaf147a`, OpenSpec 2.1.0, Spec Kit `aafd34f1`, BMAD 6.12.4, and the named session ids — not in this checkout. Name storage: `.ai-run/guides/integration/cli-analytics-events.md` (no leading slash; `skill_name` and `command_name` as text).
