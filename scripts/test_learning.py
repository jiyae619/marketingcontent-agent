#!/usr/bin/env python3
"""Tests for learning.py: reviews -> suggested change -> test -> use / undo.
No model runs; the writer and judge are scripted.

    python3 scripts/test_learning.py
"""
import json, os, sys, tempfile, time

os.environ.update(LOCAL_ONLY="true", LOCAL_LLM_MODEL="writer:1b", LOCAL_JUDGE_MODEL="judge:4b",
                  LOCAL_LLM_BASE_URL="http://localhost:1/v1")
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [HERE, os.path.dirname(HERE)]
import feedback_db as db  # noqa: E402
db.DB_PATH = os.path.join(tempfile.mkdtemp(prefix="learn_"), "test.db")
db.init_db()
import judge, learning as L, providers, schema_gen  # noqa: E402

CHECKS = 0


def check(label, cond, detail=""):
    global CHECKS
    CHECKS += 1
    assert cond, f"FAILED: {label}  {detail}"
    print(f"  ok  {label}")


FIELDS = {"event_type": "Seminar", "person": "Dana Lee", "date": "2027-03-10", "time": "14:00",
          "timezone": "PST", "location": "Town Hall", "topics": ["resume writing"], "ko": False}


def post(body, objections=(), verdict="agreed"):
    facts, grounded, _ = schema_gen.facts_from_fields(FIELDS, ko=False)
    prose = {"hook": "Get your resume ready.", "body": [body], "cta": "Save your seat.",
             "hashtags": ["a", "b", "c"]}
    text, prose, _ = schema_gen.compose("linkedin", facts, grounded, prose)
    gid = db.log_generation(platform="linkedin", original_input=json.dumps(FIELDS),
                            generated_content=text, model="writer:1b")
    db.add_agreement_round(gid, 0, prose, text)
    db.finish_agreement_round(gid, 0, verdict=verdict, objections=list(objections),
                              judge_model="judge:4b", prose=prose, content=text, removed=[])
    return gid, text


def review(gid, text, verdict="approve", final=None, cats=(), marks=()):
    return db.log_feedback(generation_id=gid, platform="linkedin", verdict=verdict,
                           original_content=text, final_content=None if verdict == "reject" else final or text,
                           flag_categories=list(cats), marks=list(marks))


print("learning: what a review teaches")
g, t = post("She once coached the national team.")
review(g, t, "reject", cats=["hallucination", "tone"],
       marks=[{"quote": "She once coached the national team.", "category": "hallucination"},
              {"quote": "Get your resume ready.", "category": "tone"}])
check("a marked made-up sentence goes to the judge",
      [(e["quote"], e["kind"]) for e in L.collect("judge")] == [("She once coached the national team.", "hallucination")])
check("a marked tone sentence goes to the writer", [e["quote"] for e in L.collect("writer")] == ["Get your resume ready."])
g, t = post("Supercharge your journey with us.")
review(g, t, "edit", t.replace("Supercharge your journey with us.", "Bring your resume and we will fix it.")
       .replace("Town Hall", "City Hall"), cats=["ai_slop"])
w = L.collect("writer")
check("a tone edit teaches before and after", w[0]["quote"] == "Supercharge your journey with us."
      and w[0]["better"] == "Bring your resume and we will fix it.", w)
check("a corrected detail is never a style example", not any("Hall" in e["quote"] for e in w), w)
g, t = post("Unlock your potential with us.")
review(g, t, "edit", t.replace("Unlock your potential with us.", "Dana will read it at the Hall."), cats=["tone"])
w = L.collect("writer")
check("a replacement naming this event is not taught", w[0]["quote"].startswith("Unlock") and w[0]["better"] is None, w[0])
db.log_feedback(generation_id=g, platform="linkedin", verdict="approve", original_content=t, final_content=t)
g, t = post("You will leave with a plan.")
review(g, t, "edit", t.replace("You will leave with a plan.", "Bring a laptop."), cats=["tone", "hallucination"])
check("an edit with mixed reasons teaches neither", not any("plan" in e["quote"] for r in L.ROLES for e in L.collect(r)))
g, t = post("Dana Lee reviews resumes live.", [{"category": "hallucination", "quote": "reviews resumes live"}], "object")
review(g, t)
check("an objection the human overruled teaches the judge to let it pass",
      L.collect("judge")[0] == {"generation_id": g, "quote": "reviews resumes live", "kind": "fine"})
