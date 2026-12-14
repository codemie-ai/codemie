> 2026-12-14: AC5/git_hosts dropped by decision (E4 interceptor keeps gateway_host and llm_host; ssh is not supported).

# Verification scenarios — EPMCDME-18543

7 scenarios

| ID | Title | Priority | Layer | Covers |
|---|---|---|---|---|
| EPMCDME-18543_TC_001 | Unknown host is refused with the three-part text | P1 | e2e_api | A1, A2 |
| EPMCDME-18543_TC_002 | Public host outside the session groups gets the same refusal | P1 | e2e_api | A3 |
| EPMCDME-18543_TC_003 | Hostile hosts are sanitised and bounded in JSON and git text forms | P2 | e2e_api | A1, A7 |
| EPMCDME-18543_TC_004 | Interceptor-shaped and explicit requests are decided the same | P1 | e2e_api | A4, A6 |
| EPMCDME-18543_TC_005 | A bad X-Tool-Call-Id never changes the decision | P2 | e2e_api | A5 |
| EPMCDME-18543_TC_006 | npm and PyPI hosts work as public hosts by configuration only | P2 | e2e_api | B3 |
| EPMCDME-18543_TC_007 | Session start egress payload has no old addressing and is contract-valid | P1 | e2e_api | B1, B2, B5, B6 |

### EPMCDME-18543_TC_001 — Unknown host is refused with the three-part text

**Preconditions**

- gateway authz route served in-process with the real decider, adapter and renderer; caller verifier, audit and approval sink faked

1. send an interceptor-shaped GET /i/unknown.example/api/v4/projects with session caller token and a valid X-Tool-Call-Id → 403 with JSON reason no_integration
2. read the message → names unknown.example, says no integration and not a public host, says what to add
3. read the chat events and audit rows → one gateway.decision deny event with parent_id equal to the tool call id, one deny audit row

- Verification: assert status, reason, message text, chat event and audit row (spec A1, A2)
- Disposition: automate — run by verification

### EPMCDME-18543_TC_002 — Public host outside the session groups gets the same refusal

**Preconditions**

- gateway authz route served in-process with the real decider, adapter and renderer; caller verifier, audit and approval sink faked

1. send an interceptor-shaped GET to a configured public host that is not in the caller's groups → 403 with reason public_host_not_allowed
2. read the message → names the host and says to add it to a public host group
3. read chat event and audit row → deny event and one deny audit row

- Verification: assert status, reason, text, event, row (spec A3)
- Disposition: automate — run by verification

### EPMCDME-18543_TC_003 — Hostile hosts are sanitised and bounded in JSON and git text forms

**Preconditions**

- gateway authz route served in-process with the real decider, adapter and renderer; caller verifier, audit and approval sink faked

1. send a request whose host contains a newline, JSON form → one-line message, newline replaced by ?
2. send a request with a 400-character host, JSON form → host in message cut at 253 characters
3. send the same for a git text-line path (.git/info/refs) → body is one line '<reason>: <message>' with the reason value unchanged

- Verification: assert message has no newline and bounded length (spec A1, A7)
- Disposition: automate — run by verification

### EPMCDME-18543_TC_004 — Interceptor-shaped and explicit requests are decided the same

**Preconditions**

- gateway authz route served in-process with the real decider, adapter and renderer; caller verifier, audit and approval sink faked

1. send integration-match GET and public-host GET/HEAD in both shapes → 200 allow in both, equal status and headers
2. send public-host POST in both shapes → 403 write_denied in both
3. send an unknown host and a bad caller in both shapes → 403 with equal reason and text; bad caller leaves no chat event

- Verification: compare the two answers and recorded events per case (spec A4, A6)
- Disposition: automate — run by verification

### EPMCDME-18543_TC_005 — A bad X-Tool-Call-Id never changes the decision

**Preconditions**

- gateway authz route served in-process with the real decider, adapter and renderer; caller verifier, audit and approval sink faked

1. send the same request with a missing, repeated, 129-character and malformed X-Tool-Call-Id → decision identical to the valid-id request
2. read chat event and audit row → parent_id and tool_call_id are empty

- Verification: compare answers and recorded step ids (spec A5)
- Disposition: automate — run by verification

### EPMCDME-18543_TC_006 — npm and PyPI hosts work as public hosts by configuration only

**Preconditions**

- gateway authz route served in-process with the real decider, adapter and renderer; caller verifier, audit and approval sink faked

1. configure registry.npmjs.org, pypi.org, files.pythonhosted.org as a public host group of the caller → configuration only, no code change
2. send GET and HEAD to each through the interceptor shape → 200 allow
3. send POST to each → 403 write_denied

- Verification: drive the route with a PublicHostGroups value (spec B3)
- Disposition: automate — run by verification

### EPMCDME-18543_TC_007 — Session start egress payload has no old addressing and is contract-valid

**Preconditions**

- gateway authz route served in-process with the real decider, adapter and renderer; caller verifier, audit and approval sink faked

1. build the start egress payload for gateway and LLM URLs and several git hosts → payload has no mirrors, git rewrites, or empty compatibility fields
2. read interceptor → gateway_host, llm_host, and sorted deduped git_hosts
3. validate against the vendored E4 contract at the pinned runtime commit → validation passes

- Verification: call start_egress and validate_settings (spec B1, B2, B5, B6)
- Disposition: automate — run by verification

