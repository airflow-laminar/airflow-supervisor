import json
from copy import deepcopy
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

pytest.importorskip("airflow")

from airflow.models.dag import DAG
from supervisor_pydantic import SupervisorRemoteXMLRPCClient

from airflow_supervisor import Supervisor, SupervisorAirflowConfiguration
from airflow_supervisor.airflow import programs

START = datetime(2026, 12, 4, 22, 12, tzinfo=UTC)


class TaskInstance:
    task_id = "check"
    run_id = "next"

    def __init__(self, values=None):
        self.values = values or {}

    def xcom_pull(self, task_ids=(), key="return_value", **kwargs):
        if isinstance(task_ids, str):
            return self.values.get((task_ids, key))
        return [self.values.get((task_id, key)) for task_id in task_ids]


def supervisors(tmp_path, monkeypatch, lifecycle):
    monkeypatch.setattr(programs, "_variable_get", lambda key: {})
    cfg = SupervisorAirflowConfiguration(
        working_dir=tmp_path,
        program={"app": {"command": "sleep 100"}},
        program_lifecycle={} if lifecycle else None,
    )
    dag = DAG(dag_id="pair", schedule=None)
    client = Mock(spec=SupervisorRemoteXMLRPCClient)
    return [Supervisor(dag, cfg, task_id=name, xmlrpc_client=client) for name in ("a", "b")]


@pytest.fixture(params=[False, True], ids=["programs", "lifecycle"])
def pair(request, tmp_path, monkeypatch):
    return supervisors(tmp_path, monkeypatch, request.param)


def triggers(pair):
    return [trigger for s in pair for trigger in (s.check_programs.retrigger_pass, s.check_programs.retrigger_fail)]


def render(trigger, conf=None, values=None, start=START):
    trigger = deepcopy(trigger)
    trigger.render_template_fields(
        {"dag_run": SimpleNamespace(conf=conf or {}, start_date=start), "ti": TaskInstance(values)}
    )
    return trigger


def next_run(conf):
    return {"dag_run": SimpleNamespace(conf=conf), "ti": TaskInstance()}


def test_supervisors_in_one_dag_create_one_next_run(pair):
    assert len({render(trigger).trigger_run_id for trigger in triggers(pair)}) == 1
    later = datetime(2026, 12, 5, 6, 15, tzinfo=UTC)
    assert render(triggers(pair)[0]).trigger_run_id != render(triggers(pair)[0], start=later).trigger_run_id


def test_failed_retrigger_still_fails_when_peer_created_next_run(pair):
    for s in pair:
        assert s.check_programs.retrigger_pass.skip_when_already_exists
        assert not s.check_programs.retrigger_fail.skip_when_already_exists


def test_next_run_continues_every_supervisor_chain(pair):
    conf = {f"{s.check_programs.task_id}-retrigger": "3" for s in pair}
    for trigger in triggers(pair):
        rendered = render(trigger, conf).conf
        for s in pair:
            assert s.check_programs.get_retrigger_count(**next_run(rendered)) == 4
            assert not s.check_programs.is_initial_run(**next_run(rendered))


def test_next_run_keeps_each_supervisors_log_cursors(pair):
    a, b = pair
    values = {
        (s.check_programs.task_id, "supervisor_log_offsets"): {"offsets": {"app:app:stdout": offset}}
        for s, offset in ((a, 10), (b, 20))
    }
    rendered = render(a.check_programs.retrigger_pass, values=values).conf
    for s, offset in ((a, 10), (b, 20)):
        s._log_forwarder._load(next_run(rendered))
        assert s._log_forwarder.offsets == {"app:app:stdout": offset}


def test_next_run_keeps_each_supervisors_program_state(tmp_path, monkeypatch):
    a, b = supervisors(tmp_path, monkeypatch, lifecycle=True)
    values = {
        (s.check_programs.task_id, "supervisor_program_state"): {"app": {"failures": failures}}
        for s, failures in ((a, 1), (b, 2))
    }
    rendered = render(b.check_programs.retrigger_fail, values=values).conf
    for s, failures in ((a, 1), (b, 2)):
        assert s._program_lifecycle._load("app", next_run(rendered))["failures"] == failures


def test_runs_queued_before_upgrade_resume_shared_conf(tmp_path, monkeypatch):
    a = supervisors(tmp_path, monkeypatch, lifecycle=True)[0]
    conf = {
        "supervisor_log_offsets": json.dumps({"offsets": {"app:app:stdout": 5}}),
        "supervisor_program_state": json.dumps({"app": {"failures": 2}}),
    }
    a._log_forwarder._load(next_run(conf))
    assert a._log_forwarder.offsets == {"app:app:stdout": 5}
    assert a._program_lifecycle._load("app", next_run(conf))["failures"] == 2
