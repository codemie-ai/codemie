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

"""insert() against a real database: the caller's failures reach the caller, event-row failures do not."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest
from sqlalchemy import ForeignKey, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column
from sqlmodel import Session

from codemie.configs import config as real_config
from codemie.rest_api.models.user_management import UserDB
from codemie.service.activity.activity_models import (
    ActivityDomain,
    ActivityEvent,
    ActivityEventCreate,
    AssistantEvent,
    IntegrationEvent,
    UserManagementEvent,
)
from codemie.service.activity.activity_repository import SQLActivityEventRepository
from tests.codemie.sqlite_harness import constrained_sqlite_engine


class _ProbeBase(DeclarativeBase):
    pass


class _Parent(_ProbeBase):
    __tablename__ = "parent"

    id: Mapped[int] = mapped_column(primary_key=True)


class _Child(_ProbeBase):
    __tablename__ = "child"

    id: Mapped[int] = mapped_column(primary_key=True)
    parent_id: Mapped[int] = mapped_column(ForeignKey("parent.id"))


@pytest.fixture
def session():
    # No activity_events table: the event row itself always fails to insert.
    engine = constrained_sqlite_engine()
    _ProbeBase.metadata.create_all(engine)
    with (
        Session(engine) as db_session,
        patch("codemie.service.activity.activity_repository.config") as mock_config,
    ):
        mock_config.ACTIVITY_EVENTS_ENABLED = True
        yield db_session
    engine.dispose()


def _event() -> ActivityEventCreate:
    return ActivityEventCreate(domain=ActivityDomain.USER_MANAGEMENT, event_type=UserManagementEvent.USER_CREATED)


def test_insert_propagates_callers_pending_failure(session):
    session.add(_Child(id=1, parent_id=404))

    with pytest.raises(IntegrityError):
        SQLActivityEventRepository().insert(_event(), session)

    session.rollback()
    assert session.execute(text("SELECT 1")).scalar_one() == 1
    assert session.scalars(select(_Child)).all() == []


def test_insert_swallows_event_row_failure_and_caller_commits(session):
    session.add(_Parent(id=1))

    assert SQLActivityEventRepository().insert(_event(), session) is None

    session.commit()
    assert session.scalars(select(_Parent.id)).all() == [1]


@pytest.fixture
def events_session():
    # Real activity_events table, so retention deletes run against actual rows.
    engine = constrained_sqlite_engine()
    ActivityEvent.metadata.create_all(engine, tables=[UserDB.__table__, ActivityEvent.__table__])
    with Session(engine) as db_session:
        yield db_session
    engine.dispose()


def _row(event_id: str, domain: str, event_type: str, days_ago: int) -> ActivityEvent:
    return ActivityEvent(
        id=event_id,
        domain=domain,
        event_type=event_type,
        created_at=datetime.now(timezone.utc) - timedelta(days=days_ago),
    )


def test_delete_older_than_applies_event_type_override_before_domain_remainder(events_session):
    # user_management domain cutoff (30d) alone would keep the login row (20d old); the
    # user.login override cutoff (5d) is what makes it eligible, independent of the domain cutoff.
    events_session.add_all(
        [
            _row("old-created", ActivityDomain.USER_MANAGEMENT, UserManagementEvent.USER_CREATED, days_ago=40),
            _row("recent-login", ActivityDomain.USER_MANAGEMENT, UserManagementEvent.USER_LOGIN, days_ago=20),
            _row("old-budget", ActivityDomain.BUDGET_MANAGEMENT, "budget.created", days_ago=15),
        ]
    )
    events_session.commit()

    with (
        patch.object(
            real_config,
            "ACTIVITY_EVENTS_RETENTION_DAYS_BY_DOMAIN",
            {ActivityDomain.USER_MANAGEMENT: 30, ActivityDomain.BUDGET_MANAGEMENT: 10},
        ),
        patch.object(
            real_config,
            "ACTIVITY_EVENTS_RETENTION_DAYS_BY_EVENT_TYPE",
            {UserManagementEvent.USER_LOGIN: 5, UserManagementEvent.USER_LOGOUT: 5},
        ),
        patch.object(real_config, "ACTIVITY_EVENTS_RETENTION_DAYS", 30),
    ):
        now = datetime.now(timezone.utc)
        area_counts, override_counts = SQLActivityEventRepository().delete_older_than(now, events_session)
        events_session.commit()

        assert override_counts["user.login"] == 1  # the override-eligible row, not double-counted below
        assert area_counts["user_management"] == 2  # the login override row plus the non-override "old-created" row
        assert area_counts["budget_management"] == 1
        remaining_ids = set(events_session.scalars(select(ActivityEvent.id)).all())
        assert remaining_ids == set()

        # A second call finds nothing left to delete anywhere.
        area_again, override_again = SQLActivityEventRepository().delete_older_than(now, events_session)
        assert override_again["user.login"] == 0
        assert area_again["user_management"] == 0
        assert area_again["budget_management"] == 0


def test_delete_older_than_applies_event_type_override_for_hosted_application(events_session):
    """CR-003: hosted_application has no dedicated *Event class, so its override must still be
    excluded from the domain's own remainder delete, exactly like a mapped domain's override."""
    events_session.add_all(
        [
            # Long-retention override (365d): must survive the domain's own 30d default cutoff.
            _row(
                "kept-share-link",
                ActivityDomain.HOSTED_APPLICATION,
                "hosted_application.share_link.created",
                days_ago=100,
            ),
            # No override for this event_type: purged by the domain's own 30d default cutoff.
            _row("purged-grant", ActivityDomain.HOSTED_APPLICATION, "hosted_application.grant.added", days_ago=100),
        ]
    )
    events_session.commit()

    with (
        patch.object(real_config, "ACTIVITY_EVENTS_RETENTION_DAYS_BY_DOMAIN", {}),
        patch.object(
            real_config,
            "ACTIVITY_EVENTS_RETENTION_DAYS_BY_EVENT_TYPE",
            {"hosted_application.share_link.created": 365},
        ),
        patch.object(real_config, "ACTIVITY_EVENTS_RETENTION_DAYS", 30),
    ):
        now = datetime.now(timezone.utc)
        area_counts, override_counts = SQLActivityEventRepository().delete_older_than(now, events_session)
        events_session.commit()

        assert override_counts["hosted_application.share_link.created"] == 0
        assert area_counts["hosted_application"] == 1  # only the unmapped grant.added row
        remaining_ids = set(events_session.scalars(select(ActivityEvent.id)).all())
        assert remaining_ids == {"kept-share-link"}


def test_delete_older_than_applies_event_type_override_for_integration(events_session):
    """Integration events have a dedicated IntegrationEvent class, so overrides for them must be
    excluded from the domain's own remainder delete, preventing compliance violations."""
    events_session.add_all(
        [
            # Keep-forever override (0 days = no purge): must survive the domain's default cutoff.
            _row(
                "kept-integration-release",
                ActivityDomain.INTERNAL_INTEGRATIONS,
                IntegrationEvent.RELEASED,
                days_ago=100,
            ),
            # No override for this event_type: purged by the domain's default cutoff (90d by default).
            _row(
                "purged-integration-denied",
                ActivityDomain.INTERNAL_INTEGRATIONS,
                IntegrationEvent.DENIED,
                days_ago=100,
            ),
        ]
    )
    events_session.commit()

    with (
        patch.object(real_config, "ACTIVITY_EVENTS_RETENTION_DAYS_BY_DOMAIN", {}),
        patch.object(
            real_config,
            "ACTIVITY_EVENTS_RETENTION_DAYS_BY_EVENT_TYPE",
            {IntegrationEvent.RELEASED: 0},  # 0 = keep forever
        ),
        patch.object(real_config, "ACTIVITY_EVENTS_RETENTION_DAYS", 90),
    ):
        now = datetime.now(timezone.utc)
        area_counts, override_counts = SQLActivityEventRepository().delete_older_than(now, events_session)
        events_session.commit()

        assert override_counts[IntegrationEvent.RELEASED] == 0  # 0 days override -> no deletion
        assert area_counts["internal_integrations"] == 1  # only the unmapped denied row
        remaining_ids = set(events_session.scalars(select(ActivityEvent.id)).all())
        assert remaining_ids == {"kept-integration-release"}


