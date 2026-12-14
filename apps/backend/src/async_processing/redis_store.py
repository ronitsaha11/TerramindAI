import logging
from collections.abc import Iterator
from contextlib import contextmanager
from uuid import UUID

import redis

from src.async_processing.exceptions import JobNotFoundError, JobStoreUnavailableError
from src.async_processing.interfaces import JobStoreProtocol, JobVersion
from src.async_processing.models import JobRecord
from src.core.config import settings

logger = logging.getLogger(__name__)

# Only failures to reach Redis mean "try again later". ConnectionError also
# covers BusyLoadingError (Redis still loading its dataset). A command Redis
# rejected (ResponseError) or a record that fails validation is a bug, and is
# deliberately left to surface as a 500.
_UNAVAILABLE = (redis.exceptions.ConnectionError, redis.exceptions.TimeoutError)

# Compare-and-set for one job record. Redis runs a script without interleaving
# any other command, so "is it still what I read?" and "replace it" cannot be
# split by another writer. Comparing the whole stored value needs no extra
# version field, so records written before this existed work unchanged.
# Returns 1 when swapped, 0 when the record changed since it was read, and -1
# when it no longer exists.
_COMPARE_AND_SET = """
local current = redis.call('GET', KEYS[1])
if not current then
    return -1
end
if current ~= ARGV[1] then
    return 0
end
redis.call('SET', KEYS[1], ARGV[2])
return 1
"""


class RedisJobStore(JobStoreProtocol):
    """
    Redis implementation of the JobStoreProtocol for distributed execution.
    Uses a synchronous redis client to conform to the existing interface.
    """

    def __init__(self, client: "redis.Redis | None" = None) -> None:
        # "is not None", never "or": a test double with no data can be falsy,
        # and "or" would then silently connect to the real Redis instead.
        self.redis = (
            client
            if client is not None
            else redis.from_url(settings.REDIS_URL, decode_responses=True)
        )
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

    def read_job(self, job_id: UUID) -> tuple[JobRecord, JobVersion]:
        with self._available("read_job"):
            data = self.redis.get(self._key(job_id))
        if not data:
            raise JobNotFoundError(f"Job {job_id} not found in store")
        # The raw stored value is the version: any write changes it.
        version = data if isinstance(data, str) else data.decode()
        return JobRecord.model_validate_json(version), version

    def replace_job(self, job: JobRecord, expected: JobVersion) -> bool:
        with self._available("replace_job"):
            swapped = self.redis.eval(
                _COMPARE_AND_SET,
                1,
                self._key(job.job_id),
                expected,
                job.model_dump_json(),
            )
        if swapped == -1:
            raise JobNotFoundError(f"Job {job.job_id} not found in store")
        return bool(swapped == 1)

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
