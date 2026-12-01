import json
import socket
from contextlib import contextmanager
from http.client import HTTPConnection
from threading import Thread

import fitz
import pytest

from paperatomy import discovery, discovery_translation, reading_pdf, serve
from paperatomy.llm import LLMConfig


@contextmanager
def workbench(tmp_path):
    class Handler(serve._Handler):
        workbench = True
        cfg = LLMConfig(api_key="fixture")

    Handler.state = serve._State(tmp_path)
    with serve.ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        Handler.port = server.server_port
        origin = f"http://127.0.0.1:{Handler.port}"
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()

        def call(path, payload=None, request_origin=origin):
            connection = HTTPConnection("127.0.0.1", Handler.port, timeout=5)
            try:
                raw = isinstance(payload, bytes)
                connection.request("GET" if payload is None else "POST", path,
                                   payload if raw or payload is None else json.dumps(payload),
                                   {"Origin": request_origin,
                                    "Content-Type": "application/pdf" if raw else "application/json"})
                response = connection.getresponse()
                body = response.read()
                if response.getheader("Content-Type").startswith("application/json"):
                    body = json.loads(body)
                return response.status, body
            finally:
                connection.close()

        try:
            yield Handler.state, call
        finally:
            server.shutdown()
            thread.join(timeout=5)


def test_candidate_translation_batches_persist_only_valid_results(tmp_path, monkeypatch):
    calls = []

    def title_model(messages, cfg):
        titles = json.loads(messages[-1]["content"])["titles"]
        calls.append(titles)
        return json.dumps({"translations": {"1": "机器翻译评估", "2": "Still in English"}})

    def abstract_model(text, cfg):
        calls.append(text)
        return "本文比较两种翻译评价指标。"

    monkeypatch.setattr(discovery_translation, "chat", title_model)
    monkeypatch.setattr(discovery_translation, "translate_text", abstract_model)
    path = "/api/discovery-translation"
    body = {"kind": "title", "texts": ["Translation metrics", "评估指标", "Other title", "Translation metrics"]}
    with workbench(tmp_path) as (state, call):
        assert call(path, body, "https://other.example")[0] == 403
        assert call(path, {**body, "texts": ["Too many"] * 13})[0] == 400
        assert call(path, body)[1]["translations"] == ["机器翻译评估", "评估指标", "", "机器翻译评估"]
        assert calls == [{"1": "Translation metrics", "2": "Other title"}]
        abstract = {"kind": "abstract", "text": "We compare two translation metrics."}
        assert call(path, abstract)[1]["translation"] == "本文比较两种翻译评价指标。"
        state.discovery_translations = discovery_translation.DiscoveryTranslations(state.db_path)
        assert call(path, {**body, "texts": body["texts"][:2]})[1]["translations"][0] == "机器翻译评估"
        assert call(path, abstract)[0] == 200
        assert len(calls) == 2


