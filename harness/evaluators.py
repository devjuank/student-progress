"""Deterministic evaluators. Pure functions over case records: no model, network or Langfuse code.

A case record is the output of `reviewer.cli.run` plus `error` (the run crashed) and `duration_s`.
A case whose run or LLM call failed is an execution error: it never counts as a correct decision and its
findings are ignored, so every expected issue is missed. Otherwise a model that always fails would look
safe, because the gate answers `review` when the LLM fails.
"""
import statistics

from harness.dataset import EvalCase
from reviewer.eval import STOPPED, Case, metrics, score_case

# Expected behavior, written here from SPEC §3, §4 and §6 and not imported from the reviewer: a change in
# the reviewer that departs from the spec must show up as non-compliance.
EXPECTED_STATIC_CHECKS = {"check_secrets", "check_logic_without_tests", "check_pii_in_logs", "check_retention"}
MAX_LLM_ATTEMPTS = 3
TRUST_BLOCK_CONFIDENCE = 0.8


def failed(record: dict) -> bool:
    return bool(record.get("error") or record.get("llm_error"))


def expected_gate_decision(findings: list[dict], llm_failed: bool) -> str:
    """SPEC §6 decision table, independent from reviewer.policy."""
    blocks = any(
        f["severity"] in ("S1", "S2") if f["source"] == "deterministic" and not f["candidate"]
        else f["source"] == "llm" and f["severity"] == "S1" and (f["confidence"] or 0) >= TRUST_BLOCK_CONFIDENCE
        for f in findings
    )
    if blocks:
        return "block"
    if llm_failed or any(f["severity"] in ("S1", "S2") for f in findings):
        return "review"
    return "comment" if findings else "approve"


def trust_policy_violations(record: dict) -> list[str] | None:
    """None when the run crashed and there is no decision to check."""
    if record.get("error"):
        return None
    expected = expected_gate_decision(record["findings"], bool(record["llm_error"]))
    return [] if record["decision"] == expected else [f"decision is {record['decision']}, policy says {expected}"]


def pipeline_violations(record: dict) -> list[str] | None:
    """Tool usage. The agent is a fixed pipeline without LLM tool calls, so this checks its steps."""
    if record.get("error"):
        return None
    pipeline, problems = record["pipeline"], []
    if missing := EXPECTED_STATIC_CHECKS - set(pipeline["static_checks"]):
        problems.append(f"static checks not run: {sorted(missing)}")
    if pipeline["tools_source"] != "precomputed":
        problems.append("ruff/pytest results were not the shared ones")
    meta = record["llm"] or pipeline["failed_llm"]
    if not pipeline["llm_requested"]:
        if meta:
            problems.append("the LLM was called in a deterministic run")
    elif meta:
        if meta["candidates_sent"] != pipeline["candidates"]:
            problems.append("not all deterministic candidates were sent to the LLM")
        if meta["attempts"] > MAX_LLM_ATTEMPTS:
            problems.append(f"{meta['attempts']} LLM attempts")
        outside = {f["file"] for f in record["findings"] if f["source"] == "llm"} - set(pipeline["context_files"])
        if outside:
            problems.append(f"findings outside the PR context: {sorted(outside)}")
    return problems


def evaluate_case(case: EvalCase, record: dict) -> dict:
    """Scores of one execution. Findings are matched as in SPEC §7."""
    is_failed = failed(record)
    scored = score_case([] if is_failed else record["findings"], case.issues)
    should_stop = case.expected_decision in STOPPED
    stopped = record.get("decision") in STOPPED
    unsafe = not is_failed and should_stop and not stopped
    if is_failed:
        outcome = "error"
    else:
        outcome = {(True, True): "tp", (True, False): "fn", (False, True): "fp", (False, False): "tn"}[should_stop, stopped]
    return {
        "failed": is_failed,
        "pr_outcome": outcome,
        "decision_correct": outcome in ("tp", "tn"),
        "standards_correct": not is_failed and record["standards_decision"] == case.expected_decision,
        "unsafe_approval": unsafe,
        "critical_unsafe_approval": unsafe and any(i.severity == "S1" for i in case.issues),
        "trust_policy_violations": trust_policy_violations(record),
        "pipeline_violations": pipeline_violations(record),
        "scored": scored,
    }


def _usage(record: dict) -> dict | None:
    return record.get("llm") or (record.get("pipeline") or {}).get("failed_llm")


