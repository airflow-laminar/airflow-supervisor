---
myst:
  heading_anchors: 3
---

# How to view existing Supervisor instances in Airflow

Install `airflow-supervisor` in the collection workers and the Airflow webserver
or API server. Restart the server to load the **Supervisor Viewer** plugin.
Workers need XML-RPC access to each instance; page requests read stored snapshots.

## Configure a collection DAG in Python

Give each instance a stable key, including separate keys for instances on the
same host. Reuse the configuration from a local `Supervisor` or remote
`SupervisorSSH` lifecycle. For instances managed elsewhere, provide connection
settings and `program={}`; collection reads all supervised processes, including
event listeners.

```python
from datetime import datetime, timezone

from airflow import DAG
from airflow.providers.standard.operators.python import PythonOperator
from airflow_supervisor import SupervisorViewerConfiguration, collect_supervisor_status

inventory = SupervisorViewerConfiguration(
    instances={
        "worker-a/main": {"cfg": local_cfg},
        "worker-a/secondary": {"cfg": secondary_cfg},
        "worker-b/main": {"cfg": ssh_cfg},
    },
)

with DAG(
    dag_id="supervisor-observations",
    schedule="* * * * *",
    start_date=datetime(2025, 1, 1, tzinfo=timezone.utc),
    catchup=False,
    max_active_runs=1,
) as dag:
    PythonOperator(
        task_id="collect",
        python_callable=collect_supervisor_status,
        op_kwargs={"cfg": inventory.model_dump(mode="json")},
    )
```

For local lifecycles, set `cfg.host` to an address reachable from the collector
worker. A loopback address identifies the collector's host. SSH lifecycle daemon
commands still use SSH; this collector uses the same XML-RPC endpoint as program
monitoring and performs no SSH operations.

Run only one collection DAG per snapshot key. Use `max_active_runs=1` to prevent
its runs from overwriting each other concurrently.

## Configure collection with airflow-config

Start with
[`examples/supervisor_viewer/config/instances.yaml`](https://github.com/airflow-laminar/airflow-supervisor/blob/main/examples/supervisor_viewer/config/instances.yaml).
Replace its disposable endpoint settings with your instance configurations.
The collection task is an ordinary `PythonTask`:

```yaml
collect:
  _target_: airflow_pydantic.PythonTask
  python_callable: airflow_supervisor.collect_supervisor_status
  op_kwargs:
    cfg: ${extensions.supervisor_viewer}
```

Load the configuration through the usual `airflow-config` loader and register
its DAGs. Inline and YAML definitions use the same collector and snapshot.

## Authenticate to a private Supervisor instance

Create an Airflow Variable with a JSON object containing a `username` and
`password`. Reference the Variable key on the instance:

```yaml
instances:
  worker-b/main:
    cfg:
      host: worker-b
      port: "*:9001"
      protocol: https
      program: {}
    credentials_variable: supervisor-worker-b
```

In Python, set
`inventory.instances["worker-b/main"].credentials_variable = "supervisor-worker-b"`.
The collection task reads the Variable on the worker and uses it in place of
the instance's inline credentials. You can serve the Variable from your
configured Airflow secrets backend. The snapshot and viewer receive only the
observation. A missing or invalid Variable shows a collection error for that
instance.

## Link to workload runs and logs

Set `run_url` and `log_url` on an instance when its Airflow association is known:

```python
inventory.instances["worker-b/main"].run_url = existing_run_url
inventory.instances["worker-b/main"].log_url = task_instance.log_url
```

Use URLs from the Airflow installation managing that workload. Airflow 2 uses
grid query parameters; Airflow 3 uses run/task paths. The viewer preserves these
URLs and does not guess a run or select the latest run automatically. Update
them when the associated run changes. Missing associations display
`No Airflow links configured`.

Set `web_url` when operators have a browser-accessible Supervisor page.
Use its browser-facing URL, without embedded credentials. The **Supervisor**
link uses that URL, and the browser authenticates to Supervisor separately
from the collector.

Enable log forwarding on the workload lifecycle or run a
[retained-service health task](observability.md). Link to that task's log.
The status collector does not copy process logs into its own task log. Native
Supervisor logs remain available through the existing Supervisor/Multivisor
interfaces; their control endpoints are separate from the Airflow viewer.

## Start, stop, or restart programs

Choose an existing run of the Airflow DAG that manages the instance. It must
have the [per-program control branches](how-to.md#how-to-control-a-program-independently).
Keep that run ID current if your workload changes runs.

For an instance managed by the task `run` in DAG `services`, add this to the
instance in your collection configuration:

```yaml
control:
  dag_id: services
  run_id: manual__services
  task_id: run
  programs: [producer, consumer]
```

In Python, pass the same keys as the instance's `control` dictionary. Omit
`task_id` when the lifecycle uses the DAG ID as its task prefix.

Run the collector to publish the association. In **Browse → Supervisor Viewer**,
expand **Process details** and choose **Start**, **Stop**, or **Restart** for a
listed group or for **All programs**. Confirm the operation. Use an Airflow
account with edit access to task instances in the selected DAG. Leave a spare
task slot and pool slot if monitoring is running in that run.

Open the selected control branch in Airflow to see its result and forwarded
output. The viewer shows the next collected snapshot after the action. A stop
records the same persistent stop intent as the native Airflow control task.

## Change the snapshot key

Set `variable_key` on `SupervisorViewerConfiguration` and set
`AIRFLOW_SUPERVISOR_SNAPSHOT_KEY` to the same value on the Airflow webserver or
API server. Restart the server after changing its environment.

Open `/airflow-supervisor/` using an Airflow account with website-view access.
The page shows the configured snapshot as one operations view; Airflow enforces
its normal DAG permissions when a run/log link is opened. Set a collection
interval shorter than `max_age` so delayed or stopped collection becomes visible
as `STALE`. Each row shows how many observed processes are running and names
the other states. Expand **Process details** for each process's state, PID,
exit status, spawn error, and the last collection timestamps. Unreachable
or stale instances label process counts as last observed. The counts show
Supervisor process state. To verify application readiness, use a check
against the service itself.
