import json
from base64 import b64encode
from datetime import UTC, datetime, timedelta
from threading import Thread
from unittest.mock import Mock, patch
from xmlrpc.server import SimpleXMLRPCRequestHandler, SimpleXMLRPCServer

import pytest
from hydra.utils import instantiate
from omegaconf import OmegaConf
from supervisor_pydantic import ProcessInfo

from airflow_supervisor import SupervisorViewerConfiguration, collect_supervisor_status
from airflow_supervisor.airflow.viewer import InstanceObservation, SupervisorSnapshot
from airflow_supervisor.ui.viewer import load_snapshot, render_viewer


def process(state=20):
    return ProcessInfo(
        name="worker",
        group="service",
        state=state,
        description="test",
        start=0,
        stop=0,
        now=0,
        exitstatus=0,
        logfile="",
        stdout_logfile="",
        stderr_logfile="",
        pid=123 if state == 20 else 0,
    )


@pytest.fixture
def storage():
    values = {}
    with (
        patch("airflow_supervisor.airflow.viewer._variable_get", side_effect=lambda key: values.get(key)),
        patch("airflow_supervisor.airflow.viewer._variable_set", side_effect=values.__setitem__),
    ):
        yield values


def test_collection_isolates_failures_preserves_last_observation_and_hides_credentials(storage):
    cfg = SupervisorViewerConfiguration(
        instances={
            name: {
                "cfg": {
                    "host": host,
                    "port": f"*:{port}",
                    "program": {},
                    "username": "rpc-user",
                    "password": "rpc-secret",
                }
            }
            for name, host, port in [
                ("host-a/main", "host-a", 9001),
                ("host-a/other", "host-a", 9011),
                ("host-b/main", "host-b", 9001),
            ]
        }
    )
    from airflow_supervisor.config.viewer import SupervisorViewerControl

    control = SupervisorViewerControl(dag_id="service", run_id="manual__service", programs=["service"])
    cfg.instances["host-a/main"].control = control
    clients = {
        port: Mock(_rpcurl=f"http://localhost:{port}/RPC2", getAllProcessInfo=Mock(return_value=[process()]))
        for port in [9001, 9011]
    }
    with patch(
        "airflow_supervisor.airflow.viewer.SupervisorRemoteXMLRPCClient",
        side_effect=lambda cfg: clients[int(cfg.port.rsplit(":", 1)[-1])],
    ):
        assert all(collect_supervisor_status(cfg).values())
        before = storage[cfg.variable_key]["instances"][1]
        clients[9011].getAllProcessInfo.side_effect = OSError("rpc-user:rpc-secret@host-a")
        result = collect_supervisor_status(cfg)
    assert result == {"host-a/main": True, "host-a/other": False, "host-b/main": True}
    snapshot = SupervisorSnapshot.model_validate(storage[cfg.variable_key])
    assert snapshot.instances[0].control == control
    html = render_viewer(snapshot)
    assert html.count('data-control-dag="service"') == 1
    assert 'data-action="stop" data-program="service"' in html
    failed = snapshot.instances[1]
    assert failed.observed_at is not None
    assert failed.observed_at.isoformat().replace("+00:00", "Z") == before["observed_at"]
    assert failed.processes[0].pid == 123
    assert failed.error == "XML-RPC request failed (OSError)"
    assert "rpc-secret" not in json.dumps(storage) and "rpc-user" not in json.dumps(storage)
    assert clients[9001].getAllProcessInfo.call_count == 4


def test_changed_endpoint_does_not_retain_previous_processes(storage):
    cfg = SupervisorViewerConfiguration(instances={"one": {"cfg": {"host": "old", "program": {}}}})
    client = Mock(_rpcurl="http://localhost:9001/RPC2", getAllProcessInfo=Mock(return_value=[process()]))
    with patch("airflow_supervisor.airflow.viewer.SupervisorRemoteXMLRPCClient", return_value=client):
        collect_supervisor_status(cfg)
        cfg.instances["one"].cfg.host = "replacement"
        client.getAllProcessInfo.side_effect = TimeoutError()
        collect_supervisor_status(cfg)
    value = storage[cfg.variable_key]["instances"][0]
    assert not value["processes"] and value["observed_at"] is None


