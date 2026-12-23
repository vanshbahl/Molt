# Arm smoke test (M7)

**This tests the benchmark runner. It is not a benchmark result and compares nothing.** Arms C, E and F ran once through `python -m molt.benchmark run` and the real container harness on the four development repositories, on the bounded task. [results.json](results.json) holds one line per run.

- All 16 assignments ended in a defined status. No repository passes, as expected: the bounded task alone makes none of them pass (protocol §21).
- Test counts match the separate runs in [../verification/results.json](../verification/results.json): 19 of 84, 17 of 113 and 438 of 441.
- Arm C used the two unedited rules from the Claude pilot ([1](claude_rule_1.json), [2](claude_rule_2.json)). Both produced exactly the manual rule's patch in all three repositories of the bounded task.
- `pyapns2` has nothing to change in the bounded task, so the arms abstain there.

**Not run:** arms A and B, because the Claude client accepts only one kind of turn and cannot drive their tool loop yet; arm D, because no repaired rule exists. Arm F has no known tool for PyJWT and reports `not_available`.

```bash
python -m molt.benchmark run --config experiments/smoke/config.json --partition development \
  --manifest benchmarks/pyjwt-1-to-2/manifests/drf-jwt.json --clones CLONES --out OUT
```
