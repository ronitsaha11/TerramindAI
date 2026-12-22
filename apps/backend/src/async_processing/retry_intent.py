"""The durable record of a retry that is owed to a job.

Celery's own retry is a message published at the end of a failed delivery. If
that publish fails, Celery removes the original message (Reject, requeue=False)
and nothing remains that knows a retry was owed: the job sat in RETRY forever.

So the job record itself carries the retry, written in the same atomic
compare-and-set that moves the job to RETRY, before the original delivery is
acknowledged:

- ``metadata["attempt"]`` numbers the deliveries of a job: 0 for the first
  dispatch, +1 for every retry (automatic or manual). Every message carries the
  attempt it was published for, and a worker may claim the job only with the
  current one, so a stale, duplicate or re-published message can never run a
  retry twice.
- ``metadata["retry"]`` is the intent: which attempt is owed, the Celery retry
  count to send it with, when it is due, whether a publish has been confirmed,
  and when the reconciler should next look at it.

The job store keeps a sorted-set index of every job in RETRY with an intent,
scored by ``next_check_at`` and updated in the same atomic write as the
record. The reconciler reads due entries from it instead of scanning keys.
"""

import datetime
import random
from enum import StrEnum

from pydantic import BaseModel, ConfigDict

from src.async_processing.enums import JobStatus
from src.async_processing.models import JobRecord

ATTEMPT_KEY = "attempt"
INTENT_KEY = "retry"


class IntentState(StrEnum):
    SCHEDULED = "scheduled"  # recorded; no publish confirmed yet
    PUBLISHED = "published"  # a publish was confirmed (it may still be lost)


class RetryIntent(BaseModel):
    """A retry owed to a job in RETRY. Stored as ``metadata["retry"]``."""

    model_config = ConfigDict(frozen=True)

    attempt: int  # the delivery attempt this retry runs as
    retries: int  # Celery's request.retries for that delivery (retry budget)
    due_at: datetime.datetime  # earliest time the retry may run
    state: IntentState = IntentState.SCHEDULED
    next_check_at: datetime.datetime  # when the reconciler should look again
    publish_count: int = 0  # confirmed publishes of this attempt
    failures: int = 0  # consecutive failed publish attempts
    lease_owner: str | None = None  # reconciler currently publishing it
    lease_until: datetime.datetime | None = None
    created_at: datetime.datetime
    updated_at: datetime.datetime


def now() -> datetime.datetime:
    return datetime.datetime.now(datetime.UTC)


def attempt_of(job: JobRecord) -> int:
    """The attempt a delivery must carry to claim this job (0 before any retry)."""
    return int(job.metadata.get(ATTEMPT_KEY, 0))


def intent_of(job: JobRecord) -> RetryIntent | None:
    raw = job.metadata.get(INTENT_KEY)
    return RetryIntent.model_validate(raw) if raw else None


def with_intent(job: JobRecord, intent: RetryIntent | None) -> dict[str, object]:
    """The job's metadata with the intent replaced (or removed, for None)."""
    metadata = {k: v for k, v in job.metadata.items() if k != INTENT_KEY}
    if intent is not None:
        metadata[INTENT_KEY] = intent.model_dump(mode="json")
    return metadata


def index_score(job: JobRecord) -> float | None:
    """Where the job belongs in the retry index; None means not at all.

    A job is indexed exactly while it is in RETRY with an intent. Every write
    of the record recomputes this, so the index cannot drift from the records.
    """
    if job.status is not JobStatus.RETRY:
        return None
    intent = intent_of(job)
    return intent.next_check_at.timestamp() if intent is not None else None


def backoff(failures: int, base: float, cap: float) -> float:
    """Exponential backoff with jitter: about base * 2^(failures-1), capped.

    The jitter (50-100% of the delay) spreads re-publishes after an outage
    so a reconciler does not hit a recovering broker with a burst.
    """
    delay = min(cap, base * 2 ** max(0, failures - 1))
    return delay * random.uniform(0.5, 1.0)
