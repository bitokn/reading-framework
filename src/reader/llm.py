"""Vertex AI Gemini Helium caller with lazy SDK import, fallback retry, timeout, and cost logging.

Uses google-genai on Vertex AI with Application Default Credentials (no API key):
- On the Mac: local `gcloud auth application-default login`
- On a GCP VM: attached service account via GCE metadata server

Imports `google.genai` lazily inside call functions so server startup and offline tests
never pay the SDK import memory overhead until a generation actually runs.
"""

from __future__ import annotations

import os
import threading
import time
from typing import Any, Callable, TypeVar

from pydantic import BaseModel

from reader import ailog

T = TypeVar("T", bound=BaseModel)

DEFAULT_TIMEOUT_SECONDS = 180.0


def _run_with_timeout(fn: Callable[[], Any], timeout_s: float) -> Any:
    """Run a blocking callable in a daemon thread with a hard wall-clock timeout."""
    box: dict[str, Any] = {}

    def _target() -> None:
        try:
            box["result"] = fn()
        except BaseException as exc:
            box["error"] = exc

    t = threading.Thread(target=_target, daemon=True)
    t.start()
    t.join(timeout=timeout_s if timeout_s > 0 else None)
    if t.is_alive():
        raise TimeoutError(f"Vertex AI call timed out after {timeout_s:.0f}s")
    if "error" in box:
        raise box["error"]
    return box.get("result")


def _build_config(
    types_mod: Any,
    *,
    temperature: float,
    schema: type[BaseModel] | None = None,
    thinking_budget: int | None = None,
) -> Any:
    kwargs: dict[str, Any] = {"temperature": temperature}
    if schema is not None:
        kwargs["response_mime_type"] = "application/json"
        kwargs["response_schema"] = schema
    if thinking_budget is not None and hasattr(types_mod, "ThinkingConfig"):
        kwargs["thinking_config"] = types_mod.ThinkingConfig(thinking_budget=int(thinking_budget))
    return types_mod.GenerateContentConfig(**kwargs)


def _generate_with_retry(
    prompt: str,
    config: dict[str, Any],
    *,
    schema: type[BaseModel] | None,
    model_override: str | None,
    tag: str,
    book_slug: str,
    temperature: float,
    thinking_budget: int | None,
) -> tuple[Any, str]:
    vai = config.get("vertex_ai") or {}
    project = str(vai.get("project") or os.environ.get("GOOGLE_CLOUD_PROJECT") or "").strip()
    if not project:
        raise ValueError(
            "Vertex AI GCP project is not configured. "
            "Set vertex_ai.project in config.yaml or export GOOGLE_CLOUD_PROJECT."
        )
    location = str(vai.get("location", "global"))
    model = model_override or str(vai.get("model", "gemini-helium"))
    fallback = vai.get("fallback_model")
    timeout_s = float(vai.get("timeout_seconds", DEFAULT_TIMEOUT_SECONDS))

    from google import genai
    from google.genai import types

    client = genai.Client(vertexai=True, project=project, location=location)

    def _invoke(model_name: str, budget: int | None) -> Any:
        gen_cfg = _build_config(
            types,
            temperature=temperature,
            schema=schema,
            thinking_budget=budget,
        )
        return _run_with_timeout(
            lambda: client.models.generate_content(
                model=model_name,
                contents=prompt,
                config=gen_cfg,
            ),
            timeout_s,
        )

    def _once(model_name: str) -> Any:
        t0 = time.monotonic()
        try:
            try:
                resp = _invoke(model_name, thinking_budget)
            except Exception as exc:
                # If a specific model/SDK rejects thinking_config, fall back cleanly without it.
                if thinking_budget is not None and "thinking" in str(exc).lower():
                    resp = _invoke(model_name, None)
                else:
                    raise
        except Exception as exc:
            ailog.record(
                kind=tag,
                model=model_name,
                usage=None,
                seconds=time.monotonic() - t0,
                ok=False,
                config=config,
                book_slug=book_slug,
                error=f"{type(exc).__name__}: {exc}",
            )
            raise

        usage = ailog.usage_from_response(resp)
        raw_text = (getattr(resp, "text", None) or "").strip()

        if schema is not None:
            try:
                parsed = schema.model_validate_json(raw_text or "{}")
            except Exception as exc:
                ailog.record(
                    kind=tag,
                    model=model_name,
                    usage=usage,
                    seconds=time.monotonic() - t0,
                    ok=False,
                    config=config,
                    book_slug=book_slug,
                    error=f"bad JSON: {type(exc).__name__}",
                )
                raise
            ailog.record(
                kind=tag,
                model=model_name,
                usage=usage,
                seconds=time.monotonic() - t0,
                ok=True,
                config=config,
                book_slug=book_slug,
            )
            return parsed

        if not raw_text:
            err = RuntimeError("Vertex AI returned empty text response")
            ailog.record(
                kind=tag,
                model=model_name,
                usage=usage,
                seconds=time.monotonic() - t0,
                ok=False,
                config=config,
                book_slug=book_slug,
                error=str(err),
            )
            raise err

        ailog.record(
            kind=tag,
            model=model_name,
            usage=usage,
            seconds=time.monotonic() - t0,
            ok=True,
            config=config,
            book_slug=book_slug,
        )
        return raw_text

    try:
        return _once(model), model
    except Exception as exc:
        if not fallback or fallback == model or model_override:
            raise
        print(f"[{tag}] {model} failed ({type(exc).__name__}: {str(exc)[:160]}); retrying on {fallback}")
        return _once(str(fallback)), str(fallback)


def call_vertex_json(
    prompt: str,
    config: dict[str, Any],
    schema: type[T],
    *,
    model_override: str | None = None,
    tag: str = "outline",
    book_slug: str = "",
    temperature: float | None = None,
    thinking_budget: int | None = None,
) -> tuple[T, str]:
    """Call Vertex AI for structured JSON output matching a Pydantic schema."""
    vai = config.get("vertex_ai") or {}
    temp = float(vai.get("outline_temperature", 0.3) if temperature is None else temperature)
    res, model = _generate_with_retry(
        prompt,
        config,
        schema=schema,
        model_override=model_override,
        tag=tag,
        book_slug=book_slug,
        temperature=temp,
        thinking_budget=thinking_budget,
    )
    return res, model


def call_vertex_text(
    prompt: str,
    config: dict[str, Any],
    *,
    model_override: str | None = None,
    tag: str = "chapter",
    book_slug: str = "",
    temperature: float | None = None,
    thinking_budget: int | None = None,
) -> tuple[str, str]:
    """Call Vertex AI for plain Markdown prose output."""
    vai = config.get("vertex_ai") or {}
    temp = float(vai.get("chapter_temperature", 0.65) if temperature is None else temperature)
    res, model = _generate_with_retry(
        prompt,
        config,
        schema=None,
        model_override=model_override,
        tag=tag,
        book_slug=book_slug,
        temperature=temp,
        thinking_budget=thinking_budget,
    )
    return str(res), model
