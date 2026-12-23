# Rule inference and bounded repair (M3 and M5 tooling)

`src/molt/inference/` asks a model for one rule bundle and decides whether it is usable. `src/molt/repair/` runs a bounded, development-only revision loop around it and picks a repair budget by the registered rule. Neither package edits a repository or runs model output as code. No model is called when a rule is applied.

## What has and has not been exercised

| Part | Exercised with |
| --- | --- |
| Classification, rule compilation, engine application | The one **real** recorded response (`gemini-3.7-flash`, run `20260923T185440Z-b6681d`), unedited, on a copy of the synthetic fixture `tests/fixtures/pyjwt_repo`. The fixture's own tests then pass under PyJWT 2.10.1. |
| `ReplayClient` | All recorded run files, including their 503 failures |
| `GeminiClient` | **Fake transport only.** This class has never contacted the Gemini API. The recorded response came from `experiments/run_pyjwt_pilot.py`, whose request body it reproduces (tested). |
| `ClaudeCodeClient` | **Two real calls**: the measured pilot, run `20261223T095855Z-6e15f1`, both valid (protocol §12). Warnings, refusals, errors and cut-off answers use a scripted CLI. |
| `ClaudeConversationClient` | **No real model call.** Tested with a scripted CLI, and with the installed CLI against a local stand-in for the API. |
| Malformed, refused, truncated, invalid and usage-free responses | **Synthetic test recordings only.** No real response of these kinds has been observed. |
| Prompts with repair feedback | **Never sent to a model.** Every multi-proposal trajectory in the tests uses scripted responses. |
| Repair controller | Scripted responses, synthetic repositories and a fake verifier; one single-proposal trajectory replays the real response with a host verifier whose old-version baseline is scripted. One [dry run](../experiments/repair/dry_run.json) replayed two hand-written rules through the container harness. |
| Budget sweep | **One live sweep** (protocol §23): 4 calls, and a cap of 1 selected. Stops, resumes and other outcomes are tested with synthetic trajectories only. |

What this supports: Claude Opus 5.6 can write a valid bundle for the bounded PyJWT task, which migrates a synthetic fixture and changes the labelled sites in three real repositories statically. It does not support any claim about general success rates, repair benefit, or whether those repositories work afterwards. Live calls stay blocked until an operator asserts that they cost nothing (protocol §12).

## Inference

```text
evidence packet ─► prompts ─► client.generate ─► raw response saved ─► classify ─► ledger ─► Proposal
```

| Module | Responsibility |
| --- | --- |
| `evidence.py` | Versioned packets with hashes and a stable prefix; the development-only guard |
| `prompts.py` | System prompt, initial turn, repair turn, prompt hashes |
| `claude_code.py` | `ClaudeCodeClient`: the pinned model, through the Claude Code CLI and a Claude subscription |
| `client.py` | `GeminiClient` (gated, live, superseded) and `ReplayClient` (offline) |
| `usage.py` | Append-only JSONL ledger and token totals |
| `generate.py` | `propose()`: one request, retained and classified |

```python
packet = load_markdown_packet("experiments/pilot_evidence_packet.md", "experiments/rule_schema.json",
                              migration_id="pyjwt-1-to-2")
client = ReplayClient.from_measured_run("experiments/measured_runs/pyjwt_pilot_20260923T185440Z-b6681d.json",
                                        replicates=[1])
proposal = propose(client, SYSTEM_PROMPT, initial_turns(packet), purpose="replay",
                   ledger=UsageLedger("usage.jsonl"), raw_dir="responses")
```

**Evidence.** The packet body plus the rule schema is always the first user content and is byte-identical to the pilot runner's. Development examples and repair feedback come after it. Cited sources carry a content hash only when a snapshot was hashed; the PyJWT packet's sources have none.

**Held-out guard.** `require_development` refuses any record whose `partition` is not exactly `development`, including a missing label and nested records. Manifests, examples, saved packets, safety fixtures, feedback and trajectories all pass through it; examples and fixtures have no default label. It also refuses paths with a `held_out` component. It checks labels. It cannot detect held-out data that was mislabelled.

