"""Writer/judge agreement loop.

    Event form
    draft -> judge.check() -> agreed                      shown to the human
                           -> object -> rewrite -> check  at most MAX_REWRITES times
                              still object                invented sentences deleted, shown
                                                          as not agreed
                              writer unreachable          shown as not agreed, unchanged
                           -> no answer                   shown, marked unchecked

    Free text
    post  -> judge.check() -> agreed / object / no answer  shown, never changed: the model
                                                           wrote the dates and places too,
                                                           so a deletion could cost a real one

Agreement never means "approved": every outcome ends at the human reviewer, and a
post the two models could not settle is shown with the reasons, never hidden.

State lives in feedback_db.agreement_rounds, one step per call, so the caller decides
the order (see /api/agreement/* in routes/judging.py) and an interrupted loop can resume.
"""
import json
import os
import sys
import threading

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [p for p in (HERE, os.path.join(HERE, "scripts"), os.path.join(HERE, "testing/core"))
                if p not in sys.path]

import feedback_db  # noqa: E402
import judge        # noqa: E402
import providers    # noqa: E402
import schema_gen   # noqa: E402
from evaluators import evaluate as run_eval  # noqa: E402

MAX_REWRITES = 2

# One step at a time per post. A reload can ask for a rewrite that is already running;
# the second request waits, then finds the work done.
_locks, _locks_guard = {}, threading.Lock()


def _lock(generation_id):
    with _locks_guard:
        return _locks.setdefault(generation_id, threading.Lock())


def start(generation_id, prose, content):
    feedback_db.add_agreement_round(generation_id, 0, prose, content)


def start_free(generation_id, content):
    """Queue a Free text post for one check. Safe to repeat, e.g. for a cached post."""
    with _lock(generation_id):
        if feedback_db.latest_agreement_round(generation_id) is None:
            start(generation_id, {"free": content}, content)


def has_judge(generator_model):
    """True when a local judge other than the writer is set up."""
    # Local judge only. resolve_judge() falls through to a paid model when the local
    # one is excluded, and this runs on every post without anyone asking for it.
    try:
        return judge.resolve_judge("local", generator_model)[3] is providers.call_local
    except ValueError:
        return False


def _is_free(row):
    return "free" in row["prose"]


def _state(row, error=None):
    if row is None:
        return {"status": "unchecked", "round": None, "content": None, "objections": [],
                "notes": [], "removed": [], "written": [],
                "error": error or "This saved post is older than the judge check."}
    if error:   # an objection still stands when its rewrite could not be made
        status = "not_agreed" if row["verdict"] == "object" else "unchecked"
    elif row["verdict"] == "object":
        status = "needs_rewrite" if row["round"] < MAX_REWRITES and not _is_free(row) else "not_agreed"
    else:
        status = row["verdict"] or "waiting"
    return {"status": status, "round": row["round"], "content": row["content"],
            "objections": [o for o in row["objections"] if o["category"] not in judge.ADVISORY],
            "notes": [o for o in row["objections"] if o["category"] in judge.ADVISORY],
            "removed": row["removed"], "error": error, "check_only": _is_free(row),
            # The model's own sentences, so a reviewer can point at the wrong one. Only
            # event-form reviews are learned from sentence by sentence.
            "written": [] if _is_free(row) else [s for s in schema_gen._SENT_SPLIT.split(
                schema_gen.shown_prose(row["platform"], row["prose"])) if s.strip()]}


def _facts(gen):
    fields = json.loads(gen["original_input"])
    facts, grounded, errors = schema_gen.facts_from_fields(fields, ko=bool(fields.get("ko")))
    if errors:
        raise ValueError(f"field errors: {errors}")
    return facts, grounded


def _brief(facts):
    """The facts as the judge reads them. The event type is given in both languages
    so a Korean label for an English brief is not taken for an invention."""
    label = schema_gen.EVENT_TYPES.get(facts.get("event_type"), ())[:2]
    lines = [("Event", " / ".join(label)), ("Speaker", facts.get("person")),
             ("Date", facts.get("date")), ("Time", facts.get("time")),
             ("Place", facts.get("location")), ("Price", facts.get("price") or "not stated"),
             ("Registration link", facts.get("link")),
             ("Topics", "; ".join(str(t) for t in facts.get("topics") or [])),
             ("Notes", facts.get("notes"))]
    return "\n".join(f"{k}: {v}" for k, v in lines if v)


