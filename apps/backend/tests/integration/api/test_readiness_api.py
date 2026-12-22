"""/api/v1/ready: dependency outages are generic 503s; bugs stay 500s.

The database session and Redis client are replaced with doubles that fail the
way the real drivers do, with error text full of connection details. Every
assertion is made on the serialized HTTP response, and on the log, so a leak
through either path fails the test.
"""

import logging
import re
from collections.abc import AsyncGenerator
from typing import Any

import httpx
import pytest
import redis.exceptions
import sqlalchemy.exc
from httpx import ASGITransport

from src.dependencies.database import get_db
from src.dependencies.redis import get_redis
from src.main import app

URL = "/api/v1/ready"

# Fragments that real driver errors contain and that must never be shown.
SECRET_PASSWORD = "s3cr3t-pw"
SENSITIVE = (
    "db-internal.example",
    "redis-internal.example",
    "5432",
    "6379",
    "terramind",
    SECRET_PASSWORD,
    "postgresql",
    "redis://",
    "connection refused",
    "Error 111",
)

DB_DOWN = sqlalchemy.exc.OperationalError(
    "SELECT 1",
    {},
    ConnectionRefusedError(
        "could not connect to postgresql://terramind:"
        f"{SECRET_PASSWORD}@db-internal.example:5432/terramind_db: connection refused"
    ),
)
REDIS_DOWN = redis.exceptions.ConnectionError(
    "Error 111 connecting to redis://:" + SECRET_PASSWORD + "@redis-internal.example"
    ":6379/0. Connection refused."
)

# Error bodies carry random UUIDs (trace_id, job ids). About 1 in 2,150
# contains "5432" or "6379", which made the leak check fail at random, so
# identifiers are masked before the text is checked.
_UUID = re.compile(
    r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.IGNORECASE
)


class FakeSession:
    def __init__(self, failure: BaseException | None = None) -> None:
        self.failure = failure
        self.executed = 0

    async def execute(self, *_: Any, **__: Any) -> None:
        self.executed += 1
        if self.failure is not None:
            raise self.failure


class FakeRedis:
    def __init__(self, failure: BaseException | None = None) -> None:
        self.failure = failure
        self.pinged = 0

    async def ping(self) -> bool:
        self.pinged += 1
        if self.failure is not None:
            raise self.failure
        return True


@pytest.fixture
def db() -> FakeSession:
    return FakeSession()


@pytest.fixture
def cache() -> FakeRedis:
    return FakeRedis()


@pytest.fixture
async def client(
    db: FakeSession, cache: FakeRedis
) -> AsyncGenerator[httpx.AsyncClient, None]:
    async def override_db() -> AsyncGenerator[FakeSession, None]:
        yield db

    async def override_redis() -> AsyncGenerator[FakeRedis, None]:
        yield cache

    app.dependency_overrides[get_db] = override_db
    app.dependency_overrides[get_redis] = override_redis
    async with httpx.AsyncClient(
        transport=ASGITransport(app=app, raise_app_exceptions=False),
        base_url="http://testserver",
    ) as c:
        yield c
    app.dependency_overrides.clear()


def _assert_nothing_sensitive(text: str) -> None:
    lowered = _UUID.sub("<uuid>", text).lower()
    for fragment in SENSITIVE:
        assert fragment.lower() not in lowered, fragment


async def test_ready_when_both_dependencies_are_up(
    client: httpx.AsyncClient, db: FakeSession, cache: FakeRedis
) -> None:
    response = await client.get(URL)

    assert response.status_code == 200
    assert response.json() == {
        "success": True,
        "data": {"status": "ready", "database": "up", "redis": "up"},
    }
    assert (db.executed, cache.pinged) == (1, 1)


async def test_database_unavailable_is_generic_503(
    client: httpx.AsyncClient,
    db: FakeSession,
    cache: FakeRedis,
    caplog: pytest.LogCaptureFixture,
) -> None:
    db.failure = DB_DOWN

    with caplog.at_level(logging.DEBUG):
        response = await client.get(URL)

    assert response.status_code == 503
    error = response.json()["error"]
    assert error["code"] == "HTTP_503"
    assert error["message"] == "Service not ready: database unavailable."
    _assert_nothing_sensitive(response.text)
    _assert_nothing_sensitive(caplog.text)
    assert "OperationalError" in caplog.text  # the type is kept for diagnosis
    assert cache.pinged == 1  # Redis is still checked


async def test_redis_unavailable_is_generic_503(
    client: httpx.AsyncClient, cache: FakeRedis, caplog: pytest.LogCaptureFixture
) -> None:
    cache.failure = REDIS_DOWN

    with caplog.at_level(logging.DEBUG):
        response = await client.get(URL)

    assert response.status_code == 503
    assert response.json()["error"]["message"] == (
        "Service not ready: redis unavailable."
    )
    _assert_nothing_sensitive(response.text)
    _assert_nothing_sensitive(caplog.text)


@pytest.mark.parametrize(
    "failure",
    [
        redis.exceptions.TimeoutError("Timeout connecting to redis-internal.example"),
        redis.exceptions.BusyLoadingError("Redis is loading the dataset in memory"),
        ConnectionRefusedError("[Errno 111] connect to redis-internal.example:6379"),
    ],
    ids=["timeout", "loading", "os-error"],
)
async def test_other_redis_availability_failures_are_503(
    client: httpx.AsyncClient, cache: FakeRedis, failure: BaseException
) -> None:
    cache.failure = failure

    response = await client.get(URL)

    assert response.status_code == 503
    _assert_nothing_sensitive(response.text)


async def test_both_unavailable_names_both(
    client: httpx.AsyncClient, db: FakeSession, cache: FakeRedis
) -> None:
    db.failure = DB_DOWN
    cache.failure = REDIS_DOWN

    response = await client.get(URL)

    assert response.status_code == 503
    assert response.json()["error"]["message"] == (
        "Service not ready: database and redis unavailable."
    )
    _assert_nothing_sensitive(response.text)


async def test_database_pool_timeout_and_socket_error_are_503(
    client: httpx.AsyncClient, db: FakeSession
) -> None:
    for failure in (
        sqlalchemy.exc.TimeoutError("QueuePool limit reached, db-internal.example"),
        OSError("[Errno -2] Name or service not known: db-internal.example"),
    ):
        db.failure = failure
        response = await client.get(URL)
        assert response.status_code == 503
        _assert_nothing_sensitive(response.text)


async def test_unexpected_exception_is_generic_500_not_an_outage(
    client: httpx.AsyncClient, db: FakeSession
) -> None:
    db.failure = AttributeError(
        f"internal bug near postgresql://terramind:{SECRET_PASSWORD}@db-internal"
    )

    response = await client.get(URL)

    assert response.status_code == 500
    error = response.json()["error"]
    assert error["code"] == "INTERNAL_SERVER_ERROR"
    assert error["message"] == "An unexpected error occurred."
    _assert_nothing_sensitive(response.text)


async def test_unexpected_redis_error_is_500_not_503(
    client: httpx.AsyncClient, cache: FakeRedis
) -> None:
    cache.failure = redis.exceptions.ResponseError("WRONGTYPE unexpected reply")

    response = await client.get(URL)

    assert response.status_code == 500
    _assert_nothing_sensitive(response.text)


async def test_recovers_once_dependencies_return(
    client: httpx.AsyncClient, db: FakeSession, cache: FakeRedis
) -> None:
    db.failure = DB_DOWN
    cache.failure = REDIS_DOWN
    assert (await client.get(URL)).status_code == 503

    db.failure = None
    cache.failure = None

    assert (await client.get(URL)).status_code == 200
