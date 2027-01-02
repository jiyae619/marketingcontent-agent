#!/usr/bin/env python3
"""Checks for the yes/no judge, its bench, and the thinking-off switch. No model needed."""
import json
import os
import sys

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [HERE, os.path.join(HERE, "scripts")]
os.environ.update(LOCAL_ONLY="true", LOCAL_LLM_BASE_URL="http://x/v1",
                  LOCAL_LLM_MODEL="hyperclovax:1.5b", LOCAL_JUDGE_MODEL="qwen3.5:4b",
                  LOCAL_NO_THINK_MODELS="qwen3.5:4b, other:1b")

import judge              # noqa: E402
import judge_bench as jb  # noqa: E402
import providers          # noqa: E402

failed = 0


def check(name, cond):
    global failed
    print(f"  {'ok  ' if cond else 'FAIL'} {name}")
    failed += not cond


# --- judge.check(), with the HTTP call replaced ------------------------------
sent, reply = [], {}
providers._evict_others = lambda base, keep: None
providers._post_json = lambda url, payload, headers, timeout=60: sent.append(payload) or {
    "choices": [{"message": {"content": reply["text"]}}], "usage": {"completion_tokens": 40}}


def ask(content, brief="Resume workshop, Oct 10, Seattle Library", **found):
    a = {c: {"found": c in found, "quote": found.get(c, "")} for c in judge.CHECKS}
    reply["text"] = json.dumps(a)
    return judge.check(content, "x", generator_model="hyperclovax:1.5b", source_brief=brief)


POST = "Fix your resume with us.\nTickets are $45 at Seattle Library. A **true** game-changer!"
v = ask(POST)
check("no objections means agreed", v["agreed"] is True and v["objections"] == [])
v = ask(POST, hallucination="Tickets are $45")
check("a real quote stands", v["agreed"] is False and v["objections"][0]["quote"] == "Tickets are $45")
v = ask(POST, hallucination="Free parking available")
check("a quote not in the draft is dropped", v["agreed"] is True and len(v["dropped"]) == 1)
v = ask(POST, hallucination="Seattle Library")
check("a 'made-up' fact that is in the brief is dropped", v["agreed"] is True)
v = ask(POST, ai_slop="")
check("yes without a quote is dropped", v["agreed"] is True)
v = ask(POST, ai_slop="a true game-changer")
check("markdown and case do not break a quote", len(v["objections"]) == 1)
check("a tone note alone does not block", v["agreed"] is True)
v = ask(POST, ai_slop="game-changer", irrelevant="Fix your resume with us.")
check("a tone note does not hide a blocking objection", v["agreed"] is False)
check("'...' joins real parts", judge.quote_in("Fix your resume ... $45", POST))
check("'...' does not excuse a fake part", not judge.quote_in("Fix your resume ... free lunch", POST))
n = len(sent)
v = ask(POST, brief="")
check("no brief: no verdict and no model call", v["agreed"] is None and len(sent) == n)
reply["text"] = '{"hallucination": {"found": false, "quote": ""}}'
v = judge.check(POST, "x", source_brief="b")
check("a missing answer is no verdict, never agreement", v["agreed"] is None)
KO_BRIEF = "Notes: 25년 미국 커리어 경력을 쌓은 이시안 코치"
for q, real in (("25년의 미국 커리어 경험을 바탕으로", False), ("30년의 미국 커리어 경험을 바탕으로", True),
                ("25년간 구글과 애플에서 채용을 총괄한", True)):
    check(f"a reworded number from the brief is not an invention: {q}",
          judge._restates(q, KO_BRIEF) is not real)
EN_BRIEF = "Speaker: Dana Lee\nDate: March 10, 2027\nTime: 3 PM PST\nPrice: $50\nTopics: resume writing"
for q, same in (("Dana Lee won 3 awards for resume writing", False), ("free lunch with Dana Lee at 3 PM", False),
                ("Dana Lee trained 10 Google recruiters in resume writing", False),
                ("resume writing with Dana Lee at 3 PM", True), ("on March 10 with Dana Lee", True)):
    check(f"a number from the brief does not excuse a new claim: {q}", judge._restates(q, EN_BRIEF) is same)
reply["text"] = "sorry"
check("unparseable is no verdict", judge.check(POST, "x", source_brief="b")["agreed"] is None)
check("judge runs at temperature 0", sent[-1]["temperature"] == 0)
check("instructions come first and never change",
      len({p["messages"][0]["content"] for p in sent}) == 1 and sent[0]["messages"][0]["role"] == "system")
check("listed model has thinking turned off", sent[-1].get("reasoning_effort") == "none")
reply["text"] = "x"
providers.call_local("hi", model="hyperclovax:1.5b")
check("other models' requests are unchanged", "reasoning_effort" not in sent[-1])

# --- language_mix() on the golden set ----------------------------------------
G = json.load(open(jb.GOLDEN, encoding="utf-8"))["samples"]
planted = [s for s in G if s["category"] == "kr_en_register"]
check("every planted wrong-language sentence is found",
      planted and all(judge.quote_in(judge.language_mix(s["content"]) or "", s["mutation"]["inserted"])
                      for s in planted))
wrong = [(s["sample_id"], judge.language_mix(s["content"])) for s in G
         if s["category"] != "kr_en_register" and judge.language_mix(s["content"])]
check(f"no other sample is flagged {wrong or ''}", not wrong)
check("English names inside Korean are fine",
      judge.language_mix("Seattle Public Library에서 만나요. PKNIC Career Growth Meetup Series 안내입니다.") is None)

# --- bench scoring -----------------------------------------------------------
S = [{"sample_id": "c1", "expect_fail": False, "category": None, "mutation": None},
     {"sample_id": "b1", "expect_fail": True, "category": "ai_slop", "mutation": {"inserted": "A true game-changer."}},
     {"sample_id": "b2", "expect_fail": True, "category": "ai_slop", "mutation": {"inserted": "A true game-changer."}}]


def row(sid, *quotes, run=0, agreed=0):
    return {"sample_id": sid, "run": run, "wall_s": 1.0, "output_tokens": 40,
            "agreed": (not quotes) if agreed == 0 else agreed,
            "objections": [{"category": "ai_slop", "quote": q} for q in quotes]}


m = jb.summarize([row("c1"), row("b1", "game-changer"), row("b2", "some other line")], S)
check("only quoting the planted defect counts as found", m["found"] == (1, 2))
check("clean sample passes", m["passed"] == (1, 1))
m = jb.summarize([row("c1", "x y"), row("c1", run=1), row("b1", agreed=None)], S)
check("a changed answer is a flip", m["flips"] == (1, 1))
check("no verdict is neither found nor passed", m["found"] == (0, 1) and m["no_answer"] == (1, 2))
check("objections to clean posts are listed for review", m["to_review"] == [("c1", "ai_slop", "x y")])
check("repeat picks are spread and fixed", jb.spread_ids([{"sample_id": i} for i in range(8)], 4) == [0, 2, 4, 6])

print("\nall passed" if not failed else f"\n{failed} FAILED")
sys.exit(bool(failed))
