"""FastAPI application factory and document conversion endpoints.

The module wires Celery-backed job execution, synchronous wait helpers,
and convenience endpoints (`/health`, `/models`, `/jobs`) into a single
ASGI app that can be imported by uvicorn or other servers.
"""

import asyncio
import contextlib
import json
import logging
import shutil
import time
import uuid
from pathlib import Path
from typing import Any, Dict

from fastapi import FastAPI, File, HTTPException, Query, UploadFile
from fastapi.responses import FileResponse
import redis

from src.config import get_settings
from src.core import job_runner
from src.core import stats_tracker
from src import modal_supervisor
from src.models import ConversionModel, ConversionResponse
from src.worker.client import celery_client

try:
    from src.core import stats_tracker

    stats_dir = stats_tracker._stats_dir().resolve()
except Exception:
    stats_dir = None

# Initialize settings
settings = get_settings()
DEFAULT_WAIT_TIMEOUT = settings.WAIT_DEFAULT_TIMEOUT_SECONDS
MAX_WAIT_TIMEOUT = settings.WAIT_MAX_TIMEOUT_SECONDS
DEFAULT_POLL_INTERVAL = settings.WAIT_POLL_INTERVAL_SECONDS
MIN_POLL_INTERVAL = settings.WAIT_MIN_POLL_INTERVAL_SECONDS
INLINE_RESPONSE_LIMIT_BYTES = settings.INLINE_RESULT_MAX_BYTES
WAIT_MAX_CONCURRENT = settings.WAIT_MAX_CONCURRENT_REQUESTS

_wait_concurrency_lock = asyncio.Lock()
_active_wait_requests = 0
_model_inflight_counts: dict[ConversionModel, int] = {
    ConversionModel.DOCLING_LOCAL: 0,
    ConversionModel.DOCLING_MODAL: 0,
    ConversionModel.MISTRAL: 0,
}
_model_inflight_lock = asyncio.Lock()
_redis_client: redis.Redis | None = None
_redis_reserve_script = """
local key = KEYS[1]
local cap = tonumber(ARGV[1])
local val = tonumber(redis.call('get', key) or '0')
if cap > 0 and val >= cap then
  return -1
end
val = val + 1
redis.call('set', key, val)
return val
"""
logger = logging.getLogger(__name__)

# Create FastAPI app
app = FastAPI(
    title=settings.APP_TITLE,
    description=settings.APP_DESCRIPTION,
    version=settings.APP_VERSION,
)


async def _ensure_modal_ready_if_needed(model: ConversionModel) -> None:
    """Start/ready Modal serve for docling-modal requests before dispatching work."""
    if model != ConversionModel.DOCLING_MODAL:
        return

    await asyncio.to_thread(modal_supervisor.ensure_modal_ready, settings)


def _celery_queue_for_model(model: ConversionModel) -> str:
    """Route tasks to a per-model queue so workers can be sized separately."""
    if model == ConversionModel.DOCLING_LOCAL:
        return "docling-local"
    if model == ConversionModel.DOCLING_MODAL:
        return "docling-modal"
    if model == ConversionModel.MISTRAL:
        return "mistral"
    return "default"


def _model_capacity(model: ConversionModel) -> int:
    if model == ConversionModel.DOCLING_LOCAL:
        return settings.CONNECTIONS_LOCAL
    if model == ConversionModel.DOCLING_MODAL:
        return settings.CONNECTIONS_MODAL
    if model == ConversionModel.MISTRAL:
        return settings.CONNECTIONS_MISTRAL
    return 0


def _get_redis_client() -> redis.Redis | None:
    """Return a Redis client using the Celery broker URL (if Redis)."""
    global _redis_client
    if _redis_client is not None:
        return _redis_client
    if not settings.CELERY_BROKER_URL.startswith("redis://"):
        return None
    try:
        _redis_client = redis.Redis.from_url(settings.CELERY_BROKER_URL)
    except Exception:
        _redis_client = None
    return _redis_client


async def _get_inflight(model: ConversionModel) -> int:
    """Return in-flight count for the given model."""
    client = _get_redis_client()
    if client:
        try:
            val = await asyncio.to_thread(client.get, f"inflight:{model.value}")
            return int(val or 0)
        except Exception:
            pass
    async with _model_inflight_lock:
        return _model_inflight_counts.get(model, 0)


