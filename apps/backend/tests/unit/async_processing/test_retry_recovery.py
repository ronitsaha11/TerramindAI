"""Durable retries: a retry owed to a job survives a lost publish.

A worker records the retry on the job (attempt + intent, indexed) in the same
compare-and-set that moves it to RETRY, then publishes it. The reconciler
publishes any owed retry whose publish failed or was lost, and a delivery
claims the job only with the attempt the job is waiting for.
"""

import datetime
import os
import threading
import time
import uuid
from collections.abc import Iterator
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
import redis
from celery import Celery
from celery.canvas import Signature
from celery.contrib.testing.worker import start_worker
from celery.exceptions import Reject, Retry
from kombu.exceptions import OperationalError

from src.ai.exceptions import ModelLoadError
from src.ai.models import InferenceResult, PredictionMetadata
from src.async_processing.enums import JobStatus
from src.async_processing.exceptions import JobStoreUnavailableError
from src.async_processing.interfaces import InMemoryJobStore, JobStoreProtocol
from src.async_processing.manager import ClaimOutcome, TaskManager
from src.async_processing.reconciler import Outcome, RetryReconciler
from src.async_processing.redis_store import RETRY_INDEX_KEY, RedisJobStore
from src.async_processing.retry_intent import (
    IntentState,
    RetryIntent,
    attempt_of,
    intent_of,
)
from src.async_processing.service import JobService
from src.async_processing.tasks import ai_tasks
from src.async_processing.tasks.retry import retry_or_give_up
from tests.unit.async_processing.redis_cas import compare_and_set, range_by_score

REDIS_URL_ENV = "TERRAMIND_TEST_REDIS_URL"
REQUEST = {
    "project_id": "6f1c2a3e-0000-4000-8000-000000000001",
    "scene_id": "scene-1",
    "model_id": "segformer-b0",
    "parameters": {"raw_data": [[0, 255]]},
}
TASK = "run_ai_inference_task"


class FakeRedis:
    """In-memory redis client with the job store's script and sorted set."""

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


@pytest.fixture(params=["memory-store", "redis-store", "real-redis"])
def store(request: pytest.FixtureRequest) -> JobStoreProtocol:
    if request.param == "memory-store":
        return InMemoryJobStore()
    if request.param == "redis-store":
        return RedisJobStore(client=FakeRedis())  # type: ignore[arg-type]
    client = request.getfixturevalue("real_redis")
    return RedisJobStore(client=client)


@pytest.fixture
def manager(store: JobStoreProtocol) -> TaskManager:
    return TaskManager(store)


def _now() -> datetime.datetime:
    return datetime.datetime.now(datetime.UTC)


def _running_job(manager: TaskManager) -> uuid.UUID:
    job = manager.create_job(TASK, metadata={"request_data": dict(REQUEST)})
    assert manager.claim_job(job.job_id, 0).outcome is ClaimOutcome.CLAIMED
    manager.start_job(job.job_id)
    return job.job_id


def _owed(
    manager: TaskManager, *, due_in: float = 0.0, grace: float = 0.0
) -> uuid.UUID:
    job_id = _running_job(manager)
    manager.mark_retry(
        job_id,
        retries=1,
        due_at=_now() + datetime.timedelta(seconds=due_in),
        grace=grace,
    )
    return job_id


def _intent(manager: TaskManager, job_id: uuid.UUID) -> RetryIntent:
    intent = intent_of(manager.get_job(job_id))
    assert intent is not None
    return intent


def _due(manager: TaskManager, seconds: float = 0.0) -> list[uuid.UUID]:
    return manager.due_retry_jobs(_now() + datetime.timedelta(seconds=seconds), 100)


# --- the record and its index -------------------------------------------------


def test_mark_retry_records_the_next_attempt_and_indexes_it(
    manager: TaskManager,
) -> None:
    job_id = _running_job(manager)
    due = _now() + datetime.timedelta(seconds=30)

    job = manager.mark_retry(job_id, retries=2, due_at=due, grace=10)

    assert job.status is JobStatus.RETRY
    assert attempt_of(job) == 1
    intent = _intent(manager, job_id)
    assert (intent.attempt, intent.retries, intent.state) == (
        1,
        2,
        IntentState.SCHEDULED,
    )
    assert intent.due_at == due
    assert intent.next_check_at == due + datetime.timedelta(seconds=10)
    # Indexed by its next check: not due before it, due after it.
    assert _due(manager, 39) == []
    assert _due(manager, 41) == [job_id]


