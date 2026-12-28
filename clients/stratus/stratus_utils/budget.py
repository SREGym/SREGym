"""Read the runner's time limit once, then use a local monotonic clock."""

import os
import time

import requests


def get_agent_deadline() -> float | None:
    start = time.monotonic()
    host = os.getenv("API_HOSTNAME", "localhost")
    port = os.getenv("API_PORT", "8000")
    response = requests.get(f"http://{host}:{port}/status", timeout=5)
    response.raise_for_status()
    status = response.json()
    remaining = status.get("agent_remaining_seconds") if isinstance(status, dict) else None
    if isinstance(remaining, (int, float)) and not isinstance(remaining, bool):
        return start + max(0.0, remaining)
    return None
