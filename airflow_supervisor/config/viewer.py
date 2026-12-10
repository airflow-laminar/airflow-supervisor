from datetime import timedelta
from typing import Annotated

from airflow_pydantic import BaseModel
from pydantic import Field, HttpUrl, field_serializer, field_validator

from .supervisor import SupervisorAirflowConfiguration

__all__ = ("SupervisorViewerConfiguration", "SupervisorViewerControl", "SupervisorViewerInstance")


class SupervisorViewerControl(BaseModel):
    dag_id: str = Field(pattern=r"^[\w.-]+$")
    run_id: str | None = Field(default=None, min_length=1)
    task_id: str | None = None
    programs: list[Annotated[str, Field(min_length=1)]] = Field(default_factory=list)


class SupervisorViewerInstance(BaseModel):
    cfg: SupervisorAirflowConfiguration
    run_url: HttpUrl | None = None
    log_url: HttpUrl | None = None
    web_url: HttpUrl | None = None
    credentials_variable: str | None = Field(default=None, min_length=1)
    control: SupervisorViewerControl | None = None

    @field_validator("web_url")
    @classmethod
    def _validate_web_url(cls, url):
        if url and (url.username is not None or url.password is not None):
            raise ValueError("Supervisor web URLs must not contain credentials")
        return url


class SupervisorViewerConfiguration(BaseModel):
    instances: dict[str, SupervisorViewerInstance] = Field(min_length=1)
    variable_key: str = "airflow-supervisor:instances"
    timeout: float = Field(default=3, gt=0, le=30)
    max_age: timedelta = Field(default=timedelta(minutes=2), gt=timedelta(0))

    @field_serializer("instances")
    def _dump_instances(self, values):
        # Task instantiation must pass plain credentials, not SecretStr objects.
        return {name: value.model_dump(mode="json", exclude_unset=True) for name, value in values.items()}
