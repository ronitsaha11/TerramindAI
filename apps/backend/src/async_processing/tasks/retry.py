import uuid
from typing import NoReturn

from celery import Task

from src.async_processing.exceptions import TaskExecutionError
from src.async_processing.manager import TaskManager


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
