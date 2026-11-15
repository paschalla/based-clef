"""Pytest session isolation: prevent tests from polluting ~/.local/state/based-clef."""
from __future__ import annotations

from pathlib import Path
import pytest


@pytest.fixture(autouse=True)
def _isolate_based_clef_state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    state_dir = tmp_path / "based-clef-state"
    state_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("BASED_CLEF_LOG_DIR", str(state_dir))
    import decision_agent.core as core_mod
    import decision_agent.agent as agent_mod
    monkeypatch.setattr(core_mod, "LOG_DIR", state_dir, raising=False)
    monkeypatch.setattr(agent_mod, "LOG_DIR", state_dir, raising=False)
