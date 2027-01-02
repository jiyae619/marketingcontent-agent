"""SQLite-backed feedback log for marketing content generation.

Tracks every generation and which versions the user copied (= approved).
Copied content is the high-signal training data for the learning loop —
it's the user's voice, validated by their own action.

The DB file lives at testing/results/feedback.db and is gitignored.
"""

import hashlib
import difflib
import json
import os
import sqlite3
import statistics
import sys
import time
from contextlib import contextmanager
from typing import Dict, List, Optional

import oauth_crypto  # encrypts oauth_accounts.*_token_enc at rest

# Provisional inactivity gap that bounds a "session". Deliberately NOT tuned from
# current timestamps (they are dev/test noise, not real work sessions) — revisit
# once real usage accrues.
SESSION_GAP_SECONDS = 30 * 60

DB_PATH = os.environ.get("FEEDBACK_DB_PATH", "testing/results/feedback.db")

# Shared flag taxonomy — ONE source of truth for human flags now and the LLM
# judge's scoring criteria later. Two families: grounding (fix = better facts /
# retrieval) and voice (fix = the learning loop). Extend by adding entries; new
# categories need no migration since they are validated in code, not schema.
FLAG_TAXONOMY = {
    "hallucination":  "grounding",   # fabricated facts about the speaker/event
    "irrelevant":     "grounding",   # generic / off-brief; misses what matters
    "ai_slop":        "voice",       # robotic, generic AI tone; needs humanizing
    "kr_en_register": "voice",       # right facts, wrong Korean/English register
}

VALID_VERDICTS = ("approve", "edit", "reject")

# Why a human changed a draft. SEPARATE from FLAG_TAXONOMY on purpose: the verdict
# schema is derived from FLAG_TAXONOMY (judge.py) and the golden set has its own
# DEFECTS dict, so every chip added here would otherwise force golden-set churn. The
# two vocabularies answer different questions — what a judge DETECTED vs why a human
# CHANGED something — and they share the part that matters, the family.
#
# The family is the routing decision, and it is the whole point of asking:
#   voice      -> the edit teaches style; its diff feeds the voice corpus.
#   grounding  -> the edit fixes a fact; its diff must NEVER feed the voice corpus,
#                 or the loop learns "changed the date to Nov 3" as a style rule and
#                 starts writing Nov 3 into every post.
EDIT_REASONS = {
    "ai_slop":        "voice",      # cliche, hype, template phrasing
    "kr_en_register": "voice",      # wrong language or formality for the channel
    "tone":           "voice",      # right facts, wrong warmth or directness
    "length":         "voice",      # outside the channel's band
    "convention":     "voice",      # emoji/hashtags/line breaks/markdown leak, OR a
                                    # MISSING channel convention (CTA, sign-off)
    "hallucination":  "grounding",  # a fact that is not in the brief
    "wrong_detail":   "grounding",  # the fact is in the brief, transcribed wrong
    "omission":       "grounding",  # dropped a fact the brief DID provide
    "irrelevant":     "grounding",  # generic; missed what is notable about THIS event
}

# `convention` and `omission` exist because the only real edit in the database is an
# ADDITION, not a correction: event 10 inserted "P.S. Register early - seats are
# limited." A vocabulary framed purely as "what was wrong" had nowhere to put it. The
# two kinds of omission route oppositely: a missing CTA is a convention the model
# SHOULD learn, a dropped date from the brief is a prompt failure it must not.
VOICE_REASONS = frozenset(k for k, fam in EDIT_REASONS.items() if fam == "voice")


def _ensure_dir() -> None:
    os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)


