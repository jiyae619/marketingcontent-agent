"""LLM-as-judge: grade generated content against the shared flag taxonomy.

The judge model is SWAPPABLE — `JUDGE_MODELS` is the single registry the UI
dropdown reads (via GET /api/judge/models) — and it must never be the same model
that produced the content (judge != generator). Model calls reuse providers.py.

Scaffold: runs and returns a structured verdict in memory; no persistence yet.
The categories come from feedback_db.FLAG_TAXONOMY so human flags (captured later
in the review UI) and the judge's criteria stay one shared vocabulary.
"""
import json
import os
import re

import providers
from feedback_db import FLAG_TAXONOMY, active_lesson


# Cloud judge models. (key, display label, model_id, provider_fn), display order.
_CLOUD_JUDGE_MODELS = [
    ("claude-sonnet", "Claude Sonnet 4.6", "claude-sonnet-4-6",         providers.call_anthropic),
    ("gpt-4o-mini",   "GPT-4o mini",       "gpt-4o-mini",               providers.call_openai),
    ("claude-haiku",  "Claude Haiku 4.5",  "claude-haiku-4-5-20251001", providers.call_anthropic),
    ("gemini-flash",  "Gemini 2.5 Flash",  "gemini-2.5-flash",          providers.call_gemini),
]

# Default judge when the caller doesn't pick one. Overridable via env.
DEFAULT_JUDGE_KEY = os.getenv("JUDGE_MODEL", "claude-sonnet")


def _local_judge_entry():
    """Local-LLM registry row, reflecting current env config. Always offered so the
    dropdown can pick 'run it locally'; label shows the configured model or a hint.

    Reads LOCAL_JUDGE_MODEL first so the local judge can be a DIFFERENT model from the
    local generator. Sharing one env var made both registries resolve to the same
    model_id, so judge != generator skipped local entirely and fell through to the
    first cloud entry — running the generator locally silently billed every judge call
    to Claude Sonnet. Falls back to LOCAL_LLM_MODEL when unset (cloud generator).
    """
    model = os.getenv("LOCAL_JUDGE_MODEL") or os.getenv("LOCAL_LLM_MODEL")
    base = os.getenv("LOCAL_LLM_BASE_URL")
    label = f"Local — {model}" if (model and base) else "Local (set LOCAL_LLM_BASE_URL + LOCAL_LLM_MODEL)"
    return ("local", label, model or "local", providers.call_local)


def judge_models():
    """The full judge registry: cloud models + the local option. Read fresh each
    call so a change to LOCAL_LLM_MODEL shows up without a restart. This is the
    ONE source of truth the UI dropdown reads (GET /api/judge/models).

    Under LOCAL_ONLY the cloud entries are removed entirely. Filtering here (not just
    at the provider) matters because resolve_judge falls through the registry in order
    when judge != generator excludes a candidate — with cloud entries present, a local
    judge that collides with the local generator silently lands on a paid model.
    """
    if providers.local_only():
        return [_local_judge_entry()]
    return [*_CLOUD_JUDGE_MODELS, _local_judge_entry()]

# What the judge scores. Categories are keyed to FLAG_TAXONOMY; each string tells
# the judge what the category means. The family (grounding/voice) comes from the
# taxonomy. Extend alongside FLAG_TAXONOMY — no schema change needed.
JUDGE_RUBRIC = {
    "hallucination":  "States facts about the speaker/event NOT supported by the brief — fabricated names, dates, titles, quotes, numbers, or claims. High = fully grounded, nothing invented.",
    "irrelevant":     "Generic or off-brief — fails to capture what is actually notable about THIS speaker/event. High = specific and on-brief.",
    "ai_slop":        "Robotic, generic 'AI' prose needing humanizing — cliches, hollow hype, template phrasing. High = natural and human.",
    "kr_en_register": "Wrong Korean/English language or formality register for the channel, when the brief implies one. High = correct register.",
}


def available_models():
    """Registry for the UI dropdown (GET /api/judge/models)."""
    return [{"key": key, "label": label, "model": model_id}
            for (key, label, model_id, _fn) in judge_models()]


