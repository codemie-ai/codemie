# User remap misses shares, hosted applications and other columns that hold the user id

**Ticket**: EPMCDME-19808 (Bug, Major, epic EPMCDME-17675) — https://jiraeu.epam.com/browse/EPMCDME-19808

## Summary

After a user remap, the user loses shares, hosted applications and other data, because the remap does not change the user id in all places.

## Description

The user remap is an admin operation that gives an existing user a new id. It must replace the old id in each place that stores it. The lists of columns in `src/codemie/service/user/user_remap_service.py` are not complete. Columns with a foreign key to `users.id` are found at run time and are not affected.

**Columns that decide access or ownership**

- `permissions.principal_id`: assets that are shared with the user by name
- `hosted_applications.created_by`: hosted applications of the user
- `assistants.creator`: the owner of older assistants that have no `created_by` value
- `share_links.created_by` and `share_links.revoked_by`

**Other columns with a user id that the lists do not have** (to examine in this ticket)

- The user of a CodeMinions session and of its compute usage and quota notices
- `user_model_overrides.user_id`
- `hosted_application_user_state.principal_id`, `hosted_application_view_sessions.principal_id` and `hosted_application_user_interactions.user_id`
- `repository_project_registrations.created_by`
- `workflow_executions.updated_by`
- Columns that only record who did an action, for example `assigned_by`, `updated_by` and `actor_id`

The finding comes from source review on `origin/main` at commit `f0af1fdcb3`. It has not been reproduced on a running stack.

## Steps to Reproduce

Source review only; runtime behavior is unverified.

1. As user A, share an assistant with user B by name.
2. As user B, create a hosted application.
3. As an admin, remap user B to a new id.
4. Authenticate as user B with the new id. Open the shared assistant and the hosted application.

## Actual Result

The share and the hosted application still have the old id. User B cannot open the shared assistant through the share and is not the owner of the hosted application.

## Expected Result

After the remap, user B has the same access and owns the same assets as before.

## Acceptance Criteria

1. After a remap, each asset that was shared with the user by name is available to the user with the same level.
2. Only `permissions` rows of the principal type user change. A row of the principal type application with the same text does not change.
3. If the new id already has a share on the same asset, the remap does not fail. One row stays, with the higher level.
4. After a remap, the user is the owner of the same hosted applications and assistants as before, older assistants included.
5. `share_links` rows give the new id as the creator and as the user that revoked the link.
6. Each other column with a user id is in one of two lists in the code: changed by the remap, or excluded with a reason. A column with data that the user sees or uses is changed.
7. An automated test finds each column with a user id in the database models and fails when a column is in neither list.
8. All changes stay in the one transaction of the remap. If one fails, nothing changes.
9. A second remap with the same ids changes nothing, as today.

## Notes

- The fix must be on `main` before the first deployment starts the synchronization of the new access control system. That system moves the rights of the user to the new id, and rows with the old id then give differences and can remove these rights again.
- Out of scope: the repair of users that were remapped before this fix.
