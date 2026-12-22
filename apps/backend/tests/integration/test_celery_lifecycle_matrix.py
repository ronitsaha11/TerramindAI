"""Failure matrix for the combined PR #18 + #19 + #20 job lifecycle, on real Celery.

Unlike the unit tests, these run the real worker task (run_ai_inference_task)
inside a real Celery worker (celery.contrib.testing.worker, thread pool) over
kombu's in-memory broker. So Celery's own retry publishing, request.retries
counting, max_retries enforcement, acks, revocation and result-backend calls
are all real. Only the AI service behind the task and the job store's Redis
client are replaced.

Tests named ``test_gap_*`` pin down behaviour that is NOT safe yet. They
assert what actually happens today so the gap is proven rather than claimed.
Gaps closed by the atomic-claim, cancelled-retry and result-backend PRs now
assert the fixed behaviour instead.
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
from src.async_processing.exceptions import JobRetryError
from src.async_processing.manager import TaskManager
from src.async_processing.reconciler import Outcome, RetryReconciler
from src.async_processing.redis_store import RedisJobStore
from src.async_processing.service import JobService
from src.async_processing.tasks import ai_tasks
from src.async_processing.tasks.ai_tasks import run_ai_inference_task
from tests.unit.async_processing.redis_cas import compare_and_set, range_by_score

TERMINAL = {JobStatus.SUCCESS, JobStatus.FAILURE, JobStatus.CANCELLED}


class FakeRedis:
    """Thread-safe in-memory stand-in for the job store's redis client."""

    def __init__(self) -> None:
        self.data: dict[str, str] = {}
        self.zsets: dict[str, dict[str, float]] = {}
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

    def eval(self, script: str, numkeys: int, *args: Any) -> int:
        """The job store's compare-and-set script, atomic like Redis."""
        with self.lock:
            return compare_and_set(self.data, self.zsets, numkeys, args)

    def zrangebyscore(
        self, key: str, low: str, high: float, start: int, num: int
    ) -> list[str]:
        with self.lock:
            return range_by_score(self.zsets, key, high, num)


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


def test_result_backend_down_affects_neither_submission_nor_the_worker(
    life: Lifecycle,
) -> None:
    """With PR D, Celery never calls the result backend: an outage there
    neither fails the submission nor stops the worker."""
    backend_cls = type(celery_app.backend)

    def down(*_: Any, **__: Any) -> None:
        raise RuntimeError(
            "Retry limit exceeded"
        ) from redis.exceptions.ConnectionError("Error 111")

    with (
        patch.object(backend_cls, "on_task_call", down),
        patch.object(backend_cls, "store_result", down),
    ):
        job_id = life.submit()  # 202: no 500, no 503
        job = life.wait_for(job_id)

    assert job.status == JobStatus.SUCCESS
    assert life.ai.calls == 1


def test_cancelled_job_retry_is_refused_and_publishes_nothing(
    life: Lifecycle,
) -> None:
    """cancel_job revokes the task id; a retry would re-dispatch the SAME id
    and be discarded by every worker that saw the revoke. PR B makes
    CANCELLED final instead."""
    life.ai.script = ["block"]
    job_id = life.submit()
    assert life.ai.running.wait(5)
    life.service.cancel_job(job_id)
    life.ai.release.set()
    life.settle()
    calls = life.ai.calls

    with pytest.raises(JobRetryError, match="cancelled"):
        life.service.retry_job(job_id)
    life.settle()

    assert str(job_id) in worker_state.revoked
    assert life.manager.get_job(job_id).status == JobStatus.CANCELLED
    assert life.ai.calls == calls


def test_retry_publish_failure_is_recovered_by_the_reconciler(
    life: Lifecycle,
) -> None:
    """mark_retry records the owed retry, then Task.retry cannot publish:
    Celery raises Reject(requeue=False) and drops the message. The job waits
    in RETRY with the retry recorded, and the reconciler publishes it."""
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

    job = life.manager.get_job(job_id)
    assert job.status == JobStatus.RETRY and life.ai.calls == 1
    assert job.metadata["retry"]["attempt"] == 1  # owed, not lost

    registry = MagicMock()
    registry.lookup.return_value = run_ai_inference_task
    outcome = RetryReconciler(life.manager, registry, owner="matrix").run_once()

    assert outcome.outcomes == {job_id: Outcome.PUBLISHED}
    assert life.wait_for(job_id).status == JobStatus.SUCCESS
    life.settle()
    assert life.ai.calls == 2


def test_worker_runs_even_if_it_cannot_write_the_result_backend(
    life: Lifecycle,
) -> None:
    """task_track_started used to store STARTED before the body; a failing
    write dropped the task unrun and left the job PENDING. With PR D the
    worker never writes there."""
    backend_cls = type(celery_app.backend)  # per-thread instances share it

    def store_result(*_: Any, **__: Any) -> Any:
        raise redis.exceptions.ConnectionError("Error 111 connecting to backend")

    with patch.object(backend_cls, "store_result", store_result):
        job_id = life.submit()
        job = life.wait_for(job_id)

    assert job.status == JobStatus.SUCCESS
    assert life.ai.calls == 1


def test_concurrent_claims_are_atomic() -> None:
    """Two deliveries that both read PENDING before either writes: the
    compare-and-set lets exactly one claim it (PR A)."""
    store = FakeRedis()
    manager = TaskManager(RedisJobStore(client=store))  # type: ignore[arg-type]
    job = manager.create_job("t")
    both_read = threading.Barrier(2)
    first_reads = [0]
    lock = threading.Lock()
    real_get = store.get

    def get(key: str) -> str | None:
        value = real_get(key)
        with lock:
            first_reads[0] += 1
            wait = first_reads[0] <= 2
        if wait:
            both_read.wait(5)  # force the interleaving: both read, then both write
        return value

    store.get = get  # type: ignore[method-assign]
    outcomes: list[str] = []

    def claim() -> None:
        outcomes.append(manager.claim_job(job.job_id).outcome.value)

    threads = [threading.Thread(target=claim) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(10)

    assert sorted(outcomes) == ["claimed", "duplicate"]
    assert manager.get_job(job.job_id).status == JobStatus.RECEIVED
