"""Retried jobs running end to end through the real worker tasks.

Each test drives a job through JobService and the actual Celery task bodies,
backed by the real TaskManager state machine and the in-memory job store. Only
the AI and geospatial services and the broker are replaced. Each delivery runs
under a worker-style request carrying the message's retry count, and the
stand-in for Task.retry enforces max_retries the way Celery does.

The unit tests in test_ai_tasks.py and test_geospatial_tasks.py mock the
TaskManager, which accepts any transition, so they could not see that:
- a task redelivered to a RETRY job always died in acknowledge_receipt and left
  the job RETRY forever;
- once max_retries ran out, Celery re-raised the original error and the job was
  left RETRY forever;
- a duplicate delivery of a running job marked it FAILURE under the worker that
  was really running it.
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
from src.async_processing.exceptions import JobRetryError, TaskExecutionError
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
        self.messages.append({"kwargs": kwargs, "task_id": task_id, "retries": 0})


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
    def _patched(
        self, message: dict[str, Any], outcome: Callable[[], Any]
    ) -> Iterator[None]:
        task = self.pipeline.task

        def run_pipeline(*_args: Any, **_kwargs: Any) -> Any:
            self.executions += 1
            return outcome()

        def celery_retry(
            exc: BaseException | None = None,
            kwargs: dict[str, Any] | None = None,
            **_options: Any,
        ) -> Any:
            # Mirrors Task.retry: past max_retries it re-raises the original
            # error instead of Retry; otherwise the broker accepts the retry
            # and redelivers this message with retries + 1 and the kwargs
            # given (the task passes the attempt the retry runs as).
            retries = task.request.retries + 1
            if task.max_retries is not None and retries > task.max_retries:
                assert exc is not None
                raise exc
            message["retries"] = retries
            if kwargs is not None:
                message["kwargs"] = kwargs
            self.celery_retries += 1
            raise Retry("retry scheduled")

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
            # The real retry() would publish to the broker.
            patch.object(task, "retry", side_effect=celery_retry),
        ):
            yield

    def deliver(self, outcome: Callable[[], Any] | None = None) -> None:
        """Run the most recently queued message through the task body.

        ``outcome`` returns the pipeline result or raises; by default the
        pipeline succeeds. The task runs as Celery's worker runs it: under a
        request that carries the message's task id and retry count.
        """
        outcome = outcome or self.pipeline.result
        message = self.queue.messages[-1]
        task = self.pipeline.task
        with self._patched(message, outcome):
            task.push_request(
                id=message["task_id"],
                retries=message["retries"],
                kwargs=message["kwargs"],
                called_directly=False,
            )
            try:
                task.run(**message["kwargs"])
            finally:
                task.pop_request()

    def deliver_refused(self) -> None:
        """Deliver a message whose claim is refused.

        The task returns normally, so Celery acknowledges the message; the
        pipeline does not run and nothing is raised for the duplicate.
        """
        executions = self.executions
        self.deliver()
        assert self.executions == executions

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


def test_manual_retry_of_a_cancelled_job_is_refused(worker: Worker) -> None:
    # This used to "run to success" here only because the fake queue ignores
    # revocation. A real worker discards the re-dispatched, revoked task id,
    # so the job sat in RETRY forever. Cancelled is now final.
    job_id = worker.submit()
    worker.service.cancel_job(job_id)
    messages = len(worker.queue.messages)

    with pytest.raises(JobRetryError, match="cancelled"):
        worker.service.retry_job(job_id)

    assert len(worker.queue.messages) == messages  # nothing dispatched
    assert _status(worker, job_id) == JobStatus.CANCELLED
    worker.deliver_refused()  # the stale original message
    assert _status(worker, job_id) == JobStatus.CANCELLED
    assert worker.executions == 0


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


# --- Celery auto-retry running out (max_retries) ----------------------------


def _use_up_retries(worker: Worker, job_id: uuid.UUID) -> int:
    """Deliver transient failures until Celery has no retries left."""
    max_retries = worker.pipeline.task.max_retries
    assert max_retries is not None
    transient = worker.fails_with(worker.pipeline.transient_error)
    for _ in range(max_retries):
        worker.deliver_raising(Retry, transient)
    assert _status(worker, job_id) == JobStatus.RETRY
    assert worker.celery_retries == max_retries
    return max_retries


def test_auto_retry_that_runs_out_of_retries_ends_in_failure(worker: Worker) -> None:
    job_id = worker.submit()
    max_retries = _use_up_retries(worker, job_id)

    # The last delivery Celery will make fails transiently again.
    worker.deliver_raising(
        TaskExecutionError, worker.fails_with(worker.pipeline.transient_error)
    )

    job = worker.manager.get_job(job_id)
    assert job.status == JobStatus.FAILURE
    assert job.error_message == (
        f"Gave up after {max_retries} retries: {worker.pipeline.transient_error()}"
    )
    assert worker.executions == max_retries + 1
    assert worker.celery_retries == max_retries  # no retry past the limit


def test_last_allowed_delivery_can_still_succeed(worker: Worker) -> None:
    job_id = worker.submit()
    max_retries = _use_up_retries(worker, job_id)

    worker.deliver()

    assert _status(worker, job_id) == JobStatus.SUCCESS
    assert worker.executions == max_retries + 1


def test_geospatial_wrapped_transient_error_that_runs_out_ends_in_failure() -> None:
    # The geospatial task also retries a GeospatialExecutionError whose cause
    # is transient; that branch must give up the same way.
    def wrapped_transient() -> Exception:
        error = GeospatialExecutionError("Raster read failed")
        error.__cause__ = TimeoutError("storage timed out")
        return error

    worker = Worker(GEOSPATIAL, TaskManager(InMemoryJobStore()))
    job_id = worker.submit()
    max_retries = run_geospatial_vectorization_task.max_retries
    assert max_retries is not None
    fail = worker.fails_with(wrapped_transient)
    for _ in range(max_retries):
        worker.deliver_raising(Retry, fail)

    worker.deliver_raising(TaskExecutionError, fail)

    job = worker.manager.get_job(job_id)
    assert job.status == JobStatus.FAILURE
    assert job.error_message == (
        f"Gave up after {max_retries} retries: Raster read failed"
    )
    assert worker.celery_retries == max_retries


def test_job_that_ran_out_of_retries_is_not_revived_by_a_stale_delivery(
    worker: Worker,
) -> None:
    job_id = worker.submit()
    max_retries = _use_up_retries(worker, job_id)
    worker.deliver_raising(
        TaskExecutionError, worker.fails_with(worker.pipeline.transient_error)
    )

    worker.deliver_refused()

    assert _status(worker, job_id) == JobStatus.FAILURE
    assert worker.executions == max_retries + 1


# --- guarantees that must still hold ---------------------------------------


def test_worker_refuses_a_failed_job(worker: Worker) -> None:
    job_id = worker.submit()
    worker.deliver_raising(
        TaskExecutionError, worker.fails_with(worker.pipeline.domain_error)
    )
    executions = worker.executions

    # A stale or duplicate message for the failed job arrives.
    worker.deliver_refused()

    assert _status(worker, job_id) == JobStatus.FAILURE
    assert worker.executions == executions


def test_worker_refuses_a_cancelled_job(worker: Worker) -> None:
    job_id = worker.submit()
    worker.service.cancel_job(job_id)

    worker.deliver_refused()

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

    worker.deliver_refused()

    assert _status(worker, job_id) == JobStatus.RECEIVED
    assert worker.executions == executions


_REAL_PROGRESS = JobProgress(
    percentage=10.0, current_step=1, total_steps=6, message="real worker"
)


def _claim_as_another_worker(worker: Worker, job_id: uuid.UUID, claim: str) -> None:
    worker.manager.acknowledge_receipt(job_id)
    if claim in ("started", "processing"):
        worker.manager.start_job(job_id)
    if claim == "processing":
        worker.manager.update_progress(job_id, _REAL_PROGRESS)


@pytest.mark.parametrize("claim", ["received", "started", "processing"])
def test_duplicate_delivery_of_an_active_job_does_not_run_twice(
    worker: Worker, claim: str
) -> None:
    job_id = worker.submit()
    _claim_as_another_worker(worker, job_id, claim)
    before = worker.manager.get_job(job_id)

    worker.deliver_refused()

    assert worker.executions == 0
    # The refused claim leaves the record exactly as the real worker left it.
    assert worker.manager.get_job(job_id) == before


@pytest.mark.parametrize("claim", ["received", "started", "processing"])
def test_duplicate_delivery_does_not_stop_the_real_worker_finishing(
    worker: Worker, claim: str
) -> None:
    job_id = worker.submit()
    _claim_as_another_worker(worker, job_id, claim)

    worker.deliver_refused()

    # The worker that really holds the job carries on to SUCCESS.
    if claim == "received":
        worker.manager.start_job(job_id)
    worker.manager.update_progress(job_id, _REAL_PROGRESS)
    worker.manager.mark_success(job_id, result_reference="local://results/real")

    job = worker.manager.get_job(job_id)
    assert job.status == JobStatus.SUCCESS
    assert job.error_message is None
