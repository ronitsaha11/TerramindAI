"""Retried jobs running end to end through the real worker tasks.

Each test drives a job through JobService and the actual Celery task bodies,
backed by the real TaskManager state machine and the in-memory job store. Only
the AI and geospatial services and the broker are replaced. The unit tests in
test_ai_tasks.py and test_geospatial_tasks.py mock the TaskManager, which
accepts any transition, so they could not see that a task redelivered to a
RETRY job always died in acknowledge_receipt and left the job RETRY forever.
"""

import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import numpy as np
import pytest
from affine import Affine
from celery import Task
from celery.exceptions import Retry

from src.ai.exceptions import InferenceValidationError, ModelLoadError
from src.ai.models import InferenceResult, PredictionMetadata
from src.async_processing.enums import JobStatus
from src.async_processing.exceptions import JobStateError, TaskExecutionError
from src.async_processing.interfaces import InMemoryJobStore
from src.async_processing.manager import TaskManager
from src.async_processing.models import JobProgress
from src.async_processing.service import JobService
from src.async_processing.tasks.ai_tasks import run_ai_inference_task
from src.async_processing.tasks.geospatial_tasks import (
    run_geospatial_vectorization_task,
)
from src.geospatial.exceptions import (
    GeospatialExecutionError,
    GeospatialProcessingError,
)
from src.geospatial.models import GeoJSONExportResult


def _geospatial_domain_error() -> Exception:
    error = GeospatialExecutionError("Pipeline failed")
    error.__cause__ = GeospatialProcessingError("Invalid geometry")
    return error


@dataclass(frozen=True)
class Pipeline:
    """One worker task plus the service call it wraps."""

    task: Task
    module: str
    builder: str
    method: str
    submit: Callable[[JobService, dict[str, Any]], uuid.UUID]
    request_data: Callable[[], dict[str, Any]]
    result: Callable[[], Any]
    transient_error: Callable[[], Exception]
    domain_error: Callable[[], Exception]
    domain_message: str


AI = Pipeline(
    task=run_ai_inference_task,
    module="src.async_processing.tasks.ai_tasks",
    builder="_build_ai_service",
    method="execute_inference",
    submit=JobService.submit_ai_inference,
    request_data=lambda: {
        "project_id": str(uuid.uuid4()),
        "scene_id": "scene-123",
        "model_id": "segformer-b0",
        "parameters": {"raw_data": [[0, 255]]},
    },
    result=lambda: InferenceResult(
        request_id=uuid.uuid4(),
        prediction_metadata=PredictionMetadata(
            execution_time_ms=10.0, model_version="1.0"
        ),
        result_data={},
    ),
    transient_error=lambda: ModelLoadError("model weights not ready"),
    domain_error=lambda: InferenceValidationError("Bad request"),
    domain_message="Bad request",
)

GEOSPATIAL = Pipeline(
    task=run_geospatial_vectorization_task,
    module="src.async_processing.tasks.geospatial_tasks",
    builder="_build_geospatial_service",
    method="process_mask",
    submit=JobService.submit_geospatial_vectorization,
    request_data=lambda: {
        "mask": np.array([[0, 255]]),
        "transform": Affine(1.0, 0.0, 0.0, 0.0, -1.0, 0.0),
        "crs": "EPSG:4326",
    },
    result=lambda: GeoJSONExportResult(
        feature_collection={"type": "FeatureCollection", "features": []},
        export_metadata={"source": "test"},
        export_duration_ms=10.0,
    ),
    transient_error=lambda: ConnectionError("Connection dropped"),
    domain_error=_geospatial_domain_error,
    domain_message="Pipeline failed",
)


class FakeQueue:
    """Stands in for the broker: records each message instead of sending it."""

    def __init__(self) -> None:
        self.messages: list[dict[str, Any]] = []

    def apply_async(self, kwargs: dict[str, Any], task_id: str) -> None:
        self.messages.append({"kwargs": kwargs, "task_id": task_id})


