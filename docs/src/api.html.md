# API reference

## Supervisor viewer

`SupervisorViewerConfiguration` defines scheduled collection:

| Field          | Default                        | Meaning                                                                       |
|----------------|--------------------------------|-------------------------------------------------------------------------------|
| `instances`    | Required, nonempty             | Stable instance IDs mapped to `SupervisorViewerInstance` models.              |
| `variable_key` | `airflow-supervisor:instances` | Airflow Variable storing the latest snapshot.                                 |
| `timeout`      | `3` seconds                    | Positive socket timeout, at most 30 seconds, for each XML-RPC request.        |
| `max_age`      | `120` seconds                  | Positive maximum age of the last probe before the UI marks an instance stale. |

Each `SupervisorViewerInstance` contains `cfg` (a local or SSH Supervisor
configuration), optional HTTP(S) `run_url`, `log_url` and `web_url`, and optional
`credentials_variable` and `control` fields.
`program={}` is valid when only endpoint settings are supplied. Collection reads
all processes, including event listeners, regardless of configured program names.

`collect_supervisor_status(cfg)` accepts a model or its serialized dictionary.
It collects up to four instances concurrently, writes one JSON snapshot, and
returns `{instance_id: reachable}`. Unreachable instances do not fail collection;
storage failures fail the task. XML-RPC clients can retry a disconnected request,
so `timeout` is not a deadline for the entire collection task.

The snapshot contains collection time, maximum probe age, instance ID, host,
port, probe time, last successful observation time, reachability, sanitized
request-error type, process details, and configured links. Failed probes retain
previous process details for the same instance ID and endpoint. Removed
instances disappear on the next collection. Changed host/port settings discard
the previous endpoint’s process details. RPC usernames, passwords, and complete
Supervisor configurations are not stored in the snapshot.

The viewer reads the Variable selected by `AIRFLOW_SUPERVISOR_SNAPSHOT_KEY`
(default `airflow-supervisor:instances`). It refreshes every 30 seconds and never
initiates XML-RPC calls.

`SupervisorViewerControl` enables controls on one instance:

| Field      | Default    | Meaning                                                                                                     |
|------------|------------|-------------------------------------------------------------------------------------------------------------|
| `dag_id`   | Required   | Airflow DAG that owns the lifecycle.                                                                        |
| `run_id`   | Latest run | Existing run that contains the control branches. Omit to use the latest running, successful, or failed run. |
| `task_id`  | DAG ID     | Lifecycle task prefix, such as an `airflow-config` task key.                                                |
| `programs` | Empty list | Supervisor groups offered as individual controls. All-program actions use the entire lifecycle.             |

POST `/airflow-supervisor/control/{dag_id}` requires access to the Airflow
website and edit access to the DAG’s task instances. It queues the selected
start, stop, or restart branch by marking its guard successful and clearing
only its operation tasks. Accepted operations produce a `supervisor_control`
event in the Airflow audit log. The scheduler executes the tasks and the
collector updates the displayed status. The viewer accepts one operation at a
time per configured lifecycle run.

| Display state   | Meaning                                                                                                    |
|-----------------|------------------------------------------------------------------------------------------------------------|
| `REACHABLE`     | The latest probe succeeded and is within `max_age`.                                                        |
| `UNREACHABLE`   | The latest probe failed and is within `max_age`. Process details, if present, are last-known observations. |
| `STALE`         | The latest probe is older than `max_age`, regardless of its previous result.                               |

Reachability is separate from individual process state and application readiness.
A reachable instance can contain stopped or failed processes. The viewer reports
process state and reachability.

## Typed subtask overrides

`SupervisorTask` and `SupervisorSSHTask` accept `subtasks`, a mapping of names to
ordinary `airflow-pydantic` task models. Inline `Supervisor` and `SupervisorSSH`
constructors accept the same keyword. A nonempty mapping enables per-program task
generation even when `program_lifecycle` was explicitly set to `None`.

