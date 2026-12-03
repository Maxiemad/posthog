import asyncio
from asyncio import timeout

from asgiref.sync import async_to_sync
from temporalio.client import Client, WorkflowExecutionStatus, WorkflowFailureError
from temporalio.service import RPCError, RPCStatusCode

from products.batch_exports.backend.models.batch_export import BatchExport, BatchExportBackfill, BatchExportRun
from products.batch_exports.backend.service import get_backfills_for_batch_export, get_runs_for_batch_export


async def _cancel_and_wait(temporal: Client, workflow_id: str) -> None:
    try:
        description = await temporal.get_workflow_handle(workflow_id).describe()
        if description.status != WorkflowExecutionStatus.RUNNING:
            return

        handle = temporal.get_workflow_handle(workflow_id, run_id=description.run_id)
        await handle.cancel()
        await handle.result()
    except WorkflowFailureError:
        # A cancelled or failed workflow is closed, which is all deletion needs.
        return
    except RPCError as error:
        if error.status != RPCStatusCode.NOT_FOUND:
            raise


async def _cancel_workflows(temporal: Client, workflow_ids: set[str], query: str) -> None:
    async for execution in temporal.list_workflows(query=f'ExecutionStatus = "Running" AND {query}'):
        workflow_ids.add(execution.id)

    async with asyncio.TaskGroup() as tasks:
        for workflow_id in workflow_ids:
            tasks.create_task(_cancel_and_wait(temporal, workflow_id))


@async_to_sync
async def cancel_batch_export_workflows(
    temporal: Client, export: BatchExport, *, cancellation_timeout_seconds: float
) -> None:
    async with timeout(cancellation_timeout_seconds):
        # Visibility can lag behind Postgres, and a workflow can be open before it creates a row.
        backfill_ids = {
            backfill.workflow_id
            async for backfill in get_backfills_for_batch_export(
                export.id, statuses=(BatchExportBackfill.Status.STARTING, BatchExportBackfill.Status.RUNNING)
            )
            .filter(team_id=export.team_id)
            .only("batch_export__id", "start_at", "end_at")
        }
        # A backfill can start an export run, so close the backfills before looking for runs.
        await _cancel_workflows(temporal, backfill_ids, f'WorkflowId STARTS_WITH "{export.id}-Backfill-"')

        run_ids = {
            run.workflow_id
            async for run in get_runs_for_batch_export(
                export.id, statuses=(BatchExportRun.Status.STARTING, BatchExportRun.Status.RUNNING)
            )
            .filter(batch_export__team_id=export.team_id)
            .only("batch_export__id", "data_interval_end")
        }
        await _cancel_workflows(temporal, run_ids, f'TemporalScheduledById = "{export.id}"')
