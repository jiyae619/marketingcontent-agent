"""What the voice profile is built from, and its saved versions."""

import time
from typing import Dict, List, Optional

from .core import _connect


def voice_version(platform: str) -> int:
    """Current voice version for a platform (0 = no copies yet)."""
    with _connect() as conn:
        row = conn.execute(
            "SELECT version FROM voice_versions WHERE platform = ?", (platform,)
        ).fetchone()
        return row["version"] if row else 0


def copy_count(platform: str) -> int:
    """Count of approvals+edits for a platform.

    Named `copy_count` for continuity; drives the voice-synthesis staleness rule
    and trigger. Reads feedback_events (the canonical stream) — NOT the retired
    `copies` table — so it keeps growing after writes to `copies` stopped. This
    repoint is load-bearing: leaving it on `copies` would freeze the counter and
    silently stall voice synthesis.
    """
    with _connect() as conn:
        row = conn.execute(
            "SELECT COUNT(*) FROM feedback_events "
            "WHERE platform = ? AND verdict IN ('approve','edit')",
            (platform,),
        ).fetchone()
        return row[0] if row else 0


def get_voice_profile(platform: str) -> Optional[str]:
    """Return the active (latest) synthesized style if it exists and is fresh.

    Re-synthesize (return None) once 3+ new approvals/edits arrived since the
    active version was built — same staleness rule as before, now sourced from
    feedback_events via copy_count.
    """
    with _connect() as conn:
        row = conn.execute(
            """
            SELECT style_text, based_on FROM voice_profile_versions
            WHERE platform = ?
            ORDER BY version DESC
            LIMIT 1
            """,
            (platform,),
        ).fetchone()
        if not row:
            return None
        current = copy_count(platform)
        if current - row["based_on"] >= 3:
            return None
        return row["style_text"]


def save_voice_profile(platform: str, style_text: str,
                       based_on: Optional[int] = None) -> None:
    """Append a new voice-profile version (never overwrites — prior versions stay
    inspectable). The latest version becomes the active one.

    `based_on` defaults to the platform's copy count (the learning-loop source).
    Pass it explicitly when the profile is seeded from something else — e.g. real
    published posts — so the recorded provenance matches reality.
    """
    with _connect() as conn:
        row = conn.execute(
            "SELECT COALESCE(MAX(version), 0) AS v FROM voice_profile_versions "
            "WHERE platform = ?",
            (platform,),
        ).fetchone()
        next_version = row["v"] + 1
        conn.execute(
            """
            INSERT INTO voice_profile_versions
                (platform, version, style_text, based_on, created_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (platform, next_version, style_text,
             copy_count(platform) if based_on is None else based_on, time.time()),
        )
        # A new voice profile changes what generation produces, so cached rows for
        # this platform are stale. cache_key embeds the voice_versions counter, so
        # bumping it here is what actually invalidates them — without this, seeding
        # a profile silently keeps serving content written in the old voice.
        conn.execute(
            """
            INSERT INTO voice_versions (platform, version) VALUES (?, 1)
            ON CONFLICT(platform) DO UPDATE SET version = version + 1
            """,
            (platform,),
        )


def voice_profile_history(platform: str, limit: int = 5) -> List[Dict]:
    """Newest-first profile versions for a platform.

    get_voice_profile() returns the ACTIVE one and hides staleness behind a None,
    which is right for generation and useless for a regression gate: comparing a new
    profile against the one it replaced needs both texts, and the table is append-only
    precisely so the predecessor survives. This is the reader for that.
    """
    with _connect() as conn:
        cur = conn.execute(
            """
            SELECT platform, version, style_text, based_on, created_at
            FROM voice_profile_versions
            WHERE platform = ?
            ORDER BY version DESC
            LIMIT ?
            """,
            (platform, limit),
        )
        return [dict(r) for r in cur.fetchall()]


def recent_copies(platform: str, limit: int = 3) -> List[Dict]:
    """Most recent approved/edited content for a platform — drives the learning loop.

    Reads approve+edit feedback_events (edits included: an edited-then-approved
    post is the strongest voice signal). `copied_at` aliases the event time so
    existing callers keep working.
    """
    with _connect() as conn:
        cur = conn.execute(
            """
            SELECT id, generation_id, platform, final_content, created_at AS copied_at
            FROM feedback_events
            WHERE platform = ? AND verdict IN ('approve','edit')
            ORDER BY created_at DESC
            LIMIT ?
            """,
            (platform, limit),
        )
        return [dict(r) for r in cur.fetchall()]


def voice_edits(platform: str, limit: int = 6) -> List[Dict]:
    """Voice-family edits with their diffs — the corpus the style loop learns from.

    Deliberately NOT the same thing as recent_copies(). That returns final_content as
    few-shot examples, and a fact-corrected post is a perfectly good example of the
    user's voice, so it is right that it stays there. The danger is narrower than the
    plan first assumed: it is feeding the DIFF of a grounding fix as a style lesson.
    "Changed the date to Nov 3" teaches the model to write Nov 3, not to write better.

    So the family guard belongs here, on the diff consumer, and not on recent_copies.
    Rows with no chip (legacy, pre-dating the chip) are excluded rather than assumed
    safe: an unlabelled edit is exactly the case this guard exists for.
    """
    with _connect() as conn:
        cur = conn.execute(
            """
            SELECT e.id, e.generation_id, e.platform, e.flag_category,
                   e.original_content, e.final_content, e.edit_ops, e.pct_changed,
                   e.edit_note, e.created_at,
                   (SELECT group_concat(category) FROM feedback_flags
                     WHERE event_id = e.id) AS flag_categories
            FROM feedback_events e
            WHERE e.platform = ? AND e.verdict = 'edit'
              AND EXISTS (SELECT 1 FROM feedback_flags f
                           WHERE f.event_id = e.id AND f.family = 'voice')
              AND e.edit_ops IS NOT NULL
            ORDER BY e.created_at DESC
            LIMIT ?
            """,
            (platform, limit),
        )
        return [dict(r) for r in cur.fetchall()]


def grounding_defects(platform: str, limit: int = 20) -> List[Dict]:
    """Grounding-family edits and rejects — fact problems, per platform.

    The other half of the split, and the half with no consumer at all today. These
    must never reach the voice profile: the fix for a grounding defect is a better
    brief or a better channel prompt, not a different writing style. This reader
    exists so that half stops being write-only — the intended use is a human reading
    the list and folding what recurs into docs/<platform>.md.
    """
    with _connect() as conn:
        cur = conn.execute(
            """
            SELECT e.id, e.generation_id, e.platform, e.verdict, e.flag_category,
                   e.original_content, e.final_content, e.edit_ops, e.edit_note,
                   e.created_at,
                   (SELECT group_concat(category) FROM feedback_flags
                     WHERE event_id = e.id) AS flag_categories
            FROM feedback_events e
            WHERE e.platform = ?
              AND (EXISTS (SELECT 1 FROM feedback_flags f
                            WHERE f.event_id = e.id AND f.family = 'grounding')
                   OR (e.verdict = 'reject' AND e.flag_category IS NOT NULL))
            ORDER BY e.created_at DESC
            LIMIT ?
            """,
            (platform, limit),
        )
        return [dict(r) for r in cur.fetchall()]
