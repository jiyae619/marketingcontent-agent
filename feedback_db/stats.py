"""Totals for the admin page."""

import statistics
from typing import Dict, List

from .core import _connect


# Provisional inactivity gap that bounds a "session". Deliberately NOT tuned from
# current timestamps (they are dev/test noise, not real work sessions) — revisit
# once real usage accrues.
SESSION_GAP_SECONDS = 30 * 60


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