class Worker:
    """Delivers queued messages to the real task body, as a Celery worker would."""

    def __init__(self, pipeline: Pipeline, manager: TaskManager) -> None:
        self.pipeline = pipeline
        self.manager = manager
        self.queue = FakeQueue()
        registry = MagicMock()
        registry.lookup.return_value = self.queue
        self.service = JobService(
            task_manager=manager, task_registry=registry, celery_app=MagicMock()
        )
        self.executions = 0
        self.celery_retries = 0

    def submit(self) -> uuid.UUID:
        return self.pipeline.submit(self.service, self.pipeline.request_data())

    @contextmanager
    def _patched(self, outcome: Callable[[], Any]) -> Iterator[None]:
        def run_pipeline(*_args: Any, **_kwargs: Any) -> Any:
            self.executions += 1
            return outcome()

        domain_service = MagicMock()
        if self.pipeline is AI:
            domain_service.execute_inference = AsyncMock(side_effect=run_pipeline)
        else:
            domain_service.process_mask = MagicMock(side_effect=run_pipeline)

        with (
            patch(
                f"{self.pipeline.module}.get_task_manager", return_value=self.manager
            ),
            patch(
                f"{self.pipeline.module}.{self.pipeline.builder}",
                return_value=domain_service,
            ),
            # Celery's retry() re-raises the original error outside a worker,
            # so stand in for the broker accepting a retry.
            patch.object(
                self.pipeline.task, "retry", side_effect=Retry("retry scheduled")
            ) as celery_retry,
        ):
            try:
                yield
            finally:
                self.celery_retries += celery_retry.call_count

    def deliver(self, outcome: Callable[[], Any] | None = None) -> None:
        """Run the most recently queued message through the task body.

        ``outcome`` returns the pipeline result or raises; by default the
        pipeline succeeds.
        """
        outcome = outcome or self.pipeline.result
        message = self.queue.messages[-1]
        with self._patched(outcome):
            self.pipeline.task(**message["kwargs"])

    def deliver_raising(
        self, exc_type: type[BaseException], outcome: Callable[[], Any] | None = None
    ) -> None:
        with pytest.raises(exc_type):
            self.deliver(outcome)

    def fails_with(self, error: Callable[[], Exception]) -> Callable[[], Any]:
        def raise_error() -> Any:
            raise error()

        return raise_error


@pytest.fixture(params=[AI, GEOSPATIAL], ids=["ai", "geospatial"])
def worker(request: pytest.FixtureRequest) -> Worker:
    return Worker(request.param, TaskManager(InMemoryJobStore()))


def _status(worker: Worker, job_id: uuid.UUID) -> JobStatus:
    return worker.manager.get_job(job_id).status


# --- manual retry (JobService.retry_job) -----------------------------------


def test_manual_retry_of_a_failed_job_runs_to_success(worker: Worker) -> None:
    job_id = worker.submit()
    worker.deliver_raising(
        TaskExecutionError, worker.fails_with(worker.pipeline.domain_error)
    )
    assert _status(worker, job_id) == JobStatus.FAILURE

    assert worker.service.retry_job(job_id).status == JobStatus.RETRY
    assert len(worker.queue.messages) == 2
    worker.deliver()

    job = worker.manager.get_job(job_id)
    assert job.status == JobStatus.SUCCESS
    assert job.result_reference is not None
    assert job.error_message is None
    assert worker.executions == 2


def test_manual_retry_of_a_cancelled_job_runs_to_success(worker: Worker) -> None:
    job_id = worker.submit()
    worker.service.cancel_job(job_id)

    worker.service.retry_job(job_id)
    worker.deliver()

    assert _status(worker, job_id) == JobStatus.SUCCESS
    assert worker.executions == 1