@pytest.mark.parametrize(
    "leave",
    ["claim", "cancel"],
)
def test_leaving_retry_removes_the_intent_and_the_index_entry(
    manager: TaskManager, leave: str
) -> None:
    job_id = _owed(manager)
    assert _due(manager) == [job_id]

    if leave == "claim":
        assert manager.claim_job(job_id, 1).outcome is ClaimOutcome.CLAIMED
    else:
        manager.cancel_job(job_id)

    assert intent_of(manager.get_job(job_id)) is None
    assert _due(manager, 3600) == []


def test_failure_and_manual_requeue_keep_the_index_in_step(
    manager: TaskManager,
) -> None:
    job_id = _running_job(manager)
    manager.mark_failure(job_id, "boom")
    assert _due(manager, 3600) == []

    job = manager.requeue_for_retry(job_id)

    # A manual re-run: next attempt, fresh retry budget, due now.
    assert job.status is JobStatus.RETRY and attempt_of(job) == 1
    intent = _intent(manager, job_id)
    assert intent.retries == 0
    assert _due(manager, 3600) == [job_id]


def test_due_jobs_are_returned_earliest_first_and_bounded(
    manager: TaskManager,
) -> None:
    late = _owed(manager, due_in=-10)
    early = _owed(manager, due_in=-20)
    _owed(manager, due_in=600)  # not due

    assert manager.due_retry_jobs(_now(), 100) == [early, late]
    assert manager.due_retry_jobs(_now(), 1) == [early]


def test_index_is_not_under_the_job_key_prefix(real_redis: redis.Redis) -> None:
    manager = TaskManager(RedisJobStore(client=real_redis))
    job_id = _owed(manager)

    assert real_redis.zscore(RETRY_INDEX_KEY, str(job_id)) is not None
    assert not RETRY_INDEX_KEY.startswith("job:")
    # list_jobs (KEYS job:*) still sees exactly the one job record.
    assert [j.job_id for j in manager.list_jobs()] == [job_id]


# --- attempt fencing ------------------------------------------------------------


def test_only_the_owed_attempt_can_claim(manager: TaskManager) -> None:
    job_id = _owed(manager)  # owed attempt 1

    # The original delivery (attempt 0), restored after its retry was
    # recorded, and a message from the future are both stale.
    assert manager.claim_job(job_id, 0).outcome is ClaimOutcome.STALE
    assert manager.claim_job(job_id, 2).outcome is ClaimOutcome.STALE
    assert manager.get_job(job_id).status is JobStatus.RETRY

    assert manager.claim_job(job_id, 1).outcome is ClaimOutcome.CLAIMED
    # A second delivery of the same attempt is a duplicate.
    assert manager.claim_job(job_id, 1).outcome is ClaimOutcome.DUPLICATE


@pytest.mark.parametrize("end", ["success", "failure", "cancel"])
def test_a_finished_job_refuses_every_attempt(manager: TaskManager, end: str) -> None:
    job_id = _running_job(manager)
    if end == "success":
        manager.mark_success(job_id, "ref")
    elif end == "failure":
        manager.mark_failure(job_id, "boom")
    else:
        manager.cancel_job(job_id)

    for attempt in (None, 0, 1):
        assert manager.claim_job(job_id, attempt).outcome is ClaimOutcome.NOT_CLAIMABLE


def test_a_message_without_an_attempt_still_claims(manager: TaskManager) -> None:
    # Published before attempts existed: no fence, as before.
    job_id = _owed(manager)
    assert manager.claim_job(job_id, None).outcome is ClaimOutcome.CLAIMED


# --- the worker's retry path ----------------------------------------------------


class FakeTask:
    """Enough of a bound Celery task for retry_or_give_up."""

    def __init__(self, retries: int = 0, outcome: type[Exception] = Retry) -> None:
        self.max_retries = 3
        self.default_retry_delay = 180
        self.request = MagicMock(retries=retries, kwargs={"job_id_str": "x"})
        self.outcome = outcome
        self.calls: list[dict[str, Any]] = []

    def retry(self, **kwargs: Any) -> Exception:
        self.calls.append(kwargs)
        if self.outcome is Reject:
            raise Reject(OperationalError("broker down"), requeue=False)
        raise Retry("scheduled")


