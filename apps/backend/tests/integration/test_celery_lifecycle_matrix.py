"""Failure matrix for the combined PR #18 + #19 + #20 job lifecycle, on real Celery.

Unlike the unit tests, these run the real worker task (run_ai_inference_task)
inside a real Celery worker (celery.contrib.testing.worker, thread pool) over
kombu's in-memory broker. So Celery's own retry publishing, request.retries
counting, max_retries enforcement, acks, revocation and result-backend calls
are all real. Only the AI service behind the task and the job store's Redis
client are replaced.

Tests named ``test_gap_*`` pin down behaviour that is NOT safe yet. They
assert what actually happens today so the gap is proven rather than claimed;
see the integration report for the recommended fix of each.
"""

import threading
import time
import uuid
from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
import redis
from celery.canvas import Signature
from celery.contrib.testing.worker import start_worker
from celery.worker import state as worker_state
from kombu.exceptions import OperationalError

from src.ai.exceptions import InferenceValidationError, ModelLoadError
from src.ai.models import InferenceResult, PredictionMetadata
from src.async_processing.celery_app import app as celery_app
from src.async_processing.enums import JobStatus
from src.async_processing.exceptions import JobStateError
from src.async_processing.manager import TaskManager
from src.async_processing.redis_store import RedisJobStore
from src.async_processing.service import JobService
from src.async_processing.tasks import ai_tasks
from src.async_processing.tasks.ai_tasks import run_ai_inference_task

TERMINAL = {JobStatus.SUCCESS, JobStatus.FAILURE, JobStatus.CANCELLED}


class FakeRedis:
    """Thread-safe in-memory stand-in for the job store's redis client."""

    def __init__(self) -> None:
        self.data: dict[str, str] = {}
        self.lock = threading.Lock()

    def set(self, key: str, value: str) -> None:
        with self.lock:
            self.data[key] = value

    def get(self, key: str) -> str | None:
        with self.lock:
            return self.data.get(key)

    def exists(self, key: str) -> int:
        with self.lock:
            return int(key in self.data)

    def delete(self, key: str) -> None:
        with self.lock:
            self.data.pop(key, None)

    def keys(self, pattern: str) -> list[str]:
        with self.lock:
            return [k for k in self.data if k.startswith(pattern.rstrip("*"))]


@dataclass
class ScriptedAI:
    """The AI service behind the task. Each call takes the next scripted step."""

    script: list[str] = field(default_factory=list)
    calls: int = 0
    release: threading.Event = field(default_factory=threading.Event)
    running: threading.Event = field(default_factory=threading.Event)

    async def execute_inference(self, request: Any) -> InferenceResult:
        self.calls += 1
        step = self.script.pop(0) if self.script else "ok"
        if step == "transient":
            raise ModelLoadError("model weights not ready")
        if step == "domain":
            raise InferenceValidationError("Bad request")
        if step == "block":
            self.running.set()
            assert self.release.wait(10), "test never released the pipeline"
        return InferenceResult(
            request_id=uuid.uuid4(),
            prediction_metadata=PredictionMetadata(
                execution_time_ms=1.0, model_version="1.0"
            ),
            result_data={},
        )


REQUEST = {
    "project_id": str(uuid.uuid4()),
    "scene_id": "scene-1",
    "model_id": "segformer-b0",
    "parameters": {"raw_data": [[0, 255]]},
}


class Lifecycle:
    def __init__(self) -> None:
        self.redis = FakeRedis()
        self.manager = TaskManager(RedisJobStore(client=self.redis))  # type: ignore[arg-type]
        self.ai = ScriptedAI()
        registry = MagicMock()
        registry.lookup.return_value = run_ai_inference_task
        self.service = JobService(self.manager, registry, celery_app)

    def submit(self) -> uuid.UUID:
        return self.service.submit_ai_inference(dict(REQUEST))

    def wait_for(self, job_id: uuid.UUID, *statuses: JobStatus, timeout: float = 15):
        wanted = set(statuses) or TERMINAL
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            job = self.manager.get_job(job_id)
            if job.status in wanted:
                return job
            time.sleep(0.05)
        raise AssertionError(
            f"job stayed {self.manager.get_job(job_id).status}, wanted {wanted}"
        )

    def settle(self, seconds: float = 1.5) -> None:
        """Give the worker time to consume anything still queued."""
        time.sleep(seconds)

    def redeliver(self, job_id: uuid.UUID) -> None:
        """Publish another message for the same task id: a duplicate/stale delivery."""
        run_ai_inference_task.apply_async(
            kwargs={"job_id_str": str(job_id), "request_data": dict(REQUEST)},
            task_id=str(job_id),
        )


