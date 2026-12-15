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

from codemie.rest_api.models.user_preferences import (
    FavoritesData,
    FavoritesListResponse,
    HostedFavoritesListResponse,
)


def test_favorites_data_defaults_hosted_applications_empty():
    data = FavoritesData(**{"assistants": ["a"], "workflows": ["w"], "skills": ["s"]})

    assert data.hosted_applications == []


def test_favorites_data_round_trips_four_keys():
    payload = {
        "assistants": ["a"],
        "workflows": ["w"],
        "skills": ["s"],
        "hosted_applications": ["h"],
    }

    restored = FavoritesData.model_validate(FavoritesData(**payload).model_dump())

    assert restored.model_dump() == payload


def test_hosted_and_sibling_responses_share_envelope_base():
    shared = set(FavoritesListResponse.__mro__) & set(HostedFavoritesListResponse.__mro__)
    envelope_bases = {
        c
        for c in shared
        if hasattr(c, "model_fields") and {"page", "per_page", "total", "pages"} <= set(c.model_fields)
    }

    assert envelope_bases - {FavoritesListResponse, HostedFavoritesListResponse}
    assert HostedFavoritesListResponse(data=[{"id": "x"}], page=0, per_page=12, total=1, pages=1).data == [{"id": "x"}]
