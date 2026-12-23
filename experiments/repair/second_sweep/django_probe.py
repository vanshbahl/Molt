#!/usr/bin/env python3
"""Does Django 3.2 -> 4.2 break loudly, and can the rule language express the fixes? Synthetic snippets only, no client code.

Each case is a small module that sets `result`. It runs on both versions, then the engine applies the case's
operations and the output runs on 4.2. Both versions run on the same interpreter. The operations were written by
hand from the library's behaviour; no model was asked.

    python3 experiments/repair/second_sweep/django_probe.py --python python3.10 --work DIR   # rewrites django_probe.json

The stored result is from molt.rule.v3, before the choice of Django. `--schema molt.rule.v4` writes django_probe_v4.json.
"""
import argparse
import json
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[2] / "src"))
from molt.engine import apply_rule  # noqa: E402

OLD, NEW = "3.2.25", "4.2.16"


def rename(old, new):
    return {"op": "rename_symbol", "id": "rename", "qualified_old_name": old, "qualified_new_name": new}


def move(module, name, new_module, new_name):
    return {"op": "change_import", "id": "move", "old_module": module, "name": name, "new_module": new_module, "new_name": new_name}


def add(call, name, value, **extra):
    return {"op": "add_argument", "id": "add", "target_call": call, "arg_name": name, "value": value, **extra}


URL = move("django.conf.urls", "url", "django.urls", "re_path")
NULL = [add("django.db.models.NullBooleanField", "null", {"type": "bool", "value": True}),
        rename("django.db.models.NullBooleanField", "django.db.models.BooleanField")]
FIELD = "from django.db import models\nclass M(models.Model):\n    f = models.NullBooleanField()\n    class Meta:\n        app_label = 'x'\n"
CASES = {
    "translation alias": ([rename("django.utils.translation.ugettext_lazy", "django.utils.translation.gettext_lazy")],
                          "from django.utils.translation import ugettext_lazy as _\nresult = str(_('a'))\n"),
    "force_text": ([rename("django.utils.encoding.force_text", "django.utils.encoding.force_str")],
                   "from django.utils.encoding import force_text\nresult = force_text(b'a')\n"),
    "is_safe_url": ([rename("django.utils.http.is_safe_url", "django.utils.http.url_has_allowed_host_and_scheme")],
                    "from django.utils import http\nresult = http.is_safe_url('http://x.test/', allowed_hosts={'y.test'})\n"),
    "urlquote": ([move("django.utils.http", "urlquote", "urllib.parse", "quote")],
                 "from django.utils.http import urlquote\nresult = urlquote('a b/c')\n"),
    "url to re_path": ([URL], "from django.conf.urls import include, url\nresult = str(url(r'^a/$', print, name='n').pattern)\n"),
    "url, re_path already imported": ([URL], "from django.conf.urls import url\nfrom django.urls import re_path\n"
                                      "result = [str(f(r'^a/$', print).pattern) for f in (url, re_path)]\n"),
    "url as an attribute": ([URL], "from django.conf import urls\nresult = str(urls.url(r'^a/$', print).pattern)\n"),
    "get_random_string without length": ([add("django.utils.crypto.get_random_string", "length", {"type": "int", "value": 12},
                                              positional_parameters=["length", "allowed_chars"])],
                                         "from django.utils.crypto import get_random_string\nresult = [len(get_random_string()), len(get_random_string(5))]\n"),
    "Signal(providing_args=[...])": ([{"op": "remove_argument", "id": "drop", "target_call": "django.dispatch.Signal", "arg_name": "providing_args"}],
                                     "from django.dispatch import Signal\nresult = type(Signal(providing_args=['a'])).__name__\n"),
    "NullBooleanField, use only": (NULL, FIELD + "result = M._meta.get_field('f').null\n"),
    "NullBooleanField, with system check": (NULL, FIELD + "result = [M._meta.get_field('f').null, [e.id for e in M._meta.get_field('f').check() if e.level >= 40]]\n"),
}
RUN = """
import json, sys, warnings
warnings.simplefilter('ignore')
import django
from django.conf import settings
settings.configure(USE_I18N=False, DATABASES={'default': {'ENGINE': 'django.db.backends.sqlite3', 'NAME': ':memory:'}})
django.setup()
scope = {'__name__': 'case'}
try:
    exec(compile(open(sys.argv[1]).read(), 'case.py', 'exec'), scope)
    print(json.dumps({'ok': True, 'result': scope['result']}))
except Exception as exc:
    print(json.dumps({'ok': False, 'error': f'{type(exc).__name__}: {str(exc)[:110]}'.split(' (/')[0]}))
"""


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--python", default="python3.10", help="3.8 to 3.10: the versions both releases support")
    parser.add_argument("--work", type=Path, required=True, help="scratch directory for virtualenvs, outside the repository")
    parser.add_argument("--schema", default="molt.rule.v3", choices=["molt.rule.v3", "molt.rule.v4"])
    args = parser.parse_args()
    pythons = {}
    for version in (OLD, NEW):
        venv = args.work / f"django-{version}"
        pythons[version] = venv / "bin" / "python"
        if not pythons[version].exists():
            subprocess.run([args.python, "-m", "venv", str(venv)], check=True)
            subprocess.run([str(pythons[version]), "-m", "pip", "install", "-q", "--only-binary", ":all:", f"django=={version}"], check=True)

    def run(version, path):
        done = subprocess.run([str(pythons[version]), "-c", RUN, str(path)], capture_output=True, text=True, timeout=60, check=True)
        return json.loads(done.stdout)

    rows = []
    for i, (name, (operations, source)) in enumerate(CASES.items()):
        repo = args.work / f"case{i}"
        repo.mkdir(exist_ok=True)
        path = repo / "mod.py"
        path.write_text(source)
        before = {v: run(v, path) for v in (OLD, NEW)}
        rule = {"schema_version": args.schema, "bundle_id": "django-probe", "bundle_version": "0.1.0",
                "applies_to": {"library": "Django", "import_module": "django", "old_version_range": ">=3.2,<4.0", "new_version_range": ">=4.2,<5.0"},
                "operations": operations}
        applied = apply_rule(rule, repo)
        if applied.rule_errors:
            raise SystemExit(f"{name}: {applied.rule_errors}")
        if applied.diff:
            subprocess.run(["git", "apply", "-"], input=applied.diff, text=True, cwd=repo, check=True)
        after = run(NEW, path)
        rows.append({"case": name, "old_version": before[OLD], "new_version": before[NEW],
                     "sites": {k: applied.summary[k] for k in ("changed", "abstained")}, "migrated_on_new_version": after,
                     "breaks": before[OLD] != before[NEW], "fixed_by_rule": after == before[OLD] and before[OLD] != before[NEW]})
        print(json.dumps(rows[-1]))
    interpreter = subprocess.run([args.python, "-V"], capture_output=True, text=True, check=True).stdout.strip()
    name = "django_probe.json" if args.schema == "molt.rule.v3" else "django_probe_v4.json"
    (HERE / name).write_text(json.dumps({"note": "Synthetic snippets. No client repository and no model.", "old": OLD, "new": NEW,
                                                        "interpreter": interpreter, "cases": rows}, indent=2) + "\n")


if __name__ == "__main__":
    main()
