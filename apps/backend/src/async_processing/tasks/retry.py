import datetime
import logging
import uuid
from typing import NoReturn

from celery import Task
from celery.exceptions import Reject, Retry

from src.async_processing.exceptions import (
    JobStateError,
    JobStoreUnavailableError,
    TaskExecutionError,
)
from src.async_processing.manager import TaskManager
from src.async_processing.retry_intent import IntentState, RetryIntent, intent_of

logger = logging.getLogger(__name__)


def claim_delivery(
    task: Task, manager: TaskManager, job_id: uuid.UUID, attempt: int | None = None
) -> bool:
    """Claim the job for this delivery. False means: do not run anything.

    The claim is a single compare-and-set, so of two deliveries racing for the
    same job exactly one gets True. A refused delivery (a duplicate, a message
    for an earlier attempt, a stale message for a finished or cancelled job,
    or a job that no longer exists) returns without touching the record, which
    another actor owns.

    If the job store cannot be reached, nothing was claimed and nothing has
    run, so asking Celery to deliver this message again later is safe; that is
    what Task.retry does. It never counts as a claim.
    """
    try:
        claim = manager.claim_job(job_id, attempt)
    except JobStoreUnavailableError as exc:
        raise task.retry(exc=exc) from exc

    if claim.claimed:
        return True
    status = claim.job.status.value if claim.job is not None else "missing"
    logger.warning(
        "Delivery of job %s (attempt %s) not run: %s (job is %s).",
        job_id,
        attempt,
        claim.outcome.value,
        status,
    )
    return False


def retry_or_give_up(
    task: Task, manager: TaskManager, job_id: uuid.UUID, exc: Exception
) -> NoReturn:
    """Schedule a Celery retry for a transient error, or fail the job for good.

    Once ``request.retries`` reaches ``max_retries``, ``Task.retry`` re-raises
    ``exc`` instead of ``Retry``. Marking the job RETRY before that call would
    strand it there: no redelivery is coming, and workers may not move a RETRY
    job to FAILURE. So the limit is checked first, while the job is still
    STARTED/PROCESSING and FAILURE is a valid transition.

    Otherwise the retry is made durable before anything is published: the job
    moves to RETRY with the next attempt number and a retry intent, in one
    compare-and-set, while this delivery is still unacknowledged. Then the
    retry is published as that attempt. If the publish fails, Celery drops
    this delivery (Reject, requeue=False), and the reconciler publishes the
    retry from the intent once it is due. If the worker dies first, the same
    happens. A publish that is repeated is harmless: only one delivery of an
    attempt can claim the job.
    """
    max_retries = task.max_retries
    retries = task.request.retries
    if max_retries is not None and retries >= max_retries:
        message = f"Gave up after {max_retries} retries: {exc}"
        manager.mark_failure(job_id, error_message=message)
        raise TaskExecutionError(message) from exc

    # Celery's own delay for a manual retry (default_retry_delay), made an
    # absolute time so the record and the message agree on when it is due.
    due_at = datetime.datetime.now(datetime.UTC) + datetime.timedelta(
        seconds=float(task.default_retry_delay or 0)
    )
    job = manager.mark_retry(job_id, retries=retries + 1, due_at=due_at)
    intent = intent_of(job)
    assert intent is not None  # mark_retry always records one
    kwargs = {**(task.request.kwargs or {}), "attempt": intent.attempt}
    try:
        raise task.retry(exc=exc, eta=due_at, kwargs=kwargs) from exc
    except Retry:
        _note_publish(manager, job_id, intent.attempt, published=True)
        raise
    except Reject:
        logger.warning(
            "Retry %s of job %s could not be published; the reconciler will "
            "publish it when it is due.",
            intent.attempt,
            job_id,
        )
        _note_publish(manager, job_id, intent.attempt, published=False)
        raise


def _note_publish(
    manager: TaskManager, job_id: uuid.UUID, attempt: int, *, published: bool
) -> None:
    """Record how the worker's own retry publish went, on a best-effort basis.

    Only a hint for the reconciler: a confirmed publish is left alone until
    it is overdue, a failed one is published as soon as it is due. If this
    write is lost, the intent still says the retry is owed, so the retry is
    recovered either way, at worst a little later.
    """

    def amend(intent: RetryIntent) -> RetryIntent | None:
        if intent.state is not IntentState.SCHEDULED:
            return None
        if published:
            return intent.model_copy(
                update={
                    "state": IntentState.PUBLISHED,
                    "publish_count": intent.publish_count + 1,
                }
            )
        return intent.model_copy(
            update={"failures": intent.failures + 1, "next_check_at": intent.due_at}
        )

    try:
        manager.amend_retry(job_id, attempt, amend)
    except (JobStoreUnavailableError, JobStateError) as exc:
        logger.warning(
            "Could not record the retry publish of job %s (%s).",
            job_id,
            type(exc).__name__,
        )
