"""The Phase 2 fixture matrix (DOCS/ROADMAP.md): one row per situation.

Every row states an exact expected output, a documented abstention, or both.
"No abstention listed and no change" means the code is *not a candidate*.
The whole matrix is then re-run for idempotence, determinism and, as one
repository, for a diff that ``git apply`` reproduces byte for byte.

All sources are synthetic. The library ``lib`` does not exist; nothing here
is evidence about a real migration.
"""

import subprocess
import sys
from dataclasses import dataclass
from typing import Optional

import pytest

from molt.engine import apply_rule, diff_bytes, transform_source
from molt.parser import parse_source
from molt.schema import parse_rule


V3_ONLY = ("move_flag_into_dict", "remove_result_method")


def bundle(*operations):
    return parse_rule(envelope(*operations))


def envelope(*operations):
    return {
        "schema_version": "molt.rule.v3" if any(op["op"] in V3_ONLY for op in operations) else "molt.rule.v2", "bundle_id": "matrix", "bundle_version": "0.1.0",
        "applies_to": {"library": "lib", "old_version_range": "<2.0", "new_version_range": ">=2.0"},
        "operations": list(operations),
    }


OPERATIONS = {
    "rename": [{"op": "rename_symbol", "id": "rename", "qualified_old_name": "lib.Old", "qualified_new_name": "lib.New"}],
    "rename-in-submodule": [{"op": "rename_symbol", "id": "rename", "qualified_old_name": "lib.sub.Old",
                             "qualified_new_name": "lib.sub.New"}],
    "move": [{"op": "replace_call", "id": "move", "target_call": "lib.call", "trigger_keyword": "flag", "argument_edits": [
        {"kind": "move_keyword_into_dict", "keyword": "flag", "dict_keyword": "options", "dict_key": "check"}]}],
    "remove": [{"op": "remove_argument", "id": "remove", "target_call": "lib.call", "arg_name": "flag"}],
    "add": [{"op": "add_argument", "id": "add", "target_call": "lib.call", "arg_name": "mode",
             "value": {"type": "str", "value": "x"}}],
    "import": [{"op": "change_import", "id": "import", "old_module": "lib", "new_module": "newlib.core", "name": "Thing"}],
    "import-rename": [{"op": "change_import", "id": "import", "old_module": "lib", "new_module": "newlib",
                       "name": "Thing", "new_name": "Gadget"}],
    "same-module": [{"op": "change_import", "id": "import", "old_module": "lib", "new_module": "lib",
                     "name": "Thing", "new_name": "Gadget"}],
    "abstain": [{"op": "abstain", "id": "human", "target_call": "lib.call", "when_keyword_absent": "algorithms",
                 "reason": "a human must choose"}],
    "flag": [{"op": "move_flag_into_dict", "id": "flag", "target_call": "lib.call", "keyword": "verify",
              "positional_parameters": ["a", "key", "verify", "algs", "options"], "dict_keyword": "options", "dict_key": "check"}],
    "result": [{"op": "remove_result_method", "id": "result", "target_call": "lib.make", "method": "decode",
                "allowed_arguments": ["utf-8", "ascii"]}],
}
OPERATIONS["bundle"] = [OPERATIONS[k][0] for k in ("rename", "import-rename", "move", "abstain")]
RULES = {name: bundle(*ops) for name, ops in OPERATIONS.items()}


@dataclass(frozen=True)
class Case:
    id: str
    category: str
    rule: str
    before: object  # str or bytes
    after: object = None  # None: the file must stay byte-identical
    abstentions: tuple = ()  # ((line, reason fragment), ...)
    path: str = "mod.py"
    flagged_on_rerun: int = 0  # new abstentions when the migrated output is scanned again

    @property
    def source(self) -> bytes:
        return self.before.encode("utf-8") if isinstance(self.before, str) else self.before

    @property
    def expected(self) -> bytes:
        if self.after is None:
            return self.source
        return self.after.encode("utf-8") if isinstance(self.after, str) else self.after