SCHEMA = """
CREATE TABLE IF NOT EXISTS generations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    platform TEXT NOT NULL,
    original_input TEXT NOT NULL,
    generated_content TEXT NOT NULL,
    link_url TEXT,
    has_image INTEGER DEFAULT 0,
    eval_score REAL,
    eval_detail TEXT,
    created_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS copies (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    generation_id INTEGER REFERENCES generations(id) ON DELETE SET NULL,
    platform TEXT NOT NULL,
    final_content TEXT NOT NULL,
    copied_at REAL NOT NULL
);

-- generation_cache: avoids re-hitting Gemini for identical inputs.
-- cache_key = sha256(platform + input + link_url + has_image + voice_version).
-- Invalidated automatically when voice_version bumps (new copy logged).
CREATE TABLE IF NOT EXISTS generation_cache (
    cache_key  TEXT PRIMARY KEY,
    platform   TEXT NOT NULL,
    content    TEXT NOT NULL,
    eval_score REAL,
    created_at REAL NOT NULL
);

-- voice_versions: tracks how many copies exist per platform.
-- Used as part of the cache key so cache auto-invalidates when voice changes.
CREATE TABLE IF NOT EXISTS voice_versions (
    platform TEXT PRIMARY KEY,
    version  INTEGER NOT NULL DEFAULT 0
);

-- voice_profiles: legacy single-row-per-platform table (superseded by
-- voice_profile_versions; retained, no longer read or written).
CREATE TABLE IF NOT EXISTS voice_profiles (
    platform      TEXT PRIMARY KEY,
    style_text    TEXT NOT NULL,
    based_on      INTEGER NOT NULL DEFAULT 0,
    created_at    REAL NOT NULL
);

-- voice_profile_versions: append-only synthesized style history. The latest
-- version per platform is the active one; prior versions stay inspectable.
CREATE TABLE IF NOT EXISTS voice_profile_versions (
    platform    TEXT NOT NULL,
    version     INTEGER NOT NULL,
    style_text  TEXT NOT NULL,
    based_on    INTEGER NOT NULL DEFAULT 0,
    created_at  REAL NOT NULL,
    PRIMARY KEY (platform, version)
);

-- schema_meta: key/value markers for one-time migrations and backfills.
CREATE TABLE IF NOT EXISTS schema_meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

-- feedback_events: the unified verdict stream (approve/edit/reject), canonical
-- source superseding `copies`. Each event links to its generation and may carry
-- one flag (category + family). Edits keep both original and final text.
CREATE TABLE IF NOT EXISTS feedback_events (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    generation_id    INTEGER REFERENCES generations(id) ON DELETE SET NULL,
    platform         TEXT NOT NULL,
    verdict          TEXT NOT NULL,   -- approve | edit | reject
    flag_category    TEXT,            -- nullable; must be in FLAG_TAXONOMY
    flag_family      TEXT,            -- nullable; derived from the category
    original_content TEXT,            -- generation text at verdict time (nullable)
    final_content    TEXT,            -- human-final text (nullable for reject)
    created_at       REAL NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_fb_platform_created
    ON feedback_events(platform, created_at DESC);

-- judge_results: machine grades from the LLM-as-judge pipeline, linked to the
-- generation. Distinct from feedback_events (those are HUMAN verdicts); these are
-- MODEL verdicts. Per-category scores stored as JSON.
CREATE TABLE IF NOT EXISTS judge_results (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    generation_id INTEGER REFERENCES generations(id) ON DELETE SET NULL,
    platform      TEXT NOT NULL,
    judge_model   TEXT NOT NULL,
    overall       INTEGER,
    safety_pass   INTEGER,        -- 0 / 1 / NULL
    scores        TEXT,           -- JSON: {category: {score, reason}}
    summary       TEXT,           -- overall rationale (main strength/problem/fix)
    created_at    REAL NOT NULL,
    -- Lifecycle. The row is written when the judge is DISPATCHED, not when it
    -- returns, so owed work exists in the database instead of only in a daemon
    -- thread. 45 of 49 eligible generations were never judged and left no trace,
    -- because a dropped thread wrote nothing at all.
    --   pending   claimed, judge running (or died mid-flight)
    --   graded    verdict persisted, scores present
    --   abstained judge declined — routed to a human, NOT a failure
    --   failed    API error or output the parser could not read
    status        TEXT NOT NULL DEFAULT 'graded',
    updated_at    REAL
);

CREATE INDEX IF NOT EXISTS idx_judge_gen ON judge_results(generation_id);

-- One verdict per (generation, judge model): makes completion an UPDATE of the
-- claimed row rather than an append, so retries and crash-resumes are free.
-- NULLs are distinct in SQLite, so ad-hoc judges with no generation_id coexist.
CREATE UNIQUE INDEX IF NOT EXISTS idx_judge_gen_model
    ON judge_results(generation_id, judge_model);

CREATE INDEX IF NOT EXISTS idx_gen_platform_created
    ON generations(platform, created_at DESC);

CREATE INDEX IF NOT EXISTS idx_copy_platform_copied
    ON copies(platform, copied_at DESC);

-- oauth_accounts: one connected LinkedIn/Instagram account. Tokens are stored
-- Fernet-encrypted (oauth_crypto.py) — this table never holds a usable secret
-- in plaintext, including in ad-hoc `sqlite3 feedback.db` inspection.
CREATE TABLE IF NOT EXISTS oauth_accounts (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    platform           TEXT NOT NULL,             -- 'linkedin' | 'instagram'
    external_id        TEXT NOT NULL,             -- LinkedIn member/org URN id, or IG business account id
    label              TEXT,                      -- display name only, e.g. "PKNIC" or "@pknic_official"
    access_token_enc   BLOB NOT NULL,
    refresh_token_enc  BLOB,                      -- nullable: LinkedIn's basic 3-legged flow issues none
    page_token_enc     BLOB,                      -- UNUSED by the current Instagram flow (Instagram API with
                                                   -- Instagram Login has no Facebook Page or page-scoped
                                                   -- token at all — see oauth_providers.py's module docstring).
                                                   -- Left in place, nullable, in case a Facebook-Login-based
                                                   -- flow is ever added back for a different use case.
    scope              TEXT,
    expires_at         REAL,                      -- unix ts; NULL = unknown/non-expiring
    connected_at       REAL NOT NULL,
    updated_at         REAL NOT NULL,
    revoked_at         REAL,                      -- soft-delete: disconnect keeps the row, clears tokens
    UNIQUE(platform, external_id)
);

-- publish_log: every publish attempt, scheduled or immediate. `content_fingerprint`
-- is the sha256 of the EXACT text sent, computed server-side from the approved
-- feedback_events row at enqueue time — the publish call reads content from the
-- database by generation_id, never from what a client POSTs, so there is no path
-- from "the client sent different text" to "that text got published."
CREATE TABLE IF NOT EXISTS publish_log (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    generation_id       INTEGER REFERENCES generations(id) ON DELETE SET NULL,
    platform            TEXT NOT NULL,
    oauth_account_id    INTEGER REFERENCES oauth_accounts(id) ON DELETE SET NULL,
    content_fingerprint TEXT NOT NULL,   -- sha256 of the published text
    status              TEXT NOT NULL DEFAULT 'pending',  -- pending | publishing | success | failed | canceled
    scheduled_for       REAL,            -- unix ts; NULL = publish as soon as claimed
    remote_post_id      TEXT,
    error                TEXT,
    attempts            INTEGER NOT NULL DEFAULT 0,
    created_at          REAL NOT NULL,
    updated_at          REAL NOT NULL
);

-- agreement_rounds: the writer/judge loop. Round 0 is the first draft; each rewrite
-- adds one. verdict is NULL until the judge has answered, so an interrupted loop
-- resumes from the last row instead of starting over.
CREATE TABLE IF NOT EXISTS agreement_rounds (
    generation_id INTEGER NOT NULL REFERENCES generations(id) ON DELETE CASCADE,
    round         INTEGER NOT NULL,
    prose         TEXT NOT NULL,   -- JSON: the model-written parts only; {"free": post} for Free text
    content       TEXT NOT NULL,   -- the finished post for this round
    verdict       TEXT,            -- agreed | object
    objections    TEXT,            -- JSON: [{category, quote}]
    removed       TEXT,            -- JSON: quotes whose sentence code deleted
    judge_model   TEXT,
    created_at    REAL NOT NULL,
    judged_at     REAL,
    PRIMARY KEY (generation_id, round)
);

-- lessons: changes to a model's instructions suggested from reviews (learning.py).
CREATE TABLE IF NOT EXISTS lessons (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    role       TEXT NOT NULL,      -- writer | judge
    status     TEXT NOT NULL,      -- proposed | passed | failed | active | retired | discarded
    examples   TEXT NOT NULL,      -- JSON
    text       TEXT NOT NULL,      -- JSON: {language: text added to the instructions}
    result     TEXT,               -- JSON: before/after of its test
    replaces   INTEGER,            -- the lesson that was active before this one
    created_at REAL NOT NULL
);

-- One test answer per instructions hash and case, so tests resume and never repeat.
CREATE TABLE IF NOT EXISTS lesson_scores (
    key     TEXT NOT NULL,
    case_id TEXT NOT NULL,
    value   TEXT NOT NULL,
    PRIMARY KEY (key, case_id)
);

CREATE INDEX IF NOT EXISTS idx_publish_due
    ON publish_log(status, scheduled_for);
"""


