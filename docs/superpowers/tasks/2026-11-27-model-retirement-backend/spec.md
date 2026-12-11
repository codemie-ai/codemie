# Spec: Model retirement with asset migration (backend, EPMCDME-17634)

Parent story EPMCDME-17633. UI is a separate subtask (EPMCDME-17635, codemie-ui). Only chat models can be retired (D9, NG6). D, AC and NG numbers refer to the parent story EPMCDME-17633 unless stated otherwise.

## Current state (verified on this branch)

- Status management from EPMCDME-15077 exists. `ModelStatus` (enabled, disabled, deprecated) is at `src/codemie/configs/llm_config.py:86`. Admin overrides are persisted in table `llm_model_status` (`status` is `VARCHAR(20)`, so `"retired"` needs no migration). The overrides are merged into the catalog by `LLMService._merge_persisted_status` (`llm_service.py:1126`) through a per-pod cache with a 5-second TTL (`get_model_status_overrides`, `:1095`). Admin endpoints are `GET /admin/llm/status`, `PUT /admin/llm/{base_name}/status` and `POST /admin/llm/status/bulk` (`routers/admin.py:438-585`). They have no transition rules.
- The attached `technical-analysis.md` predates EPMCDME-15077 on main and is wrong about status: the enum, persistence and endpoints are real, not stubs. Its retirement-service findings still hold.
- `LLMRetirementService.retire_model` (`service/llm_retirement_service.py:85`) moves data only. It opens its own session, does not touch status, checks the target only against the catalog, and matches references by exact `base_name`. The single and bulk retire endpoints (`admin.py:342-435`) stay as they are (D7).
- `get_admin_model_catalog` (`llm_service.py:165`) lists only models the provider still serves. A model the provider has dropped is not in it, even when its `llm_model_status` row exists.
- `LLMModel.deployment_name` is required (`llm_config.py:252`). Selection guards match a model by `base_name` or `deployment_name`.
- Status checks that need RETIRED added are listed in item 7.

## Behavior

1. Add `RETIRED = "retired"` to `ModelStatus`. It is stored in `llm_model_status` like the other values and is returned by the admin status list.
2. New operation for admins and maintainers (`admin_access_only`, same as the other model-management endpoints, D6): `POST /admin/llm/{base_name}/retire`, body `{ "target_model": "<base_name>" }`. It is implemented in `LLMRetirementService` and the router stays thin. The response data holds `assistants_updated`, `assistant_configurations_updated`, `workflows_updated` and `workflows_skipped`.
3. Validation, done before any write. Failures return a typed error and change nothing (AC10):
   - Source and target must both be in the live chat catalog. A model not in the catalog returns 404.
   - Source and target must be different.
   - Both must be concrete chat models (D9). Embedding and speech-to-text models, Switchyard routers and LiteLLM auto-router models (`is_declared_litellm_router()`) are rejected as source and as target.
   - Source persisted status must be Deprecated (D1). A Retired source gets the Retired-model rejection from item 6.
   - Target status must be Enabled and `enabled` true (D2).
   - Error codes: 404 for an unknown source or target; 400 for the same model, a non-chat model or a router; 409 for a source that is not Deprecated or a target that is not Enabled. The UI maps these to its error message (AC9).
4. Reference matching: the new operation matches a reference to the source by its `base_name` or `deployment_name`, whitespace-trimmed. That covers `assistants.llm_model_type`, the latest `assistant_configurations.llm_model_type`, the `workflows.assistants` JSONB, the `workflows.custom_nodes` JSONB (the existing `_retire_workflows` rewrites custom-node models in the YAML but not this column) and the YAML `model` keys, and the workflow pre-filter searches for both names. A `base_name` reference becomes the target's `base_name`, and a `deployment_name` reference becomes the target's `deployment_name`, so the stored form matches what the save path writes. The old retire endpoints still match only the name they are given (D7).

   Assistant image generation model (parent AC12, D10; backend subtask AC9): image generation models are chat models with `supports_image_generation`, so they are in the chat-only scope. Assistants store an image model separately from the main model (`assistants.image_generation_model`, `assistant_configurations.image_generation_model`). Each assistant field is checked separately, on assistants and on the latest `assistant_configurations` version, with the same `base_name` / `deployment_name` matching:
   - `llm_model_type` equal to the source is replaced with the target.
   - `image_generation_model` equal to the source is replaced with the target when the target has `supports_image_generation`. This applies even when the assistant's main model is something else.
   - `image_generation_model` equal to the source is set to `null` when the target does not support image generation, so the assistant uses the platform default image model (`IMAGE_GENERATION_MODEL`).

   An assistant or configuration counts once in `assistants_updated` / `assistant_configurations_updated` if any of its fields changed, and `update_date` is not touched. The `_retire_assistants` helper is extended for this; the old retire endpoints keep their current `llm_model_type`-only behaviour (D7). Conversation-level image models and the `IMAGE_GENERATION_MODEL` env default are not changed. If the retired model is that default, assistants relying on the default have no working image model until the platform team updates the setting. The warning shown before Confirm when the target doesn't support image generation is UI work (EPMCDME-17635); the admin model list already returns `supports_image_generation`.
