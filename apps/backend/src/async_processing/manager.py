import datetime
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from src.async_processing.enums import JobStatus
from src.async_processing.exceptions import JobNotFoundError, JobStateError
from src.async_processing.interfaces import JobStoreProtocol
from src.async_processing.models import JobProgress, JobRecord
from src.async_processing.redis_store import RedisJobStore

# Valid transitions from a specific JobStatus to a list of allowed next states.
# Any transition not explicitly defined here raises a JobStateError.
_VALID_TRANSITIONS: dict[JobStatus, set[JobStatus]] = {
    JobStatus.PENDING: {JobStatus.RECEIVED, JobStatus.STARTED, JobStatus.CANCELLED},
    JobStatus.RECEIVED: {JobStatus.STARTED, JobStatus.CANCELLED},
    JobStatus.STARTED: {
        JobStatus.PROCESSING,
        JobStatus.SUCCESS,
        JobStatus.FAILURE,
        JobStatus.RETRY,
        JobStatus.CANCELLED,
    },
    JobStatus.PROCESSING: {
        JobStatus.SUCCESS,
        JobStatus.FAILURE,
        JobStatus.RETRY,
        JobStatus.CANCELLED,
    },
    # RETRY means "queued again, waiting for a worker", so a redelivered task
    # claims it exactly as it claims a PENDING job. Without RECEIVED here every
    # retried task died in acknowledge_receipt and left the job RETRY forever.
    # FAILURE and CANCELLED are still terminal for workers; only JobService's
    # requeue_for_retry may move FAILURE back to RETRY.
    JobStatus.RETRY: {JobStatus.RECEIVED, JobStatus.STARTED, JobStatus.CANCELLED},
    # SUCCESS, FAILURE, CANCELLED are terminal states and have no outgoing transitions.
    JobStatus.SUCCESS: set(),
    JobStatus.FAILURE: set(),
    JobStatus.CANCELLED: set(),
}


# A delivery may claim a job only while it waits for a worker.
_CLAIMABLE = frozenset({JobStatus.PENDING, JobStatus.RETRY})
# Statuses meaning another delivery already owns the job.
_CLAIMED = frozenset({JobStatus.RECEIVED, JobStatus.STARTED, JobStatus.PROCESSING})

# How often a change is re-decided after losing a race before giving up. Each
# loss means another writer moved the record, and the change is re-validated
# against what it moved it to, so a real conflict ends in JobStateError long
# before this. Reaching it would take a writer looping on the same job.
_MAX_ATTEMPTS = 16


class ClaimOutcome(StrEnum):
    """What happened when a delivery tried to claim a job."""

    CLAIMED = "claimed"  # This delivery owns the job and must run it.
    NOT_FOUND = "not_found"  # No such job.
    DUPLICATE = "duplicate"  # Another delivery already owns it.
    NOT_CLAIMABLE = "not_claimable"  # Finished, failed or cancelled.


@dataclass(frozen=True)
class Claim:
    outcome: ClaimOutcome
    job: JobRecord | None

    @property
    def claimed(self) -> bool:
        return self.outcome is ClaimOutcome.CLAIMED


def _now() -> datetime.datetime:
    return datetime.datetime.now(datetime.UTC)


