# MCP servers DB schema: after EPMCDME-16490

Assistant and skill MCP servers become rows with an FK to the catalog (`mcp_config_id`, nullable, RESTRICT).
`assistants.mcp_servers`, `skills.mcp_servers` and `mcp_configs.usage_count` are dropped in the same Alembic revision.
Link rule for counts, filters and delete guard: `enabled AND mcp_config_id AND NOT use_custom_config`.
The workflow projection table is out of scope (EPMCDME-16640).

```mermaid
erDiagram
    mcp_configs {
        string id PK
        string name
        jsonb config
        string user_id
        bool is_public
        bool is_system
        bool is_active
    }

    assistants {
        string id PK
        string name
        jsonb assistant_ids
        jsonb toolkits
    }

    assistant_mcp_servers {
        string id PK
        string assistant_id FK "ON DELETE CASCADE"
        int position "preserves list order"
        string mcp_config_id FK "nullable, ON DELETE RESTRICT, indexed"
        bool enabled
        bool use_custom_config
        string name
        jsonb options "the other MCPServerDetails fields"
        jsonb config "custom server config"
    }

    skills {
        string id PK
        string name
    }

    skill_mcp_servers {
        string id PK
        string skill_id FK "ON DELETE CASCADE"
        int position
        string mcp_config_id FK "nullable, ON DELETE RESTRICT, indexed"
        bool enabled
        bool use_custom_config
        string name
        jsonb options
        jsonb config
    }

    assistant_configurations {
        string id PK
        string assistant_id
        jsonb mcp_servers "stays JSON, so history does not depend on the catalog"
    }

    workflows {
        string id PK
        text yaml_config "unchanged here, projection table comes in EPMCDME-16640"
    }

    assistants ||--o{ assistant_mcp_servers : "has"
    skills ||--o{ skill_mcp_servers : "has"
    mcp_configs |o--o{ assistant_mcp_servers : "catalog entry"
    mcp_configs |o--o{ skill_mcp_servers : "catalog entry"
    assistants ||--o{ assistant_configurations : "versions"
```

## `assistant_configurations`: purpose, snapshot logic, and why `mcp_servers` stays JSON

### What the table is
The version history of an assistant. Each row is a full, immutable snapshot of the assistant's versioned
configuration (description, system prompt, model, `context`, `toolkits`, `mcp_servers`, `assistant_ids`, ...)
at one `version_number`. The live `assistants` row is the working copy that runtime, lists and counts use,
and it carries `version_count`.

The 16490 migration does not touch this table: no new table, no FK, no backfill, and the downgrade does not
rebuild it.

### When a snapshot is written
| Path | Code | Source of `mcp_servers` |
|---|---|---|
| Create | `create_initial_version` (called from `routers/assistant/management.py`) | `request.mcp_servers` |
| Update | `Assistant.update_assistant` -> `create_new_version`, only if `has_configuration_changes` | `request.mcp_servers`, or the live `assistant.mcp_servers` when the request omitted the field (partial-update contract, EPMCDME-14150) |
| Rollback | `rollback_to_version` | the restored copy of the target snapshot (links to missing catalog entries come back disabled) |
| Legacy migration | `AssistantVersionMigrationService` | `assistant.mcp_servers`; no callers anywhere in the repo, only its own unit tests |

On update, the live row is saved first and the snapshot is saved afterwards, as separate commits.
Rollback never modifies the old snapshot. It writes a new one and copies the same values onto the live row.

### How a snapshot is read
1. **Change detection.** `has_configuration_changes` compares the incoming request with the latest snapshot
   (`get_current_version`), not with the live row. An MCP edit creates a new version only if it differs from
   the last snapshot's JSON.
2. **History, get and compare.** They read the snapshot JSON only.
3. **Chat with a pinned version.** `apply_version_to_assistant` (from `routers/assistant/_ask.py` and
   `service/tools/assistant_factory.py`) copies the assistant in memory and overwrites its fields, including
   `mcp_servers`, from the snapshot via `update_assistant_config_fields`. Nothing is saved. At runtime, a
   pinned version gets its MCP servers from the snapshot JSON, not from the new tables.

### Why it stays JSON
The ticket says: "Assistant version snapshots stay JSON, so history does not depend on the catalog."
The following is inferred from the code above, not quoted from the ticket:
- **A snapshot must stay readable after the catalog changes.** An FK to `mcp_configs` with RESTRICT would block
  deleting any config that an old version mentions, or force old versions to be rewritten.
- **Deleting a config does not touch history.** The delete rule cleans up live rows only and creates no new
  version. Snapshots may keep ids of configs that no longer exist.
- **Pinned-version chat and change detection both need the full entry as it was.** They read the snapshot as a
  self-contained document.
- **Snapshots must not count as usage.** The link rule applies to `assistant_mcp_servers` only, so an old
  version never blocks a delete or inflates `linked_assistants_count`.

### What this means for the 16490 implementation
- **The sync mechanism must tell two writes apart.** `update_assistant_config_fields` assigns
  `assistant.mcp_servers = config.mcp_servers`. On a transient copy (`apply_version_to_assistant`) this must
  not write rows. On rollback it must, in the same transaction as `assistant.update()`.
- **`create_new_version` reads `assistant.mcp_servers`** for omitted fields, so that attribute must be
  assembled from the rows.
- **`AssistantVersionMigrationService` reads the column being dropped.** It is dead code: no callers
  anywhere in the repo except its own unit tests (checked across `src/`, `scripts/`, Alembic, Makefile, Helm).
  Preferred: remove the service and its test file; otherwise move it to the rows. Record which in the MR.
- **Snapshots can hold stale ids.** Nothing validates a snapshot on write, so a stale editor can store deleted
  ids in a new snapshot. Only the live write (the sync mechanism's catalog check) cleans them, and rollback
  carries them back.

```mermaid
flowchart LR
    REQ["create / update request"] -->|"create_initial_version<br/>create_new_version"| SNAP[("assistant_configurations<br/>mcp_servers JSON snapshot")]
    REQ -->|"assistant.update()"| SYNC["sync mechanism<br/>checks ids against catalog"]
    SNAP -->|"rollback_to_version<br/>(missing links come back disabled)"| SYNC
    SYNC -->|"same transaction"| ROWS[("assistant_mcp_servers")]
    ROWS -->|"FK RESTRICT"| CFG[("mcp_configs")]
    SNAP -. "no FK, may hold deleted ids" .-> CFG
    SNAP -->|"apply_version_to_assistant<br/>in-memory, nothing saved"| RUN["chat with pinned version"]
    SNAP -->|"has_configuration_changes"| REQ
```

Open question: the ticket does not give the number or size of snapshot rows, so the storage cost of keeping
the servers as JSON per version is not measured here.
