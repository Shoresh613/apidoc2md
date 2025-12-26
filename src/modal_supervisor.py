"""Manage Modal authentication and on-demand `modal serve` for docling-modal.

This runs inside the API container to start/stop Modal serve as needed before
dispatching Celery jobs to workers. It is intentionally synchronous; callers
should run it in a thread to avoid blocking the FastAPI event loop.
"""

from __future__ import annotations

import contextlib
import fcntl
import logging
import shutil
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Dict, Iterator

import requests
from fastapi import HTTPException

from src.config.settings import Settings

# Module-level state to protect modal profile and serve lifecycle.
_modal_process: subprocess.Popen | None = None
_modal_lock = threading.Lock()
_last_used: float = 0.0
_reaper_started = False
_recovery_started = False
_modal_profile_ready = False
_modal_ready = False
_state_dir = Path("/tmp/modal_supervisor")
_modal_pid_file = _state_dir / "modal_serve.pid"
_modal_launch_lock_file = _state_dir / "modal_serve.lock"
_modal_probe_snapshot: Dict[str, Any] | None = None
_modal_probe_inflight = False
_modal_probe_event: threading.Event | None = None
_modal_probe_result: Dict[str, Any] | None = None
_modal_probe_failures = 0
_recovery_needed = False
_next_recovery_attempt = 0.0
_recovery_backoff = 30.0
_recovery_settings: Settings | None = None
logger = logging.getLogger(__name__)


def _ensure_state_dir() -> None:
    """Create the state directory used for inter-process coordination."""
    _state_dir.mkdir(parents=True, exist_ok=True)


def _write_modal_pid_flag(pid: int) -> None:
    """Persist the current modal serve PID so other workers know it is running."""
    try:
        _ensure_state_dir()
        _modal_pid_file.write_text(str(pid))
    except OSError:
        # If we cannot write the marker, fail silently; the HTTP readiness check
        # still prevents duplicate starts in most cases.
        pass


def _clear_modal_pid_flag(expected_pid: int | None = None) -> None:
    """Remove the PID marker when modal serve stops."""
    try:
        if expected_pid is not None:
            try:
                raw = _modal_pid_file.read_text().strip()
                if int(raw) != expected_pid:
                    return
            except (OSError, ValueError):
                pass
        _modal_pid_file.unlink(missing_ok=True)
    except OSError:
        pass
    finally:
        global _modal_ready
        _modal_ready = False


def _pid_is_modal_serve(pid: int) -> bool:
    """Check whether a PID belongs to the modal serve process we started."""
    cmdline_path = Path("/proc") / str(pid) / "cmdline"
    if not cmdline_path.exists():
        return False
    try:
        cmdline_raw = cmdline_path.read_text()
    except OSError:
        return False

    parts = [part for part in cmdline_raw.split("\0") if part]
    haystack = " ".join(parts).lower()
    return (
        "modal" in haystack
        and "serve" in haystack
        and "modal_docling_api.py" in haystack
    )


def _find_running_modal_pid() -> int | None:
    """Best-effort scan of the process table for a live modal serve."""
    try:
        output = subprocess.check_output(
            ["pgrep", "-f", "modal serve modal_docling_api.py"],
            text=True,
        )
        for line in output.splitlines():
            try:
                pid = int(line.strip())
                if pid > 0 and _pid_is_modal_serve(pid):
                    _write_modal_pid_flag(pid)
                    return pid
            except ValueError:
                continue
    except (subprocess.CalledProcessError, FileNotFoundError):
        # pgrep not available or no match found
        pass
    return None


def _read_existing_modal_pid() -> int | None:
    """Return the PID from the flag file if it points to a live modal serve."""
    try:
        raw = _modal_pid_file.read_text().strip()
        pid = int(raw)
    except (OSError, ValueError):
        _clear_modal_pid_flag()
        pid = None

    if pid and _pid_is_modal_serve(pid):
        return pid

    # Fallback: scan process table in case the PID file is stale or missing.
    found = _find_running_modal_pid()
    if found:
        return found

    _clear_modal_pid_flag()
    return None


