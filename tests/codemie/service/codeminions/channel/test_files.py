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

"""The chunker, the bounded changed-assembler, the snapshot collector and the shared sync validation (EPMCDME-18557,
Task 4). The changed assembler serves ``workspace.file.changed`` only; snapshot parts are collected separately."""

from __future__ import annotations

import base64
import dataclasses
import gzip
import hashlib
import io
import random
import zlib

import pytest

from codemie.core.exceptions import ValidationException
from codemie.service.codeminions.channel import files as cf
from codemie.service.codeminions.channel import files_contract as fc
from codemie_tools.data_management.code_executor.runtime_sdk.codemie_runtime_sdk import BRIDGE_DIR_NAME

ROOT = fc.WORKSPACE_ROOT
ABS = f"{ROOT}/notes/a.txt"


def _sha(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


def _content(size: int = 5000, seed: int = 7) -> bytes:
    return random.Random(seed).randbytes(size)  # incompressible, so the gzip stream spans several chunks


def _events(content: bytes, *, chunk_bytes: int = 64, path: str = ABS) -> list[fc.FileChanged]:
    """The workspace.file.changed events a sandbox would send for ``content``, chunked by the real chunker."""
    with cf.chunk_file(io.BytesIO(content), chunk_bytes=chunk_bytes) as chunked:
        return [
            fc.FileChanged(path=path, size=chunked.size, sha256=chunked.sha256, part=c.part, parts=c.parts, data=c.data)
            for c in chunked.chunks()
        ]


def _snapshot_part(names: list[str], part: int, parts: int) -> fc.WorkspaceSnapshot:
    return fc.WorkspaceSnapshot(
        files=tuple(fc.SnapshotEntry(path=f"{ROOT}/{n}", size=1, sha256=_sha(n.encode())) for n in names),
        part=part,
        parts=parts,
    )


# --- chunker ---------------------------------------------------------------------------------------------------------


def test_chunks_decode_to_the_gzip_of_the_file_under_the_chunk_bound():
    content = _content()
    with cf.chunk_file(io.BytesIO(content), chunk_bytes=512) as chunked:
        chunks = list(chunked.chunks())

    assert len(chunks) == chunked.parts > 1
    raw = [base64.b64decode(c.data, validate=True) for c in chunks]
    assert all(len(block) <= 512 for block in raw)
    assert gzip.decompress(b"".join(raw)) == content


def test_every_chunk_carries_the_whole_file_sha256_size_and_its_position():
    content = _content()
    with cf.chunk_file(io.BytesIO(content), chunk_bytes=512) as chunked:
        chunks = list(chunked.chunks())

    assert chunked.sha256 == _sha(content)
    assert chunked.size == len(content)
    assert [c.part for c in chunks] == list(range(len(chunks)))
    assert {c.parts for c in chunks} == {len(chunks)}


def test_an_empty_file_is_one_chunk():
    with cf.chunk_file(io.BytesIO(b""), chunk_bytes=512) as chunked:
        chunks = list(chunked.chunks())

    assert chunked.size == 0
    assert chunked.sha256 == _sha(b"")
    assert len(chunks) == 1
    assert chunks[0].parts == 1


def test_the_source_is_read_in_bounded_blocks():
    class Recorder:
        def __init__(self, data: bytes) -> None:
            self.inner = io.BytesIO(data)
            self.requested: list[int] = []

        def read(self, n: int = -1) -> bytes:
            self.requested.append(n)
            return self.inner.read(n)

    source = Recorder(_content(size=300_000))
    with cf.chunk_file(source, chunk_bytes=4096):
        pass

    assert source.requested
    assert max(source.requested) <= cf.READ_BLOCK


# --- changed assembler: happy path -----------------------------------------------------------------------------------


def test_a_single_part_changed_event_assembles_to_the_file():
    content = b"hello sandbox"
    [event] = _events(content, chunk_bytes=4096)

    assembled = cf.ChangedAssembler().feed(event)

    assert assembled is not None
    assert assembled.data == content
    assert assembled.path == ABS
    assert assembled.sha256 == _sha(content)


def test_parts_arriving_in_order_assemble_only_on_the_last_part():
    content = _content()
    events = _events(content, chunk_bytes=512)
    assembler = cf.ChangedAssembler()

    results = [assembler.feed(e) for e in events]

    assert all(r is None for r in results[:-1])
    assert results[-1] is not None and results[-1].data == content


def test_parts_numbered_from_one_are_accepted_as_well_as_from_zero():
    content = _content()
    one_based = [dataclasses.replace(e, part=e.part + 1) for e in _events(content, chunk_bytes=512)]
    assembler = cf.ChangedAssembler()

    results = [assembler.feed(e) for e in one_based]

    assert results[-1] is not None and results[-1].data == content


# --- changed assembler: refusals ------------------------------------------------------------------------------------


def test_a_sha256_mismatch_is_rejected():
    [event] = _events(b"hello", chunk_bytes=4096)
    forged = dataclasses.replace(event, sha256=_sha(b"other"))

    with pytest.raises(cf.FileBoundError, match="sha256"):
        cf.ChangedAssembler().feed(forged)


def test_a_declared_size_that_does_not_match_the_content_is_rejected():
    [event] = _events(b"hello", chunk_bytes=4096)
    wrong = dataclasses.replace(event, size=99)

    with pytest.raises(cf.FileBoundError, match="size"):
        cf.ChangedAssembler().feed(wrong)


def test_an_out_of_order_part_is_rejected_and_names_the_order():
    events = _events(_content(), chunk_bytes=512)
    assert len(events) >= 3
    assembler = cf.ChangedAssembler()
    assembler.feed(events[0])

    with pytest.raises(cf.FileBoundError, match="order"):
        assembler.feed(events[2])


def test_a_duplicate_part_is_rejected():
    events = _events(_content(), chunk_bytes=512)
    assembler = cf.ChangedAssembler()
    assembler.feed(events[0])
    assembler.feed(events[1])

    with pytest.raises(cf.FileBoundError, match="order"):
        assembler.feed(events[1])


def test_a_part_beyond_the_declared_parts_is_rejected():
    events = _events(_content(), chunk_bytes=512)
    overflow = dataclasses.replace(events[0], part=events[0].parts + 1)

    with pytest.raises(cf.FileBoundError, match="parts"):
        cf.ChangedAssembler().feed(overflow)


def test_a_declared_size_over_the_sync_per_file_limit_is_refused_and_names_the_limit():
    [event] = _events(b"hello", chunk_bytes=4096)
    too_big = dataclasses.replace(event, size=391)

    with pytest.raises(cf.FileBoundError, match="390"):
        cf.ChangedAssembler(max_bytes=390).feed(too_big)


def test_received_bytes_over_the_sync_per_file_limit_are_refused_and_name_the_limit():
    # 380 random bytes gzip to about 400 bytes: the declared size fits the limit, the received stream does not.
    events = _events(_content(size=380), chunk_bytes=64)
    assembler = cf.ChangedAssembler(max_bytes=390)

    with pytest.raises(cf.FileBoundError, match="390"):
        for event in events:
            assembler.feed(event)


def test_a_gzip_stream_that_inflates_past_the_limit_is_refused_and_names_the_limit():
    [event] = _events(b"\x00" * 100_000, chunk_bytes=4096)
    assert event.parts == 1
    lying = dataclasses.replace(event, size=1000)  # declared within the limit, the stream inflates past it

    with pytest.raises(cf.FileBoundError, match="1024"):
        cf.ChangedAssembler(max_bytes=1024).feed(lying)


def test_a_zlib_stream_without_the_gzip_wrapper_is_refused():
    [event] = _events(b"hello", chunk_bytes=4096)
    plain = dataclasses.replace(event, data=base64.b64encode(zlib.compress(b"hello")).decode("ascii"))

    with pytest.raises(cf.FileBoundError):
        cf.ChangedAssembler().feed(plain)


def test_base64_that_does_not_decode_is_refused():
    [event] = _events(b"hello", chunk_bytes=4096)
    broken = dataclasses.replace(event, data="%%%")

    with pytest.raises(cf.FileBoundError, match="base64"):
        cf.ChangedAssembler().feed(broken)


def test_one_assembly_over_the_named_concurrency_default_is_refused():
    assembler = cf.ChangedAssembler(max_concurrent=2)
    for name in ("a", "b"):
        assembler.feed(_events(_content(), chunk_bytes=512, path=f"{ROOT}/{name}.txt")[0])

    with pytest.raises(cf.FileBoundError, match="at most 2"):
        assembler.feed(_events(_content(), chunk_bytes=512, path=f"{ROOT}/c.txt")[0])


def test_the_concurrency_default_is_the_assemblers_own_named_constant():
    assert cf.ChangedAssembler().max_concurrent == cf.ASSEMBLY_MAX_CONCURRENT
    assert not hasattr(fc.LIMITS, "assembly_max_concurrent")  # its own default, not a field of the host limits


def test_drop_all_forgets_every_partial_assembly():
    events = _events(_content(), chunk_bytes=512)
    assembler = cf.ChangedAssembler()
    assembler.feed(events[0])

    assembler.drop_all()

    assert assembler.open_assemblies == 0
    assert assembler.feed(events[0]) is None


def test_idle_assemblies_are_dropped_and_fresh_ones_are_kept():
    now = [0.0]
    assembler = cf.ChangedAssembler(idle_seconds=10.0, clock=lambda: now[0])
    assembler.feed(_events(_content(), chunk_bytes=512)[0])
    now[0] = 5.0
    assembler.feed(_events(_content(seed=9), chunk_bytes=512, path=f"{ROOT}/other.txt")[0])

    now[0] = 12.0

    assert assembler.drop_idle() == 1
    assert assembler.open_assemblies == 1


# --- snapshot collector ----------------------------------------------------------------------------------------------


def test_snapshot_parts_concatenate_in_part_order_even_when_they_arrive_out_of_order():
    collector = cf.SnapshotAssembler(max_entries=10)

    assert collector.feed(_snapshot_part(["c"], part=2, parts=3)) is None
    assert collector.feed(_snapshot_part(["a", "b"], part=0, parts=3)) is None
    entries = collector.feed(_snapshot_part(["d"], part=1, parts=3))

    assert entries is not None
    assert [e.path for e in entries] == [f"{ROOT}/{n}" for n in ("a", "b", "d", "c")]


def test_a_snapshot_over_the_entry_count_is_refused_and_names_the_limit():
    collector = cf.SnapshotAssembler(max_entries=2)
    collector.feed(_snapshot_part(["a", "b"], part=0, parts=2))

    with pytest.raises(cf.FileBoundError, match="at most 2"):
        collector.feed(_snapshot_part(["c"], part=1, parts=2))


def test_a_snapshot_declaring_more_parts_than_the_entry_bound_is_refused():
    collector = cf.SnapshotAssembler(max_entries=2)

    with pytest.raises(cf.FileBoundError, match="parts"):
        collector.feed(_snapshot_part([], part=0, parts=3))


def test_a_duplicate_snapshot_part_is_refused():
    collector = cf.SnapshotAssembler(max_entries=10)
    collector.feed(_snapshot_part(["a"], part=0, parts=2))

    with pytest.raises(cf.FileBoundError, match="order"):
        collector.feed(_snapshot_part(["b"], part=0, parts=2))


# --- shared sync validation ------------------------------------------------------------------------------------------


def test_an_absolute_event_path_becomes_workspace_relative_and_back():
    accepted = cf.validate_sync_path_and_size(ABS, 10, _sha(b"x"))

    assert isinstance(accepted, cf.SyncFile)
    assert accepted.path == "notes/a.txt"
    assert accepted.absolute == ABS


def test_a_path_outside_the_workspace_root_is_refused():
    with pytest.raises(ValidationException):
        cf.validate_sync_path_and_size("/etc/passwd", 10, _sha(b"x"))


def test_a_relative_event_path_is_refused():
    with pytest.raises(ValidationException):
        cf.validate_sync_path_and_size("notes/a.txt", 10, _sha(b"x"))


@pytest.mark.parametrize("path", [f"{ROOT}/.git/config", f"{ROOT}/sub/.git", f"{ROOT}/.GIT/HEAD"])
def test_git_metadata_is_refused(path):
    with pytest.raises(ValidationException, match=r"\.git"):
        cf.validate_sync_path_and_size(path, 10, _sha(b"x"))


def test_published_artifacts_are_refused():
    with pytest.raises(ValidationException):
        cf.validate_sync_path_and_size(f"{ROOT}/artifacts/turn-1/out.txt", 10, _sha(b"x"))


def test_the_runtime_reserved_bridge_directory_is_refused():
    with pytest.raises(ValidationException):
        cf.validate_sync_path_and_size(f"{ROOT}/{BRIDGE_DIR_NAME}/bridge.py", 10, _sha(b"x"))


def test_a_path_that_escapes_the_workspace_is_refused():
    with pytest.raises(ValidationException):
        cf.validate_sync_path_and_size(f"{ROOT}/notes/../../secret", 10, _sha(b"x"))


def test_a_file_over_the_sync_limit_is_skipped_and_the_message_names_the_limit():
    skip = cf.validate_sync_path_and_size(ABS, fc.LIMITS.sync_max_bytes + 1, _sha(b"x"))

    assert isinstance(skip, cf.SyncSkip)
    assert skip.reason == "size"
    assert skip.limit == fc.LIMITS.sync_max_bytes
    assert str(fc.LIMITS.sync_max_bytes) in skip.message


def test_a_new_file_beyond_the_workspace_file_count_is_refused():
    with pytest.raises(ValidationException, match=str(fc.LIMITS.max_files)):
        cf.validate_sync_path_and_size(ABS, 10, _sha(b"x"), file_count=fc.LIMITS.max_files, path_exists=False)


def test_an_existing_file_at_the_count_limit_is_still_accepted():
    accepted = cf.validate_sync_path_and_size(ABS, 10, _sha(b"x"), file_count=fc.LIMITS.max_files, path_exists=True)

    assert isinstance(accepted, cf.SyncFile)


def test_a_malformed_sha256_is_refused():
    with pytest.raises(ValidationException):
        cf.validate_sync_path_and_size(ABS, 10, "NOT-HEX")
