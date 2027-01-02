"""Scores from the judge."""

import json
import time
from typing import Dict, List, Optional

from .core import _connect


JUDGE_TERMINAL = ("graded", "abstained")


def claim_judge_result(*, generation_id: Optional[int], platform: str,
                       judge_model: str) -> tuple:
    """Reserve a judge_results row BEFORE the judge runs. Returns (row_id, prior_status).

    This is the whole point of the status column: work that has been dispatched is
    recorded, so a judge that dies mid-flight leaves a `pending` row instead of
    silence. Without it, 45 of 49 eligible generations went unjudged and nothing in
    the system could tell you.

    prior_status is None for a fresh claim, otherwise the status already on the row.
    A caller seeing a terminal status should skip — that is what makes a re-run free.
    """
    now = time.time()
    with _connect() as conn:
        conn.execute(
            """
            INSERT INTO judge_results
                (generation_id, platform, judge_model, status, created_at, updated_at)
            VALUES (?, ?, ?, 'pending', ?, ?)
            ON CONFLICT(generation_id, judge_model) DO NOTHING
            """,
            (generation_id, platform, judge_model, now, now),
        )
        row = conn.execute(
            "SELECT id, status, created_at FROM judge_results "
            "WHERE generation_id IS ? AND judge_model = ?",
            (generation_id, judge_model),
        ).fetchone()
        if row is None:                       # NULL generation_id: no unique match
            cur = conn.execute(
                """
                INSERT INTO judge_results
                    (generation_id, platform, judge_model, status, created_at, updated_at)
                VALUES (?, ?, ?, 'pending', ?, ?)
                """,
                (generation_id, platform, judge_model, now, now),
            )
            return cur.lastrowid, None
        prior = None if row["created_at"] == now else row["status"]
        return row["id"], prior


def finish_judge_result(row_id: int, status: str, *, overall: Optional[int] = None,
                        safety_pass: Optional[bool] = None,
                        scores: Optional[Dict] = None,
                        summary: Optional[str] = None) -> None:
    """Complete a claimed row. `status` is one of graded / abstained / failed.

    An UPDATE of an existing row rather than an append, so retrying a judge cannot
    duplicate the verdict — the old plain INSERT had no unique key and appended.
    """
    if status not in ("graded", "abstained", "failed"):
        raise ValueError(f"invalid judge status: {status}")
    with _connect() as conn:
        conn.execute(
            """
            UPDATE judge_results
               SET status = ?, overall = ?, safety_pass = ?, scores = ?,
                   summary = ?, updated_at = ?
             WHERE id = ?
            """,
            (status, overall,
             None if safety_pass is None else (1 if safety_pass else 0),
             json.dumps(scores) if scores is not None else None,
             summary, time.time(), row_id),
        )


def stuck_judge_results(older_than_s: float = 300.0) -> List[Dict]:
    """Claimed rows that never finished — the recovery queue.

    A `pending` row older than one judge run means the thread died. These are
    re-drivable; before the status column they were simply lost.
    """
    cutoff = time.time() - older_than_s
    with _connect() as conn:
        return [dict(r) for r in conn.execute(
            "SELECT id, generation_id, platform, judge_model, created_at "
            "FROM judge_results WHERE status = 'pending' AND created_at < ? "
            "ORDER BY created_at",
            (cutoff,),
        )]


def log_judge_result(*, generation_id: Optional[int], platform: str, judge_model: str,
                     overall: Optional[int] = None, safety_pass: Optional[bool] = None,
                     scores: Optional[Dict] = None, summary: Optional[str] = None) -> int:
    """Persist one machine judge verdict, linked to its generation. Returns row id.

    Distinct from log_feedback (human verdicts) — this records what the LLM judge
    graded. `scores` is the per-category dict (stored as JSON); `summary` is the
    judge's overall rationale.

    One-shot convenience: claim + finish('graded'). Prefer the pair directly when the
    judge call sits between them, so a crash leaves a `pending` row rather than
    nothing. Written as an upsert because (generation_id, judge_model) is now unique —
    the old plain INSERT would raise on a re-judge instead of replacing the verdict.
    """
    row_id, _prior = claim_judge_result(generation_id=generation_id, platform=platform,
                                        judge_model=judge_model)
    finish_judge_result(row_id, "graded", overall=overall, safety_pass=safety_pass,
                        scores=scores, summary=summary)
    return row_id


def get_judge_result(generation_id: int) -> Optional[Dict]:
    """Latest machine judge verdict for a generation, or None. `scores` parsed from JSON.

    Carries `status`, so a caller can tell a real grade from a judge that declined,
    failed, or is still running. Existing consumers gate on `overall != null`, which
    stays correct: only a 'graded' row has scores.
    """
    with _connect() as conn:
        row = conn.execute(
            "SELECT * FROM judge_results WHERE generation_id = ? "
            "ORDER BY COALESCE(updated_at, created_at) DESC LIMIT 1",
            (generation_id,),
        ).fetchone()
        if not row:
            return None
        d = dict(row)
        if d.get("scores"):
            try:
                d["scores"] = json.loads(d["scores"])
            except Exception:
                pass
        return d


def judge_vs_human() -> Dict:
    """How often the judge's final answer matched the reviewer's first one.

    An edit whose only reasons are voice counts as the human accepting the post:
    tone never blocks, so the judge was not asked to stop it.
    """
    with _connect() as conn:
        rows = conn.execute("""
            SELECT r.verdict AS judge, f.verdict AS human,
                   EXISTS (SELECT 1 FROM feedback_flags x
                           WHERE x.event_id = f.id AND x.family = 'grounding') AS facts_wrong
            FROM agreement_rounds r
            JOIN feedback_events f ON f.id = (SELECT MIN(id) FROM feedback_events
                                              WHERE generation_id = r.generation_id)
            WHERE r.verdict IS NOT NULL
              AND r.round = (SELECT MAX(round) FROM agreement_rounds
                             WHERE generation_id = r.generation_id)
        """).fetchall()
    out = {"reviews": len(rows), "same": 0, "judge_missed": 0, "judge_too_strict": 0}
    for r in rows:
        human_ok = r["human"] == "approve" or (r["human"] == "edit" and not r["facts_wrong"])
        judge_ok = r["judge"] == "agreed"
        out["same" if human_ok == judge_ok else
            "judge_missed" if judge_ok else "judge_too_strict"] += 1
    return out