An entry matching a generated task overrides only explicitly supplied fields.
Use a model compatible with its operator: normally `PythonTask` for program
start/stop operations and `SSHTask` for SSH daemon/configuration steps. Omitted
callables, commands, and hooks remain generated. Operator type and task identity
cannot be changed through an override.

A complete model under a new name adds a task to the lifecycle. New Python tasks
require a callable; new SSH tasks require a command. An incomplete entry under an
unknown name is rejected. Custom task fields survive model serialization,
`airflow-config` instantiation, and Python source generation.

Names are local to the lifecycle: `start-my-program` resolves to the existing
`<task_id>-start-my-program` task. Full generated IDs are also accepted. Added tasks
receive the same lifecycle prefix. Dependencies resolve local names first, then existing
outer DAG task IDs. Attribute references such as `check-programs.stop_pass` use
the normal task dependency syntax.

Omitting `dependencies` retains default upstream edges. Supplying it replaces
those edges; `[]` clears them. Startup and shutdown tasks can therefore be ordered
independently. Unknown dependencies, duplicate aliases, incompatible operator
types, and cycles fail during DAG construction. Whole-lifecycle upstream and
downstream dependencies also cover added roots and leaves.

Shutdown operations still follow the monitoring outcome: changing dependencies
does not stop programs or remove configuration during a recovery retrigger.

## Per-program lifecycle

`program_lifecycle` defaults to `{}`, creating discrete program tasks.
Set `program_lifecycle=None` (`null` in YAML) and omit subtask overrides to retain
the grouped lifecycle. Omitted policies receive defaults. Policy keys are
Supervisor process-group names: normally a `[program:name]` name, or an explicit
`[group:name]` name when programs are grouped. A `numprocs` group is controlled as
one unit; event listeners are excluded.

`ProgramLifecycleConfiguration` accepts:

| Field                      | Default    | Meaning                                                                               |
|----------------------------|------------|---------------------------------------------------------------------------------------|
| `start_after`              | `[]`       | Predecessor program start tasks. Startup ordering is reversed for shutdown.           |
| `start_delay`              | zero       | Delay from the latest predecessor process start, or run start without predecessors.   |
| `stop_before`              | `[]`       | Additional shutdown ordering constraints.                                             |
| `retries`                  | `0`        | Airflow retries for generated program operation and delay tasks.                      |
| `retry_delay`              | 30 seconds | Delay between Airflow task retries.                                                   |
| `required`                 | `True`     | Whether a program failure selects the failed HA outcome.                              |
| `max_consecutive_failures` | `None`     | Disable an optional program for the chain after this many failures; must be positive. |

Unknown dependencies and startup/shutdown cycles are rejected. A failure limit
requires `required=False`. Duration fields accept `timedelta` or numeric seconds.
`stop_on_exit` and `cleanup` still control terminal shutdown and file removal.
The grouped `restart_programs` property is replaced by individual control tasks
and normally skipped restart control branches in this mode.

`Supervisor.program_tasks[name]` exposes `start`, `delay`, and `stop` operators.
`Supervisor.program_operator(name, action, **kwargs)` creates a separately composable
control task; action is `start`, `stop`, or `restart`. Task kwargs include retries,
task ID, and DAG. Control tasks update the desired state as well as issuing the
XML-RPC operation.

Manual controls are isolated TaskGroups in the lifecycle’s DAG:

| Group or task                         | Purpose                              |
|---------------------------------------|--------------------------------------|
| `<task_id>-control-start-<program>`   | Start one program.                   |
| `<task_id>-control-stop-<program>`    | Stop one program.                    |
| `<task_id>-control-restart-<program>` | Restart one program.                 |
| `<task_id>-control-start-programs`    | Start all programs in startup order. |
| `<task_id>-control-stop-programs`     | Stop all programs in shutdown order. |
| `<task_id>-control-restart-programs`  | Stop all programs, then start them.  |
| `<task_id>-force-kill`                | Terminate supervisord.               |

