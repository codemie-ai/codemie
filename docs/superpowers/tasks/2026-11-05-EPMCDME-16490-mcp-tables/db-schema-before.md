# MCP servers DB schema: before EPMCDME-16490

The link to the MCP catalog is only a string inside JSON. There is no FK, no index and no delete protection.
`usage_count` is hand-maintained for assistants only and drifts.

```mermaid
erDiagram
    mcp_configs {
        string id PK
        string name
        string description
        string server_home_url
        string source_url
        string logo_url
        jsonb categories
        jsonb config "MCPServerConfigData"
        jsonb required_env_vars
        string user_id
        bool is_public
        bool is_system
        jsonb created_by
        int usage_count "hand-maintained, assistants only, drifts"
        bool is_active
        datetime date
        datetime update_date
    }

    assistants {
        string id PK
        string name
        jsonb mcp_servers "list of MCPServerDetails, soft ref to mcp_configs.id"
        jsonb assistant_ids "sub-assistants"
        jsonb toolkits
        jsonb context
    }

    assistant_configurations {
        string id PK
        string assistant_id "version snapshot"
        jsonb mcp_servers "list of MCPServerDetails"
    }

    skills {
        string id PK
        string name
        jsonb mcp_servers "list of MCPServerDetails, soft ref to mcp_configs.id"
    }

    workflows {
        string id PK
        text yaml_config "MCP references live inside the YAML"
    }

    assistants ||--o{ assistant_configurations : "versions"
    assistants }o..o{ mcp_configs : "JSON ref only, no FK"
    skills }o..o{ mcp_configs : "JSON ref only, no FK"
    workflows }o..o{ mcp_configs : "YAML ref only, no FK"
```
