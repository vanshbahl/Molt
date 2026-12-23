# Molt engine 0.2

A deterministic, LibCST-based engine that applies one validated `molt.rule.v2`, `v3` or `v4` bundle to one Python repository and verifies the result. No model calls, no fuzzy matching. Rule language: [RULE_SPEC.md](RULE_SPEC.md).

## Flow

```text
rule.json ──► schema.py      JSON Schema + semantic validation ─► typed RuleBundle (or FAIL/rule_invalid)
repo/     ──► parser.py      discover *.py (sorted; skip tests, environments, caches, symlinks) ─► LibCST parse
                             pre-filter: only files importing the rule's module
                             cross-file scan: which files may take a name the rule renames from which module
          ──► matcher.py     per operation, in order, fresh metadata:
                             LibCST scopes + CPython scoping rules ─► apply | abstain(reason) per site
          ──► transformer.py rewrite approved nodes only (formatting-preserving); every output must parse and compile
          ──► engine.py      unified diff; copy repo to a temp dir; write outputs there
          ──► verifier.py    run the verification command in the copy (no shell, timeout, credentials stripped,
                             Python search paths redirected from the original tree to the copy)
          ──► EngineResult   PASS / FAIL / ABSTAIN / UNVERIFIED + evidence
                             (only with --write and PASS: publish files to the repo, all or none)
```

| Module | Responsibility |
| --- | --- |
| `models.py` | Frozen rule dataclasses and the result model |
| `schema.py` | Validation, canonical hash, typed loading |
| `parser.py` | File discovery, decoding and parsing, import facts, re-export scan |
| `matcher.py` | Binding-aware candidate detection and abstention |
| `transformer.py` | Atomic argument edits, import splitting, node rewriting |
| `verifier.py` | Sandboxed-ish local command execution (not the Phase 4 container harness) |
| `engine.py` | Orchestration and classification |
| `cli.py` | `molt validate`, `molt apply` |

## Result statuses

| Status | When |
| --- | --- |
| `PASS` | ≥1 site changed, **no** site abstained, **no** unanalysable file may hide a site, and the verification command exited 0 on the transformed copy. |
| `FAIL` | Rule invalid or unreadable (`rule_invalid`), the repository path is not a directory (`repo_invalid`), verification failed, timed out or could not start (`verification_fail`, `verification_timeout`, `verification_error`), or `--write` was refused (`write_refused`). |
| `ABSTAIN` | Nothing was safely changed (`no_safe_transformation`: every candidate abstained, or none was found but some file could not be analysed; `no_applicable_sites`: nothing matched, e.g. already migrated), **or** verification passed but some sites abstained or some file could not be analysed (`partial`: required sites still need a human). |
| `UNVERIFIED` | Sites changed but no verification command was given. An unrun check is never a pass. |

The repository is never modified unless `--write` is given **and** the status is `PASS`.

### Which tree the verification command tested

The command runs in a copy, but an editable install or `PYTHONPATH` can make Python import the original, untransformed tree. A pass would then say nothing about the change. The verifier therefore loads a small `sitecustomize` module into every Python process of the command (through `PYTHONPATH`; an existing `sitecustomize` still runs). It does two things:

- **Redirect.** Entries of `sys.path` that lead into the original repository, whether from `PYTHONPATH` or a `.pth` file, are replaced by their counterparts in the copy.
- **Detect.** If a Python file or extension module of the original is executed anyway (an import hook such as setuptools' editable finder, a path set at run time, a script given by absolute path), the verification status is `error` and the result `FAIL` / `verification_error`, whatever the exit code. `stderr_tail` names the files. Files that the copy leaves out, such as an environment inside the repository, do not count.

It cannot detect that the original, or no repository code at all, was tested when:

- the guard is not loaded: `python -I`, `-E` or `-S`, or a runner that clears `PYTHONPATH` (tox does by default);
- the project is installed as an ordinary, non-editable package and the tests import that;
- the command uses the original only as data (opened files), through a non-Python program, or never exercises the changed code.

So `PASS` means that the command exited 0 in the copy and was not seen to run the original's code. It does not mean that the changed lines were executed.

### Files the engine cannot analyse

These become `file_issues`, never crashes. `blocks_pass` is true if the file could hide a site; such an issue rules out `PASS`. For a file that does not parse, that is the case when its raw bytes mention one of the rule's modules as a word, or when it could not be read at all. Otherwise the issue is only reported.

| `kind` | Cause |
| --- | --- |
| `parse_error` | Syntax error, undecodable bytes, unknown or contradictory coding cookie, NUL bytes, brackets nested beyond CPython's limit of 200 (LibCST's native parser would crash the process), unreadable file or directory. |
| `analysis_error` | The file parsed but could not be analysed, typically because an expression chain exceeds the interpreter's recursion limit (roughly 200 chained calls). |
| `invalid_output` | The rewritten file does not parse, or no longer compiles although the input did. The file is left alone and its sites abstain; those abstentions rule out `PASS`, so `blocks_pass` is false. The check uses the interpreter Molt runs on, not the target's: it cannot see syntax that only older versions reject. |
| `skipped_directory` | A directory skipped because of its name (next section) holds Python files that mention the rule's module. Always `blocks_pass`. |

### Directories that are not scanned

- **Anywhere, silently:** version control, caches, `node_modules`, `site-packages`, `.eggs`, `*.egg-info`, `.venv`, `.env`, `.tox`, `.nox`, and every directory that is an environment (it contains `pyvenv.cfg` or `conda-meta/`).
- **`build`, `dist`, `env` and `venv` at a project root** (the repository root, or a directory with `pyproject.toml`, `setup.py` or `setup.cfg`): skipped, because generated files must not be edited. If one holds non-test Python files that mention the rule's module, it is reported as `skipped_directory`. A stale `build/lib/` does this; delete it.
- **The same names elsewhere**, such as `app/build/`, are ordinary packages and are scanned.

