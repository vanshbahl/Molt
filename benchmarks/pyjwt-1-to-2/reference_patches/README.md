# Reference patches

Except for `pyapns2`, each patch is the unchanged manual rule's output **plus hand edits** (made by Claude Code, not yet reviewed by a person) for the breaks the rule does not cover. They show that a passing PyJWT 2 migration exists for each repository. They are not Molt output, and must never be shown to a model or counted for an arm.

| Repository | Added by hand |
| --- | --- |
| `drf-jwt` | `encode().decode()` removed; positional `verify` moved into `options` (3 calls) |
| `graphql-jwt` | `encode().decode()` removed; positional `verify` moved into `options`; `exp` converted to an integer, because 2.x no longer does that in the caller's dict |
| `social-core` | `verify=False` moved into `options` (Azure AD); `algorithm=` changed to `algorithms=[...]` (Apple) |
| `pyapns2` | Nothing: the patch is upstream's own commit 064c497, without its `setup.py` change |

Known gaps:

- `drf-jwt`'s migration `0002_add_token_id.py` calls `jwt.decode(row.token)` and is left alone. No test covers it.
- No `social-core` test covers the Apple change: the suite reports no Apple failure even without it.

Results: [experiments/verification/results.json](../../../experiments/verification/results.json).
