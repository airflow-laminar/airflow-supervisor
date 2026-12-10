import json
from typing import Literal

from airflow.models import DagModel, DagRun, TaskInstance
from airflow.models.log import Log
from airflow.models.taskinstance import clear_task_instances
from airflow.utils.session import create_session
from airflow.utils.state import DagRunState, State, TaskInstanceState
from pydantic import BaseModel
from sqlalchemy import select


class ControlRequest(BaseModel):
    instance_id: str
    run_id: str
    task_id: str | None = None
    action: Literal["start", "stop", "restart"]
    program: str | None = None


_CONTROL_RUN_STATES = (DagRunState.RUNNING, DagRunState.SUCCESS, DagRunState.FAILED)
_RUN_CHANGED = "The configured control run changed. Refresh the Viewer and retry."


def _latest_run_id(session, dag_id):
    return session.scalar(
        select(DagRun.run_id)
        .where(DagRun.dag_id == dag_id, DagRun.state.in_(_CONTROL_RUN_STATES))
        .order_by(DagRun.id.desc())
        .limit(1)
    )


def resolve_control_runs(snapshot):
    """Target the latest controllable DAG run for controls configured without a run_id."""
    if snapshot is None or not any(i.control and i.control.run_id is None for i in snapshot.instances):
        return snapshot
    instances = []
    with create_session() as session:
        for instance in snapshot.instances:
            if instance.control and instance.control.run_id is None:
                run_id = _latest_run_id(session, instance.control.dag_id)
                control = instance.control.model_copy(update={"run_id": run_id}) if run_id else None
                instance = instance.model_copy(update={"control": control})
            instances.append(instance)
    return snapshot.model_copy(update={"instances": instances})


def queue_control(snapshot, dag_id, request: ControlRequest, owner, owner_display_name):
    """Queue an existing control branch in one database transaction."""
    target = (
        next(
            (instance.control for instance in snapshot.instances if instance.instance_id == request.instance_id),
            None,
        )
        if snapshot
        else None
    )
    if (
        target is None
        or target.dag_id != dag_id
        or (request.program is not None and request.program not in target.programs)
    ):
        return 404, "Supervisor control is not configured for this target."

    if request.task_id != target.task_id or target.run_id not in (None, request.run_id):
        return 409, _RUN_CHANGED

    prefix = f"{target.task_id or dag_id}-control-"
    branch = f"{prefix}{request.action}-{request.program or 'programs'}"
    guard_id = f"{branch}.trigger"
    with create_session() as session:
        if target.run_id is None and _latest_run_id(session, dag_id) != request.run_id:
            return 409, _RUN_CHANGED
        run = session.scalar(
            select(DagRun).where(DagRun.dag_id == dag_id, DagRun.run_id == request.run_id).with_for_update()
        )
        dag = session.get(DagModel, dag_id)
        if run is None or dag is None:
            return 404, "The configured Airflow run was not found."
        if (
            dag.is_paused
            or not dag.get_is_active(session=session)
            or run.state
            not in (
                DagRunState.RUNNING,
                DagRunState.SUCCESS,
                DagRunState.FAILED,
            )
        ):
            return 409, "The configured DAG run is not available for controls."

        tasks = list(
            session.scalars(
                select(TaskInstance).where(
                    TaskInstance.dag_id == dag_id,
                    TaskInstance.run_id == request.run_id,
                    TaskInstance.task_id.startswith(prefix, autoescape=True),
                    TaskInstance.map_index == -1,
                )
            )
        )
        guard = next((task for task in tasks if task.task_id == guard_id), None)
        operations = [task for task in tasks if task.task_id.rpartition(".")[0] == branch and task.task_id != guard_id]
        if guard is None or not operations or any(task.state == TaskInstanceState.REMOVED for task in operations):
            return 404, "The configured run has no matching Supervisor control branch."
        if any(task.state not in State.finished for task in tasks):
            return 409, "Wait for the current control tasks to finish."
        if guard.state not in {TaskInstanceState.SKIPPED, TaskInstanceState.SUCCESS}:
            return 409, "The selected control trigger is not ready."

        guard.set_state(TaskInstanceState.SUCCESS, session=session)
        clear_task_instances(operations, session=session)
        session.add(
            Log(
                event="supervisor_control",
                task_instance=guard,
                owner=owner,
                owner_display_name=owner_display_name,
                extra=json.dumps(request.model_dump()),
            )
        )
    return 202, "Control queued in Airflow."
