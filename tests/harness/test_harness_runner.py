"""Dataset loading and the runner, on a throwaway git repo with a fake model."""
import hashlib
import json
import subprocess

import pytest
import yaml

from harness import runner
from harness.dataset import DatasetError, check_commits, load_dataset
from reviewer import telemetry
from reviewer.providers import Generation

LABELS = """
- pr: feature/leak
  expected_decision: block
  issues:
    - {id: L-1, severity: S1, rule: "3", file: app/svc.py, line: 5, description: leak}
- pr: feature/clean
  expected_decision: approve
  issues: []
"""


class FakeProvider:
    def __init__(self, reply):
        self.reply, self.prompts = reply, []

    def generate(self, messages):
        self.prompts.append(messages[1]["content"])
        text = self.reply(messages[1]["content"])
        return Generation(text, 100, 10, 0.01, 1.0, "fake-1")

    def model_name(self):
        return "fake/model"

    def model_version(self):
        return "fake-1"

    def provider_name(self):
        return "fake"


def detect_leak(prompt):
    found = [{"severity": "S1", "rule": "3", "file": "app/svc.py", "line": 5, "explanation": "leak",
              "suggested_fix": "redact", "confidence": 0.95}] if "str(customer)" in prompt else []
    return json.dumps({"findings": found})


@pytest.fixture
def project(tmp_path, monkeypatch):
    def git(*args):
        return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args], cwd=tmp_path,
                              check=True, capture_output=True, text=True).stdout.strip()

    def write(path, text):
        target = tmp_path / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text)

    git("init", "-q", "-b", "main")
    write("TEAM-STANDARDS.md", "rules")
    write("app/privacy.py", 'PII_FIELDS = {"email"}\n')
    write("app/models.py", "class Customer:\n    email: str\n")
    write("tests/test_ok.py", "def test_ok():\n    assert True\n")
    git("add", "-A")
    git("commit", "-qm", "base")
    base, heads = git("rev-parse", "HEAD"), {}
    for name, body in (("leak", "str(customer)"), ("clean", "customer is not None")):
        git("checkout", "-qb", f"feature/{name}", "main")
        write("app/svc.py", f'"""Svc."""\n\n\ndef f(customer):\n    return {body}\n')
        write("tests/test_ok.py", f"def test_ok():\n    assert '{name}'\n")
        git("add", "-A")
        git("commit", "-qm", name)
        heads[name] = git("rev-parse", "HEAD")
    git("checkout", "-q", "main")
    write("eval/labels.yaml", LABELS)
    manifest = {"name": "mini-v1", "version": 1, "base": base,
                "labels": {"file": "eval/labels.yaml", "sha256": hashlib.sha256(LABELS.encode()).hexdigest()},
                "cases": [{"id": n, "branch": f"feature/{n}", "pr": i, "head": heads[n], "description": "d"}
                          for i, n in enumerate(heads, 1)]}
    write("eval/datasets/mini-v1.yaml", yaml.safe_dump(manifest))
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(telemetry, "TELEMETRY_FILE", str(tmp_path / "telemetry.jsonl"))
    return tmp_path


def test_run_all_writes_one_report_per_model_with_the_same_inputs(project):
    dataset = load_dataset("mini-v1")
    first, second = FakeProvider(detect_leak), FakeProvider(lambda _: '{"findings": []}')
    paths = runner.run_all("exp", dataset, {"good": first, "blind": second}, runs=2)
    good, blind = (json.loads(p.read_text()) for p in paths)
    assert first.prompts == second.prompts and len(first.prompts) == 4
    assert good["summary"]["decision_correctness"]["mean"] == 1.0 and good["summary"]["precision"]["mean"] == 1.0
    assert blind["summary"]["critical_unsafe_approvals"]["max"] == 1
    assert good["summary"]["pipeline_compliance"]["min"] == good["summary"]["trust_policy_compliance"]["min"] == 1.0
    assert good["model"] == {"key": "good", "provider": "fake", "name": "fake/model", "versions": ["fake-1"]}
    assert good["dataset"]["hash"] == blind["dataset"]["hash"] and good["prompt_version"]


