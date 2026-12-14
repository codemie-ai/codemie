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

"""Leaderboard orchestration service.

Runs the collect -> score -> persist pipeline and stores results in PostgreSQL.
Supports rolling live snapshots plus archived monthly and quarterly seasons.
"""

from __future__ import annotations

import asyncio
from calendar import monthrange
from collections.abc import Callable, Coroutine
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from typing import Any
from uuid import uuid4

from sqlalchemy.ext.asyncio import AsyncSession

from codemie.configs import config, logger
from codemie.repository.leaderboard_repository import leaderboard_repository
from codemie.repository.metrics_elastic_repository import MetricsElasticRepository
from codemie.rest_api.models.leaderboard import LeaderboardEntry, LeaderboardSnapshot
from codemie.service.leaderboard.collector import LeaderboardCollector
from codemie.service.leaderboard.config import (
    RUN_TYPE_BACKFILL,
    RUN_TYPE_MANUAL,
    RUN_TYPE_SCHEDULED,
    SNAPSHOT_TYPE_MONTHLY,
    SNAPSHOT_TYPE_QUARTERLY,
    SNAPSHOT_TYPE_ROLLING,
    VIEW_CURRENT,
    VIEW_MONTHLY,
    VIEW_QUARTERLY,
    leaderboard_settings,
)
from codemie.service.leaderboard.errors import describe_error, loggable_traceback
from codemie.service.leaderboard.scorer import LeaderboardScorer, ScoredEntry

_shielded_steps: set[asyncio.Task] = set()


@dataclass(frozen=True)
class SnapshotSpec:
    """Computation contract for a leaderboard snapshot."""

    period_start: datetime
    period_end: datetime
    period_days: int
    snapshot_type: str
    season_key: str | None
    period_label: str
    is_final: bool
    source_run_type: str


