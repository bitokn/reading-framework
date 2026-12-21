"""Tests for HTTP server security (Tailscale fail-closed, Host, CSRF) and end-to-end API flow."""

from __future__ import annotations

import base64
import http.client
import json
import threading
import time
from typing import Any

import pytest

from reader.config import Workspace
from reader.pipeline import BookOutline, ChapterPlan
from reader.serve import create_server, run_serve


def _http_req(
    port: int,
    path: str,
    *,
    method: str = "GET",
    headers: dict[str, str] | None = None,
    body: dict[str, Any] | None = None,
) -> tuple[int, dict[str, Any] | str]:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req_headers: dict[str, str] = {}
    if body is not None:
        req_headers["Content-Type"] = "application/json"
    if headers:
        req_headers.update(headers)
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        conn.request(method, path, body=data, headers=req_headers)
        resp = conn.getresponse()
        raw = resp.read().decode("utf-8")
        ctype = resp.getheader("Content-Type") or ""
        if "application/json" in ctype:
            return resp.status, json.loads(raw)
        return resp.status, raw
    finally:
        conn.close()


def test_run_serve_fails_closed_without_allowed_logins(workspace: Workspace, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("READER_TAILSCALE_ALLOWED_LOGINS", raising=False)
    with pytest.raises(ValueError, match="READER_TAILSCALE_ALLOWED_LOGINS"):
        run_serve(workspace, port=0, base_url="https://reader.example.ts.net:10000")


def test_tailscale_login_host_and_csrf_checks(workspace: Workspace) -> None:
    srv = create_server(
        workspace,
        port=0,
        base_url="https://reader.example.ts.net:10000",
        allowed_logins=frozenset({"reader@example.com"}),
        quiet=True,
    )
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        # /healthz works without Tailscale login header.
        status, body = _http_req(port, "/healthz")
        assert status == 200
        assert body == {"status": "ok"}

        # Missing Tailscale-User-Login -> 403.
        status, _ = _http_req(port, "/api/books")
        assert status == 403

        # Wrong Tailscale-User-Login -> 403.
        status, _ = _http_req(port, "/api/books", headers={"Tailscale-User-Login": "stranger@example.com"})
        assert status == 403

        # Allowed Tailscale-User-Login -> 200.
        status, body = _http_req(port, "/api/books", headers={"Tailscale-User-Login": "Reader@example.com"})
        assert status == 200
        assert isinstance(body, dict) and body["books"] == []

        # POST without X-Reader-Token -> 403.
        status, _ = _http_req(
            port,
            "/api/books",
            method="POST",
            headers={"Tailscale-User-Login": "reader@example.com"},
            body={"topic_title": "Test", "urls": ["https://en.wikipedia.org/wiki/Rome"]},
        )
        assert status == 403

        # Bad Host header -> 403.
        status, _ = _http_req(
            port,
            "/healthz",
            headers={"Host": "evil.example.com"},
        )
        assert status == 403
    finally:
        srv.shutdown()
        srv.server_close()


def test_create_upload_generate_and_save_progress_flow(workspace: Workspace) -> None:
    def fake_json(prompt, config, schema, **kwargs):
        return (
            BookOutline(
                title="Byzantium at the Crossroads",
                subtitle="A Brief History of Constantinople",
                introduction="A city between two seas held the eastern empire together.",
                chapters=[
                    ChapterPlan(
                        number=1,
                        title="Walls of Theodosius",
                        guiding_question="How did stone and diplomacy keep invaders out?",
                        key_beats=["Triple walls", "Greek fire"],
                        source_ids=["src-01"],
                        continuity_note="End with the Fourth Crusade's shadow.",
                    )
                ],
            ),
            "gemini-helium",
        )

    def fake_text(prompt, config, **kwargs):
        tag = kwargs.get("tag", "chapter")
        return f"Engaging narrative prose for {tag}.", "gemini-helium"

    srv = create_server(
        workspace,
        port=0,
        quiet=True,
        json_caller=fake_json,
        text_caller=fake_text,
    )
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        file_b64 = base64.b64encode(b"# Constantinople\n\nFounded by Constantine in 330 CE.").decode("ascii")
        status, created = _http_req(
            port,
            "/api/books",
            method="POST",
            headers={"X-Reader-Token": srv.reader_token},
            body={
                "topic_title": "Constantinople",
                "topic_notes": "Focus on survival and institutions",
                "files": [{"name": "constantinople.md", "content_base64": file_b64}],
                "start_generate": True,
            },
        )
        assert status == 201
        assert isinstance(created, dict)
        slug = created["meta"]["slug"]
        assert created["started"] is True

        # Wait briefly for background thread with fake callers to finish.
        detail: dict[str, Any] = {}
        for _ in range(50):
            st, data = _http_req(port, f"/api/books/{slug}")
            assert st == 200 and isinstance(data, dict)
            detail = data
            if detail["meta"]["status"] == "ready":
                break
            time.sleep(0.05)

        assert detail["meta"]["status"] == "ready"
        assert detail["meta"]["title"] == "Byzantium at the Crossroads"
        assert [s["id"] for s in detail["sections"]] == ["intro", "ch-01", "closing"]

        # Read chapter 1 via API.
        st, ch_data = _http_req(port, f"/api/books/{slug}/section/ch-01")
        assert st == 200 and isinstance(ch_data, dict)
        assert "chapter-01" in ch_data["markdown"]

        # Save reading progress and verify persistence.
        st, prog = _http_req(
            port,
            f"/api/books/{slug}/progress",
            method="POST",
            headers={"X-Reader-Token": srv.reader_token},
            body={"chapter_index": 1, "scroll_ratio": 0.42},
        )
        assert st == 200 and isinstance(prog, dict)
        assert prog["progress"]["chapter_index"] == 1
        assert prog["progress"]["scroll_ratio"] == 0.42

        # Reader HTML page renders with injected slug & token.
        st, html = _http_req(port, f"/books/{slug}")
        assert st == 200 and isinstance(html, str)
        assert "window.READER_BOOT=" in html
        assert slug in html
    finally:
        srv.shutdown()
        srv.server_close()


def test_discover_endpoint_and_bibliography_storage(workspace: Workspace) -> None:
    def fake_fetcher(url: str, timeout_s: float, max_bytes: int, user_agent: str) -> tuple[bytes, str]:
        html = (
            '<h2>See also</h2><ul><li><a href="/wiki/Hadda_Agreement" title="Hadda Agreement">Hadda Agreement</a></li></ul>'
            '<h2>Sources</h2><ul><li>Wilson, Mary Christina (1990). King Abdullah, Britain and the Making of Jordan. Cambridge University Press.</li></ul>'
        )
        return json.dumps({"parse": {"title": "Jordan–Saudi Arabia border", "text": {"*": html}}}).encode("utf-8"), "application/json"

    srv = create_server(workspace, port=0, quiet=True, url_fetcher=fake_fetcher)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        # GET /api/discover is not supported -> 404.
        st, _ = _http_req(port, "/api/discover")
        assert st == 404

        # Missing CSRF token -> 403.
        st, _ = _http_req(
            port,
            "/api/discover",
            method="POST",
            body={"urls": ["https://en.wikipedia.org/wiki/Jordan%E2%80%93Saudi_Arabia_border"]},
        )
        assert st == 403

        # Valid request returns discovered links and bibliography.
        st, data = _http_req(
            port,
            "/api/discover",
            method="POST",
            headers={"X-Reader-Token": srv.reader_token},
            body={"urls": "https://en.wikipedia.org/wiki/Jordan%E2%80%93Saudi_Arabia_border"},
        )
        assert st == 200 and isinstance(data, dict)
        assert len(data["related_wiki"]) == 1
        assert data["related_wiki"][0]["title"] == "Hadda Agreement"
        assert len(data["bibliography"]) == 1

        # Creating a book with bibliography persists it in meta.json.
        st, created = _http_req(
            port,
            "/api/books",
            method="POST",
            headers={"X-Reader-Token": srv.reader_token},
            body={
                "topic_title": "Jordan-Saudi Border",
                "urls": [
                    "https://en.wikipedia.org/wiki/Jordan%E2%80%93Saudi_Arabia_border",
                    data["related_wiki"][0]["url"],
                ],
                "bibliography": data["bibliography"],
                "start_generate": False,
            },
        )
        assert st == 201 and isinstance(created, dict)
        assert len(created["meta"]["sources"]) == 2
        assert created["meta"]["bibliography"] == data["bibliography"]
    finally:
        srv.shutdown()
        srv.server_close()
