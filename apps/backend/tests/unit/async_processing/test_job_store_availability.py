"""Redis availability: job store outages are 503s, distinct from broker outages.

These run the real RedisJobStore, TaskManager and JobService, with only the
Redis client and the Celery task replaced, so the exception translation and
the job state machine are both exercised for real.
"""

import uuid
from collections.abc import AsyncGenerator
from typing import Any
from unittest.mock import MagicMock

import httpx
import pytest
import redis
from httpx import ASGITransport
from kombu.exceptions import EncodeError, OperationalError
from pydantic import ValidationError

from src.api.dependencies import get_job_service
from src.async_processing.enums import JobStatus
from src.async_processing.exceptions import (
    JobDispatchError,
    JobNotFoundError,
    JobRetryError,
    JobStoreUnavailableError,
)
from src.async_processing.manager import TaskManager
from src.async_processing.redis_store import RedisJobStore
from src.async_processing.service import JobService
from src.main import app
from tests.unit.async_processing.redis_cas import compare_and_set, range_by_score

# What redis-py raises when the host is unreachable; the host must not leak.
UNREACHABLE = (
    "Error -2 connecting to redis-internal.example:6379. Name or service not known."
)


class FakeRedis:
    """In-memory stand-in for the redis client, with switchable failure modes."""

    def __init__(self) -> None:
        self.data: dict[str, str] = {}
        self.zsets: dict[str, dict[str, float]] = {}
        self.failure: BaseException | None = None

    def _check(self) -> None:
        if self.failure is not None:
            raise self.failure

    def set(self, key: str, value: str) -> None:
        self._check()
        self.data[key] = value

    def get(self, key: str) -> str | None:
        self._check()
        return self.data.get(key)

    def exists(self, key: str) -> int:
        self._check()
        return int(key in self.data)

    def delete(self, key: str) -> None:
        self._check()
        self.data.pop(key, None)

    def keys(self, pattern: str) -> list[str]:
        self._check()
        prefix = pattern.rstrip("*")
        return [k for k in self.data if k.startswith(prefix)]

    def eval(self, script: str, numkeys: int, *args: Any) -> int:
        """The job store's compare-and-set script, with Redis's semantics."""
        self._check()
        return compare_and_set(self.data, self.zsets, numkeys, args)

    def zrangebyscore(
        self, key: str, low: str, high: float, start: int, num: int
    ) -> list[str]:
        self._check()
        return range_by_score(self.zsets, key, high, num)

    def zrem(self, key: str, member: str) -> None:
        self._check()
        self.zsets.get(key, {}).pop(member, None)


class FakeTask:
    """Stands in for a Celery task; records dispatches or raises on demand."""

    def __init__(self) -> None:
        self.calls: list[str] = []
        self.failure: BaseException | None = None

    def apply_async(self, kwargs: dict[str, Any], task_id: str) -> None:
        if self.failure is not None:
            raise self.failure
        self.calls.append(task_id)


@pytest.fixture
def client() -> FakeRedis:
    return FakeRedis()


@pytest.fixture
def manager(client: FakeRedis) -> TaskManager:
    return TaskManager(RedisJobStore(client=client))  # type: ignore[arg-type]


@pytest.fixture
def task() -> FakeTask:
    return FakeTask()


@pytest.fixture
def service(manager: TaskManager, task: FakeTask) -> JobService:
    registry = MagicMock()
    registry.lookup.return_value = task
    return JobService(
        task_manager=manager, task_registry=registry, celery_app=MagicMock()
    )


# --- job store unavailable ---------------------------------------------------


@pytest.mark.parametrize(
    "failure",
    [
        redis.exceptions.ConnectionError(UNREACHABLE),
        redis.exceptions.TimeoutError("Timeout connecting to redis-internal.example"),
        redis.exceptions.BusyLoadingError("Redis is loading the dataset in memory"),
    ],
    ids=["connection", "timeout", "loading"],
)
def test_submit_while_store_unavailable_is_503_and_queues_nothing(
    service: JobService, client: FakeRedis, task: FakeTask, failure: BaseException
) -> None:
    client.failure = failure

    with pytest.raises(JobStoreUnavailableError) as raised:
        service.submit_ai_inference({"x": 1})

    assert raised.value.status_code == 503
    assert "redis-internal" not in raised.value.detail
    assert task.calls == []  # nothing queued for a job that was never recorded
    client.failure = None
    assert client.data == {}  # and nothing half-written


def test_reading_job_state_while_store_unavailable_is_503(
    service: JobService, client: FakeRedis
) -> None:
    job_id = service.submit_ai_inference({"x": 1})
    client.failure = redis.exceptions.ConnectionError(UNREACHABLE)

    for read in (
        lambda: service.get_job(job_id),
        lambda: service.get_job_status(job_id),
        service.list_jobs,
    ):
        with pytest.raises(JobStoreUnavailableError):
            read()


