# Technical Research (sliced from the parent)

**Slice**: cohorts-cohort-api
**Repository**: codemie

---

## 2. Codebase Findings

### Existing Implementations
- `UserEnrichment` SQLModel, table `codemie.user_enrichment` (`rest_api/models/user_management.py:123-143`): PK `email`, `user_id`, `job_title`*, `job_function`, `level`, `primary_skill`*, `job_title_group`*, `country`*, `city`*, `synced_at` (*indexed). Populated by an external sync service; rows overwritten in place.
- `repository/user_enrichment_repository.py`: read-only, only `get_by_emails`; no distinct-values, filter or count query.
- Admin router convention: prefix `/v1/admin/...` (`cost_centers.py:82`, `budget_router.py:45`, `user_management_router.py:63`), `Depends(authenticate)`; repositories as module-level singletons; alembic migrations (`pyproject.toml:71`).
- Allowed-models semantics: `None` unrestricted, `[]` deny-all (`service/llm/model_availability_service.py:127-200`); whitelist stores deployment names, matching via aliases. Model catalog via `llm_service.get_all_llm_model_info`.

### Decisions Already in the Code
- Enrichment values are free text with no cohort identity; sync rewrites strings in place. Attribute-to-users direction has no query.

### Task Statements Checked Against the Code

Carried from the parent analysis (docs/stories/2026-12-15-cohort-management/technical-analysis.md), limited to this child.
- "Cohorts come from the Enrichment app: country, job title, primary skill, job title group" - holds for fields: all exist on `UserEnrichment` (`rest_api/models/user_management.py:123-143`), filled by an external sync. The story now derives predefined cohorts live from the distinct values of these columns; the table also holds other columns (job function, level, city) that the story reads as "whatever enrichment stores".
- "Membership changes over time, values can be renamed on the EPAM side" - consistent with sync overwriting rows in place (`synced_at`); no stable id exists, so a predefined cohort's identity is attribute plus value (story parent D20). Sync cadence is unverified.
- "Assign a list of allowed models" - no cohort-level store exists; the nearest are `Application.allowed_models` (`core/models.py:438`) and `UserModelOverride`. Cohort lists are new storage.
- "Doing that per user isn't practical" - consistent: only the per-(user, project) override exists.
- "Admin endpoints" - holds as convention: `/v1/admin/...` routers with platform-admin authentication (`cost_centers.py:82`, `budget_router.py:45`, `user_management_router.py:63`).
- `UserEnrichmentRepository` is read-only with `get_by_emails` only (`repository/user_enrichment_repository.py`); list, filter, count and distinct-values queries do not exist and must be added.
- Whether a background-job mechanism already exists: unverified in this analysis; the plan must check and reuse one.

### Consumers of Changed Contracts
- New contract only; consumed by cohorts-cohort-enforcement (codemie) and cohorts-cohorts-ui (codemie-ui), reference only.

## 4. Testing Landscape
- pytest (`pytest.ini`); `UserEnrichmentRepository` has no dedicated tests located; no cohort tests.

## 5. Configuration and Environment
- Enrichment is optional per deployment (analytics enable switch, `cli_enriched_users.py:39`).

## 6. Risk Indicators
- Cohorts are created in codemie, so no external cohort id is needed; whether membership is a snapshot or a live rule is open (parent Open Questions).
- A selection can cover about 6,000 users: filters plus exceptions must be resolved on the server.
- Filter and count over all users has no existing query.
- Member list exposes personal data.
