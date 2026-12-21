"""Tests for the resumable pipeline: full build, resume after failure, and daily spend cap."""

from __future__ import annotations

import pytest

from reader import ailog
from reader.config import Workspace
from reader.pipeline import BookOutline, ChapterPlan, DailyCapExceededError, generate_book
from reader.store import BookStore


def _make_outline() -> BookOutline:
    return BookOutline(
        title="The Merchants of the Cold Sea",
        subtitle="How the Hanseatic League Built a Commercial Empire Without a King",
        introduction="Across the grey waters of the Baltic, free cities forged a league of trade.",
        chapters=[
            ChapterPlan(
                number=1,
                title="The Founding of Lübeck",
                guiding_question="Why did Baltic merchants unite instead of serving a single crown?",
                key_beats=["Rebuilding of Lübeck", "Salt road from Lüneburg"],
                source_ids=["src-01"],
                continuity_note="Hand off to the expansion into foreign kontors.",
            ),
            ChapterPlan(
                number=2,
                title="The Four Kontors",
                guiding_question="How did enclaves in London, Bruges, Bergen, and Novgorod work?",
                key_beats=["Steelyard in London", "Peterhof in Novgorod"],
                source_ids=["src-01"],
                continuity_note="Prepare for the league's slow decline.",
            ),
        ],
    )


def test_pipeline_resumes_after_chapter_failure(workspace: Workspace) -> None:
    store = BookStore(workspace)
    meta = store.create_book(topic_title="The Hanseatic League")
    slug = meta["slug"]
    store.add_cached_source(
        slug,
        title="Hanseatic League",
        content="Lübeck anchored the Hanseatic League across the Baltic and North Seas.",
        kind="upload",
        origin="hanseatic.md",
    )

    outline_calls = 0
    chapter_calls: list[str] = []

    def fake_json(prompt, config, schema, **kwargs):
        nonlocal outline_calls
        outline_calls += 1
        ailog.record(
            kind=kwargs.get("tag", "outline"),
            model="gemini-helium",
            usage={"input_tokens": 4000, "output_tokens": 500, "cached_tokens": 0, "thinking_tokens": 2000},
            seconds=5.0,
            ok=True,
            config=config,
            book_slug=slug,
        )
        return _make_outline(), "gemini-helium"

    def flaky_text(prompt, config, **kwargs):
        tag = kwargs.get("tag", "")
        chapter_calls.append(tag)
        if tag == "chapter-02":
            raise TimeoutError("Simulated timeout on chapter 2")
        ailog.record(
            kind=tag,
            model="gemini-helium",
            usage={"input_tokens": 6000, "output_tokens": 1400, "cached_tokens": 0, "thinking_tokens": 800},
            seconds=12.0,
            ok=True,
            config=config,
            book_slug=slug,
        )
        return f"Narrative prose for {tag}.\n\n---\n\n*Drawn from: Hanseatic League.*", "gemini-helium"

    # First run fails on chapter 2, after saving outline and chapter 1.
    with pytest.raises(TimeoutError):
        generate_book(workspace, slug, json_caller=fake_json, text_caller=flaky_text)

    assert outline_calls == 1
    assert chapter_calls == ["chapter-01", "chapter-02"]
    assert store.chapter_exists(slug, 1)
    assert not store.chapter_exists(slug, 2)
    assert store.load_meta(slug)["status"] == "failed"

    # Second run resumes: skips outline and chapter 1, only writes chapter 2 and closing.
    resumed_calls: list[str] = []
    closing_prompts: list[str] = []

    # Add a print bibliography entry to verify it flows into prompts/closing.md.
    m = store.load_meta(slug)
    m["bibliography"] = ["Dollinger, Philippe (1970). The German Hansa. Stanford University Press."]
    store.save_meta(slug, m)

    def healthy_text(prompt, config, **kwargs):
        tag = kwargs.get("tag", "")
        resumed_calls.append(tag)
        if tag == "closing":
            closing_prompts.append(prompt)
        ailog.record(
            kind=tag,
            model="gemini-helium",
            usage={"input_tokens": 6000, "output_tokens": 1200, "cached_tokens": 0, "thinking_tokens": 700},
            seconds=10.0,
            ok=True,
            config=config,
            book_slug=slug,
        )
        return f"Completed prose for {tag}.", "gemini-helium"

    final_meta = generate_book(workspace, slug, json_caller=fake_json, text_caller=healthy_text)
    assert outline_calls == 1  # Outline was NOT re-run!
    assert resumed_calls == ["chapter-02", "closing"]  # Chapter 1 was NOT re-run!
    assert len(closing_prompts) == 1
    assert "Dollinger, Philippe (1970)" in closing_prompts[0]
    assert final_meta["status"] == "ready"
    assert final_meta["title"] == "The Merchants of the Cold Sea"
    assert final_meta["word_count"] > 0
    assert final_meta["cost_usd"] > 0
    assembled = store.read_assembled_book(slug) or ""
    assert "Chapter 1: The Founding of Lübeck" in assembled
    assert "Chapter 2: The Four Kontors" in assembled


