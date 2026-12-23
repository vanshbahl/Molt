# M5 repair sweep: run once, cap of 1 selected

**Result (2026-12-23): repair changed nothing, and the registered rule selects 1 proposal.** Both first proposals of `claude-opus-5-6` already produced the same patches as our manual rule in all four repositories: three count as successes, and `graphql-jwt` fails 9 tests that the rule language cannot fix. Asked for a repair, the model returned the same rule both times.

This does not show that repair is useless, only that this task leaves nothing to repair. It is no success rate either: the packet names the site classes that matter and was written after the failures were seen. Details and limits: [protocol §23](../protocol.md). Data: [sweep.json](../measured_runs/m5_sweep_20261223/sweep.json).

**Next:** [one more sweep](second_sweep/README.md), on Django 3.2 → 4.2, under the terms of [protocol §24](../protocol.md).

The operator approved the evidence packet before the run ([approval](sweep_approval.json)). The parts:

| Part | File | Status |
| --- | --- | --- |
| Safety fixtures | [pyjwt_safety_fixtures.json](pyjwt_safety_fixtures.json) | Frozen by [hash](pyjwt_safety_fixtures.sha256). Both manual rules pass; five unsafe rules fail (`tests/test_safety_fixtures.py`) |
| Evidence packet for the wide task | [evidence_packet_wide.md](evidence_packet_wide.md) | Registered at protocol 0.15.0 (§22) |
| Runner | [run_sweep.py](run_sweep.py) | Refuses a live run without `sweep_approval.json`, and a second one. An interrupted run goes on with `--resume` (§13). A [dry run](dry_run.json) with two hand-written rules went through the real container harness |

## Success rule: amended at protocol 0.13.0

§5 used to count a repository only if its tests passed **and the rule flagged nothing**. The best rule we know flags one `decode()` without `algorithms` in both `drf-jwt` and `social-core`, on purpose, because which algorithms to accept is a security decision. So those two could never count, and the highest known score was 1 of 4, too low to tell budgets apart.

Now a flag is excused if the site is labelled `human_decision` in [site_labels_wide.json](../../benchmarks/pyjwt-1-to-2/site_labels_wide.json), an `abstain` operation made the flag, and the rule did not also edit the site. If the rule adds or removes a line in that file, line numbers no longer match the labels and nothing in the file is excused. Protocol §5, rule 5 has the exact conditions.

| Repository | Tests with the wide manual rule | Flags, all on labelled sites | Success before | Success now |
| --- | --- | --- | --- | --- |
| `drf-jwt` | pass | 1 | no | **yes** |
| `social-core` | pass | 1 | no | **yes** |
| `pyapns2` | pass | 0 | yes | yes |
| `graphql-jwt` | 9 fail | 0 | no | no |

- **This changed after seeing data.** It was chosen because of the table above. No model had been asked for a repair or for a wide rule.
- The highest known score is now 3 of 4 per replicate, and 6 of 8 for two. The tolerance is still 1.
- The bounded rule still scores 0, because no test suite passes with it.
- A rule that never flags a labelled site is not penalised by this rule. The safety fixtures make a rule ineligible if it drops the flag on their two synthetic calls, which does not prove that it flags every labelled site.
- The labels have one reviewer, who also wrote the rule.
- `pyapns2` was picked because the manual rule was expected to work on it, so it makes the sweep easier than a random repository would.

## How the sweep was run

1. Review [evidence_packet_wide.md](evidence_packet_wide.md). It is registered in protocol §22.
2. Create `sweep_approval.json` with `approved_by`, `protocol_sha256`, `packet_sha256`, `fixtures_sha256` and `labels_sha256`.
3. Check that usage credits are off in the Claude account, then run `run_sweep.py` with `--confirm-usage-credits-off`. It makes at most 10 model calls and stops at the first plan-limit warning. After the reset, the same command with `--resume` goes on.
