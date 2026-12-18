import json
from pathlib import Path

ROOT = Path(__file__).resolve().parent
d = json.loads((ROOT / "phase5_5_2_live_results.json").read_text(encoding="utf-8"))
orig = {r["case_id"]: r for r in json.loads((ROOT / "phase5_4_live_results.json").read_text(encoding="utf-8"))["results"]}
rescore = {r["case_id"]: r for r in json.loads((ROOT / "phase5_5_1_rescore.json").read_text(encoding="utf-8"))["details_current"]}

print("Summary:", d["passed_count"], "/", d["runs_completed"], "Cost:", d["cumulative_estimated_usd"], "Latency:", d["latency_stats_seconds"])
print("Total tokens:", sum(r["total_tokens"] for r in d["results"]))
for r in d["results"]:
    cid = r["case_id"]
    o = orig.get(cid, {})
    rs = rescore.get(cid, {})
    o_str = f"{o.get('evaluation', {}).get('overall_pass')} ({o.get('evaluation', {}).get('score_pct')}%)" if o else "local_5/5"
    rs_str = f"{rs.get('rescore_pass')} ({rs.get('rescore_pct')}%)" if rs else "local_5/5"
    print(f"=== {cid} [{r['role']}] | 5.4={o_str} | 5.5.1={rs_str} | 5.5.2={r['evaluation']['overall_pass']} ({r['evaluation']['score_pct']}%) ===")
    print(f"  tools={r['tools_used']} fallback={r['used_deterministic_fallback']} guard={r['guard_decision']} calls={r['model_calls']} tok={r['total_tokens']} t={r['latency_seconds']}s cost=${r['estimated_paid_tier_usd']:.6f}")
    print(f"  criteria={r['evaluation']['criteria']}")
    print(f"  ANS: {r['final_answer'].replace(chr(10), ' ')}")
