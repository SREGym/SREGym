#!/usr/bin/env bash
# HolmesGPT gets its own venv: its litellm/pydantic pins differ from the agent image's.
set -euo pipefail
PREFIX="${NPM_CONFIG_PREFIX:-/opt/agent-tools}"
VERSION="${AGENT_VERSION:-0.50.0}"
[ "$VERSION" = latest ] && SPEC=holmesgpt || SPEC="holmesgpt==$VERSION"
mkdir -p "$PREFIX"
python3 -m venv "$PREFIX/holmes-venv"
"$PREFIX/holmes-venv/bin/pip" install --no-cache-dir --upgrade pip
"$PREFIX/holmes-venv/bin/pip" install --no-cache-dir "$SPEC"
"$PREFIX/holmes-venv/bin/python" -c "import holmes.config"
echo "HolmesGPT installed: $SPEC"
