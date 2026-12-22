# Verification scenarios — EPMCDME-19144

10 scenarios

| ID | Title | Priority | Layer | Covers |
|---|---|---|---|---|
| EPMCDME-19144_TC_001 | First page with include_live returns live cursor, state and decisions; default response unchanged | P1 | e2e_api | AC1 |
| EPMCDME-19144_TC_002 | Stream opened with live.cursor does not resend page content or approvals | P1 | e2e_api | AC2 |
| EPMCDME-19144_TC_003 | Second reader receives prompt, answer, approval change and Clear through the feed | P1 | e2e_api | AC3 |
| EPMCDME-19144_TC_004 | Disallowed model gets 422 model_not_allowed and stored pick is unchanged | P1 | e2e_api | AC4 |
| EPMCDME-19144_TC_005 | Model change reaches the host as options.model only when advertised | P2 | e2e_api | AC5 |
| EPMCDME-19144_TC_006 | agent.turn_end stores turn_models and passes it as the metrics llm_model | P2 | e2e_db | AC6 |
| EPMCDME-19144_TC_007 | Clear empties history, host forgets via session.reset and the next message starts a new agent session | P1 | e2e_api | AC7, AC8 |
| EPMCDME-19144_TC_008 | Clear of a regular assistant chat is unchanged | P1 | e2e_api | AC7 |
| EPMCDME-19144_TC_009 | After Clear the share link serves post-reset history only and denies files of cleared messages | P2 | e2e_api | AC9 |
| EPMCDME-19144_TC_010 | Clear races return 409 reset_in_progress, 409 stale_after_reset or retryable 500 reset_failed with a consistent state | P1 | e2e_api | AC10 |

### EPMCDME-19144_TC_001 — First page with include_live returns live cursor, state and decisions; default response unchanged

**Preconditions**

- a CodeMinion chat with an open turn and a pending approval
- test account in the owner role

1. GET the conversation without include_live → response has no live data (live is null)
2. GET the conversation with include_live=true → live.cursor, live.state with reset_epoch and live.decisions are present

- Verification: compare both responses and the live fields
- Disposition: automate — critical path of the feature

### EPMCDME-19144_TC_002 — Stream opened with live.cursor does not resend page content or approvals

**Preconditions**

- a CodeMinion chat with an open turn
- a pending approval

1. fetch the first page with include_live=true → cursor returned
2. open the events stream with that cursor → no frame repeats page content or the approval; later events arrive once, in order

- Verification: assert the frame ids against the page content
- Disposition: automate — critical path of the feature

### EPMCDME-19144_TC_003 — Second reader receives prompt, answer, approval change and Clear through the feed

**Preconditions**

- two readers on one CodeMinion chat

1. reader A sends a prompt, answers a question, changes an approval, then clears → reader B's stream carries a frame for each within 5 s of a delivered wake

- Verification: measure wake-to-frame latency per event
- Disposition: automate — critical path of the feature

### EPMCDME-19144_TC_004 — Disallowed model gets 422 model_not_allowed and stored pick is unchanged

**Preconditions**

- a CodeMinion chat with a stored model pick

1. send a message with a disallowed llm_model → 422 model_not_allowed, nothing delivered
2. read the conversation → llm_model and effective_model unchanged
3. send with an allowed model and reload → effective_model shows the allowed pick

- Verification: assert status code, error code and stored pick
- Disposition: automate — critical path of the feature

### EPMCDME-19144_TC_005 — Model change reaches the host as options.model only when advertised

**Preconditions**

- one host advertising model and one not advertising it (fake host)

1. send with a changed model to the advertising host → session message carries options.model
2. send the same to the non-advertising host → 422 model_switch_unsupported, stored pick unchanged

- Verification: inspect the recorded host messages
- Disposition: automate — edge case of the feature

### EPMCDME-19144_TC_006 — agent.turn_end stores turn_models and passes it as the metrics llm_model

**Preconditions**

- a finished turn reported by a fake host with model set

1. deliver agent.turn_end with a model → the history entry holds turn_models for the turn id
2. read the sent metrics → llm_model equals the turn model

- Verification: read back the history entry and the metrics call
- Disposition: automate — edge case of the feature

### EPMCDME-19144_TC_007 — Clear empties history, host forgets via session.reset and the next message starts a new agent session

**Preconditions**

- a CodeMinion chat with history, live and sleeping variants (fake host)

1. DELETE the conversation history → 200, history empty, session.reset sent and session.reset.done awaited
2. send a new message → message delivered with a new agent id on the current model, not dropped

- Verification: assert history, reset message and second session.agent id
- Disposition: automate — critical path of the feature

### EPMCDME-19144_TC_008 — Clear of a regular assistant chat is unchanged

**Preconditions**

- a regular assistant conversation with history

1. DELETE the conversation history → history cleared as before, no reset state touched

- Verification: compare with the existing clear behavior
- Disposition: automate — critical path of the feature

### EPMCDME-19144_TC_009 — After Clear the share link serves post-reset history only and denies files of cleared messages

**Preconditions**

- a shared CodeMinion chat with a workspace-registered file and a file referenced only by a cleared message

1. clear the chat and read through the share link → only post-reset history is returned
2. download both files through the link → registered file downloads, the cleared-only file is denied

- Verification: assert statuses of the share read and the downloads
- Disposition: automate — edge case of the feature

### EPMCDME-19144_TC_010 — Clear races return 409 reset_in_progress, 409 stale_after_reset or retryable 500 reset_failed with a consistent state

**Preconditions**

- a pending approval, a running turn and a held reset lease

1. send during a reset → 409 reset_in_progress after the bounded wait
2. act on an approval opened before the reset → 409 stale_after_reset
3. fail a reset step → 500 reset_failed, marker kept, retry returns 200
4. let the lease expire → the reconciler finishes the reset

- Verification: assert codes and the marker state
- Disposition: automate — critical path of the feature