The verification copy leaves out only the first group, and even keeps `*.egg-info`.

A file that LibCST does not reproduce byte for byte (a form feed directly before a statement, for example) is never edited: its sites abstain.

### Writing

All targets are checked before anything is written: each must be a regular file inside the repository, reached without symlinks, whose bytes are still those that were analysed. New contents go to temporary files beside the targets with the same permission bits, then replace them one by one. If a replacement fails, earlier ones are undone and the result is `write_refused`. Ownership, ACLs and extended attributes are not preserved, and there is no protection against a process racing the final check.

## CLI

```bash
molt validate migrations/pyjwt-1-to-2/rule.json
molt apply migrations/pyjwt-1-to-2/rule.json tests/fixtures/pyjwt_repo \
    --verify ".venv/bin/python -m pytest -q -p no:cacheprovider tests" --diff --json result.json
```

Output (actual run on 2026-09-24):

```text
Matched: 5
Changed: 5
Abstained: 0
Verification:
  <repo>/.venv/bin/python -m pytest -q -p no:cacheprovider tests: PASS
Result: PASS (all candidate sites changed and verification passed)
Written to repository: no (dry run)
```

Exit codes are 0 for PASS, 1 for FAIL, 3 for ABSTAIN and 4 for UNVERIFIED (2 is argparse usage errors).

## Result format — `molt.engine_result.v1` (console integration boundary)

`EngineResult.to_dict()` / `molt apply --json` emit this shape. The key order is stable. `tests/test_engine.py::test_result_dict_matches_documented_format` pins it.

| Field | Type | Meaning |
| --- | --- | --- |
| `schema` | `"molt.engine_result.v1"` | Format version |
| `engine_version` | str | `molt.__version__` |
| `status`, `reason` | str | See statuses; `reason` starts with a machine-readable code (`partial:`, `no_applicable_sites:`, …) |
| `rule` | `{path, bundle_id, bundle_version, sha256}` | `sha256` is the canonical rule hash |
| `repo` | `{path, files_scanned, files_with_candidates, files_changed}` | |
| `summary` | `{matched, changed, abstained}` | `matched = changed + abstained`. A `change_import` site is one imported name; its `before`/`after` show the statement(s). |
| `verification` | `{command, status, exit_code, duration_s, stdout_tail, stderr_tail}` | `status` ∈ pass/fail/timeout/error/not_run; tails ≤ 4000 chars |
| `sites[]` | `{op_id, op, file, line, column, decision, reason, before, after}` | `decision` ∈ changed/abstained; line/column are in the source as it stood when that operation ran |
| `file_issues[]` | `{file, kind, detail, blocks_pass}` | `kind` ∈ `parse_error`, `analysis_error`, `invalid_output`, `skipped_directory` (see above). `blocks_pass` (bool, since 0.2): the file could hide a site, so the result is not `PASS`. |
| `rule_errors[]` | str | Validation issues when `rule_invalid` |
| `diff` | str | Unified diff, `a/`/`b/` prefixes, applies with `git apply` (tested, including CRLF, missing final newlines and unusual file names). For sources that are not UTF-8 it contains lone surrogates: turn it into a patch file with `molt.engine.diff_bytes(diff)`, not `diff.encode()`. |
| `dry_run`, `written` | bool | |

The dev console's **Transform Diff** panel reads a committed sample of this format: `experiments/engine_runs/pyjwt_fixture_result.json`, served as `/data/engine_result.json`. Regenerate it with `.venv/bin/python experiments/engine_runs/generate.py`. A test fails if the sample drifts from current engine output.

## Guarantees tested

- Only binding-resolved sites change. Lookalikes, shadowed names and already-migrated code produce no edit. Shadowing follows CPython's rules, including names bound later in a function, `match` captures and `:=` in comprehensions.
- Literals written inside an f-string avoid its quotes and backslashes, so the output stays valid before Python 3.12.
- Ambiguity, `*args`/`**kwargs`, non-literal dicts, key conflicts, order-changing moves, name collisions, re-exports, star imports, conditional imports and store contexts all abstain with reasons.
- `tests/test_fixture_matrix.py` holds the roadmap's Phase 2 matrix: every row has an exact expected patch or a documented abstention, and the whole matrix is re-run for idempotence, determinism and `git apply`.
- The frozen PyJWT exemplar is reproduced byte-for-byte. Comments and layout survive multi-line merges.
- Output is idempotent (second run: zero sites) and deterministic (repeated runs give identical results). Every output file is re-parsed before anything is written. Test files are not transformed by default.
- An editable install or `PYTHONPATH` that leads to the original tree does not produce a pass.
- The verification subprocess receives no `*KEY*`/`*TOKEN*`/`*SECRET*`/`*PASSW*`/`*CREDENTIAL*` variables. On timeout its whole process group is killed.

## Not in 0.2 (deferred)

- Rewriting attribute uses (`pydantic.BaseSettings`) for `change_import`; they are recorded as abstentions.
- Positional/list argument edits (the SQLAlchemy pilot).
- Following names through re-exporting modules of the repository. Such modules block a rename; they are not rewritten together with their users.
- Notebooks, `.pyi` and `.pyw` files, and Python files reached only through symlinks. They are skipped without a report.
- Container isolation (Phase 4); the verifier runs commands on the host.
