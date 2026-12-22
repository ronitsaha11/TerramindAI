"""Celery runs with no result backend at all.

The job lifecycle is kept in the Redis job store, and nothing reads Celery's
task results, so the app is built with celery.backends.base.DisabledBackend.
Ignoring results per task was not enough on its own. Celery 5.6.3's revoke
control handler (celery.worker.control._revoke) always stores REVOKED. While a
Redis result backend that accepted connections but never replied was hung, that
write blocked the worker for redis_socket_timeout (120 s) on every cancel: the
cancelled task kept running and new jobs waited.

These tests run a real worker with an in-memory broker and job store. Every
redis-py command is intercepted, so any result-backend I/O would show up as a
recorded call.
"""

import pickle
import threading
import time
import uuid
from collections.abc import Iterator
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
import redis
from celery import Celery
from celery.backends.base import DisabledBackend
from celery.contrib.testing.worker import start_worker
from celery.worker import state as worker_state

from src.ai.exceptions import InferenceValidationError
from src.ai.models import InferenceResult, PredictionMetadata
from src.async_processing.celery_app import _TerraMindCelery
from src.async_processing.celery_app import app as celery_app
from src.async_processing.enums import JobStatus
from src.async_processing.interfaces import InMemoryJobStore
from src.async_processing.manager import TaskManager
from src.async_processing.service import JobService
from src.async_processing.tasks import ai_tasks

REQUEST = {
    "project_id": str(uuid.uuid4()),
    "scene_id": "scene-1",
    "model_id": "segformer-b0",
    "parameters": {"raw_data": [[0, 255]]},
}


@pytest.fixture(scope="module")
def worker_app() -> Iterator[Celery]:
    keys = ("broker_url", "broker_connection_retry_on_startup")
    saved = {key: celery_app.conf[key] for key in keys}
    celery_app.conf.update(
        broker_url="memory://", broker_connection_retry_on_startup=False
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
def redis_io() -> Iterator[list[str]]:
    """Record and refuse every redis-py command, as an unreachable server would.

    The broker and the job store in these tests are in-memory, so the only
    thing that could issue a Redis command is a result backend.
    """
    commands: list[str] = []

    def refuse(self: Any, *args: Any, **_kwargs: Any) -> Any:
        commands.append(" ".join(str(a) for a in args))
        raise redis.exceptions.ConnectionError("Error 111 connecting")

    with patch.object(redis.Redis, "execute_command", refuse):
        yield commands


@pytest.fixture
def stored() -> Iterator[list[tuple[str, str]]]:
    """Record the (no-op) DisabledBackend.store_result calls Celery makes."""
    calls: list[tuple[str, str]] = []
    original = DisabledBackend.store_result

    def record(self: Any, task_id: str, result: Any, state: str, **kw: Any) -> Any:
        calls.append((str(task_id), str(state)))
        return original(self, task_id, result, state, **kw)

    with patch.object(DisabledBackend, "store_result", record):
        yield calls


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


def _wait(manager: TaskManager, job_id: uuid.UUID, *statuses: JobStatus) -> JobStatus:
    deadline = time.monotonic() + 15
    while (status := manager.get_job(job_id).status) not in statuses:
        assert time.monotonic() < deadline, f"job stayed {status}"
        time.sleep(0.05)
    return status


def test_the_app_has_no_result_backend() -> None:
    assert type(celery_app.backend) is DisabledBackend
    task = ai_tasks.run_ai_inference_task
    assert task.ignore_result is True
    assert task.track_started is False
    assert task.store_errors_even_if_ignored is False
    with pytest.raises(NotImplementedError):
        celery_app.AsyncResult("any-id").get(timeout=0.1)


def test_result_backend_env_var_cannot_bring_the_backend_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Celery lets CELERY_RESULT_BACKEND override the result_backend setting,
    # and docker-compose.yml sets it. An app built the way celery_app builds it
    # must still have no backend when that variable names a real-looking one.
    monkeypatch.setenv("CELERY_RESULT_BACKEND", "redis://192.0.2.1:6379/1")
    assert type(celery_app) is _TerraMindCelery
    app = _TerraMindCelery("env-override-check")
    app.conf.update(result_backend="redis://192.0.2.1:6379/1")

    assert app.conf.result_backend == "redis://192.0.2.1:6379/1"  # Celery's view
    assert type(app.backend) is DisabledBackend  # what is actually used
    unpickled = pickle.loads(pickle.dumps(app))
    assert type(unpickled.backend) is DisabledBackend


def test_revoked_write_returns_at_once_and_does_no_io(redis_io: list[str]) -> None:
    # What the revoke control handler calls for every cancel.
    started = time.monotonic()
    celery_app.backend.mark_as_revoked("job-1", reason="revoked", store_result=True)
    assert time.monotonic() - started < 0.1
    assert redis_io == []


@pytest.mark.parametrize(
    ("outcome", "final"),
    [("ok", JobStatus.SUCCESS), ("domain", JobStatus.FAILURE)],
)
def test_job_runs_to_its_real_outcome_without_any_result_backend_io(
    worker_app: Celery,
    redis_io: list[str],
    stored: list[tuple[str, str]],
    outcome: str,
    final: JobStatus,
) -> None:
    service, manager = _service(worker_app)
    ai = ScriptedAI(outcome)

    with (
        patch.object(ai_tasks, "get_task_manager", return_value=manager),
        patch.object(ai_tasks, "_build_ai_service", return_value=ai),
    ):
        job_id = service.submit_ai_inference(dict(REQUEST))
        status = _wait(manager, job_id, JobStatus.SUCCESS, JobStatus.FAILURE)

    assert status is final
    assert ai.calls == 1
    assert redis_io == []
    assert [call for call in stored if call[0] == str(job_id)] == []


def test_cancel_takes_effect_at_once_without_any_result_backend_io(
    worker_app: Celery, redis_io: list[str], stored: list[tuple[str, str]]
) -> None:
    service, manager = _service(worker_app)
    ai = ScriptedAI("block")

    with (
        patch.object(ai_tasks, "get_task_manager", return_value=manager),
        patch.object(ai_tasks, "_build_ai_service", return_value=ai),
    ):
        job_id = service.submit_ai_inference(dict(REQUEST))
        assert ai.running.wait(10)
        cancelled_at = time.monotonic()
        service.cancel_job(job_id)
        while str(job_id) not in worker_state.revoked:
            assert time.monotonic() - cancelled_at < 5, "worker never saw the revoke"
            time.sleep(0.01)
        revoke_seen_after = time.monotonic() - cancelled_at
        ai.release.set()
        time.sleep(1.0)

    assert manager.get_job(job_id).status is JobStatus.CANCELLED
    assert revoke_seen_after < 2
    assert redis_io == []
    # Celery still asks for the REVOKED write; DisabledBackend drops it.
    assert {call[1] for call in stored if call[0] == str(job_id)} <= {"REVOKED"}
