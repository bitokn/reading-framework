"""Tests for ailog: thinking tokens billed as output, per-book cost, and daily spend totals."""

from __future__ import annotations

from datetime import date
from pathlib import Path
from types import SimpleNamespace

from reader import ailog
from reader.config import DEFAULT_CONFIG


def test_thinking_tokens_billed_as_output() -> None:
    usage = {
        "input_tokens": 5_000,
        "output_tokens": 400,
        "cached_tokens": 0,
        "thinking_tokens": 6_600,
    }
    cost = ailog.estimate_cost("gemini-helium", usage, DEFAULT_CONFIG)
    assert cost is not None
    # 5k * 2.136075 / 1e6 + 7k * 10.680375 / 1e6 = 0.010680 + 0.074763 = 0.085443
    assert abs(cost - 0.085443) < 1e-5


def test_usage_from_response_extracts_thoughts_token_count() -> None:
    resp = SimpleNamespace(
        usage_metadata=SimpleNamespace(
            prompt_token_count=1200,
            candidates_token_count=350,
            cached_content_token_count=200,
            thoughts_token_count=4100,
        )
    )
    u = ailog.usage_from_response(resp)
    assert u == {
        "input_tokens": 1200,
        "output_tokens": 350,
        "cached_tokens": 200,
        "thinking_tokens": 4100,
    }


def test_record_cost_today_and_book_usage(tmp_path: Path) -> None:
    ailog.set_log_dir(tmp_path)
    u1 = {"input_tokens": 10_000, "output_tokens": 1_000, "cached_tokens": 0, "thinking_tokens": 5_000}
    u2 = {"input_tokens": 20_000, "output_tokens": 2_000, "cached_tokens": 0, "thinking_tokens": 1_000}
    e1 = ailog.record(
        kind="outline", model="gemini-helium", usage=u1, seconds=12.4, ok=True, config=DEFAULT_CONFIG, book_slug="hanseatic"
    )
    e2 = ailog.record(
        kind="chapter-01", model="gemini-helium", usage=u2, seconds=25.0, ok=True, config=DEFAULT_CONFIG, book_slug="hanseatic"
    )
    ailog.record(
        kind="outline", model="gemini-helium", usage=u1, seconds=10.0, ok=True, config=DEFAULT_CONFIG, book_slug="other"
    )

    today_total = ailog.cost_today(tmp_path, today=date.today())
    expected_today = round((e1["cost"] or 0) * 2 + (e2["cost"] or 0), 6)
    assert abs(today_total - expected_today) < 1e-5

    b = ailog.book_usage(tmp_path, "hanseatic")
    assert b["calls"] == 2
    assert b["thinking_tokens"] == 6_000
    assert abs(b["cost"] - round((e1["cost"] or 0) + (e2["cost"] or 0), 4)) < 1e-4

    summary = ailog.usage_summary(ailog.load_log(tmp_path))
    assert summary["today"]["calls"] == 3
    assert summary["today"]["thinking_tokens"] == 11_000
    assert "outline" in summary["by_kind"]
