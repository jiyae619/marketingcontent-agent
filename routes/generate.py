"""Writing posts: from the event form, from free text, or several models side by side."""

import json
import threading
from concurrent.futures import ThreadPoolExecutor

import agreement
import brief_fields
import feedback_db
import generators
import providers
import schema_gen
from evaluators import evaluate as run_eval, strip_markdown, strip_ungrounded

from . import voice
from .judging import JUDGE_ON_GENERATE, judge_in_background
from .prompts import VALID_PLATFORMS, load_prompt_from_md, prompt_hash

GEMINI_MODEL = 'gemini-2.5-flash'


def models(req):
    """GET /api/generator/models: the writers the page can offer."""
    req.send_json(200, {'models': generators.available_models(),
                        'default': generators.DEFAULT_GENERATOR_KEY})


def form_spec(req):
    """GET /api/brief/fields. The form is drawn FROM this, so a field added to
    brief_fields.FIELDS cannot fail to appear, and the choices offered are the ones
    the server accepts."""
    req.send_json(200, {
        'fields': [{'name': n, 'kind': k, 'required': r,
                    'label_en': le, 'label_ko': lk}
                   for n, k, r, le, lk in brief_fields.FIELDS],
        'event_types': [{'key': k, 'en': en, 'ko': ko}
                        for k, (en, ko, _) in schema_gen.EVENT_TYPES.items()],
        'timezones': list(brief_fields.TIMEZONES),
        'currencies': list(brief_fields.CURRENCIES),
        'price_kinds': list(brief_fields.PRICE_KINDS),
    })


def from_form(req):
    """POST /api/generate/fields: the event form. Separate from from_text, which lets
    the model write the whole post; both save to the same table, so they compare."""
    data = req.read_json()
    platform = (data.get('platform') or '').lower()
    if platform not in VALID_PLATFORMS:
        req.send_json(400, {'error': f'Unknown platform: {platform}'})
        return
    fields = data.get('fields') or {}
    moved = brief_fields.moved_to_notes(fields.get('topics'))

    # Validate BEFORE resolving a model or touching the cache: a bad form
    # should cost nothing and come back with every error at once.
    ko = bool(fields.get('ko'))
    _facts, errors = brief_fields.validate(fields, ko=ko)
    if errors:
        req.send_json(422, {'error': 'field validation failed', 'errors': errors})
        return

    try:
        _k, _l, resolved_model, _f = generators.resolve(data.get('generator_model'))
    except ValueError as ve:
        req.send_json(400, {'error': str(ve)}); return

    v_ver = feedback_db.voice_version(platform)
    channel_template = load_prompt_from_md(platform)
    # What the reviews taught changes the text, so it is part of the key.
    prompt_version = prompt_hash(channel_template + schema_gen.voice_style(platform) + json.dumps(
        feedback_db.active_lesson('writer'), sort_keys=True))
    # The cache key describes what PRODUCED the text. The submitted fields
    # ARE the input here, so they are serialised with sorted keys — two
    # forms differing only in field order are the same brief.
    canonical = json.dumps(fields, ensure_ascii=False, sort_keys=True)
    cache_key = feedback_db.make_cache_key(
        platform, canonical, fields.get('link') or '', False,
        v_ver, resolved_model, prompt_version)
    cached = feedback_db.generation_by_cache_key(cache_key)
    if cached:
        req.send_json(200, {'content': [{'text': cached['generated_content']}],
                            'generation_id': cached['id'], 'from_cache': True,
                            'moved_to_notes': moved})
        return

    text, facts, flags, err, prose = schema_gen.generate(
        platform, None, resolved_model, fields=fields)
    if err:
        req.send_json(502, {'error': err}); return

    ev = run_eval(platform, text)
    result = {'content': [{'text': text}], 'generator_model': resolved_model,
              'grounding_flags': flags, 'facts': facts, 'moved_to_notes': moved,
              'eval': {'total': ev['total'], 'criteria': ev['criteria']}}
    try:
        gen_id = feedback_db.log_generation(
            platform=platform, original_input=canonical,
            generated_content=text, link_url=fields.get('link') or '',
            has_image=False, eval_score=ev['total'],
            eval_detail=json.dumps(ev['criteria']), model=resolved_model,
            prompt_version=prompt_version, voice_version=v_ver,
            cache_key=cache_key)
        result['generation_id'] = gen_id
        agreement.start(gen_id, prose, text)
        print(f"[gen:fields] {platform} id={gen_id} score={ev['total']:.1f} "
              f"flags={flags or 'none'}")
    except Exception as log_err:
        existing = feedback_db.generation_by_cache_key(cache_key)
        if existing:
            result['generation_id'] = existing['id']
        else:
            # A generation with no row cannot be edited, flagged or fed
            # back into the loop, so it is not a success.
            req.send_json(500, {'error': f'logging failed: {log_err}'}); return
    req.send_json(200, result)


