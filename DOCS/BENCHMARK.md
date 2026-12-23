# Benchmark tooling

This tooling covers ROADMAP Phases 6 to 9: dataset freeze, comparison arms, held-out evaluation and the report. The rules come from [protocol.md](../experiments/protocol.md) sections 1, 5, 6, 15, 16 and 18.

**No benchmark has been run.** There is no admitted dataset, no dataset or method freeze, and no measured result. All records in the tests are synthetic and say so. A [smoke test](../experiments/smoke/README.md) ran arms C, E and F on the development repositories; it checks the runner and compares nothing.

## Workflow

```text
candidates / exclusions / repositories (JSONL)
   └─ check ─► freeze-dataset ─► dataset_freeze.json   split + hashes, written once
                    └─ freeze-method ─► method freeze   arms, rules, prompts, budgets, source hashes, written once
                              └─ run ─► runs.jsonl      one terminal record per arm x repository x replicate
                                    ├─ audit-sample ─► review_items.json (blind) + audit_sample.json (key)
                                    └─ molt.reporting ─► report.json + report.html
```

```bash
python -m molt.benchmark check DATASET
python -m molt.benchmark freeze-dataset DATASET
python -m molt.benchmark verify-dataset DATASET
python -m molt.benchmark freeze-method DATASET --config CONFIG.json --out METHOD.json --engine-commit SHA
python -m molt.benchmark run --config CONFIG.json --partition development --manifest M.json --clones CLONES --out OUT
python -m molt.benchmark run --config CONFIG.json --partition held_out --dataset DATASET --method-freeze METHOD.json --clones CLONES --out OUT
python -m molt.benchmark audit-sample OUT --inventory SITES.jsonl --out AUDIT
python -m molt.reporting OUT --out REPORT
```

`run` needs Docker. With arm A or B it also needs a signed-in Claude Code and `--confirm-usage-credits-off`; the live client applies those gates. A run is refused if one repository may need more model calls than the model configuration allows, and paused if too few are left. Exit codes: 0 done, 1 refused or invalid, 3 paused or incomplete (run the same command again to continue).

The configuration file format is documented in `src/molt/benchmark/config.py`.

## Dataset

| File | Record | Content |
| --- | --- | --- |
| `candidates.jsonl` | `molt.candidate.v1` | Every screened repository: query, date, screening order, minutes |
| `exclusions.jsonl` | `molt.exclusion.v1` | Rejected repositories, each with a reason code and detail |
| `repositories.jsonl` | `molt.admission.v1` | Admitted repositories: manifest plus evidence |
| `probes/` | files | What the manifests' probe commands use under `/probe`. Needed only if one does. |

Every candidate must be admitted or excluded before a freeze. An admitted repository needs:

- a valid manifest with a pinned commit and a licence;
- three successful verification records of the unmodified tree on the old version, each with counts of collected and passed tests;
- one target-version record that fails in the tests, collection or probe. An install failure or timeout does not count as a migration failure;
- a test or probe for every site class present, and the failure attributed to one of them;
- `requires_secrets` and `requires_services` recorded as `false`.

**Floor.** A migration needs 8 families admitted within the first 20 screened repositories and 240 minutes. If minutes are missing, the floor cannot be checked and is not met. A migration below the floor is `feasibility_only` and gets no held-out partition. With fewer than three migrations above the floor, the study is a `feasibility_pilot`.

**Families.** Repositories are linked when they share an upstream, or when at least 50% of migration-relevant files are byte-identical. The protocol does not define the denominator. The code uses the smaller file set, which links more repositories. A freeze is refused if linked repositories declare different families.

**Split.** Families are ordered by `sha256("20260924:{migration}:{family}")`. The first `min(5, max(3, ceil(0.3 N)))` go to development. A forced-development family outside that prefix is added, never swapped in, and the change is recorded. At least 5 families must remain held out.

**Probes.** Every file under `probes/` is hashed. A freeze is refused if a probe command names a file that is not there. A file added later also breaks the freeze, because it could shadow a module the probe imports.

**Verification.** `verify-dataset` checks the file hashes and the manifest's own hash, then recomputes the split from the records.

## Method freeze

The manifest records the engine commit, hashes of `src/molt` (except `reporting/`, so the renderer can be corrected), the container recipe (`containers/Dockerfile` and `run_setup.py`), rules, prompts, evidence, exemplar, patterns, expert configuration, budgets, seeds, replicate counts and a fingerprint of each arm. A file role with no files needs a written reason.

## Runner

