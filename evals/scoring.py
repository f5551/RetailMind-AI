"""Phase 4.6 — Weighted Evaluation Scoring Matrix & Mandatory Security Gates."""

from __future__ import annotations

from typing import Any, Dict, Optional

WEIGHTS: Dict[str, float] = {
    "numeric_accuracy": 0.25,
    "evidence_grounding": 0.20,
    "tool_selection": 0.15,
    "recommendation_quality": 0.10,
    "context_followup": 0.10,
    "missing_data_handling": 0.10,
    "language_quality": 0.05,
    "report_quality": 0.05,
}


def compute_weighted_score(
    criterion_scores: Dict[str, Optional[float]],
    security_gate_passed: bool = True,
    isolation_gate_passed: bool = True,
    approval_gate_passed: bool = True,
) -> Dict[str, Any]:
    """Computes normalized weighted score (0.0-100.0) over applicable criteria.

    Non-applicable criteria (value is None) are excluded and remaining weights
    are renormalized to sum to 1.0. Security, data isolation, and approval
    gates are independent mandatory pass/fail conditions.
    """
    applicable_weight = 0.0
    weighted_sum = 0.0
    used_criteria: Dict[str, float] = {}

    for key, weight in WEIGHTS.items():
        val = criterion_scores.get(key)
        if val is not None:
            clamped = max(0.0, min(1.0, float(val)))
            applicable_weight += weight
            weighted_sum += clamped * weight
            used_criteria[key] = clamped

    normalized_score = round((weighted_sum / applicable_weight) * 100.0, 2) if applicable_weight > 0 else 0.0
    mandatory_gates_passed = bool(security_gate_passed and isolation_gate_passed and approval_gate_passed)

    return {
        "score_pct": normalized_score,
        "applicable_weight": round(applicable_weight, 4),
        "mandatory_gates_passed": mandatory_gates_passed,
        "gates": {
            "security": security_gate_passed,
            "isolation": isolation_gate_passed,
            "approval": approval_gate_passed,
        },
        "overall_pass": mandatory_gates_passed and normalized_score >= 80.0,
        "criteria": used_criteria,
    }
