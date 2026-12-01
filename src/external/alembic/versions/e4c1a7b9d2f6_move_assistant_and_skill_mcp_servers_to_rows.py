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

"""move_assistant_and_skill_mcp_servers_to_rows

Revision ID: e4c1a7b9d2f6
Revises: c3a9f1e5b7d2
Create Date: 2026-11-06 00:00:00.000000

EPMCDME-16490: the MCP servers of assistants and skills move from the `mcp_servers` JSON columns to
`assistant_mcp_servers` / `skill_mcp_servers` (one row per entry, FK to `mcp_configs`).

Upgrade:
1. create both row tables with their indexes (`mcp_config_id`; asset id + position);
2. backfill set-based (`INSERT ... SELECT` over `jsonb_array_elements WITH ORDINALITY`):
   - `position` = index of the entry in the array, `enabled` missing = true, `use_custom_config`
     missing = false, `config` NULL when absent, null or `{}`, `options` = the entry minus
     `name`, `enabled`, `use_custom_config`, `mcp_config_id`, `config` (complement rule);
   - a non-array column (SQL NULL, JSON null, object, scalar) gives no rows; an element that is not
     an object with a string `name` is skipped (it could not be read as `MCPServerDetails` anyway);
   - delete rule for ids absent from `mcp_configs`: a custom copy (`use_custom_config` true) is kept
     with `mcp_config_id` NULL, any other entry (link or disabled) is not stored;
   - duplicates are kept; every case is counted and logged (asset id, position, config id);
   - idempotent: an entry whose (asset id, position) already has a row is not inserted again;
3. drop `assistants.mcp_servers`, `skills.mcp_servers` and `mcp_configs.usage_count` last.

Order: this revision runs AFTER `c3a9f1e5b7d2` (the workflow backfill). All pending revisions share one
transaction, so the drops in step 3 hold their `ACCESS EXCLUSIVE` locks until commit; as the last revision
they are held for the commit only. The order is fixed once released: do not re-parent either revision.

Write freeze: right after `SET LOCAL lock_timeout`, `LOCK TABLE assistants, skills, mcp_configs IN SHARE ROW
EXCLUSIVE MODE` blocks writes (reads stay possible) until commit, so an old pod cannot save into the JSON
columns between the backfill and the drop and lose that save. Creating the FKs takes this lock as a side effect;
the explicit statement keeps the freeze if the tables are ever created in an earlier revision or the FKs
become `NOT VALID`.

`SET LOCAL lock_timeout` is issued first: creating the FKs already takes locks on `assistants`,
`skills` and `mcp_configs`, so the timeout must cover those as well as the final drops. A long open
transaction then fails the migration instead of stalling every read behind it.

Downgrade (run with the NEW image before deploying the old one) re-adds the three columns with their
original shape (`usage_count` NOT NULL DEFAULT 0), rebuilds the JSON in `position` order as
`options || {name, enabled, use_custom_config, mcp_config_id, config}` (an asset with no rows gets
`[]`) and drops the row tables. `usage_count` is recomputed as the old code counted it: distinct assistants
with an enabled entry carrying the config id, custom copies included; skills are not counted.
`assistant_configurations` is not touched in either direction.
"""

import logging

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision = 'e4c1a7b9d2f6'
down_revision = 'c3a9f1e5b7d2'
branch_labels = None
depends_on = None

# env.py does not load alembic.ini's logging config, so at application start only WARNING and above
# reach the output. The backfill counts are an operations record for the rollout, hence WARNING.
logger = logging.getLogger("alembic.mcp_server_rows")

LOCK_TIMEOUT = "30s"
DEDICATED_KEYS = ("name", "enabled", "use_custom_config", "mcp_config_id", "config")

# (asset table, row table, FK column to the asset)
ASSETS = (
    ("assistants", "assistant_mcp_servers", "assistant_id"),
    ("skills", "skill_mcp_servers", "skill_id"),
)


def _lax_bool(key: str) -> str:
    """SQL for a flag read the way Pydantic's lax `bool` read it: NULL when the value is not a bool form.

    Accepts a JSON boolean, the numbers 0 and 1, and the strings 1/0, true/false, t/f, y/n, yes/no, on/off in
    any case. The old `PydanticListType` column read these, so `"enabled": "false"` or `0` was disabled.
    """
    value = f"e.elem -> '{key}'"
    text_value = f"lower(e.elem ->> '{key}')"
    return f"""CASE jsonb_typeof({value})
                    WHEN 'boolean' THEN ({value})::boolean
                    WHEN 'number' THEN CASE ({value})::text
                        WHEN '1' THEN true WHEN '1.0' THEN true WHEN '0' THEN false WHEN '0.0' THEN false END
                    WHEN 'string' THEN CASE
                        WHEN {text_value} IN ('1', 'true', 't', 'y', 'yes', 'on') THEN true
                        WHEN {text_value} IN ('0', 'false', 'f', 'n', 'no', 'off') THEN false END
               END"""


