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

from codemie.repository.category_usage import CategoryUsage, _sources, category_usage_names, count_category_usage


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


def test_counts_all_four_entity_types():
    session = _session([("c1", 2, 1)], [("c1", 0, 3)], [("c1", 4, 0)], [("c1", 5, 7)])

    usage = count_category_usage(session, ["c1"])["c1"]

    assert (usage.marketplace_assistants, usage.project_assistants) == (2, 1)
    assert (usage.marketplace_workflows, usage.project_workflows) == (0, 3)
    assert (usage.marketplace_hosted_apps, usage.project_hosted_apps) == (4, 0)
    assert (usage.marketplace_skills, usage.project_skills) == (5, 7)
    assert usage.total == 22
    assert session.exec.call_count == 4


def test_unused_category_has_zeros_and_every_id_present():
    session = _session([("c1", 1, 0)], [], [], [])

    result = count_category_usage(session, ["c1", "unused"])

    assert result["unused"] == CategoryUsage()
    assert result["unused"].total == 0
    assert result["c1"].total == 1


def test_hosted_apps_exclude_deleted_and_null_is_global_counts_as_project():
    session = _session([], [], [], [])

    count_category_usage(session, ["c1"])

    assert "deleted_at is null" not in _sql(session, 0)
    assert "deleted_at is null" not in _sql(session, 1)
    assert "deleted_at is null" in _sql(session, 2)
    assert "deleted_at" not in _sql(session, 3)
    # Marketplace only for the source's own expression; everything else (incl. NULL) is project
    for i in range(4):
        assert _sql(session, i).count("case when") == 2
    for i in range(3):
        assert "is_global is true" in _sql(session, i)


def test_an_item_tagged_twice_with_one_category_counts_once():
    session = _session([], [], [], [])

    count_category_usage(session, ["c1"])

    # Each (item, category) pair is counted once: the unnested rows are made distinct by the item id first.
    for i in range(4):
        sql = _sql(session, i)
        assert "select distinct" in sql
        assert ".id," in sql or ".id as" in sql


def test_inner_select_is_narrowed_by_the_indexed_categories_filter():
    session = _session([], [], [], [])

    count_category_usage(session, ["c1", "c2"])

    # ``?|`` (served by the GIN index) narrows the unnested items; the outer IN keeps only the asked ids.
    for i in range(4):
        sql = _sql(session, i)
        inner, outer = sql.split(") as anon_1")
        assert "categories ?| array[" in inner
        assert "category_id in" in outer


def test_names_use_the_same_rule_as_the_counts():
    session = _session([("Bot",)], [("Flow",)], [("App",)], [("Skill",)])

    names = category_usage_names(session, "c1", ["assistants", "workflows", "hosted_apps", "skills"], 10)

    assert names == {
        "assistants": [("Bot",)],
        "workflows": [("Flow",)],
        "hosted_apps": [("App",)],
        "skills": [("Skill",)],
    }
    for i in range(4):
        sql = _sql(session, i)
        assert "categories ?| array[" in sql
        assert "order by" in sql
        assert "limit" in sql
    assert "deleted_at is null" not in _sql(session, 0)
    assert "deleted_at is null" not in _sql(session, 1)
    assert "deleted_at is null" in _sql(session, 2)
    assert "deleted_at" not in _sql(session, 3)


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
    counts = CategoryUsage(1, 2, 3, 4, 5, 6, 7, 8).as_counts()

    assert counts["total_usage_count"] == 36
    assert counts["marketplace_workflow_count"] == 3
    assert counts["project_hosted_app_count"] == 6
    assert counts["marketplace_skill_count"] == 7
    assert counts["project_skill_count"] == 8


def test_sources_keep_their_sql_shape_and_carry_their_own_marketplace_expression():
    sources = _sources()

    assert [(src.model.__name__, src.live_only, src.kind) for src in sources] == [
        ("Assistant", False, "assistants"),
        ("WorkflowConfig", False, "workflows"),
        ("HostedApplications", True, "hosted_apps"),
        ("Skill", False, "skills"),
    ]
    assert [(src.marketplace_attr, src.project_attr) for src in sources] == [
        ("marketplace_assistants", "project_assistants"),
        ("marketplace_workflows", "project_workflows"),
        ("marketplace_hosted_apps", "project_hosted_apps"),
        ("marketplace_skills", "project_skills"),
    ]
    for src in sources[:3]:
        expression = str(src.marketplace.compile(dialect=postgresql.dialect())).lower()
        assert expression.endswith(".is_global is true")


def test_skills_are_marketplace_only_when_public():
    skills = _sources()[3]
    compiled = skills.marketplace.compile(dialect=postgresql.dialect())

    assert str(compiled).lower().endswith(".visibility = %(visibility_1)s")
    assert compiled.params == {"visibility_1": "PUBLIC"} or compiled.params == {"visibility_1": "public"}


def test_grouped_query_reads_the_source_expression_not_is_global_from_the_model():
    session = _session([], [], [], [])

    count_category_usage(session, ["c1"])

    for i in range(3):
        sql = _sql(session, i)
        assert sql.count("is_global") == 1
        assert "is_global is true as is_marketplace" in sql
        assert "anon_1.is_marketplace" in sql
    assert "is_global" not in _sql(session, 3)
    assert "visibility = %(visibility_1)s as is_marketplace" in _sql(session, 3)


def test_only_array_valued_categories_are_read():
    session = _session([], [], [], [], [], [], [], [])

    count_category_usage(session, ["c1"])
    category_usage_names(session, "c1", ["assistants", "workflows", "hosted_apps", "skills"], 10)

    for i in range(8):
        compiled = session.exec.call_args_list[i].args[0].compile(dialect=postgresql.dialect())
        sql = str(compiled).lower()
        assert "jsonb_typeof(" in sql
        assert "categories ?| array[" in sql
        assert "array" in compiled.params.values()