@pytest.mark.parametrize("use_variable", [False, True])
def test_real_xmlrpc_probe_isolates_malformed_responses_and_only_reads_processes(storage, use_variable):
    calls = []
    password = "p@ss:/#%" if use_variable else "secret"
    auth = b64encode(f"reader:{password}".encode()).decode()

    class Handler(SimpleXMLRPCRequestHandler):
        def do_POST(self):
            assert self.headers["Authorization"] == f"Basic {auth}"
            if self.path == "/not-xml":
                self.rfile.read(int(self.headers["Content-Length"]))
                self.send_response(200)
                self.send_header("Content-Length", "7")
                self.end_headers()
                self.wfile.write(b"not XML")
                return
            super().do_POST()

    with SimpleXMLRPCServer(("127.0.0.1", 0), requestHandler=Handler, logRequests=False) as server:

        def inspect():
            calls.append("getAllProcessInfo")
            data = process(0).model_dump(mode="json")
            data.update(start=0, stop=0, now=0)
            return [data]

        server.register_function(inspect, "supervisor.getAllProcessInfo")
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            cfg = SupervisorViewerConfiguration(
                instances={
                    "live": {
                        "cfg": {
                            "host": "127.0.0.1",
                            "port": f"*:{server.server_address[1]}",
                            "username": "reader",
                            "password": "secret",
                            "program": {},
                        }
                    }
                }
            )
            if use_variable:
                storage["test-access"] = {"username": "reader", "password": password}
                cfg.instances["live"].credentials_variable = "test-access"
            malformed = cfg.instances["live"].model_copy(deep=True)
            malformed.cfg.rpcpath = "/not-xml"
            cfg.instances["malformed"] = malformed
            assert collect_supervisor_status(cfg) == {"live": True, "malformed": False}
        finally:
            server.shutdown()
            thread.join()
    assert password not in json.dumps(storage[cfg.variable_key])
    assert "test-access" not in json.dumps(storage[cfg.variable_key])
    assert calls == ["getAllProcessInfo"]
    assert storage[cfg.variable_key]["instances"][0]["processes"][0]["state"] == 0
    assert storage[cfg.variable_key]["instances"][1]["error"] == "XML-RPC request failed (ExpatError)"


def test_bad_credentials_variable_does_not_probe_or_interrupt_other_instances(storage):
    cfg = SupervisorViewerConfiguration(
        instances={
            "private": {
                "cfg": {"host": "private", "program": {}},
                "credentials_variable": "missing-or-invalid",
            },
            "public": {"cfg": {"host": "public", "program": {}}},
        },
    )
    storage["missing-or-invalid"] = {"password": "never-exposed"}
    client = Mock(_rpcurl="http://localhost:9001/RPC2", getAllProcessInfo=Mock(return_value=[process()]))
    with patch("airflow_supervisor.airflow.viewer.SupervisorRemoteXMLRPCClient", return_value=client) as rpc:
        assert collect_supervisor_status(cfg) == {"private": False, "public": True}
    rpc.assert_called_once_with(cfg.instances["public"].cfg)
    snapshot = SupervisorSnapshot.model_validate(storage[cfg.variable_key])
    assert "configured Airflow Variable" in (snapshot.instances[0].error or "")
    assert "never-exposed" not in json.dumps(storage[cfg.variable_key])


def test_timeout_is_bounded_and_does_not_block_another_instance(storage):
    import socket

    with socket.socket() as stalled:
        stalled.bind(("127.0.0.1", 0))
        stalled.listen()
        cfg = SupervisorViewerConfiguration(
            timeout=0.05,
            instances={
                "stalled": {"cfg": {"host": "127.0.0.1", "port": f"*:{stalled.getsockname()[1]}", "program": {}}},
                "refused": {"cfg": {"host": "127.0.0.1", "port": "*:1", "program": {}}},
            },
        )
        assert collect_supervisor_status(cfg) == {"stalled": False, "refused": False}
    errors = [value["error"] for value in storage[cfg.variable_key]["instances"]]
    assert "TimeoutError" in errors[0] and "ConnectionRefusedError" in errors[1]


