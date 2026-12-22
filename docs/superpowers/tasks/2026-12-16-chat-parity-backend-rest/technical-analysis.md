# Technical Research

**Task**: CodeMinions assistant chat parity, sharing, exports, clipboard, starters, model, and session reset  
**Generated**: 2026-12-15  
**Research path**: filesystem

## 1. Original Context

> Investigate Chat parity for CodeMinions. Work as a peer of the feature coordinator in the CodeMinions workspace. Discuss findings and product decisions directly with Yana in Russian. Write artifacts in English. This is a research and scoping task. Save the findings and a proposed scope for Yana to review before implementation.
>
> Read the full roadmap and issue log at /Users/yanaasadchaya/Projects/epam/airun/codemie/local/codeminions-roadmap/roadmap.md and log.md. Collect every relevant finding, reconcile old entries against current behavior, and identify overlaps with existing stories. Compare ordinary assistant chat and CodeMinion chat through their normal UI and backend entry points. Check actual behavior where feasible in an authorized environment and cite code or test evidence. For scenarios you cannot run, distinguish code findings from live verification.
>
> Required research: verify whether chat sharing already works for CodeMinions, including what the recipient can see and do. Check model selection, including where it is offered and how it applies to an existing session. Check any current export paths and distinguish chat export from raw agent transcript export. Verify copying individual messages and exporting the whole chat, including what content is included and any gaps. Investigate conversation starters and identify other missing chat capabilities worth adding. Evaluate whether Clear chat can be offered with well-defined conversation and sandbox lifecycle semantics. If feasible, include it in the proposed scope and explain what happens to the active session, approvals, files, snapshots, and shared copies. Use read-only inspection or disposable test data. Explicitly exclude editing, deleting, and resending messages. Treat any older roadmap entry proposing those activities as superseded. Do not start implementation or make Jira changes during research.
>
> Deliver an evidence-backed capability matrix, relevant issue-log entries, and a prioritized proposal for what belongs in Chat parity. Discuss decisions with Yana directly. Send the coordinator (orca_session_id:784c20b1-55a7-4173-8044-f2b78aa4c5e7) only the final agreed brief, without interim status messages.

The story is being drafted through the requested Product Owner workflow. Scope approval is pending.

## 2. Codebase Findings

Workspace root is `/Users/yanaasadchaya/orca/workspaces/codeminions`. Repository paths in this table are relative to that root. Revisions are the inspected local `origin/main` snapshots.

| Repository | Revision | Impact if initial scope is starter authoring and regression verification | Impact if scope expands |
|---|---|---|---|
| `codemie-ui` | `686644fa4c` | affected. The form gate hides the existing starter editor for CodeMinions. | affected for model, cross-tab behavior, and lifecycle reset controls. |
| `codemie` | `8fb556e724` | not_affected for starter authoring and verification alone. The shared write and read contracts already carry starters. | affected if confirmed export/share discrepancies are selected, or if model, feed, or lifecycle contracts change. |
| `codeminions-runtime` | `5216ccf` | not_affected. The current host is sufficient for the comparison fixture. | not_affected by fixed-model fresh session creation if the existing start and teardown primitives serve the agreed behavior. Runtime change impact is unknown for live model switching or reset with additional host guarantees. |

### Existing Implementations

