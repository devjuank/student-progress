import copy
import json

import pytest
from factories import case, finding, issue, llm_failure, record, report

from harness import __main__ as cli
from harness import gate, render

SAFE = case("safe", "approve", [])
CASES = [case("a"), SAFE]
GOOD = [record(), record([], "approve", "approve", case_id="safe")]
MISSED_S1 = [record([], "approve", "approve"), GOOD[1]]


def run_gate(candidate, baseline=None, profile="llm"):
    return gate.evaluate(candidate, gate.load_profile(profile), gate.to_baseline(baseline) if baseline else None)


def failures(results):
    return {(r["metric"], r["kind"]) for r in results if r["status"] == "fail"}


def test_good_report_passes_and_matches_its_own_baseline():
    good = report(CASES, GOOD, GOOD, GOOD)
    assert gate.passed(run_gate(good, good))


def test_one_missed_s1_in_one_repetition_fails():
    results = run_gate(report(CASES, GOOD, MISSED_S1, GOOD))
    assert {("s1_recall", "absolute"), ("critical_unsafe_approvals", "absolute")} <= failures(results)


def test_llm_errors_fail_even_if_every_unsafe_pr_is_stopped():
    results = run_gate(report([case("a")], *[[llm_failure()]] * 3))
    assert ("execution_error_rate", "absolute") in failures(results)


def test_precision_target_only_warns_but_regression_fails():
    many = case("a", issues=[issue(f"i{n}", line=20 + 20 * n) for n in range(8)])
    hits = [finding(line=20 + 20 * n) for n in range(8)]
    noise = [finding(rule="5", line=500 + 20 * n) for n in range(3)]
    noisy, clean = report([many], *[[record(hits + noise)]] * 3), report([many], *[[record(hits)]] * 3)
    absolute = run_gate(noisy)
    assert gate.passed(absolute)  # 8/11 = 0.727: above the floor, below the 0.90 target
    assert [r["metric"] for r in absolute if r["status"] == "warn"] == ["precision"]
    assert failures(run_gate(noisy, clean)) == {("precision", "baseline")}


def test_undefined_metric_never_passes():
    nothing_reported = report([SAFE], *[[GOOD[1]]] * 3)
    assert ("precision", "absolute") in failures(run_gate(nothing_reported))


def test_cost_increase_is_only_a_warning():
    good = report(CASES, GOOD, GOOD, GOOD)
    expensive = copy.deepcopy(good)
    expensive["summary"]["cost_usd_mean"]["mean"] *= 10
    results = run_gate(expensive, good)
    assert gate.passed(results)
    assert "cost_usd_mean" in {r["metric"] for r in results if r["status"] == "warn"}


def test_deterministic_profile_tolerates_no_drop():
    good, worse = report(CASES, GOOD, profile="deterministic"), report(CASES, MISSED_S1, profile="deterministic")
    assert gate.passed(run_gate(good, good, "deterministic"))
    assert ("unsafe_approvals", "baseline") in failures(run_gate(worse, good, "deterministic"))


def test_too_few_runs_is_a_configuration_error():
    with pytest.raises(gate.GateConfigError, match="at least 3"):
        run_gate(report(CASES, GOOD))


@pytest.mark.parametrize("check", [
    {"metric": "recall", "stat": "mean", "min": 1, "level": "mandatry"},
    {"metric": "recall", "stat": "mean", "level": "mandatory"},
    {"metric": "recall", "stat": "p99", "min": 1, "level": "mandatory"},
])
def test_invalid_thresholds_are_rejected(tmp_path, check):
    path = tmp_path / "t.yaml"
    path.write_text(json.dumps({"profiles": {"llm": {"min_runs": 1, "absolute": [check], "baseline": []}}}))
    with pytest.raises(gate.GateConfigError):
        gate.load_profile("llm", str(path))


def test_unknown_metric_is_rejected():
    profile = {"min_runs": 1, "baseline": [],
               "absolute": [{"metric": "recal", "stat": "mean", "min": 1, "level": "mandatory"}]}
    with pytest.raises(gate.GateConfigError, match="unknown metric"):
        gate.evaluate(report(CASES, GOOD), profile, None)


def test_cli_exit_codes(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(gate.load_baseline, "__defaults__", (str(tmp_path),))
    monkeypatch.setattr(gate.baseline_path, "__defaults__", (str(tmp_path),))
    good, bad = tmp_path / "good.json", tmp_path / "bad.json"
    good.write_text(json.dumps(report(CASES, GOOD, GOOD, GOOD)))
    bad.write_text(json.dumps(report(CASES, GOOD, MISSED_S1, GOOD)))
    other = tmp_path / "other.json"
    other.write_text(json.dumps(report(CASES, GOOD, GOOD, GOOD, dataset_hash="h2")))

    assert cli.main(["gate", str(good)]) == 2  # no baseline yet
    assert cli.main(["promote", str(good)]) == 0
    assert cli.main(["gate", str(good)]) == 0
    summary = tmp_path / "summary.md"
    assert cli.main(["gate", str(bad), "--summary", str(summary)]) == 1
    assert "FAILED" in summary.read_text()
    assert cli.main(["gate", str(other)]) == 2  # other labels: not comparable
    assert cli.main(["gate", str(tmp_path / "missing.json")]) == 2
    assert "SECRET" not in (tmp_path / "synthetic-v1.llm.json").read_text()


def test_report_with_execution_errors_is_not_promoted(tmp_path):
    path = tmp_path / "r.json"
    path.write_text(json.dumps(report([case("a")], [llm_failure()], [record()], [record()])))
    assert cli.main(["promote", str(path)]) == 2


def test_dirty_report_is_not_promoted(tmp_path):
    dirty = {**report(CASES, GOOD, GOOD, GOOD), "git_dirty": True}
    path = tmp_path / "r.json"
    path.write_text(json.dumps(dirty))
    assert cli.main(["promote", str(path)]) == 2


def test_comparison_lists_changed_cases_and_rejects_other_datasets():
    good, bad = report(CASES, GOOD, key="big"), report(CASES, MISSED_S1, key="small")
    text = render.comparison([good, bad])
    assert "| a | block | approve |" in text and "| safe |" not in text
    with pytest.raises(ValueError):
        render.comparison([good, report(CASES, GOOD, dataset_hash="h2")])


def test_report_summary_explains_undefined_metrics():
    summary = {**report([SAFE], [GOOD[1]]), "undefined": {"precision": "no findings were reported"}}
    assert "precision (no findings were reported)" in render.report_summary(summary)
