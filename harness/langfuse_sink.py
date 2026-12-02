"""Publishes finished reports to Langfuse. Optional: it reads a report and never changes its results.

Publishing replays a saved report through the SDK's experiment runner, so it can be retried and a Langfuse
outage cannot affect an evaluation. Consequence: span durations are those of the replay; the real latency
is in the `latency_s` score and in the generation metadata.

Only metadata leaves the machine (SPEC §8): ids, commits, and the severity, rule, file and line of each
finding. No diffs, prompts, PR descriptions, explanations or error messages.
"""
import os
import time
import urllib.error
import urllib.request

from harness.dataset import Dataset

REQUIRED_ENV = ("LANGFUSE_BASE_URL", "LANGFUSE_PUBLIC_KEY", "LANGFUSE_SECRET_KEY")
VERIFY_TIMEOUT_S = 90


class PublishError(Exception):
    """Langfuse is not configured, not reachable, or did not store the data."""


def configured() -> bool:
    return all(os.environ.get(name) for name in REQUIRED_ENV)


def connect():
    if missing := [name for name in REQUIRED_ENV if not os.environ.get(name)]:
        raise PublishError(f"not configured: {', '.join(missing)}")
    base_url = os.environ["LANGFUSE_BASE_URL"].rstrip("/")
    try:  # a quick probe: the SDK would retry for a long time
        urllib.request.urlopen(f"{base_url}/api/public/health", timeout=5).close()
    except (urllib.error.URLError, OSError, ValueError) as error:
        raise PublishError(f"Langfuse is not reachable at LANGFUSE_BASE_URL ({type(error).__name__})") from error
    try:
        from langfuse import Langfuse
    except ImportError as error:
        raise PublishError("the SDK is missing; run: pip install -r requirements-eval.txt") from error
    try:
        client = Langfuse(base_url=base_url, sample_rate=1.0, tracing_enabled=True)  # sampling would drop cases
        client.auth_check()
    except Exception as error:
        raise PublishError(f"authentication failed ({type(error).__name__})") from error
    return client


def item_id(dataset: str, case_id: str) -> str:
    return f"{dataset}:{case_id}"


def sync_dataset(client, dataset: Dataset) -> int:
    """Creates or updates the dataset and its items. Stable ids make it idempotent. The repo is the source."""
    client.create_dataset(name=dataset.name, description="Synced from the repository; do not edit here.",
                          metadata={"version": dataset.version, "hash": dataset.hash, "base": dataset.base})
    for case in dataset.cases:
        client.create_dataset_item(
            dataset_name=dataset.name, id=item_id(dataset.name, case.id),
            input={"case_id": case.id, "branch": case.branch, "pr": case.pr, "base": dataset.base, "head": case.head},
            expected_output={
                "decision": case.expected_decision,
                "findings": [{"id": i.id, "severity": i.severity, "rule": i.rule, "file": i.file, "line": i.line,
                              "ambiguous": i.ambiguous} for i in case.issues]},
            metadata={"tags": case.tags, "dataset_version": dataset.version, "dataset_hash": dataset.hash},
        )
    return len(dataset.cases)


def safe_output(record: dict) -> dict:
    error = record["error"] or record["llm_error"]
    return {
        "decision": record["decision"],
        "standards_decision": record["standards_decision"],
        "error": error.split(":")[0] if error else None,  # class only: messages may contain payloads
        "findings": [{k: f[k] for k in ("severity", "rule", "file", "line", "source", "confidence")}
                     for f in record["findings"]],
    }


def case_scores(record: dict, score: dict) -> list[dict]:
    """Scores of one case. Values that could not be computed are left out, not sent as zero."""
    outcomes = [o for o in score["scored"]["outcomes"] if not o.get("duplicate")]
    usage = record["llm"] or (record["pipeline"] or {}).get("failed_llm") or {}
    values = {
        "decision_correct": score["decision_correct"],
        "execution_ok": not score["failed"],
        "unsafe_approval": score["unsafe_approval"],
        "critical_unsafe_approval": score["critical_unsafe_approval"],
        "trust_policy_ok": None if score["trust_policy_violations"] is None else not score["trust_policy_violations"],
        "pipeline_ok": None if score["pipeline_violations"] is None else not score["pipeline_violations"],
        "findings_matched": len(score["scored"]["matched"]),
        "findings_false_positive": sum(o["issue"] is None for o in outcomes),
        "findings_missed": len(score["scored"]["missed"]),
        "latency_s": usage.get("latency_s"),
        "cost_usd": usage.get("cost_usd"),
    }
    comments = {"trust_policy_ok": score["trust_policy_violations"], "pipeline_ok": score["pipeline_violations"],
                "findings_missed": score["scored"]["missed"]}
    return [{"name": name, "value": float(value), "data_type": "BOOLEAN" if isinstance(value, bool) else "NUMERIC",
             "comment": "; ".join(comments.get(name) or []) or None}
            for name, value in values.items() if value is not None]


