"""Dispatch outcomes when the broker or result backend fails mid-submission.

These drive a real Celery app through the real JobService, TaskManager and
RedisJobStore. The broker is kombu's in-memory transport, so the test can
count exactly how many messages were queued; faults are injected at the points
where Celery actually talks to the result backend or broker. Only the Redis
client behind the job store is a fake.

Celery publishes in this order: result backend subscription, then the broker
publish. That order is what lets a failure be classified as "certainly not
queued", "certainly queued" or "unknown".
"""

import re
import uuid
from collections.abc import AsyncGenerator, Iterator
from typing import Any
from unittest.mock import MagicMock

import httpx
import kombu.messaging
import pytest
import redis
from celery import Celery, Task
from celery.backends.asynchronous import E_RETRY_LIMIT_EXCEEDED
from httpx import ASGITransport
from kombu.exceptions import EncodeError, OperationalError

from src.api.dependencies import get_job_service
from src.async_processing.enums import JobStatus
from src.async_processing.exceptions import (
    JobDispatchError,
    JobDispatchUnconfirmedError,
    JobRetryError,
    JobStateError,
    JobStoreUnavailableError,
)
from src.async_processing.manager import TaskManager
from src.async_processing.redis_store import RedisJobStore
from src.async_processing.service import JobService
from src.main import app as fastapi_app
from tests.unit.async_processing.redis_cas import compare_and_set

# Text a real failure carries; none of it may reach a client.
SENSITIVE = ("127.0.0.1", "redis://", "redis-internal", "Error 111", "6379")
REFUSED = redis.exceptions.ConnectionError(
    "Error 111 connecting to redis-internal.example:6379. Connection refused."
)

# Error bodies carry random UUIDs (trace_id, job ids). About 1 in 2,150
# contains "5432" or "6379", which made the leak check fail at random, so
# identifiers are masked before the text is checked.
_UUID = re.compile(
    r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.IGNORECASE
)


class FakeRedis:
    """In-memory stand-in for the job store's redis client."""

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
        return [k for k in self.data if k.startswith(pattern.rstrip("*"))]

    def eval(self, script: str, numkeys: int, *args: Any) -> int:
        """The job store's compare-and-set script, with Redis's semantics."""
        self._check()
        return compare_and_set(self.data, self.zsets, numkeys, args)


class Harness:
    """A real Celery app on an in-memory broker, wired into a real JobService."""

    def __init__(self, broker: str = "memory://", backend: str = "cache+memory://"):
        self.queue = f"dispatch-tests-{uuid.uuid4().hex}"
        self.celery = Celery("dispatch-tests", broker=broker, backend=backend)
        self.celery.conf.task_default_queue = self.queue
        self.celery.conf.broker_connection_retry_on_startup = False

        @self.celery.task(name="dispatch_tests.run_job")
        def run_job(
            job_id_str: str,
            request_data: dict[str, Any],
            attempt: int | None = None,
        ) -> None:
            pass

        self.task: Task = run_job
        self.apply_async_calls = 0
        real_apply_async = run_job.apply_async

        def counting_apply_async(*args: Any, **kwargs: Any) -> Any:
            self.apply_async_calls += 1
            return real_apply_async(*args, **kwargs)

        run_job.apply_async = counting_apply_async  # type: ignore[method-assign]

        self.redis = FakeRedis()
        self.manager = TaskManager(RedisJobStore(client=self.redis))  # type: ignore[arg-type]
        registry = MagicMock()
        registry.lookup.return_value = run_job
        self.service = JobService(
            task_manager=self.manager, task_registry=registry, celery_app=self.celery
        )

    def queued(self) -> int:
        """How many messages are really sitting in the broker queue."""
        with self.celery.connection_for_read() as conn:
            queue = conn.SimpleQueue(self.queue)
            try:
                return int(queue.qsize())
            finally:
                queue.close()

    def only_job(self) -> Any:
        jobs = self.manager.list_jobs()
        assert len(jobs) == 1
        return jobs[0]


@pytest.fixture
def h() -> Harness:
    return Harness()


