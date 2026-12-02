"""Markdown for the terminal, the CI job summary and model comparisons."""
from harness.gate import decisions

ICONS = {"pass": "✅", "warn": "⚠️", "fail": "❌"}
COMPARED = ("precision", "recall", "s1_recall", "false_discovery_rate", "finding_fn_rate", "severity_accuracy",
            "decision_correctness", "standards_correctness", "pr_false_positive_rate", "pr_false_negative_rate",
            "unsafe_approvals", "critical_unsafe_approvals", "trust_policy_compliance", "pipeline_compliance",
            "execution_error_rate", "cost_usd_mean", "latency_s_mean")


def _number(value: float | None) -> str:
    return "n/a" if value is None else f"{value:.4g}"


def _stats(stats: dict | None) -> str:
    if stats is None:
        return "n/a"
    if stats["min"] == stats["max"]:
        return _number(stats["mean"])
    return f"{_number(stats['mean'])} ({_number(stats['min'])}–{_number(stats['max'])})"


def title(report: dict) -> str:
    model = report["model"]["name"] or "no LLM (deterministic checks)"
    return (f"{report['experiment']} · {model} · {report['dataset']['name']} · {report['runs']} run(s) · "
            f"prompt {report['prompt_version'] or '—'}")


def report_summary(report: dict) -> str:
    lines = [f"### {title(report)}", "", "| PR case | Expected | Gate decision per run | Missed findings (per run) |",
             "|---|---|---|---|"]
    for case, info in report["cases"].items():
        missed = [",".join(rep["scores"][case]["scored"]["missed"]) or "–" for rep in report["repetitions"]]
        lines.append(f"| {case} (#{info['pr']}) | {info['expected_decision']} | {', '.join(decisions(report)[case])} | "
                     f"{' / '.join(missed)} |")
    lines += ["", "| Metric | Mean (min–max) |", "|---|---|"]
    lines += [f"| {name} | {_stats(report['summary'][name])} |" for name in COMPARED]
    totals = [f"{name} {_stats(report['summary'][name])}" for name in
              ("finding_tp", "finding_fp", "finding_fn", "pr_tp", "pr_fp", "pr_tn", "pr_fn", "pr_error")]
    lines += ["", "Counts: " + " · ".join(totals)]
    if report.get("retried"):
        lines += ["", "Retried after a transport error: " + "; ".join(report["retried"])]
    undefined = {k: v for k, v in report["undefined"].items() if k in COMPARED}
    if undefined:
        lines += ["", "Not computable: " + "; ".join(f"{k} ({v})" for k, v in undefined.items())]
    return "\n".join(lines) + "\n"


def gate_summary(report: dict, results: list[dict], ok: bool) -> str:
    lines = [f"## Regression gate: {'passed' if ok else 'FAILED'}", "", title(report), "",
             "| | Check | Level | Actual | Required |", "|---|---|---|---|---|"]
    lines += [f"| {ICONS[r['status']]} | {r['metric']} ({r['stat']}) | {r['level']} | {_number(r['actual'])} | "
              f"{r['limit']} |" for r in results]
    return "\n".join(lines) + "\n"


def comparison(reports: list[dict]) -> str:
    """Side by side. Reports must share the dataset, or the numbers would not be comparable."""
    if len({r["dataset"]["hash"] for r in reports}) != 1:
        raise ValueError("the reports were measured on different datasets")
    names = [r["model"]["key"] for r in reports]
    lines = ["## Model comparison", "", f"Dataset {reports[0]['dataset']['name']}", "",
             "| Metric | " + " | ".join(names) + " |", "|---|" + "---|" * len(names),
             "| runs | " + " | ".join(str(r["runs"]) for r in reports) + " |"]
    lines += [f"| {m} | " + " | ".join(_stats(r["summary"][m]) for r in reports) + " |" for m in COMPARED]
    per_report = [decisions(r) for r in reports]
    changed = [c for c in per_report[0] if len({tuple(sorted(d[c])) for d in per_report}) > 1]
    lines += ["", "### Cases whose decisions differ", ""]
    if not changed:
        return "\n".join([*lines, "None."]) + "\n"
    lines += ["| Case | " + " | ".join(names) + " |", "|---|" + "---|" * len(names)]
    lines += [f"| {c} | " + " | ".join(", ".join(d[c]) for d in per_report) + " |" for c in changed]
    return "\n".join(lines) + "\n"
