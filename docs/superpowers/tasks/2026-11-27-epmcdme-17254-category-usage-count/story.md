# EPMCDME-17254: One category usage count across assistants, workflows and hosted apps on the categories admin page

**Ticket**: EPMCDME-17254
Type: Story | Priority: Major | Epic: Hosted Applications: Production Readiness | Relates to: EPMCDME-17249
Subtasks: EPMCDME-18039 (one shared count in the backend), EPMCDME-18040 (admin page shows one count)

## Context
Assistants, workflows and hosted apps (after EPMCDME-17249) share one platform category list, managed by platform admins on the categories admin page. Category usage is counted in places that disagree:
- the categories admin list counts assistants only (labelled as assistant counts);
- the per-category stats count assistants and workflows;
- the delete guard checks assistants, workflows and (after EPMCDME-17252) hosted apps that are not deleted.
An admin can therefore see 0 uses for a category, try to delete it, and be refused.

## Story
As a platform admin managing categories, I want one usage count per category that covers assistants, workflows and hosted apps, so that I can see where a category is used before I edit or delete it.

## Acceptance Criteria
- AC1: Given a category used by assistants, workflows and hosted apps, when a platform admin opens the categories admin page, then its usage shows how many marketplace and project assistants, workflows and hosted apps carry it.
- AC2: Given a deleted hosted app, when usage is counted, then it is not counted.
- AC3: Given the admin list, the per-category stats and the delete guard, when they report on the same category, then they agree: a category the page shows as unused can be deleted, and one the delete guard refuses shows as used.
- AC4: Given the counts are no longer assistants-only, when the admin page shows them, then their labels name what is counted.

## Out of Scope
- Changing who may manage categories or the shared category list itself.
- Category support in the SDK and CodeMie Code.

Related: deferred from EPMCDME-17249 (NG6, D12).
