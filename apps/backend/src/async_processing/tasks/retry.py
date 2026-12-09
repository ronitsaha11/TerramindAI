import logging
import uuid
from typing import NoReturn

from celery import Task

from src.async_processing.exceptions import (
    JobStoreUnavailableError,
    TaskExecutionError,
)
from src.async_processing.manager import TaskManager

logger = logging.getLogger(__name__)


def claim_delivery(task: Task, manager: TaskManager, job_id: uuid.UUID) -> bool:
    """Claim the job for this delivery. False means: do not run anything.

    The claim is a single compare-and-set, so of two deliveries racing for the
    same job exactly one gets True. A refused delivery (a duplicate, a stale
    message for a finished or cancelled job, or a job that no longer exists)
    returns without touching the record, which another actor owns.

    If the job store cannot be reached, nothing was claimed and nothing has
    run, so asking Celery to deliver this message again later is safe; that is
    what Task.retry does. It never counts as a claim.
    """
    try:
        claim = manager.claim_job(job_id)
    except JobStoreUnavailableError as exc:
        raise task.retry(exc=exc) from exc

    if claim.claimed:
        return True
    status = claim.job.status.value if claim.job is not None else "missing"
    logger.warning(
        "Delivery %s of job %s not run: %s (job is %s).",
        task.request.retries,
        job_id,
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
    """
    max_retries = task.max_retries
    if max_retries is not None and task.request.retries >= max_retries:
        message = f"Gave up after {max_retries} retries: {exc}"
        manager.mark_failure(job_id, error_message=message)
        raise TaskExecutionError(message) from exc

    manager.mark_retry(job_id)
    raise task.retry(exc=exc) from exc
