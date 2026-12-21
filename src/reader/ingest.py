"""Source ingestion and caching: Wikipedia URLs, generic web pages, and local files (.md, .txt, .html, .pdf)."""

from __future__ import annotations

import ipaddress
import json
import re
import socket
import urllib.parse
import urllib.request
from dataclasses import dataclass
from html.parser import HTMLParser
from io import BytesIO
from pathlib import Path
from typing import Any, Callable

WIKI_URL_RE = re.compile(r"^https?://([a-z0-9-]+)\.(?:m\.)?wikipedia\.org/wiki/([^#?]+)", re.IGNORECASE)
ALLOWED_EXTENSIONS = {".md", ".markdown", ".txt", ".html", ".htm", ".pdf"}

FetcherFn = Callable[[str, float, int, str], tuple[bytes, str]]


@dataclass(frozen=True)
class IngestedSource:
    title: str
    content: str
    kind: str  # "wikipedia" | "url" | "upload"
    origin: str  # URL or original filename


class _ReadableHTMLParser(HTMLParser):
    """Lightweight stdlib HTML-to-Markdown-ish text extractor."""

    _SKIP_TAGS = {"script", "style", "noscript", "svg", "nav", "footer", "header", "aside", "form"}
    _BLOCK_TAGS = {"p", "div", "section", "article", "blockquote", "li", "tr", "br", "hr"}
    _HEADING_TAGS = {"h1": "#", "h2": "##", "h3": "###", "h4": "####"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._skip_depth = 0
        self._in_title = False
        self.title_parts: list[str] = []
        self._parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        if t in self._SKIP_TAGS:
            self._skip_depth += 1
            return
        if self._skip_depth > 0:
            return
        if t == "title":
            self._in_title = True
            return
        if t in self._HEADING_TAGS:
            self._parts.append(f"\n\n{self._HEADING_TAGS[t]} ")
        elif t == "li":
            self._parts.append("\n- ")
        elif t in self._BLOCK_TAGS:
            self._parts.append("\n\n")

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t in self._SKIP_TAGS and self._skip_depth > 0:
            self._skip_depth -= 1
            return
        if t == "title":
            self._in_title = False
            return
        if self._skip_depth > 0:
            return
        if t in self._HEADING_TAGS or t in {"p", "blockquote", "section", "article"}:
            self._parts.append("\n\n")

    def handle_data(self, data: str) -> None:
        if self._skip_depth > 0:
            return
        if self._in_title:
            self.title_parts.append(data)
            return
        if data:
            self._parts.append(data)

    def result(self) -> tuple[str, str]:
        title = re.sub(r"\s+", " ", "".join(self.title_parts)).strip()
        raw = "".join(self._parts)
        lines = [re.sub(r"[ \t]+", " ", ln).strip() for ln in raw.splitlines()]
        cleaned: list[str] = []
        blank_run = 0
        for ln in lines:
            if not ln:
                blank_run += 1
                if blank_run <= 1 and cleaned:
                    cleaned.append("")
            else:
                blank_run = 0
                cleaned.append(ln)
        return title, "\n".join(cleaned).strip()


def extract_html(html_text: str) -> tuple[str, str]:
    """Return (title, readable_text) from raw HTML."""
    parser = _ReadableHTMLParser()
    parser.feed(html_text)
    parser.close()
    return parser.result()


def _validate_public_url(url: str) -> urllib.parse.SplitResult:
    parsed = urllib.parse.urlsplit(url.strip())
    if parsed.scheme.lower() not in ("http", "https"):
        raise ValueError(f"Only http/https URLs are supported (got {parsed.scheme!r})")
    host = (parsed.hostname or "").strip().lower()
    if not host:
        raise ValueError("URL is missing a hostname")
    if host in {"localhost", "metadata.google.internal", "metadata"} or host.endswith(".internal"):
        raise ValueError(f"Refusing to fetch restricted host: {host}")

    # Resolve IP and refuse loopback, link-local (GCE metadata 169.254.169.254), and private addresses.
    try:
        ip = ipaddress.ip_address(host)
        addrs = [ip]
    except ValueError:
        try:
            infos = socket.getaddrinfo(host, parsed.port or (443 if parsed.scheme == "https" else 80))
            addrs = [ipaddress.ip_address(info[4][0]) for info in infos]
        except OSError:
            addrs = []

    for addr in addrs:
        if addr.is_private or addr.is_loopback or addr.is_link_local or addr.is_multicast or addr.is_reserved:
            raise ValueError(f"Refusing to fetch non-public address for host: {host}")
    return parsed


def default_fetch_url(url: str, timeout_s: float, max_bytes: int, user_agent: str) -> tuple[bytes, str]:
    """Fetch a public HTTP/HTTPS URL with size cap and timeout."""
    _validate_public_url(url)
    req = urllib.request.Request(url, headers={"User-Agent": user_agent})
    with urllib.request.urlopen(req, timeout=timeout_s) as resp:
        ctype = (resp.headers.get("Content-Type") or "").lower()
        chunks: list[bytes] = []
        total = 0
        while True:
            buf = resp.read(65536)
            if not buf:
                break
            total += len(buf)
            if total > max_bytes:
                raise ValueError(f"Remote resource exceeds {max_bytes} byte limit")
            chunks.append(buf)
    return b"".join(chunks), ctype


def _wiki_api_url(url: str) -> tuple[str, str] | None:
    m = WIKI_URL_RE.match(url.strip())
    if not m:
        return None
    lang = m.group(1).lower()
    raw_title = urllib.parse.unquote(m.group(2))
    api = (
        f"https://{lang}.wikipedia.org/w/api.php?"
        + urllib.parse.urlencode(
            {
                "action": "query",
                "prop": "extracts",
                "explaintext": "1",
                "redirects": "1",
                "format": "json",
                "titles": raw_title,
            }
        )
    )
    return api, raw_title.replace("_", " ")


def _clean_wiki_extract(text: str) -> str:
    # Convert Wikipedia == Heading == lines into Markdown headings.
    def _repl(match: re.Match[str]) -> str:
        level = min(4, max(2, len(match.group(1))))
        heading = match.group(2).strip()
        return f"{'#' * level} {heading}"

    out = re.sub(r"^(={2,5})\s*(.+?)\s*\1\s*$", _repl, text, flags=re.MULTILINE)
    # Trim trailing "See also / References / External links" sections to save tokens.
    cut = re.search(r"^##\s+(References|External links|Further reading|Notes|Bibliography)\s*$", out, flags=re.MULTILINE | re.IGNORECASE)
    if cut and cut.start() > 400:
        out = out[: cut.start()].rstrip()
    return out.strip()


def fetch_url_source(
    url: str,
    config: dict[str, Any],
    *,
    fetcher: FetcherFn | None = None,
) -> IngestedSource:
    """Fetch a Wikipedia or generic web URL and return clean text + title."""
    src_cfg = config.get("sources") or {}
    timeout_s = float(src_cfg.get("fetch_timeout_seconds", 25))
    max_bytes = int(src_cfg.get("max_fetch_bytes", 5_000_000))
    user_agent = str(src_cfg.get("user_agent", "ReadingFramework/0.1 (personal study tool)"))
    do_fetch = fetcher or default_fetch_url

    clean_url = url.strip()
    # For Wayback Machine PDF links, add `id_` so Wayback serves the raw PDF instead of an HTML wrapper.
    if re.match(r"^https?://web\.archive\.org/web/(\d+)/(https?://.+\.pdf(?:[?#].*)?)$", clean_url, re.IGNORECASE):
        fetch_url = re.sub(r"^(https?://web\.archive\.org/web/\d+)/(https?://)", r"\1id_/\2", clean_url, flags=re.IGNORECASE)
    else:
        fetch_url = clean_url

    wiki_info = _wiki_api_url(clean_url)
    if wiki_info is not None:
        api_url, fallback_title = wiki_info
        try:
            raw, _ = do_fetch(api_url, timeout_s, max_bytes, user_agent)
            payload = json.loads(raw.decode("utf-8"))
            pages = (payload.get("query") or {}).get("pages") or {}
            for page in pages.values():
                if not isinstance(page, dict) or page.get("missing") is not None:
                    continue
                extract = (page.get("extract") or "").strip()
                title = (page.get("title") or fallback_title).strip()
                if extract:
                    return IngestedSource(
                        title=title,
                        content=_clean_wiki_extract(extract),
                        kind="wikipedia",
                        origin=clean_url,
                    )
        except Exception:
            # Fall back to direct HTML fetch if the API call fails.
            pass

    raw, ctype = do_fetch(fetch_url, timeout_s, max_bytes, user_agent)
    is_pdf_bytes = raw.lstrip()[:5] == b"%PDF-"
    if is_pdf_bytes or ("application/pdf" in ctype and not raw.lstrip()[:15].lower().startswith((b"<!doctype", b"<html"))):
        text = extract_pdf_bytes(raw)
        fallback_name = Path(urllib.parse.urlsplit(clean_url).path).name or clean_url
        return IngestedSource(title=fallback_name, content=text, kind="url", origin=clean_url)

    decoded = raw.decode("utf-8", errors="replace")
    if "text/plain" in ctype or "text/markdown" in ctype:
        fallback_name = Path(urllib.parse.urlsplit(clean_url).path).name or clean_url
        return IngestedSource(title=fallback_name, content=decoded.strip(), kind="url", origin=clean_url)

    title, text = extract_html(decoded)
    if not title:
        title = urllib.parse.urlsplit(clean_url).netloc + urllib.parse.urlsplit(clean_url).path
    if not text:
        raise ValueError(f"Could not extract readable text from {clean_url}")
    return IngestedSource(title=title, content=text, kind="url", origin=clean_url)


def extract_pdf_bytes(data: bytes) -> str:
    """Lazy-import pypdf only when a PDF is actually processed."""
    try:
        from pypdf import PdfReader
    except ImportError as exc:
        raise RuntimeError("PDF support requires 'pypdf' to be installed") from exc
    reader = PdfReader(BytesIO(data))
    pages: list[str] = []
    for idx, page in enumerate(reader.pages, start=1):
        txt = (page.extract_text() or "").strip()
        if txt:
            pages.append(f"<!-- Page {idx} -->\n{txt}")
    text = "\n\n".join(pages).strip()
    if not text:
        raise ValueError("PDF contained no extractable text")
    return text


def extract_uploaded_file(filename: str, data: bytes) -> IngestedSource:
    """Extract clean text from an uploaded local file (.md, .txt, .html, .pdf)."""
    safe_name = Path(filename or "source.txt").name
    ext = Path(safe_name).suffix.lower()
    if ext not in ALLOWED_EXTENSIONS:
        allowed = ", ".join(sorted(ALLOWED_EXTENSIONS))
        raise ValueError(f"Unsupported file type {ext!r}. Allowed: {allowed}")

    stem = Path(safe_name).stem.replace("_", " ").replace("-", " ").strip() or safe_name

    if ext == ".pdf":
        text = extract_pdf_bytes(data)
        return IngestedSource(title=stem, content=text, kind="upload", origin=safe_name)

    decoded = data.decode("utf-8", errors="replace")
    if ext in {".html", ".htm"}:
        html_title, text = extract_html(decoded)
        if not text:
            raise ValueError(f"No readable text found in {safe_name}")
        return IngestedSource(title=html_title or stem, content=text, kind="upload", origin=safe_name)

    text = decoded.strip()
    if not text:
        raise ValueError(f"Uploaded file {safe_name} is empty")
    # If Markdown starts with a top-level heading, use it as the source title.
    m = re.match(r"^#\s+(.+)$", text.splitlines()[0].strip())
    title = m.group(1).strip() if m else stem
    return IngestedSource(title=title, content=text, kind="upload", origin=safe_name)