@contextmanager
def _connect():
    _ensure_dir()
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


def init_db() -> None:
    """Create tables if they don't exist, then run additive migrations.
    Safe to call repeatedly."""
    with _connect() as conn:
        conn.executescript(SCHEMA)
    _migrate()


# Columns added to the existing `generations` table after its original shape
# shipped. CREATE TABLE IF NOT EXISTS cannot add these to a table that already
# exists, so they are applied idempotently here.
_GENERATION_COLUMNS = (
    ("model", "TEXT"),            # which provider/model produced this row
    ("prompt_version", "TEXT"),  # hash of the channel template (pre voice injection)
    ("voice_version", "INTEGER"),# voice counter at generation time
    ("cache_key", "TEXT"),       # dedup key; the row IS the cache entry (see server.py)
)


def _migrate() -> None:
    """Idempotent additive schema migrations. Safe on every startup.

    Adds new columns to `generations` (ALTER TABLE ADD COLUMN can't live in the
    CREATE TABLE IF NOT EXISTS schema for an already-created table) and the unique
    index that makes `cache_key` a lookup key. A busy_timeout serializes concurrent
    startups, and a duplicate-column error is tolerated in case two processes race.
    """
    _ensure_dir()
    conn = sqlite3.connect(DB_PATH, timeout=30)
    try:
        conn.execute("PRAGMA busy_timeout = 30000")
        existing = {row[1] for row in conn.execute("PRAGMA table_info(generations)")}
        for col, decl in _GENERATION_COLUMNS:
            if col not in existing:
                try:
                    conn.execute(f"ALTER TABLE generations ADD COLUMN {col} {decl}")
                except sqlite3.OperationalError as e:
                    if "duplicate column" not in str(e).lower():
                        raise
        # NULLs are distinct in a SQLite unique index, so un-cached rows
        # (every /api/compare row, legacy rows) coexist with NULL cache_key.
        conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_gen_cache_key ON generations(cache_key)"
        )
        # feedback_events columns added with the edit-diff loop. `original_content`
        # was already stored and never read: recent_copies() selected only
        # final_content, so what the human CHANGED — the actual learning signal —
        # was captured and discarded. These columns are where it lands.
        fe_existing = {row[1] for row in conn.execute("PRAGMA table_info(feedback_events)")}
        for col, decl in (("edit_ops", "TEXT"),        # JSON from diff_ops()
                          ("pct_changed", "REAL"),     # normalized 0-100
                          ("marks", "TEXT"),           # JSON [{quote, category}]
                          ("edit_note", "TEXT")):      # free text, never parsed
            if col not in fe_existing:
                try:
                    conn.execute(f"ALTER TABLE feedback_events ADD COLUMN {col} {decl}")
                except sqlite3.OperationalError as e:
                    if "duplicate column" not in str(e).lower():
                        raise
        # One review can name several defects at once — "the date is wrong AND it
        # reads like a brochure" is one edit with two reasons. flag_category is a
        # single column, so storing a second reason meant either dropping it or
        # picking a winner, and the family is what ROUTES the row: a review that is
        # both voice and grounding must reach BOTH readers, and a single column
        # cannot express that. Hence a join table rather than a wider row.
        #
        # flag_category / flag_family stay on feedback_events as the primary chip,
        # so every existing row, query and export keeps working unchanged.
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS feedback_flags (
                event_id  INTEGER NOT NULL,
                category  TEXT NOT NULL,
                family    TEXT NOT NULL,
                PRIMARY KEY (event_id, category),
                FOREIGN KEY (event_id) REFERENCES feedback_events(id) ON DELETE CASCADE
            )
            """
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_ff_family ON feedback_flags(family, event_id)"
        )
        # Backfill, so the join table is authoritative from the first read rather
        # than only describing rows written after this migration.
        conn.execute(
            """
            INSERT OR IGNORE INTO feedback_flags (event_id, category, family)
            SELECT id, flag_category, flag_family FROM feedback_events
            WHERE flag_category IS NOT NULL AND flag_family IS NOT NULL
            """
        )
        # judge_results columns added after the table first shipped.
        jr_existing = {row[1] for row in conn.execute("PRAGMA table_info(judge_results)")}
        for col, decl in (("summary", "TEXT"),
                          ("status", "TEXT NOT NULL DEFAULT 'graded'"),
                          ("updated_at", "REAL")):
            if col not in jr_existing:
                try:
                    conn.execute(f"ALTER TABLE judge_results ADD COLUMN {col} {decl}")
                except sqlite3.OperationalError as e:
                    if "duplicate column" not in str(e).lower():
                        raise
        # Rows written before `status` existed default to 'graded', which is wrong for
        # the ones that never produced scores. Reclassify by what they actually hold.
        if "status" not in jr_existing:
            conn.execute("UPDATE judge_results SET status = 'failed' WHERE overall IS NULL")
        # Added with the claim/finish flow. Created here rather than only in SCHEMA
        # because the table already exists in every live DB. Duplicate (generation_id,
        # judge_model) pairs would block it — none exist, but fail loudly if they do.
        try:
            conn.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS idx_judge_gen_model "
                "ON judge_results(generation_id, judge_model)"
            )
        except sqlite3.IntegrityError as e:
            raise RuntimeError(
                "judge_results has duplicate (generation_id, judge_model) rows; "
                "de-duplicate before the unique index can be created"
            ) from e
        _backfill_copies_to_feedback(conn)
        conn.commit()
    finally:
        conn.close()


def _backfill_copies_to_feedback(conn) -> None:
    """One-time migration of legacy `copies` (approvals) into feedback_events.

    Marker-guarded via schema_meta so it runs once; the marker is written only on
    completion, so an interrupted backfill re-runs. When a copy's generation_id
    doesn't resolve to a live generation (true of existing rows), both
    generation_id and original_content are stored NULL — the FK stays honest.
    """
    done = conn.execute(
        "SELECT value FROM schema_meta WHERE key = 'copies_backfilled'"
    ).fetchone()
    if done:
        return
    # Mirror is_genuine_content in SQL so legacy error/placeholder strings (the
    # old copy path had no validation) don't enter voice training via history.
    conn.execute(
        """
        INSERT INTO feedback_events
            (generation_id, platform, verdict, flag_category, flag_family,
             original_content, final_content, created_at)
        SELECT
            g.id, c.platform, 'approve', NULL, NULL,
            g.generated_content, c.final_content, c.copied_at
        FROM copies c
        LEFT JOIN generations g ON g.id = c.generation_id
        WHERE TRIM(c.final_content) != ''
          AND c.final_content NOT LIKE 'Error:%'
          AND LOWER(TRIM(c.final_content)) != 'generating...'
        """
    )
    conn.execute(
        "INSERT OR REPLACE INTO schema_meta (key, value) VALUES ('copies_backfilled', ?)",
        (str(time.time()),),
    )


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


def voice_version(platform: str) -> int:
    """Current voice version for a platform (0 = no copies yet)."""
    with _connect() as conn:
        row = conn.execute(
            "SELECT version FROM voice_versions WHERE platform = ?", (platform,)
        ).fetchone()
        return row["version"] if row else 0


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


def stats_by_platform() -> List[Dict]:
    """Light dashboard query: gen count, approval count, avg eval per platform."""
    with _connect() as conn:
        cur = conn.execute(
            """
            SELECT
                g.platform AS platform,
                COUNT(g.id) AS generations,
                COALESCE(AVG(g.eval_score), 0) AS avg_eval,
                (SELECT COUNT(*) FROM feedback_events f
                 WHERE f.platform = g.platform
                   AND f.verdict IN ('approve','edit')) AS copies
            FROM generations g
            GROUP BY g.platform
            ORDER BY g.platform
            """
        )
        return [dict(r) for r in cur.fetchall()]


def hands_on_time_stats() -> Dict:
    """Per-session hands-on time: first generation → session close.

    Buckets generation timestamps and closing-verdict timestamps (cross-platform,
    since one brief fans out to several channels) into sessions by an inactivity
    gap. A session closes on the last approve OR edit verdict — both mean the user
    accepted content and finished (edit = accepted-after-editing); reject does not
    close a session. A session with no close is incomplete and excluded from the
    median; a session whose close precedes its first generation is dropped.

    Returns {sessions, completed_sessions, median_seconds, durations_seconds}.
    """
    with _connect() as conn:
        events = [(r[0], "gen") for r in conn.execute(
            "SELECT created_at FROM generations WHERE created_at IS NOT NULL"
        )]
        events += [(r[0], "close") for r in conn.execute(
            "SELECT created_at FROM feedback_events WHERE verdict IN ('approve','edit')"
        )]

    events.sort(key=lambda e: e[0])
    if not events:
        return {"sessions": 0, "completed_sessions": 0,
                "median_seconds": None, "durations_seconds": []}

    sessions: List[List] = []
    current = [events[0]]
    for ev in events[1:]:
        if ev[0] - current[-1][0] > SESSION_GAP_SECONDS:
            sessions.append(current)
            current = [ev]
        else:
            current.append(ev)
    sessions.append(current)

    durations: List[float] = []
    for s in sessions:
        gen_times = [t for t, kind in s if kind == "gen"]
        close_times = [t for t, kind in s if kind == "close"]
        if not gen_times or not close_times:
            continue  # incomplete: no generation, or no approve/edit to close it
        dur = max(close_times) - min(gen_times)
        if dur < 0:
            continue  # close precedes first generation — drop
        durations.append(dur)

    return {
        "sessions": len(sessions),
        "completed_sessions": len(durations),
        "median_seconds": statistics.median(durations) if durations else None,
        "durations_seconds": durations,
    }


# --------------------------------------------------------------------------
# OAuth accounts and publishing
# --------------------------------------------------------------------------
def save_oauth_account(*, platform: str, external_id: str, label: Optional[str],
                       access_token: str, refresh_token: Optional[str] = None,
                       page_token: Optional[str] = None, scope: Optional[str] = None,
                       expires_at: Optional[float] = None) -> int:
    """Insert or reconnect an account. Re-running OAuth for an already-connected
    (platform, external_id) UPDATES that row (new tokens, revoked_at cleared)
    rather than creating a second row — reconnecting after an expired token is
    the normal path, not a new account."""
    now = time.time()
    enc_access = oauth_crypto.encrypt(access_token)
    enc_refresh = oauth_crypto.encrypt(refresh_token) if refresh_token else None
    enc_page = oauth_crypto.encrypt(page_token) if page_token else None
    with _connect() as conn:
        cur = conn.execute(
            """
            INSERT INTO oauth_accounts
                (platform, external_id, label, access_token_enc, refresh_token_enc,
                 page_token_enc, scope, expires_at, connected_at, updated_at, revoked_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL)
            ON CONFLICT(platform, external_id) DO UPDATE SET
                label = excluded.label,
                access_token_enc = excluded.access_token_enc,
                refresh_token_enc = excluded.refresh_token_enc,
                page_token_enc = excluded.page_token_enc,
                scope = excluded.scope,
                expires_at = excluded.expires_at,
                updated_at = excluded.updated_at,
                revoked_at = NULL
            """,
            (platform, external_id, label, enc_access, enc_refresh, enc_page,
             scope, expires_at, now, now),
        )
        if cur.lastrowid:
            return cur.lastrowid
        row = conn.execute(
            "SELECT id FROM oauth_accounts WHERE platform = ? AND external_id = ?",
            (platform, external_id),
        ).fetchone()
        return row["id"]


def list_oauth_accounts(platform: Optional[str] = None) -> List[Dict]:
    """Connected accounts for display — NEVER includes token columns. A route
    that hands this straight to a JSON response cannot leak a token by
    forgetting to strip a field, because the field was never selected."""
    q = ("SELECT id, platform, external_id, label, scope, expires_at, "
        "connected_at, updated_at, revoked_at FROM oauth_accounts "
        "WHERE revoked_at IS NULL")
    args: tuple = ()
    if platform:
        q += " AND platform = ?"
        args = (platform,)
    q += " ORDER BY connected_at DESC"
    with _connect() as conn:
        return [dict(r) for r in conn.execute(q, args).fetchall()]


def get_oauth_tokens(account_id: int) -> Optional[Dict]:
    """Decrypted tokens for the ONE call site allowed to see them: the publish
    function that is about to use them. Raises ValueError (via oauth_crypto) if
    the stored ciphertext doesn't decrypt under the current key."""
    with _connect() as conn:
        row = conn.execute(
            "SELECT * FROM oauth_accounts WHERE id = ? AND revoked_at IS NULL",
            (account_id,),
        ).fetchone()
    if not row:
        return None
    d = dict(row)
    d["access_token"] = oauth_crypto.decrypt(d.pop("access_token_enc"))
    d["refresh_token"] = oauth_crypto.decrypt(d.pop("refresh_token_enc"))
    d["page_token"] = oauth_crypto.decrypt(d.pop("page_token_enc"))
    return d


