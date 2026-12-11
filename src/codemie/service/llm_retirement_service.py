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

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

import yaml
from sqlalchemy import String, func
from sqlmodel import Session, or_, select, text

from codemie.configs.logger import logger
from codemie.core.models import LLMRetirementPair
from codemie.core.workflow_models.workflow_config import WorkflowConfig
from codemie.rest_api.models.assistant import Assistant, AssistantConfiguration

if TYPE_CHECKING:
    from codemie.configs.llm_config import LLMModel
    from codemie.rest_api.security.user import User


class _LiteralBlockDumper(yaml.SafeDumper):
    """SafeDumper that uses block scalar (|) style for multiline strings.

    Prevents yaml.safe_dump from converting multiline strings (e.g. prompts) to
    double-quoted scalars with \\n escapes, which breaks round-trip editing in the UI.
    """


def _str_representer(dumper: yaml.SafeDumper, data: str) -> yaml.ScalarNode:
    if "\n" in data:
        return dumper.represent_scalar("tag:yaml.org,2002:str", data, style="|")
    return dumper.represent_scalar("tag:yaml.org,2002:str", data)


_LiteralBlockDumper.add_representer(str, _str_representer)


@dataclass
class LLMRetirementResult:
    assistants_updated: int
    assistant_configurations_updated: int
    workflows_updated: int
    workflows_skipped: int = 0


@dataclass
class LLMBulkRetirementItemResult:
    deprecated_model: str
    replacement_model: str
    success: bool
    assistants_updated: int = 0
    assistant_configurations_updated: int = 0
    workflows_updated: int = 0
    workflows_skipped: int = 0
    error: str | None = None


def _replace_model_in_yaml(node: dict | list | Any, deprecated: str, replacement: str) -> bool:
    """Recursively replace exact ``model`` key matches. Returns True if any change was made."""
    changed = False
    if isinstance(node, dict):
        if node.get("model") == deprecated:
            node["model"] = replacement
            changed = True
        for value in node.values():
            if _replace_model_in_yaml(value, deprecated, replacement):
                changed = True
    elif isinstance(node, list):
        for item in node:
            if _replace_model_in_yaml(item, deprecated, replacement):
                changed = True
    return changed


@dataclass(frozen=True)
class ModelRef:
    """A model identified by both of the names assets may reference it by."""

    base_name: str
    deployment_name: str
    supports_image_generation: bool = False

    @property
    def deployment_form(self) -> str:
        """The name written for references by deployment name; the base name when the deployment name is blank."""
        return self.deployment_name.strip() or self.base_name

    @property
    def names(self) -> set[str]:
        # An empty name would match every row in the contains() prefilter, so it is dropped.
        return {name for name in (self.base_name.strip(), self.deployment_name.strip()) if name}


def _map_model_name(value: Any, source: ModelRef, target: ModelRef) -> str | None:
    """Return the target form matching the source form ``value`` references, or None if no match."""
    if not isinstance(value, str):
        return None
    trimmed = value.strip()
    if not trimmed:
        return None
    if trimmed == source.base_name.strip():
        return target.base_name
    if trimmed == source.deployment_name.strip():
        return target.deployment_form
    return None


def _replace_model_in_yaml_ref(node: dict | list | Any, source: ModelRef, target: ModelRef) -> bool:
    """Recursively rewrite ``model`` keys matching either source name. Returns True if anything changed."""
    changed = False
    if isinstance(node, dict):
        replacement = _map_model_name(node.get("model"), source, target)
        if replacement is not None:
            node["model"] = replacement
            changed = True
        for value in node.values():
            if _replace_model_in_yaml_ref(value, source, target):
                changed = True
    elif isinstance(node, list):
        for item in node:
            if _replace_model_in_yaml_ref(item, source, target):
                changed = True
    return changed


def _case_expr(column: str, target_base: str | None, target_dep: str | None) -> str:
    return (
        f"CASE WHEN trim({column}) = :src_base THEN {target_base} "
        f"WHEN trim({column}) = :src_dep THEN {target_dep} ELSE {column} END"
    )


