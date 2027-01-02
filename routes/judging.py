"""Scores from the judge, and the writer/judge loop."""

import os

import agreement
import feedback_db
import judge
import providers

from .prompts import VALID_PLATFORMS

# Tiered eval cascade: heuristic (always, free) -> LLM judge -> human.
#
# JUDGE_TRIGGER_THRESHOLD is a COST control, not a quality gate. Measured against the
# golden set (scripts/tune_threshold.py), the heuristic cannot separate clean from
# defective content at ANY threshold: 16 of 17 defective samples score above the
# lowest clean sample, and at the shipped default of 70 it catches 1 of 4 injected
# hallucinations. Reaching 90% recall is impossible anywhere in 50-100; even 82%
# requires escalating 76% of everything.
#
# That is structural, not a tuning problem — the heuristic never receives the brief,
# so grounding defects are invisible to it by construction. So the gate is applied
# only when a judge call actually costs money. On a free local judge, judge
# everything: the gate can only cause false negatives, and false negatives are the
# error type that reaches a human unflagged.
JUDGE_ON_GENERATE = os.getenv('JUDGE_ON_GENERATE', 'true').strip().lower() not in ('0', 'false', 'no', 'off')
JUDGE_TRIGGER_THRESHOLD = float(os.getenv('JUDGE_TRIGGER_THRESHOLD', '70'))


def judge_in_background(platform, content, generation_id, heuristic_score,
                        judge_model=None, source_brief=None, generator_model=None):
    """Tiered cascade step (runs in a background thread, never blocks generation).

    Skips when the heuristic already scored the content at/above the trigger
    threshold — the LLM judge tier is spent only on flagged content. No-ops
    gracefully when no non-generator judge model is reachable (judge != generator
    needs a second provider). Persists the verdict to judge_results.
    """
    try:
        # Resolve the judge first: the claim needs its name, and whether the gate
        # applies at all depends on which provider answers. Pure config lookup, no
        # network — judge.judge() re-resolves to the same model deterministically.
        try:
            _k, _l, judge_model_id, judge_fn = judge.resolve_judge(judge_model, generator_model)
        except ValueError as ve:
            print(f"[judge] gen {generation_id} not judged: {ve}")
            return

        # Gate on cost, not on quality — see JUDGE_TRIGGER_THRESHOLD above. A free
        # local judge is never skipped: the gate's only possible effect there is a
        # false negative, and it produced 11 of them on 17 known-bad samples.
        judge_is_free = judge_fn is providers.call_local
        if (not judge_is_free and heuristic_score is not None
                and heuristic_score >= JUDGE_TRIGGER_THRESHOLD):
            print(f"[judge] gen {generation_id} skipped: score {heuristic_score:.1f} "
                  f">= {JUDGE_TRIGGER_THRESHOLD} and {judge_model_id} is a paid judge")
            return

        # CLAIM BEFORE JUDGING. This thread is a daemon: if the process exits mid
        # call it is killed with no unwinding, so anything written only on the
        # success path is lost silently. That is how 45 of 49 eligible generations
        # went unjudged and left no trace. A pending row survives the crash and is
        # re-drivable via feedback_db.stuck_judge_results().
        row_id, prior = feedback_db.claim_judge_result(
            generation_id=generation_id, platform=platform, judge_model=judge_model_id)
        if prior in feedback_db.JUDGE_TERMINAL:
            print(f"[judge] gen {generation_id} already {prior} by {judge_model_id} — skipped")
            return

        verdict = judge.judge(content, platform, model=judge_model,
                              generator_model=generator_model, source_brief=source_brief)
        if not verdict.get('ok'):
            feedback_db.finish_judge_result(row_id, 'failed',
                                            summary=verdict.get('error'))
            print(f"[judge] gen {generation_id} FAILED: {verdict.get('error')}")
            return
        # Abstention: the judge said it could not verify. Recorded as its own
        # status rather than as absence — "I looked and won't guess" is signal,
        # "the thread died" is an outage, and both used to render identically.
        # Checked before the unparseable-verdict branch below: an abstained
        # verdict also has overall=None, and must not be mistaken for that.
        if verdict.get('abstained'):
            feedback_db.finish_judge_result(
                row_id, 'abstained',
                summary=verdict.get('abstain_reason') or 'judge confidence low')
            print(f"[judge] gen {generation_id} ABSTAINED — routed to human")
            return
        # `ok` only means the API call succeeded — the model can still return
        # output the parser can't read (small local models do this often).
        if verdict.get('overall') is None:
            feedback_db.finish_judge_result(
                row_id, 'failed',
                summary=verdict.get('error') or 'no scores returned')
            print(f"[judge] gen {generation_id} FAILED: unparseable verdict")
            return
        feedback_db.finish_judge_result(
            row_id, 'graded',
            overall=verdict.get('overall'),
            safety_pass=verdict.get('safety_pass'),
            scores=verdict.get('scores'),
            summary=verdict.get('summary'),
        )
        print(f"[judge] gen {generation_id} judged by {verdict.get('judge_model')} "
              f"overall={verdict.get('overall')} safety_pass={verdict.get('safety_pass')}")
    except Exception as e:
        print(f"[judge] background judge failed for gen {generation_id}: {e}")