def test_retry_is_recorded_before_it_is_published(manager: TaskManager) -> None:
    job_id = _running_job(manager)
    task = FakeTask(retries=1)
    seen: list[RetryIntent | None] = []
    original = task.retry

    def retry(**kwargs: Any) -> Exception:
        seen.append(intent_of(manager.get_job(job_id)))
        return original(**kwargs)

    task.retry = retry  # type: ignore[method-assign]

    with pytest.raises(Retry):
        retry_or_give_up(task, manager, job_id, ModelLoadError("x"))  # type: ignore[arg-type]

    [before_publish] = seen
    assert before_publish is not None and before_publish.attempt == 1
    [call] = task.calls
    # Published as the recorded attempt, due when the record says.
    assert call["kwargs"] == {"job_id_str": "x", "attempt": 1}
    assert call["eta"] == before_publish.due_at
    intent = _intent(manager, job_id)
    assert intent.retries == 2  # request.retries + 1, as Celery sends it
    assert intent.state is IntentState.PUBLISHED
    assert intent.publish_count == 1


def test_failed_retry_publish_leaves_it_owed_and_due(manager: TaskManager) -> None:
    job_id = _running_job(manager)
    task = FakeTask(outcome=Reject)

    with pytest.raises(Reject):
        retry_or_give_up(task, manager, job_id, ModelLoadError("x"))  # type: ignore[arg-type]

    job = manager.get_job(job_id)
    assert job.status is JobStatus.RETRY
    intent = _intent(manager, job_id)
    assert intent.state is IntentState.SCHEDULED
    assert intent.failures == 1
    # Due for the reconciler as soon as the retry itself is due.
    assert intent.next_check_at == intent.due_at
    assert _due(manager, 181) == [job_id]


def test_exhausted_retries_fail_without_recording_or_publishing(
    manager: TaskManager,
) -> None:
    from src.async_processing.exceptions import TaskExecutionError

    job_id = _running_job(manager)
    task = FakeTask(retries=3)

    with pytest.raises(TaskExecutionError):
        retry_or_give_up(task, manager, job_id, ModelLoadError("x"))  # type: ignore[arg-type]

    job = manager.get_job(job_id)
    assert job.status is JobStatus.FAILURE
    assert intent_of(job) is None and task.calls == []
    assert _due(manager, 3600) == []


# --- the reconciler -------------------------------------------------------------


class Broker:
    """Records publishes; can be made unreachable."""

    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []
        self.down = False
        self.max_retries = 3

    def apply_async(self, **kwargs: Any) -> None:
        if self.down:
            raise OperationalError("Error 111 connecting to broker")
        self.sent.append(kwargs)


def _reconciler(
    manager: TaskManager, broker: Broker, owner: str = "r1", **kwargs: Any
) -> RetryReconciler:
    registry = MagicMock()
    registry.lookup.return_value = broker
    options: dict[str, Any] = {
        "batch_size": 10,
        "lease_seconds": 30,
        "grace_seconds": 60,
        "max_backoff_seconds": 300,
    }
    options.update(kwargs)
    return RetryReconciler(manager, registry, owner=owner, **options)


def test_publishes_an_owed_retry_as_its_attempt(manager: TaskManager) -> None:
    job_id = _owed(manager)
    broker = Broker()

    result = _reconciler(manager, broker).run_once()

    assert result.outcomes == {job_id: Outcome.PUBLISHED}
    [message] = broker.sent
    assert message["task_id"] == str(job_id)
    assert message["kwargs"] == {
        "job_id_str": str(job_id),
        "request_data": REQUEST,
        "attempt": 1,
    }
    assert message["retries"] == 1
    intent = _intent(manager, job_id)
    assert intent.state is IntentState.PUBLISHED and intent.publish_count == 1
    assert intent.lease_owner is None
    # Not looked at again until the grace period has passed.
    assert intent.next_check_at >= _now() + datetime.timedelta(seconds=59)
    assert _reconciler(manager, broker).run_once().outcomes == {}