def _record_modal_probe(result: Dict[str, Any]) -> None:
    """Persist the latest Modal endpoint probe for health reporting."""
    snapshot = dict(result)
    snapshot["checked_at"] = time.time()
    with _modal_lock:
        global _modal_probe_snapshot, _modal_probe_failures
        if snapshot.get("endpoint_up"):
            _modal_probe_failures = 0
        else:
            _modal_probe_failures += 1
            if _modal_probe_failures < 2:
                # Do not mark as down until two consecutive failures.
                snapshot["endpoint_up"] = None
        _modal_probe_snapshot = snapshot

    if snapshot.get("endpoint_up") is False:
        _schedule_modal_recovery()


def _check_modal_endpoint(status_endpoint: str, timeout: float = 1.0) -> Dict[str, Any]:
    """Probe the Modal status endpoint with a short timeout.

    Returns:
        Dict[str, Any]: Snapshot with `endpoint_up`, `status_code`, and `error`.
    """
    try:
        response = requests.get(status_endpoint, timeout=timeout)
        ready = response.status_code == 200
        return {
            "endpoint_up": ready,
            "status_code": response.status_code,
            "error": None if ready else (response.text[:200] or response.reason),
        }
    except requests.exceptions.RequestException as exc:
        return {"endpoint_up": False, "status_code": None, "error": str(exc)}


def _probe_modal_endpoint(status_endpoint: str, timeout: float = 1.0) -> Dict[str, Any]:
    """Deduplicate concurrent probes; only one thread hits the endpoint at a time."""
    global _modal_probe_inflight, _modal_probe_event, _modal_probe_result
    leader = False
    event: threading.Event | None = None
    with _modal_lock:
        if _modal_probe_inflight and _modal_probe_event is not None:
            event = _modal_probe_event
        else:
            leader = True
            _modal_probe_inflight = True
            _modal_probe_event = threading.Event()
            event = _modal_probe_event

    if leader:
        result = _check_modal_endpoint(status_endpoint, timeout=timeout)
        with _modal_lock:
            _modal_probe_result = result
            _modal_probe_inflight = False
            if _modal_probe_event:
                _modal_probe_event.set()
        _record_modal_probe(result)
        return result

    # Follower waits for leader's probe, then returns cached result.
    wait_timeout = timeout + 1.0
    event.wait(wait_timeout)
    with _modal_lock:
        cached = _modal_probe_result
    return cached or {
        "endpoint_up": False,
        "status_code": None,
        "error": "probe unavailable",
    }


def modal_health(
    settings: Settings, timeout: float = 1.0, probe: bool = False
) -> Dict[str, Any]:
    """Report modal status, optionally probing the endpoint.

    When `probe` is False, this returns cached probe info (if any) plus the
    current PID/running flag to avoid triggering Modal just from `/health`.
    """
    pid_from_flag = _read_existing_modal_pid()
    proc_pid: int | None = None

    with _modal_lock:
        if _modal_process is not None and _modal_process.poll() is None:
            proc_pid = _modal_process.pid

    running = proc_pid is not None or pid_from_flag is not None

    snapshot: Dict[str, Any] | None = None
    with _modal_lock:
        if _modal_probe_snapshot:
            snapshot = dict(_modal_probe_snapshot)

    if probe:
        probe_result = _probe_modal_endpoint(
            settings.DOCLING_MODAL_STATUS_ENDPOINT, timeout
        )
        _record_modal_probe(probe_result)
        snapshot = dict(probe_result)

    endpoint_up = snapshot.get("endpoint_up") if snapshot else None

    status = "unknown"
    if endpoint_up is True:
        status = "ready"
    elif endpoint_up is False:
        status = "degraded" if running else "stopped"
    elif running:
        status = "assumed_running"

    return {
        "status": status,
        "running": running,
        "pid": proc_pid or pid_from_flag,
        "endpoint_up": endpoint_up,
        "status_code": snapshot.get("status_code") if snapshot else None,
        "error": snapshot.get("error") if snapshot else None,
        "checked_at": snapshot.get("checked_at") if snapshot else None,
    }


@contextlib.contextmanager
def _serialized_modal_launch() -> Iterator[None]:
    """Cross-process lock to ensure only one modal serve is spawned."""
    _ensure_state_dir()
    with _modal_launch_lock_file.open("a+") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def ensure_modal_ready(settings: Settings) -> None:
    """Ensure the Modal CLI is authenticated and `modal serve` is running/ready."""
    _ensure_recovery_thread(settings)
    _ensure_modal_profile(settings)
    _ensure_modal_running(settings)


