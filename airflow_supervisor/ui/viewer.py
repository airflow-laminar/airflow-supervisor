import os
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path

from jinja2 import Environment, FileSystemLoader, select_autoescape
from supervisor_pydantic import ProcessState

from airflow_supervisor.airflow.viewer import SupervisorSnapshot


def load_snapshot():
    # UI servers use the metadata API; the SDK Variable API is for task execution.
    from airflow.models import Variable

    data = Variable.get(
        os.environ.get("AIRFLOW_SUPERVISOR_SNAPSHOT_KEY", "airflow-supervisor:instances"),
        default_var=None,
        deserialize_json=True,
    )
    return SupervisorSnapshot.model_validate(data) if data else None


def render_viewer(snapshot, csrf_token=None):
    now = datetime.now(UTC)
    rows = []
    for value in snapshot.instances if snapshot else []:
        age = (now - value.observed_at).total_seconds() if value.observed_at else None
        stale = (now - value.attempted_at).total_seconds() > snapshot.max_age
        status = "STALE" if stale else "REACHABLE" if value.reachable else "UNREACHABLE"
        states = Counter(process.state for process in value.processes)
        rows.append(
            {
                "value": value,
                "age": round(age) if age is not None else None,
                "status": status,
                "running": states[ProcessState.RUNNING],
                "states": {
                    state.name: states[state]
                    for state in ProcessState
                    if states[state] and state != ProcessState.RUNNING
                },
            }
        )
    templates = Environment(
        loader=FileSystemLoader(Path(__file__).parent / "templates"), autoescape=select_autoescape()
    )
    return templates.get_template("instances.html").render(snapshot=snapshot, rows=rows, csrf_token=csrf_token)
