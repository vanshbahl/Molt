#!/usr/bin/env python3
"""Does the wide PyJWT rule keep behaviour? Differential check on the real library.

Every call shape is run unchanged on the old PyJWT and, after the rule, on the
new one, over tokens that are valid, expired, forged, for another audience, not
yet valid, or malformed. Both runs must return the same payload or raise the
same exception class. Shapes the rule refuses to edit are counted, not run.

Tokens named ``lib-*`` hit checks that PyJWT 2 itself changed, whatever the call
looks like (DOCS/RULE_SPEC.md §3.7). Their differences are reported apart.

    .venv/bin/python experiments/probes/pyjwt_wide_semantics.py --old DIR --new DIR [DIR ...]

DIR is an unpacked PyJWT wheel (the folder that contains ``jwt/``).
"""

import argparse
import itertools
import json
import os
import subprocess
import sys
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
RULE = ROOT / "migrations" / "pyjwt-1-to-2" / "rule_wide.json"

FLAGS = ["True", "False", "V", "S.V", "not V", "V if V else W", "0", "None"]
OPTIONS = [None, "{}", '{"verify_exp": False}', '{"verify_exp": S.E}', '{"verify_aud": False}', '{"verify_signature": False}', '{"verify_signature": True}', "LOCAL", "LOOP"]
ALGORITHMS = [None, '["HS256"]', '["HS512"]', "None"]
EXTRA = ["", 'audience="me"', 'audience=["me", "x"], issuer="i", leeway=5', "verify_expiration=S.E"]
VALUES = [True, False, None, 1, "yes"]


def shapes():
    """``(expression, how_options_are_made)`` for keyword and positional calls."""
    for flag, options, algs, extra in itertools.product(FLAGS, OPTIONS, ALGORITHMS, EXTRA):
        made = options if options in ("LOCAL", "LOOP") else ""
        opts = "options" if made else options
        tail = [extra] if extra else []
        kw = (["algorithms=" + algs] if algs else []) + tail
        optkw = ["options=" + opts] if opts else []
        yield f"jwt.decode({', '.join(['token', 'KEY', 'verify=' + flag] + optkw + kw)})", made
        yield f"jwt.decode({', '.join(['token', 'KEY', flag] + optkw + kw)})", made
        yield f"jwt.decode({', '.join(['token', 'KEY'] + optkw + kw + ['verify=' + flag])})", made
        if flag == "True":  # and the same call without the flag
            yield f"jwt.decode({', '.join(['token', 'KEY'] + optkw + kw)})", made
        if algs:
            full = ["token", "KEY", flag, algs] + ([opts] if opts else []) + tail
            yield f"jwt.decode({', '.join(full)})", made


def function(name: str, expression: str, made: str) -> str:
    setup = '    options = {"verify_exp": S.E}\n' if made else ""
    if made == "LOOP":  # several calls with the same dict
        return (f"def {name}(token, V, W, S):\n{setup}    seen = []\n    for token in (token, GOOD, token):\n        try:\n"
                f"            seen.append({expression})\n        except jwt.PyJWTError as e:\n            seen.append(type(e).__name__)\n    return seen\n\n\n")
    return f"def {name}(token, V, W, S):\n{setup}    return {expression}\n\n\n"


# One statement-level shape per way the old library could see a dict the rule does not.
STATEMENTS = [
    "def {n}(token, V, W, S):\n    options = {{'verify_aud': False}}\n    out = []\n    for flag in (V, W):\n        try:\n"
    "            out.append(jwt.decode(token, KEY, flag, options=options, algorithms=['HS256']))\n        except jwt.PyJWTError as e:\n            out.append(type(e).__name__)\n    return out\n",
    "def {n}(token, V, W, S):\n    options = other = {{}}\n    other['verify_signature'] = S.E\n    return jwt.decode(token, KEY, V, options=options, algorithms=['HS256'])\n",
    "def {n}(token, V, W, S):\n    (lambda d: d.update(verify_signature=S.E))(options := {{}})\n    return jwt.decode(token, KEY, V, options=options, algorithms=['HS256'])\n",
    "def {n}(token, V, W, S):\n    if V:\n        options = {{}}\n    try:\n        return jwt.decode(token, KEY, V, options=options, algorithms=['HS256'])\n    except NameError:\n        return 'unset'\n",
    # a variable two function levels down rebinds the options
    "def {n}(token, V, W, S):\n    options = {{}}\n    def a():\n        def b():\n            nonlocal options\n            options = {{'verify_signature': S.E}}\n        b()\n    a()\n"
    "    return jwt.decode(token, KEY, V, options=options, algorithms=['HS256'])\n",
    # the flag is a generator's outer variable, rebound while the generator is suspended
    "def {n}(token, V, W, S):\n    def each():\n        options = {{'verify_aud': False}}\n        for t in (token, GOOD, token):\n            try:\n                yield jwt.decode(t, KEY, flag, options=options, algorithms=['HS256'])\n"
    "            except jwt.PyJWTError as e:\n                yield type(e).__name__\n    out, made = [], each()\n    for flag in (V, W, V):\n        out.append(next(made))\n    return out\n",
]


