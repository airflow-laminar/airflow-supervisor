from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock

from airflow_pydantic import Downtime, Host

from airflow_supervisor import SupervisorSSH, SupervisorSSHAirflowConfiguration, SupervisorSSHTask

ALWAYS = Downtime(cron="* * * * *", duration=timedelta(hours=1))
WEEKLY = Downtime(cron="5 5 * * 6", duration=timedelta(minutes=30), timezone="America/New_York")


def _cfg(tmp_path, **kwargs):
    return SupervisorSSHAirflowConfiguration(working_dir=tmp_path, program={"svc": {"command": "sleep 1"}}, **kwargs)


def test_host_downtime_and_failure_limits_reach_the_check(tmp_path, has_airflow):
    from airflow.models import DAG

    dag = DAG(dag_id="limits", default_args={}, schedule=None)
    cfg = _cfg(tmp_path, maxfailures=3, failurewindow=timedelta(hours=1), downtime=[WEEKLY])
    supervisor = SupervisorSSH(dag=dag, cfg=cfg, host=Host(name="host-a", downtime=[WEEKLY, ALWAYS]), task_id="service")
    check = supervisor.check_programs
    assert check._maxfailures == 3
    assert check._failurewindow == timedelta(hours=1)
    assert check._downtime == [WEEKLY, ALWAYS]


def test_failed_configure_during_downtime_retriggers_without_alerting(tmp_path, has_airflow):
    from airflow.models import DAG
    from airflow_ha import SUPPRESS_ALERT_XCOM_KEY

    dag = DAG(dag_id="rebooting", default_args={}, schedule=None)
    supervisor = SupervisorSSH(
        dag=dag, cfg=_cfg(tmp_path, maxfailures=1), host=Host(name="host-a", downtime=[ALWAYS]), task_id="service"
    )
    # configure-supervisor failed over SSH, so the check never stored a result.
    values = {}
    task_instance = MagicMock()
    task_instance.xcom_push.side_effect = lambda key, value: values.update({key: value})
    task_instance.xcom_pull.side_effect = lambda key, task_ids: values.get(key)
    context = {
        "task_instance": task_instance,
        "ti": task_instance,
        "dag_run": SimpleNamespace(conf={}, data_interval_end=datetime.now(tz=UTC)),
        "params": {},
    }
    check = supervisor.check_programs
    assert check.decide_task.python_callable(**context) == check.retrigger_fail.task_id
    assert values[SUPPRESS_ALERT_XCOM_KEY]["reason"] == "downtime"
    assert values["service-check-programs-failures"] == []


def test_rendered_dag_keeps_host_downtime(tmp_path, has_airflow):
    from airflow_config import Configuration
    from airflow_pydantic.migration import _airflow_3

    task = SupervisorSSHTask(
        task_id="service", cfg=_cfg(tmp_path, maxfailures=2), host=Host(name="host-a.example.com", downtime=[WEEKLY])
    )
    config = Configuration(dags={"render-downtime": {"dag_id": "render-downtime", "tasks": {"service": task}}})
    source = config.dags["render-downtime"].render(airflow_major_version=3 if _airflow_3() else 2)
    namespace = {}
    exec(compile(source, "downtime.py", "exec"), namespace)  # noqa: S102
    check = namespace["dag"].get_task("service-check-programs")
    assert check._downtime == [WEEKLY]
    assert check._maxfailures == 2
