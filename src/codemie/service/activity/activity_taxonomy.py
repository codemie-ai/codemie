# Copyright 2026 EPAM Systems, Inc. ("EPAM")
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0

"""Activity event domain/entity/event-type constants, and the taxonomy catalogue.

This is the leaf module (no project imports) that defines `ActivityDomain`,
`ActivityEntityType`, and the per-domain `*Event` constant classes, so that
`config.py` can import them directly with no import cycle. `activity_models.py`
re-exports the same objects for existing call sites.

It also maps every known activity `event_type` string to a human-readable label
and a UI-facing category. Used by presentation layers (e.g. the activity
events API) to group and label raw event_type values without duplicating
this knowledge across callers.

Unknown event_type values fall back to the raw event_type as label and
"Other" as category, so a taxonomy gap degrades a single row's presentation
instead of failing the whole listing. Rows written by older code or other
emitters can still be in the table, so lookups must be total.
"""

# Alphabetical order; it is exposed as-is by the activity-events metadata API.
CATEGORIES = ("Account", "Budget", "Members", "Settings")
FALLBACK_CATEGORY = "Other"


class ActivityDomain:
    USER_MANAGEMENT = "user_management"
    BUDGET_MANAGEMENT = "budget_management"
    PROJECT_MANAGEMENT = "project_management"
    CUSTOMER_CONFIG = "customer_config"
    MARKETPLACE = "marketplace"
    ASSISTANT = "assistant"
    HOSTED_APPLICATION = "hosted_application"
    INTERNAL_INTEGRATIONS = "internal_integrations"


class ActivityEntityType:
    USER = "user"
    PROJECT = "project"
    BUDGET = "budget"
    PROJECT_BUDGET_GROUP = "project_budget_group"
    USER_BUDGET_ASSIGNMENT = "user_budget_assignment"
    PROJECT_BUDGET_ASSIGNMENT = "project_budget_assignment"
    CUSTOMER_CONFIG_SETTING = "customer_config_setting"
    ASSISTANT = "assistant"
    HOSTED_APPLICATION = "hosted_application"
    INTERNAL_INTEGRATIONS = "internal_integrations"


class MarketplaceModerationEvent:
    """Moderation decisions on a marketplace entity (EXECUTION-PLAN 9.3, F-35).

    These replace `mm_marketplace_event`, a table with a free-text actor, a
    float timestamp and no reader anywhere in the codebase. Each name is the
    lower-cased legacy `event_type` it supersedes, so the backfill in
    `a9c1t2i3v4e5` (`'marketplace.assistant.' || lower(e.event_type)`) and the
    live writer produce the same strings and a reader sees one continuous
    history across the cut-over.
    """

    ASSISTANT_SUBMITTED = "marketplace.assistant.submitted"
    ASSISTANT_RE_SUBMITTED = "marketplace.assistant.re_submitted"
    ASSISTANT_APPROVED = "marketplace.assistant.approved"
    ASSISTANT_REJECTED = "marketplace.assistant.rejected"
    ASSISTANT_FORCE_PUBLISHED = "marketplace.assistant.force_published"
    ASSISTANT_WITHDRAWN = "marketplace.assistant.withdrawn"
    ASSISTANT_PROMPT_VIEWED = "marketplace.assistant.prompt_viewed"
    THRESHOLD_UPDATED = "marketplace.threshold.updated"
    THRESHOLD_RESET = "marketplace.threshold.reset"


class ProjectManagementEvent:
    PROJECT_CREATED = "project.created"
    PROJECT_UPDATED = "project.updated"
    PROJECT_DELETED = "project.deleted"
    PROJECT_OWNERSHIP_CHANGED = "project.ownership_changed"
    MEMBER_SPEND_ENFORCEMENT_UPDATED = "project.member_spend_enforcement.updated"


class AssistantEvent:
    GRANT_ADDED = "assistant.grant.added"
    GRANT_REMOVED = "assistant.grant.removed"


class HostedApplicationEvent:
    GRANT_ADDED = "hosted_application.grant.added"
    GRANT_REMOVED = "hosted_application.grant.removed"
    SHARE_LINK_CREATED = "hosted_application.share_link.created"
    SHARE_LINK_REVOKED = "hosted_application.share_link.revoked"


class IntegrationEvent:
    """Audit outcomes for Control Plane project integration requests."""

    RELEASED = "internal_integrations.released"
    DENIED = "internal_integrations.denied"
    NOT_FOUND = "internal_integrations.not_found"
    FAILED = "internal_integrations.failed"


