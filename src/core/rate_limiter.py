"""Async rate-limiting helpers shared by converters and API routes."""

import asyncio
import logging
import threading
import time
from typing import Dict, Set

from src.config import get_settings

logger = logging.getLogger(__name__)


class RateLimiter:
    """Coordinate concurrency and pace of outbound converter requests.

    The limiter combines an asyncio semaphore (for concurrency) with a
    minimum interval between dispatches to throttle upstream services.

    Attributes:
        semaphore (threading.Semaphore): Limits concurrent usage across threads.
        min_interval (float): Minimum time between requests in seconds.
        last_request_time (float): Timestamp of the previous release.
        lock (threading.Lock): Guards access to `last_request_time`.
        max_concurrent (int): Upper bound of concurrent usage allowed.
    """

    def __init__(self, max_concurrent: int, min_interval: float = 1.0):
        """Configure both concurrency and time-based throttling.

        Args:
            max_concurrent (int): Maximum number of concurrent requests allowed.
            min_interval (float): Minimum seconds between requests (0 disables pacing).
        """
        self.max_concurrent = max_concurrent
        self.semaphore = threading.Semaphore(max_concurrent)
        self.min_interval = min_interval
        self.last_request_time = 0.0
        self.lock = threading.Lock()
        self._inflight: Dict[int, float] = {}
        self._inflight_lock = threading.Lock()

    async def acquire(self) -> None:
        """Block until both concurrency and pacing requirements are satisfied.

        Returns:
            None: Always returns None after a slot is secured.
        """
        # Use a thread-aware semaphore so Celery thread pool workers don't fight over event loops.
        await asyncio.to_thread(self.semaphore.acquire)

        # Ensure minimum interval between requests (thread-safe)
        with self.lock:
            current_time = time.time()
            time_since_last = current_time - self.last_request_time
            delay = self.min_interval - time_since_last

        if self.min_interval > 0 and delay > 0:
            await asyncio.sleep(delay)

        with self.lock:
            self.last_request_time = time.time()
        with self._inflight_lock:
            # Track the owner so we can reclaim on hard thread death.
            self._inflight[threading.get_ident()] = self.last_request_time

    def release(self) -> None:
        """Release a previously acquired semaphore slot."""
        ident = threading.get_ident()
        should_release = False
        with self._inflight_lock:
            if ident in self._inflight:
                self._inflight.pop(ident, None)
                should_release = True
        if should_release:
            self.semaphore.release()
        else:
            # Defensive: avoid leaking capacity if bookkeeping fell behind.
            current_free = getattr(self.semaphore, "_value", 0)
            if current_free < self.max_concurrent:
                logger.debug(
                    "RateLimiter release without tracked acquisition (thread=%s); "
                    "free=%s max=%s",
                    ident,
                    current_free,
                    self.max_concurrent,
                )
                self.semaphore.release()

    def available_slots(self) -> int:
        """Return the current number of free slots (best-effort, non-blocking)."""
        return max(0, int(getattr(self.semaphore, "_value", 0)))

    def reap_dead_threads(self, live_thread_ids: Set[int] | None = None) -> int:
        """Release permits held by threads that have exited unexpectedly."""
        if live_thread_ids is None:
            live_thread_ids = {
                t.ident for t in threading.enumerate() if t.ident is not None
            }

        released = 0
        with self._inflight_lock:
            dead_ids = [tid for tid in self._inflight if tid not in live_thread_ids]
            for tid in dead_ids:
                self._inflight.pop(tid, None)
                # Avoid over-releasing; only release if below ceiling.
                if getattr(self.semaphore, "_value", 0) < self.max_concurrent:
                    self.semaphore.release()
                    released += 1

        if released:
            logger.warning(
                "Recovered %s leaked rate-limit permit(s) from dead thread(s): %s",
                released,
                dead_ids,
            )
        return released


# Global rate limiters dictionary
_rate_limiters: Dict[str, RateLimiter] = {}
_watchdog_started = False


def get_rate_limiter(model_name: str) -> RateLimiter:
    """Return a per-model rate limiter, creating one if necessary.

    Args:
        model_name (str): Name of the converter model (e.g., "docling-modal").

    Returns:
        RateLimiter: Instance enforcing the configured limits.

    Raises:
        ValueError: If the supplied model name is not configured.
    """
    if model_name not in _rate_limiters:
        settings = get_settings()
        if model_name not in settings.RATE_LIMITS:
            raise ValueError(f"Unknown model: {model_name}")

        config = settings.RATE_LIMITS[model_name]
        _rate_limiters[model_name] = RateLimiter(
            max_concurrent=config.max_concurrent,
            min_interval=config.min_interval,
        )

    return _rate_limiters[model_name]


def _watchdog_loop(interval_seconds: float) -> None:
    """Periodically reclaim leaked semaphore permits from dead threads."""
    while True:
        time.sleep(interval_seconds)
        live_ids = {t.ident for t in threading.enumerate() if t.ident is not None}
        total_released = 0
        for limiter in list(_rate_limiters.values()):
            total_released += limiter.reap_dead_threads(live_ids)
        if total_released:
            logger.warning(
                "Rate limiter watchdog reclaimed %s permit(s); live threads=%s",
                total_released,
                len(live_ids),
            )


def start_leak_watchdog(interval_seconds: float = 60.0) -> None:
    """Start a daemon thread that reclaims leaked permits from dead worker threads."""
    global _watchdog_started
    if _watchdog_started:
        return
    _watchdog_started = True
    thread = threading.Thread(
        target=_watchdog_loop,
        args=(interval_seconds,),
        name="rate-limiter-watchdog",
        daemon=True,
    )
    thread.start()
