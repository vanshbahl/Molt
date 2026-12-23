# Molt experiment protocol

**Version 0.18.0 — dated 2026-12-23.** 0.18.0 registers rule schema `molt.rule.v4` and freezes the safety fixtures for the Django sweep (§24); the evidence packet is still a draft that the operator has not approved. 0.17.0 registers one more repair sweep, on Django 3.2 → 4.2, and when to stop (§24). 0.16.0 records the live M5 repair sweep and the cap that §5 selects from it, 1 proposal (§23); it changes no rule or threshold. 0.15.0 registers the evidence packet for the wide task and the M5 repair sweep (§22), approved by the operator before any model saw it; it changes no rule, threshold, model or budget. It also lets an interrupted sweep go on without repeating a call (§13) and shortens logs before rules in repair feedback. 0.14.0 records that the Claude client can now hold the conversation arms A and B need, and one more isolation setting (§§9–10); it changes no rule, threshold, prompt, model or budget. 0.13.0 changes what counts as a success in the M5 repair sweep (§5, rule 5), after seeing which sites the manual rule flags but before any repair prompt was sent. 0.12.0 adds a fourth development repository to the wide task (§22); it changes no rule or threshold. 0.11.0 adds a second, wider PyJWT task and rule schema v3 (§22), chosen after seeing test results; the bounded task, its schema and its results are unchanged. 0.10.0 records the first container runs (§21); it changes no rule or threshold. 0.9.0 records the measured Claude pilot (§12) and closes M0 (§19); it changes no rule. 0.8.0 changes the pinned model and provider to Claude Opus 5.6 (§10) before any of its output was observed. 0.7.0 records evidence and settles ambiguities in registered rules before any repair sweep, dataset freeze or held-out run (amendment log). 0.6.0 changed only the pinned model (§10). The 0.5.0 summary follows. 0.5.0 was a pre-observation amendment: no model had been called under any protocol version. It did five things:

- replaces the non-executable v1 rule schema with `molt.rule.v2`;
- relabels the V1 repair cap as a **provisional policy default**, not an empirically selected value;
- registers the numeric expansion, split, audit, stop and direct-exemplar policies;
- adds a free-tier execution gate to the pilot runner;
- records that M0 remains **open** on one external item: the measured pilot run (§12).