def test_render_distinguishes_stopped_unreachable_and_stale_and_escapes_text():
    now = datetime.now(UTC)
    snapshot = SupervisorSnapshot(
        collected_at=now,
        max_age=120,
        instances=[
            InstanceObservation(
                instance_id="host-a/main",
                host="host-a",
                port=9001,
                attempted_at=now,
                observed_at=now,
                reachable=True,
                processes=[process(0), process(10), process(20)],
                web_url="https://supervisor.example/instance/",
                run_url="https://airflow.example/dags/service/runs/manual__example",
                log_url="https://airflow.example/dags/service/grid?tab=logs",
            ),
            InstanceObservation(
                instance_id="host-a/other",
                host="host-a",
                port=9011,
                attempted_at=now,
                observed_at=now - timedelta(minutes=5),
                error="<script>bad</script>",
                processes=[process()],
            ),
            InstanceObservation(
                instance_id="host-b/main",
                host="host-b",
                port=9001,
                attempted_at=now - timedelta(minutes=5),
                observed_at=now - timedelta(minutes=5),
                reachable=True,
                processes=[process()],
            ),
        ],
    )
    html = render_viewer(snapshot)
    assert "STOPPED" in html and "UNREACHABLE" in html and "STALE" in html
    assert "Process states below are from the last successful observation" in html
    assert "<script>bad</script>" not in html and "&lt;script&gt;bad&lt;/script&gt;" in html
    assert '<a href="https://supervisor.example/instance/">Supervisor</a>' in html
    assert '<a href="https://airflow.example/dags/service/runs/manual__example">Airflow run</a>' in html
    assert '<a href="https://airflow.example/dags/service/grid?tab=logs">Airflow logs</a>' in html
    assert "1/3 processes running" in html and "1 starting" in html
    assert "1/1 processes running (last observed)" in html
    assert '<details data-instance="host-a/main">' in html
    assert "No Airflow links configured" in html
    assert "No observations yet" in render_viewer(None)


def test_airflow_config_can_build_collection_task():
    from airflow_config import Configuration

    cfg = instantiate(
        OmegaConf.create(
            {
                "_target_": "airflow_config.Configuration",
                "dags": {
                    "supervisor-observations": {
                        "dag_id": "supervisor-observations",
                        "tasks": {
                            "collect": {
                                "task_id": "collect",
                                "_target_": "airflow_pydantic.PythonTask",
                                "python_callable": "airflow_supervisor.collect_supervisor_status",
                                "op_kwargs": {
                                    "cfg": {
                                        "_target_": "airflow_supervisor.SupervisorViewerConfiguration",
                                        "instances": {
                                            "one": {
                                                "cfg": {"host": "host-a", "program": {}},
                                                "credentials_variable": "supervisor-access",
                                                "web_url": "https://supervisor.example/",
                                            },
                                            "inline": {"cfg": {"host": "host-b", "program": {}, "password": "demo"}},
                                        },
                                    }
                                },
                            }
                        },
                    }
                },
            }
        )
    )
    assert isinstance(cfg, Configuration)
    task = cfg.dags["supervisor-observations"].tasks["collect"]
    assert isinstance(task.op_kwargs["cfg"], SupervisorViewerConfiguration)
    arguments = task.model_dump(exclude_unset=True)["op_kwargs"]["cfg"]
    assert arguments["instances"]["inline"]["cfg"]["password"] == "demo"
    instances = SupervisorViewerConfiguration.model_validate(arguments).instances
    password = instances["inline"].cfg.password
    assert password is not None and password.get_secret_value() == "demo"
    instance = instances["one"]
    assert instance.credentials_variable == "supervisor-access"
    assert instance.cfg.password is None
    assert str(instance.web_url) == "https://supervisor.example/"
    assert "collect_supervisor_status" in cfg.dags["supervisor-observations"].render()


def test_view_reads_selected_metadata_snapshot_without_contacting_instances(has_airflow, monkeypatch):
    now = datetime.now(UTC)
    snapshot = SupervisorSnapshot(
        collected_at=now,
        max_age=120,
        instances=[
            InstanceObservation(
                instance_id="selected",
                host="host-a",
                port=9001,
                attempted_at=now,
                observed_at=now,
                reachable=True,
                processes=[process(0)],
            )
        ],
    )
    monkeypatch.setenv("AIRFLOW_SUPERVISOR_SNAPSHOT_KEY", "selected-snapshot")
    with (
        patch(
            "airflow.models.Variable.get",
            side_effect=lambda key, **kwargs: {"selected-snapshot": snapshot.model_dump(mode="json")}.get(key),
        ) as read,
        patch("airflow_supervisor.airflow.viewer.SupervisorRemoteXMLRPCClient") as rpc,
    ):
        html = render_viewer(load_snapshot())
        assert "selected" in html and "STOPPED" in html
        read.assert_called_once_with("selected-snapshot", default_var=None, deserialize_json=True)
        monkeypatch.delenv("AIRFLOW_SUPERVISOR_SNAPSHOT_KEY")
        assert "No observations yet" in render_viewer(load_snapshot())
        rpc.assert_not_called()


