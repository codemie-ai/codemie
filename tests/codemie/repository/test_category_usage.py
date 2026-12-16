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

"""Tests for the shared category usage counting."""

from unittest.mock import MagicMock

from sqlalchemy.dialects import postgresql

from codemie.repository.category_usage import CategoryUsage, category_usage_names, count_category_usage


def _session(*per_model_rows):
    session = MagicMock()
    results = []
    for rows in per_model_rows:
        r = MagicMock()
        r.all.return_value = rows
        results.append(r)
    session.exec.side_effect = results
    return session


def _sql(session, index):
    return str(session.exec.call_args_list[index].args[0].compile(dialect=postgresql.dialect())).lower()


def test_counts_all_three_entity_types():
    session = _session([("c1", 2, 1)], [("c1", 0, 3)], [("c1", 4, 0)])

    usage = count_category_usage(session, ["c1"])["c1"]

    assert (usage.marketplace_assistants, usage.project_assistants) == (2, 1)
    assert (usage.marketplace_workflows, usage.project_workflows) == (0, 3)
    assert (usage.marketplace_hosted_apps, usage.project_hosted_apps) == (4, 0)
    assert usage.total == 10
    assert session.exec.call_count == 3


def test_unused_category_has_zeros_and_every_id_present():
    session = _session([("c1", 1, 0)], [], [])

    result = count_category_usage(session, ["c1", "unused"])

    assert result["unused"] == CategoryUsage()
    assert result["unused"].total == 0
    assert result["c1"].total == 1


def test_hosted_apps_exclude_deleted_and_null_is_global_counts_as_project():
    session = _session([], [], [])

    count_category_usage(session, ["c1"])

    assert "deleted_at is null" not in _sql(session, 0)
    assert "deleted_at is null" not in _sql(session, 1)
    assert "deleted_at is null" in _sql(session, 2)
    # marketplace only for is_global IS true; everything else (incl. NULL) is project
    for i in range(3):
        sql = _sql(session, i)
        assert "is true" in sql
        assert sql.count("case when") == 2


def test_an_item_tagged_twice_with_one_category_counts_once():
    session = _session([], [], [])

    count_category_usage(session, ["c1"])

    # Each (item, category) pair is counted once: the unnested rows are made distinct by the item id first.
    for i in range(3):
        sql = _sql(session, i)
        assert "select distinct" in sql
        assert ".id," in sql or ".id as" in sql


def test_inner_select_is_narrowed_by_the_indexed_categories_filter():
    session = _session([], [], [])

    count_category_usage(session, ["c1", "c2"])

    # ``?|`` (served by the GIN index) narrows the unnested items; the outer IN keeps only the asked ids.
    for i in range(3):
        sql = _sql(session, i)
        inner, outer = sql.split(") as anon_1")
        assert "categories ?| array[" in inner
        assert "category_id in" in outer


def test_names_use_the_same_rule_as_the_counts():
    session = _session([("Bot",)], [("Flow",)], [("App",)])

    names = category_usage_names(session, "c1", ["assistants", "workflows", "hosted_apps"], 10)

    assert names == {"assistants": [("Bot",)], "workflows": [("Flow",)], "hosted_apps": [("App",)]}
    for i in range(3):
        sql = _sql(session, i)
        assert "categories ?| array[" in sql
        assert "order by" in sql
        assert "limit" in sql
    assert "deleted_at is null" not in _sql(session, 0)
    assert "deleted_at is null" not in _sql(session, 1)
    assert "deleted_at is null" in _sql(session, 2)


def test_names_query_only_the_asked_kinds():
    session = _session([("App",)])

    names = category_usage_names(session, "c1", ["hosted_apps"], 10)

    assert names == {"hosted_apps": [("App",)]}
    assert session.exec.call_count == 1
    assert "hosted_applications" in _sql(session, 0)


def test_empty_ids_runs_no_queries():
    session = _session()

    assert count_category_usage(session, []) == {}
    session.exec.assert_not_called()


def test_as_counts_shape():
    counts = CategoryUsage(1, 2, 3, 4, 5, 6).as_counts()

    assert counts["total_usage_count"] == 21
    assert counts["marketplace_workflow_count"] == 3
    assert counts["project_hosted_app_count"] == 6
