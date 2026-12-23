# Candidate repositories for PyJWT 1→2 (Phase 6)

**No repository has been screened or admitted.** This is the list to screen from. [build_frame.py](build_frame.py) made it from GitHub's API; nothing was installed or run.

| Step | Left |
| --- | --- |
| Found by eight code searches | 3,174 |
| Looked at, in seeded hash order | 504 |
| Available and not a fork | 503 |
| Not a copy of a repository the rule's author read | 501 |
| Has test files | 323 |
| Uses the old API in its own code | 62 |
| Recognised licence | 31 |
| Declares its dependencies | 31 |
| Families after grouping shared files | **29** |

By site class: exception aliases 13, `encode().decode()` 8, `verify=` 8, `verify_expiration` 6. A family can have several.

**What this suggests.** There are enough candidates for the first 20 screenings of protocol §15, and 2,670 repositories have not been looked at. It does not show that 8 families will pass. The filter reads file lists and text patterns, so it cannot tell whether a suite runs on PyJWT 1.7.1 or fails on 2.x. Seven families have at most 3 test files. Seven have over 500, which may be collections of other people's code rather than projects.

**Limits**

- GitHub returns at most 1,000 results per search and the script reads the first 500, so the list follows GitHub's ranking.
- One of the 40 result pages was not recorded.
- At most six matching files per repository were checked for the old API.
- Only current default branches were read. A project that has already migrated is missing, although an older commit of it could qualify.

**Independence.** The script prints and stores only counts and hashes, so the rule's author has not seen this code. It does not use Molt's engine. One earlier scan did: it ran the wide manual rule on [184 repositories](rule_scanned.json) and printed counts. One of them, `czwiessler/sq-llm-docstring-gen-kt`, is in this list. The order is a hash, so those counts did not affect it.

## Before screening starts

Screening is limited to 20 repositories and 4 person-hours per migration (§15), so it should start only once these are settled:

1. The split rules in protocol §16 are reviewed.
2. The task is chosen. On the bounded task the manual rule fixed none of the three development suites it changed. The wide task is not registered for the benchmark.
3. Someone other than the rule's author reads candidate code where admission needs it, or the limitation is recorded.
