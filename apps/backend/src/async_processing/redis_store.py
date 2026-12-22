import datetime
import logging
from collections.abc import Iterator
from contextlib import contextmanager
from typing import cast
from uuid import UUID

import redis

from src.async_processing.exceptions import JobNotFoundError, JobStoreUnavailableError
from src.async_processing.interfaces import JobStoreProtocol, JobVersion
from src.async_processing.models import JobRecord
from src.async_processing.retry_intent import index_score
from src.core.config import settings

logger = logging.getLogger(__name__)

# Only failures to reach Redis mean "try again later". ConnectionError also
# covers BusyLoadingError (Redis still loading its dataset). A command Redis
# rejected (ResponseError) or a record that fails validation is a bug, and is
# deliberately left to surface as a 500.
_UNAVAILABLE = (redis.exceptions.ConnectionError, redis.exceptions.TimeoutError)

# Sorted set of jobs owed a retry (see retry_intent), scored by when the
# reconciler should next look at them. Deliberately not under "job:", which
# list_jobs treats as job records.
RETRY_INDEX_KEY = "job-retry:due"

# Compare-and-set for one job record. Redis runs a script without interleaving
# any other command, so "is it still what I read?" and "replace it" cannot be
# split by another writer. Comparing the whole stored value needs no extra
# version field, so records written before this existed work unchanged.
# The retry index entry for the job is set (ARGV[4] is its score) or removed
# (ARGV[4] is empty) in the same script, so it always matches the record.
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
if ARGV[4] == '' then
    redis.call('ZREM', KEYS[2], ARGV[3])
else
    redis.call('ZADD', KEYS[2], ARGV[4], ARGV[3])
end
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
        score = index_score(job)
        with self._available("replace_job"):
            swapped = self.redis.eval(
                _COMPARE_AND_SET,
                2,
                self._key(job.job_id),
                RETRY_INDEX_KEY,
                expected,
                job.model_dump_json(),
                str(job.job_id),
                "" if score is None else repr(score),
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
            self.redis.zrem(RETRY_INDEX_KEY, str(job_id))

    def due_retry_jobs(self, until: datetime.datetime, limit: int) -> list[UUID]:
        # O(log n + limit) and never blocks Redis, unlike KEYS or a full SCAN.
        with self._available("due_retry_jobs"):
            members = self.redis.zrangebyscore(
                RETRY_INDEX_KEY, "-inf", until.timestamp(), start=0, num=limit
            )
        # decode_responses=True: members are str.
        return [UUID(str(member)) for member in cast(list[str], members)]

    def list_jobs(self) -> list[JobRecord]:
        with self._available("list_jobs"):
            keys = self.redis.keys(f"{self.prefix}*")
            raw = [self.redis.get(k) for k in keys]
        return [JobRecord.model_validate_json(data) for data in raw if data]
