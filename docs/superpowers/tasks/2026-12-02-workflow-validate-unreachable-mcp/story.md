# Workflow validate: unreachable MCP server on a tool node is reported as a structured issue — Story

**Date**: 2026-12-02
**Status**: Approved
**Architecture review**: intent, 2026-12-02, 26c3d464663e
**Ticket**: EPMCDME-18260 (Sub-Bug of EPMCDME-15629; follow-up to EPMCDME-17255, MR !4892)

---

## Context

- Workflow validate, create and update with the JSON error format report an unavailable catalogue MCP server as a structured resource issue: it names the node, the YAML line and the server, so the editor's Issues panel can open the node. This was delivered by EPMCDME-17255.
- That structured issue is built from the catalogue entry alone (missing, inactive, not public). It never connects to the server.
- When the entry is usable, workflow validation connects to the MCP server to check that the tool exists. If the connection fails, for example the server is unreachable, the failure is not turned into a validation issue. The request ends with a 400 whose details are one plain string ("Failed to load MCP tools from ... ConnectError ..."), with no node, no line and no server name.
- The same unreachable server behind an inactive catalogue entry already returns the structured issue, so the two cases are inconsistent.
- Assistant nodes, the plain-text error format, authentication-required outcomes and the older duplicate validation module were not examined for this bug and are not part of it.

---

## Complexity

**Size**: M (15/36) · **Recommended flow**: sdlc-standard

No existing precedent maps a failure found while connecting to a server onto the structured issue, the two shared functions serve other flows, and the failure path has no test yet.

---

## Story

**As a** workflow author editing a workflow in the CodeMie editor, **I want** an unreachable MCP server on a tool node to appear as an issue on that node, **so that** I can see which node and which YAML line to fix instead of reading a plain-text error.

---

## Background

A workflow author saves, validates or restores a workflow whose tool node uses a catalogue MCP server that is active but currently unreachable. The editor receives only a text error, so its Issues panel cannot point to the node or the line. EPMCDME-15629 (sub-task EPMCDME-17255, test case TC_012) requires this case to behave like the inactive-server case, which already works. The fix must stay small and must not change behaviour for any other validation path.

---

## Acceptance Criteria

- [ ] AC1: Given a workflow with one tool node linked to an active, public catalogue MCP server whose address is unreachable, when it is validated with the JSON error format, then the response is a 400 whose details hold a resource-validation issue for that node, not a plain string.
- [ ] AC2: Given the issue from AC1, then it carries the id of the state that uses the tool, the YAML line of the MCP server entry in the YAML the client sent, the field `mcp_server.name`, and the catalogue server's name in `meta.mcp_name`, non-empty even when the request gives the server no name.
- [ ] AC1a: Given the same workflow, when the server fails to load for any non-authentication reason (unreachable, timeout, protocol error), then the same structured issue is returned.
- [ ] AC2a: Given the issue from AC1, then its message says the server could not be reached and does not advise removing or disabling it.
- [ ] AC3: Given the same workflow, when it is created, updated or validated (Restore from history) with the JSON error format, then each of the three returns the same structured issue.
- [ ] AC4: Given the same server with its catalogue entry deactivated, when the workflow is validated with the JSON error format, then the response is unchanged from today: the structured issue for the inactive server.
- [ ] AC5: Given an unreachable server on a tool node and other resource problems in the same workflow, when it is validated with the JSON error format, then all issues come back together in one response.
- [ ] AC6: Given a tool node linked to a reachable, active, public catalogue server that has the requested tool, when the workflow is validated, then validation passes as it does today.
- [ ] AC7 (negative): Given the same unreachable server, when the workflow is validated with the text error format, then the response is exactly the same as today.
- [ ] AC8 (negative): Given an MCP server that needs user authentication, when the workflow is validated, then the outcome is exactly the same as today.
- [ ] AC9 (negative): Given an assistant node that uses an unreachable MCP server, when the workflow is validated, then the behaviour is exactly the same as today.

---

## Out of Scope

- NG1: Unreachable MCP servers on assistant nodes (any change for them).
- NG2: The text error format: wording and behaviour stay as today.
- NG3: Authentication-required and discovery outcomes of MCP loading.
- NG4: Runtime workflow execution, the MCP tester and the workflow generator.
- NG5: The older duplicate validation module (no import of it was found in the source).
- NG6: Any UI change.

---

## Decisions

- D1: Fix scope: tool node only, or every place validation connects to a catalogue MCP server → tool node only, the minimal fix the ticket requires, to avoid side effects on other flows — user
- D2: Text error format → stays unchanged — proposed by PO: EPMCDME-17255 keeps text-format behaviour as is, and D1 asks for no side effects.
- D3: What does the issue text say → the server could not be reached, with no advice to remove or disable it, because the server may be only temporarily down — proposed by PO: architecture review (AR-1)
- D5: Which load failures become the structured issue → any failure to load tools from the server except authentication (unreachable, timeout, protocol error), because the author fixes all of them the same way — user
- D4: Which server name goes in `meta.mcp_name` → the catalogue server's name, non-empty even when the request name is empty (the reported error shows an empty name) — proposed by PO: architecture review (AR-2)

---

## Open Questions

- None
