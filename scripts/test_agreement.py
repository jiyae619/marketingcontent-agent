#!/usr/bin/env python3
"""Tests for the writer/judge loop (agreement.py). No model runs: both are scripted.

    python3 scripts/test_agreement.py
"""
import json, os, sys, tempfile

os.environ.update(LOCAL_ONLY="true", LOCAL_LLM_MODEL="writer:1b", LOCAL_JUDGE_MODEL="judge:4b",
                  LOCAL_LLM_BASE_URL="http://localhost:1/v1")
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [HERE, os.path.dirname(HERE)]
import feedback_db as db  # noqa: E402
db.DB_PATH = os.path.join(tempfile.mkdtemp(prefix="agree_"), "test.db")
db.init_db()
import agreement, judge, providers, schema_gen  # noqa: E402

CHECKS = 0


def check(label, cond, detail=""):
    global CHECKS
    CHECKS += 1
    assert cond, f"FAILED: {label}  {detail}"
    print(f"  ok  {label}")


script, calls = [], []      # script: replies in order; calls: (model, prompt)


def fake_local(prompt, *, model, system=None, **kw):
    if system == judge._LIST_SYSTEM:   # tested in test_judge_bench.py
        return {"ok": True, "text": '{"people": []}', "usage": {}}
    calls.append((model, prompt))
    reply = script.pop(0)
    return {"ok": False, "error": reply["fail"]} if "fail" in reply else \
           {"ok": True, "text": json.dumps(reply, ensure_ascii=False), "usage": {}}


# resolve_judge() holds its own reference to call_local, so patch both.
real = providers.call_local
providers.call_local = fake_local
for v in vars(judge).values():
    if isinstance(v, dict):
        for k, entry in v.items():
            if isinstance(entry, tuple) and real in entry:
                v[k] = tuple(fake_local if x is real else x for x in entry)
if getattr(judge, "call_local", None) is real:
    judge.call_local = fake_local


def verdict(**found):
    """judge reply: category=quote is a problem."""
    return {c: {"found": c in found, "quote": found.get(c, "")} for c in judge.CHECKS}


FIELDS = {"event_type": "seminar", "person": "Dana Lee", "date": "2027-03-10", "time": "14:00", "timezone": "PST",
          "location": "Town Hall", "topics": ["resume writing", "interviews"], "ko": False}
PROSE = {"hook": "Get ready for interviews with Dana Lee.",
         "body": ["Dana Lee wrote three cooking books. You will practise real interview questions."],
         "cta": "Save your seat.", "hashtags": ["careers", "resume", "interviews"]}
BAD = "wrote three cooking books"


def new_post(prose=PROSE):
    facts, grounded, errors = schema_gen.facts_from_fields(FIELDS, ko=False)
    assert not errors, errors
    text, prose, _ = schema_gen.compose("linkedin", facts, grounded, prose)
    gid = db.log_generation(platform="linkedin", original_input=json.dumps(FIELDS, sort_keys=True),
                            generated_content=text, model="writer:1b")
    agreement.start(gid, prose, text)
    script.clear(); calls.clear()
    return gid


print("agreement: first check")
g = new_post()
script[:] = [verdict()]
s = agreement.check(g)
check("no objection means agreed", s["status"] == "agreed" and s["round"] == 0, s)
check("the judge model did the check, not the writer", calls[0][0] == "judge:4b", calls)
check("the judge reads the prose", "practise real interview questions" in calls[0][1])
agreement.check(g)
check("checking twice does not call the model twice", len(calls) == 1)
g = new_post()
script[:] = [verdict(ai_slop="Get ready for interviews")]
s = agreement.check(g)
check("tone is a note, not a veto", s["status"] == "agreed" and s["notes"] and not s["objections"], s)
g = new_post()
script[:] = [{"fail": "connection refused"}, verdict()]
s = agreement.check(g)
check("a judge that is down leaves the post usable and says why",
      s["status"] == "unchecked" and "refused" in s["error"] and s["content"], s)
check("and can be checked again later", agreement.check(g)["status"] == "agreed")