class CustomerConfigEvent:
    SETTING_UPDATED = "customer_config.setting.updated"
    SETTING_RESET = "customer_config.setting.reset"


class UserManagementEvent:
    USER_CREATED = "user.created"
    USER_UPDATED = "user.updated"
    USER_DEACTIVATED = "user.deactivated"
    USER_REACTIVATED = "user.reactivated"
    USER_LOGIN = "user.login"
    USER_LOGOUT = "user.logout"
    USER_PROJECT_ASSIGNED = "user.project.assigned"
    USER_PROJECT_REMOVED = "user.project.removed"
    USER_PROJECT_ROLE_UPDATED = "user.project.role_updated"
    USER_REMAPPED = "user.remapped"
    USER_MODEL_OVERRIDE_SET = "user.model_override.set"
    USER_MODEL_OVERRIDE_REMOVED = "user.model_override.removed"


class BudgetManagementEvent:
    BUDGET_CREATED = "budget.created"
    BUDGET_UPDATED = "budget.updated"
    BUDGET_DELETED = "budget.deleted"
    USER_BUDGET_ASSIGNED = "budget.user_assignment.created"
    USER_BUDGET_REMOVED = "budget.user_assignment.deleted"
    PROJECT_BUDGET_ASSIGNED = "budget.project_assignment.created"
    PROJECT_BUDGET_REMOVED = "budget.project_assignment.deleted"
    PROJECT_BUDGET_CREATED = "budget.project_budget.created"
    PROJECT_BUDGET_UPDATED = "budget.project_budget.updated"
    PROJECT_BUDGET_DELETED = "budget.project_budget.deleted"
    PROJECT_BUDGET_GROUP_CREATED = "budget.project_budget_group.created"
    PROJECT_BUDGET_GROUP_UPDATED = "budget.project_budget_group.updated"
    PROJECT_BUDGET_GROUP_DELETED = "budget.project_budget_group.deleted"
    MEMBER_ALLOCATION_OVERRIDDEN = "budget.member_allocation.overridden"
    MEMBER_ALLOCATION_OVERRIDE_CLEARED = "budget.member_allocation.override_cleared"
    PROJECT_BUDGET_REBALANCED = "budget.project_budget.rebalanced"
    PROJECT_BUDGET_RESET = "budget.project_budget.reset"
    PROJECT_BUDGET_GROUP_REBALANCED = "budget.project_budget_group.rebalanced"
    PROJECT_BUDGET_GROUP_RESET = "budget.project_budget_group.reset"
    PROJECT_BUDGET_STOPPED = "budget.project_budget.stopped"
    PROJECT_BUDGET_RESTORED = "budget.project_budget.restored"


