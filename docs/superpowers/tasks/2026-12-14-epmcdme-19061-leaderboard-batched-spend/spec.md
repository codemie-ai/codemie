# EPMCDME-19061: leaderboard snapshot finishes in minutes

## Why

The nightly job reads CLI spend once per person, and every read recomputes the same platform-wide data. With 16,000 people it never finishes, and a restart leaves nothing saved. Goal: a run takes minutes, a snapshot is saved every night, and the figures stay the same.

## Approaches

1. **Chosen: narrow the existing batched read by traffic class.** `consumed_for_holders` already reads everyone's totals with the person rule the CLI figure uses.
2. Use `aggregate_by_spend_group_per_filter`. Rejected: below the coverage floor it ignores aliases, and it carries no residue label (analysis §2).
3. Keep the loop and cache the shared values. Rejected: still about 16,000 spend queries.

## Design

### Batched CLI read

`consumed_for_holders` gains an optional traffic class on the port, the facade and all five ledgers. Without it, every existing caller behaves as before.

- It is valid for `PersonTotalHolder` only. The facade refuses other holders before asking any ledger. It also refuses the assistant class, whose selector needs the request ids, and a class combined with `access` or `report_filter`.
- **SQL:** the same grouped statement, with `traffic_class_predicate` added to its `WHERE`. A single person takes a different statement today (`spend_logs_repository.py:1053-1077`); the predicate applies there too. The unclassified residue is read once and attached to every person's result.
- **Elasticsearch:** the same pages of 100 people, with `_cli_class_filters` added to the outer query. A class this store cannot express gives no figure.
- **Cutover:** both halves get the class; results merge per person as they do now.
- **Facade:** resolves the assistant request ids once per call, for the residue only. Ledgers receive them as an argument.

The collector makes one call for totals and one for CLI. `aggregate_composed_by_traffic_class` then has no caller. It is removed from the port, facade, ledgers and test doubles, with the repository method and helpers only it uses. The Elasticsearch CLI class tests that reach `_cli_class_filters` only through it (`test_legacy_ledger.py`, from line 548) move to the new path; they are not deleted.

### Failures

- **Rolling snapshots:** a failed CLI read (money, residue, or either cutover half) leaves every CLI figure in that run absent, never zero. Totals survive, and the snapshot completes. The same holds the other way round.
- **Final snapshots (monthly, quarterly):** a failed totals or CLI read ends the run as `failed`, so the next nightly run retries it. A completed archive is never recomputed (`leaderboard_service.py:177-190`).
- **Telling a failure from no figure:** for final snapshots the collector asks the facade to re-raise a ledger error after logging and counting it. A period no ledger has a figure for raises nothing, so that run completes with absent figures.
- A failed id lookup still gives figures, with a larger missing amount, as today.
- A failed Postgres activity read or identity lookup fails any run. Today both errors are swallowed, but the aborted transaction makes the final insert fail (`collector.py:178-183`, `collector.py:1097-1101`, `leaderboard_service.py:269`). With separate transactions, swallowing them would publish a board without Postgres activity or without money.
- Each missing archive is tried on its own. A failed one is logged, the rolling snapshot already saved stays, and a failed monthly archive does not stop the quarterly one.

### Run lifecycle

1. **Start**, one short transaction: fail abandoned rows, find the comparison snapshot, insert the `running` row, commit.
2. **Collect and score.** The run holds no session. Each Postgres statement or lookup ends its own transaction before the next begins; ledger reads keep their own short sessions.
3. **Finish**, one short transaction: insert entries and set `completed`.
4. **On any error or cancellation:** set `failed` in a new session, protected from the cancellation, then re-raise.

`completed` and `failed` are only written to a row that is still `running`. If finishing finds another status, the entries roll back and the run reports an error. The scheduler and the manual trigger stop holding a session for the whole run.

The scheduler takes its advisory lock through `LeaderLockContext` with an AUTOCOMMIT engine, using the existing `engine` argument (`leader_lock.py:72`). It holds the lock for the whole nightly job, with no open transaction. As now, the lock calls stay off the event loop.

### Abandoned rows

A `running` row of any type that started more than **2 hours** ago is abandoned. It is marked `failed` with an explanatory message when any computation starts, and before the manual trigger checks for a live run. The limit is a constant in the leaderboard config module.

A manual run started while a nightly run of the same view is live is refused with the existing message. A nightly run never waits for a manual one, as today.

### Cleanup

Deleting old rolling snapshots does fail. The foreign key has no delete action (`c7e9b4a1d2f3:53-58`, confirmed in the local database by the analysis), and the oldest kept snapshot references the newest deleted one. References to the rows being deleted are cleared first, in the same transaction.

Only `completed` snapshots count towards the kept 30. Older `failed` rows go with the deleted ones. `running` rows are never deleted.

## Acceptance criteria

