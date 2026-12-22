# EPMCDME-19144 backend slices 2-5: history stream, model picker, model recording, Clear

Scope: codemie only. Share/export (AC2-AC5) is committed (f2604c6815, 8af9782770, 2ea98a1750) and not respecified. Starters need no backend change. Runtime contract is commit 2185859, vendored with `make codeminions-contract CONTRACT_SRC=<runtime>/contract` (never hand-edited). Base includes EPMCDME-18557.

Contract facts: `session.reset` is the only step that makes the host forget the agent session; `session.resume {transcript: null}` does not forget (the host loads the recorded agent session from the sandbox, runtime `handler.py:1160-1171`). A refused reset is `busy` (retryable) or, after stop, `stopped`.

## 1. History first page and stream (AC8-AC10)

The open turn's saved content is already in the history entries (the materializer expands up to the newest event). The gap is that the UI attaches `/events` with no cursor, which restarts at the open turn (`events.py:100`), and that pending approvals and state arrive only through the stream.

- New optional query `include_live` (default false, response unchanged). When true the response gets `live` (null otherwise):
  - `live.cursor`: a feed cursor (`encode_cursor`) valid for `/events` `cursor`/`Last-Event-ID`.
  - `live.state`: `ConversationState` as `/state` returns it, plus `reset_epoch`. The cursor carries its marker, so the stream does not resend it.
  - `live.decisions`: the open `DecisionFeedItem`s (approvals, agent questions). The cursor carries their ids and marker.
- New `LiveSource.tail_position(conversation, reader)`: the minion source returns the newest visible event seq, the assistant source None. `/state` and `include_live` share one builder on it.
- The route takes the cursor first, then loads history passing the cursor seq as `upto` for the open entry (the materializer already takes an upper bound), so history and stream do not overlap. A test fails if the read order flips, and one with a writer appending between the reads.
- `/events` with a cursor never replays what the cursor covers.
- Cross-tab (AC10), recorded: a cross-instance mechanism exists (commit wake keys relayed by PostgreSQL LISTEN/NOTIFY, `live_wake/listener.py`); a down listener ends streams with `resync` and 503 `Retry-After: 2`. Proposed bound: 5 s on a delivered wake, 15 s after reconnect or a lost NOTIFY (heartbeat re-scan). The test covers a user message, an answer, an approval change, and Clear (section 4), measures wake-to-frame latency and the re-scan interval with the listener down for 2 s. Not verified live: two pods.

## 2. Model picker (AC6, AC7)

- Same fields as a regular assistant: `llm_model` in the send request, stored on the existing `Conversation.llm_model`. `turn_sender` stops refusing a model (`turn_sender.py:17`); other unsupported parts still 422.
- Effective model: request `llm_model`, else `Conversation.llm_model`, else assistant default, resolved through user override then project policy (`assistant_service.py:141-166`). The check is strict: a resolved model different from the requested one, or not allowed or available, fails the send 422 `model_not_allowed` before delivery. Never substituted. A stored pick is re-checked on every send. The canonical resolved id is what is sent.
- `Conversation.llm_model` is written only after the claim and delivery succeed; a send refused with `model_not_allowed` or `model_switch_unsupported` leaves the stored pick unchanged.
- Read model: `ConversationResponse.effective_model` (read-only), the model the next turn would use.
- Delivery: a first send starts the session with the effective model in `StartRequest.model` (`user_sessions.py:602`). A later send whose effective model differs from the session's current one (last `agent.turn_end.model`, else start model; a running turn keeps its own) carries `options: {"model": ...}` on `session.agent`/`session.message` only when the host advertises `model`, read through one `host_accepts(binding, kind, name)` over the binding's stored `hello` capabilities (extending where `supports_files` is stored; the column is added in the migration). Not advertised: 422 `model_switch_unsupported`.

## 3. Model recording (AC7)

On `agent.turn_end` the payload `model` is stored as `turn_models` (turn id to model) on the Assistant history entry, where `turn_end.py:_record_turn` writes `turn_ids`, and passed as `llm_model` to `send_turn_end_metrics` (`turn_end.py:370`) instead of `assistant.llm_model_type`. Null falls back to the session's last known model, then the assistant default. `turn_models` survives the history field stripping (`conversation.py:315`). The field EPMCDME-19130 reads is unconfirmed; this is the default, sent to the feature coordinator before finishing.

## 4. Clear Chat for CodeMinion chats (AC11-AC14)

`DELETE /v1/conversations/{id}/history` keeps one route. The CodeMinion branch is a `reset` entry in the per-kind `turn_senders` registry; other assistants run `clear_conversation_history` unchanged (regression test).

