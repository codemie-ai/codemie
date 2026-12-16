# EPMCDME-18242 resumable flag on auth stop - Implementation Plan

Commit once, using the repository's existing convention: prefix `EPMCDME-18242:`, body ends with the lines "Generated with AI" and "Co-Authored-By: codemie-ai <codemie.ai@gmail.com>". Do not push, do not open an MR. Run tests with `pytest -n 2` only.

**Goal:** AUTHENTICATION_REQUIRED stop payload says `"resumable": false` when the run cannot resume.

## Acceptance criteria

- `stop_is_resumable` is `False`: payload in `finish_state` and `mark_authentication_required` outputs has `"resumable": false` (MCP and user-token stops).
- `stop_is_resumable` is `True` or unset: the key is absent.
- Existing exact-equality payload tests stay green.

### Task 1: Write `resumable` in the stop payload

**Files:**
- Modify: `src/codemie/workflows/nodes/base_node.py:583` in `_handle_mcp_auth_required`
- Test: `tests/codemie/workflows/test_mcp_auth_required_storage.py` (follow its `MagicMock` service pattern, lines 109-141)

Test-first: yes - with `service.stop_is_resumable = False`, the parsed `finish_state` and `mark_authentication_required` outputs contain `"resumable": False`; with `True` and with the plain `MagicMock` default, the key is absent.

- [ ] Write the tests: one parametrized over MCP stop and user-token stop for the `False` case (both outputs equal and carry the key); one for `True`/default (key absent). Run, expect FAIL on the `False` case.
- [ ] After building `enriched_payload` (line 583), read the flag exactly as `_stop_only_ends_node` does (`getattr(self.workflow_execution_service, "stop_is_resumable", True)`, compare `is False`) and add `enriched_payload["resumable"] = False` only then. Do not recompute the decision and do not write the key otherwise.
- [ ] Run `pytest -n 2` on the new test file, `tests/codemie/workflows/test_user_token_stop_real_executor.py`, `tests/enterprise/mcp_auth/test_authentication_required_payload.py`, and `tests/codemie/workflows/test_base_node_lifecycle.py`. Expect PASS.
- [ ] Commit.

## Negative-constraint pass

- "do NOT write the field when resumable": honored by Task 1 step 2 and the absent-key tests.
- "do not duplicate the logic": Task 1 reads the existing attribute only.
- "no push / no MR": stated in the header.
- Existing `MagicMock` node tests unchanged: `is False` comparison.