5. Atomicity (D3, AC9): the asset migration and the Retired status write run in one DB transaction. The source and target `llm_model_status` rows are locked and their status is re-read from the DB under the lock. A target with no row gets one with `INSERT ... ON CONFLICT (base_name) DO NOTHING` (status `enabled`) before `SELECT ... FOR UPDATE`, so two retires inserting at once don't hit the unique constraint. Both rows are locked in sorted `base_name` order, and the bulk status endpoint locks its rows in the same sorted order, so a retire and a bulk update cannot deadlock. The locks mean concurrent retires or status edits cannot interleave and the target cannot be disabled mid-retire. Any failure rolls back everything and the model stays Deprecated. The existing `_retire_assistants` and `_retire_workflows` helpers are reused, with the session passed in. The status repository gets a lock-and-write method that does not commit; `upsert` keeps committing for its existing callers. The LLM service status cache is force-refreshed after commit. Skipped workflows (YAML parse errors) do not fail the retirement and are reported (D8). They keep the Retired model and fall back to another model at run time like any unavailable model.
6. Retired is terminal (AC8, D5): `PUT /admin/llm/{base_name}/status` and `POST /admin/llm/status/bulk` reject any change when the current status is Retired. The current status is read from the DB with the row locked, not from the cache, so another pod's stale cache cannot overwrite Retired. The single endpoint returns 409. The bulk endpoint reports a per-item failure, as it does today. Both also reject a requested status of Retired with 400, because Retired is reachable only through the retire operation.
7. Visibility (AC11): Retired is unavailable everywhere except the admin catalog. One helper (for example `is_unavailable(status)`, true for DISABLED and RETIRED) replaces the `== ModelStatus.DISABLED` checks in:
   - `_filter_models_by_visibility` (`llm_service.py:1264`), the image-model filter (`:1448`) and `assert_model_selectable` (`:1527`)
   - `_build_switchyard_router_option` (`:317`, and the computed router status at `:329-334`, so a router with a Retired tier is not reported as Enabled)
   - `_build_litellm_auto_router_option` (`:364`)
   - `is_disabled_for_execution`, model and router branches (`:664`, `:669`)
   - `toolkit_settings_service.py:61`

   Unlike Disabled, Retired is also hidden when `include_all=true` is passed, which any logged-in user can do on `GET /v1/llm_models` and which workflow save validation uses (`save_validation.py:270`). `_is_selectable`, `set_admin_global_default` and the default-model paths already exclude non-Enabled models. The admin catalog (`get_admin_model_catalog`, `GET /admin/llm/status`) still lists Retired models with status `retired` so the UI can show them (AC7).
8. Rollout: pods running code without `ModelStatus.RETIRED` treat an unknown persisted status as ENABLED (`_merge_persisted_status`, `llm_service.py:1136-1143`), so a Retired model is selectable on them, and their `GET /admin/llm/status` fails on `ModelStatus("retired")` (`admin.py:464`). No model is retired until every backend pod runs this release (release note). On up-to-date pods, other workers and replicas pick up a status change within the 5-second cache TTL.
9. References outside assets: retiring a Switchyard tier, the admin global default, a project `default_model` or a user override default is not blocked. Those references fall back through the existing selectability logic (NG5).

## Acceptance criteria

- AC-A: A Deprecated chat model plus an Enabled chat target migrates assistants, latest assistant configurations and workflows that reference the source by `base_name` or `deployment_name`, sets Retired, and returns the four counts. Assistants whose `image_generation_model` is the source get the target when it supports image generation, otherwise `null`.
- AC-B: Source not Deprecated, target not Enabled, a non-chat source or target, a router, unknown model, or same model returns the error code from item 3 and changes nothing.
- AC-C: A forced failure mid-migration (assistants, workflows or status write) leaves assets and status unchanged.
- AC-D: Status changes on a Retired model are rejected by the single and bulk endpoints, even when the cache still holds the old status. Setting Retired through them is rejected.
- AC-E: Regular users do not see or select Retired models, including with `include_all=true` and through routers with a Retired tier. Admins still see them with status Retired.
- AC-F: A source or target that is not in the live catalog returns 404 and changes nothing.
- AC-G: The existing `/admin/llm/retire` and `/admin/llm/retire/bulk` behave as before.
- AC-H: Users who are neither admin nor maintainer get 403 on the new endpoint.
- AC-I: `GET /admin/llm/status` returns a Retired model with status `retired`, without error (backend subtask AC8).

## Non-goals

- Retiring embedding and speech-to-text models (NG6, D9).
- Models no longer in the catalog (removed from LiteLLM or the YAML config). They are not listed and cannot be retired. A model the vendor has stopped serving can still be retired while it remains in the catalog.
- Bulk retirement from the UI (NG1). The new operation is single-model only.
- Reverting a Retired model (NG2).
- Notifications (NG3).
- Migrating historical assistant configuration snapshots (NG4). Only the latest version is moved, as today.
- Project-level overrides, autorouting and router retirement (NG5).
- Changing the old single and bulk retire endpoints (D7).
- Adding `workflows_skipped` to the old endpoint responses.
- A DB migration or a YAML catalog change.
- UI and SDK work.

## Testing

Unit tests extend `tests/codemie/service/test_llm_retirement_service.py`. Add router tests for the new endpoint and the status-change rejections, and visibility tests for RETIRED in the `llm_service` filters. Tests are written test-first for each task in this run (requested by the user, per AGENTS.md); the full suite runs once at the end.
