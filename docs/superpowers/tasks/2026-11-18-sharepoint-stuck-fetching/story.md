---
schema_version: 1
id: sharepoint-datasource-stuck-fetching
mode: breakdown
repository: null
children: [backend-fetch-recovery, ui-edit-while-fetching]
---
# SharePoint datasource recovers from a stuck Fetching state — Story

**Date**: 2026-11-17
**Status**: Approved
**Ticket**: EPMCDME-13219
**Updated**: 2026-11-24, acceptance criteria and scope matched to EPMCDME-17334 after code review

---

## Context

- A SharePoint datasource moves to Fetching when a fetch/indexing job starts and leaves it when the job reaches progress, completion or an error. The platform has no way to cancel or invalidate a running job, and no time limit on Fetching.
- The one recovery path for stuck jobs (the stale-job watchdog) deliberately skips datasources that are in Fetching.
- Editing a SharePoint datasource with the plain "Save" updates the stored configuration only and starts no fetch. A new fetch starts only through a full reindex ("Save & Reindex" or the list Reindex action), and the UI hides those actions while a SharePoint datasource is Fetching.
- Creating a SharePoint datasource validates the connection first and rejects bad details. Editing does not validate, so incorrect details can enter a datasource through edit.
- The error shown when SharePoint access fails is the generic "Cannot retrieve data from SharePoint", which does not say whether the cause is credentials, site address or permissions.
- Research did not reproduce the reported stuck state, so its exact cause is not established. Two repositories are affected: the backend (`codemie`) and the UI (`codemie-ui`).

---

## Complexity

**Size**: L (25/36) · **Recommended flow**: split into children (see children/)

New job-cancellation and run-identity behaviour in the shared datasource lifecycle (all datasource types), an open time-limit decision, and two change-owning repositories (backend and UI).


## Children (delivery order)

1. `backend-fetch-recovery` [codemie] — L (23/36) · sdlc-standard — AC1, 2, 3, 5, 6, 7, 8, 9 of this story
2. `ui-edit-while-fetching` [codemie-ui] — M (16/36) · sdlc-standard — AC2, 4, 7, 9 of this story; depends on `backend-fetch-recovery`

---

## Story

**As a** user who manages SharePoint datasources, **I want** to correct the integration details of a datasource that is stuck in Fetching and have a fresh fetch start with them, **so that** I can recover the datasource without deleting and recreating it.

---

## Background

A user who gives a SharePoint datasource wrong integration details sees it sit in Fetching with no end. Editing in the right details does not help: the datasource stays in Fetching, no SharePoint documents arrive, and the only way out is to delete the datasource and create it again. This wastes the user's setup and hides the real problem, because no failure message appears.

---

## Acceptance Criteria

- [ ] AC1: Given a SharePoint datasource in Fetching whose current job uses incorrect integration details, when the user saves corrected integration details, then the previous fetch is invalidated: it stops at its next check, and the status, progress and error it reports later are rejected. Before each document write or delete it checks that it still owns the datasource, and stops if it doesn't. A document write or delete that has already passed that check can still land and is out of scope (NG5).
- [ ] AC2: Given the user has saved corrected SharePoint integration details on a datasource in Fetching, when the save completes, then a new fetch starts using the saved details, without the user choosing a separate reindex action. This applies when the save changes something the fetch depends on or the integration was updated after the fetch started, and the connection check passes (AC7).
- [ ] AC3: Given the new fetch uses valid details, when it finishes, then the datasource shows a completed status and the required SharePoint documents are fetched and indexed.
- [ ] AC4: Given a SharePoint datasource in Fetching, when the user opens it for editing, then the user can change its integration details and save them. The edit and the new fetch are not blocked because the datasource is in Fetching.
- [ ] AC5: Given a SharePoint fetch that has not finished within 30 minutes, when the 30 minutes pass, then the datasource moves to an Error state with a message that says the fetch did not finish and what the user can do. The 30 minutes are the default of `fetch_timeout_seconds`, counted from the start of the fetch, and the check runs every minute (NG6).
- [ ] AC6: Given a SharePoint fetch fails because of the integration details (credentials, site address or permissions), when the datasource moves to Error, then the message names the kind of problem and tells the user to check and correct the integration details. A section the account can't read (pages, lists or a library) is skipped and the rest is indexed. The datasource moves to Error when every enabled section is denied, or when nothing was imported and access is the only cause.
- [ ] AC7 (negative): Given the user saves integration details that are still invalid on a datasource in Fetching, when the connection check on save rejects them, then the save is refused with an actionable message and isn't applied, the datasource moves to Error with the same message unless its run changed during the check, and the user can edit and save again. If SharePoint can't be checked (timeout, no connection, 408, 429, 5xx or an unexpected error), the save is refused, the running fetch is left alone and the message says to try again. If a new fetch that did start then fails on its details, AC6 applies.
- [ ] AC8 (negative): Given a previous fetch was cancelled by an edit, when that old fetch later ends, fails or reports progress, then it does not overwrite the status, progress or error of the new fetch.
- [ ] AC9 (non-regression): Given datasources of other types, or a SharePoint datasource that is not in Fetching, when the user edits, reindexes or cancels as before, then they behave as they did before this change. Exception: a scheduled SharePoint refresh is skipped, with a reason, when the datasource was deleted, uses Microsoft sign-in, or a newer run took over.

