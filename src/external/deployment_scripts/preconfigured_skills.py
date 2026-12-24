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

"""
Preconfigured skills loader for marketplace.

This module loads predefined skill templates from YAML files during application
startup and creates them in the database with SYSTEM_USER as the owner.
Similar to preconfigured assistants, these skills are loaded into the marketplace
and accessible to all users.
"""

import base64
import mimetypes
import os
from datetime import UTC, datetime
from pathlib import Path

import yaml
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlmodel import Session, select

from codemie.configs import config, logger
from codemie.core.models import SYSTEM_USER
from codemie.repository.repository_factory import FileRepositoryFactory
from codemie.repository.skill_repository import SkillRepository
from codemie.rest_api.models.assistant import ToolKitDetails
from codemie.rest_api.models.category import Category
from codemie.rest_api.models.skill import SkillCompanionFilePayload, SkillVisibility
from codemie.rest_api.utils.default_applications import CODEMIE_PROJECT_NAME
from codemie.service.skill_service import SkillService
from codemie_tools.base.models import ToolSet

# skill_name -> UUID of skills created/updated from templates (for later use if needed)
preconfigured_skill_ids: dict[str, str] = {}
_BUNDLE_TEMPLATE_FILENAMES = ("skill.yaml", "skill.yml")
_COMPANION_DIRECTORIES = ("references", "assets")

# Category ids a template may name that are not among the seed rows of assistant-categories.yaml
_EXTRA_DEFAULT_CATEGORIES = {"talent-acquisition": "Talent Acquisition", "other": "Other"}
_FALLBACK_CATEGORY_ID = "other"
_SEED_CATEGORIES_FILE = Path(__file__).resolve().parents[3] / "config" / "categories" / "assistant-categories.yaml"


def get_preconfigured_skill_id_by_name(name: str) -> str | None:
    """
    Get the ID of a preconfigured skill by its name.

    Args:
        name: The name of the skill.

    Returns:
        The skill ID or None if not found.
    """
    return preconfigured_skill_ids.get(name)


def _load_skill_template_file(file_path: Path) -> dict | None:
    """Load a YAML skill template file from disk."""
    with file_path.open(encoding="utf-8") as file:
        skill_data = yaml.safe_load(file.read())

    if skill_data and "name" in skill_data:
        return skill_data

    logger.warning(f"Invalid skill template in {file_path.name}: missing 'name' field")
    return None


def _encode_companion_file(file_path: Path, bundle_root: Path) -> dict[str, str | int]:
    """Serialize a companion file payload for storage on the skill record."""
    raw_content = file_path.read_bytes()
    mime_type = mimetypes.guess_type(file_path.name)[0] or "application/octet-stream"

    try:
        content = raw_content.decode("utf-8")
        encoding = "text"
    except UnicodeDecodeError:
        content = base64.b64encode(raw_content).decode("ascii")
        encoding = "base64"

    return {
        "path": file_path.relative_to(bundle_root).as_posix(),
        "mime_type": mime_type,
        "encoding": encoding,
        "size_bytes": len(raw_content),
        "content": content,
    }


def _load_companion_files(bundle_root: Path) -> list[dict[str, str | int]]:
    """Load optional references/assets directories for a bundled skill template."""
    companion_files: list[dict[str, str | int]] = []
    for directory_name in _COMPANION_DIRECTORIES:
        companion_root = bundle_root / directory_name
        if not companion_root.exists():
            continue

        for file_path in sorted(path for path in companion_root.rglob("*") if path.is_file()):
            companion_files.append(_encode_companion_file(file_path, bundle_root))

    return companion_files


def _load_bundled_skill_template(bundle_dir: Path) -> dict | None:
    """Load a bundled skill template from a directory containing skill.yaml and optional companion files."""
    template_file = next(
        (bundle_dir / name for name in _BUNDLE_TEMPLATE_FILENAMES if (bundle_dir / name).exists()),
        None,
    )
    if not template_file:
        return None

    skill_data = _load_skill_template_file(template_file)
    if not skill_data:
        return None

    skill_data["companion_files"] = _load_companion_files(bundle_dir)
    return skill_data