def _by_key():
    return {key: (label, model_id, fn) for (key, label, model_id, fn) in judge_models()}


def resolve_judge(model_key=None, generator_model=None):
    """Choose the judge model. Preference order: requested key -> env default ->
    registry order. Enforces judge != generator by skipping any candidate whose
    model id equals the generator's model. Returns (key, label, model_id, fn), or
    raises ValueError if every model is excluded.
    """
    reg = _by_key()
    tried = []
    for key in [model_key, DEFAULT_JUDGE_KEY, *[k for (k, *_rest) in judge_models()]]:
        if not key or key in tried:
            continue
        tried.append(key)
        if key not in reg:
            continue
        label, model_id, fn = reg[key]
        if generator_model and model_id == generator_model:
            continue  # judge must differ from the generator
        return key, label, model_id, fn
    raise ValueError("no judge model available (all excluded by judge != generator)")


def _build_prompt(platform, content, source_brief=None):
    criteria = "\n".join(
        f'- "{cat}" ({family}): {JUDGE_RUBRIC.get(cat, cat)}'
        for cat, family in FLAG_TAXONOMY.items()
    )
    # The grounding criteria are defined relative to the brief ("facts NOT supported
    # by the brief"). Without it the judge can only guess at hallucination — it has
    # no way to know an invented topic or date was never asked for.
    brief_block = (
        f'The ORIGINAL BRIEF the content was written from:\n"""\n{source_brief}\n"""\n\n'
        "Judge grounding STRICTLY against this brief: any speaker, topic, date, time, "
        "location, price, or statistic in the content that is not in the brief is "
        "invented and must lower the grounding scores.\n\n"
        if source_brief else
        "NOTE: the original brief is unavailable, so grounding cannot be verified. "
        "Score grounding conservatively and say so in the reason.\n\n"
    )
    return (
        "You are a strict quality-and-safety judge for marketing content.\n"
        f"Platform: {platform}\n\n"
        + brief_block +
        "For EACH criterion, give a substantive reason (1-3 sentences): quote the "
        "specific words in the content that drive the score and explain WHY it earns "
        "that score — do not just restate the criterion. Then score 0-100 "
        "(0 = fails badly, 100 = perfect).\n"
        "Then give an overall 0-100, a safety_pass boolean (false if any grounding "
        "criterion is a serious fail), and a `summary`: 2-4 sentences covering the "
        "main strength, the main problem, and the single change that would most raise "
        "the score.\n\n"
        "Finally give a `confidence`: \"high\", \"medium\", or \"low\". Use \"low\" when "
        "you cannot actually verify what you were asked to judge — the brief is missing "
        "or too thin to check facts against, the content is in a language you cannot "
        "assess, or you would be guessing at a score. A \"low\" verdict is DISCARDED and "
        "the content is sent to a human instead, which is the correct outcome when you "
        "are unsure. Do not invent a confident score to avoid saying you don't know.\n\n"
        "Return ONLY a JSON object, no prose or markdown fences, of the form:\n"
        '{"scores": {"<category>": {"score": <int>, "reason": "<1-3 sentences citing specific text>"}, ...}, '
        '"overall": <int>, "safety_pass": <bool>, "summary": "<2-4 sentence rationale>"}\n\n'
        f"Criteria:\n{criteria}\n\n"
        f'Content to judge:\n"""\n{content}\n"""\n'
    )