async def _reserve_model_slot(model: ConversionModel, capacity: int) -> bool:
    """Increment model inflight count if under capacity (Redis-backed if available)."""
    client = _get_redis_client()
    key = f"inflight:{model.value}"
    if client:
        try:
            res = await asyncio.to_thread(
                client.eval,
                _redis_reserve_script,
                1,
                key,
                capacity
                + settings.LOCAL_WORKERS_PER_NODE,  # TODO: Eval if add buffer to accept prefetch requests works
            )
            if res == -1:
                return False
            return True
        except Exception:
            # fall back to local counter
            pass

    async with _model_inflight_lock:
        current = _model_inflight_counts.get(model, 0)
        if capacity > 0 and current >= capacity:
            return False
        _model_inflight_counts[model] = current + 1
        return True


async def _release_model_slot(model: ConversionModel) -> None:
    """Decrement model inflight count (floor at zero)."""
    client = _get_redis_client()
    key = f"inflight:{model.value}"
    if client:
        try:
            await asyncio.to_thread(client.decr, key)
            return
        except Exception:
            pass

    async with _model_inflight_lock:
        current = _model_inflight_counts.get(model, 0)
        if current > 0:
            _model_inflight_counts[model] = current - 1


def _revoke_task_if_exists(task_id_path: Path) -> None:
    """Revoke a Celery task by id if present, marking the job as cancelled."""
    try:
        task_id = task_id_path.read_text().strip()
    except Exception:
        return

    if not task_id:
        return

    try:
        celery_client.control.revoke(task_id, terminate=True, signal="SIGTERM")
    except Exception:
        # Best-effort; if revoke fails, let the worker handle it.
        pass

    status_path = task_id_path.parent / "status.json"
    result_path = task_id_path.parent / "result.json"
    try:
        status_path.write_text(json.dumps({"status": "failed", "reason": "cancelled"}))
        result_path.write_text(
            json.dumps(
                {
                    "status": "failed",
                    "detail": "Cancelled due to request timeout",
                    "status_code": 504,
                }
            )
        )
    except Exception:
        pass


@app.get("/favicon.ico", include_in_schema=False)
async def favicon():
    """Return the small icon used by the API docs.

    Returns:
        FileResponse: Binary response containing `favicon.ico`.

    Raises:
        HTTPException: If the packaged icon cannot be located.
    """
    favicon_path = Path(__file__).parent.parent / "favicon.ico"
    if favicon_path.exists():
        return FileResponse(favicon_path)
    raise HTTPException(status_code=404, detail="Favicon not found")


def _celery_worker_health(
    timeout: float = 2.0, modal_available: bool | None = None
) -> Dict[str, Any]:
    """Ping Celery workers and summarize how many nodes respond."""
    modal_capacity = settings.CONNECTIONS_MODAL if modal_available is not False else 0
    try:
        inspector = celery_client.control.inspect(timeout=timeout)
        ping_result = inspector.ping() or {}
    except Exception as exc:  # pragma: no cover - defensive against broker outages
        logger.warning(
            "Celery inspect failed; treating workers as unreachable: %s", exc
        )
        return {
            "status": "unreachable",
            "nodes_up": 0,
            "workers": [],
            "queues_per_node": {},
            "model_capacity": {
                "docling_local": 0,
                "docling_modal": modal_capacity,
                "mistral": 0,
            },
            "error": str(exc),
        }

    workers = sorted(ping_result.keys())
    if not workers:
        return {
            "status": "unreachable",
            "nodes_up": 0,
            "workers": [],
            "queues_per_node": {},
            "model_capacity": {
                "docling_local": 0,
                "docling_modal": modal_capacity,
                "mistral": 0,
            },
        }

    def _queue_from_worker(worker_name: str) -> str | None:
        prefix = worker_name.split("@", 1)[0].lower()
        if prefix.startswith("local"):
            return "docling-local"
        if prefix.startswith("modal"):
            return "docling-modal"
        if prefix.startswith("mistral"):
            return "mistral"
        return None

    queue_counts: Dict[str, int] = {}
    for worker in workers:
        queue_name = _queue_from_worker(worker)
        if not queue_name:
            continue
        queue_counts[queue_name] = queue_counts.get(queue_name, 0) + 1

    model_capacity = {
        "docling_local": (queue_counts.get("docling-local", 0))
        * settings.LOCAL_WORKERS_PER_NODE,
        "docling_modal": modal_capacity,
        "mistral": settings.CONNECTIONS_MISTRAL,
    }

    return {
        "status": "ok",
        "nodes_up": len(workers),
        "workers": workers,
        "model_capacity": model_capacity,
    }