def load_skill_templates() -> list[dict]:
    """
    Load skill templates from YAML files in the skill templates directory.

    Returns:
        List of skill template dictionaries.
    """
    templates_dir = Path(config.SKILL_TEMPLATES_DIR)
    skill_templates = []

    logger.info(f"Loading skill templates from {templates_dir}")

    if not templates_dir.exists():
        logger.warning(f"Skill templates directory does not exist: {templates_dir}")
        return skill_templates

    try:
        for entry in sorted(templates_dir.iterdir()):
            try:
                skill_data = None
                if entry.is_file() and entry.suffix in {".yaml", ".yml"}:
                    skill_data = _load_skill_template_file(entry)
                elif entry.is_dir():
                    skill_data = _load_bundled_skill_template(entry)

                if skill_data and "name" in skill_data:
                    skill_templates.append(skill_data)
                    logger.info(f"Loaded skill template: {skill_data['name']}")
            except Exception as e:
                logger.error(f"Failed to load skill template from {entry.name}: {e}")
    except Exception as e:
        logger.error(f"Failed to load skill templates from directory: {e}")

    return skill_templates


def _store_companion_files(
    skill_id: str, template: dict, existing_records: list[dict] | None = None
) -> list[dict] | None:
    """Upload the template's companion files as versioned blobs and return their storage records.

    Returns None when the upload fails, so the caller keeps whatever the skill already has: a storage problem at
    startup must not wipe a skill's files or stop the other skills from loading. Files whose key is already in
    ``existing_records`` are not uploaded again, so running this on every startup writes nothing for unchanged files.
    """
    payloads = [SkillCompanionFilePayload(**file_data) for file_data in template.get("companion_files") or []]
    if not payloads:
        return []
    try:
        file_repo = FileRepositoryFactory.get_current_repository()
        return SkillService._upload_companion_files(skill_id, payloads, file_repo, existing_records=existing_records)
    except Exception as e:
        logger.error(f"Failed to store companion files of skill '{template.get('name')}': {e}", exc_info=True)
        return None


def _parse_template_toolkits(template: dict) -> list[ToolKitDetails] | None:
    """Parse a template's `toolkits` key into validated ToolKitDetails, never raising.

    Returns None when parsing fails (malformed entry, or a toolkit name that is not a
    known ToolSet member), so the caller can keep whatever the skill already has instead
    of silently wiping it — the same contract as ``_store_companion_files``. A malformed
    entry must not abort the whole preconfigured-skills startup pass either way: it is
    logged here, and the caller falls back to an empty list for this one skill on create.
    """
    valid_toolkit_names = {toolset.value for toolset in ToolSet}
    try:
        parsed_toolkits = []
        for tk in template.get('toolkits', []):
            toolkit_details = ToolKitDetails(**tk)
            if toolkit_details.toolkit not in valid_toolkit_names:
                raise ValueError(f"Unknown toolkit '{toolkit_details.toolkit}'")
            parsed_toolkits.append(toolkit_details)
        return parsed_toolkits
    except Exception as e:
        logger.error(f"Invalid 'toolkits' entry for skill '{template.get('name')}': {e}")
        return None


def _default_category_names() -> dict[str, str]:
    """Default name of every category id a template may use: the seed rows plus Talent Acquisition and Other."""
    with _SEED_CATEGORIES_FILE.open(encoding="utf-8") as file:
        seed = yaml.safe_load(file) or {}
    names = {row["id"]: row["name"] for row in seed.get("categories", [])}
    return {**names, **_EXTRA_DEFAULT_CATEGORIES}


def _category_for(session: Session, category_id: str, default_names: dict[str, str]) -> str | None:
    """The platform category that stands for ``category_id``: its id, else the default name, else a new row.

    A category an admin recreated under another id is found by its name (names are unique). A missing one is
    inserted with its default id and name; ``ON CONFLICT DO NOTHING`` leaves a concurrent insert alone, and the
    row is read back by name. Returns None for an id without a default name."""
    if session.get(Category, category_id):
        return category_id
    name = default_names.get(category_id)
    if not name:
        return None
    by_name = session.exec(select(Category).where(Category.name == name)).first()
    if by_name is None:
        now = datetime.now(UTC)
        session.execute(
            pg_insert(Category.__table__)
            .values(id=category_id, name=name, description="", date=now, update_date=now)
            .on_conflict_do_nothing()
        )
        by_name = session.exec(select(Category).where(Category.name == name)).first()
    return by_name.id if by_name else None


