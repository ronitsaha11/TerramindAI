import logging
from collections.abc import Iterator
from contextlib import contextmanager
from uuid import UUID

import redis

from src.async_processing.exceptions import JobNotFoundError, JobStoreUnavailableError
from src.async_processing.interfaces import JobStoreProtocol
from src.async_processing.models import JobRecord
from src.core.config import settings

logger = logging.getLogger(__name__)

# Only failures to reach Redis mean "try again later". ConnectionError also
# covers BusyLoadingError (Redis still loading its dataset). A command Redis
# rejected (ResponseError) or a record that fails validation is a bug, and is
# deliberately left to surface as a 500.
_UNAVAILABLE = (redis.exceptions.ConnectionError, redis.exceptions.TimeoutError)


class RedisJobStore(JobStoreProtocol):
    """
    Redis implementation of the JobStoreProtocol for distributed execution.
    Uses a synchronous redis client to conform to the existing interface.
    """

    def __init__(self, client: "redis.Redis | None" = None) -> None:
        self.redis = client or redis.from_url(settings.REDIS_URL, decode_responses=True)
        self.prefix = "job:"

    def _key(self, job_id: UUID) -> str:
        return f"{self.prefix}{job_id}"

    @contextmanager
    def _available(self, operation: str) -> Iterator[None]:
        """Translate an unreachable Redis into JobStoreUnavailableError.

        The original exception text names the Redis host, so only its type is
        logged and nothing of it reaches the client.
        """
        try:
            yield
        except _UNAVAILABLE as exc:
            logger.warning(
                "Job store unavailable during %s (%s).", operation, type(exc).__name__
            )
            raise JobStoreUnavailableError() from exc

    def create_job(self, job: JobRecord) -> None:
        with self._available("create_job"):
            self.redis.set(self._key(job.job_id), job.model_dump_json())

    def update_job(self, job: JobRecord) -> None:
        with self._available("update_job"):
            if not self.redis.exists(self._key(job.job_id)):
                raise JobNotFoundError(f"Job {job.job_id} not found in store")
            self.redis.set(self._key(job.job_id), job.model_dump_json())

    def get_job(self, job_id: UUID) -> JobRecord:
        with self._available("get_job"):
            data = self.redis.get(self._key(job_id))
        if not data:
            raise JobNotFoundError(f"Job {job_id} not found in store")
        return JobRecord.model_validate_json(data)

    def delete_job(self, job_id: UUID) -> None:
        with self._available("delete_job"):
            self.redis.delete(self._key(job_id))

    def list_jobs(self) -> list[JobRecord]:
        with self._available("list_jobs"):
            keys = self.redis.keys(f"{self.prefix}*")
            raw = [self.redis.get(k) for k in keys]
        return [JobRecord.model_validate_json(data) for data in raw if data]