@app.get("/health")
async def health_check() -> Dict[str, Any]:
    """Report that the API process is running.

    Returns:
        Dict[str, Any]: Static metadata describing service health.
    """
    modal_status = await asyncio.to_thread(
        modal_supervisor.modal_health,
        settings,
        settings.HEALTH_CHECK_TIMEOUT_SECONDS,
        False,
    )
    modal_available = modal_status.get("endpoint_up")
    if modal_available is None:
        # Avoid marking Modal as down just because we skipped probing in /health.
        modal_available = True
    celery_health = await asyncio.to_thread(
        _celery_worker_health, modal_available=modal_available
    )

    return {
        "status": "healthy",
        "service": "document-to-markdown-api",
        "modal": modal_status,
        "celery": celery_health,
    }


@app.get("/stats")
async def stats() -> Dict[str, Any]:
    """Return aggregated conversion statistics across nodes."""
    return await asyncio.to_thread(stats_tracker.read_stats)


@app.get("/models")
async def list_models() -> Dict[str, Any]:
    """Enumerate supported conversion models and their limits.

    Returns:
        Dict[str, Any]: Model metadata, rate limits, and server details.
    """
    return {
        "models": [
            {
                "name": "docling-local",
                "description": f"Docling running locally on {settings.NUMBER_OF_NODES} Strix Halo GPU workers",
                "supports_url": False,
                "supports_upload": True,
                "default": True,
                "rate_limits": {
                    "max_concurrent_requests": settings.LOCAL_WORKERS_PER_NODE
                    * settings.NUMBER_OF_NODES,
                    "min_interval_seconds": settings.LOCAL_MIN_INTERVAL_SECONDS,
                    "notes": (
                        "Max 4-5 concurrent requests (GPU/memory intensive, "
                        "no time throttling)"
                    ),
                },
            },
            {
                "name": "docling-modal",
                "description": "Docling running on Modal (GPU-accelerated, scalable)",
                "supports_url": False,
                "supports_upload": True,
                "default": False,
                "rate_limits": {
                    "max_concurrent_requests": settings.CONNECTIONS_MODAL,
                    "min_interval_seconds": settings.MODAL_MIN_INTERVAL_SECONDS,
                    "notes": (
                        "Max 10 concurrent requests with min 1 second between "
                        "requests to external endpoint"
                    ),
                },
            },
            {
                "name": "mistral",
                "description": "Mistral OCR API",
                "supports_url": False,
                "supports_upload": True,
                "default": False,
                "rate_limits": {
                    "max_concurrent_requests": settings.CONNECTIONS_MISTRAL,
                    "min_interval_seconds": settings.MISTRAL_MIN_INTERVAL_SECONDS,
                    "max_file_size_mb": settings.MISTRAL_MAX_FILE_SIZE_MB,
                    "notes": (
                        "Max 10 concurrent requests with min 1 second between "
                        "requests to external endpoint. Files > 50MB automatically "
                        "fallback to docling-local."
                    ),
                },
            },
        ],
        "default_model": (
            "auto (prefers docling-local, routes to docling-modal when local "
            "capacity is full)"
        ),
        "server_workers": settings.WORKERS,
        "rate_limiting": (
            "Active - enforces max concurrent requests and minimum intervals "
            "per model to protect external endpoints"
        ),
    }


def create_app() -> FastAPI:
    """Return the shared FastAPI application instance.

    Returns:
        FastAPI: Configured ASGI app used by uvicorn and tests.
    """
    return app


