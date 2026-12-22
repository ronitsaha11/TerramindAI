import datetime
import threading
from typing import Protocol
from uuid import UUID

from src.async_processing.exceptions import JobNotFoundError
from src.async_processing.models import JobRecord
from src.async_processing.retry_intent import index_score

# Opaque token for the version of a record that was read. A store hands one out
# with every read_job and only accepts a replace_job carrying the current one.
JobVersion = str


class JobStoreProtocol(Protocol):
    """
    Protocol for asynchronous job persistence.
    Abstracts the underlying data store (e.g., Redis, PostgreSQL).
    """

    def create_job(self, job: JobRecord) -> None:
        """Persist a new job record."""
        ...

    def read_job(self, job_id: UUID) -> tuple[JobRecord, JobVersion]:
        """
        Retrieve a job record together with a token for its current version.

        Raises:
            JobNotFoundError: If the job does not exist.
        """
        ...

    def replace_job(self, job: JobRecord, expected: JobVersion) -> bool:
        """
        Atomically replace a record, but only if it is still at ``expected``.

        There is deliberately no unconditional update: every state change must
        prove it was decided on the latest record, so two writers can never
        both win.

        Returns:
            True if replaced; False if another writer changed it first.

        Raises:
            JobNotFoundError: If the job no longer exists.
        """
        ...

    def get_job(self, job_id: UUID) -> JobRecord:
        """
        Retrieve a job record by its ID.

        Raises:
            JobNotFoundError: If the job does not exist.
        """
        ...

    def delete_job(self, job_id: UUID) -> None:
        """Remove a job record from the store."""
        ...

    def list_jobs(self) -> list[JobRecord]:
        """Retrieve all job records."""
        ...

    def due_retry_jobs(self, until: datetime.datetime, limit: int) -> list[UUID]:
        """Jobs owed a retry whose next check is at or before ``until``.

        At most ``limit``, earliest first. Kept in step with the records by
        every replace_job, so it lists exactly the jobs in RETRY with an intent.
        """
        ...


class InMemoryJobStore:
    """
    In-memory implementation of the JobStoreProtocol for testing and development.
    """

    def __init__(self) -> None:
        self._store: dict[UUID, tuple[JobRecord, int]] = {}
        self._lock = threading.Lock()

    def create_job(self, job: JobRecord) -> None:
        with self._lock:
            self._store[job.job_id] = (job, 0)

    def read_job(self, job_id: UUID) -> tuple[JobRecord, JobVersion]:
        with self._lock:
            if job_id not in self._store:
                raise JobNotFoundError(f"Job {job_id} not found in store")
            job, revision = self._store[job_id]
            return job, str(revision)

    def replace_job(self, job: JobRecord, expected: JobVersion) -> bool:
        with self._lock:
            if job.job_id not in self._store:
                raise JobNotFoundError(f"Job {job.job_id} not found in store")
            _, revision = self._store[job.job_id]
            if str(revision) != expected:
                return False
            self._store[job.job_id] = (job, revision + 1)
            return True

    def get_job(self, job_id: UUID) -> JobRecord:
        return self.read_job(job_id)[0]

    def delete_job(self, job_id: UUID) -> None:
        with self._lock:
            self._store.pop(job_id, None)

    def list_jobs(self) -> list[JobRecord]:
        with self._lock:
            return [job for job, _ in self._store.values()]

    def due_retry_jobs(self, until: datetime.datetime, limit: int) -> list[UUID]:
        with self._lock:
            scored = [
                (score, job.job_id)
                for job, _ in self._store.values()
                if (score := index_score(job)) is not None
                and score <= until.timestamp()
            ]
        return [job_id for _, job_id in sorted(scored)[:limit]]
