"""Your approve, edit and reject decisions."""

import difflib
import json
import time
from typing import Dict, List, Optional

from .core import _connect
from .reasons import EDIT_REASONS, VALID_VERDICTS


def is_genuine_content(text: Optional[str]) -> bool:
    """False for content that must never enter voice training: empty/whitespace,
    error strings, or the 'Generating...' placeholder.

    Sentinel-level only — this does NOT catch model refusals or truncated stubs
    (a broader minimum-substance heuristic is a later hardening step).
    """
    if not text or not text.strip():
        return False
    t = text.strip()
    if t.startswith("Error:"):
        return False
    if t.lower() == "generating...":
        return False
    return True


def _normalize_content(text: Optional[str]) -> str:
    """Normalize trailing whitespace / line-endings so a newline-only artifact
    isn't misread as a human edit."""
    if text is None:
        return ""
    lines = text.replace("\r\n", "\n").split("\n")
    return "\n".join(line.rstrip() for line in lines).strip()


def classify_verdict(original: Optional[str], final: str) -> str:
    """approve when `final` matches the generation (normalized), else edit.
    approve when there is no original to compare against."""
    if original is None:
        return "approve"
    return "approve" if _normalize_content(original) == _normalize_content(final) else "edit"


def diff_ops(original: Optional[str], final: Optional[str]) -> Dict:
    """What the human actually changed, computed from text already stored.

    Word-level, not character-level (too noisy on prose) and not line-level (too
    coarse: a one-word fix inside a paragraph would read as a whole-block rewrite).

    `pct_changed` is 1 - SequenceMatcher.ratio(), so it is normalized against length
    and comparable across drafts and platforms. It is the one quality number the
    system can produce with no judge, no rubric and no labelling effort, because it
    is a by-product of work the reviewer is doing anyway.

    Returns {} when there is nothing to compare (a reject has no final_content).
    """
    if original is None or final is None:
        return {}
    a, b = original.split(), final.split()
    sm = difflib.SequenceMatcher(None, a, b, autojunk=False)
    ops = [{"op": tag, "from": " ".join(a[i1:i2]), "to": " ".join(b[j1:j2])}
           for tag, i1, i2, j1, j2 in sm.get_opcodes() if tag != "equal"]
    return {"ops": ops, "n_edits": len(ops),
            "pct_changed": round((1 - sm.ratio()) * 100, 1)}


def log_feedback(*, generation_id: Optional[int], platform: str, verdict: str,
                 original_content: Optional[str] = None,
                 final_content: Optional[str] = None,
                 flag_category: Optional[str] = None,
                 flag_categories: Optional[List[str]] = None,
                 edit_note: Optional[str] = None,
                 marks: Optional[List[Dict]] = None) -> int:
    """Record one human verdict on a generation. Returns the event id.

    approve/edit bump voice_version (they yield content the voice loop learns
    from); reject does not. A flag_category must be in FLAG_TAXONOMY and its
    family is derived. Raises ValueError on an unknown verdict/flag, or on
    non-genuine final_content.
    """
    if verdict not in VALID_VERDICTS:
        raise ValueError(f"unknown verdict: {verdict!r}")
    # One chip or several. Order is preserved because the FIRST is what lands in
    # the legacy flag_category column, and a reviewer's first pick is their
    # primary reason. Duplicates are dropped; the set is what matters.
    cats: List[str] = []
    for c in ([flag_category] if flag_category else []) + list(flag_categories or []):
        if c and c not in cats:
            cats.append(c)
    for c in cats:
        # Validated against EDIT_REASONS, which is a strict superset of
        # FLAG_TAXONOMY with identical families — so every category that was valid
        # before is still valid and still resolves to the same family.
        if c not in EDIT_REASONS:
            raise ValueError(f"unknown flag category: {c!r}")
    for m in marks or []:
        if not (isinstance(m, dict) and isinstance(m.get("quote"), str) and m["quote"].strip()
                and m.get("category") in cats):
            raise ValueError("each marked sentence needs its text and one of the picked reasons")
    flag_category = cats[0] if cats else None
    flag_family = EDIT_REASONS[flag_category] if flag_category else None
    if final_content is not None and not is_genuine_content(final_content):
        raise ValueError("final_content is not genuine content")
    diff = diff_ops(original_content, final_content)
    with _connect() as conn:
        cur = conn.execute(
            """
            INSERT INTO feedback_events
                (generation_id, platform, verdict, flag_category, flag_family,
                 original_content, final_content, created_at,
                 edit_ops, pct_changed, edit_note, marks)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (generation_id, platform, verdict, flag_category, flag_family,
             original_content, final_content, time.time(),
             json.dumps(diff["ops"], ensure_ascii=False) if diff else None,
             diff.get("pct_changed") if diff else None,
             (edit_note or "").strip()[:500] or None,
             json.dumps([{"quote": m["quote"].strip(), "category": m["category"]} for m in marks],
                        ensure_ascii=False) if marks else None),
        )
        event_id = cur.lastrowid
        if cats:
            conn.executemany(
                "INSERT OR IGNORE INTO feedback_flags (event_id, category, family) "
                "VALUES (?, ?, ?)",
                [(event_id, c, EDIT_REASONS[c]) for c in cats],
            )
        if verdict in ("approve", "edit"):
            # Bump the voice counter → cached generations for this platform
            # become stale (their cache_key includes voice_version).
            conn.execute(
                """
                INSERT INTO voice_versions (platform, version) VALUES (?, 1)
                ON CONFLICT(platform) DO UPDATE SET version = version + 1
                """,
                (platform,),
            )
        elif verdict == "reject" and generation_id is not None:
            # Release the cache key. approve/edit invalidate cached content platform-
            # wide via voice_version above; reject had no equivalent, so a rejected
            # generation stayed the cache entry for its brief and was handed straight
            # back the next time you asked for the same thing — the one outcome you
            # had explicitly refused.
            #
            # The row itself stays: the feedback_event references it, and it is the
            # record of what was rejected. Only its role as the cache entry ends.
            # NULLs are distinct in the unique index, so the key is free for a
            # replacement generation to claim.
            conn.execute(
                "UPDATE generations SET cache_key = NULL WHERE id = ?", (generation_id,)
            )
        return event_id