@app.post("/jobs", response_model=ConversionResponse)
async def create_job(
    file: UploadFile = File(...),
    model: ConversionModel | None = Query(
        None,
        description=(
            "Conversion model. Omit to auto-route: prefer docling-local, "
            "fallback to docling-modal when local workers are full."
        ),
    ),
    wait_timeout: int = Query(
        DEFAULT_WAIT_TIMEOUT,
        ge=0,
        description="Maximum seconds to wait for completion",
    ),
    poll_interval: float = Query(
        DEFAULT_POLL_INTERVAL,
        gt=0.0,
        description="Seconds between status checks while waiting",
    ),
    ocr_bitmaps: bool = Query(
        False,
        description=(
            "Use Tesseract OCR on bitmap images detected in the document. "
            "Very quick but only extracts visible text, does not interpret charts."
        ),
    ),
    bitmap_threshold: float | None = Query(
        None,
        ge=0.0,
        le=1.0,
        description=(
            "Fraction of a page an image needs to occupy to invoke either OCR or VLM on it "
            f"(defaults to {settings.BITMAP_THRESHOLD_DEFAULT} when omitted)"
        ),
    ),
    use_vlm: bool = Query(
        False,
        description=(
            "Enable vision-language model (VLM) picture descriptions. "
            "Slower than OCR, but can ideally represent charts as markdown tables. "
            "Defaults to off."
        ),
    ),
    vlm_model: str | None = Query(
        None,
        description=(
            "Optional VLM model identifier when use_vlm is true. "
            f'Defaults to "{get_settings().VLM_DEFAULT_MODEL}".'
        ),
    ),
    system_prompt: str | None = Query(
        None,
        description="Optional system prompt override for VLM picture descriptions.",
    ),
    # TODO: implement page capping in the future
    cap_pages_at: int | None = Query(
        None,
        ge=1,
        description="Optional maximum number of pages to convert",
    ),
):
    """Persist an upload, dispatch Celery work, and optionally wait.

    Args:
        file (UploadFile): Uploaded document received from the client.
        model (ConversionModel): Conversion model to invoke via Celery.
        wait_timeout (int): Maximum seconds to wait for job completion.
        poll_interval (float): Interval between status polls while waiting.

    Returns:
        ConversionResponse: Inline response containing markdown results.

    Raises:
        HTTPException: If shared storage is unavailable, dispatch fails,
            or the job fails/times out while waiting.
    """
    job_id = str(uuid.uuid4())
    base = Path(settings.SHARED_STORAGE_PATH)
    try:
        base.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise HTTPException(
            status_code=500,
            detail="Shared storage is unavailable or not writable",
        ) from exc

    job_dir = base / job_id
    try:
        job_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise HTTPException(
            status_code=500,
            detail="Failed to prepare job directory in shared storage",
        ) from exc

    input_filename = file.filename or "input.bin"
    input_path = job_dir / input_filename
    content = await file.read()
    try:
        input_path.write_bytes(content)
    except OSError as exc:
        raise HTTPException(
            status_code=500,
            detail="Unable to persist uploaded file to shared storage",
        ) from exc

    # initial status
    (job_dir / "status.json").write_text(json.dumps({"status": "pending"}))

    # schedule background job via Celery task; no local conversion fallback
    reserved_model: ConversionModel | None = None
    release_wait_slot = False
    cleanup_after_response = False
    try:
        selected_model = model
        if selected_model is None:
            # Use a simple inflight counter for routing; prefer locals, spill
            # to modal once real slots (without the +1 buffer) are full.
            local_capacity_routing = (
                settings.LOCAL_WORKERS_PER_NODE * settings.NUMBER_OF_NODES
            )
            local_load = await _get_inflight(ConversionModel.DOCLING_LOCAL)
            if local_capacity_routing and local_load >= local_capacity_routing:
                selected_model = ConversionModel.DOCLING_MODAL
            else:
                selected_model = ConversionModel.DOCLING_LOCAL

        capacity = (
            settings.LOCAL_WORKERS_PER_NODE * settings.NUMBER_OF_NODES
            if selected_model == ConversionModel.DOCLING_LOCAL
            else _model_capacity(selected_model)
        )

        if not await _reserve_model_slot(selected_model, capacity):
            raise HTTPException(
                status_code=555,
                detail=(
                    f"All workers busy for {selected_model.value}; "
                    f"in-flight={await _get_inflight(selected_model)} "
                    f"capacity={capacity}. Retry shortly."
                ),
            )
        reserved_model = selected_model

        await _ensure_modal_ready_if_needed(selected_model)
        options = {"model": selected_model.value}
        if cap_pages_at is not None:
            options["cap_pages_at"] = cap_pages_at
        options["ocr_bitmaps"] = ocr_bitmaps
        if bitmap_threshold is not None:
            options["bitmap_threshold"] = bitmap_threshold
        options["use_vlm"] = use_vlm
        if use_vlm:
            options["vlm_model"] = vlm_model or "google/gemini-3-flash-preview"
            if system_prompt:
                options["system_prompt"] = system_prompt
        logger.info(
            "Dispatching job: job_id=%s model=%s options=%s",
            job_id,
            selected_model.value,
            options,
        )
        task = celery_client.send_task(
            "docling_convert_task",
            args=[job_id, input_filename, options],
            queue=_celery_queue_for_model(selected_model),
        )

        # store Celery task id for status polling
        (job_dir / "task_id.txt").write_text(task.id)

        release_wait_slot = await _acquire_wait_slot_if_needed()
        response = await _wait_for_job_completion(
            job_id=job_id,
            job_dir=job_dir,
            wait_timeout=min(max(wait_timeout, 0), MAX_WAIT_TIMEOUT),
            poll_interval=max(poll_interval, MIN_POLL_INTERVAL),
        )
        cleanup_after_response = True
        return response
    except HTTPException:
        # bubble up known HTTP errors (e.g., Modal CLI not configured)
        raise
    except Exception as exc:
        raise HTTPException(
            status_code=503,
            detail="Celery worker is unavailable; API node does not execute conversions.",
        ) from exc
    finally:
        if reserved_model:
            await _release_model_slot(reserved_model)
        if release_wait_slot:
            if cleanup_after_response:
                _cleanup_job_dir(job_dir)
            await _release_wait_slot()


