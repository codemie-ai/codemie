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

"""An assistant whose registered kind refuses publishing cannot be published through the review queue."""

from types import SimpleNamespace
from unittest.mock import patch

import pytest

from codemie.rest_api.models.assistant import AssistantType
from codemie.service.external_agent import kinds
from codemie.service.external_agent.kinds import ExternalAgentKind, ExternalAgentRefused
from codemie.service.marketplace_management import queue_service as qs
from codemie.service.marketplace_management.queue_service import MarketplaceQueueService


UNPUBLISHABLE = "test_unpublishable"
REFUSAL = "test_not_publishable"


@pytest.fixture
def service():
    return MarketplaceQueueService()


@pytest.fixture(autouse=True)
def unpublishable_kind():
    """A registered kind that runs nowhere and refuses publishing; the registry is restored afterwards."""
    with patch.dict(kinds._KINDS):
        kinds.register(ExternalAgentKind(name=UNPUBLISHABLE, runs_on=frozenset(), reason="r", publish_refusal=REFUSAL))
        yield


def _row(assistant_type, assistant_id="a-1", assistant_ids=()):
    return SimpleNamespace(id=assistant_id, type=assistant_type, assistant_ids=list(assistant_ids))


@pytest.mark.parametrize("operation", ["approve", "force_publish"])
def test_an_unpublishable_kind_is_refused_before_the_decision(service, operation):
    with (
        patch.object(qs.Assistant, "find_by_id", return_value=_row(UNPUBLISHABLE)),
        patch.object(service, "decide") as decide,
    ):
        with pytest.raises(ExternalAgentRefused) as exc_info:
            getattr(service, operation)("a-1", "admin")

    assert exc_info.value.details == {"reason": REFUSAL, "assistant_id": "a-1"}
    decide.assert_not_called()


@pytest.mark.parametrize("operation", ["approve", "force_publish"])
def test_regular_assistant_goes_on_to_the_decision(service, operation):
    with (
        patch.object(qs.Assistant, "find_by_id", return_value=_row(AssistantType.CODEMIE)),
        patch.object(service, "decide") as decide,
    ):
        getattr(service, operation)("a-1", "admin")

    decide.assert_called_once()


@pytest.mark.parametrize("operation", ["approve", "force_publish"])
def test_unknown_assistant_is_left_to_the_decision_to_report(service, operation):
    with patch.object(qs.Assistant, "find_by_id", return_value=None), patch.object(service, "decide") as decide:
        getattr(service, operation)("a-1", "admin")

    decide.assert_called_once()


@pytest.mark.parametrize("operation", ["approve", "force_publish"])
def test_parent_holding_an_unpublishable_sub_assistant_is_refused_before_the_decision(service, operation):
    rows = {
        "a-1": _row(AssistantType.CODEMIE, assistant_ids=["missing", "s-1"]),
        "s-1": _row(UNPUBLISHABLE, assistant_id="s-1"),
    }
    with (
        patch.object(qs.Assistant, "find_by_id", side_effect=rows.get),
        patch.object(service, "decide") as decide,
    ):
        with pytest.raises(ExternalAgentRefused) as exc_info:
            getattr(service, operation)("a-1", "admin")

    assert exc_info.value.details == {"reason": REFUSAL, "assistant_id": "s-1"}
    decide.assert_not_called()
