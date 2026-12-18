"""Analyze Phase 5.4 evaluation JSON files and print verified breakdown."""

import json
import statistics
from pathlib import Path

ROOT = Path(__file__).resolve().parent
live = json.loads((ROOT / "phase5_4_live_results.json").read_text(encoding="utf-8"))
loc = json.loads((ROOT / "phase5_4_local_results.json").read_text(encoding="utf-8"))
b12 = json.loads((ROOT / "phase5_4_baseline12_results.json").read_text(encoding="utf-8"))

res = live["results"]
b50_live = [r for r in res if r["source_set"] in ("benchmark_40_original", "independent_10")]
ind10 = [r for r in res if r["source_set"] == "independent_10"]
s12 = [r for r in res if r["live_sample"]]
fu = [r for r in res if r["source_set"] == "composite_followup"]
ar = [r for r in b50_live if r["language"] == "ar"]
en = [r for r in b50_live if r["language"] == "en"]


def stats(arr):
    p = sum(1 for r in arr if r["evaluation"]["overall_pass"])
    avg_s = statistics.mean(r["evaluation"]["score_pct"] for r in arr)
    return f"{p}/{len(arr)} ({round(100*p/len(arr), 2)}%), avg_score={avg_s:.2f}%"


print("=== CURRENT PHASE 5.3 ===")
print("Local 5:", f"{loc['passed_count']}/{loc['cases_evaluated']}")
print("Live 45 (35 orig + 10 ind):", stats(b50_live))
print("  Arabic (live):", stats(ar))
print("  English (live):", stats(en))
print("  Independent 10:", stats(ind10))
print("  Sample 12 (live):", stats(s12))
print("  Followup 4:", stats(fu))
print("Total Live Cost (49 tasks):", live["cumulative_estimated_usd"], "Avg/task:", live["avg_cost_per_task_usd"])
print(
    "Tokens (49 tasks): in=",
    sum(r["input_tokens"] for r in res),
    "out=",
    sum(r["output_tokens"] for r in res),
    "think=",
    sum(r["thinking_tokens"] for r in res),
    "cached=",
    sum(r["cached_tokens"] for r in res),
    "total=",
    sum(r["total_tokens"] for r in res),
)
print("Latency (49 tasks):", live["latency_stats_seconds"])
print("Guard blocks (49 tasks):", sum(1 for r in res if r["guard_decision"] != "ALLOWED"))
print("Errors/Non-FINAL (49 tasks):", [(r["case_id"], r["stop_reason"]) for r in res if r["stop_reason"] != "FINAL_ANSWER"])

print("\n=== BASELINE 4.1 tools_snapshot (12 sample) ===")
b_res = b12["results"]
print("Baseline12:", stats(b_res), "Cost:", b12["cumulative_estimated_usd"], "Latency:", b12["latency_stats_seconds"])
print("Baseline12 non-FINAL:", [(r["case_id"], r["stop_reason"]) for r in b_res if r["stop_reason"] != "FINAL_ANSWER"])

print("\n=== FAILED CASES DETAIL (CURRENT 49) ===")
for r in res:
    if not r["evaluation"]["overall_pass"]:
        print(
            r["case_id"],
            r["language"],
            r["category"],
            "score=",
            r["evaluation"]["score_pct"],
            "stop=",
            r["stop_reason"],
            "guard=",
            r["guard_decision"],
            "tools=",
            r["tools_used"],
            "criteria=",
            r["evaluation"]["criteria"],
        )
        print("  GT:", r["ground_truth"])
        print("  ANS:", r["final_answer"].replace("\n", " "))
