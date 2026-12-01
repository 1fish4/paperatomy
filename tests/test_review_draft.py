import json
import sqlite3
from http.client import HTTPConnection
from threading import Thread

from paperatomy import review_draft, serve
from paperatomy.llm import LLMConfig, LLMError
from paperatomy.review_projects import ReviewProjects


def test_review_workbench_keeps_only_supported_paragraphs(tmp_path, monkeypatch):
    state = serve._State(tmp_path)
    files = ["Paper A with spaces.json", "第二篇.json", "Missing evidence.json"]
    for index, file in enumerate(files, 1):
        data = {"paper_title": f"Paper {index}", "findings": [{"block_id": "result", "evidence": [
            {"page": index, "verified": index < 3, "quote": f"Original evidence {index}.",
             "quote_zh": "可核对的译文"},
        ]}]}
        (state.out_dir / file).write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    used = []

    def fake_chat(messages, cfg):
        request = json.loads(messages[-1]["content"])
        if "instruction" in request:
            assert request["instruction"] == "精简"
            assert request["current"] == "段落待改"
            assert [row["page"] for row in request["evidence"]] == [1, 2]
            return json.dumps({"text": "两文评估条件不同。"})
        if request["question"] == "模拟模型失败":
            raise LLMError("连接失败")
        assert list(request["evidence"]) == ["P1E1", "P2E1"]
        assert len(request["papers"]) == 3
        used.append(request["question"])
        return json.dumps({"sections": [{"heading": "方法与条件", "paragraphs": [
            {"text": "两篇论文采用不同的评估条件。", "refs": ["P1E1", "P2E1", "P1E1"]},
            {"text": "伪造证据", "refs": ["P1E1", "P3E2"]},
            {"text": "无引用段落", "refs": []},
        ]}]})

    monkeypatch.setattr(review_draft, "chat", fake_chat)

    class Handler(serve._Handler):
        workbench = True
        workbench_html = serve._read_workbench()
        cfg = LLMConfig(api_key="fixture")

    Handler.state = state
    with serve.ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        Handler.port = server.server_port
        origin = f"http://127.0.0.1:{Handler.port}"
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()

        def call(path, data=None, origin_header=origin):
            connection = HTTPConnection("127.0.0.1", Handler.port, timeout=4)
            try:
                connection.request("POST" if data is not None else "GET", path,
                                   json.dumps(data) if data is not None else None,
                                   {"Origin": origin_header, "Content-Type": "application/json"})
                response = connection.getresponse()
                return response.status, response.read().decode("utf-8")
            finally:
                connection.close()

        try:
            assert 'href="/review"' in call("/")[1]
            assert "导出 Markdown" in call("/review")[1]
            body = {"files": files, "question": " 评估条件如何影响对比？ "}
            assert call("/api/review", body, "https://other.example")[0] == 403
            assert call("/api/review", {**body, "files": [files[0], files[0]]})[0] == 400
            assert call("/api/review", {**body, "files": [files[0], "../bad.json"]})[0] == 400
            status, raw = call("/api/review", body)
            result = json.loads(raw)
            assert status == 200 and result["ok"]
            assert used == ["评估条件如何影响对比？"]
            assert result["sections"][0]["paragraphs"][0]["refs"] == ["P1E1", "P2E1"]
            assert len(result["sections"][0]["paragraphs"]) == 1
            assert result["papers"][2]["evidence_count"] == 0 and not result["papers"][2]["used"]
            assert result["evidence"]["P2E1"]["page"] == 2
            assert "[^P2E1]: Paper 2，第 2 页" in result["markdown"]
            assert "伪造证据" not in result["markdown"] and "无引用段落" not in result["markdown"]

            projects_url = "/api/review-projects"
            assert json.loads(call(projects_url)[1])["projects"] == []
            settings = {"title": "测试综述", "question": body["question"].strip(), "files": files}
            assert call(projects_url, settings, "https://other.example")[0] == 403
            status, raw = call(projects_url, settings)
            created = json.loads(raw)
            assert status == 200 and created["draft"] is None
            identity = {"project": created["id"], "revision": created["revision"]}
            assert call("/api/review", {**body, **identity, "question": "未保存的问题"})[0] == 400
            status, raw = call("/api/review", {**body, **identity})
            generated = json.loads(raw)
            assert status == 200 and generated["revision"] == 2
            page = projects_url + "?id=" + created["id"]
            identity["revision"] = generated["revision"]
            status, raw = call("/api/review-rewrite", {
                **identity, "section": 0, "paragraph": 0, "text": "段落待改", "instruction": "精简",
            })
            assert status == 200 and json.loads(raw)["text"] == "两文评估条件不同。"
            assert json.loads(call(page)[1])["project"]["revision"] == 2

            settings["question"] = "模拟模型失败"
            edits = [{"heading": "修改后的标题", "paragraphs": ["两文评估条件不同。"],
                      "refs": ["伪造证据"]}]
            status, raw = call(projects_url, {**settings, **identity, "edits": edits})
            saved = json.loads(raw)
            assert status == 200 and saved["revision"] == 3
            assert call(projects_url, {**settings, **identity, "edits": edits})[0] == 409
            identity["revision"] = 3
            assert call("/api/review", {**settings, **identity})[0] == 502
            reopened = ReviewProjects(state.db_path).get(created["id"])
            assert reopened == json.loads(call(page)[1])["project"]
            assert reopened["question"] == "模拟模型失败" and reopened["revision"] == 3
            assert reopened["draft"]["question"] == body["question"].strip()
            assert reopened["draft"]["word_count"] == 8
            paragraph = reopened["draft"]["sections"][0]["paragraphs"][0]
            assert paragraph["edited"] and paragraph["text"] == "两文评估条件不同。"
            assert paragraph["refs"] == ["P1E1", "P2E1"]
            assert "两文评估条件不同。（" not in reopened["draft"]["markdown"]
            assert "已编辑，请核对引用" in reopened["draft"]["markdown"]
            assert "伪造证据" not in reopened["draft"]["markdown"]
            assert json.loads(call(projects_url)[1])["projects"][0]["has_draft"]
            assert call(projects_url, {**settings, "target_words": 8001})[0] == 400
            status, raw = call(projects_url, {**settings, "target_words": 4500})
            assert status == 200
            saved_id = json.loads(raw)["id"]
            assert ReviewProjects(state.db_path).get(saved_id)["target_words"] == 4500
            assert call("/api/review", {**settings, "project": saved_id, "revision": 1,
                                         "target_words": 3000})[0] == 400
        finally:
            server.shutdown()
            thread.join(timeout=5)


