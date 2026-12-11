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

"""The CodeMinions event repository tests re-run on PostgreSQL; need an isolated PostgreSQL database.

The bodies and the ``repo``/``sid`` fixtures come from the sqlite module; only ``engine`` differs. Missing tables
are created (an already migrated database is used as is), and each test's session row is deleted afterwards, which
cascades to its events and position.
"""

from __future__ import annotations

import os

import pytest
from sqlalchemy import create_engine, text

from tests.codemie.repository import test_codeminions_event_repository as cases

pytestmark = pytest.mark.skipif(
    not os.environ.get("HOSTED_TEST_DATABASE_URL"),
    reason="Set HOSTED_TEST_DATABASE_URL to an isolated PostgreSQL database",
)


@pytest.fixture
def engine():
    engine = create_engine(os.environ["HOSTED_TEST_DATABASE_URL"])
    with engine.begin() as conn:  # the lock keeps parallel workers from racing on a fresh database
        conn.execute(text("SELECT pg_advisory_xact_lock(hashtext('codeminions_event_repository_pg'))"))
        for table in cases.TABLES:
            table.create(conn, checkfirst=True)
    yield engine
    engine.dispose()


repo = cases.repo
sid = cases.sid

test_store_twice_and_overlap_keeps_one_row_and_never_regresses = (
    cases.test_store_twice_and_overlap_keeps_one_row_and_never_regresses
)
test_stored_row_maps_event_fields = cases.test_stored_row_maps_event_fields
test_stale_generation_store_and_ack_change_nothing = cases.test_stale_generation_store_and_ack_change_nothing
test_store_and_ack_without_position_are_stale = cases.test_store_and_ack_without_position_are_stale
test_empty_batch_runs_only_the_guard = cases.test_empty_batch_runs_only_the_guard
test_open_generation_compare_and_set_and_start_seq = cases.test_open_generation_compare_and_set_and_start_seq
test_same_seq_in_two_generations_both_kept = cases.test_same_seq_in_two_generations_both_kept
test_concurrent_first_open_creates_one_row = cases.test_concurrent_first_open_creates_one_row
test_ack_capped_at_stored_seq = cases.test_ack_capped_at_stored_seq
test_store_refuses_batch_leaving_a_hole_below_it = cases.test_store_refuses_batch_leaving_a_hole_below_it
test_page_after_walks_the_ordinals_without_repeats = cases.test_page_after_walks_the_ordinals_without_repeats
test_page_after_orders_gateway_rows_among_host_rows_by_ordinal = (
    cases.test_page_after_orders_gateway_rows_among_host_rows_by_ordinal
)
test_host_batches_are_host_origin_with_increasing_ordinals = (
    cases.test_host_batches_are_host_origin_with_increasing_ordinals
)
test_host_stream_readers_ignore_gateway_rows = cases.test_host_stream_readers_ignore_gateway_rows
test_concurrent_batches_get_disjoint_ordinals = cases.test_concurrent_batches_get_disjoint_ordinals
test_events_between_reads_the_window_of_one_generation_by_seq = (
    cases.test_events_between_reads_the_window_of_one_generation_by_seq
)
test_newest_checkpoint_at_or_below_a_seq_looks_back_across_generations = (
    cases.test_newest_checkpoint_at_or_below_a_seq_looks_back_across_generations
)
test_busy_refusal_for_matches_only_a_busy_refusal_of_that_message_in_sql = (
    cases.test_busy_refusal_for_matches_only_a_busy_refusal_of_that_message_in_sql
)

test_gateway_refusal_in_turn_window = cases.test_gateway_refusal_in_turn_window
test_gateway_refusal_in_turn_since_excludes_older_rows = cases.test_gateway_refusal_in_turn_since_excludes_older_rows
test_gateway_refusal_in_turn_ignores_agent_source_refusals = (
    cases.test_gateway_refusal_in_turn_ignores_agent_source_refusals
)
test_gateway_refusal_in_turn_uses_the_callers_session = cases.test_gateway_refusal_in_turn_uses_the_callers_session

# Turn boundaries and turn id rotation (spec §1).
test_finished_turns_counts_turn_ends_and_stops_never_setup_done = (
    cases.test_finished_turns_counts_turn_ends_and_stops_never_setup_done
)
test_turn_start_ordinal_agrees_with_finished_turns = cases.test_turn_start_ordinal_agrees_with_finished_turns
test_finished_turns_of_a_session_with_no_boundary_is_empty = (
    cases.test_finished_turns_of_a_session_with_no_boundary_is_empty
)
test_turn_end_takes_the_current_turn_id_and_the_session_rotates = (
    cases.test_turn_end_takes_the_current_turn_id_and_the_session_rotates
)
test_resent_turn_end_changes_nothing = cases.test_resent_turn_end_changes_nothing
test_session_stopped_mid_turn_rotates = cases.test_session_stopped_mid_turn_rotates
test_a_stop_right_after_a_turn_end_takes_no_turn_id_and_rotates_nothing = (
    cases.test_a_stop_right_after_a_turn_end_takes_no_turn_id_and_rotates_nothing
)
test_a_stop_after_the_user_wrote_again_ends_that_turn = cases.test_a_stop_after_the_user_wrote_again_ends_that_turn
test_two_sessions_never_share_a_turn_id = cases.test_two_sessions_never_share_a_turn_id
test_batch_with_two_boundaries_rotates_twice_in_ordinal_order = (
    cases.test_batch_with_two_boundaries_rotates_twice_in_ordinal_order
)
test_session_without_a_turn_id_stamps_nothing_and_stays_null = (
    cases.test_session_without_a_turn_id_stamps_nothing_and_stays_null
)
test_agent_contexts_read_snapshot_position_mark_and_answered_ids_grouped = (
    cases.test_agent_contexts_read_snapshot_position_mark_and_answered_ids_grouped
)