def models(req):
    """GET /api/judge/models: the judges the page can offer."""
    req.send_json(200, {'models': judge.available_models(),
                        'default': judge.DEFAULT_JUDGE_KEY})


def result(req):
    """GET /api/judge/result: the latest verdict on one post."""
    gid = req.query('generation_id')
    if not gid:
        req.send_json(400, {'error': 'generation_id required'})
        return
    try:
        result = feedback_db.get_judge_result(int(gid))
    except ValueError:
        req.send_json(400, {'error': 'generation_id must be an integer'})
        return
    req.send_json(200, result or {})


def grade(req):
    """POST /api/judge: score text with a judge that did not write it."""
    try:
        payload = req.read_json()
    except Exception as e:
        req.send_json(400, {'error': f'bad json: {e}'})
        return

    platform = (payload.get('platform') or '').lower()
    content = payload.get('content') or ''
    if platform not in VALID_PLATFORMS or not content.strip():
        req.send_json(400, {'error': 'platform and content required'})
        return

    model = payload.get('model')  # judge model key (from the dropdown), optional
    generator_model = payload.get('generator_model')
    gen_id = payload.get('generation_id')
    source_brief = payload.get('source_brief')
    # If we know the generation, the data spine is AUTHORITATIVE for the
    # generator model — the client's value is never trusted over it.
    #
    # The old condition only consulted the DB when the client had OMITTED
    # `generator_model`, so supplying one bypassed judge != generator
    # entirely: post content written by gemma3:4b with
    # generator_model="gpt-4o-mini" and gemma3:4b grades its own output.
    # That is the exact incident CLAUDE.md rule 3 exists for, reachable
    # over HTTP. A bogus `generation_id` is refused for the same reason —
    # otherwise it is a one-line way back around the guard.
    #
    # `source_brief` keeps its previous precedence (client value wins, DB
    # fills the gap). A client-supplied brief can still weaken the
    # grounding criteria; that is a separate hole, noted not fixed.
    if gen_id is not None:
        g = feedback_db.get_generation(gen_id)
        if not g:
            req.send_json(400, {'error': f'unknown generation_id: {gen_id}'})
            return
        recorded = g.get('model')
        if recorded:
            if generator_model and generator_model != recorded:
                print(f"[judge] ignoring client generator_model="
                      f"{generator_model!r} for generation {gen_id}; "
                      f"recorded model is {recorded!r}")
            generator_model = recorded
        if source_brief is None:
            source_brief = g.get('original_input')

    try:
        verdict = judge.judge(content, platform, model=model,
                              generator_model=generator_model,
                              source_brief=source_brief)
    except ValueError as ve:
        req.send_json(400, {'error': str(ve)})
        return
    # Record the outcome, whatever it was. This endpoint is synchronous so a
    # claim buys no crash-safety, but writing 'abstained' and 'failed' as
    # statuses keeps the two distinguishable from "never judged" — the
    # distinction the background path also depends on.
    if gen_id is not None and verdict.get('judge_model'):
        status = ('graded' if verdict.get('ok') and verdict.get('overall') is not None
                  and not verdict.get('abstained')
                  else 'abstained' if verdict.get('abstained') else 'failed')
        try:
            row_id, _prior = feedback_db.claim_judge_result(
                generation_id=gen_id, platform=platform,
                judge_model=verdict.get('judge_model'))
            feedback_db.finish_judge_result(
                row_id, status,
                overall=verdict.get('overall') if status == 'graded' else None,
                safety_pass=verdict.get('safety_pass') if status == 'graded' else None,
                scores=verdict.get('scores') if status == 'graded' else None,
                summary=(verdict.get('summary') if status == 'graded'
                         else verdict.get('abstain_reason') or verdict.get('error')),
            )
            verdict['judge_result_id'] = row_id
            verdict['status'] = status
        except Exception as e:
            print(f"[judge] persist failed: {e}")
    print(f"[judge] {platform} model={verdict.get('judge_model')} "
          f"ok={verdict.get('ok')} overall={verdict.get('overall')}")
    req.send_json(200, verdict)


def agree(req):
    """POST /api/agreement/check: the judge reviews the latest draft.
    POST /api/agreement/rewrite: the writer fixes what the judge quoted.

    One step per request, so the app can check every post before rewriting any:
    the two models cannot share memory, and each switch reloads one of them."""
    try:
        gen_id = req.read_json().get('generation_id')
        if not isinstance(gen_id, int) or not feedback_db.get_generation(gen_id):
            req.send_json(400, {'error': 'unknown generation_id'})
            return
        step = agreement.check if req.path.endswith('/check') else agreement.rewrite
        state = step(gen_id)
        print(f"[agree] gen {gen_id} {req.path.rsplit('/', 1)[1]} -> {state['status']} "
              f"round={state['round']} {state['error'] or ''}")
        req.send_json(200, state)
    except Exception as e:
        req.send_json(500, {'error': str(e)})
