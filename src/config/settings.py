"""Centralized settings definitions for the document conversion API."""

import os
from functools import lru_cache
from pathlib import Path
from typing import Dict
from logging import getLogger

from dotenv import load_dotenv

# Python 3.11+ provides tomllib; fall back to tomli for older runtimes.
try:  # pragma: no cover - fallback only for older interpreters
    import tomllib
except ModuleNotFoundError:  # pragma: no cover
    import tomli as tomllib  # type: ignore[import]

# Load environment variables
load_dotenv()
logger = getLogger(__name__)


def _read_app_version(default: str = "0.0.0") -> str:
    """Read the project version from `pyproject.toml`.

    Args:
        default (str): Fallback version string when parsing fails.

    Returns:
        str: Version string discovered from the packaging metadata.
    """
    pyproject_path = Path(__file__).resolve().parents[2] / "pyproject.toml"
    try:
        with pyproject_path.open("rb") as handle:
            data = tomllib.load(handle)
        project = data.get("project", {})
        version = project.get("version")
        if isinstance(version, str) and version.strip():
            return version.strip()
    except Exception:
        pass
    return default


class RateLimitConfig:
    """Rate limiting parameters applied per converter model.

    Attributes:
        max_concurrent (int): Maximum number of simultaneous requests allowed.
        min_interval (float): Minimum seconds between requests (0 disables pacing).
    """

    def __init__(self, max_concurrent, min_interval=1.0):
        self.max_concurrent = max_concurrent
        self.min_interval = min_interval


class Settings:
    """Immutable configuration container loaded from environment variables."""

    # API Settings
    APP_TITLE = "Document to Markdown API"
    APP_DESCRIPTION = (
        "Unified API for converting documents to Markdown using Docling or Mistral"
    )
    APP_VERSION = _read_app_version()
    HOST = "0.0.0.0"
    PORT = 8000
    # Also change --concurrency in docker-compose.worker.yml if modifying LOCAL_WORKERS_PER_NODE
    LOCAL_WORKERS_PER_NODE = 4
    NUMBER_OF_NODES = 3
    CONNECTIONS_LOCAL = LOCAL_WORKERS_PER_NODE * NUMBER_OF_NODES
    CONNECTIONS_MODAL = 20  # Match celery worker concurrency for docling-modal
    CONNECTIONS_MISTRAL = 9
    # Workers is the sum of all connection pools, i.e. the number of concurrent requests supported
    WORKERS = CONNECTIONS_LOCAL + CONNECTIONS_MODAL + CONNECTIONS_MISTRAL
    LOCAL_MIN_INTERVAL_SECONDS = 0.0
    MODAL_MIN_INTERVAL_SECONDS = 0.5
    MISTRAL_MIN_INTERVAL_SECONDS = 1.0

    # External API Settings
    MISTRAL_API_KEY = os.getenv("MISTRAL_API_KEY", "")
    VLM_DEFAULT_MODEL = "google/gemini-3-flash-preview"
    BITMAP_THRESHOLD_DEFAULT = 0.03  # Empirical scan: charts down to ~3% of page
    VLM_SYSTEM_PROMPT = (
        "Only if this image is a chart or diagram: represent it as a markdown table accurately. "
        "Any text that is not related to any chart or diagram present in the image SHALL BE IGNORED. "
        'Anything else than charts or diagrams: return an empty string (i.e. "", NOT the string "empty string" or similar).'
        "Do not add explanations, intro text or codefences. Do not wrap in ```markdown ```."
        "\n\nCRITICAL: Do not include JSON, do not include coordinates, do not include "
        "bounding boxes, and do not include pixel points. Provide ONLY the markdown content."
    )

    DOCLING_MODAL_FILE_ENDPOINT = "https://modal-upload.example.com"
    DOCLING_MODAL_STATUS_ENDPOINT = os.getenv(
        "DOCLING_MODAL_STATUS_ENDPOINT",
        "https://modal-status.example.com",
    )

    DOCLING_MODAL_WAIT_TIMEOUT_SECONDS = 30
    DOCLING_MODAL_WAIT_POLL_INTERVAL_SECONDS = 1.0
    DOCLING_MODAL_IDLE_SHUTDOWN_SECONDS = 15 * 60
    DOCLING_MODAL_TOKEN_ID = os.getenv("DOCLING_MODAL_TOKEN_ID", "")
    DOCLING_MODAL_TOKEN_SECRET = os.getenv("DOCLING_MODAL_TOKEN_SECRET", "")

    # Shared storage housekeeping
    SHARED_CLEANUP_INTERVAL_SECONDS = 600  # every 10 minutes
    SHARED_CLEANUP_MAX_AGE_SECONDS = 3600  # delete job dirs older than 1 hour

    # File Size Limits (in MB)
    MISTRAL_MAX_FILE_SIZE_MB = 50.0

    # Timeout Settings (in seconds)
    MODAL_REQUEST_TIMEOUT = 900
    WAIT_DEFAULT_TIMEOUT_SECONDS = 900
    WAIT_MAX_TIMEOUT_SECONDS = 3600
    WAIT_POLL_INTERVAL_SECONDS = 1.0
    WAIT_MIN_POLL_INTERVAL_SECONDS = 0.5
    WAIT_MAX_CONCURRENT_REQUESTS = WORKERS
    INLINE_RESULT_MAX_BYTES = 50 * 1024 * 1024
    UVICORN_TIMEOUT_KEEP_ALIVE = 120
    UVICORN_GRACEFUL_TIMEOUT = 30
    HEALTH_CHECK_TIMEOUT_SECONDS = 10

    # Shared storage for async job input/output
    SHARED_STORAGE_PATH = os.getenv("SHARED_STORAGE_PATH", "/mnt/apidoc2md")

    # Celery configuration (broker and result backend)
    CELERY_BROKER_URL = os.getenv("CELERY_BROKER_URL", "redis://localhost:6379/0")
    CELERY_RESULT_BACKEND = os.getenv(
        "CELERY_RESULT_BACKEND", "redis://localhost:6379/1"
    )

    # Rate Limit Configurations
    RATE_LIMITS: Dict[str, RateLimitConfig] = {
        "docling-local": RateLimitConfig(
            max_concurrent=CONNECTIONS_LOCAL, min_interval=LOCAL_MIN_INTERVAL_SECONDS
        ),
        "docling-modal": RateLimitConfig(
            max_concurrent=CONNECTIONS_MODAL, min_interval=MODAL_MIN_INTERVAL_SECONDS
        ),
        "mistral": RateLimitConfig(
            max_concurrent=CONNECTIONS_MISTRAL,
            min_interval=MISTRAL_MIN_INTERVAL_SECONDS,
        ),
    }

    @classmethod
    def validate(cls) -> None:
        """Perform lightweight validation on critical settings."""
        if not cls.MISTRAL_API_KEY:
            logger.warning(
                "MISTRAL_API_KEY is not set; Mistral conversions (also as Docling fallback) will fail."
            )


@lru_cache()
def get_settings() -> Settings:
    """Return a cached instance of `Settings`.

    Returns:
        Settings: Singleton loaded from environment variables and defaults.
    """
    settings = Settings()
    settings.validate()
    return settings