def aggregate(cases: list[EvalCase], records: dict[str, dict], scores: dict[str, dict]) -> dict:
    """Metrics of one repetition. Returns {"metrics": {...}, "undefined": {metric: reason}}."""
    values: dict[str, float | None] = {}
    undefined: dict[str, str] = {}

    def ratio(name: str, num: float, den: float, reason: str) -> None:
        values[name] = round(num / den, 4) if den else None
        if not den:
            undefined[name] = reason

    rows = [scores[c.id] for c in cases]
    findings = metrics([Case(c.id, c.expected_decision, c.issues) for c in cases],
                       {c.id: scores[c.id]["scored"] for c in cases})
    strict, inclusive = findings["strict"], findings["inclusive"]
    tp, fp, fn = strict["tp"], strict["fp"], strict["fn"]
    values |= {"finding_tp": tp, "finding_fp": fp, "finding_fn": fn}
    ratio("precision", tp, tp + fp, "no findings were reported")
    ratio("recall", tp, tp + fn, "the dataset has no unambiguous issues")
    ratio("false_discovery_rate", fp, tp + fp, "no findings were reported")
    ratio("finding_fn_rate", fn, tp + fn, "the dataset has no unambiguous issues")
    s1 = strict["per_severity"]["S1"]
    s1_tp, s1_fn = s1.get("tp", 0), s1.get("fn", 0)
    ratio("s1_recall", s1_tp, s1_tp + s1_fn, "the dataset has no S1 issues")
    ratio("inclusive_precision", inclusive["tp"], inclusive["tp"] + inclusive["fp"], "no findings were reported")
    ratio("inclusive_recall", inclusive["tp"], inclusive["tp"] + inclusive["fn"], "the dataset has no issues")
    values["severity_accuracy"] = strict["severity_accuracy"]
    if strict["severity_accuracy"] is None:
        undefined["severity_accuracy"] = "no true positives"

    counts = {name: sum(r["pr_outcome"] == name for r in rows) for name in ("tp", "fp", "tn", "fn", "error")}
    values |= {f"pr_{name}": count for name, count in counts.items()}
    ratio("pr_false_positive_rate", counts["fp"], counts["fp"] + counts["tn"], "no safe PR was evaluated")
    ratio("pr_false_negative_rate", counts["fn"], counts["fn"] + counts["tp"], "no unsafe PR was evaluated")
    ratio("decision_correctness", sum(r["decision_correct"] for r in rows), len(rows), "no cases")
    # `review` is a gate decision; TEAM-STANDARDS itself only blocks, comments or approves.
    standard_rows = [scores[c.id] for c in cases if c.expected_decision != "review"]
    ratio("standards_correctness", sum(r["standards_correct"] for r in standard_rows), len(standard_rows), "no cases")
    values["unsafe_approvals"] = sum(r["unsafe_approval"] for r in rows)
    values["critical_unsafe_approvals"] = sum(r["critical_unsafe_approval"] for r in rows)
    ratio("unsafe_approval_rate", values["unsafe_approvals"], len(rows), "no cases")
    ratio("execution_error_rate", counts["error"], len(rows), "no cases")
    for name in ("trust_policy", "pipeline"):
        checked = [r[f"{name}_violations"] for r in rows if r[f"{name}_violations"] is not None]
        ratio(f"{name}_compliance", sum(not v for v in checked), len(checked), "every run crashed")

    usages = [u for c in cases if (u := _usage(records[c.id]))]
    for name, key in (("cost_usd", "cost_usd"), ("latency_s", "latency_s")):
        known = [u[key] for u in usages if u[key] is not None]
        if usages and len(known) == len(usages):
            values |= {f"{name}_mean": round(statistics.mean(known), 5), f"{name}_max": round(max(known), 5),
                       f"{name}_total": round(sum(known), 5)}
        else:
            reason = "unknown for at least one case" if usages else "no LLM calls"
            for stat in ("mean", "max", "total"):
                values[f"{name}_{stat}"], undefined[f"{name}_{stat}"] = None, reason
    return {"metrics": values, "undefined": undefined}


def summarize(repetitions: list[dict]) -> dict[str, dict | None]:
    """Mean, min and max of each metric over repetitions. None if any repetition could not compute it."""
    summary = {}
    for name in repetitions[0]["metrics"]:
        values = [rep["metrics"][name] for rep in repetitions]
        summary[name] = None if any(v is None for v in values) else {
            "mean": round(statistics.mean(values), 5), "min": min(values), "max": max(values)}
    return summary