def _save_content(gen, content):
    if content != gen["generated_content"]:
        ev = run_eval(gen["platform"], content)
        feedback_db.update_generation_content(gen["id"], content, ev["total"],
                                              json.dumps(ev["criteria"]))


def check(generation_id):
    """Have the judge review the latest draft. Repeating a finished check is free."""
    with _lock(generation_id):
        return _check(generation_id)


def rewrite(generation_id):
    """Have the writer fix what the judge quoted, as a new round to be checked."""
    with _lock(generation_id):
        return _rewrite(generation_id)


def _check(generation_id):
    gen, row = feedback_db.get_generation(generation_id), feedback_db.latest_agreement_round(generation_id)
    if row is None or row["verdict"]:
        return _state(row)
    if not has_judge(gen["model"]):
        return _state(row, "The judge must be a different local model from the writer. "
                           "Set LOCAL_JUDGE_MODEL.")
    prose = row["prose"]
    if _is_free(row):
        draft, brief = prose["free"], gen["original_input"]
    else:
        facts, grounded = _facts(gen)
        draft, brief = schema_gen.shown_prose(gen["platform"], prose), _brief(facts)
    v = judge.check(draft, gen["platform"], model="local", generator_model=gen["model"], source_brief=brief)
    if v["agreed"] is None:
        return _state(row, v["error"])   # not saved, so the next check tries again
    verdict = "agreed" if v["agreed"] else "object"
    content, removed = row["content"], row["removed"]
    invented = [o["quote"] for o in v["objections"] if o["category"] == "hallucination"]
    if (verdict == "object" and row["round"] >= MAX_REWRITES and invented and not _is_free(row)
            and not feedback_db.has_feedback(generation_id)):
        # Out of tries. A made-up fact must not reach the reader, so its sentence goes.
        # The verdict stays "object": nobody has re-read the post since.
        prose = {**prose, "hook": schema_gen.delete_quoted(prose.get("hook"), invented),
                 "body": [schema_gen.delete_quoted(b, invented) for b in prose.get("body") or []],
                 "cta": schema_gen.delete_quoted(prose.get("cta"), invented)}
        content, prose, _flags = schema_gen.compose(gen["platform"], facts, grounded, prose)
        removed = removed + invented
        _save_content(gen, content)
    feedback_db.finish_agreement_round(
        generation_id, row["round"], verdict=verdict, objections=v["objections"],
        judge_model=v["judge_model"], prose=prose, content=content, removed=removed)
    return _state(feedback_db.latest_agreement_round(generation_id))


def _rewrite(generation_id):
    gen, row = feedback_db.get_generation(generation_id), feedback_db.latest_agreement_round(generation_id)
    if _state(row)["status"] != "needs_rewrite":
        return _state(row)
    if feedback_db.has_feedback(generation_id):
        return _state(row, "Already reviewed, so it was left as it is.")
    facts, grounded = _facts(gen)
    # Tone notes are advice. Sent along, a failed rewrite would delete their sentence.
    blocking = [o for o in row["objections"] if o["category"] not in judge.ADVISORY]
    try:
        prose, removed = schema_gen.rewrite_prose(gen["platform"], facts, row["prose"],
                                                  blocking, gen["model"])
    except schema_gen.WriterUnavailable as e:
        # No round saved and nothing deleted, so generating again picks up from here.
        return _state(row, f"The writer could not be reached, so this was not rewritten ({e}).")
    if feedback_db.has_feedback(generation_id):   # reviewed while the writer was working
        return _state(row, "Already reviewed, so it was left as it is.")
    content, prose, _flags = schema_gen.compose(gen["platform"], facts, grounded, prose)
    feedback_db.add_agreement_round(generation_id, row["round"] + 1, prose, content,
                                    row["removed"] + removed)
    _save_content(gen, content)
    return _state(feedback_db.latest_agreement_round(generation_id))