def _ensure_modal_profile(settings: Settings) -> None:
    """Verify an active docling profile; configure it once if missing."""
    global _modal_profile_ready
    if _modal_profile_ready:
        return

    if not shutil.which("modal"):
        raise HTTPException(
            status_code=500,
            detail="Modal CLI not found in PATH; install it to use docling-modal.",
        )

    with _modal_lock:
        if _modal_profile_ready:
            return

        def has_active_docling_profile(output: str) -> bool:
            for line in output.splitlines():
                if "docling" in line and ("\u2022" in line or "*" in line):
                    return True
            return False

        output = ""
        try:
            res = subprocess.run(
                ["modal", "profile", "list"],
                check=True,
                capture_output=True,
                text=True,
            )
            output = res.stdout
        except subprocess.CalledProcessError as exc:
            output = (exc.stdout or "") + (exc.stderr or "")

        if has_active_docling_profile(output):
            _modal_profile_ready = True
            return

        token_id = settings.DOCLING_MODAL_TOKEN_ID
        token_secret = settings.DOCLING_MODAL_TOKEN_SECRET
        if not token_id or not token_secret:
            raise HTTPException(
                status_code=500,
                detail=(
                    "Modal docling profile is not active and no "
                    "DOCLING_MODAL_TOKEN_ID/DOCLING_MODAL_TOKEN_SECRET provided."
                ),
            )

        try:
            subprocess.run(
                [
                    "modal",
                    "token",
                    "set",
                    "--token-id",
                    token_id,
                    "--token-secret",
                    token_secret,
                    "--profile=docling",
                ],
                check=True,
                capture_output=True,
                text=True,
            )
            subprocess.run(
                ["modal", "profile", "activate", "docling"],
                check=True,
                capture_output=True,
                text=True,
            )
        except subprocess.CalledProcessError as exc:
            msg = (exc.stdout or "") + (exc.stderr or "")
            raise HTTPException(
                status_code=500,
                detail=f"Failed to configure Modal profile: {msg}",
            ) from exc

        _modal_profile_ready = True


def _ensure_modal_running(settings: Settings) -> None:
    """Start `modal serve` if needed, wait for readiness, and schedule idle shutdown."""
    _ensure_reaper_thread(settings)

    started = False

    with _modal_lock:
        global _modal_process, _last_used, _modal_ready
        _last_used = time.monotonic()
        if _modal_process is not None and _modal_process.poll() is not None:
            dead_pid = _modal_process.pid
            _modal_process = None
            _clear_modal_pid_flag(dead_pid)
            _modal_ready = False

    with _serialized_modal_launch():
        existing_pid = _read_existing_modal_pid()

        with _modal_lock:
            proc_alive = _modal_process is not None and _modal_process.poll() is None

        if not proc_alive and existing_pid is None:
            with _modal_lock:
                _modal_process = _spawn_modal_process()
                _last_used = time.monotonic()
                started = True
                existing_pid = _modal_process.pid
            _write_modal_pid_flag(existing_pid)
        elif proc_alive:
            _write_modal_pid_flag(_modal_process.pid)
        else:
            with _modal_lock:
                _last_used = time.monotonic()

    # Run readiness check only when we just started or haven't confirmed readiness yet.
    with _modal_lock:
        needs_readiness = not _modal_ready
    if needs_readiness:
        _wait_for_modal_readiness(settings)
        with _modal_lock:
            _modal_ready = True

    if started:
        with _modal_lock:
            _last_used = time.monotonic()


def _spawn_modal_process() -> subprocess.Popen:
    """Launch `modal serve modal_docling_api.py`."""
    script_path = Path(__file__).resolve().parents[1] / "modal_docling_api.py"
    log_path = _state_dir / "modal_serve.log"
    _ensure_state_dir()
    log_file = log_path.open("a")
    try:
        logger.info("Starting modal serve for %s (logging to %s)", script_path, log_path)
        return subprocess.Popen(
            ["modal", "serve", str(script_path)],
            stdout=log_file,
            stderr=subprocess.STDOUT,
        )
    except OSError as exc:
        logger.exception("Failed to start modal serve")
        raise HTTPException(
            status_code=500, detail=f"Failed to start modal serve: {exc}"
        ) from exc


