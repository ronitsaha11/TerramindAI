"""Atomic job claims and race-safe transitions.

Every TaskManager transition is read -> decide -> compare-and-set. These tests
force the interleaving that broke the old read-then-write code (both writers
read the same version before either writes) and check that exactly one wins.

The Redis job store runs a Lua compare-and-set. Here it is driven through
``AtomicFakeRedis``, which executes that script's semantics under a lock, the
way Redis runs a script without interleaving other commands. Tests marked
``real_redis`` run the actual Lua against a real, disposable Redis when
TERRAMIND_TEST_REDIS_URL is set; they are skipped otherwise, so the suite stays
hermetic and can never reach a developer's own Redis by default.
"""

import os
import threading
import time
import uuid
from collections.abc import Callable, Iterator
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
import redis
from celery import Celery
from celery.contrib.testing.worker import start_worker

from src.ai.models import InferenceResult, PredictionMetadata
from src.async_processing.enums import JobStatus
from src.async_processing.exceptions import (
    JobNotFoundError,
    JobStateError,
    JobStoreUnavailableError,
)
from src.async_processing.interfaces import InMemoryJobStore, JobStoreProtocol
from src.async_processing.manager import ClaimOutcome, TaskManager
from src.async_processing.models import JobProgress
from src.async_processing.redis_store import RedisJobStore
from src.async_processing.service import JobService
from src.async_processing.tasks import ai_tasks
from tests.unit.async_processing.redis_cas import compare_and_set, range_by_score

REDIS_URL_ENV = "TERRAMIND_TEST_REDIS_URL"


class AtomicFakeRedis:
    """In-memory redis client whose compare-and-set is genuinely atomic."""

    def __init__(self) -> None:
        self.data: dict[str, str] = {}
        self.zsets: dict[str, dict[str, float]] = {}
        self.lock = threading.Lock()
        self.down = False

    def _check(self) -> None:
        if self.down:
            raise redis.exceptions.ConnectionError("Error 111 connecting")

    def set(self, key: str, value: str) -> None:
        self._check()
        with self.lock:
            self.data[key] = value

    def get(self, key: str) -> str | None:
        self._check()
        with self.lock:
            return self.data.get(key)

    def delete(self, key: str) -> None:
        with self.lock:
            self.data.pop(key, None)

    def keys(self, pattern: str) -> list[str]:
        with self.lock:
            return [k for k in self.data if k.startswith(pattern.rstrip("*"))]

    def eval(self, script: str, numkeys: int, *args: Any) -> int:
        self._check()
        with self.lock:
            return compare_and_set(self.data, self.zsets, numkeys, args)

    def zrangebyscore(
        self, key: str, low: str, high: float, start: int, num: int
    ) -> list[str]:
        self._check()
        with self.lock:
            return range_by_score(self.zsets, key, high, num)

    def zrem(self, key: str, member: str) -> None:
        with self.lock:
            self.zsets.get(key, {}).pop(member, None)


@pytest.fixture
def real_redis() -> Iterator[redis.Redis]:
    url = os.environ.get(REDIS_URL_ENV)
    if not url:
        pytest.skip(f"set {REDIS_URL_ENV} to a disposable Redis to run this")
    client = redis.Redis.from_url(url, decode_responses=True)
    # Refuse anything that already holds data: never a real environment.
    if client.dbsize() != 0:
        pytest.fail(f"{REDIS_URL_ENV} must point at an empty, disposable Redis DB")
    try:
        yield client
    finally:
        client.flushdb()


STORES = pytest.mark.parametrize(
    "make_store",
    [
        pytest.param(InMemoryJobStore, id="in-memory"),
        pytest.param(
            lambda: RedisJobStore(client=AtomicFakeRedis()),  # type: ignore[arg-type]
            id="redis-store",
        ),
    ],
)