- **Partitions.** Held-out runs take repositories only from the frozen dataset. They need both freezes, and both are re-verified before every single run. With a frozen `--dataset`, a development run accepts only that dataset's development manifests, unchanged, so an edited label cannot open the held-out partition. Without `--dataset` only the manifest's own partition label can be checked, and the run header records `dataset_freeze_sha256: null`.
- **Baselines.** Before any arm runs, the runner verifies the unmodified tree of every pending repository on the old version, with the same verifier. If one does not succeed, the command stops and nothing is spent. Later runs are compared with it, so lost or newly skipped tests are not a success. A held-out baseline must also match one of the three admission records in status, stages, versions, image and test counts. The records go to `baselines.jsonl`; their time is not charged to any arm.
- **Probe files.** The verifier's probe archive is compared with `DATASET/probes` after every held-out verification in which the probe ran. The CLI uses that directory by default. A copy is refused, because the archive hash includes timestamps.
- **Isolation.** Each run gets a fresh checkout without `.git`. An arm never sees the manifest's probe command or notes. Its test runs exclude the probe.
- **Order.** `sha256("{seed}:{run_id}")`.
- **Retries.** At most two infrastructure retries. A patch that was already produced is verified again, never generated again. An interrupted attempt counts as a retry. Tokens, cost and verifier time of failed attempts are added to the run. `runtime_s.verification` therefore covers all attempts, and is null if one was interrupted while it was being verified. The cost basis of failed attempts is kept.
- **Pauses.** A quota or permission error stops the whole run without using a retry.
- **Files.** `runs.jsonl`, `attempts.jsonl` and `baselines.jsonl` are append-only. An output directory belongs to one plan and refuses any other.

A run ends in one of the contract's terminal statuses. Three cases need a note:

| Case | Status |
| --- | --- |
| Empty patch | `abstained`. The admitted repository is known to fail unmodified. |
| Direct arm ran out of requests or tokens | The current tree is still verified. A pass is `success`, with `method_status: budget_exhausted` kept. Otherwise `budget_exhausted`. |
| Direct arm filled its context with an append-only client (Claude) | As for requests, with `context_full: true`. |
| Direct arm ran out of time | `timeout`, without verification. |

A verification record that claims success without a passing test stage, without a passing probe when one is declared, or without a comparison with the old-version baseline, is treated as an infrastructure error.

## Arms

| Arm | Module | Behaviour |
| --- | --- | --- |
| A | `baselines/direct_llm.py` | Model loop over one repository with `list_files`, `search`, `read_file`, `edit_file`, `run_tests` and `finish` |
| B | same | Same, plus one frozen exemplar after the shared evidence |
| C, D | `baselines/molt_arm.py` | Applies one frozen rule per replicate with the engine. No model client. A failed generation is `invalid_rule`. |
| E | `baselines/regex.py` | Ordered regular expressions from a JSON file, on the engine's file set |
| F | `baselines/expert.py` | A pinned tool whose reported version must match, or `not_available` with the search evidence |

Direct arms receive the evidence packet without its rule-output section. The exemplar is removed for A and moved after the evidence for B. Paths are confined to the checkout, links are not followed, and edits outside the shared write scope are refused. The default budgets are placeholders. The registered values must be chosen from development runs and frozen.

For PyJWT, the arm E patterns were written only from `experiments/pilot_evidence_packet.md`; the file lists what they do not handle. Arm F is `not_available`: [CANDIDATES.md](CANDIDATES.md) found no codemod.

## Metrics

- **Success rate.** Infrastructure errors count as non-successes. A second rate leaves them out. The Wilson 95% interval is given per replicate and only when every run belongs to a different family. Replicates are never pooled into one interval.
- **Differences.** Paired bootstrap over families, 10,000 resamples, seed 20260924. "Finding" means the 95% interval excludes zero. The arithmetic is exact, so an endpoint of zero is not a finding.
- **Stages.** Each has its own denominator. A stage that did not run is never a pass.
- **Cost per verified success.** All spend divided by successes. With no success the value is `no finite cost`. If a cost was not reported the value is `unavailable`.
- **Break-even.** `floor(R / (L - D)) + 1`, labelled `projection` beyond the observed number of repositories. If `L <= D` there is no crossover.

Rule, setup and development-verification costs come from a ledger file (`molt.cost_ledger.v1`, described in `reporting/aggregate.py`). Without it, costs for C and D are unavailable.

## Audit

The sample per migration and arm is 20 changed sites, 10 unchanged lookalikes or abstentions, and 10 successful repositories, ordered by the protocol's hash. Changed sites are the changed line blocks of each patch, so all arms are sampled the same way. Untouched required sites are counted from the inventory, not sampled. Unavailable arms contribute nothing. A run without a patch that ended in an infrastructure error or without a valid rule made no decision about any site, so it is only counted, in `runs_without_action`. Reviewers get `review_items.json`, which has no arm labels. Conflicting labels stay open until one is marked `adjudicated`.

## Report

The HTML file has no scripts or external resources and follows the system's light or dark setting. Costs are tagged measured, operator assertion, projected, synthetic or unavailable. Before writing, the command recounts the figures from the raw records and stops on any mismatch. The same inputs give identical bytes. With no records, the report says "No results".