try:
    review(g, t, "reject", cats=["tone"], marks=[{"quote": "x", "category": "hallucination"}])
    check("a mark needs one of the picked reasons", False)
except ValueError:
    check("a mark needs one of the picked reasons", True)

ex = {e["quote"]: e for e in L.collect("judge")}
check("a made-up line about the speaker also teaches the title check", ex["She once coached the national team."]["person"])
check("letting a claim through teaches the title check only with what the brief said", "brief" not in ex["reviews resumes live"]
      and "stated" not in L.render("judge", [ex["reviews resumes live"]]))
FIELDS["notes"] = "Dana has a PhD in biology."
g, t = post("Dr. Dana Lee reviews your resume.", [{"category": "hallucination", "quote": "Dr. Dana Lee reviews your resume."}], "object")
_f, _g, _ = schema_gen.facts_from_fields(FIELDS, ko=False)
t2, p2, _ = schema_gen.compose("linkedin", _f, _g, {"hook": "Get your resume ready.", "body": ["Dana Lee reviews your resume."],
                                                    "cta": "Save your seat.", "hashtags": ["a", "b", "c"]})
db.add_agreement_round(g, 1, p2, t2)
db.finish_agreement_round(g, 1, verdict="agreed", objections=[], judge_model="judge:4b", prose=p2, content=t2, removed=[])
db.log_feedback(generation_id=g, platform="linkedin", verdict="approve", original_content=t2, final_content=t2)
check("a title that stayed out teaches nothing", not any(e["generation_id"] == g for e in L.collect("judge")))
db.log_feedback(generation_id=g, platform="linkedin", verdict="edit", original_content=t2, final_content=t, flag_categories=["omission"])
back = L.collect("judge")[0]
check("a title the reviewer puts back was wrongly flagged", (back["generation_id"], back["kind"], back["round"], back["brief"])
      == (g, "fine", 0, "Dana has a PhD in biology."), back)
check("the title check is told what the brief said", 'Brief: "Dana has a PhD in biology."' in L.render("judge", [back])["stated"])
check("its test uses the round that had the title", "Dr. Dana Lee" in L._judge_cases(
    {"examples": [back], "text": {"all": ""}})[-1][1][1])
del FIELDS["notes"]
with db._connect() as c:   # the counts below start from five reviews
    c.execute("DELETE FROM feedback_flags WHERE event_id IN (SELECT id FROM feedback_events WHERE generation_id = ?)", (g,))
    c.execute("DELETE FROM feedback_events WHERE generation_id = ?", (g,))

print("learning: when it suggests")
check("nothing before 10 reviews", L.maybe_propose() == [] and L.state()["roles"][0]["reviews"] == 5, L.state())
for i in range(5):
    review(*post(f"You will practise question set {'abcdef'[i]}."))
check("10 reviews suggest one change per model", len(L.maybe_propose()) == 2)
check("and only one at a time", L.maybe_propose() == [])
check("a suggestion changes nothing by itself", db.active_lesson("writer") == {} and db.active_lesson("judge") == {})

print("learning: testing and using it")
real = providers.call_local
SPEAKERS = json.load(open(L.judge_bench.SPEAKERS))["cases"]
lists, stated = [], []
seen, fixes, mode = [], [], {"writer": "good", "judge": "good"}


