# EPMCDME-17254 (backend, EPMCDME-18039): one category usage count

## Problem
Category usage is counted three ways. The admin list counts assistants only (`CategoryRepository.query`, unnest query). `get_category_stats` counts assistants plus workflows, and the workflow count never reaches `CategoryResponse`. The delete guard in `category_service.delete_category` counts assistants, workflows and non-deleted hosted apps. An admin can see 0 uses and still be refused on delete.

## Goal
One shared counting function in the backend. The admin list, per-category stats (GET/POST/PUT) and delete guard all use it, so they always agree. The API contract for the admin UI (EPMCDME-18040) is stated below. The UI is not in this checkout, so it is out of scope here.

## Behavior
- A category's usage is the number of Assistant, WorkflowConfig and HostedApplications rows whose `categories` JSONB contains the category id.
- Hosted apps with `deleted_at IS NOT NULL` are never counted, on any path (AC2).
- Each type is split marketplace (`is_global` true) and project (`is_global` false).
- `is_global` check: all three models use the same meaning. It is a boolean defaulting to false, and true means marketplace. The sources are `workflow_config.py:120` and `:427`, `hosted_application.py:123`, and the `Assistant.is_global` use in `category_service.py:312`. The existing stats query uses `is_global.is_(False)` for project. The shared function must not drop a NULL `is_global` row from the total. NULL counts as project, and the total counts every matching row.
- The helper must serve both a single category id and a page of ids. The list query stays one grouped query per type over the page's ids, not one query per category. It keeps the current unnest and group-by approach or an equivalent, so list paging performance is preserved.
- The delete guard refuses when the shared total is greater than 0. Its per-type name listing (up to 10 names) and the 409 "Cannot delete category" message format are unchanged.
- PUT keeps computing stats before the update, as it does today.

## API contract for the UI (additive, backward compatible)
`CategoryResponse` keeps `marketplaceAssistantCount` and `projectAssistantCount` unchanged. It gains these camelCase integer fields, all defaulting to 0:
- `marketplaceWorkflowCount`
- `projectWorkflowCount`
- `marketplaceHostedAppCount`
- `projectHostedAppCount`
- `totalUsageCount`, the sum of all six counts

Every endpoint that returns `CategoryResponse` populates all of them. Endpoint paths stay `/v1/assistants/categories...`. The UI (EPMCDME-18040) should label the counts as assistants, workflows and hosted apps, and use `totalUsageCount` as the single "used by" figure (AC4 lives in the UI).

Backend wording to update for AC4: the router docstrings and the `CategoryResponse` field descriptions, so they no longer say assistants-only.

## Acceptance criteria
1. A category used by assistants, workflows and hosted apps returns correct marketplace and project counts for each type, and `totalUsageCount`, from the list and the per-category endpoints.
2. A soft-deleted hosted app (`deleted_at` set) is not counted anywhere.
3. For any category, list, stats and delete guard agree. Total 0 means delete succeeds. Delete refused means total is greater than 0.
4. Existing `marketplaceAssistantCount` and `projectAssistantCount` values and aliases are unchanged.
5. The delete 409 message format and name listing are unchanged.
6. The OpenAPI baseline (`tests/codemie/rest_api/router_guards/baselines/openapi.json`) is updated for the new fields.
7. Backend docstrings and field descriptions name assistants, workflows and hosted apps.

## Non-goals
- Admin UI changes (EPMCDME-18040).
- Renaming or removing existing fields or endpoints.
- Changing who may manage categories, or the shared category list itself.
- Category support in the SDK and CodeMie Code.
- Adding row locking (`FOR UPDATE`) to the delete guard.
- DB migrations or new indexes (the GIN indexes on `categories` already exist).

## Risks
- Circular imports when the repository or service imports `WorkflowConfig` and `HostedApplications`. Use local imports, as the existing code does.
- The three unread integration files named in the analysis (`project.py`, `application_repository.py`, `workflow_marketplace_service.py`) may reuse the count symbols. Check them during planning.
- Tests: add a cross-path agreement test and hosted-app count cases. Update the existing repository, service and router tests and the contract baseline.