def test_reading_status_and_pdf_reuse_the_same_work_across_collections(tmp_path, monkeypatch):
    loc = {"is_oa": True, "landing_page_url": "https://papers.example/work",
           "pdf_url": "https://papers.example/work.pdf"}
    work = {"id": "https://openalex.org/W123", "display_name": "Fixture paper",
            "open_access": {"is_oa": True}, "best_oa_location": loc}
    monkeypatch.setattr(discovery, "fetch_work", lambda identifier, *, access: work)
    with fitz.open() as document:
        page = document.new_page()
        for row in range(10):
            page.insert_text((72, 90 + 16 * row), "The paper compares two scheduling algorithms across ten workloads.")
        blob = document.tobytes()
    downloads = []

    def download(urls, landing):
        assert landing == loc["landing_page_url"]
        downloads.extend(urls)
        return blob, "papers.example"

    monkeypatch.setattr(reading_pdf, "download_public_pdf", download)
    path = "/api/reading-action"
    with workbench(tmp_path) as (state, call):
        initial = {"id": "W123", "title": "Fixture paper"}
        state.reading.save(initial, "待读")
        assert call("/api/reports")[1]["reading"][0]["reading_status"] == "unread"
        operation = {"work": "W123", "action": "status", "status": "reading"}
        assert call(path, operation, "https://other.example")[0] == 403
        assert call(path, operation)[0] == 200
        assert call(path, {**operation, "action": "check"})[0] == 200
        assert call("/api/reading", {"collection": "对比", "work": "W123"})[0] == 200
        records = call("/api/reports")[1]["reading"]
        assert len(records) == 2 and all(item["reading_status"] == "reading" for item in records)
        assert all(item["access"]["direct_pdf"] for item in records)
        operation["action"] = "download"
        assert call(path, operation)[1]["file"] == "openalex-W123.pdf"
        assert call(path, operation)[1]["file"] == "openalex-W123.pdf"
        assert downloads == [loc["pdf_url"]]
        assert state.tasks == {} and state.running is None
        assert call("/api/reading-pdf?work=W123") == (200, blob)
        assert call(path, {**operation, "action": "prepare"})[1]["detect"]["suggest"]
        assert state.tasks == {}
        (state.out_dir / "openalex-W123.json").write_text('{"paper_title":"Different title"}', encoding="utf-8")
        assert call("/api/reports")[1]["reading"][0]["matching_report"] == "openalex-W123.json"

        state.reading.save({"id": "W456", "title": "Manually downloaded"}, "待读")
        upload = "/api/reading-pdf?work=W456"
        assert call(upload, blob, "https://other.example")[0] == 403
        assert call(upload, b"<html>download page</html>")[0] == 400
        assert call(upload)[0] == 404
        assert call(upload, blob)[1]["file"] == "openalex-W456.pdf"
        assert call(upload) == (200, blob)
        assert state.reading.get("W456")["download_source"] == "本机导入"
        assert state.tasks == {}


def test_download_uses_only_open_locations_and_rejects_nonpublic_addresses(monkeypatch):
    closed = {"open_access": {"is_oa": False}, "locations": [
        {"is_oa": False, "pdf_url": "https://publisher.example/subscriber.pdf"}
    ]}
    assert reading_pdf.access_summary(closed) == {"status": "not_indexed", "landing": "", "pdf_urls": []}
    with pytest.raises(reading_pdf.PDFUnavailable, match="未提供"):
        reading_pdf.download_public_pdf([])
    monkeypatch.setattr(socket, "getaddrinfo", lambda *args, **kwargs: [
        (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("192.168.0.12", 443))
    ])
    with pytest.raises(reading_pdf.PDFUnavailable, match="非公开"):
        reading_pdf._public_addresses("publisher.example")


def test_download_follows_pdf_declared_on_landing_page(monkeypatch):
    landing = "https://publisher.example/article/a1"
    bogus = "https://publisher.example/broken.pdf"
    actual = "https://publisher.example/files/a1.pdf"
    with fitz.open() as document:
        document.new_page()
        blob = document.tobytes()
    calls = []

    def fetch(url, deadline, referrer=""):
        calls.append((url, referrer))
        if url == bogus:
            raise reading_pdf.PDFUnavailable("全文来源返回 HTTP 403")
        if url == landing:
            return False, b'<meta name="citation_pdf_url" content="/files/a1.pdf">', landing
        assert url == actual
        return True, blob, actual

    monkeypatch.setattr(reading_pdf, "_fetch_candidate", fetch)
    assert reading_pdf.download_public_pdf([bogus], landing) == (blob, "publisher.example")
    assert calls == [(bogus, landing), (landing, landing), (actual, landing)]


def test_login_page_download_failure_keeps_browser_import_as_fallback(monkeypatch):
    landing = "https://publisher.example/article/a2"
    monkeypatch.setattr(reading_pdf, "_fetch_candidate",
                        lambda *args: (False, b'<a href="/login">Sign in</a>', landing))
    with pytest.raises(reading_pdf.PDFUnavailable, match="导入已下载 PDF"):
        reading_pdf.download_public_pdf([], landing)
