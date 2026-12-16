# EPMCDME-16720: Workflow execution status contract

**Status:** Draft for design approval
**Scope:** CodeMie backend; target branch `main`. Enterprise MR !81 is separate and informational.

## Intent

Allow the backend to store and return `RECOVERING` and `NEEDS_TRIAGE` for executions and execution states so later recovery work can safely use the contract. This change does not itself produce either status.

## Context and constraints

The execution and state models share one enum and PostgreSQL enum type; API values and database labels are distinct representations. The existing authentication-required migration provides an unconditional, idempotent-SQL, no-op-downgrade precedent. Execution and state reads are separate API paths. See `technical-analysis.md`, section 2.

The approved `story.md` supplies the acceptance criteria and decisions. Preserve existing dirty work. Do not modify Jira, commit, push, or create an MR as part of this stage.

**Testing permission:** Repository instructions prohibit writing or running tests without the user's explicit request. The verification requirements below remain acceptance criteria, not permission to add or execute tests. Obtain explicit permission before doing so; do not claim unperformed checks passed. Updating the specifically requested OpenAPI baseline is in scope.

## Approaches

Use the existing shared enum and extend its existing PostgreSQL type, following the authentication-required migration precedent. This maintains one contract for both model fields. Separate enums or database types would duplicate the contract and diverge from the approved story. Conditional schema changes would make deployments differ by feature flag and conflict with the story.

## Acceptance criteria

1. The shared execution status enum adds `RECOVERING = "RECOVERING"` and `NEEDS_TRIAGE = "NEEDS_TRIAGE"`; all seven existing members and values remain unchanged, including `INTERRUPTED = "Interrupted"`.
2. After upgrade from a database without the new labels, the existing PostgreSQL execution status enum accepts both labels. An execution and an execution state can each be saved with each new status.
3. Reapplying the migration succeeds without duplicate labels. Its result is independent of whether `features:workflowRecovery` is off or on; the migration does not read the flag.
4. For each new status, an execution saved with it is returned by the execution API as `overall_status`, and an execution state saved with it is returned by the state API as `status`, without server error.
5. The OpenAPI baseline adds both exact strings to the execution status enum and contains no other change. The existing OpenAPI snapshot must pass when its required environment and testing permission are available.
6. With the flag off, existing success, failure, abort, interruption and authentication-required outcomes do not produce either new status. With the flag on, this story still introduces no code path that sets either status.
7. Downgrading the migration succeeds without removing either PostgreSQL enum label.
8. A status string that is not an enum member remains rejected when an execution is saved or read through the API; do not silently accept or return it as a valid status.

## Decisions

- Extend the existing PostgreSQL enum with an unconditional, irreversible migration modeled on the authentication-required precedent, rather than a flag-gated or reversible type rebuild — user (story D4).
- Use uppercase strings identical to the two new member names, rather than human-readable variants — user (story D9).
- Treat both flag settings as regression guards for absence of new producers, rather than as proof of the API contract; persisted API reads provide that proof — approved story D8.
- Keep one shared execution/state status contract rather than introduce separate enums or types, following the existing model and approved story.

## Non-goals

- Implementing recovery, takeover, operator actions, or any producer of the new statuses.
- Adding or changing the `features:workflowRecovery` flag.
- Changing abort, polling, final-status, startup-recovery, or history behavior for the new statuses; later recovery work owns those semantics.
- SDK, UI, harness, enterprise-repository, or unrelated API changes.
- Removing enum labels on downgrade, rewriting existing migration history, or changing unrelated OpenAPI/route-precedence baseline content.
- Writing or running tests without explicit user permission.

## Open risks and verification limitations

- Existing runtime consumers have status-specific branches and fall-throughs; once another actor writes these statuses, finish, history and sub-workflow behavior may not match future recovery semantics. See `technical-analysis.md`, sections 2 and 6.
- Construction validation and PostgreSQL enum constraints exist, but rejection after mutation, on save and on API read has not been established end to end. Acceptance criterion 8 must not be assumed satisfied by the generic validation hook; see `technical-analysis.md`, section 2.
- Live upgrade/reapplication/downgrade, database schema/search path, transaction behavior, current Alembic heads and mixed-version rollout remain unverified. Old backend instances may not understand newly persisted labels; coordinate enabling future producers with deployment compatibility.
- The OpenAPI guard requires the enterprise package, and baseline regeneration can also change route precedence. Keep unrelated changes out and verify only with the required permission and environment; see `technical-analysis.md`, sections 2 and 4.
