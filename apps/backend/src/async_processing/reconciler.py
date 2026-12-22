"""Publishes retries that were recorded on a job but never reached a worker.

A worker that hits a transient error records the retry on the job (see
retry_intent) and then publishes it. If that publish fails, is lost, or the
worker dies in between, the job is in RETRY with a retry owed and no message
on its way. This process finds those jobs and publishes the owed attempt.

Run it as its own service, next to the workers:

    python -m src.async_processing.reconciler

Why a separate process, not Celery beat or a periodic task: those are
triggered through the broker and run on a worker. The retries it has to
recover are exactly the ones whose publish to that broker failed, and a
worker that is down is one of the causes. The reconciler only needs the job
store to find work, and keeps retrying the broker with backoff until it can
publish.

Each pass:

1. Reads up to a batch of due jobs from the retry index (a sorted set, so
   this never scans keys or blocks Redis).
2. Leases each job with a compare-and-set on its record (owner plus expiry,
   and its next check moved to the lease expiry), so concurrent reconcilers
   skip it. A reconciler that dies holding a lease loses it when it expires.
3. Publishes the owed attempt, with its Celery retry count and due time, under
   the job's task id. Cancelling revokes that id, so a cancel still
   terminates or discards the retry.
4. Records the outcome on the intent:
   - a confirmed publish: check again after the grace period, backing off
     each time it is still unclaimed;
   - a failed one: try again after a backoff with jitter. If the broker is
     unreachable, the rest of the pass waits too.

A publish can land without being confirmed, and a job can be re-published
when its first message was merely slow. Neither runs it twice: a delivery
claims the job only with the attempt the job is waiting for, and only once.
A job that is claimed, finished, cancelled or moved to a new attempt leaves
the index in the same write, and every update of an intent checks the
attempt first, so a late reconciler never touches a newer state.
"""

import datetime
import logging
import random
import signal
import threading
import uuid
from dataclasses import dataclass, field
from enum import StrEnum
from types import FrameType
from typing import Any, cast

import redis
from celery import Task
from kombu.exceptions import OperationalError

from src.async_processing.exceptions import JobNotFoundError, JobStoreUnavailableError
from src.async_processing.manager import TaskManager, get_task_manager
from src.async_processing.registry import TaskRegistry, default_registry
from src.async_processing.retry_intent import (
    IntentState,
    RetryIntent,
    backoff,
    intent_of,
)
from src.core.config import settings

logger = logging.getLogger(__name__)

# What a publish raises when the broker cannot be reached (as in JobService).
_BROKER_UNAVAILABLE = (
    OperationalError,
    redis.exceptions.ConnectionError,
    redis.exceptions.TimeoutError,
    ConnectionError,
    TimeoutError,
)


class Outcome(StrEnum):
    PUBLISHED = "published"
    SKIPPED = "skipped"  # not due, leased by another reconciler, or gone
    PUBLISH_FAILED = "publish_failed"
    BROKER_UNAVAILABLE = "broker_unavailable"
    ABANDONED = "abandoned"  # failed: this retry can never be delivered


@dataclass
class PassResult:
    outcomes: dict[uuid.UUID, Outcome] = field(default_factory=dict)

    def count(self, outcome: Outcome) -> int:
        return sum(1 for o in self.outcomes.values() if o is outcome)


def _now() -> datetime.datetime:
    return datetime.datetime.now(datetime.UTC)


