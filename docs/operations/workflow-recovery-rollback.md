# Rolling back workflow recovery

Workflow recovery lets another pod continue a workflow execution after the pod that ran it is lost. This page
describes what to do before you roll the platform back to a release that does not have recovery
(`alembic downgrade` past revision `f0a1b2c3d4e5`).

## What the downgrade does

The downgrade closes every execution and every state row that holds `RECOVERING` or `NEEDS_TRIAGE`: it sets them to
`FAILED`. The older code cannot load these statuses, and cannot recover such an execution.

## What the downgrade does not do

Recovery can also leave an execution in the existing `AUTHENTICATION_REQUIRED` status, with a checkpoint saved, on a
workflow that has no `interrupt_before` step. The downgrade does not change these rows. The older executor installs
its checkpoint saver only for a workflow with an `interrupt_before` step, so it cannot continue such an execution
from the saved checkpoint. A sign-in followed by a resume does not continue the saved work.

The downgrade cannot tell these rows from a sign-in stop that the older executor can continue: both have the same
status, and the difference is in the workflow definition, not in the row. So the downgrade leaves all of them as they are.

## Rollback preflight

1. Keep the workflow recovery flag on. Recovery workers must stay available while you drain the queue: pods that
   start with the flag off do not pick up a `RECOVERING` execution.
2. Pause new workflow starts: pause the schedulers and ask users not to start workflows.
3. Wait until no execution is in `RECOVERING` (a recovery in progress ends in `IN_PROGRESS` or `NEEDS_TRIAGE`). If you
   cannot wait for a run, abort it with the existing abort endpoint
   (`POST /workflows/{workflow_id}/executions/{execution_id}/abort`). An execution that is still `RECOVERING` at
   the downgrade is set to `FAILED`, and its saved work is lost.
4. Turn the workflow recovery flag off and restart the pods, so recovery cannot hold a new execution.
5. List every execution that waits for sign-in:

   ```sql
   SELECT execution_id, workflow_id, update_date
   FROM workflow_executions
   WHERE overall_status = 'AUTHENTICATION_REQUIRED';
   ```

   Do not filter on `recovery_generation`. An execution can have a checkpoint and a sign-in stop and still have
   a null `recovery_generation`, for example when the recovery service failed to start for that run.
6. For each one, ask its owner to sign in and resume it, or to abort it, before the rollback. For a workflow that has
   an `interrupt_before` step the older release continues the run as before, and you can leave it. For any other
   workflow, the owner has to start again after the rollback, and steps that already completed run again.