CASES = [
    # --- import aliases ----------------------------------------------------
    Case("module-alias", "import aliases", "rename", "import lib as l\nl.Old\n", "import lib as l\nl.New\n"),
    Case("name-alias-kept", "import aliases", "rename", "from lib import Old as O\nO()\n", "from lib import New as O\nO()\n"),
    Case("callee-alias", "import aliases", "move", "from lib import call as c\nc(flag=x)\n",
         'from lib import call as c\nc(options={"check": x})\n'),
    Case("import-alias-kept", "import aliases", "import", "from lib import Thing as T\nT()\n",
         "from newlib.core import Thing as T\nT()\n"),
    Case("import-alias-kept-new-name", "import aliases", "import-rename", "from lib import Thing as T\nT()\n",
         "from newlib import Gadget as T\nT()\n"),
    # --- dotted imports ----------------------------------------------------
    Case("submodule-import", "dotted imports", "rename", "import lib.sub\nlib.Old\nlib.sub.Old\n", "import lib.sub\nlib.New\nlib.sub.Old\n"),
    Case("other-submodule", "dotted imports", "import", "from lib.sub import Thing\n"),
    Case("module-attribute-use", "dotted imports", "import", "import lib\n\n\nclass S(lib.Thing):\n    pass\n",
         abstentions=((4, "attribute use of lib.Thing"),)),
    Case("module-alias-attribute-use", "dotted imports", "import", "import lib as l\nx = l.Thing()\ny = l.Thing.z\n",
         abstentions=((2, "attribute use"), (3, "attribute use"))),
    # --- plain from-imports: splitting --------------------------------------
    Case("sole-name", "splitting", "import", "from lib import Thing\nThing()\n", "from newlib.core import Thing\nThing()\n"),
    Case("last-of-many", "splitting", "import", "from lib import A, B, Thing  # noqa\n",
         "from lib import A, B  # noqa\nfrom newlib.core import Thing\n"),
    Case("first-of-many", "splitting", "import", "from lib import Thing, A as a\n", "from lib import A as a\nfrom newlib.core import Thing\n"),
    Case("middle-of-many-renamed", "splitting", "import-rename", "from lib import A, Thing, B\nThing(A, B)\n",
         "from lib import A, B\nfrom newlib import Gadget\nGadget(A, B)\n"),
    Case("imported-under-two-names", "splitting", "import", "from lib import Thing as T, A, Thing as U\n",
         "from lib import A\nfrom newlib.core import Thing as T, Thing as U\n"),
    Case("existing-new-import-not-merged", "splitting", "import",
         "from newlib.core import Other\nfrom lib import A, Thing\n",
         "from newlib.core import Other\nfrom lib import A\nfrom newlib.core import Thing\n"),
    Case("same-module-rename-in-place", "splitting", "same-module", "from lib import A, Thing\nThing()\n",
         "from lib import A, Gadget\nGadget()\n"),
    Case("no-final-newline", "splitting", "import", "from lib import A, Thing", "from lib import A\nfrom newlib.core import Thing"),
    # --- multiline formatting -----------------------------------------------
    Case("parenthesised-import", "multiline formatting", "import",
         "from lib import (\n    A,\n    Thing,\n    B,\n)\n", "from lib import (\n    A,\n    B,\n)\nfrom newlib.core import Thing\n"),
    Case("parenthesised-last-no-comma", "multiline formatting", "import",
         "from lib import (\n    A,\n    Thing\n)\n", "from lib import (\n    A\n)\nfrom newlib.core import Thing\n"),
    Case("parenthesised-sole", "multiline formatting", "import",
         "from lib import (\n    Thing,  # why\n)\n", "from newlib.core import (\n    Thing,  # why\n)\n"),
    Case("backslash-import", "multiline formatting", "import",
         "from lib import A, \\\n    Thing, B\n", "from lib import A, \\\n    B\nfrom newlib.core import Thing\n"),
    Case("semicolon-import", "multiline formatting", "import",
         "import os; from lib import A, Thing; x = 1  # c\n",
         "import os; from lib import A; from newlib.core import Thing; x = 1  # c\n"),
    Case("one-line-suite", "multiline formatting", "import",
         "def f(): from lib import A, Thing\n", "def f(): from lib import A; from newlib.core import Thing\n"),
    Case("multiline-call-merge", "multiline formatting", "move",
         "import lib\nlib.call(\n    t,\n    flag=False,\n    options={\n        'a': 1,\n    },\n)\n",
         "import lib\nlib.call(\n    t,\n    options={\n        'a': 1,\n        'check': False,\n    },\n)\n"),
    Case("multiline-call-append", "multiline formatting", "add",
         "import lib\nlib.call(\n    a,\n    b\n)\n", 'import lib\nlib.call(\n    a,\n    b,\n    mode="x"\n)\n'),
    Case("multiline-single-argument-append", "multiline formatting", "add",
         "import lib\nlib.call(\n    a,\n)\n", 'import lib\nlib.call(\n    a,\n    mode="x",\n)\n'),
    # --- comments ------------------------------------------------------------
    Case("import-comments-follow-the-name", "comments", "import",
         "# head\nfrom lib import (  # open\n    A,  # a\n    # about thing\n    Thing,  # thing\n    # about b\n    B,\n)  # close\n",
         "# head\nfrom lib import (  # open\n    A,  # a\n    # about b\n    B,\n)  # close\n"
         "# about thing\nfrom newlib.core import Thing  # thing\n"),
    Case("import-comment-shared-line-stays", "comments", "import",
         "from lib import (\n    A, Thing,  # both\n    B)\n", "from lib import (\n    A,  # both\n    B)\nfrom newlib.core import Thing\n"),
    Case("semicolon-comment-has-no-home", "comments", "import",
         "x = 1; from lib import (\n    A,\n    Thing,  # why\n)\n", abstentions=((3, "nowhere to go"),)),
    Case("append-keeps-comments-on-their-lines", "comments", "add",
         "import lib\nlib.call(\n    a,  # first\n    b,  # second\n)\n",
         'import lib\nlib.call(\n    a,  # first\n    b,  # second\n    mode="x",\n)\n'),
    Case("append-after-uncommaed-comment", "comments", "add",
         "import lib\nlib.call(\n    a,  # first\n    b  # second\n)\n",
         'import lib\nlib.call(\n    a,  # first\n    b,  # second\n    mode="x"\n)\n'),
    Case("dict-comments-stay", "comments", "move",
         "import lib\nlib.call(options={\n    'a': 1,  # one\n    'b': 2,  # two\n}, flag=True)\n",
         "import lib\nlib.call(options={\n    'a': 1,  # one\n    'b': 2,  # two\n    'check': True,\n})\n"),
    Case("comment-above-next-argument-stays", "comments", "remove",
         "import lib\nlib.call(\n    flag=1,  # goes with flag\n    # about b\n    b=2,\n)\n",
         "import lib\nlib.call(\n    # about b\n    b=2,\n)\n"),
    # --- local shadowing -----------------------------------------------------
    Case("parameter-shadows-module", "local shadowing", "bundle", "import lib\n\n\ndef f(lib):\n    return lib.call(flag=1), lib.Old, lib.Thing\n"),
    Case("local-definition-shadows", "local shadowing", "move", "import lib\n\n\ndef call(flag):\n    return flag\n\n\ncall(flag=1)\n"),
    Case("rebound-module", "local shadowing", "rename", "import lib\nlib = wrap(lib)\nlib.Old\n", abstentions=((3, "ambiguous"),)),
    Case("rebound-import", "local shadowing", "import", "from lib import Thing\nThing = trace(Thing)\n", abstentions=((1, "bound 2 times"),)),
    Case("class-named-like-import", "local shadowing", "import", "from lib import A\n\n\nclass Thing:\n    pass\n"),
    Case("parameter-assigned-again", "local shadowing", "rename",
         "from lib import Old\n\n\ndef f(Old, c):\n    if Old is None:\n        Old = Old.where(c)\n    return Old\n\n\nOld()\n",
         "from lib import New\n\n\ndef f(Old, c):\n    if Old is None:\n        Old = Old.where(c)\n    return Old\n\n\nNew()\n"),
    Case("local-assigned-twice", "local shadowing", "import-rename",
         "from lib import Thing\n\n\ndef f():\n    Thing = 1\n    Thing = Thing + 1\n    return Thing, lambda: Thing\n",
         "from newlib import Gadget\n\n\ndef f():\n    Thing = 1\n    Thing = Thing + 1\n    return Thing, lambda: Thing\n"),
    Case("callee-parameter-assigned-again", "local shadowing", "move",
         "from lib import call\n\n\ndef f(call):\n    call = call(flag=1)\n    return call\n"),
    Case("callee-rebound-later", "local shadowing", "move", "from lib import call\ncall(flag=1)\ncall = trace(call)\n",
         abstentions=((2, "ambiguous"),)),
    Case("dotted-import-parameter", "local shadowing", "rename-in-submodule",
         "import lib.sub\n\n\ndef f(lib):\n    return lib.sub.Old\n\n\nlib.sub.Old\n",
         "import lib.sub\n\n\ndef f(lib):\n    return lib.sub.Old\n\n\nlib.sub.New\n"),
    Case("match-captures-are-locals", "local shadowing", "bundle",
         "import lib\n\n\ndef f(x):\n    match x:\n        case {'k': lib}:\n            return lib.call(flag=1)\n"
         "        case [*lib] | {**lib} | (int() as lib):\n            return lib.Old\n"),
    Case("match-capture-rebinds-module-name", "local shadowing", "rename",
         "import lib\nmatch x:\n    case {**lib}:\n        pass\nlib.Old\n", abstentions=((5, "ambiguous"),)),
    Case("match-capture-and-keyword-are-not-reads", "local shadowing", "rename",
         "from lib import Old\n\n\ndef f(x):\n    match x:\n        case P(Old=1):\n            return Old\n\n\n"
         "def g(x):\n    match x:\n        case Old:\n            return Old\n",
         "from lib import New\n\n\ndef f(x):\n    match x:\n        case P(Old=1):\n            return New\n\n\n"
         "def g(x):\n    match x:\n        case Old:\n            return Old\n"),
    Case("walrus-in-comprehension-is-local", "local shadowing", "move",
         "import lib\n\n\ndef f(xs):\n    [lib := x for x in xs]\n    return lib.call(flag=1)\n"),
    Case("walrus-in-comprehension-rebinds-module-name", "local shadowing", "rename",
         "import lib\n[[lib := y for y in x] for x in xs]\nlib.Old\n", abstentions=((3, "ambiguous"),)),
    Case("capture-under-global-statement", "local shadowing", "import-rename",
         "from lib import Thing\n\n\ndef f(x):\n    global Thing\n    match x:\n        case Thing:\n            pass\n",
         abstentions=((1, "bound 2 times"),)),
    Case("class-body-reads-then-binds", "local shadowing", "rename", "from lib import Old\n\n\nclass E:\n    Old = Old\n",
         "from lib import New\n\n\nclass E:\n    Old = New\n"),
    Case("class-body-may-bind", "local shadowing", "rename",
         "from lib import Old\n\n\nclass E:\n    if c:\n        Old = 1\n    x = Old\n", abstentions=((1, "class body"),)),
    # --- f-strings: the output must also parse before Python 3.12 --------------
    Case("double-quoted-f-string", "f-strings", "move", 'import lib\nf"{lib.call(flag=1)}"\n',
         "import lib\nf\"{lib.call(options={'check': 1})}\"\n"),
    Case("single-quoted-f-string", "f-strings", "move", "import lib\nf'{lib.call(flag=1)}'\n",
         "import lib\nf'{lib.call(options={\"check\": 1})}'\n"),
    Case("triple-quoted-f-string", "f-strings", "move", 'import lib\nf"""{lib.call(flag=1)}"""\n',
         'import lib\nf"""{lib.call(options={"check": 1})}"""\n'),
    Case("f-string-merge", "f-strings", "move", "import lib\nf\"{lib.call(flag=1, options={'a': 2})}\"\n",
         "import lib\nf\"{lib.call(options={'a': 2, 'check': 1})}\"\n"),
    Case("f-string-format-spec", "f-strings", "add", 'import lib\nf"{x:{lib.call()}}"\n', "import lib\nf\"{x:{lib.call(mode='x')}}\"\n"),
    Case("f-string-uses-both-quotes", "f-strings", "move", "import lib\nf\"{f'{lib.call(flag=1)}'}\"\n",
         abstentions=((2, "inside an f-string"),)),
    Case("f-string-as-argument", "f-strings", "move", 'import lib\nlib.call(f"{x}", flag=1)\n',
         'import lib\nlib.call(f"{x}", options={"check": 1})\n'),
    # --- conditional imports --------------------------------------------------
    Case("fallback-none", "conditional imports", "rename",
         "try:\n    import lib\nexcept ImportError:\n    lib = None\nlib.Old\n", abstentions=((5, "ambiguous"),)),
    Case("import-try-both", "conditional imports", "import",
         "try:\n    from newlib.core import Thing\nexcept ImportError:\n    from lib import Thing\n", abstentions=((4, "conditional"),)),
    Case("import-under-if", "conditional imports", "import", "if OLD:\n    from lib import Thing\n", abstentions=((2, "conditional"),)),
    Case("import-under-with", "conditional imports", "import",
         "with suppress(ImportError):\n    from lib import A, Thing\n", abstentions=((2, "conditional"),)),
    Case("conditional-inside-function", "conditional imports", "import",
         "def f(old):\n    if old:\n        from lib import Thing\n    return 1\n", abstentions=((3, "conditional"),)),
    Case("duplicate-import", "conditional imports", "import",
         "from lib import Thing\nfrom lib import Thing\n", abstentions=((1, "bound 2 times"), (2, "bound 2 times"))),
    Case("declared-abstention-on-ambiguous-callee", "conditional imports", "abstain",
         "try:\n    import lib\nexcept ImportError:\n    import fake as lib\nlib.call(1)\n", abstentions=((5, "a human must choose"),)),
    # --- function-local imports ------------------------------------------------
    Case("local-import", "function-local imports", "import",
         "def f():\n    from lib import A, Thing\n    return Thing(A)\n",
         "def f():\n    from lib import A\n    from newlib.core import Thing\n    return Thing(A)\n"),
    Case("local-import-renamed-in-closure", "function-local imports", "import-rename",
         "def f():\n    from lib import Thing\n\n    def g():\n        return Thing()\n    return f'{Thing}', g\n",
         "def f():\n    from newlib import Gadget\n\n    def g():\n        return Gadget()\n    return f'{Gadget}', g\n"),
    Case("local-import-global-statement", "function-local imports", "import",
         "def f():\n    global Thing\n    from lib import Thing\n", abstentions=((3, "bound 0 times"),)),
    Case("local-rename", "function-local imports", "rename", "def f():\n    from lib import Old\n    raise Old\n\n\nOld = 1\n",
         "def f():\n    from lib import New\n    raise New\n\n\nOld = 1\n"),
    # --- relative imports and re-exports -----------------------------------------
    Case("relative-lookalike-rename", "relative imports/re-exports", "rename", "from .lib import Old\nraise Old\n"),
    Case("relative-same-tail", "relative imports/re-exports", "import", "from .lib import Thing\n", abstentions=((1, "relative import"),)),
    Case("relative-inside-the-library", "relative imports/re-exports", "import", "from . import Thing\n",
         abstentions=((1, "relative import"),), path="lib/api.py"),
    Case("relative-unrelated", "relative imports/re-exports", "import", "import lib\nfrom .things import Thing\nfrom . import Thing as T\n"),
    Case("dunder-all-name-unchanged", "relative imports/re-exports", "import", 'from lib import Thing\n__all__ = ["Thing"]\n',
         'from newlib.core import Thing\n__all__ = ["Thing"]\n'),
    Case("dunder-all-name-changes", "relative imports/re-exports", "import-rename", 'from lib import Thing\n__all__ = ["Thing"]\n',
         abstentions=((1, "string literal"),)),
    Case("init-reexport-name-unchanged", "relative imports/re-exports", "import", "from lib import Thing\n",
         "from newlib.core import Thing\n", path="pkg/__init__.py"),
    Case("init-reexport-name-changes", "relative imports/re-exports", "import-rename", "from lib import Thing\n",
         abstentions=((1, "re-export"),), path="pkg/__init__.py"),
    Case("class-attribute-import", "relative imports/re-exports", "rename", "class A:\n    from lib import Old\n",
         abstentions=((2, "class attribute"),)),
    # --- star imports ---------------------------------------------------------------
    Case("star-rename", "star imports", "rename", "from lib import *\nraise Old\n", abstentions=((2, "import *"),)),
    Case("star-call", "star imports", "move", "from lib import *\ncall(flag=1)\n", abstentions=((2, "star import"),)),
    Case("star-declared-abstention", "star imports", "abstain", "from lib import *\ncall(1)\n", abstentions=((2, "star import"),)),
    Case("star-import-used", "star imports", "import", "from lib import *\n\n\nclass S(Thing):\n    Thing.Thing\n",
         abstentions=((4, "import *"), (5, "import *"))),
    Case("star-import-reexported", "star imports", "import", 'from lib import *\n__all__ = ["Thing"]\n', abstentions=((1, "re-export"),)),
    Case("star-import-may-rebind", "star imports", "import", "from lib import Thing\nfrom lib import *\n", abstentions=((1, "may rebind"),)),
    Case("star-import-unused", "star imports", "import", "from lib import *\nx = f(Thing=1).Thing\n"),
    # --- unrelated same-named calls, receiver ambiguity ---------------------------------
    Case("same-name-elsewhere", "unrelated same-named calls", "bundle",
         "import lib\nimport other\nfrom other import Thing\nother.call(flag=1)\nother.Old\nThing()\n'lib.call(flag=1)'\n"),
    Case("method-of-unknown-object", "receiver ambiguity", "move", "import lib\nclient.call(flag=1)\nself.lib.call(flag=1)\n"),
    Case("receiver-is-a-call-result", "receiver ambiguity", "move", "import lib\nlib().call(flag=1)\nlib[0].call(flag=1)\n",
         abstentions=((2, "receiver is unknown"), (3, "receiver is unknown"))),
    Case("function-passed-as-value", "receiver ambiguity", "move",
         "import lib\nfrom functools import partial\npartial(lib.call, flag=1)\n", abstentions=((3, "passed as a value"),)),
    Case("dynamic-lookup", "receiver ambiguity", "rename", "import lib\ngetattr(lib, 'Old', None)\ngetattr(other, 'Old')\n",
         abstentions=((2, "looked up by string"),)),
    Case("string-annotation", "receiver ambiguity", "import", "import lib\n\n\ndef f(x: 'list[lib.Thing]'):\n    pass\n",
         abstentions=((4, "string annotation"),)),
    Case("store-context", "receiver ambiguity", "rename", "import lib\nlib.Old = 1\ndel lib.Old\n",
         abstentions=((2, "assigned or deleted"), (3, "assigned or deleted"))),
    # --- name collisions ------------------------------------------------------------------
    Case("new-name-taken", "name collisions", "import-rename", "from lib import Thing\nGadget = Thing\n", abstentions=((1, "already used"),)),
    Case("new-name-taken-rename", "name collisions", "rename", "from lib import Old\nNew = Old\n", abstentions=((1, "already used"),)),
    # --- positional/keyword arguments, *args/**kwargs ---------------------------------------
    Case("positional-untouched", "positional/keyword arguments", "move", "import lib\nlib.call(a, False)\nlib.call(a, flag=False)\n",
         'import lib\nlib.call(a, False)\nlib.call(a, options={"check": False})\n'),
    Case("add-to-empty-call", "positional/keyword arguments", "add", "import lib\nlib.call()\n", 'import lib\nlib.call(mode="x")\n'),
    Case("add-after-bare-generator", "positional/keyword arguments", "add", "import lib\nlib.call(a for a in b)\n",
         'import lib\nlib.call((a for a in b), mode="x")\n'),
    Case("double-star-hides-keywords", "*args/**kwargs", "move", "import lib\nlib.call(a, **kw)\nlib.call(a, flag=1, **kw)\n",
         abstentions=((2, "**kwargs"), (3, "**kwargs"))),
    Case("star-args-may-pass-options", "*args/**kwargs", "move", "import lib\nlib.call(*a, flag=1)\n", abstentions=((2, "*args"),)),
    Case("star-args-merge-is-safe", "*args/**kwargs", "move", "import lib\nlib.call(*a, flag=1, options={})\n",
         'import lib\nlib.call(*a, options={"check": 1})\n'),
    Case("star-args-add", "*args/**kwargs", "add", "import lib\nlib.call(*a)\n", abstentions=((2, "*args"),)),
    Case("star-args-remove", "*args/**kwargs", "remove", "import lib\nlib.call(*a, flag=1)\n", "import lib\nlib.call(*a)\n"),
    # --- evaluation order ---------------------------------------------------------------------
    Case("constant-crosses-effects-rightwards", "evaluation order", "move", "import lib\nlib.call(flag=True, k=g(), options={})\n",
         'import lib\nlib.call(k=g(), options={"check": True})\n'),
    Case("constant-crosses-effects-leftwards", "evaluation order", "move", "import lib\nlib.call(options={}, k=g(), flag=-1)\n",
         'import lib\nlib.call(options={"check": -1}, k=g())\n'),
    Case("variable-crosses-effects-rightwards", "evaluation order", "move", "import lib\nlib.call(flag=v, k=(v := 2), options={})\n",
         abstentions=((2, "evaluation order"),)),
    Case("variable-crosses-effects-leftwards", "evaluation order", "move", "import lib\nlib.call(options={}, k=g(), flag=v)\n",
         abstentions=((2, "evaluation order"),)),
    Case("variable-crosses-effects-in-the-dict", "evaluation order", "move", "import lib\nlib.call(flag=v, options={'a': g()})\n",
         abstentions=((2, "evaluation order"),)),
    Case("variable-lands-after-effects-in-the-dict", "evaluation order", "move", "import lib\nlib.call(options={'a': g()}, flag=v)\n",
         "import lib\nlib.call(options={'a': g(), 'check': v})\n"),
    Case("variable-crosses-inert-arguments", "evaluation order", "move", "import lib\nlib.call(flag=v, k=[w, 'a'], options={'a': w})\n",
         "import lib\nlib.call(k=[w, 'a'], options={'a': w, 'check': v})\n"),
    Case("effects-stay-in-place", "evaluation order", "move", "import lib\nlib.call(g(), flag=g(), k=g())\n",
         'import lib\nlib.call(g(), options={"check": g()}, k=g())\n'),
    # --- already-migrated code --------------------------------------------------------------------
    Case("already-migrated", "already-migrated code", "bundle",
         'import lib\nfrom newlib import Gadget\nlib.New\nlib.call(options={"check": 1}, algorithms=[])\n'),
    # --- encoding and newlines ---------------------------------------------------------------------
    Case("crlf", "encoding/newlines", "import", b"import os\r\nfrom lib import A, Thing\r\nx = 1\r\n",
         b"import os\r\nfrom lib import A\r\nfrom newlib.core import Thing\r\nx = 1\r\n"),
    Case("crlf-multiline-call", "encoding/newlines", "add", b"import lib\r\nlib.call(\r\n    a,\r\n)\r\n",
         b'import lib\r\nlib.call(\r\n    a,\r\n    mode="x",\r\n)\r\n'),
    Case("mixed-newlines", "encoding/newlines", "rename", b"import lib\r\nx = 1\nlib.Old\r\n", b"import lib\r\nx = 1\nlib.New\r\n"),
    Case("utf8-bom", "encoding/newlines", "rename", b"\xef\xbb\xbfimport lib\nlib.Old\n", b"\xef\xbb\xbfimport lib\nlib.New\n"),
    Case("bom-first-statement-replaced", "encoding/newlines", "import", b"\xef\xbb\xbffrom lib import Thing\r\n",
         b"\xef\xbb\xbffrom newlib.core import Thing\r\n"),
    Case("latin-1-cookie", "encoding/newlines", "rename", b"# -*- coding: latin-1 -*-\nimport lib\nx = '\xe9\xff'\nlib.Old\n",
         b"# -*- coding: latin-1 -*-\nimport lib\nx = '\xe9\xff'\nlib.New\n"),
    Case("unicode-line-separators-in-strings", "encoding/newlines", "rename", "import lib\nx = 'a\u2028b\x85c'\nlib.Old\n",
         "import lib\nx = 'a\u2028b\x85c'\nlib.New\n"),
    Case("last-line-without-newline", "encoding/newlines", "rename", "import lib\nx = 1\nlib.Old", "import lib\nx = 1\nlib.New"),
    Case("form-feed-line", "encoding/newlines", "rename", "import lib\n\x0c\nlib.Old\n", "import lib\n\x0c\nlib.New\n"),
    Case("form-feed-libcst-would-drop", "encoding/newlines", "rename", "import lib\n\x0clib.Old\n", abstentions=((2, "round-trip"),)),
    Case("form-feed-without-sites", "encoding/newlines", "rename", "import lib\n\x0clib.New\n"),
    # --- interacting operations ----------------------------------------------------------------------
    Case("four-operations-one-file", "interacting operations", "bundle",
         "import lib\nfrom lib import Old, Thing, call\n\ntry:\n    call(Thing(), flag=lib.Old, algorithms=[])\nexcept Old:\n    lib.call(1)\n",
         'import lib\nfrom lib import New, call\nfrom newlib import Gadget\n\ntry:\n    call(Gadget(), options={"check": lib.New}, algorithms=[])\n'
         "except New:\n    lib.call(1)\n", abstentions=((8, "a human must choose"),)),
    Case("nested-calls", "interacting operations", "move", "import lib\nlib.call(lib.call(flag=1), flag=2)\n",
         'import lib\nlib.call(lib.call(options={"check": 1}), options={"check": 2})\n'),
    # --- flags that move into a dict ----------------------------------------
    Case("flag-false-positional", "flags", "flag", "import lib\nlib.call(t, None, False)\n",
         'import lib\nlib.call(t, None, options={"check": False})\n', flagged_on_rerun=1),
    Case("flag-false-keyword-alias", "flags", "flag", "from lib import call as c\nc(t, verify=False)\n",
         'from lib import call as c\nc(t, options={"check": False})\n', flagged_on_rerun=1),
    Case("flag-true-names-later-positionals", "flags", "flag", "import lib\nlib.call(t, k, True, A)\n", "import lib\nlib.call(t, k, algs=A)\n"),
    Case("flag-expression-without-options", "flags", "flag", "import lib\nlib.call(t, k, f(), g())\n",
         'import lib\nlib.call(t, k, options=None if f() else {"check": False}, algs=g())\n', flagged_on_rerun=1),
    Case("flag-expression-with-dict", "flags", "flag", "import lib\nlib.call(t, k, s.V, options={'exp': s.E}, x=1)\n",
         "import lib\nlib.call(t, k, options={'exp': s.E} if s.V else {'check': False}, x=1)\n", flagged_on_rerun=1),
    Case("flag-conditional-gets-parentheses", "flags", "flag", "import lib\nlib.call(t, verify=a if b else c)\n",
         'import lib\nlib.call(t, options=None if (a if b else c) else {"check": False})\n', flagged_on_rerun=1),
    Case("flag-local-options", "flags", "flag", "import lib\n\ndef f(t):\n    o = {'exp': 1}\n    return lib.call(t, k, s.V, options=o)\n",
         "import lib\n\ndef f(t):\n    o = {'exp': 1}\n    return lib.call(t, k, options=o if s.V else {\"check\": False})\n", flagged_on_rerun=1),
    Case("flag-in-fstring", "flags", "flag", "import lib\nx = f\"{lib.call(t, verify=False)}\"\n",
         "import lib\nx = f\"{lib.call(t, options={'check': False})}\"\n", flagged_on_rerun=1),
    Case("flag-already-new-signature", "flags", "flag", "import lib\nlib.call(t, k, ['X'])\nlib.call(t, k, options={'exp': 1})\n"),
    Case("flag-other-callee", "flags", "flag", "import lib\nlib.other(t, k, False)\ncall(t, k, False)\n"),
    Case("flag-dict-sets-key", "flags", "flag", "import lib\nlib.call(t, verify=True, options={'check': False})\nlib.call(t, options={'check': x})\n",
         abstentions=((2, "already sets 'check'"), (3, "may set 'check' to a false value"))),
    Case("flag-false-with-options", "flags", "flag", "import lib\nlib.call(t, verify=False, options={'exp': True})\n",
         abstentions=((2, "ignore options"),)),
    Case("flag-opaque-options", "flags", "flag", "import lib\nlib.call(t, k, V, options=o)\nlib.call(t, k, True, options=s.o)\n",
         abstentions=((2, "not a dict literal"), (3, "not a dict literal"))),
    Case("flag-local-options-changed", "flags", "flag",
         "import lib\n\ndef f(t):\n    o = {}\n    o['check'] = 0\n    lib.call(t, k, V, options=o)\n\ndef g(t, o={}):\n    lib.call(t, k, V, options=o)\n"
         "\ndef h(t):\n    o = {}\n    if t:\n        o = x\n    lib.call(t, k, V, options=o)\n",
         abstentions=((6, "not a dict literal"), (9, "not a dict literal"), (15, "not a dict literal"))),
    Case("flag-apart-from-options", "flags", "flag", "import lib\nlib.call(t, verify=s.V, x=1, options={})\nlib.call(t, options={}, verify=s.V)\n",
         abstentions=((2, "evaluation order"), (3, "evaluation order"))),
    Case("flag-options-with-call", "flags", "flag", "import lib\nlib.call(t, verify=V, options={'exp': f()})\n",
         abstentions=((2, "no longer run"),)),
    Case("flag-odd-constant", "flags", "flag", "import lib\nlib.call(t, k, 0)\n", abstentions=((2, "constant other than"),)),
    Case("flag-unpacking", "flags", "flag", "import lib\nlib.call(*a)\nlib.call(t, **k)\n",
         abstentions=((2, "unpacking"), (3, "unpacking"))),
    Case("flag-partial-and-star", "flags", "flag", "from functools import partial\nimport lib\npartial(lib.call, verify=False)\n",
         abstentions=((3, "passed as a value"),)),
    Case("flag-star-import", "flags", "flag", "from lib import *\ncall(t, verify=False)\n", abstentions=((2, "star import"),)),
    # Found by review: each of these was once edited and accepted a bad token, or was missed.
    Case("flag-expression-with-key-true", "flags", "flag", "import lib\nlib.call(t, verify=V, options={'check': True})\nlib.call(t, verify=True, options={'check': True})\n",
         "import lib\nlib.call(t, verify=V, options={'check': True})\nlib.call(t, options={'check': True})\n", abstentions=((2, "already sets 'check'"),)),
    Case("flag-loop-changes-flag", "flags", "flag", "import lib\n\ndef f(ts):\n    o = {'a': 1}\n    for t, v in ts:\n        lib.call(t, k, v, options=o)\n",
         abstentions=((6, "not a dict literal"),)),
    Case("flag-loop-attribute-may-change", "flags", "flag",
         "import lib\nimport cfg\n\ndef f(ts, s):\n    o = {'a': 1}\n    for t in ts:\n        lib.call(t, k, s.V, options=o)\n"
         "\ndef g(ts):\n    o = {'a': 1}\n    while ts:\n        lib.call(ts, k, cfg.W, options=o)\n        cfg.W = 0\n",
         abstentions=((7, "not a dict literal"), (12, "not a dict literal"))),
    Case("flag-loop-same-flag", "flags", "flag",
         "import lib\nimport cfg\nfrom cfg import W\n\ndef f(ts):\n    o = {'a': 1}\n    for t in ts:\n        lib.call(t, k, not W, options=o)\n"
         "\ndef g(ts):\n    o = {'a': 1}\n    for t in ts:\n        lib.call(t, k, cfg.V, options=o)\n",
         "import lib\nimport cfg\nfrom cfg import W\n\ndef f(ts):\n    o = {'a': 1}\n    for t in ts:\n        lib.call(t, k, options=o if not W else {\"check\": False})\n"
         "\ndef g(ts):\n    o = {'a': 1}\n    for t in ts:\n        lib.call(t, k, options=o if cfg.V else {\"check\": False})\n", flagged_on_rerun=2),
    Case("flag-loop-local-flag", "flags", "flag",  # a list that grows, a global set elsewhere, a generator's outer variable
         "import lib\n\ndef f(ts):\n    seen = []\n    o = {'a': 1}\n    for t in ts:\n        seen.append(lib.call(t, k, not seen, options=o))\n"
         "\ndef put(x):\n    global V\n    V = x\n\ndef g(ts):\n    o = {'a': 1}\n    for t in ts:\n        put(t)\n        lib.call(t, k, V, options=o)\n"
         "\ndef h(ts):\n    def gen():\n        o = {'a': 1}\n        for t in ts:\n            yield lib.call(t, k, v, options=o)\n    for v in ts:\n        next(gen())\n",
         abstentions=((7, "not a dict literal"), (17, "not a dict literal"), (23, "not a dict literal"))),
    Case("flag-loop-imported-flag-touched", "flags", "flag",  # the file itself changes, or may change, what it imported
         "import lib\nimport cfg\nfrom cfg import W\n" + "".join(
             f"\ndef f{i}(ts):\n    o = {{'a': 1}}\n    for t in ts:\n        lib.call(t, k, {flag}, options=o)\n        {then}\n"
             for i, (flag, then) in enumerate([("not W", "W.append(t)"), ("not cfg.S", "cfg.S.append(t)"), ("cfg.V", "cfg.reload()"),
                                               ("cfg.X", "setattr(cfg, 'X', 0)"), ("cfg.Y", "cfg.Y[1] = 0"), ("cfg.W", "W.pop()"),
                                               ("cfg.A", "run(cfg.flip)"), ("cfg.B", "flip()"), ("cfg.C", "cfg.__dict__['C'] = 0"), ("cfg.D", "s += [t]")])),
         abstentions=tuple((n, "not a dict literal") for n in range(8, 63, 6))),
    Case("flag-loop-imported-flag-read", "flags", "flag",  # reading it elsewhere does no harm
         "import lib\nfrom cfg import C\n\ndef f(ts):\n    o = {'a': 1}\n    for t in ts:\n        if C.V and t:\n            lib.call(t, k, C.V, options=o, x=C.X)\n    lib.call(t, k, C.V)\n    C.handle(t)\n",
         "import lib\nfrom cfg import C\n\ndef f(ts):\n    o = {'a': 1}\n    for t in ts:\n        if C.V and t:\n            lib.call(t, k, options=o if C.V else {\"check\": False}, x=C.X)\n"
         "    lib.call(t, k, options=None if C.V else {\"check\": False})\n    C.handle(t)\n", flagged_on_rerun=2),
    Case("flag-options-nonlocal", "flags", "flag",
         "import lib\n\ndef f(t):\n    o = {}\n    def a():\n        def b():\n            nonlocal o\n            o = {'check': True}\n        b()\n    a()\n    lib.call(t, k, V, options=o)\n",
         abstentions=((11, "not a dict literal"),)),
    Case("flag-absent-key-off", "flags", "flag",
         "import lib\nO = {'check': False}\nlib.call(t, options=O)\nlib.call(t, options=dict(check=False))\nlib.call(t, options={'check': x} if c else None)\n"
         "lib.call(t, options={'ch' 'eck': 0})\nlib.call(t, options={**{'check': False}})\n\ndef f(ts):\n    p = {}\n    p['check'] = False\n    for t in ts:\n        lib.call(t, options=p)\n"
         "\nlib.call(t, options={'check': True})\nlib.call(t, options=dict(check=True))\nlib.call(t, options=p)\n",
         abstentions=tuple((n, "may set 'check' to a false value") for n in (3, 4, 5, 6, 7, 13))),
    Case("flag-absent-key-off-indirect", "flags", "flag",
         "import lib\nA = {'check': False}\nB = A\nlib.call(t, options=B)\nlib.call(t, options={**A, 'x': 1})\nlib.call(t, options=E | A)\nC = {}\nC.update(check=False)\nlib.call(t, options=C)\n"
         "D = {}\nD.setdefault('check', x)\nlib.call(t, options=D)\nE = {}\nE |= {'check': 0}\nlib.call(t, options=E)\n"
         "\nclass K:\n    OPT = {'check': False}\n    def f(self):\n        self.o['check'] = False\n        lib.call(t, options=self.OPT)\n        lib.call(t, options=self.o)\n        lib.call(t, options=self.p)\n",
         abstentions=tuple((n, "may set 'check' to a false value") for n in (4, 5, 6, 9, 12, 15, 21, 22))),
    Case("flag-absent-key-off-stored", "flags", "flag",
         "import lib\n\nclass K:\n    def f(self):\n        self.a: dict = {'check': False}\n        self.b |= {'check': False}\n        lib.call(t, options=self.a)\n        lib.call(t, options=self.b)\n"
         "\nC = {}\nC['x'] = {'check': False}\nlib.call(t, options=C['x'])\nN = {'x': {}}\nN['x']['check'] = False\nlib.call(t, options=N['x'])\nA = {'check': False}\nU = {}\nU.update(A)\nlib.call(t, options=U)\n"
         "for o in ({}, A):\n    lib.call(t, options=o)\nfor n, p in ((1, A),):\n    lib.call(t, options=p)\n",
         abstentions=tuple((n, "may set 'check' to a false value") for n in (7, 8, 12, 15, 19, 21, 23))),
    Case("flag-absent-unrelated-local", "flags", "flag",  # another function's variable says nothing about self.o
         "import lib\n\ndef peek():\n    o = {'check': False}\n    return o\n\nclass K:\n    def f(self):\n        self.o = {'exp': 1}\n        lib.call(t, options=self.o)\n"),
    Case("flag-is-a-list-variable", "flags", "flag", "import lib\nALGS = ['X']\nlib.call(t, k, ALGS)\nlib.call(t, k, ALGS, {'exp': 1})\n"),
    Case("flag-from-a-list", "flags", "flag", "import lib\nfor v in (a, b):\n    lib.call(t, k, v)\n",
         'import lib\nfor v in (a, b):\n    lib.call(t, k, options=None if v else {"check": False})\n', flagged_on_rerun=1),
    Case("flag-filled-by-later-argument", "flags", "flag", "import lib\n\ndef f(self, seen):\n    lib.call(t, k, self.keys, self.load())\n    lib.call(t, k, seen, seen.append(1))\n    lib.call(t, k, not seen, seen.append(1))\n",
         "import lib\n\ndef f(self, seen):\n    lib.call(t, k, self.keys, self.load())\n    lib.call(t, k, seen, seen.append(1))\n    lib.call(t, k, options=None if not seen else {\"check\": False}, algs=seen.append(1))\n",
         abstentions=((4, "may change the object"), (5, "may change the object")), flagged_on_rerun=1),
    Case("flag-comment-in-value", "flags", "flag", "import lib\nlib.call(t, verify=(  # unsigned\n    False))\nlib.call(t, verify  # c\n    =V, options={})\n",
         abstentions=((2, "comment inside the verify argument"), (4, "comment inside the verify argument"))),
    Case("flag-options-set-inside-loop", "flags", "flag", "import lib\n\ndef f(ts):\n    for t, v in ts:\n        o = {'a': 1}\n        lib.call(t, k, v, options=o)\n",
         "import lib\n\ndef f(ts):\n    for t, v in ts:\n        o = {'a': 1}\n        lib.call(t, k, options=o if v else {\"check\": False})\n", flagged_on_rerun=1),
    Case("flag-options-alias", "flags", "flag",
         "import lib\n\ndef f(t):\n    o = a = {}\n    a['check'] = 0\n    lib.call(t, k, V, options=o)\n\ndef g(t):\n    fill(o := {})\n    lib.call(t, k, V, options=o)\n",
         abstentions=((6, "not a dict literal"), (10, "not a dict literal"))),
    Case("flag-options-by-locals", "flags", "flag", "import lib\n\ndef f(t):\n    o = {}\n    locals()['o']['check'] = 0\n    lib.call(t, k, V, options=o)\n",
         abstentions=((6, "not a dict literal"),)),
    Case("flag-options-maybe-unset", "flags", "flag", "import lib\n\ndef f(t):\n    if V:\n        o = {}\n    lib.call(t, k, V, options=o)\n",
         abstentions=((6, "not a dict literal"),)),
    Case("flag-later-walrus", "flags", "flag", "import lib\nlib.call(t, k, V, a := [1])\n",
         'import lib\nlib.call(t, k, options=None if V else {"check": False}, algs=(a := [1]))\n', flagged_on_rerun=1),
    Case("flag-fits-no-signature", "flags", "flag", "import lib\nlib.call(t, k, '', algs=A)\n", abstentions=((2, "neither the old signature"),)),
    Case("flag-handed-over", "flags", "flag", "import lib\npool.submit(lib.call, t, k, False)\npool.submit(lib.call, t, k)\npool.submit(lib.call, t, k, ['X'])\n",
         abstentions=((2, "passed as a value"),)),
    Case("flag-echoing-fstring", "flags", "flag", "import lib\nx = f'{lib.call(t, verify=False)=}'\n", abstentions=((2, "prints its source text"),)),
    Case("flag-comment-kept", "flags", "flag", "import lib\nlib.call(\n    t,\n    verify=s.V,  # see SEC-1\n    options={'e': 1},  # e\n)\n",
         "import lib\nlib.call(\n    t,\n    # see SEC-1\n    options={'e': 1} if s.V else {'check': False},  # e\n)\n", flagged_on_rerun=1),
    Case("result-method-parentheses", "results", "result", "import lib\n\ndef f(p):\n    x = (lib.make\n    (p).decode)()\n    return(lib.make(p).decode)()\n",
         "import lib\n\ndef f(p):\n    x = (lib.make\n    (p))\n    return(lib.make(p))\n"),
    Case("result-indirect", "results", "result",
         "import lib\n(lib.make(p) if c else d).decode()\n(lib.make(p) or d).decode()\n(x := lib.make(p)).decode()\ny, z = lib.make(p), 1\ny.decode()\n"
         "\ndef f(v=lib.make(p)):\n    return v.decode()\n",
         abstentions=((2, "may be the result"), (3, "may be the result"), (4, "may be the result"), (6, "may hold"), (9, "may hold"))),
    Case("result-echoing-fstring", "results", "result", "import lib\nx = f'{lib.make(p).decode()=}'\n", abstentions=((2, "prints its source text"),)),
    # --- method calls on a result --------------------------------------------
    Case("result-method", "results", "result", "import lib\nx = lib.make(p).decode()\ny = lib.make(p).decode('utf-8')\n",
         "import lib\nx = lib.make(p)\ny = lib.make(p)\n"),
    Case("result-method-nested", "results", "result", "import lib\nlib.make(lib.make(p).decode()).decode()\n", "import lib\nlib.make(lib.make(p))\n"),
    Case("result-method-own-line", "results", "result", "import lib\nx = (lib.make(p)\n     .decode())\n", "import lib\nx = (lib.make(p))\n"),
    Case("result-method-comment", "results", "result", "import lib\nx = (lib.make(p)  # why\n     .decode())\n",
         abstentions=((2, "comment"),)),
    Case("result-method-arguments", "results", "result", "import lib\nlib.make(p).decode('utf-16')\nlib.make(p).decode('ascii', 'ignore')\n",
         abstentions=((2, "arguments the rule does not list"), (3, "arguments the rule does not list"))),
    Case("result-in-variable", "results", "result", "import lib\nx = lib.make(p)\nx.decode()\nf = lib.make(p).decode\n",
         abstentions=((3, "may hold the result"), (4, "is not called here"))),
    Case("result-unrelated", "results", "result", "import lib\nraw.decode()\nlib.other(p).decode()\nlib.make(p).strip()\n"),
]