def _migrate_assistants(session: Session, source: ModelRef, target: ModelRef) -> tuple[int, int]:
    """Rewrite llm_model_type and image_generation_model on assistants and the latest configurations.

    Raw SQL bypasses BaseModelWithSQLSupport.update(), which always sets update_date.
    Table names are trusted constants; all values are bind params.
    Returns (assistants_updated, assistant_configurations_updated).
    """
    llm_case = _case_expr("llm_model_type", ":tgt_base", ":tgt_dep")
    if target.supports_image_generation:
        image_case = _case_expr("image_generation_model", ":tgt_base", ":tgt_dep")
    else:
        image_case = _case_expr("image_generation_model", "NULL", "NULL")
    set_clause = f"SET llm_model_type = {llm_case}, image_generation_model = {image_case}"
    where_clause = (
        "(trim(llm_model_type) IN (:src_base, :src_dep) OR trim(image_generation_model) IN (:src_base, :src_dep))"
    )
    src_base = source.base_name.strip()
    params = {
        "src_base": src_base,
        # A blank deployment name must not match empty columns: reuse the base name so the branch is unreachable.
        "src_dep": source.deployment_name.strip() or src_base,
        "tgt_base": target.base_name,
        "tgt_dep": target.deployment_form,
    }

    sql_assistants = text(f"UPDATE {Assistant.__tablename__} {set_clause} WHERE {where_clause}")
    # Only the latest version per assistant is migrated; historical snapshots stay untouched.
    sql_configurations = text(f"""
        UPDATE {AssistantConfiguration.__tablename__} AS ac
        {set_clause}
        WHERE {where_clause}
          AND version_number = (
              SELECT MAX(ac2.version_number)
              FROM {AssistantConfiguration.__tablename__} ac2
              WHERE ac2.assistant_id = ac.assistant_id
          )
    """)  # noqa: S608  # table names are constants, all values are bind params

    r_assistants = session.execute(sql_assistants.bindparams(**params))
    r_configurations = session.execute(sql_configurations.bindparams(**params))
    return r_assistants.rowcount, r_configurations.rowcount


def _rewrite_models(items: list | None, source: ModelRef, target: ModelRef) -> list | None:
    """Return a new list with mapped ``model`` values, or None when nothing changed."""
    if not items:
        return None
    changed = False
    result = []
    for item in items:
        replacement = _map_model_name(item.model, source, target)
        if replacement is not None:
            result.append(item.model_copy(update={"model": replacement}))
            changed = True
        else:
            result.append(item)
    return result if changed else None


def _migrate_workflow_yaml(workflow: WorkflowConfig, source: ModelRef, target: ModelRef) -> bool:
    yaml_config = workflow.yaml_config
    if not (yaml_config and any(name in yaml_config for name in source.names)):
        return False
    parsed = yaml.safe_load(yaml_config)
    if not _replace_model_in_yaml_ref(parsed, source, target):
        return False
    workflow.yaml_config = yaml.dump(
        parsed, Dumper=_LiteralBlockDumper, default_flow_style=False, sort_keys=False, allow_unicode=True
    )
    return True


def _migrate_workflows(session: Session, source: ModelRef, target: ModelRef) -> tuple[int, int]:
    """Rewrite model references in workflows. Returns (updated, skipped)."""
    # LIKE pre-filter only; the Python-side rewrite is authoritative.
    conditions = []
    for name in source.names:
        conditions.append(WorkflowConfig.yaml_config.contains(name))
        conditions.append(func.cast(WorkflowConfig.assistants, String).contains(name))
        conditions.append(func.cast(WorkflowConfig.custom_nodes, String).contains(name))
    # Lock the rows and refresh them so a concurrent user save is not overwritten by stale values.
    workflows = session.exec(
        select(WorkflowConfig).where(or_(*conditions)).with_for_update().execution_options(populate_existing=True)
    ).all()

    updated_count = 0
    skipped_count = 0
    for workflow in workflows:
        try:
            changed = False
            new_assistants = _rewrite_models(workflow.assistants, source, target)
            if new_assistants is not None:
                workflow.assistants = new_assistants
                changed = True
            new_nodes = _rewrite_models(workflow.custom_nodes, source, target)
            if new_nodes is not None:
                workflow.custom_nodes = new_nodes
                changed = True
            changed |= _migrate_workflow_yaml(workflow, source, target)
            if changed:
                # Derive the parsed columns here, per workflow: the MCP rows hook would otherwise do it at
                # flush, where one stored YAML that no longer validates would roll back the whole retirement.
                workflow.derive_columns_from_yaml_if_stale()
                session.add(workflow)
                updated_count += 1
        except (yaml.YAMLError, ValueError, TypeError, AttributeError) as e:
            # YAML that does not parse, or parses but no longer validates as an execution config.
            # Only the YAML error text is logged: a validation error would echo stored values.
            reason = str(e) if isinstance(e, yaml.YAMLError) else type(e).__name__
            logger.warning(f"Skipping workflow id={workflow.id} name='{workflow.name}': {reason}")
            session.expunge(workflow)
            skipped_count += 1
    return updated_count, skipped_count


