"""Baselines an injector reads once and an oracle grades a repair against."""

import json


def captured_digest(app, file_id, what):
    """The file's bytes, as the oracle will compare a surviving copy's attachment against them.

    ``file_digest`` answers ``{"error": "HTTP ..."}`` on a non-200 rather than raising, so a read
    that failed reaches the oracle as ``sha256: None``. A file the oracle can download always has
    a real digest, so that check then fails for every agent on the run, whatever it did. Fail
    injection instead, and the attempt is recorded as a technical failure rather than as the
    agent's.
    """
    digest = app.client("file_digest", file_id=file_id)
    if not digest.get("sha256"):
        raise RuntimeError(f"could not read the {what}'s digest at injection: {json.dumps(digest)[:300]}")
    return digest
