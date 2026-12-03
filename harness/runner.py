"""Experiment runner: every case × every model × N repetitions, with the same inputs and evaluators."""
import copy
import json
import re
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import yaml

from harness.dataset import Dataset, DatasetError, check_commits
from harness.evaluators import aggregate, evaluate_case, summarize
from reviewer import cli, llm
from reviewer.diff import load_pr
from reviewer.providers import ModelProvider, ProviderConfigError, build_provider

MODELS_FILE = "eval/config/models.yaml"
REPORTS_DIR = "eval/reports"
NO_LLM = "none"  # model key of the deterministic-only run


def load_models(path: str = MODELS_FILE) -> dict[str, dict]:
    return yaml.safe_load(Path(path).read_text())["models"]


def load_production_key(path: str = MODELS_FILE) -> str:
    return yaml.safe_load(Path(path).read_text())["production"]


def make_providers(keys: list[str], path: str = MODELS_FILE) -> dict[str, ModelProvider | None]:
    """Builds every provider before running anything, so a missing key fails before spending."""
    models = load_models(path)
    if unknown := [k for k in keys if k != NO_LLM and k not in models]:
        raise ProviderConfigError(f"unknown models {unknown}; configured: {[NO_LLM, *models]}")
    return {key: None if key == NO_LLM else build_provider(models[key]) for key in keys}


def _git(*args: str) -> str:
    return subprocess.run(["git", *args], capture_output=True, text=True).stdout.strip()


def run_shared_tools(dataset: Dataset) -> dict[str, list | Exception]:
    """ruff and pytest findings per case. They do not depend on the model, so they run once."""
    tools: dict[str, list | Exception] = {}
    for case in dataset.cases:
        print(f"[tools] {case.id}", file=sys.stderr)
        try:
            tools[case.id] = cli.run_tools(load_pr(dataset.base, case.head), case.head, ".", None)
        except Exception as error:
            tools[case.id] = error
    return tools


def run_case(dataset: Dataset, case, tools, provider: ModelProvider | None) -> dict:
    start = time.monotonic()
    try:
        if isinstance(tools, Exception):
            raise tools
        # A copy: policy.merge may raise the severity of these findings, which would leak across models.
        result = cli.run(dataset.base, case.head, use_llm=provider is not None, pr_description=case.description,
                         tools=copy.deepcopy(tools), provider=provider)
        error = None
    except Exception as exc:  # one broken case must not lose the rest of the experiment
        result, error = {"decision": None, "standards_decision": None, "findings": [], "llm": None,
                         "llm_error": None, "pipeline": None}, f"{type(exc).__name__}: {exc}"
    return {**result, "case_id": case.id, "error": error, "duration_s": round(time.monotonic() - start, 2)}


def run_experiment(name: str, dataset: Dataset, model_key: str, provider: ModelProvider | None, runs: int,
                   tools: dict) -> dict:
    repetitions = []
    for n in range(1, runs + 1):
        records, scores = {}, {}
        for case in dataset.cases:
            print(f"[{model_key} {n}/{runs}] {case.id}", file=sys.stderr)
            records[case.id] = run_case(dataset, case, tools[case.id], provider)
            scores[case.id] = evaluate_case(case, records[case.id])
        repetitions.append({"index": n, "records": records, "scores": scores,
                            **aggregate(dataset.cases, records, scores)})
    versions = {r["llm"]["model_version"] for rep in repetitions for r in rep["records"].values() if r["llm"]}
    return {
        "schema": 1,
        "experiment": name,
        "created": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "git_sha": _git("rev-parse", "HEAD"),
        "git_dirty": bool(_git("status", "--porcelain", "--untracked-files=no")),
        "profile": "llm" if provider else "deterministic",
        "prompt_version": llm.PROMPT_VERSION if provider else None,
        "dataset": {"name": dataset.name, "version": dataset.version, "hash": dataset.hash, "base": dataset.base},
        "cases": {c.id: {"branch": c.branch, "pr": c.pr, "head": c.head, "tags": c.tags,
                         "expected_decision": c.expected_decision,
                         "expected_findings": [{"id": i.id, "severity": i.severity, "rule": i.rule, "file": i.file,
                                                "line": i.line, "ambiguous": i.ambiguous} for i in c.issues]}
                  for c in dataset.cases},
        "model": {"key": model_key, "provider": provider.provider_name() if provider else None,
                  "name": provider.model_name() if provider else None, "versions": sorted(v for v in versions if v)},
        "runs": runs,
        "summary": summarize(repetitions),
        "undefined": {k: v for rep in repetitions for k, v in rep["undefined"].items()},
        "repetitions": repetitions,
        "langfuse": {"published": False},
    }


def retriable(record: dict) -> bool:
    """Only calls that got no answer (timeout, connection, rate limit). A model that answers badly is a result."""
    return bool(record["llm_error"]) and not record["llm_error"].startswith("LLMReviewError")


def retry_errors(report: dict, dataset: Dataset, provider: ModelProvider) -> list[str]:
    """Runs again the cases whose LLM call got no answer, in place, and records which ones."""
    if dataset.hash != report["dataset"]["hash"] or llm.PROMPT_VERSION != report["prompt_version"]:
        raise DatasetError("the dataset or the prompt changed since the report; run a new experiment")
    if subprocess.run(["git", "diff", "--quiet", report["git_sha"], "--", "reviewer"]).returncode:
        raise DatasetError("the reviewer changed since the report; run a new experiment")
    check_commits(dataset)
    by_id, retried = {c.id: c for c in dataset.cases}, []
    for repetition in report["repetitions"]:
        records, scores = repetition["records"], repetition["scores"]
        for case_id in [c for c, record in records.items() if retriable(record)]:
            case, previous = by_id[case_id], records[case_id]["llm_error"].split(":")[0]
            tools = run_shared_tools(Dataset(**{**vars(dataset), "cases": [case]}))
            records[case_id] = run_case(dataset, case, tools[case_id], provider)
            scores[case_id] = evaluate_case(case, records[case_id])
            retried.append(f"run {repetition['index']}: {case_id} ({previous})")
        repetition |= aggregate(dataset.cases, records, scores)
    report["summary"] = summarize(report["repetitions"])
    report["undefined"] = {k: v for rep in report["repetitions"] for k, v in rep["undefined"].items()}
    report["retried"] = report.get("retried", []) + retried
    return retried


def report_path(report: dict, directory: str = REPORTS_DIR) -> Path:
    slug = re.sub(r"[^\w.-]+", "-", f"{report['experiment']}--{report['model']['key']}")
    return Path(directory, f"{slug}.json")


def save_report(report: dict, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")  # atomic: a crash never leaves a truncated report
    temporary.write_text(json.dumps(report, indent=1))
    temporary.replace(path)


def run_all(name: str, dataset: Dataset, providers: dict[str, ModelProvider | None], runs: int) -> list[Path]:
    """Runs and saves one report per model."""
    check_commits(dataset)
    tools = run_shared_tools(dataset)
    paths = []
    for key, provider in providers.items():
        report = run_experiment(name, dataset, key, provider, runs, tools)
        path = report_path(report)
        save_report(report, path)
        paths.append(path)
    return paths