@pytest.fixture(scope="module")
def worker() -> Iterator[None]:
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
            yield
    finally:
        celery_app.conf.update(saved)


@pytest.fixture
def life(worker: None) -> Iterator[Lifecycle]:
    lc = Lifecycle()
    worker_state.revoked.clear()
    with (
        patch.object(ai_tasks, "get_task_manager", return_value=lc.manager),
        patch.object(ai_tasks, "_build_ai_service", return_value=lc.ai),
        patch.object(run_ai_inference_task, "default_retry_delay", 0),
    ):
        yield lc
    lc.ai.release.set()
    lc.settle(0.5)


# --- happy path -------------------------------------------------------------


def test_first_delivery_runs_once_to_success(life: Lifecycle) -> None:
    job_id = life.submit()

    job = life.wait_for(job_id)

    assert job.status == JobStatus.SUCCESS
    assert life.ai.calls == 1


# --- retry delivery (PR #19) and exhaustion (PR #20), real Task.retry --------


def test_real_celery_retry_delivery_claims_retry_job_and_succeeds(
    life: Lifecycle,
) -> None:
    life.ai.script = ["transient"]
    job_id = life.submit()

    job = life.wait_for(job_id)

    assert job.status == JobStatus.SUCCESS
    assert life.ai.calls == 2


def test_real_celery_retries_exhaust_to_failure(life: Lifecycle) -> None:
    life.ai.script = ["transient"] * 10
    job_id = life.submit()

    job = life.wait_for(job_id)

    assert job.status == JobStatus.FAILURE
    assert job.error_message is not None
    assert job.error_message.startswith("Gave up after 3 retries")
    assert life.ai.calls == 4  # first run + max_retries (3)
    life.settle()
    assert life.ai.calls == 4  # nothing further was scheduled


def test_last_allowed_retry_can_still_succeed(life: Lifecycle) -> None:
    life.ai.script = ["transient"] * 3
    job_id = life.submit()

    job = life.wait_for(job_id)

    assert job.status == JobStatus.SUCCESS
    assert life.ai.calls == 4


def test_domain_error_after_a_retry_fails_without_further_retries(
    life: Lifecycle,
) -> None:
    life.ai.script = ["transient", "domain"]
    job_id = life.submit()

    job = life.wait_for(job_id)

    assert job.status == JobStatus.FAILURE
    assert life.ai.calls == 2


# --- stale and duplicate deliveries ------------------------------------------


@pytest.mark.parametrize("terminal", ["success", "failure", "exhausted"])
def test_stale_delivery_never_changes_a_terminal_job(
    life: Lifecycle, terminal: str
) -> None:
    life.ai.script = {
        "success": [],
        "failure": ["domain"],
        "exhausted": ["transient"] * 10,
    }[terminal]
    job_id = life.submit()
    before = life.wait_for(job_id)
    calls = life.ai.calls

    life.redeliver(job_id)
    life.settle()

    after = life.manager.get_job(job_id)
    assert after == before  # status, error and timestamps untouched
    assert life.ai.calls == calls  # the pipeline did not run again


def test_stale_delivery_never_revives_a_cancelled_job(life: Lifecycle) -> None:
    life.ai.script = ["block"]
    job_id = life.submit()
    assert life.ai.running.wait(5)
    life.service.cancel_job(job_id)
    life.ai.release.set()
    life.settle()
    assert life.manager.get_job(job_id).status == JobStatus.CANCELLED
    calls = life.ai.calls

    worker_state.revoked.clear()  # even a worker that never saw the revoke
    life.redeliver(job_id)
    life.settle()

    assert life.manager.get_job(job_id).status == JobStatus.CANCELLED
    assert life.ai.calls == calls


def test_duplicate_delivery_while_running_neither_runs_nor_clobbers(
    life: Lifecycle,
) -> None:
    life.ai.script = ["block"]
    job_id = life.submit()
    assert life.ai.running.wait(5)

    life.redeliver(job_id)  # e.g. visibility-timeout redelivery
    life.settle()
    assert life.manager.get_job(job_id).status == JobStatus.PROCESSING

    life.ai.release.set()
    job = life.wait_for(job_id)
    assert job.status == JobStatus.SUCCESS
    assert life.ai.calls == 1


# --- dispatch outcomes through the real app (PR #18) --------------------------