def disconnect_oauth_account(account_id: int) -> bool:
    """Soft-delete: revoked_at is set and the row (minus tokens, which stay
    encrypted junk) survives so publish_log foreign keys and history remain
    readable. Tokens are overwritten with an empty encrypted blob rather than
    merely marked revoked, so a leaked backup of the DB file taken AFTER
    disconnect cannot be replayed even if the key file also leaked."""
    with _connect() as conn:
        cur = conn.execute(
            """
            UPDATE oauth_accounts
               SET revoked_at = ?, updated_at = ?,
                   access_token_enc = ?, refresh_token_enc = NULL, page_token_enc = NULL
             WHERE id = ? AND revoked_at IS NULL
            """,
            (time.time(), time.time(), oauth_crypto.encrypt(""), account_id),
        )
        return cur.rowcount > 0


def enqueue_publish(*, generation_id: int, platform: str, oauth_account_id: int,
                    scheduled_for: Optional[float] = None) -> Dict:
    """Reads the APPROVED content from feedback_events itself — the caller passes
    only IDs, never text — and fingerprints exactly that string. This is the
    control that makes "publish what was approved" true by construction: there
    is no code path where a client-supplied string reaches a platform's API.

    Raises ValueError if there is no approve/edit verdict on record for this
    generation_id, or if the generation and platform don't match. A pending
    edit awaiting review, or a rejected draft, cannot be enqueued.
    """
    with _connect() as conn:
        gen = conn.execute(
            "SELECT platform FROM generations WHERE id = ?", (generation_id,)
        ).fetchone()
        if not gen:
            raise ValueError(f"no generation with id {generation_id}")
        if gen["platform"] != platform:
            raise ValueError(
                f"generation {generation_id} is platform {gen['platform']!r}, not {platform!r}")
        approved = conn.execute(
            """
            SELECT final_content FROM feedback_events
             WHERE generation_id = ? AND platform = ? AND verdict IN ('approve', 'edit')
               AND final_content IS NOT NULL
             ORDER BY created_at DESC LIMIT 1
            """,
            (generation_id, platform),
        ).fetchone()
        if not approved:
            raise ValueError(
                f"generation {generation_id} has no approve/edit verdict on record — "
                "nothing to publish")
        fingerprint = hashlib.sha256(approved["final_content"].encode("utf-8")).hexdigest()
        now = time.time()
        cur = conn.execute(
            """
            INSERT INTO publish_log
                (generation_id, platform, oauth_account_id, content_fingerprint,
                 status, scheduled_for, attempts, created_at, updated_at)
            VALUES (?, ?, ?, ?, 'pending', ?, 0, ?, ?)
            """,
            (generation_id, platform, oauth_account_id, fingerprint,
             scheduled_for, now, now),
        )
        return {"id": cur.lastrowid, "content_fingerprint": fingerprint,
                "content": approved["final_content"]}