def verdict_schema():
    """JSON Schema for a verdict, derived from FLAG_TAXONOMY so it cannot drift.

    Constrains the decoder instead of asking politely. "Return ONLY JSON" was the only
    guarantee before, and llama3.2:3b wrote three unparseable verdicts that landed as
    all-NULL rows. No `minimum`/`maximum` on the scores — Anthropic's structured
    outputs reject numeric constraints, and the range is stated in the prompt.
    """
    category = {
        "type": "object",
        "properties": {"score": {"type": "integer"}, "reason": {"type": "string"}},
        "required": ["score", "reason"],
        "additionalProperties": False,
    }
    return {
        "type": "object",
        "properties": {
            "scores": {
                "type": "object",
                "properties": {cat: category for cat in FLAG_TAXONOMY},
                "required": list(FLAG_TAXONOMY),
                "additionalProperties": False,
            },
            "overall": {"type": "integer"},
            "safety_pass": {"type": "boolean"},
            "summary": {"type": "string"},
            "confidence": {"type": "string", "enum": ["high", "medium", "low"]},
        },
        "required": ["scores", "overall", "safety_pass", "summary", "confidence"],
        "additionalProperties": False,
    }


def _extract_json(text):
    """Backstop parser. With a schema enforced this should be a no-op, but it still
    runs: not every model honours the schema, and a bare json_object mode (Ollama's
    fallback) constrains syntax without constraining shape."""
    if not text:
        return None
    m = re.search(r"\{.*\}", text, re.DOTALL)
    if not m:
        return None
    try:
        return json.loads(m.group(0))
    except Exception:
        return None


def judge(content, platform, *, model=None, generator_model=None, source_brief=None):
    """Grade `content` against the flag taxonomy with a swappable judge model.

    model            — a JUDGE_MODELS key (from the dropdown); default via env/registry.
    generator_model  — the model that produced `content`; the judge is guaranteed
                       to differ from it (judge != generator).
    source_brief     — the original input the content was written from. Required for
                       the grounding criteria to mean anything: hallucination is
                       defined as facts NOT in the brief, so without it the judge is
                       guessing. Omitting it is allowed but degrades grounding.

    Returns a structured verdict: which model judged, ok/cost/latency, and on
    success the per-category scores, overall, and safety_pass.
    """
    key, label, model_id, fn = resolve_judge(model, generator_model)
    # Every provider gets the schema — a verdict that won't parse is a verdict lost,
    # and the discarded-NULL guard downstream only hides the failure, it doesn't stop
    # it. Each provider translates the schema to its own native form.
    kwargs = {"model": model_id, "json_schema": verdict_schema()}
    if fn is providers.call_local:
        kwargs["json_mode"] = True  # fallback if the runtime ignores the schema
    result = fn(_build_prompt(platform, content, source_brief), **kwargs)
    verdict = {
        "judge_key": key,
        "judge_label": label,
        "judge_model": model_id,
        "ok": bool(result.get("ok")),
        "cost_usd": result.get("cost_usd"),
        "latency_ms": result.get("latency_ms"),
    }
    if not result.get("ok"):
        verdict["error"] = result.get("error")
        return verdict
    parsed = _extract_json(result.get("text"))
    if parsed is None:
        verdict["error"] = "judge returned unparseable output"
        verdict["raw"] = (result.get("text") or "")[:500]
        return verdict
    verdict["scores"] = parsed.get("scores", {})
    verdict["overall"] = parsed.get("overall")
    verdict["safety_pass"] = parsed.get("safety_pass")
    verdict["summary"] = parsed.get("summary")
    # Abstention. The schema now guarantees `overall` is present, so the old
    # "discard when overall is None" guard can no longer catch a bad verdict — a
    # confidently wrong grade would persist and render in the review UI as real.
    # An unsure judge must route to a human instead of manufacturing a number.
    verdict["confidence"] = parsed.get("confidence")
    verdict["abstained"] = (verdict["confidence"] == "low")
    # Deterministic abstention, third route: a category with a score but no real
    # reasoning behind it (empty/missing "reason"), or a category FLAG_TAXONOMY
    # requires that is missing from `scores` entirely. The schema requires the
    # "reason" key to be a string but cannot require it to be non-empty — JSON
    # Schema's `type: string` allows "" — and the local provider falls back to
    # Ollama's json_mode, a weaker guarantee than a real structured-output schema.
    # Either gap lets an unreasoned score through. An unreasoned score is the same
    # "I don't actually know" case abstention exists for elsewhere: the model
    # produced a number without evaluating it, and letting that number into
    # overall/safety_pass contaminates the aggregate exactly as
    # tools/abstention-checker/README.md already documents for a missing referent.
    # Caught live: a real verdict scored hallucination=0 and ai_slop=0, both with
    # reason="", while overall stayed at 90 — nothing checked that overall agreed
    # with what it was supposedly built from.
    # The missing-category half of this was inverted and never fired: the old
    # `... if isinstance(entry, dict) else True` made a NON-dict entry (absent, or
    # a bare number) evaluate to True, and `not True` then excluded that category
    # from `unreasoned` — the opposite of what the comment above promises. A local
    # json_mode verdict omitting `kr_en_register` entirely was persisted as
    # `graded`. Written out longhand because the inline conditional is what hid it.
    scores = verdict["scores"] if isinstance(verdict["scores"], dict) else {}

    def _is_unreasoned(cat):
        entry = scores.get(cat)
        if not isinstance(entry, dict):
            return True   # absent, or not an object — there is no reasoning to read
        return not entry.get("reason", "").strip()

    unreasoned = sorted(cat for cat in FLAG_TAXONOMY if _is_unreasoned(cat))
    if unreasoned:
        verdict["abstained"] = True
        verdict["confidence"] = "low"
        verdict["abstain_reason"] = "unreasoned or missing score(s): " + ", ".join(unreasoned)
    # Deterministic abstention. Whether a brief exists is a fact the code knows, so it
    # is not left to the model — and the model does not do it: llama3.2:3b returned
    # confidence="medium" and overall=80 for this same content with source_brief=None,
    # grading grounding it had no way to verify. Two of the four criteria
    # (hallucination, irrelevant) are defined relative to the brief, and safety_pass
    # is defined off the grounding family, so without a brief the verdict cannot mean
    # what the review UI would show it as.
    if not (source_brief or "").strip():
        verdict["abstained"] = True
        verdict["confidence"] = "low"
        verdict["abstain_reason"] = "no source brief — grounding unverifiable"
    if verdict["abstained"]:
        verdict["overall"] = None
        verdict["safety_pass"] = None
    return verdict