# Roadmap Phase 2 list, plus the situations change_import adds.
REQUIRED_CATEGORIES = {"flags", "results",
    "import aliases", "dotted imports", "local shadowing", "conditional imports", "relative imports/re-exports", "star imports",
    "unrelated same-named calls", "receiver ambiguity", "positional/keyword arguments", "*args/**kwargs", "already-migrated code",
    "multiline formatting", "comments", "encoding/newlines", "interacting operations",
    "splitting", "function-local imports", "name collisions", "evaluation order", "f-strings",
}  # "duplicate keywords" and undecodable files are file-level outcomes: see UNREADABLE below


def run(case: Case, tmp_path, source: Optional[bytes] = None):
    """The engine's own path for one file: returns (bytes, result)."""
    target = tmp_path / case.path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(case.source if source is None else source)
    result = apply_rule(envelope(*OPERATIONS[case.rule]), tmp_path)
    if not result.diff:
        return target.read_bytes(), result
    subprocess.run(["git", "apply", "--whitespace=nowarn", "-"], cwd=tmp_path, input=diff_bytes(result.diff), check=True,
                   capture_output=True)
    return target.read_bytes(), result


def test_matrix_covers_every_required_situation():
    assert {c.category for c in CASES} == REQUIRED_CATEGORIES
    assert len({c.id for c in CASES}) == len(CASES)