def due_publish_jobs(now: Optional[float] = None) -> List[Dict]:
    """Pending jobs ready to run: immediate (scheduled_for IS NULL) or whose time
    has come. The scheduler thread polls this; it never reads publish_log rows
    directly, so "what counts as due" stays defined in one place."""
    now = now if now is not None else time.time()
    with _connect() as conn:
        rows = conn.execute(
            """
            SELECT * FROM publish_log
             WHERE status = 'pending' AND (scheduled_for IS NULL OR scheduled_for <= ?)
             ORDER BY created_at
            """,
            (now,),
        ).fetchall()
        return [dict(r) for r in rows]


def claim_publish_job(job_id: int) -> bool:
    """Atomic pending -> publishing transition. Returns False if another
    scheduler tick (or another process) already claimed it — the caller must
    not publish in that case. This is what makes it safe to run the poll loop
    on a short interval without risking a double-post."""
    with _connect() as conn:
        cur = conn.execute(
            """
            UPDATE publish_log SET status = 'publishing', attempts = attempts + 1,
                   updated_at = ?
             WHERE id = ? AND status = 'pending'
            """,
            (time.time(), job_id),
        )
        return cur.rowcount > 0


def complete_publish_job(job_id: int, *, remote_post_id: Optional[str] = None,
                         error: Optional[str] = None) -> None:
    status = "failed" if error else "success"
    with _connect() as conn:
        conn.execute(
            """
            UPDATE publish_log SET status = ?, remote_post_id = ?, error = ?, updated_at = ?
             WHERE id = ?
            """,
            (status, remote_post_id, error, time.time(), job_id),
        )


def cancel_publish_job(job_id: int) -> bool:
    """Only a still-pending job can be canceled — one already claimed by the
    scheduler (status='publishing') may already be mid-flight at the platform,
    and marking it canceled here would not stop that."""
    with _connect() as conn:
        cur = conn.execute(
            "UPDATE publish_log SET status = 'canceled', updated_at = ? "
            "WHERE id = ? AND status = 'pending'",
            (time.time(), job_id),
        )
        return cur.rowcount > 0


def publish_log_for(generation_id: int) -> List[Dict]:
    with _connect() as conn:
        rows = conn.execute(
            "SELECT * FROM publish_log WHERE generation_id = ? ORDER BY created_at DESC",
            (generation_id,),
        ).fetchall()
        return [dict(r) for r in rows]


if __name__ == "__main__":
    init_db()
    if len(sys.argv) > 1 and sys.argv[1] == "stats":
        for row in stats_by_platform():
            print(
                f"{row['platform']:10} gens={row['generations']:4} "
                f"copies={row['copies']:4} avg_eval={row['avg_eval']:.1f}"
            )
    else:
        print(f"feedback DB initialized at {DB_PATH}")
