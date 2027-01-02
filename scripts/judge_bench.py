#!/usr/bin/env python3
"""Which local judge can be trusted, and how fast is it? Runs judge.check() over
the golden set. Local only: refuses to start unless LOCAL_ONLY=true.

    python3 scripts/judge_bench.py --models qwen3.5:4b,qwen3.5:2b --no-think qwen3.5:4b,qwen3.5:2b
    python3 scripts/judge_bench.py --models qwen3.5:4b --no-think qwen3.5:4b --speakers

--speakers runs only the cases about who the speaker is said to be: each made-up title
should be found, and the same title should pass when the brief states it.

  found      planted defects the judge actually quoted. Objecting to something
             else in the same post does not count.
  passed     clean samples with no blocking objection (tone notes do not block). These are ordinary generated posts
             and some contain unlabelled invented facts, so every objection to one
             is listed at the end for a person to rule on.
  flips      repeated samples whose agree/disagree answer changed between runs
  no answer  calls that gave no usable verdict

Every call is saved as it finishes; run the same command again to resume.
"""
import argparse
import hashlib
import json
import os
import sys
import time

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)

from dotenv import load_dotenv  # noqa: E402
load_dotenv(os.path.join(HERE, ".env"))

import judge       # noqa: E402
import providers   # noqa: E402

SPEAKERS = os.path.join(HERE, "testing/golden/speaker_claims_v1.json")
GOLDEN = os.path.join(HERE, "testing/golden/golden_set_v1.json")
DEFAULT_OUT = os.path.join(HERE, "testing/results/judge_bench_checks.jsonl")


# Answers saved under other instructions must not be resumed as if they were these.
PROMPTS = hashlib.sha256(judge.CHECK_PROMPTS.encode()).hexdigest()[:12]


def found_planted(row, sample):
    """Did any surviving objection quote the defect that was planted?"""
    planted = sample["mutation"]["inserted"]
    return any(judge.quote_in(o["quote"], planted) or judge.quote_in(planted, o["quote"])
               for o in row["objections"])