@pytest.mark.parametrize("case", CASES, ids=lambda c: c.id)
def test_exact_patch_or_documented_abstention(case, tmp_path):
    out, result = run(case, tmp_path)
    assert out == case.expected
    abstained = [(s.line, s.reason) for s in result.sites if s.decision == "abstained"]
    assert [line for line, _ in abstained] == [line for line, _ in case.abstentions], abstained
    for (_, reason), (_, fragment) in zip(abstained, case.abstentions):
        assert fragment in reason
    assert result.file_issues == []
    assert (result.summary["changed"] > 0) == (case.after is not None)


@pytest.mark.parametrize("case", [c for c in CASES if c.after is not None], ids=lambda c: c.id)
def test_second_application_changes_nothing(case, tmp_path):
    out, result = run(case, tmp_path, source=case.expected)
    assert out == case.expected and result.summary["changed"] == 0
    assert result.summary["abstained"] == len(case.abstentions) + case.flagged_on_rerun


def matrix_repository(root):
    for case in CASES:
        path = root / case.rule / case.id / case.path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(case.source)
    return root


def test_whole_matrix_as_repositories_is_deterministic_and_git_applicable(tmp_path):
    repo = matrix_repository(tmp_path / "repo")
    diffs = []
    for name, operations in OPERATIONS.items():
        first = apply_rule(envelope(*operations), repo / name)
        assert first.to_dict() == apply_rule(envelope(*operations), repo / name).to_dict()
        diffs.append((repo / name, first.diff))
    for root, diff in diffs:
        if not diff:
            continue  # git apply rejects an empty patch
        subprocess.run(["git", "apply", "--whitespace=nowarn", "-"], cwd=root, input=diff_bytes(diff), check=True, capture_output=True)
    for case in CASES:
        assert (repo / case.rule / case.id / case.path).read_bytes() == case.expected, case.id


