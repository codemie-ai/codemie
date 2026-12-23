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

"""The download flag is read and written on named grants only; a share-link row never carries it.

Older named grants have no ``grant_source``, so the term is "not a link row", not "is a name row".
"""

from types import SimpleNamespace
from uuid import uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from codemie.core.hosted_applications.access import download_grantee
from codemie.rest_api.models.hosted_application import HostedApplications
from codemie.rest_api.security.user import User
from codemie.service.hosted_applications import download_grants

LINK_TERM = "permissions.grant_source IS DISTINCT FROM"


def sql(statement) -> str:
    return str(statement.compile(dialect=postgresql.dialect()))


def test_the_grantee_term_ignores_link_rows():
    statement = sa.select(HostedApplications.__table__.c.id).where(
        download_grantee(HostedApplications.__table__, sa.literal("u-1"))
    )
    assert LINK_TERM in sql(statement)


@pytest.mark.asyncio
@pytest.mark.parametrize("allowed", [True, False])
async def test_set_flag_never_touches_a_link_row(allowed):
    seen = []

    class Session:
        async def execute(self, statement):
            seen.append(sql(statement))
            return SimpleNamespace(scalars=lambda: [])

    actor = User(id="owner", username="owner", name="Owner")
    app = SimpleNamespace(id=uuid4(), name="App", project="team-a")
    assert await download_grants.set_flag(Session(), app, actor, ["u-2"], allowed) == []
    assert len(seen) == 1 and LINK_TERM in seen[0]