def _save_free_text(platform, text, user_message, link_url, has_image, gen_model,
                    prompt_version, v_ver, cache_key, judge_model):
    """Score and save a Free text post, and line up the judge. Returns its id."""
    eval_result = run_eval(platform, text)
    score = eval_result['total']
    try:
        gen_id = feedback_db.log_generation(
            platform=platform, original_input=user_message, generated_content=text,
            link_url=link_url, has_image=has_image, eval_score=score,
            eval_detail=json.dumps(eval_result['criteria']), model=gen_model,
            prompt_version=prompt_version, voice_version=v_ver, cache_key=cache_key)
    except Exception:
        # Concurrent identical request already inserted this cache_key (unique) —
        # reuse that generation.
        existing = feedback_db.generation_by_cache_key(cache_key)
        if not existing:
            raise
        gen_id = existing['id']
    print(f"[gen] {platform} id={gen_id} score={score:.1f}/100 chars={len(text)}")
    # The app asks for the judge's check next (/api/agreement/check) and shows the
    # answer. Grading the same post in the background as well would run the local judge
    # twice, so that is left for when it can't check.
    agreement.start_free(gen_id, text)
    if JUDGE_ON_GENERATE and not agreement.has_judge(gen_model):
        threading.Thread(
            target=judge_in_background,
            args=(platform, text, gen_id, score, judge_model, user_message, gen_model),
            daemon=True,
        ).start()
    return gen_id


def from_text(req):
    """POST /api/gemini: free text. Despite the name, the writer can be local."""
    data = req.read_json()
    # No API-key check here: despite the route's name, the generator is
    # resolved below and may be local. Each provider checks its own key.
    platform = (data.get('platform') or '').lower()
    if platform not in VALID_PLATFORMS:
        req.send_json(400, {'error': f'Unknown platform: {platform}'})
        return

    user_message = data.get('messages', [{}])[0].get('content', '')
    link_url    = data.get('link_url', '') or ''
    has_image   = bool(data.get('has_image'))
    judge_model = data.get('judge_model')  # optional: chosen in the UI dropdown
    generator_key = data.get('generator_model')  # optional: which model writes

    # Cache check — a prior generation with this exact key IS the cache entry.
    # A hit returns a real generation (content + id), so a copy of cached
    # content links correctly and can never be orphaned.
    v_ver = feedback_db.voice_version(platform)
    # The key must describe what PRODUCED the text, not only the input, so the
    # channel prompt and the RESOLVED generator are computed before the lookup
    # rather than after it. With an input-only key, asking a second model for a
    # brief the first model had already written returned the first model's post
    # under the second one's name — and the cached row still carried the
    # original model, so the swap was invisible in the data spine too. That is
    # a silent failure of the one experiment /api/compare exists to run.
    channel_template = load_prompt_from_md(platform)
    prompt_version = prompt_hash(channel_template)
    try:
        _gk, _gl, resolved_model, _gf = generators.resolve(generator_key)
    except ValueError as ve:
        req.send_json(400, {'error': str(ve)})
        return
    cache_key = feedback_db.make_cache_key(platform, user_message, link_url,
                                           has_image, v_ver,
                                           resolved_model, prompt_version)
    cached = feedback_db.generation_by_cache_key(cache_key)
    if cached:
        print(f"[cache] HIT  {platform} key={cache_key[:12]}… id={cached['id']}")
        agreement.start_free(cached['id'], cached['generated_content'])
        req.send_json(200, {
            'content': [{'text': cached['generated_content']}],
            'generation_id': cached['id'],
            'from_cache': True,
        })
        return
    print(f"[cache] MISS {platform} key={cache_key[:12]}…  voice_v={v_ver} "
          f"model={resolved_model}")

    # Build prompt entirely server-side — frontend no longer sends system.
    # channel_template and prompt_version are loaded above the cache check,
    # because the key is derived from them.
    system_prompt = voice.with_examples(platform, channel_template)
    # Two parts, not one string — providers.py puts `system` in each API's
    # native slot. Gemini re-concatenates in exactly this order, so its prompt
    # stays byte-identical and its scored history remains comparable.
    user_turn = f"User content to transform:\n{user_message}"

    # Generate via the swappable registry (generators.py). call_gemini keeps
    # thinkingBudget=0 — gemini-2.5-flash counts reasoning tokens against the
    # output budget, which silently truncated mid-length posts mid-sentence.
    try:
        gen = generators.generate(user_turn, model_key=generator_key, system=system_prompt)
        gen_model = gen.get('generator_model') or GEMINI_MODEL
        if not (gen.get('ok') and gen.get('text')):
            # Not a 200: the UI reads content[0] off any OK response.
            req.send_json(502, {'error': gen.get('error') or f'No response from {gen_model}'})
            return
        # Strip ONCE, here — before eval, persist, cache, judge and the UI response,
        # so the heuristic, the judge and the human grade the same bytes the user
        # will publish.
        text = strip_markdown(gen['text'])
        # Then the grounding guard. Seven local models, six channels, one brief: every
        # one invented a weekday or restyled the event, though every channel prompt
        # forbids both in Korean and English. So code answers it. Weekdays and
        # placeholders absent from the brief are deleted; restyle nouns are only
        # flagged, since cutting 세미나 out of a sentence leaves broken Korean.
        text, ground_flags = strip_ungrounded(text, user_message)
        if ground_flags:
            print(f"[ground] {platform} " + ", ".join(f"{k}:{v}" for k, v in ground_flags))
        result = {'content': [{'text': text}], 'generator_model': gen_model,
                  'grounding_flags': ground_flags}
        try:
            result['generation_id'] = _save_free_text(
                platform, text, user_message, link_url, has_image, gen_model,
                prompt_version, v_ver, cache_key, judge_model)
        except Exception as log_err:
            print(f"[gen] log failed for {platform}: {log_err}")
        req.send_json(200, result)
    except Exception as e:
        req.send_json(500, {'error': str(e)})


