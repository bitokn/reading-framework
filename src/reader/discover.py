"""Deterministic, zero-AI-cost Wikipedia source discovery.

Given a Wikipedia article URL, calls the Wikipedia Action API (`action=parse`) and extracts:
1. Related Wikipedia articles from the "See also" section.
2. Readable external reference links from "References", "External links", and "Further reading"
   (filtering out paywalled/junk domains and preferring Wayback Machine archive links).
3. Print bibliography entries from "Sources" / "Bibliography" / "Further reading" so the closing
   section can cite real library books without relying on model memory.
"""

from __future__ import annotations

import json
import re
import urllib.parse
from html.parser import HTMLParser
from typing import Any

from reader.ingest import FetcherFn, WIKI_URL_RE, default_fetch_url

BLOCKED_DOMAINS = (
    "books.google.",
    "google.com/books",
    "amazon.",
    "worldcat.org",
    "doi.org",
    "dx.doi.org",
    "jstor.org",
    "wikimedia.org",
    "wikidata.org",
    "wikipedia.org",
    "wiktionary.org",
    "issn.org",
    "oclc.org",
    "twitter.com",
    "x.com",
    "facebook.com",
    "instagram.com",
    "youtube.com",
    "youtu.be",
    "webcitation.org",
    "archive.is",
    "archive.today",
    "archive.ph",
    "archive.org/details/",
)

SKIP_WIKI_NAMESPACES = (
    "file:",
    "image:",
    "category:",
    "special:",
    "help:",
    "template:",
    "template_talk:",
    "wikipedia:",
    "portal:",
    "talk:",
    "user:",
    "module:",
    "book:",
    "draft:",
)

SECTION_KIND_MAP = {
    "see also": "see_also",
    "references": "references",
    "notes": "references",
    "notes and references": "references",
    "footnotes": "references",
    "sources": "sources",
    "bibliography": "sources",
    "works cited": "sources",
    "further reading": "further_reading",
    "external links": "external_links",
}

MAX_RELATED_WIKI = 15
MAX_REFERENCE_URLS = 20
MAX_BIBLIOGRAPHY = 25


def _norm_section(text: str) -> str:
    cleaned = re.sub(r"\[edit\]", "", text, flags=re.IGNORECASE)
    cleaned = re.sub(r"\s+", " ", cleaned).strip().lower()
    return cleaned


def _domain_of(url: str) -> str:
    host = (urllib.parse.urlsplit(url).hostname or "").lower()
    if host.startswith("www."):
        host = host[4:]
    return host


def _is_wayback(url: str) -> bool:
    host = (urllib.parse.urlsplit(url).hostname or "").lower()
    return host == "web.archive.org" or host.endswith(".web.archive.org")


def _is_blocked_external(url: str) -> bool:
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme.lower() not in ("http", "https"):
        return True
    host = (parsed.hostname or "").lower()
    if not host:
        return True
    if _is_wayback(url):
        # Allow Wayback links unless the archived target itself is a blocked book/ISBN/DOI page.
        low = url.lower()
        for pat in ("books.google.", "amazon.", "worldcat.org", "doi.org", "jstor.org"):
            if pat in low:
                return True
        return False
    full = f"{host}{parsed.path}".lower()
    for pat in BLOCKED_DOMAINS:
        if pat in host or pat in full:
            return True
    return False


def _clean_citation_text(text: str) -> str:
    s = re.sub(r"\s+", " ", text or "").strip()
    # Strip leading Wikipedia backlink markers like "^", "^ a b c", "↑".
    s = re.sub(r"^[\^↑]\s*(?:[a-z]\s+)*", "", s).strip()
    s = re.sub(r"\[\d+\]", "", s).strip()
    return s


def _normalize_url(url: str) -> str:
    u = url.strip()
    if u.startswith("//"):
        u = "https:" + u
    parsed = urllib.parse.urlsplit(u)
    return urllib.parse.urlunsplit(
        (parsed.scheme.lower(), parsed.netloc.lower(), parsed.path, parsed.query, "")
    )


