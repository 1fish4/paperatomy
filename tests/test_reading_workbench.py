import json
import socket
import sqlite3
from contextlib import contextmanager
from http.client import HTTPConnection
from threading import Thread
from urllib.parse import parse_qs, urlsplit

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

    def download(urls, landing, alternatives):
        assert landing == loc["landing_page_url"]
        assert alternatives == [landing]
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
    assert reading_pdf.access_summary(closed) == {
        "status": "not_indexed", "landing": "", "pdf_urls": [], "landing_urls": [],
    }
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


def _document(text):
    with fitz.open() as document:
        document.new_page().insert_text((72, 72), text)
        return document.tobytes()


def test_cited_work_is_resolved_by_doi_or_unique_normalized_title():
    work = {"id": "https://openalex.org/W321", "display_name": "Practical scheduling: a study",
            "publication_year": 2022, "doi": "https://doi.org/10.1234/fixture"}

    class Source:
        ambiguous = False
        limited = False

        def _fetch(self, url):
            parsed = urlsplit(url)
            if parsed.path.endswith("/doi:10.1234/fixture") or parsed.path.endswith("/W321"):
                return work
            query = parse_qs(parsed.query)
            if parsed.hostname == "api.crossref.org":
                assert query["query.bibliographic"] == ["Practical Scheduling – a Study"]
                return {"message": {"items": [{"DOI": "10.1234/fixture", "title": [work["display_name"]],
                                              "published": {"date-parts": [[2022]]}}]}}
            if self.limited:
                return None
            assert query["search"] == ["Practical Scheduling – a Study"]
            assert query["filter"] == ["publication_year:2022"]
            alternatives = [{**work, "id": "https://openalex.org/W900",
                             "display_name": "Practical scheduling: an extended study"}]
            if self.ambiguous:
                alternatives.append({**work, "id": "https://openalex.org/W901"})
            return {"results": [*alternatives, work]}

    source = Source()
    assert discovery.find_reference(doi=work["doi"], api=source) == work
    assert discovery.find_reference(title="Practical Scheduling – a Study", year=2022, api=source) == work
    source.limited = True
    assert discovery.find_reference(title="Practical Scheduling – a Study", year=2022, api=source) == work
    source.limited = False
    source.ambiguous = True
    with pytest.raises(LookupError, match="唯一"):
        discovery.find_reference(title="Practical Scheduling – a Study", year=2022, api=source)


def test_discovery_download_saves_the_pdf_and_collection_together(tmp_path, monkeypatch):
    landing = "https://publisher.example/article"
    url = "https://publisher.example/article.pdf"
    work = {"id": "https://openalex.org/W321", "display_name": "Indexed reference",
            "publication_year": 2024, "open_access": {"is_oa": True},
            "best_oa_location": {"is_oa": True, "landing_page_url": landing, "pdf_url": url}}
    monkeypatch.setattr(discovery, "find_reference", lambda *args: work)
    monkeypatch.setattr(discovery, "fetch_work", lambda identifier, *, access: work)
    attempts = []
    blob = _document("Checked public PDF")

    def download(pdf_urls, primary, alternatives):
        attempts.append(pdf_urls)
        assert pdf_urls == [url] and primary == landing and alternatives == [landing]
        if len(attempts) == 1:
            raise reading_pdf.PDFUnavailable("测试下载失败")
        return blob, "publisher.example"

    monkeypatch.setattr(reading_pdf, "download_public_pdf", download)
    with workbench(tmp_path) as (state, call):
        name = "source.json"
        (state.out_dir / name).write_text('{"paper_title":"Source paper"}', encoding="utf-8")
        state.query_reports()
        state.set_collection(name, "研究合集")
        path = "/api/discovery-pdf"
        assert call(path, {"action": "check"}, "https://elsewhere.example")[0] == 403
        status, checked = call(path, {"action": "check", "report": name, "title": "Reference"})
        assert status == 200 and checked["downloadable"] and checked["collection"] == "研究合集"
        assert not state.reading.list() and not checked["local"]
        request = {"action": "download", "work": checked["id"], "report": name}
        assert call(path, request)[0] == 502
        assert not state.reading.list() and not list(state.pdf_dir.glob("*.pdf"))
        status, downloaded = call(path, request)
        assert status == 200 and downloaded["collection"] == "研究合集"
        assert call("/api/reading-pdf?work=W321") == (200, blob)
        assert call(path, {**request, "collection": "另一个合集"})[0] == 200
        assert set(item["collection"] for item in state.reading.list()) == {"研究合集", "另一个合集"}
        assert len(attempts) == 2 and not state.tasks