def test_delete_older_than_skips_event_type_override_with_no_owning_domain(events_session):
    """CR-005: an override whose event_type maps to no domain must not delete across domains."""
    events_session.add(_row("old-other-domain", ActivityDomain.BUDGET_MANAGEMENT, "made.up.event", days_ago=100))
    events_session.commit()

    with (
        patch.object(real_config, "ACTIVITY_EVENTS_RETENTION_DAYS_BY_DOMAIN", {}),
        patch.object(real_config, "ACTIVITY_EVENTS_RETENTION_DAYS_BY_EVENT_TYPE", {"made.up.event": 1}),
        patch.object(real_config, "ACTIVITY_EVENTS_RETENTION_DAYS", 3650),
    ):
        area_counts, override_counts = SQLActivityEventRepository().delete_older_than(
            datetime.now(timezone.utc), events_session
        )
        events_session.commit()

        assert override_counts["made.up.event"] == 0
        assert sum(area_counts.values()) == 0
        assert set(events_session.scalars(select(ActivityEvent.id)).all()) == {"old-other-domain"}


def test_delete_older_than_treats_negative_default_as_keep_forever(events_session):
    """A negative default must disable the default purge, not move the cutoff into the future.
    The default per-domain and per-event-type maps keep applying."""
    events_session.add_all(
        [
            _row("recent-assistant", ActivityDomain.ASSISTANT, AssistantEvent.GRANT_ADDED, days_ago=1),
            _row("old-assistant", ActivityDomain.ASSISTANT, AssistantEvent.GRANT_ADDED, days_ago=3000),
            _row("expired-login", ActivityDomain.USER_MANAGEMENT, UserManagementEvent.USER_LOGIN, days_ago=91),
            _row("kept-budget", ActivityDomain.BUDGET_MANAGEMENT, "budget.created", days_ago=2554),
        ]
    )
    events_session.commit()

    with patch.object(real_config, "ACTIVITY_EVENTS_RETENTION_DAYS", -1):
        SQLActivityEventRepository().delete_older_than(datetime.now(timezone.utc), events_session)
        events_session.commit()

    remaining_ids = set(events_session.scalars(select(ActivityEvent.id)).all())
    assert remaining_ids == {"recent-assistant", "old-assistant", "kept-budget"}