def test_not_due_retries_are_left_alone(manager: TaskManager) -> None:
    _owed(manager, due_in=600)
    broker = Broker()

    assert _reconciler(manager, broker).run_once().outcomes == {}
    assert broker.sent == []


def test_unclaimed_published_retry_is_published_again_after_grace(
    manager: TaskManager,
) -> None:
    job_id = _owed(manager)
    broker = Broker()
    reconciler = _reconciler(manager, broker)
    reconciler.run_once()

    later = _now() + datetime.timedelta(seconds=3600)
    assert reconciler.run_once(now=later).outcomes == {job_id: Outcome.PUBLISHED}
    assert [m["kwargs"]["attempt"] for m in broker.sent] == [1, 1]
    assert _intent(manager, job_id).publish_count == 2


def test_broker_down_backs_off_and_stops_the_pass(manager: TaskManager) -> None:
    first, second = _owed(manager, due_in=-2), _owed(manager, due_in=-1)
    broker = Broker()
    broker.down = True
    reconciler = _reconciler(manager, broker)

    result = reconciler.run_once()

    # One attempt, then the rest of the batch waits for the next pass.
    assert result.outcomes == {first: Outcome.BROKER_UNAVAILABLE}
    intent = _intent(manager, first)
    assert intent.failures == 1 and intent.lease_owner is None
    assert intent.next_check_at > _now()
    assert _due(manager) == [second]

    broker.down = False
    later = _now() + datetime.timedelta(seconds=3600)
    assert reconciler.run_once(now=later).outcomes == {
        second: Outcome.PUBLISHED,
        first: Outcome.PUBLISHED,
    }
    assert _intent(manager, first).failures == 0


def test_backoff_grows_with_consecutive_failures(manager: TaskManager) -> None:
    job_id = _owed(manager)
    broker = Broker()
    broker.down = True
    reconciler = _reconciler(manager, broker)
    waits = []
    now = _now()
    for _ in range(8):
        reconciler.run_once(now=now)
        intent = _intent(manager, job_id)
        waits.append((intent.next_check_at - now).total_seconds())
        now = intent.next_check_at

    assert _intent(manager, job_id).failures == 8
    assert waits[-1] > waits[0]
    assert max(waits) <= 300


def test_a_lease_keeps_a_second_reconciler_out(manager: TaskManager) -> None:
    job_id = _owed(manager)
    broker = Broker()
    now = _now()
    first, second = _reconciler(manager, broker, "a"), _reconciler(manager, broker, "b")

    # "a" leases it, then stops before publishing (a crash).
    assert first._lease_job(job_id, now) is not None
    assert _intent(manager, job_id).lease_owner == "a"

    assert second.run_once(now=now).outcomes == {}
    assert broker.sent == []

    # Once the lease has expired, "b" takes it over and publishes.
    expired = now + datetime.timedelta(seconds=31)
    assert second.run_once(now=expired).outcomes == {job_id: Outcome.PUBLISHED}
    assert len(broker.sent) == 1
    assert _intent(manager, job_id).lease_owner is None


def test_concurrent_reconcilers_publish_each_retry_once(manager: TaskManager) -> None:
    jobs = [_owed(manager) for _ in range(20)]
    broker = Broker()
    reconcilers = [
        _reconciler(manager, broker, f"r{i}", batch_size=50) for i in range(4)
    ]
    barrier = threading.Barrier(len(reconcilers))
    now = _now()

    def run(reconciler: RetryReconciler) -> None:
        barrier.wait()
        reconciler.run_once(now=now)

    threads = [threading.Thread(target=run, args=(r,)) for r in reconcilers]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(10)

    published = sorted(m["task_id"] for m in broker.sent)
    assert published == sorted(str(j) for j in jobs)


def test_cancelled_or_claimed_jobs_are_never_published(manager: TaskManager) -> None:
    cancelled, claimed = _owed(manager), _owed(manager)
    manager.cancel_job(cancelled)
    manager.claim_job(claimed, 1)
    broker = Broker()

    assert _reconciler(manager, broker).run_once().outcomes == {}
    assert broker.sent == []