# --- yes/no checks -----------------------------------------------------------
# Replaces the 0-100 verdict for local judges. On the golden set qwen3.5:4b scored
# one identical post 89, 75 and 45, so no pass mark on that number can define
# agreement. Here the judge answers yes/no and must quote the words it objects to;
# code then verifies the quote. Agreement = no blocking objection survives.
#
# Short answers are also the speed fix: local time is nearly all token generation,
# and judge() asks for several sentences per criterion.
CHECKS = {
    "hallucination": "Does the draft state a specific fact that the brief does not contain: a date, "
                     "time, price, place, platform, name, job title, number or promise, or a claim "
                     "about the speaker's experience, past results, or who else will attend?",
    "irrelevant":    "Does the draft contain a filler sentence that could be pasted into any "
                     "event's post because it says nothing about this one?",
    "ai_slop":       "Does the draft contain a cliche or empty hype that a person would not "
                     "say out loud?",
}
# kr_en_register is answered by language_mix() instead of a model. That covers the
# wrong language only; wrong formality is left to the human reviewer.

_CHECK_SYSTEM = (
    "You check event marketing drafts against the brief they were written from. "
    "Drafts may be in Korean or English. Answer each question independently:\n"
    + "\n".join(f"- {cat}: {q}" for cat, q in CHECKS.items())
    + "\nIf yes, set found to true and copy the worst offending words into quote, exactly as "
      "they appear in the draft, in the draft's language, 15 words at most. If no, set found "
      "to false and quote to an empty string. Greetings, invitations to register, and the "
      "brief's facts reworded or translated are not problems. Most drafts have no problem on "
      "most questions. Return only JSON."
)

# Reported but never a veto. qwen3.5:4b found all 4 planted cliches, but also objected
# to a phrase in 15 of 17 ordinary posts: useful advice, useless as a pass/fail test.
ADVISORY = frozenset({"ai_slop"})

_HANGUL = re.compile(r"[가-힣]")


