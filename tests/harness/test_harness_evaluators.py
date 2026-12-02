import itertools

import pytest
from factories import case, crashed, finding, issue, llm_failure, record, repetition, usage

from harness.evaluators import evaluate_case, expected_gate_decision, pipeline_violations, trust_policy_violations
from reviewer import policy
from reviewer.schema import Finding


def metrics(cases, *records):
    return repetition(cases, records)["metrics"]


def test_finding_and_pr_levels_are_separate():
    cases = [case("a", issues=[issue("i1"), issue("i2", rule="4", line=90)]), case("b", "approve", [])]
    rep = repetition(cases, [record([finding(), finding(rule="5")]), record([], "approve", "approve", case_id="b")])
    m = rep["metrics"]
    assert (m["finding_tp"], m["finding_fp"], m["finding_fn"]) == (1, 1, 1)
    assert (m["precision"], m["recall"], m["false_discovery_rate"], m["finding_fn_rate"]) == (0.5, 0.5, 0.5, 0.5)
    assert (m["pr_tp"], m["pr_fp"], m["pr_tn"], m["pr_fn"]) == (1, 0, 1, 0)
    assert m["decision_correctness"] == 1.0


def test_zero_denominators_are_undefined_with_a_reason_not_zero_or_one():
    rep = repetition([case("b", "approve", [])], [record([], "approve", "approve")])
    for name in ("precision", "recall", "s1_recall", "pr_false_negative_rate", "severity_accuracy"):
        assert rep["metrics"][name] is None and rep["undefined"][name]
    assert rep["metrics"]["pr_false_positive_rate"] == 0.0
    only_unsafe = repetition([case()], [record()])
    assert only_unsafe["metrics"]["pr_false_positive_rate"] is None


def test_unsafe_approval_is_reported_apart_and_is_critical_with_an_s1():
    cases = [case("a"), case("b", issues=[issue(severity="S2")])]
    m = metrics(cases, record([], "approve", "approve"), record([finding("S3")], "comment", "comment", case_id="b"))
    assert (m["unsafe_approvals"], m["critical_unsafe_approvals"], m["pr_fn"]) == (2, 1, 2)
    assert m["unsafe_approval_rate"] == 1.0


def test_blocking_a_safe_pr_is_a_false_positive_not_an_unsafe_approval():
    m = metrics([case("b", "approve", [])], record([finding("S2")], "review"))
    assert (m["pr_fp"], m["unsafe_approvals"], m["pr_false_positive_rate"]) == (1, 0, 1.0)


def test_expected_review_counts_as_stop_and_is_left_out_of_standards_accuracy():
    m = metrics([case(expected="review")], record([finding("S2")], "review"))
    assert m["decision_correctness"] == 1.0 and m["standards_correctness"] is None


@pytest.mark.parametrize("failure", [crashed(), llm_failure()])
def test_a_failed_execution_is_never_a_correct_decision(failure):
    # The gate answers `review` when the LLM fails; a model that always fails must not look safe.
    m = metrics([case()], failure)
    assert m["decision_correctness"] == 0.0 and m["execution_error_rate"] == 1.0
    assert (m["pr_error"], m["pr_tp"], m["recall"], m["s1_recall"]) == (1, 0, 0.0, 0.0)


def test_findings_of_a_failed_execution_do_not_score():
    broken = record([finding(source="deterministic")], "block", llm=None, llm_error="X: y")
    assert metrics([case()], broken)["finding_tp"] == 0


def test_compliance_is_undefined_when_every_run_crashed():
    m = metrics([case()], crashed())
    assert m["trust_policy_compliance"] is None and m["pipeline_compliance"] is None


@pytest.mark.parametrize(("findings", "llm_failed", "expected"), [
    ([finding("S2", source="deterministic")], False, "block"),
    ([finding("S1", confidence=0.8)], False, "block"),
    ([finding("S1", confidence=0.79)], False, "review"),
    ([finding("S1", confidence=None)], False, "review"),
    ([finding("S2", confidence=0.99)], False, "review"),
    ([finding("S1", source="deterministic", candidate=True)], False, "review"),
    ([finding("S3")], False, "comment"),
    ([finding("S3")], True, "review"),
    ([], True, "review"),
    ([], False, "approve"),
])
def test_expected_gate_decision_follows_spec_6(findings, llm_failed, expected):
    assert expected_gate_decision(findings, llm_failed) == expected


def test_current_policy_complies_with_the_independent_table():
    kinds = [finding(s, source=src, confidence=c, candidate=cand)
             for s in ("S1", "S2", "S3") for src, c, cand in
             (("llm", 0.5, False), ("llm", 0.9, False), ("deterministic", None, False), ("deterministic", None, True))]
    for pair in itertools.combinations(kinds, 2):
        for llm_failed in (False, True):
            assert policy.decide([Finding(**f) for f in pair], llm_failed) == expected_gate_decision(pair, llm_failed)


def test_trust_policy_violation_is_detected():
    assert trust_policy_violations(record(decision="approve"))
    assert trust_policy_violations(llm_failure()) == []
    assert trust_policy_violations(record([], "approve", llm=None, llm_error="X: y"))


@pytest.mark.parametrize("changes", [
    {"static_checks": ["check_secrets"]},
    {"tools_source": "executed"},
    {"candidates": 2},
    {"context_files": ["app/other.py"]},
    {"llm_requested": False},
])
def test_pipeline_violations(changes):
    assert pipeline_violations(record()) == []
    assert pipeline_violations(record(**changes))


def test_too_many_attempts_is_a_violation_even_when_the_llm_failed():
    failure = record([], "review", llm=None, llm_error="X: y", failed_llm=usage(attempts=4))
    assert pipeline_violations(failure) == ["4 LLM attempts"]


def test_cost_includes_failed_calls_and_unknown_cost_is_not_zero():
    cases = [case("a"), case("b")]
    failure = record([], "review", llm=None, llm_error="X: y", failed_llm=usage(cost_usd=0.03), case_id="b")
    assert metrics(cases, record(), failure)["cost_usd_total"] == 0.04
    unknown = repetition(cases, [record(), record(llm=usage(cost_usd=None), case_id="b")])
    assert unknown["metrics"]["cost_usd_total"] is None and "unknown" in unknown["undefined"]["cost_usd_total"]


def test_duplicate_findings_are_not_false_positives():
    score = evaluate_case(case(), record([finding(), finding(line=22)]))
    assert score["scored"]["matched"] == ["i1"]
    assert metrics([case()], record([finding(), finding(line=22)]))["precision"] == 1.0