- **Author and use a starter.** `codemie-ui:src/pages/assistants/components/AssistantForm/AssistantForm.tsx:409` derives form visibility from features and includes `conversation_starters` in the common values and payload. `AssistantSetupSection.tsx:238` renders the editor inside the general assistant field gate. `codemie:src/codemie/rest_api/models/assistant.py:790` stores a list, and `codemie:src/codemie/service/conversation_service.py:1685` exposes it on assistant metadata. `codemie-ui:src/utils/chatHelpers.ts:57` maps it for consumers. `ChatPromptStarters.tsx:153` reads the last assistant's starters on empty history, and `ChatPage.tsx:208` passes the clicked text to the prompt as a draft.
- **Share existing history.** `codemie-ui:src/pages/chat/components/ChatHeader/ChatHeader.tsx:210` exposes the common Share and download actions. `codemie:src/codemie/service/share_conversation_service.py:80` loads a live stored conversation per token, expands its history, applies activity visibility, and returns file links. `codemie-ui:src/pages/chat/SharedChatPage.tsx` shows history without the chat composer or owner header. Shared state suppresses message actions, decisions and form submission in the history components. `codemie:src/codemie/service/file_service/download_rules.py:167` grants downloads by referenced owner file or by registration in the sharer's conversation workspace.
- **Copy and export.** `codemie-ui:src/pages/chat/components/ChatHistory/ChatUserMessage/ChatUserMessageActions.tsx:63` copies request text. The neighboring `ChatAiMessage/ChatAiMessageActions.tsx:67` passes response text and HTML rendered from Markdown to the clipboard. AI message export uses an indexed route at `codemie:src/codemie/rest_api/routers/conversation/history.py:276`. Whole-chat export serves JSON or PDF/DOCX through `codemie:src/codemie/rest_api/routers/conversation/messages.py:111`. `MessageExporter` pairs latest user and assistant rows by index for documents. Attachments are references in JSON, and PDF/DOCX can omit standalone notes, unpaired rows and, in concise mode, a prompt with a tool-only response.
- **Choose the model for work.** Ordinary assistant selectors set a conversation pick used by the normal send path and resolved by `codemie:src/codemie/service/assistant_service.py:143`. CodeMinion configuration exposes a model at `codemie-ui:src/pages/assistants/components/AssistantForm/AssistantForm.tsx:1042`, while the chat feature matrix disables both prompt and chat-configuration selectors. `codemie:src/codemie/rest_api/routers/conversation/send.py:80` dispatches by assistant kind. CodeMinion sends reject a model override at `codemie:src/codemie/service/codeminions_chat/turn_sender.py:257`. Starts use `user_sessions.py:538`, and `codeminions-runtime:session_host/handler.py:443` reads the saved model on resume.
- **Follow a chat.** `codemie:src/codemie/rest_api/routers/conversation/events.py:94` exposes cursor-based feed resume and a separate state read. The minion source projects persisted frames, while the ordinary assistant feed source reports state without text frames. New user-message convergence on a second tab remains unverified.
- **Reset work context.** The header clear action calls the generic history route at `codemie:src/codemie/rest_api/routers/conversation/history.py:87`, which uses reference tombstones and writes empty history at `codemie:src/codemie/service/conversation_service.py:1885`. Conversation deletion separately removes its share record and invokes the deletion hook at `codemie:src/codemie/rest_api/routers/conversation/deletion.py:112`. The bridge and reconciler request stops for deleted chats. A stop can preserve a checkpoint and is distinct from resetting user access to old session state.
- **Recover native agent context.** `codeminions-runtime:session_host/handler.py:1078` emits capped native transcript chunks at stop, and resume checks the agent session identity. Backend snapshot state stores transcript positions. No native export route was found in the backend conversation or CodeMinions routes.

### Decisions Already in the Code

- `codemie-ui:src/pages/chat/hooks/useAssistantFeatures.ts:100` uses type-specific feature overrides. The broad assistant configuration gate serves multiple controls. CodeMinion starters are hidden through that general gate rather than a starter-specific capability.
- The token references the source conversation. The recipient receives the current saved content at load time and receives no live stream subscription. Source-history clearing alone does not revoke a token.
- The current runtime selects the model at session start, stores it for resume, and exposes the model in state. The startup field is authoritative for runtime selection. Neither a changed assistant default nor an ordinary chat override updates it in place.

### Task Statements Checked Against the Code

- Starters already have UI and API data representations, hold. The remaining authoring gap is the form visibility condition.
- Share, item copy and conversation export routes exist for minion history, hold. Browser clipboard MIME content, recipient access on a live instance and rendered downloadable outputs are unverified.
- Whole-chat and native transcript export follow different data paths, hold. Native export remains outside the initial proposal.
- Edit, delete, resend and regenerate are excluded. Existing message action and legacy route behavior is outside the proposed changes.
- Clear as a lifecycle reset is absent, hold. Existing history-only clear and shared-link access can proceed while an old session remains available.

### Consumers of Changed Contracts

- Starter authoring can use the existing Assistant Form schema and payload shared by assistant create and update. The existing list also feeds assistant details, the conversation assistant metadata and empty-chat starter buttons. Changing draft visibility alone preserves the contract.
- Share grants serve inline message links and attachment consumers. Existing workspace references can use the same token endpoint independently of their discovery through the shared UI.
- Conversation export is shared by ordinary assistants and CodeMinions. Changes to pairing or note inclusion apply across both unless explicitly gated.
- Active feed and stop behavior are shared by send, reload, approval resume and the CodeMinion status control. Reset would intersect with those paths plus checkpoint recovery, share and workspace access.

### Architecture and Layers Affected

The first slice affects React form capability visibility and component coverage. It exercises existing FastAPI history and share services. Expanded scope reaches conversation configuration, send dispatch, persisted events or session teardown depending on the selected behavior.

### Integration Points

Assistant CRUD and conversation assistant metadata carry starters between UI and backend. Chat share and download services consume persisted projected history. The backend runtime client passes the model at session start and reads session state and transcript positions for continuity.

### Patterns and Conventions

Reuse shared starter field validation, send behavior and type feature rules. Existing conversation endpoints apply ability checks before returning history. Runtime state and events are versioned through the existing session protocol.

## 3. Documentation Findings

### Guides and Architecture Docs

Repository guidance is available under `codemie-ui/.ai-run/guides` and `codemie/.ai-run/guides`. Runtime source and protocol comments document fixed model and transcript phases.

