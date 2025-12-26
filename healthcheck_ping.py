#!/usr/bin/env python3
"""
Simple healthcheck ping script for cron-based monitoring.

This script pings the healthcheck URL configured in environment variables
to provide periodic health monitoring for the application.
"""

import os
import socket
import sys
from datetime import datetime
from pathlib import Path

import requests
from dotenv import load_dotenv

# Map hostnames to the corresponding healthcheck env var (customize as needed).
NODE_HEALTHCHECK_VARS = {
    "worker1": "NODE1",
    "worker2": "NODE2",
    "worker3": "NODE3",
    "api-node": "DOC2MD",
    "doc2md": "DOC2MD",
    "api": "DOC2MD",
    "celery_worker_modal": "MODAL",
    "celery_worker_mistral": "MISTRAL",
}


def resolve_healthcheck_url():
    """Load the correct healthcheck URL based on hostname and .env mappings."""
    dotenv_path = Path(__file__).resolve().with_name(".env")
    load_dotenv(dotenv_path)

    override = os.getenv("NODE_NAME")
    hostname = override or socket.gethostname()
    hostname_candidates = {
        hostname.lower(),
        hostname.split(".")[0].lower(),
    }

    doc2md_url = os.getenv("DOC2MD")

    for candidate in hostname_candidates:
        for prefix, env_var in NODE_HEALTHCHECK_VARS.items():
            if candidate.startswith(prefix):
                url = os.getenv(env_var)
                if url:
                    return url, env_var, hostname
                if doc2md_url:
                    return doc2md_url, "DOC2MD", hostname

    # Fallback to generic DOC2MD (API host) or explicit HEALTHCHECK_URL if set.
    fallback_url = doc2md_url or os.getenv("HEALTHCHECK_URL")
    if fallback_url:
        source = "DOC2MD" if os.getenv("DOC2MD") else "HEALTHCHECK_URL"
        return fallback_url, source, hostname

    return None, None, hostname


def ping_healthcheck():
    """
    Send a simple ping to the healthcheck URL.

    Returns:
        bool: True if successful, False otherwise
    """
    healthcheck_url, source_env, hostname = resolve_healthcheck_url()

    if not healthcheck_url:
        if source_env:
            print(
                f"[{datetime.now().isoformat()}] ERROR: {source_env} is not set for host {hostname}",
                file=sys.stderr,
            )
        else:
            known_nodes = ", ".join(sorted(NODE_HEALTHCHECK_VARS.keys()))
            print(
                f"[{datetime.now().isoformat()}] ERROR: Could not determine healthcheck URL for host {hostname} (expected one of: {known_nodes})",
                file=sys.stderr,
            )
        return False

    try:
        response = requests.get(healthcheck_url, timeout=10)
        if response.status_code == 200:
            print(
                f"[{datetime.now().isoformat()}] SUCCESS: Health check ping sent from {hostname} using {source_env}"
            )
            return True
        else:
            print(
                f"[{datetime.now().isoformat()}] WARNING: Health check returned status {response.status_code}",
                file=sys.stderr,
            )
            return False
    except requests.exceptions.RequestException as e:
        print(
            f"[{datetime.now().isoformat()}] ERROR: Health check ping failed: {e}",
            file=sys.stderr,
        )
        return False
    except Exception as e:
        print(
            f"[{datetime.now().isoformat()}] ERROR: Unexpected error during health check: {e}",
            file=sys.stderr,
        )
        return False


if __name__ == "__main__":
    success = ping_healthcheck()
    sys.exit(0 if success else 1)
