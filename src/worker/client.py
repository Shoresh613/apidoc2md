"""Thin Celery client for dispatching conversion tasks from the API host."""

from celery import Celery

from src.config import get_settings

settings = get_settings()

celery_client = Celery(
    "api_doc2md_client",
    broker=settings.CELERY_BROKER_URL,
    backend=settings.CELERY_RESULT_BACKEND,
    broker_transport_options={
        # Match worker heartbeat/health check interval for Redis connections.
        "health_check_interval": 5,
    },
)