def loop(flag: str, then: str, setup: str = "") -> str:
    """One options dict for several calls, with ``then`` run after each of them."""
    return (f"def {{n}}(token, V, W, S):\n    import cfg\n{setup}    options = {{{{'verify_aud': False}}}}\n    out = []\n    for t in (token, GOOD, token):\n        try:\n"
            f"            out = [*out, jwt.decode(t, KEY, {flag}, options=options, algorithms=['HS256'])]\n        except jwt.PyJWTError as e:\n            out = [*out, e.__class__.__name__]\n"
            f"        {then}\n    return out\n")


STATEMENTS += [
    loop("cfg.V", "pass"), loop("not cfg.V", "pass"),  # nothing changes: the rule may edit these two
    loop("not seen", "seen.append(t)", "    seen = []\n"),
    loop("not cfg.SEEN", "cfg.SEEN.append(t)"),
    loop("cfg.V", "cfg.flip()"),
    loop("cfg.V", "flip()", "    from cfg import flip\n"),
    loop("cfg.V", "(lambda f: f())(cfg.flip)"),
    loop("cfg.V", "setattr(cfg, 'V', not cfg.V)"),
    "def {n}(token, V, W, S):\n    global FLAG\n    FLAG = V\n    def put(x):\n        global FLAG\n        FLAG = x\n" + loop("FLAG", "put(W)").split("\n", 2)[2],
]

# Options that turn the signature check off in a call without verify=. PyJWT 1 went on
# to check the claims, PyJWT 2 does not, so every one of these has to be refused.
STATEMENTS += [
    f"def {{n}}(token, V, W, S):\n    {setup}\n    return jwt.decode(token, KEY, algorithms=['HS256'], options={options})\n"
    for setup, options in [
        ("o = {{'verify_signature': False}}", "o"), ("o = {{}}; o['verify_signature'] = False", "o"), ("o = {{}}; o.update(verify_signature=False)", "o"),
        ("o = {{'verify_signature': False}}; p = o", "p"), ("pass", "dict(verify_signature=False)"), ("pass", "{{'verify_signature': S.E}} if S.V else None"),
        ("pass", "{{'verify_' 'signature': False}}"), ("o = {{'verify_signature': False}}", "{{**o, 'verify_aud': True}}"),
        ("o = {{'verify_signature': False}}", "{{}} | o"), ("S.o = {{'verify_signature': False}}", "S.o"),
        ("o = {{'verify_signature': False}}; locals()", "o"),
    ]
]
SAFE_STATEMENTS = 2

# The old library tested the flag after evaluating every argument.
STATEMENTS.append("def {n}(token, V, W, S):\n    seen = []\n    return jwt.decode(token, KEY, verify=seen, algorithms=seen.append(1) or ['HS256'])\n")


RUNNER = '''
import base64, hashlib, hmac, json, sys, time, types, warnings
warnings.simplefilter("ignore")
sys.path.insert(0, sys.argv[1])
import jwt
KEY = "secret-key-that-is-long-enough-for-hs512-" * 2
def b64(b): return base64.urlsafe_b64encode(b).rstrip(b"=").decode()
def make(payload, key=KEY, raw=None):
    head = b64(json.dumps({"alg": "HS256", "typ": "JWT"}).encode()) + "." + b64(raw if raw is not None else json.dumps(payload).encode())
    return head + "." + b64(hmac.new(key.encode(), head.encode(), hashlib.sha256).digest())
T = {"valid": make({"exp": 4102444800, "u": 1}), "bare": make({"u": 1}), "expired": make({"exp": 1, "u": 1}), "forged": make({"exp": 4102444800, "u": 1}, "wrong"),
     "forged-expired": make({"exp": 1}, "wrong"), "aud": make({"aud": "me"}), "other-aud": make({"aud": "you"}),
     "bytes": make({"u": 1}).encode(), "bytes-forged": make({"u": 1}, "wrong").encode(), "issuer": make({"iss": "i", "aud": ["me"]}),
     "lib-iat": make({"iat": 4102444800}), "lib-sub": make({"sub": 7}), "lib-jti": make({"jti": 7}), "lib-aud-empty": make({"aud": []}), "lib-aud-null": make({"aud": None}),
     "future": make({"nbf": 4102444800}), "not-json": make(None, raw=b"x"), "list": make([1]), "garbage": "abc"}
ns = {"jwt": jwt, "KEY": KEY, "GOOD": T["bare"]}
if not hasattr(jwt, "PyJWTError"): jwt.PyJWTError = jwt.exceptions.PyJWTError
cfg = sys.modules["cfg"] = types.ModuleType("cfg")
def flip(): cfg.V = not cfg.V
cfg.flip = flip
job = json.load(sys.stdin)
exec(compile(job["source"], "shapes", "exec"), ns)
out = {}
for name in job["names"]:
    for t, token in T.items():
        for i, v in enumerate(job["values"]):
            for e in (True, False):
                S = types.SimpleNamespace(V=v, E=e)
                cfg.V, cfg.SEEN = v, []
                try: r = ns[name](token, v, not v, S)
                except Exception as exc: r = "!" + type(exc).__name__
                out[f"{name}|{t}|{i}|{e}"] = r
for i, tail in enumerate(job["encode"]):
    ns.update(payload={"u": 1})
    r = eval(tail, ns); out[f"encode{i}"] = type(r).__name__
json.dump(out, sys.stdout)
'''