### Architectural Decisions

The main snapshots include the shared conversation feed and type-specific turn dispatch. A CodeMinion's persisted session state gives the model and continuity semantics, while shared history remains a conversation concern.

### Derived Conventions

Verify parity through the common UI and routes for each assistant type. Preserve already-delivered workspace, activity and analytics boundaries.

## 4. Testing Landscape

### Existing Coverage

The research run recorded 143 passing UI tests for visibility, headers, export/share paths, picker, starters and message actions. Backend pytest recorded 148 passes across sharing, tool visibility, exporter and turn sender. Runtime pytest recorded 61 passes for resume, transcript and agent driver.

### Testing Framework and Patterns

Vitest uses component renders and mocked stores, actions and clipboard helpers. Pytest exercises service and renderer behavior with simulated collaborators and a simulated agent.

### Coverage Gaps

There was no responsive end-to-end stand. Remaining checks include two-account recipient access, browser clipboard payload, generated documents, starter CRUD with a real project, cross-tab/pod convergence and physical sandbox reset. Existing tests cannot establish the deployed feature flag or actual provider routing.

## 5. Configuration and Environment

### Environment Variables

Backend `FEATURE_CODEMINIONS` can override the feature component. Claude receives the startup pick as `ANTHROPIC_MODEL` from the runtime driver.

### Configuration Files

Product visibility follows `features:codeminions`. Available model policy and credentials are handled by existing assistant/project/agent configuration.

### Feature Flags and Deployment Concerns

An authorized stand for acceptance needs the CodeMinions flag, supported project configuration, active sandbox provider and two disposable test identities. Initial authoring uses the existing flag.

## 6. Risk Indicators

- The broad assistant configuration gate controls several fields. A narrow starter visibility change limits unrelated UI exposure.
- Shared files and auth prompts need a dual-account test. Direct file grants and the common auth renderer have broader conditions than the recipient toolbar.
- Document export drops some visible history categories under current pairing and concise output rules. Platform notes and tool-only turns are explicit fixtures.
- Speculative: session model switching requires lifecycle semantics beyond the current fixed start and resume selection.
- Speculative: Clear needs a durable boundary across sends and approvals, session stop, workspace sync, snapshots and shared link revocation. Generic history clear only writes conversation state.
- Cursor support and minion frame projection do not establish another tab's prompt convergence or parity between ordinary assistant and minion streams.

## 7. Summary for Complexity Assessment

Starter authoring is a UI capability change using existing storage, assistant metadata and draft behavior. Share, copy and export already have end-to-end routes. Their listed regression checks can run against the same disposable fixture, and confirmed mismatches in common history or authorization may carry a separate backend scope.

Adding model selection, cross-tab convergence and reset brings separate contracts. Current model state is tied to session startup, while the tab issue concerns a persisted feed and measured client convergence. Lifecycle reset intersects admissions, approvals, file continuity, snapshot retention and share revocation. The unit suite provides component and service evidence. The deployed scenarios remain unverified.

Yana confirmed that all of these capabilities belong in the parent and added a reload requirement. The stored history must be visible with the initial render even if the event stream is unavailable. For an active turn, previously persisted content and pending approvals must be present on that render, with later updates applied once.

Current code establishes a gap in the open-turn path. `codemie-ui:src/store/conversationStream.ts:659` attaches a fresh listener without a cursor, and `codemie:src/codemie/rest_api/routers/conversation/events.py:100` starts that stream at the open turn. `codemie-ui:src/store/__tests__/conversationEvents.test.ts:228` explicitly exercises a reloaded open turn populated from replay. The existing deduplication contract can make a replay appear once. It does not establish that the previously saved content appears in the first history render. A disposable browser test should delay the event response and assert that history and any saved active-turn content are already visible, then release the stream and assert stable order and no duplicate or progressive rendering of already displayed content.

The supplemental baseline run passed 144 UI tests in the conversation events, live turn and stream suites and 127 backend tests in the cursor, history projection and CodeMinion feed-source suites. These runs verified the existing unit contracts on the pinned main revisions. The delayed-stream browser scenario remains open because the local stand was unavailable.

## 8. External References

- [Roadmap](/Users/yanaasadchaya/Projects/epam/airun/codemie/local/codeminions-roadmap/roadmap.md) and [issue log](/Users/yanaasadchaya/Projects/epam/airun/codemie/local/codeminions-roadmap/log.md), resolved. Item 11 and entries N19, N20, N35–N38, N43 and N73 map to transcript, model, tab convergence, the superseded edit proposal, and export ordering.
- [Chat parity research](../2026-12-15-codeminions-chat-parity-research.md), resolved. Includes the comparison evidence, verification results and overlaps with EPMCDME-18557 for files, EPMCDME-18505 for activity and EPMCDME-19130 for analytics.
