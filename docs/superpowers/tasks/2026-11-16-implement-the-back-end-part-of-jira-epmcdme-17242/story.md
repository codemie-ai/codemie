---
schema_version: 1
id: hosted-apps-usage-analytics
mode: breakdown
repository: null
children: [usage-analytics-backend, usage-analytics-ui]
---
# Hosted app usage analytics — Story

**Date**: 2026-11-13
**Status**: Approved
**Architecture review**: intent, 2026-11-13, b1751ca3e787
**Ticket**: —

---

## Context

- Hosted applications (EPMCDME-15659) are opened only by an explicit Open (viewer) or Preview (owner/manager); cards never open an app. Every successful open is already stored as a launch record in the hosted-apps audit trail (who, which app, which version, Preview or Open, when). Nothing reads these records: there is no count, API, chart or table. The audit trail keeps them for 180 days and deletes all of an app's records when the app is purged.
- Other signals are not usage history: view sessions are 15-minute credentials deleted after expiry; activity events cover grants and share links, not opens; the existing hosted-apps "usage" endpoint reports the storage quota; gateway request metrics deliberately carry no app or user labels.
- Assistants, skills and katas already track usage in two ways: a per-entity, per-user interaction record kept indefinitely (it gives the "N total uses" on the marketplace card and the details page, shown for published assistants), and a usage event per request in the platform metrics store (Elasticsearch), which feeds the Analytics page. Hosted apps have neither.
- Analytics page visibility today: platform admins and auditors see everything, a project admin sees all users of their projects, a plain user sees only their own data. For an assistant this means its owner does not see other users' usage. Hosted apps decide access by their own rule (owner, managers, grants, share links, marketplace publication).
- An open is the launch: the platform issues a short-lived ticket and the content gateway redeems it moments later to show the app. The existing launch record is written when the ticket is issued. Per-user launch counters once kept in Redis were removed for rate-limit and request-path reasons; that decision did not cover usage analytics.

---

## Complexity

**Size**: L (25/36) · **Recommended flow**: split into children (see children/)

Two change-owning repositories (backend, then UI); the backend adds a table with a one-time seed from launch audit rows, writes on the launch path and changes shipped Analytics summary and DAU/MAU queries.

---

## Children

- `children/usage-analytics-backend/` — Hosted app usage analytics: backend [codemie] — L (23/36), sdlc-standard
- `children/usage-analytics-ui/` — Hosted app usage analytics: CodeMie UI [codemie-ui] — M (16/36), sdlc-standard (after backend)

---

## Story

**As an** owner of a hosted application, or a project or platform admin, **I want** to see how many people open each hosted app and how often, on its marketplace card and app page and on the Analytics page, **so that** I can tell which apps are used, keep investing in them and retire the ones nobody opens.

---

## Background

Owners publish hosted apps to the marketplace and share them, but cannot tell whether anyone opens them. Admins cannot compare apps across a project or the platform. Assistants already show a unique-user count and have usage analytics; hosted apps should behave the same way, so a marketplace card means the same thing for both kinds of item.

---

## Acceptance Criteria

**Recording**

- [ ] AC1: Given a user who may open a hosted app (owner, manager, grant, share link or published app), when they open it with Open and the launch succeeds, then one open is recorded for that app with the user, the viewer's project (the user's effective default project, as the UI shows it; no project when the user has none, never the app's project), the app's project as a separate attribute and the version, and the app's per-user record for that user is created or its open count and last-opened time are updated.
- [ ] AC2: Given the owner or a manager, when they launch the app with Preview, then nothing is counted: no usage event, no change to the per-user record.
- [ ] AC3: Given a launch that is refused (no access, app unavailable, version not live), when it fails, then nothing is counted.
- [ ] AC4: Given recording the usage fails (the metrics store or the database is unavailable), when a user opens the app, then the app still opens and the failure is logged.

**Unique users on the app**

- [ ] AC5: Given a published hosted app, when any user who can see it views its marketplace card or its details page, then they see the number of unique users who have ever opened it, with the same wording and rules as the assistant "total uses" count.
- [ ] AC6: Given a user opens the same app many times, when the unique-user count is shown, then that user is counted once.