def run_names(report: dict) -> list[str]:
    attempt = report["langfuse"].get("attempts", 0)
    suffix = f" (retry {attempt})" if attempt else ""  # a new name: items of a partial attempt would be mixed in
    return [f"{report['experiment']} / {report['model']['key']} / run {rep['index']}{suffix}"
            for rep in report["repetitions"]]


def _publish_repetition(client, dataset, report: dict, repetition: dict, run_name: str):
    from langfuse import Evaluation

    def task(*, item, **_):
        record = repetition["records"][item.input["case_id"]]
        output = safe_output(record)
        usage = record["llm"] or (record["pipeline"] or {}).get("failed_llm")
        if usage:
            details = {"input": usage["input_tokens"], "output": usage["output_tokens"]}
            cost = {} if usage["cost_usd"] is None else {"cost_details": {"total": usage["cost_usd"]}}
            with client.start_as_current_observation(
                name="llm-review", as_type="generation", model=usage["model_version"] or usage["model"],
                usage_details=details, **cost,
                metadata={"latency_s": round(usage["latency_s"], 2), "attempts": usage["attempts"],
                          "provider": usage["provider"], "prompt_version": usage["prompt_version"]},
            ) as generation:
                if output["error"]:
                    generation.update(level="ERROR", status_message=output["error"])
        elif output["error"]:
            client.create_event(name="execution-error", level="ERROR", status_message=output["error"])
        # Not raised: the SDK would skip the scores of a failed task, and failures must be recorded.
        return output

    def recorded_scores(*, input, **_):
        case = input["case_id"]
        return [Evaluation(**s) for s in case_scores(repetition["records"][case], repetition["scores"][case])]

    def recorded_metrics(*, item_results, **_):
        return [Evaluation(name=name, value=float(value), data_type="NUMERIC")
                for name, value in repetition["metrics"].items() if value is not None]

    metadata = {
        "experiment": report["experiment"], "repetition": repetition["index"], "git_sha": report["git_sha"],
        "profile": report["profile"], "prompt_version": report["prompt_version"],
        "provider": report["model"]["provider"], "model": report["model"]["name"],
        "model_versions": ",".join(report["model"]["versions"]), "dataset": report["dataset"]["name"],
        "dataset_version": report["dataset"]["version"], "dataset_hash": report["dataset"]["hash"],
    }
    return dataset.run_experiment(
        name=report["experiment"], run_name=run_name, task=task, evaluators=[recorded_scores],
        run_evaluators=[recorded_metrics], max_concurrency=4,
        metadata={k: str(v) for k, v in metadata.items() if v is not None},
    )


def _verify(client, trace_ids: list[str], timeout_s: float = VERIFY_TIMEOUT_S) -> None:
    """flush() does not report failed deliveries and ingestion is asynchronous, so read the traces back."""
    pending, deadline = set(trace_ids), time.monotonic() + timeout_s
    while pending:
        for trace_id in sorted(pending):
            try:
                if client.api.observations.get_many(trace_id=trace_id, limit=1).data:
                    pending.discard(trace_id)
            except Exception:  # not ingested yet, or a transient error: retried until the deadline
                break
        if pending and time.monotonic() > deadline:
            raise PublishError(f"{len(pending)} of {len(trace_ids)} traces were not stored after {timeout_s:.0f}s")
        if pending:
            time.sleep(2)


def publish(client, report: dict, dataset: Dataset) -> list[str]:
    """Publishes every repetition as one Langfuse experiment run. Returns their URLs."""
    if dataset.hash != report["dataset"]["hash"]:
        raise PublishError("the report was produced with a different version of the dataset")
    try:
        sync_dataset(client, dataset)
        remote = client.get_dataset(dataset.name)
        if {item.input["case_id"] for item in remote.items} != set(report["cases"]):
            raise PublishError(f"dataset {dataset.name} in Langfuse has other items than the repository")
        urls, traces = [], []
        for repetition, run_name in zip(report["repetitions"], run_names(report), strict=True):
            result = _publish_repetition(client, remote, report, repetition, run_name)
            if len(result.item_results) != len(report["cases"]):
                raise PublishError(f"only {len(result.item_results)} of {len(report['cases'])} cases were recorded")
            urls.append(result.experiment_url)
            traces += [item.trace_id for item in result.item_results]
        _verify(client, traces)
        return urls
    except PublishError:
        raise
    except Exception as error:
        raise PublishError(f"{type(error).__name__} while publishing") from error
