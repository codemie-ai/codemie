# GitHub Webhook JSON-Path Event Filtering Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Let a GitHub webhook `Settings` row carry an optional `github_json_path_filter` expression evaluated against the parsed request body, so a workflow execution is only created when the payload matches — additive to the existing header-based `github_event_filter`.

**Architecture:** A new provider-agnostic module (`webhook_json_path_filter.py`) wraps `jsonpath-ng.ext` with existence-match semantics, a narrow root-filter-wrap fix, and a deep-copy guard against a confirmed `jsonpath-ng` in-place-mutation bug. `GitHubWebhookSecurity` gets a thin delegator. `WebhookService._verify_github_signature` ANDs the new body filter with the existing header filter and — for both — returns `False` (2xx ACK, no dispatch) instead of raising, fixing the header filter's current non-conforming `400`. Settings-save-time validation rejects a malformed expression before persistence via the existing `validate_webhook_request` hook.

**Tech Stack:** Python, FastAPI, `jsonpath-ng` `^1.8.0` (new direct dependency, pinned — all empirical verification of match semantics, `needs_root_wrap`, and the object-field-filter mutation bug was performed against 1.8.0 specifically), pytest/pytest-mock.

**Spec:** docs/superpowers/tasks/2026-09-14-github-webhook-filters/spec.md

## Global Constraints

- Match semantics are existence-based, not truthy (`$.draft` against `{"draft": false}` matches).
- `compile_filter` and `evaluate_filter` must both use `jsonpath_ng.ext.parse()` (plain `jsonpath_ng.parse()` rejects predicate syntax).
- `evaluate_filter` never raises — malformed body, empty match set, or expression error all resolve to `False`.
- `evaluate_filter` always operates on `copy.deepcopy(body)`, for every expression shape.
- Root-wrap (`[body]`) applies only when the parsed expression is a `Filter` directly under `Root` (AST check via `needs_root_wrap`, never string-sniffing).
- Body-parsing contract: mirror `GitLabWebhookSecurity._parse_body` (`gitlab_webhook_security.py:82-104`) exactly — return the parsed value only if it `isinstance(..., dict)`, `{}` on any decode/parse failure or non-dict result. Verified in source: GitLab's helper is `return parsed if isinstance(parsed, dict) else {}` after `json.loads`.
- `jsonpath-ng` is pinned to `^1.8.0`, not left floating.
- No `codemie-ui` changes, no GitLab wiring of the new utility, no multi-filter/OR/AND builder, no changes to signature verification/rate limiting/legacy dispatch, no retroactive filtering, no Alembic migration.
- Commits follow the repository's existing convention — one commit per task, no format prescribed here.

---

### Task 1: Shared JSON-path filter utility

**Files:**
- Create: `src/codemie/triggers/bindings/webhook_json_path_filter.py`
- Test: `tests/codemie/triggers/bindings/test_webhook_json_path_filter.py`
- Modify: `pyproject.toml` (`[tool.poetry.dependencies]`, alphabetical, near `jinja2`/`langchain-anthropic` — add `jsonpath-ng = "^1.8.0"`; pinned to the version all empirical verification in this plan was performed against, not left floating on latest)

**Interfaces:**
- Produces: `compile_filter(expression: str) -> jsonpath_ng.JSONPath` (raises `ValueError` on bad syntax), `evaluate_filter(raw_payload: bytes | dict, expression: str) -> bool`, `needs_root_wrap(parsed_expr) -> bool` — the three symbols Tasks 2 and 4 import.

