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

"""The automatic detector leaves a run that waits for the user alone: its record has no owner (AC8).

A run stopped for sign-in releases its record as an interruption, so the record has no owner and no expiry.
The real package detector must not take it over.
"""

import threading
from unittest.mock import MagicMock

from codemie_enterprise.workflow_recovery import RecoveryRecord
from codemie_enterprise.workflow_recovery.detector import Outcome, RecoveryDetector
from codemie_enterprise.workflow_recovery.leader_lock import ProgressMark
from codemie_enterprise.workflow_recovery.models import RecoveryCandidate


def _detector(record: RecoveryRecord) -> RecoveryDetector:
    store = MagicMock()
    store.get.return_value = record
    lock = MagicMock()
    lock.is_held.return_value = True
    return RecoveryDetector(
        port=MagicMock(),
        port_caller=MagicMock(),
        store=store,
        reader=MagicMock(),
        lock=lock,
        progress=ProgressMark(),
        lease_stale_after=60,
        stop=threading.Event(),
    )


def test_record_with_no_owner_is_skipped():
    candidate = RecoveryCandidate(execution_id="exec-1", status="IN_PROGRESS", generation=2)
    detector = _detector(RecoveryRecord(execution_id="exec-1", owner_pod_id=None, generation=2))

    verdicts = detector.evaluate([candidate]).verdicts

    assert [verdict.outcome for verdict in verdicts] == [Outcome.SKIP_NO_OWNER]


def test_candidate_that_is_not_in_progress_is_skipped():
    """A run stopped for sign-in has the status AUTHENTICATION_REQUIRED: the backend lists no candidate for it."""
    candidate = RecoveryCandidate(execution_id="exec-1", status="RECOVERING", generation=2)
    detector = _detector(RecoveryRecord(execution_id="exec-1", owner_pod_id=None, generation=2))

    verdicts = detector.evaluate([candidate]).verdicts

    assert [verdict.outcome for verdict in verdicts] == [Outcome.SKIP_OTHER]
