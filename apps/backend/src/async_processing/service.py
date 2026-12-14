import logging
import uuid
from typing import Any, cast

import redis
from celery import Celery, Task
from kombu.exceptions import OperationalError

from src.async_processing.enums import JobStatus
from src.async_processing.exceptions import (
    InvalidJobOperationError,
    JobCancellationError,
    JobDispatchError,
    JobRetryError,
    JobStateError,
    JobStoreUnavailableError,
)
from src.async_processing.manager import TaskManager
from src.async_processing.models import JobProgress, JobRecord
from src.async_processing.registry import TaskRegistry
from src.async_processing.retry_intent import (
    IntentState,
    RetryIntent,
    attempt_of,
)

logger = logging.getLogger(__name__)

# What apply_async raises when the broker cannot be reached: kombu wraps
# connection failures in OperationalError, and a raw client error can surface
# unwrapped. Anything else, such as a payload that fails to serialize, is a
# bug and stays a 500 rather than being reported as an outage.
_BROKER_UNAVAILABLE = (
    OperationalError,
    redis.exceptions.ConnectionError,
    redis.exceptions.TimeoutError,
    ConnectionError,
    TimeoutError,
)


class JobService:
    """
    Application-layer interface for asynchronous execution orchestration.
    Bridges the REST API with the async processing infrastructure.
    """

    def __init__(
        self,
        task_manager: TaskManager,
        task_registry: TaskRegistry,
        celery_app: Celery,
    ) -> None:
        """
        Initialize the JobService.

        Args:
            task_manager: Manager orchestrating job lifecycles.
            task_registry: Registry containing decoupled task definitions.
            celery_app: The Celery application instance acting as the dispatcher.
        """
        self._task_manager = task_manager
        self._task_registry = task_registry
        self._celery_app = celery_app

    def submit_ai_inference(self, payload: dict[str, Any]) -> uuid.UUID:
        """Submit an AI inference background job."""
        task_name = "run_ai_inference_task"
        return self._submit_job(task_name, payload)

    def submit_geospatial_vectorization(self, payload: dict[str, Any]) -> uuid.UUID:
        """Submit a Geospatial vectorization background job."""
        task_name = "run_geospatial_vectorization_task"
        return self._submit_job(task_name, payload)

    def _submit_job(self, task_name: str, payload: dict[str, Any]) -> uuid.UUID:
        """Internal helper to dispatch jobs."""
        # 1. Resolve registered task to verify it exists
        task_func = cast(Task, self._task_registry.lookup(task_name))

        # 2. Create initial job record in PENDING state
        job = self._task_manager.create_job(
            task_name=task_name, metadata={"request_data": payload}
        )

        # 3. Dispatch the registered Celery task, reusing the job id as task id.
        self._dispatch(task_func, job.job_id, payload, attempt_of(job))

        return job.job_id

    def _dispatch(
        self,
        task_func: Task,
        job_id: uuid.UUID,
        request_data: dict[str, Any],
        attempt: int,
    ) -> None:
        """Queue the task; if the queue is unreachable, fail the job record.

        Without this, a broker outage left the record PENDING (or RETRY)
        forever: it showed in the job list but could never run. The message
        carries the job's attempt, so only it can claim this run of the job.
        """
        try:
            task_func.apply_async(
                kwargs={
                    "job_id_str": str(job_id),
                    "request_data": request_data,
                    "attempt": attempt,
                },
                task_id=str(job_id),
            )
        except _BROKER_UNAVAILABLE as exc:
            # The exception text can carry broker URLs, so neither the stored
            # record nor the response repeats it; the log keeps the type only.
            logger.error(
                "Could not queue job %s (%s); marking it FAILURE.",
                job_id,
                type(exc).__name__,
            )
            try:
                self._task_manager.mark_dispatch_failed(
                    job_id, "The job queue was unavailable; the job was not started."
                )
            except JobStoreUnavailableError:
                # Broker and job store are both down (they share Redis by
                # default). The task was not queued either way; the caller
                # still gets the dispatch failure, not a 500.
                logger.error(
                    "Job %s could not be marked FAILURE: job store unavailable.",
                    job_id,
                )
            raise JobDispatchError() from exc
        except Exception:
            # Not an outage: a bug such as an unserializable payload. It stays
            # a 500, but the record must not sit PENDING for a task that was
            # never queued, so it is failed on a best-effort basis.
            logger.exception("Could not queue job %s: unexpected error.", job_id)
            try:
                self._task_manager.mark_dispatch_failed(
                    job_id, "The job could not be queued because of an internal error."
                )
            except Exception:
                logger.error("Job %s could not be marked FAILURE.", job_id)
            raise

    def get_job(self, job_id: uuid.UUID) -> JobRecord:
        """Retrieve a job record."""
        return self._task_manager.get_job(job_id)

    def get_job_status(self, job_id: uuid.UUID) -> JobStatus:
        """Retrieve just the job status."""
        job = self.get_job(job_id)
        return job.status

    def get_job_progress(self, job_id: uuid.UUID) -> JobProgress | None:
        """Retrieve just the job progress."""
        job = self.get_job(job_id)
        return job.progress

    def get_job_result(self, job_id: uuid.UUID) -> str:
        """Retrieve the job result reference. Raises error if incomplete."""
        job = self.get_job(job_id)
        if job.status != JobStatus.SUCCESS or not job.result_reference:
            raise InvalidJobOperationError(
                f"Job {job_id} is not in SUCCESS state or has no result."
            )
        return job.result_reference

    def list_jobs(self) -> list[JobRecord]:
        """List all jobs."""
        return self._task_manager.list_jobs()

    def cancel_job(self, job_id: uuid.UUID) -> JobRecord:
        """Cancel a running or pending job."""
        job = self.get_job(job_id)

        if job.status in (JobStatus.SUCCESS, JobStatus.FAILURE, JobStatus.CANCELLED):
            raise JobCancellationError(
                f"Cannot cancel job in terminal state {job.status.value}"
            )

        # The record first. If a worker finishes or fails the job in the
        # meantime, this is refused and nothing is revoked: a revoked task id
        # is discarded by every worker that saw the revoke, so revoking a job
        # that then ends up FAILURE would silently drop its manual retry.
        cancelled = self._task_manager.cancel_job(job_id)

        # Then stop the work in Celery. Cancelling does not depend on it: no
        # worker can move a CANCELLED job, and its owed retry is gone. If the
        # broker is unreachable, a running task finishes but its writes are
        # refused, so its result is discarded.
        try:
            self._celery_app.control.revoke(str(job_id), terminate=True)
        except _BROKER_UNAVAILABLE as exc:
            logger.warning(
                "Job %s cancelled, but the revoke was not sent (%s); a running "
                "task will finish and its result will be discarded.",
                job_id,
                type(exc).__name__,
            )
        return cancelled

    def retry_job(self, job_id: uuid.UUID) -> JobRecord:
        """Manually retry a failed job."""
        job = self.get_job(job_id)

        if job.status == JobStatus.SUCCESS:
            raise JobRetryError("Cannot retry a successfully completed job.")

        # Cancelling revokes the job's task id, and a retry re-dispatches that
        # same id: every worker that saw the revoke silently discards it for
        # hours, which used to leave the job in RETRY with nothing running.
        # So a cancelled job is final. Running it again would need a new task
        # id and its own design.
        if job.status == JobStatus.CANCELLED:
            raise JobRetryError(
                f"Job {job_id} was cancelled and cannot be retried. "
                "Submit a new job instead."
            )

        # Only a failed job may be re-run. Re-dispatching a job that is still
        # pending or running would execute it twice under the same task id.
        if job.status != JobStatus.FAILURE:
            raise JobRetryError(
                f"Only failed jobs can be retried; job {job_id} is {job.status.value}."
            )

        if "request_data" not in job.metadata:
            raise JobRetryError(
                "Cannot retry job: missing original request data in metadata."
            )

        task_func = cast(Task, self._task_registry.lookup(job.task_name))

        # Record the state change before dispatching, so a rejected transition
        # can never leave a task queued behind an error response.
        updated = self._task_manager.requeue_for_retry(job_id)
        attempt = attempt_of(updated)
        self._dispatch(task_func, job_id, job.metadata["request_data"], attempt)

        # Published: the reconciler leaves it alone unless it goes unclaimed.
        def published(intent: RetryIntent) -> RetryIntent | None:
            if intent.state is not IntentState.SCHEDULED:
                return None
            return intent.model_copy(
                update={
                    "state": IntentState.PUBLISHED,
                    "publish_count": intent.publish_count + 1,
                }
            )

        try:
            self._task_manager.amend_retry(job_id, attempt, published)
        except (JobStoreUnavailableError, JobStateError):
            pass  # only a hint for the reconciler; the retry is queued
        return updated