def _in_status(manager: TaskManager, status: JobStatus) -> uuid.UUID:
    """Create a job and walk it to ``status`` through valid transitions."""
    job_id = manager.create_job("t").job_id
    if status is JobStatus.PENDING:
        return job_id
    if status is JobStatus.CANCELLED:
        manager.cancel_job(job_id)
        return job_id
    manager.acknowledge_receipt(job_id)
    if status is JobStatus.RECEIVED:
        return job_id
    manager.start_job(job_id)
    if status is JobStatus.STARTED:
        return job_id
    if status is JobStatus.PROCESSING:
        manager.update_progress(
            job_id, JobProgress(percentage=10, current_step=1, total_steps=6)
        )
    elif status is JobStatus.SUCCESS:
        manager.mark_success(job_id, "local://r")
    elif status is JobStatus.FAILURE:
        manager.mark_failure(job_id, "boom")
    elif status is JobStatus.RETRY:
        manager.mark_retry(job_id)
    return job_id


# --- claim outcomes ----------------------------------------------------------


@STORES
@pytest.mark.parametrize(
    ("status", "outcome"),
    [
        (JobStatus.PENDING, ClaimOutcome.CLAIMED),
        (JobStatus.RETRY, ClaimOutcome.CLAIMED),
        (JobStatus.RECEIVED, ClaimOutcome.DUPLICATE),
        (JobStatus.STARTED, ClaimOutcome.DUPLICATE),
        (JobStatus.PROCESSING, ClaimOutcome.DUPLICATE),
        (JobStatus.SUCCESS, ClaimOutcome.NOT_CLAIMABLE),
        (JobStatus.FAILURE, ClaimOutcome.NOT_CLAIMABLE),
        (JobStatus.CANCELLED, ClaimOutcome.NOT_CLAIMABLE),
    ],
)
def test_claim_outcome_for_every_status(
    make_store: Callable[[], JobStoreProtocol],
    status: JobStatus,
    outcome: ClaimOutcome,
) -> None:
    manager = TaskManager(make_store())
    job_id = _in_status(manager, status)
    before = manager.get_job(job_id)

    claim = manager.claim_job(job_id)

    assert claim.outcome is outcome
    after = manager.get_job(job_id)
    if outcome is ClaimOutcome.CLAIMED:
        assert after.status is JobStatus.RECEIVED
    else:
        assert after == before  # a refused claim writes nothing


@STORES
def test_claim_of_a_missing_job(make_store: Callable[[], JobStoreProtocol]) -> None:
    claim = TaskManager(make_store()).claim_job(uuid.uuid4())

    assert claim.outcome is ClaimOutcome.NOT_FOUND
    assert claim.job is None


@STORES
def test_a_job_is_claimed_once_then_once_more_per_retry(
    make_store: Callable[[], JobStoreProtocol],
) -> None:
    manager = TaskManager(make_store())
    job_id = manager.create_job("t").job_id

    assert manager.claim_job(job_id).claimed
    assert manager.claim_job(job_id).outcome is ClaimOutcome.DUPLICATE
    manager.start_job(job_id)
    manager.mark_retry(job_id)
    assert manager.claim_job(job_id).claimed
    assert manager.claim_job(job_id).outcome is ClaimOutcome.DUPLICATE


def test_store_outage_during_a_claim_is_never_a_claim() -> None:
    client = AtomicFakeRedis()
    manager = TaskManager(RedisJobStore(client=client))  # type: ignore[arg-type]
    job_id = manager.create_job("t").job_id
    client.down = True

    with pytest.raises(JobStoreUnavailableError):
        manager.claim_job(job_id)

    client.down = False
    assert manager.get_job(job_id).status is JobStatus.PENDING


def test_store_client_is_never_replaced_by_the_real_redis() -> None:
    """An empty test double is falsy-looking data, not "no client"."""

    class EmptyFalsyClient(AtomicFakeRedis):
        def __len__(self) -> int:
            return 0

    client = EmptyFalsyClient()
    store = RedisJobStore(client=client)  # type: ignore[arg-type]

    assert store.redis is client


# --- forced races --------------------------------------------------------------


