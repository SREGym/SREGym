"""Standalone native-agent session to ATIF conversion."""

from .converter import SUPPORTED_AGENTS, AgentName, convert, detect_agent
from .errors import (
    AtifConverterError,
    ConversionFailedError,
    UnsupportedAgentError,
    UnsupportedFormatError,
)

__all__ = [
    "AgentName",
    "AtifConverterError",
    "ConversionFailedError",
    "SUPPORTED_AGENTS",
    "UnsupportedAgentError",
    "UnsupportedFormatError",
    "convert",
    "detect_agent",
]
