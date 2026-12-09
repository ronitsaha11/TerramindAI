import logging
from typing import Annotated

import redis.exceptions
import sqlalchemy.exc
from fastapi import APIRouter, Depends, HTTPException, status
from redis.asyncio import Redis
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from src.dependencies.database import get_db
from src.dependencies.redis import get_redis
from src.schemas.responses import SuccessResponse

logger = logging.getLogger(__name__)

router = APIRouter(tags=["health"])

# Failures that mean "the dependency cannot be used right now", as opposed to a
# bug in this code. `SELECT 1` cannot be a bad query, so any error the database
# driver reports (DBAPIError: refused, auth, starting up, ...) counts, as do
# pool timeouts and socket-level errors. OSError covers refused connections,
# DNS failures and TimeoutError.
_DATABASE_UNAVAILABLE = (
    sqlalchemy.exc.DBAPIError,
    sqlalchemy.exc.TimeoutError,
    sqlalchemy.exc.DisconnectionError,
    OSError,
)
# redis-py raises its own ConnectionError/TimeoutError (not the builtins);
# loading, authentication and refused connections are all subclasses of them.
_REDIS_UNAVAILABLE = (
    redis.exceptions.ConnectionError,
    redis.exceptions.TimeoutError,
    OSError,
)


@router.get("/health", response_model=SuccessResponse[dict])
async def health_check() -> SuccessResponse[dict]:
    """
    Basic health check returning static status.
    """
    return SuccessResponse(data={"status": "healthy"})


@router.get("/ready", response_model=SuccessResponse[dict])
async def readiness_check(
    db: Annotated[AsyncSession, Depends(get_db)],
    redis: Annotated[Redis, Depends(get_redis)],
) -> SuccessResponse[dict]:
    """
    Readiness check that verifies connections to Postgres and Redis.

    Both dependencies are always checked, so the response names every one that
    is down. The client only ever sees which dependency is unavailable, never
    why: driver error text routinely carries hostnames, ports and connection
    strings. The log keeps the exception type for diagnosis, not its message,
    for the same reason. Anything that is not an availability failure is a bug
    and propagates as a 500.
    """
    unavailable: list[str] = []

    try:
        await db.execute(text("SELECT 1"))
    except _DATABASE_UNAVAILABLE as exc:
        logger.warning("Readiness: database unavailable (%s).", type(exc).__name__)
        unavailable.append("database")

    try:
        await redis.ping()
    except _REDIS_UNAVAILABLE as exc:
        logger.warning("Readiness: redis unavailable (%s).", type(exc).__name__)
        unavailable.append("redis")

    if unavailable:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=f"Service not ready: {' and '.join(unavailable)} unavailable.",
        )

    return SuccessResponse(data={"status": "ready", "database": "up", "redis": "up"})