def test_recovery_restores_normal_submission(
    service: JobService, client: FakeRedis, task: FakeTask, manager: TaskManager
) -> None:
    before = service.submit_ai_inference({"x": 1})

    client.failure = redis.exceptions.ConnectionError(UNREACHABLE)
    with pytest.raises(JobStoreUnavailableError):
        service.submit_ai_inference({"x": 2})

    client.failure = None
    after = service.submit_ai_inference({"x": 3})

    jobs = {j.job_id: j for j in manager.list_jobs()}
    assert set(jobs) == {before, after}  # the failed submission left no record
    assert all(j.status == JobStatus.PENDING for j in jobs.values())
    assert task.calls == [str(before), str(after)]  # each queued exactly once


# --- broker unavailable (distinct from the store) ----------------------------


def test_broker_down_with_store_up_fails_the_job_and_is_a_dispatch_error(
    service: JobService, task: FakeTask, manager: TaskManager
) -> None:
    task.failure = OperationalError(UNREACHABLE)

    with pytest.raises(JobDispatchError) as raised:
        service.submit_ai_inference({"x": 1})

    assert raised.value.status_code == 503
    [job] = manager.list_jobs()
    assert job.status == JobStatus.FAILURE
    assert "redis-internal" not in (job.error_message or "")


def test_broker_and_store_both_down_is_still_a_dispatch_error(
    service: JobService, client: FakeRedis, task: FakeTask
) -> None:
    # The record is written, then Redis goes away before dispatch: the broker
    # call fails and so does recording that failure.
    def broker_and_store_fail(**_: Any) -> None:
        client.failure = redis.exceptions.ConnectionError(UNREACHABLE)
        raise OperationalError(UNREACHABLE)

    task.apply_async = broker_and_store_fail  # type: ignore[method-assign]

    with pytest.raises(JobDispatchError):
        service.submit_ai_inference({"x": 1})


# --- not outages: must stay distinguishable ------------------------------------


def test_redis_command_failure_is_not_reported_as_unavailable(
    service: JobService, client: FakeRedis
) -> None:
    client.failure = redis.exceptions.ResponseError("WRONGTYPE Operation against a key")

    with pytest.raises(redis.exceptions.ResponseError):
        service.submit_ai_inference({"x": 1})


def test_corrupt_job_record_is_not_reported_as_unavailable(
    service: JobService, client: FakeRedis
) -> None:
    job_id = uuid.uuid4()
    client.data[f"job:{job_id}"] = "{not json"

    with pytest.raises(ValidationError):
        service.get_job(job_id)


def test_unserializable_payload_is_a_bug_not_an_outage_but_job_is_failed(
    service: JobService, task: FakeTask, manager: TaskManager
) -> None:
    task.failure = EncodeError("Object of type set is not JSON serializable")

    with pytest.raises(EncodeError):
        service.submit_ai_inference({"x": 1})

    [job] = manager.list_jobs()
    assert job.status == JobStatus.FAILURE  # not left PENDING forever


def test_job_state_rules_are_unchanged(
    service: JobService, manager: TaskManager
) -> None:
    job_id = service.submit_ai_inference({"x": 1})
    manager.start_job(job_id)

    with pytest.raises(JobRetryError):
        service.retry_job(job_id)  # still rejected while running
    with pytest.raises(JobNotFoundError):
        service.get_job(uuid.uuid4())


# --- through the real FastAPI exception handlers ------------------------------


@pytest.fixture
async def api(service: JobService) -> AsyncGenerator[httpx.AsyncClient, None]:
    app.dependency_overrides[get_job_service] = lambda: service
    # raise_app_exceptions=False lets the generic 500 handler's response
    # through instead of re-raising it into the test.
    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        yield c
    app.dependency_overrides.clear()


@pytest.mark.asyncio
async def test_api_returns_503_with_a_generic_message_when_store_is_down(
    api: httpx.AsyncClient, client: FakeRedis
) -> None:
    client.failure = redis.exceptions.ConnectionError(UNREACHABLE)

    submit = await api.post("/api/v1/jobs/ai/inference", json={"x": 1})
    listing = await api.get("/api/v1/jobs")

    for res in (submit, listing):
        assert res.status_code == 503
        body = res.json()
        assert body["success"] is False
        assert "temporarily unavailable" in body["error"]["message"]
        assert "redis" not in res.text.lower()


@pytest.mark.asyncio
async def test_api_recovers_after_store_returns(
    api: httpx.AsyncClient, client: FakeRedis
) -> None:
    client.failure = redis.exceptions.ConnectionError(UNREACHABLE)
    assert (
        await api.post("/api/v1/jobs/ai/inference", json={"x": 1})
    ).status_code == 503

    client.failure = None
    res = await api.post("/api/v1/jobs/ai/inference", json={"x": 1})
    assert res.status_code == 202


@pytest.mark.asyncio
async def test_api_keeps_unexpected_errors_as_500(
    api: httpx.AsyncClient, client: FakeRedis
) -> None:
    client.failure = redis.exceptions.ResponseError("WRONGTYPE Operation against a key")

    res = await api.post("/api/v1/jobs/ai/inference", json={"x": 1})

    assert res.status_code == 500
    assert res.json()["error"]["code"] == "INTERNAL_SERVER_ERROR"
    assert "WRONGTYPE" not in res.text
