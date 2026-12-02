# MCP sign-in discovery without a challenge header — Story

**Date**: 2026-12-01
**Status**: Approved
**Architecture review**: intent, 2026-12-01, b0df8f0c0e80
**Ticket**: EPMCDME-18066

---

## Context

- CodeMie supports two sign-in routes for MCP servers. The discovered route signs the user in to the server's own authorization server. The legacy broker route logs the user in to the EPAM broker. CodeMie picks the discovered route only when the server's "unauthorized" reply carries a sign-in challenge header. Any other unauthorized reply goes to the broker.
- The new InfoNgen MCP server (`https://epam.infongen.com/mcp`) sits behind an AWS gateway that renames that header, so CodeMie never sees it. Test Integration shows the broker dialog. Broker login can't produce an InfoNgen token, so the server stays unauthenticated after a "successful" login. Prod logs (2026-12-01) confirm the broker path for InfoNgen and the discovered path for EPAM OneHub Core, EPAM Support and EPAM Radar, whose replies carry the header.
- InfoNgen publishes its metadata at the standard well-known address for its path (`/.well-known/oauth-protected-resource/mcp`). That metadata names `https://epam.infongen.com/mcp` as the resource and `https://mcp.infongen.com/iCL8id78k` as the authorization server. The authorization server's metadata is reachable, supports PKCE and client metadata documents, and its issuer matches. The root well-known address returns an HTML page, not metadata.
- The enterprise discovery library already probes the well-known addresses (path-specific first, then root) when a challenge has no metadata link. It also validates the metadata, applies the trust list and SSRF guard, and caches successes. CodeMie never reaches that library for a reply without the header. The header check runs in two places, and both require the header today: when the server's tools load (Test Integration, tool selection, assistant use), and when the user starts sign-in after the prompt's flow has expired (15 minutes) or none is bound.
- The MCP specification requires clients to fall back to the well-known addresses when the unauthorized reply has no usable metadata link. The UI already shows the discovered sign-in prompt in Test Integration, MCP tool selection and the assistant MCP test, so no UI change is expected.

---

## Complexity

**Size**: M (17/36) · **Recommended flow**: sdlc-standard

The change stays in CodeMie (about 5–7 files; the enterprise library's fallback already exists), but it touches the sign-in routing decision. That decision feeds four flows: Test Integration, tool selection, assistant tool loading and sign-in repair. Telling MCP-Connect's own 401s and broker servers apart from the rest is left to design.

---

## Story

**As a** CodeMie user connecting an MCP server that hides its sign-in challenge (InfoNgen first), **I want** CodeMie to find the server's sign-in details at the standard well-known address **so that** I sign in to the right service and can use its tools, instead of landing in a broker login that never authenticates the server.

---

## Background

Users and assistant owners moving from the legacy InfoNgen MCP to `https://epam.infongen.com/mcp` can't connect: every Test Integration ends in the broker dialog, and logging in there changes nothing. The cause is a gateway in front of InfoNgen, but the specification expects clients to cope with a missing challenge header by looking up the well-known address, and CodeMie skips that step. Fixing it in CodeMie unblocks InfoNgen now and covers any other server behind a gateway that strips the header.

---

## Acceptance Criteria

- [ ] AC1: Given an MCP server with a URL and no configured sign-in setup, whose unauthorized reply has no sign-in challenge header and whose metadata sits at the path-specific well-known address, when a user runs Test Integration, then CodeMie shows the discovered sign-in prompt for that server and not the broker login dialog.
- [ ] AC2: Given the same server, when the user completes sign-in from that prompt and runs Test Integration again, then the test succeeds and lists the server's tools.
- [ ] AC3: Given an assistant that uses such a server from the MCP catalog, when a user starts work that loads the assistant's tools, then the same discovered sign-in prompt appears instead of the broker login.
- [ ] AC4: Given such a server whose path-specific well-known address has no metadata but whose root well-known address has valid metadata for it, when Test Integration runs, then CodeMie uses the root metadata and shows the discovered sign-in prompt.
- [ ] AC5: Given such a server where neither well-known address returns valid metadata for it (not found, not metadata, or metadata naming a different resource), or where the lookup can't finish (timeout, probe budget), when Test Integration runs, then CodeMie reports the discovery warning naming why the lookup failed and doesn't show the broker login dialog (D9).
- [ ] AC6: Given a server set up for broker login (its headers carry the user-token placeholder), when it replies unauthorized without a challenge header, then CodeMie goes straight to the broker login with no well-known lookup.
- [ ] AC7: Given MCP-Connect rejects the request itself rather than passing on the server's reply, when Test Integration runs, then CodeMie makes no well-known lookup and behaves as it does today.
- [ ] AC8: Given a server whose unauthorized reply carries a sign-in challenge header, when Test Integration runs, then the outcome is the same as today.
- [ ] AC9: Given a server whose well-known metadata is valid but whose sign-in setup can't be completed afterwards (for example, its authorization server isn't on the trusted list), when Test Integration runs, then CodeMie reports the same discovery warning it reports today for a server with a challenge header, not the broker login.
- [ ] AC10: Given MCP sign-in is turned off for the deployment, when a server replies unauthorized without a challenge header, then CodeMie shows the broker login as it does today.
- [ ] AC11: Given such a server whose sign-in prompt has expired or has no flow bound, when the user starts sign-in, then CodeMie repeats the well-known lookup and sign-in starts, as it does today for a server with a challenge header.

