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

from __future__ import annotations

import base64
import json
import logging

import pytest

from codemie.service.integration_gateway import caller_credentials
from codemie.service.integration_gateway.caller_credentials import find_method_override
from codemie.service.integration_gateway.catalogue import NameList, load_catalogue
from codemie.service.integration_gateway.contract.loader import contract_path, validator
from codemie.service.integration_gateway.types import E5Request
from codemie.service.integration_gateway.urls import url_for_audit

VECTORS = json.loads(contract_path("vectors/caller_credentials.json").read_text())
CATALOGUE = load_catalogue()


def _listed(case: dict) -> NameList:
    """One list for every integration type (§5.8, C133): the catalogue's type-neutral method overrides."""
    return CATALOGUE.method_overrides


CASES = VECTORS["cases"]
REFUSED_VALUES = ("SECRETVALUE123", "PUT")


def _request(case: dict) -> E5Request:
    body = base64.b64decode(case["body_base64"]) if "body_base64" in case else case.get("body", "").encode()
    return E5Request(
        header_names=tuple(case.get("header_names", ())),
        body_prefix=body,
        body_complete=case.get("body_complete", True),
        raw_query=case.get("raw_query"),
        content_type=case.get("content_type"),
    )


def test_vector_file_validates_against_its_schema():
    validator("vectors.schema.json#/$defs/caller_credentials").validate(VECTORS)


def test_vectors_cover_both_outcomes_and_every_rule_type():
    assert {c["expected"] for c in CASES} == {"refused", "pass"}
    assert {c["integration_type"] for c in CASES if c["expected"] == "refused"} >= {"gitlab", "jira", "jira-cloud"}


def test_no_per_type_caller_credentials():
    """AC17 (§5.8): caller credentials follow one rule, with no per-type name list in the contract or the backend."""
    assert not hasattr(CATALOGUE, "refused_names")
    assert all(not hasattr(rule, "caller_credentials") for rule in CATALOGUE.rules)
    assert not hasattr(caller_credentials, "find_caller_credential")


def test_gitlab_credential_names_follow_the_one_rule():
    """The former GitLab list (`private-token`, `job_token`, ...) is not special any more: such a request passes."""
    request = E5Request(
        header_names=("private-token", "job-token"),
        body_prefix=b'{"access_token": "SECRETVALUE123"}',
        body_complete=True,
        raw_query="private_token=SECRETVALUE123&job_token=SECRETVALUE123",
        content_type="application/json",
    )
    assert find_method_override(request, CATALOGUE.method_overrides) is False


def test_method_overrides_are_one_type_neutral_contract_list():
    assert CATALOGUE.method_overrides == NameList(
        headers=frozenset({"x-http-method-override", "x-http-method", "x-method-override"}),
        params=frozenset({"_method"}),
    )


def test_module_holds_no_literal_list_keyed_by_path_class():
    assert not hasattr(caller_credentials, "CREDENTIAL_NAMES")
    assert not hasattr(caller_credentials, "CREDENTIAL_HEADERS")


@pytest.mark.parametrize("case", CASES, ids=[c["name"] for c in CASES])
def test_vector(case):
    assert find_method_override(_request(case), _listed(case)) is (case["expected"] == "refused")


def test_refused_values_never_reach_a_log_record(caplog):
    caplog.set_level(logging.DEBUG)
    for case in CASES:
        find_method_override(_request(case), _listed(case))
    for record in caplog.records:
        text = record.getMessage() + repr(record.args)
        assert not any(value in text for value in REFUSED_VALUES)


def test_audit_url_of_a_refused_query_holds_no_value():
    for case in CASES:
        if case["expected"] == "refused" and case.get("raw_query"):
            url = f"https://gitlab.example.com/group/repo.git/info/refs?{case['raw_query']}"
            audited = url_for_audit(url, "git", credential_hit=True)
            assert not any(value in audited for value in REFUSED_VALUES)
