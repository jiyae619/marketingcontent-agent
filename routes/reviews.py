"""Your reviews, what is learned from them, and the totals."""

import threading

import feedback_db
import learning

from . import voice
from .prompts import VALID_PLATFORMS


def flags(req):
    """GET /api/flags: the reasons a reviewer can pick.

    EDIT_REASONS, not FLAG_TAXONOMY: "why did the human change this" is a richer
    question than "what did the judge detect", with the same families."""
    req.send_json(200, {'taxonomy': [
        {'category': c, 'family': f}
        for c, f in feedback_db.EDIT_REASONS.items()
    ]})


def save(req):
    """POST /api/copies: save an approve, edit or reject."""
    try:
        payload = req.read_json()
        platform = payload.get('platform', '').lower()
        final = payload.get('final_content', '')
        gen_id = payload.get('generation_id')
        verdict_override = payload.get('verdict')       # explicit, e.g. 'reject'
        flag_category = payload.get('flag_category')    # chip from EDIT_REASONS
        # A review can name several defects at once. The list is the real
        # input now; flag_category stays accepted so an older client, and
        # every row already written, keep working.
        flag_categories = payload.get('flag_categories') or []
        if not isinstance(flag_categories, list):
            req.send_json(400, {'error': 'flag_categories must be a list'})
            return
        edit_note = payload.get('edit_note')            # free text, never parsed
        if platform not in VALID_PLATFORMS:
            req.send_json(400, {'error': 'platform required'})
            return

        # Resolve the linked generation once: verify platform + get the
        # original text (used to classify approve vs edit).
        original = None
        if gen_id is not None:
            gen = feedback_db.get_generation(gen_id)
            if gen is None:
                gen_id = None  # dangling id — record unlinked rather than drop
            elif gen['platform'] != platform:
                req.send_json(400, {'error': 'generation_id does not match platform'})
                return
            else:
                original = gen['generated_content']

        if verdict_override == 'reject':
            # Reject: no approved content — record the rejection (+ flag).
            verdict = 'reject'
            final_content = None
        else:
            # Approve / edit: require genuine content; classify from the text.
            if not final.strip():
                req.send_json(400, {'error': 'final_content required'})
                return
            if not feedback_db.is_genuine_content(final):
                req.send_json(400, {'error': 'final_content is not genuine content'})
                return
            verdict = feedback_db.classify_verdict(original, final)
            final_content = final
            # The chip is REQUIRED on an edit. Before this it shipped only on
            # reject (ReviewPanel.jsx) — the rarest action — which is why 10
            # feedback events produced 0 flags and the taxonomy was never
            # exercised. An edit without a family cannot be routed: the loop
            # has no way to tell "cut the cliche" from "fixed the date", and
            # guessing is what teaches a fact as a style rule.
            if verdict == 'edit' and not (flag_category or flag_categories):
                # pct_changed rides along so the UI can show the reviewer how
                # much they actually rewrote before asking them why.
                d = feedback_db.diff_ops(original, final_content)
                req.send_json(400, {'error': 'flag_category required on an edit',
                                    'choices': feedback_db.EDIT_REASONS,
                                    'pct_changed': d.get('pct_changed')})
                return

        try:
            row_id = feedback_db.log_feedback(
                generation_id=gen_id,
                platform=platform,
                verdict=verdict,
                original_content=original,
                final_content=final_content,
                flag_category=flag_category,
                flag_categories=flag_categories,
                edit_note=edit_note,
                marks=payload.get('marks') or [],
            )
        except ValueError as ve:
            req.send_json(400, {'error': str(ve)})
            return
        _chips = [c for c in ([flag_category] if flag_category else []) + flag_categories]
        print(f"[feedback] {platform} {verdict} id={row_id} gen={gen_id} "
              f"flags={','.join(_chips) or '-'} "
              f"fam={','.join(sorted({feedback_db.EDIT_REASONS[c] for c in _chips})) or '-'} "
              f"note={'y' if edit_note else 'n'} "
              f"voice_v={feedback_db.voice_version(platform)}")
        try:
            learning.maybe_propose()
        except Exception as le:   # the verdict is saved either way
            print(f"[learning] {le}")
        req.send_json(200, {'id': row_id, 'platform': platform, 'verdict': verdict})

        # Voice synthesis only learns from accepted content (approve/edit).
        if verdict in ('approve', 'edit'):
            # Local-only (see VOICE_MODEL), so no cloud key is involved.
            threading.Thread(
                target=voice.synthesize,
                args=(platform,),
                daemon=True,
            ).start()
    except Exception as e:
        req.send_json(500, {'error': str(e)})


def learning_state(req):
    """GET /api/learning"""
    req.send_json(200, learning.state())


def learning_action(req):
    """POST /api/learning/{test,stop,use,discard,undo}: see learning.py."""
    try:
        body = req.read_json()
        learning.act(req.path.rsplit('/', 1)[1], body.get('lesson_id'))
        req.send_json(200, learning.state())
    except ValueError as ve:
        req.send_json(400, {'error': str(ve)})
    except Exception as e:
        req.send_json(500, {'error': str(e)})


def stats(req):
    """GET /api/admin/stats: totals, for the developer."""
    req.send_json(200, {
        'platforms': feedback_db.stats_by_platform(),
        'hands_on_time': feedback_db.hands_on_time_stats(),
        'judge_vs_human': feedback_db.judge_vs_human(),
    })