def test_manual_retry_that_fails_again_ends_in_failure(worker: Worker) -> None:
    job_id = worker.submit()
    fail = worker.fails_with(worker.pipeline.domain_error)
    worker.deliver_raising(TaskExecutionError, fail)
    worker.service.retry_job(job_id)

    worker.deliver_raising(TaskExecutionError, fail)

    job = worker.manager.get_job(job_id)
    assert job.status == JobStatus.FAILURE
    assert job.error_message == worker.pipeline.domain_message
    assert worker.executions == 2


# --- Celery auto-retry (mark_retry + self.retry, then redelivery) -----------


def test_auto_retry_redelivery_runs_to_success(worker: Worker) -> None:
    job_id = worker.submit()
    worker.deliver_raising(Retry, worker.fails_with(worker.pipeline.transient_error))
    assert _status(worker, job_id) == JobStatus.RETRY
    assert worker.celery_retries == 1

    # Celery redelivers the same message under the same task id.
    worker.deliver()

    assert _status(worker, job_id) == JobStatus.SUCCESS
    assert worker.executions == 2
    assert len(worker.queue.messages) == 1  # Celery retried; nothing re-queued


def test_auto_retry_redelivery_that_hits_a_domain_error_ends_in_failure(
    worker: Worker,
) -> None:
    job_id = worker.submit()
    worker.deliver_raising(Retry, worker.fails_with(worker.pipeline.transient_error))

    worker.deliver_raising(
        TaskExecutionError, worker.fails_with(worker.pipeline.domain_error)
    )

    job = worker.manager.get_job(job_id)
    assert job.status == JobStatus.FAILURE
    assert job.error_message == worker.pipeline.domain_message


def test_auto_retry_can_repeat_before_succeeding(worker: Worker) -> None:
    job_id = worker.submit()
    transient = worker.fails_with(worker.pipeline.transient_error)
    worker.deliver_raising(Retry, transient)
    worker.deliver_raising(Retry, transient)
    assert _status(worker, job_id) == JobStatus.RETRY

    worker.deliver()

    assert _status(worker, job_id) == JobStatus.SUCCESS
    assert worker.executions == 3


# --- guarantees that must still hold ---------------------------------------


def test_worker_refuses_a_failed_job(worker: Worker) -> None:
    job_id = worker.submit()
    worker.deliver_raising(
        TaskExecutionError, worker.fails_with(worker.pipeline.domain_error)
    )
    executions = worker.executions

    # A stale or duplicate message for the failed job arrives.
    worker.deliver_raising(JobStateError)

    assert _status(worker, job_id) == JobStatus.FAILURE
    assert worker.executions == executions


def test_worker_refuses_a_cancelled_job(worker: Worker) -> None:
    job_id = worker.submit()
    worker.service.cancel_job(job_id)

    worker.deliver_raising(JobStateError)

    assert _status(worker, job_id) == JobStatus.CANCELLED
    assert worker.executions == 0


def test_duplicate_delivery_of_a_claimed_retry_job_does_not_run_twice(
    worker: Worker,
) -> None:
    job_id = worker.submit()
    worker.deliver_raising(Retry, worker.fails_with(worker.pipeline.transient_error))
    executions = worker.executions
    # Another worker has already picked up the redelivered message.
    worker.manager.acknowledge_receipt(job_id)

    worker.deliver_raising(JobStateError)

    assert _status(worker, job_id) == JobStatus.RECEIVED
    assert worker.executions == executions


@pytest.mark.parametrize(
    "claim",
    ["received", "started", "processing"],
)
def test_duplicate_delivery_of_an_active_job_does_not_run_twice(
    worker: Worker, claim: str
) -> None:
    job_id = worker.submit()
    worker.manager.acknowledge_receipt(job_id)
    if claim in ("started", "processing"):
        worker.manager.start_job(job_id)
    if claim == "processing":
        worker.manager.update_progress(
            job_id,
            JobProgress(percentage=10.0, current_step=1, total_steps=6, message="x"),
        )

    with pytest.raises((JobStateError, TaskExecutionError)):
        worker.deliver()

    assert worker.executions == 0