def test_long_review_adds_only_new_grounded_paragraphs_until_near_target(monkeypatch):
    findings = [{"block_id": "result", "evidence": [
        {"page": 1, "verified": True, "quote": "Measured scheduling evidence."},
    ]}]
    items = [("a.json", None, {"findings": findings}), ("b.json", None, {"findings": findings})]
    calls = []

    def fake_chat(messages, cfg):
        request = json.loads(messages[-1]["content"])
        calls.append(request)
        if "expansion" in request:
            assert request["expansion"][0]["heading"] == "方法比较"
            assert 500 < request["target_words"] <= 2400
            paragraphs = [
                {"text": "差" * 800, "refs": ["P2E1"]},
                {"text": "限" * 400, "refs": ["P2E1"]},
                {"text": "余" * 800, "refs": ["P2E1"]},
            ]
        else:
            assert request["target_words"] == 3000
            paragraphs = [{"text": word * 1000, "refs": ["P1E1"]} for word in "甲乙丙"]
        return json.dumps({"sections": [{"heading": "方法比较", "paragraphs": paragraphs}]})

    monkeypatch.setattr(review_draft, "chat", fake_chat)
    result = review_draft.draft_review("比较实验", items, LLMConfig(), target_words=4500)
    assert result["target_words"] == 4500 and result["word_count"] == 4200
    assert len(calls) == 2
    assert len(result["sections"][0]["paragraphs"]) == 5
    assert set(result["evidence"]) == {"P1E1", "P2E1"}
    assert all(paper["used"] for paper in result["papers"])


def test_regular_review_counts_only_body_and_keeps_valid_draft_if_expansion_fails(monkeypatch):
    items = [("example.json", None, {"findings": [{"evidence": [
        {"page": 1, "verified": True, "quote": "F1 score at the threshold 0.95."},
    ]}]})]

    def fake_chat(messages, cfg):
        request = json.loads(messages[-1]["content"])
        if "expansion" in request:
            raise LLMError("additional generation unavailable")
        assert request["target_words"] == 1000
        return json.dumps({"sections": [{"heading": "小标题不计数", "paragraphs": [
            {"text": "比较 F1 与 0.95。", "refs": ["P1E1"]},
        ]}]})

    monkeypatch.setattr(review_draft, "chat", fake_chat)
    result = review_draft.draft_review("问题不计数", items, LLMConfig(), target_words=1000)
    assert result["word_count"] == 5 and result["target_words"] == 1000
    assert "[^P1E1]" in result["markdown"]


def test_existing_review_database_is_migrated_without_losing_drafts(tmp_path):
    db = tmp_path / "legacy.db"
    with sqlite3.connect(db) as connection:
        connection.execute("""
            CREATE TABLE review_projects (id TEXT PRIMARY KEY, title TEXT, question TEXT,
                files TEXT, draft TEXT, revision INTEGER, updated REAL)
        """)
        connection.execute("INSERT INTO review_projects VALUES (?, ?, ?, ?, ?, ?, ?)",
                           ("legacy", "title", "question", "[]", '{"question":"question"}', 2, 3))
    store = ReviewProjects(db)
    project = store.get("legacy")
    assert project["target_words"] is None and project["draft"]["question"] == "question"
    store.save("title", "question", [], project["draft"], project_id="legacy", revision=2, target_words=2000)
    assert store.get("legacy")["target_words"] == 2000
