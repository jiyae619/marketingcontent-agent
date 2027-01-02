"""SQLite-backed feedback log for marketing content generation.

Tracks every generation and which versions the user copied (= approved).
Copied content is the high-signal training data for the learning loop —
it's the user's voice, validated by their own action.

The DB file lives at testing/results/feedback.db and is gitignored.

Split by topic; everything is used as feedback_db.<name>.
"""

import os

DB_PATH = os.environ.get("FEEDBACK_DB_PATH", "testing/results/feedback.db")

from .core import init_db, _connect  # noqa: E402,F401
from .reasons import (  # noqa: E402,F401
    FLAG_TAXONOMY, VALID_VERDICTS, EDIT_REASONS, VOICE_REASONS)
from .posts import (  # noqa: E402,F401
    log_generation, get_generation, update_generation_content, has_feedback, make_cache_key,
    generation_by_cache_key, add_agreement_round, finish_agreement_round,
    latest_agreement_round, agreement_rounds)
from .judging import (  # noqa: E402,F401
    JUDGE_TERMINAL, claim_judge_result, finish_judge_result, stuck_judge_results,
    log_judge_result, get_judge_result, judge_vs_human)
from .reviews import (  # noqa: E402,F401
    is_genuine_content, classify_verdict, diff_ops, log_feedback)
from .voice import (  # noqa: E402,F401
    voice_version, copy_count, get_voice_profile, save_voice_profile, voice_profile_history,
    recent_copies, voice_edits, grounding_defects)
from .lessons import (  # noqa: E402,F401
    reviews_to_learn_from, get_lesson, open_lesson, past_lesson_texts, current_lesson,
    active_lesson, reviews_since_lesson, add_lesson, set_lesson, activate_lesson,
    undo_lesson, lesson_score, save_lesson_score)
from .publishing import (  # noqa: E402,F401
    save_oauth_account, list_oauth_accounts, get_oauth_tokens, disconnect_oauth_account,
    enqueue_publish, due_publish_jobs, claim_publish_job, complete_publish_job,
    cancel_publish_job, publish_log_for)
from .stats import (  # noqa: E402,F401
    SESSION_GAP_SECONDS, stats_by_platform, hands_on_time_stats)