def test_airflow_view_requires_authentication_and_dag_edit_access(has_airflow):
    from airflow_pydantic.migration import _airflow_3

    from airflow_supervisor.ui import airflow as plugin

    payload = {
        "instance_id": "one",
        "run_id": "manual__service",
        "task_id": None,
        "action": "stop",
        "program": "worker",
    }
    with patch.object(plugin, "load_snapshot", return_value=None) as load:
        if _airflow_3():
            from fastapi.params import Depends
            from fastapi.testclient import TestClient

            api_app = plugin.app
            client = TestClient(api_app)
            assert client.get("/").status_code == 401
            path = "/control/service"
            headers = {"Origin": "http://testserver"}
            assert client.post(path, json=payload, headers=headers).status_code == 401
            load.assert_not_called()
            route_dependency = api_app.router.dependencies[0]
            assert isinstance(route_dependency, Depends)
            dependency = route_dependency.dependency
            assert dependency is not None
            api_app.dependency_overrides[dependency] = lambda: None
            try:
                api_app.dependency_overrides[plugin.get_user] = lambda: Mock(
                    get_id=lambda: "42", get_name=lambda: "Operator"
                )
                manager = Mock(is_authorized_dag=Mock(return_value=False))
                with (
                    patch("airflow.api_fastapi.core_api.security.get_auth_manager", return_value=manager),
                    patch("airflow.models.DagModel.get_team_name", return_value=None),
                    patch.object(plugin, "queue_control", return_value=(202, "Queued")) as queue,
                ):
                    assert client.post(path, json=payload, headers=headers).status_code == 403
                    queue.assert_not_called()
                    assert manager.is_authorized_dag.call_args.kwargs["details"].id == "service"
                    manager.is_authorized_dag.return_value = True
                    assert client.post(path, json=payload).status_code == 403
                    queue.assert_not_called()
                    assert client.post(path, json=payload, headers=headers).status_code == 202
                    assert queue.call_args.args[2].model_dump() == payload
                    assert queue.call_args.args[3:] == ("42", "Operator")
                response = client.get("/")
                assert client.post("/").status_code == 405
                assert client.post("/stop").status_code == 404
            finally:
                api_app.dependency_overrides.clear()
        else:
            from flask import Flask

            flask_app = Flask(__name__)
            flask_app.secret_key = "test-session-key"
            flask_app.register_blueprint(plugin.bp)
            client = flask_app.test_client()
            manager = Mock(
                is_authorized_view=Mock(return_value=False),
                is_logged_in=Mock(return_value=False),
                get_url_login=Mock(return_value="/login"),
            )
            with (
                patch("airflow.www.auth.get_auth_manager", return_value=manager),
                patch.object(plugin, "get_auth_manager", return_value=manager),
                patch("airflow.www.auth.render_template", return_value="Forbidden"),
            ):
                assert client.get("/airflow-supervisor/").status_code == 302
                load.assert_not_called()
                manager.is_authorized_view.return_value = True
                response = client.get("/airflow-supervisor/")
                assert client.post("/airflow-supervisor/").status_code == 405
                assert client.post("/airflow-supervisor/stop").status_code == 404
                manager.is_logged_in.return_value = True
                manager.is_authorized_dag.return_value = False
                endpoint = "/airflow-supervisor/control/service"
                headers = {"Origin": "http://localhost"}
                with patch.object(plugin, "queue_control", return_value=(202, "Queued")) as queue:
                    blocked = client.post(endpoint, json=payload, headers=headers)
                    assert blocked.status_code == 403
                    queue.assert_not_called()
                    manager.is_authorized_dag.return_value = True
                    assert client.post(endpoint, json=payload).status_code == 403
                    invalid = client.post(endpoint, json={**payload, "action": "unknown"}, headers=headers)
                    assert invalid.status_code == 422
                    queue.assert_not_called()
                    assert client.post(endpoint, json=payload, headers=headers).status_code == 202
                    assert queue.call_args.args[2].model_dump() == payload
        assert response.status_code == 200
        assert response.headers["Cache-Control"] == "no-store"
        assert "No observations yet" in response.text


