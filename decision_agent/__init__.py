"""Based Clef (`based-clef` / `decision_agent`) — System 1 Computer-Use Engine."""
from __future__ import annotations

from .agent import Agent, load_secrets, redact_secret, save_secrets
from .browser import BrowserDriver, ProfileLockedError, find_browser_executable
from .core import (
    APP_NAME,
    BackendUnreachableError,
    ClefClient,
    Config,
    HeuristicClefClient,
    HeuristicLLMClient,
    LLMClient,
    OpenAIDecisionClient,
    Stats,
    Telemetry,
    is_sensitive_label,
)
from .intent import Playbook, Stage, compile_intent_fast, extract_url_from_intent
from .readiness import NavigationError, ReadyReport, settle_after_action, wait_for_ui_ready
from .runtime import Runtime, build, stats_line
from .web import StudioServer

__version__ = "0.2.0"

__all__ = [
    "__version__",
    "APP_NAME",
    "Agent",
    "BackendUnreachableError",
    "BrowserDriver",
    "ClefClient",
    "Config",
    "HeuristicClefClient",
    "HeuristicLLMClient",
    "LLMClient",
    "NavigationError",
    "OpenAIDecisionClient",
    "Playbook",
    "ProfileLockedError",
    "ReadyReport",
    "Runtime",
    "Stage",
    "Stats",
    "StudioServer",
    "Telemetry",
    "build",
    "compile_intent_fast",
    "extract_url_from_intent",
    "find_browser_executable",
    "is_sensitive_label",
    "load_secrets",
    "redact_secret",
    "save_secrets",
    "settle_after_action",
    "stats_line",
    "wait_for_ui_ready",
]
