"""Tests for source ingestion: HTML cleaning, local uploads, Wikipedia API parsing, and SSRF guard."""

from __future__ import annotations

import json

import pytest

from reader.config import DEFAULT_CONFIG
from reader.ingest import (
    _validate_public_url,
    extract_html,
    extract_uploaded_file,
    fetch_url_source,
)


def test_extract_html_strips_scripts_and_nav() -> None:
    html = """
    <html>
      <head><title>The Hanseatic League</title><style>body{color:red}</style></head>
      <body>
        <nav>Home | Menu | Login</nav>
        <article>
          <h1>Rise of the Hansa</h1>
          <p>Lübeck became the queen of the Baltic trade.</p>
          <script>alert('bad')</script>
          <h2>Guilds and Kontors</h2>
          <p>Merchants built enclaves from London to Novgorod.</p>
        </article>
        <footer>Copyright 2026</footer>
      </body>
    </html>
    """
    title, text = extract_html(html)
    assert title == "The Hanseatic League"
    assert "Lübeck became the queen" in text
    assert "## Guilds and Kontors" in text
    assert "Home | Menu" not in text
    assert "alert('bad')" not in text
    assert "Copyright 2026" not in text


def test_extract_uploaded_markdown_and_unsupported_ext() -> None:
    src = extract_uploaded_file("bronze-age.md", b"# Bronze Age Collapse\n\nCities fell around 1177 BCE.\n")
    assert src.title == "Bronze Age Collapse"
    assert src.kind == "upload"
    assert "1177 BCE" in src.content

    with pytest.raises(ValueError, match="Unsupported file type"):
        extract_uploaded_file("archive.zip", b"PK\x03\x04")


def test_fetch_wikipedia_uses_action_api_and_trims_references() -> None:
    seen_urls: list[str] = []

    def fake_fetcher(url: str, timeout_s: float, max_bytes: int, user_agent: str) -> tuple[bytes, str]:
        seen_urls.append(url)
        payload = {
            "query": {
                "pages": {
                    "42": {
                        "title": "Late Bronze Age collapse",
                        "extract": (
                            "The Late Bronze Age collapse was a transition in the Aegean and Near East.\n\n"
                            "== Background ==\n"
                            "Palace economies were deeply interconnected across the eastern Mediterranean.\n"
                            + ("Details of copper and tin trade routes. " * 25)
                            + "\n\n== References ==\nCline, Eric H. (2014)."
                        ),
                    }
                }
            }
        }
        return json.dumps(payload).encode("utf-8"), "application/json"

    src = fetch_url_source(
        "https://en.wikipedia.org/wiki/Late_Bronze_Age_collapse",
        DEFAULT_CONFIG,
        fetcher=fake_fetcher,
    )
    assert len(seen_urls) == 1
    assert "en.wikipedia.org/w/api.php" in seen_urls[0]
    assert src.kind == "wikipedia"
    assert src.title == "Late Bronze Age collapse"
    assert "## Background" in src.content
    assert "Cline, Eric H." not in src.content


def test_validate_public_url_blocks_metadata_and_loopback() -> None:
    with pytest.raises(ValueError):
        _validate_public_url("http://169.254.169.254/latest/meta-data/")
    with pytest.raises(ValueError):
        _validate_public_url("http://127.0.0.1:8090/")
    with pytest.raises(ValueError):
        _validate_public_url("http://metadata.google.internal/computeMetadata/v1/")
    with pytest.raises(ValueError):
        _validate_public_url("file:///etc/passwd")
