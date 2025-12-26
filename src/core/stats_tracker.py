"""Lightweight, process-safe tracking of conversion statistics."""

import json
import os
import re
import socket
import time
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Tuple

try:
    import fcntl  # type: ignore[attr-defined]
except ImportError:  # pragma: no cover - non-POSIX fallback
    fcntl = None  # type: ignore[assignment]


def _stats_dir() -> Path:
    """Return the base directory for persisted stats."""
    base = os.getenv("APIDOC2MD_STATS_DIR")
    if base:
        return Path(base)
    return Path.home() / "stats_apidoc2md"


def _paths() -> tuple[Path, Path, Path]:
    base = _stats_dir()
    return base, base / "stats.json", base / ".lock"


def _node_paths(node: str) -> Tuple[Path, Path]:
    """Return data + lock paths for a specific node file."""
    base = _stats_dir()
    safe_node = re.sub(r"[^A-Za-z0-9_.-]", "_", node) or "unknown"
    return base / f"{safe_node}.json", base / f".{safe_node}.lock"


def _default_stats() -> Dict[str, Any]:
    return {"nodes": {}, "updated_at": time.time()}


def _ensure_node(stats: Dict[str, Any], node: str) -> Dict[str, Any]:
    nodes = stats.setdefault("nodes", {})
    return nodes.setdefault(
        node,
        {
            "successes": 0,
            "total_pages": 0,
            "total_seconds": 0.0,
            "failures": 0,
            "models": {},
        },
    )


def _ensure_model(node_stats: Dict[str, Any], model: str) -> Dict[str, Any]:
    models = node_stats.setdefault("models", {})
    return models.setdefault(
        model,
        {
            "successes": 0,
            "total_pages": 0,
            "total_seconds": 0.0,
            "failures": 0,
        },
    )


@contextmanager
def _locked_stats(node_override: str | None = None):
    """Yield stats with an exclusive lock to avoid concurrent writers."""
    stats_dir, _, _ = _paths()
    stats_dir.mkdir(parents=True, exist_ok=True)
    # Default to API host if not provided
    node = node_override or get_node_name()
    stats_file, lock_file_path = _node_paths(node)

    if fcntl is None:
        lock_file = None
    else:
        lock_file = lock_file_path.open("w")
        fcntl.flock(lock_file, fcntl.LOCK_EX)

    try:
        try:
            data = json.loads(stats_file.read_text())
        except FileNotFoundError:
            data = _default_stats()
        except Exception:
            data = _default_stats()

        # Ensure node attribution is kept for aggregation
        data.setdefault("node", node)

        yield data

        data["updated_at"] = time.time()
        tmp_path = stats_file.with_suffix(".tmp")
        tmp_path.write_text(json.dumps(data))
        tmp_path.replace(stats_file)
    finally:
        if lock_file is not None:
            fcntl.flock(lock_file, fcntl.LOCK_UN)
            lock_file.close()


def get_node_name() -> str:
    """Identify the current node for attribution in stats."""
    return os.getenv("NODE_NAME") or socket.gethostname()


def record_success(node: str, model: str, pages: int | None, seconds: float) -> None:
    """Record a successful conversion."""
    pages_int = int(pages or 0)
    duration = float(seconds or 0.0)
    with _locked_stats(node) as stats:
        node_stats = _ensure_node(stats, node)
        node_stats["successes"] = int(node_stats.get("successes", 0)) + 1
        node_stats["total_pages"] += pages_int
        node_stats["total_seconds"] += duration

        model_stats = _ensure_model(node_stats, model)
        model_stats["successes"] = int(model_stats.get("successes", 0)) + 1
        model_stats["total_pages"] += pages_int
        model_stats["total_seconds"] += duration


def record_failure(node: str, model: str) -> None:
    """Record a failed conversion."""
    with _locked_stats(node) as stats:
        node_stats = _ensure_node(stats, node)
        node_stats["failures"] += 1

        model_stats = _ensure_model(node_stats, model)
        model_stats["failures"] += 1


def read_stats() -> Dict[str, Any]:
    """Aggregate stats across all node files in a simplified shape."""
    stats_dir, _, _ = _paths()
    aggregated = {"nodes": {}}
    if not stats_dir.exists():
        return aggregated

    node_entries: Dict[str, Dict[str, Any]] = {}
    for path in stats_dir.glob("*.json"):
        try:
            data = json.loads(path.read_text())
        except Exception:
            continue
        node_name = data.get("node") or path.stem
        node_stats = data.get("nodes", {}).get(node_name) or data
        if not isinstance(node_stats, dict):
            continue

        successes = int(node_stats.get("successes", 0) or 0)
        failures = int(node_stats.get("failures", 0) or 0)
        total_pages = int(node_stats.get("total_pages", 0) or 0)
        total_seconds = float(node_stats.get("total_seconds", 0.0) or 0.0)
        pages_per_second = (
            (total_pages / total_seconds) if total_seconds > 0 else 0.0
        )
        raw_updated = node_stats.get("updated_at") or data.get("updated_at")
        if isinstance(raw_updated, (int, float)):
            updated_at = datetime.fromtimestamp(raw_updated).isoformat()
        else:
            updated_at = raw_updated

        entry = {
            "successes": successes,
            "failures": failures,
            "total_pages": total_pages,
            "total_seconds": round(total_seconds, 2),
            "pages_per_second": round(pages_per_second, 2),
            "updated_at": updated_at,
        }
        node_entries[node_name] = entry

    for node in sorted(node_entries.keys()):
        aggregated["nodes"][node] = node_entries[node]

    return aggregated
