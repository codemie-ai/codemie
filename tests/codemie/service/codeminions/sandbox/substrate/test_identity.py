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

from types import SimpleNamespace

import pytest

from codemie.service.codeminions.sandbox import providers
from codemie.service.codeminions.sandbox.identity import SandboxIdentity
from codemie.service.codeminions.sandbox.substrate import identity as identity_module
from codemie.service.codeminions.sandbox.substrate.identity import SubstrateIdentityVerifier
from codemie.service.integration_gateway.types import Deny, DenyReason, VerifiedIdentity

ATESPACE = "team-atespace-7"
CLAIM = "actor.ate.dev"


@pytest.fixture(autouse=True)
def _expected(monkeypatch):
    monkeypatch.setattr(
        identity_module.SubstrateSettings, "load", classmethod(lambda cls: SimpleNamespace(atespace=ATESPACE))
    )


def _identity(claim) -> VerifiedIdentity:
    claims = {} if claim is None else {CLAIM: claim}
    return VerifiedIdentity(kind="sandbox", iss="i", sub="s", aud=("a",), exp=1, claims=claims)


def _claim(**overrides):
    return {"atespace": ATESPACE, "actorName": "actor-1", "actorUID": "uid-1", **overrides}


BAD = Deny(DenyReason.INVALID_CALLER, "invalid actor claim")


def test_valid_claim_maps_to_sandbox_identity():
    assert SubstrateIdentityVerifier().identify(_identity(_claim())) == SandboxIdentity(
        "substrate", ATESPACE, "actor-1", "uid-1"
    )


def test_default_token_location_is_bearer_authorization():
    verifier = SubstrateIdentityVerifier()
    assert (verifier.token_header, verifier.token_scheme) == ("authorization", "Bearer")


@pytest.mark.parametrize(
    "claim",
    [
        None,
        "not-a-dict",
        _claim(atespace="other"),
        _claim(atespace=None),
        _claim(actorName=""),
        _claim(actorName=3),
        _claim(actorUID=""),
        _claim(actorUID=None),
    ],
)
def test_bad_claim_is_denied(claim):
    assert SubstrateIdentityVerifier().identify(_identity(claim)) == BAD


def test_unset_expected_atespace_denies(monkeypatch):
    monkeypatch.setattr(
        identity_module.SubstrateSettings, "load", classmethod(lambda cls: SimpleNamespace(atespace=""))
    )
    assert SubstrateIdentityVerifier().identify(_identity(_claim(atespace=""))) == BAD


def test_provider_choice_yields_the_verifier():
    assert isinstance(providers.identity_verifier(""), SubstrateIdentityVerifier)
    assert isinstance(providers.identity_verifier(" Substrate "), SubstrateIdentityVerifier)
    assert providers.identity_verifier("nope") is None
