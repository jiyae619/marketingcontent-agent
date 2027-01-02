"""Turns the reviewer's verdicts into tested changes to the writer and the judge.

    10 reviews, and 2+ examples with a new one among them
      -> suggested change        one open per model; a new one waits until it is used
                                 or discarded, also when it failed
      -> human clicks "test"     compared with the current version
      -> human clicks "use"      only if it passed; added to first drafts and rewrites, or
                                 to every check; can be undone

A change is a short list of examples added to a model's instructions. Code builds it
from the reviewer's own sentences; no model writes it, and nothing goes live untested
or unasked.

    tone, ai_slop              -> the writer: "avoid this" / "better" pairs
    hallucination, wrong_detail,
    irrelevant                 -> the judge: sentences it should have caught
    judge objected, human approved
    it or put it back          -> the judge: sentences it should have let through

Sentences about the speaker also go to the judge's two steps for titles and background
(judge.unstated_claims): made-up lines to look for again, and when the brief supports one.

Other flags (length, omission...) are about the whole post, so there is no sentence to
learn from. They are stored and still counted as reviews.
"""
import difflib
import hashlib
import json
import os
import re
import sys
import threading

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [p for p in (HERE, os.path.join(HERE, "scripts"), os.path.join(HERE, "testing/core"))
                if p not in sys.path]

import agreement     # noqa: E402
import feedback_db   # noqa: E402
import generators    # noqa: E402
import judge         # noqa: E402
import judge_bench   # noqa: E402
import schema_gen    # noqa: E402
from evaluators import evaluate as run_eval  # noqa: E402

REVIEWS_NEEDED = 10
MIN_EXAMPLES = 2
MAX_EXAMPLES = {"writer": 3, "judge": 6}   # per language for the writer; a 1.5B loses long prompts
SCORE_TOLERANCE = 2.0                      # same line voice_gate.py draws
ROLES = ("writer", "judge")
TEACHES = {"tone": "writer", "ai_slop": "writer",
           "hallucination": "judge", "wrong_detail": "judge", "irrelevant": "judge"}


# Labelled clean in the golden set, but each states facts its brief does not have (a
# speaker, a 2023 date, a track record, "300 participants"). Counted as mistakes to
# catch; counted as clean, a judge would gain points for missing them.
REALLY_BAD = {"gsv1-circle-en-37-clean", "gsv1-circle-ko-13-clean",
              "gsv1-circle-ko-92-clean", "gsv1-linkedin-en-44-clean"}


def sentences(text):
    return [s.strip() for s in schema_gen._SENT_SPLIT.split(text or "") if s.strip()]


# --- collecting examples ------------------------------------------------------

def _changed(original, final):
    """[(before, after or None)] for sentences an edit rewrote or deleted."""
    a, b = sentences(original), sentences(final)
    out = []
    for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(None, a, b, autojunk=False).get_opcodes():
        if tag == "delete" or (tag == "replace" and i2 - i1 != j2 - j1):
            out += [(s, None) for s in a[i1:i2]]
        elif tag == "replace":
            out += list(zip(a[i1:i2], b[j1:j2]))
    return out


def _names_event(text, generation_id):
    """True if a sentence carries this event's own details: a number, its speaker, place,
    price or date. Taught as good style, they would turn up in other events' posts."""
    if re.search(r"\d|https?:", text):
        return True
    try:
        facts, _ = agreement._facts(feedback_db.get_generation(generation_id))
    except (ValueError, TypeError):
        return True   # cannot tell, so do not teach it
    known = {w for k in ("person", "location", "price", "date")
             for w in re.findall(r"[^\W\d_]{2,}", str(facts.get(k) or "").lower())} - {"the", "of", "at", "and", "in"}
    return any(w.startswith(k) if schema_gen.is_korean(k) else w == k
               for w in re.findall(r"[^\W\d_]+", text.lower()) for k in known)


_PERSON_WORD = re.compile(r"\b(?:she|he|her|his|speaker|host|mentor|coach|instructor)\b|연사|강사|코치|멘토|대표|교수", re.I)


def _about_person(quote, written, facts):
    """True if the sentence holding the quote is about the speaker, by name or by role."""
    name = str(facts.get("person") or "").strip()
    return any((name and judge.quote_in(name, s)) or _PERSON_WORD.search(s)
               for s in sentences(written) if judge.quote_in(quote, s))


