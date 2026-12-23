# Copyright 2026 EPAM Systems, Inc. (“EPAM”)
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

from __future__ import annotations

from datetime import timedelta
from hashlib import sha256
from typing import Final, NamedTuple

from sqlalchemy.engine import Connection, Engine

from codemie.configs.logger import logger
from codemie_acs.repository.history_digest import (
    DIGEST_CHAINS,
    NewDigest,
    StoredDigest,
    covered_lines,
    current_snapshot,
    database_time,
    digest_by_id,
    digest_by_value,
    insert_digest,
    last_digest,
    use_utc,
)
from codemie_acs.repository.locks import job_transaction
from codemie_acs.repository.sqlstate import sqlstate_of

EARLY_RUN_SHARE: Final = 0.1


class DigestCheck(NamedTuple):
    stored: str
    recomputed: str | None
    matches: bool


def _compute(
    connection: Connection, chain: str, previous_digest: str, snapshot: str, previous_snapshot: str | None
) -> tuple[str, int]:
    use_utc(connection)
    digest = sha256()
    for item in (chain, previous_digest, snapshot):
        digest.update(f"{item}\n".encode())
    row_count = 0
    for line in covered_lines(connection, chain, snapshot, previous_snapshot):
        digest.update(f"{line}\n".encode())
        row_count += 1
    return digest.hexdigest(), row_count


def _recompute(connection: Connection, stored: StoredDigest) -> str | None:
    previous_snapshot = None
    if stored.previous_digest:
        predecessor = digest_by_value(connection, stored.chain, stored.previous_digest)
        if predecessor is None:
            return None
        previous_snapshot = predecessor.snapshot
    digest, _row_count = _compute(connection, stored.chain, stored.previous_digest, stored.snapshot, previous_snapshot)
    return digest


def verify_digest(engine: Engine, digest_id: int) -> DigestCheck:
    with engine.begin() as connection:
        stored = digest_by_id(connection, digest_id)
        if stored is None:
            raise LookupError(f"no history digest {digest_id}")
        recomputed = _recompute(connection, stored)
    return DigestCheck(stored.digest, recomputed, recomputed == stored.digest)


def _came_too_early(connection: Connection, last: StoredDigest, interval: timedelta) -> bool:
    age = database_time(connection) - last.created_at
    return timedelta(0) <= age < interval * (1 - EARLY_RUN_SHARE)


def _digest_chain(engine: Engine, chain: str, interval: timedelta) -> None:
    with job_transaction(engine) as connection:
        last = last_digest(connection, chain)
        if last is not None and _came_too_early(connection, last, interval):
            return
        previous_digest = "" if last is None else last.digest
        snapshot = current_snapshot(connection)
        digest, row_count = _compute(
            connection, chain, previous_digest, snapshot, None if last is None else last.snapshot
        )
        insert_digest(connection, NewDigest(chain, snapshot, previous_digest, digest, row_count))
    logger.info(
        f"acs_history_digest: chain={chain}, digest={digest}, previous={previous_digest or 'none'}, "
        f"rows={row_count}, snapshot={snapshot}, domain=acs"
    )


def history_digest_job(engine: Engine, interval: timedelta) -> None:
    failures: list[Exception] = []
    for chain in DIGEST_CHAINS:
        try:
            _digest_chain(engine, chain, interval)
        except Exception as error:
            logger.warning(
                f"acs_history_digest_failed: chain={chain}, error_type={type(error).__name__}, "
                f"sqlstate={sqlstate_of(error)}, domain=acs"
            )
            failures.append(error)
    if failures:
        raise failures[0]