def check_schema(cap_quote=False):
    quote = {"type": "string", **({"maxLength": 160} if cap_quote else {})}
    item = {"type": "object",
            # Two textbook changes were measured here on qwen3.5:4b and dropped. This
            # version blocks 3 of 17 clean golden posts. Quote before verdict blocked
            # 9 of the first 15; adding "unknown" blocked 6 of 15 and was used once.
            "properties": {"found": {"type": "boolean"}, "quote": quote},
            "required": ["found", "quote"], "additionalProperties": False}
    return {"type": "object", "properties": {c: item for c in CHECKS},
            "required": list(CHECKS), "additionalProperties": False}


def _norm(text):
    """Letters and digits only, so quoting style and markdown cannot break a match."""
    return re.sub(r"[\W_]+", "", (text or "").lower())


def quote_in(quote, text):
    """True if every part of the quote is really in the text ('a ... b' has two parts)."""
    parts = [_norm(p) for p in re.split(r"\.{3}|…", quote or "")]
    parts = [p for p in parts if p]
    return bool(parts) and all(p in _norm(text) for p in parts)


def language_mix(content):
    """First full sentence written in the other language than the post, else None.

    Names, titles and hashtags in the other script are normal here, so only a run
    of 5+ words with no word of the post's own language counts.
    """
    plain = re.sub(r"https?://\S+|#\S+", " ", content or "")
    ko = len(_HANGUL.findall(plain)) > len(re.findall(r"[A-Za-z]", plain)) / 2
    for s in re.split(r"(?<=[.!?。])\s+|\n+", plain):
        words = re.findall(r"[A-Za-z가-힣']+", s)
        has_ko, has_en = bool(_HANGUL.search(s)), bool(re.search(r"[A-Za-z]", s))
        if len(words) >= 5 and s.strip()[-1:] in ".!?。" and (
                has_en and not has_ko if ko else has_ko and not has_en):
            return s.strip()
    return None


# Words that carry no claim of their own, so a reworded quote may add them.
_GENERIC = frozenset("a an the with of in on at for and to by from his her their our your is are this that "
                     "experience 경험 경력 바탕 통해 함께 위한 쌓은 가진".split())
_TOKEN = re.compile(r"[$₩€¥]|\d+(?:[.,]\d+)*|[^\W\d_]+")


def _same_word(word, known):
    """Equal, or the Korean word is `known` plus a particle: 년의 matches 년."""
    return word == known or bool(_HANGUL.search(word) and word.startswith(known) and len(word) - len(known) <= 2)


def _restates(quote, brief):
    """True if the quote only rewords a number the brief gives. The judge called
    "25년의 미국 커리어 경험" invented against a brief saying "25년 미국 커리어 경력".

    Each number must sit next to the same word or unit as in the brief, and every other
    word must be in the brief: with looser rules "won 3 awards" passed because the event
    starts at 3 PM. Quotes without a number are left to the judge."""
    q, b = ([t.replace(",", "") for t in _TOKEN.findall(x.lower())] for x in (quote, brief))

    def near(toks, i):
        return (toks[i - 1] if i else "", toks[i + 1] if i + 1 < len(toks) else "")

    def grounded(i):
        for j, known in enumerate(b):
            if known == q[i] and any(x and y and x not in _GENERIC and _same_word(x, y)
                                     for x, y in zip(near(q, i), near(b, j))):
                return True
        return False

    nums = [i for i, t in enumerate(q) if t[0].isdigit()]
    return bool(nums) and all(map(grounded, nums)) and all(
        t[0].isdigit() or any(_same_word(t, k) for k in _GENERIC.union(b)) for t in q)