def _utcnow_naive() -> datetime:
    """Return current UTC time as a timezone-naive datetime for PG TIMESTAMP columns."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _start_of_day(day: date) -> datetime:
    return datetime.combine(day, time.min)


def _end_of_day(day: date) -> datetime:
    return datetime.combine(day, time.max)


def _days_inclusive(period_start: datetime, period_end: datetime) -> int:
    return (period_end.date() - period_start.date()).days + 1


async def _run_shielded(step: Coroutine[Any, Any, None]) -> None:
    """Await a step that finishes even when its caller is cancelled, however many times."""
    task = asyncio.create_task(step)
    _shielded_steps.add(task)
    task.add_done_callback(_shielded_steps.discard)
    await asyncio.shield(task)


class LeaderboardService:
    """Orchestrates leaderboard computation: collect -> score -> persist.

    Each database step runs in a short session of its own; none is open while metrics are collected and scored.
    """

    def __init__(
        self,
        session_factory: Callable[[], AbstractAsyncContextManager[AsyncSession]],
        es_repository: MetricsElasticRepository | None = None,
    ) -> None:
        self._session_factory = session_factory
        self._es_repository = es_repository or MetricsElasticRepository()
        self._repository = leaderboard_repository

    async def compute_and_store(self, period_days: int = 30) -> str:
        """Backward-compatible rolling computation entrypoint."""
        return await self.compute_rolling_snapshot(period_days=period_days, source_run_type=RUN_TYPE_MANUAL)

    async def compute_rolling_snapshot(
        self,
        *,
        period_days: int = 30,
        source_run_type: str = RUN_TYPE_SCHEDULED,
    ) -> str:
        period_end = _utcnow_naive()
        period_start = period_end - timedelta(days=max(period_days - 1, 0))
        spec = SnapshotSpec(
            period_start=period_start,
            period_end=period_end,
            period_days=period_days,
            snapshot_type=SNAPSHOT_TYPE_ROLLING,
            season_key=None,
            period_label=f"Current {period_days} days",
            is_final=False,
            source_run_type=source_run_type,
        )
        snapshot_id = await self._compute_snapshot(spec)
        await self._cleanup_rolling_snapshots(current_snapshot_id=snapshot_id)
        return snapshot_id

    async def compute_monthly_archive(
        self,
        *,
        season_key: str | None = None,
        source_run_type: str = RUN_TYPE_SCHEDULED,
    ) -> str:
        spec = self._build_monthly_spec(season_key, source_run_type)
        return await self._compute_final_snapshot(spec)

    async def compute_quarterly_archive(
        self,
        *,
        season_key: str | None = None,
        source_run_type: str = RUN_TYPE_SCHEDULED,
    ) -> str:
        spec = self._build_quarterly_spec(season_key, source_run_type)
        return await self._compute_final_snapshot(spec)

    async def compute_for_view(
        self,
        *,
        view: str = VIEW_CURRENT,
        period_days: int = 30,
        season_key: str | None = None,
        source_run_type: str = RUN_TYPE_MANUAL,
    ) -> str:
        if view == VIEW_CURRENT:
            return await self.compute_rolling_snapshot(period_days=period_days, source_run_type=source_run_type)
        if view == VIEW_MONTHLY:
            run_type = RUN_TYPE_BACKFILL if season_key else source_run_type
            return await self.compute_monthly_archive(season_key=season_key, source_run_type=run_type)
        if view == VIEW_QUARTERLY:
            run_type = RUN_TYPE_BACKFILL if season_key else source_run_type
            return await self.compute_quarterly_archive(season_key=season_key, source_run_type=run_type)
        raise ValueError(f"Unsupported leaderboard view={view}")

    async def compute_missing_archives(self) -> list[str]:
        """Create missing seasonal archives for the latest closed month and quarter, each on its own."""
        created_snapshot_ids: list[str] = []
        for spec in (
            self._build_monthly_spec(None, RUN_TYPE_SCHEDULED),
            self._build_quarterly_spec(None, RUN_TYPE_SCHEDULED),
        ):
            try:
                if not await self._season_snapshot_exists(spec):
                    created_snapshot_ids.append(await self._compute_final_snapshot(spec))
            except Exception as exc:
                logger.error(
                    f"Leaderboard archive failed for type={spec.snapshot_type} season_key={spec.season_key}: "
                    f"{describe_error(exc)}",
                    exc_info=loggable_traceback(exc),
                )
        return created_snapshot_ids

    async def _season_snapshot_exists(self, spec: SnapshotSpec) -> bool:
        async with self._session_factory() as session:
            return await self._repository.season_snapshot_exists(session, spec.snapshot_type, spec.season_key or "")

    async def _compute_final_snapshot(self, spec: SnapshotSpec) -> str:
        async with self._session_factory() as session:
            existing = await self._repository.get_snapshot_by_type_and_key(
                session,
                spec.snapshot_type,
                spec.season_key or "",
                status="completed",
                final_only=True,
            )
        if existing:
            logger.info(
                f"Leaderboard archive already exists for type={spec.snapshot_type} season_key={spec.season_key}: "
                f"snapshot_id={existing.id}"
            )
            return existing.id
        return await self._compute_snapshot(spec)

    async def _compute_snapshot(self, spec: SnapshotSpec) -> str:
        start = asyncio.create_task(self._start_snapshot(spec))
        try:
            snapshot_id = await asyncio.shield(start)
            scored_entries = await self._collect_and_score(spec, snapshot_id)
            await self._finish_snapshot(spec, snapshot_id, scored_entries)
        except BaseException as exc:
            await _run_shielded(self._fail_started_snapshot(start, exc))
            raise
        return snapshot_id

    async def _start_snapshot(self, spec: SnapshotSpec) -> str:
        async with self._session_factory() as session:
            abandoned = await self._repository.fail_abandoned_snapshots(session)
            comparison_snapshot = await self._find_comparison_snapshot(session, spec)
            snapshot = await self._repository.create_snapshot(
                session,
                spec.period_start,
                spec.period_end,
                spec.period_days,
                snapshot_type=spec.snapshot_type,
                season_key=spec.season_key,
                period_label=spec.period_label,
                is_final=spec.is_final,
                source_run_type=spec.source_run_type,
                comparison_snapshot_id=comparison_snapshot.id if comparison_snapshot else None,
                metadata={"view_label": spec.period_label},
            )
            snapshot_id = snapshot.id
            await session.commit()

        if abandoned:
            logger.warning(f"Leaderboard marked {abandoned} abandoned snapshots as failed")
        logger.info(
            f"Leaderboard computation started: snapshot_id={snapshot_id}, snapshot_type={spec.snapshot_type}, "
            f"season_key={spec.season_key}, period_start={spec.period_start.isoformat()}, "
            f"period_end={spec.period_end.isoformat()}"
        )
        return snapshot_id

    async def _find_comparison_snapshot(self, session: AsyncSession, spec: SnapshotSpec) -> LeaderboardSnapshot | None:
        if spec.is_final:
            return await self._repository.get_prior_snapshot_by_type(
                session,
                spec.snapshot_type,
                before_period_start=spec.period_start,
                is_final=True,
            )
        # For rolling snapshots, windows overlap so period_end < period_start
        # would skip the immediately previous snapshot. Instead, fetch the
        # latest completed rolling snapshot.
        return await self._repository.get_latest_snapshot_by_type(session, spec.snapshot_type, status="completed")

    async def _collect_and_score(self, spec: SnapshotSpec, snapshot_id: str) -> list[ScoredEntry]:
        collector = LeaderboardCollector(self._session_factory, self._es_repository)
        raw_metrics = await collector.collect(spec.period_start, spec.period_end, spend_required=spec.is_final)
        logger.info(f"Leaderboard collected {len(raw_metrics)} user metrics for snapshot_id={snapshot_id}")

        scored_entries = LeaderboardScorer(leaderboard_settings).score_all(raw_metrics)
        logger.info(f"Leaderboard scored {len(scored_entries)} users for snapshot_id={snapshot_id}")
        return scored_entries

    async def _finish_snapshot(self, spec: SnapshotSpec, snapshot_id: str, scored_entries: list[ScoredEntry]) -> None:
        """Publish the entries together with `completed`; raises when the row was settled by someone else."""
        entries = self._build_entries(snapshot_id, scored_entries)
        async with self._session_factory() as session:
            completed = await self._repository.update_snapshot_status(
                session,
                snapshot_id,
                "completed",
                total_users=len(entries),
            )
            if not completed:
                raise RuntimeError(f"Leaderboard snapshot {snapshot_id} is no longer running, its result is discarded")
            await self._repository.bulk_insert_entries(session, entries)
            await session.commit()

        logger.info(
            f"Leaderboard computation completed: snapshot_id={snapshot_id}, snapshot_type={spec.snapshot_type}, "
            f"season_key={spec.season_key}, users={len(entries)}"
        )

    async def _fail_started_snapshot(self, start: asyncio.Task[str], cause: BaseException) -> None:
        """Fail the row that `start` inserted; a cancelled run gets here while that insert may still be committing."""
        await asyncio.wait({start})
        if start.cancelled():
            return
        if start_error := start.exception():
            if start_error is not cause:
                logger.error(
                    f"Leaderboard computation failed to start: {describe_error(start_error)}",
                    exc_info=loggable_traceback(start_error),
                )
            return
        await self._fail_snapshot(start.result(), cause)

    async def _fail_snapshot(self, snapshot_id: str, cause: BaseException) -> None:
        """Mark a running snapshot failed; an error here is only logged, so that `cause` stays the one raised."""
        error = describe_error(cause)
        logger.error(
            f"Leaderboard computation failed for snapshot_id={snapshot_id}: {error}", exc_info=loggable_traceback(cause)
        )
        try:
            async with self._session_factory() as session:
                failed = await self._repository.update_snapshot_status(session, snapshot_id, "failed", error=error)
                await session.commit()
            if not failed:
                logger.warning(f"Leaderboard snapshot_id={snapshot_id} was already settled and keeps its status")
        except Exception as commit_err:
            logger.error(
                f"Failed to mark snapshot as failed: {describe_error(commit_err)}",
                exc_info=loggable_traceback(commit_err),
            )

    @staticmethod
    def _build_entries(snapshot_id: str, scored_entries: list[ScoredEntry]) -> list[LeaderboardEntry]:
        now = _utcnow_naive()
        return [
            LeaderboardEntry(
                id=str(uuid4()),
                snapshot_id=snapshot_id,
                user_id=e.user_id,
                user_name=e.user_name,
                user_email=e.user_email,
                rank=e.rank,
                total_score=e.total_score,
                tier_name=e.tier_name,
                tier_level=e.tier_level,
                usage_intent=e.usage_intent,
                dimensions=[
                    {
                        "id": d.id,
                        "label": d.label,
                        "weight": d.weight,
                        "score": round(d.score, 4),
                        "components": d.components,
                    }
                    for d in e.dimensions
                ],
                summary_metrics=e.summary_metrics,
                projects=e.projects,
                date=now,
                update_date=now,
            )
            for e in scored_entries
        ]

    async def _cleanup_rolling_snapshots(self, current_snapshot_id: str) -> None:
        """Delete old rolling snapshots; a failure is only logged, since the current snapshot is already saved."""
        try:
            async with self._session_factory() as session:
                deleted = await self._repository.delete_old_snapshots(
                    session,
                    snapshot_type=SNAPSHOT_TYPE_ROLLING,
                    keep_count=config.LEADERBOARD_KEEP_ROLLING_SNAPSHOTS,
                    current_snapshot_id=current_snapshot_id,
                    final_only=False,
                )
                await session.commit()
        except Exception as exc:
            logger.error(f"Leaderboard cleanup failed: {describe_error(exc)}", exc_info=loggable_traceback(exc))
            return
        if deleted:
            logger.info(f"Leaderboard cleanup: deleted {deleted} old rolling snapshots")

    def _build_monthly_spec(self, season_key: str | None, source_run_type: str) -> SnapshotSpec:
        if season_key:
            year, month = self._parse_monthly_key(season_key)
        else:
            year, month = self._latest_closed_month(_utcnow_naive().date())
            season_key = f"{year:04d}-{month:02d}"

        last_day = monthrange(year, month)[1]
        period_start = _start_of_day(date(year, month, 1))
        period_end = _end_of_day(date(year, month, last_day))
        return SnapshotSpec(
            period_start=period_start,
            period_end=period_end,
            period_days=_days_inclusive(period_start, period_end),
            snapshot_type=SNAPSHOT_TYPE_MONTHLY,
            season_key=season_key,
            period_label=f"{period_start.strftime('%B %Y')}",
            is_final=True,
            source_run_type=source_run_type,
        )

    def _build_quarterly_spec(self, season_key: str | None, source_run_type: str) -> SnapshotSpec:
        if season_key:
            year, quarter = self._parse_quarterly_key(season_key)
        else:
            year, quarter = self._latest_closed_quarter(_utcnow_naive().date())
            season_key = f"{year:04d}-Q{quarter}"

        start_month = (quarter - 1) * 3 + 1
        end_month = start_month + 2
        last_day = monthrange(year, end_month)[1]
        period_start = _start_of_day(date(year, start_month, 1))
        period_end = _end_of_day(date(year, end_month, last_day))
        return SnapshotSpec(
            period_start=period_start,
            period_end=period_end,
            period_days=_days_inclusive(period_start, period_end),
            snapshot_type=SNAPSHOT_TYPE_QUARTERLY,
            season_key=season_key,
            period_label=f"Q{quarter} {year}",
            is_final=True,
            source_run_type=source_run_type,
        )

    @staticmethod
    def _latest_closed_month(today: date) -> tuple[int, int]:
        if today.month == 1:
            return today.year - 1, 12
        return today.year, today.month - 1

    @staticmethod
    def _latest_closed_quarter(today: date) -> tuple[int, int]:
        current_quarter = ((today.month - 1) // 3) + 1
        previous_quarter = current_quarter - 1
        year = today.year
        if previous_quarter == 0:
            previous_quarter = 4
            year -= 1
        return year, previous_quarter

    @staticmethod
    def _parse_monthly_key(season_key: str) -> tuple[int, int]:
        try:
            year_text, month_text = season_key.split("-", maxsplit=1)
            year = int(year_text)
            month = int(month_text)
        except ValueError as exc:
            raise ValueError(f"Invalid monthly season_key={season_key}. Expected YYYY-MM") from exc

        if month < 1 or month > 12:
            raise ValueError(f"Invalid monthly season_key={season_key}. Month must be 01-12")
        return year, month

    @staticmethod
    def _parse_quarterly_key(season_key: str) -> tuple[int, int]:
        try:
            year_text, quarter_text = season_key.split("-", maxsplit=1)
            year = int(year_text)
            if not quarter_text.startswith("Q"):
                raise ValueError
            quarter = int(quarter_text[1:])
        except ValueError as exc:
            raise ValueError(f"Invalid quarterly season_key={season_key}. Expected YYYY-QN") from exc

        if quarter < 1 or quarter > 4:
            raise ValueError(f"Invalid quarterly season_key={season_key}. Quarter must be Q1-Q4")
        return year, quarter
