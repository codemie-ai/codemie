# Hosted-app download grants: backend — Story (EPMCDME-17244, sub-task of EPMCDME-17243)

Source: Jira EPMCDME-17244 attachment sdlc-story-story.md (Approved, size L 25/36). Repository: codemie only.

## Context

- Download of the original upload is built and manager-only: one access check serves both the live-version route and the named-version route; a non-manager gets plain "not found". No separate download permission.
- Who may share by name, unshare and list shared people: creator, project admins, platform admins/maintainers (EPMCDME-17238, built). A named person holds one access entry per app; platform levels (view, edit, delete) are shared with assistants, hosted apps use only "view", "edit" reserved for future edit access.
- Share request accepts people only, no access choice; shared list carries no level, its format is shared with assistant sharing.
- Grants and project membership stop counting while an app is suspended, but the download path does not check suspension today.
- Every grant change is an activity event (added, removed, with level before/after); a lowered level has no event.
- UI reads server-sent flags; live-version Download flag is computed only for people who manage the app.

## Story

As a person who can share a hosted app, I want to grant, change and stop per-person download of its live version, so that colleagues who are not managers can download the original upload and only the people I choose receive it.

## Acceptance Criteria

- AC1: Person who can share grants download to a named person (new, already shared with, or project member / marketplace viewer added by name) -> that person can open the app and download the live version's original upload with its original file name.
- AC2: Person with download access, new version made live -> downloads new live version without a new grant.
- AC3: Sharer stops a person's download or removes the person -> applies at once, refused on next attempt; while suspended, stopping download and removing a person are allowed and allowing download is refused.
- AC4: Shared-with list read by a sharer -> each person shows whether they can download.
- AC5: Any change to download access (allowed, stopped, person removed) is recorded in the activity log with who changed it, who it concerns, and when.
- AC6: Person with download access asks UI flags -> server says whether Download may be shown for the live version.
- AC7 (neg): Person with download access requests a non-live version, names a version, app has no live version, or app suspended -> refused with the same reason a manager gets for the same case.
- AC8 (neg): Person without download access (view-only shared, non-admin project member, marketplace viewer) requests file -> plain "not found" as today, no bytes.
- AC9 (neg): Person who cannot share (incl. one with download access) tries to grant/change/stop anyone's download -> refused.
- AC10 (neg): Assistant sharing: access levels, request and response exactly as before.
- AC11 (neg): Owners and managers download unchanged, including from a suspended app.

## Out of Scope

NG1 share dialog/UI; NG2 share link granting download, groups/projects, edit access; NG3 SDK/CLI refusal wording (EPMCDME-18515); NG4 any confirmation/reminder in API when a version goes live.

## Decisions

- D1: Storage left to spec; one entry per person, not the level reserved for edit, no new value in platform level order, assistant levels/lists/responses byte-identical; hosted list may carry download state only on those terms.
- D2: Whoever can share with named people today grants/changes.
- D3: Refused person with download access gets same reason codes a manager gets for the same case.
- D4: Suspended app -> grantee refused; stopping download and removing a person stay allowed, allowing download refused; managers unchanged.
- D5: Outside the UI a grantee downloads live version by app id and cannot name a version.

## Constraints

- Route check serves both download routes: grantee rule must be live-only without loosening the named-version route for managers.
- Update docs/hosted-applications/architecture.md and the OpenAPI baseline (tests/codemie/rest_api/router_guards/baselines/openapi.json).
- codemie only; codemie-ui, codemie-sdk, codemie-code reference only.