class Interleave:
    """Make the next ``parties`` read_job calls all finish before any returns.

    That is the schedule the old read-then-write code lost: every writer reads
    the same version, then every writer writes.
    """

    def __init__(self, store: JobStoreProtocol, parties: int) -> None:
        self.barrier = threading.Barrier(parties, timeout=10)
        self.armed = parties
        self.lock = threading.Lock()
        real = store.read_job

        def read_job(job_id: uuid.UUID) -> Any:
            result = real(job_id)
            with self.lock:
                wait = self.armed > 0
                self.armed -= 1
            if wait:
                self.barrier.wait()
            return result

        store.read_job = read_job  # type: ignore[method-assign]


def _run_concurrently(*actions: Callable[[], Any]) -> list[Any]:
    results: list[Any] = [None] * len(actions)

    def run(i: int) -> None:
        try:
            results[i] = actions[i]()
        except Exception as exc:  # noqa: BLE001 - the test inspects it
            results[i] = exc

    threads = [threading.Thread(target=run, args=(i,)) for i in range(len(actions))]
    for t in threads:
        t.start()
    for t in threads:
        t.join(15)
        assert not t.is_alive()
    return results


@STORES
@pytest.mark.parametrize("start", [JobStatus.PENDING, JobStatus.RETRY])
def test_two_simultaneous_claims_exactly_one_wins(
    make_store: Callable[[], JobStoreProtocol], start: JobStatus
) -> None:
    store = make_store()
    manager = TaskManager(store)
    job_id = _in_status(manager, start)
    Interleave(store, parties=2)

    a, b = _run_concurrently(
        lambda: manager.claim_job(job_id), lambda: manager.claim_job(job_id)
    )

    assert sorted([a.outcome, b.outcome]) == sorted(
        [ClaimOutcome.CLAIMED, ClaimOutcome.DUPLICATE]
    )
    assert manager.get_job(job_id).status is JobStatus.RECEIVED


@STORES
def test_many_simultaneous_claims_exactly_one_wins(
    make_store: Callable[[], JobStoreProtocol],
) -> None:
    store = make_store()
    manager = TaskManager(store)
    for _ in range(25):
        job_id = manager.create_job("t").job_id
        outcomes = _run_concurrently(*[lambda j=job_id: manager.claim_job(j)] * 8)
        assert [o.outcome for o in outcomes].count(ClaimOutcome.CLAIMED) == 1


@STORES
def test_cancel_racing_a_finishing_worker_never_overwrites_either(
    make_store: Callable[[], JobStoreProtocol],
) -> None:
    store = make_store()
    manager = TaskManager(store)
    job_id = _in_status(manager, JobStatus.PROCESSING)
    Interleave(store, parties=2)

    finish, cancel = _run_concurrently(
        lambda: manager.mark_success(job_id, "local://r"),
        lambda: manager.cancel_job(job_id),
    )

    final = manager.get_job(job_id).status
    if final is JobStatus.SUCCESS:
        assert isinstance(cancel, JobStateError)
    else:
        assert final is JobStatus.CANCELLED
        assert isinstance(finish, JobStateError)


@STORES
def test_progress_update_cannot_revive_a_cancelled_job(
    make_store: Callable[[], JobStoreProtocol],
) -> None:
    store = make_store()
    manager = TaskManager(store)
    job_id = _in_status(manager, JobStatus.PROCESSING)
    progress = JobProgress(percentage=50, current_step=3, total_steps=6)
    Interleave(store, parties=2)

    update, cancel = _run_concurrently(
        lambda: manager.update_progress(job_id, progress),
        lambda: manager.cancel_job(job_id),
    )

    # Either order ends CANCELLED. If the cancel landed first, the progress
    # update was re-decided against CANCELLED and refused; if the update landed
    # first, the cancel was re-decided against PROCESSING and still applies.
    assert manager.get_job(job_id).status is JobStatus.CANCELLED
    assert not isinstance(cancel, Exception)
    assert isinstance(update, JobStateError) or update.status is JobStatus.PROCESSING