@pytest.mark.parametrize("default_days", [0, -1])
def test_delete_older_than_keeps_everything_with_empty_maps_and_non_positive_default(events_session, default_days):
    events_session.add_all(
        [
            _row("old-assistant", ActivityDomain.ASSISTANT, AssistantEvent.GRANT_ADDED, days_ago=3000),
            _row("old-login", ActivityDomain.USER_MANAGEMENT, UserManagementEvent.USER_LOGIN, days_ago=3000),
            _row("old-budget", ActivityDomain.BUDGET_MANAGEMENT, "budget.created", days_ago=3000),
        ]
    )
    events_session.commit()

    with (
        patch.object(real_config, "ACTIVITY_EVENTS_RETENTION_DAYS_BY_DOMAIN", {}),
        patch.object(real_config, "ACTIVITY_EVENTS_RETENTION_DAYS_BY_EVENT_TYPE", {}),
        patch.object(real_config, "ACTIVITY_EVENTS_RETENTION_DAYS", default_days),
    ):
        SQLActivityEventRepository().delete_older_than(datetime.now(timezone.utc), events_session)
        events_session.commit()

    remaining_ids = set(events_session.scalars(select(ActivityEvent.id)).all())
    assert remaining_ids == {"old-assistant", "old-login", "old-budget"}


def test_delete_older_than_reports_only_real_domains_and_overrides(events_session):
    """CR-006: vars() of a constants class also yields dunder strings (e.g. __module__), which must not
    become purge areas."""
    with (
        patch.object(real_config, "ACTIVITY_EVENTS_RETENTION_DAYS_BY_DOMAIN", {}),
        patch.object(real_config, "ACTIVITY_EVENTS_RETENTION_DAYS_BY_EVENT_TYPE", {}),
        patch.object(real_config, "ACTIVITY_EVENTS_RETENTION_DAYS", 90),
    ):
        area_counts, override_counts = SQLActivityEventRepository().delete_older_than(
            datetime.now(timezone.utc), events_session
        )

    real_domains = {v for k, v in vars(ActivityDomain).items() if not k.startswith("_")}
    assert set(area_counts) == real_domains
    assert override_counts == {}