- State: the reset is per session, so it lives on the session row (`codeminions_sessions`): `reset_epoch`, the phase (`marked`, `host_owed`, `agent_due`), the lease (owner id, expiry) and the reset event seq. The conversation row holds none of it; the conversation-facing `reset_epoch` is read from the session into `live.state`. New migration. Every marker and history write is its own `FOR UPDATE` transaction updating columns, never a whole-row `update()`.
- Deadline: a total reset deadline setting (sum of the step budgets, under the ingress timeout). A reconciler step continues a reset whose lease expired, so an abandoned reset (pod death, client abort) finishes without a user action. A retry by the lease owner continues; another caller gets 409 `reset_in_progress`. DELETE while the marker is set is accepted and the reset step is a no-op.
- Fence: enforced in `CodeMinionUserSessions` (message, answer, stop, continue, resume) and in the decide/approval layer, comparing the captured `reset_epoch` and state under the row lock at delivery. Wake paths skip while the marker is set. A send during a reset waits up to a bounded time, then 409 `reset_in_progress`. Approvals and questions open before the reset are closed by it; acting on one is 409 `stale_after_reset`, from any tab (reuse an existing closed-by-revoke approval state if there is one). The end-of-turn history write skips entries no longer in history.
- Order: set marker and bump epoch; stop the running turn and wait for `agent.turn_end`; close pending approvals and questions; empty history by the existing tombstone path; send `session.reset` and wait for `session.reset.done` (live host at once; sleeping session after wake, before any message; `busy` retried within the deadline); clear the marker. A failed step keeps the marker and returns 500 `reset_failed`; success is 200; repeating a finished reset is 200.
- Agent identity: the post-reset `session.agent` id derives from (binding, `reset_epoch`) in `outbox.agent_message_id`, `delivery.foreign_agent_row` and `replace._bind_write`, so the second `session.agent` is not dropped as foreign and a lost-path replace keeps the epoch. It carries `options.model` when the effective model differs and is advertised. Old checkpoints and runtime transcript rows are untouched; restore starts the agent through `session.reset`, not by a transcript tag.
- Feed: a cursored attach starts at `max(position, reset_seq)`, a cursorless one after `reset_seq`. The reset marks the session wake key and `live.state.reset_epoch` changes, so connected tabs refetch history.
- Share: token stays; the share read returns only post-reset history. Workspace-registered files stay downloadable by the slice 1 rules.

## Acceptance criteria

1. `include_live=true` returns `live.cursor`, `live.state` (with `reset_epoch`) and `live.decisions` with the first page; without it the response is unchanged. (AC8, AC9)
2. A stream opened with `live.cursor` never re-sends content or approvals the page held, and delivers later ones once, in order. (AC8, AC9)
3. A second reader gets a sent prompt, an answer, an approval change and a Clear through the feed, across instances; 5 s on a delivered wake, 15 s after reconnect. (AC10)
4. A disallowed or unavailable model gets 422 `model_not_allowed`, no substitution, stored pick unchanged; an allowed pick applies from the next turn and shows in `effective_model` after reload. (AC6)
5. A model change between turns reaches the host as `options.model` only when advertised, else 422 `model_switch_unsupported` with the stored pick unchanged; a running turn keeps its model. (AC7)
6. The turn's effective model is stored in `turn_models` and used as the metrics `llm_model`. (AC7)
7. Clear on a CodeMinion chat empties history and the agent forgets via `session.reset`, live or sleeping; files stay; a regular assistant's Clear is unchanged. (AC11)
8. After Clear the next message starts a new agent session on the current model in the same sandbox, and is not dropped. (AC12)
9. After Clear the share link works with post-reset history only; workspace-registered files stay downloadable; a file referenced only by a cleared message is denied through the link. (AC13)
10. Pending approvals and questions, a running turn, a send, a sleeping session, an abandoned reset and a failed reset give 409 `reset_in_progress`, 409 `stale_after_reset` or retryable 500 `reset_failed`, with one consistent chat state; an abandoned reset is continued by the reconciler. (AC14)

## Non-goals

- No share/export changes (slice 1), no new share or export routes.
- No change to a regular assistant's Clear or model handling.
- No deletion of sandbox files, checkpoints or transcripts on Clear.
- No raw transcript export, new activity panel, analytics changes beyond the model field, quota or sign-in changes.
- No editing, deleting, resending or regenerating messages.
- No change to the runtime repo or to vendored contract files; backend channel code (outbox, delivery, replace, hello) is in scope.

## Decisions

- `live` on the existing `GET /conversations/{id}` behind `include_live` over a new route.
- Cursor read first and passed as `upto` to the open entry over `frame_id` dedupe of an overlap.
- Cross-tab bound of 5 s on a delivered wake and 15 s after reconnect over a longer bound.
- Pick stored on the existing `Conversation.llm_model`, written after delivery succeeds, over writing it at acceptance.
- Strict check with 422 `model_not_allowed` over the resolver's fallback.
- `options.model` only when the model differs and the host advertises it, else 422 `model_switch_unsupported`.
- Hello capabilities read through one `host_accepts` over a further per-capability column.
- `turn_models` per turn on the history entry over one model field.
- `session.reset` as the only forgetting step, live and sleeping, over `session.resume` with a null transcript.
- Reset marker and seq on the session row, epoch, state and lease on the conversation row, over the binding.
- Post-reset `session.agent` id derived from (binding, `reset_epoch`) over one id per binding.
- Reset lease plus reconciler continuation and a total deadline setting over a request-bound saga.
- Fence in `CodeMinionUserSessions` and the decide layer, checked at delivery, over a route list.
- Single DELETE route, branching through the `turn_senders` registry.
- 500 `reset_failed`, 409 `reset_in_progress`, 409 `stale_after_reset`.
- Bounded send wait during a reset over an immediate 409.
- Cursored feed attach starts at `max(position, reset_seq)` over replaying cleared frames.

## Risks

- Not verified live: delayed-stream reload, two pods, two-account share, real sandbox reset, host behavior of `session.agent` after `session.reset.done`.
- The field EPMCDME-19130 reads for the model is unconfirmed.
- A user message from another tab producing a feed frame is unverified until the section 1 test runs.
- The total reset deadline value is not chosen; it must fit under the ingress timeout while a stop waits for the step to end.
- The migration and the files of 18557 overlap; re-vendor the contract and PIN on the current base.
