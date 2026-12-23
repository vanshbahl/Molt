# M5 repair sweep: ready, waiting for a decision

**No repair prompt has been sent to a model.** The parts below exist and are tested; the sweep itself needs a person to settle one rule first.

| Part | File | Status |
| --- | --- | --- |
| Safety fixtures | [pyjwt_safety_fixtures.json](pyjwt_safety_fixtures.json) | Frozen by [hash](pyjwt_safety_fixtures.sha256). Both manual rules pass; five unsafe rules fail (`tests/test_safety_fixtures.py`) |
| Evidence packet for the wide task | [evidence_packet_wide.md](evidence_packet_wide.md) | Draft, not registered |
| Runner | [run_sweep.py](run_sweep.py) | Refuses a live run without `sweep_approval.json`. A [dry run](dry_run.json) with two hand-written rules went through the real container harness |

## Decision needed: protocol §5, clarification 1

§5 counts a repository as a success only if its tests pass **and the rule flagged nothing**. On PyJWT that cannot work as intended:

| Repository | Tests with the wide manual rule | Sites it flags on purpose | Success under §5 |
| --- | --- | --- | --- |
| `drf-jwt` | pass | 1 (`decode` without `algorithms`) | no |
| `social-core` | pass | 1 (`decode` without `algorithms`) | no |
| `pyapns2` | pass | 0 | yes |
| `graphql-jwt` | 9 fail | 0 | no |

- The best rule we know scores 1 of 4. On the bounded task it scores 0, because that rule makes no test suite pass.
- A rule that drops the flag scores 3 of 4, so the score rewards hiding the open security decision. The safety fixtures now make such a rule ineligible. That removes the reward, but the ceiling stays at 1 of 4.
- With two replicates the best total is 2 and the tolerance is 1, so a budget with one success would be selected. The sweep would say almost nothing.

Options:

1. **Amend §5 (recommended).** A flag does not count against a repository if the site is labelled `human_decision` in [site_labels_wide.json](../../benchmarks/pyjwt-1-to-2/site_labels_wide.json). Any other flag still does. The ceiling becomes 3 of 4. This is a change after seeing data and must be recorded as one, although no model output has been seen.
2. **Keep §5.** Run the sweep and report that it could not separate the budgets.

`pyapns2` was picked because the manual rule was expected to work on it, so it also makes the sweep easier than a random repository would.

## To run the sweep after the decision

1. Record the decision and the evidence packet in `experiments/protocol.md` as a dated amendment. If option 1 is chosen, the controller needs the matching change.
2. Create `sweep_approval.json` with `approved_by`, `protocol_sha256`, `packet_sha256` and `fixtures_sha256`.
3. Check that usage credits are off in the Claude account, then run `run_sweep.py` with `--confirm-usage-credits-off`. It makes at most 10 model calls and stops at the first plan-limit warning.
