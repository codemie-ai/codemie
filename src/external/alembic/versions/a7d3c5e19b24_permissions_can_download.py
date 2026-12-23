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

"""Add the per-person download flag to permissions.

Revision ID: a7d3c5e19b24
Revises: b3c5d7e9f1a2

``can_download`` marks a hosted application grantee who may download the live original. It defaults to false, so
every existing row (and every assistant row) reads false. The column is added only where ``permissions`` resolves on
the search path; isolated hosted-only test schemas do not have the table, and the migration then says so with a notice instead of failing.

Deploy order: run this migration before new pods take traffic. The ORM ``Permission`` model selects the column on
every query, so code that is live before the column exists fails every permission read.
"""

from alembic import op

revision = "a7d3c5e19b24"
down_revision = "b3c5d7e9f1a2"
branch_labels = None
depends_on = None

UPGRADE = """
DO $$
BEGIN
    IF to_regclass('permissions') IS NOT NULL THEN
        ALTER TABLE permissions ADD COLUMN IF NOT EXISTS can_download boolean NOT NULL DEFAULT false;
    ELSE
        RAISE NOTICE 'permissions is not on the search path; can_download was not added';
    END IF;
END $$;
"""

DOWNGRADE = """
DO $$
BEGIN
    IF to_regclass('permissions') IS NOT NULL THEN
        ALTER TABLE permissions DROP COLUMN IF EXISTS can_download;
    END IF;
END $$;
"""


def upgrade():
    op.execute(UPGRADE)


def downgrade():
    op.execute(DOWNGRADE)
