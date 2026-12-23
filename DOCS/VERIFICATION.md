# Molt container verification (Phase 4 tooling)

`src/molt/verification/` checks one pinned repository, optionally patched, against one pinned dependency closure and returns a `molt.verification.v1` record. Every arm uses the same callable:

```python
from pathlib import Path
from molt.verification import DockerBackend, GitSource, Verifier

verify = Verifier(DockerBackend(), GitSource(Path("CACHE"), fetch=True))
old = verify(manifest, "", "old")          # required first: the baseline for later collection checks
record = verify(manifest, patch, "target")
```

**Status (2026-12-23): works on four real repositories; M4 waits for a person.** Each one passes on old PyJWT, fails on new PyJWT and passes with a reference patch, twice, with identical outcomes ([protocol §21](../experiments/protocol.md)). The wide rule alone migrates three of them, one of which was picked because it was expected to work ([protocol §22](../experiments/protocol.md)). A person still has to confirm the [failure causes](../experiments/verification/failure_causes.md). [17 deliberate failures](../experiments/verification/drills.json) in real containers (timeout, memory limit, killed container, wrong version and others) were each classified as expected and left no container behind. Rerun them with `experiments/verification/run_drills.py`.

| Module | Responsibility |
| --- | --- |
| `manifest.py` | Strict `molt.repo_manifest.v1` validation and typed access |
| `policy.py` | Strict patch parser and edit policy |
| `environment.py` | `DockerBackend`, `FakeBackend`, limits, image cache key |
| `diagnostics.py` | Stage classification, pytest/unittest counts, baseline comparison |
| `runner.py` | Checkout, stage order, record assembly, cleanup, `reproduce` |
| `cli.py` | `python -m molt.verification` |

Container recipe and runtime policy: [containers/README.md](../containers/README.md).

## Flow

```text
manifest ─► validate            unknown keys, unpinned requirements, URL credentials: ManifestError, no record
patch    ─► policy              text rules, then rules that need the checkout, then "git apply --index";
                                the files and modes git changed must match what the policy parsed
         ─► install             cached or fresh image (network), new container (no network), sources in,
                                repository-scoped setup commands
         ─► version_check       every pin compared with installed versions; pip freeze recorded
         ─► syntax              compile every *.py with the target Python, without executing it
         ─► tests               the registered command, unchanged
         ─► probe               external probe, in a second fresh container with the same image and sources
         ─► cleanup             containers removed and removal confirmed, on every path
```

A stage that did not run is `not_run`. `not_applicable` means there was nothing to do: no patch, or no probe in the manifest. The first failing stage sets the record status. The one exception to stopping there is the probe, which still runs after a test failure because it is separate evidence. It gets its own container, with repository-scoped setup repeated, so files or processes left by the test run cannot reach it.

The checkout ignores the repository's `text`, `eol`, `ident`, `filter` and encoding attributes: worktree files are byte-identical to the committed blobs, which is also what a patch must be written against. A fresh checkout that `git status` does not report as clean (for example, file names that collide on a case-insensitive host) is an `infrastructure_error`.

## Record statuses

| Status | Meaning |
| --- | --- |
| `success` | Every applicable stage passed and container removal was confirmed |
| `policy_violation` | The patch breaks the edit policy or does not apply |
| `install_failure` | Dependencies or repository setup failed. `detail.category` is `missing_artifact` when pip finds no such release |
| `wrong_dependency_version` | An installed version differs from a pin, or the patch adds a module that shadows an installed or standard-library one |
| `syntax_error` | A file touched by the patch does not compile. Unparsable files the patch did not touch are listed but not blamed |
| `test_failure` | The suite failed, including import errors during collection. Any collection loss is also recorded |
| `collection_changed` | The suite exited 0 but reported no counts, passed no test, left collected tests without an outcome, ran too few tests, or skipped more than the baseline. An empty suite is always in this class |
| `probe_failure` | Tests passed and the external probe failed |
| `timeout` | A stage hit its limit. The container is killed and later stages are `not_run` |
| `infrastructure_error` | Docker, network, source checkout, missing test runner or probe file, wrong Python, lost container, or an otherwise successful run whose container could not be confirmed removed. Also a patched run that would pass but has no collection reference (`detail.code` of the tests stage is `baseline_missing`) |

Install failures count as infrastructure when the log shows a network or daemon error. A pip `Retrying` warning alone does not, because the retry may have worked; it counts only when the last retry was used up and pip then found no release.

## Edit policy

Built in; a manifest cannot relax these:

- Only `.py` files that match `edit_allowlist` and do not match `edit_denylist`. `*` stays within one path component; `**` crosses them.
- No test files (`test`, `tests` or `testing` directories, `test_*.py`, `*_test.py`, `test.py`, `tests.py`, `conftest.py`), test/lint/type-check configuration, dependency or build declarations, or modules or packages named `conftest`, `sitecustomize` or `usercustomize`. Unless the test command visibly runs pytest, unittest's discovery pattern `test*.py` is protected too.
- No file that a test, probe or repository-scoped setup command runs or names, as a path or as `-m package.module` (looked up at the root, in `src/` and in the command's `PYTHONPATH`). Files that such a script imports are not followed; list those in `edit_denylist`.
- No path traversal, absolute paths, `.git`, symlinks (new or already in the path), submodules, renames, copies, mode changes or binary patches. New and deleted source files are allowed when their paths are.
- No added `noqa`, `type: ignore`, pyright/mypy/pylint/nosec comments, `pragma: no cover`, ignored-warning filters, skips or xfails. A suppression already on a replaced line may stay, but widening it is rejected. The old and new side of each hunk are compared, so statements split over several lines are recognised when the hunk shows them. The check is textual: the same words inside a string are also rejected, and aliases (`import pytest as p`) are not resolved.
- Text the parser cannot account for makes the patch `malformed_patch`. So do text that has no byte encoding and overlong paths.

## Setup commands

A setup command is **repository-scoped** if an argument is `.`, starts with `.[`, or starts with `./`. It runs offline and unprivileged in the disposable container, after the patch is applied: `["pip", "install", "--no-deps", "--no-build-isolation", "-e", "."]`. Its build backend must be among the pinned requirements or already in the base image. Every other setup command is **image-scoped**: it runs as root during the image build, has network access and cannot see the repository.

## Collection checks

The harness sets `PYTEST_ADDOPTS=--junitxml=…` in the container to obtain per-test outcomes; the registered command is not edited. Counts come from the pytest or unittest summary, or from the JUnit report if there is no summary.

In every run, a suite that exits 0 must report counts, at least one passed test, and an outcome for each test in pytest's `collected N items` header. With `-q` there is no header, so an early exit is then visible only against a baseline or `min_collected`.

A successful unmodified `old` record becomes the baseline for later runs on the same `Verifier`. It can also be passed in through `baselines=` or `--baseline`. Compared with it, a passing suite is `collection_changed` if it collects fewer tests, reports fewer JUnit cases, or has newly skipped, xfailed or deselected ones. Test ids that change while the total stays the same are only listed, because parametrised ids can contain library-dependent text. Without a baseline, `detail.baseline` is `absent` and only `expected_tests.min_collected` is enforced; if the manifest does not set it either, a patched run cannot succeed (`baseline_missing`). **Run the old environment first.**

## CLI

```bash
python -m molt.verification validate MANIFEST
python -m molt.verification policy MANIFEST PATCH [--tree CHECKOUT]
python -m molt.verification doctor
python -m molt.verification verify MANIFEST --source-root DIR [--fetch] [--patch P] \
    [--environment old|target] [--baseline OLD.json] [--probe-dir DIR] [--artifact-dir DIR] [--out R.json]
python -m molt.verification reproduce MANIFEST --source-root DIR --patch P [--repeats 2] [--out R.json]
```

`DIR` holds one git repository per `repo_id`. Without `--fetch` nothing is cloned. Exit codes: 0 success, 1 not successful, 2 usage, manifest or Docker error.

`reproduce` runs the M4 sequence in fresh containers: old passes, unmodified target fails, patched target passes, with identical outcomes in each round. Timings, logs and cache state are excluded from the comparison. Its `target_failure_is_attributable` check only confirms that the failure came from the tests or the probe; a person must still confirm from the log that the migrated API caused it.

## Known limits

- Typechecks (Pyright) and build commands are not run; the v1 manifest has no field for them.
- Patched code runs in the same process as the tests, so a hostile patch could forge test output or the JUnit report. The probe is isolated from the test run, but a probe that imports the project also runs patched code in its own process.
- Resource **limits** are recorded; actual memory and CPU use is not measured.
- `git` submodules and LFS objects are not fetched, and `.git` is not copied into the container, so builds that derive a version from git history need another setup.
- The old-version baseline is run once per call. Flake detection comes from `reproduce --repeats`, not from single verifications.
- Python 3.8 or newer, `linux/arm64` and `linux/amd64`, and `slim-bookworm` images only.
