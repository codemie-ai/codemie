# Copyright 2026 EPAM Systems, Inc. ("EPAM")
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""The sandbox file contract adapter (EPMCDME-18557, AC18): the file part, the put/delete/snapshot payloads, the
sync events, the put refusal, the capability marker and the named limits. Wire shapes follow the runtime's deviations
(``contract-notes.local.md``), not the spec, and the adapter owns them until the vendored contract is re-pinned."""

from __future__ import annotations

import pytest

from codemie.service.codeminions.channel import files_contract as fc
from codemie.service.codeminions.channel.client import HelloAnswer

SHA = "a" * 64
MiB = 1024 * 1024


# --- capability marker ---------------------------------------------------------------------------------------------


def _hello(parts=()) -> HelloAnswer:
    return HelloAnswer(version=1, epoch=1, latest_seq=0, oldest_seq=0, stream="s", event_max_bytes=1, parts=parts)


def test_a_hello_listing_the_file_part_supports_files():
    assert fc.supports_files(_hello(("text", "file")))


def test_a_hello_without_the_file_part_does_not_support_files():
    assert not fc.supports_files(_hello(("text",)))


def test_a_hello_without_parts_is_a_text_only_runtime():
    assert _hello().parts == ()
    assert not fc.supports_files(_hello())


# --- file part -----------------------------------------------------------------------------------------------------


def test_file_part_carries_only_the_fields_given():
    assert fc.file_part() == {"type": "file"}
    assert fc.file_part(path="/var/work/workspace/a.txt") == {"type": "file", "path": "/var/work/workspace/a.txt"}
    assert fc.file_part(path="/var/work/workspace/a.txt", name="a.txt") == {
        "type": "file",
        "path": "/var/work/workspace/a.txt",
        "name": "a.txt",
    }


def test_file_part_path_is_the_absolute_sandbox_path():
    with pytest.raises(fc.FileContractError):
        fc.file_part(path="a.txt")


# --- put / delete / snapshot payloads -------------------------------------------------------------------------------


def _put(**overrides) -> dict:
    fields = {
        "file_id": "f-1",
        "path": "docs/a.txt",
        "part": 1,
        "parts": 1,
        "sha256": SHA,
        "data": "H4sIAAAAAAAA",
    }
    fields.update(overrides)
    return fc.put_payload(**fields)


def test_put_payload_has_exactly_the_listed_fields():
    assert set(_put()) == {"file_id", "path", "part", "parts", "sha256", "data"}
    assert _put() == {
        "file_id": "f-1",
        "path": "docs/a.txt",
        "part": 1,
        "parts": 1,
        "sha256": SHA,
        "data": "H4sIAAAAAAAA",
    }


def test_put_payload_adds_confirmed_sha256_only_when_given():
    assert set(_put(confirmed_sha256=SHA)) == {"file_id", "path", "part", "parts", "sha256", "data", "confirmed_sha256"}


def test_put_payload_path_is_relative_to_the_workspace():
    with pytest.raises(fc.FileContractError):
        _put(path="/var/work/workspace/docs/a.txt")


def test_put_payload_sha256_is_lowercase_hex():
    with pytest.raises(fc.FileContractError):
        _put(sha256="A" * 64)


def test_delete_payload_has_exactly_the_listed_fields():
    assert fc.delete_payload(path="docs/a.txt") == {"path": "docs/a.txt"}
    assert fc.delete_payload(path="docs/a.txt", confirmed_sha256=SHA) == {
        "path": "docs/a.txt",
        "confirmed_sha256": SHA,
    }


def test_delete_payload_path_is_relative():
    with pytest.raises(fc.FileContractError):
        fc.delete_payload(path="/var/work/workspace/a.txt")


def test_snapshot_payload_is_empty():
    assert fc.snapshot_payload() == {}


def test_payload_builders_carry_no_blob_url_token_or_settings():
    forbidden = {"url", "blob_url", "token", "settings", "op_id", "size", "mime", "version", "base_version"}
    payloads = [_put(), _put(confirmed_sha256=SHA), fc.delete_payload(path="a"), fc.snapshot_payload()]
    for payload in payloads:
        assert not forbidden & set(payload)


def test_check_payload_accepts_what_the_builders_emit_and_refuses_extra_fields():
    fc.check_payload(fc.PUT, _put())
    fc.check_payload(fc.DELETE, fc.delete_payload(path="a.txt", confirmed_sha256=SHA))
    fc.check_payload(fc.SNAPSHOT, fc.snapshot_payload())
    with pytest.raises(fc.FileContractError):
        fc.check_payload(fc.DELETE, {"path": "a.txt", "op_id": "x"})
    with pytest.raises(fc.FileContractError):
        fc.check_payload(fc.PUT, {**_put(), "url": "https://blob"})


def test_check_payload_refuses_a_put_without_its_chunk_fields():
    payload = _put()
    del payload["data"]
    with pytest.raises(fc.FileContractError):
        fc.check_payload(fc.PUT, payload)


# --- events ----------------------------------------------------------------------------------------------------------


def test_put_event_reports_the_final_absolute_path_and_sha():
    event = fc.parse_event(fc.EVENT_PUT, {"file_id": "f-1", "path": "/var/work/workspace/a (1).txt", "sha256": SHA})

    assert event == fc.FilePut(file_id="f-1", path="/var/work/workspace/a (1).txt", sha256=SHA)


def test_deleted_event_names_the_absolute_path():
    assert fc.parse_event(fc.EVENT_DELETED, {"path": "/var/work/workspace/a.txt"}) == fc.FileDeleted(
        path="/var/work/workspace/a.txt"
    )


def test_changed_event_carries_size_sha_chunk_and_data():
    payload = {
        "path": "/var/work/workspace/a.txt",
        "size": 5,
        "sha256": SHA,
        "part": 1,
        "parts": 2,
        "data": "H4sI",
    }

    assert fc.parse_event(fc.EVENT_CHANGED, payload) == fc.FileChanged(
        path="/var/work/workspace/a.txt", size=5, sha256=SHA, part=1, parts=2, data="H4sI"
    )


@pytest.mark.parametrize("reason", ["size", "symlink", "secret", "budget"])
def test_skipped_event_reasons(reason):
    event = fc.parse_event(fc.EVENT_SKIPPED, {"path": "/var/work/workspace/.env", "reason": reason, "limit": 10})

    assert event == fc.FileSkipped(path="/var/work/workspace/.env", reason=reason, limit=10)


def test_skipped_event_without_a_limit_has_none():
    event = fc.parse_event(fc.EVENT_SKIPPED, {"path": "/var/work/workspace/x", "reason": "symlink"})

    assert event.limit is None


def test_skipped_event_with_an_unknown_reason_is_refused():
    with pytest.raises(fc.FileContractError):
        fc.parse_event(fc.EVENT_SKIPPED, {"path": "/var/work/workspace/x", "reason": "mime"})


def test_snapshot_event_lists_files_with_their_chunk():
    payload = {
        "files": [{"path": "/var/work/workspace/a.txt", "size": 5, "sha256": SHA}],
        "part": 1,
        "parts": 1,
    }

    assert fc.parse_event(fc.EVENT_SNAPSHOT, payload) == fc.WorkspaceSnapshot(
        files=(fc.SnapshotEntry(path="/var/work/workspace/a.txt", size=5, sha256=SHA),), part=1, parts=1
    )


def test_an_event_with_a_relative_path_is_refused():
    with pytest.raises(fc.FileContractError):
        fc.parse_event(fc.EVENT_DELETED, {"path": "a.txt"})


def test_an_event_missing_its_sha_is_refused():
    with pytest.raises(fc.FileContractError):
        fc.parse_event(fc.EVENT_PUT, {"file_id": "f-1", "path": "/var/work/workspace/a"})


def test_an_unknown_event_kind_is_not_a_file_event():
    assert fc.parse_event("workspace.op.result", {}) is None


def test_put_failed_refusal_names_its_file_id():
    assert fc.parse_refusal({"code": "put_failed", "file_id": "f-1"}) == fc.PutFailed(file_id="f-1")


def test_a_refusal_with_another_code_is_not_a_put_failure():
    assert fc.parse_refusal({"code": "fenced"}) is None
    assert fc.parse_refusal({"code": "message.invalid"}) is None


def test_put_failed_without_a_file_id_is_correlated_by_its_message_id():
    body = {"code": "put_failed", "message": "refused", "retryable": False}
    outstanding = {"msg-1": "f-1"}

    refused = fc.parse_refusal(body, message_id="msg-1", file_for_message=outstanding.get)

    assert refused == fc.PutFailed(file_id="f-1")


def test_put_failed_whose_message_matches_no_outstanding_put_is_a_protocol_error():
    body = {"code": "put_failed", "message": "refused", "retryable": False}

    with pytest.raises(fc.FileContractError):
        fc.parse_refusal(body, message_id="msg-9", file_for_message={"msg-1": "f-1"}.get)


def test_put_failed_body_file_id_is_still_accepted_with_a_correlation():
    body = {"code": "put_failed", "file_id": "f-2", "message": "refused", "retryable": False}

    refused = fc.parse_refusal(body, message_id="msg-9", file_for_message=lambda _: None)

    assert refused == fc.PutFailed(file_id="f-2")


def test_the_adapter_builders_validate_against_the_vendored_schemas():
    from codemie.clients.codeminions_contract import contract

    vendored = contract.load(1)
    defined = set(vendored.kinds("e2-messages.schema.json"))
    assert {fc.PUT, fc.DELETE, fc.SNAPSHOT} <= defined
    vendored.check_payload(fc.PUT, _put())
    vendored.check_payload(fc.DELETE, fc.delete_payload(path="a.txt", confirmed_sha256=SHA))
    vendored.check_payload(fc.SNAPSHOT, fc.snapshot_payload())


def test_the_parsed_events_are_defined_by_the_vendored_events_schema():
    from codemie.clients.codeminions_contract import contract

    defined = set(contract.load(1).kinds("e3-events.schema.json"))
    for kind in (fc.EVENT_PUT, fc.EVENT_DELETED, fc.EVENT_CHANGED, fc.EVENT_SKIPPED, fc.EVENT_SNAPSHOT):
        assert kind in defined


# --- limits ----------------------------------------------------------------------------------------------------------


def test_limits_default_to_the_assumed_host_limits():
    limits = fc.WorkspaceLimits()

    assert limits.put_max_bytes == 100 * MiB
    assert limits.sync_max_bytes == 32 * MiB
    assert limits.max_files == 5000
    assert limits.max_incomplete_puts == 4
    assert limits.staging_max_bytes == 256 * MiB
    assert (limits.sync_budget_events, limits.sync_budget_bytes) == (2000, 48 * MiB)
    assert limits == fc.LIMITS


# --- client: file kinds are checked by the adapter, and the hello answer keeps its capability names ------------------


def test_the_client_checks_file_messages_with_the_adapter_before_any_io():
    from codemie.service.codeminions.channel.client import UnavailableTransport
    from codemie.service.codeminions.channel.errors import InvalidRequest

    client = fc_client()
    body = client.check_message("m-1", fc.PUT, _put(), version=1)
    assert body["payload"] == _put()

    with pytest.raises(InvalidRequest):
        client.check_message("m-2", fc.DELETE, {"path": "a.txt", "op_id": "x"}, version=1)
    assert isinstance(UnavailableTransport(), object)


def test_a_hello_answer_keeps_its_capability_names_and_absent_means_text_only():
    import asyncio
    import json

    import httpx

    from codemie.service.codeminions.channel.client import ChannelClient, ChannelTiming
    from codemie.service.codeminions.channel.errors import ChannelProtocolError
    from codemie.service.codeminions.sandbox.values import ChannelAddress

    body = {
        "version": 1,
        "accepts": [],
        "epoch": 1,
        "latest_seq": 0,
        "oldest_seq": 0,
        "stream": "s",
        "acp": None,
        "event_max_bytes": 1,
    }

    async def hello(extra: dict) -> HelloAnswer:
        class Transport:
            timing = ChannelTiming(wait_margin_s=1, request_timeout_s=1, pool_timeout_s=1, pool_size=1)

            async def request(self, *args, **kwargs):
                return httpx.Response(200, content=json.dumps({**body, **extra}).encode())

            async def close(self):
                return None

        return await ChannelClient(Transport()).hello(
            ChannelAddress(base_url="https://r", authority="a", headers=()), "t", "s", None, 0, version=1, lease_epoch=1
        )

    assert asyncio.run(hello({"parts": ["text", "file"]})).parts == ("text", "file")
    assert asyncio.run(hello({})).parts == ()
    assert not fc.supports_files(asyncio.run(hello({})))
    with pytest.raises(ChannelProtocolError):  # parts is an array of strings in the vendored e2-hello schema
        asyncio.run(hello({"parts": "file"}))


def fc_client():
    from codemie.service.codeminions.channel.client import ChannelClient, UnavailableTransport

    return ChannelClient(UnavailableTransport())
