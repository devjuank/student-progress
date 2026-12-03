"""Evaluation harness: python -m harness <run|retry|gate|compare|promote|sync-dataset|publish>.

Exit codes: 0 ok · 1 regression (gate) or failed publish · 2 configuration error.
"""
import argparse
import json
import os
import sys
from pathlib import Path

from harness import gate, langfuse_sink, render, runner
from harness.dataset import DatasetError, load_dataset
from reviewer.providers import ProviderConfigError

DEFAULT_DATASET = "golden-set-v1"


def load_report(path: str) -> dict:
    return json.loads(Path(path).read_text())


def try_publish(path: Path) -> bool:
    """Records the outcome in the report's `langfuse` field only. Never raises."""
    report = load_report(str(path))
    try:
        dataset = load_dataset(report["dataset"]["name"])
        urls = langfuse_sink.publish(langfuse_sink.connect(), report, dataset)
        report["langfuse"] = {"published": True, "urls": urls}
        print("published to Langfuse:\n  " + "\n  ".join(str(u) for u in urls))
    except (langfuse_sink.PublishError, DatasetError) as error:
        attempts = report["langfuse"].get("attempts", 0) + 1
        report["langfuse"] = {"published": False, "attempts": attempts, "error": str(error)}
        print(f"WARNING: not published to Langfuse: {error}\n"
              f"The evaluation result is not affected. Retry with: python -m harness publish {path}", file=sys.stderr)
    runner.save_report(report, path)
    return report["langfuse"]["published"]


def cmd_run(args) -> int:
    dataset = load_dataset(args.dataset)
    keys = [runner.load_production_key() if k == "production" else k for k in args.models.split(",")]
    providers = runner.make_providers(list(dict.fromkeys(keys)))
    for path in runner.run_all(args.name, dataset, providers, args.runs):
        print(render.report_summary(load_report(str(path))))
        print(f"report: {path}")
        if args.publish:
            try_publish(path)
    return 0


def cmd_retry(args) -> int:
    report = load_report(args.report)
    if report["langfuse"]["published"]:
        raise gate.GateConfigError("the report is already published; run a new experiment instead")
    if report["profile"] != "llm":
        raise gate.GateConfigError("a deterministic report has no LLM calls to retry")
    provider = runner.make_providers([report["model"]["key"]])[report["model"]["key"]]
    if provider.model_name() != report["model"]["name"]:
        raise gate.GateConfigError("the model configuration changed since the report")
    retried = runner.retry_errors(report, load_dataset(report["dataset"]["name"]), provider)
    runner.save_report(report, Path(args.report))
    print(render.report_summary(report))
    print("retried: " + (", ".join(retried) or "nothing to retry"))
    return 0


def cmd_gate(args) -> int:
    report = load_report(args.report)
    baseline = None if args.no_baseline else gate.load_baseline(report)
    results = gate.evaluate(report, gate.load_profile(report["profile"], args.thresholds), baseline)
    ok = gate.passed(results)
    text = render.gate_summary(report, results, ok)
    print(text)
    if args.summary:
        with open(args.summary, "a") as handle:
            handle.write(text + "\n" + render.report_summary(report))
    return 0 if ok else 1


def cmd_compare(args) -> int:
    text = render.comparison([load_report(p) for p in args.reports])
    print(text)
    if args.summary:
        with open(args.summary, "a") as handle:
            handle.write(text)
    return 0


def cmd_promote(args) -> int:
    report = load_report(args.report)
    if report["git_dirty"] and not args.allow_dirty:
        raise gate.GateConfigError("the report was produced with uncommitted changes, so it is not reproducible")
    errors = report["summary"]["execution_error_rate"]
    if errors is None or errors["max"] > 0:
        raise gate.GateConfigError("the report has execution errors; fix them or use `python -m harness retry`")
    if report["runs"] < gate.load_profile(report["profile"])["min_runs"]:
        raise gate.GateConfigError("not enough repetitions for a baseline")
    path = gate.baseline_path(report)
    runner.save_report(gate.to_baseline(report), path)
    print(f"baseline written to {path}; review and commit it")
    return 0


def cmd_sync(args) -> int:
    dataset = load_dataset(args.dataset)
    count = langfuse_sink.sync_dataset(langfuse_sink.connect(), dataset)
    print(f"{count} items synced to Langfuse dataset {dataset.name}")
    return 0


def cmd_publish(args) -> int:
    if load_report(args.report)["langfuse"]["published"] and not args.force:
        print("already published; use --force to publish it again")
        return 0
    return 0 if try_publish(Path(args.report)) else 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="harness", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(required=True)

    def command(name: str, handler, help_text: str):
        sub = commands.add_parser(name, help=help_text)
        sub.set_defaults(handler=handler)
        return sub

    run = command("run", cmd_run, "run a dataset against one or more models and write reports")
    run.add_argument("--models", default="production",
                     help="comma-separated keys of eval/config/models.yaml, `production`, or `none` (no LLM)")
    run.add_argument("--dataset", default=DEFAULT_DATASET)
    run.add_argument("--runs", type=int, default=3, choices=range(1, 11), metavar="1-10")
    run.add_argument("--name", required=True, help="experiment name")
    run.add_argument("--publish", action="store_true", help="also publish to Langfuse (never fails the run)")

    retry = command("retry", cmd_retry, "repeat the cases of a report whose LLM call got no answer (timeouts...)")
    retry.add_argument("report")

    check = command("gate", cmd_gate, "check a report against thresholds and baseline")
    check.add_argument("report")
    check.add_argument("--thresholds", default=gate.THRESHOLDS_FILE)
    check.add_argument("--no-baseline", action="store_true", help="absolute thresholds only")
    check.add_argument("--summary", help="append the result as Markdown to this file")

    compare = command("compare", cmd_compare, "compare reports measured on the same dataset")
    compare.add_argument("reports", nargs="+")
    compare.add_argument("--summary", help="append the result as Markdown to this file")

    promote = command("promote", cmd_promote, "make a report the production baseline")
    promote.add_argument("report")
    promote.add_argument("--allow-dirty", action="store_true")

    sync = command("sync-dataset", cmd_sync, "copy a dataset to Langfuse")
    sync.add_argument("--dataset", default=DEFAULT_DATASET)

    publish = command("publish", cmd_publish, "publish a saved report to Langfuse")
    publish.add_argument("report")
    publish.add_argument("--force", action="store_true")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        from dotenv import load_dotenv

        load_dotenv()
    except ImportError:
        pass
    try:
        return args.handler(args)
    except (DatasetError, ProviderConfigError, gate.GateConfigError, langfuse_sink.PublishError,
            FileNotFoundError, ValueError) as error:
        print(f"error: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    os.environ.setdefault("LITELLM_LOG", "ERROR")
    sys.exit(main())