Test-first: yes — `tests/codemie/triggers/bindings/test_webhook_json_path_filter.py` fails on import (module doesn't exist) before any of the following exists:
- `test_evaluate_filter_bare_path_matches_false_value` — `$.draft` vs `{"draft": false}` → `True`.
- `test_evaluate_filter_root_anchored_predicate_requires_wrap` — `$[?(@.action=='opened')]` vs `{"action": "opened"}` → `True`.
- `test_evaluate_filter_array_scoped_predicate_not_wrapped` — `$.commits[?(@.id==1)]` vs `{"commits": [{"id": 1}]}` → `True`.
- `test_evaluate_filter_object_field_predicate_regression` — the confirmed `jsonpath-ng` 1.8.0 bug case from spec.md's Testing Notes: `$.pull_request[?(@.draft==false)]` against `{"pull_request": {"draft": false, "title": "x"}, ...}`. Assert **both**: (a) the call returns `False` (array-filter syntax against an object-valued field does not match, even though the condition is semantically true — this is the bug, not a feature, and must not silently regress into a `True`/match once the library is upgraded or the deepcopy guard is touched), and (b) the original input dict is byte-identical before and after the call (`json.dumps(original, sort_keys=True)` captured before, compared after) — this is the deepcopy-defense proof: without it, `body["pull_request"]` is confirmed to mutate from `{"draft": false, "title": "x"}` to `[false, "x"]` in place.
- `test_evaluate_filter_malformed_body_returns_false` — non-UTF8 / non-JSON bytes → `{}` internally, `False` overall.
- `test_evaluate_filter_non_dict_json_body_returns_false` — a syntactically valid JSON body that decodes to a list/scalar (e.g. `b"[1,2,3]"`) → treated as `{}` per the GitLab-aligned `_parse_body` contract, not passed through as a list.
- `test_evaluate_filter_no_match_returns_false`.
- `test_compile_filter_invalid_syntax_raises_value_error`.

- [ ] Run: `poetry add "jsonpath-ng@^1.8.0"` (pins to `^1.8.0` in `pyproject.toml` and updates `poetry.lock`); flag this dependency addition for `/sanity` review per repo convention.
- [ ] Write the failing tests listed above.
- [ ] Run `poetry run pytest tests/codemie/triggers/bindings/test_webhook_json_path_filter.py -v`; confirm failures (module not found).
- [ ] Implement the module:

```python
import copy
import json
from typing import Union

from jsonpath_ng import Child, Root
from jsonpath_ng.ext import parse as ext_parse
from jsonpath_ng.ext.filter import Filter

from codemie.configs import logger


def compile_filter(expression: str):
    """Parse `expression` via jsonpath_ng.ext.parse(). Raises ValueError on bad syntax."""
    try:
        return ext_parse(expression)
    except Exception as e:
        raise ValueError(f"Invalid JSON path filter expression {expression!r}: {e}") from e


def needs_root_wrap(parsed_expr) -> bool:
    """True only for a filter predicate directly under Root, e.g. `$[?(@.x=='y')]`."""
    return (
        isinstance(parsed_expr, Child)
        and isinstance(parsed_expr.left, Root)
        and isinstance(parsed_expr.right, Filter)
    )


def _parse_body(raw_payload: Union[bytes, dict]) -> dict:
    """Best-effort parse into a dict; never raises. Returns {} on any failure.

    Mirrors GitLabWebhookSecurity._parse_body's contract exactly: a decode/parse
    failure, or a syntactically valid result that isn't a dict (list, scalar),
    both resolve to {}.
    """
    if isinstance(raw_payload, dict):
        return raw_payload
    try:
        parsed = json.loads(raw_payload.decode("utf-8"))
    except Exception:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def evaluate_filter(raw_payload: Union[bytes, dict], expression: str) -> bool:
    """Existence-match `expression` against `raw_payload`. Never raises."""
    body = _parse_body(raw_payload)
    try:
        parsed_expr = compile_filter(expression)
    except ValueError:
        logger.error("Webhook JSON path filter failed to compile at evaluation time: %r", expression)
        return False

    data = copy.deepcopy(body)
    target = [data] if needs_root_wrap(parsed_expr) else data
    try:
        matches = parsed_expr.find(target)
    except Exception:
        logger.exception("Webhook JSON path filter evaluation raised for expression %r", expression)
        return False
    return len(matches) > 0
```

- [ ] Run the tests again; confirm all pass.

---

### Task 2: `GitHubWebhookSecurity` — JSON-path delegator + non-raising event-type filter

**Files:**
- Modify: `src/codemie/triggers/bindings/github_webhook_security.py`
- Test: `tests/codemie/triggers/bindings/test_github_webhook_security.py`

**Interfaces:**
- Consumes: `evaluate_filter` from Task 1.
- Produces: `GitHubWebhookSecurity.apply_json_path_filter(raw_payload: bytes, expression: str | None) -> bool`; `validate_event_type(request, allowed_events) -> bool` (changed from raise-on-mismatch to return `False`, `True` otherwise).

Test-first: yes — update `test_validate_event_type_not_allowed` (`test_github_webhook_security.py:158-169`) to assert `validate_event_type(...) is False` instead of `pytest.raises(HTTPException)`; add `test_apply_json_path_filter_no_expression_passes`, `test_apply_json_path_filter_matches`, `test_apply_json_path_filter_no_match`. Run and confirm the changed assertion fails against current code before implementing.

- [ ] Edit `validate_event_type` (`github_webhook_security.py:207-238`): replace the `raise HTTPException(...)` at line 236-238 with `return False`; add `return True` at the end (success path); keep the no-filter/missing-header early returns as `return True`. Update the docstring's `Raises:` section to `Returns: bool`.
- [ ] Add `apply_json_path_filter` classmethod: `if not expression: return True`; else `return evaluate_filter(raw_payload, expression)`. Import `evaluate_filter` from `codemie.triggers.bindings.webhook_json_path_filter`.
- [ ] Run `poetry run pytest tests/codemie/triggers/bindings/test_github_webhook_security.py -v`; confirm all pass.

---

### Task 3: Wire both filters into dispatch, AND semantics, distinct metrics

**Files:**
- Modify: `src/codemie/triggers/bindings/webhook.py`
- Test: `tests/codemie/triggers/bindings/test_webhook_github_integration.py`, `tests/codemie/triggers/bindings/test_webhook.py`

**Interfaces:**
- Consumes: `GitHubWebhookSecurity.validate_event_type` (now returns `bool`), `GitHubWebhookSecurity.apply_json_path_filter` from Task 2.

Test-first: yes — update `test_github_webhook_event_filtering` (`test_webhook_github_integration.py:148-163`) to assert a `200`/no-dispatch outcome instead of expecting `HTTPException(400)`; add `test_github_webhook_json_path_filter_no_match_acks_200`, `test_github_webhook_json_path_filter_match_dispatches`, `test_github_webhook_both_filters_and_semantics` (event filter passes, JSON-path fails → no dispatch, and vice versa) to `test_webhook_github_integration.py`; add `test_filtered_github_event_does_not_invoke_workflow` to `test_webhook.py`, mocking `invoke_workflow`/`handle_workflow` and asserting it is never scheduled when `verify_security_header` returns `False`. Run and confirm these fail first (event-filter test fails because current code raises `400`; the others fail because `GITHUB_JSON_PATH_FILTER`/AND-wiring don't exist yet).

- [ ] Add `GITHUB_JSON_PATH_FILTER = "github_json_path_filter"` to the class constants block (`webhook.py:63`, alongside `GITHUB_EVENT_FILTER`).
- [ ] Update the `_verify_github_signature` docstring (`webhook.py:284-292`): today it documents only a `True`-return and an `HTTPException` raise, and in practice a filtered-out event currently reaches that same raise path (the bug this task fixes). Rewrite `Returns:` to state three outcomes — `True` (signature valid, both configured filters pass or are unconfigured — dispatch); `False` (signature valid but the event-type filter and/or the JSON-path filter did not match — authenticated, benign filter-out, caller ACKs 200, no dispatch); and narrow `Raises:` to `HTTPException` strictly for signature verification failure (missing/invalid/tampered signature, missing secret) — filtering no longer raises.
- [ ] Edit `_verify_github_signature` (`webhook.py:302-325`): after signature verification, replace the current `validate_event_type` call with a check of its return value; if `False`, log + call `_send_verification_metric(webhook_id, setting, success=True, verification_method="github_signature", additional_attributes={"error_cause": "github_event_filter_no_match", "event_filter": event_filter})` and `return False` — no exception. `success=True` here matches the verified GitLab convention: `_verify_gitlab_token`'s filtered-out branch (`webhook.py:399-409`) also tags `success=True` on a benign filter-out, distinguishing it from the `success=False` auth-failure branch a few lines above (`webhook.py:379-389`) — a filter rejection is an expected outcome, not an error. Then, if `GITHUB_JSON_PATH_FILTER` credential is set, call `GitHubWebhookSecurity.apply_json_path_filter(raw_payload, expression)`; on `False`, same pattern with `error_cause="github_json_path_filter_no_match"` and `return False`. Only reach the existing success logging/metric/`return True` block when both checks pass (or are unconfigured).
- [ ] Run `poetry run pytest tests/codemie/triggers/bindings/test_webhook_github_integration.py tests/codemie/triggers/bindings/test_webhook.py -v`; confirm all pass, including the previously-updated event-filtering test.

---

### Task 4: Settings-save-time validation

**Files:**
- Modify: `src/codemie/service/settings/settings_request_validator.py`
- Test: `tests/codemie/service/settings/test_settings_request_validator.py` (create if absent, following the module's existing test conventions; check for an existing file first)

**Interfaces:**
- Consumes: `compile_filter` from Task 1.

Test-first: yes — `test_validate_webhook_request_rejects_invalid_json_path_filter` (a `SettingRequest` with a syntactically invalid `github_json_path_filter` value raises `ExtendedHTTPException` with a 4xx `code`), `test_validate_webhook_request_accepts_valid_json_path_filter`, `test_validate_webhook_request_allows_missing_json_path_filter` (backward compatibility — no filter configured). Confirm these fail before implementing (no such validation exists yet).

- [ ] Edit `validate_webhook_request` (`settings_request_validator.py:338-348`): after the existing `resource_type`/`resource_id`/ownership checks, extract `github_json_path_filter` the same way `SettingsService.check_webhook_unique` extracts `webhook_id` (`next((c.value for c in request.credential_values if c.key == "github_json_path_filter"), None)`); if present, call `compile_filter(expression)` inside a `try/except ValueError as e`, re-raising as `ExtendedHTTPException(code=status.HTTP_422_UNPROCESSABLE_ENTITY, message="Invalid GitHub JSON path filter", details=str(e), help="Provide a valid jsonpath-ng expression, e.g. $.pull_request.draft or $[?(@.action=='opened')].")`.
- [ ] Run `poetry run pytest tests/codemie/service/settings/test_settings_request_validator.py -v`; confirm all pass.

---

### Task 5: Documentation

**Files:**
- Modify: `docs/webhook-configuration.md`

Test-first: no — documentation only.

- [ ] Under "## GitHub Webhooks" (`docs/webhook-configuration.md:8-16`), add a "JSON Path Event Filter" subsection documenting: the `github_json_path_filter` field, that it is additive/AND'd with the existing event-type filter, existence-match semantics (`$.draft` matches `false`), the array-vs-object-field syntax distinction (`$.commits[?(@.id==1)]` for a real array field vs. `$[?(@.pull_request.draft==false)]` — never `$.pull_request[?(@.draft==false)]` — for an object-valued field, the latter being a confirmed `jsonpath-ng` 1.8.0 limitation, not just a style preference), that an invalid expression is rejected at save time, and that a non-matching payload ACKs `200` without dispatching (mirroring the GitLab MR-filter section's tone at lines 33-40).
- [ ] Add a Troubleshooting entry for "filter configured but workflow never triggers" pointing at the array-vs-object syntax distinction as the most likely cause.
