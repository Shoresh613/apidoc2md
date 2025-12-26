"""Expose the FastAPI application entrypoint for document conversion.

The module provides convenient re-exports (`app`, `create_app`, and the
Pydantic schemas) so deployment tools can import a single module.
"""

from logging import getLogger

from src.config import get_settings
from src.config.settings import Settings
from src.main import app, create_app
from src.models import ConversionModel, ConversionResponse

# Re-export for backward compatibility
__all__ = [
    "app",
    "create_app",
    "ConversionModel",
    "ConversionResponse",
    "get_settings",
]


if __name__ == "__main__":
    import uvicorn

    logger = getLogger("api")
    logger.info(f"Starting api-doc2md version {Settings.APP_VERSION}...")

    settings = get_settings()

    # For production with concurrent requests, use multiple workers
    # Recommendation: workers = (2 × CPU cores) + 1, capped at 20
    # For 20 workers: ensure you have 8+ CPU cores and 4-6GB RAM available
    # Note: When using workers, must pass app as import string
    uvicorn.run(
        "src.main:app",
        host=settings.HOST,
        port=settings.PORT,
        workers=settings.WORKERS,
        timeout_keep_alive=settings.UVICORN_TIMEOUT_KEEP_ALIVE,
        timeout_graceful_shutdown=settings.UVICORN_GRACEFUL_TIMEOUT,
    )

    # For development/testing (single-worker mode)
    # uvicorn.run("src.main:app", host="0.0.0.0", port=8000)