def _backend_retry_limit(*_: Any, **__: Any) -> None:
    """What Celery's Redis result backend raises once reconnects run out."""
    raise RuntimeError(E_RETRY_LIMIT_EXCEEDED) from REFUSED


def _assert_no_leak(text: str) -> None:
    text = _UUID.sub("<uuid>", text)
    for fragment in SENSITIVE:
        assert fragment not in text, fragment


# --- 1. job store unavailable before dispatch -----------------------------


def test_store_down_before_persistence_publishes_nothing(h: Harness) -> None:
    h.redis.failure = REFUSED

    with pytest.raises(JobStoreUnavailableError) as raised:
        h.service.submit_ai_inference({"x": 1})

    assert raised.value.status_code == 503
    _assert_no_leak(raised.value.detail)
    assert h.apply_async_calls == 0
    assert h.queued() == 0
    h.redis.failure = None
    assert h.redis.data == {}


# --- 2. broker rejects / is unreachable: definitely not published ---------


def test_broker_unreachable_fails_the_job_and_publishes_nothing() -> None:
    # A real kombu Redis transport pointed at a closed port: the pre-publish
    # round trip fails, so apply_async is never reached.
    h = Harness(broker="redis://127.0.0.1:1/0")

    with pytest.raises(JobDispatchError) as raised:
        h.service.submit_ai_inference({"x": 1})

    assert raised.value.status_code == 503
    _assert_no_leak(raised.value.detail)
    assert h.apply_async_calls == 0
    job = h.only_job()
    assert job.status == JobStatus.FAILURE
    assert job.error_message == (
        "The job queue was unavailable; the job was not started."
    )


# --- 3. result backend fails: before the broker is ever contacted ----------


def test_real_redis_result_backend_outage_is_503_not_500() -> None:
    # The production failure, reproduced with Celery's own Redis result
    # backend pointed at a closed port. It used to escape as a RuntimeError
    # and a 500. Celery subscribes to the result channel before publishing,
    # so the task was certainly not queued.
    h = Harness(backend="redis://127.0.0.1:1/1")
    h.celery.conf.result_backend_transport_options = {
        "retry_policy": {
            "max_retries": 1,
            "interval_start": 0,
            "interval_step": 0,
            "interval_max": 0,
        }
    }

    with pytest.raises(JobDispatchError) as raised:
        h.service.submit_ai_inference({"x": 1})

    assert raised.value.status_code == 503
    assert h.apply_async_calls == 1
    assert h.queued() == 0  # the broker never received anything
    assert h.only_job().status == JobStatus.FAILURE