Each control group has a `trigger` task that raises `AirflowSkipException`.
Operation tasks depend directly on that trigger and use `all_success`, including
when the corresponding lifecycle task has a different trigger rule. Each group
is disconnected from the lifecycle and other control groups. Force kill retains
the `<task_id>-force-kill-dag` skip guard.

Inline Python and `airflow-config` produce the same branches. No additional DAGs
or module registration calls are required. `create_supervisor_control_dags` has
been removed; remove its imports and calls when upgrading from 1.13.0.

Aggregate start/stop/restart controls follow the lifecycle’s configured task
dependencies, added wait tasks, and retry overrides. Single-program controls
operate independently. Controls are not generated for the grouped lifecycle.
The grouped lifecycle retains its existing force-kill branch.

`supervisor_program_state` contains per-program failure counts, disabled flags,
and manual-control revisions in monitoring XCom and retrigger configuration.
`airflow-supervisor:<task_id>:<program>:control` Variables retain explicit start/stop
intent. Airflow 3 tasks use the Task SDK Variable interface.

Retrigger configuration keys are prefixed with the check task ID, such as
`<task_id>-check-programs-supervisor_program_state`. Every health check in a
DAG retriggers the same `retrigger__<run start date>` run, whose configuration
carries each lifecycle’s retrigger count, program state, and log cursors. A DAG
holding several lifecycles therefore queues one next run per run. A passing
check skips its retrigger when another check has already queued that run; a
failing check fails.

## Lifecycle classes and task models

All names below are exported from `airflow_supervisor`.

| Execution   | Lifecycle class   | Configuration model                 | `airflow-config` task model   |
|-------------|-------------------|-------------------------------------|-------------------------------|
| Local       | `Supervisor`      | `SupervisorAirflowConfiguration`    | `SupervisorTask`              |
| SSH         | `SupervisorSSH`   | `SupervisorSSHAirflowConfiguration` | `SupervisorSSHTask`           |

`Supervisor(dag, cfg, **kwargs)` adds lifecycle tasks to an existing Airflow DAG.
`cfg` accepts a configuration model or a dictionary validated as that model.
Construction requires an active DAG context for internally created tasks.

`SupervisorSSH(dag, cfg, host=None, port=None, **kwargs)` adds the same lifecycle
with SSH operators for remote configuration and daemon commands. Program
operations and checks use XML-RPC. A supplied `Host` overrides the SSH target
and XML-RPC host; a supplied `Port` overrides the supervisord listen port. A
host’s pool is used when `cfg.pool` is unset. `command_prefix` can also be passed
as a constructor keyword.

`SupervisorTaskArgs` contains `cfg` and inherited Airflow task arguments.
`SupervisorSSHTaskArgs` adds `host` and `port`, accepting `Host`/`Port` models,
queries of kind `select`, or callables and their import paths. `SupervisorTask`
and `SupervisorSSHTask` resolve their default `operator` to the corresponding
lifecycle class.

Resolved SSH host and port values are applied to a copy of `cfg` before rendering;
the nested HTTP server port matches the selected port. Shared input configurations
are unchanged. Callables that cannot resolve during loading retain runtime resolution.

The `SupervisorOperator`, `SupervisorOperatorArgs`, `SupervisorSSHOperator`, and
`SupervisorSSHOperatorArgs` names are aliases for the corresponding task models.

### DAG constraints and boundaries

Both lifecycle classes set `catchup=False` and `max_active_runs=1` on their DAG.
They leave `max_active_tasks` unchanged. If the DAG holds several lifecycles,
set it to at least the number of lifecycles: each `check-programs` sensor holds
a task slot while it runs.
Generated task IDs, control group IDs, and control Variables use the lifecycle’s
`task_id` as their prefix, e.g. `<task_id>-check-programs`. `task_id` defaults to the
DAG ID. Task models pass their key as `task_id`, so a DAG can hold several
lifecycles, such as one per host.

The exposed boundaries are `configure_supervisor`, `start_supervisor`,
`start_programs`, `check_programs`, `restart_programs`, `stop_programs`,
`stop_supervisor`, and `unconfigure_supervisor`. Dependency operators connect
upstream tasks to configuration and downstream tasks to unconfiguration.
`supervisor_client` returns an XML-RPC client for the lifecycle’s configuration.