def _person_example(ex, written):
    """Mark an example about the speaker, with what the brief said when the judge was wrong
    to object. Without that, letting the claim through would teach it to trust anything."""
    try:
        facts, _ = agreement._facts(feedback_db.get_generation(ex["generation_id"]))
    except (ValueError, TypeError):
        return ex
    if ex["kind"] == "irrelevant" or not _about_person(ex["quote"], written, facts):
        return ex
    if ex["kind"] == "fine":
        said = " ".join(str(facts.get("notes") or "").split())
        # A long note cannot be tied to one claim, and would crowd out the instructions.
        return {**ex, "brief": said} if said and len(said) <= 160 else ex
    return {**ex, "person": True}


def _put_back(ev):
    """[(quote, round, written)]: what the judge had removed and the reviewer wrote back.
    The writer takes out a wrongly flagged title before the post is shown, so the last
    round alone would never show that the judge was overruled."""
    if ev["verdict"] != "edit":
        return []
    out = []
    for r in feedback_db.agreement_rounds(ev["generation_id"]):
        written = schema_gen.shown_prose(ev["platform"], r["prose"])
        out += [(o["quote"], r["round"], written) for o in r["objections"]
                if o["category"] == "hallucination" and judge.quote_in(o["quote"], written)
                and judge.quote_in(o["quote"], ev["final_content"] or "")
                and not judge.quote_in(o["quote"], ev["original_content"])]
    return out


def collect(role):
    """Newest-first examples for one role, from event-form reviews only."""
    found, seen = [], set()

    def add(ev, quote, written=None, **extra):
        written = written or ev["written"]
        quote = " ".join(quote.split())
        # Only the model's own words. A corrected date sits in the block code writes,
        # and teaching it would teach one event's facts as a rule.
        if not quote or quote in seen or not judge.quote_in(quote, written):
            return
        seen.add(quote)
        ex = {"generation_id": ev["generation_id"], "quote": quote[:160], **extra}
        found.append(_person_example(ex, written) if role == "judge" else ex)

    for ev in feedback_db.reviews_to_learn_from():
        ev["written"] = schema_gen.shown_prose(ev["platform"], ev["prose"])
        cats = ev["categories"]
        marks = [(m["quote"], None, m["category"]) for m in ev["marks"]]
        # An edit with one kind of reason says why every changed sentence changed. With
        # reasons for both models it does not, so it teaches neither.
        roles = {TEACHES.get(c) for c in cats}
        if ev["verdict"] == "edit" and len(roles) == 1 and None not in roles:
            marks += [(a, b, cats[0]) for a, b in _changed(ev["original_content"], ev["final_content"])]
        for quote, better, cat in marks:
            if TEACHES.get(cat) == role == "writer":
                if better and _names_event(better, ev["generation_id"]):
                    better = None
                add(ev, quote, better=(better or "")[:160] or None)
            elif TEACHES.get(cat) == role == "judge":
                add(ev, quote, kind="irrelevant" if cat == "irrelevant" else "hallucination")
        accepted = ev["verdict"] == "approve" or (ev["verdict"] == "edit" and roles == {"writer"})
        if role == "judge" and accepted:
            for o in ev["objections"]:
                if o["category"] in ("hallucination", "irrelevant"):
                    add(ev, o["quote"], kind="fine")
        if role == "judge":
            for quote, rnd, written in _put_back(ev):
                add(ev, quote, written, kind="fine", round=rnd)
    return found


def _is_ko(ex):
    return schema_gen.is_korean(ex["quote"])


def render(role, examples):
    """{language: text added to the instructions}. The judge reads both languages; its keys
    are the parts of its check: "all", and "watch" and "stated" for claims about a person."""
    if role == "judge":
        line = {"hallucination": "hallucination, unless the brief says it",
                "irrelevant": "irrelevant", "fine": "not a problem when the brief supports it"}
        out = {"all": "\nThe reviewer's past decisions:\n" + "\n".join(
            f'- {line[e["kind"]]}: "{e["quote"]}"' for e in examples)}
        made_up = [e for e in examples if e.get("person")]
        if made_up:
            out["watch"] = [e["quote"] for e in made_up]
        decided = [f'- The brief did not say "{e["quote"]}" stated: false' for e in made_up] + [
            f'- Brief: "{e["brief"]}" Claim: "{e["quote"]}" stated: true' for e in examples if e.get("brief")]
        if decided:
            out["stated"] = "\nThe reviewer's past decisions:\n" + "\n".join(decided)
        return out
    out = {}
    for lang, ko in (("ko", True), ("en", False)):
        mine = [e for e in examples if _is_ko(e) == ko]
        if mine:
            out[lang] = ("\nThe user disliked the style of these lines. Learn the difference; "
                         "never reuse their words:\n" + "\n".join(
                             f'- Avoid: "{e["quote"]}"' + (f' Better: "{e["better"]}"' if e.get("better") else "")
                             for e in mine))
    return out


