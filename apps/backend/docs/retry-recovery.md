# Durable retries and the retry reconciler

## The defect

A worker that hits a transient error moved the job to RETRY and called
`Task.retry`, which publishes a new message and then drops the current one.
In Celery 5.6.3, if that publish raises, `Task.retry` raises
`Reject(requeue=False)` and the worker removes the original delivery. Nothing
was left that knew a retry was owed, so the job stayed in RETRY forever. This
was reproduced on real workers.

If the broker was fully down, the reject failed too: the unacknowledged
message was restored after the visibility timeout, and the job recovered by
accident.

## The record

No new status and no migration. Two fields in the job's `metadata`:

| Field | Meaning |
|---|---|
| `attempt` | Delivery number: 0 for the first dispatch, plus 1 for every retry (automatic or manual). Missing means 0. |
| `retry` | The intent, present only while a retry is owed: `attempt` (the attempt owed), `retries` (Celery's `request.retries` to send it with, which is the retry budget), `due_at`, `state` (`scheduled` or `published`), `next_check_at`, `publish_count`, `failures`, `lease_owner`, `lease_until`, `created_at`, `updated_at`. |

The Redis sorted set `job-retry:due` holds one member per job in RETRY with an
intent, scored by `next_check_at`. Every record write uses one Lua script that
compares and sets the record, then adds or removes the index entry. The index
therefore cannot disagree with the records. The key is outside `job:*`, which
`list_jobs` treats as records.

The reconciler reads `ZRANGEBYSCORE -inf now LIMIT 0 batch`, never `KEYS`.
RETRY records written before this change have no intent, are never indexed,
and are left alone.

## Transitions

Every transition is one compare-and-set on the record, so a concurrent writer
makes it retry against the new value or be refused.

| Transition | From → to | Attempt | Atomic condition | If the process dies | Duplicates |
|---|---|---|---|---|---|
| Submit | new → PENDING | 0 | create | Dispatch error marks FAILURE, or the job stays PENDING (unchanged behaviour) | n/a |
| Claim | PENDING / RETRY → RECEIVED | unchanged | Status is claimable, and the message's `attempt` equals the record's (None is accepted for messages from before this change). The intent is removed. | The delivery is unacknowledged (acks_late) and is restored; its claim then finds RECEIVED and is a duplicate | Same attempt: DUPLICATE. Other attempt: STALE. Finished: NOT_CLAIMABLE. The task returns without running. |
| Start / progress / success / failure | unchanged rules | unchanged | Unchanged rules; failure also removes any intent | Unchanged | Unchanged |
| Owe a retry (worker) | STARTED / PROCESSING → RETRY | +1 | Valid transition. Intent written with `due_at = now + default_retry_delay` and `next_check_at = due_at + grace`. | Before the publish: the intent is recorded, the original delivery is restored as a stale attempt and refused, and the reconciler publishes the retry at `due_at + grace`. | n/a |
| Worker publishes | RETRY | unchanged | Message carries `attempt`, ETA `due_at`, Celery `retries` | Success: intent becomes `published` (best effort). `Reject`: `next_check_at = due_at`, so the reconciler publishes it once it is due. | A lost confirmation leaves two messages for one attempt; only one can claim. |
| Give up | STARTED / PROCESSING → FAILURE | unchanged | Budget check runs before any RETRY write, so nothing is owed or published | n/a | n/a |
| Manual retry | FAILURE → RETRY | +1 | Status is FAILURE. Intent with `retries = 0` (fresh budget), due now. | Dispatch fails: FAILURE as before. Dispatch is lost: the reconciler publishes it. | As above |
| Cancel | any non-terminal → CANCELLED | unchanged | Valid transition. The intent is removed. **The record is written before the task id is revoked.** | Revoke not sent: the job is still CANCELLED, every later write is refused, and the running task's result is discarded. | Every message is NOT_CLAIMABLE |
| Reconciler lease | RETRY | unchanged | Intent attempt matches, `next_check_at <= now`, and no live lease. Sets owner and `lease_until`, and moves `next_check_at` to `lease_until`. | The lease expires and another reconciler takes over. | Only one compare-and-set wins. |
| Reconciler publishes | RETRY | unchanged | Message for the intent's attempt, same task id, Celery `retries` from the intent, ETA `max(due_at, now)`. Outcome recorded only while it still holds the lease on the same attempt. | Published but not recorded: published again after the lease expires; harmless. | Only one delivery per attempt can claim. |
| Reconciler gives up | RETRY → FAILURE | unchanged | The intent is over budget (`retries > max_retries`) or the request data is missing. | Retried next pass | n/a |

Exactly-once delivery is not provided and is not claimed. A message can be
delivered more than once. The claim guarantees that only one delivery of a
given attempt runs the pipeline.

## Cancellation

`cancel_job` writes CANCELLED first and revokes second. Previously the order
was reversed. If a worker failed the job between the check and the write, the
cancel was refused but the task id was already revoked. Workers discard a
revoked id, so a later manual retry of that FAILURE job, which reuses the
job id, would be dropped silently. A cancelled job stays final (PR #23), and
cancelling drops its owed retry in the same write.

## The reconciler

`python -m src.async_processing.reconciler` runs as its own process. It needs
the job store, the broker and the task registry, and does not need the API.
Each pass:

1. Reads up to `RETRY_RECONCILER_BATCH_SIZE` due jobs, earliest first.
2. Leases each job.
3. Publishes the owed attempt.
4. Records the outcome.

| Outcome | Next check |
|---|---|
| Publish confirmed | `max(due_at, now) + grace`, growing with jitter on each re-publish up to `RETRY_RECONCILER_MAX_BACKOFF_SECONDS`, in case the message is still lost |
| Publish failed | Exponential backoff with jitter |
| Broker unreachable | Same backoff for that job, and the rest of the pass waits for the next one |

The loop sleeps (jittered) between passes, so it never busy-polls. It backs off
when the job store is down and stops cleanly on SIGTERM. Any number of
reconcilers can run at once.

| Setting | Default |
|---|---|
| `RETRY_PUBLISH_GRACE_SECONDS` | 60 |
| `RETRY_RECONCILER_INTERVAL_SECONDS` | 5 |
| `RETRY_RECONCILER_BATCH_SIZE` | 50 |
| `RETRY_RECONCILER_LEASE_SECONDS` | 30 |
| `RETRY_RECONCILER_MAX_BACKOFF_SECONDS` | 300 |

### Why not Celery beat or a periodic task

Beat schedules through the broker, and a worker executes what it schedules.
The reconciler exists for the cases where publishing to that broker failed or
a worker died, so it must not depend on either. A plain process only needs the
job store to find work, and keeps retrying the broker until it can publish.

## Deployment

**The reconciler is required.** Attempt fencing means a delivery restored after
a worker crash is refused as stale. Before this change, that restored delivery
re-ran the job. Now the reconciler is what publishes the owed retry. Run at
least one reconciler wherever workers run.

`docker-compose.yml` is deliberately unchanged in this PR. A service using the
backend image would look like this:

```yaml
  retry_reconciler:
    image: terramind-backend:latest
    command: python -m src.async_processing.reconciler
    environment:
      REDIS_URL: redis://redis:6379/0
      CELERY_BROKER_URL: redis://redis:6379/0
    depends_on:
      redis:
        condition: service_healthy
    restart: unless-stopped
```

It needs no published port.

## Limitations

- While no reconciler runs, a failed or lost retry publish stays owed. It is
  recorded and indexed, but nothing publishes it.
- A job whose workers are down for a long time is re-published at most every
  `RETRY_RECONCILER_MAX_BACKOFF_SECONDS`. When a worker returns, the extra
  messages are refused at the claim, cheaply.
- Leases compare against each reconciler's clock. Clock skew between hosts
  larger than the lease weakens the lease, though never the claim.
- Messages published before this change carry no attempt and are accepted
  without the fence, as before.