Stop and cleanup steps follow the successful monitoring branch. They are not a
general failure finalizer. With `cleanup=False`, unconfiguration is a skipped
task. With `stop_on_exit=False`, both program stop and unconfiguration are
skipped, and the default downstream trigger rules skip daemon shutdown.

## Configuration models

`SupervisorAirflowConfiguration` extends the re-exported
`SupervisorConvenienceConfiguration`. `SupervisorSSHAirflowConfiguration`
extends it with SSH settings.

### Supervisor fields

| Field                        | Default                     | Meaning                                                                          |
|------------------------------|-----------------------------|----------------------------------------------------------------------------------|
| `program`                    | Required                    | Mapping of program names to `ProgramConfiguration` models.                       |
| `working_dir`                | Derived temporary directory | Instance directory on the worker or SSH host.                                    |
| `config_path`                | `supervisord.conf`          | Configuration path resolved under `working_dir`.                                 |
| `host`                       | `localhost`                 | Host used by the XML-RPC client.                                                 |
| `port`                       | `*:9001`                    | Supervisord HTTP/XML-RPC listen address. Integer ports normalize to `*:<port>`.  |
| `username`, `password`       | `None`                      | Supervisord HTTP/XML-RPC credentials.                                            |
| `protocol`                   | `http`                      | XML-RPC protocol; client ports 80 and 443 select HTTP and HTTPS respectively.    |
| `rpcpath`                    | `/RPC2`                     | XML-RPC request path.                                                            |
| `startsecs`                  | `1`                         | Required startup duration, applied to all programs. `0` permits immediate exits. |
| `startretries`               | `None`                      | Startup retries; when set, overrides each program’s value.                       |
| `exitcodes`                  | `[0]`                       | Accepted program exit statuses, applied to all programs.                         |
| `stopsignal`                 | `TERM`                      | Stop signal, applied to all programs.                                            |
| `stopwaitsecs`               | `30`                        | Wait before forced termination.                                                  |
| `stopasgroup`, `killasgroup` | `True`                      | Stop and kill the process group.                                                 |
| `command_timeout`            | `60`                        | Convenience-command timeout in seconds.                                          |

The convenience model forces program `autostart=False` and `autorestart=False`.
Program stdout and stderr files are `<working_dir>/<program>/output.log` and
`error.log`. The daemon log and PID file default to `supervisord.log` and
`supervisord.pid` in the working directory. Serialized configuration is stored
as `pydantic.json`; cleanup removes the working directory, including logs.

### Monitoring and lifecycle fields

`preset` selects defaults before explicit input values are validated. It accepts
`always_on`, `daily`, `half_day`, or `None` (the default). Both local and SSH
configuration models support it. Explicit values, including `False` and `None`,
override preset values. Omitting `preset` preserves the ordinary field defaults.

| Setting                | `always_on`   | `daily`    | `half_day`   |
|------------------------|---------------|------------|--------------|
| `runtime`              | 7 days        | 1 day      | 12 hours     |
| `endtime`              | `None`        | `None`     | `20:00:00`   |
| `maxretrigger`         | `None`        | `None`     | `10`         |
| `check_interval`       | 30 seconds    | 30 seconds | 30 seconds   |
| `check_timeout`        | 8 hours       | 8 hours    | 8 hours      |
| `stop_on_exit`         | `False`       | `True`     | `True`       |
| `cleanup`              | `False`       | `True`     | `False`      |
| `restart_on_initial`   | `True`        | `False`    | `False`      |
| `restart_on_retrigger` | `False`       | `False`    | `False`      |

Presets do not set the DAG schedule. Runtime uses `reference_date`; the half-day
cutoff uses the DAG timezone. Stop and cleanup follow the successful lifecycle
branch, as described above.

