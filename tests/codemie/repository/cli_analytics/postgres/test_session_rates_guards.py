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

"""Text pins (no database) of the guards on a stored price meta: the version key and the meta rate cast."""

from __future__ import annotations

from codemie.repository.cli_analytics.postgres import rollups, session_rates
from codemie.repository.cli_analytics.postgres.kind_masks import RATE_COLUMNS


def test_the_meta_key_hashes_the_models_or_an_empty_object_and_exists_only_with_a_meta() -> None:
    expr = dict(rollups._SESSION_DIMS_VALUES)["price_meta_key"]

    assert expr == (
        "CASE WHEN jsonb_exists(lv.v, 'price_meta') "
        "THEN left(md5(coalesce(lv.v->'price_meta'->'models', '{}'::jsonb)::text), 16) END"
    )
    assert "?" not in expr  # no operator that a placeholder rewrite could take


def test_the_meta_rate_cast_is_reached_only_for_a_number_inside_the_range() -> None:
    sql = session_rates._meta_rate("input")

    assert sql == (
        "CASE WHEN jsonb_typeof(pm.v -> 'input') = 'number' THEN "
        "CASE WHEN (pm.v ->> 'input')::numeric BETWEEN 0 AND 1E+300 THEN (pm.v ->> 'input')::numeric::float8 END END"
    )
    assert float(session_rates.META_RATE_CAST_MAX) < 1.7e308


def test_the_sql_bound_admits_no_negative_rate_in_any_arm() -> None:
    bound = session_rates._within_bound("$r")

    for column in RATE_COLUMNS:
        assert f"ELSE pv.{column} BETWEEN 0 AND 0.001::float8 END" in bound
