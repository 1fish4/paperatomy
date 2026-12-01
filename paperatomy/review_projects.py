"""Local review projects and optimistic saves for drafts edited in multiple tabs."""

from __future__ import annotations

import json
import sqlite3
import time
from contextlib import closing
from uuid import uuid4


class ReviewConflict(RuntimeError):
    pass


class ReviewProjects:
    def __init__(self, db):
        self.db = db
        with closing(self._connect()) as conn, conn:
            conn.execute("""
                CREATE TABLE IF NOT EXISTS review_projects (
                    id TEXT PRIMARY KEY,
                    title TEXT NOT NULL,
                    question TEXT NOT NULL,
                    files TEXT NOT NULL,
                    draft TEXT,
                    revision INTEGER NOT NULL,
                    updated REAL NOT NULL,
                    target_words INTEGER
                )
            """)
            if not any(row["name"] == "target_words" for row in conn.execute("PRAGMA table_info(review_projects)")):
                conn.execute("ALTER TABLE review_projects ADD COLUMN target_words INTEGER")

    def _connect(self):
        conn = sqlite3.connect(self.db, timeout=10)
        conn.row_factory = sqlite3.Row
        return conn

    def list(self):
        with closing(self._connect()) as conn:
            return [dict(row) for row in conn.execute(
                "SELECT id, title, question, updated, draft IS NOT NULL AS has_draft "
                "FROM review_projects ORDER BY updated DESC, id"
            )]

    def get(self, project_id):
        with closing(self._connect()) as conn:
            row = conn.execute("SELECT * FROM review_projects WHERE id = ?", (project_id,)).fetchone()
        if row is None:
            raise LookupError("找不到这份综述项目")
        project = dict(row)
        project["files"] = json.loads(project["files"])
        if project["draft"] is not None:
            project["draft"] = json.loads(project["draft"])
        return project

    def save(self, title, question, files, draft, *, project_id=None, revision=None, target_words=None):
        updated = time.time()
        values = (title, question, json.dumps(files, ensure_ascii=False),
                  json.dumps(draft, ensure_ascii=False) if draft is not None else None, updated)
        with closing(self._connect()) as conn, conn:
            if project_id is None:
                project_id, revision = uuid4().hex, 1
                conn.execute("""
                    INSERT INTO review_projects (id, title, question, files, draft, revision, updated, target_words)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """, (project_id, *values[:4], revision, updated, target_words))
            else:
                cursor = conn.execute("""
                    UPDATE review_projects
                    SET title = ?, question = ?, files = ?, draft = ?, updated = ?, target_words = ?,
                        revision = revision + 1
                    WHERE id = ? AND revision = ?
                """, (*values, target_words, project_id, revision))
                if not cursor.rowcount:
                    raise ReviewConflict("项目已在其他标签页更新，请复制当前改动后重新打开项目。")
                revision += 1
        return {"id": project_id, "revision": revision, "updated": updated}


def apply_edits(draft, edits):
    """Allow prose changes while keeping the generated evidence snapshot intact."""
    if edits is None:
        return draft
    if (draft is None or not isinstance(edits, list)
            or len(edits) != len(draft["sections"])):
        raise ValueError("草稿已变化，请重新打开项目")
    sections = []
    for section, edit in zip(draft["sections"], edits):
        if not isinstance(edit, dict):
            raise ValueError("草稿修改格式有误")
        heading, texts = edit.get("heading"), edit.get("paragraphs")
        if (not isinstance(heading, str) or not 1 <= len(heading.strip()) <= 80
                or not isinstance(texts, list) or len(texts) != len(section["paragraphs"])):
            raise ValueError("请输入标题，并保留当前段落数量")
        paragraphs = []
        for paragraph, text in zip(section["paragraphs"], texts):
            if not isinstance(text, str) or not 1 <= len(text.strip()) <= 2400:
                raise ValueError("每段正文需要 1–2400 字")
            text = text.strip()
            paragraphs.append({**paragraph, "text": text, "edited": (
                paragraph.get("edited", False) or text != paragraph["text"])})
        sections.append({"heading": heading.strip(), "paragraphs": paragraphs})
    return {**draft, "sections": sections}