@STORES
def test_claim_racing_a_cancel_never_revives_the_job(
    make_store: Callable[[], JobStoreProtocol],
) -> None:
    store = make_store()
    manager = TaskManager(store)
    job_id = manager.create_job("t").job_id
    Interleave(store, parties=2)

    claim, cancel = _run_concurrently(
        lambda: manager.claim_job(job_id), lambda: manager.cancel_job(job_id)
    )

    # Either order ends CANCELLED: a claim that lost is refused, and a claim
    # that won leaves RECEIVED, which the cancel (re-decided) still cancels.
    assert manager.get_job(job_id).status is JobStatus.CANCELLED
    assert not isinstance(cancel, Exception)
    if claim.claimed:
        # The winning delivery then cannot start the cancelled job.
        with pytest.raises(JobStateError):
            manager.start_job(job_id)
    else:
        assert claim.outcome is ClaimOutcome.NOT_CLAIMABLE


# --- the same races against real Redis (opt-in) ---------------------------------


@pytest.mark.parametrize("start", [JobStatus.PENDING, JobStatus.RETRY])
def test_real_redis_two_simultaneous_claims_exactly_one_wins(
    real_redis: redis.Redis, start: JobStatus
) -> None:
    store = RedisJobStore(client=real_redis)
    manager = TaskManager(store)
    job_id = _in_status(manager, start)
    Interleave(store, parties=2)

    a, b = _run_concurrently(
        lambda: manager.claim_job(job_id), lambda: manager.claim_job(job_id)
    )

    assert sorted([a.outcome, b.outcome]) == sorted(
        [ClaimOutcome.CLAIMED, ClaimOutcome.DUPLICATE]
    )
    assert manager.get_job(job_id).status is JobStatus.RECEIVED


def test_real_redis_many_simultaneous_claims_exactly_one_wins(
    real_redis: redis.Redis,
) -> None:
    manager = TaskManager(RedisJobStore(client=real_redis))
    for _ in range(50):
        job_id = manager.create_job("t").job_id
        outcomes = _run_concurrently(*[lambda j=job_id: manager.claim_job(j)] * 8)
        assert [o.outcome for o in outcomes].count(ClaimOutcome.CLAIMED) == 1


def test_real_redis_compare_and_set_semantics(real_redis: redis.Redis) -> None:
    store = RedisJobStore(client=real_redis)
    manager = TaskManager(store)
    job_id = manager.create_job("t").job_id
    job, version = store.read_job(job_id)
    moved = job.model_copy(update={"status": JobStatus.RECEIVED})

    assert store.replace_job(moved, version) is True
    assert store.replace_job(moved, version) is False  # stale version
    real_redis.delete(f"job:{job_id}")
    with pytest.raises(JobNotFoundError):
        store.replace_job(moved, version)


# --- two real Celery deliveries of the same job -----------------------------


@pytest.fixture
def celery_worker_app(monkeypatch: pytest.MonkeyPatch) -> Iterator[Celery]:
    # Celery reads these environment variables in preference to app.conf, so
    # where they are set (a container) the overrides below would be ignored.
    monkeypatch.delenv("CELERY_BROKER_URL", raising=False)
    monkeypatch.delenv("CELERY_RESULT_BACKEND", raising=False)
    app = ai_tasks.app
    keys = ("broker_url", "result_backend", "broker_connection_retry_on_startup")
    saved = {key: app.conf[key] for key in keys}
    app.conf.update(
        broker_url="memory://",
        result_backend="cache+memory://",
        broker_connection_retry_on_startup=False,
    )
    try:
        with start_worker(
            app,
            pool="threads",
            concurrency=2,
            perform_ping_check=False,
            loglevel="WARNING",
            shutdown_timeout=10,
        ):
            yield app
    finally:
        app.conf.update(saved)


class CountingAI:
    def __init__(self) -> None:
        self.calls = 0
        self.lock = threading.Lock()

    async def execute_inference(self, request: Any) -> InferenceResult:
        with self.lock:
            self.calls += 1
        time.sleep(0.2)  # long enough that both deliveries are in flight
        return InferenceResult(
            request_id=uuid.uuid4(),
            prediction_metadata=PredictionMetadata(
                execution_time_ms=1.0, model_version="1.0"
            ),
            result_data={},
        )