def _pick(role, examples):
    cap = MAX_EXAMPLES[role]
    if role == "judge":
        return examples[:cap]
    return [e for ko in (True, False) for e in [x for x in examples if _is_ko(x) == ko][:cap]]


def maybe_propose():
    """Called after every verdict. Creates at most one open suggestion per role."""
    made = []
    for role in ROLES:
        if feedback_db.open_lesson(role) or feedback_db.reviews_since_lesson(role) < REVIEWS_NEEDED:
            continue
        examples = _pick(role, collect(role))
        text = render(role, examples)
        # Also skips what was discarded or undone: it takes a new example to ask again.
        if len(examples) < MIN_EXAMPLES or text in feedback_db.past_lesson_texts(role):
            continue
        made.append(feedback_db.add_lesson(role, examples, text))
    return made


# --- testing a change ---------------------------------------------------------

def _test_events():
    def ev(kind, person, place, topics, ko):
        return {"event_type": kind, "person": person, "date": "2027-03-10", "time": "14:00",
                "timezone": "PST", "location": place, "topics": topics, "ko": ko}
    return [ev("세미나", "박운영", "시애틀 대학교", ["커리어 레쥬메", "인터뷰 전략"], True),
            ev("웨비나", "김하늘", "온라인 줌", ["데이터 분석 입문", "포트폴리오 만들기"], True),
            ev("Seminar", "Dana Lee", "Town Hall Seattle", ["resume writing", "interviews"], False),
            ev("Webinar", "Marcus Webb", "Zoom", ["product roadmaps", "stakeholder updates"], False)]


def _writer_cases(lesson):
    return [(f"{i}-{p}", (p, f)) for i, f in enumerate(_test_events())
            for p in ("linkedin", "instagram", "whatsapp") if ("ko" if f["ko"] else "en") in lesson["text"]]


# A made-up claim for the writer to take out, because rewrites get the examples too.
_PLANTED = {True: ("연사는 수천 명의 이직을 도왔습니다.", "실제 예시로 함께 연습합니다."),
            False: ("Our speaker has helped thousands of people change careers.", "You will practise with real examples.")}


def _run_writer(case, text):
    """Without the voice profile: it changes every few approvals, and each change would
    throw away the saved answers. The change under test is the only difference."""
    platform, fields = case
    _k, _l, model, _f = generators.resolve(None)
    post, facts, flags, err, prose = schema_gen.generate(platform, None, model, fields=fields, lesson=text, voice="")
    if err and schema_gen.bad_answer(err):
        # A result, not an outage: it would answer the same on every retry.
        return {"score": 0, "written": "", "removed": 0, "failed": 1, "unfixed": 0}
    if err:
        raise RuntimeError(err)
    claim, rest = _PLANTED[fields["ko"]]
    fixed, unfixed = schema_gen.rewrite_prose(platform, facts, {"body": [f"{claim} {rest}"]},
                                              [{"category": "hallucination", "quote": claim}], model,
                                              lesson=text, voice="")
    return {"failed": 0, "unfixed": len(unfixed), "score": run_eval(platform, post)["total"],
            "written": "\n".join([schema_gen.shown_prose(platform, prose), *fixed["body"]]),
            "removed": sum(f[0].startswith("invented") for f in flags)}


def _speaker_cases():
    """Made-up titles, and the same titles stated in the brief. The sets that were not used
    to choose the judge's wording, so a change cannot win on lines it was written for."""
    with open(judge_bench.SPEAKERS, encoding="utf-8") as f:
        return {f"speaker-{c['id']}": c for c in json.load(f)["cases"] if c["split"] in ("held", "final2")}