**Claude client.** `ClaudeCodeClient` starts a new `claude -p` process per call, in an empty directory, with tools, settings, MCP servers and saved sessions disabled. It passes a short list of environment variables, so an API key in the shell cannot reach the CLI, and it refuses any sign-in other than claude.ai. It also refuses an old CLI, a call without the usage-credits assertion, and any call after a plan-limit warning. An answer from another model, or from a CLI that had tools or an API key, is an error. It switches off the CLI's handling of `@file` mentions and keywords, because prompts carry third-party text, and it stops if the CLI reports that usage credits are in use.

**Claude conversations.** `ClaudeCodeClient` accepts user turns only. `ClaudeConversationClient` serves arms A and B: one process holds one conversation, each call sends only the new user turn, and a changed or shortened history is refused. All gates are checked before every message, and any error ends the conversation. Automatic summarising is off, and a summary would be an error. A late plan warning is read before the next message, also when that message starts another conversation. A refused message ends the conversation, because the CLI removes it from the history. [claude_conversation.py](../experiments/probes/claude_conversation.py) checks the installed CLI against a local stand-in for the API; run it again after a CLI update.

**Gemini gates.** `GeminiClient` rechecks these before every HTTP request, retries included: `MOLT_NO_NETWORK` unset, a well-formed key passed or present in the environment (or in an env file named explicitly), the operator's Free Tier assertion, and the configured daily ceiling. The ceiling counts only this client object's requests. If a gate closes between attempts, the retries stop and the attempts already made are returned. It retries transport errors, 429 and 5xx at most twice. Other HTTP errors are never retried, and redirects are not followed, because urllib would send the key to the new address. Requests are spaced by the configured per-minute quota.

**Key handling.** A key may contain only letters, digits, `.`, `_` and `-`; anything else is refused without showing the value. The key is removed from errors and response bodies before they are shortened or stored.

**Retention.** `propose()` refuses a live client without a writable ledger and raw-response directory, before anything is sent. Every HTTP 200 body is then retained and counted, whatever it contains. Fields of an unexpected type are ignored, a token count that is not a non-negative integer is recorded as `null`, and the raw file keeps the original. A body that is not a JSON object, or nests more than 64 levels, is a `transport_failure`, and the first 4,000 characters are kept.

**Outcomes.** Checked in this order; the first that applies wins.

| Outcome | Meaning | Uses a proposal |
| --- | --- | --- |
| `transport_failure` | No usable model output | No; the requests are still counted |
| `refused` | The provider blocked the prompt or response | Yes |
| `truncated` | The output limit was reached, even if the text happens to parse | Yes |
| `malformed_json` | Not exactly one JSON document, or empty | Yes |
| `schema_invalid` | Fails the JSON Schema; codes separate `unknown_operation` and `unsupported_schema_version` | Yes |
| `semantic_invalid` | Fails the cross-field rules | Yes |
| `valid` | Compiles to a rule bundle. It may still be a wrong rule. | Yes |

A refusal written as prose is `malformed_json`: Molt does not guess intent from wording. One Markdown fence around the whole response is removed, as in the pilot, and recorded. Parsing is otherwise stricter than the pilot's: duplicate keys, `NaN`, unpaired surrogates and nesting beyond 64 levels are rejected.

**Ledger.** One line per proposal request, including failures. Unreported token counts stay `null`. Cost is `null` unless a live call had the Free Tier assertion, and then `0.0` labelled `operator_assertion`. Replayed responses are recorded with zero requests, and `summary()` keeps them apart from live usage.

## Repair

```text
START ► PROPOSE ► VALIDATE ► APPLY_AND_VERIFY ► DECIDE ► FEEDBACK ► PROPOSE …
                                                       └► SELECT ► DONE
```

`RepairController(...).run()` returns one `molt.repair_trajectory.v1` record for one generation replicate. With `out_dir` it also writes `initial_proposal.json`, `trajectory.json` and every raw response as read-only files.