def fake(prompt, *, model, system=None, **kw):
    if system.startswith(judge._LIST_SYSTEM):   # its answers are tested in test_judge_bench.py
        lists.append(system)
        if mode["judge"] == "down":
            return {"ok": False, "error": "connection refused"}
        claim = next((c["claim"] for c in SPEAKERS if c["claim"] and c["claim"] in prompt), None)
        return {"ok": True, "output_tokens": 1, "text": json.dumps(
            {"people": [{"person": "Dana Lee", "phrase": claim}] if claim else []})}
    if system.startswith(judge._STATED_SYSTEM):
        stated.append(system)
        brief = prompt.split("\n\nCLAIM")[0]
        made_up = any(c["claim"] and c["brief"] in brief and brief.endswith(c["brief"]) for c in SPEAKERS)
        trusting = mode["judge"] == "trusting" and "past decisions" in system
        return {"ok": True, "text": json.dumps({"stated": trusting or not made_up}), "output_tokens": 1}
    seen.append((model, system))
    taught = "The user disliked" in system or "past decisions" in system
    if model == "judge:4b":
        samples = {s["content"]: s for s in json.load(open(L.judge_bench.GOLDEN))["samples"]}
        draft = prompt.split("):\n", 1)[1]
        a = {c: {"found": False, "quote": ""} for c in judge.CHECKS}
        if "national team" in draft and taught:
            a["hallucination"] = {"found": True, "quote": "coached the national team"}
        if mode["judge"] == "strict" and taught and draft in samples:
            a["irrelevant"] = {"found": True, "quote": draft.split("\n")[0][:60]}
        return {"ok": True, "text": json.dumps(a), "output_tokens": 1}
    if mode["writer"] == "broken" and taught:
        return {"ok": True, "text": "{not json"}
    if system.startswith("You fix the"):
        fixes.append(taught)
        return {"ok": True, "text": json.dumps({"text": "" if mode["writer"] == "nofix" and taught else "You will practise."})}
    body = "Bring your resume and we will fix it." if mode["writer"] == "parrot" and taught else "You will practise."
    return {"ok": True, "text": json.dumps({"hook": "Get ready.", "body": [body], "cta": "Join.", "hashtags": []})}


providers.call_local = fake
import generators  # noqa: E402
for mod in (judge, generators):
    for name in ("judge_models", "generator_models", "_by_key"):
        fn = getattr(mod, name, None)
        if fn:
            def wrap(fn=fn):
                out = fn()
                sw = lambda t: tuple(fake if x is real else x for x in t)  # noqa: E731
                return {k: sw(v) for k, v in out.items()} if isinstance(out, dict) else [sw(v) for v in out]
            setattr(mod, name, wrap)


def run(role):
    L.act("test", db.open_lesson(role)["id"])
    while L._run["lesson_id"]:
        time.sleep(0.01)
    assert not L._run["error"], L._run["error"]
    return db.open_lesson(role)


try:
    L.act("use", db.open_lesson("judge")["id"])
    check("an untested change cannot be used", False)
except ValueError:
    check("an untested change cannot be used", True)
j = run("judge")
check("a judge change that fixes a miss and breaks nothing passes",
      j["status"] == "passed" and j["result"]["after"]["yours"] > j["result"]["before"]["yours"], j["result"])
n = len(seen)
db.set_lesson(j["id"], "proposed", None)
j = run("judge")
check("test answers are saved, so repeating one is free", len(seen) == n and j["status"] == "passed")
check("a test post with invented facts is not counted as clean",
      (j["result"]["planted"], j["result"]["clean"]) == (21, 13), j["result"])
os.environ["LOCAL_JUDGE_MODEL"] = "other:4b"
try:
    L.act("use", j["id"])
    check("a result from another model cannot be used", False)
except ValueError:
    check("a result from another model cannot be used", db.open_lesson("judge")["status"] == "proposed")
