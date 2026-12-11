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

"""Push binding reader: pkt-line command list -> {ref: new sha}; pure, no I/O."""

from __future__ import annotations

import hashlib
from datetime import timedelta

import pytest

from codemie.service.integration_gateway.approvals import (
    BodyBinding,
    GitPushBinding,
    PartialBodyBinding,
    binding_scope,
    lifetime_of,
)
from codemie.service.integration_gateway.git_push import MAX_PUSH_REFS, PROBE, push_binding
from codemie.service.integration_gateway.types import Deny, DenyReason

URL = "https://gitlab.example.com/group/proj.git/git-receive-pack"
OLD = "0" * 40
NEW1 = "1" * 40
NEW2 = "2" * 40


def pkt(payload: bytes) -> bytes:
    return b"%04x" % (len(payload) + 4) + payload


def cmd(ref: str | bytes, new: str = NEW1, old: str = OLD, caps: bytes = b"") -> bytes:
    ref_bytes = ref.encode() if isinstance(ref, str) else ref
    return pkt(f"{old} {new} ".encode() + ref_bytes + caps + b"\n")


def body(*commands: bytes, tail: bytes = b"PACK") -> bytes:
    return b"".join(commands) + b"0000" + tail


def read(prefix: bytes, complete: bool = False):
    return push_binding("integ", URL, prefix, complete)


def assert_denied(result) -> None:
    assert isinstance(result, Deny)
    assert result.reason is DenyReason.WRITE_DENIED


def test_two_commands_bind_ref_to_new_sha():
    prefix = body(cmd("refs/heads/a", NEW1, caps=b"\0report-status agent=git/2"), cmd("refs/heads/b", NEW2))
    assert read(prefix) == GitPushBinding("integ", "group/proj.git", {"refs/heads/a": NEW1, "refs/heads/b": NEW2})


def test_exact_flush_complete_body_is_probe():
    assert read(b"0000", complete=True) is PROBE


def test_exact_flush_partial_body_is_denied():
    assert_denied(read(b"0000", complete=False))


def test_flush_then_pack_without_commands_is_denied():
    assert_denied(read(b"0000PACK"))


def test_leading_shallow_lines_are_skipped():
    prefix = body(pkt(b"shallow " + b"a" * 40 + b"\n"), cmd("refs/heads/a"))
    assert read(prefix) == GitPushBinding("integ", "group/proj.git", {"refs/heads/a": NEW1})


def test_list_not_ending_inside_prefix_is_denied():
    assert_denied(read(cmd("refs/heads/a")))
    assert_denied(read(cmd("refs/heads/a")[:-3]))
    assert_denied(read(b""))


@pytest.mark.parametrize("bad", [b"zzzz", b"0001", b"0003", b"00", b"ffff" + b"x" * 10])
def test_bad_length_is_denied(bad):
    assert_denied(read(bad + b"0000"))


@pytest.mark.parametrize("sha", ["g" * 40, "1" * 39, "1" * 41, ""])
def test_non_hex_or_short_sha_is_denied(sha):
    assert_denied(read(body(cmd("refs/heads/a", new=sha))))
    assert_denied(read(body(cmd("refs/heads/a", old=sha))))


def test_ref_cap():
    ok = [cmd(f"refs/heads/b{i}") for i in range(MAX_PUSH_REFS)]
    result = read(body(*ok))
    assert isinstance(result, GitPushBinding) and len(result.refs) == MAX_PUSH_REFS
    assert_denied(read(body(*ok, cmd("refs/heads/extra"))))


def test_duplicate_ref_is_denied():
    assert_denied(read(body(cmd("refs/heads/a", NEW1), cmd("refs/heads/a", NEW2))))


@pytest.mark.parametrize(
    "ref",
    [
        b"refs/heads/\xff\xfe",
        b"refs/heads/a\x01b",
        b"refs/heads/a\x7fb",
        "refs/heads/a\u202eb".encode(),
        "refs/heads/a​b".encode(),
        "refs/heads/a\u2066b".encode(),
        b"refs/heads/a..b",
        b"refs/heads/a@{b",
        b"refs/heads//b",
        b"refs/heads/b.lock",
        b"refs/heads/b/",
        b"refs/heads/a~b",
        b"refs/heads/a^b",
        b"refs/heads/a:b",
        b"refs/heads/a?b",
        b"refs/heads/a*b",
        b"refs/heads/a[b",
        b"refs/heads/a\\b",
        b"refs/heads/a b",
        b"refs/heads/.hidden",
        b"",
    ],
)
def test_invalid_ref_names_are_denied(ref):
    assert_denied(read(body(cmd(ref))))


def test_non_ascii_printable_ref_is_accepted():
    result = read(body(cmd("refs/heads/фича".encode())))
    assert isinstance(result, GitPushBinding)


