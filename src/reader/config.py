"""Workspace layout, config.yaml loading, and lightweight .env support."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

DEFAULT_CONFIG: dict[str, Any] = {
    "vertex_ai": {
        "project": "",
        "location": "global",
        "model": "gemini-helium",
        "fallback_model": "gemini-4-hydrogen",
        "outline_temperature": 0.3,
        "chapter_temperature": 0.65,
        "closing_temperature": 0.55,
        "timeout_seconds": 180,
        "outline_thinking_budget": None,
        "chapter_thinking_budget": 1024,
        "closing_thinking_budget": 1024,
        "daily_cost_cap_usd": 2.00,
        "prices": {
            "gemini-helium": {
                "input": 2.136075,
                "output": 10.680375,
                "cached": 0.10680375,
            },
            "gemini-4-hydrogen": {
                "input": 2.136075,
                "output": 10.680375,
                "cached": 0.10680375,
            },
        },
    },
    "sources": {
        "max_fetch_bytes": 5_000_000,
        "fetch_timeout_seconds": 25,
        "max_source_chars_per_outline": 140_000,
        "max_source_chars_per_chapter": 120_000,
        "user_agent": "ReadingFramework/0.1 (personal study tool)",
    },
    "server": {
        "port": 8091,
        "max_upload_bytes": 10_485_760,
    },
}


def _deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    out = dict(base)
    for k, v in override.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = v
    return out


def load_dotenv_file(env_path: Path, *, override: bool = False) -> None:
    """Minimal .env loader (no external dependency)."""
    if not env_path.is_file():
        return
    for raw in env_path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export "):].strip()
        if "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
            val = val[1:-1]
        if key and (override or key not in os.environ):
            os.environ[key] = val


@dataclass(frozen=True)
class Workspace:
    root: Path

    @property
    def data_dir(self) -> Path:
        return self.root / "data"

    @property
    def books_dir(self) -> Path:
        return self.data_dir / "books"

    @property
    def prompts_dir(self) -> Path:
        return self.root / "prompts"

    @property
    def config_path(self) -> Path:
        return self.root / "config.yaml"

    @property
    def env_path(self) -> Path:
        return self.root / ".env"

    def ensure_dirs(self) -> None:
        self.books_dir.mkdir(parents=True, exist_ok=True)

    def load_config(self) -> dict[str, Any]:
        if not self.config_path.is_file():
            return _deep_merge(DEFAULT_CONFIG, {})
        raw = yaml.safe_load(self.config_path.read_text(encoding="utf-8")) or {}
        if not isinstance(raw, dict):
            return _deep_merge(DEFAULT_CONFIG, {})
        return _deep_merge(DEFAULT_CONFIG, raw)

    def load_prompt(self, name: str) -> str:
        path = self.prompts_dir / name
        if not path.is_file():
            raise FileNotFoundError(f"Prompt template not found: {path}")
        return path.read_text(encoding="utf-8")


def resolve_workspace(root: str | Path | None = None) -> Workspace:
    if root is not None:
        return Workspace(Path(root).resolve())
    env_root = (os.environ.get("READER_ROOT") or "").strip()
    if env_root:
        return Workspace(Path(env_root).resolve())
    return Workspace(Path.cwd().resolve())
