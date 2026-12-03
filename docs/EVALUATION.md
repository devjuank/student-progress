# Continuous evaluation

How to measure the AI Quality Gate, compare models and stop regressions. Results and their analysis are
in `EVAL.md`; the reasons behind the design are in `DECISIONS.md` (ADR-007 to ADR-009).

**What passing means.** The candidate did not get worse on 8 known PRs with 13 labeled issues. It does not
prove that the gate is safe in production, or that it works on code unlike these PRs.

## 1. Architecture

```
eval/datasets/*.yaml ──┐
eval/config/models.yaml ─► harness run ─► reviewer (same code as the gate) ─► evaluators
                                                                                 │
                              eval/reports/<experiment>--<model>.json  ◄─────────┘   source of truth
                                   │                        │
                 harness gate ◄────┘                        └────► harness publish ─► Langfuse (optional)
        thresholds.yaml + baseline → exit code
```

| Part | File | Knows about |
|---|---|---|
| Model providers | `reviewer/providers.py` | LiteLLM, API keys |
| Dataset loader | `harness/dataset.py` | Manifests and labels |
| Evaluators | `harness/evaluators.py` | Nothing external: pure functions |
| Runner | `harness/runner.py` | Reviewer, providers |
| Regression gate | `harness/gate.py` | Reports, thresholds, baselines |
| Langfuse | `harness/langfuse_sink.py` | Finished reports only |

`python -m reviewer.eval` still works as before. The harness reuses its finding matching (SPEC §7).

### Metrics

| Metric | Meaning |
|---|---|
| `precision`, `recall` | Per finding, ambiguous issues excluded (strict view); `inclusive_*` counts them |
| `false_discovery_rate` | FP / (TP + FP). Findings have no true negatives, so a finding-level "false positive rate" does not exist |
| `finding_fn_rate` | FN / (TP + FN) |
| `s1_recall` | Recall over S1 issues |
| `pr_tp/fp/tn/fn`, `pr_false_positive_rate`, `pr_false_negative_rate` | Per PR. Positive = should be stopped (`block` or `review`) |
| `decision_correctness` | PRs stopped or let through as expected |
| `unsafe_approvals` | PRs that should be stopped and got through; `critical_` when the PR has an S1 issue |
| `trust_policy_compliance` | Decisions that match the SPEC §6 table, written again in the evaluators and not imported from the policy |
| `pipeline_compliance` | Tool usage: every static check ran, ruff/pytest results were shared, candidates reached the LLM, at most 3 attempts, no findings outside the PR context |
| `execution_error_rate` | Runs where the review crashed or the LLM failed |
| `cost_usd_*`, `latency_s_*` | Per PR. Unknown cost is `n/a`, never 0 |

- The reviewer is a fixed pipeline without LLM tool calls, so "tool usage" checks its steps.
- **A failed execution is never a correct decision.** The gate answers `review` when the LLM fails, so a
  model that always fails would otherwise look safe.
- A metric with a zero denominator is `n/a` with a reason. A mandatory threshold on it fails.

## 2. Start Langfuse locally

Needs Docker, about 5 GB of free disk for images and about 3 GB of memory (measured idle). Langfuse
recommends 4 cores and 16 GiB.

```bash
infra/langfuse/init-env.sh                                         # once: creates .env with random secrets
docker compose -f infra/langfuse/docker-compose.yml up -d --wait   # the first start takes a few minutes
curl localhost:3000/api/public/health                              # {"status":"OK","version":"4.91.0"}
```

Open http://localhost:3000 and log in with `LANGFUSE_INIT_USER_EMAIL` and `LANGFUSE_INIT_USER_PASSWORD`
from `infra/langfuse/.env`. Then connect the harness by adding this to the `.env` in the repository root:

```bash
LANGFUSE_BASE_URL=http://localhost:3000
LANGFUSE_PUBLIC_KEY=   # LANGFUSE_INIT_PROJECT_PUBLIC_KEY in infra/langfuse/.env
LANGFUSE_SECRET_KEY=   # LANGFUSE_INIT_PROJECT_SECRET_KEY in infra/langfuse/.env
```

```bash
pip install -r requirements-eval.txt                               # the Langfuse SDK
docker compose -f infra/langfuse/docker-compose.yml down           # stop; data stays in the volumes
docker compose -f infra/langfuse/docker-compose.yml down -v        # stop and DELETE all data
```

The compose file is the official one for v4.91.0 with the changes listed at its top. It is for local use:
no backups, TLS or high availability. The Python SDK v5 needs a server version of at least 4.59.0.

## 3. Configure model providers

Models are entries in `eval/config/models.yaml`. The evaluators never see which one is running.

- **Anthropic:** add `provider: anthropic` and `model:`. The key comes from `ANTHROPIC_API_KEY`.
- **OpenAI-compatible server** (vLLM, Ollama, llama.cpp): use the `self-hosted` entry and set:

  ```bash
  SELF_HOSTED_MODEL=<model name on the server>
  SELF_HOSTED_BASE_URL=http://localhost:11434/v1
  SELF_HOSTED_API_KEY=unused
  ```

`pricing` sets the price per million tokens when LiteLLM does not know the model. Settings are checked
before the first call. `production` must name the model the gate uses (`REVIEWER_MODEL`).

## 4. Add a golden test case

Datasets are immutable: a new case means a new version, so results with the same dataset name stay comparable.

1. Create the PR branch and push it. Its commits must stay available, because cases are pinned by SHA.
2. Copy the labels to a new file (for example `eval/ground_truth_v2.yaml`) and add the new entry. A human
   writes it **before** any model reviews the PR, and it is not edited after seeing the output.