def test_pipeline_enforces_daily_cost_cap(workspace: Workspace) -> None:
    # Pin a $2.00 cap in this isolated test workspace regardless of repo config.yaml.
    cfg_text = workspace.config_path.read_text(encoding="utf-8")
    workspace.config_path.write_text(
        cfg_text.replace("daily_cost_cap_usd: 10.00", "daily_cost_cap_usd: 2.00"),
        encoding="utf-8",
    )

    store = BookStore(workspace)
    meta = store.create_book(topic_title="Roman Roads")
    slug = meta["slug"]
    store.add_cached_source(slug, title="Roads", content="All roads led to Rome.", kind="upload", origin="roads.md")

    # Pre-seed today's log above the $2.00 default cap.
    ailog.set_log_dir(workspace.data_dir)
    ailog.record(
        kind="chapter-01",
        model="gemini-helium",
        usage={"input_tokens": 100_000, "output_tokens": 200_000, "cached_tokens": 0, "thinking_tokens": 50_000},
        seconds=40.0,
        ok=True,
        config=workspace.load_config(),
        book_slug="earlier-book",
    )

    called = False

    def should_not_run(*_args, **_kwargs):
        nonlocal called
        called = True
        return _make_outline(), "gemini-helium"

    with pytest.raises(DailyCapExceededError):
        generate_book(workspace, slug, json_caller=should_not_run, text_caller=should_not_run)

    assert not called
    job = store.load_job(slug)
    assert job is not None and job["state"] == "failed"
    assert "Daily spend cap" in job["error"]


def test_pipeline_skips_broken_sources_and_generates_from_working_ones(workspace: Workspace) -> None:
    store = BookStore(workspace)
    meta = store.create_book(
        topic_title="Desert Borders",
        urls=[
            "https://example.com/good-article",
            "https://web.archive.org/web/20201021095957/https://example.com/broken.pdf",
        ],
    )
    slug = meta["slug"]

    def fake_fetcher(url: str, timeout_s: float, max_bytes: int, user_agent: str) -> tuple[bytes, str]:
        if "broken.pdf" in url:
            # Verify Wayback PDF rewrite happened, then simulate corrupt/truncated PDF.
            assert "id_/" in url
            return b"%PDF-1.4 truncated garbage", "application/pdf"
        return b"<html><head><title>Good Article</title></head><body><p>Treaty signed in 1925.</p></body></html>", "text/html"

    def fake_json(prompt, config, schema, **kwargs):
        return _make_outline(), "gemini-helium"

    def fake_text(prompt, config, **kwargs):
        return "Readable chapter prose.", "gemini-helium"

    final = generate_book(
        workspace,
        slug,
        json_caller=fake_json,
        text_caller=fake_text,
        url_fetcher=fake_fetcher,
    )
    assert final["status"] == "ready"
    sources = store.load_meta(slug)["sources"]
    assert sources[0]["cached"] is True
    assert sources[1]["cached"] is False
    assert sources[1]["failed"] is True
    assert sources[1]["error"]


def test_missing_gcp_project_raises_clear_error(monkeypatch: pytest.MonkeyPatch) -> None:
    from reader import llm

    monkeypatch.delenv("GOOGLE_CLOUD_PROJECT", raising=False)
    with pytest.raises(ValueError, match="GOOGLE_CLOUD_PROJECT"):
        llm._generate_with_retry(
            "hello",
            {"vertex_ai": {"project": ""}},
            schema=None,
            model_override=None,
            tag="outline",
            book_slug="test",
            temperature=0.3,
            thinking_budget=None,
        )