| Field                  | Default             | Meaning                                                                                                |
|------------------------|---------------------|--------------------------------------------------------------------------------------------------------|
| `check_interval`       | 5 seconds           | Polling interval for the `airflow-ha` sensor.                                                          |
| `check_timeout`        | 8 hours             | Sensor timeout.                                                                                        |
| `forward_logs`         | `True`              | Forwards workload stdout and stderr through the Airflow task logger.                                   |
| `log_chunk_size`       | `65536`             | Byte budget per stream per poll; `1`–`1048576`, plus up to 3 bytes for a UTF-8 boundary.               |
| `runtime`              | `None`              | Monitoring end condition relative to `reference_date`.                                                 |
| `endtime`              | `None`              | Time-of-day end condition passed to `airflow-ha`.                                                      |
| `maxretrigger`         | `None`              | Retrigger limit passed to `airflow-ha`.                                                                |
| `maxfailures`          | `None`              | Stops retriggering after this many failed checks within `failurewindow`.                               |
| `failurewindow`        | `None`              | Age limit for failures counted by `maxfailures`; `None` counts the whole retrigger chain.              |
| `downtime`             | `[]`                | `airflow-pydantic` `Downtime` windows; failures during them are not counted and do not alert.          |
| `reference_date`       | `data_interval_end` | Reference for end conditions; also accepts `start_date` or `logical_date`.                             |
| `pool`                 | `None`              | Airflow pool name or `airflow-pydantic` `Pool`.                                                        |
| `stop_on_exit`         | `True`              | Enables program stop on the success path.                                                              |
| `cleanup`              | `True`              | Enables directory removal when `stop_on_exit` is also true.                                            |
| `restart_on_initial`   | `False`             | Restarts existing programs on an initial Airflow run.                                                  |
| `restart_on_retrigger` | `False`             | Restarts programs in the startup step on retriggered runs; takes precedence over `restart_on_initial`. |

Duration fields accept Python `timedelta` values or numeric seconds and duration
strings in YAML. These fields are passed to `HighAvailabilityOperator` as
`poke_interval`, `timeout`, `runtime`, `endtime`, `maxretrigger`,
`reference_date`, `maxfailures`, `failurewindow`, and `downtime`. The sensor uses
`mode="poke"`. `SupervisorSSH` adds the balancer host’s `downtime` windows to the
configuration’s.

### SSH fields

| Field               | Default      | Meaning                                                                                             |
|---------------------|--------------|-----------------------------------------------------------------------------------------------------|
| `command_prefix`    | Empty string | Shell commands prepended to remote lifecycle commands.                                              |
| `ssh_operator_args` | `None`       | `airflow-pydantic` `SSHOperatorArgs`, including `ssh_conn_id`, `remote_host`, and command timeouts. |
| `local_or_remote`   | `remote`     | Overrides the local model’s `local` default.                                                        |

`ssh_operator_args.ssh_conn_id` selects an Airflow SSH connection. Its port is
the SSH port; `cfg.port` remains the supervisord listen port. `cfg.host` sets the
XML-RPC target and does not by itself select an SSH connection.

`load_airflow_config` aliases `SupervisorAirflowConfiguration.load`.
`load_airflow_ssh_config` aliases `SupervisorSSHAirflowConfiguration.load`.
These load supervisor configuration models. The `airflow_config.load_config`
function loads a collection of declarative DAGs; the
[how-to guides](how-to.html.md) show that workflow.

## Health checks and diagnostics

`check_supervisor_health(cfg, require_running=True, supervisor_client=None, **context)`
checks an existing instance without configuration, startup, stop, or cleanup.
`cfg` accepts `SupervisorAirflowConfiguration` or a dictionary validated as that
model. `supervisor_client` optionally supplies the XML-RPC client.

With `require_running=True`, every workload must be `STARTING` or `RUNNING`.
With `False`, the configured exit codes and successful completion states are
accepted. Unhealthy, empty, and unreachable instances raise `AirflowException`.
A successful result contains `host`, `healthy`, and a `processes` summary.
Event listeners are excluded from workload health and completion checks.

