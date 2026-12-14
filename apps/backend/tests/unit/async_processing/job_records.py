"""Job records in specific states, built by the real TaskManager."""

import uuid
from typing import Any

from src.async_processing.interfaces import InMemoryJobStore
from src.async_processing.manager import TaskManager
from src.async_processing.models import JobRecord


def record_with_owed_retry(job_id: uuid.UUID, **kwargs: Any) -> JobRecord:
    """What the real mark_retry returns: the job in RETRY, owed attempt 1.

    Use as the side effect of a mocked ``mark_retry``.
    """
    manager = TaskManager(InMemoryJobStore())
    job = manager.create_job("task")
    manager.claim_job(job.job_id)
    manager.start_job(job.job_id)
    return manager.mark_retry(job.job_id, **kwargs).model_copy(
        update={"job_id": job_id}
    )