class _WikiSectionParser(HTMLParser):
    """Extracts See Also links, reference list items, and bibliography citations from Wikipedia HTML."""

    def __init__(self, lang: str) -> None:
        super().__init__(convert_charrefs=True)
        self.lang = lang
        self._current_section: str = ""
        self._in_heading = False
        self._heading_parts: list[str] = []

        self._li_depth = 0
        self._li_text_parts: list[str] = []
        self._li_links: list[dict[str, str]] = []

        self._in_a = False
        self._a_href = ""
        self._a_cls = ""
        self._a_title = ""
        self._a_parts: list[str] = []

        self._skip_depth = 0
        self.see_also_links: list[dict[str, str]] = []
        self.ref_items: list[dict[str, Any]] = []
        self.source_items: list[dict[str, Any]] = []
        self.further_items: list[dict[str, Any]] = []
        self.external_items: list[dict[str, Any]] = []

    def _attr(self, attrs: list[tuple[str, str | None]], name: str) -> str:
        for k, v in attrs:
            if k.lower() == name and v is not None:
                return v
        return ""

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        cls = self._attr(attrs, "class")
        if t in ("style", "script", "noscript") or "mw-editsection" in cls or "mw-cite-backlink" in cls:
            self._skip_depth += 1
            return
        if self._skip_depth > 0:
            return

        if t in ("h2", "h3"):
            self._in_heading = True
            self._heading_parts = []
            return

        if t == "li":
            if self._li_depth == 0:
                self._li_text_parts = []
                self._li_links = []
            self._li_depth += 1
            return

        if t == "a" and self._li_depth > 0:
            self._in_a = True
            self._a_href = self._attr(attrs, "href").strip()
            self._a_cls = cls
            self._a_title = self._attr(attrs, "title").strip()
            self._a_parts = []

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if self._skip_depth > 0:
            if t in ("style", "script", "noscript", "span"):
                self._skip_depth = max(0, self._skip_depth - 1)
            return

        if t in ("h2", "h3") and self._in_heading:
            self._in_heading = False
            heading = _norm_section("".join(self._heading_parts))
            if heading in SECTION_KIND_MAP:
                self._current_section = SECTION_KIND_MAP[heading]
            elif t == "h2":
                self._current_section = ""
            return

        if t == "a" and self._in_a:
            self._in_a = False
            label = re.sub(r"\s+", " ", "".join(self._a_parts)).strip()
            if self._a_href:
                self._li_links.append(
                    {
                        "href": self._a_href,
                        "label": label,
                        "title": self._a_title,
                        "cls": self._a_cls,
                    }
                )
            return

        if t == "li" and self._li_depth > 0:
            self._li_depth -= 1
            if self._li_depth == 0:
                self._flush_li()

    def handle_data(self, data: str) -> None:
        if self._skip_depth > 0:
            return
        if self._in_heading:
            self._heading_parts.append(data)
            return
        if self._li_depth > 0:
            self._li_text_parts.append(data)
        if self._in_a:
            self._a_parts.append(data)

    def _flush_li(self) -> None:
        sec = self._current_section
        if not sec:
            return
        text = _clean_citation_text("".join(self._li_text_parts))
        links = list(self._li_links)

        if sec == "see_also":
            for lk in links:
                href = lk["href"]
                if not href.startswith("/wiki/") or "new" in lk["cls"].split():
                    continue
                slug = href[len("/wiki/") :].split("#", 1)[0]
                if not slug or any(slug.lower().startswith(ns) for ns in SKIP_WIKI_NAMESPACES):
                    continue
                url = f"https://{self.lang}.wikipedia.org/wiki/{slug}"
                title = lk["title"] or lk["label"] or urllib.parse.unquote(slug).replace("_", " ")
                self.see_also_links.append({"title": title.strip(), "url": url, "section": "See also"})
            return

        item = {"text": text, "links": links}
        if sec == "references":
            self.ref_items.append(item)
        elif sec == "sources":
            self.source_items.append(item)
        elif sec == "further_reading":
            self.further_items.append(item)
        elif sec == "external_links":
            self.external_items.append(item)


