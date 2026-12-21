"""Resumable multi-stage book generation pipeline: ingest -> outline -> chapters -> closing -> assemble."""

from __future__ import annotations

import re
from typing import Any, Callable

from pydantic import BaseModel, Field

from reader import ailog, llm
from reader.config import Workspace
from reader.ingest import FetcherFn, fetch_url_source
from reader.store import BookStore


class DailyCapExceededError(RuntimeError):
    """Raised when today's estimated Vertex AI spend reaches vertex_ai.daily_cost_cap_usd."""


class ChapterPlan(BaseModel):
    number: int
    title: str
    guiding_question: str
    key_beats: list[str] = Field(default_factory=list)
    source_ids: list[str] = Field(default_factory=list)
    continuity_note: str = ""


class BookOutline(BaseModel):
    title: str
    subtitle: str = ""
    introduction: str = ""
    chapters: list[ChapterPlan] = Field(default_factory=list)


JsonCaller = Callable[..., tuple[Any, str]]
TextCaller = Callable[..., tuple[str, str]]


def _check_daily_cap(ws: Workspace, config: dict[str, Any]) -> None:
    vai = config.get("vertex_ai") or {}
    cap = vai.get("daily_cost_cap_usd")
    if cap is None:
        return
    cap_f = float(cap)
    if cap_f <= 0:
        return
    spent = ailog.cost_today(ws.data_dir)
    if spent >= cap_f:
        raise DailyCapExceededError(
            f"Daily spend cap reached (${spent:.2f} / ${cap_f:.2f}). "
            "Resume tomorrow or raise vertex_ai.daily_cost_cap_usd in config.yaml."
        )


