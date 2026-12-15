# Webhook Configuration Guide

## Supported Providers

- GitHub
- GitLab

## GitHub Webhooks

1. GitHub repository → Settings → Webhooks.
2. Payload URL: `https://<your-codemie-host>/v1/webhooks/{webhook_id}`.
3. Secret: generate a secret in CodeMie settings and paste it into GitHub.
4. Optional **GitHub Event Filter**: comma-separated event types, e.g. `pull_request,push`.

Security: GitHub signs each delivery with HMAC-SHA256 (SHA-1 fallback for legacy),
sent in `X-Hub-Signature-256`. CodeMie verifies the signature against the stored secret.

### JSON Path Event Filter

Set **GitHub JSON Path Filter** (`github_json_path_filter`) to a
[jsonpath-ng](https://github.com/h2non/jsonpath-ng) expression evaluated against the
parsed request body. It is additive to, and AND'd with, the **GitHub Event Filter** above:
both must pass (or be unconfigured) for the workflow to run. Leaving it empty runs on every
payload that passes the event-type filter (default behavior).

Matching is **existence-based, not truthy** — the expression only needs to find at least
one node, so `$.draft` matches a payload containing `{"draft": false}` (the key exists,
regardless of its value).

**Array field vs. object field — this distinction matters:**

- `$.commits[?(@.id==1)]` — correct for a real array field (`commits` is a list): the
  `[?(...)]` predicate filters the array's elements.
- `$[?(@.pull_request.draft==false)]` — correct for an object-valued field
  (`pull_request` is a single object, not a list): anchor the predicate at the root and
  reference the field by dot-path inside the condition.
- `$.pull_request[?(@.draft==false)]` — **do not use this form.** Applying array-filter
  syntax directly to an object-valued field is a confirmed limitation of the underlying
  `jsonpath-ng` 1.8.0 library, not just a style preference: it silently returns no match
  even when the condition is semantically true, so the filter behaves as if it always
  rejects the payload.

An invalid expression is rejected at save time (`422`) before it can be persisted. At
invocation time, a payload that does not match is acknowledged with `200`
(`Webhook received, event filtered out`) and the workflow is not run. (The event-type
filter is unchanged: a delivery whose event type is not allowed is still rejected with `400`.)

A payload too large to safely evaluate (well above what a real GitHub delivery ever
sends, including the ~3x growth GitHub's own form-urlencoded delivery format can add) is
treated as **not matching** and is acknowledged with `200` without running the workflow
(fail-closed): the size guard bounds evaluation cost, and a delivery the filter never
evaluated must not bypass it.

## GitLab Webhooks

1. GitLab project → Settings → Webhooks.
2. URL: `https://<your-codemie-host>/v1/webhooks/{webhook_id}`.
3. **Secret token**: generate a token in CodeMie (`GitLab Webhook Secret Token`) and paste
   the same value into GitLab's "Secret token" field.
4. Trigger: enable **Merge request events**.

### Security model (important)

GitLab does **not** sign the payload. It sends the configured secret token *verbatim*
in the `X-Gitlab-Token` header. CodeMie verifies it with a constant-time comparison
against the stored `GitLab Webhook Secret Token`. (This differs from GitHub, which sends
an HMAC signature.) Always use HTTPS so the plaintext token is not exposed in transit.

### MR event filtering

Set **GitLab MR Event Filter** to a comma-separated list of merge-request actions. Only
those actions trigger the workflow; every other MR action is acknowledged with `200`
(`Webhook received, event filtered out`) and does not run. The ACK is deliberate: GitLab
auto-disables a webhook after repeated non-2xx responses, so a filtered event must not
look like a failure. Leaving the filter empty triggers on **all** MR actions (default
behavior).

The action is read from `object_attributes.action`, which is where GitLab puts it (a real
`Merge Request Hook` payload has no top-level `action` key); a top-level `action` is still
honored as a fallback for custom webhook templates.

Supported actions:

- `open` — merge request created
- `close` — merge request closed
- `merge` — merge request merged
- `update` — merge request updated (commits, description, etc.)
- `reopen` — merge request reopened
- `approved` — approval added
- `unapproved` — approval removed

Examples:

- `open` — only on creation.
- `merge` — only when merged.
- `open,merge,reopen` — on creation, merge, or reopen.

## Troubleshooting

- **401 Invalid GitLab token** — the `X-Gitlab-Token` sent by GitLab does not match the
  stored `GitLab Webhook Secret Token`. Re-copy the token into both places (no extra spaces).
- **200 `Webhook received, event filtered out`** — the MR action is not in your filter, so
  the delivery was acknowledged without running the resource. Add the action to **GitLab MR
  Event Filter**, or clear the filter to allow all actions.
- **Workflow not triggering** — confirm the webhook is enabled, the token matches, and the
  MR action is within the filter. Check CodeMie logs for the delivery and verification result.
- **GitHub JSON Path Filter configured but the workflow never triggers** — the most likely
  cause is array-filter syntax applied to an object-valued field, e.g.
  `$.pull_request[?(@.draft==false)]`. This is a confirmed `jsonpath-ng` limitation: it
  silently matches nothing. Rewrite as a root-anchored predicate instead —
  `$[?(@.pull_request.draft==false)]` — or target a genuine array field with
  `$.commits[?(@.id==1)]`. See the JSON Path Event Filter section above.
