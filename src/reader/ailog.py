"""JSONL log of every billed Vertex AI call: tokens, thinking tokens, latency, and estimated cost.

Thinking tokens (`thoughts_token_count`) are billed as output.
"""

from __future__ import annotations

import json
import threading
from datetime import date, datetime
from pathlib import Path
from typing import Any

LOG_NAME = "ai_calls.jsonl"

_LOCK = threading.Lock()
_LOG_DIR: Path | None = None
_SESSION: list[dict[str, Any]] = []


def set_log_dir(path: Path | None) -> None:
    global _LOG_DIR
    with _LOCK:
        _LOG_DIR = path


def get_log_dir() -> Path | None:
    with _LOCK:
        return _LOG_DIR


def session_mark() -> int:
    with _LOCK:
        return len(_SESSION)


def session_since(mark: int) -> list[dict[str, Any]]:
    with _LOCK:
        return list(_SESSION[mark:])


def _int(v: Any) -> int:
    try:
        return int(v or 0)
    except (TypeError, ValueError):
        return 0


def usage_from_response(resp: Any) -> dict[str, int]:
    """Token counts from a google-genai response (all 0 when absent)."""
    um = getattr(resp, "usage_metadata", None)
    if um is None:
        return {"input_tokens": 0, "output_tokens": 0, "cached_tokens": 0, "thinking_tokens": 0}
    return {
        "input_tokens": _int(getattr(um, "prompt_token_count", 0)),
        "output_tokens": _int(getattr(um, "candidates_token_count", 0)),
        "cached_tokens": _int(getattr(um, "cached_content_token_count", 0)),
        "thinking_tokens": _int(getattr(um, "thoughts_token_count", 0)),
    }


def estimate_cost(model: str, usage: dict[str, int], config: dict[str, Any]) -> float | None:
    """Estimated USD cost of one call, or None when the model has no price in config."""
    prices = ((config.get("vertex_ai") or {}).get("prices") or {}).get(model)
    if not isinstance(prices, dict):
        return None
    try:
        p_in = float(prices.get("input", 0))
        p_out = float(prices.get("output", 0))
        p_cached = float(prices.get("cached", p_in))
    except (TypeError, ValueError):
        return None
    cached = usage.get("cached_tokens", 0)
    fresh_in = max(0, usage.get("input_tokens", 0) - cached)
    # Thinking tokens are billed at the output token rate.
    out = usage.get("output_tokens", 0) + usage.get("thinking_tokens", 0)
    return round((fresh_in * p_in + cached * p_cached + out * p_out) / 1_000_000, 6)


def record(
    *,
    kind: str,
    model: str,
    usage: dict[str, int] | None,
    seconds: float,
    ok: bool,
    config: dict[str, Any],
    book_slug: str = "",
    error: str = "",
) -> dict[str, Any]:
    """Record one model call attempt in memory and in data/ai_calls.jsonl when log dir is set."""
    u = dict(usage or {"input_tokens": 0, "output_tokens": 0, "cached_tokens": 0, "thinking_tokens": 0})
    entry: dict[str, Any] = {
        "ts": datetime.now().isoformat(timespec="seconds"),
        "kind": kind,
        "book_slug": book_slug,
        "model": model,
        "ok": ok,
        "seconds": round(seconds, 1),
        **u,
        "cost": estimate_cost(model, u, config) if usage else None,
    }
    if error:
        entry["error"] = error[:240]
    with _LOCK:
        _SESSION.append(entry)
        log_dir = _LOG_DIR
        if log_dir is not None:
            try:
                log_dir.mkdir(parents=True, exist_ok=True)
                with (log_dir / LOG_NAME).open("a", encoding="utf-8") as fh:
                    fh.write(json.dumps(entry) + "\n")
            except OSError:
                pass
    return entry


def load_log(log_dir: Path) -> list[dict[str, Any]]:
    path = log_dir / LOG_NAME
    if not path.is_file():
        return []
    out: list[dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict):
            out.append(obj)
    return out