def test_two_real_celery_deliveries_run_the_pipeline_once(
    celery_worker_app: Celery,
) -> None:
    store = RedisJobStore(client=AtomicFakeRedis())  # type: ignore[arg-type]
    manager = TaskManager(store)
    registry = MagicMock()
    registry.lookup.return_value = ai_tasks.run_ai_inference_task
    service = JobService(manager, registry, celery_worker_app)
    ai = CountingAI()
    request = {
        "project_id": str(uuid.uuid4()),
        "scene_id": "scene-1",
        "model_id": "segformer-b0",
        "parameters": {"raw_data": [[0, 255]]},
    }

    with (
        patch.object(ai_tasks, "get_task_manager", return_value=manager),
        patch.object(ai_tasks, "_build_ai_service", return_value=ai),
    ):
        # Both deliveries' claims read PENDING before either writes.
        Interleave(store, parties=2)
        job_id = service.submit_ai_inference(dict(request))
        ai_tasks.run_ai_inference_task.apply_async(  # the duplicate delivery
            kwargs={"job_id_str": str(job_id), "request_data": dict(request)},
            task_id=str(job_id),
        )
        deadline = time.monotonic() + 15
        while manager.get_job(job_id).status is not JobStatus.SUCCESS:
            assert time.monotonic() < deadline, manager.get_job(job_id).status
            time.sleep(0.05)
        time.sleep(0.5)  # let the loser finish too

    assert ai.calls == 1
    job = manager.get_job(job_id)
    assert job.status is JobStatus.SUCCESS
    assert job.progress is not None and job.progress.percentage == 100.0


# --- cancelled jobs on a real worker: revoked, final, never revived ------------


class BlockingAI(CountingAI):
    def __init__(self) -> None:
        super().__init__()
        self.running = threading.Event()
        self.release = threading.Event()

    async def execute_inference(self, request: Any) -> InferenceResult:
        self.running.set()
        assert self.release.wait(10)
        return await super().execute_inference(request)


def test_cancelled_job_is_revoked_refuses_retry_and_ignores_stale_delivery(
    celery_worker_app: Celery,
) -> None:
    from celery.worker import state as worker_state

    from src.async_processing.exceptions import JobRetryError

    manager = TaskManager(RedisJobStore(client=AtomicFakeRedis()))  # type: ignore[arg-type]
    registry = MagicMock()
    registry.lookup.return_value = ai_tasks.run_ai_inference_task
    service = JobService(manager, registry, celery_worker_app)
    ai = BlockingAI()
    request = {
        "project_id": str(uuid.uuid4()),
        "scene_id": "scene-1",
        "model_id": "segformer-b0",
        "parameters": {"raw_data": [[0, 255]]},
    }
    real_apply = ai_tasks.run_ai_inference_task.apply_async
    published: list[str] = []

    def counting_apply(*args: Any, **kwargs: Any) -> Any:
        published.append(kwargs["task_id"])
        return real_apply(*args, **kwargs)

    with (
        patch.object(ai_tasks, "get_task_manager", return_value=manager),
        patch.object(ai_tasks, "_build_ai_service", return_value=ai),
        patch.object(ai_tasks.run_ai_inference_task, "apply_async", counting_apply),
    ):
        job_id = service.submit_ai_inference(dict(request))
        assert ai.running.wait(10)
        service.cancel_job(job_id)
        ai.release.set()
        time.sleep(1.0)
        assert manager.get_job(job_id).status is JobStatus.CANCELLED
        assert str(job_id) in worker_state.revoked  # the worker saw the revoke

        with pytest.raises(JobRetryError, match="cancelled"):
            service.retry_job(job_id)
        assert published == [str(job_id)]  # the retry published nothing

        # A stale copy of the message, even on a worker that never saw the
        # revoke, is refused by the claim.
        worker_state.revoked.discard(str(job_id))
        counting_apply(
            kwargs={"job_id_str": str(job_id), "request_data": dict(request)},
            task_id=str(job_id),
        )
        time.sleep(1.0)

    assert manager.get_job(job_id).status is JobStatus.CANCELLED
    assert ai.calls == 1  # only the run that was cancelled mid-flight
