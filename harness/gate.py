"""Regression gate: a report against minimum thresholds and the production baseline.

Thresholds live in eval/config/thresholds.yaml. The result depends only on local files, never on Langfuse.
"""
import json
from pathlib import Path

import yaml

THRESHOLDS_FILE = "eval/config/thresholds.yaml"
BASELINES_DIR = "eval/baselines"
EPSILON = 1e-9
LEVELS = {"mandatory", "warning"}
STATS = {"mean", "min", "max"}


class GateConfigError(Exception):
    """The comparison is not valid (bad thresholds, missing or incomparable baseline)."""


def load_profile(profile: str, path: str = THRESHOLDS_FILE) -> dict:
    profiles = yaml.safe_load(Path(path).read_text())["profiles"]
    if profile not in profiles:
        raise GateConfigError(f"no thresholds for profile {profile!r}")
    for check in [*profiles[profile]["absolute"], *profiles[profile]["baseline"]]:
        limits = {"min", "max"} if check in profiles[profile]["absolute"] else {"max_drop", "max_increase", "max_ratio"}
        if check.get("level") not in LEVELS or check.get("stat") not in STATS or len(limits & set(check)) != 1:
            raise GateConfigError(f"invalid check: {check}")
    return profiles[profile]


def baseline_path(report: dict, directory: str = BASELINES_DIR) -> Path:
    return Path(directory, f"{report['dataset']['name']}.{report['profile']}.json")


def load_baseline(report: dict, directory: str = BASELINES_DIR) -> dict:
    path = baseline_path(report, directory)
    if not path.exists():
        raise GateConfigError(f"no baseline at {path}; create one with `python -m harness promote <report>`")
    baseline = json.loads(path.read_text())
    if baseline["dataset"]["hash"] != report["dataset"]["hash"]:
        raise GateConfigError("the baseline was measured on different cases or labels; promote a new one")
    return baseline


def to_baseline(report: dict) -> dict:
    """What a baseline needs: metadata, metrics and decisions. No finding text."""
    keys = ("schema", "experiment", "created", "git_sha", "git_dirty", "profile", "prompt_version", "dataset", "model",
            "runs", "summary")
    return {**{k: report[k] for k in keys}, "retried": report.get("retried", []), "decisions": decisions(report)}


def decisions(report: dict) -> dict[str, list[str]]:
    """Gate decision per case and repetition; `error` when the execution failed."""
    if "decisions" in report:
        return report["decisions"]
    return {case: ["error" if rep["scores"][case]["failed"] else rep["records"][case]["decision"]
                   for rep in report["repetitions"]] for case in report["cases"]}


def _result(check: dict, kind: str, actual: float | None, limit: str, ok: bool) -> dict:
    status = "pass" if ok else ("fail" if check["level"] == "mandatory" else "warn")
    return {"metric": check["metric"], "stat": check["stat"], "kind": kind, "level": check["level"],
            "actual": actual, "limit": limit, "status": status}


def _value(source: dict, check: dict) -> float | None:
    if check["metric"] not in source["summary"]:
        raise GateConfigError(f"unknown metric: {check['metric']}")
    stats = source["summary"][check["metric"]]
    return None if stats is None else stats[check["stat"]]


def evaluate(report: dict, profile: dict, baseline: dict | None) -> list[dict]:
    """One result per check. A metric that could not be computed never passes."""
    if report["runs"] < profile["min_runs"]:
        raise GateConfigError(f"{report['runs']} run(s); this profile needs at least {profile['min_runs']}")
    results = []
    for check in profile["absolute"]:
        actual = _value(report, check)
        if "min" in check:
            limit, ok = f">= {check['min']}", actual is not None and actual >= check["min"] - EPSILON
        else:
            limit, ok = f"<= {check['max']}", actual is not None and actual <= check["max"] + EPSILON
        results.append(_result(check, "absolute", actual, limit, ok))
    for check in profile["baseline"] if baseline else []:
        actual, reference = _value(report, check), _value(baseline, check)
        if reference is None:
            results.append(_result(check, "baseline", actual, "baseline value unknown", False))
            continue
        if "max_drop" in check:
            bound, at_least = reference - check["max_drop"], True
        elif "max_increase" in check:
            bound, at_least = reference + check["max_increase"], False
        else:
            bound, at_least = reference * check["max_ratio"], False
        ok = actual is not None and (actual >= bound - EPSILON if at_least else actual <= bound + EPSILON)
        limit = f"{'>=' if at_least else '<='} {round(bound, 4)} (baseline {reference})"
        results.append(_result(check, "baseline", actual, limit, ok))
    return results


def passed(results: list[dict]) -> bool:
    return all(r["status"] != "fail" for r in results)