def test_result_backend_failure_before_publish_fails_job_without_queueing(
    h: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(h.celery.backend, "on_task_call", _backend_retry_limit)

    with pytest.raises(JobDispatchError):
        h.service.submit_ai_inference({"x": 1})

    assert h.queued() == 0
    assert h.apply_async_calls == 1  # tried once, never again
    job = h.only_job()
    assert job.status == JobStatus.FAILURE
    _assert_no_leak(job.error_message or "")


# --- 3b. broker accepted, then a result-backend step failed ---------------


def test_failure_after_broker_acceptance_keeps_job_dispatched_and_never_republishes(
    h: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Celery builds the result handle after publishing; make that fail the way
    # an unreachable result backend would.
    def result_backend_down(*_: Any, **__: Any) -> None:
        raise RuntimeError(E_RETRY_LIMIT_EXCEEDED) from REFUSED

    monkeypatch.setattr(h.celery, "AsyncResult", result_backend_down)

    job_id = h.service.submit_ai_inference({"x": 1})  # no exception: it is queued

    assert h.apply_async_calls == 1
    assert h.queued() == 1  # exactly one message, not two
    job = h.manager.get_job(job_id)
    assert job.status == JobStatus.PENDING  # not falsely failed
    assert "dispatch" not in job.metadata  # nothing uncertain about it


# --- 4. publication outcome genuinely unknown ------------------------------


@pytest.fixture
def publish_lands_then_connection_drops(
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[None]:
    """The message reaches the broker, but the confirmation is lost."""
    real_publish = kombu.messaging.Producer.publish

    def publish(self: kombu.messaging.Producer, *args: Any, **kwargs: Any) -> Any:
        real_publish(self, *args, **kwargs)
        raise OperationalError("Connection reset by peer") from ConnectionResetError()

    monkeypatch.setattr(kombu.messaging.Producer, "publish", publish)
    yield


@pytest.mark.usefixtures("publish_lands_then_connection_drops")
def test_unknown_outcome_keeps_job_pending_flagged_and_publishes_once(
    h: Harness,
) -> None:
    with pytest.raises(JobDispatchUnconfirmedError) as raised:
        h.service.submit_ai_inference({"x": 1})

    job = h.only_job()
    assert raised.value.status_code == 503
    assert str(job.job_id) in raised.value.detail  # so the client can check
    _assert_no_leak(raised.value.detail)
    assert job.status == JobStatus.PENDING  # not FAILURE: it may be queued
    assert job.metadata["dispatch"]["state"] == "unconfirmed"
    assert job.metadata["request_data"] == {"x": 1}  # original data kept
    assert h.apply_async_calls == 1
    assert h.queued() == 1  # the landed message is the only one


def test_unknown_outcome_when_message_was_lost_is_still_never_resent(
    h: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    def publish(self: kombu.messaging.Producer, *args: Any, **kwargs: Any) -> Any:
        raise OperationalError("Connection reset by peer") from ConnectionResetError()

    monkeypatch.setattr(kombu.messaging.Producer, "publish", publish)

    with pytest.raises(JobDispatchUnconfirmedError):
        h.service.submit_ai_inference({"x": 1})

    assert h.apply_async_calls == 1
    assert h.queued() == 0
    assert h.only_job().status == JobStatus.PENDING


@pytest.mark.usefixtures("publish_lands_then_connection_drops")
def test_unconfirmed_job_cannot_be_redispatched_through_retry(h: Harness) -> None:
    with pytest.raises(JobDispatchUnconfirmedError):
        h.service.submit_ai_inference({"x": 1})
    job = h.only_job()

    with pytest.raises(JobRetryError):
        h.service.retry_job(job.job_id)

    assert h.apply_async_calls == 1
    assert h.queued() == 1


@pytest.mark.usefixtures("publish_lands_then_connection_drops")
def test_unconfirmed_job_that_was_delivered_runs_normally_on_the_worker(
    h: Harness,
) -> None:
    with pytest.raises(JobDispatchUnconfirmedError):
        h.service.submit_ai_inference({"x": 1})
    job_id = h.only_job().job_id

    # The worker's own lifecycle calls, unchanged, on the flagged record.
    h.manager.acknowledge_receipt(job_id)
    h.manager.start_job(job_id)
    done = h.manager.mark_success(job_id, result_reference="local://r.json")

    assert done.status == JobStatus.SUCCESS


@pytest.mark.usefixtures("publish_lands_then_connection_drops")
def test_cancelling_an_unconfirmed_job_fences_off_a_late_delivery(
    h: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    with pytest.raises(JobDispatchUnconfirmedError):
        h.service.submit_ai_inference({"x": 1})
    job_id = h.only_job().job_id
    monkeypatch.undo()  # the broker is back; cancel broadcasts a revoke

    cancelled = h.service.cancel_job(job_id)  # the explicit recovery path

    assert cancelled.status == JobStatus.CANCELLED
    # If the message is delivered afterwards, the worker's first step refuses
    # to run it.
    with pytest.raises(JobStateError):
        h.manager.acknowledge_receipt(job_id)


def test_unknown_outcome_where_worker_already_started_counts_as_published(
    h: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_publish = kombu.messaging.Producer.publish

    def publish(self: kombu.messaging.Producer, *args: Any, **kwargs: Any) -> Any:
        real_publish(self, *args, **kwargs)
        # A worker picks the job up before the lost confirmation surfaces.
        (job,) = h.manager.list_jobs()
        h.manager.acknowledge_receipt(job.job_id)
        raise OperationalError("Connection reset by peer") from ConnectionResetError()

    monkeypatch.setattr(kombu.messaging.Producer, "publish", publish)

    job_id = h.service.submit_ai_inference({"x": 1})  # treated as accepted

    job = h.manager.get_job(job_id)
    assert job.status == JobStatus.RECEIVED  # worker's state untouched
    assert "dispatch" not in job.metadata
    assert h.queued() == 1


def test_unknown_outcome_with_store_also_down_is_still_unconfirmed(
    h: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    def publish(self: kombu.messaging.Producer, *args: Any, **kwargs: Any) -> Any:
        h.redis.failure = REFUSED  # Redis goes away mid-publish
        raise OperationalError("Connection reset by peer") from ConnectionResetError()

    monkeypatch.setattr(kombu.messaging.Producer, "publish", publish)

    with pytest.raises(JobDispatchUnconfirmedError):
        h.service.submit_ai_inference({"x": 1})

    h.redis.failure = None
    assert h.only_job().status == JobStatus.PENDING  # never wrongly failed
    assert h.apply_async_calls == 1


# --- 5. programming / serialization errors stay distinguishable ------------


def test_unserializable_payload_is_a_500_class_error_and_job_failed(
    h: Harness,
) -> None:
    # The job store can record a set (as a list); kombu's JSON cannot send it.
    with pytest.raises(EncodeError):
        h.service.submit_ai_inference({"x": {1, 2}})

    assert h.queued() == 0
    job = h.only_job()
    assert job.status == JobStatus.FAILURE
    assert "dispatch" not in job.metadata


def test_bug_before_publish_is_not_reported_as_an_outage(
    h: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(*_: Any, **__: Any) -> None:
        raise KeyError("programming error")

    monkeypatch.setattr(h.celery.backend, "on_task_call", broken)

    with pytest.raises(KeyError):
        h.service.submit_ai_inference({"x": 1})

    assert h.queued() == 0
    assert h.only_job().status == JobStatus.FAILURE


def test_bug_during_publish_flags_the_job_but_stays_a_500(
    h: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    def publish(self: kombu.messaging.Producer, *args: Any, **kwargs: Any) -> Any:
        raise TypeError("unexpected internal error")

    monkeypatch.setattr(kombu.messaging.Producer, "publish", publish)

    with pytest.raises(TypeError):
        h.service.submit_ai_inference({"x": 1})

    job = h.only_job()
    assert job.status == JobStatus.PENDING  # may be queued: not failed
    assert job.metadata["dispatch"]["state"] == "unconfirmed"


# --- 6/7. single publish on success, and recovery --------------------------


def test_success_publishes_exactly_once_with_job_id_as_task_id(h: Harness) -> None:
    job_id = h.service.submit_ai_inference({"x": 1})

    assert h.apply_async_calls == 1
    assert h.queued() == 1
    with h.celery.connection_for_read() as conn:
        queue = conn.SimpleQueue(h.queue)
        message = queue.get(timeout=1)
        assert message.headers["id"] == str(job_id)
        message.ack()
        queue.close()
    job = h.manager.get_job(job_id)
    assert job.status == JobStatus.PENDING
    assert "dispatch" not in job.metadata


def test_submission_recovers_after_result_backend_outage(
    h: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(h.celery.backend, "on_task_call", _backend_retry_limit)
    with pytest.raises(JobDispatchError):
        h.service.submit_ai_inference({"x": 1})

    monkeypatch.undo()  # Redis is back
    job_id = h.service.submit_ai_inference({"x": 2})

    assert h.manager.get_job(job_id).status == JobStatus.PENDING
    assert h.queued() == 1  # only the successful submission was queued


# --- 8. existing retry behavior --------------------------------------------


def test_manual_retry_of_failed_job_publishes_once_with_same_task_id(
    h: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(h.celery.backend, "on_task_call", _backend_retry_limit)
    with pytest.raises(JobDispatchError):
        h.service.submit_ai_inference({"x": 1})
    monkeypatch.undo()
    job_id = h.only_job().job_id

    retried = h.service.retry_job(job_id)

    assert retried.status == JobStatus.RETRY
    assert h.queued() == 1
    with h.celery.connection_for_read() as conn:
        queue = conn.SimpleQueue(h.queue)
        message = queue.get(timeout=1)
        assert message.headers["id"] == str(job_id)
        message.ack()
        queue.close()


def test_retry_after_result_backend_outage_is_503_and_job_failed_again(
    h: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    job_id = h.service.submit_ai_inference({"x": 1})
    h.manager.acknowledge_receipt(job_id)
    h.manager.start_job(job_id)
    h.manager.mark_failure(job_id, "boom")
    monkeypatch.setattr(h.celery.backend, "on_task_call", _backend_retry_limit)

    with pytest.raises(JobDispatchError):
        h.service.retry_job(job_id)

    assert h.manager.get_job(job_id).status == JobStatus.FAILURE
    assert h.queued() == 1  # only the original submission


# --- 9. worker compatibility -----------------------------------------------


def test_publishes_outside_a_dispatch_are_not_tracked(h: Harness) -> None:
    # The worker publishes too (Celery retries). Those publishes happen with
    # no dispatch in progress and must neither fail nor be recorded.
    h.task.apply_async(kwargs={"job_id_str": "x", "request_data": {}}, task_id="x")

    assert h.queued() == 1


def test_worker_still_cannot_move_a_job_backwards() -> None:
    # The new service-only method does not widen the worker's transitions.
    h = Harness()
    job_id = h.service.submit_ai_inference({"x": 1})
    h.manager.acknowledge_receipt(job_id)

    unchanged = h.manager.mark_dispatch_unconfirmed(job_id)

    assert unchanged.status == JobStatus.RECEIVED
    assert "dispatch" not in unchanged.metadata


# --- API level: real exception handlers ------------------------------------


@pytest.fixture
async def api(h: Harness) -> AsyncGenerator[httpx.AsyncClient, None]:
    fastapi_app.dependency_overrides[get_job_service] = lambda: h.service
    async with httpx.AsyncClient(
        transport=ASGITransport(app=fastapi_app, raise_app_exceptions=False),
        base_url="http://testserver",
    ) as client:
        yield client
    fastapi_app.dependency_overrides.clear()


URL = "/api/v1/jobs/ai/inference"


async def test_api_result_backend_outage_is_generic_503(
    api: httpx.AsyncClient, h: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(h.celery.backend, "on_task_call", _backend_retry_limit)

    response = await api.post(URL, json={"x": 1})

    assert response.status_code == 503
    assert response.json()["error"]["message"] == (
        "The job queue is unavailable; the job was not started."
    )
    _assert_no_leak(response.text)
    assert "Retry limit" not in response.text


@pytest.mark.usefixtures("publish_lands_then_connection_drops")
async def test_api_unknown_outcome_is_503_naming_the_job(
    api: httpx.AsyncClient, h: Harness
) -> None:
    response = await api.post(URL, json={"x": 1})

    assert response.status_code == 503
    job_id = str(h.only_job().job_id)
    assert job_id in response.json()["error"]["message"]
    _assert_no_leak(response.text)
    status = await api.get(f"/api/v1/jobs/{job_id}")
    assert status.json()["status"] == "PENDING"
    assert status.json()["metadata"]["dispatch"]["state"] == "unconfirmed"


async def test_api_unexpected_error_is_generic_500(
    api: httpx.AsyncClient, h: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(*_: Any, **__: Any) -> None:
        raise KeyError("internal detail redis://secret@redis-internal:6379")

    monkeypatch.setattr(h.celery.backend, "on_task_call", broken)

    response = await api.post(URL, json={"x": 1})

    assert response.status_code == 500
    assert response.json()["error"]["code"] == "INTERNAL_SERVER_ERROR"
    _assert_no_leak(response.text)


async def test_api_recovers_after_outage(
    api: httpx.AsyncClient, h: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(h.celery.backend, "on_task_call", _backend_retry_limit)
    assert (await api.post(URL, json={"x": 1})).status_code == 503
    monkeypatch.undo()

    response = await api.post(URL, json={"x": 2})

    assert response.status_code == 202
    assert h.queued() == 1