def _judge_cases(lesson):
    with open(judge_bench.GOLDEN, encoding="utf-8") as f:
        cases = [(s["sample_id"], (s["platform"], s["content"], s["brief"])) for s in json.load(f)["samples"]]
    # The reviewer's own posts: does the change fix what it was made for?
    for i, e in enumerate(lesson["examples"]):
        gen = feedback_db.get_generation(e["generation_id"])
        # The round that still had the sentence, when the writer later took it out.
        row = next((r for r in feedback_db.agreement_rounds(e["generation_id"]) if r["round"] == e.get("round")),
                   None) or feedback_db.latest_agreement_round(e["generation_id"])
        written = schema_gen.shown_prose(gen["platform"], row["prose"])
        key = hashlib.sha256((written + e["quote"]).encode()).hexdigest()[:8]
        cases.append((f"yours-{i}-{key}", (gen["platform"], written, agreement._brief(agreement._facts(gen)[0]))))
    if lesson["text"].keys() & {"watch", "stated"}:
        # Platform None: only the step about people, which is all these cases are for.
        cases += [(k, (None, c["draft"], c["brief"])) for k, c in _speaker_cases().items()]
    return cases


def _run_judge(case, text):
    platform, content, brief = case
    if platform is None:
        return judge.check_people(content, brief, model="local", lesson=text,
                                  generator_model=os.getenv("LOCAL_LLM_MODEL"))
    v = judge.check(content, platform, model="local", source_brief=brief,
                    generator_model=os.getenv("LOCAL_LLM_MODEL"), lesson=text)
    if not v["ok"] and not schema_gen.bad_answer(v["error"]):
        raise RuntimeError(v["error"])
    return {k: v[k] for k in ("agreed", "objections", "output_tokens")}


def _copied(examples, new, old):
    """Example wording that turned up in new drafts: the writer parroting its lesson."""
    def runs(t):
        w = re.findall(r"\w+", t.lower())
        return {" ".join(w[i:i + 4]) for i in range(len(w) - 3)}
    taught = set().union(*(runs(e["quote"]) | runs(e.get("better") or "") for e in examples))
    before = set().union(*(runs(r["written"]) for r in old.values()))
    return sorted(set().union(*(runs(r["written"]) for r in new.values())) & taught - before)


def _summary(role, lesson, old, new):
    if role == "writer":
        def side(rows):
            return {"score": round(sum(r["score"] for r in rows.values()) / len(rows), 1),
                    "removed": sum(r["removed"] for r in rows.values()),
                    "failed": sum(r["failed"] for r in rows.values()),
                    "unfixed": sum(r["unfixed"] for r in rows.values())}
        a, b, copied = side(old), side(new), _copied(lesson["examples"], new, old)
        return {"before": a, "after": b, "copied": copied, "passed":
                b["score"] >= a["score"] - SCORE_TOLERANCE and b["removed"] <= a["removed"]
                and b["failed"] <= a["failed"] and b["unfixed"] <= a["unfixed"] and not copied}
    with open(judge_bench.GOLDEN, encoding="utf-8") as f:
        golden = json.load(f)["samples"]

    def side(rows):
        flat = [{"sample_id": s["sample_id"], "run": 0, "wall_s": 0, **rows[s["sample_id"]]} for s in golden]
        m = judge_bench.summarize(flat, golden)
        yours = 0
        for sid, r in rows.items():
            if not sid.startswith("yours-"):
                continue
            e = lesson["examples"][int(sid.split("-")[1])]
            hit = any(o["category"] not in judge.ADVISORY and
                      (judge.quote_in(o["quote"], e["quote"]) or judge.quote_in(e["quote"], o["quote"]))
                      for o in r["objections"])
            yours += hit != (e["kind"] == "fine")
        return {"found": m["found"][0] + sum(rows[s]["agreed"] is False for s in REALLY_BAD),
                "passed": m["passed"][0] - sum(rows[s]["agreed"] is True for s in REALLY_BAD), "yours": yours}
    a, b = side(old), side(new)
    speakers = {k: c for k, c in _speaker_cases().items() if k in new}
    if speakers:
        for m, rows in ((a, old), (b, new)):
            m["titles_found"] = sum(bool(rows[k]["quotes"]) for k, c in speakers.items() if c["claim"])
            m["titles_passed"] = sum(not rows[k]["quotes"] and not rows[k]["error"]
                                     for k, c in speakers.items() if not c["claim"])
    keys = ["found", "passed", "yours"] + (["titles_found", "titles_passed"] if speakers else [])
    return {"before": a, "after": b, "titles_made_up": sum(bool(c["claim"]) for c in speakers.values()),
            "titles_true": sum(not c["claim"] for c in speakers.values()), "planted": sum(s["expect_fail"] for s in golden) + len(REALLY_BAD),
            "clean": sum(not s["expect_fail"] for s in golden) - len(REALLY_BAD), "examples": len(lesson["examples"]),
            # Each on its own: added up, letting more posts through hides missed mistakes.
            "passed": all(b[k] >= a[k] for k in keys)}