---

## Out of Scope

- NG1: Changes to datasource types other than SharePoint, except where a shared mechanism must be changed to deliver the SharePoint behaviour without changing the others.
- NG2: Changing how a datasource is created, including connection validation at creation.
- NG3: Redesigning the datasource list or edit page beyond what AC4 and the status messages require.
- NG4: Fetch speed or SharePoint loading performance.
- NG5: Isolating document writes between runs. All runs of a datasource share one search index, so a document write or delete already in flight when a newer run takes over can still change it. One index per run is covered by EPMCDME-17850.
- NG6: A time limit based on inactivity. A healthy fetch longer than `fetch_timeout_seconds` is stopped too; the limit can be raised and the message says so.
- NG7: Detecting a plain save (no fetch restart) made between a scheduled refresh reading the settings and starting. That one refresh uses the earlier settings.

---

## Decisions

- D1: Scope of "not stuck indefinitely" → covers both the edit recovery path and a fetch that stalls with no user action, ending in an Error state after a time limit — user
- D2: Does saving corrected details on a datasource in Fetching start the new fetch on its own? → Yes. The ticket's second acceptance criterion says a new job starts after saving corrected details, so the user does not need a separate reindex step — proposed by PO: ticket EPMCDME-13219 acceptance criteria
- D3: Does the ticket's "create with incorrect details" step apply? → Creation already rejects bad details, so the reproduction concerns a datasource whose details become invalid or are edited to incorrect values; the story covers any datasource in Fetching regardless of how it got there — proposed by PO: technical analysis, create-time connection check
- D4: How long may a SharePoint datasource stay in Fetching before it moves to Error? → 30 minutes — user
- D5: Is one search index per run part of this ticket? → No. It changes how the index is named, read and cleaned up; follow-up EPMCDME-17850
- D6: What happens when part of a site can't be read? → Skip it and index the rest, as before this change — raised in code review
- D7: What happens when the connection check on save can't reach SharePoint? → Refuse the save and leave the running fetch alone — raised in code review

---

## Constraints

- Repositories in scope: `codemie` (backend) and `codemie-ui` (UI). `codemie-sdk` and `codemie-onboarding` are not affected.
- End-to-end check: on a SharePoint datasource in Fetching with wrong details, edit and save corrected details in the UI; the previous fetch ends, a new fetch starts, the datasource reaches Completed with documents, and with still-invalid details it reaches Error with a visible actionable message (AC1-AC7).
- Landing order and owner approvals: no root `AGENTS.md` or `CLAUDE.md` in the workspace states them. Not found.

---

## Sources

- `codemie` · repository
- `codemie-ui` · repository
- `codemie-sdk` · repository (read-only research)
- `codemie-onboarding` · repository (read-only research)

---

## Open Questions

- None
