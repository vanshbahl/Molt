# A second repair sweep, on Django 3.2 → 4.2

**Status: approved on 2026-12-23 and registered as [protocol §24](../../protocol.md), which has the exact terms.** Nothing has been screened and no model has been asked. The material below exists since protocol 0.18.0; the evidence packet still needs the operator's approval. The operator wanted a harder migration after the first sweep [left nothing to repair](../README.md). The proposal below is kept as it was approved.

## Material

| File | State |
| --- | --- |
| [evidence_packet_django.md](evidence_packet_django.md), written by [build_packet.py](build_packet.py) | **Draft, not approved** |
| [django_safety_fixtures.json](django_safety_fixtures.json) | Frozen: 38 synthetic cases |
| [Reference rule](../../../migrations/django-3-2-to-4-2/rule.json) for the gate | 30 operations; may change until screening starts |
| [django_probe_v4.json](django_probe_v4.json) | The probe below, repeated with `molt.rule.v4`: 8 of 10 fixed instead of 7 |

To rebuild or check the packet (needs the 4.2.16 source release and an interpreter for each Django version, with psycopg2):

```bash
python3 experiments/repair/second_sweep/build_packet.py --sdist SDIST --old PYTHON_3_2 --new PYTHON_4_2 --check
```

## Recommendation

**Django 3.2 → 4.2, once, with the stop rules below.** It is the best candidate we found, not a good one. A second null result is quite possible.

| Candidate | Why not, or why |
| --- | --- |
| **Django 3.2 → 4.2** (not in the registered list) | About ten separate kinds of loud break, mostly in production code and mostly expressible today. But the release notes name every removal, so a strong model may again get all of it right at once |
| NumPy 1.x → 2.x (next in the registered order) | No engine work and no selection-bias problem. But it is a flat list of renames with an official replacement table, so another null is likely. Better as a benchmark migration |
| SQLAlchemy 1.x → 2.0 | The registered `select([...])` task has one kind of site and cannot be expressed yet. The wider task needs two new edit kinds, and its worst mistakes are silent |
| pandas 1.5 → 2.x | The main breaks are methods on objects whose type the engine does not know. Repair cannot fix that |
| Pydantic, urllib3, HTTPX, pandas 3.0 | One to five operations each: almost nothing to get wrong |

Candidates were judged on library and rule-language facts. No model was asked to write a rule for any of them.

## What was checked

[django_probe.py](django_probe.py) ran 11 synthetic snippets on Django 3.2.25 and 4.2.16 ([results](django_probe.json)). No client repository was opened.

- 10 of 11 behave differently on 4.2. The other one is `NullBooleanField`, whose removal shows only in Django's system check, so a suite that never runs that check misses it.
- The engine at that time (`molt.rule.v3`) fixes 7 of the 10.
- It abstains on 3: `Signal(providing_args=[...])` with a list value, `url` where `re_path` is already imported, and `urls.url(...)` used as an attribute. An abstention voids a success, so repositories with these sites cannot count.

**Not known:** how many small Django projects qualify. The engine does not edit test files, so a project whose own tests import a removed name can never pass.

## Size of the sweep

The first sweep used 2 replicates. That is too few: the unit is the rule, not the repository. [power.py](power.py) simulates how often the §5 rule would select more than one proposal. **Its inputs are assumptions, not measurements** ([all rows](power.json)).

| Chance that a first rule is incomplete | 2 replicates (10 calls) | 5 replicates (25 calls) |
| --- | --- | --- |
| 10% | 15% | 19% |
| 25% | 36% | 49% |
| 50% | 64% | 85% |
| 75% | 86% | 99% |

Shown for four repositories that can all pass. If only three can, the chances are lower.

## Terms, as proposed

1. **One migration, one sweep.** Trying migrations until repair helps would be optional stopping. If this sweep selects 1 again, or a gate below fails, RQ3 and arm D are dropped and the null is reported.
2. **Disclosure.** Django was chosen after the PyJWT null because it may leave room for repair. A positive result means "repair can help on such a migration", not that it helps in general.
3. **Packet by a fixed rule, before any client code is read.** It contains the "Features removed" sections of the 4.0 to 4.2 release notes, the signatures of the functions they name, and the rule schema. Nobody adds a site class learned from a client. Nothing is left out to make the task harder.
4. **One engine change first:** `remove_keyword` accepts list, tuple and dict literals without side effects. This needs a schema version, fixtures and a spec entry. The other two abstentions stay.
5. **Screening under §§15–16**, blind, at most 20 repositories and 4 person-hours. RQ3 needs held-out repositories, so the floor of 8 families applies. Projects whose tests import removed names are excluded and counted. The test command includes Django's system check.
6. **Gate before any model call.** A hand-written reference rule must pass at least 3 of 4 development repositories. If it does not, stop. This is a decision about the sweep; it never swaps repositories.
7. **Safety fixtures frozen first**, including an unrelated `BooleanField` that must stay as it is.
8. **5 replicates × 5 proposals, at most 25 calls** (§13 now allows 10). The §5 rule is unchanged. The cap it selects applies to Django; PyJWT keeps 1.

**Clarified at registration (term 6):** §16 gives only 3 development repositories for 8 to 10 admitted families. The gate is therefore "at least 3 pass". With 3 repositories and 5 replicates the last column of the table reads 13%, 40%, 80% and 97%.

## Still needed from the operator

- Approval of the packet text before a model sees it.
- For the screening: a review of the §16 split rules, and who reads candidate code.