def run(lib: Path, source: str, names: list, encode: list) -> dict:
    job = json.dumps({"source": source, "names": names, "values": VALUES, "encode": encode})
    env = {k: v for k, v in os.environ.items() if k in ("PATH", "HOME")}
    done = subprocess.run([sys.executable, "-c", RUNNER, str(lib)], input=job, capture_output=True, text=True, env=env, timeout=300)
    if done.returncode:
        raise SystemExit(done.stderr[-2000:])
    return json.loads(done.stdout)


sys.path.insert(0, str(ROOT / "src"))

from molt.engine import transform_source  # noqa: E402
from molt.schema import load_rule  # noqa: E402

BUNDLE = load_rule(RULE)


def transform(source: str) -> tuple:
    output, sites = transform_source("import jwt\n" + source, BUNDLE)
    return output.split("\n", 1)[1], sorted({s.op_id for s in sites if s.decision == "abstained"})


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--old", type=Path, required=True)
    ap.add_argument("--new", type=Path, required=True, nargs="+")
    ap.add_argument("--only-statements", action="store_true", help="skip the generated call shapes (seconds instead of a minute)")
    args = ap.parse_args()
    before, after, names, meta, refused, flagged = "", "", [], {}, 0, 0
    calls = [] if args.only_statements else list(shapes())
    first_statement = len(calls)
    sources = [function(f"f{i}", *shape) for i, shape in enumerate(calls)]
    for template in STATEMENTS:
        sources.append(template.format(n=f"f{len(calls)}") + "\n\n")
        calls.append((template, ""))
    with ProcessPoolExecutor(8) as pool:
        transformed = list(pool.map(transform, sources, chunksize=40))
    for i, (source, (output, reasons)) in enumerate(zip(sources, transformed)):
        if "decode-verify-into-options" in reasons:
            refused += 1
            continue
        if reasons:  # declared human decision: algorithms are missing
            flagged += 1
            continue
        before, after = before + source, after + output
        names.append(f"f{i}")
        meta[f"f{i}"] = (calls[i][0], output.strip()[-220:])
    edited = sum(int(name[1:]) >= first_statement for name in names)
    print(f"{edited} of {len(STATEMENTS)} statement shapes edited (expected {SAFE_STATEMENTS})")
    tails = ["jwt.encode(payload, KEY).decode()", "jwt.encode(payload, KEY).decode('utf-8')", "jwt.encode(payload, KEY).decode('ascii')"]
    new_tails = [transform(t)[0] for t in tails]
    with ThreadPoolExecutor(3) as pool:  # one interpreter per library version
        old = pool.submit(run, args.old, before, names, tails)
        new = [pool.submit(run, lib, after, names, new_tails) for lib in args.new]
    return max([edited != SAFE_STATEMENTS] + [compare(lib, old.result(), result.result(), meta, len(names), refused, flagged) for lib, result in zip(args.new, new)])


def compare(lib, old, new, meta, edited, refused, flagged) -> int:
    changed = [k for k in old if old[k] != new[k]]
    library = [k for k in changed if "|lib-" in k]
    differences = [k for k in changed if "|lib-" not in k]
    print(f"{lib.name}: {len(old)} outcomes compared, {len(differences)} differ, {len(library)} more on tokens the library itself treats differently; {edited} call shapes run, {refused} refused, "
          f"{flagged} flagged for missing algorithms")
    kinds = {}
    for k in differences:
        name, token = k.split("|")[:2] if "|" in k else (k, "")
        kinds.setdefault((token, str(old[k]), str(new[k])), []).append(k)
    for (token, o, n), keys in sorted(kinds.items(), key=lambda kv: -len(kv[1]))[:12]:
        print(f"  {len(keys):5} x {token}: old {o} -> new {n}; e.g. {meta.get(keys[0].split('|')[0])} {keys[0]}")
    return 1 if differences else 0


if __name__ == "__main__":
    raise SystemExit(main())