class TaskManager:
    """
    Application-layer orchestrator for the job lifecycle.
    Maintains backend-agnostic boundaries.
    """

    def __init__(self, store: JobStoreProtocol) -> None:
        self._store = store

    def _transition(self, current_status: JobStatus, next_status: JobStatus) -> None:
        """Validate if transitioning to next_status is allowed."""
        if next_status not in _VALID_TRANSITIONS[current_status]:
            raise JobStateError(
                f"Cannot transition job from {current_status.value} "
                f"to {next_status.value}"
            )

    def _update(
        self, job_id: uuid.UUID, change: Callable[[JobRecord], JobRecord]
    ) -> JobRecord:
        """Apply ``change`` to the latest record, atomically.

        ``change`` validates the transition and returns the new record. The
        write only lands if nobody changed the record since it was read; if
        someone did, the change is decided again on what they wrote. A change
        that was valid a moment ago (a worker finishing) can therefore become
        invalid (the job was cancelled meanwhile) and raise JobStateError,
        instead of silently overwriting the other writer.
        """
        for _ in range(_MAX_ATTEMPTS):
            job, version = self._store.read_job(job_id)
            updated = change(job)
            if updated is job or self._store.replace_job(updated, version):
                return updated
        raise JobStateError(
            f"Job {job_id} kept changing; gave up after {_MAX_ATTEMPTS} attempts."
        )

    def create_job(
        self, task_name: str, metadata: dict[str, Any] | None = None
    ) -> JobRecord:
        """Initialize a new job in the PENDING state."""
        now = datetime.datetime.now(datetime.UTC)
        job = JobRecord(
            job_id=uuid.uuid4(),
            task_name=task_name,
            status=JobStatus.PENDING,
            created_at=now,
            updated_at=now,
            metadata=metadata or {},
        )
        self._store.create_job(job)
        return job

    def get_job(self, job_id: uuid.UUID) -> JobRecord:
        """Retrieve a job record by its ID."""
        return self._store.get_job(job_id)

    def list_jobs(self) -> list[JobRecord]:
        """Retrieve all job records."""
        return self._store.list_jobs()

    def claim_job(self, job_id: uuid.UUID) -> Claim:
        """Claim a PENDING or RETRY job for one delivery, atomically.

        Two deliveries of the same task can reach two workers at once (a
        broker redelivery, a publish retried by kombu or redis-py). Both may
        read PENDING, but only one compare-and-set from that version can land;
        the other re-reads RECEIVED and gets DUPLICATE. The loser must not run
        the pipeline.

        A store that cannot be reached raises JobStoreUnavailableError: that
        is never a claim.
        """
        for _ in range(_MAX_ATTEMPTS):
            try:
                job, version = self._store.read_job(job_id)
            except JobNotFoundError:
                return Claim(ClaimOutcome.NOT_FOUND, None)
            if job.status in _CLAIMED:
                return Claim(ClaimOutcome.DUPLICATE, job)
            if job.status not in _CLAIMABLE:
                return Claim(ClaimOutcome.NOT_CLAIMABLE, job)

            claimed = job.model_copy(
                update={"status": JobStatus.RECEIVED, "updated_at": _now()}
            )
            try:
                if self._store.replace_job(claimed, version):
                    return Claim(ClaimOutcome.CLAIMED, claimed)
            except JobNotFoundError:
                return Claim(ClaimOutcome.NOT_FOUND, None)
        raise JobStateError(
            f"Job {job_id} kept changing; gave up claiming it after "
            f"{_MAX_ATTEMPTS} attempts."
        )

    def acknowledge_receipt(self, job_id: uuid.UUID) -> JobRecord:
        """Claim the job, raising if this delivery may not run it."""
        claim = self.claim_job(job_id)
        if claim.job is None:
            raise JobNotFoundError(f"Job {job_id} not found in store")
        if not claim.claimed:
            raise JobStateError(
                f"Cannot transition job from {claim.job.status.value} "
                f"to {JobStatus.RECEIVED.value}"
            )
        return claim.job

    def start_job(self, job_id: uuid.UUID) -> JobRecord:
        """Mark the job as STARTED."""

        def change(job: JobRecord) -> JobRecord:
            self._transition(job.status, JobStatus.STARTED)
            return job.model_copy(
                update={
                    "status": JobStatus.STARTED,
                    "updated_at": _now(),
                }
            )

        return self._update(job_id, change)

    def update_progress(self, job_id: uuid.UUID, progress: JobProgress) -> JobRecord:
        """Update job progress and mark it as PROCESSING if not already."""

        def change(job: JobRecord) -> JobRecord:
            if job.status != JobStatus.PROCESSING:
                # STARTED -> PROCESSING; anything else raises JobStateError.
                self._transition(job.status, JobStatus.PROCESSING)
            return job.model_copy(
                update={
                    "status": JobStatus.PROCESSING,
                    "progress": progress,
                    "updated_at": _now(),
                }
            )

        return self._update(job_id, change)

    def mark_success(self, job_id: uuid.UUID, result_reference: str) -> JobRecord:
        """Mark the job as SUCCESS."""

        def change(job: JobRecord) -> JobRecord:
            self._transition(job.status, JobStatus.SUCCESS)
            # Force progress to 100% implicitly upon success
            final_progress = None
            if job.progress:
                final_progress = job.progress.model_copy(
                    update={
                        "percentage": 100.0,
                        "current_step": job.progress.total_steps,
                    }
                )
            return job.model_copy(
                update={
                    "status": JobStatus.SUCCESS,
                    "result_reference": result_reference,
                    "progress": final_progress,
                    "updated_at": _now(),
                }
            )

        return self._update(job_id, change)

    def mark_failure(self, job_id: uuid.UUID, error_message: str) -> JobRecord:
        """Mark the job as FAILURE."""

        def change(job: JobRecord) -> JobRecord:
            self._transition(job.status, JobStatus.FAILURE)
            return job.model_copy(
                update={
                    "status": JobStatus.FAILURE,
                    "error_message": error_message,
                    "updated_at": _now(),
                }
            )

        return self._update(job_id, change)

    def mark_retry(self, job_id: uuid.UUID) -> JobRecord:
        """Mark the job for RETRY."""

        def change(job: JobRecord) -> JobRecord:
            self._transition(job.status, JobStatus.RETRY)
            return job.model_copy(
                update={
                    "status": JobStatus.RETRY,
                    "updated_at": _now(),
                }
            )

        return self._update(job_id, change)

    def cancel_job(self, job_id: uuid.UUID) -> JobRecord:
        """Mark the job as CANCELLED."""

        def change(job: JobRecord) -> JobRecord:
            self._transition(job.status, JobStatus.CANCELLED)
            return job.model_copy(
                update={
                    "status": JobStatus.CANCELLED,
                    "updated_at": _now(),
                }
            )

        return self._update(job_id, change)

    # The two transitions below are deliberately not in _VALID_TRANSITIONS.
    # That table governs what a running worker may do, and a worker must never
    # revive a FAILURE or CANCELLED job or fail one it was never handed. These
    # are only for JobService, which owns submission and manual retry.

    def requeue_for_retry(self, job_id: uuid.UUID) -> JobRecord:
        """Move a FAILURE job to RETRY for a manual re-run.

        CANCELLED is final: its task id was revoked, so a re-dispatch under
        the same id would be discarded by the workers.
        """

        def change(job: JobRecord) -> JobRecord:
            if job.status != JobStatus.FAILURE:
                raise JobStateError(
                    f"Only FAILURE jobs can be requeued; job {job_id} "
                    f"is {job.status.value}."
                )
            return job.model_copy(
                update={
                    "status": JobStatus.RETRY,
                    "error_message": None,
                    "updated_at": _now(),
                }
            )

        return self._update(job_id, change)

    def mark_dispatch_failed(self, job_id: uuid.UUID, error_message: str) -> JobRecord:
        """Fail a PENDING or RETRY job whose task never reached the queue."""

        def change(job: JobRecord) -> JobRecord:
            if job.status not in (JobStatus.PENDING, JobStatus.RETRY):
                raise JobStateError(
                    f"Job {job_id} is {job.status.value}; only a job that was never "
                    "dispatched can be marked as a dispatch failure."
                )
            return job.model_copy(
                update={
                    "status": JobStatus.FAILURE,
                    "error_message": error_message,
                    "updated_at": _now(),
                }
            )

        return self._update(job_id, change)

    def mark_dispatch_unconfirmed(self, job_id: uuid.UUID) -> JobRecord:
        """Record that a PENDING or RETRY job's queue hand-off is unconfirmed.

        The status is left alone on purpose. If the message did reach the
        queue, the worker moves the job on as normal; if it did not, the job
        stays visibly flagged until someone cancels it. Failing it here could
        report a task as dead while it is about to run.

        A job the worker has already picked up is returned unchanged: that is
        proof the hand-off succeeded. The check and the write are one
        compare-and-set: a blind write here could land after a worker's claim
        and put the job back to PENDING, where a duplicate could claim it.
        """

        def change(job: JobRecord) -> JobRecord:
            if job.status not in (JobStatus.PENDING, JobStatus.RETRY):
                return job  # unchanged: nothing is written
            now = _now()
            return job.model_copy(
                update={
                    "metadata": {
                        **job.metadata,
                        "dispatch": {
                            "state": "unconfirmed",
                            "recorded_at": now.isoformat(),
                        },
                    },
                    "updated_at": now,
                }
            )

        return self._update(job_id, change)


# Global default instances for loose coupling across the async execution context
_default_store = RedisJobStore()
default_task_manager = TaskManager(_default_store)


def get_task_manager() -> TaskManager:
    """Return the global task manager singleton."""
    return default_task_manager
