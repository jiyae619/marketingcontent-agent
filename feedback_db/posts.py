"""Generated posts and their writer/judge rounds."""

import hashlib
import json
import time
from typing import Dict, List, Optional

from .core import _connect


def log_generation(*, platform: str, original_input: str, generated_content: str,
                   link_url: str = "", has_image: bool = False,
                   eval_score: Optional[float] = None,
                   eval_detail: str = "",
                   model: Optional[str] = None,
                   prompt_version: Optional[str] = None,
                   voice_version: Optional[int] = None,
                   cache_key: Optional[str] = None) -> int:
    """Record a generation. Returns the row id (use as generation_id for copies).

    Provenance (model, prompt_version, voice_version) attributes the row; cache_key
    makes the row double as its own cache entry (see generation_by_cache_key).
    """
    with _connect() as conn:
        cur = conn.execute(
            """
            INSERT INTO generations
                (platform, original_input, generated_content,
                 link_url, has_image, eval_score, eval_detail, created_at,
                 model, prompt_version, voice_version, cache_key)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (platform, original_input, generated_content,
             link_url, 1 if has_image else 0,
             eval_score, eval_detail, time.time(),
             model, prompt_version, voice_version, cache_key),
        )
        return cur.lastrowid


def get_generation(generation_id: int) -> Optional[Dict]:
    """Fetch a generation row by id, or None."""
    with _connect() as conn:
        row = conn.execute(
            "SELECT * FROM generations WHERE id = ?", (generation_id,)
        ).fetchone()
        return dict(row) if row else None


def update_generation_content(generation_id: int, content: str,
                              eval_score: float, eval_detail: str) -> None:
    """Replace a draft the human has not seen yet (a rewrite inside the agreement
    loop). Earlier versions stay in agreement_rounds."""
    with _connect() as conn:
        conn.execute("UPDATE generations SET generated_content = ?, eval_score = ?, "
                     "eval_detail = ? WHERE id = ?",
                     (content, eval_score, eval_detail, generation_id))


def has_feedback(generation_id: int) -> bool:
    with _connect() as conn:
        return conn.execute("SELECT 1 FROM feedback_events WHERE generation_id = ? LIMIT 1",
                            (generation_id,)).fetchone() is not None


def make_cache_key(platform: str, user_input: str, link_url: str,
                   has_image: bool, voice_ver: int,
                   model: str, prompt_version: str) -> str:
    """Deterministic hash used as the cache lookup key.

    `model` and `prompt_version` are part of the key because they are part of what
    produced the text. Without them the key described only the INPUT, so the same
    brief requested from a second generator returned the first generator's cached
    output under the second one's name — a silent A/B failure, and the cached row
    still carried the original model, so the mislabelling was invisible in the DB
    too. Both are required, not optional with a default: a default would let a
    caller reintroduce the collision by omission, which is how it got here.

    `model` must be the RESOLVED model id (e.g. "gemma3:4b"), never the registry
    key — a key of None resolves to the env default, and two keys can resolve to
    the same model.
    """
    raw = json.dumps([platform, user_input, link_url, int(has_image), voice_ver,
                      model, prompt_version],
                     ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(raw.encode()).hexdigest()


def generation_by_cache_key(cache_key: str) -> Optional[Dict]:
    """Return the generation row that IS this cache entry, or None.

    The cache is not a separate content copy: a generation is logged with its
    cache_key (see log_generation), so a hit returns a real generation — content,
    id, and provenance — and an approval linked to cached content can never be
    orphaned. Supersedes the old cache_get/cache_set + generation_cache table.
    """
    with _connect() as conn:
        row = conn.execute(
            "SELECT * FROM generations WHERE cache_key = ?", (cache_key,)
        ).fetchone()
        return dict(row) if row else None


def add_agreement_round(generation_id: int, round_no: int, prose: Dict, content: str,
                        removed: Optional[List[str]] = None) -> None:
    with _connect() as conn:
        conn.execute("INSERT INTO agreement_rounds (generation_id, round, prose, content, "
                     "removed, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                     (generation_id, round_no, json.dumps(prose, ensure_ascii=False), content,
                      json.dumps(removed or [], ensure_ascii=False), time.time()))


def finish_agreement_round(generation_id: int, round_no: int, *, verdict: str,
                           objections: List[Dict], judge_model: str, prose: Dict,
                           content: str, removed: List[str]) -> None:
    with _connect() as conn:
        conn.execute("UPDATE agreement_rounds SET verdict = ?, objections = ?, judge_model = ?, "
                     "prose = ?, content = ?, removed = ?, judged_at = ? "
                     "WHERE generation_id = ? AND round = ?",
                     (verdict, json.dumps(objections, ensure_ascii=False), judge_model,
                      json.dumps(prose, ensure_ascii=False), content,
                      json.dumps(removed, ensure_ascii=False), time.time(),
                      generation_id, round_no))


def latest_agreement_round(generation_id: int) -> Optional[Dict]:
    with _connect() as conn:
        row = conn.execute("SELECT r.*, g.platform FROM agreement_rounds r "
                           "JOIN generations g ON g.id = r.generation_id WHERE r.generation_id = ? "
                           "ORDER BY r.round DESC LIMIT 1", (generation_id,)).fetchone()
    if not row:
        return None
    d = dict(row)
    for k in ("prose", "objections", "removed"):
        d[k] = json.loads(d[k]) if d[k] else []
    return d


def agreement_rounds(generation_id: int) -> List[Dict]:
    """Every round of a post, first to last, with what the judge objected to in each."""
    with _connect() as conn:
        rows = conn.execute("SELECT round, prose, objections FROM agreement_rounds "
                            "WHERE generation_id = ? ORDER BY round", (generation_id,)).fetchall()
    return [{"round": r["round"], "prose": json.loads(r["prose"]),
             "objections": json.loads(r["objections"]) if r["objections"] else []} for r in rows]