Amendment rule for this file: any change updates the version and date above, appends an entry to the [Amendment log](#amendment-log), and recomputes the SHA-256 digest recorded in [protocol.hash](protocol.hash). No silent edits to a registered decision.

**Value labels used below:**

- **EMPIRICAL**: derived from recorded measurements.
- **POLICY**: a registered decision rule, or a value chosen without data.
- **PROVISIONAL**: a policy value that a named later measurement will revise.

---

## 1. Research questions, hypotheses and practical thresholds — **RESOLVED**

RQ1–RQ4 and their falsifiable hypotheses are adopted verbatim from [ROADMAP.md](../DOCS/ROADMAP.md#research-questions-and-falsifiable-hypotheses).

**Practical thresholds (POLICY, new in 0.5.0):**

- No noninferiority or equivalence margin is registered.
- Results are reported as descriptive frontiers with per-migration counts, family-level intervals and paired-bootstrap differences (ROADMAP metrics section).
- No arm is described as "equivalent", "noninferior" or "better at equal correctness" on the basis of overlapping intervals.
- A difference is called a *finding* only when its family-level paired-bootstrap 95% interval excludes zero. All other differences are reported as observed values without that label.

---

## 2. Candidate investigation — **RESOLVED**

Eight candidates were investigated against primary sources (fetched 2026-09-05). Three of them also got real isolated-venv old-pass/new-fail reproductions. Full scorecards: [DOCS/CANDIDATES.md](../DOCS/CANDIDATES.md). Structured probe records: [feasibility_probes.json](feasibility_probes.json).

**Reproducibility (new in 0.5.0).** The probes are now reusable scripts in [probes/](probes/), driven by [probes/run_probes.py](probes/run_probes.py): a fresh venv per pinned version, PyPI only, zero cost. The 2026-09-23 re-run ([probes/results/probe_run_20260923.json](probes/results/probe_run_20260923.json), raw output in `.txt`) reproduced old-pass → new-fail for all four script probes. That covers PyJWT `algorithms=`, the PyJWT bounded-task sites, SQLAlchemy `select([...])` and the Pydantic `BaseSettings` import.

It also corrected one detail. PyJWT 2.10.1 emits a generic "unsupported kwargs" DeprecationWarning for the flat `verify_expiration=` kwarg; the kwarg is not silently ignored. The behaviour is unchanged: no error and no effect.

Discovery queries and search date (2026-09-05), the population boundary, and the attrs → urllib3 replacement are unchanged from 0.1.0. **No repository-level discovery has run yet** (Phase 6).

---

## 3. Pilot migration selection — **RESOLVED (candidates and bounded scope only)**

| Role | Migration | Bounded task |
| --- | --- | --- |
| Tier 1 anchor | PyJWT 1.7.1 → 2.x | Exception-alias renames (`ExpiredSignature`→`ExpiredSignatureError`, `InvalidAudience`, `InvalidIssuer`) + `verify_expiration=`→`options={"verify_exp": …}`. **Excludes** `algorithms=` value selection (declared abstention). A separate wide task is registered in §22. |
| Meaningful Tier 2 | SQLAlchemy 1.3/1.4 → 2.0 | `select([a, b])` → `select(a, b)` only. **Not expressible in `molt.rule.v2`** ([RULE_SPEC §6](../DOCS/RULE_SPEC.md)): this is a registered DSL-ceiling data point. It is not grounds to widen the grammar before evidence. |
| Ambiguity / DSL-ceiling | Pydantic 1.10 → 2.x | Genuinely removed imports only (probed: `from pydantic import BaseSettings`). Deprecation-only surface excluded from admission. |

**Django 3.2 → 4.2** was added at 0.17.0, outside this order, to test repair (§24).

The expansion order is NumPy → pandas 1→2 → urllib3 → HTTPX → pandas 3.0 ([CANDIDATES.md](../DOCS/CANDIDATES.md#comparative-ranking)). Selection used development-facing evidence only.

**Unresolved:**

- Development repository identities and SHAs (Phase 6).
- Whether SQLAlchemy/Pydantic supply meets admission at volume.

---

## 4. Development repository counts — **RESOLVED (planning range)**

3–5 development repositories per pilot migration (POLICY, adopted from the roadmap). The exact count follows §16's split rule once supply is known.

---

## 5. Repair budget sweep and V1 cap — **POLICY RESOLVED; NUMERIC CAP PROVISIONAL**

1. **Sweep (POLICY).** Development pilots evaluate **1, 2, 3 and 5** total proposals, counting the initial one. Budgets are read off paired prefixes of one trajectory per generation replicate. Every malformed, invalid, truncated or refused output consumes a proposal.
2. **Selection rule (POLICY, registered now, applied at M5).** Let `S(b)` be the development verified-success count, summed over development repositories × generation replicates, at budget `b`. Choose the **smallest** `b ∈ {1,2,3,5}` such that `S(b) ≥ max_b' S(b') − max(1, ⌈0.10 × N_dev_runs⌉)`, where all required safety fixtures also pass at `b`. Ties go to the smaller `b`. The request count per success is reported alongside. Under the $0 regime, requests are the cost proxy.
3. **V1 cap = 3 is a PROVISIONAL default, not an empirically selected value.** It exists only so downstream configuration has a placeholder. The M5 sweep selects the real cap by rule 2. The cap is frozen at M7/M8, before any held-out evaluation, and never chosen from held-out outcomes. If the sweep proves infeasible, a dated amendment records that before freeze, and the cap stays 3 with that weaker justification disclosed.
4. **Clarifications (0.7.0, POLICY, registered before any sweep).**
   - *Verified success* for `S(b)` needs a successful verification record **and** zero abstained sites and zero unanalysed files that could hide a site (`blocks_pass` in the engine result). An abstained required site is a non-success (ROADMAP). *Amended at 0.13.0: rule 5 excuses one kind of abstention.* The verification-only count is recorded beside it.
   - A replicate with no eligible rule at budget `b` contributes 0 to `S(b)`, and its safety fixtures count as *not run*, so `b` is not selectable.
   - If no budget is selectable, no cap is selected; a dated amendment must say what happens next.
   - A budget with `S(b) = 0` can satisfy the tolerance when `N_dev_runs` is small. The rule is applied as registered and the report must say that this happened.
   - Transport failures consume no proposal, because no output exists. Budgets the trajectory did not reach are incomplete and are not scored.
5. **Flags on a person's decision (0.13.0, POLICY, post-observation).** An abstention does not void a verified success if all of these hold:
   - the site is labelled `human_decision` in the task's label file ([wide task](../benchmarks/pyjwt-1-to-2/site_labels_wide.json));
   - an `abstain` operation of the rule flagged it, not an edit operation that gave up;
   - no operation of the rule edited or tried to edit anything on its line;
   - its line has no more flagged calls than labels;
   - the rule added or removed no line in that file. The engine records line numbers as they were when an operation ran, so after such an edit a flag cannot be matched to its label with certainty, and it counts against the repository.

   Every other abstention still voids the success, and so do failing tests and files that could hide a site. Excused flags are counted and reported beside `S(b)`. For the same reason they do not count in the "fewer abstentions" tie-break between candidates. Labels are used for scoring only: no label or label count is given to the model. The model does see each repository's `verified_success` beside its number of abstentions, so it can infer that a flag was excused. The rule applies to development scoring for the sweep; it does not change the held-out outcome.
   - *Why.* Before this change the best known rule could score only 1 of 4 repositories, too few to separate budgets. A rule that silently dropped the flag would have passed the tests of 3, although the safety fixtures, frozen before this change, make it ineligible. The operator chose the change on 2026-12-23, after the §22 results and a [dry run](repair/README.md) with hand-written rules. No model had been asked for a repair or for a wide rule.
   - *What it does not do.* A rule that never flags a labelled site is not penalised here. The frozen safety fixtures make a rule ineligible if it drops the flag on the fixtures. The labels have one reviewer, the author of the rule.
6. **Withdrawn rationale.** v0.3.0/v0.4.0 justified the cap with ">80% of fixable errors resolve within two feedback rounds (BigBag, SPELL)". That figure was not verified against a specific reported result in those papers. It is withdrawn and is not used.

---

## 6. Direct/exemplar, caching and information boundary — **RESOLVED**

- Arms A–F and their information boundaries are as specified in [README.md](../README.md#planned-comparison-and-information-boundary) and [ROADMAP.md](../DOCS/ROADMAP.md#experimental-arms-information-and-budgets).
- **Direct-arm exemplar (Arm B):** see §18.
- **Caching (POLICY):**
  - Molt creates no explicit context cache.
  - The shared evidence packet is always the first user content: a stable prefix. B's exemplar comes next in its stable prefix, before any repository-specific context.
  - Any implicit provider caching is recorded from `usageMetadata.cachedContentTokenCount` when reported. It is not controlled and not assumed.
  - Timestamps and run order are recorded per request.
  - Caching is never disabled or busted to favour an arm.

---

## 7. Expansion rule — **RESOLVED (§15)**

The tie-breaking and ordering policy of 0.1.0 is unchanged. Numeric screening, admission, expansion and stop rules are now in §15. Their provisional numbers are labelled.

---

## 8. Pilot cost projection — **RESOLVED as a labelled projection**

[pilot_estimate.json](pilot_estimate.json) records exact counts of the real request content (packet v0.2.0 + schema) and heuristic token ranges. It contains **no** observed tokens, latency or cost.

That projection was computed for the Gemini request. The Claude request has the same system prompt and user content, plus whatever the CLI adds (§10). Neither provider reports the actual charge: it is expected to be $0.00 only under the operator assertion in §12. Measured values exist only in `measured_runs/` after §12 runs.

| Component | Status |
| --- | --- |
| Arm C initial proposals (PyJWT, 2 replicates) | **Measured** (§12): 6,839–6,841 input and 841–884 output tokens per proposal, about 7 s each. The projection was 2,144–3,924 input tokens, so it was too low by a factor of about 2 |
| Repair sweep (M5) | **Measured** (§23): 4 calls, 44,748 input, 6,016 output and 2,088 thinking tokens |
| Direct arms A/B | Not estimated (needs admitted repositories). The pilot does not measure them |
| Verification compute | Local; measured per engine run (`verification.duration_s`) |
| Curation / audit person-hours | Ceilings in §15/§16 (PROVISIONAL); not yet measured |

---

## 9. Explicitly unresolved (carried forward)

- Model/provider for Arms A/B and for the SQLAlchemy/Pydantic pilots (same $0 constraint applies). Since 0.14.0 the Claude client can hold the A/B conversation ([how, and an offline usage estimate](direct/README.md)), but no model has been called for A or B. Registering the model, the budgets and a call ceiling above 10 (§13) each needs an amendment. Whether the loop fits a Claude Pro plan is still open: the pilot was too small to show it.
- Replicate counts beyond the PyJWT pilot's 2.
- Whether RQ3 and arm D stay in the study. The Django sweep decides, by the terms of §24.
- DSL capability questions from 0.1.0:
  - (a) list-to-positional unwrap: **answered for v2: not expressible** (RULE_SPEC §6); any extension needs a schema version bump;
  - (b) string-literal targeting: **not expressible in v2**.
- Whether the optional RQ4 metadata ablation and the external-language ablation (c) are feasible: decided before M8.
- Final migration/repository counts (Phase 6 supply).

---

## 10. Model/provider for the PyJWT pilot — **RESOLVED**

**Claude Opus 5.6, `claude-opus-5-6`, at `low` effort, through the Claude Code CLI** signed in with the operator's claude.ai Pro subscription (amended in 0.8.0). The configuration is [claude_config.json](claude_config.json).

- **Reason for the change.** The operator chose to stop using Gemini, whose pinned model had produced no output (§12), and has no API credits. Low effort is the operator's choice, to keep usage inside the plan. No Opus 5.6 output for this task had been observed when this was registered.
- **Isolation.** Each call is a new process in an empty directory, with no tools, settings, project files, MCP servers or saved session. The prompt is the same system prompt and user content as before.
- **Third-party text (0.14.0).** The CLI can load a file that a prompt mentions as `@file`, and can add an instruction when it sees certain keywords. Both are now switched off, because repair feedback and arms A and B carry repository text. The [CLI probe](probes/claude_conversation.py) checks this. The pilot packet contains no such text, and its request is the same with and without the setting.
- **Conversations (0.14.0).** For arms A and B, one process holds one conversation and ends with it. Automatic summarising is off. Everything else is as above.
- **Unusable answers (0.14.0).** The CLI reports a refusal, or a reply that stays too long, as an error. Molt had read these as transport failures, which use up no proposal. They now use one up, as §5 already required. An empty answer does too. This was fixed before any repair prompt was sent.
- **Calls and requests (0.14.0).** Limits count calls to the CLI. The CLI may send several API requests within one call (retries, continuations, one repeat). Their number and tokens are recorded.
- **Fixed settings.** `maxOutputTokens` 8192 and at most 2 transport retries inside the CLI. The CLI version is recorded, and trajectories with different versions are not pooled.

Limits of this choice, to be stated with any result:

- The CLI has no temperature or seed setting. Replicates therefore show real sampling variation, not near-deterministic repeats.
- The CLI may add its own context to a request. Its text is not visible to Molt; only the token counts show it.
- There is no JSON response mode. A reply that is not one JSON document is a used, malformed proposal.
- The model may already know the PyJWT 1 to 2 migration from training. This was equally possible for Gemini.
- Claude, used as a coding assistant, also wrote much of Molt's tooling. The fresh calls cannot see that work, but the model under test and the tool that scores it are not independent.

**Superseded (kept for the historical runs).** Google Gemini Developer API, `gemini-3.5-flash` (amended in 0.6.0 from `gemini-3.7-flash`), called via `generateContent` with `x-goog-api-key` from `GEMINI_API_KEY`. The official pricing page lists the model with a Free Tier (checked 2026-09-24).

- A key inherits its project's billing status, which the API does not expose ([billing docs](https://ai.google.dev/gemini-api/docs/billing)). Hence the operator gate in §12.
- Free Tier inputs and outputs may be used by Google to improve products. That is acceptable only because every input is public open-source material.
- Request parameters are in [pilot_config.json](pilot_config.json):
  - `temperature 0`;
  - `thinkingConfig.thinkingLevel = low`;
  - `maxOutputTokens 8192`, because Gemini 3.x thinking tokens count toward the cap and the earlier 1024 risked truncated output;
  - JSON response mode.

---

## 11. PyJWT pilot development exemplar — **RESOLVED**

The before/after pair in [pilot_evidence_packet.md](pilot_evidence_packet.md) v0.2.0 is grounded in the bounded-task probe. The Molt engine reproduces it byte-for-byte from the manual reference rule (`tests/test_matcher_transformer.py::test_engine_reproduces_frozen_development_exemplar_exactly`).

Packet v0.2.0 changed only the output-format section (targeting `molt.rule.v2`) and corrected the "silently ignored" wording (§2).

---

## 12. Pilot execution status — **DONE (2026-12-23)**

**Result.** Run [20261223T095855Z-6e15f1](measured_runs/pyjwt_claude_pilot_20261223T095855Z-6e15f1.json), Claude Code 2.1.357, was the first and only run with the pinned model. Both registered replicates completed without a retry.

| | Replicate 1 | Replicate 2 |
| --- | --- | --- |
| Outcome | valid | valid |
| Input tokens (of which cached) | 6,841 (0) | 6,839 (6,427) |
| Output / thinking tokens | 884 / 0 | 841 / 0 |
| Latency | 7.1 s | 6.8 s |
| CLI list-price equivalent (not a charge) | $0.072 | $0.021 |
| Same operations as the manual rule | yes | yes |
| Fixture repository's own tests | pass | pass |
| Labelled required sites changed, 3 real repositories (static) | 7 / 7 | 7 / 7 |

The last three rows come from [check_pilot_rules.py](reuse/check_pilot_rules.py) ([output](reuse/pilot_check_20261223T095855Z-6e15f1.json)), which applies each rule unedited.

What this does not show:

- Two replicates of one easy, bounded task are not a success rate. The evidence packet names the old and new symbols and includes a worked before/after example of the only structural edit.
- The real repositories' test suites were not run, so §20's limits apply here too.
- The displayed plan usage is rounded to whole percent and the weekly figure did not move (22% before and after). The pilot therefore bounds the cost of a few proposals. It cannot be used to project arms A/B.
- The CLI loaded six built-in plugins, listed in the raw response. It reported no tools, skills or MCP servers.

**Pilot gates (0.8.0).** [run_claude_pilot.py](run_claude_pilot.py) sends the two registered replicates only when **all** of these hold:

- `MOLT_NO_NETWORK` is unset;
- Claude Code is 2.1.354 or later and signed in with a claude.ai subscription; API keys are never passed to it;
- `--confirm-usage-credits-off` is given: past the plan limit, usage credits cost money, and Molt cannot see whether they are on;
- no earlier call in the run reported that a plan limit is near or reached.

```bash
.venv/bin/python experiments/run_claude_pilot.py --confirm-usage-credits-off
```

It writes one read-only summary, the raw responses and a usage ledger to `measured_runs/`. Cost is recorded as `0.0` labelled `operator_assertion`. The CLI's list-price equivalent is kept in the raw response and is not a charge.

**Gemini history (superseded).**

Runs under `gemini-3.7-flash` (0.5.0): `20260923T185135Z-a258e9` and `20260923T191821Z-27f88d` got HTTP 503 on all requests. `20260923T185440Z-b6681d` produced 1 schema- and semantically-valid replicate (4,712 input / 525 output tokens, 10.3 s; applied unedited to the fixture repo it gave PASS; it omitted the optional `algorithms` abstention). The other replicate in that run failed with 503s. That replicate is retained as `gemini-3.7-flash` evidence. It is not pooled with replicates from the amended model.

The first `gemini-3.5-flash` run, `20260923T192223Z-24aaf7`, also got HTTP 503 on all 6 requests. **No output from `gemini-3.5-flash` was ever observed.** On 2026-12-23 the operator could not confirm that the key's project is still on the Free Tier, so no further request was made (§13).

Original 0.5.0 gate description, for the Gemini runner only:

[run_pyjwt_pilot.py](run_pyjwt_pilot.py) contacts the API only when **all** of these hold:

- no `--dry-run`;
- `GEMINI_API_KEY` is present, from the environment or an explicit `--env-file`; `.env` is never read implicitly;
- `--confirm-free-tier` is given;
- `MOLT_NO_NETWORK` is unset.

The runner then:

- validates each response with `jsonschema` against [rule_schema.json](rule_schema.json), plus Molt's semantic rules;
- never retries permanent 4xx errors;
- records `finishReason` / `MAX_TOKENS` truncation, the full usage metadata (missing fields stay `null`), latency, attempts and prompt hashes;
- writes **one new read-only file per run** to `measured_runs/`.

Cost is recorded as `null` (unknown) unless Free Tier was asserted. With the assertion it is recorded as `0.0` labelled `operator_assertion`.

From this repository, a key's billing status cannot be established. The Gemini pilot was therefore not completed. Its command was:

```bash
.venv/bin/python experiments/run_pyjwt_pilot.py --env-file .env --confirm-free-tier
```

It is no longer part of the plan.

---

## 13. Numeric screening/attempt/retry/spend ceilings — **RESOLVED (labelled)**

Full values are in [ceilings.json](ceilings.json).

| Ceiling | Value | Label |
| --- | --- | --- |
| All model usage, entire project | **$0.00** | POLICY (hard constraint) |
| PyJWT pilot generation replicates | 2 | POLICY |
| Repair sweep | 1, 2, 3, 5 | POLICY |
| V1 repair cap | 1 (was 3, provisional) | Selected at M5 by the §5 rule (§23); frozen at M7/M8 |
| Transport retries | 2 (429/5xx/transport only); 60 s timeout for Gemini | POLICY |
| Claude calls per run | 10 (the pilot uses 2), 300 s timeout. The Django repair sweep: 25 (§24) | POLICY |
| Claude plan usage | stop at the first limit warning; resume after the reset; never buy usage | POLICY |
| Interrupted repair sweep (0.15.0) | goes on from its kept replies; see below | POLICY |
| Gemini Free Tier rate figures (superseded) | 15 RPM / 1500 RPD | PROVISIONAL (unverified) |
| Screening per migration | 20 repositories / 4 person-hours | PROVISIONAL |
| Screening total | 60 person-hours | PROVISIONAL |

**Interrupted sweeps (0.15.0, registered before the first live call).** The live M5 sweep starts once. A plan warning, a failed request, a harness failure or an operator interrupt stops it, and `--resume` goes on with the same trajectory:

- Every answered call is kept and reused, never asked again. A failed or interrupted request produced no output, so it uses up no proposal (§5), but it counts toward the 10 calls. If the ceiling then prevents completion, the operator decides; nothing is scored.
- Kept replies count only for the prompt they answered. The CLI version, protocol, packet, fixtures, labels, schema, manifests and model settings must be the same.
- No repository outcome plays a part in stopping or resuming.

---

## 14. Protocol integrity — **REGISTERED AT 0.5.0**

The SHA-256 digest of this file is recorded in [`protocol.hash`](protocol.hash):

```bash
shasum -a 256 experiments/protocol.md > experiments/protocol.hash
```

The following changes require a version bump, an amendment-log entry and a new hash:

1. RQs or their estimands.
2. Arms A–F or their information boundaries.
3. Admission, partition, split, audit or expansion rules.
4. The pinned model/provider or the $0 constraint.
5. The repair sweep, the §5 selection rule, or the frozen V1 cap once selected.
6. `molt.rule.v2`, `v3` or `v4` fields, edit kinds or semantics ([RULE_SPEC.md](../DOCS/RULE_SPEC.md)).
7. The evidence packet content.

Typographical corrections are noted in commit history only.

---

## 15. Admission, expansion and stop rules — **RESOLVED (POLICY; numbers PROVISIONAL)**

**Minimum oracle (admission) criteria.** All of these per repository:

- a pinned SHA;
- the unchanged suite passes on the old version in **3/3** consecutive runs, otherwise the repository is excluded as flaky, with a recorded reason;
- an attributable target-version failure in at least one in-scope site class;
- at least one existing test or frozen external probe exercising each in-scope site class present in the repository;
- no required secrets or services.

**Admission floor per migration:** ≥ **8** independent families admitted within the screening ceiling (20 repositories / 4 person-hours), giving ≥ 3 development + ≥ 5 held-out under §16. The target is 10–15. A migration below the floor is reported as feasibility-only and is not part of the main study.

**Add the next migration** in the registered order only if **all** hold:

- (a) it meets the admission floor within its ceiling;
- (b) its projected all-arm, all-replicate model usage fits within **80%** of one weekly limit of the operator's Claude plan, projected from measured pilot usage. The other 20% is the reserve. Money is never a lever;
- (c) it adds a tier or ambiguity role not already covered, or at least one additional required Tier 2 site class;
- (d) its oracle meets the minimum criteria.

**Stop expansion** at the first of:

- 6 migrations;
- two consecutive candidates in the order fail (a) or (d);
- the 60 person-hour total screening ceiling;
- plan capacity exhausted, which means pause, never pay.

If fewer than 3 migrations meet the floor, the result is reported as a feasibility pilot, not V1. Every reduction is recorded **before** held-out outcomes are inspected.

**Run-level stop rules:**

- The M0 pilot stops on the first permanent API error, or after its configured replicates. No run is repeated to obtain a better output, and every run file is kept.
- The M5 repair loop stops at the budget or at a repeated rule hash.
- In held-out evaluation, every assigned run reaches a terminal status, with at most 2 identical infrastructure retries.

---

## 16. Split and audit sampling — **RESOLVED (POLICY)**

**Families.** Forks and mirrors, copied templates, and repositories sharing substantial migration-relevant code are grouped into one family. "Substantial" is PROVISIONAL: ≥ 50% of migration-relevant files byte-identical. The family is the independent unit.

**Split.**

- Per migration, with `N` admitted families: `n_dev = min(5, max(3, ceil(0.3 N)))`, held-out = `N − n_dev`, and held-out must be ≥ 5.
- Families are ordered by `sha256(f"20260924:{migration_id}:{family_id}")` ascending. The first `n_dev` go to development.
- A family already studied for rule design is forced into development. That increases `n_dev` if necessary, and the change is recorded.
- Seed: **20260924**.
- Clarifications (0.7.0, POLICY, before any split): forced-development families are **added to** the first `n_dev` families in hash order and never displace one. The 50% overlap is measured against the smaller repository's set of migration-relevant files, which links more repositories rather than fewer.

**Audit sample (per migration × arm)**, ordered by `sha256(f"20260924:{site_or_repo_id}")`:

- all changed sites if ≤ 20, otherwise the first 20;
- the first 10 unchanged labelled candidate sites (lookalikes and abstentions);
- repository-level diff review of up to 10 repositories counted as successes.

**Rubric labels:**

- correct required edit;
- incorrect required edit;
- unnecessary/unrelated edit;
- missed required site;
- correct abstention;
- unknown.

**Reviewing:**

- Reviewers see diffs with arm labels removed where feasible.
- If a second person is available, they review a 20% subset. Disagreements are adjudicated and recorded. Otherwise the single-reviewer limitation is disclosed.
- An LLM judge is never the sole correctness oracle.
- Audit coverage is reported beside every audited metric.

---

## 17. DSL vs existing languages — **RESOLVED**

See [DOCS/DSL_FEASIBILITY.md](../DOCS/DSL_FEASIBILITY.md). It is a documented desk review of Comby, ast-grep and GritQL, plus executed engine evidence. The decision is to build a bounded LibCST substrate.

The feasibility is demonstrated by the M1 vertical slice:

- the reference rule migrates the synthetic PyJWT fixture from failing to passing under 2.10.1;
- the frozen exemplar is reproduced exactly.

Existing languages remain optional comparators for the RQ4 ablation (c).

---

## 18. Direct-arm exemplar design (Arm B) — **RESOLVED (POLICY)**

- **Count.** Exactly one exemplar per migration, identical for every Arm B repository and replicate. Arm A receives the same packet without it.
- **Selection at M7**, from development repositories only. Candidates are those whose manual reference migration is complete and passes verification.
  - Order them by `sha256(f"20260924:{migration_id}:{family_id}")`.
  - Choose the first that covers ≥ 1 site of every in-scope site class. If none covers all, choose the one covering the most classes, with ties broken by that order.
  - Held-out data is never consulted.
- **Content.** Changed hunks with ±5 lines of context, plus the unified patch, capped at 8,000 characters. Whole hunks are dropped in order to fit, and truncation is recorded.
- **Placement.** It sits in the stable prompt prefix after the shared evidence packet and before any repository-specific context.
- **Recorded.** Source SHA, path list, content SHA-256, and human preparation minutes (part of `S_B`).
- **Interim (PyJWT, until development repositories are admitted).** The probe-grounded exemplar in [pilot_evidence_packet.md](pilot_evidence_packet.md) serves as the frozen exemplar. It is replaced by the rule above at M7, with both hashes recorded.

---

## 19. M0 definition-of-done status (2026-09-24)

The pilot row was updated on 2026-12-23.

| DoD item | Status | Evidence |
| --- | --- | --- |
| Closest-prior-art + RuleFlow reviews | DONE | [RELATED_WORK.md](../DOCS/RELATED_WORK.md) |
| 6–8 candidate scorecards | DONE | [CANDIDATES.md](../DOCS/CANDIDATES.md), [candidates.json](candidates.json) (8) |
| Pilot feasibility evidence, reproducible | DONE (probe-level; no admitted repositories yet) | [probes/](probes/), [probe_run_20260923.json](probes/results/probe_run_20260923.json) |
| Pilot cost estimate | DONE as projection | [pilot_estimate.json](pilot_estimate.json) |
| **Measured pilot generation (2 replicates)** | DONE: 2 of 2 replicates from the pinned `claude-opus-5-6`, both valid. 1 earlier `gemini-3.7-flash` replicate is not pooled | §12; `tests/test_inference_claude_code.py`, `tests/test_pilot_runner.py` |
| Final RQs/hypotheses + practical-threshold policy | DONE | §1 |
| Direct exemplar design | DONE (policy; interim PyJWT exemplar) | §18 |
| Caching policy | DONE | §6 |
| Repair-budget policy | DONE (sweep + selection rule); cap PROVISIONAL | §5 |
| Canonical executable rule schema | DONE | [RULE_SPEC.md](../DOCS/RULE_SPEC.md), [rule_schema.json](rule_schema.json), `tests/test_rule_schema.py` |
| Numeric expansion/stop, split and audit rules | DONE (numbers labelled PROVISIONAL) | §§15–16, [ceilings.json](ceilings.json) |
| DSL vs existing languages | DONE | §17 |
| Dated protocol + hash | DONE | this file, [protocol.hash](protocol.hash) |

**M0 is closed (0.9.0, 2026-12-23).** Its stated conditions are met: the measured pilot run exists in `measured_runs/`, its values replace the projection in §8 for initial proposals, and the 0.9.0 amendment records the result. Numbers labelled PROVISIONAL stay provisional.

---

## 20. Evidence recorded at 0.7.0 (2026-12-23)

**Rule reuse on real repositories (static only).** The manual PyJWT rule was applied unchanged to three independent development families at pinned commits: [manifests](../benchmarks/pyjwt-1-to-2/manifests/), [hand labels](../benchmarks/pyjwt-1-to-2/site_labels.json), [results](reuse/results.json), reproduced by [run_reuse.py](reuse/run_reuse.py).

| Repository | Required sites changed | Declared abstentions | Known breaks outside the bounded task |
| --- | --- | --- | --- |
| `drf-jwt` | 2 / 2 | 3 | 2 |
| `graphql-jwt` | 1 / 1 | 0 | 2 |
| `social-core` | 4 / 4 | 2 | 0 labelled |

Limits of this evidence:

- No test suite was executed on either PyJWT version, so it does not show that any repository works on 2.x. `drf-jwt` and `graphql-jwt` have labelled breaks the bounded task excludes (`encode()` returning `str`; the positional `verify` argument) and are expected to keep failing.
- Every required site is an exception rename. No `verify_expiration=` site was found in these repositories, so that operation has fixture evidence only.
- The labels come from one reviewer who had already seen an engine dry run. A separate plain-text inventory found no remaining old names.
- The three repositories are permanently assigned to development. They were found by an informal search, not the §15 screening procedure, and are **not admitted**.

**Container verification.** The harness ([VERIFICATION.md](../DOCS/VERIFICATION.md)) has only been tested against a scripted Docker CLI. Docker Desktop did not start on the development machine, so no container run exists.

**`change_import`** is implemented in the engine, and semantic validation rejects more unusable bundles. The JSON Schema, its fields and `schema_version` are unchanged (§14 item 6: semantics documented in RULE_SPEC §3.6 are now executed rather than reported as unimplemented).

---

## 21. Container evidence recorded at 0.10.0 (2026-12-23)

The three development repositories' own test suites were run in the harness on old PyJWT, new PyJWT, and new PyJWT with a patch, twice each in fresh containers. Both rounds agreed. [Results](verification/results.json), reproduced by [run_containers.py](verification/run_containers.py). This updates the "no test suite" and "no container run" statements in §20.

| Repository | Old PyJWT | New, unmodified | New + rule alone | New + reference patch |
| --- | --- | --- | --- | --- |
| `drf-jwt` | 84 / 84 | 12 / 84 | 19 / 84 | 84 / 84 |
| `graphql-jwt` | 113 / 113 | 17 / 113 | 17 / 113 | 113 / 113 |
| `social-core` | 441 / 441 | 435 / 441 | 438 / 441 | 441 / 441 |

- **The rule alone makes no repository pass.** Every old-name error disappears, and the remaining failures are PyJWT breaks outside the bounded task: `encode()` returning `str`, and `decode()` without `algorithms`.
- The rule's rename is needed in `graphql-jwt` too, although its count does not move: the reference patch without the rename fails 5 tests (separate check, not in the results file).
- **Reference patches** are the rule's output completed by hand, by the same AI reviewer who wrote the labels and with the test results visible. They show a passing migration exists. They are not Molt output and count for no arm.
- **A missed label.** PyJWT 1.x `encode()` converted datetime claims in the caller's dict; 2.10.1 works on a copy. `graphql-jwt` relied on that. The labels missed it and the containers exposed it; it is now labelled as found afterwards.
- **Setup corrections.** The first manifests failed on *old* PyJWT for reasons unrelated to it. Corrected from those failures: `drf-jwt` path, Django 2.2 and DRF 3.10; `graphql-jwt` graphql-core 3.1.7 and graphql-relay 3.1.5; `social-core` Python 3.8 and its SAML packages. Base images are now pinned by digest.
- **Deviation.** `social-core` targets PyJWT 2.9.0, not 2.10.1, because 2.10 needs Python 3.9 and the project's code needs 3.8.
- Passing tests are not full correctness: two known breaks have no test ([list](../benchmarks/pyjwt-1-to-2/reference_patches/README.md)).
- The repositories remain development-only and **not admitted**.

---

## 22. Wide PyJWT task registered at 0.11.0 (2026-12-23)

**This is a post-observation change.** The operator asked for it after §21 showed that the bounded rule makes no repository pass. The rule author had seen those failures, the repositories' code and the reference patches. So the results below show what the format can express. They do **not** estimate how well rules transfer to unseen repositories.

**Task.** The bounded task of §3, plus `jwt.encode(...).decode()`, `verify=` by keyword or position, and the exception aliases imported from `jwt.exceptions`. Choosing `algorithms=` stays a declared abstention, which §5 rule 5 excuses on labelled sites in the M5 sweep.

**Artifacts.** [`rule_wide.json`](../migrations/pyjwt-1-to-2/rule_wide.json), `molt.rule.v3` ([RULE_SPEC §3.7](../DOCS/RULE_SPEC.md)), and [labels](../benchmarks/pyjwt-1-to-2/site_labels_wide.json) written before the rule. v3 adds two operations to v2 and lets rules name positional parameters. The bounded rule, `molt.rule.v2`, the evidence packet, the prompts and the §12 pilot are unchanged. Up to 0.14.0 models were asked for v2 only.

**Evidence packet (0.15.0).** The [wide packet](repair/evidence_packet_wide.md), v0.1.0, is registered for the M5 repair sweep (§5). It asks for `molt.rule.v3`. The operator approved it on 2026-12-23, before any model saw it.

- SHA-256 of the text between its rules, as sent: `ead4f3efac9f7ac3529804da0f75b60fce2fe39e80557aabd5bf8320c2cace96`. The runner appends [rule_schema_v3.json](rule_schema_v3.json).
- The sweep uses the model and settings of §10, 2 replicates and up to 5 proposals each, so at most 10 calls (§13).
- **Limit.** The packet was written after the container failures were known, by the author of the manual wide rule, who had seen the development repositories. It names the site classes that turned out to matter. A model's success with it does not show that the task could have been described without that knowledge.
- This does not choose the benchmark task. The bounded packet is unchanged.

**Results.** The rule changed 15 of 15 labelled sites and left 2 to a person ([static](reuse/results_wide.json)). [Container runs](verification/results.json), two identical rounds:

| Repository | New, unmodified | New + bounded rule | New + wide rule | New + reference patch |
| --- | --- | --- | --- | --- |
| `drf-jwt` | 12 / 84 | 19 / 84 | **84 / 84** | 84 / 84 |
| `graphql-jwt` | 17 / 113 | 17 / 113 | 104 / 113 | 113 / 113 |
| `social-core` | 435 / 441 | 438 / 441 | **441 / 441** | 441 / 441 |
| `pyapns2` (added at 0.12.0) | 12 / 13 | not run | **13 / 13** | 13 / 13 |

- **`pyapns2` was selected for success.** It was chosen because the finished rule was expected to migrate it, not by §15 screening. It shows that the harness and rule work on a third project, and nothing about how often they would. Its one site is the only PyJWT call in the project, and one test covers it. The reference patch is upstream's own change; the rule produced the same code.
- **M4 is not closed.** The rule alone now migrates three repositories, but a person still has to confirm the [failure causes](verification/failure_causes.md). The 9 `graphql-jwt` failures come from `encode()` no longer converting datetime claims in the caller's dict, which no operation can express.
- **Passing tests hide two open sites.** The rule flags a `decode()` without `algorithms` in a `drf-jwt` migration and in the `social-core` Apple login. No test covers them, and both still fail on PyJWT 2.
- **Behaviour check.** [pyjwt_wide_semantics.py](probes/pyjwt_wide_semantics.py) runs original calls on PyJWT 1.7.1 and rewritten ones on 2.9.0 and 2.10.1: 753 call shapes, 143,073 outcomes per version, no difference, except on tokens that PyJWT 2 itself judges differently (RULE_SPEC §6). The shapes were written by the rule's author and reviewers; they are not a sample of real code.
- **Review.** Three rounds tried to break the rule before these results were recorded. They found unsafe edits after which forged or expired tokens were accepted, broken parentheses, arguments evaluated in a different order, and calls that needed a person but were not flagged. Each reported case is now edited correctly, refused, flagged, or listed as not covered (RULE_SPEC §§3.7, 6), and tests or the behaviour check cover the engine fixes. Finding no more is not proof that none are left.
- **Failure drills.** [17 deliberate failures](verification/drills.json) in real containers each got the status written down for it, and no container was left behind. One expectation was wrong at first and was corrected after the first run: image setup runs before the pinned install, so it cannot downgrade the library.
- **One assumption.** In a loop that reuses one options dict, the rule assumes that no other thread changes a setting read from an imported object between iterations. It refuses the loop if anything in it could change the setting. `drf-jwt` has such a loop, which the rule edits.

---

## 23. M5 repair sweep — **RUN 2026-12-23, recorded at 0.16.0**

One live sweep under 0.15.0, with `claude-opus-5-6` at low effort, 2 replicates and the four development repositories. It ran once, without interruption. [Result](measured_runs/m5_sweep_20261223/sweep.json), with both trajectories and all replies beside it.

| Budget | S(b), of 8 | Requests | Required fixtures |
| --- | --- | --- | --- |
| 1 | 6 | 2 | pass |
| 2 | 6 | 4 | pass |
| 3 | 6 | 4 | pass |
| 5 | 6 | 4 | pass |

- **Selected cap: 1 proposal, meaning no repair** (§5, rule 2). The tolerance played no part: all budgets score the same.
- **Both first proposals already reached the best score we know.** They are valid, pass all safety fixtures, and produce the same patches as the manual wide rule in all four repositories. `drf-jwt`, `social-core` and `pyapns2` count as successes; the 9 failing `graphql-jwt` tests cannot be fixed in the rule language (§22).
- **Repair was tried once per replicate and changed nothing.** The model returned the same rule, as the prompt allows when the evidence calls for no change. A repeated rule ends a trajectory, so budgets 3 and 5 are settled by that rule, not by further calls. 4 of the 10 allowed calls were made.
- **This does not show that repair is useless.** There was nothing left that a repair could fix. It says that this task cannot tell repair budgets apart.
- **It is not a success rate either.** The packet names the site classes that matter and was written after the failures were seen. The flags on two sites are excused by a rule chosen after seeing data (§5, rule 5). `pyapns2` was selected for success. The model may know this migration from training.
- **Consequence.** With a cap of 1, arm D is the same as arm C, and RQ3 (repair transfer) cannot be studied on PyJWT. Whether another migration needs its own sweep, or RQ3 is dropped, is an open decision that must be made before the freeze.
- **Cost.** 44,748 input, 6,016 output and 2,088 thinking tokens. The operator asserts $0 charged; the CLI's list-price equivalent is $0.46. It reported no use of usage credits, and the 5-hour window moved from 14% to 15%.

---

## 24. Second repair sweep, on Django 3.2 → 4.2 — **TERMS REGISTERED at 0.17.0 (2026-12-23), before anything was built**

The first sweep left nothing to repair (§23). The operator chose to test repair once more on a harder migration and approved Django and the terms below ([proposal and probe](repair/second_sweep/README.md)). At registration no packet, fixture or rule for Django existed, no client repository had been opened, and no model had been asked.

**This choice is not neutral.** Django was picked after a null result because it may leave room for repair. A positive result means that repair can help on such a migration, not that it helps in general.

1. **One migration, one sweep.** If the sweep selects a cap of 1, or a gate below fails, RQ3 and arm D are dropped and the null is reported. No third migration is tried for this question.
2. **Task.** Python code that worked on Django 3.2 and fails on 4.2 because of a removal listed in the packet. Django is an exception to the expansion order of §3. All other rules of §§15–16 apply.
3. **Packet, built by a script before any client code is read.** It contains:
   - every section titled "Features removed in …" from the 4.0, 4.1 and 4.2 release notes, complete, taken from the 4.2.16 source release;
   - the 3.2.25 and 4.2.16 signatures of the callables those sections name;
   - the task statement, output instructions and rule schema.

   It contains no worked example and no replacement that the sections do not name. Nobody adds a site class learned from a client, and nothing is left out to make the task harder. The operator approves the text before a model sees it.
4. **One engine change:** `remove_keyword` also accepts list, tuple and dict literals without side effects. It needs a new schema version. The two other abstentions seen in the probe stay.
5. **Screening** is blind and limited to 20 repositories and 4 person-hours. The floor is 8 admitted families, because RQ3 needs held-out ones. A repository whose own tests use a removed name is excluded and counted, since the engine does not edit tests. The test command includes Django's system check.
6. **Gate before any model call.** A reference rule written by hand must make at least 3 development repositories count as successes under §5. With 8 to 10 families §16 gives only 3 development repositories, so then all of them. If it fails, stop. The gate never changes which repositories are used.
7. **Safety fixtures are frozen before screening.** One is an unrelated `BooleanField` that must not change.
8. **Size: 5 replicates of up to 5 proposals, at most 25 calls.** The §5 selection rule is unchanged, and so are the model and settings of §10. The selected cap applies to Django. PyJWT keeps 1.

**Limit.** The replicates are the independent unit, so there are 5, not 20. In a [simulation with assumed inputs](repair/second_sweep/power.json), if half of all first rules are incomplete, the sweep selects more than one proposal 85% of the time with four development repositories and 80% with three. If 10% are incomplete, it does so 19% and 13% of the time, so a null is weak evidence.

**Built at 0.18.0 (2026-12-23), before any client code was read and before any model saw the task:**

- **Rule schema `molt.rule.v4`:** v3 with the one change of term 4 ([RULE_SPEC §3.8](../DOCS/RULE_SPEC.md)).
- **Safety fixtures, frozen:** [38 synthetic cases](repair/second_sweep/django_safety_fixtures.json), SHA-256 `8101bae0efe6a5834e5ddcd2d6ab7873b525511be0100cb901081dad602550e3`. Every accepted form was run on Django 3.2.25 and 4.2.16, without the system check. A fixture may now accept several equivalent results.
- **Evidence packet v0.1.0: a DRAFT, not approved.** [Text](repair/second_sweep/evidence_packet_django.md), SHA-256 of the body `bfc47ed7ad26700041723e04f5581a964fc6cff358d397518c2d42de52170373`. The 4.2 notes have no "Features removed" section, so only 4.0 and 4.1 contribute. One fact goes beyond signatures: `get_random_string()` returned 12 characters on 3.2, because its signature shows only an internal marker. The operator has to accept or strike it with the rest of the text.
- **Reference rule for the gate:** [30 operations](../migrations/django-3-2-to-4-2/rule.json), written by hand (Claude Code). It may still change until screening starts. It does not cover:
  - `django.contrib.postgres.fields.jsonb.JSONField`, because generated migrations use it as an attribute, which works on 4.2 but which the engine can only flag;
  - `NullBooleanField` from GeoDjango's `models` module, and `InvalidQuery`;
  - `NullBooleanField(null=False)`, which it turns into a field that is not nullable, and `Signal([...])` with the list passed by position, which it does not see. We found no operation that handles either.

---

## Amendment log

- **0.1.0 (2026-09-05):** Initial registration: candidate research, three feasibility probes, pilot selection and bounded scoping, tie-break/expansion ordering, unresolved-items list.
- **0.2.0 (2026-09-05):** Added §§10–13. Resolved the model/provider and the PyJWT exemplar; authored the evidence packet, config and projection.
- **0.3.0 (2026-09-10):** Formalised the v1 rule schema; set the V1 repair cap at 3; added the runner and §14.
- **0.4.0 (2026-09-10):** Pre-observation amendment to the Gemini Developer API Free Tier (`gemini-3.7-flash`) under the zero-cost constraint.
- **0.5.0 (2026-09-24):** Pre-observation amendment; no model output has been observed under any version.
  - Replaced the v1 schema with the executable `molt.rule.v2`: structured `replace_call`, typed values, closed objects, semantic validation. §§3, 9, 14, RULE_SPEC.
  - Evidence packet v0.2.0: output format retargeted to v2, and the "silently ignored" wording corrected (§2, §11).
  - Relabelled the V1 cap = 3 as PROVISIONAL, registered the M5 selection rule, and withdrew the unverified literature rationale (§5).
  - Added the practical-threshold policy (§1), numeric admission/expansion/stop rules (§15), split and audit policies (§16), the DSL feasibility note (§17) and the Arm B exemplar policy (§18).
  - Runner hardening: jsonschema validation, no retry on permanent 4xx, thinking config with `maxOutputTokens` 8192, immutable per-run files, cost recorded as unknown unless Free Tier is asserted, and the `--confirm-free-tier` gate. `.env` is never read implicitly.
  - Probes made reusable and re-run (§2).
  - M0 status table (§19): M0 remains open, blocked only on the measured pilot run.
- **0.6.0 (2026-09-24):** Pinned model `gemini-3.7-flash` → `gemini-3.5-flash` (same family, Free Tier listed). Reason: 17 of 18 requests across 3 runs returned HTTP 503 "high demand". One valid `gemini-3.7-flash` replicate was observed before this amendment. It is retained and reported separately, not pooled. The model choice was not influenced by its content. No other parameter changed.
- **0.7.0 (2026-12-23):** No model output was observed between 0.6.0 and this amendment.
  - Recorded pilot run `20260923T192223Z-24aaf7` (all 503) and the unconfirmed Free Tier status (§12).
  - Clarified verified success, ineligible replicates, unselectable budgets and transport failures for the M5 rule (§5), and forced-development and overlap handling for the split (§16). None of these had been applied to data.
  - Recorded static reuse evidence for three development repositories and its limits, the untested container harness, and the `change_import` implementation (§20).
- **0.8.0 (2026-12-23):** Pinned model `gemini-3.5-flash` → `claude-opus-5-6` at low effort, through the Claude Code CLI on a claude.ai Pro subscription (§10). Operator decision. No Opus 5.6 output for this task had been observed.
  - New runner, gates and operator assertion (§12); new call and plan-usage ceilings (§13).
  - The expansion rule's capacity test now uses the plan's weekly limit instead of the Gemini Free Tier quota (§15 b).
  - The Gemini replicate stays on record under its own model name and is not pooled.
  - The $0 constraint, evidence packet, prompts, replicate count and all other rules are unchanged.
- **0.9.0 (2026-12-23):** Recorded the measured Claude pilot: 2 of 2 replicates valid (§12). Replaced the initial-proposal projection with measured tokens (§8) and closed M0 (§19). No rule, threshold, prompt, model or budget changed.
- **0.10.0 (2026-12-23):** Recorded the first container runs, the setup corrections they needed, one missed label and the `social-core` target deviation (§21). No rule, threshold, prompt, model or budget changed.
- **0.11.0 (2026-12-23):** Registered the wide PyJWT task and `molt.rule.v3` (§22), and recorded their results. Operator decision, made after the §21 results were known. The bounded task, v2, prompts, model, thresholds and budgets are unchanged.
- **0.12.0 (2026-12-23):** Added `pyapns2` as a fourth development repository for the wide task and recorded its container runs (§22). It was selected for success and is not admitted. No rule, threshold, prompt, model or budget changed.
- **0.13.0 (2026-12-23):** Changed verified success for the M5 sweep: a declared abstention on a site labelled `human_decision` no longer voids it or counts in the abstention tie-break (§5, rule 5). Operator decision, made after seeing which sites the manual rule flags. No repair prompt had been sent and no model had been asked for a wide rule. The selection threshold, budgets, prompts, model and labels are unchanged. The [wide evidence packet](repair/evidence_packet_wide.md) is still a draft and is not registered by this amendment.
- **0.14.0 (2026-12-23):** Recorded that the Claude client can run the conversation loop of arms A and B, tested without a model, and that prompt text can no longer make the CLI load files or add instructions (§§9, 10). The client now counts refused, overlong and empty answers as used proposals, as §5 required all along; it had read them as transport failures. It also stops if the CLI reports that usage credits are in use, and then records the cost as unknown. No rule, threshold, prompt, model, budget or call ceiling changed. The model for arms A and B is still not registered.
- **0.15.0 (2026-12-23):** Registered the wide evidence packet v0.1.0 for the M5 repair sweep (§22). The operator approved it; no model had seen it and no repair prompt had been sent. Only its status line changed; the text sent to the model is the draft's. An interrupted sweep can now go on without repeating a call (§13). In repair feedback, logs are now shortened before rules: a rule slightly longer than the manual one could be cut to an excerpt although there was room for it. The feedback limits and the prompt wording are unchanged. No rule, threshold, model, budget or label changed. The benchmark task and the model for arms A and B are still open.
- **0.16.0 (2026-12-23):** Recorded the live M5 repair sweep (§23). The §5 rule selects a cap of 1 proposal, replacing the provisional 3 (§13). Repair changed nothing, because both first proposals already reached the best known score. No rule, threshold, prompt, model, label or fixture changed. Whether to keep a repair arm is open.
- **0.17.0 (2026-12-23):** Registered the terms of one more repair sweep, on Django 3.2 → 4.2 (§24), with 5 replicates and at most 25 calls (§13). Operator decision, made after the null result of §23. Django is outside the expansion order. The §5 rule, the model, the prompts and everything about PyJWT are unchanged.
- **0.18.0 (2026-12-23):** Registered `molt.rule.v4` (§14, item 6) and froze the Django safety fixtures (§24, terms 4 and 7). Added the draft evidence packet and the reference rule, neither of them final. Safety fixtures may list several accepted results; the PyJWT fixtures and their scoring are unchanged. Tests and an adversarial review before freezing found three draft fixtures that rejected harmless edits, which would have made repair look more useful than it is; they were corrected. No client code had been read and no model had been asked. No threshold, prompt, model, budget or term of §24 changed.
