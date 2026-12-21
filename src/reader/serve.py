"""Lightweight stdlib HTTP server for reading-framework.

Hosted security model:
- Binds strictly to 127.0.0.1 (never 0.0.0.0).
- Designed to sit behind `tailscale serve --bg --https=10000 http://127.0.0.1:8091` (tailnet-only, never Funnel).
- When BASE_URL is non-local, refuses to start unless READER_TAILSCALE_ALLOWED_LOGINS is set.
- Every request except /healthz checks Host and (when configured) Tailscale-User-Login.
- Every POST checks Origin and the per-process X-Reader-Token CSRF header.
"""

from __future__ import annotations

import base64
import json
import os
import re
import secrets
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from reader import ailog
from reader.config import Workspace, load_dotenv_file
from reader.discover import discover_for_urls
from reader.ingest import FetcherFn, extract_uploaded_file
from reader.pipeline import JsonCaller, TextCaller, generate_book
from reader.store import BookStore, validate_slug

TAILSCALE_LOGIN_HEADER = "Tailscale-User-Login"
ALLOWED_LOGINS_ENV = "READER_TAILSCALE_ALLOWED_LOGINS"
LOCAL_HOSTNAMES = {"127.0.0.1", "localhost", "::1"}

WEB_DIR = Path(__file__).resolve().parent / "web"

BOOK_PAGE_RE = re.compile(r"^/books/([a-z0-9][a-z0-9-]{0,79})/?$")
API_BOOK_RE = re.compile(r"^/api/books/([a-z0-9][a-z0-9-]{0,79})$")
API_GENERATE_RE = re.compile(r"^/api/books/([a-z0-9][a-z0-9-]{0,79})/generate$")
API_PROGRESS_RE = re.compile(r"^/api/books/([a-z0-9][a-z0-9-]{0,79})/progress$")
API_SECTION_RE = re.compile(r"^/api/books/([a-z0-9][a-z0-9-]{0,79})/section/(intro|closing|ch-\d{1,2})$")


def parse_allowed_logins(raw: str | None) -> frozenset[str]:
    return frozenset(p.strip().lower() for p in (raw or "").split(",") if p.strip())


def is_public_base_url(base_url: str) -> bool:
    if not base_url:
        return False
    host = (urllib.parse.urlsplit(base_url.strip()).hostname or "").lower()
    return bool(host) and host not in LOCAL_HOSTNAMES


def _hosts_and_origins_from_base_url(base_url: str) -> tuple[set[str], set[str]]:
    hosts: set[str] = set()
    origins: set[str] = set()
    if not base_url:
        return hosts, origins
    parsed = urllib.parse.urlsplit(base_url.strip())
    scheme = parsed.scheme.lower()
    netloc = parsed.netloc.lower()
    if not scheme or not netloc:
        return hosts, origins
    hosts.add(netloc)
    origins.add(f"{scheme}://{netloc}")
    hostname = (parsed.hostname or "").lower()
    port = parsed.port
    if hostname and ((scheme == "https" and port in (None, 443)) or (scheme == "http" and port in (None, 80))):
        hosts.add(hostname)
        origins.add(f"{scheme}://{hostname}")
    return hosts, origins


def _inject_boot(html: str, payload: dict[str, Any]) -> str:
    script = f"<script>window.READER_BOOT={json.dumps(payload, separators=(',', ':'))};</script>"
    idx = html.find("<head>")
    if idx >= 0:
        end = idx + len("<head>")
        return html[:end] + "\n" + script + html[end:]
    return script + html


class ReaderHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True

    def __init__(
        self,
        server_address: tuple[str, int],
        handler_cls: type[BaseHTTPRequestHandler],
        *,
        ws: Workspace,
        token: str,
        base_url: str = "",
        allowed_logins: frozenset[str] | None = None,
        quiet: bool = False,
        json_caller: JsonCaller | None = None,
        text_caller: TextCaller | None = None,
        url_fetcher: FetcherFn | None = None,
    ) -> None:
        super().__init__(server_address, handler_cls)
        self.ws = ws
        self.store = BookStore(ws)
        self.reader_token = token
        self.base_url = (base_url or "").strip().rstrip("/")
        self.allowed_logins = frozenset(allowed_logins or ())
        self.quiet = quiet
        self.json_caller = json_caller
        self.text_caller = text_caller
        self.url_fetcher = url_fetcher
        self._gen_lock = threading.Lock()
        self._active_slug: str | None = None
        self._active_thread: threading.Thread | None = None

    def active_generation_slug(self) -> str | None:
        with self._gen_lock:
            if self._active_thread is not None and not self._active_thread.is_alive():
                self._active_slug = None
                self._active_thread = None
            return self._active_slug

    def start_generation(self, slug: str) -> tuple[bool, str]:
        """Start background generation for `slug`. Returns (started, message)."""
        validate_slug(slug)
        if not self.store.exists(slug):
            raise FileNotFoundError(f"Book not found: {slug}")
        with self._gen_lock:
            if self._active_thread is not None and self._active_thread.is_alive():
                return False, f"Another generation is already running ({self._active_slug})"
            self._active_slug = slug

            def _worker() -> None:
                try:
                    generate_book(
                        self.ws,
                        slug,
                        json_caller=self.json_caller,
                        text_caller=self.text_caller,
                        url_fetcher=self.url_fetcher,
                    )
                except Exception:
                    # pipeline.generate_book already records failure details to job.json and meta.json.
                    pass
                finally:
                    with self._gen_lock:
                        if self._active_slug == slug:
                            self._active_slug = None
                            self._active_thread = None

            t = threading.Thread(target=_worker, name=f"gen-{slug}", daemon=True)
            self._active_thread = t
            t.start()
            return True, "Generation started"


def _build_book_detail(server: ReaderHTTPServer, slug: str) -> dict[str, Any]:
    store = server.store
    meta = store.load_meta(slug)
    outline = store.load_outline(slug)
    job = store.load_job(slug)
    progress = store.load_progress(slug)
    usage = ailog.book_usage(server.ws.data_dir, slug)
    active = server.active_generation_slug()
    is_running = active == slug

    # If the process restarted mid-generation, reflect that cleanly so the user can resume.
    if meta.get("status") == "generating" and not is_running:
        meta = dict(meta)
        meta["status"] = "failed"
        if not job or job.get("state") == "running":
            job = {
                "state": "failed",
                "stage": "interrupted",
                "message": "Generation was interrupted by a server restart. Tap Resume to continue.",
                "error": "interrupted",
            }

    sections: list[dict[str, Any]] = []
    if outline:
        if (outline.get("introduction") or "").strip():
            sections.append(
                {
                    "id": "intro",
                    "label": "Introduction",
                    "title": outline.get("title") or meta.get("title") or slug,
                    "ready": True,
                }
            )
        for ch in outline.get("chapters") or []:
            num = int(ch.get("number") or 0)
            if num <= 0:
                continue
            sections.append(
                {
                    "id": f"ch-{num:02d}",
                    "label": f"Chapter {num}",
                    "title": ch.get("title") or f"Chapter {num}",
                    "guiding_question": ch.get("guiding_question") or "",
                    "ready": store.chapter_exists(slug, num),
                }
            )
        closing = store.read_closing(slug)
        if closing and closing.strip():
            sections.append(
                {
                    "id": "closing",
                    "label": "Afterword",
                    "title": "Looking Back & Sources",
                    "ready": True,
                }
            )

    return {
        "meta": meta,
        "outline": outline,
        "sections": sections,
        "job": job,
        "progress": progress,
        "usage": usage,
        "is_running": is_running,
        "active_slug": active,
    }


