# EPMCDME-19144 Backend Slices 2-5 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans. Steps use checkbox syntax.

**Goal:** Contract re-vendor, history first page with live cursor, model picker, model recording, and Clear lifecycle for CodeMinion chats (spec.md in this dir).

**Architecture:** Add-only changes on the existing feed, turn_sender and user-session funnel. Reset is a leased, reconciler-continued procedure with an epoch fence checked at delivery. Spec decisions are binding; do not re-derive.

**Tech Stack:** Python, FastAPI, SQLModel, Alembic, pytest.

Commit per task using the repository's existing convention, ticket prefix `EPMCDME-19144`. Every task leaves the full suite green. Never hand-edit vendored files under `src/codemie/clients/codeminions_contract/`. Negative constraints honored: no share/export change, no regular-assistant Clear/model change (Task 5 regression test; Tasks 2-3 gated by assistant kind), no deletion of sandbox files/checkpoints/transcripts, no runtime repo edits, no message edit/delete/resend. New migrations go in `src/external/alembic/versions/` chained on the current head.

---

### Task 1: Vendor runtime contract 2185859

**Files:**
- Modify: `src/codemie/clients/codeminions_contract/contract.py` (generated)
- Modify: `src/codemie/clients/codeminions_contract/PIN` (generated)
- Modify: `src/codemie/clients/codeminions_contract/index.json` (generated)
- Test: `tests/codemie/clients/codeminions_contract/test_contract_pin.py`

Test-first: no — vendoring is generated; the existing PIN/drift test is the check.

- [ ] Run `make codeminions-contract CONTRACT_SRC=/Users/yanaasadchaya/orca/workspaces/epmcdme-19144-chat-parity-for-codeminions/codeminions-runtime/contract`. Confirm PIN names 2185859, then run `tests/codemie/clients/codeminions_contract` and `tests/codemie/service/codeminions`; fix only non-vendored callers that break (the change must be add-only; if not, stop with a note).

### Task 2: History first page with live cursor, state and decisions

**Files:**
- Modify: `src/codemie/service/conversation/feed_sources.py:142,204` (`ConversationState` gains `reset_epoch`; `LiveSource` Protocol gains `tail_position`)
- Modify: `src/codemie/service/conversation/assistant_turns.py:101-111` (`AssistantFeedSource.tail_position` returns None)
- Modify: `src/codemie/service/codeminions_chat/feed_minion_source.py:248-262` (`tail_position`: newest visible event seq)
- Modify: `src/codemie/service/conversation/feed_service.py:292,429-434` (one shared state builder for `/state` and `include_live`)
- Modify: `src/codemie/service/codeminions_chat/codeminion_turn_materializer.py:~350` (pass `upto` for the open entry)
- Modify: `src/codemie/rest_api/routers/conversation/retrieval.py:233` (`GET /conversations/{id}`: `include_live` query, `live` field; the handler is sync and must await the async tail read, cursor first)
- Modify: `src/codemie/rest_api/routers/conversation/events.py:94-100` (cursored attach never replays covered items)
- Modify: `src/codemie/rest_api/models/conversation.py:1379` (`ConversationResponse.live`)
- Test: `tests/codemie/service/codeminions_chat/test_history_live_first_page.py`, `tests/codemie/service/conversation/test_live_cross_tab.py`

Test-first: yes — `include_live=true` returns `live.cursor/state(reset_epoch)/decisions`; without it the response is unchanged.

- [ ] Add `tail_position(conversation, reader)` as a Protocol method on `LiveSource`. `reset_epoch` is 0 until Task 5.
- [ ] Route takes the cursor first, then loads history with the cursor seq as `upto` for the open entry. Tests: fails if read order flips; a writer appending between the reads gives no duplicate and no gap; a stream opened with `live.cursor` never resends page content or approvals and delivers later ones once, in order.
- [ ] Cross-tab test (user message, answer, approval change): measure wake-to-frame latency under 5 s and heartbeat re-scan under 15 s with the listener down 2 s (`live_wake/listener.py`). Clear is added in Task 5.

### Task 3: Model picker

Does not depend on Task 4. Session current model = `Conversation.llm_model` as written after the last successful delivery, else the start model (the effective model passed in `StartRequest.model` at the first send, which is that same stored value). A running turn keeps its own model because the stored value changes only after a later delivery succeeds.