def test_result_backend_down_before_publish_is_failure_and_nothing_runs(
    life: Lifecycle,
) -> None:
    def down(*_: Any, **__: Any) -> None:
        raise RuntimeError(
            "Retry limit exceeded"
        ) from redis.exceptions.ConnectionError("Error 111")

    with patch.object(celery_app.backend, "on_task_call", down):
        with pytest.raises(Exception) as raised:
            life.submit()
    assert getattr(raised.value, "status_code", None) == 503

    (job,) = life.manager.list_jobs()
    life.settle()
    assert life.manager.get_job(job.job_id).status == JobStatus.FAILURE
    assert life.ai.calls == 0


# --- known gaps: proven, not fixed by #18/#19/#20 -----------------------------


def test_gap_cancel_then_manual_retry_is_discarded_by_the_revoke(
    life: Lifecycle,
) -> None:
    """cancel_job revokes the task id; retry_job re-dispatches the SAME id.

    A worker that received the revoke keeps it for 3 hours (REVOKE_EXPIRES)
    and silently discards the retry, so the job sits in RETRY with no task.
    """
    life.ai.script = ["block"]
    job_id = life.submit()
    assert life.ai.running.wait(5)
    life.service.cancel_job(job_id)
    life.ai.release.set()
    life.settle()
    calls = life.ai.calls

    life.service.retry_job(job_id)  # CANCELLED -> RETRY, publishes job_id again
    life.settle(2.5)

    assert str(job_id) in worker_state.revoked
    assert life.manager.get_job(job_id).status == JobStatus.RETRY  # stuck
    assert life.ai.calls == calls  # the retry never ran


def test_gap_retry_publish_failure_strands_job_in_retry(life: Lifecycle) -> None:
    """mark_retry runs, then Task.retry cannot publish: Celery raises
    Reject(requeue=False), the message is dropped, the job stays RETRY."""
    life.ai.script = ["transient"]
    real = Signature.apply_async

    def broker_down(self: Signature, *args: Any, **kwargs: Any) -> Any:
        if self.task == run_ai_inference_task.name:
            raise OperationalError("Error 111 connecting to broker")
        return real(self, *args, **kwargs)

    with patch.object(Signature, "apply_async", broker_down):
        job_id = life.submit()
        life.wait_for(job_id, JobStatus.RETRY)
        life.settle()

    assert life.manager.get_job(job_id).status == JobStatus.RETRY  # stranded
    assert life.ai.calls == 1
    # Recovery that IS safe today: cancel fences the id; a new submission runs.
    assert life.service.cancel_job(job_id).status == JobStatus.CANCELLED


def test_gap_worker_cannot_record_started_leaves_job_pending(
    life: Lifecycle,
) -> None:
    """task_track_started: the worker stores STARTED in the result backend
    before the task body. If that write fails, the body never runs, the
    message is acknowledged, and the job stays PENDING with no marker."""
    # The backend object is per thread (app._local), so patch its class to
    # reach the worker thread's instance.
    backend_cls = type(celery_app.backend)
    real = backend_cls.store_result

    def store_result(
        self: Any, task_id: str, result: Any, state: str, *a: Any, **kw: Any
    ) -> Any:
        if state == "STARTED":
            raise redis.exceptions.ConnectionError("Error 111 connecting to backend")
        return real(self, task_id, result, state, *a, **kw)

    with patch.object(backend_cls, "store_result", store_result):
        job_id = life.submit()  # API side: broker accepted -> 202
        life.settle(2.5)

    job = life.manager.get_job(job_id)
    assert job.status == JobStatus.PENDING
    assert "dispatch" not in job.metadata  # nothing marks it as uncertain
    assert life.ai.calls == 0  # no untracked execution, but no execution at all
    life.settle()
    assert life.manager.get_job(job_id).status == JobStatus.PENDING  # not redelivered


def test_gap_concurrent_claims_are_not_atomic() -> None:
    """Two deliveries that read the record before either writes both win the
    claim: the store is read-modify-write, with no compare-and-set."""
    store = FakeRedis()
    manager = TaskManager(RedisJobStore(client=store))  # type: ignore[arg-type]
    job = manager.create_job("t")
    both_read = threading.Barrier(2)
    real_get = store.get

    def get(key: str) -> str | None:
        value = real_get(key)
        both_read.wait(5)  # force the interleaving: both read, then both write
        return value

    store.get = get  # type: ignore[method-assign]
    outcomes: list[str] = []

    def claim() -> None:
        try:
            manager.acknowledge_receipt(job.job_id)
            outcomes.append("claimed")
        except JobStateError:
            outcomes.append("refused")

    threads = [threading.Thread(target=claim) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(10)

    assert outcomes == ["claimed", "claimed"]  # both deliveries own the job
