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

"""The delete rule's catalogue lookup takes the weakest lock that still blocks a config delete (EPMCDME-16490)."""

from unittest.mock import MagicMock

from sqlalchemy.dialects import postgresql

from codemie.rest_api.models.mcp_rows import _existing_config_ids


def test_catalogue_lookup_is_a_key_share_lock_in_id_order():
    session = MagicMock()
    session.execute.return_value.scalars.return_value = ["a", "b"]

    found = _existing_config_ids(session, ["a", "b", "c"])

    statement = session.execute.call_args[0][0]
    sql = str(statement.compile(dialect=postgresql.dialect()))
    assert found == {"a", "b"}
    assert "FOR KEY SHARE" in sql
    assert "FOR SHARE" not in sql.replace("FOR KEY SHARE", "")
    assert "ORDER BY mcp_configs.id" in sql