**Files:**
- Modify: `src/codemie/service/codeminions_chat/turn_sender.py:17,257` (stop refusing `llm_model`; strict check)
- Modify: `tests/codemie/service/codeminions_chat/test_turn_sender.py:615-616` (drop `model` from the refused-parts cases; add accepted-model case)
- Modify: `src/codemie/service/assistant_service.py:141-166` (reuse resolver; other callers' fallback unchanged)
- Modify: `src/codemie/service/codeminions_chat/user_sessions.py:~538-602` (start model; `options.model` on later sends)
- Modify: `src/codemie/service/codeminions/channel/hello.py:~258,449` (store hello capabilities)
- Create: `src/codemie/service/codeminions/channel/capabilities.py` (`host_accepts(binding, kind, name)`)
- Modify: `src/codemie/rest_api/models/codeminions.py:277` (`CodeMinionsBinding` capabilities column)
- Create: `src/external/alembic/versions/<new_rev>_codeminions_binding_capabilities.py`
- Modify: `src/codemie/rest_api/models/conversation.py:1379` (`ConversationResponse.effective_model`, read-only)
- Test: `tests/codemie/service/codeminions_chat/test_turn_sender_model.py`, `tests/codemie/service/codeminions/channel/test_host_accepts.py`

Test-first: yes — disallowed/unavailable or resolver-substituted model gives 422 `model_not_allowed` before delivery and leaves `Conversation.llm_model` unchanged.

- [ ] Effective model = request, else stored, else assistant default via user override then project policy; resolved != requested or not allowed gives 422; stored pick re-checked every send; the canonical resolved id is sent.
- [ ] Write `Conversation.llm_model` only after claim and delivery succeed (column update, not whole-row).
- [ ] A differing effective model gets `options: {"model": ...}` on `session.agent`/`session.message` only if `host_accepts(binding, "options", "model")`, else 422 `model_switch_unsupported`, pick unchanged. Tests: first send start model, switch advertised and not, running turn, `effective_model` after reload.

### Task 4: Model recording on turn_end

**Files:**
- Modify: `src/codemie/service/codeminions_chat/turn_end.py:~370` and `_record_turn` (write `turn_models`)
- Modify: `src/codemie/rest_api/models/conversation.py:~315` (keep `turn_models` through history field stripping)
- Test: `tests/codemie/service/codeminions_chat/test_turn_end_model.py`

Test-first: yes — `agent.turn_end` with `model` stores `turn_models[turn_id]` on the Assistant entry (under the same lock as `turn_ids`) and `send_turn_end_metrics` gets that `llm_model`, not `assistant.llm_model_type`.

- [ ] Null payload model falls back to `Conversation.llm_model` (Task 3), then the assistant default. Test the stripping survival and the fallback chain.
- [ ] Message the feature coordinator (orca session 784c20b1-55a7-4173-8044-f2b78aa4c5e7) with the default field name `turn_models` for EPMCDME-19130 before finishing.

### Task 5: Clear lifecycle

**Files:**
- Create: `src/codemie/service/codeminions_chat/reset.py` (reset procedure, lease, deadline)
- Create: `src/external/alembic/versions/<new_rev>_codeminions_chat_reset.py` (conversation `reset_epoch`, `reset_state`, lease owner and expiry; session pending-reset marker and reset seq)
- Modify: `src/codemie/rest_api/models/conversation.py` (reset columns on the conversation model)
- Modify: `src/codemie/repository/codeminions_session_repository.py` and `src/codemie/rest_api/models/codeminions.py` (session-row marker and reset seq)
- Modify: `src/codemie/rest_api/routers/conversation/history.py:87` (DELETE branches via the `turn_senders` registry `reset` entry; other kinds call `clear_conversation_history` unchanged)
- Modify: `src/codemie/service/codeminions_chat/user_sessions.py` (fence at delivery for message, answer, stop, continue, resume; wake paths skip while marked)
- Modify: `src/codemie/service/codeminions/approvals.py:260` and `approval_notice.py` (close open approvals and questions; reuse an existing closed-by-revoke state if present, else `stale_after_reset`)
- Modify: `src/codemie/service/codeminions/channel/outbox.py:65-73`, `channel/delivery.py:105-121`, `sessions/replace.py:323-337` (agent id from binding and `reset_epoch`)
- Modify: `src/codemie/service/codeminions/sessions/reconcile.py:194` (step continuing an expired-lease reset)
- Modify: `src/codemie/service/codeminions_chat/feed_minion_source.py` (`max(position, reset_seq)`; cursorless after `reset_seq`; wake key and `reset_epoch` in state)
- Modify: `src/codemie/service/codeminions_chat/turn_end.py` (skip history write for entries no longer in history)
- Modify: `src/codemie/configs/config.py:174` (total reset deadline setting, under the ingress timeout)
- Test: `tests/codemie/service/codeminions_chat/test_reset_*.py`, regular-assistant Clear regression test, extend `tests/codemie/service/conversation/test_live_cross_tab.py`

Test-first: yes — Clear on a CodeMinion chat empties history and sends `session.reset` (live and sleeping, after wake, before any message); regular assistant Clear unchanged.

- [ ] Each marker and history write is its own `FOR UPDATE` transaction on named columns. Order: set marker and bump epoch; stop and wait for `agent.turn_end`; close approvals and questions; tombstone-empty history; `session.reset` then `session.reset.done` (`busy` retried within the deadline); clear marker. Failed step keeps marker, 500 `reset_failed`; finished reset repeated is 200.
- [ ] Lease: owner retry continues, other caller 409 `reset_in_progress`; DELETE while marked accepted (no-op step). Send waits a bounded time then 409 `reset_in_progress`. Acting on a pre-reset approval or question is 409 `stale_after_reset` from any tab.
- [ ] Post-reset `session.agent` id differs by epoch and is not dropped as foreign; replace keeps the epoch; carries `options.model` when different and advertised. Next message starts a new agent session in the same sandbox.
- [ ] Tests: abandoned reset finished by the reconciler; failed step; running turn; sleeping session; old cursor does not replay cleared frames; connected tab sees `reset_epoch` change; share link returns only post-reset history, workspace-registered files still download, a file referenced only by a cleared message is denied.
