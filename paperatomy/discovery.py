"""One-hop OpenAlex exploration and local collection reading candidates."""

from __future__ import annotations

import json
import re
import sqlite3
from contextlib import closing
from pathlib import Path
from urllib.parse import quote, urlencode

from .refnet import OpenAlex, _norm

BASE = "https://api.openalex.org/works"
FIELDS = ("id,doi,display_name,publication_year,primary_location,abstract_inverted_index,"
          "referenced_works,related_works")
ACCESS_FIELDS = FIELDS + ",open_access,best_oa_location,locations"
READING_STATUS = ("unread", "reading", "read")


def work_id(value) -> str:
    value = str(value or "").removeprefix("https://openalex.org/").upper()
    return value if re.fullmatch(r"W[0-9]{1,20}", value) else ""


def _ids(work: dict, field: str) -> list[str]:
    return list(dict.fromkeys(identifier for value in (work.get(field) or [])
                              if (identifier := work_id(value))))


def _summary(work: dict) -> dict:
    abstract = work.get("abstract_inverted_index") or {}
    tokens = {position: token for token, positions in abstract.items() for position in positions
              if isinstance(position, int) and 0 <= position < 500 and isinstance(token, str)}
    source = (work.get("primary_location") or {}).get("source") or {}
    return {
        "id": work_id(work.get("id")), "title": str(work.get("display_name") or "")[:600],
        "year": work.get("publication_year"), "venue": str(source.get("display_name") or "")[:160],
        "abstract": " ".join(tokens[position] for position in sorted(tokens)),
    }


def fetch_work(identifier: str, api=None, *, access=False) -> dict:
    identifier = work_id(identifier)
    if not identifier:
        raise ValueError("此论文缺少有效的 OpenAlex 标识")
    api = api or OpenAlex()
    work = api._fetch(f"{BASE}/{identifier}?{urlencode({'select': ACCESS_FIELDS if access else FIELDS})}")
    if not work or work_id(work.get("id")) != identifier:
        raise LookupError("暂时无法读取此论文的 OpenAlex 记录")
    return work


def _work_by_doi(doi, api):
    if re.fullmatch(r"10\.\d{4,9}/[^\s<>]{1,250}", doi):
        row = api._fetch(f"{BASE}/doi:{quote(doi, safe='/')}?{urlencode({'select': ACCESS_FIELDS})}")
        if row and work_id(row.get("id")):
            return row
    return None


def _crossref_title_doi(title, normalized, year, api) -> str:
    query = urlencode({"query.bibliographic": title, "rows": 12, "select": "DOI,title,published"})
    result = api._fetch(f"https://api.crossref.org/works?{query}")
    if result is None:
        raise LookupError("OpenAlex 和 Crossref 的题名检索暂不可用")
    matches = set()
    for item in (result.get("message") or {}).get("items") or []:
        names = item.get("title") or []
        dates = (item.get("published") or {}).get("date-parts") or []
        date = dates[0] if dates else []
        if year is not None and (not date or date[0] != year):
            continue
        if any(isinstance(name, str) and _norm(name) == normalized for name in names):
            doi = str(item.get("DOI") or "").strip().lower()
            if doi:
                matches.add(doi)
    if len(matches) != 1:
        raise LookupError("没有找到可唯一核对的论文记录，可用原文标题继续检索")
    return matches.pop()


def find_reference(identifier=None, doi=None, title=None, year=None, *, api=None) -> dict:
    """Resolve one cited work before offering any of its download locations."""
    if identifier:
        return fetch_work(identifier, api, access=True)
    api = api or OpenAlex()
    doi = str(doi or "").strip().lower().removeprefix("https://doi.org/")
    if (row := _work_by_doi(doi, api)) is not None:
        return row
    title = title.strip()[:600] if isinstance(title, str) else ""
    normalized = _norm(title)
    if not normalized:
        raise LookupError("缺少可用的 DOI 或原文标题")
    filters = {"search": title, "per_page": 12, "select": "id,display_name,publication_year"}
    year = year if type(year) is int and 1400 <= year <= 2200 else None
    if year is not None:
        filters["filter"] = f"publication_year:{year}"
    result = api._fetch(f"{BASE}?{urlencode(filters)}")
    if result is None:
        resolved_doi = _crossref_title_doi(title, normalized, year, api)
        if (row := _work_by_doi(resolved_doi, api)) is not None:
            return row
        raise LookupError("已核对 DOI，暂时无法读取该论文的开放全文记录")
    matches = {work_id(row.get("id")) for row in result.get("results", [])
               if _norm(row.get("display_name") or "") == normalized
               and (year is None or row.get("publication_year") == year)}
    matches.discard("")
    if len(matches) != 1:
        raise LookupError("没有找到可唯一核对的论文记录，可用原文标题继续检索")
    return fetch_work(matches.pop(), api, access=True)


