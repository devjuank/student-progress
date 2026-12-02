"""Synthetic cases, records and reports. Nothing here comes from the golden set."""
from harness.dataset import EvalCase
from harness.evaluators import EXPECTED_STATIC_CHECKS, aggregate, evaluate_case, summarize
from reviewer.eval import Issue


def issue(id="i1", severity="S1", rule="3", file="app/x.py", line=20, ambiguous=False) -> Issue:
    return Issue(id, severity, rule, file, line, ambiguous, [(file, line)])


def case(id="a", expected="block", issues=None) -> EvalCase:
    return EvalCase(id, f"feature/{id}", "0" * 40, 1, "", expected, [issue()] if issues is None else issues)


def finding(severity="S1", rule="3", file="app/x.py", line=20, source="llm", confidence=0.9, candidate=False) -> dict:
    return {"severity": severity, "rule": rule, "file": file, "line": line, "source": source, "candidate": candidate,
            "confidence": None if source == "deterministic" else confidence,
            "explanation": "SECRET-EXPLANATION", "suggested_fix": "SECRET-FIX"}


def usage(**overrides) -> dict:
    return {"model": "test/model", "model_version": "model-1", "provider": "test", "prompt_version": "p1",
            "input_tokens": 100, "output_tokens": 20, "cost_usd": 0.01, "latency_s": 2.0, "attempts": 1,
            "candidates_sent": 0, **overrides}


def record(findings=None, decision="block", standards="block", llm="default", llm_error=None, error=None,
           case_id="a", **pipeline) -> dict:
    return {
        "case_id": case_id, "decision": decision, "standards_decision": standards,
        "findings": [finding()] if findings is None else findings,
        "llm": usage() if llm == "default" else llm, "llm_error": llm_error, "error": error, "duration_s": 1.0,
        "pipeline": {"static_checks": sorted(EXPECTED_STATIC_CHECKS), "tools_source": "precomputed",
                     "llm_requested": True, "candidates": 0, "context_files": ["app/x.py"], "failed_llm": None,
                     **pipeline},
    }


def crashed(case_id="a") -> dict:
    return {"case_id": case_id, "decision": None, "standards_decision": None, "findings": [], "llm": None,
            "llm_error": None, "pipeline": None, "error": "RuntimeError: SECRET-MESSAGE", "duration_s": 0.1}


def llm_failure(case_id="a") -> dict:
    return record([], "review", "approve", llm=None, llm_error="LLMReviewError: SECRET-MESSAGE", case_id=case_id)


def repetition(cases, records, index=1) -> dict:
    records = {c.id: r for c, r in zip(cases, records, strict=True)}
    scores = {c.id: evaluate_case(c, records[c.id]) for c in cases}
    return {"index": index, "records": records, "scores": scores, **aggregate(cases, records, scores)}


def report(cases, *runs, key="m", dataset_hash="h1", profile="llm") -> dict:
    repetitions = [repetition(cases, records, i) for i, records in enumerate(runs, 1)]
    return {
        "schema": 1, "experiment": "exp", "created": "2026-01-01T00:00:00+00:00", "git_sha": "abc", "git_dirty": False,
        "profile": profile, "prompt_version": "p1",
        "dataset": {"name": "synthetic-v1", "version": 1, "hash": dataset_hash, "base": "b"},
        "cases": {c.id: {"branch": c.branch, "pr": c.pr, "head": c.head, "tags": [],
                         "expected_decision": c.expected_decision} for c in cases},
        "model": {"key": key, "provider": "test", "name": "test/model", "versions": ["model-1"]},
        "runs": len(repetitions), "summary": summarize(repetitions), "undefined": {}, "repetitions": repetitions,
        "langfuse": {"published": False},
    }
