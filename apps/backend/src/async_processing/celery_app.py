from celery import Celery

from src.async_processing.config import get_celery_config
from src.core.config import settings


class _TerraMindCelery(Celery):
    """Celery with no result backend.

    Nothing reads Celery's task results: the Redis job store (TaskManager) is
    the only record of a job's state. Disabling results per task is not enough
    on its own. Celery 5.6's revoke control handler
    (celery.worker.control._revoke) stores REVOKED unconditionally, and while a
    Redis result backend that accepts connections but never replies was hung,
    that write blocked the worker for redis_socket_timeout (120 s) per cancel.
    During that time the cancelled task kept running and new jobs stayed
    queued. DisabledBackend.store_result does nothing, so no result-backend
    call can block or fail.

    This is set as backend_cls rather than the result_backend setting.
    Celery's conf.result_backend lets the CELERY_RESULT_BACKEND environment
    variable override any configured value (docker-compose.yml sets it), but
    Celery._get_backend consults backend_cls first. The class attribute also
    survives Celery's app pickling, which rebuilds the app from its class.
    """

    backend_cls = "celery.backends.base:DisabledBackend"


# Initialize the Celery application singleton
app = _TerraMindCelery(settings.APP_NAME)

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
# Ignoring results removes both. The backend is also disabled outright
# (_TerraMindCelery above), which covers the one write these settings do not:
# REVOKED, stored by the revoke handler.
app.conf.update(
    task_track_started=False,
    task_acks_late=True,
    task_ignore_result=True,
    # Celery's default, pinned: storing errors of ignored tasks would bring
    # result writes back for every failure.
    task_store_errors_even_if_ignored=False,
)

# These task modules are imported purely for their side effect: importing them
# registers their tasks on the `app` above. They must come after `app` exists
# (the task modules import it), and nothing references them by name - so E402
# and F401 are both expected. Do NOT let `ruff --fix` remove these; dropping
# them makes FastAPI's enqueue fail with "task not registered" even though the
# worker itself starts fine.
import src.async_processing.tasks.ai_tasks  # noqa: E402, F401
import src.async_processing.tasks.geospatial_tasks  # noqa: E402, F401