print("agreement: rewrites")
g = new_post()
before = db.get_generation(g)["generated_content"]
script[:] = [verdict(hallucination=BAD), {"text": "You will practise real interview questions."}, verdict()]
check("a made-up fact asks for a rewrite", agreement.check(g)["status"] == "needs_rewrite")
s = agreement.rewrite(g)
check("the writer did the rewrite", calls[1][0] == "writer:1b")
check("only the quoted part was sent", BAD in calls[1][1] and "Save your seat" not in calls[1][1])
check("the rewrite waits for a re-check", s["status"] == "waiting" and s["round"] == 1, s)
check("the rewrite is what the human is shown and compared with",
      db.get_generation(g)["generated_content"] == s["content"] and BAD not in s["content"])
details = [l for l in before.split("\n") if "Town Hall" in l or "2027" in l or "March" in l]
check("the event details are untouched", details and all(l in s["content"] for l in details), details)
check("agreement after a rewrite", agreement.check(g)["status"] == "agreed")
g = new_post()
script[:] = [verdict(hallucination=BAD), {"text": PROSE["body"][0]}]
agreement.check(g)
s = agreement.rewrite(g)
check("a rewrite that keeps the bad words loses that sentence only",
      BAD not in s["content"] and "practise real interview questions" in s["content"]
      and s["removed"] == [BAD], s)

for label, reply in (("swaps a word but keeps the claim", "Dana Lee has three cooking books. You will practise."),
                     ("is cut off", "You will practise real questions and also a Sem")):
    g = new_post()
    script[:] = [verdict(hallucination=BAD), {"text": reply}]
    agreement.check(g)
    s = agreement.rewrite(g)
    check(f"a rewrite that {label} is not used",
          s["removed"] == [BAD] and reply not in s["content"] and "cooking" not in s["content"], s)
g = new_post()
script[:] = [verdict(hallucination=BAD), {"text": "Dana Lee coaches. You will practise. The event is a Sem"}]
agreement.check(g)
s = agreement.rewrite(g)
check("padding after the rewrite is dropped", "You will practise." in s["content"] and "Sem" not in
      s["content"].replace("Seminar", ""), s)

g = new_post()
script[:] = [verdict(hallucination=BAD, ai_slop="Get ready for interviews"), {"text": "You will practise."}]
agreement.check(g)
s = agreement.rewrite(g)
check("a tone note never costs a sentence", "Get ready for interviews" in s["content"] and len(calls) == 2, s)
g = new_post()
before = db.get_generation(g)["generated_content"]
script[:] = [verdict(hallucination=BAD), {"fail": "Local LLM unreachable"}, {"text": "You will practise."}]
agreement.check(g)
s = agreement.rewrite(g)
check("a writer that is down deletes nothing and says so", s["status"] == "not_agreed" and "reached" in s["error"]
      and s["round"] == 0 and db.get_generation(g)["generated_content"] == before, s)
check("and the rewrite can be done later", agreement.rewrite(g)["status"] == "waiting")
g = new_post()
script[:] = [verdict(hallucination=BAD), {"text": "You will practise."}]
agreement.check(g)
import threading  # noqa: E402
got = []
ts = [threading.Thread(target=lambda: got.append(agreement.rewrite(g))) for _ in range(2)]
[t.start() for t in ts]; [t.join() for t in ts]
check("two rewrites at once do the work once", [x["round"] for x in got] == [1, 1] and len(calls) == 2, got)

print("agreement: rewrites and what was learned")
systems = []
real_fake = fake_local
i = db.add_lesson("writer", [{"quote": "x"}], {"en": "\nAvoid: LESSON"})
db.activate_lesson(i)
db.save_voice_profile("linkedin", "Short, plain sentences. Writes in Korean. Uses 3 emojis. Warm and direct.", based_on=0)
check("the form's voice leaves out language, emoji and numbers",
      schema_gen.voice_style("linkedin") == "Short, plain sentences. Warm and direct.", schema_gen.voice_style("linkedin"))
db.save_voice_profile("x", "Plain words. " * 60, based_on=0)
check("and stays short", 200 < len(schema_gen.voice_style("x")) <= schema_gen.VOICE_MAX)
check("no profile adds nothing", schema_gen.voice_style("circle") == "")
orig = schema_gen.call
schema_gen.call = lambda m, system, *a, **k: (systems.append(system), orig(m, system, *a, **k))[1]
script[:] = [PROSE]
schema_gen.generate("linkedin", None, "writer:1b", fields=FIELDS)
g = new_post()
script[:] = [verdict(hallucination=BAD), {"text": "You will practise."}]
agreement.check(g)
agreement.rewrite(g)
check("a first draft and a rewrite both get the examples and the voice", len(systems) == 2 and all(
    "LESSON" in s and "Warm and direct." in s for s in systems), systems)
