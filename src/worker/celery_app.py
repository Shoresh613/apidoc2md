import logging
import multiprocessing as mp

from celery import Celery

from src.config import get_settings

settings = get_settings()

logger = logging.getLogger(__name__)

# Torch/ROCm stacks crash under the default "fork" start method;
# force "spawn" so every Celery child process gets a clean runtime.
try:
    mp.set_start_method("spawn", force=True)
except RuntimeError as exc:  # pragma: no cover - only fires once per process
    logger.debug("Multiprocessing start method already set: %s", exc)

celery_app = Celery(
    "api_doc2md",
    broker=settings.CELERY_BROKER_URL,
    backend=settings.CELERY_RESULT_BACKEND,
)

# Optional: you can configure serialization/accept/etc here
celery_app.conf.update(
    task_serializer="json",
    accept_content=["json"],
    result_serializer="json",
    timezone="UTC",
    enable_utc=True,
    broker_transport_options={
        # Increase Redis health check interval to reduce connection churn.
        "health_check_interval": 5,
    },
    # Reliability: ack after completion, requeue if a worker dies, and avoid over-prefetching
    task_acks_late=True,
    task_reject_on_worker_lost=True,
    worker_prefetch_multiplier=1,
)

# autodiscover tasks in the worker package
celery_app.autodiscover_tasks(["src.worker.tasks"])
