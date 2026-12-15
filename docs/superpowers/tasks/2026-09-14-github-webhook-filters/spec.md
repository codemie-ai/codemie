# Spec: GitHub Webhook JSON-Path Event Filtering (EPMCDME-13797)

## Problem

GitHub webhook triggers can only be filtered by event *type* (`X-GitHub-Event`
header, `github_event_filter`). Users cannot filter on webhook *body* content
(e.g. `action == "opened"`, a label, a branch name), so every matching event
type creates a workflow execution — a major contributor to the workflow
execution table's growth (~8 GB, 500+ executions/day) in large monorepos.

## Approach

Add a second, additive GitHub filter — a JSON-path/predicate expression
evaluated against the parsed webhook body — following the shape
`GitLabWebhookSecurity.apply_mr_action_filter` already established
(`src/codemie/triggers/bindings/gitlab_webhook_security.py`), but implemented
as a provider-agnostic utility so GitLab/future providers can adopt the same
mechanism later without a parallel implementation.

**New shared utility** — `src/codemie/triggers/bindings/webhook_json_path_filter.py`:

```python
def compile_filter(expression: str) -> jsonpath_ng.JSONPath:
    """Parse `expression` via jsonpath_ng.ext.parse(). Raises ValueError on
    bad syntax."""

def evaluate_filter(raw_payload: bytes | dict, expression: str) -> bool:
    """Parse body (never raises), evaluate expression, return True iff the
    expression resolves to at least one match — EXISTENCE match, not truthy
    match. A resolved value of False, 0, "", or null still counts as a
    match; only a genuinely absent/unresolvable path is a non-match. E.g.
    `$.draft` against `{"draft": false}` matches. Returns False on parse
    failure, a genuinely empty match set, or (defensively) an expression
    syntax error that slipped past save-time validation."""
```

`jsonpath-ng` is added as a new direct Poetry dependency (full JSONPath:
wildcards, array indexing, predicates) — flag this dependency addition for
`/sanity` review per repo convention; no further justification lives here.

