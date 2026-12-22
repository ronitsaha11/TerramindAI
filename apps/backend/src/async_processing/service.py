import logging
import socket
import uuid
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any, NoReturn, cast

import redis
from celery import Celery, Task
from celery.signals import after_task_publish, before_task_publish
from kombu.exceptions import ContentDisallowed, EncodeError, OperationalError

from src.async_processing.enums import JobStatus
from src.async_processing.exceptions import (
    InvalidJobOperationError,
    JobCancellationError,
    JobDispatchError,
    JobDispatchUnconfirmedError,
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

# Errors that mean the queue infrastructure (broker or result backend) could not
# be reached. kombu wraps connection failures in OperationalError, and Celery's
# Redis result backend raises a bare RuntimeError once its reconnect attempts
# run out, so the whole cause chain is inspected rather than just the outermost
# exception. Anything else is a bug and stays a 500, never reported as an outage.
_INFRASTRUCTURE_UNAVAILABLE = (
    OperationalError,
    redis.exceptions.ConnectionError,
    redis.exceptions.TimeoutError,
    ConnectionError,
    TimeoutError,
    socket.gaierror,
)

# Raised while kombu prepares the message body, before anything is sent.
_NEVER_SENT = (EncodeError, ContentDisallowed)


def _caused_by(exc: BaseException, kinds: tuple[type[BaseException], ...]) -> bool:
    """True if *exc* or anything in its cause/context chain is one of *kinds*."""
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        if isinstance(current, kinds):
            return True
        seen.add(id(current))
        current = current.__cause__ or current.__context__
    return False


# --- publication tracking ----------------------------------------------------
#
# Celery's send_task runs in this order (celery 5.6, app/base.py):
#   1. result backend on_task_call  - the Redis backend subscribes to the
#                                     task's result channel here
#   2. before_task_publish signal
#   3. producer.publish             - the only step that talks to the broker
#   4. after_task_publish signal    - publish returned: the broker has it
# So an exception is unambiguous everywhere except inside step 3. These two
# receivers record how far a dispatch got. They are scoped to one dispatch
# through a ContextVar, so they do nothing for any other publish, including
# the worker's own retries.


@dataclass
class _PublishProgress:
    task_id: str
    started: bool = False
    accepted: bool = False


_current_publish: ContextVar[_PublishProgress | None] = ContextVar(
    "terramind_current_publish", default=None
)


def _matching_publish(headers: dict[str, Any] | None) -> _PublishProgress | None:
    progress = _current_publish.get()
    if progress is None or not headers or headers.get("id") != progress.task_id:
        return None
    return progress


def _on_before_publish(headers: dict[str, Any] | None = None, **_: Any) -> None:
    progress = _matching_publish(headers)
    if progress is not None:
        progress.started = True


def _on_after_publish(headers: dict[str, Any] | None = None, **_: Any) -> None:
    progress = _matching_publish(headers)
    if progress is not None:
        progress.accepted = True


# Strong references: a weakly held receiver could be collected, and a dispatch
# would then wrongly look as if it never reached the broker.
before_task_publish.connect(
    _on_before_publish, weak=False, dispatch_uid="terramind.dispatch.before_publish"
)
after_task_publish.connect(
    _on_after_publish, weak=False, dispatch_uid="terramind.dispatch.after_publish"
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
        """Queue the task exactly once, and record honestly how far it got.

        The task is published at most once per call; nothing here ever calls
        apply_async a second time. When something fails, what happens to the
        job depends on whether the message could have reached the broker:

        - certainly not (broker unreachable, or failure before publishing):
          the job is marked FAILURE, so it does not sit PENDING forever;
        - certainly yes (the broker accepted it): the job is left alone and
          the submission succeeds, because the task is queued;
        - unknown (the connection failed mid-publish): the job stays PENDING
          with an "unconfirmed" marker. Failing it could misreport a task that
          is about to run, and sending it again could run it twice.

        Error text from the broker, result backend or job store can carry
        connection URLs, so logs keep the exception type and responses use
        fixed messages.

        The message carries the job's attempt, so only it can claim this run
        of the job.
        """
        try:
            self._confirm_broker_reachable()
        except Exception as exc:
            # apply_async has not been called: nothing was published.
            self._fail_unpublished(job_id, exc)

        progress = _PublishProgress(task_id=str(job_id))
        token = _current_publish.set(progress)
        try:
            task_func.apply_async(
                kwargs={
                    "job_id_str": str(job_id),
                    "request_data": request_data,
                    "attempt": attempt,
                },
                task_id=str(job_id),
            )
        except Exception as exc:
            if progress.accepted:
                # Failed after the broker took the message, e.g. setting up a
                # result handle. The task is queued; failing the job would
                # contradict the worker that is about to run it.
                logger.warning(
                    "Job %s was queued, but a later step failed (%s); "
                    "the job is left as dispatched.",
                    job_id,
                    type(exc).__name__,
                )
                return
            if not progress.started or _caused_by(exc, _NEVER_SENT):
                # Failed before the publish began (the Redis result backend
                # subscribes first) or while serializing the body.
                self._fail_unpublished(job_id, exc)
            self._record_unconfirmed(job_id, exc)
        finally:
            _current_publish.reset(token)

    def _confirm_broker_reachable(self) -> None:
        """Make one round trip to the broker before publishing.

        kombu connects lazily, inside publish, so a broker that is simply down
        would otherwise fail mid-publish and be indistinguishable from a
        message that was lost in flight. Checking first turns the common case,
        broker unreachable, into a definite "not published".
        """
        with self._celery_app.producer_or_acquire() as producer:
            producer.connection.ensure_connection(max_retries=1, interval_start=0)
            # A pooled connection counts as connected even after the broker
            # has gone away, so for the Redis transport (the only one this
            # project configures) the channel's client is also pinged.
            client = getattr(producer.channel, "client", None)
            ping = getattr(client, "ping", None)
            if callable(ping):
                ping()

    def _fail_unpublished(self, job_id: uuid.UUID, exc: Exception) -> NoReturn:
        """Fail a job whose task was certainly not published, then raise."""
        if _caused_by(exc, _INFRASTRUCTURE_UNAVAILABLE):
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
                # Queue and job store are both down (they share Redis by
                # default). The task was not queued either way; the caller
                # still gets the dispatch failure, not a 500.
                logger.error(
                    "Job %s could not be marked FAILURE: job store unavailable.",
                    job_id,
                )
            raise JobDispatchError() from exc

        # Not an outage: a bug such as an unserializable payload. It stays a
        # 500, but the record must not sit PENDING for a task that was never
        # queued, so it is failed on a best-effort basis.
        logger.exception("Could not queue job %s: unexpected error.", job_id)
        try:
            self._task_manager.mark_dispatch_failed(
                job_id, "The job could not be queued because of an internal error."
            )
        except Exception:
            logger.error("Job %s could not be marked FAILURE.", job_id)
        raise exc

    def _record_unconfirmed(self, job_id: uuid.UUID, exc: Exception) -> None:
        """Flag a job whose publish outcome is unknown, then raise.

        Never fails the job and never publishes again. Recovery is explicit:
        if the message did arrive, the worker moves the job on; if not, the
        job stays PENDING and flagged until it is cancelled, and cancelling
        fences off a late delivery.
        """
        logger.error(
            "Publication of job %s is unconfirmed (%s); it is left PENDING and "
            "will not be sent again.",
            job_id,
            type(exc).__name__,
        )
        try:
            job = self._task_manager.mark_dispatch_unconfirmed(job_id)
        except Exception as store_exc:
            logger.error(
                "Job %s could not be flagged as unconfirmed (%s).",
                job_id,
                type(store_exc).__name__,
            )
        else:
            if job.status not in (JobStatus.PENDING, JobStatus.RETRY):
                # The worker has already picked it up: it was published.
                logger.warning(
                    "Job %s was picked up by a worker; publication confirmed.",
                    job_id,
                )
                return

        if _caused_by(exc, _INFRASTRUCTURE_UNAVAILABLE):
            raise JobDispatchUnconfirmedError(str(job_id)) from exc
        # A bug inside the publish step: still a 500, but the job is flagged
        # rather than failed, because the message may already be queued.
        raise exc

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
        except Exception as exc:
            if not _caused_by(exc, _INFRASTRUCTURE_UNAVAILABLE):
                raise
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