3. Copy `eval/datasets/golden-set-v1.yaml` to `golden-set-v2.yaml`. Update `name`, `version` and `labels`
   (`shasum -a 256 <labels file>`), and add the case with its `head` SHA, PR number and description.
   All cases share one `base`; the diff is taken from the merge base.
4. Check it for free: `python -m harness run --dataset golden-set-v2 --models none --runs 1 --name check`.
5. Measure the production model, then promote a baseline for the new dataset (section 7).
6. Point `DEFAULT_DATASET` in `harness/__main__.py` to the new version.

`expected_decision` can be `block`, `review` (a human must decide), `comment` or `approve`.

## 5. Run evaluations locally

```bash
python -m harness run --models none --runs 1 --name my-change     # deterministic checks only, free
python -m harness run --models production --runs 3 --name my-change   # about $0.80 with Opus 5.5
python -m harness gate eval/reports/my-change--opus.json; echo $?
```

Reports go to `eval/reports/` (gitignored). ruff and pytest run once per case and every model gets the same
results. If a call got no answer (timeout, connection), `python -m harness retry <report>` repeats only
those cases and records it in the report. Invalid answers from the model are results and are not retried.

## 6. Compare two models

```bash
python -m harness run --models opus,sonnet --runs 3 --name opus-vs-sonnet
python -m harness compare eval/reports/opus-vs-sonnet--opus.json eval/reports/opus-vs-sonnet--sonnet.json
python -m harness gate eval/reports/opus-vs-sonnet--sonnet.json   # can it replace production?
```

`compare` refuses reports from different datasets. It also lists the cases where the models decided differently:
with 8 PRs, one case explains most differences, so read those before the averages.

## 7. Thresholds and baselines

`eval/config/thresholds.yaml` has two profiles: `llm` (at least 3 runs) and `deterministic`. Each has:
- `absolute` checks: a minimum or maximum value;
- `baseline` checks: the largest accepted drop, increase or ratio against the production baseline.

`mandatory` checks fail the gate. `warning` checks are only shown. `stat` chooses the mean or the worst run;
S1 recall and policy compliance use the worst run.

| Exit code | Meaning |
|---|---|
| 0 | Every mandatory check passed |
| 1 | At least one mandatory check failed |
| 2 | Not a valid comparison: too few runs, no baseline, other dataset, bad configuration |

The baseline (`eval/baselines/<dataset>.<profile>.json`) is what production does today, not a quality goal.
Update it only when a change is accepted, in a reviewed commit:

```bash
python -m harness promote eval/reports/<report>.json
```

It refuses reports with uncommitted changes, execution errors or too few runs.

## 8. Inspect experiments in Langfuse

```bash
python -m harness publish eval/reports/opus-vs-sonnet--opus.json   # or `run --publish`
```

- The command prints one link per repetition. Each repetition is one experiment run of the dataset, named
  `<experiment> / <model> / run <n>`.
- **Datasets → golden-set-v1:** items are the PR cases (`golden-set-v1:<case>`), with PR number, branch and commits.
- **A run:** aggregate metrics as run scores; the metadata has provider, model, prompt version, git SHA and dataset hash.
- **A trace:** one case, with its output, its scores and an `llm-review` generation with tokens and cost.
  Failed cases have level `ERROR` and `execution_ok = 0`.

Three things to know:
- Publishing replays a saved report. Span durations are the replay's; the real latency is the `latency_s` score.
- Only metadata is sent: no diffs, prompts, explanations or error messages (SPEC §8).
- The repository is the source of truth. Syncing is one-way, and edits made in Langfuse do not change evaluations.

If Langfuse is down, the run, the report and the gate are not affected. The command prints a warning, and
`publish` can be repeated later.

## 9. Regression tests in CI

| Workflow | When | What |
|---|---|---|
| `eval-regression` / `deterministic` | PRs that touch the reviewer, harness, eval data, tests or requirements | Lint, tests and the deterministic gate. No secrets |
| `eval-regression` / `llm-regression` | Same PRs, not from forks, after approval | Production model ×3 and the LLM gate |
| `eval-compare` | Manual, after approval | Any models, side by side |

Reports are uploaded as artifacts and the results appear in the job summary.

**Setup, once.** Create the `llm-eval` environment with a required reviewer (Settings → Environments).
**Without this rule the job runs with no approval**, because GitHub creates missing environments unprotected.
Approving runs the PR's reviewer code next to the API key, so read the diff first (ADR-008).

```bash
gh workflow run eval-compare -f models=opus,sonnet -f dataset=golden-set-v1 -f runs=3
```

CI publishes to Langfuse only if the variable `LANGFUSE_BASE_URL` and the secrets `LANGFUSE_PUBLIC_KEY` and
`LANGFUSE_SECRET_KEY` exist. GitHub's runners cannot reach a Langfuse on your laptop. In that case, download the
artifact and publish it from your machine:

```bash
gh run download <run-id> -n eval-llm -D eval/reports
python -m harness publish eval/reports/<report>.json
```

## Not implemented

Proposals, in order of value:

1. **More cases (`golden-set-v2`), labeled by a human.** The most urgent gap is safe PRs: there is only one, so
   `pr_false_positive_rate` can only be 0 or 1 in each run. Then: a breaking API change, an injection or authorization
   flaw, a PR whose only problem is missing tests, and a PR that really needs a human decision.
2. **Accept more than one rule per labeled issue** (EVAL.md §3).
3. **Measure a self-hosted model.** The provider is tested against a fake HTTP server; no real one was evaluated.
4. **Scheduled runs** to detect changes in a hosted model without a code change.
5. **Production signals:** how often humans override the gate.