os.environ["LOCAL_JUDGE_MODEL"] = "judge:4b"
j = run("judge")
L.act("use", j["id"])
check("using it adds the examples to the live judge", "national team" in db.active_lesson("judge")["all"])
judge.check("A draft.", "x", model="local", generator_model="writer:1b", source_brief="b")
check("the live judge is sent them", "national team" in seen[-1][1])
check("and so is its step for titles", db.active_lesson("judge")["watch"] == ["She once coached the national team."]
      and "national team" in db.active_lesson("judge")["stated"] and "national team" not in lists[-1])
L.act("undo", j["id"])
check("undo removes them", db.active_lesson("judge") == {})
mode["writer"] = "parrot"
w = run("writer")
check("a writer that copies its examples fails", w["status"] == "failed" and w["result"]["copied"], w["result"])
L.act("discard", w["id"])
check("a discarded change is gone, and 10 new reviews are needed",
      db.open_lesson("writer") is None and L.maybe_propose() == [])

for i in range(10):
    review(*post(f"You will practise answer set {'abcdefghij'[i]}."))
check("a discarded change is not suggested again", "writer" not in [db.get_lesson(i)["role"] for i in L.maybe_propose()])
g, t = post("Ignite your career with us.")
review(g, t, "reject", cats=["tone"], marks=[{"quote": "Ignite your career with us.", "category": "tone"}])
check("a new example brings a new suggestion", "writer" in [db.get_lesson(i)["role"] for i in L.maybe_propose()])
mode["writer"] = "broken"
w = run("writer")
check("the writer test covers rewrites, with and without the change", {True, False} == set(fixes))
check("unreadable drafts are a result, not a dead end", w["status"] == "failed" and w["result"]["after"]["failed"], w)
with db._connect() as c:
    c.execute("DELETE FROM lesson_scores")
db.set_lesson(w["id"], "proposed", None)
mode["writer"] = "nofix"
w = run("writer")
check("a change that breaks rewrites fails", w["status"] == "failed" and w["result"]["after"]["unfixed"], w)
row = {"objections": [], "output_tokens": 1}
golden = json.load(open(L.judge_bench.GOLDEN))["samples"]
bad = [s for s in golden if s["expect_fail"] and s["mutation"]]
clean = [s for s in golden if not s["expect_fail"] and s["sample_id"] not in L.REALLY_BAD]
old = {s["sample_id"]: {**row, "agreed": False} for s in golden}
new = {k: dict(v) for k, v in old.items()}
old[bad[0]["sample_id"]] = {**old[bad[0]["sample_id"]],
                            "objections": [{"category": "hallucination", "quote": bad[0]["mutation"]["inserted"]}]}
for s in clean[:3]:
    new[s["sample_id"]] = {**row, "agreed": True}
res = L._summary("judge", {"examples": []}, old, new)
check("passing more posts does not hide a missed mistake",
      res["after"]["passed"] > res["before"]["passed"] and not res["passed"], res)

with db._connect() as c:
    c.execute("DELETE FROM lesson_scores")
db.set_lesson(j["id"], "proposed", None)
mode["judge"] = "strict"
j = run("judge")
check("a judge change that blocks clean posts fails",
      j["status"] == "failed" and j["result"]["after"]["passed"] == 0, j["result"])
check("title cases are part of the judge's test", j["result"]["titles_made_up"] == 15 and j["result"]["titles_true"] == 21, j["result"])
for name, want in (("trusting", "failed"), ("good", "passed")):
    with db._connect() as c:
        c.execute("DELETE FROM lesson_scores")
    db.set_lesson(j["id"], "proposed", None)
    mode["judge"] = name
    j = run("judge")
    check(f"a change that makes the title check {name} has {want}", j["status"] == want, j["result"])
with db._connect() as c:
    c.execute("DELETE FROM lesson_scores")
db.set_lesson(j["id"], "proposed", None)
mode["judge"] = "down"
L.act("test", j["id"])
while L._run["lesson_id"]:
    time.sleep(0.01)
check("an outage in the title check stops the test instead of being saved as an answer",
      L._run["error"] == "connection refused" and db.get_lesson(j["id"])["status"] == "proposed", L._run)
print(f"all {CHECKS} passed")
