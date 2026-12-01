import json

import fitz

from paperatomy import conclusions, review_draft
from paperatomy.evidence_lookup import lookup
from paperatomy.llm import LLMConfig, LLMError


ORIGINAL = "We compare the scheduler against Earliest Deadline First (EDF) under peak load."


def _pdf(path):
    with fitz.open() as doc:
        doc.new_page().insert_text((72, 72), "The proposed scheduling policy reduces dropped tasks.")
        doc.new_page().insert_text((72, 72), ORIGINAL)
        doc.save(path)


def _items():
    report = {"findings": [{"block_id": "result", "evidence": [
        {"page": 1, "verified": True, "quote": "The proposed policy reduces dropped tasks."},
    ]}]}
    return [("a.json", None, report), ("b.json", "b", {})]


def test_pdf_lookup_reads_original_and_distinguishes_unavailable_inputs(tmp_path):
    _pdf(tmp_path / "a.pdf")
    with fitz.open() as doc:
        doc.new_page()
        doc.save(tmp_path / "blank.pdf")
    (tmp_path / "broken.pdf").write_bytes(b"bad PDF")
    calls = (tmp_path, "a", "基线是什么", {"baseline": "Earliest Deadline First"}, {})
    status, evidence = lookup(*calls)
    assert status == "searched"
    assert evidence["R1"]["page"] == 2
    assert evidence["R1"]["quote"] == ORIGINAL
    assert lookup(*calls[:-1], evidence) == ("no_match", {})
    for name, reason in [("blank", "no_text"), ("broken", "unreadable"), ("gone", "unavailable")]:
        assert lookup(tmp_path, name, "EDF", {"baseline": "EDF"}, {}) == (reason, {})


def test_conclusions_fill_only_missing_fields_and_keep_first_answer_on_failure(tmp_path, monkeypatch):
    _pdf(tmp_path / "b.pdf")
    calls = []

    def fake_chat(messages, cfg):
        prompt = json.loads(messages[-1]["content"])
        calls.append(prompt)
        if "locked" not in prompt:
            return json.dumps({"papers": [
                {"paper": 1, "claim": {"text": "首轮结论", "refs": ["E1"]}},
                {"paper": 2, "baseline": {"text": "", "refs": [], "search": ["EDF"]}},
            ]})
        assert prompt["locked"][0]["claim"] == "首轮结论"
        assert not any(key.startswith("R") for key in prompt["papers"][0]["evidence"])
        evidence = prompt["papers"][1]["evidence"]
        ref = next(key for key, item in evidence.items() if item["quote"] == ORIGINAL)
        if len(calls) > 2:
            raise LLMError("provider error")
        return json.dumps({"papers": [
            {"paper": 1, "claim": {"text": "不应覆盖", "refs": ["E1"]},
             "baseline": {"text": "借用他篇", "refs": [ref]}},
            {"paper": 2, "baseline": {"text": "EDF", "refs": [ref]},
             "metric": {"text": "不存在的证据", "refs": ["R99"]}},
        ]})

    monkeypatch.setattr(conclusions, "chat", fake_chat)
    result = conclusions.compare_conclusions("两篇用什么基线？", _items(), LLMConfig(), tmp_path)
    a, b = result["papers"]
    assert a["cells"]["claim"]["text"] == "首轮结论"
    assert a["lookup"] == "unavailable" and not a["cells"]["baseline"]["text"]
    assert b["cells"]["baseline"]["text"] == "EDF"
    assert b["cells"]["baseline"]["evidence"][0]["origin"] == "pdf_lookup"
    assert not b["cells"]["metric"]["text"] and result["relations"][0]["status"] == "证据不足"
    result = conclusions.compare_conclusions("两篇用什么基线？", _items(), LLMConfig(), tmp_path)
    assert result["papers"][0]["cells"]["claim"]["text"] == "首轮结论"
    assert result["papers"][1]["lookup"] == "failed"


def test_review_adds_uncovered_paper_with_pdf_citation(tmp_path, monkeypatch):
    _pdf(tmp_path / "b.pdf")

    def fake_chat(messages, cfg):
        prompt = json.loads(messages[-1]["content"])
        refs = ["P1E1"]
        if "previous" in prompt:
            assert prompt["previous"][0]["paragraphs"][0]["refs"] == refs
            ref = next(key for key, item in prompt["evidence"].items() if item["quote"] == ORIGINAL)
            assert ref.startswith("P2R")
            refs.append(ref)
        return json.dumps({
            "sections": [{"heading": "对照设置", "paragraphs": [{"text": "草稿", "refs": refs}]}],
            "followups": [{"paper": 2, "search": ["Earliest Deadline First"]}],
        })

    monkeypatch.setattr(review_draft, "chat", fake_chat)
    result = review_draft.draft_review("讨论对照调度方案", _items(), LLMConfig(), tmp_path)
    assert all(item["used"] for item in result["papers"])
    source = next(item for item in result["evidence"].values() if item["paper"] == 2)
    assert source["page"] == 2 and source["quote"] == ORIGINAL
    assert "第 2 页。原文（PDF 回查）" in result["markdown"]
