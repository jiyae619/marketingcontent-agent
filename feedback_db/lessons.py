"""Changes learned from reviews: suggested, tested, live or undone."""

import json
import sqlite3
import time
from typing import Dict, List, Optional

from .core import _connect


def reviews_to_learn_from() -> List[Dict]:
    """The latest verdict on each event-form post, newest first, with what the model
    wrote and what the judge last said about it."""
    with _connect() as conn:
        rows = conn.execute("""
            SELECT f.generation_id, f.platform, f.verdict, f.original_content, f.final_content,
                   f.marks, r.prose, r.objections,
                   (SELECT json_group_array(category) FROM feedback_flags WHERE event_id = f.id) AS categories
            FROM feedback_events f
            JOIN agreement_rounds r ON r.generation_id = f.generation_id
             AND r.round = (SELECT MAX(round) FROM agreement_rounds WHERE generation_id = f.generation_id)
             AND json_extract(r.prose, '$.free') IS NULL   -- Free text teaches the voice profile
            WHERE f.id = (SELECT MAX(id) FROM feedback_events WHERE generation_id = f.generation_id)
            ORDER BY f.id DESC
        """).fetchall()
    out = []
    for row in rows:
        d = dict(row)
        for k in ("marks", "prose", "objections", "categories"):
            d[k] = json.loads(d[k]) if d[k] else []
        out.append(d)
    return out


def _lesson(row) -> Optional[Dict]:
    if not row:
        return None
    d = dict(row)
    for k in ("examples", "text", "result"):
        d[k] = json.loads(d[k]) if d[k] else None
    return d


def _one_lesson(where: str, args: tuple) -> Optional[Dict]:
    with _connect() as conn:
        return _lesson(conn.execute(f"SELECT * FROM lessons WHERE {where} ORDER BY id DESC LIMIT 1",
                                    args).fetchone())


def get_lesson(lesson_id: int) -> Optional[Dict]:
    return _one_lesson("id = ?", (lesson_id,))


def open_lesson(role: str) -> Optional[Dict]:
    return _one_lesson("role = ? AND status IN ('proposed', 'passed', 'failed')", (role,))


def past_lesson_texts(role: str) -> List[Dict]:
    """Every change ever suggested for a role, whatever became of it."""
    with _connect() as conn:
        return [json.loads(r["text"]) for r in
                conn.execute("SELECT text FROM lessons WHERE role = ?", (role,))]


def current_lesson(role: str) -> Optional[Dict]:
    return _one_lesson("role = ? AND status = 'active'", (role,))


def active_lesson(role: str) -> Dict:
    """{language: text} to add to this model's instructions; {} when there is none."""
    try:
        lesson = current_lesson(role)
    except sqlite3.OperationalError:   # a script run against a database never set up
        return {}
    return lesson["text"] if lesson else {}


def reviews_since_lesson(role: str) -> int:
    with _connect() as conn:
        return conn.execute("""
            SELECT COUNT(DISTINCT f.generation_id) FROM feedback_events f
            JOIN agreement_rounds r ON r.generation_id = f.generation_id
             AND json_extract(r.prose, '$.free') IS NULL
            WHERE f.created_at > COALESCE((SELECT MAX(created_at) FROM lessons WHERE role = ?), 0)
        """, (role,)).fetchone()[0]


def add_lesson(role: str, examples: List[Dict], text: Dict) -> int:
    with _connect() as conn:
        return conn.execute(
            "INSERT INTO lessons (role, status, examples, text, created_at) VALUES (?, 'proposed', ?, ?, ?)",
            (role, json.dumps(examples, ensure_ascii=False), json.dumps(text, ensure_ascii=False),
             time.time())).lastrowid


def set_lesson(lesson_id: int, status: str, result: Optional[Dict]) -> None:
    with _connect() as conn:
        conn.execute("UPDATE lessons SET status = ?, result = ? WHERE id = ?",
                     (status, json.dumps(result, ensure_ascii=False) if result else None, lesson_id))


def activate_lesson(lesson_id: int) -> None:
    with _connect() as conn:
        conn.execute("""UPDATE lessons SET replaces = (SELECT a.id FROM lessons a
                        WHERE a.status = 'active' AND a.role = lessons.role) WHERE id = ?""", (lesson_id,))
        conn.execute("UPDATE lessons SET status = 'retired' WHERE status = 'active' "
                     "AND role = (SELECT role FROM lessons WHERE id = ?)", (lesson_id,))
        conn.execute("UPDATE lessons SET status = 'active' WHERE id = ?", (lesson_id,))


def undo_lesson(lesson_id: int) -> None:
    """Back to the version before this one, or to no lesson at all."""
    with _connect() as conn:
        conn.execute("UPDATE lessons SET status = 'retired' WHERE id = ?", (lesson_id,))
        conn.execute("UPDATE lessons SET status = 'active' "
                     "WHERE id = (SELECT replaces FROM lessons WHERE id = ?)", (lesson_id,))


def lesson_score(key: str, case_id: str) -> Optional[Dict]:
    with _connect() as conn:
        row = conn.execute("SELECT value FROM lesson_scores WHERE key = ? AND case_id = ?",
                           (key, case_id)).fetchone()
    return json.loads(row["value"]) if row else None


def save_lesson_score(key: str, case_id: str, value: Dict) -> None:
    with _connect() as conn:
        conn.execute("INSERT OR REPLACE INTO lesson_scores VALUES (?, ?, ?)",
                     (key, case_id, json.dumps(value, ensure_ascii=False)))
