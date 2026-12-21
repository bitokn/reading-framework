"""Plain-file book storage under data/books/<slug>/ with atomic writes."""

from __future__ import annotations

import json
import os
import re
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Any

from reader.config import Workspace

SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,79}$")


def now_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")


def slugify(text: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", (text or "").lower()).strip("-")
    s = re.sub(r"-{2,}", "-", s)[:64].strip("-")
    return s or "topic"


def validate_slug(slug: str) -> str:
    if not slug or not SLUG_RE.fullmatch(slug):
        raise ValueError(f"Invalid book slug: {slug!r}")
    return slug


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _atomic_write_json(path: Path, data: Any) -> None:
    _atomic_write_text(path, json.dumps(data, indent=2, ensure_ascii=False) + "\n")


def _read_json(path: Path) -> Any | None:
    if not path.is_file():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None


class BookStore:
    """Manages books stored as plain Markdown and JSON files in `ws.books_dir`."""

    def __init__(self, ws: Workspace) -> None:
        self.ws = ws
        self.ws.ensure_dirs()

    def book_dir(self, slug: str) -> Path:
        validate_slug(slug)
        root = self.ws.books_dir.resolve()
        target = (root / slug).resolve()
        if target.parent != root:
            raise ValueError(f"Invalid book path for slug: {slug!r}")
        return target

    def exists(self, slug: str) -> bool:
        try:
            return (self.book_dir(slug) / "meta.json").is_file()
        except ValueError:
            return False

    def unique_slug(self, title: str) -> str:
        base = slugify(title)
        if not self.exists(base):
            return base
        for i in range(2, 1000):
            cand = f"{base[:58]}-{i}"
            if not self.exists(cand):
                return cand
        raise RuntimeError("Could not allocate unique slug")

    def create_book(
        self,
        *,
        topic_title: str,
        topic_notes: str = "",
        urls: list[str] | None = None,
        bibliography: list[str] | None = None,
    ) -> dict[str, Any]:
        clean_title = (topic_title or "").strip()
        if not clean_title:
            raise ValueError("Topic title is required")
        slug = self.unique_slug(clean_title)
        bdir = self.book_dir(slug)
        (bdir / "sources").mkdir(parents=True, exist_ok=True)
        (bdir / "chapters").mkdir(parents=True, exist_ok=True)

        sources: list[dict[str, Any]] = []
        seen_urls: set[str] = set()
        for raw_url in urls or []:
            u = raw_url.strip()
            if not u or u in seen_urls:
                continue
            seen_urls.add(u)
            sid = f"src-{len(sources) + 1:02d}"
            sources.append(
                {
                    "id": sid,
                    "kind": "url",
                    "origin": u,
                    "title": u,
                    "cached": False,
                    "chars": 0,
                }
            )

        clean_bib = [str(b).strip()[:500] for b in (bibliography or []) if str(b).strip()][:40]

        ts = now_iso()
        meta: dict[str, Any] = {
            "slug": slug,
            "topic_title": clean_title,
            "topic_notes": (topic_notes or "").strip(),
            "title": clean_title,
            "subtitle": "",
            "status": "draft",  # draft | generating | ready | failed
            "created_at": ts,
            "updated_at": ts,
            "sources": sources,
            "bibliography": clean_bib,
            "chapter_count": 0,
            "word_count": 0,
            "reading_minutes": 0,
            "cost_usd": 0.0,
        }
        _atomic_write_json(bdir / "meta.json", meta)
        _atomic_write_json(
            bdir / "progress.json",
            {"chapter_index": 0, "scroll_ratio": 0.0, "updated_at": ts},
        )
        return meta

    def add_cached_source(
        self,
        slug: str,
        *,
        title: str,
        content: str,
        kind: str,
        origin: str,
        source_id: str | None = None,
    ) -> dict[str, Any]:
        meta = self.load_meta(slug)
        bdir = self.book_dir(slug)
        sources: list[dict[str, Any]] = list(meta.get("sources") or [])

        entry: dict[str, Any] | None = None
        if source_id:
            for s in sources:
                if s.get("id") == source_id:
                    entry = s
                    break

        if entry is None:
            next_num = len(sources) + 1
            sid = f"src-{next_num:02d}"
            while any(s.get("id") == sid for s in sources):
                next_num += 1
                sid = f"src-{next_num:02d}"
            entry = {"id": sid}
            sources.append(entry)
        else:
            sid = entry["id"]

        entry.update(
            {
                "id": sid,
                "kind": kind,
                "origin": origin,
                "title": title,
                "cached": True,
                "failed": False,
                "error": "",
                "chars": len(content),
            }
        )
        _atomic_write_text(bdir / "sources" / f"{sid}.md", content)
        meta["sources"] = sources
        meta["updated_at"] = now_iso()
        self.save_meta(slug, meta)
        return entry

    def mark_source_failed(self, slug: str, source_id: str, error: str) -> None:
        meta = self.load_meta(slug)
        sources: list[dict[str, Any]] = list(meta.get("sources") or [])
        for s in sources:
            if s.get("id") == source_id:
                s["cached"] = False
                s["failed"] = True
                s["error"] = error[:240]
                break
        meta["sources"] = sources
        self.save_meta(slug, meta)

    def read_source_text(self, slug: str, source_id: str) -> str:
        path = self.book_dir(slug) / "sources" / f"{source_id}.md"
        if not path.is_file():
            return ""
        return path.read_text(encoding="utf-8")

    def load_meta(self, slug: str) -> dict[str, Any]:
        data = _read_json(self.book_dir(slug) / "meta.json")
        if not isinstance(data, dict):
            raise FileNotFoundError(f"Book not found: {slug}")
        return data

    def save_meta(self, slug: str, meta: dict[str, Any]) -> None:
        meta["updated_at"] = now_iso()
        _atomic_write_json(self.book_dir(slug) / "meta.json", meta)

    def load_outline(self, slug: str) -> dict[str, Any] | None:
        data = _read_json(self.book_dir(slug) / "outline.json")
        return data if isinstance(data, dict) else None

    def save_outline(self, slug: str, outline: dict[str, Any]) -> None:
        _atomic_write_json(self.book_dir(slug) / "outline.json", outline)

    def chapter_path(self, slug: str, chapter_number: int) -> Path:
        if chapter_number < 1 or chapter_number > 99:
            raise ValueError(f"Invalid chapter number: {chapter_number}")
        return self.book_dir(slug) / "chapters" / f"{chapter_number:02d}.md"

    def chapter_exists(self, slug: str, chapter_number: int) -> bool:
        p = self.chapter_path(slug, chapter_number)
        return p.is_file() and p.stat().st_size > 0

    def read_chapter(self, slug: str, chapter_number: int) -> str | None:
        p = self.chapter_path(slug, chapter_number)
        if not p.is_file():
            return None
        return p.read_text(encoding="utf-8")

    def save_chapter(self, slug: str, chapter_number: int, markdown_text: str) -> None:
        _atomic_write_text(self.chapter_path(slug, chapter_number), markdown_text.strip() + "\n")

    def read_closing(self, slug: str) -> str | None:
        p = self.book_dir(slug) / "closing.md"
        if not p.is_file():
            return None
        return p.read_text(encoding="utf-8")

    def save_closing(self, slug: str, markdown_text: str) -> None:
        _atomic_write_text(self.book_dir(slug) / "closing.md", markdown_text.strip() + "\n")

    def save_assembled_book(self, slug: str, markdown_text: str) -> None:
        _atomic_write_text(self.book_dir(slug) / "book.md", markdown_text.strip() + "\n")

    def read_assembled_book(self, slug: str) -> str | None:
        p = self.book_dir(slug) / "book.md"
        if not p.is_file():
            return None
        return p.read_text(encoding="utf-8")

    def load_job(self, slug: str) -> dict[str, Any] | None:
        data = _read_json(self.book_dir(slug) / "job.json")
        return data if isinstance(data, dict) else None

    def save_job(self, slug: str, job: dict[str, Any]) -> None:
        job = dict(job)
        job["updated_at"] = now_iso()
        _atomic_write_json(self.book_dir(slug) / "job.json", job)

    def load_progress(self, slug: str) -> dict[str, Any]:
        data = _read_json(self.book_dir(slug) / "progress.json")
        if isinstance(data, dict):
            return data
        return {"chapter_index": 0, "scroll_ratio": 0.0, "updated_at": ""}

    def save_progress(self, slug: str, chapter_index: int, scroll_ratio: float) -> dict[str, Any]:
        ratio = max(0.0, min(1.0, float(scroll_ratio)))
        payload = {
            "chapter_index": max(0, int(chapter_index)),
            "scroll_ratio": round(ratio, 4),
            "updated_at": now_iso(),
        }
        _atomic_write_json(self.book_dir(slug) / "progress.json", payload)
        return payload

    def list_books(self) -> list[dict[str, Any]]:
        if not self.ws.books_dir.is_dir():
            return []
        books: list[dict[str, Any]] = []
        for child in sorted(self.ws.books_dir.iterdir()):
            if not child.is_dir():
                continue
            meta = _read_json(child / "meta.json")
            if not isinstance(meta, dict):
                continue
            slug = str(meta.get("slug") or child.name)
            progress = self.load_progress(slug)
            job = self.load_job(slug)
            outline = self.load_outline(slug)
            chapters_done = 0
            total_chapters = 0
            if outline and isinstance(outline.get("chapters"), list):
                total_chapters = len(outline["chapters"])
                for ch in outline["chapters"]:
                    num = int(ch.get("number") or 0)
                    if num > 0 and self.chapter_exists(slug, num):
                        chapters_done += 1
            books.append(
                {
                    **meta,
                    "progress": progress,
                    "job": job,
                    "chapters_done": chapters_done,
                    "total_chapters": total_chapters,
                }
            )
        books.sort(key=lambda b: str(b.get("updated_at") or ""), reverse=True)
        return books
