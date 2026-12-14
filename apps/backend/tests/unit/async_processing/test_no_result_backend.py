"""Neither the API nor the worker depends on Celery's result backend.

The job lifecycle is kept in the Redis job store, so with task_ignore_result
Celery must not call the result backend for a task's own lifecycle. Here every
result-backend I/O entry point raises, the way an unreachable Redis does, and
records the call. Submissions and real worker runs must still succeed and the
job record must stay accurate.

One write remains that no setting removes: Celery 5.6.3's revoke control
handler (celery.worker.control._revoke) always tries to store REVOKED. It adds
the id to the worker's revoked set first and wraps that write in try/except,
logging a warning, so an outage cannot stop a cancel; it can only delay the
termination while the backend client retries.
"""

import threading
import time
import uuid
from collections.abc import Iterator
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
import redis
from celery import Celery
from celery.contrib.testing.worker import start_worker

from src.ai.exceptions import InferenceValidationError
from src.ai.models import InferenceResult, PredictionMetadata
from src.async_processing.celery_app import app as celery_app
from src.async_processing.enums import JobStatus
from src.async_processing.interfaces import InMemoryJobStore
from src.async_processing.manager import TaskManager
from src.async_processing.service import JobService
from src.async_processing.tasks import ai_tasks

# The result-backend entry points that do I/O. Celery 5.6 still calls
# mark_as_done/mark_as_failure for ignored results, but with store_result=False,
# so they reach none of these; anything that does is a real dependency.
_BACKEND_METHODS = (
    "on_task_call",  # API side: subscribe to the result channel
    "store_result",  # every state write: STARTED, SUCCESS, FAILURE, RETRY, REVOKED
    "get_task_meta",
    "forget",
    "set",
    "get",
)

REQUEST = {
    "project_id": str(uuid.uuid4()),
    "scene_id": "scene-1",
    "model_id": "segformer-b0",
    "parameters": {"raw_data": [[0, 255]]},
}


@pytest.fixture(scope="module")
def worker_app() -> Iterator[Celery]:
    keys = ("broker_url", "result_backend", "broker_connection_retry_on_startup")
    saved = {key: celery_app.conf[key] for key in keys}
    celery_app.conf.update(
        broker_url="memory://",
        result_backend="cache+memory://",
        broker_connection_retry_on_startup=False,
    )
    try:
        with start_worker(
            celery_app,
            pool="threads",
            concurrency=2,
            perform_ping_check=False,
            loglevel="WARNING",
            shutdown_timeout=10,
        ):
            yield celery_app
    finally:
        celery_app.conf.update(saved)


@pytest.fixture
def backend_down(worker_app: Celery) -> Iterator[list[tuple[str, str]]]:
    """Make every result-backend call fail like an outage, and record it."""
    calls: list[tuple[str, str]] = []
    backend_cls = type(worker_app.backend)  # per-thread instances share it

    def down(name: str) -> Any:
        def method(self: Any, *args: Any, **_kwargs: Any) -> Any:
            # (method, its arguments): tests filter to their own job id, since
            # a revoke broadcast from an earlier test can arrive late.
            calls.append((name, " ".join(str(a) for a in args)))
            raise redis.exceptions.ConnectionError("Error 111 connecting")

        return method

    patches = [
        patch.object(backend_cls, name, down(name), create=True)
        for name in _BACKEND_METHODS
    ]
    for p in patches:
        p.start()
    try:
        yield calls
    finally:
        for p in reversed(patches):
            p.stop()


class ScriptedAI:
    def __init__(self, outcome: str = "ok") -> None:
        self.outcome = outcome
        self.calls = 0
        self.running = threading.Event()
        self.release = threading.Event()

    async def execute_inference(self, request: Any) -> InferenceResult:
        self.calls += 1
        self.running.set()
        if self.outcome == "block":
            assert self.release.wait(10)
        if self.outcome == "domain":
            raise InferenceValidationError("Bad request")
        return InferenceResult(
            request_id=uuid.uuid4(),
            prediction_metadata=PredictionMetadata(
                execution_time_ms=1.0, model_version="1.0"
            ),
            result_data={},
        )


def _service(app: Celery) -> tuple[JobService, TaskManager]:
    manager = TaskManager(InMemoryJobStore())
    registry = MagicMock()
    registry.lookup.return_value = ai_tasks.run_ai_inference_task
    return JobService(manager, registry, app), manager


def _calls_for(
    calls: list[tuple[str, str]], job_id: uuid.UUID
) -> list[tuple[str, str]]:
    return [call for call in calls if str(job_id) in call[1]]


def _wait(manager: TaskManager, job_id: uuid.UUID, *statuses: JobStatus) -> JobStatus:
    deadline = time.monotonic() + 15
    while (status := manager.get_job(job_id).status) not in statuses:
        assert time.monotonic() < deadline, f"job stayed {status}"
        time.sleep(0.05)
    return status


def test_tasks_ignore_results_and_do_not_track_started() -> None:
    task = ai_tasks.run_ai_inference_task
    assert task.ignore_result is True
    assert task.track_started is False


@pytest.mark.parametrize(
    ("outcome", "final"),
    [("ok", JobStatus.SUCCESS), ("domain", JobStatus.FAILURE)],
)
def test_job_runs_to_its_real_outcome_with_the_result_backend_down(
    worker_app: Celery,
    backend_down: list[tuple[str, str]],
    outcome: str,
    final: JobStatus,
) -> None:
    service, manager = _service(worker_app)
    ai = ScriptedAI(outcome)

    with (
        patch.object(ai_tasks, "get_task_manager", return_value=manager),
        patch.object(ai_tasks, "_build_ai_service", return_value=ai),
    ):
        job_id = service.submit_ai_inference(dict(REQUEST))  # no 500, no 503
        status = _wait(manager, job_id, JobStatus.SUCCESS, JobStatus.FAILURE)

    assert status is final
    assert ai.calls == 1
    # Neither the API (no on_task_call) nor the worker (no STARTED, SUCCESS
    # or FAILURE) touched the result backend for this job.
    assert _calls_for(backend_down, job_id) == []


def test_cancel_with_the_result_backend_down(
    worker_app: Celery, backend_down: list[tuple[str, str]]
) -> None:
    from celery.worker import state as worker_state

    service, manager = _service(worker_app)
    ai = ScriptedAI("block")

    with (
        patch.object(ai_tasks, "get_task_manager", return_value=manager),
        patch.object(ai_tasks, "_build_ai_service", return_value=ai),
    ):
        job_id = service.submit_ai_inference(dict(REQUEST))
        assert ai.running.wait(10)
        service.cancel_job(job_id)
        deadline = time.monotonic() + 10
        while str(job_id) not in worker_state.revoked:
            assert time.monotonic() < deadline, "worker never saw the revoke"
            time.sleep(0.05)
        ai.release.set()
        time.sleep(1.0)

    assert manager.get_job(job_id).status is JobStatus.CANCELLED
    # The only attempt is the revoke handler's best-effort REVOKED write; it
    # failed, and the revoke still took effect.
    assert {call[0] for call in _calls_for(backend_down, job_id)} <= {"store_result"}
    assert all("REVOKED" in call[1] for call in _calls_for(backend_down, job_id))
