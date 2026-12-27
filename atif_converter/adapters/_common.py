"""Shared helpers for ATIF trace adapters.

These functions are tool-agnostic and every adapter shares the same behavior for the mechanical parts:
JSON-safe stringification, NDJSON loading with skip-on-error, and token sums
that keep zero and leave absent counts unknown.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)


def _sum_tokens(*values: int | None) -> int | None:
    """Sum reported token counts; preserve zero and leave absent counts unknown."""
    known = [v for v in values if isinstance(v, int) and not isinstance(v, bool) and v >= 0]
    return sum(known) if known else None


def _stringify(value: Any) -> str:
    """Return a string representation of any value.

    Strings pass through unchanged; other values are JSON-serialized (preserving
    unicode) with a ``str()`` fallback when JSON can't represent the value.
    """
    if isinstance(value, str):
        return value
    try:
        return json.dumps(value, ensure_ascii=False)
    except TypeError:
        return str(value)


def _load_jsonl(path: Path) -> list[dict[str, Any]]:
    """Read an NDJSON file into a list of parsed dicts.

    Blank lines are skipped. Malformed JSON lines and OS read errors are logged
    at debug level and skipped — adapters must never raise on bad input.
    """
    records: list[dict[str, Any]] = []
    try:
        with open(path, encoding="utf-8") as handle:
            for line in handle:
                stripped = line.strip()
                if not stripped:
                    continue
                try:
                    records.append(json.loads(stripped))
                except json.JSONDecodeError as exc:
                    logger.debug("Skipping malformed JSONL line in %s: %s", path, exc)
    except OSError as exc:
        logger.debug("Skipping unreadable file %s: %s", path, exc)
    return records