def _wait_for_modal_readiness(settings: Settings) -> None:
    """Poll the Modal endpoint until it reports healthy or times out."""
    timeout = settings.DOCLING_MODAL_WAIT_TIMEOUT_SECONDS
    interval = settings.DOCLING_MODAL_WAIT_POLL_INTERVAL_SECONDS
    status_endpoint = settings.DOCLING_MODAL_STATUS_ENDPOINT
    deadline = time.monotonic() + timeout
    last_probe: Dict[str, Any] | None = None

    while True:
        last_probe = _probe_modal_endpoint(status_endpoint, timeout=3)
        if last_probe.get("endpoint_up"):
            return

        if time.monotonic() >= deadline:
            break
        time.sleep(interval)

    if last_probe is None:
        last_probe = {"endpoint_up": False, "status_code": None, "error": "timeout"}
    _record_modal_probe(last_probe)

    raise HTTPException(
        status_code=503,
        detail="Modal endpoint is not ready (still stopped or unreachable); retry shortly.",
    )


def _schedule_modal_recovery(initial_delay: float = 1.0) -> None:
    """Request a background restart attempt after a failed probe."""
    delay = max(1.0, initial_delay)
    with _modal_lock:
        global _recovery_needed, _next_recovery_attempt, _recovery_backoff
        if _recovery_settings is None:
            return
        _recovery_needed = True
        now = time.monotonic()
        if _next_recovery_attempt <= 0:
            _next_recovery_attempt = now + delay
        else:
            _next_recovery_attempt = min(_next_recovery_attempt, now + delay)
        if _recovery_backoff <= 0:
            _recovery_backoff = delay


def _ensure_reaper_thread(settings: Settings) -> None:
    """Start a background thread to SIGTERM modal serve after idle timeout."""
    global _reaper_started
    if _reaper_started:
        return

    with _modal_lock:
        if _reaper_started:
            return
        thread = threading.Thread(
            target=_reaper_loop,
            args=(settings,),
            name="modal-serve-reaper",
            daemon=True,
        )
        thread.start()
        _reaper_started = True


def _reaper_loop(settings: Settings) -> None:
    idle_timeout = settings.DOCLING_MODAL_IDLE_SHUTDOWN_SECONDS
    check_interval = min(60, idle_timeout) if idle_timeout > 0 else 60

    while True:
        time.sleep(max(5, check_interval))

        if idle_timeout <= 0:
            continue

        now = time.monotonic()
        proc_to_stop: subprocess.Popen | None = None

        with _modal_lock:
            global _modal_process, _last_used, _modal_ready
            if _modal_process is None:
                continue

            if _modal_process.poll() is not None:
                _clear_modal_pid_flag(_modal_process.pid)
                _modal_process = None
                _modal_ready = False
                continue

            idle_for = now - _last_used
            if idle_for >= idle_timeout:
                proc_to_stop = _modal_process
                _modal_process = None
                _modal_ready = False

        if proc_to_stop:
            pid = proc_to_stop.pid
            proc_to_stop.terminate()
            try:
                proc_to_stop.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc_to_stop.kill()
            _clear_modal_pid_flag(pid)


def _ensure_recovery_thread(settings: Settings) -> None:
    """Start a background thread to restart modal serve after failures."""
    global _recovery_started, _recovery_settings
    if _recovery_started:
        return

    with _modal_lock:
        if _recovery_started:
            return
        _recovery_settings = settings
        thread = threading.Thread(
            target=_recovery_loop,
            args=(settings,),
            name="modal-serve-recover",
            daemon=True,
        )
        thread.start()
        _recovery_started = True


def _recovery_loop(settings: Settings) -> None:
    """Attempt to relaunch modal serve if probes marked it down."""
    while True:
        time.sleep(5)

        with _modal_lock:
            global _recovery_needed, _recovery_backoff, _next_recovery_attempt
            if not _recovery_needed:
                continue
            now = time.monotonic()
            if now < _next_recovery_attempt:
                continue
            backoff = min(_recovery_backoff * 2, 300.0)
            _next_recovery_attempt = now + backoff
            _recovery_backoff = backoff

        try:
            ensure_modal_ready(settings)
        except Exception as exc:
            logger.warning("Modal recovery attempt failed: %s", exc)
            continue

        with _modal_lock:
            _recovery_needed = False
            _recovery_backoff = 30.0
            _next_recovery_attempt = 0.0