**Implementation notes** (from empirical spikes; code discarded, findings
retained here so they aren't re-litigated during implementation):

- Use `jsonpath_ng.ext.parse()`, not plain `jsonpath_ng.parse()`. Plain
  `jsonpath-ng` raises a lexer error on `==`/filter syntax entirely, so any
  predicate expression (e.g. `$[?(@.action=='opened')]`) requires the `.ext`
  parser. Both `compile_filter` (save-time validation) and `evaluate_filter`
  must use the same `.ext` parser, or a save-time-valid expression can fail
  at evaluation time.
- **The `[body]`-wrap requirement is narrow, not blanket: it applies only to
  root-anchored filter predicates.** A filter sitting directly under Root —
  `$[?(@.action=='opened')]`, i.e. nothing between `$` and `[?` — silently
  returns `[]` when evaluated against the raw body even if the condition is
  true, and must be evaluated against `[body]` instead. Every other shape
  must evaluate against the **raw**, unwrapped body — wrapping them also
  produces a silent empty match on a true condition: array-scoped filters
  (`$.commits[?(@.id==1)]` — a real, expected use case, e.g. "any commit
  matching a condition"), bare paths (`$.draft`), wildcards
  (`$.pull_request.*`), and recursive descent (`$..draft`) are all
  unwrapped. Detect the root-anchored-filter case structurally (AST shape),
  not by string-sniffing the expression text:

  ```python
  from jsonpath_ng import Root, Child
  from jsonpath_ng.ext.filter import Filter

  def needs_root_wrap(parsed_expr) -> bool:
      return (
          isinstance(parsed_expr, Child)
          and isinstance(parsed_expr.left, Root)
          and isinstance(parsed_expr.right, Filter)
      )

  data = [raw_payload] if needs_root_wrap(parsed_expr) else raw_payload
  matches = parsed_expr.find(data)
  ```

  This is the same silent-drop defect class the EPMCDME-8384 follow-up hit;
  getting the wrap condition wrong in either direction (too broad or too
  narrow) silently breaks a plausible filter shape while still returning 2xx,
  so `evaluate_filter` must apply `needs_root_wrap` (or equivalent AST-based
  detection) rather than any blanket wrap/no-wrap rule.
- **Always evaluate against `copy.deepcopy(body)`, never the live parsed
  body object — for every expression shape, not only the risky one.** This
  is a deliberate defensive choice, not a "just in case" note: a confirmed
  `jsonpath-ng` bug corrupts the input in place for `$.<object-field>[?(...)]`
  filters — a `[?(...)]` predicate applied to a field whose value is a JSON
  *object* rather than an array (e.g. `$.pull_request[?(@.draft==false)]`,
  `$.repository[?(@.private==false)]`) both (a) silently mismatches even when
  the condition is true, and (b) rewrites that nested object into a list of
  its values in place (confirmed: `body["pull_request"]` went from
  `{"draft": false, "title": "x"}` to `[false, "x"]`). Array-scoped filters
  on genuine arrays and root-anchored filters with a full dotted path inside
  the predicate do not corrupt their input when isolated correctly — but
  rather than fully enumerate and forbid every unsafe expression shape,
  `evaluate_filter` always operates on a deep copy, closing off this entire
  mutation-risk class (including any other `jsonpath-ng` quirk not yet
  found) at negligible cost for webhook-sized payloads.
- **Guidance for writing filter expressions**: `$.<field>[?(...)]` is only
  safe and correct when `<field>` is a genuine JSON array in the actual
  payload (e.g. `commits`, `labels`). For an object-valued field
  (`pull_request`, `repository`, `sender`, etc.), the predicate must instead
  live inside a root-anchored expression with a full dotted path, e.g.
  `$[?(@.pull_request.draft==false)]` — never
  `$.pull_request[?(@.draft==false)]`. This distinction should be called out
  in `docs/webhook-configuration.md`'s filter-syntax examples, not just here.

**GitHubWebhookSecurity** (`github_webhook_security.py`) gets
`apply_json_path_filter(raw_payload, expression) -> bool`, delegating to
`evaluate_filter`.

**`webhook.py::_verify_github_signature`** (currently line 281): after
signature verification, both filters are evaluated in AND: the existing
header event-type filter and the new body JSON-path filter (each only if its
credential field is configured). Any configured filter failing to match means
"benign filter-out" → the method returns `False` (ACK 200), **not** an
exception. This also changes the *existing* event-type filter's current
behavior, which today raises `HTTPException(400)` on a filtered-out event —
that raise is removed and replaced with the same `False`/200 outcome used
elsewhere, so GitHub cannot auto-deactivate the endpoint over routine
filtering (the documented convention in
`.ai-run/guides/integration/external-services.md`).

**New credential field**: `github_json_path_filter` (optional string, JSONB
`credential_values`, no migration — same storage convention as
`github_event_filter`/`gitlab_event_filter`).

**Settings-save-time validation**: `SettingsService.create_setting` /
`update_settings` (`src/codemie/service/settings/settings.py`) call
`compile_filter` when `github_json_path_filter` is present and reject the
save with a 4xx error and a clear message on a `ValueError`. This sits
alongside the existing `check_webhook_unique` validation; exact hook
placement is a plan-stage decision, not prescribed here.

**Metrics**: the JSON-path filter's rejection path tags a distinct
`error_cause` (e.g. `github_json_path_filter_no_match`) via
`WebhookMonitoringService`, kept separate from auth-failure causes, per the
existing `gitlab_token_filtered` precedent at `webhook.py:398`.

## Acceptance Criteria

- A webhook `Settings` row can store an optional `github_json_path_filter`
  expression alongside the existing `github_event_filter`.
- On webhook receipt, if `github_json_path_filter` is set, the platform
  evaluates it against the parsed request body before any workflow execution
  is created; a non-match returns HTTP 2xx and creates no execution.
- Match semantics are existence-based: the expression matches if it resolves
  to at least one value, including a resolved `false`/`0`/`""`/`null` — only
  a genuinely absent/unresolvable path is a non-match (e.g. `$.draft` against
  `{"draft": false}` matches; the AC is *not* "truthy value match").
- If `github_event_filter` is also set, both filters must pass (AND) to
  dispatch.
- If neither filter is set, behavior is unchanged from today.
- An invalid `github_json_path_filter` expression is rejected at
  settings-save time with a 4xx response and a clear error message; it is
  never persisted.
- A malformed/unparseable request body, or an expression that legitimately
  finds no match, is treated as "filtered out" (2xx, no dispatch) — never a
  4xx/5xx.
- The existing GitHub header event-type filter's filtered-out path also
  returns 2xx (no longer raises 400), for consistency with the new filter
  and the documented "benign filtering ACKs 2xx" convention.
- Filtered-out events are distinguishable from auth failures in webhook
  monitoring metrics.
- `docs/webhook-configuration.md` documents the new field, its syntax, and
  its interaction with `github_event_filter`.
- Existing GitLab filtering and GitHub signature verification behavior are
  unaffected.

## Non-Goals

- No `codemie-ui` changes. Frontend field, client-side validation, and any
  UI affordances for entering/testing the expression are a separate,
  out-of-scope follow-up in the `codemie-ui` repository.
- No GitLab wiring for the new shared filter utility — GitLab keeps its
  existing `apply_mr_action_filter` unchanged in this ticket; only the
  utility itself is written generically.
- No support for multiple discrete filter fields or an OR/AND rule builder —
  one JSON-path/predicate expression per webhook, expressing compound logic
  via `jsonpath-ng`'s own syntax.
- No change to signature verification, rate limiting, or the legacy/no-
  security dispatch branches in `verify_security_header`.
- No retroactive filtering or backfill of already-created workflow
  executions.
- No Alembic migration — the new field is a JSONB `credential_values` key.

## Testing Notes

Extend `tests/codemie/triggers/bindings/{test_webhook.py,
test_webhook_github_integration.py, test_github_webhook_security.py,
conftest.py}` with: match / non-match / malformed-body / invalid-expression-
rejected-at-save / empty-filter-backward-compatible cases, plus an explicit
test that a filtered-out event does not trigger `invoke_workflow` (currently
an uncovered path). Cover all three expression shapes that exercise
different branches of `evaluate_filter`'s wrap logic: a bare-path existence
case (e.g. `$.draft` matching against a body where `draft` is `false`), a
root-anchored filter-predicate case (e.g. `$[?(@.action=='opened')]`,
requiring the `[body]` wrap), and an array-scoped filter-predicate case
(e.g. `$.commits[?(@.id==...)]`, which must NOT be wrapped) — the last of
these specifically guards against re-introducing a blanket wrap rule that
would silently break array-scoped filters. Additionally, add a case for a
filter predicate applied to an object-valued (non-array) nested field — e.g.
`$.pull_request[?(@.draft==false)]` — asserting (a) evaluation does not
throw, and (b) after evaluation, the original object passed into the
evaluator function is byte-identical to before the call, independent of
whatever the filter itself resolves to; this is the case that would have
caught the `deepcopy` requirement, since this exact shape is confirmed to
corrupt an unprotected input in place. Per the EPMCDME-8384 lesson (wrong
payload-level read passed 111 tests because fixtures shared the same wrong
assumption), new GitHub payload fixtures must reflect real/verified GitHub
delivery shapes (`pull_request.action`, `repository.full_name`, etc.), not
assumed structure.