def test_job_claimed_during_publish_is_not_touched_afterwards(
    manager: TaskManager,
) -> None:
    job_id = _owed(manager)
    broker = Broker()
    real_send = broker.apply_async

    def send_while_a_worker_claims(**kwargs: Any) -> None:
        # The worker's own retry lands while the reconciler publishes.
        assert manager.claim_job(job_id, 1).outcome is ClaimOutcome.CLAIMED
        real_send(**kwargs)

    broker.apply_async = send_while_a_worker_claims  # type: ignore[method-assign]
    _reconciler(manager, broker).run_once()

    # The extra message is refused as a duplicate; the record is the worker's.
    job = manager.get_job(job_id)
    assert job.status is JobStatus.RECEIVED and intent_of(job) is None
    assert manager.claim_job(job_id, 1).outcome is ClaimOutcome.DUPLICATE


def test_over_budget_intent_fails_the_job_without_publishing(
    manager: TaskManager,
) -> None:
    job_id = _running_job(manager)
    manager.mark_retry(job_id, retries=4, grace=0)  # max_retries is 3
    broker = Broker()

    result = _reconciler(manager, broker).run_once()

    assert result.outcomes == {job_id: Outcome.ABANDONED}
    job = manager.get_job(job_id)
    assert job.status is JobStatus.FAILURE and intent_of(job) is None
    assert broker.sent == []


def test_legacy_retry_records_without_an_intent_are_not_adopted(
    manager: TaskManager, store: JobStoreProtocol
) -> None:
    job = manager.create_job(TASK, metadata={"request_data": dict(REQUEST)})
    record, version = store.read_job(job.job_id)
    store.replace_job(record.model_copy(update={"status": JobStatus.RETRY}), version)

    assert _due(manager, 3600) == []


def test_store_outage_backs_off_and_recovers() -> None:
    client = FakeRedis()
    manager = TaskManager(RedisJobStore(client=client))  # type: ignore[arg-type]
    job_id = _owed(manager)
    broker = Broker()
    reconciler = _reconciler(manager, broker)
    client.down = True

    with pytest.raises(JobStoreUnavailableError):
        reconciler.run_once()

    stop = threading.Event()
    thread = threading.Thread(target=reconciler.run_forever, args=(stop, 0.05))
    thread.start()
    time.sleep(0.2)
    assert broker.sent == []
    client.down = False
    deadline = time.monotonic() + 10
    while not broker.sent:
        assert time.monotonic() < deadline
        time.sleep(0.05)
    stop.set()
    thread.join(5)
    assert not thread.is_alive()
    assert broker.sent[0]["task_id"] == str(job_id)


# --- end to end on a real Celery worker --------------------------------------


@pytest.fixture
def no_real_redis(monkeypatch: pytest.MonkeyPatch) -> list[tuple[Any, ...]]:
    """Fail any command sent to a real Redis server, before it is sent.

    The app's default broker and result backend point at localhost, which on
    a developer machine is a live Redis. Nothing in these tests may reach it.
    """
    attempted: list[tuple[Any, ...]] = []

    def refuse(self: redis.Redis, *args: Any, **options: Any) -> Any:
        attempted.append(args)
        raise AssertionError(f"test tried to use a real Redis: {args[:1]}")

    monkeypatch.setattr(redis.Redis, "execute_command", refuse)
    return attempted


@pytest.fixture
def celery_worker_app(
    no_real_redis: list[tuple[Any, ...]], monkeypatch: pytest.MonkeyPatch
) -> Iterator[Celery]:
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


class FlakyAI:
    """Fails transiently on its first call, then succeeds."""

    def __init__(self) -> None:
        self.calls = 0
        self.lock = threading.Lock()

    async def execute_inference(self, request: Any) -> InferenceResult:
        with self.lock:
            self.calls += 1
            first = self.calls == 1
        if first:
            raise ModelLoadError("model server restarting")
        return InferenceResult(
            request_id=uuid.uuid4(),
            prediction_metadata=PredictionMetadata(
                execution_time_ms=1.0, model_version="1.0"
            ),
            result_data={},
        )


def _wait_for(manager: TaskManager, job_id: uuid.UUID, status: JobStatus) -> None:
    deadline = time.monotonic() + 15
    while manager.get_job(job_id).status is not status:
        assert time.monotonic() < deadline, manager.get_job(job_id).status
        time.sleep(0.05)


