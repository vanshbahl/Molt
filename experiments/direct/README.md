# Arms A and B with the Claude client (M7)

**No model has been called for arms A or B.** The loop runs, and its live use waits for a decision.

| Part | File | Status |
| --- | --- | --- |
| Multi-turn client | [claude_conversation.py](../../src/molt/inference/claude_conversation.py) | Tested with a scripted CLI and against the installed CLI with a local stand-in for the API |
| CLI check | [claude_conversation.py](../probes/claude_conversation.py), [result](../probes/results/claude_conversation_20261223.json) | 16 of 16 checks pass on Claude Code 2.1.357 |
| Usage estimate | [estimate_usage.py](estimate_usage.py), [result](usage_estimate.json) | Scripted, not measured |
| Trial configuration | [config.json](config.json) | Draft for the wide task: 10 replies and 3 test runs for one repository |

## How it works

- One CLI process holds one conversation and is closed when the run ends. The next run starts a new process in a new empty directory.
- Earlier turns cannot be edited, so the provider can cache them. The arm therefore never drops old tool results with this client. If the conversation passes the size limit, the run ends as `budget_exhausted`, and the edits made so far are still verified.
- `@file` mentions and keywords in repository text are sent as plain text. Without this, the CLI loaded a file named in the text and added an instruction of its own.
- A cut-off or empty reply uses up a reply and counts as malformed; the run goes on. After a repeated refusal the CLI removes the message from its history, so the run ends there and the edits made so far are verified.
- One reply can take several API requests: up to 3 continuations of a cut-off reply, one repeat after an empty or refused reply, and 2 retries after a server error. Tokens are counted. The call limits count replies, and `api_requests` records the requests.
- A plan warning, or a report that usage credits are in use, stops the run before the next message. An unfinished conversation cannot be resumed: its usage and transcript are kept, and the repository starts again later. If the CLI reported paid usage, the cost of the run is recorded as unknown, never as zero.
- A wrong model, a wrong setup or a billing refusal pauses the whole run instead of using up the repositories one by one.
- No new conversation starts if the CLI was updated in the meantime. Across separate commands this is not enforced: each record names its CLI version, and different versions must not be pooled.
- **Open design point:** the model is not told how much of the context limit is left, so a run that reads many large files can end before it edits. Changing that changes the prompt, so it belongs in the amendment that registers these arms.

## Estimated usage

One pass is arms A and B, once each, on the four development repositories. A scripted player makes the edits of the reference patches.

| | Replies | New input | Cached input | Output | List-price equivalent |
| --- | --- | --- | --- | --- | --- |
| Short: reads only what must change | 34 | 106k | 210k | 11k | $1.10 |
| Long: one action per reply, reads every related file | 162 | 208k | 3,116k | 13k | $2.55 |
| Long, if nothing were served from the cache | 162 | – | – | 13k | $26.86 |

- **These are not charges.** The two pilot calls together had a list-price equivalent of $0.09. The plan percentages did not move, so the share of the plan that a pass would use is unknown.
- A real model may think, take wrong turns and rerun tests. One run at the default limits (30 replies, 400,000 characters) is bounded at about $7.16 if the cache works.

## Before a live run

1. Choose the benchmark task. The trial uses the wide packet, which protocol 0.15.0 registers for the repair sweep only.
2. Register the model for arms A and B (protocol §9), and set `direct_arms_registered_in` in [claude_config.json](../claude_config.json) in the same amendment. Without it the command below refuses to start. The protocol allows 10 calls per run, so the trial does one repository per command. A larger budget needs an amendment.
3. Confirm that usage credits are off.

```bash
.venv/bin/python -m molt.benchmark run --config experiments/direct/config.json --partition development --manifest benchmarks/pyjwt-1-to-2/manifests/drf-jwt.json --clones CLONES --out OUT --limit 1 --confirm-usage-credits-off
```

The trial's purpose is to measure cost. Its outcomes are development data, not a comparison.