class RetryReconciler:
    def __init__(
        self,
        manager: TaskManager,
        registry: TaskRegistry,
        *,
        owner: str | None = None,
        batch_size: int | None = None,
        lease_seconds: float | None = None,
        grace_seconds: float | None = None,
        max_backoff_seconds: float | None = None,
    ) -> None:
        self._manager = manager
        self._registry = registry
        # Random, so nothing about the host ends up in job records.
        self.owner = owner or f"reconciler-{uuid.uuid4().hex[:12]}"
        self._batch = batch_size or settings.RETRY_RECONCILER_BATCH_SIZE
        self._lease = datetime.timedelta(
            seconds=lease_seconds or settings.RETRY_RECONCILER_LEASE_SECONDS
        )
        self._grace = grace_seconds or settings.RETRY_PUBLISH_GRACE_SECONDS
        self._cap = max_backoff_seconds or settings.RETRY_RECONCILER_MAX_BACKOFF_SECONDS

    def run_once(self, now: datetime.datetime | None = None) -> PassResult:
        """One pass over the jobs that are due. Raises JobStoreUnavailableError."""
        now = now or _now()
        result = PassResult()
        for job_id in self._manager.due_retry_jobs(now, self._batch):
            try:
                outcome = self._reconcile(job_id, now)
            except JobStoreUnavailableError:
                raise
            except Exception:
                # One bad record must not stall the others. Its lease expires
                # and it is looked at again then.
                logger.exception("Could not reconcile job %s.", job_id)
                outcome = Outcome.PUBLISH_FAILED
            result.outcomes[job_id] = outcome
            if outcome is Outcome.BROKER_UNAVAILABLE:
                # Everything else in the batch would fail the same way.
                break
        return result

    def _reconcile(self, job_id: uuid.UUID, now: datetime.datetime) -> Outcome:
        leased = self._lease_job(job_id, now)
        if leased is None:
            return Outcome.SKIPPED
        job, intent = leased

        try:
            task = cast(Task, self._registry.lookup(job.task_name))
        except JobNotFoundError:
            # Possibly a worker image newer than this process: not the job's
            # fault, so it is kept and looked at again after a backoff.
            logger.error(
                "Job %s needs task %r, which is not registered here.",
                job_id,
                job.task_name,
            )
            self._record_failure(job_id, intent, now)
            return Outcome.PUBLISH_FAILED
        if task.max_retries is not None and intent.retries > task.max_retries:
            return self._abandon(
                job_id, intent, f"Gave up after {task.max_retries} retries."
            )
        request_data = job.metadata.get("request_data")
        if request_data is None:
            return self._abandon(
                job_id, intent, "Cannot retry: the original request was not kept."
            )

        try:
            task.apply_async(
                kwargs={
                    "job_id_str": str(job_id),
                    "request_data": request_data,
                    "attempt": intent.attempt,
                },
                task_id=str(job_id),
                retries=intent.retries,
                eta=max(intent.due_at, now),
            )
        except _BROKER_UNAVAILABLE as exc:
            logger.warning(
                "Retry %s of job %s not published: broker unavailable (%s).",
                intent.attempt,
                job_id,
                type(exc).__name__,
            )
            self._record_failure(job_id, intent, now)
            return Outcome.BROKER_UNAVAILABLE
        except Exception:
            logger.exception(
                "Retry %s of job %s not published: unexpected error.",
                intent.attempt,
                job_id,
            )
            self._record_failure(job_id, intent, now)
            return Outcome.PUBLISH_FAILED

        self._record_published(job_id, intent, now)
        logger.info(
            "Published retry %s of job %s (Celery retries=%s, publish #%s).",
            intent.attempt,
            job_id,
            intent.retries,
            intent.publish_count + 1,
        )
        return Outcome.PUBLISHED

    def _lease_job(
        self, job_id: uuid.UUID, now: datetime.datetime
    ) -> tuple[Any, RetryIntent] | None:
        try:
            job = self._manager.get_job(job_id)
        except JobNotFoundError:
            return None
        intent = intent_of(job)
        if intent is None:
            return None
        lease_until = now + self._lease

        def take(current: RetryIntent) -> RetryIntent | None:
            if current.next_check_at > now:
                return None  # not due (another reconciler holds or moved it)
            if (
                current.lease_owner not in (None, self.owner)
                and current.lease_until is not None
                and current.lease_until > now
            ):
                return None
            return current.model_copy(
                update={
                    "lease_owner": self.owner,
                    "lease_until": lease_until,
                    "next_check_at": lease_until,
                }
            )

        leased = self._manager.amend_retry(job_id, intent.attempt, take)
        if leased is None:
            return None
        leased_intent = intent_of(leased)
        assert leased_intent is not None
        return leased, leased_intent

    def _release(
        self,
        job_id: uuid.UUID,
        intent: RetryIntent,
        update: dict[str, Any],
    ) -> None:
        def amend(current: RetryIntent) -> RetryIntent | None:
            if current.lease_owner != self.owner:
                return None  # the lease expired and someone else took it
            return current.model_copy(
                update={"lease_owner": None, "lease_until": None, **update}
            )

        self._manager.amend_retry(job_id, intent.attempt, amend)

    def _record_published(
        self, job_id: uuid.UUID, intent: RetryIntent, now: datetime.datetime
    ) -> None:
        count = intent.publish_count + 1
        # Unclaimed after the grace period: published again, waiting longer
        # each time, so a backlog of slow workers is not flooded.
        wait = backoff(count, self._grace, max(self._cap, self._grace))
        self._release(
            job_id,
            intent,
            {
                "state": IntentState.PUBLISHED,
                "publish_count": count,
                "failures": 0,
                "next_check_at": max(intent.due_at, now)
                + datetime.timedelta(seconds=max(wait, self._grace)),
            },
        )

    def _record_failure(
        self, job_id: uuid.UUID, intent: RetryIntent, now: datetime.datetime
    ) -> None:
        failures = intent.failures + 1
        wait = backoff(failures, 1.0, self._cap)
        self._release(
            job_id,
            intent,
            {
                "failures": failures,
                "next_check_at": now + datetime.timedelta(seconds=wait),
            },
        )

    def _abandon(self, job_id: uuid.UUID, intent: RetryIntent, message: str) -> Outcome:
        if self._manager.abandon_retry(job_id, intent.attempt, message) is None:
            return Outcome.SKIPPED
        logger.error("Job %s failed: %s", job_id, message)
        return Outcome.ABANDONED

    def run_forever(self, stop: threading.Event, interval: float | None = None) -> None:
        """Run passes until ``stop`` is set, sleeping between them (no busy loop)."""
        pause = interval or settings.RETRY_RECONCILER_INTERVAL_SECONDS
        store_failures = 0
        logger.info("Retry reconciler %s started (every %.1fs).", self.owner, pause)
        while not stop.is_set():
            wait = pause
            try:
                result = self.run_once()
                store_failures = 0
                if result.outcomes:
                    logger.info(
                        "Reconciler pass: %s",
                        {o.value: result.count(o) for o in Outcome if result.count(o)},
                    )
                if result.count(Outcome.BROKER_UNAVAILABLE):
                    wait = max(pause, backoff(1, pause * 2, self._cap))
                elif len(result.outcomes) >= self._batch:
                    wait = 0.0  # more due work is waiting
            except JobStoreUnavailableError:
                store_failures += 1
                wait = backoff(store_failures, pause, self._cap)
                logger.warning(
                    "Job store unavailable; next reconciler pass in %.1fs.", wait
                )
            except Exception:
                logger.exception("Reconciler pass failed unexpectedly.")
            stop.wait(wait * random.uniform(0.8, 1.2) if wait else 0)
        logger.info("Retry reconciler %s stopped.", self.owner)


def build() -> RetryReconciler:
    """The reconciler wired to the real job store and the registered tasks."""
    # Importing the app registers the tasks the reconciler publishes.
    import src.async_processing.celery_app  # noqa: F401

    return RetryReconciler(get_task_manager(), default_registry)


def main() -> None:
    logging.basicConfig(
        level=settings.LOG_LEVEL,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    stop = threading.Event()

    def request_stop(signum: int, _frame: FrameType | None) -> None:
        logger.info("Signal %s received; stopping after this pass.", signum)
        stop.set()

    signal.signal(signal.SIGTERM, request_stop)
    signal.signal(signal.SIGINT, request_stop)
    build().run_forever(stop)


if __name__ == "__main__":
    main()
