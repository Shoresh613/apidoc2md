import asyncio
import json
import logging
import threading
import time
import traceback
from pathlib import Path
from typing import Any, Dict

from fastapi import HTTPException

from src.config import get_settings
from src.core import stats_tracker
from src.core.rate_limiter import start_leak_watchdog
from src.converters.base import BaseConverter

from .celery_app import celery_app

settings = get_settings()
shared_base = Path(settings.SHARED_STORAGE_PATH)
shared_base.mkdir(parents=True, exist_ok=True)
logger = logging.getLogger(__name__)

# Reclaim leaked permits if worker threads die unexpectedly (segfaults, OOM, etc.).
start_leak_watchdog()

SYNC_POLL_INTERVAL = 0.3
SYNC_MAX_WAIT_SECONDS = 60.0

# One converter instance per thread to avoid thread-safety issues in shared GPU stacks.
_thread_local_cache = threading.local()


def _get_converter_instance(model: str) -> BaseConverter:
    cache: dict[str, BaseConverter] = getattr(_thread_local_cache, "converters", None)
    if cache is None:
        cache = {}
        _thread_local_cache.converters = cache

    if model in cache:
        return cache[model]

    if model == "docling-local":
        from src.converters.docling_local import DoclingLocalConverter

        cache[model] = DoclingLocalConverter()
        return cache[model]
    if model == "docling-modal":
        from src.converters.docling_modal import DoclingModalConverter

        cache[model] = DoclingModalConverter()
        return cache[model]
    if model == "mistral":
        from src.converters.mistral import MistralConverter

        cache[model] = MistralConverter()
        return cache[model]
    raise ValueError(f"Unknown model: {model}")


def _run_conversion(model: str, input_path: Path, options: Dict[str, Any]):
    """Execute the converter in a fresh event loop."""

    async def _run():
        converter = _get_converter_instance(model)
        converter_kwargs = {k: v for k, v in options.items() if k != "model"}
        return await converter.convert_from_file(input_path, **converter_kwargs)

    return asyncio.run(_run())


@celery_app.task(name="docling_convert_task", bind=True)
def docling_convert_task(
    self, job_id: str, input_filename: str, options: Dict[str, Any]
):
    """Execute a converter inside the worker container.

    Args:
        job_id (str): Identifier used to locate job files.
        input_filename (str): Name of the uploaded file, relative to `job_id`.
        options (Dict[str, Any]): Task options; expects `model` to match one
            of `docling-modal`, `docling-local`, or `mistral`.

    Returns:
        Dict[str, Any]: Metadata describing the successfully completed job.

    Raises:
        FileNotFoundError: If the expected files never appear in shared storage.
        ValueError: When an unrecognized model is provided.
        Exception: Propagated so Celery can mark the task as failed.
    """
    options = dict(options or {})
    job_dir = shared_base / job_id
    status_path = job_dir / "status.json"
    result_path = job_dir / "result.json"
    input_path = job_dir / input_filename

    _wait_for_shared_files(job_dir, input_path, status_path)
    if not input_path.exists():
        raise FileNotFoundError(f"Input file not found: {input_path}")

    model = options.get("model", "docling-local")
    converter_options = {k: v for k, v in options.items() if k != "model"}
    logger.info(
        "Worker starting conversion: job_id=%s model=%s options=%s",
        job_id,
        model,
        converter_options,
    )

    status_path.write_text(json.dumps({"status": "running", "attempt": 1}))
    try:
        start_time = time.monotonic()
        result = _run_conversion(model, input_path, options)
        duration = time.monotonic() - start_time

        output_filename = "output.md"
        output_path = job_dir / output_filename
        output_path.write_text(result.markdown)

        metadata = {
            "output": str(output_path),
            "pages": result.pages,
            "model_used": result.model_used,
            "metadata": result.metadata,
        }
        result_path.write_text(json.dumps(metadata))
        status_path.write_text(json.dumps({"status": "completed"}))
        stats_tracker.record_success(
            node=stats_tracker.get_node_name(),
            model=model,
            pages=result.pages,
            seconds=duration,
        )

        return metadata
    except Exception as exc:
        stats_tracker.record_failure(
            node=stats_tracker.get_node_name(),
            model=model,
        )
        status_code = 500
        err_detail = str(exc)
        if isinstance(exc, HTTPException):
            status_code = getattr(exc, "status_code", 500) or 500
            err_detail = exc.detail or err_detail

        err = {
            "status": "failed",
            "error": str(exc),
            "detail": err_detail,
            "status_code": status_code,
            "traceback": traceback.format_exc(),
            "attempts": 1,
        }
        result_path.write_text(json.dumps(err))
        status_path.write_text(json.dumps({"status": "failed"}))
        # Re-raise so Celery marks task as failed
        raise


@celery_app.task(name="ping")
def ping():
    return "pong"


def _wait_for_shared_files(job_dir: Path, input_path: Path, status_path: Path) -> None:
    """Block until the shared storage directory contains required files.

    Args:
        job_dir (Path): Base directory dedicated to the job.
        input_path (Path): Expected path of the uploaded input file.
        status_path (Path): Path for the status JSON file.

    Raises:
        FileNotFoundError: If the files do not become visible in time.
    """
    deadline = time.monotonic() + SYNC_MAX_WAIT_SECONDS
    while True:
        missing = []
        if not job_dir.exists():
            missing.append(job_dir)
        else:
            if not input_path.exists():
                missing.append(input_path)
            if not status_path.exists():
                missing.append(status_path)

        if not missing:
            return

        if time.monotonic() >= deadline:
            missing_str = ", ".join(str(p) for p in missing)
            raise FileNotFoundError(
                f"Shared storage synchronization timed out for job {job_dir.name}. "
                f"Missing: {missing_str}"
            )

        time.sleep(SYNC_POLL_INTERVAL)