@pytest.mark.parametrize("case", CASES, ids=lambda c: c.id)
def test_expected_outputs_are_valid_python(case):
    """Guards the table itself: a wrong expectation must not be a syntax error."""
    compile(case.source, case.id, "exec")
    compile(case.expected, case.id, "exec")
    parse_source(case.expected)


# ---------------------------------------------------------------------------
# Files that cannot be analysed: an issue, never a crash, never a hidden pass
# ---------------------------------------------------------------------------

UNREADABLE = {
    "duplicate-keyword": (b"import lib\nlib.call(flag=1, flag=2)\n", None),
    "keyword-before-positional": (b"import lib\nlib.call(flag=1, 2)\n", "parse_error"),
    "python-2": (b"import lib\nprint 'x'\n", "parse_error"),
    "undeclared-latin-1": (b"import lib\nx = '\xe9'\n", "parse_error"),
    "bad-utf8-late": (b"import lib\nx = 1\ny = 2  # \xc3\x28\n", "parse_error"),
    "unknown-cookie": (b"# coding: no-such-codec\nimport lib\n", "parse_error"),
    "non-text-codec": (b"# coding: rot13\nimport lib\n", "parse_error"),
    "bom-contradicts-cookie": (b"\xef\xbb\xbf# coding: latin-1\nimport lib\n", "parse_error"),
    "utf-16": ("import lib\nlib.Old\n".encode("utf-16"), "parse_error"),
    "nul-byte": (b"import lib\nx = 1\x00\n", "parse_error"),
    "bracket-bomb": (b"import lib\nx = " + b"(" * 5000 + b")" * 5000 + b"\n", "parse_error"),
    "endless-chain": (b"import lib\nx" + b".y()" * 600 + b"\nlib.Old\n", "analysis_error"),
}


