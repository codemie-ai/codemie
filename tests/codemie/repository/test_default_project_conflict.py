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

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from sqlalchemy.exc import DBAPIError, IntegrityError

from codemie.core.exceptions import ExtendedHTTPException
from codemie.repository.user_project_repository import map_default_conflict


def _dbapi(orig, cls=DBAPIError):
    return cls("stmt", {}, orig)


class TestMapDefaultConflict:
    def test_unique_index_violation_maps_to_409(self):
        session = MagicMock()
        exc = _dbapi(Exception('duplicate key "uix_user_projects_one_default"'), IntegrityError)
        with pytest.raises(ExtendedHTTPException) as e:
            map_default_conflict(session, exc)
        assert e.value.code == 409
        session.rollback.assert_called_once()

    def test_unrelated_integrity_error_returns(self):
        session = MagicMock()
        map_default_conflict(session, _dbapi(Exception("other"), IntegrityError))
        session.rollback.assert_not_called()

    def test_other_constraint_pgcode_returns(self):
        session = MagicMock()
        map_default_conflict(session, _dbapi(SimpleNamespace(pgcode="23505")))
        session.rollback.assert_not_called()