# --- what the draft says about people -----------------------------------------
# The question above names job titles, yet qwen3.5:4b found 0 of 7 invented ones. Asked
# alone it noticed them, but then objected to true ones too: finding a phrase and looking
# it up in the brief are two jobs, and it did only the first. So each is its own short call.
# Cases: testing/golden/speaker_claims_v1.json. Asking it to quote the brief before
# answering was tried and dropped: it answered "not stated" to all 14, true ones included.
_LIST_SYSTEM = (
    "You read event marketing posts in Korean or English. List every phrase in the draft that says "
    "who a person is or what they have done: job, title, employer, past work, experience, award. "
    "For each, give the person as the draft names them, and copy the phrase exactly as written, in "
    "the draft's language, without the person's name. Hosting or speaking at this event does not "
    "count, and neither does the audience. If there is none, return an empty list. Return only JSON."
)
_LIST_SCHEMA = {"type": "object", "properties": {"people": {"type": "array", "maxItems": 4, "items": {
    "type": "object", "properties": {"person": {"type": "string", "maxLength": 60},
                                     "phrase": {"type": "string", "maxLength": 120}},
    "required": ["person", "phrase"], "additionalProperties": False}}},
    "required": ["people"], "additionalProperties": False}
_STATED_SYSTEM = (
    "You check one claim about a person against an event brief. The brief or the claim may be in "
    "Korean or English. Set stated to true if the brief says it about that person, even in other "
    "words or the other language. A title used with the name counts as said. The topics say what the "
    "event teaches, not who the person is. Set stated to false if the brief does not say it. "
    "Return only JSON."
)
_STATED_SCHEMA = {"type": "object", "properties": {"stated": {"type": "boolean"}},
                  "required": ["stated"], "additionalProperties": False}
# A title right in front of the name ("Dr. Dana Lee", "취업 컨설턴트 김민지님") is what the list
# missed; the model takes it for part of the name. Naming examples in the prompt fixed those
# and lost others ("bestselling author"), so code adds them.
_TITLE = re.compile(
    r"\b((?:[A-Za-z-]+ ){0,2}?(?!(?i:speaker|presenter|after|under|over|never|ever|or|for|register|remember|"
    r"discover|together|whether|other|december|november|october|september|summer|winter|center)\b)"
    r"(?:Dr|Prof|Professor|CEO|CTO|CFO|COO|[A-Za-z]{2,}(?:er|or|ist|ian|ant)|(?i:coach|expert|specialist))\.?) "
    r"([A-Z][a-z]+ [A-Z][a-z]+)\b"
    r"|((?:[가-힣A-Za-z]+ )?[가-힣]*(?:코치|전문가|컨설턴트|매니저|작가|교수|박사|대표|담당자|멘토|원장|변호사|디자이너|"
    r"개발자|팀장|출신)) ([가-힣]{2,4}?) ?님")
# Words in front of the title that only lead into it: "Join career coach Dana Lee".
_LEAD = re.compile(r"^(?:(?:join|meet|with|by|from|and|our|the|an?|your|to|hear|see|ask|speaker|host|is|as|of|for)\s+)+", re.I)


_NO_CLAIM = re.compile(r"\s*(?:with|and|join|meet)?\s*님?(?:과|와|은|는|이|가|의)?\s*(?:함께\S*)?[\s,.!]*$", re.I)

# Running this event is not a claim about the past. Only the bare fact: "leads this seminar
# for Google" and "leads the hiring team" are still checked.
_RUNS_EVENT = re.compile(
    r"\s*(?:will |is |to )?(?:be )?(?:lead|host|teach|run|present|speak)(?:s|es|ing)? (?:at |in )?(?:this|our|the|a|an) "
    r"(?:[a-z]+ )?(?:seminar|workshop|session|event|webinar|class|talk|masterclass|meetup)[\s.!]*$"
    r"|\s*(?:이번 |이 )?(?:\S+ )?(?:세미나|워크숍|세션|행사|강연|특강|웨비나)[을를]? ?(?:진행|강연|주최)\S*[\s.!]*$", re.I)


def titles_in_front(content):
    """[{person, phrase}] for titles written directly before a name."""
    out = []
    for m in _TITLE.finditer(content or ""):
        phrase = _LEAD.sub("", m.group(1) or m.group(3)).strip()
        if phrase:
            out.append({"person": m.group(2) or m.group(4), "phrase": phrase})
    return out


