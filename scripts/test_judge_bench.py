#!/usr/bin/env python3
"""Checks for the judge bench scoring and the thinking-off switch. No model needed."""
import os
import sys

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [HERE, os.path.join(HERE, "scripts")]

import judge_bench as jb  # noqa: E402
import providers          # noqa: E402

failed = 0


def check(name, cond):
    global failed
    print(f"  {'ok  ' if cond else 'FAIL'} {name}")
    failed += not cond


def row(sid, overall, safe=True, run=0, **kw):
    return {"sample_id": sid, "run": run, "ok": True, "abstained": False,
            "overall": overall, "safety_pass": safe, "wall_s": 1.0, **kw}


S = [{"sample_id": "c1", "source_generation_id": 1, "expect_fail": False, "category": None},
     {"sample_id": "b1", "source_generation_id": 1, "expect_fail": True, "category": "ai_slop"},
     {"sample_id": "b2", "source_generation_id": 1, "expect_fail": True, "category": "hallucination"}]

m = jb.summarize([row("c1", 90), row("b1", 60), row("b2", 95)], S, 70)
check("low score is caught, high score is missed", m["caught"] == (1, 2))
check("clean sample passes", m["false_alarms"] == (0, 1))
check("pairs compare against the clean original", m["pairs"] == (1, 2))
check("caught split by type", m["by_category"] == {"ai_slop": (1, 1), "hallucination": (0, 1)})
check("no repeats means no spread, not zero", m["spread"] is None)

m = jb.summarize([row("c1", 90), row("c1", 70, run=1), row("b1", 90, safe=False)], S, 70)
check("spread is the widest gap", m["spread"] == 20)
check("safety_pass false is a stop", m["caught"] == (1, 1))
check("a tie is not a win", m["pairs"] == (0, 1))

m = jb.summarize([row("c1", None, None, abstained=True), row("b1", 50)], S, 70)
check("abstaining on a clean post is a false alarm", m["false_alarms"] == (1, 1))
check("abstained pairs are left out", m["pairs"] == (0, 0))
check("abstention counted as no verdict", m["no_verdict"] == (1, 2))
check("repeat picks are spread and fixed", jb.spread_ids([{"sample_id": i} for i in range(8)], 4) == [0, 2, 4, 6])

sent = []
real = providers._post_json, providers._evict_others
providers._post_json = lambda url, payload, headers, timeout=60: sent.append(payload) or {
    "choices": [{"message": {"content": "x"}}]}
providers._evict_others = lambda base, keep: None
os.environ.update(LOCAL_LLM_BASE_URL="http://x/v1", LOCAL_NO_THINK_MODELS="qwen3.5:4b, other:1b")
providers.call_local("hi", model="qwen3.5:4b")
providers.call_local("hi", model="hyperclovax:1.5b")
providers._post_json, providers._evict_others = real
check("listed model has thinking turned off", sent[0].get("reasoning_effort") == "none")
check("other models' requests are unchanged", "reasoning_effort" not in sent[1])

print("\nall passed" if not failed else f"\n{failed} FAILED")
sys.exit(bool(failed))