@pytest.mark.parametrize("name", sorted(UNREADABLE))
def test_unanalysable_file_is_reported_and_rules_out_pass(name, tmp_path):
    source, kind = UNREADABLE[name]
    (tmp_path / "bad.py").write_bytes(source)
    (tmp_path / "good.py").write_text("import lib\nlib.Old\n")
    rule = envelope(*OPERATIONS["rename"], *OPERATIONS["move"])
    result = apply_rule(rule, tmp_path, verify_command=[sys.executable, "-c", "pass"], write=True)
    assert result.status == "ABSTAIN" and result.reason.startswith("partial"), result.reason
    assert not result.written and (tmp_path / "bad.py").read_bytes() == source
    if kind is None:  # LibCST parses repeated keywords, so the call itself abstains
        assert [(s.file, s.decision) for s in result.sites] == [("bad.py", "abstained"), ("good.py", "changed")]
        assert "repeats keyword flag=" in result.sites[0].reason
    else:
        assert [(i.file, i.kind, i.blocks_pass) for i in result.file_issues] == [("bad.py", kind, True)]
        assert "bad.py" in result.reason


def test_unanalysable_file_that_never_mentions_the_library_does_not_block_pass(tmp_path):
    (tmp_path / "bad.py").write_bytes(b"import library, lib2\nx = '\xe9'\n")
    (tmp_path / "good.py").write_text("import lib\nlib.Old\n")
    result = apply_rule(envelope(*OPERATIONS["rename"]), tmp_path, verify_command=[sys.executable, "-c", "pass"])
    assert result.status == "PASS" and [(i.kind, i.blocks_pass) for i in result.file_issues] == [("parse_error", False)]