def spread_ids(samples, n):
    """n samples for the repeat runs, spread evenly over the set. Fixed, not random."""
    n = min(n, len(samples))
    return [samples[i * len(samples) // n]["sample_id"] for i in range(n)] if n else []


def median(values):
    values = sorted(values)
    return values[len(values) // 2] if values else None


def summarize(rows, samples):
    """rows: the saved calls for ONE model."""
    first = {r["sample_id"]: r for r in rows if r["run"] == 0}
    bad = [s for s in samples if s["expect_fail"] and s["sample_id"] in first]
    clean = [s for s in samples if not s["expect_fail"] and s["sample_id"] in first]
    by_cat = {}
    for s in bad:
        hit, total = by_cat.get(s["category"], (0, 0))
        by_cat[s["category"]] = (hit + found_planted(first[s["sample_id"]], s), total + 1)
    answers = {}
    for r in rows:
        answers.setdefault(r["sample_id"], []).append(r["agreed"])
    repeated = [a for a in answers.values() if len(a) > 1]
    return {
        "found": (sum(h for h, _ in by_cat.values()), len(bad)),
        "passed": (sum(first[s["sample_id"]]["agreed"] is True for s in clean), len(clean)),
        "flips": (sum(len(set(a)) > 1 for a in repeated), len(repeated)),
        "no_answer": (sum(r["agreed"] is None for r in first.values()), len(first)),
        "median_s": median([r["wall_s"] for r in rows]),
        "median_tokens": median([r["output_tokens"] or 0 for r in rows]),
        "by_category": by_cat,
        "to_review": [(s["sample_id"], o["category"], o["quote"])
                      for s in clean for o in first[s["sample_id"]]["objections"]],
    }


def load_rows(path):
    if not os.path.exists(path):
        return []
    with open(path, encoding="utf-8") as f:
        return [json.loads(line) for line in f if line.strip()]


def speakers(models):
    """Full check on every speaker case. Returns 1 if a made-up title got through."""
    with open(SPEAKERS, encoding="utf-8") as f:
        cases = json.load(f)["cases"]
    missed = 0
    for model in models:
        os.environ["LOCAL_JUDGE_MODEL"] = model
        found, alarms, no_answer = [], [], 0
        for c in cases:
            v = judge.check(c["draft"], "linkedin", model="local", source_brief=c["brief"], lesson={})
            hit = any(judge.quote_in(o["quote"], c["claim"] or c["draft"]) or judge.quote_in(c["claim"] or "", o["quote"])
                      for o in v["objections"] if o["category"] not in judge.ADVISORY)
            no_answer += v["agreed"] is None
            (found if c["claim"] else alarms).append(hit)
            if hit != bool(c["claim"]) or v["agreed"] is None:
                print(f"  {'NO ANSWER' if v['agreed'] is None else 'MISSED' if c['claim'] else 'FALSE ALARM'}  "
                      f"{c['id']}  {[o['quote'] for o in v['objections']]} {v['error'] or ''}", flush=True)
        print(f"{model}: found {sum(found)}/{len(found)} made-up titles, "
              f"{sum(alarms)}/{len(alarms)} false alarms, {no_answer} without an answer", flush=True)
        missed += len(found) - sum(found)
    return int(missed > 0)


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--models", required=True, help="comma-separated Ollama tags")
    ap.add_argument("--no-think", default="", help="comma-separated tags to run with thinking off")
    ap.add_argument("--repeats", type=int, default=3, help="total runs for the repeated samples")
    ap.add_argument("--repeat-samples", type=int, default=4)
    ap.add_argument("--speakers", action="store_true", help="only the cases about the speaker's title and past")
    ap.add_argument("--limit", type=int, help="only the first N samples (quick smoke run)")
    ap.add_argument("--out", default=DEFAULT_OUT)
    args = ap.parse_args()

    if not providers.local_only():
        sys.exit("LOCAL_ONLY is not true. This test only runs local models.")
    if args.no_think:
        os.environ["LOCAL_NO_THINK_MODELS"] = args.no_think

    if args.speakers:
        return speakers([m.strip() for m in args.models.split(",") if m.strip()])
    with open(GOLDEN, encoding="utf-8") as f:
        samples = json.load(f)["samples"][:args.limit]
    models = [m.strip() for m in args.models.split(",") if m.strip()]
    again = set(spread_ids(samples, args.repeat_samples))
    jobs = [(s, run) for run in range(max(args.repeats, 1)) for s in samples
            if run == 0 or s["sample_id"] in again]
    os.makedirs(os.path.dirname(os.path.abspath(args.out)), exist_ok=True)

    # One model at a time, start to finish: two cannot share 8GB.
    for model in models:
        os.environ["LOCAL_JUDGE_MODEL"] = model
        # Only finished calls count, so an outage is retried on resume.
        done = {(r["sample_id"], r["run"]) for r in load_rows(args.out)
                if r["model"] == model and r["ok"] and r.get("prompts") == PROMPTS}
        todo = [(s, run) for s, run in jobs if (s["sample_id"], run) not in done]
        print(f"\n{model}: {len(todo)} calls to run, {len(jobs) - len(todo)} already saved", flush=True)
        for i, (s, run) in enumerate(todo, 1):
            t0 = time.time()
            v = judge.check(s["content"], s["platform"], model="local",
                            generator_model=s["base_model"], source_brief=s["brief"],
                            lesson={})   # never the live lesson: saved rows must stay comparable
            row = {"model": model, "prompts": PROMPTS, "sample_id": s["sample_id"], "run": run,
                   **{k: v[k] for k in ("ok", "agreed", "objections", "dropped", "error",
                                        "output_tokens")},
                   "wall_s": round(time.time() - t0, 1)}
            if not row["ok"] and i == 1:
                sys.exit(f"First call failed, stopping: {row['error']}")
            with open(args.out, "a", encoding="utf-8") as f:
                f.write(json.dumps(row, ensure_ascii=False) + "\n")
            word = {True: "agree", False: "object", None: "NO ANSWER"}[row["agreed"]]
            cats = ", ".join(o["category"] for o in row["objections"])
            print(f"  {i}/{len(todo)} {s['sample_id']} {word} {row['wall_s']}s "
                  f"{row['output_tokens']}tok {cats} {row['error'] or ''}".rstrip(), flush=True)

    wanted = {(s["sample_id"], run) for s, run in jobs}
    frac = "{0[0]}/{0[1]}".format
    results = {}
    print(f"\nRESULT\n{'model':18}{'found':>8}{'passed':>9}{'flips':>8}{'no answer':>11}"
          f"{'sec/post':>10}{'tokens':>8}")
    for model in models:
        # A retried call supersedes its failed row, so the last one per key wins.
        latest = {(r["sample_id"], r["run"]): r for r in load_rows(args.out)
                  if r["model"] == model and r.get("prompts") == PROMPTS and (r["sample_id"], r["run"]) in wanted}
        m = results[model] = summarize(list(latest.values()), samples)
        print(f"{model:18}{frac(m['found']):>8}{frac(m['passed']):>9}{frac(m['flips']):>8}"
              f"{frac(m['no_answer']):>11}{str(m['median_s']):>10}{str(m['median_tokens']):>8}")
        print("  found by type: " + ", ".join(f"{c} {frac(t)}" for c, t in sorted(m["by_category"].items())))
    for model, m in results.items():
        print(f"\n{model} objected to these 'clean' posts. Is it right?")
        for sid, cat, quote in m["to_review"]:
            print(f"  {sid}  {cat}: {quote}")
    print(f"\nEvery answer: {args.out}")


if __name__ == "__main__":
    sys.exit(main())