def _extract_best_external_link(item: dict[str, Any]) -> dict[str, Any] | None:
    """From a single citation <li>, pick the best readable external URL (preferring Wayback archive links)."""
    candidates: list[tuple[str, str, bool]] = []
    for lk in item.get("links") or []:
        href = (lk.get("href") or "").strip()
        if href.startswith("//"):
            href = "https:" + href
        if not href.startswith(("http://", "https://")):
            continue
        if _is_blocked_external(href):
            continue
        archived = _is_wayback(href)
        label = (lk.get("label") or "").strip()
        candidates.append((_normalize_url(href), label, archived))

    if not candidates:
        return None

    # Prefer Wayback archive URL when the same reference includes an archived copy.
    wayback = [c for c in candidates if c[2]]
    best_url, best_label, is_archived = wayback[0] if wayback else candidates[0]

    # Build a readable title: prefer the non-archive link's label or citation text over "archived from the original".
    cit_text = (item.get("text") or "").strip()
    title = best_label
    if not title or title.lower() in {"the original", "archived", "pdf", "wayback machine"} or "archived" in title.lower():
        non_wb_labels = [
            lbl
            for _, lbl, arch in candidates
            if not arch and lbl and lbl.lower() not in {"the original", "pdf", "archived"}
        ]
        if non_wb_labels:
            title = non_wb_labels[0]
        elif cit_text:
            title = cit_text[:140].rstrip(" .,;") + ("…" if len(cit_text) > 140 else "")
        else:
            title = best_url

    # Display domain: if Wayback, show the original archived domain for readability.
    display_domain = _domain_of(best_url)
    if is_archived:
        m = re.search(r"/web/\d+/(https?://[^/]+)", best_url)
        if m:
            display_domain = _domain_of(m.group(1))

    is_pdf = best_url.lower().endswith(".pdf") or ".pdf?" in best_url.lower() or "(pdf)" in cit_text.lower()
    return {
        "title": title,
        "url": best_url,
        "domain": display_domain,
        "archived": is_archived,
        "kind": "pdf" if is_pdf else "web",
    }


def _parse_api_url(url: str) -> tuple[str, str, str] | None:
    m = WIKI_URL_RE.match(url.strip())
    if not m:
        return None
    lang = m.group(1).lower()
    raw_title = urllib.parse.unquote(m.group(2))
    api = (
        f"https://{lang}.wikipedia.org/w/api.php?"
        + urllib.parse.urlencode(
            {
                "action": "parse",
                "prop": "text",
                "redirects": "1",
                "format": "json",
                "page": raw_title,
            }
        )
    )
    return api, lang, raw_title.replace("_", " ")