def expand_work(identifier: str, api=None) -> dict:
    api = api or OpenAlex()
    seed = fetch_work(identifier, api)
    identifier = work_id(seed["id"])
    refs = _ids(seed, "referenced_works")
    related = [item for item in _ids(seed, "related_works") if item != identifier]
    selected = list(dict.fromkeys(refs[:12] + related[:24]))
    warnings = []

    def listing(filter_value, count, label):
        query = urlencode({"filter": filter_value, "per_page": count, "select": FIELDS})
        data = api._fetch(f"{BASE}?{query}")
        if data is None:
            warnings.append(label)
        return (data or {}).get("results") or []

    adjacent = (listing("openalex:" + "|".join(selected), len(selected), "参考或相似论文")
                if selected else [])
    known = {work_id(item.get("id")): item for item in adjacent}
    incoming = [item for item in listing("cites:" + identifier, 12, "后续引用")
                if work_id(item.get("id")) and work_id(item.get("id")) != identifier]
    direct_ids = set(refs) | {work_id(item.get("id")) for item in incoming}
    shared = []
    for item in related:
        if item in direct_ids or item not in known:
            continue
        count = len(set(refs).intersection(_ids(known[item], "referenced_works")))
        if count:
            shared.append({**_summary(known[item]), "shared": count})
    shared.sort(key=lambda row: (-row["shared"], row["title"]))
    return {
        "seed": _summary(seed),
        "references": [_summary(known[ref]) for ref in refs if ref in known][:12],
        "cited_by": [_summary(item) for item in incoming],
        "similar": shared[:10], "unavailable": warnings,
    }


class ReadingCandidates:
    def __init__(self, db: Path):
        self.db = db
        with closing(sqlite3.connect(db)) as conn, conn:
            conn.execute("""
                CREATE TABLE IF NOT EXISTS reading_candidates (
                    collection TEXT NOT NULL,
                    work_id TEXT NOT NULL,
                    payload TEXT NOT NULL,
                    PRIMARY KEY (collection, work_id)
                )
            """)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS reading_work_state (
                    work_id TEXT PRIMARY KEY,
                    status TEXT NOT NULL DEFAULT 'unread',
                    local_pdf TEXT NOT NULL DEFAULT '',
                    download_source TEXT NOT NULL DEFAULT ''
                )
            """)

    def save(self, item: dict, collection: str, *, pdf=None) -> None:
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute("""
                INSERT INTO reading_candidates VALUES (?, ?, ?)
                ON CONFLICT(collection, work_id) DO UPDATE SET payload = excluded.payload
            """, (collection, item["id"], json.dumps(item, ensure_ascii=False)))
            if pdf is not None:
                self.write_pdf(conn, item["id"], *pdf)

    def list(self) -> list[dict]:
        with closing(sqlite3.connect(self.db)) as conn:
            return [{**json.loads(payload), "collection": collection, "reading_status": status or "unread",
                     "local_pdf": pdf or "", "download_source": source or ""}
                    for collection, payload, status, pdf, source in conn.execute("""
                        SELECT collection, payload, status, local_pdf, download_source
                        FROM reading_candidates LEFT JOIN reading_work_state USING (work_id)
                        ORDER BY reading_candidates.rowid DESC
                    """)]

    def get(self, identifier: str) -> dict:
        identifier = work_id(identifier)
        if not identifier:
            raise ValueError("论文标识无效")
        with closing(sqlite3.connect(self.db)) as conn:
            row = conn.execute("""
                SELECT payload, local_pdf, download_source FROM reading_candidates
                LEFT JOIN reading_work_state USING (work_id)
                WHERE work_id = ? ORDER BY reading_candidates.rowid DESC LIMIT 1
            """, (identifier,)).fetchone()
        if row is None:
            raise LookupError("请先把论文加入待读列表")
        payload, pdf, source = row
        return {**json.loads(payload), "local_pdf": pdf or "", "download_source": source or ""}

    def update_access(self, item: dict) -> None:
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute("UPDATE reading_candidates SET payload = ? WHERE work_id = ?",
                         (json.dumps(item, ensure_ascii=False), item["id"]))

    def set_status(self, identifier: str, status: str) -> None:
        if status not in READING_STATUS:
            raise ValueError("请选择待读、在读或已读")
        self.get(identifier)
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute("""
                INSERT INTO reading_work_state (work_id, status) VALUES (?, ?)
                ON CONFLICT(work_id) DO UPDATE SET status = excluded.status
            """, (work_id(identifier), status))

    def record_pdf(self, identifier: str, name: str, source: str) -> None:
        with closing(sqlite3.connect(self.db)) as conn, conn:
            self.write_pdf(conn, identifier, name, source)

    @staticmethod
    def write_pdf(conn, identifier: str, name: str, source: str) -> None:
        conn.execute("""
            INSERT INTO reading_work_state (work_id, local_pdf, download_source) VALUES (?, ?, ?)
            ON CONFLICT(work_id) DO UPDATE
            SET local_pdf = excluded.local_pdf, download_source = excluded.download_source
        """, (identifier, name, source))