def test_replace_and_detach_keep_files_and_archive_only_the_linked_report(tmp_path, monkeypatch):
    first, second = _document("Wrong study"), _document("Correct study")
    with workbench(tmp_path) as (state, call):
        state.reading.save({"id": "W456", "title": "Correct study"}, "待读")
        url = "/api/reading-pdf?work=W456"
        status, data = call(url, first)
        assert status == 200
        old = data["file"]
        report = state.out_dir / "openalex-W456.json"
        report.write_text('{"paper_title":"Wrong study"}', encoding="utf-8")
        report.with_suffix(".md").write_text("archived text", encoding="utf-8")
        replacement = url + "&previous=" + old + "&name=correct.pdf"
        assert call(replacement, b"<html>invalid</html>")[0] == 400
        assert call(url) == (200, first) and report.is_file()
        assert call(url, second)[0] == 400

        def failed_write(*args):
            raise sqlite3.OperationalError("simulated write failure")

        with monkeypatch.context() as patch:
            patch.setattr(state.reading, "write_pdf", failed_write)
            assert call(replacement, second)[0] == 500
            assert call(url) == (200, first) and report.is_file()
            assert list(state.pdf_dir.glob("*.pdf")) == [state.pdf_dir / old]
            assert not state.trash_list()

        status, data = call(replacement, second)
        assert status == 200 and data["file"] != old
        assert call(url) == (200, second)
        assert (state.pdf_dir / old).read_bytes() == first and not report.exists()
        assert state.trash_list() == [{"file": report.name, "count": 1}]
        item = call("/api/reports")[1]["reading"][0]
        assert "matching_report" not in item
        assert item["download_source"] == "本机导入 · correct.pdf"
        assert call("/api/start?work=W456&file=" + old, {})[0] == 400
        assert call(replacement, first)[0] == 400
        assert call("/api/reading-action", {
            "action": "detach", "previous": data["file"], "work": "W456",
        })[0] == 200
        assert call(url)[0] == 404
        assert (state.pdf_dir / data["file"]).read_bytes() == second
        assert state.restore_report(report.name) == 2
        assert report.read_text(encoding="utf-8") == '{"paper_title":"Wrong study"}'


def test_download_falls_back_to_indexed_repository_and_its_pdf_button(monkeypatch):
    publisher = "https://publisher.example/a"
    repo = "https://repo.example/record/a"
    link = "https://repo.example/files/a"
    pdf = _document("Public repository version")
    attempted = []

    def fetch(url, deadline, referrer=""):
        attempted.append(url)
        if url == publisher:
            raise reading_pdf.PDFUnavailable("全文来源返回 HTTP 403")
        if url == repo:
            return False, b'<a href="/files/a" aria-label="Download PDF">Download PDF</a>', repo
        assert url == link
        return True, pdf, link

    monkeypatch.setattr(reading_pdf, "_fetch_candidate", fetch)
    assert reading_pdf.download_public_pdf([], publisher, [publisher, repo]) == (pdf, "repo.example")
    assert attempted == [publisher, repo, link]


def test_download_tunnels_to_validated_ip_when_direct_connection_fails(monkeypatch):
    from time import monotonic

    calls = []

    class TLS:
        def wrap_socket(self, raw, *, server_hostname):
            calls.append(server_hostname)
            return raw

    class Socket:
        def settimeout(self, value):
            assert value > 0

    def direct(*args, **kwargs):
        raise TimeoutError

    result = Socket()
    monkeypatch.setattr(reading_pdf, "_public_addresses", lambda host: ["8.8.8.8"])
    monkeypatch.setattr(reading_pdf, "proxy_bypass", lambda host: False)
    monkeypatch.setattr(reading_pdf, "getproxies", lambda: {"https": "http://proxy.example:8080"})
    monkeypatch.setattr(reading_pdf.ssl, "create_default_context", TLS)
    monkeypatch.setattr(socket, "create_connection", direct)

    def proxy(configuration, address, timeout):
        calls.append((configuration.hostname, address))
        return result

    monkeypatch.setattr(reading_pdf, "_proxy_socket", proxy)
    assert reading_pdf._open_https("repo.example", monotonic() + 10) is result
    assert calls == [("proxy.example", "8.8.8.8"), "repo.example"]
