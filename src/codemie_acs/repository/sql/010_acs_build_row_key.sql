-- Copyright 2026 EPAM Systems, Inc. (“EPAM”)
--
-- Licensed under the Apache License, Version 2.0 (the "License");
-- you may not use this file except in compliance with the License.
-- You may obtain a copy of the License at
--
--     http://www.apache.org/licenses/LICENSE-2.0
--
-- Unless required by applicable law or agreed to in writing, software
-- distributed under the License is distributed on an "AS IS" BASIS,
-- WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
-- See the License for the specific language governing permissions and
-- limitations under the License.

CREATE OR REPLACE FUNCTION @@SCHEMA@@.acs_build_row_key(table_name text, "row" jsonb) RETURNS text
LANGUAGE sql
STABLE
AS $$
    SELECT CASE count(*)
        WHEN 0 THEN '[]'
        WHEN 1 THEN max("row" ->> key_column.attname::text)
        ELSE jsonb_agg("row" -> key_column.attname::text ORDER BY key_column.position)::text
    END
    FROM (
        SELECT a.attname, k.position
        FROM pg_catalog.pg_index i
        CROSS JOIN LATERAL unnest(i.indkey::int2[]) WITH ORDINALITY AS k(attnum, position)
        JOIN pg_catalog.pg_attribute a ON a.attrelid = i.indrelid AND a.attnum = k.attnum
        WHERE i.indrelid = to_regclass('@@SCHEMA@@.' || quote_ident(table_name)) AND i.indisprimary
    ) AS key_column
$$;