- **Verifier.** Injected as `verify(manifest, patch, environment="target")`. A record for another repository, commit, environment or patch aborts the run; `patch_sha256` must be null exactly when the patch is empty. The manifest it receives has `probe_command` and `notes` removed, as for arms A and B, so the final probe influences neither feedback nor selection.
- **Baseline.** Before the first proposal, every unmodified tree is verified once with the old dependency version, on the same verifier. If one does not succeed, the run aborts and no request is made. A target `success` whose `tests` detail does not say `baseline: compared` also aborts the run, because lost or skipped tests would go unnoticed. The records are kept in `baselines`.
- **Clean trees.** Each candidate is applied to a fresh copy of every development tree. The originals are hashed before the run and after each evaluated candidate; a change aborts the run. The caller must supply trees that match each manifest's `commit_sha`; the controller does not check this.
- **Budgets.** The cap must be 1, 2, 3 or 5. Smaller budgets are prefixes of the same trajectory, and prompts never mention the cap.
- **Stops.** The budget, or a rule hash already seen in this trajectory. The hash covers the whole bundle, so a changed `description` counts as a new rule. `stop_when_unbeatable` is an extra stop that is off by default because the protocol does not register it.
- **Infrastructure.** Verification infrastructure errors get at most two identical retries. If they persist, or the model request fails, the run stops and unfinished budgets are marked incomplete, not scored as failures.
- **Verified success.** The verification status is `success` **and** the engine abstained nowhere and left no file unanalysed that could hide a site (`blocks_pass` in its `file_issues`; a missing flag counts as true), because anything it skipped still needs a human ([ENGINE.md](ENGINE.md)). One exception: an `abstain` operation's flag on a site labelled `human_decision` is excused if the rule did not also edit the site and moved no lines in the file (exact conditions: protocol §5, rule 5). `DevelopmentRepo.human_decisions` holds those sites; the verifier never receives them, and no label or label count is written into the feedback. The model does see each repository's `verified_success`, which depends on them. The bare verification outcome is recorded next to it.
- **Safety fixtures.** A rule passes a fixture if it leaves the source alone or produces exactly the expected result (or one of `also_accepted`), and abstains on every `must_flag` line. Without the last condition, a rule could score better by hiding a site that needs a person. The PyJWT set is [frozen](../experiments/repair/pyjwt_safety_fixtures.json).
- **Rule version.** The packet's schema decides which of v2, v3 and v4 is asked for, and an answer in another version is invalid. v4 uses the v3 prompt. The v2 prompt is unchanged.
- **Selection.** Eligible candidates are valid, cause no policy violation and pass every required safety fixture. They are ranked by verified successes, then fewer unsafe fixture edits, fewer abstained sites that were not excused, and earliest proposal. With no eligible candidate the result is `failed_rule`.
- **Arm C.** The first proposal is saved exactly as received, whatever happens later.

**Feedback.** Each packet holds the previous rule or raw output, validation issues, failed stages, abstentions, changed sites, source lines near reported locations, and failed fixtures. If the latest proposal is not the best so far, it also holds the best rule and the repositories lost or gained. The default limit is 24,000 characters. Logs, sites and snippets are shortened first, and rules only if that is not enough. Everything shortened or dropped is listed in `truncations`. A location in test output that names no readable file is ignored. Probes are not run here; if a verifier reports one anyway, its output is withheld. Third-party text is carried as JSON strings and labelled untrusted, which reduces but does not eliminate prompt injection. The rule language and verification remain the actual limit on what a manipulated response can do.

**Interruptions.** `SweepJournal` keeps each reply and verification record. After a stop, the runner replays them into the same controller and asks the model only for what is missing. A changed prompt, CLI version or input file ends the attempt. Calls are counted when they are sent, over all commands of one sweep.

**Sweep.** `run_sweep(trajectories)` applies protocol §5 rule 2: the smallest `b` with `S(b) ≥ max S − max(1, ⌈0.10·N_dev_runs⌉)` at which all required safety fixtures pass. It refuses incomplete, repeated or non-comparable trajectories. Comparable means the same requested model, generation parameters, prompt text, evidence, engine version, controller configuration, verifier label, response source, safety fixtures and development set, including each manifest given to the verifier. A live trajectory that does not record its model and parameters is refused. The output names the model. If the provider reported different `modelVersion` values for the same requested model, the trajectories are still pooled and a note lists the versions.

Two consequences of the registered rule are reported in `notes`:

- With few development runs the tolerance of 1 can cover the whole gain, so a budget with zero successes can be selected.
- A replicate with no eligible rule at `b` has no fixture result, and an unrun check is never a pass, so it blocks `b`. If every budget is blocked, none is selected and the protocol requires a dated amendment.

## Not included

- Command-line entry points. Both packages are Python APIs.
- A live run: the generation replicates, the repair pilot and the cap selection (M3 aggregate rates and M5) are still open.
- Any per-repository exception, and any use of held-out data.