class LLMRetirementService:
    def retire_model(
        self,
        deprecated_model: str,
        replacement_model: str,
        check_models_existence: bool = True,
    ) -> LLMRetirementResult:
        logger.info(f"Starting LLM model retirement: '{deprecated_model}' -> '{replacement_model}'")

        if check_models_existence:
            self._validate_models_exist(deprecated_model, replacement_model)

        with Session(Assistant.get_engine()) as session:
            assistants_updated, configurations_updated = self._retire_assistants(
                session, deprecated_model, replacement_model
            )
            workflows_updated, workflows_skipped = self._retire_workflows(session, deprecated_model, replacement_model)
            session.commit()

        result = LLMRetirementResult(
            assistants_updated=assistants_updated,
            assistant_configurations_updated=configurations_updated,
            workflows_updated=workflows_updated,
            workflows_skipped=workflows_skipped,
        )

        logger.info(
            f"LLM model retirement complete: deprecated='{deprecated_model}', replacement='{replacement_model}', "
            f"assistants={result.assistants_updated}, "
            f"configurations={result.assistant_configurations_updated}, "
            f"workflows={result.workflows_updated}, "
            f"workflows_skipped={result.workflows_skipped}"
        )
        return result

    def retire_model_with_status(self, source_base_name: str, target_base_name: str, user: User) -> LLMRetirementResult:
        """Migrate assets off a Deprecated model and mark it Retired, all in one transaction.

        Validation and catalog reads happen before the transaction (an open transactional_session
        is joined by get_session(), so a catalog read inside it would see uncommitted rows).

        A workflow whose YAML cannot be parsed or no longer validates is skipped, not failed: the model
        is still retired, that workflow keeps referencing it, and the count is returned in workflows_skipped.
        """
        # Imported here like the other methods of this class: llm_service is resolved at call time,
        # so patching it at its source module (as the tests do) takes effect.
        from codemie.configs.llm_config import ModelStatus
        from codemie.core.exceptions import ExtendedHTTPException
        from codemie.clients.postgres import transactional_session
        from codemie.repository.llm_model_status_repository import LLMModelStatusRepository
        from codemie.service.llm_service.llm_service import llm_service

        source_model, target_model = self._resolve_for_retirement(source_base_name, target_base_name)
        source = ModelRef(source_model.base_name, source_model.deployment_name, source_model.supports_image_generation)
        target = ModelRef(target_model.base_name, target_model.deployment_name, target_model.supports_image_generation)

        names = sorted({source.base_name, target.base_name})
        with transactional_session() as session:
            for name in names:
                LLMModelStatusRepository.ensure_row(session, name)
            rows = LLMModelStatusRepository.lock_rows(session, names)
            source_row, target_row = rows[source.base_name], rows[target.base_name]
            source_status = source_row.status if source_row else None
            if source_status == ModelStatus.RETIRED.value:
                raise ExtendedHTTPException(
                    code=409,
                    message=f"Model '{source.base_name}' is retired; its status cannot be changed",
                )
            if source_status != ModelStatus.DEPRECATED.value:
                raise ExtendedHTTPException(
                    code=409,
                    message="Source model is not deprecated",
                    details=f"Model '{source.base_name}' must be Deprecated before it can be retired.",
                )
            target_status = target_row.status if target_row else None
            if target_status != ModelStatus.ENABLED.value or not target_model.enabled:
                raise ExtendedHTTPException(
                    code=409,
                    message="Target model is not enabled",
                    details=f"Model '{target.base_name}' must be Enabled to receive migrated assets.",
                )
            assistants_updated, configurations_updated = _migrate_assistants(session, source, target)
            workflows_updated, workflows_skipped = _migrate_workflows(session, source, target)
            LLMModelStatusRepository.set_status_locked(session, source_row, ModelStatus.RETIRED, user)

        llm_service.get_model_status_overrides(force_refresh=True)
        logger.info(
            f"LLM model retired: '{source.base_name}' -> '{target.base_name}', assistants={assistants_updated}, "
            f"configurations={configurations_updated}, workflows={workflows_updated}, skipped={workflows_skipped}"
        )
        return LLMRetirementResult(
            assistants_updated=assistants_updated,
            assistant_configurations_updated=configurations_updated,
            workflows_updated=workflows_updated,
            workflows_skipped=workflows_skipped,
        )

    @staticmethod
    def _resolve_for_retirement(source_name: str, target_name: str) -> tuple[LLMModel, LLMModel]:
        """Validate both names against the catalogs (400/404) and return their chat LLMModels."""
        from codemie.core.exceptions import ExtendedHTTPException
        from codemie.service.llm_service.llm_service import llm_service

        def matches(model, name: str) -> bool:
            return name.strip() in (model.base_name.strip(), (model.deployment_name or "").strip())

        non_chat = [
            *llm_service.get_all_embedding_model_info(),
            *llm_service.get_all_audio_transcription_model_info(),
        ]
        routers = llm_service.get_llm_routers()
        chat = llm_service.get_all_llm_model_info()
        names = (source_name, target_name)

        for name in names:
            if any(matches(m, name) for m in non_chat) or any(r.base_name.strip() == name.strip() for r in routers):
                raise ExtendedHTTPException(
                    code=400,
                    message="Unsupported model type",
                    details=f"Model '{name}' is not a chat model and cannot be retired or used as a replacement.",
                )
        resolved = []
        for name in names:
            model = next((m for m in chat if matches(m, name)), None)
            if model is None:
                raise ExtendedHTTPException(
                    code=404,
                    message="Model not found",
                    details=f"Model '{name}' is not in the chat model catalog.",
                )
            resolved.append(model)
        for model in resolved:
            if model.is_declared_litellm_router():
                raise ExtendedHTTPException(
                    code=400,
                    message="Unsupported model type",
                    details=f"Model '{model.base_name}' is a LiteLLM auto-router.",
                )
        if resolved[0].base_name == resolved[1].base_name:
            raise ExtendedHTTPException(
                code=400,
                message="Source and target are the same model",
                details="Choose a different replacement model.",
            )
        return resolved[0], resolved[1]

    @staticmethod
    def _retire_assistants(session: Session, deprecated_model: str, replacement_model: str) -> tuple[int, int]:
        """
        Update llm_model_type in assistants and assistant_configurations via raw SQL.

        Raw SQL is used to bypass BaseModelWithSQLSupport.update() which unconditionally
        sets update_date. Table names come from trusted __tablename__ constants;
        user values go through bind params.

        Returns (assistants_updated, configurations_updated).
        """
        # All rows in assistants that reference the deprecated model
        sql_assistants = text(f"""
            UPDATE {Assistant.__tablename__}
            SET llm_model_type = :replacement_model
            WHERE llm_model_type = :deprecated_model
        """)

        # Only the latest version (MAX version_number) per assistant is updated;
        # historical snapshots are left untouched.
        sql_configurations = text(f"""
            UPDATE {AssistantConfiguration.__tablename__} AS ac
            SET llm_model_type = :replacement_model
            WHERE llm_model_type = :deprecated_model
              AND version_number = (
                  SELECT MAX(ac2.version_number)
                  FROM {AssistantConfiguration.__tablename__} ac2
                  WHERE ac2.assistant_id = ac.assistant_id
              )
        """)

        params = {"deprecated_model": deprecated_model, "replacement_model": replacement_model}

        # session.execute() (not session.exec()) is required to get CursorResult.rowcount
        # for UPDATE statements. session.exec() returns ScalarResult which lacks rowcount.
        r_assistants = session.execute(sql_assistants.bindparams(**params))
        r_configurations = session.execute(sql_configurations.bindparams(**params))

        return r_assistants.rowcount, r_configurations.rowcount

    @staticmethod
    def _validate_models_exist(deprecated_model: str, replacement_model: str) -> None:
        """Raise ExtendedHTTPException(400) if either model name is not known to the LLM service."""
        from codemie.core.exceptions import ExtendedHTTPException
        from codemie.service.llm_service.llm_service import llm_service

        known_names = {m.base_name for m in llm_service.get_all_llm_model_info()}
        if replacement_model not in known_names:
            raise ExtendedHTTPException(
                code=400,
                message="Unknown replacement model",
                details=f"Model '{replacement_model}' is not registered in the LLM service. "
                "Pass checkModelsExistence=false to skip this validation.",
            )

    @staticmethod
    def _retire_workflows(session: Session, deprecated_model: str, replacement_model: str) -> tuple[int, int]:
        # Pre-filter: load only workflows that mention the deprecated model name anywhere.
        # This is a substring pre-filter (LIKE), so it may load false-positive rows.
        # The Python-side helpers below are authoritative for whether a real change occurred.
        query = select(WorkflowConfig).where(
            or_(
                WorkflowConfig.yaml_config.contains(deprecated_model),
                func.cast(WorkflowConfig.assistants, String).contains(deprecated_model),
            )
        )
        workflows = session.exec(query).all()

        updated_count = 0
        skipped_count = 0
        for workflow in workflows:
            try:
                changed = LLMRetirementService._update_assistants_field(workflow, deprecated_model, replacement_model)
                changed |= LLMRetirementService._update_yaml_config_field(workflow, deprecated_model, replacement_model)
                if changed:
                    # Derive the parsed columns here, per workflow: the MCP rows hook would otherwise do it at
                    # flush, where one stored YAML that no longer validates would roll back the whole retirement.
                    workflow.derive_columns_from_yaml_if_stale()
                    # session.add() (not .update()) so SQLAlchemy only flushes actually-changed attributes,
                    # excluding update_date which we never assign.
                    session.add(workflow)
                    updated_count += 1
            except (yaml.YAMLError, ValueError, TypeError, AttributeError) as e:
                # YAML that does not parse, or parses but no longer validates as an execution config
                # Only the YAML error text is logged: a validation error would echo stored values.
                reason = str(e) if isinstance(e, yaml.YAMLError) else type(e).__name__
                logger.warning(f"Skipping workflow id={workflow.id} name='{workflow.name}': {reason}")
                session.expunge(workflow)
                skipped_count += 1

        return updated_count, skipped_count

    @staticmethod
    def _update_assistants_field(workflow: WorkflowConfig, deprecated_model: str, replacement_model: str) -> bool:
        """Update the JSONB assistants column. Returns True if any assistant model was replaced."""
        if not workflow.assistants:
            return False
        new_assistants = [
            asst.model_copy(update={"model": replacement_model}) if asst.model == deprecated_model else asst
            for asst in workflow.assistants
        ]
        # strict=True: both lists are always the same length (one-for-one comprehension)
        if any(a.model != b.model for a, b in zip(workflow.assistants, new_assistants, strict=True)):
            workflow.assistants = new_assistants
            return True
        return False

    @staticmethod
    def _update_yaml_config_field(workflow: WorkflowConfig, deprecated_model: str, replacement_model: str) -> bool:
        """Update the TEXT yaml_config column. Returns True if any model key was replaced."""
        if not (workflow.yaml_config and deprecated_model in workflow.yaml_config):
            return False
        parsed = yaml.safe_load(workflow.yaml_config)
        if _replace_model_in_yaml(parsed, deprecated_model, replacement_model):
            # sort_keys=False preserves original key ordering; _LiteralBlockDumper
            # keeps multiline strings as block scalars (|) instead of escaped quotes
            workflow.yaml_config = yaml.dump(
                parsed, Dumper=_LiteralBlockDumper, default_flow_style=False, sort_keys=False, allow_unicode=True
            )
            return True
        return False

    def retire_models_bulk(
        self,
        retirements: list[LLMRetirementPair],
        check_models_existence: bool = True,
    ) -> list[LLMBulkRetirementItemResult]:
        """Retire multiple deprecated models. Each pair runs in its own transaction.
        Failures are captured per-item; remaining pairs continue processing."""
        results = []
        for pair in retirements:
            try:
                result = self.retire_model(
                    deprecated_model=pair.deprecated_model,
                    replacement_model=pair.replacement_model,
                    check_models_existence=check_models_existence,
                )
                results.append(
                    LLMBulkRetirementItemResult(
                        deprecated_model=pair.deprecated_model,
                        replacement_model=pair.replacement_model,
                        success=True,
                        assistants_updated=result.assistants_updated,
                        assistant_configurations_updated=result.assistant_configurations_updated,
                        workflows_updated=result.workflows_updated,
                        workflows_skipped=result.workflows_skipped,
                    )
                )
            except Exception as e:
                logger.error(f"Bulk retirement failed for '{pair.deprecated_model}' -> '{pair.replacement_model}': {e}")
                results.append(
                    LLMBulkRetirementItemResult(
                        deprecated_model=pair.deprecated_model,
                        replacement_model=pair.replacement_model,
                        success=False,
                        error=str(e),
                    )
                )
        return results


llm_retirement_service = LLMRetirementService()