---

## Out of Scope

- NG1: Operational steps on EPMCDME-18066 (D1, D7):
  - the catalog entry for the new InfoNgen server, exactly `https://epam.infongen.com/mcp` with no trailing slash;
  - the prod trust-list entry;
  - checking that prod allows client metadata documents and that InfoNgen accepts CodeMie's;
  - verification with users;
  - retiring the legacy InfoNgen server.
- NG2: Reading the gateway-renamed challenge header (D6).
- NG3: Changes to MCP-Connect or the UI.
- NG4: Unauthorized replies during a tool call. A signed-in user already gets a re-authentication prompt, and other cases stay as they are.
- NG5: Well-known lookups for "forbidden" replies.
- NG6: Remembering failed lookups between attempts.

---

## Constraints

- End-to-end sign-in on real InfoNgen depends on prerequisites outside this story (NG1, D7):
  - The server address must be exactly `https://epam.infongen.com/mcp`. A trailing slash fails the exact resource match, and the lookup then ends in AC5.
  - `mcp.infongen.com` must be in the prod trust list (`MCP_AUTH_TRUSTED_AS_DOMAINS`). Not verified.
  - InfoNgen's sign-in service advertises client metadata documents. Whether it accepts CodeMie's, and whether prod has them turned on, is not verified.
  - Verified on 2026-12-01: the issuer in InfoNgen's published sign-in metadata is exactly `https://mcp.infongen.com/iCL8id78k`.
- The ticket attachment `MCP1-0 (1).adoc` could not be read (Jira assistant returned HTTP 502). The InfoNgen facts above come from live requests to its endpoints on 2026-12-01.

---

## Decisions

- D1: Which ticket criteria does this story cover? → The CodeMie code fix only. Catalog, trust list, user verification and legacy retirement stay as ops steps on the ticket. — user
- D2: How are servers that use broker login today treated? → Servers set up for broker login (user-token placeholder in headers) and MCP-Connect's own rejections go straight to the broker as today. All other servers get the well-known lookup. — user
- D3: Metadata found, but sign-in setup fails afterwards? → The same discovery warning a server with a challenge header gets today, not the broker. — proposed by PO: a server that publishes its own sign-in metadata can't be fixed by a broker login, and this keeps both kinds of server consistent (technical-analysis.md, "Decisions Already in the Code").
- D4: MCP sign-in turned off? → No lookup; broker as today. — proposed by PO: the discovered route doesn't exist in that mode (technical-analysis.md §5).
- D5: Lookup order and match rule? → Path-specific address first, then root. First valid metadata wins, and it must name exactly the configured server address. — proposed by PO: the MCP specification's fallback order, already implemented and tested in the enterprise discovery library (technical-analysis.md, P3).
- D6: Use the gateway-renamed header? → No. — proposed by PO: InfoNgen's renamed header points at an address that returns 403, the specification doesn't define it, and the well-known addresses already work.
- D7: Which InfoNgen prerequisites count as checked? → Only the issuer. The exact catalog address, the trust-list entry and client-metadata acceptance move to the NG1 ops list as unverified. — proposed by PO: architecture review (AR-2)
- D8: Does the fallback cover starting sign-in after the prompt expires, and servers from the MCP catalog? → Yes: AC11 added, and AC3 names catalog servers. — proposed by PO: architecture review (AR-3)
- D9: What does AC5 show when the well-known lookup finds no valid metadata or can't finish? → The discovery warning naming why, same as AC9. Not the broker login, which can't authenticate any server left after D2. This replaces "keep the broker" from the approved fix. — user (architecture review AR-1)

---

## Open Questions

- None