def test_only_unanalysable_files_is_not_reported_as_nothing_to_do(tmp_path):
    (tmp_path / "bad.py").write_bytes(b"import lib\nprint 'x'\n")
    result = apply_rule(envelope(*OPERATIONS["rename"]), tmp_path)
    assert result.status == "ABSTAIN" and result.reason.startswith("no_safe_transformation")
    assert "could not be analysed" in result.reason


# ---------------------------------------------------------------------------
# Re-exports across files
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("user, source", [
    ("app/main.py", "from app.compat import Old\n"),
    ("app/main.py", "from .compat import Old as O\n"),
    ("app/main.py", "from . import compat\ncompat.Old\n"),
    ("app/main.py", "import app.compat as c\nc.Old\n"),
    ("app/main.py", "from .compat import *\n"),
    ("tests/test_compat.py", "from app.compat import Old\n"),  # tests are read, though never edited
    ("app/main.py", "def a():\n    from app import compat\n    return compat.Old\n\n\ndef b():\n    from app import other as compat\n"),
    ("app/main.py", "from app import exc\nexc.Old\n"),  # the package re-exports the module under another name
    ("app/main.py", "import app\napp.exc.Old\n"),
    ("app/main.py", "from app.compat import Old\nprint 'python 2'\n"),  # cannot be analysed, so it may be a user
])
def test_renaming_a_binding_that_another_file_imports_abstains(user, source, tmp_path):
    (tmp_path / "app").mkdir()
    (tmp_path / "tests").mkdir()
    (tmp_path / "app/__init__.py").write_text("from . import compat as exc\n")
    (tmp_path / "app/compat.py").write_text("from lib import Old\nE = (Old,)\n")
    (tmp_path / user).write_text(source)
    result = apply_rule(envelope(*OPERATIONS["rename"]), tmp_path)
    assert result.diff == ""
    assert [(s.file, s.decision) for s in result.sites] == [("app/compat.py", "abstained")]
    assert f"re-exported: {user}" in result.sites[0].reason


