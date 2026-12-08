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

import pytest

from codemie.core.a2ui import catalog
from codemie.core.a2ui.envelopes import components_of
from codemie.service.conversation import a2ui_intake
from codemie.service.external_agent.frames import question_card


def _ask(**overrides):
    payload = {
        "question_id": "q-123",
        "questions": [
            {
                "question": "Which database?",
                "header": "Database",
                "options": [
                    {"label": "Postgres", "description": "Relational"},
                    {"label": "Mongo", "description": ""},
                ],
                "multiSelect": False,
            },
            {
                "question": "Which features?",
                "header": "Features",
                "options": [{"label": "Auth", "description": "Login"}, {"label": "Search", "description": "Find"}],
                "multiSelect": True,
            },
        ],
    }
    payload.update(overrides)
    return payload


def _pickers(envelopes):
    return [c for c in components_of(envelopes) if c.get("component") == "ChoicePicker"]


def _reachable(components):
    by_id = {c["id"]: c for c in components}
    seen, queue = set(), ["root"]
    while queue:
        current = queue.pop()
        if current in seen or current not in by_id:
            continue
        seen.add(current)
        queue.extend(catalog.referenced_ids(by_id[current]))
    return [by_id[i] for i in seen]


def test_card_validates_with_root_and_uses_question_id_as_surface():
    envelopes = question_card(_ask())

    assert catalog.validate_envelopes(envelopes, root_id="root") == []
    surface_ids = {v["surfaceId"] for e in envelopes for k, v in e.items() if k != "version"}
    assert surface_ids == {"q-123"}


def test_variant_follows_multi_select():
    first, second = _pickers(question_card(_ask()))

    assert first["variant"] == "mutuallyExclusive"
    assert second["variant"] == "multipleSelection"
    assert first["label"] == "Which database?"


def test_description_folded_into_label_and_value_is_plain_label():
    first, _ = _pickers(question_card(_ask()))

    assert first["options"] == [
        {"label": "Postgres — Relational", "value": "Postgres"},
        {"label": "Mongo", "value": "Mongo"},
    ]


@pytest.mark.parametrize(
    ("label", "description", "expected"),
    [("yes", "yes", "yes"), ("Yes", " yes ", "Yes"), ("yes", "proceed", "yes — proceed")],
)
def test_description_equal_to_label_is_dropped(label, description, expected):
    payload = {
        "question_id": "q-9",
        "questions": [{"question": "Proceed?", "options": [{"label": label, "description": description}]}],
    }
    (picker,) = _pickers(question_card(payload))

    assert picker["options"] == [{"label": expected, "value": label}]


def test_pickers_bind_answers_by_index():
    first, second = _pickers(question_card(_ask()))

    assert first["value"] == {"path": "/answers/0"}
    assert second["value"] == {"path": "/answers/1"}


def test_header_text_is_reachable():
    texts = [c.get("text") for c in _reachable(components_of(question_card(_ask()))) if c["component"] == "Text"]

    assert "Database" in texts and "Features" in texts


def test_reachable_submit_button_named_answer():
    reachable = _reachable(components_of(question_card(_ask())))

    assert a2ui_intake._button_event_names(reachable) == {"answer"}


def test_card_is_answerable_by_intake():
    envelopes = question_card(_ask())
    seed = {"answers": {"0": [], "1": []}}

    assert a2ui_intake.unanswerable_seed_paths(envelopes, seed) == []
    answer = {"answers": {"0": ["Postgres"], "1": ["Auth", "Search"]}}
    assert a2ui_intake.unanswerable_seed_paths(envelopes, answer) == []
    assert a2ui_intake.unanswerable_seed_paths(envelopes, {"answers": {"0": ["Postgres — Relational"]}}) == ["answers"]


@pytest.mark.parametrize(
    "payload",
    [
        {"question_id": "q", "questions": []},
        {"question_id": "q"},
        {"questions": [{"question": "x", "header": "h", "options": [{"label": "a"}], "multiSelect": False}]},
        {"question_id": "q", "questions": [{"header": "h", "options": [{"label": "a"}], "multiSelect": False}]},
        {"question_id": "q", "questions": [{"question": "x", "header": "h", "options": [{"description": "d"}]}]},
        {"question_id": "q", "questions": "nope"},
        "nope",
    ],
)
def test_invalid_input_raises_value_error(payload):
    with pytest.raises(ValueError):
        question_card(payload)


def test_question_without_header_or_options_is_a_free_text_field():
    """The runtime sends a form field with no choices as ``options: []`` and no header (live walk B1)."""
    envelopes = question_card({"question_id": "q-7", "questions": [{"question": "Which branch?", "options": []}]})
    components = next(e for e in envelopes if "updateComponents" in e)["updateComponents"]["components"]
    by_id = {c["id"]: c for c in components}

    assert "q0-header" not in by_id
    assert by_id["q0-text"]["component"] == "TextField"
    assert by_id["q0-text"]["label"] == "Which branch?"
    assert by_id["q0-text"]["value"] == {"path": "/answers/0"}
    assert a2ui_intake.unanswerable_seed_paths(envelopes, {"answers": {"0": "main"}}) == []


def test_missing_options_key_is_also_free_text():
    envelopes = question_card({"question_id": "q-8", "questions": [{"question": "Why?"}]})
    components = next(e for e in envelopes if "updateComponents" in e)["updateComponents"]["components"]

    assert any(c["component"] == "TextField" for c in components)