schema_gen.call = orig
db.undo_lesson(i)

print("agreement: free text")


def free_post(text, brief="Dana Lee talks about resumes on March 10 at 3 PM, Town Hall."):
    gid = db.log_generation(platform="linkedin", original_input=brief, generated_content=text, model="writer:1b")
    agreement.start_free(gid, text)
    agreement.start_free(gid, text)
    script.clear(); calls.clear()
    return gid


FREE = "Dana Lee won five awards.\n\nWhen: March 10, 3 PM\nWhere: Town Hall"
g = free_post(FREE)
script[:] = [verdict(hallucination="won five awards")]
s = agreement.check(g)
check("the judge reads the whole post and the typed brief", FREE in calls[0][1] and "talks about resumes" in calls[0][1])
check("a problem is shown and the post is left alone", s["status"] == "not_agreed" and s["check_only"]
      and s["objections"] and s["content"] == FREE == db.get_generation(g)["generated_content"], s)
check("free text is never rewritten", agreement.rewrite(g)["status"] == "not_agreed" and len(calls) == 1)
check("its sentences are not offered for teaching", s["written"] == [])
n = db.reviews_since_lesson("judge")
db.log_feedback(generation_id=g, platform="linkedin", verdict="approve", original_content=FREE, final_content=FREE)
check("its review stays out of the event-form learning", db.reviews_since_lesson("judge") == n
      and g not in [r["generation_id"] for r in db.reviews_to_learn_from()])
g = free_post("Dana Lee talks about resumes.")
script[:] = [verdict()]
check("a clean free post agrees", agreement.check(g)["status"] == "agreed")

print("agreement: giving up")
g = new_post()
filler = "practise real interview questions"
script[:] = [verdict(irrelevant=filler), {"text": "You will gain value one. Bring questions."},
             verdict(irrelevant="gain value one"), {"text": "Dana Lee won a big award. You will learn."},
             verdict(hallucination="won a big award", irrelevant="You will learn")]
for step in (agreement.check, agreement.rewrite, agreement.check, agreement.rewrite, agreement.check):
    s = step(g)
check("stops after two rewrites", s["status"] == "not_agreed" and s["round"] == 2 and not script, s)
check("a made-up fact never reaches the human", "big award" not in s["content"], s["content"])
check("other objections are shown, not silently cut", "You will learn" in s["content"])
n = len(calls)
agreement.rewrite(g)
check("no third rewrite", len(calls) == n)

print("agreement: guards")
g = new_post()
script[:] = [verdict(irrelevant=filler)]
agreement.check(g)
db.log_feedback(generation_id=g, platform="linkedin", verdict="approve",
                original_content="x", final_content="a real reviewed post")
check("a post the human already reviewed is not rewritten",
      "Already reviewed" in agreement.rewrite(g)["error"] and len(calls) == 1)
g = new_post()
os.environ["LOCAL_JUDGE_MODEL"] = "writer:1b"
s = agreement.check(g)
check("the writer never checks its own post", s["status"] == "unchecked" and not calls, s)
os.environ["LOCAL_JUDGE_MODEL"] = "judge:4b"
g = db.log_generation(platform="x", original_input="{}", generated_content="old", model="writer:1b")
check("posts from before the loop say so", agreement.check(g)["status"] == "unchecked")

print("agreement: judge vs human")
base = db.judge_vs_human()
check("the approves above are counted against the judge's objections",
      base == {"reviews": 2, "same": 0, "judge_missed": 0, "judge_too_strict": 2}, base)
for flag, key in (("hallucination", "judge_missed"), ("ai_slop", "same")):
    g = new_post()
    script[:] = [verdict()]
    agreement.check(g)
    was = db.judge_vs_human()[key]
    db.log_feedback(generation_id=g, platform="linkedin", verdict="edit", flag_category=flag,
                    original_content="a draft", final_content="a changed draft")
    check(f"agreed post edited for {flag} counts as {key}", db.judge_vs_human()[key] == was + 1)

print(f"all {CHECKS} passed")
