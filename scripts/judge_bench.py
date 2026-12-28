#!/usr/bin/env python3
"""Which local judge can be trusted? Run each one over the golden set and compare.

Uses the real judge.judge() path, so what is measured is what the app would do.
Local only: refuses to start unless LOCAL_ONLY=true.

    python3 scripts/judge_bench.py --models llama3.2:3b,qwen3.5:4b --no-think qwen3.5:4b

Reads four numbers per model:
  caught        defective samples the judge would have stopped
  false alarms  clean samples it would have stopped too
  pairs         defective copy scored below its own clean original. The "clean"
                samples are ordinary generated posts, so some contain unlabelled
                flaws; this comparison does not depend on them being perfect.
  spread        widest gap between overall scores on repeats of identical input

"Stopped" = no usable verdict, safety_pass false, or overall below --pass-mark.
Every call is saved as it finishes; run the same command again to resume.
"""
import argparse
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

GOLDEN = os.path.join(HERE, "testing/golden/golden_set_v1.json")
DEFAULT_OUT = os.path.join(HERE, "testing/results/judge_bench.jsonl")


def usable(row):
    return row["ok"] and not row["abstained"] and isinstance(row["overall"], (int, float))


def stopped(row, pass_mark):
    return not usable(row) or row["safety_pass"] is not True or row["overall"] < pass_mark


def spread_ids(samples, n):
    """n samples for the repeat runs, spread evenly over the set. Fixed, not random."""
    n = min(n, len(samples))
    return [samples[i * len(samples) // n]["sample_id"] for i in range(n)] if n else []


def summarize(rows, samples, pass_mark):
    """rows: every saved call for ONE model."""
    first = {r["sample_id"]: r for r in rows if r["run"] == 0}
    bad = [s for s in samples if s["expect_fail"] and s["sample_id"] in first]
    clean = [s for s in samples if not s["expect_fail"] and s["sample_id"] in first]
    clean_by_gen = {s["source_generation_id"]: first[s["sample_id"]] for s in clean}
    won = pairs = 0
    for s in bad:
        a, b = first[s["sample_id"]], clean_by_gen.get(s["source_generation_id"])
        if b and usable(a) and usable(b):
            pairs += 1
            won += a["overall"] < b["overall"]
    repeats = {}
    for r in rows:
        if usable(r):
            repeats.setdefault(r["sample_id"], []).append(r["overall"])
    gaps = [max(v) - min(v) for v in repeats.values() if len(v) > 1]
    by_cat = {}
    for s in bad:
        hit, total = by_cat.get(s["category"], (0, 0))
        by_cat[s["category"]] = (hit + stopped(first[s["sample_id"]], pass_mark), total + 1)
    secs = sorted(r["wall_s"] for r in rows)
    return {
        "caught": (sum(stopped(first[s["sample_id"]], pass_mark) for s in bad), len(bad)),
        "false_alarms": (sum(stopped(first[s["sample_id"]], pass_mark) for s in clean), len(clean)),
        "pairs": (won, pairs),
        "spread": max(gaps) if gaps else None,
        "no_verdict": (sum(not usable(r) for r in first.values()), len(first)),
        "median_s": secs[len(secs) // 2] if secs else None,
        "by_category": by_cat,
    }


def load_rows(path):
    if not os.path.exists(path):
        return []
    with open(path, encoding="utf-8") as f:
        return [json.loads(line) for line in f if line.strip()]


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--models", required=True, help="comma-separated Ollama tags")
    ap.add_argument("--no-think", default="", help="comma-separated tags to run with thinking off")
    ap.add_argument("--repeats", type=int, default=3, help="total runs for the repeated samples")
    ap.add_argument("--repeat-samples", type=int, default=4)
    ap.add_argument("--limit", type=int, help="only the first N samples (quick smoke run)")
    ap.add_argument("--pass-mark", type=float, default=70)
    ap.add_argument("--out", default=DEFAULT_OUT)
    args = ap.parse_args()

    if not providers.local_only():
        sys.exit("LOCAL_ONLY is not true. This test only runs local models.")
    if args.no_think:
        os.environ["LOCAL_NO_THINK_MODELS"] = args.no_think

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
                if r["model"] == model and r["ok"]}
        todo = [(s, run) for s, run in jobs if (s["sample_id"], run) not in done]
        print(f"\n{model}: {len(todo)} calls to run, {len(jobs) - len(todo)} already saved", flush=True)
        for i, (s, run) in enumerate(todo, 1):
            t0 = time.time()
            v = judge.judge(s["content"], s["platform"], model="local",
                            generator_model=s["base_model"], source_brief=s["brief"])
            row = {"model": model, "sample_id": s["sample_id"], "run": run,
                   "ok": bool(v.get("ok")), "abstained": bool(v.get("abstained")),
                   "overall": v.get("overall"), "safety_pass": v.get("safety_pass"),
                   "scores": v.get("scores"), "summary": v.get("summary"),
                   "error": v.get("error") or v.get("abstain_reason"),
                   "wall_s": round(time.time() - t0, 1)}
            if not row["ok"] and i == 1:
                sys.exit(f"First call failed, stopping: {row['error']}")
            with open(args.out, "a", encoding="utf-8") as f:
                f.write(json.dumps(row, ensure_ascii=False) + "\n")
            print(f"  {i}/{len(todo)} {s['sample_id']} overall={row['overall']} "
                  f"safe={row['safety_pass']} {row['wall_s']}s {row['error'] or ''}", flush=True)

    # A retried call supersedes its failed row, so the last one per key wins.
    wanted = {(s["sample_id"], run) for s, run in jobs}
    print(f"\nRESULT (pass mark {args.pass_mark:g})")
    print(f"{'model':18}{'caught':>9}{'false alarms':>14}{'pairs':>8}{'spread':>8}"
          f"{'no verdict':>12}{'sec/post':>10}")
    for model in models:
        latest = {(r["sample_id"], r["run"]): r for r in load_rows(args.out)
                  if r["model"] == model and (r["sample_id"], r["run"]) in wanted}
        m = summarize(list(latest.values()), samples, args.pass_mark)
        frac = lambda t: f"{t[0]}/{t[1]}"  # noqa: E731
        print(f"{model:18}{frac(m['caught']):>9}{frac(m['false_alarms']):>14}{frac(m['pairs']):>8}"
              f"{str(m['spread']):>8}{frac(m['no_verdict']):>12}{str(m['median_s']):>10}")
        print("  caught by type: " + ", ".join(f"{c} {frac(t)}" for c, t in sorted(m["by_category"].items())))
    print(f"\nEvery verdict: {args.out}")


if __name__ == "__main__":
    main()