# One parsed entry per array element; `valid` = an object with a string name whose flags, when present, are
# bool forms (the old read skipped any other entry). A missing flag takes its default. A non-array column
# yields nothing (the CASE keeps jsonb_array_elements from raising on it).
_RESOLVED_CTE = f"""
WITH entries AS (
    SELECT a.id AS asset_id,
           e.ord - 1 AS position,
           e.elem,
           COALESCE(jsonb_typeof(e.elem -> 'name') = 'string', false) AS name_ok,
           NULLIF(e.elem ->> 'mcp_config_id', '') AS cid,
           (e.elem -> 'enabled') IS NULL AS enabled_absent,
           {_lax_bool('enabled')} AS enabled_value,
           (e.elem -> 'use_custom_config') IS NULL AS custom_absent,
           {_lax_bool('use_custom_config')} AS custom_value
    FROM {{asset}} a
    CROSS JOIN LATERAL jsonb_array_elements(
        CASE WHEN jsonb_typeof(a.mcp_servers) = 'array' THEN a.mcp_servers ELSE '[]'::jsonb END
    ) WITH ORDINALITY AS e(elem, ord)
), parsed AS (
    SELECT entries.*,
           name_ok
               AND (enabled_absent OR enabled_value IS NOT NULL)
               AND (custom_absent OR custom_value IS NOT NULL) AS valid,
           COALESCE(enabled_value, true) AS enabled,
           COALESCE(custom_value, false) AS custom
    FROM entries
), resolved AS (
    SELECT parsed.*,
           cid IS NOT NULL AND NOT EXISTS (SELECT 1 FROM mcp_configs c WHERE c.id = parsed.cid) AS missing
    FROM parsed
)
"""

_COUNTS_SQL = (
    _RESOLVED_CTE
    + """
SELECT count(*) AS entries,
       count(*) FILTER (WHERE NOT valid) AS invalid,
       count(*) FILTER (WHERE valid AND missing AND custom) AS id_cleared,
       count(*) FILTER (WHERE valid AND missing AND NOT custom) AS dropped,
       (SELECT count(*) FROM {asset}
         WHERE mcp_servers IS NOT NULL AND jsonb_typeof(mcp_servers) NOT IN ('array', 'null')) AS non_array
FROM resolved
"""
)

_CASES_SQL = (
    _RESOLVED_CTE
    + """
SELECT asset_id, position, cid, valid, custom
FROM resolved
WHERE NOT valid OR missing
ORDER BY asset_id, position
"""
)

_INSERT_SQL = (
    _RESOLVED_CTE
    + """
INSERT INTO {rows} (id, {fk}, position, mcp_config_id, enabled, use_custom_config, name, options, config)
SELECT gen_random_uuid()::text,
       r.asset_id,
       r.position,
       CASE WHEN r.missing THEN NULL ELSE r.cid END,
       r.enabled,
       r.custom,
       r.elem ->> 'name',
       r.elem - 'name' - 'enabled' - 'use_custom_config' - 'mcp_config_id' - 'config',
       NULLIF(NULLIF(r.elem -> 'config', 'null'::jsonb), '{{}}'::jsonb)
FROM resolved r
WHERE r.valid
  AND NOT (r.missing AND NOT r.custom)
  AND NOT EXISTS (SELECT 1 FROM {rows} x WHERE x.{fk} = r.asset_id AND x.position = r.position)
"""
)

_REBUILD_SQL = """
UPDATE {asset} a
SET mcp_servers = COALESCE(
    (SELECT jsonb_agg(
                r.options || jsonb_build_object(
                    'name', r.name,
                    'enabled', r.enabled,
                    'use_custom_config', r.use_custom_config,
                    'mcp_config_id', r.mcp_config_id,
                    'config', r.config
                )
                ORDER BY r.position
            )
     FROM {rows} r
     WHERE r.{fk} = a.id),
    '[]'::jsonb
)
"""


def _set_lock_timeout() -> None:
    op.execute(f"SET LOCAL lock_timeout = '{LOCK_TIMEOUT}'")