def test_unrelated_module_of_the_same_file_name_does_not_block_a_rename(tmp_path):
    for name in ("a", "b"):
        (tmp_path / name).mkdir()
    (tmp_path / "a/compat.py").write_text("from lib import Old\nE = (Old,)\n")
    (tmp_path / "b/compat.py").write_text("Old = 1\n")
    (tmp_path / "b/main.py").write_text("from b.compat import Old\n")
    result = apply_rule(envelope(*OPERATIONS["rename"]), tmp_path)
    assert "+from lib import New" in result.diff and result.summary["abstained"] == 0


def test_moving_an_import_without_renaming_ignores_reexports(tmp_path):
    (tmp_path / "compat.py").write_text("from lib import Thing\n")
    (tmp_path / "main.py").write_text("from compat import Thing\n")
    result = apply_rule(envelope(*OPERATIONS["import"]), tmp_path)
    assert result.summary == {"matched": 1, "changed": 1, "abstained": 0}


def test_transform_source_matches_the_engine_on_text():
    out, sites = transform_source("from lib import A, Thing\n", RULES["import"])
    assert out == "from lib import A\nfrom newlib.core import Thing\n"
    assert (sites[0].before, sites[0].after) == ("from lib import A, Thing", "from lib import A\nfrom newlib.core import Thing")
    assert (sites[0].line, sites[0].column) == (1, 20)


def test_renaming_is_not_blocked_by_other_uses_of_the_name(tmp_path):
    """The library itself, unrelated modules and plain objects are not re-exports."""
    (tmp_path / "app").mkdir()
    for name, source in {
        "__init__": "from .compat import compat\n",  # an alias that contains itself must not loop
        "compat": "from lib import Old\nE = (Old,)\n", "other": "Old = 1\n",
        "main": "import lib\nfrom app import other\nother.Old, lib.Old, self.Old\nfrom app.compat import E\n",
    }.items():
        (tmp_path / f"app/{name}.py").write_text(source)
    result = apply_rule(envelope(*OPERATIONS["rename"]), tmp_path)
    assert result.summary == {"matched": 2, "changed": 2, "abstained": 0}, [s.reason for s in result.sites]
