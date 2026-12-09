from celery import Celery

from src.async_processing.config import get_celery_config
from src.core.config import settings

# Initialize the Celery application singleton
app = Celery(settings.APP_NAME)

# Apply settings from the config mapper
app.conf.update(**get_celery_config())

# Strict configuration overrides for deterministic reliability.
#
# Job state lives in the Redis job store (TaskManager), and nothing in the
# application reads Celery's own task results or states: the tasks return
# None and the API reports the job record. Storing results anyway made both
# sides depend on the result backend for nothing:
# - the API subscribed to its result channel before publishing every task, so
#   a result-backend outage failed submissions;
# - the worker wrote STARTED there before running the task body, so an outage
#   dropped the task unrun and left the job PENDING.
# Ignoring results removes both: Celery then never calls the result backend,
# for successes, failures, retries or revocations.
app.conf.update(
    task_track_started=False,
    task_acks_late=True,
    task_ignore_result=True,
)

# These task modules are imported purely for their side effect: importing them
# registers their tasks on the `app` above. They must come after `app` exists
# (the task modules import it), and nothing references them by name - so E402
# and F401 are both expected. Do NOT let `ruff --fix` remove these; dropping
# them makes FastAPI's enqueue fail with "task not registered" even though the
# worker itself starts fine.
import src.async_processing.tasks.ai_tasks  # noqa: E402, F401
import src.async_processing.tasks.geospatial_tasks  # noqa: E402, F401