def discover_wikipedia_sources(
    url: str,
    config: dict[str, Any],
    *,
    fetcher: FetcherFn | None = None,
) -> dict[str, Any]:
    """Deterministically discover See Also Wikipedia links, readable reference URLs, and print bibliography."""
    parsed_info = _parse_api_url(url)
    if parsed_info is None:
        raise ValueError(f"Not a Wikipedia article URL: {url}")

    api_url, lang, fallback_title = parsed_info
    src_cfg = config.get("sources") or {}
    timeout_s = float(src_cfg.get("fetch_timeout_seconds", 25))
    max_bytes = int(src_cfg.get("max_fetch_bytes", 5_000_000))
    user_agent = str(src_cfg.get("user_agent", "ReadingFramework/0.1 (personal study tool)"))
    do_fetch = fetcher or default_fetch_url

    raw, _ = do_fetch(api_url, timeout_s, max_bytes, user_agent)
    payload = json.loads(raw.decode("utf-8"))
    if "error" in payload:
        msg = (payload["error"] or {}).get("info") or "Wikipedia API error"
        raise ValueError(f"Wikipedia API error for {fallback_title}: {msg}")

    parse_obj = payload.get("parse") or {}
    page_title = str(parse_obj.get("title") or fallback_title)
    html_text = ""
    text_field = parse_obj.get("text")
    if isinstance(text_field, dict):
        html_text = str(text_field.get("*") or "")
    elif isinstance(text_field, str):
        html_text = text_field

    parser = _WikiSectionParser(lang)
    parser.feed(html_text)
    parser.close()

    seed_norm = _normalize_url(url)
    seen_wiki: set[str] = {seed_norm}
    related_wiki: list[dict[str, str]] = []
    for item in parser.see_also_links:
        u_norm = _normalize_url(item["url"])
        if u_norm in seen_wiki:
            continue
        seen_wiki.add(u_norm)
        related_wiki.append(item)
        if len(related_wiki) >= MAX_RELATED_WIKI:
            break

    seen_ext: set[str] = {seed_norm}
    reference_urls: list[dict[str, Any]] = []
    for bucket in (parser.ref_items, parser.external_items, parser.further_items):
        for item in bucket:
            best = _extract_best_external_link(item)
            if best is None:
                continue
            u_norm = _normalize_url(best["url"])
            if u_norm in seen_ext:
                continue
            seen_ext.add(u_norm)
            reference_urls.append(best)
            if len(reference_urls) >= MAX_REFERENCE_URLS:
                break
        if len(reference_urls) >= MAX_REFERENCE_URLS:
            break

    seen_bib: set[str] = set()
    bibliography: list[str] = []
    for bucket, require_year in (
        (parser.source_items, False),
        (parser.further_items, False),
        (parser.ref_items, True),
    ):
        for item in bucket:
            txt = (item.get("text") or "").strip()
            if len(txt) < 25 or len(txt) > 450:
                continue
            if require_year and not re.search(r"\b(1[5-9]\d{2}|20[0-2]\d)\b", txt):
                continue
            # For References items, focus on book/journal citations (typically contain ISBN, pp., or publisher info)
            if require_year and not re.search(r"\b(ISBN|Press|University|Routledge|Tauris|Books|Studies|Journal|pp?\.)\b", txt):
                continue
            key = re.sub(r"\W+", "", txt.lower())[:80]
            if key in seen_bib:
                continue
            seen_bib.add(key)
            bibliography.append(txt)
            if len(bibliography) >= MAX_BIBLIOGRAPHY:
                break
        if len(bibliography) >= MAX_BIBLIOGRAPHY:
            break

    return {
        "page_title": page_title,
        "related_wiki": related_wiki,
        "reference_urls": reference_urls,
        "bibliography": bibliography,
    }


def discover_for_urls(
    urls: list[str],
    config: dict[str, Any],
    *,
    fetcher: FetcherFn | None = None,
) -> dict[str, Any]:
    """Run deterministic Wikipedia discovery across a list of user URLs, merging & deduplicating results."""
    wiki_urls = [u.strip() for u in urls if u.strip() and WIKI_URL_RE.match(u.strip())]
    seed_norms = {_normalize_url(u) for u in urls if u.strip()}

    seen_wiki = set(seed_norms)
    seen_ext = set(seed_norms)
    seen_bib: set[str] = set()

    related_wiki: list[dict[str, str]] = []
    reference_urls: list[dict[str, Any]] = []
    bibliography: list[str] = []
    warnings: list[str] = []

    if not wiki_urls:
        warnings.append("Paste at least one Wikipedia article URL (e.g. https://en.wikipedia.org/wiki/...) to discover linked sources.")
        return {
            "related_wiki": [],
            "reference_urls": [],
            "bibliography": [],
            "warnings": warnings,
        }

    for u in wiki_urls[:5]:
        try:
            res = discover_wikipedia_sources(u, config, fetcher=fetcher)
        except Exception as exc:
            warnings.append(f"{u}: {exc}")
            continue

        for item in res["related_wiki"]:
            norm = _normalize_url(item["url"])
            if norm not in seen_wiki and len(related_wiki) < MAX_RELATED_WIKI:
                seen_wiki.add(norm)
                related_wiki.append(item)

        for item in res["reference_urls"]:
            norm = _normalize_url(item["url"])
            if norm not in seen_ext and len(reference_urls) < MAX_REFERENCE_URLS:
                seen_ext.add(norm)
                reference_urls.append(item)

        for entry in res["bibliography"]:
            key = re.sub(r"\W+", "", entry.lower())[:80]
            if key not in seen_bib and len(bibliography) < MAX_BIBLIOGRAPHY:
                seen_bib.add(key)
                bibliography.append(entry)

    return {
        "related_wiki": related_wiki,
        "reference_urls": reference_urls,
        "bibliography": bibliography,
        "warnings": warnings,
    }
