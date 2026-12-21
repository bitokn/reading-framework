"""Offline tests for deterministic Wikipedia source discovery."""

from __future__ import annotations

import json

from reader.config import DEFAULT_CONFIG
from reader.discover import discover_for_urls, discover_wikipedia_sources

SAMPLE_BORDER_HTML = """
<div class="mw-parser-output">
  <h2>See also<span class="mw-editsection">[edit]</span></h2>
  <ul>
    <li><a href="/wiki/Hadda_Agreement" title="Hadda Agreement">Hadda Agreement</a></li>
    <li><a href="/wiki/Winston%27s_Hiccup" title="Winston's Hiccup">Winston's Hiccup</a></li>
    <li><a href="/wiki/Category:Borders_of_Jordan" title="Category:Borders of Jordan">Borders of Jordan</a></li>
    <li><a href="/wiki/File:Map.svg" title="File:Map.svg">Map</a></li>
    <li><a href="/wiki/Red_Link_Page" class="new" title="Red Link Page">Red Link</a></li>
  </ul>

  <h2>References<span class="mw-editsection">[edit]</span></h2>
  <ol class="references">
    <li>
      <span class="mw-cite-backlink">^</span>
      <a href="https://www.nytimes.com/2012/03/06/winstons-hiccup">Frank Jacobs (6 March 2012). "Winston's Hiccup"</a>. The New York Times.
    </li>
    <li>
      <span class="mw-cite-backlink">^ a b</span>
      <a href="https://fall.fsulawrc.com/collection/LimitsinSeas/IBS060.pdf">International Boundary Study No. 60 – Jordan-Saudi Arabia Boundary</a> (PDF),
      <a href="https://web.archive.org/web/20201021000000/https://fall.fsulawrc.com/collection/LimitsinSeas/IBS060.pdf">archived from the original</a> on 21 October 2020.
    </li>
    <li>
      <span class="mw-cite-backlink">^</span>
      Yitzhak Gil-Har (1992). "Delimitation Boundaries: Trans-Jordan and Saudi Arabia". Middle Eastern Studies.
      <a href="https://doi.org/10.1080/00263209208700906">doi:10.1080/00263209208700906</a>.
    </li>
    <li>
      <span class="mw-cite-backlink">^</span>
      Troeller, Gary (2013). The Birth of Saudi Arabia. Routledge. ISBN 978-1-135-16198-9.
      <a href="https://books.google.com/books?id=12345">Google Books</a>.
    </li>
  </ol>

  <h2>Sources<span class="mw-editsection">[edit]</span></h2>
  <ul>
    <li>Baker, Randall (1979). King Husain and the Kingdom of Hejaz. The Oleander Press. ISBN 978-0-900891-48-9.</li>
    <li>Leatherdale, Clive (1983). Britain and Saudi Arabia, 1925-1939: The Imperial Oasis. Psychology Press.</li>
    <li>Wilson, Mary Christina (1990). King Abdullah, Britain and the Making of Jordan. Cambridge University Press.</li>
  </ul>
</div>
"""


def _fake_parse_fetcher(url: str, timeout_s: float, max_bytes: int, user_agent: str) -> tuple[bytes, str]:
    payload = {
        "parse": {
            "title": "Jordan–Saudi Arabia border",
            "text": {"*": SAMPLE_BORDER_HTML},
        }
    }
    return json.dumps(payload).encode("utf-8"), "application/json"


def test_discover_extracts_see_also_filtered_refs_and_bibliography() -> None:
    res = discover_wikipedia_sources(
        "https://en.wikipedia.org/wiki/Jordan%E2%80%93Saudi_Arabia_border",
        DEFAULT_CONFIG,
        fetcher=_fake_parse_fetcher,
    )

    assert res["page_title"] == "Jordan–Saudi Arabia border"

    # See also: valid articles only; Category, File, and redlinks skipped.
    wiki_titles = [w["title"] for w in res["related_wiki"]]
    assert wiki_titles == ["Hadda Agreement", "Winston's Hiccup"]

    # Reference URLs: NYT kept, Wayback PDF preferred over original IBS060 URL, doi.org & books.google filtered out.
    ref_urls = res["reference_urls"]
    assert len(ref_urls) == 2

    nyt = ref_urls[0]
    assert nyt["url"] == "https://www.nytimes.com/2012/03/06/winstons-hiccup"
    assert nyt["archived"] is False
    assert nyt["kind"] == "web"

    ibs = ref_urls[1]
    assert ibs["url"].startswith("https://web.archive.org/web/20201021000000/")
    assert ibs["archived"] is True
    assert ibs["kind"] == "pdf"
    assert "International Boundary Study No. 60" in ibs["title"]
    assert ibs["domain"] == "fall.fsulawrc.com"

    # Bibliography: print books from Sources + book/journal citations from References.
    bib = res["bibliography"]
    assert any("Baker, Randall (1979)" in b for b in bib)
    assert any("Leatherdale, Clive (1983)" in b for b in bib)
    assert any("Wilson, Mary Christina (1990)" in b for b in bib)
    assert any("Troeller, Gary (2013)" in b for b in bib)


def test_discover_for_urls_handles_non_wiki_and_errors_gracefully() -> None:
    res = discover_for_urls(
        ["https://example.com/some-essay"],
        DEFAULT_CONFIG,
        fetcher=_fake_parse_fetcher,
    )
    assert res["related_wiki"] == []
    assert res["reference_urls"] == []
    assert len(res["warnings"]) == 1

    def failing_fetcher(*_args):
        raise RuntimeError("network down")

    res2 = discover_for_urls(
        ["https://en.wikipedia.org/wiki/Jordan%E2%80%93Saudi_Arabia_border"],
        DEFAULT_CONFIG,
        fetcher=failing_fetcher,
    )
    assert res2["related_wiki"] == []
    assert any("network down" in w for w in res2["warnings"])
