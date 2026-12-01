"""Retrieve bounded, page-linked excerpts from a report's local PDF."""

from __future__ import annotations

import re
from collections import Counter
from math import log
from pathlib import Path

from .parse import parse

_WORDS = re.compile(r"[a-z][a-z0-9_-]+|[\u3400-\u9fff]+", re.I)
_STOP = set("what which when where how does about with from those among their these that the and for are was were has have can may this paper study result results".split())
LOOKUP_LABELS = {
    "unavailable": "未找到对应 PDF",
    "unreadable": "PDF 无法读取",
    "no_text": "PDF 缺少可检索文字",
    "no_match": "原文回查未找到新摘录",
    "searched": "已回查 PDF",
    "failed": "原文补查未完成",
}


def _terms(value: str) -> set[str]:
    terms = set(_WORDS.findall(value.casefold())) - _STOP
    short = set()
    for term in terms:
        if "\u3400" <= term[0] <= "\u9fff":
            short.update(term[i:i + 2] for i in range(len(term) - 1))
        else:
            short.add(term)
    return short


def search_hints(value) -> list[str]:
    if not isinstance(value, list):
        return []
    return [term.strip()[:100] for term in value[:12] if isinstance(term, str) and term.strip()]


def lookup(pdf_dir: Path, stem: str | None, question: str, queries: dict[str, str],
           existing: dict, limit: int = 4) -> tuple[str, dict]:
    if not stem:
        return "unavailable", {}
    try:
        paper = parse(pdf_dir / (stem + ".pdf"))
    except FileNotFoundError:
        return "unavailable", {}
    except (ValueError, RuntimeError, OSError):
        return "unreadable", {}
    if not paper.chars:
        return "no_text", {}

    current = {}
    for source in existing.values():
        current.setdefault(source["page"], []).append(" ".join(source["quote"].casefold().split()))
    candidates = []
    seen = set()
    heading = " ".join(paper.title.split()) if paper.title else ""
    for paragraph in paper.paragraphs:
        original = " ".join(paragraph.text.split())
        if len(heading) >= 20 and original.startswith(heading + " "):
            original = original[len(heading):].lstrip()
        for offset in range(0, len(original), 380):
            quote = original[offset:offset + 530]
            normalized = quote.casefold()
            key = (paragraph.page, normalized)
            if len(quote) < 45 or key in seen or any(
                normalized in old for old in current.get(paragraph.page, ())
            ):
                continue
            seen.add(key)
            candidates.append((paragraph.page, paragraph.section, quote, _terms(quote)))
    frequency = Counter(word for _, _, _, words in candidates for word in words)
    question_terms = _terms(question)
    rankings = []
    for label, query in queries.items():
        target = _terms(query)
        ranked = []
        for index, (_, _, _, words) in enumerate(candidates):
            hits = words & target
            if not hits and not words & question_terms:
                continue
            score = sum(2 * log((len(candidates) + 1) / (frequency[word] + 0.5)) for word in hits)
            score += sum(log((len(candidates) + 1) / (frequency[word] + 0.5))
                         for word in words & question_terms)
            ranked.append((score, index))
        rankings.append((label, sorted(ranked, key=lambda item: (-item[0], item[1]))))

    selected = {}
    positions = set()
    for rank in range(limit):
        for label, ranked in rankings:
            if rank >= len(ranked) or len(positions) >= limit:
                continue
            _, index = ranked[rank]
            if index in positions:
                continue
            page, section, quote, words = candidates[index]
            if any(page == candidates[old][0]
                   and len(words & candidates[old][3]) >= 0.8 * len(words | candidates[old][3])
                   for old in positions):
                continue
            positions.add(index)
            selected[f"R{len(selected) + 1}"] = {
                "page": page, "section": section, "quote": quote, "quote_zh": "",
                "origin": "pdf_lookup", "lookup_for": label,
            }
    return ("searched" if selected else "no_match"), selected