- **AC1** On the seeded local data (2,000 people, about 1M spend rows) the whole computation finishes in under 60 seconds for a period wholly above the coverage floor. The crossing period from Proof is also timed: its total, and its time per Elasticsearch page of 100 people, are recorded.
- **AC2** For two or more people, the SQL ledger runs one totals, one CLI and one residue statement, whatever the number of people. Elasticsearch spend searches grow only by one per 100 people per figure. Assistant ids are resolved at most once per computation.
- **AC3** Every person's CLI figure, its unavailable and partial flags and missing amount equal the old read's, as do scores, ranks and tiers. This includes a run with exactly one person. See Proof.
- **AC4** Other callers of `consumed_for_holders` get unchanged results, and `aggregate_composed_by_traffic_class` no longer exists in `src` or `tests`.
- **AC5** While Elasticsearch or spend reads run, the `running` row is visible to other connections, and no session of the computation is in a transaction beyond the statement or read it serves. The nightly lock connection is `idle`, not `idle in transaction`, and still holds the lock.
- **AC6** Entries and `completed` become visible together. After an exception, a database error or a cancellation, the row is `failed` and has no entries.
- **AC7** For a rolling snapshot with the CLI read failing, the snapshot completes with totals present and CLI figures absent. With the totals read failing, the reverse. For a final snapshot, either failure ends in `failed`, and the next nightly run tries it again; a period no ledger has a figure for still completes.
- **AC8** A failed Postgres activity read or identity lookup ends in `failed`, not in a published board.
- **AC9** An abandoned row blocks neither a nightly nor a manual run, and becomes `failed` when the next one starts. A younger `running` row still blocks a manual run of the same view.
- **AC10** With 31 or more linked rolling snapshots, cleanup keeps the 30 newest completed ones, and the archives are still computed. `failed` and `running` rows take no kept place.
- **AC11** When the monthly archive fails, the rolling snapshot of that night stays `completed` and the quarterly archive is still tried.

## Proof of equal results

- **One-time comparison, before the old read is removed.** Run the old and the new CLI read for every seeded person over the same fixed periods on the local PostgreSQL and Elasticsearch. Score both against the same collected activity, because equal scores are ranked by input order. Expect zero differences.
- **Periods:** one wholly above the floor and one crossing it, with the local floor moved inside the seeded window if needed.
- **Cases:** explicit users; alias-only rows; a row matching by id and alias; an alias shared by two people; project-scoped CLI rows; origin-less rows with and without the CLI category; people with no spend; a non-zero residue; a batch of one person with CLI and other spend. The seed does not cover all of these, so missing ones are added.
- **Precision:** SQL money must match exactly. Elasticsearch sums doubles, so periods with a legacy part may differ by up to 0.000001.
- **Permanent test:** opt-in, real PostgreSQL, same cases, projection on and off. It compares the batched SQL read with `aggregate_composed` for the same person and class, which uses the same predicates and residue and stays in the code.
- Commit order, transaction state (the lock connection included), cancellation and cleanup are also tested on real PostgreSQL; the current tests mock them.

## Non-goals

- Helm charts and which pods run the job.
- The 10,000-user cap of the Elasticsearch activity aggregation.
- The conversation analysis job.
- UI changes.
- New configuration switches, schema migrations or background jobs.
- Changes to the shared advisory lock helper (`leader_lock.py`).
- Excluding nightly and manual runs from each other beyond the existing manual check.

## Decisions

- Extending `consumed_for_holders` with a traffic class over a new port method: how is the batched read exposed?
- Refusing the assistant class and a class with `access` or `report_filter` over defining them now: no caller needs them, and an undefined answer would look exact.
- Removing `aggregate_composed_by_traffic_class` over keeping it unused: what happens to the old read?
- Reading the residue and ids once over skipping them: they set the stored partial flag and missing amount.
- Losing all CLI figures when one part of the CLI read fails over keeping partial results: smaller SQL batches repeat the scan, and one cutover half alone would score an understated figure.
- Treating a failed residue as a failed CLI read over storing the figure without it: the figure would look exact.
- Failing a final snapshot on a failed spend read over completing it: a completed archive is never corrected.
- Recognising a failed read by its error over by absent figures: a period without coverage has absent figures too.
- Failing the run on a Postgres activity error over completing without that data: it keeps today's outcome.
- Failing the run on an identity lookup error over completing without money: it keeps today's outcome.
- One age limit for all abandoned rows over the advisory lock: manual runs take no lock, so the lock cannot cover them.
- 2 hours as the limit over a shorter one: it is far above a run of minutes, and a killed nightly run is cleared by morning.
- Final `completed` and `failed` states over letting a late run overwrite them: the scheduler-run repository follows the same rule.
- Short sessions per step over one session with commits between steps: it follows the repo convention (`member_spend_service.py:181-192`).
- Taking the nightly lock on an AUTOCOMMIT connection over leaving it idle in a transaction: no transaction stays open, and the helper and its other users do not change (precedent: `workflow_mcp_resync.py:183-186`).
- Clearing references before the delete over changing the foreign key: it needs no migration.

## Risks

- Production timing is unverified here. The residue averaged 140 s there and still runs once per computation.
- If cleanup has been failing on production, the first successful one deletes the whole backlog in one transaction, after the new snapshot is saved.
- After a killed run, manual runs of that view are refused for up to 2 hours.
- A run longer than 2 hours can be marked `failed` by another start and lose its result.
- The nightly job retries a failed archive only while its period is the latest closed one. After that it needs a manual run.
