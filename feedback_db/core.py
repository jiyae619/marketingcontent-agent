"""Tables, upgrades and the database connection."""

import os
import sqlite3
import time
from contextlib import contextmanager

import feedback_db  # DB_PATH is read at call time, so pointing it at a test file always works


def _ensure_dir() -> None:
    os.makedirs(os.path.dirname(feedback_db.DB_PATH), exist_ok=True)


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
    conn = sqlite3.connect(feedback_db.DB_PATH)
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
    ("cache_key", "TEXT"),       # dedup key; the row IS the cache entry (see routes/generate.py)
)


def _migrate() -> None:
    """Idempotent additive schema migrations. Safe on every startup.

    Adds new columns to `generations` (ALTER TABLE ADD COLUMN can't live in the
    CREATE TABLE IF NOT EXISTS schema for an already-created table) and the unique
    index that makes `cache_key` a lookup key. A busy_timeout serializes concurrent
    startups, and a duplicate-column error is tolerated in case two processes race.
    """
    _ensure_dir()
    conn = sqlite3.connect(feedback_db.DB_PATH, timeout=30)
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