async def _acquire_wait_slot_if_needed() -> bool:
    """Reserve a concurrency slot for synchronous wait requests.

    Returns:
        bool: True when a slot was reserved and must later be released.

    Raises:
        HTTPException: If demand exceeds the configured wait capacity.
    """
    if WAIT_MAX_CONCURRENT <= 0:
        return False

    global _active_wait_requests
    async with _wait_concurrency_lock:
        if _active_wait_requests >= WAIT_MAX_CONCURRENT:
            raise HTTPException(
                status_code=429,
                detail="Too many conversions are already waiting for completion. "
                "Try again later or reduce concurrency.",
            )
        _active_wait_requests += 1
        return True


async def _release_wait_slot() -> None:
    if WAIT_MAX_CONCURRENT <= 0:
        return

    global _active_wait_requests
    async with _wait_concurrency_lock:
        if _active_wait_requests > 0:
            _active_wait_requests -= 1


async def _wait_for_job_completion(
    job_id: str, job_dir: Path, wait_timeout: int, poll_interval: float
) -> ConversionResponse:
    """Poll shared storage until a conversion finishes or times out.

    Args:
        job_id (str): Identifier used to locate job metadata on disk.
        job_dir (Path): Directory containing request/input artifacts.
        wait_timeout (int): Maximum number of seconds to continue waiting.
        poll_interval (float): Minimum delay between polling attempts.

    Returns:
        ConversionResponse: Parsed response from the completed job.

    Raises:
        HTTPException: If the job fails, disappears, or exceeds the timeout.
    """
    deadline = time.monotonic() + wait_timeout
    while True:
        state = await job_runner.get_status(job_id)
        status_obj = state.get("status") or {}
        status = status_obj.get("status")
        result = state.get("result")

        if status == "completed":
            return _build_conversion_response(job_id, job_dir, result)
        if status == "failed":
            detail = "Job failed"
            status_code = 500
            if isinstance(result, dict):
                status_code = result.get("status_code") or status_code
                detail = result.get("detail") or result.get("error") or detail
            raise HTTPException(status_code=status_code, detail=detail)
        if status is None:
            raise HTTPException(status_code=404, detail="Job not found")

        now = time.monotonic()
        if now >= deadline:
            task_id_path = job_dir / "task_id.txt"
            await asyncio.to_thread(_revoke_task_if_exists, task_id_path)
            raise HTTPException(
                status_code=504,
                detail="Job did not complete within wait_timeout; cancelled.",
            )

        sleep_for = min(poll_interval, max(0.0, deadline - now))
        if sleep_for <= 0:
            task_id_path = job_dir / "task_id.txt"
            await asyncio.to_thread(_revoke_task_if_exists, task_id_path)
            raise HTTPException(
                status_code=504,
                detail="Job did not complete within wait_timeout; cancelled.",
            )
        await asyncio.sleep(sleep_for)