def test_lost_retry_publish_is_recovered_and_runs_once(
    celery_worker_app: Celery, no_real_redis: list[tuple[Any, ...]]
) -> None:
    manager = TaskManager(RedisJobStore(client=FakeRedis()))  # type: ignore[arg-type]
    registry = MagicMock()
    registry.lookup.return_value = ai_tasks.run_ai_inference_task
    service = JobService(manager, registry, celery_worker_app)
    ai = FlakyAI()
    real_apply_async = Signature.apply_async

    def broker_refuses_retry(self: Signature, *args: Any, **kwargs: Any) -> Any:
        raise OperationalError("Error 111 connecting to broker")

    with (
        patch.object(ai_tasks, "get_task_manager", return_value=manager),
        patch.object(ai_tasks, "_build_ai_service", return_value=ai),
        patch.object(ai_tasks.run_ai_inference_task, "default_retry_delay", 0),
        # Task.retry publishes through Signature.apply_async; the first
        # dispatch and the reconciler do not.
        patch.object(Signature, "apply_async", broker_refuses_retry),
    ):
        job_id = service.submit_ai_inference(dict(REQUEST))
        _wait_for(manager, job_id, JobStatus.RETRY)
        time.sleep(0.5)  # the failed delivery is rejected; nothing else comes
        assert manager.get_job(job_id).status is JobStatus.RETRY
        assert ai.calls == 1

        # The original delivery (attempt 0) arriving again is stale.
        ai_tasks.run_ai_inference_task.apply_async(
            kwargs={"job_id_str": str(job_id), "request_data": dict(REQUEST)}
            | {"attempt": 0},
            task_id=str(job_id),
        )
        time.sleep(0.5)
        assert ai.calls == 1

        reconciler = RetryReconciler(manager, registry, owner="e2e")
        assert reconciler.run_once().outcomes == {job_id: Outcome.PUBLISHED}
        _wait_for(manager, job_id, JobStatus.SUCCESS)

        # A second publish of the same attempt (a lost confirmation) is refused.
        ai_tasks.run_ai_inference_task.apply_async(
            kwargs={"job_id_str": str(job_id), "request_data": dict(REQUEST)}
            | {"attempt": 1},
            task_id=str(job_id),
        )
        time.sleep(0.5)

    assert real_apply_async is Signature.apply_async
    assert no_real_redis == []
    assert ai.calls == 2
    job = manager.get_job(job_id)
    assert job.status is JobStatus.SUCCESS
    assert attempt_of(job) == 1 and intent_of(job) is None


# --- cancelling never revokes a task id it did not cancel ---------------------


def _cancel_service(manager: TaskManager) -> tuple[JobService, MagicMock]:
    celery_app = MagicMock()
    return JobService(manager, MagicMock(), celery_app), celery_app


def test_cancel_that_loses_to_a_finishing_worker_revokes_nothing(
    manager: TaskManager,
) -> None:
    from src.async_processing.exceptions import JobStateError

    job_id = _running_job(manager)
    service, celery_app = _cancel_service(manager)
    real_cancel = manager.cancel_job

    def worker_fails_it_first(job: uuid.UUID) -> Any:
        manager.mark_failure(job, "boom")
        return real_cancel(job)

    with (
        patch.object(manager, "cancel_job", side_effect=worker_fails_it_first),
        pytest.raises(JobStateError),
    ):
        service.cancel_job(job_id)

    # The job id was never revoked, so a manual retry of the failed job
    # cannot be discarded by the workers.
    celery_app.control.revoke.assert_not_called()
    assert manager.get_job(job_id).status is JobStatus.FAILURE


def test_cancel_holds_even_when_the_revoke_cannot_be_sent(
    manager: TaskManager,
) -> None:
    job_id = _owed(manager)
    service, celery_app = _cancel_service(manager)
    celery_app.control.revoke.side_effect = OperationalError("broker down")

    job = service.cancel_job(job_id)

    assert job.status is JobStatus.CANCELLED
    assert intent_of(manager.get_job(job_id)) is None
    assert _due(manager, 3600) == []
    # The worker that was running it can write nothing more.
    for attempt in (None, 0, 1):
        assert manager.claim_job(job_id, attempt).outcome is ClaimOutcome.NOT_CLAIMABLE
