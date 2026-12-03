"""Versioned datasets: a manifest pins the PRs (by SHA) and the labels (by hash).

The labels stay in their own file, written by a human. If they change, the manifest must be bumped to a
new version; otherwise two experiments with the same dataset name would not be comparable.
"""
import hashlib
import json
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

import yaml

from reviewer.eval import Issue, load_ground_truth

DATASETS_DIR = "eval/datasets"
DECISIONS = {"block", "review", "comment", "approve"}


class DatasetError(Exception):
    """The dataset is inconsistent and must not be evaluated."""


@dataclass
class EvalCase:
    id: str
    branch: str
    head: str
    pr: int
    description: str
    expected_decision: str
    issues: list[Issue]
    tags: list[str] = field(default_factory=list)


@dataclass
class Dataset:
    name: str
    version: int
    base: str
    hash: str
    cases: list[EvalCase]


def load_dataset(name: str, root: str = ".") -> Dataset:
    manifest_path = Path(root, DATASETS_DIR, f"{name}.yaml")
    if not manifest_path.exists():
        raise DatasetError(f"dataset not found: {manifest_path}")
    raw = yaml.safe_load(manifest_path.read_text())
    labels_path = Path(root, raw["labels"]["file"])
    labels_hash = hashlib.sha256(labels_path.read_bytes()).hexdigest()
    if labels_hash != raw["labels"]["sha256"]:
        raise DatasetError(f"{labels_path} changed since {name} was created; create a new dataset version "
                           f"(sha256 is now {labels_hash})")
    labels = {case.branch: case for case in load_ground_truth(str(labels_path))}
    branches = [entry["branch"] for entry in raw["cases"]]
    if sorted(branches) != sorted(labels):
        raise DatasetError(f"cases and labels differ: {sorted(set(branches) ^ set(labels)) or 'duplicated cases'}")
    if len({entry["id"] for entry in raw["cases"]}) != len(branches):
        raise DatasetError("case ids must be unique")
    cases = []
    for entry in raw["cases"]:
        label = labels[entry["branch"]]
        if label.expected_decision not in DECISIONS:
            raise DatasetError(f"{entry['id']}: invalid expected_decision {label.expected_decision!r}")
        cases.append(EvalCase(entry["id"], entry["branch"], str(entry["head"]), int(entry["pr"]),
                              entry["description"].strip(), label.expected_decision, label.issues,
                              entry.get("tags") or []))
    digest = hashlib.sha256(json.dumps(raw, sort_keys=True).encode()).hexdigest()[:16]
    return Dataset(raw["name"], int(raw["version"]), str(raw["base"]), digest, cases)


def check_commits(dataset: Dataset, repo: str = ".") -> None:
    """Fails early when a pinned commit is not in the clone (needs full history and PR branches)."""
    for sha in (dataset.base, *(case.head for case in dataset.cases)):
        found = subprocess.run(["git", "cat-file", "-e", f"{sha}^{{commit}}"], cwd=repo, capture_output=True)
        if found.returncode:
            raise DatasetError(f"commit {sha} is not available; run: "
                               "git fetch origin '+refs/heads/*:refs/remotes/origin/*'")