def _format_sources_block(
    store: BookStore,
    slug: str,
    sources: list[dict[str, Any]],
    max_total_chars: int,
) -> str:
    """Pack cached sources cleanly within a character budget, preserving fair coverage across sources."""
    available: list[tuple[dict[str, Any], str]] = []
    for s in sources:
        if not s.get("cached"):
            continue
        text = store.read_source_text(slug, str(s["id"])).strip()
        if text:
            available.append((s, text))
    if not available:
        raise ValueError("No readable sources available for this book")

    per_source_limit = max(4000, max_total_chars // len(available))
    parts: list[str] = []
    remaining = max_total_chars

    for idx, (s, text) in enumerate(available):
        left_count = len(available) - idx
        share = max(per_source_limit, remaining // left_count)
        budget = min(remaining, share)
        excerpt = text
        truncated_note = ""
        if len(excerpt) > budget:
            excerpt = excerpt[:budget].rstrip()
            truncated_note = "\n[... source excerpt trimmed for length ...]"
        remaining = max(0, remaining - len(excerpt))
        parts.append(
            f"### [{s['id']}] {s.get('title') or s.get('origin')}\n"
            f"Origin: {s.get('origin')}\n\n"
            f"{excerpt}{truncated_note}"
        )
    return "\n\n---\n\n".join(parts)


def _chapter_tail(text: str, max_chars: int = 1200) -> str:
    clean = re.sub(r"\n---\s*\n\*Drawn from:.*$", "", text.strip(), flags=re.IGNORECASE | re.DOTALL).strip()
    if len(clean) <= max_chars:
        return clean
    return "[...]\n" + clean[-max_chars:].lstrip()


def _estimate_words(text: str) -> int:
    return len(re.findall(r"\b\w+\b", text or ""))


def _assemble_book_markdown(
    outline: BookOutline,
    chapters_text: list[tuple[ChapterPlan, str]],
    closing_md: str,
) -> str:
    lines: list[str] = [f"# {outline.title}"]
    if outline.subtitle:
        lines.append(f"*{outline.subtitle}*")
    lines.append("")
    if outline.introduction:
        lines.append(outline.introduction.strip())
        lines.append("")

    lines.append("## Contents")
    lines.append("")
    for ch, _ in chapters_text:
        lines.append(f"{ch.number}. {ch.title}")
    lines.append(f"{len(chapters_text) + 1}. Looking Back & Sources")
    lines.append("")

    for ch, body in chapters_text:
        lines.append("---")
        lines.append("")
        lines.append(f"## Chapter {ch.number}: {ch.title}")
        lines.append("")
        lines.append(body.strip())
        lines.append("")

    if closing_md.strip():
        lines.append("---")
        lines.append("")
        lines.append(closing_md.strip())
        lines.append("")

    return "\n".join(lines).strip() + "\n"


def generate_book(
    ws: Workspace,
    slug: str,
    *,
    json_caller: JsonCaller | None = None,
    text_caller: TextCaller | None = None,
    url_fetcher: FetcherFn | None = None,
) -> dict[str, Any]:
    """Run (or resume) the full generation pipeline for `slug`."""
    store = BookStore(ws)
    config = ws.load_config()
    ailog.set_log_dir(ws.data_dir)

    vai = config.get("vertex_ai") or {}
    src_cfg = config.get("sources") or {}

    call_json = json_caller or llm.call_vertex_json
    call_text = text_caller or llm.call_vertex_text

    meta = store.load_meta(slug)
    meta["status"] = "generating"
    store.save_meta(slug, meta)

    def _set_job(
        state: str,
        stage: str,
        message: str,
        *,
        chapter_index: int = 0,
        total_chapters: int = 0,
        error: str = "",
    ) -> None:
        store.save_job(
            slug,
            {
                "state": state,
                "stage": stage,
                "message": message,
                "chapter_index": chapter_index,
                "total_chapters": total_chapters,
                "error": error,
            },
        )

    try:
        # 1. Ingest & cache any uncached URL sources (skip individual sources that fail to fetch/parse).
        sources = list(meta.get("sources") or [])
        if not sources:
            raise ValueError("Add at least one URL or file before generating.")

        uncached = [s for s in sources if not s.get("cached") and not s.get("failed")]
        for i, src in enumerate(uncached, start=1):
            _set_job("running", "ingest", f"Fetching source {i} of {len(uncached)}: {src.get('origin')}")
            try:
                ingested = fetch_url_source(str(src["origin"]), config, fetcher=url_fetcher)
                store.add_cached_source(
                    slug,
                    title=ingested.title,
                    content=ingested.content,
                    kind=ingested.kind,
                    origin=ingested.origin,
                    source_id=str(src["id"]),
                )
            except Exception as exc:
                store.mark_source_failed(slug, str(src["id"]), f"{type(exc).__name__}: {exc}")

        meta = store.load_meta(slug)
        sources = [s for s in (meta.get("sources") or []) if s.get("cached")]
        if not sources:
            raise ValueError("Could not fetch any readable sources for this topic.")
        sources_by_id = {str(s["id"]): s for s in sources}

        system_voice = ws.load_prompt("system_voice.md").strip()

        # 2. Outline stage (JSON schema, full thinking by default). Resumable if already saved.
        outline_dict = store.load_outline(slug)
        if outline_dict is not None:
            outline = BookOutline.model_validate(outline_dict)
        else:
            _check_daily_cap(ws, config)
            _set_job("running", "outline", "Planning book outline and chapter arc...")
            max_outline_chars = int(src_cfg.get("max_source_chars_per_outline", 140_000))
            sources_block = _format_sources_block(store, slug, sources, max_outline_chars)
            outline_tpl = ws.load_prompt("outline.md")
            outline_prompt = outline_tpl.format(
                system_voice=system_voice,
                topic_title=meta.get("topic_title") or meta.get("title") or slug,
                topic_notes=meta.get("topic_notes") or "(None provided — follow the natural center of gravity of the sources.)",
                sources_block=sources_block,
            )
            outline_budget = vai.get("outline_thinking_budget")
            outline_obj, _ = call_json(
                outline_prompt,
                config,
                BookOutline,
                tag="outline",
                book_slug=slug,
                temperature=float(vai.get("outline_temperature", 0.3)),
                thinking_budget=outline_budget,
            )
            outline = (
                outline_obj
                if isinstance(outline_obj, BookOutline)
                else BookOutline.model_validate(outline_obj)
            )
            if not outline.chapters:
                raise ValueError("Model returned an outline with zero chapters")
            # Normalize chapter numbering cleanly.
            for idx, ch in enumerate(outline.chapters, start=1):
                ch.number = idx
            store.save_outline(slug, outline.model_dump())

        meta = store.load_meta(slug)
        meta["title"] = outline.title
        meta["subtitle"] = outline.subtitle
        meta["chapter_count"] = len(outline.chapters)
        store.save_meta(slug, meta)

        total_ch = len(outline.chapters)
        toc_lines = [
            f"{ch.number}. **{ch.title}** — {ch.guiding_question}" for ch in outline.chapters
        ]
        toc_block = "\n".join(toc_lines)
        chapter_tpl = ws.load_prompt("chapter.md")
        max_ch_chars = int(src_cfg.get("max_source_chars_per_chapter", 120_000))
        chapter_budget = vai.get("chapter_thinking_budget")
        chapter_temp = float(vai.get("chapter_temperature", 0.65))

        # 3. Chapter stage (plain Markdown prose). Skips already-written chapters for clean resume.
        chapters_written: list[tuple[ChapterPlan, str]] = []
        previous_context = (
            f"This is the opening chapter. The book's introduction sets up the story as:\n\n"
            f"{outline.introduction.strip() or '(Open directly into the era and stakes.)'}"
        )

        for ch in outline.chapters:
            existing = store.read_chapter(slug, ch.number)
            if existing and existing.strip():
                chapters_written.append((ch, existing.strip()))
                previous_context = (
                    f"The previous chapter (Chapter {ch.number}: {ch.title}) closed with:\n\n"
                    f"{_chapter_tail(existing)}"
                )
                continue

            _check_daily_cap(ws, config)
            _set_job(
                "running",
                "chapters",
                f"Writing chapter {ch.number} of {total_ch}: {ch.title}",
                chapter_index=ch.number,
                total_chapters=total_ch,
            )

            chosen = [sources_by_id[sid] for sid in ch.source_ids if sid in sources_by_id]
            if not chosen:
                chosen = sources
            ch_sources_block = _format_sources_block(store, slug, chosen, max_ch_chars)
            beats_block = "\n".join(f"  - {b}" for b in ch.key_beats) or "  - Follow the guiding question naturally."

            chapter_prompt = chapter_tpl.format(
                system_voice=system_voice,
                chapter_number=ch.number,
                total_chapters=total_ch,
                book_title=outline.title,
                book_subtitle=outline.subtitle,
                topic_notes=meta.get("topic_notes") or "(General reader focus)",
                toc_block=toc_block,
                previous_context=previous_context,
                chapter_title=ch.title,
                guiding_question=ch.guiding_question,
                key_beats_block=beats_block,
                continuity_note=ch.continuity_note or "Flow smoothly from the previous chapter.",
                sources_block=ch_sources_block,
            )

            body, _ = call_text(
                chapter_prompt,
                config,
                tag=f"chapter-{ch.number:02d}",
                book_slug=slug,
                temperature=chapter_temp,
                thinking_budget=chapter_budget,
            )
            store.save_chapter(slug, ch.number, body)
            chapters_written.append((ch, body.strip()))
            previous_context = (
                f"The previous chapter (Chapter {ch.number}: {ch.title}) closed with:\n\n"
                f"{_chapter_tail(body)}"
            )

        # 4. Closing reflection & sources section (resumable).
        closing_md = store.read_closing(slug)
        if not closing_md or not closing_md.strip():
            _check_daily_cap(ws, config)
            _set_job(
                "running",
                "closing",
                "Writing closing reflection and source notes...",
                chapter_index=total_ch,
                total_chapters=total_ch,
            )
            closing_tpl = ws.load_prompt("closing.md")
            chapter_summaries = "\n".join(
                f"- **Chapter {ch.number}: {ch.title}** — {ch.guiding_question}"
                for ch in outline.chapters
            )
            sources_catalog = "\n".join(
                f"- [{s['id']}] {s.get('title')} ({s.get('origin')})" for s in sources
            )
            bib_list = [str(b).strip() for b in (meta.get("bibliography") or []) if str(b).strip()]
            bibliography_block = (
                "\n".join(f"- {b}" for b in bib_list)
                if bib_list
                else "(None captured from source pages.)"
            )
            closing_prompt = closing_tpl.format(
                system_voice=system_voice,
                total_chapters=total_ch,
                book_title=outline.title,
                book_subtitle=outline.subtitle,
                chapter_summaries_block=chapter_summaries,
                sources_catalog_block=sources_catalog,
                bibliography_block=bibliography_block,
            )
            closing_md, _ = call_text(
                closing_prompt,
                config,
                tag="closing",
                book_slug=slug,
                temperature=float(vai.get("closing_temperature", 0.55)),
                thinking_budget=vai.get("closing_thinking_budget"),
            )
            store.save_closing(slug, closing_md)

        # 5. Assemble final book & compute metrics + cost.
        _set_job(
            "running",
            "assemble",
            "Assembling finished mini-book...",
            chapter_index=total_ch,
            total_chapters=total_ch,
        )
        full_md = _assemble_book_markdown(outline, chapters_written, closing_md)
        store.save_assembled_book(slug, full_md)

        words = _estimate_words(full_md)
        usage = ailog.book_usage(ws.data_dir, slug)
        meta = store.load_meta(slug)
        meta["status"] = "ready"
        meta["chapter_count"] = total_ch
        meta["word_count"] = words
        meta["reading_minutes"] = max(1, round(words / 230))
        meta["cost_usd"] = usage["cost"]
        store.save_meta(slug, meta)

        _set_job(
            "done",
            "done",
            f"Finished ({words:,} words · ~{meta['reading_minutes']} min read)",
            chapter_index=total_ch,
            total_chapters=total_ch,
        )
        return meta

    except Exception as exc:
        usage = ailog.book_usage(ws.data_dir, slug)
        meta = store.load_meta(slug)
        meta["status"] = "failed"
        meta["cost_usd"] = usage["cost"]
        store.save_meta(slug, meta)

        outline_dict = store.load_outline(slug)
        total_ch = len((outline_dict or {}).get("chapters") or [])
        done_ch = sum(
            1
            for ch in ((outline_dict or {}).get("chapters") or [])
            if store.chapter_exists(slug, int(ch.get("number") or 0))
        )
        _set_job(
            "failed",
            "failed",
            f"Stopped with {done_ch}/{total_ch} chapters saved. You can resume without re-running finished chapters.",
            chapter_index=done_ch,
            total_chapters=total_ch,
            error=f"{type(exc).__name__}: {exc}",
        )
        raise
