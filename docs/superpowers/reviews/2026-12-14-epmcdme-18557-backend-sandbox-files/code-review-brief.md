# Code review (check round) — 2026-12-14-epmcdme-18557-backend-sandbox-files (2026-12-14)

**request-changes** · confidence: medium · 3 unresolved of 25 · 22 resolved · 0 superseded
Coverage: targeted verifier ✓

## Look here first

- `src/codemie/service/codeminions_chat/workspace_sync.py` — [infra] reconcile only on suspended resume; no actor-loss trigger, chat-deleted rows not sent as deletes, minion not told missing files, no delivery caps — CR-022 · fix-now
- `src/codemie/service/codeminions_chat/turn_end.py:265` — [other] turn-end artifact reference has no test; file untouched this round — CR-010 · fix-now
- `src/codemie/service/file_service/download_rules.py` — [auth] owner mime and no-row grant restored, but assistant_icon_service and _user_can_open still skip the live-record helper — CR-024 · fix-now

## Checked and clean

22 findings resolved (CR-001..009, 011..021, 023, 025) · CR-021 resolved with unknown/changed snapshot entries still unhandled · advisory findings were not in the fix set