EVENT_TAXONOMY: dict[str, tuple[str, str]] = {
    # --- ProjectManagementEvent -> Settings ---
    "project.created": ("Project Created", "Settings"),
    "project.updated": ("Project Updated", "Settings"),
    "project.deleted": ("Project Deleted", "Settings"),
    "project.ownership_changed": ("Project Ownership Changed", "Settings"),
    # Categorized as Budget (not Settings) so it groups with the other budget-related events.
    "project.member_spend_enforcement.updated": ("Member Spend Enforcement Updated", "Budget"),
    # --- MarketplaceModerationEvent / AssistantEvent -> Settings ---
    "marketplace.assistant.submitted": ("Marketplace Assistant Submitted", "Settings"),
    "marketplace.assistant.re_submitted": ("Marketplace Assistant Re-submitted", "Settings"),
    "marketplace.assistant.approved": ("Marketplace Assistant Approved", "Settings"),
    "marketplace.assistant.rejected": ("Marketplace Assistant Rejected", "Settings"),
    "marketplace.assistant.force_published": ("Marketplace Assistant Force Published", "Settings"),
    "marketplace.assistant.withdrawn": ("Marketplace Assistant Withdrawn", "Settings"),
    "marketplace.assistant.prompt_viewed": ("Marketplace Assistant Prompt Viewed", "Settings"),
    "marketplace.threshold.updated": ("Marketplace Threshold Updated", "Settings"),
    "marketplace.threshold.reset": ("Marketplace Threshold Reset", "Settings"),
    "assistant.grant.added": ("Assistant Grant Added", "Settings"),
    "assistant.grant.removed": ("Assistant Grant Removed", "Settings"),
    "hosted_application.grant.added": ("Hosted Application Grant Added", "Settings"),
    "hosted_application.grant.removed": ("Hosted Application Grant Removed", "Settings"),
    "hosted_application.download.allowed": ("Hosted Application Download Allowed", "Settings"),
    "hosted_application.download.stopped": ("Hosted Application Download Stopped", "Settings"),
    "hosted_application.share_link.created": ("Hosted Application Share Link Created", "Settings"),
    "hosted_application.share_link.revoked": ("Hosted Application Share Link Revoked", "Settings"),
    # --- IntegrationEvent -> Settings ---
    "internal_integrations.released": ("Integration Released", "Settings"),
    "internal_integrations.denied": ("Integration Release Denied", "Settings"),
    "internal_integrations.not_found": ("Integration Release Not Found", "Settings"),
    "internal_integrations.failed": ("Integration Release Failed", "Settings"),
    # --- CustomerConfigEvent -> Settings ---
    "customer_config.setting.updated": ("Customer Config Setting Updated", "Settings"),
    "customer_config.setting.reset": ("Customer Config Setting Reset", "Settings"),
    # --- UserManagementEvent (USER_PROJECT_*) -> Members ---
    "user.project.assigned": ("User Project Assigned", "Members"),
    "user.project.removed": ("User Project Removed", "Members"),
    "user.project.role_updated": ("User Project Role Updated", "Members"),
    "user.model_override.set": ("User Model Override Set", "Members"),
    "user.model_override.removed": ("User Model Override Removed", "Members"),
    # --- UserManagementEvent (account lifecycle) -> Account ---
    "user.created": ("User Created", "Account"),
    "user.updated": ("User Updated", "Account"),
    "user.deactivated": ("User Deactivated", "Account"),
    "user.reactivated": ("User Reactivated", "Account"),
    "user.remapped": ("User Remapped", "Account"),
    "user.login": ("User Login", "Account"),
    "user.logout": ("User Logout", "Account"),
    # --- BudgetManagementEvent -> Budget ---
    "budget.created": ("Budget Created", "Budget"),
    "budget.updated": ("Budget Updated", "Budget"),
    "budget.deleted": ("Budget Deleted", "Budget"),
    "budget.user_assignment.created": ("User Budget Assigned", "Budget"),
    "budget.user_assignment.deleted": ("User Budget Removed", "Budget"),
    "budget.project_assignment.created": ("Project Budget Assigned", "Budget"),
    "budget.project_assignment.deleted": ("Project Budget Removed", "Budget"),
    "budget.project_budget.created": ("Project Budget Created", "Budget"),
    "budget.project_budget.updated": ("Project Budget Updated", "Budget"),
    "budget.project_budget.deleted": ("Project Budget Deleted", "Budget"),
    "budget.project_budget_group.created": ("Project Budget Group Created", "Budget"),
    "budget.project_budget_group.updated": ("Project Budget Group Updated", "Budget"),
    "budget.project_budget_group.deleted": ("Project Budget Group Deleted", "Budget"),
    "budget.member_allocation.overridden": ("Member Allocation Overridden", "Budget"),
    "budget.member_allocation.override_cleared": (
        "Member Allocation Override Cleared",
        "Budget",
    ),
    "budget.project_budget.rebalanced": ("Project Budget Rebalanced", "Budget"),
    "budget.project_budget.reset": ("Project Budget Reset", "Budget"),
    "budget.project_budget_group.rebalanced": ("Project Budget Group Rebalanced", "Budget"),
    "budget.project_budget_group.reset": ("Project Budget Group Reset", "Budget"),
    "budget.project_budget.stopped": ("Project Budget Stopped", "Budget"),
    "budget.project_budget.restored": ("Project Budget Restored", "Budget"),
}

CATEGORY_EVENT_TYPES: dict[str, set[str]] = {}
for _event_type, (_label, _category) in EVENT_TAXONOMY.items():
    CATEGORY_EVENT_TYPES.setdefault(_category, set()).add(_event_type)


def get_label(event_type: str) -> str:
    """Return the human-readable label, or the raw event_type if it is not in EVENT_TAXONOMY."""
    return EVENT_TAXONOMY.get(event_type, (event_type, FALLBACK_CATEGORY))[0]


def get_category(event_type: str) -> str:
    """Return the UI category, or FALLBACK_CATEGORY if event_type is not in EVENT_TAXONOMY."""
    return EVENT_TAXONOMY.get(event_type, (event_type, FALLBACK_CATEGORY))[1]
