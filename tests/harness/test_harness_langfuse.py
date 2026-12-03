"""Langfuse sink with a fake client: what is sent, and that failures never touch the evaluation."""
import json
from types import SimpleNamespace

import pytest
from factories import case, crashed, finding, llm_failure, record, report

from harness import __main__ as cli
from harness import langfuse_sink as sink
from harness.dataset import Dataset

CASES = [case("a"), case("b")]
DATASET = Dataset("synthetic-v1", 1, "b", "h1", CASES)


class FakeClient:
    def __init__(self, stored=True):
        self.items, self.datasets = {}, {}
        data = [1] if stored else []
        self.api = SimpleNamespace(observations=SimpleNamespace(get_many=lambda **_: SimpleNamespace(data=data)))

    def create_dataset(self, name, **kwargs):
        self.datasets[name] = kwargs

    def create_dataset_item(self, id, **kwargs):
        self.items[id] = kwargs


def test_sync_is_idempotent_and_traceable_to_the_pr():
    client = FakeClient()
    sink.sync_dataset(client, DATASET)
    sink.sync_dataset(client, DATASET)
    assert set(client.items) == {"synthetic-v1:a", "synthetic-v1:b"}
    assert client.items["synthetic-v1:a"]["input"] == {
        "case_id": "a", "branch": "feature/a", "pr": 1, "base": "b", "head": "0" * 40}


@pytest.mark.parametrize("rec", [record(), crashed(), llm_failure()])
def test_only_metadata_is_sent(rec):
    rep = report([case("a")], [rec])["repetitions"][0]
    sent = json.dumps([sink.safe_output(rec), sink.case_scores(rec, rep["scores"]["a"])])
    assert "SECRET" not in sent


def test_failed_cases_have_scores():
    rep = report(CASES, [crashed(), record(case_id="b")])["repetitions"][0]
    scores = {s["name"]: s["value"] for s in sink.case_scores(rep["records"]["a"], rep["scores"]["a"])}
    assert scores["execution_ok"] == 0.0 and scores["decision_correct"] == 0.0 and scores["findings_missed"] == 1.0
    assert "trust_policy_ok" not in scores and "cost_usd" not in scores  # unknown is not zero


def test_verify_detects_data_that_was_not_stored():
    sink._verify(FakeClient(), ["t1"])
    with pytest.raises(sink.PublishError, match="1 of 1 traces"):
        sink._verify(FakeClient(stored=False), ["t1"], timeout_s=0)


def test_publish_rejects_a_report_from_other_labels():
    with pytest.raises(sink.PublishError, match="different version"):
        sink.publish(FakeClient(), report(CASES, [record(), record(case_id="b")], dataset_hash="h2"), DATASET)


def test_retry_uses_a_new_run_name():
    rep = report([case("a")], [record()])
    assert sink.run_names(rep) == ["exp / m / run 1"]
    rep["langfuse"]["attempts"] = 1
    assert sink.run_names(rep) == ["exp / m / run 1 (retry 1)"]


def test_langfuse_down_keeps_the_report_and_only_records_the_failure(tmp_path, monkeypatch, capsys):
    for name in sink.REQUIRED_ENV:
        monkeypatch.setenv(name, "x")
    monkeypatch.setenv("LANGFUSE_BASE_URL", "http://127.0.0.1:9")
    monkeypatch.setattr(cli, "load_dataset", lambda _: DATASET)
    original = report([case("a")], [record([finding()])])
    path = tmp_path / "r.json"
    path.write_text(json.dumps(original))
    assert cli.try_publish(path) is False
    saved = json.loads(path.read_text())
    assert saved.pop("langfuse")["attempts"] == 1 and "not reachable" in capsys.readouterr().err
    original.pop("langfuse")
    assert saved == json.loads(json.dumps(original))
    assert cli.main(["publish", str(path)]) == 1