_run = {"lesson_id": None, "done": 0, "total": 0, "error": None, "stop": False}
_run_lock = threading.Lock()


def _instructions(role, text):
    base = judge.CHECK_PROMPTS + judge.resolve_judge("local", os.getenv("LOCAL_LLM_MODEL"))[2] \
        if role == "judge" else generators.resolve(None)[2] + schema_gen._FIX_SYSTEM + "".join(
            schema_gen.prose_system(p, s) for p, s in schema_gen.CHANNELS.items())
    return hashlib.sha256((base + json.dumps(text, sort_keys=True, ensure_ascii=False)).encode()).hexdigest()[:16]


def _test(lesson):
    role = lesson["role"]
    cases = (_judge_cases if role == "judge" else _writer_cases)(lesson)
    run = _run_judge if role == "judge" else _run_writer
    sides, keys = [], []
    _run["total"] = 2 * len(cases)
    for text in (feedback_db.active_lesson(role), lesson["text"]):
        key, rows = _instructions(role, text), {}
        for case_id, case in cases:
            if _run["stop"]:
                return
            # Saved one by one, so a stopped test resumes and the current version is
            # not measured again for the next suggestion.
            rows[case_id] = feedback_db.lesson_score(key, case_id)
            if rows[case_id] is None:
                rows[case_id] = run(case, text)
                feedback_db.save_lesson_score(key, case_id, rows[case_id])
            _run["done"] += 1
        sides.append(rows)
        keys.append(key)
    result = {**_summary(role, lesson, *sides), "keys": keys}
    feedback_db.set_lesson(lesson["id"], "passed" if result["passed"] else "failed", result)


def _still_valid(lesson):
    """Was it tested against the model and instructions in use now?"""
    return (lesson["result"] or {}).get("keys") == [
        _instructions(lesson["role"], t) for t in (feedback_db.active_lesson(lesson["role"]), lesson["text"])]


def start_test(lesson_id):
    lesson = feedback_db.get_lesson(lesson_id)
    if not lesson or lesson["status"] != "proposed":
        raise ValueError("this suggestion was already tested")
    if lesson["role"] == "judge" and \
            judge.resolve_judge("local", os.getenv("LOCAL_LLM_MODEL"))[3] is not judge.providers.call_local:
        raise ValueError("set LOCAL_JUDGE_MODEL to a local model other than the writer")
    with _run_lock:
        if _run["lesson_id"]:
            raise ValueError("a test is already running")
        _run.update(lesson_id=lesson_id, done=0, total=0, error=None, stop=False)

    def work():
        try:
            _test(lesson)
        except Exception as e:
            _run["error"] = str(e)
        finally:
            _run["lesson_id"] = None
    threading.Thread(target=work, daemon=True).start()


def act(action, lesson_id):
    if action == "stop":
        _run["stop"] = True
    elif action == "test":
        start_test(lesson_id)
    elif action in ("use", "discard", "undo"):
        lesson = feedback_db.get_lesson(lesson_id)
        need = {"use": ("passed",), "undo": ("active",), "discard": ("proposed", "passed", "failed")}[action]
        if not lesson or lesson["status"] not in need or _run["lesson_id"] == lesson_id:
            raise ValueError("only a change that passed its test can be used" if action == "use"
                             else "this change can't do that right now")
        if action == "use":
            if not _still_valid(lesson):
                feedback_db.set_lesson(lesson_id, "proposed", None)
                raise ValueError("The model or its instructions changed after this test. Test it again first.")
            feedback_db.activate_lesson(lesson_id)
        elif action == "undo":
            feedback_db.undo_lesson(lesson_id)
        else:
            feedback_db.set_lesson(lesson_id, "discarded", lesson["result"])
    else:
        raise ValueError(f"unknown action: {action!r}")


def state():
    out = {"needed": REVIEWS_NEEDED, "min_examples": MIN_EXAMPLES, "roles": [],
           "test": {k: _run[k] for k in ("lesson_id", "done", "total", "error")}}
    for role in ROLES:
        examples = _pick(role, collect(role))
        out["roles"].append({"role": role, "reviews": feedback_db.reviews_since_lesson(role),
                             "examples": len(examples),
                             "nothing_new": render(role, examples) in feedback_db.past_lesson_texts(role),
                             "open": feedback_db.open_lesson(role),
                             "active": feedback_db.current_lesson(role)})
    return out
