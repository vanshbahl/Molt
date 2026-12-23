# PyJWT 1→2 wide-task evidence packet v0.1.0

**Status: registered by protocol 0.15.0 (2026-12-23), after the operator approved it. No model had seen it then.** It covers the wide task of
[protocol §22](../protocol.md) and asks for `molt.rule.v3`. The runner appends
[rule_schema_v3.json](../rule_schema_v3.json). The task was widened after the container failures were seen, so this
packet names site classes that are known to matter. It names no repository and contains no repository code.

Everything between the two horizontal rules is the literal packet content.

---

## Task

Produce **one JSON migration rule bundle** for the following frozen task. Do not solve anything outside its
scope, even if you recognize a broader PyJWT 1→2 migration.

### Dependency change

- Library: PyJWT
- Old version: 1.7.1
- New (target) version: 2.x (verified against 2.9.0 and 2.10.1)
- Source: PyJWT changelog, https://pyjwt.readthedocs.io/en/stable/changelog.html

Signatures of `jwt.decode`:

- 1.7.1: `decode(jwt, key='', verify=True, algorithms=None, options=None, **kwargs)`
- 2.x: `decode(jwt, key='', algorithms=None, options=None, ...)`; `verify` is gone

### In-scope edit sites

1. **Exception aliases.** `ExpiredSignature`, `InvalidAudience` and `InvalidIssuer` were removed. Use
   `ExpiredSignatureError`, `InvalidAudienceError` and `InvalidIssuerError`. Code may take them from `jwt`
   or from `jwt.exceptions`.
2. **`verify_expiration=<bool>` passed to `jwt.decode`.** It has no effect in 2.x. Pass
   `options={"verify_exp": <bool>}` instead, merged into existing options.
3. **`verify=<value>` passed to `jwt.decode`, by keyword or by position.** A false value switched off
   verification in 1.x. In 2.x that is `options={"verify_signature": False}`. A true value needs nothing.
4. **`.decode(...)` on the result of `jwt.encode`.** `encode` returned ASCII `bytes` in 1.x and returns `str`
   in 2.x, so the call must be dropped. Drop it only for codecs that read ASCII bytes as the same text.

### Sites that need a person

- A `jwt.decode` call without `algorithms=` raises an error in 2.x unless signature verification is off.
  Which algorithms are allowed is a security decision. Do not choose them. Abstain on the call.

### Out of scope

- Any other PyJWT 1→2 change.

## Example

**Before (PyJWT 1.7.1):**

```python
import jwt

def read(token, secret, strict):
    try:
        return jwt.decode(token, secret, strict, algorithms=["HS256"])
    except jwt.ExpiredSignature:
        return None

def make(payload, secret):
    return jwt.encode(payload, secret, algorithm="HS256").decode("utf-8")
```

**After (PyJWT 2.x):**

```python
import jwt

def read(token, secret, strict):
    try:
        return jwt.decode(token, secret, options=None if strict else {"verify_signature": False}, algorithms=["HS256"])
    except jwt.ExpiredSignatureError:
        return None

def make(payload, secret):
    return jwt.encode(payload, secret, algorithm="HS256")
```

## Negative examples (do not edit these)

```python
# Methods of other objects.
raw_bytes.decode("utf-8")
codec.decode(token, verify=False)

# Already-migrated code. Applying the rule again must be a no-op.
jwt.decode(token, secret, algorithms=["HS256"], options={"verify_exp": False})
```

## Output format

Respond with **only** one JSON object that validates against the Molt rule schema `molt.rule.v3`
(the full JSON Schema is appended after this packet). The envelope for this task is fixed:

```json
{
  "schema_version": "molt.rule.v3",
  "bundle_id": "pyjwt-1-to-2-wide",
  "bundle_version": "0.1.0",
  "applies_to": {"library": "PyJWT", "import_module": "jwt",
                 "old_version_range": ">=1.5,<2.0", "new_version_range": ">=2.0,<3.0"},
  "operations": []
}
```

Fill `operations` using only the schema's primitives. Notes on the less obvious ones:

- `move_flag_into_dict` replaces a boolean argument, wherever it is passed, by an entry in a dict argument.
  `positional_parameters` is the **old** signature's parameter order.
- `remove_result_method` drops a method call on a function's result. `allowed_arguments` lists the string
  arguments with which it may be dropped.
- `abstain` marks calls for a person. `when_keyword_absent` limits it to calls without that argument;
  `unless_argument_false` exempts calls whose flag is a literal `False`, and must be directly followed by the
  `move_flag_into_dict` for that flag.
- Operations run in order. Every operation on the arguments of one call must list the same
  `positional_parameters`, and none may change them after a `move_flag_into_dict`.

Every operation needs a unique lowercase `id`. Values are typed literals such as
`{"type": "bool", "value": false}`, never code strings. `description` and `reason` are ignored by the engine.

---

**Packet ends above this line.** The packet's author also wrote the manual wide rule and had seen the development
repositories, so a model's success on it does not show that the task description could have been written without them.
