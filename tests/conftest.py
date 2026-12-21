"""Global test fixtures: block any live Vertex AI model calls by default."""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from reader import ailog
from reader.config import Workspace

REPO_ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture(autouse=True)
def _block_live_vertex_calls(monkeypatch: pytest.MonkeyPatch) -> None:
    """Block all live Vertex AI calls so running tests can never reach the network or cost money."""

    def _forbidden(*_args, **_kwargs):
        raise RuntimeError("Live Vertex AI model calls are forbidden in tests; pass a fake caller.")

    monkeypatch.setattr("reader.llm.call_vertex_json", _forbidden)
    monkeypatch.setattr("reader.llm.call_vertex_text", _forbidden)
    ailog.set_log_dir(None)


@pytest.fixture()
def workspace(tmp_path: Path) -> Workspace:
    """Isolated workspace with real prompts/ and config.yaml copied in."""
    shutil.copytree(REPO_ROOT / "prompts", tmp_path / "prompts")
    shutil.copy2(REPO_ROOT / "config.yaml", tmp_path / "config.yaml")
    ws = Workspace(tmp_path)
    ws.ensure_dirs()
    return ws
