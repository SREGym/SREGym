"""Host-side Codex profile selection for setup, agent containers and the judge."""

import json
import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class CodexAuth:
    """File and routing metadata only. Never retain the login itself."""

    path: Path | None = None
    uses_subscription: bool = False
    has_credentials: bool = False


def codex_auth_path(env: Mapping[str, str]) -> Path | None:
    """Only an unset CODEX_HOME selects the default login; blank selects no file."""
    if "CODEX_HOME" in env:
        if not env["CODEX_HOME"].strip():
            return None
        profile = Path(env["CODEX_HOME"])
    else:
        # Setup can check an environment other than the current process's.
        if "HOME" in env and not env["HOME"].strip():
            return None
        profile = (Path(env["HOME"]) if "HOME" in env else Path.home()) / ".codex"
    path = profile / "auth.json"
    try:
        if path.is_symlink() or not path.is_file() or not os.access(path, os.R_OK):
            return None
    except OSError:
        return None
    return path


def read_codex_auth(env: Mapping[str, str]) -> CodexAuth:
    path = codex_auth_path(env)
    if path is None:
        return CodexAuth()
    try:
        auth = json.loads(path.read_text())
    except (OSError, ValueError):
        return CodexAuth(path)
    if not isinstance(auth, dict):
        return CodexAuth(path)

    # Codex honors an explicit mode first. Legacy files prefer API keys over tokens.
    mode = auth.get("auth_mode")
    key = auth.get("OPENAI_API_KEY")
    tokens = auth.get("tokens")
    if mode in ("chatgpt", "chatgptAuthTokens") or (mode is None and key is None and isinstance(tokens, dict)):
        token = tokens.get("access_token") if isinstance(tokens, dict) else None
        return CodexAuth(path, uses_subscription=True, has_credentials=isinstance(token, str) and bool(token.strip()))
    return CodexAuth(path, has_credentials=mode in (None, "apikey") and isinstance(key, str) and bool(key.strip()))