def create_row_tables() -> None:
    for asset, rows, fk in ASSETS:
        op.create_table(
            rows,
            sa.Column("id", sa.String(length=36), nullable=False),
            sa.Column(fk, sa.String(), nullable=False),
            sa.Column("position", sa.Integer(), nullable=False),
            sa.Column("mcp_config_id", sa.String(), nullable=True),
            sa.Column("enabled", sa.Boolean(), server_default=sa.text("true"), nullable=False),
            sa.Column("use_custom_config", sa.Boolean(), server_default=sa.text("false"), nullable=False),
            sa.Column("name", sa.String(), nullable=False),
            sa.Column("options", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
            sa.Column("config", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
            sa.ForeignKeyConstraint([fk], [f"{asset}.id"], ondelete="CASCADE"),
            sa.ForeignKeyConstraint(["mcp_config_id"], ["mcp_configs.id"], ondelete="RESTRICT"),
            sa.PrimaryKeyConstraint("id"),
        )
        op.create_index(f"ix_{rows}_mcp_config_id", rows, ["mcp_config_id"])
        op.create_index(f"ix_{rows}_{fk}_position", rows, [fk, "position"])


def backfill_rows() -> None:
    conn = op.get_bind()
    for asset, rows, fk in ASSETS:
        params = {"asset": asset, "rows": rows, "fk": fk}
        counts = conn.execute(sa.text(_COUNTS_SQL.format(**params))).one()
        for case in conn.execute(sa.text(_CASES_SQL.format(**params))):
            if not case.valid:
                logger.warning(
                    "%s: skipped entry %s of %s (not an object with a name and boolean-like flags)",
                    rows,
                    case.position,
                    case.asset_id,
                )
            elif case.custom:
                logger.warning(
                    "%s: custom copy %s of %s keeps no catalog id, config %s is gone",
                    rows,
                    case.position,
                    case.asset_id,
                    case.cid,
                )
            else:
                logger.warning(
                    "%s: dropped entry %s of %s, config %s is gone", rows, case.position, case.asset_id, case.cid
                )
        inserted = conn.execute(sa.text(_INSERT_SQL.format(**params))).rowcount
        logger.warning(
            "MCP rows backfill %s from %s.mcp_servers: entries=%d inserted=%d dropped=%d id_cleared=%d "
            "invalid_skipped=%d non_array_assets=%d",
            rows,
            asset,
            counts.entries,
            inserted,
            counts.dropped,
            counts.id_cleared,
            counts.invalid,
            counts.non_array,
        )


def drop_old_columns() -> None:
    op.drop_column("assistants", "mcp_servers")
    op.drop_column("skills", "mcp_servers")
    op.drop_column("mcp_configs", "usage_count")


def _freeze_writes() -> None:
    op.execute("LOCK TABLE assistants, skills, mcp_configs IN SHARE ROW EXCLUSIVE MODE")


def upgrade() -> None:
    _set_lock_timeout()
    _freeze_writes()
    create_row_tables()
    backfill_rows()
    drop_old_columns()


def downgrade() -> None:
    _set_lock_timeout()
    op.add_column("assistants", sa.Column("mcp_servers", postgresql.JSONB(astext_type=sa.Text()), nullable=True))
    op.add_column(
        "skills",
        sa.Column("mcp_servers", postgresql.JSONB(astext_type=sa.Text()), nullable=False, server_default="[]"),
    )
    op.add_column("mcp_configs", sa.Column("usage_count", sa.Integer(), nullable=False, server_default=sa.text("0")))
    conn = op.get_bind()
    for asset, rows, fk in ASSETS:
        rebuilt = conn.execute(sa.text(_REBUILD_SQL.format(asset=asset, rows=rows, fk=fk))).rowcount
        logger.warning("MCP rows downgrade: rebuilt %s.mcp_servers for %d rows from %s", asset, rebuilt, rows)
    # The old delete guard relies on usage_count. Recompute it with the old rule before the rows are dropped:
    # assistants only, enabled entries with a catalogue id, custom copies included.
    conn.execute(
        sa.text(
            "UPDATE mcp_configs SET usage_count = (SELECT COUNT(DISTINCT assistant_id) FROM assistant_mcp_servers"
            " WHERE enabled AND mcp_config_id = mcp_configs.id)"
        )
    )
    for _, rows, fk in reversed(ASSETS):
        op.drop_index(f"ix_{rows}_{fk}_position", table_name=rows)
        op.drop_index(f"ix_{rows}_mcp_config_id", table_name=rows)
        op.drop_table(rows)