class ReaderRequestHandler(BaseHTTPRequestHandler):
    server: ReaderHTTPServer

    def log_message(self, fmt: str, *args: Any) -> None:
        if not self.server.quiet:
            super().log_message(fmt, *args)

    def _send_bytes(self, status: int, content_type: str, body: bytes) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(body)

    def _send_json(self, status: int, payload: dict[str, Any]) -> None:
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self._send_bytes(status, "application/json; charset=utf-8", raw)

    def _allowed_hosts(self) -> set[str]:
        port = self.server.server_address[1]
        hosts = {f"127.0.0.1:{port}", f"localhost:{port}"}
        extra_hosts, _ = _hosts_and_origins_from_base_url(self.server.base_url)
        hosts.update(extra_hosts)
        return hosts

    def _allowed_origins(self) -> set[str]:
        port = self.server.server_address[1]
        origins = {f"http://127.0.0.1:{port}", f"http://localhost:{port}"}
        _, extra_origins = _hosts_and_origins_from_base_url(self.server.base_url)
        origins.update(extra_origins)
        return origins

    def _check_host(self) -> bool:
        host = (self.headers.get("Host") or "").strip().lower()
        return host in self._allowed_hosts()

    def _check_identity(self) -> bool:
        allowed = self.server.allowed_logins
        if not allowed:
            return True
        login = (self.headers.get(TAILSCALE_LOGIN_HEADER) or "").strip().lower()
        if login and login in allowed:
            return True
        self._send_json(403, {"error": "Not allowed (open this through your tailnet)"})
        return False

    def _read_json_body(self, max_bytes: int) -> dict[str, Any] | None:
        ctype = (self.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
        if ctype != "application/json":
            self._send_json(400, {"error": "Content-Type must be application/json"})
            return None
        try:
            length = int(self.headers.get("Content-Length") or "0")
        except ValueError:
            self._send_json(400, {"error": "Invalid Content-Length"})
            return None
        if length <= 0 or length > max_bytes:
            self._send_json(400, {"error": f"Request body must be between 1 and {max_bytes} bytes"})
            return None
        try:
            payload = json.loads(self.rfile.read(length).decode("utf-8"))
        except Exception:
            self._send_json(400, {"error": "Invalid JSON body"})
            return None
        if not isinstance(payload, dict):
            self._send_json(400, {"error": "JSON body must be an object"})
            return None
        return payload

    def do_GET(self) -> None:
        if not self._check_host():
            self._send_json(403, {"error": "Forbidden Host header"})
            return

        raw_path = urllib.parse.urlsplit(self.path).path

        if raw_path == "/healthz":
            self._send_json(200, {"status": "ok"})
            return

        if not self._check_identity():
            return

        if raw_path == "/static/app.css":
            css = (WEB_DIR / "app.css").read_bytes()
            self._send_bytes(200, "text/css; charset=utf-8", css)
            return

        if raw_path == "/":
            html = (WEB_DIR / "index.html").read_text(encoding="utf-8")
            injected = _inject_boot(html, {"token": self.server.reader_token})
            self._send_bytes(200, "text/html; charset=utf-8", injected.encode("utf-8"))
            return

        m_page = BOOK_PAGE_RE.fullmatch(raw_path)
        if m_page:
            slug = m_page.group(1)
            if not self.server.store.exists(slug):
                self._send_json(404, {"error": "Book not found"})
                return
            html = (WEB_DIR / "reader.html").read_text(encoding="utf-8")
            injected = _inject_boot(html, {"token": self.server.reader_token, "slug": slug})
            self._send_bytes(200, "text/html; charset=utf-8", injected.encode("utf-8"))
            return

        if raw_path == "/api/usage":
            cfg = self.server.ws.load_config()
            entries = ailog.load_log(self.server.ws.data_dir)
            summary = ailog.usage_summary(entries)
            summary["daily_cap_usd"] = (cfg.get("vertex_ai") or {}).get("daily_cost_cap_usd")
            self._send_json(200, summary)
            return

        if raw_path == "/api/books":
            cfg = self.server.ws.load_config()
            active = self.server.active_generation_slug()
            books = self.server.store.list_books()
            for b in books:
                if b.get("status") == "generating" and b.get("slug") != active:
                    b["status"] = "failed"
            entries = ailog.load_log(self.server.ws.data_dir)
            usage = ailog.usage_summary(entries)
            usage["daily_cap_usd"] = (cfg.get("vertex_ai") or {}).get("daily_cost_cap_usd")
            self._send_json(200, {"books": books, "active_slug": active, "usage": usage})
            return

        m_book = API_BOOK_RE.fullmatch(raw_path)
        if m_book:
            slug = m_book.group(1)
            if not self.server.store.exists(slug):
                self._send_json(404, {"error": "Book not found"})
                return
            self._send_json(200, _build_book_detail(self.server, slug))
            return

        m_sec = API_SECTION_RE.fullmatch(raw_path)
        if m_sec:
            slug, sec_id = m_sec.group(1), m_sec.group(2)
            if not self.server.store.exists(slug):
                self._send_json(404, {"error": "Book not found"})
                return
            outline = self.server.store.load_outline(slug) or {}
            if sec_id == "intro":
                intro = (outline.get("introduction") or "").strip()
                self._send_json(
                    200,
                    {
                        "id": "intro",
                        "label": "Introduction",
                        "title": outline.get("title") or slug,
                        "subtitle": outline.get("subtitle") or "",
                        "markdown": intro,
                    },
                )
                return
            if sec_id == "closing":
                md = self.server.store.read_closing(slug)
                if md is None:
                    self._send_json(404, {"error": "Closing section not yet written"})
                    return
                self._send_json(
                    200,
                    {
                        "id": "closing",
                        "label": "Afterword",
                        "title": "Looking Back & Sources",
                        "subtitle": "",
                        "markdown": md,
                    },
                )
                return
            ch_num = int(sec_id.split("-", 1)[1])
            md = self.server.store.read_chapter(slug, ch_num)
            if md is None:
                self._send_json(404, {"error": f"Chapter {ch_num} not yet written"})
                return
            ch_meta = next(
                (c for c in (outline.get("chapters") or []) if int(c.get("number") or 0) == ch_num),
                {},
            )
            self._send_json(
                200,
                {
                    "id": f"ch-{ch_num:02d}",
                    "label": f"Chapter {ch_num}",
                    "title": ch_meta.get("title") or f"Chapter {ch_num}",
                    "subtitle": ch_meta.get("guiding_question") or "",
                    "markdown": md,
                },
            )
            return

        self._send_json(404, {"error": "Not found"})

    def do_POST(self) -> None:
        if not self._check_host():
            self._send_json(403, {"error": "Forbidden Host header"})
            return

        origin = (self.headers.get("Origin") or "").strip().lower()
        if origin and origin not in self._allowed_origins():
            self._send_json(403, {"error": "Forbidden Origin header"})
            return

        if not self._check_identity():
            return

        got_token = self.headers.get("X-Reader-Token") or ""
        if not got_token or not secrets.compare_digest(got_token, self.server.reader_token):
            self._send_json(403, {"error": "Missing or invalid X-Reader-Token"})
            return

        raw_path = urllib.parse.urlsplit(self.path).path
        cfg = self.server.ws.load_config()
        max_upload = int((cfg.get("server") or {}).get("max_upload_bytes", 10_485_760))

        if raw_path == "/api/discover":
            payload = self._read_json_body(65536)
            if payload is None:
                return
            raw_urls = payload.get("urls") or []
            if isinstance(raw_urls, str):
                urls = [u.strip() for u in raw_urls.splitlines() if u.strip()]
            elif isinstance(raw_urls, list):
                urls = [str(u).strip() for u in raw_urls if str(u).strip()]
            else:
                self._send_json(400, {"error": "urls must be a string or list"})
                return
            result = discover_for_urls(urls, cfg, fetcher=self.server.url_fetcher)
            self._send_json(200, result)
            return

        if raw_path == "/api/books":
            # Allow base64 overhead (~1.37x) on top of max_upload_bytes
            payload = self._read_json_body(int(max_upload * 1.45) + 65536)
            if payload is None:
                return
            topic_title = str(payload.get("topic_title") or "").strip()
            topic_notes = str(payload.get("topic_notes") or "").strip()
            raw_urls = payload.get("urls") or []
            if isinstance(raw_urls, str):
                urls = [u.strip() for u in raw_urls.splitlines() if u.strip()]
            elif isinstance(raw_urls, list):
                urls = [str(u).strip() for u in raw_urls if str(u).strip()]
            else:
                urls = []

            raw_files = payload.get("files") or []
            if not isinstance(raw_files, list):
                self._send_json(400, {"error": "files must be a list"})
                return

            if not topic_title:
                self._send_json(400, {"error": "Please enter a historical topic title"})
                return
            if not urls and not raw_files:
                self._send_json(400, {"error": "Provide at least one URL or uploaded source file"})
                return

            # Validate uploaded files before creating the book on disk.
            parsed_uploads = []
            total_bytes = 0
            for item in raw_files:
                if not isinstance(item, dict):
                    self._send_json(400, {"error": "Each uploaded file must be an object"})
                    return
                fname = str(item.get("name") or "").strip()
                b64 = str(item.get("content_base64") or "")
                try:
                    raw_bytes = base64.b64decode(b64, validate=True)
                except Exception:
                    self._send_json(400, {"error": f"Invalid base64 data for file {fname!r}"})
                    return
                total_bytes += len(raw_bytes)
                if total_bytes > max_upload:
                    self._send_json(400, {"error": f"Uploaded files exceed {max_upload // (1024 * 1024)} MB limit"})
                    return
                try:
                    parsed_uploads.append(extract_uploaded_file(fname, raw_bytes))
                except Exception as exc:
                    self._send_json(400, {"error": str(exc)})
                    return

            raw_bib = payload.get("bibliography") or []
            bibliography = (
                [str(b).strip()[:500] for b in raw_bib if str(b).strip()][:40]
                if isinstance(raw_bib, list)
                else []
            )

            meta = self.server.store.create_book(
                topic_title=topic_title,
                topic_notes=topic_notes,
                urls=urls,
                bibliography=bibliography,
            )
            slug = meta["slug"]
            for up in parsed_uploads:
                self.server.store.add_cached_source(
                    slug,
                    title=up.title,
                    content=up.content,
                    kind=up.kind,
                    origin=up.origin,
                )

            started = False
            start_msg = ""
            if bool(payload.get("start_generate", True)):
                started, start_msg = self.server.start_generation(slug)

            detail = _build_book_detail(self.server, slug)
            detail["started"] = started
            if start_msg:
                detail["start_message"] = start_msg
            self._send_json(201, detail)
            return

        m_gen = API_GENERATE_RE.fullmatch(raw_path)
        if m_gen:
            slug = m_gen.group(1)
            if not self.server.store.exists(slug):
                self._send_json(404, {"error": "Book not found"})
                return
            started, msg = self.server.start_generation(slug)
            if not started:
                self._send_json(409, {"error": msg, "active_slug": self.server.active_generation_slug()})
                return
            self._send_json(202, {"status": "started", "slug": slug, "message": msg})
            return

        m_prog = API_PROGRESS_RE.fullmatch(raw_path)
        if m_prog:
            slug = m_prog.group(1)
            if not self.server.store.exists(slug):
                self._send_json(404, {"error": "Book not found"})
                return
            payload = self._read_json_body(4096)
            if payload is None:
                return
            try:
                ch_idx = int(payload.get("chapter_index", 0))
                ratio = float(payload.get("scroll_ratio", 0.0))
            except (TypeError, ValueError):
                self._send_json(400, {"error": "Invalid progress payload"})
                return
            saved = self.server.store.save_progress(slug, ch_idx, ratio)
            self._send_json(200, {"progress": saved})
            return

        self._send_json(404, {"error": "Not found"})


def create_server(
    ws: Workspace,
    port: int = 8091,
    *,
    base_url: str = "",
    allowed_logins: frozenset[str] | None = None,
    quiet: bool = False,
    json_caller: JsonCaller | None = None,
    text_caller: TextCaller | None = None,
    url_fetcher: FetcherFn | None = None,
) -> ReaderHTTPServer:
    """Create a bound 127.0.0.1 ReaderHTTPServer (does not start serving yet)."""
    ws.ensure_dirs()
    ailog.set_log_dir(ws.data_dir)
    token = secrets.token_urlsafe(24)
    return ReaderHTTPServer(
        ("127.0.0.1", port),
        ReaderRequestHandler,
        ws=ws,
        token=token,
        base_url=base_url,
        allowed_logins=allowed_logins,
        quiet=quiet,
        json_caller=json_caller,
        text_caller=text_caller,
        url_fetcher=url_fetcher,
    )


def run_serve(
    ws: Workspace,
    port: int | None = None,
    *,
    base_url: str | None = None,
    json_caller: JsonCaller | None = None,
    text_caller: TextCaller | None = None,
    url_fetcher: FetcherFn | None = None,
) -> int:
    """Start the HTTP server on 127.0.0.1. Fails closed if BASE_URL is non-local without allowlist."""
    load_dotenv_file(ws.env_path, override=False)
    cfg = ws.load_config()
    eff_port = int(port if port is not None else (cfg.get("server") or {}).get("port", 8091))
    effective_base_url = (
        base_url if base_url is not None else os.environ.get("BASE_URL") or ""
    ).strip().rstrip("/")
    allowed = parse_allowed_logins(os.environ.get(ALLOWED_LOGINS_ENV))

    if is_public_base_url(effective_base_url) and not allowed:
        raise ValueError(
            f"{effective_base_url} is not local, so {ALLOWED_LOGINS_ENV} must list the Tailscale login(s) allowed in"
        )

    srv = create_server(
        ws,
        port=eff_port,
        base_url=effective_base_url,
        allowed_logins=allowed,
        json_caller=json_caller,
        text_caller=text_caller,
        url_fetcher=url_fetcher,
    )
    actual_port = srv.server_address[1]
    notes: list[str] = []
    if allowed:
        notes.append(f"tailnet logins: {len(allowed)}")
    if effective_base_url:
        notes.append(f"base={effective_base_url}")
    suffix = f" [{' | '.join(notes)}]" if notes else ""
    print(f"Serving reading-framework at http://127.0.0.1:{actual_port}/{suffix} (Ctrl-C to stop)")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped reading-framework server.")
    finally:
        srv.server_close()
    return 0