def cost_today(log_dir: Path, *, today: date | None = None) -> float:
    """Total estimated USD cost logged today."""
    day_key = (today or date.today()).isoformat()
    total = 0.0
    for e in load_log(log_dir):
        if str(e.get("ts", "")).startswith(day_key) and e.get("cost") is not None:
            total += float(e["cost"])
    return round(total, 6)


def book_usage(log_dir: Path, book_slug: str) -> dict[str, Any]:
    """Aggregate tokens, calls, seconds, and estimated USD cost for a single book."""
    entries = [e for e in load_log(log_dir) if e.get("book_slug") == book_slug]
    known = [float(e["cost"]) for e in entries if e.get("cost") is not None]
    return {
        "calls": len(entries),
        "failed": sum(1 for e in entries if not e.get("ok")),
        "input_tokens": sum(_int(e.get("input_tokens")) for e in entries),
        "output_tokens": sum(_int(e.get("output_tokens")) for e in entries),
        "thinking_tokens": sum(_int(e.get("thinking_tokens")) for e in entries),
        "seconds": round(sum(float(e.get("seconds") or 0) for e in entries), 1),
        "cost": round(sum(known), 4) if known else 0.0,
    }


def _fmt_k(n: int) -> str:
    return f"{n / 1000:.1f}k" if n >= 1000 else str(n)


def fmt_cost(cost: float | None) -> str:
    if cost is None:
        return "cost n/a"
    if cost == 0:
        return "$0.00"
    if cost < 0.01:
        return "<$0.01"
    return f"~${cost:,.2f}"


def summary_line(entries: list[dict[str, Any]]) -> str:
    if not entries:
        return ""
    n = len(entries)
    failed = sum(1 for e in entries if not e.get("ok"))
    models = sorted({str(e.get("model") or "?") for e in entries})
    tok_in = sum(_int(e.get("input_tokens")) for e in entries)
    tok_out = sum(_int(e.get("output_tokens")) + _int(e.get("thinking_tokens")) for e in entries)
    known = [float(e["cost"]) for e in entries if e.get("cost") is not None]
    cost = sum(known) if known else None
    secs = sum(float(e.get("seconds") or 0) for e in entries)
    parts = [
        f"{n} call{'s' if n != 1 else ''}" + (f" ({failed} failed)" if failed else ""),
        ", ".join(models),
        f"{_fmt_k(tok_in)} in / {_fmt_k(tok_out)} out",
        fmt_cost(cost) + ("+" if known and len(known) < n else ""),
        f"{secs:.0f}s",
    ]
    return "AI: " + " · ".join(parts)


def usage_summary(entries: list[dict[str, Any]], *, today: date | None = None) -> dict[str, Any]:
    """Totals for today, this calendar month, and all time, plus per-kind breakdown for this month."""
    t = today or date.today()
    day_key = t.isoformat()
    month_key = t.strftime("%Y-%m")

    def _tot(sel: list[dict[str, Any]]) -> dict[str, Any]:
        known = [float(e["cost"]) for e in sel if e.get("cost") is not None]
        return {
            "calls": len(sel),
            "failed": sum(1 for e in sel if not e.get("ok")),
            "input_tokens": sum(_int(e.get("input_tokens")) for e in sel),
            "output_tokens": sum(_int(e.get("output_tokens")) for e in sel),
            "thinking_tokens": sum(_int(e.get("thinking_tokens")) for e in sel),
            "billed_output_tokens": sum(_int(e.get("output_tokens")) + _int(e.get("thinking_tokens")) for e in sel),
            "cost": round(sum(known), 4) if known else 0.0,
            "unpriced": sum(1 for e in sel if e.get("cost") is None),
        }

    today_e = [e for e in entries if str(e.get("ts", "")).startswith(day_key)]
    month_e = [e for e in entries if str(e.get("ts", "")).startswith(month_key)]
    by_kind: dict[str, dict[str, Any]] = {}
    for kind in sorted({str(e.get("kind") or "?") for e in month_e}):
        by_kind[kind] = _tot([e for e in month_e if str(e.get("kind") or "?") == kind])
    return {
        "today": _tot(today_e),
        "month": month_key,
        "this_month": _tot(month_e),
        "all_time": _tot(entries),
        "by_kind": by_kind,
        "last": entries[-1] if entries else None,
    }