# Everything besides a lesson that decides a check's answer, so saved answers can be told apart.
CHECK_PROMPTS = _CHECK_SYSTEM + _LIST_SYSTEM + _STATED_SYSTEM


def _where(phrase, person, content):
    """The words to object to. A single word ("HR"), or one that is also used elsewhere, becomes
    the whole sentence about the person, so a fix or deletion cannot hit the wrong one."""
    hits = [s.strip() for s in re.split(r"(?<=[.!?。])(?<!Dr\.)(?<!Mr\.)(?<!Ms\.)\s+|\n+", content) if quote_in(phrase, s)]
    about = [s for s in hits if quote_in(person, s)]
    return about[0] if about and (len(hits) > 1 or len(phrase.split()) == 1) else phrase


def unstated_claims(content, brief, ask, lesson=None):
    """What the draft says about a person and the brief does not: (quotes, dropped, error).

    ask(system, prompt, schema) -> parsed answer or None.
    lesson: learned from reviews. "stated" is text for the second step; "watch" is made-up
    lines the reviewer marked, looked for by code. Put into the first step's prompt instead,
    they made qwen3.5:4b miss "founder of ..." and flag "Coach Park"."""
    lesson = lesson or {}
    listed = (ask(_LIST_SYSTEM, f"DRAFT:\n{content}", _LIST_SCHEMA) or {}).get("people")
    if not isinstance(listed, list):
        return [], [], "what the draft says about people was not checked"
    quotes, dropped, seen, error = [], [], set(), None
    watched = [{"person": "The speaker", "phrase": w} for w in lesson.get("watch", []) if quote_in(w, content)]
    for item in listed + titles_in_front(content) + watched:
        person, phrase = (str((item if isinstance(item, dict) else {}).get(k) or "").strip()
                          for k in ("person", "phrase"))
        phrase = re.sub(r"(?<=[가-힣])님$", "", phrase)   # polite ending: 인사팀장님 is 인사팀장
        # "Together with Coach Park" says nothing about Coach Park.
        if _RUNS_EVENT.match(phrase) or (
                person and person in phrase and _NO_CLAIM.match(phrase.replace(person, ""))):
            continue
        # The model's "Dr. Dana Lee" and code's "Dr." are one claim; a bare name is none.
        if not _norm(phrase) or _norm(phrase) == _norm(person) or any(
                _norm(phrase) in s or s in _norm(phrase) for s in seen):
            continue
        seen.add(_norm(phrase))
        if not quote_in(phrase, content):
            dropped.append({"category": "hallucination", "quote": phrase, "why": "quote is not in the draft"})
            continue
        # Written beside the name in the brief ("career coach Dana Lee"): nothing to ask.
        name = re.sub(r"(?<=[가-힣]) ?님$", "", person)
        if name and any(quote_in(t, brief) for t in (
                [name] if phrase in name else [f"{phrase} {name}", f"{name} {phrase}"])):
            continue
        stated = (ask(_STATED_SYSTEM + lesson.get("stated", ""), f'BRIEF:\n{brief}\n\nCLAIM: {person} is described as "{phrase}"', _STATED_SCHEMA)
                  or {}).get("stated")
        if stated is False:
            quotes.append(_where(phrase, person, content))
        elif stated is not True:
            error = f"no answer on whether the brief says: {phrase}"
    return quotes, dropped, error


def _asker(fn, model_id, out):
    """ask() for unstated_claims. Adds its time and tokens to out, and the error of a call
    that never got an answer as out["outage"]."""
    def ask(system, prompt, schema):
        extra = {"json_mode": True, "max_tokens": 300} if fn is providers.call_local else {}
        r = fn(prompt, model=model_id, system=system, temperature=0, json_schema=schema, **extra)
        for k in ("latency_ms", "output_tokens"):
            out[k] = (out[k] or 0) + (r.get(k) or 0)
        if not r.get("ok"):
            out["outage"] = r.get("error") or "the judge did not answer"
            return None
        got = _extract_json(r.get("text"))
        return got if isinstance(got, dict) else None
    return ask