def _resolve_template_categories(ids: list[str]) -> list[str] | None:
    """Map a template's category ids to platform category ids; None when the platform list cannot be used.

    Each id resolves by id, else by its default name, else by inserting the default row, else to Other (resolved
    the same way). The result has no duplicates. An empty or unreadable platform list returns None, so the caller
    leaves a skill's categories as they are instead of writing an empty list."""
    try:
        with Session(Category.get_engine()) as session:
            if session.exec(select(Category.id).limit(1)).first() is None:
                logger.warning("Platform category list is empty; preconfigured skills keep their categories")
                return None
            default_names = _default_category_names()
            resolved: list[str] = []
            for category_id in ids:
                target = _category_for(session, category_id, default_names)
                if target is None:
                    target = _category_for(session, _FALLBACK_CATEGORY_ID, default_names)
                if target is not None and target not in resolved:
                    resolved.append(target)
            session.commit()
            return resolved
    except Exception as e:
        logger.error(f"Failed to resolve preconfigured skill categories: {e}", exc_info=True)
        return None


def create_or_update_skill(template: dict) -> str | None:
    """
    Create a preconfigured skill from template if it doesn't exist, or update if it does.

    Args:
        template: The skill template dictionary from YAML.

    Returns:
        The skill ID if created/updated, None if failed.
    """
    skill_name = template.get('name')
    project = template.get('project', CODEMIE_PROJECT_NAME)

    # Check if skill already exists using repository
    existing_skill = SkillRepository.get_by_name_author_project(
        name=skill_name,
        author_id=SYSTEM_USER.id,
        project=project,
    )

    # Platform category ids for the template's categories; None keeps the skill's categories as they are
    categories = _resolve_template_categories(template.get('categories', []))

    if existing_skill:
        logger.info(f"Skill '{skill_name}' already exists, updating...")

        # Prepare updates
        updates = {
            "description": template.get("description", ""),
            "content": template.get("content", ""),
            "visibility": SkillVisibility(template.get("visibility", "public")),
        }
        if categories is not None:
            updates["categories"] = categories
        parsed_toolkits = _parse_template_toolkits(template)
        if parsed_toolkits is not None:
            updates["toolkits"] = parsed_toolkits
        companion_files = _store_companion_files(existing_skill.id, template, existing_skill.companion_files)
        if companion_files is not None:
            updates["companion_files"] = companion_files

        # Update using repository
        updated_skill = SkillRepository.update(existing_skill.id, updates)
        if updated_skill:
            logger.info(f"Skill '{skill_name}' updated successfully.")
            return updated_skill.id
        else:
            logger.error(f"Failed to update skill '{skill_name}'")
            return None

    # Create new skill using repository
    skill_data = {
        "name": skill_name,
        "description": template.get("description", ""),
        "content": template.get("content", ""),
        "project": project,
        "visibility": SkillVisibility(template.get("visibility", "public")),
        "created_by": SYSTEM_USER,
        "companion_files": [],
        "toolkits": _parse_template_toolkits(template) or [],
    }
    if categories is not None:
        skill_data["categories"] = categories

    try:
        new_skill = SkillRepository.create(skill_data)
        logger.info(f"Skill '{skill_name}' created successfully with ID: {new_skill.id}")
        # The blob owner is the skill's id, so the files can only be uploaded once the skill exists.
        companion_files = _store_companion_files(new_skill.id, template)
        if companion_files:
            SkillRepository.update(new_skill.id, {"companion_files": companion_files})
        return new_skill.id
    except Exception as e:
        logger.error(f"Failed to create skill '{skill_name}': {e}", exc_info=True)
        return None


def manage_preconfigured_skills() -> None:
    """
    Load and manage preconfigured skills from templates during application startup.

    This function:
    1. Loads skill templates from YAML files
    2. Creates or updates skills in the database via SkillRepository
    3. Sets SYSTEM_USER as the owner
    4. Makes skills PUBLIC (marketplace) by default
    """
    logger.info("Managing preconfigured skills from templates")

    # Load templates from YAML files
    templates = load_skill_templates()

    if not templates:
        logger.warning("No skill templates found")
        return

    # Create or update each skill
    success_count = 0
    for template in templates:
        skill_name = template.get('name')
        if not skill_name:
            logger.warning(f"Skipping template without name: {template}")
            continue

        skill_id = create_or_update_skill(template)
        if skill_id:
            preconfigured_skill_ids[skill_name] = skill_id
            success_count += 1

    logger.info(f"Preconfigured skills management completed. Processed {success_count}/{len(templates)} skills.")
