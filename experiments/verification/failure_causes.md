# Failure causes to confirm (M4)

M4 needs a person to agree that each project breaks *because of* the PyJWT upgrade. The causes below were proposed by Claude Code from the container logs. **No person has confirmed them yet.** Counts come from [results.json](results.json).

To confirm one, open the linked source line and check that it uses the API named here. To reject one, write what else you think caused it.

| # | Project | New PyJWT, unmodified | Main error | Proposed cause | Where | Agree? (name, date) |
| --- | --- | --- | --- | --- | --- | --- |
| 1 | `drf-jwt` | 72 of 84 fail | `'str' object has no attribute 'decode'` (65 log lines) | `jwt.encode()` returns `str` in 2.x, not `bytes` | [utils.py:129](https://github.com/Styria-Digital/django-rest-framework-jwt/blob/bd3dbdc2b290709cf63408eef12a94d7c082719d/src/rest_framework_jwt/utils.py#L129) | |
| 2 | `drf-jwt` | same tests | `module 'jwt' has no attribute 'ExpiredSignature'` (11 log lines) | 2.x removed this alias of `ExpiredSignatureError` | [utils.py:208](https://github.com/Styria-Digital/django-rest-framework-jwt/blob/bd3dbdc2b290709cf63408eef12a94d7c082719d/src/rest_framework_jwt/utils.py#L208) | |
| 3 | `graphql-jwt` | 96 of 113 fail | `'str' object has no attribute 'decode'` (96) | as #1 | [utils.py:38](https://github.com/flavors/django-graphql-jwt/blob/28e4f9749bac839d327914cfdda2ea3bb77bd775/graphql_jwt/utils.py#L38) | |
| 4 | `graphql-jwt`, after the wide rule | 9 of 113 fail | `Object of type datetime is not JSON serializable` (8) | 1.x `encode()` replaced datetimes in the caller's dict with integers; 2.x works on a copy | [utils.py:22](https://github.com/flavors/django-graphql-jwt/blob/28e4f9749bac839d327914cfdda2ea3bb77bd775/graphql_jwt/utils.py#L22) | |
| 5 | `social-core` | 6 of 441 fail | `cannot import name 'ExpiredSignature' from 'jwt'` (6) | as #2 | [azuread.py:3](https://github.com/python-social-auth/social-core/blob/b462a53314cd67bef05291277180ac7f655c80ba/social_core/backends/azuread.py#L3) | |
| 6 | `pyapns2` | 1 of 13 fails | `'str' object has no attribute 'decode'` (1) | as #1; upstream fixed it the same way in [064c497](https://github.com/Pr0Ger/PyAPNs2/commit/064c497df028f585608e08c8516d8c9368cb0c98) | [credentials.py:88](https://github.com/Pr0Ger/PyAPNs2/blob/eecfbcbda2ff8d097d8f1c4b4ca8d40ec38be132/apns2/credentials.py#L88) | |

Three further `drf-jwt` log lines say `not enough values to unpack (expected 2, got 1)`. They come from tests that pass an invalid token on purpose: PyJWT turns that error into `DecodeError`, and the test then fails on #2.

PyJWT's own list of these changes: [changelog, 2.0.0](https://pyjwt.readthedocs.io/en/stable/changelog.html).