`supervisor_process_status` XCom contains process `name`, `group`, `state`,
`exitstatus`, `spawnerr`, and `pid`. `supervisor_failure` stores the last unhealthy
process snapshot. `supervisor_log_offsets` stores byte cursors and the run ID;
log contents are written to task logs rather than XCom. Final drains read at
most 16 chunks per stream. The [observability guide](observability.html.md) provides
Python and YAML configurations.

## Generated API

| [`Supervisor`](_build/airflow_supervisor.Supervisor.html.md#airflow_supervisor.Supervisor)(dag, cfg, \*\*kwargs)                                                |                                                                             |
|-----------------------------------------------------------------------------------------------------------------------------------------------------------------|-----------------------------------------------------------------------------|
| [`SupervisorSSH`](_build/airflow_supervisor.SupervisorSSH.html.md#airflow_supervisor.SupervisorSSH)(dag, cfg[, host, port])                                     |                                                                             |
| [`SupervisorAirflowConfiguration`](_build/airflow_supervisor.SupervisorAirflowConfiguration.html.md#airflow_supervisor.SupervisorAirflowConfiguration)          | Settings that MUST be set when running in airflow                           |
| [`SupervisorSSHAirflowConfiguration`](_build/airflow_supervisor.SupervisorSSHAirflowConfiguration.html.md#airflow_supervisor.SupervisorSSHAirflowConfiguration) |                                                                             |
| [`SupervisorTask`](_build/airflow_supervisor.SupervisorTask.html.md#airflow_supervisor.SupervisorTask)                                                          |                                                                             |
| [`SupervisorTaskArgs`](_build/airflow_supervisor.SupervisorTaskArgs.html.md#airflow_supervisor.SupervisorTaskArgs)                                              |                                                                             |
| [`SupervisorSSHTask`](_build/airflow_supervisor.SupervisorSSHTask.html.md#airflow_supervisor.SupervisorSSHTask)                                                 |                                                                             |
| [`SupervisorSSHTaskArgs`](_build/airflow_supervisor.SupervisorSSHTaskArgs.html.md#airflow_supervisor.SupervisorSSHTaskArgs)                                     |                                                                             |
| [`load_airflow_config`](_build/airflow_supervisor.load_airflow_config.html.md#airflow_supervisor.load_airflow_config)([config_dir, ...])                        |                                                                             |
| [`load_airflow_ssh_config`](_build/airflow_supervisor.load_airflow_ssh_config.html.md#airflow_supervisor.load_airflow_ssh_config)([config_dir, ...])            |                                                                             |
| [`check_supervisor_health`](_build/airflow_supervisor.check_supervisor_health.html.md#airflow_supervisor.check_supervisor_health)(cfg[, ...])                   | Check an existing instance without starting, stopping, or reconfiguring it. |

### Re-exported supervisor models

| [`SupervisorConfiguration`](_build/airflow_supervisor.SupervisorConfiguration.html.md#airflow_supervisor.SupervisorConfiguration)                                  |                                                                                                                    |
|--------------------------------------------------------------------------------------------------------------------------------------------------------------------|--------------------------------------------------------------------------------------------------------------------|
| [`SupervisorConvenienceConfiguration`](_build/airflow_supervisor.SupervisorConvenienceConfiguration.html.md#airflow_supervisor.SupervisorConvenienceConfiguration) | Convenience layer, settings that MUST be set when running via convenience API                                      |
| [`ProgramConfiguration`](_build/airflow_supervisor.ProgramConfiguration.html.md#airflow_supervisor.ProgramConfiguration)                                           |                                                                                                                    |
| [`SupervisorRemoteXMLRPCClient`](_build/airflow_supervisor.SupervisorRemoteXMLRPCClient.html.md#airflow_supervisor.SupervisorRemoteXMLRPCClient)(cfg)              | A light wrapper over the supervisor xmlrpc api: [http://supervisord.org/api.html](http://supervisord.org/api.html) |
| [`ProcessInfo`](_build/airflow_supervisor.ProcessInfo.html.md#airflow_supervisor.ProcessInfo)                                                                      |                                                                                                                    |