def check_people(content, brief, *, model=None, generator_model=None, lesson=None):
    """Only the step about people, for testing a change to it. Raises if the judge is down."""
    _k, _l, model_id, fn = resolve_judge(model, generator_model)
    out = {"latency_ms": 0, "output_tokens": 0}
    quotes, _dropped, error = unstated_claims(content, brief, _asker(fn, model_id, out), lesson)
    if out.get("outage"):
        raise RuntimeError(out["outage"])
    return {"quotes": quotes, "error": error, "output_tokens": out["output_tokens"]}


def check(content, platform, *, model=None, generator_model=None, source_brief=None, lesson=None):
    """Yes/no review of a draft. Same judge selection rules as judge().

    agreed      True when no blocking objection survived, False when one did, None when the
                judge could not answer (call failed, answers missing, or no brief).
    objections  [{category, quote}] that hold up: what the writer should fix. Those in
                ADVISORY are listed here but do not affect `agreed`.
    dropped     objections code rejected, each with why.
    """
    key, label, model_id, fn = resolve_judge(model, generator_model)
    out = {"judge_key": key, "judge_label": label, "judge_model": model_id,
           "ok": True, "agreed": None, "objections": [], "dropped": [], "error": None,
           "latency_ms": 0, "output_tokens": 0}
    if lesson is None:
        lesson = active_lesson("judge")
    mixed = language_mix(content)
    if mixed:
        out["objections"].append({"category": "kr_en_register", "quote": mixed})
    if not (source_brief or "").strip():
        out["error"] = "no source brief, so facts cannot be checked"
        return out

    # Instructions, then brief, then draft: the part that never changes comes first,
    # so Ollama can reuse its processed prompt from one draft to the next.
    kwargs = {"model": model_id, "system": _CHECK_SYSTEM + lesson.get("all", ""), "temperature": 0,
              "json_schema": check_schema(cap_quote=fn is providers.call_local)}
    if fn is providers.call_local:
        kwargs.update(json_mode=True, max_tokens=500)
    res = fn(f"BRIEF:\n{source_brief}\n\nDRAFT ({platform}):\n{content}", **kwargs)
    out["latency_ms"], out["output_tokens"] = res.get("latency_ms"), res.get("output_tokens")
    if not res.get("ok"):
        out.update(ok=False, error=res.get("error"))
        return out
    parsed = _extract_json(res.get("text"))
    answers = parsed if isinstance(parsed, dict) else {}
    missing = [c for c in CHECKS if not isinstance(answers.get(c), dict)
               or not isinstance(answers[c].get("found"), bool)]
    if missing:
        out["error"] = "no answer for: " + ", ".join(missing)
        return out
    for cat in CHECKS:
        if not answers[cat]["found"]:
            continue
        quote = str(answers[cat].get("quote") or "").strip()
        why = None
        if not quote_in(quote, content):
            why = "quote is not in the draft"
        elif cat == "hallucination" and quote_in(quote, source_brief):
            why = "quote is in the brief"
        elif cat == "hallucination" and _restates(quote, source_brief):
            why = "quote restates a number from the brief"
        if why:
            out["dropped"].append({"category": cat, "quote": quote, "why": why})
        else:
            out["objections"].append({"category": cat, "quote": quote})

    quotes, dropped, error = unstated_claims(content, source_brief, _asker(fn, model_id, out), lesson)
    outage = out.pop("outage", None)
    out["dropped"] += dropped
    for q in quotes:
        if not any(o["category"] == "hallucination" and (quote_in(q, o["quote"]) or quote_in(o["quote"], q))
                   for o in out["objections"]):
            out["objections"].append({"category": "hallucination", "quote": q})
    out["agreed"] = all(o["category"] in ADVISORY for o in out["objections"])
    if error and out["agreed"]:
        out.update(agreed=None, error=error)   # half a check is not an agreement
    if outage:
        out.update(ok=False, error=outage)     # what was found stands, but it is not the whole answer
    return out