def _build_conversion_response(
    job_id: str, job_dir: Path, result_metadata: Any
) -> ConversionResponse:
    if not isinstance(result_metadata, dict):
        raise HTTPException(
            status_code=500, detail="Result metadata missing for completed job"
        )

    output_reference = result_metadata.get("output")
    if not output_reference:
        raise HTTPException(
            status_code=500, detail="Completed job is missing output metadata"
        )

    output_path = Path(output_reference)
    if not output_path.is_absolute():
        output_path = job_dir / output_path

    if not output_path.exists():
        alt = job_dir / Path(output_reference).name
        if alt.exists():
            output_path = alt
        else:
            raise HTTPException(status_code=500, detail="Output file missing on disk")

    try:
        size_bytes = output_path.stat().st_size
    except OSError as exc:
        raise HTTPException(
            status_code=500, detail="Cannot access output file"
        ) from exc

    if INLINE_RESPONSE_LIMIT_BYTES > 0 and size_bytes > INLINE_RESPONSE_LIMIT_BYTES:
        raise HTTPException(
            status_code=413,
            detail=(
                f"Output for job {job_id} is {size_bytes} bytes which exceeds the "
                "inline response cap. Retrieve the file directly from shared "
                "storage or raise INLINE_RESULT_MAX_BYTES."
            ),
        )

    try:
        markdown = output_path.read_text(encoding="utf-8")
    except OSError as exc:
        raise HTTPException(
            status_code=500, detail="Failed to read output file"
        ) from exc
    except UnicodeDecodeError as exc:
        raise HTTPException(
            status_code=500, detail="Output file is not valid UTF-8 markdown"
        ) from exc

    return ConversionResponse(
        markdown=markdown,
        pages=result_metadata.get("pages"),
        model_used=result_metadata.get("model_used") or "unknown",
        metadata=result_metadata.get("metadata"),
    )


def _cleanup_job_dir(job_dir: Path) -> None:
    """Remove temporary job artifacts after responding to the client.

    Args:
        job_dir (Path): Directory containing uploaded files and results.
    """
    if not job_dir.exists():
        return
    try:
        shutil.rmtree(job_dir)
    except Exception as exc:
        logger.warning("Failed to remove job directory %s: %s", job_dir, exc)


def _cleanup_stale_jobs(
    base: Path, max_age_seconds: int = settings.SHARED_CLEANUP_MAX_AGE_SECONDS
) -> None:
    """Delete job directories older than the given age (skips active jobs)."""
    if max_age_seconds <= 0 or not base.exists():
        return

    now = time.time()
    for entry in base.iterdir():
        if not entry.is_dir():
            continue

        # Skip the stats directory if it lives under shared storage.
        try:
            if stats_dir and entry.resolve() == stats_dir:
                continue
        except Exception:
            pass

        status_file = entry / "status.json"
        try:
            stat = entry.stat()
            age = now - stat.st_mtime
        except OSError:
            continue

        if age < max_age_seconds:
            continue

        try:
            if status_file.exists():
                status_obj = json.loads(status_file.read_text())
                status_val = (status_obj or {}).get("status")
                if status_val in {"pending", "running", "retrying"}:
                    continue
        except Exception:
            # If status cannot be read, fall back to age-based cleanup
            pass

        try:
            shutil.rmtree(entry)
            logger.info("Removed stale job directory %s (age %.0fs)", entry, age)
        except Exception as exc:
            logger.warning("Failed to remove stale job directory %s: %s", entry, exc)


async def _periodic_cleanup_shared_storage() -> None:
    """Periodically prune old job directories from shared storage."""
    interval = max(60, settings.SHARED_CLEANUP_INTERVAL_SECONDS)
    base = Path(settings.SHARED_STORAGE_PATH)
    while True:
        try:
            _cleanup_stale_jobs(base)
        except Exception as exc:
            logger.warning("Shared storage cleanup failed: %s", exc)
        await asyncio.sleep(interval)


@app.on_event("startup")
async def _start_background_tasks() -> None:
    app.state.cleanup_task = asyncio.create_task(_periodic_cleanup_shared_storage())


@app.on_event("shutdown")
async def _stop_background_tasks() -> None:
    task = getattr(app.state, "cleanup_task", None)
    if task:
        task.cancel()
        with contextlib.suppress(BaseException):
            await task
