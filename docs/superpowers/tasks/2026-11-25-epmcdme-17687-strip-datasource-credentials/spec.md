# EPMCDME-17687: Strip data-source credential state from read responses; fail-closed provider callback

## Intent

Two data-source fields hold credential state that only the backend needs. One is the SharePoint OAuth token and its expiry, `sharepoint.access_token` and `sharepoint.expires_at` (`src/codemie/rest_api/models/index.py:197-198`). The other is the provider callback OTP, `provider_fields.otp` (`index.py:250`). Today every data-source read response carries them to owners and project members (technical-analysis §2, "Response paths"). Separately, the unauthenticated provider callback compares the `X-Callback-OTP` header with `!=` (`src/codemie/rest_api/routers/callbacks.py:47`). A missing header (`None`) matches a stored `None` OTP, which is the state after `reset_otp` and the state of imported provider rows from birth. So anyone who knows an id can complete or fail that provider data source.

## Behaviour

**Read responses.** Responses from `GET /v1/index/{index_id}`, `GET /v1/index` (both default and `full_response=true`) and `GET /v1/knowledge_bases` must not contain the keys `sharepoint.access_token`, `sharepoint.expires_at` or `provider_fields.otp`. "Not contain" means the key is absent from the JSON. A key with an empty or default value still fails. This applies to every caller. All other fields keep their current shape and values. Three serialization shapes are involved:
- a plain dict (`service/index/index_service.py:323-351`)
- per-row `IndexInfo`/`IndexListItem` wrappers (`index_service.py:186,226`)
- `response_model=list[IndexInfo]` over ORM rows (`routers/index/queries.py:240`)

The last two put defaulted fields back on validation (analysis §6), so deleting keys from a dict is not enough on those paths. The default list (`IndexListItem`) has no `provider_fields` today (`index.py:208-238`), and it must not gain one.

**Storage is unchanged.** The stored models, the JSONB persistence via `model_dump()` (`rest_api/models/base.py:289-296`) and every non-response reader still see all three fields. The readers are SharePoint resume (`triggers/actors/datasource.py:918-932`), the callback (`callbacks.py:47`) and `_on_process_end`. The loaded row objects are never modified to blank these fields.

**Callback.** After the existing 404 check, the callback returns 403 with the existing detail `"Invalid or expired OTP"` in each of these cases:
- the stored OTP is `None` or empty
- the header is missing or empty
- the header does not match the stored OTP

The comparison uses `secrets.compare_digest` on UTF-8-encoded bytes, so a non-ASCII header gives 403 and not 500. A valid OTP behaves as it does today: the status is applied and `reset_otp()` runs. Neither OTP value is logged.

## Acceptance criteria

1. An owner's read of a SharePoint data source through any of the four endpoint variants has no `sharepoint.access_token` or `sharepoint.expires_at` key.
2. A project member's read (not the owner) of the same data source through the same endpoints has no such keys.
3. An owner's or member's read of a provider data source through `GET /v1/index/{id}` and `GET /v1/index?full_response=true` has no `provider_fields.otp` key. The other `provider_fields` keys, including any `otp` key inside `base_params`/`create_params`, are still present and unchanged.
4. After a read response is built, the loaded `IndexInfo` still holds its original `access_token`, `expires_at` and `otp` values.
5. The callback returns 403 and changes nothing (no `set_error`, `complete_progress` or `reset_otp`) in each of these cases: stored `None` with the header missing, stored `""` with the header missing, stored OTP set with the header missing, a wrong header, and a non-ASCII header.
6. A callback with the correct OTP still returns 200, applies the status and resets the OTP. Replaying the same OTP afterwards returns 403.
7. The regression tests are mock-based, in the style of their neighbours. Read-path tests go in `tests/codemie/rest_api/routers/test_index.py` (with `test_index_service.py` where a service method is the boundary). Callback tests go in `tests/codemie/rest_api/routers/test_callbacks.py`. They cover 1-6 and pass in CI.

## Non-goals

- No `Field(exclude=True)` or any other change that drops these fields from storage.
- No hashing or encryption of the stored OTP. In-flight plaintext OTPs keep working across the deploy.
- No change to keys named `otp` inside `provider_fields.base_params`/`create_params`.
- No change to who can see a knowledge base (`filter_by_names_or_user` breadth, `index.py:1418`).
- No change to data-source responses outside the four listed endpoint variants, or to the IaC export.
- No change to the 404-before-403 order or to the callback's request contract with providers.
- No explanatory code comments and no new `docs/<feature>.md` page.

## Decisions

- Strip at serialization for every caller, over a role-dependent strip. The task's "no data-source response contains" admits no exception, and nothing in codemie-ui or codemie-sdk reads these fields.
- Withhold the fields from the response output, over blanking them on the loaded row. A blanked row could be persisted by a later `update()`.
- Keys are absent from the JSON, over present with empty defaults — user
- Keep one shared definition of the withheld nested keys and apply it on all four paths, over a separate delete in each route. The three serialization shapes differ, and one list keeps them from drifting.
- Use `secrets.compare_digest`, as the task specifies, over the repo's `hmac.compare_digest` convention (`gitlab_webhook_security.py:60`). They are the same function.
- Compare UTF-8-encoded bytes, over a separate ASCII guard. One rule covers the non-ASCII 403 requirement.
- Return one 403 detail for every OTP failure, over a different message per case. A uniform message tells an unauthenticated caller nothing about the stored state.

## Left to the plan

- The exact mechanism on each path, for example dump-with-exclude or `response_model_exclude` versus a response-only model.
- Whether the OpenAPI schema keeps listing the fields.
- Which layer, router or service, applies the strip, as long as storage and the non-response readers are untouched.
