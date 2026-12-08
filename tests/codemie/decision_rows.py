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

"""The tables a test creates to store conversation decisions."""

from __future__ import annotations

from sqlalchemy import Column, MetaData, String, Table

from codemie.rest_api.models.conversation_decision import ConversationDecision

# The conversations table the decisions' foreign key names, reduced to its key: enough for sqlite (which checks the
# parent table exists) and for a throwaway Postgres schema, without the real table's columns.
CONVERSATIONS_STUB = Table("conversations", MetaData(), Column("id", String, primary_key=True))
# What a test creates to store decisions: the stub conversations table, then the decisions table.
DECISION_TABLES = [CONVERSATIONS_STUB, ConversationDecision.__table__]
# The pause table the open read looks at (``open_for`` reports a legacy pause), reduced to the columns it reads: a
# throwaway Postgres schema that stores decisions needs it too.
PAUSE_TABLE_SQL = (
    "CREATE TABLE conversation_pending_tool_calls (conversation_id text PRIMARY KEY REFERENCES conversations(id), "
    "group_id text, items jsonb, payload jsonb)"
)
