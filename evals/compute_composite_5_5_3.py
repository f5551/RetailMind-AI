"""Phase 5.5.3 — Exact Case-ID Composite Calculation (Separating 45 Main Cases & 4 Follow-up Tasks)."""

import json
from pathlib import Path

ROOT = Path(__file__).resolve().parent
rescore = json.loads((ROOT / "phase5_5_1_rescore.json").read_text(encoding="utf-8"))
live552 = json.loads((ROOT / "phase5_5_2_live_results.json").read_text(encoding="utf-8"))

map_552 = {r["case_id"]: r for r in live552["results"]}

main_45 = [x for x in rescore["details_current"] if x["source_set"] in ("benchmark_40_original", "independent_10")]
fu_4 = [x for x in rescore["details_current"] if x["source_set"] == "composite_followup"]

comp_45 = []
for x in main_45:
    cid = x["case_id"]
    if cid in map_552:
        passed = map_552[cid]["evaluation"]["overall_pass"]
        src = "phase_5_5_2"
    else:
        passed = x["rescore_pass"]
        src = "phase_5_4_rescored"
    comp_45.append({"case_id": cid, "passed": passed, "source": src})

comp_fu = []
for x in fu_4:
    cid = x["case_id"]
    if cid in map_552:
        passed = map_552[cid]["evaluation"]["overall_pass"]
        src = "phase_5_5_2"
    else:
        passed = x["rescore_pass"]
        src = "phase_5_4_rescored"
    comp_fu.append({"case_id": cid, "passed": passed, "source": src})

p45 = sum(1 for x in comp_45 if x["passed"])
pfu = sum(1 for x in comp_fu if x["passed"])
out = {
    "note": "Composite across rounds (35 cases from 5.4 rescored + 10 cases from 5.5.2); NOT a full single-round live run of the final version.",
    "main_45_composite": {"passed": p45, "total": len(comp_45), "pct": round(100 * p45 / len(comp_45), 2)},
    "followup_4_composite": {"passed": pfu, "total": len(comp_fu), "pct": round(100 * pfu / len(comp_fu), 2)},
    "turned_pass_in_main_45": [x["case_id"] for x in main_45 if not x["rescore_pass"] and x["case_id"] in map_552 and map_552[x["case_id"]]["evaluation"]["overall_pass"]],
    "turned_pass_in_followup_4": [x["case_id"] for x in fu_4 if not x["rescore_pass"] and x["case_id"] in map_552 and map_552[x["case_id"]]["evaluation"]["overall_pass"]],
}
(ROOT / "phase5_5_3_composite_summary.json").write_text(json.dumps(out, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
print(json.dumps(out, indent=2, ensure_ascii=False))