- [ ] AC6a: Given the release, when it is deployed, then the per-user records include every Open of the last 180 days from the existing launch records exactly once, opens recorded after release are not double counted, and the last-opened time never moves backwards.

**Analytics page (people-centric) and the app's Usage tab (app-centric)**

- [ ] AC9: Given the Analytics page, when any user opens the hosted apps view, then it behaves like every other Insights widget: they see the apps their allowed opens belong to, with opens and unique users within all the Analytics filters (time period, projects, users), grouped by app, can sort by opens or unique users, and no filter is ignored. Platform admins and auditors see every open, a project admin the opens by users of their projects, a plain user only their own opens.
- [ ] AC10: Given the hosted apps view in Insights, when the viewer manages an app (its creator, a project admin of the app's project, a platform admin), then its name links to the app's details page; Insights has no per-app details modal. Visibility on Insights follows the viewer's analytics role only (AC9), never the app's management rights. An open is attributed to the project by the same rule as other events: the app's project when the viewer is a member of it and the app is not global, otherwise the viewer's default project (marketplace, grant, share link).
- [ ] AC7: Given the details page of a hosted app, when a user who may manage the app (its creator, a project admin of the app's project, a platform admin) or an auditor opens its Usage tab, then they can switch between exactly two views and nothing else: "Last 30 days, by day" (default) and "Last 6 months, by week" (no custom range, no other presets). For the selected view they see the opens and unique users (the tiles), a histogram with two series per bucket (opens and unique users within that bucket; the view says that bucket uniques do not add up to the period's unique users), the all-time unique users and the time of the last open. Buckets before the release date are empty, not zero, and the note that period figures start at the release date shows only while the release is more recent than the start of the selected view. If the metrics store keeps events for less than the view needs, the view starts at the retention limit and says so. Every user who opened the app is counted, whatever their project, as aggregates only: never names or ids. The analytics role does not matter here.
- [ ] AC8: Given a user who can open an app but neither manages it nor is an auditor, when they request that app's usage (the Usage tab data), then it is refused with the same answer as for a missing app. The Insights list (AC9, AC10) is governed by the analytics role instead. The app page shows such a user only the unique-user count (AC5).

**Privacy**

- [ ] AC11: Given any usage response (card, app page, Analytics view), when it is returned to the UI, then it carries only counts, dates and app attributes, never the names, emails or ids of the users who opened the app.

- [ ] AC11a: Given a user whose only activity in a period is opening hosted apps, when the Analytics page shows its existing users filter, summary unique users and daily or monthly active users, then that user counts under the project the open is attributed to (AC10) and only there: a project admin of another project does not see the user in those figures or lists unless the user has other activity in it.

**Lifecycle**

- [ ] AC12: Given an app that is purged, when the purge completes, then its per-user records are deleted and it no longer appears in any usage view; usage events already in the metrics store are kept under that store's own retention.

---

## Out of Scope

- NG1: Time spent in an app (session length, heartbeats); no such signal exists today.
- NG2: A list of individual users who opened an app, in any UI or API.
- NG3: Export of usage data (CSV, scheduled reports).
- NG4: Changing the 180-day retention of the hosted-apps audit trail, or the retention of the metrics store.
- NG5: Counting card impressions, marketplace searches or requests for individual app files (gateway).
- NG6: Usage of owner Preview (AC2).
- NG7: Adding hosted apps to the Marketplace Management cleanup view (it ranks published items by users); the Analytics hosted-apps view is the place for this story.

---

## Decisions

- D1: Who is the analytics for? → The app owner (and managers) and project/platform admins — user
- D2: Which metrics? → Opens, unique users, opens per day for a period, last open. No time-in-app — user
- D3: Where is it shown? → Unique users on the marketplace card and the app page (like assistants); the people-centric list on the Analytics page hosted-apps view; the app-centric figures of one app on a Usage tab of its details page — proposed by PO: feedback on MR !4880 (replaces the earlier "no Usage tab" decision)
- D4: Privacy → Usage events go to the metrics store with user identity, like assistant usage; every API serving the UI returns aggregates only — user
- D5: How is the unique-user count kept? → A per-app, per-user record like the assistant interaction record; the count is computed from it when read, not stored as a separate counter on the app — user
- D6: Who sees one app's usage? → Whoever may manage the app and auditors, across all users who opened it, on the app's Usage tab; this differs from the assistant Analytics rule, where an owner sees only their own usage — user (accepted model)
- D7: How is the Insights list scoped? → By the viewer's analytics role like every other widget (SecureQueryBuilder): admin and auditor all opens, project admin the opens by users of their projects, plain user their own opens; the app's project is only an attribute — proposed by PO: feedback on MR !4880 (replaces scoping by the app's project, AR-1)
- D8: Do Preview opens count? → No, only Open — user (accepted model)
- D9: Where does the period data come from? → The metrics store, so period figures start on release (AC7); the per-user records are seeded once from the existing launch records of the last 180 days, Open only (AC6a), so all-time unique users is not zero on day one — proposed by PO: architecture review AR-3 (launch records age out daily)
- D11: Does a hosted-app open count as platform activity (summary unique users, daily and monthly active users)? → Yes, under the project it is attributed to (D12), like marketplace assistant usage — user (reverses the earlier answer after D12)
- D12: Which project does an open event carry? → The project it is attributed to by the budget attribution rule (the app's project when the viewer is a member of it and the app is not global, otherwise the viewer's effective default project; none when neither exists), so existing reports (users filter, projects list, custom dashboards) and the Insights hosted list treat it like any other event; the app's project is also kept as a separate attribute — proposed by PO: feedback on MR !4880 (replaces "always the viewer's default project", AR-5)
- D13: Where does an auditor read a private app's usage? → On the app's Usage tab (AC7) and in the Insights list by role (AC9); the Usage tab data is allowed for auditors without app page management rights — proposed by PO: feedback on MR !4880 (architecture review AR-6)
- D14: AC11a when the attributed project is the viewer's default project → the open counts there like any other activity; when it is the app's project (member of a non-global app) it counts there — proposed by PO: architecture review AR-7, updated for MR !4880
- D15: Do the common project and user filters apply to the hosted-apps view in Insights? → Yes, all of them, with role-based visibility like every other Insights widget (people-centric); per-app usage lives on the app's Usage tab (app-centric) — proposed by PO: feedback on MR !4880
- D16: Which periods does the Usage tab offer? → Only "last 30 days, by day" and "last 6 months, by week", chosen with a view switch and no custom range; the endpoint takes `view=daily_30d|weekly_6m` instead of the common time parameters — proposed by PO: feedback on MR !4880 (note 2545499)
- D17: What if the metrics store keeps the open events for less than 6 months? → The weekly view is limited to the retention: `HOSTED_USAGE_RETENTION_DAYS` (default 180; set it to the real index retention, 190 or more keeps the whole view) moves the window start up to the next bucket start and the response says `retention_limited`; nothing in this repository deletes metrics, so the setting states the retention and does not enforce it — proposed by PO: feedback on MR !4880 (note 2545499)
- D10: Which step is an open? → A successful launch (ticket issued), the same fact as the existing launch record, so seeded and live opens mean the same thing; a ticket that expires before the app loads still counts — proposed by PO: architecture review AR-2

---

## Open Questions

- None

---

## Constraints

- Change-owning repositories: `codemie` (recording, per-user record, usage APIs, unique users on app projections) and `codemie-ui` (card and details count, Analytics hosted-apps view with one-app details). Source: technical-analysis.md §2.
- Landing order: backend first; the UI consumes its APIs. Source: technical-analysis.md §2.
- Owner approvals: not found (the workspace root has no AGENTS.md or CLAUDE.md).
- End-to-end check: on an environment with hosted applications on, two users open a published app (one of them twice) and the owner previews it; the card shows 2 unique users, the owner selects the app in the Analytics hosted-apps view and sees 3 opens and 2 unique users with no names, a project admin of the app's project sees the app there too, and a user with only a grant does not see the app in that view.

---

## Sources

- `/Users/yanaasadchaya/Projects/epam/airun/codemie` · repository
- `/Users/yanaasadchaya/Projects/epam/airun/codemie-ui` (origin/main) · repository
