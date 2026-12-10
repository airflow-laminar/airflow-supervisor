from typing import Annotated

from airflow.plugins_manager import AirflowPlugin
from airflow_pydantic.migration import _airflow_3

from .control import ControlRequest, queue_control, resolve_control_runs
from .viewer import load_snapshot, render_viewer

if _airflow_3():
    from airflow.api_fastapi.auth.managers.models.base_user import BaseUser
    from airflow.api_fastapi.auth.managers.models.resource_details import AccessView, DagAccessEntity
    from airflow.api_fastapi.core_api.security import get_user, requires_access_dag, requires_access_view
    from fastapi import Depends, FastAPI, Request
    from fastapi.responses import HTMLResponse, JSONResponse

    app = FastAPI(
        dependencies=[Depends(requires_access_view(AccessView.WEBSITE))],
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )

    @app.get("/", response_class=HTMLResponse)
    def home():
        return HTMLResponse(render_viewer(resolve_control_runs(load_snapshot())), headers={"Cache-Control": "no-store"})

    @app.post(
        "/control/{dag_id}",
        dependencies=[
            Depends(requires_access_dag(method="PUT", access_entity=DagAccessEntity.TASK_INSTANCE)),
        ],
    )
    def control(dag_id: str, operation: ControlRequest, request: Request, user: Annotated[BaseUser, Depends(get_user)]):
        if request.headers.get("Origin") != f"{request.url.scheme}://{request.url.netloc}":
            return JSONResponse({"message": "Use the Supervisor Viewer to submit controls."}, status_code=403)
        status, message = queue_control(load_snapshot(), dag_id, operation, user.get_id(), user.get_name())
        return JSONResponse({"message": message}, status_code=status)

    class SupervisorViewerPlugin(AirflowPlugin):
        name = "Supervisor Viewer"
        fastapi_apps = [{"app": app, "url_prefix": "/airflow-supervisor", "name": "Supervisor Viewer"}]  # noqa: RUF012
        external_views = [  # noqa: RUF012
            {
                "name": "Supervisor Viewer",
                "href": "/airflow-supervisor/",
                "destination": "nav",
                "category": "browse",
                "url_route": "airflow-supervisor",
            }
        ]

else:
    from airflow.auth.managers.models.resource_details import DagAccessEntity, DagDetails
    from airflow.www.auth import get_auth_manager, has_access_view
    from flask import Blueprint, make_response, request
    from flask_wtf.csrf import generate_csrf
    from pydantic import ValidationError

    bp = Blueprint("supervisor_viewer", __name__, url_prefix="/airflow-supervisor")

    @bp.route("/")
    @has_access_view()
    def home():
        snapshot = resolve_control_runs(load_snapshot())
        token = generate_csrf() if snapshot and any(instance.control for instance in snapshot.instances) else None
        response = make_response(render_viewer(snapshot, csrf_token=token))
        response.headers["Cache-Control"] = "no-store"
        return response

    @bp.post("/control/<dag_id>")
    @has_access_view()
    def control(dag_id):
        if request.headers.get("Origin") != request.host_url.rstrip("/"):
            return {"message": "Use the Supervisor Viewer to submit controls."}, 403
        try:
            operation = ControlRequest.model_validate(request.get_json())
        except ValidationError:
            return {"message": "Invalid Supervisor control request."}, 422
        manager = get_auth_manager()
        if not manager.is_authorized_dag(
            method="PUT", access_entity=DagAccessEntity.TASK_INSTANCE, details=DagDetails(id=dag_id)
        ):
            return {"message": "You need edit access to task instances in this DAG."}, 403
        status, message = queue_control(
            load_snapshot(), dag_id, operation, manager.get_user_id(), manager.get_user_display_name()
        )
        return {"message": message}, status

    class SupervisorViewerPlugin(AirflowPlugin):
        name = "Supervisor Viewer"
        flask_blueprints = [bp]  # noqa: RUF012
        appbuilder_menu_items = [  # noqa: RUF012
            {"name": "Supervisor Viewer", "href": "/airflow-supervisor/", "category": "Browse"}
        ]