def compare(req):
    """POST /api/compare: the same request to every configured provider."""
    try:
        payload = req.read_json()
    except Exception as e:
        req.send_json(400, {'error': f'bad json: {e}'})
        return

    platform = (payload.get('platform') or '').lower()
    if platform not in VALID_PLATFORMS:
        req.send_json(400, {'error': f'Unknown platform: {platform}'})
        return

    user_message = (payload.get('messages') or [{}])[0].get('content', '')
    link_url = payload.get('link_url') or ''
    has_image = bool(payload.get('has_image'))

    # Same prompt assembly as /api/gemini so the comparison is apples-to-apples.
    try:
        channel_template = load_prompt_from_md(platform)
    except Exception as e:
        req.send_json(500, {'error': f'prompt load failed: {e}'})
        return
    prompt_version = prompt_hash(channel_template)
    v_ver = feedback_db.voice_version(platform)
    system_prompt = voice.with_examples(platform, channel_template)
    # Two parts, not one string — providers.py puts `system` in each API's
    # native slot. This is the endpoint the model comparison runs through, so
    # flattening here is what made Claude score 36 on a plumbing bug.
    user_turn = f"User content to transform:\n{user_message}"

    # Fan out in parallel. Each provider returns a result dict
    # (see providers.py); failures are surfaced as ok=False rows.
    def run(entry):
        key, model, fn = entry
        result = fn(user_turn, model=model, system=system_prompt)
        # Same strip as the main path, or the comparison would rank models on
        # markdown this pipeline now removes anyway.
        if result.get('ok') and result.get('text'):
            result['text'] = strip_markdown(result['text'])
            result['text'], result['grounding_flags'] = strip_ungrounded(
                result['text'], user_message)
        return key, result

    results = {}
    with ThreadPoolExecutor(max_workers=len(providers.COMPARE_MODELS)) as pool:
        for key, result in pool.map(run, providers.COMPARE_MODELS):
            results[key] = result

    # Log successful generations from each provider so they can be copied
    # and tracked in feedback_db just like a normal Gemini run.
    for key, r in results.items():
        if not r.get('ok'):
            continue
        try:
            eval_result = run_eval(platform, r['text'])
            gen_id = feedback_db.log_generation(
                platform=platform,
                original_input=user_message,
                generated_content=r['text'],
                link_url=link_url,
                has_image=has_image,
                eval_score=eval_result['total'],
                eval_detail=json.dumps(eval_result['criteria']),
                model=r['model'],
                prompt_version=prompt_version,
                voice_version=v_ver,
            )
            r['generation_id'] = gen_id
            r['eval_score'] = eval_result['total']
            print(f"[compare] {platform} {key} model={r['model']} "
                  f"score={eval_result['total']:.1f} cost=${r['cost_usd']:.4f} "
                  f"latency={r['latency_ms']}ms id={gen_id}")
        except Exception as log_err:
            print(f"[compare] log failed for {platform}/{key}: {log_err}")

    req.send_json(200, {'platform': platform, 'results': results})