def test_binding_scope_for_push():
    binding = GitPushBinding("integ", "group/proj.git", {"refs/heads/b": NEW2, "refs/heads/a": NEW1})
    assert binding_scope(binding) == {
        "binding_kind": "git_push",
        "integration": "integ",
        "repo": "group/proj.git",
        "refs": {"refs/heads/a": NEW1, "refs/heads/b": NEW2},
    }


def test_binding_scope_for_body_write_hashes_query_without_values():
    url = "https://gitlab.example.com/api/v4/x?name=secretvalue&b=2"
    binding = BodyBinding("integ", "POST", url, "ab" * 32)
    scope = binding_scope(binding)
    assert scope == {
        "binding_kind": "http_write",
        "integration": "integ",
        "method": "POST",
        "url": "https://gitlab.example.com/api/v4/x?name&b",
        "body_inspected": True,
        "body_sha256": "ab" * 32,
        "query_sha256": hashlib.sha256(b"name=secretvalue&b=2").hexdigest(),
    }
    assert "secretvalue" not in repr(scope)


def test_binding_scope_without_query_or_body_hash():
    scope = binding_scope(PartialBodyBinding("integ", "POST", "https://h/x"))
    assert scope == {
        "binding_kind": "http_write",
        "integration": "integ",
        "method": "POST",
        "url": "https://h/x",
        "body_inspected": False,
    }


def test_lifetime_of_scope():
    push = binding_scope(GitPushBinding("i", "r", {}))
    full = binding_scope(BodyBinding("i", "POST", "https://h/x", "ab"))
    partial = binding_scope(PartialBodyBinding("i", "POST", "https://h/x"))
    assert [lifetime_of(s) for s in (push, full, partial)] == [timedelta(minutes=m) for m in (15, 15, 5)]


def test_signed_push_is_unbindable():
    """A signed push carries its commands inside a push certificate: unsupported, so never approvable."""
    cert = b"".join(
        [
            pkt(b"push-cert\x00report-status\n"),
            pkt(b"certificate version 0.1\n"),
            pkt(b"pusher someone 1700000000 +0000\n"),
            pkt(b"nonce 1700000000-abc\n"),
            pkt(b"\n"),
            pkt(f"{OLD} {NEW1} refs/heads/main\n".encode()),
            pkt(b"-----BEGIN PGP SIGNATURE-----\n"),
            pkt(b"-----END PGP SIGNATURE-----\n"),
            pkt(b"push-cert-end\n"),
        ]
    )
    assert_denied(read(body(cert)))


# --- AR-2: push options are unbound content, a delete is bound and shown as a delete ---------------------------------


def _with_push_options(*options: bytes) -> bytes:
    """A push sent with `git push -o ...`: the options follow the command list's flush, then a flush, then the pack."""
    commands = cmd("refs/heads/feature-1", caps=b"\x00report-status push-options side-band-64k")
    return commands + b"0000" + b"".join(pkt(option + b"\n") for option in options) + b"0000PACK"


def test_push_announcing_push_options_is_unbindable():
    assert_denied(read(_with_push_options(b"merge_request.create", b"merge_request.target=main")))


def test_push_options_capability_alone_is_unbindable():
    assert_denied(read(body(cmd("refs/heads/feature-1", caps=b"\x00report-status push-options"))))


def test_capability_names_that_only_contain_push_options_are_not_refused():
    result = read(body(cmd("refs/heads/feature-1", caps=b"\x00report-status x-push-options-like")))
    assert isinstance(result, GitPushBinding)


@pytest.mark.parametrize("zero", ["0" * 40, "0" * 64])
def test_delete_is_bound_as_a_delete_not_as_a_zero_sha(zero):
    result = read(body(cmd("refs/heads/gone", new=zero, old=NEW2), cmd("refs/heads/main", new=NEW1)))
    assert isinstance(result, GitPushBinding)
    assert result.refs == (("refs/heads/main", NEW1),)
    assert result.deletes == ("refs/heads/gone",)
    assert binding_scope(result) == {
        "binding_kind": "git_push",
        "integration": "integ",
        "repo": "group/proj.git",
        "refs": {"refs/heads/main": NEW1},
        "deletes": ["refs/heads/gone"],
    }


def test_delete_and_update_of_the_same_ref_differ():
    deleted = read(body(cmd("refs/heads/a", new=OLD, old=NEW1)))
    updated = read(body(cmd("refs/heads/a", new=NEW1)))
    assert binding_scope(deleted) != binding_scope(updated)


def test_scope_without_deletes_has_no_deletes_key():
    assert "deletes" not in binding_scope(read(body(cmd("refs/heads/a"))))