def test_model_failure_is_recorded_with_its_cost_and_the_rest_continues(project):
    provider = FakeProvider(lambda p: "not json" if "str(customer)" in p else '{"findings": []}')
    path, = runner.run_all("exp", load_dataset("mini-v1"), {"flaky": provider}, runs=1)
    result = json.loads(path.read_text())
    scores = result["repetitions"][0]["scores"]
    assert scores["leak"]["pr_outcome"] == "error" and scores["clean"]["decision_correct"]
    assert result["repetitions"][0]["metrics"]["cost_usd_total"] == pytest.approx(0.04)  # 3 failed attempts + 1


def test_retry_repeats_only_calls_without_an_answer(project):
    class Flaky(FakeProvider):
        down = True

        def generate(self, messages):
            if "str(customer)" in messages[1]["content"] and self.down:
                raise TimeoutError("no answer")
            return super().generate(messages)

    dataset, provider = load_dataset("mini-v1"), Flaky(detect_leak)
    path, = runner.run_all("exp", dataset, {"m": provider}, runs=1)
    result = json.loads(path.read_text())
    assert result["summary"]["execution_error_rate"]["max"] == 0.5
    provider.down, calls = False, len(provider.prompts)
    assert runner.retry_errors(result, dataset, provider) == ["run 1: leak (TimeoutError)"]
    assert len(provider.prompts) == calls + 1  # the case that worked is not repeated
    assert result["summary"]["execution_error_rate"]["max"] == 0 and result["summary"]["s1_recall"]["min"] == 1.0


def test_invalid_model_answers_are_not_retried(project):
    dataset, provider = load_dataset("mini-v1"), FakeProvider(lambda _: "not json")
    path, = runner.run_all("exp", dataset, {"m": provider}, runs=1)
    result = json.loads(path.read_text())
    assert runner.retry_errors(result, dataset, provider) == []
    assert result["summary"]["execution_error_rate"]["max"] == 1.0


def test_crash_in_one_case_does_not_stop_the_experiment(project, monkeypatch):
    original = runner.cli.run

    def flaky(base, head, **kwargs):
        if kwargs["pr_description"] == "d" and head == dataset.cases[0].head:
            raise RuntimeError("boom")
        return original(base, head, **kwargs)

    dataset = load_dataset("mini-v1")
    monkeypatch.setattr(runner.cli, "run", flaky)
    path, = runner.run_all("exp", dataset, {"none": None}, runs=1)
    result = json.loads(path.read_text())
    assert result["summary"]["pr_error"]["max"] == 1 and result["profile"] == "deterministic"


def test_shared_tool_findings_are_not_modified_by_a_run(project, monkeypatch):
    from reviewer.schema import Finding

    dataset = load_dataset("mini-v1")
    shared = {c.id: [Finding("S3", "3", "app/svc.py", 5, "x", "y", "deterministic")] for c in dataset.cases}
    runner.run_experiment("exp", dataset, "m", FakeProvider(detect_leak), 1, shared)
    assert {f.severity for findings in shared.values() for f in findings} == {"S3"}


def test_changed_labels_require_a_new_dataset_version(project):
    (project / "eval/labels.yaml").write_text(LABELS.replace("S1", "S2"))
    with pytest.raises(DatasetError, match="new dataset version"):
        load_dataset("mini-v1")


def test_missing_commit_and_missing_dataset_fail_early(project):
    dataset = load_dataset("mini-v1")
    dataset.cases[0].head = "f" * 40
    with pytest.raises(DatasetError, match="git fetch"):
        check_commits(dataset)
    with pytest.raises(DatasetError, match="not found"):
        load_dataset("nope")