def test_queue_control_clears_only_the_selected_branch(has_airflow):
    from contextlib import nullcontext

    from airflow.utils.state import DagRunState, TaskInstanceState

    from airflow_supervisor.ui import control

    now = datetime.now(UTC)
    snapshot = SupervisorSnapshot(
        collected_at=now,
        max_age=120,
        instances=[
            InstanceObservation(
                instance_id="worker",
                host="host-a",
                port=9001,
                attempted_at=now,
                control={"dag_id": "service", "run_id": "manual__service", "programs": ["worker"]},
            )
        ],
    )
    operation = control.ControlRequest(instance_id="worker", run_id="manual__service", action="stop", program="worker")
    skipped = TaskInstanceState.SKIPPED
    guard = Mock(task_id="service-control-stop-worker.trigger", state=skipped)
    stop = Mock(task_id="service-control-stop-worker.stop", state=skipped)
    restart = Mock(task_id="service-control-restart-worker.restart", state=skipped)
    session = Mock()
    session.scalar.return_value = Mock(state=DagRunState.SUCCESS)
    session.get.return_value = Mock(is_paused=False, get_is_active=Mock(return_value=True))
    session.scalars.return_value = [guard, stop, restart]
    with (
        patch.object(control, "create_session", return_value=nullcontext(session)) as create,
        patch.object(control, "clear_task_instances") as clear,
        patch.object(control, "Log") as audit,
    ):
        unknown = operation.model_copy(update={"program": "unconfigured"})
        assert control.queue_control(snapshot, "service", unknown, "42", "Operator")[0] == 404
        assert control.queue_control(snapshot, "unrelated", operation, "42", "Operator")[0] == 404
        old = operation.model_copy(update={"run_id": "manual__old"})
        assert control.queue_control(snapshot, "service", old, "42", "Operator")[0] == 409
        create.assert_not_called()
        restart.state = TaskInstanceState.RUNNING
        assert control.queue_control(snapshot, "service", operation, "42", "Operator")[0] == 409
        clear.assert_not_called()
        guard.set_state.assert_not_called()
        restart.state = skipped
        assert control.queue_control(snapshot, "service", operation, "42", "Operator")[0] == 202
        guard.set_state.assert_called_once_with(TaskInstanceState.SUCCESS, session=session)
        clear.assert_called_once_with([stop], session=session)
        assert audit.call_args.kwargs["owner"] == "42"


def test_controls_without_run_id_follow_the_latest_run(has_airflow):
    from contextlib import nullcontext

    from airflow.utils.state import DagRunState, TaskInstanceState

    from airflow_supervisor.ui import control

    now = datetime.now(UTC)
    snapshot = SupervisorSnapshot(
        collected_at=now,
        max_age=120,
        instances=[
            InstanceObservation(
                instance_id="worker",
                host="host-a",
                port=9001,
                attempted_at=now,
                control={"dag_id": "service", "programs": ["worker"]},
            ),
            InstanceObservation(
                instance_id="idle", host="host-b", port=9001, attempted_at=now, control={"dag_id": "idle"}
            ),
        ],
    )
    latest = {"service": "scheduled__today", "idle": None}
    skipped = TaskInstanceState.SKIPPED
    guard = Mock(task_id="service-control-stop-worker.trigger", state=skipped)
    stop = Mock(task_id="service-control-stop-worker.stop", state=skipped)
    session = Mock()
    session.scalar.return_value = Mock(state=DagRunState.RUNNING)
    session.get.return_value = Mock(is_paused=False, get_is_active=Mock(return_value=True))
    session.scalars.return_value = [guard, stop]
    with (
        patch.object(control, "create_session", return_value=nullcontext(session)),
        patch.object(control, "_latest_run_id", side_effect=lambda _, dag_id: latest[dag_id]),
        patch.object(control, "clear_task_instances") as clear,
        patch.object(control, "Log"),
    ):
        resolved = control.resolve_control_runs(snapshot)
        assert [value.control and value.control.run_id for value in resolved.instances] == ["scheduled__today", None]
        assert [value.control and value.control.run_id for value in snapshot.instances] == [None, None]
        assert 'data-run-id="scheduled__today"' in render_viewer(resolved)

        operation = control.ControlRequest(
            instance_id="worker", run_id="scheduled__yesterday", action="stop", program="worker"
        )
        assert control.queue_control(snapshot, "service", operation, "42", "Operator")[0] == 409
        clear.assert_not_called()
        current = operation.model_copy(update={"run_id": "scheduled__today"})
        assert control.queue_control(snapshot, "service", current, "42", "Operator")[0] == 202
        clear.assert_called_once_with([stop], session=session)
