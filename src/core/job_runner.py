"""Async conversion job runner used as a simple fallback.

The module spins up `asyncio.Task` instances to run converters, storing
results inside the shared storage directory without needing Celery.
"""

import asyncio
import json
import traceback
from importlib import import_module
from pathlib import Path
from typing import Dict, Optional

from fastapi import HTTPException

from src.config import get_settings
from src.core import stats_tracker

_settings = get_settings()
_shared_base = Path(_settings.SHARED_STORAGE_PATH)
_shared_base.mkdir(parents=True, exist_ok=True)

# In-memory registry of asyncio.Task objects: job_id -> Task
_tasks: Dict[str, asyncio.Task] = {}


async def _run_conversion(
    job_id: str, input_filename: str, model: str
):
    job_dir = _shared_base / job_id
    status_path = job_dir / "status.json"
    result_path = job_dir / "result.json"

    # mark running
    status_path.write_text(json.dumps({"status": "running"}))

    try:
        input_path = job_dir / input_filename
        if not input_path.exists():
            raise FileNotFoundError(f"Input file not found: {input_path}")

        conv = _get_converter(model)
        start_time = asyncio.get_event_loop().time()
        result = await conv.convert_from_file(input_path)
        duration = asyncio.get_event_loop().time() - start_time

        # Save markdown output to file and result metadata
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
        }
        # write failure metadata
        result_path.write_text(json.dumps(err))
        status_path.write_text(json.dumps({"status": "failed"}))
        raise


def _get_converter(model: str):
    """Import and instantiate the requested converter lazily.

    Args:
        model (str): Converter identifier such as "docling-modal".

    Returns:
        BaseConverter: Fresh converter instance.

    Raises:
        ValueError: If the given model is unknown.
        RuntimeError: If the converter cannot be imported or instantiated.
    """
    module_map = {
        "docling-modal": ("src.converters.docling_modal", "DoclingModalConverter"),
        "docling-local": ("src.converters.docling_local", "DoclingLocalConverter"),
        "mistral": ("src.converters.mistral", "MistralConverter"),
    }
    if model not in module_map:
        raise ValueError(f"Unknown model: {model}")

    module_name, class_name = module_map[model]
    try:
        module = import_module(module_name)
        converter_cls = getattr(module, class_name)
        return converter_cls()
    except Exception as exc:  # noqa: BLE001
        raise RuntimeError(
            f"Converter '{model}' is unavailable. "
            "Install worker dependencies or run a Celery worker."
        ) from exc


def create_job(
    job_id: str,
    input_filename: str,
    model: str = "docling-local",
) -> None:
    """Schedule the converter execution as an asyncio task.

    Args:
        job_id (str): Unique identifier tied to disk storage.
        input_filename (str): Name of the uploaded file under the job directory.
        model (str): Converter to run if the fallback executes locally.

    Returns:
        None: The side-effect of scheduling a task is sufficient.
    """
    loop = asyncio.get_event_loop()
    task = loop.create_task(
        _run_conversion(job_id, input_filename, model)
    )
    _tasks[job_id] = task


def get_task(job_id: str) -> Optional[asyncio.Task]:
    return _tasks.get(job_id)


async def get_status(job_id: str) -> Dict[str, Optional[Dict]]:
    job_dir = _shared_base / job_id
    status_path = job_dir / "status.json"
    result_path = job_dir / "result.json"
    if not job_dir.exists():
        return {"status": None}
    status = None
    if status_path.exists():
        try:
            status = json.loads(status_path.read_text())
        except Exception:
            status = {"status": "unknown"}

    result = None
    if result_path.exists():
        try:
            result = json.loads(result_path.read_text())
        except Exception:
            result = None

    return {"status": status, "result": result}
