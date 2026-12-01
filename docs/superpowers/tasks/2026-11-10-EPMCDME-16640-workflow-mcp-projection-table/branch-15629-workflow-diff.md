# Branch origin/EPMCDME-15629_mcp-assets-count workflow-related diff vs main (extracted for spec-writer)

## src/codemie/rest_api/routers/workflow.py
diff --git a/src/codemie/rest_api/routers/workflow.py b/src/codemie/rest_api/routers/workflow.py
index 86da4e928..d8c545f3f 100644
--- a/src/codemie/rest_api/routers/workflow.py
+++ b/src/codemie/rest_api/routers/workflow.py
@@ -66,7 +66,10 @@ from codemie.rest_api.models.workflow_generator import (
 from codemie.service.monitoring.workflow_monitoring_service import WorkflowMonitoringService
 from codemie.service.guardrail.guardrail_service import GuardrailService
 from codemie.service.workflow_config import WorkflowConfigIndexService
-from codemie.service.workflow_config.workflow_config_index_service import ExcludeSelfModifier, WorkflowScope
+from codemie.service.workflow_config.workflow_config_index_service import (
+    ExcludeSelfModifier,
+    WorkflowScope,
+)
 from codemie.service.assistant.category_service import category_service
 from codemie.service.workflow_service import WorkflowService
 from codemie.service.workflow_evaluation_service import WorkflowEvaluationService

## src/codemie/service/filter/compose_filter_functions.py
diff --git a/src/codemie/service/filter/compose_filter_functions.py b/src/codemie/service/filter/compose_filter_functions.py
index 9d37ceee2..51f3019f4 100644
--- a/src/codemie/service/filter/compose_filter_functions.py
+++ b/src/codemie/service/filter/compose_filter_functions.py
@@ -14,13 +14,41 @@
 
 import json
 from datetime import date
-from sqlalchemy import func, false, true, select as sa_select, cast
+from sqlalchemy import func, false, true, select as sa_select, cast, column, ColumnElement, TableValuedAlias
 from sqlalchemy.dialects.postgresql import JSONB
 from sqlmodel import case, or_
 
 from codemie.core.db_utils import escape_like_wildcards
 from codemie.core.exceptions import ValidationException
 from codemie.service.filter.filter_models import START_DATE_DEFAULT, IndexInfoStatus
+from codemie.service.filter.mcp_config_ids import normalize_mcp_config_ids
+
+
+def mcp_server_link_columns(mcp_servers_column) -> tuple[TableValuedAlias, ColumnElement, ColumnElement]:
+    """
+    Shared link-rule helper for filtering MCP servers by config id and enabled status.
+
+    Used by both compose_mcp_config_filter (Task 2) and count_linked_by_mcp_config (Task 1).
+    Guarded against non-array JSON types so rows with non-array mcp_servers never raise.
+
+    Args:
+        mcp_servers_column: A JSONB column containing array of MCP server records
+
+    Returns:
+        Tuple of (elements, linked_config_id, is_enabled) where:
+        - elements: table_valued alias for jsonb_array_elements
+        - linked_config_id: extracted mcp_config_id as text
+        - is_enabled: extracted enabled status, defaulting to 'true' for missing values
+    """
+    mcp_servers = cast(mcp_servers_column, JSONB)
+    elements = func.jsonb_array_elements(case((func.jsonb_typeof(mcp_servers) == "array", mcp_servers))).table_valued(
+        column("value", JSONB), joins_implicitly=True
+    )
+    server = elements.c.value
+    linked_config_id = server["mcp_config_id"].astext
+    is_enabled = func.coalesce(server["enabled"].astext, "true") == "true"
+
+    return elements, linked_config_id, is_enabled
 
 
 def compose_combined_date_range_filter(query, model_class, field_name, filter_value):
@@ -234,6 +262,56 @@ def compose_workflow_integration_type_filter(query, model_class, field_name, fil
     return query.where(or_(standalone_exists, embedded_exists))
 
 
+def compose_workflow_mcp_config_filter(query, filter_value, **_):
+    """
+    Filter WorkflowConfig to rows with an enabled assistant-node or tool-node link to any of the
+    given mcp_config_ids. Reuses WorkflowConfigRepository._mcp_reference_exists_clause, which scans
+    both workflows.assistants[].mcp_servers and workflows.tools[].mcp_server.
+
+    Ids are normalized like the skills filter (stripped, deduplicated; a non-list value raises
+    ValidationException). Unlike compose_workflow_integration_type_filter, unknown ids never raise —
+    an id with no matching workflow simply yields zero rows via the EXISTS clause.
+    """
+    from codemie.repository.workflow_config_repository import WorkflowConfigRepository
+
+    values = normalize_mcp_config_ids(filter_value)
+    if not values:
+        return query
+
+    return query.where(WorkflowConfigRepository()._mcp_reference_exists_clause(values))
+
+
+def compose_mcp_config_filter(query, model_class, field_name, filter_value):
+    """
+    Filter Assistant.mcp_servers by config id (enabled links only).
+
+    Link rule: server["mcp_config_id"].astext in ids AND coalesce(server["enabled"].astext, "true") == "true"
+
+    Normalises a list to non-blank stripped strings; if none, returns query unchanged.
+    Uses EXISTS correlating to outer assistants row.
+
+    Args:
+        query: The SQLModel query object
+        model_class: The model class (Assistant)
+        field_name: The field name ("mcp_servers")
+        filter_value: List of ids, or falsy value (None, [])
+
+    Returns:
+        Modified query with mcp_config_id filter applied, or query unchanged if no ids
+    """
+    ids = [v.strip() for v in (filter_value or []) if isinstance(v, str) and v.strip()]
+    if not ids:
+        return query
+
+    mcp_servers_column = model_class.get_field_expression(field_name)
+    elements, linked_config_id, is_enabled = mcp_server_link_columns(mcp_servers_column)
+
+    # EXISTS subquery correlates to outer assistants row
+    exists_subquery = sa_select(1).select_from(elements).where(linked_config_id.in_(ids), is_enabled).exists()
+
+    return query.where(exists_subquery)
+
+
 def compose_comparison_filter(query, model_class, field_name, filter_value):
     """
     Filter for comparison operations (>=, <=, >, <, etc.).

## src/codemie/service/filter/filter_services.py
diff --git a/src/codemie/service/filter/filter_services.py b/src/codemie/service/filter/filter_services.py
index 558c81231..a5581ce75 100644
--- a/src/codemie/service/filter/filter_services.py
+++ b/src/codemie/service/filter/filter_services.py
@@ -88,6 +88,10 @@ class WorkflowFilter(BaseFilterData):
             "field_name": ["tools", "assistants"],
             "filter_compose_func": fltr_func.compose_workflow_integration_type_filter,
         },
+        "mcp_config_ids": {
+            "field_name": ["assistants", "tools"],
+            "filter_compose_func": fltr_func.compose_workflow_mcp_config_filter,
+        },
     }
 
 
@@ -158,6 +162,10 @@ class AssistantFilter(BaseFilterData):
             "field_name": "toolkits",
             "filter_compose_func": fltr_func.compose_credential_type_filter,
         },
+        "mcp_config_ids": {
+            "field_name": "mcp_servers",
+            "filter_compose_func": fltr_func.compose_mcp_config_filter,
+        },
     }
 
 

## src/codemie/rest_api/routers/mcp_config.py
diff --git a/src/codemie/rest_api/routers/mcp_config.py b/src/codemie/rest_api/routers/mcp_config.py
index ff3f3dd4f..8b910040b 100644
--- a/src/codemie/rest_api/routers/mcp_config.py
+++ b/src/codemie/rest_api/routers/mcp_config.py
@@ -182,6 +182,7 @@ def list_mcp_configs(
         f"category: {category}, search: {search}"
     )
     return MCPConfigService.list_configs(
+        user=user,
         page=page,
         per_page=per_page,
         category=category,
