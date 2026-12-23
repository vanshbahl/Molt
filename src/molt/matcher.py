"""Conservative, binding-aware site matching.

A site is matched only by its qualified name: the expression must resolve to
the rule's target through an import, and to nothing else. LibCST supplies the
scopes and names; :class:`Scopes` decides which binding a name refers to.
Spelling alone never authorises an edit. Outcomes per site:

* ``apply``: every structural constraint holds; the transformer may rewrite.
* ``abstain``: the site plausibly refers to the target but safety cannot be
  established (ambiguous binding, star import, **kwargs, conflicting keys,
  side effects, name collisions, re-exports...). The reason is recorded.

Anything else (unrelated receivers, local shadowing, already-migrated code)
is not a candidate and produces no record.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Optional, Union

import libcst as cst
from libcst.helpers import get_full_name_for_node
from libcst.metadata import (
    ClassScope,
    ComprehensionScope,
    ExpressionContext,
    ExpressionContextProvider,
    GlobalScope,
    MetadataWrapper,
    ParentNodeProvider,
    PositionProvider,
    QualifiedName,
    QualifiedNameProvider,
    QualifiedNameSource,
    ScopeProvider,
)
from libcst.metadata.scope_provider import AnnotationScope

from .models import Abstain, ChangeImport, RenameSymbol, ReplaceCall, RuleBundle
from .parser import ImportFacts, package_parts, resolve_relative
from .transformer import ImportMove, Unsafe, plan_call_edits, plan_import_move, string_literal_value

APPLY = "apply"
ABSTAIN = "abstain"

_DOTTED = re.compile(r"[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)+")

NO_MATCH = "no_match"
MATCH = "match"
AMBIGUOUS = "ambiguous"


@dataclass
class Decision:
    node: cst.CSTNode
    decision: str  # APPLY | ABSTAIN
    reason: str
    line: int
    column: int
    extra_nodes: list = field(default_factory=list)  # e.g. Name references renamed alongside an import
    import_move: Optional[ImportMove] = None  # change_import: the planned statement rewrite
    before: Optional[str] = None  # snippets, when the node alone does not show the edit
    after: Optional[str] = None
    fstring_quotes: tuple = ()  # delimiters of the f-strings around the node, outermost first


@dataclass(frozen=True)
class FileContext:
    """What a matcher may know about a file beyond its own syntax tree."""

    rel_path: str = "<string>"
    reexported: dict = field(default_factory=dict)  # name -> files that import it from this file

    @property
    def is_package_init(self) -> bool:
        return self.rel_path.split("/")[-1] == "__init__.py"


def classify(qualified_names, target: str) -> str:
    names = {q.name for q in qualified_names}
    if target not in names:
        return NO_MATCH
    if len(qualified_names) == 1 and next(iter(qualified_names)).source == QualifiedNameSource.IMPORT:
        return MATCH
    return AMBIGUOUS


def _is_dotted_name(node: cst.BaseExpression) -> bool:
    while isinstance(node, cst.Attribute):
        node = node.value
    return isinstance(node, cst.Name)


def _describe(qualified_names) -> str:
    return ", ".join(sorted(f"{q.name} ({q.source.name.lower()})" for q in qualified_names))


class Scopes(cst.CSTVisitor):
    """Which binding a name refers to, by CPython's scoping rules.

    LibCST builds the scopes, but its answer differs from CPython's in ways
    that would edit someone else's object:

    * a read of a parameter or local that is assigned again later is also
      recorded as a reference to the import of the same name outside;
    * ``match`` captures, and ``:=`` inside a comprehension (which binds in the
      enclosing scope), are not recorded as bindings of that scope;
    * capture names and ``case C(name=...)`` keywords are recorded as reads;
    * ``m.sub.x`` is resolved through ``import m.sub`` even where ``m`` itself
      is a local.
    """

    METADATA_DEPENDENCIES = (ScopeProvider,)

    def __init__(self) -> None:
        super().__init__()
        self._declared = {}  # (scope, name) -> "global" | "nonlocal"
        self._found = []  # (scope, name, node) for bindings LibCST does not record there
        self._extra = {}  # the same as (scope, name) -> [node], global/nonlocal declarations applied
        self._misplaced = set()  # ids of ``:=`` targets that LibCST records in a comprehension
        self._not_reads = set()  # ids of Name nodes that LibCST takes for reads
        self._all = {}  # every scope, in source order

    def on_visit(self, node: cst.CSTNode) -> bool:
        scope = self.get_metadata(ScopeProvider, node, None)
        if scope is not None:
            self._all[scope] = None
        return super().on_visit(node)

    def visit_Global(self, node: cst.Global) -> None:
        self._declare(node, "global")

    def visit_Nonlocal(self, node: cst.Nonlocal) -> None:
        self._declare(node, "nonlocal")

    def _declare(self, node, how: str) -> None:
        scope = self.get_metadata(ScopeProvider, node)
        for item in node.names:
            self._declared[scope, item.name.value] = how

    def visit_MatchAs(self, node: cst.MatchAs) -> None:
        self._capture(node.name)

    def visit_MatchStar(self, node: cst.MatchStar) -> None:
        self._capture(node.name)

    def visit_MatchMapping(self, node: cst.MatchMapping) -> None:
        self._capture(node.rest)

    def _capture(self, name: Optional[cst.Name]) -> None:
        if name is not None:
            self._not_reads.add(id(name))
            self._found.append((self.get_metadata(ScopeProvider, name), name.value, name))

    def visit_MatchKeywordElement(self, node: cst.MatchKeywordElement) -> None:
        self._not_reads.add(id(node.key))

    def visit_NamedExpr(self, node: cst.NamedExpr) -> None:
        scope = self.get_metadata(ScopeProvider, node)
        if not isinstance(scope, ComprehensionScope) or not isinstance(node.target, cst.Name):
            return
        while isinstance(scope, ComprehensionScope):
            scope = scope.parent
        self._misplaced.add(id(node.target))
        self._found.append((scope, node.target.value, node.target))

    def leave_Module(self, original_node: cst.Module) -> None:
        # Names declared global/nonlocal come last: where they live depends on the others.
        for scope, name, node in sorted(self._found, key=lambda f: (f[0], f[1]) in self._declared):
            home = self.owner(scope, name) if (scope, name) in self._declared else scope
            self._extra.setdefault((home, name), []).append(node)

    def bindings(self, scope, name: str) -> list:
        """Everything that binds ``name`` in ``scope`` itself."""
        known = [a for a in scope.assignments[name] if id(getattr(a, "node", None)) not in self._misplaced]
        return known + self.extra(scope, name)

    def extra(self, scope, name: str) -> list:
        return self._extra.get((scope, name), [])

    def owner(self, scope, name: str):
        """The scope whose binding a use of ``name`` in ``scope`` refers to
        (the global scope if nothing else binds it)."""
        start = scope
        while not isinstance(scope, GlobalScope):
            declared = self._declared.get((scope, name))
            if declared == "global":
                return scope.globals
            if declared is None and self.bindings(scope, name):
                return scope
            scope = scope.parent
            # Class bodies are invisible from inside, except to type parameters directly in them.
            while isinstance(scope, ClassScope) and not (isinstance(start, AnnotationScope) and start.parent is scope):
                scope = scope.parent
        return scope

    def qualified_names(self, scope, dotted: str) -> Optional[set]:
        """What ``dotted``, read in ``scope``, may denote; None if unbound here."""
        head = dotted.partition(".")[0]
        home = self.owner(scope, head)
        local = dotted if isinstance(home, GlobalScope) else f"<locals>.{dotted}"
        names = set()
        for binding in self.bindings(home, head):
            names |= ({QualifiedName(local, QualifiedNameSource.LOCAL)} if isinstance(binding, cst.CSTNode)
                      else binding.get_qualified_names_for(dotted))
        return names or None

    def reads(self, home, name: str) -> Union[list, str]:
        """Every node that reads the only binding of ``name`` in scope ``home``,
        or why they cannot be listed."""
        [binding] = self.bindings(home, name)
        nodes = []
        for scope in self._all:
            owner = self.owner(scope, name)
            # A class body that binds a name itself reads the global one until then.
            in_class = isinstance(owner, ClassScope) and isinstance(home, GlobalScope)
            if owner is not home and not in_class:
                continue
            for access in scope.accesses[name]:
                if id(access.node) in self._not_reads:
                    continue
                if in_class and (set(access.referents) != {binding} or self.extra(owner, name)):
                    return f"a class body both binds and reads {name!r}; which one it reads depends on the order of execution"
                nodes.append(access.node)
        return nodes


class _Base(cst.CSTVisitor):
    METADATA_DEPENDENCIES = (PositionProvider, QualifiedNameProvider, ScopeProvider)

    def __init__(self, scopes: Scopes) -> None:
        super().__init__()
        self.scopes = scopes
        self.decisions: list = []

    def record(self, node, decision, reason, extra=None):
        pos = self.get_metadata(PositionProvider, node).start
        self.decisions.append(Decision(node, decision, reason, pos.line, pos.column + 1, list(extra or [])))

    def qnames(self, node):
        by_libcst = self.get_metadata(QualifiedNameProvider, node, set())
        scope = self.get_metadata(ScopeProvider, node, None)
        dotted = get_full_name_for_node(node)
        if scope is None or dotted is None:
            return by_libcst
        if isinstance(node, cst.Name):
            owner = self.scopes.owner(scope, dotted)
            if isinstance(owner, ClassScope) and not self.scopes.extra(owner, dotted):
                return by_libcst  # order matters in a class body: `Old = Old` reads the outer name
        names = self.scopes.qualified_names(scope, dotted)
        return by_libcst if names is None else names

    def identify(self, node: cst.BaseExpression, target: str) -> tuple:
        """``(verdict, why)`` for an expression that may denote ``target``.

        LibCST names ``m().f`` and ``m[0].f`` like ``m.f``; the object behind
        a call or subscript is unknown, so those are ambiguous, not matches.
        """
        verdict = classify(self.qnames(node), target)
        if verdict == MATCH and not _is_dotted_name(node):
            return AMBIGUOUS, f"{target} is reached through a call or subscript, so its receiver is unknown"
        why = f"binding is ambiguous: {_describe(self.qnames(node))}" if verdict == AMBIGUOUS else ""
        return verdict, why

    def dynamic_lookup(self, call: cst.Call, target: str) -> bool:
        """``getattr(m, "name")`` / ``hasattr(m, "name")`` for target ``m.name``."""
        module, _, attr = target.rpartition(".")
        func = {q.name for q in self.qnames(call.func)}
        return (
            func in ({"builtins.getattr"}, {"builtins.hasattr"})
            and len(call.args) >= 2
            and string_literal_value(call.args[1].value) == attr
            and classify(self.qnames(call.args[0].value), module) != NO_MATCH
        )

    def unresolved_star_name(self, node: cst.BaseExpression, target: str, facts: ImportFacts) -> bool:
        """A bare, unbound name that ``from module import *`` may have supplied."""
        module, _, attr = target.rpartition(".")
        return (
            module in facts.star_modules and isinstance(node, cst.Name) and node.value == attr and not self.qnames(node)
        )


class _StringAnnotations(cst.CSTVisitor):
    def __init__(self) -> None:
        super().__init__()
        self.found = []

    def visit_SimpleString(self, node: cst.SimpleString) -> None:
        self.found.append(node)


class _SymbolMatcher(_Base):
    """Shared by the operations that move or rename a symbol."""

    def __init__(self, op, facts: ImportFacts, scopes: Scopes, module: cst.Module, context: FileContext):
        super().__init__(scopes)
        self.op = op
        self.facts = facts
        self.module = module
        self.context = context
        self.names_in_module, self.strings_in_module = _names_and_strings(module)

    def visit_Call(self, node: cst.Call) -> None:
        if self.dynamic_lookup(node, self.op.qualified_old_name):
            self.record(node, ABSTAIN, f"{self.op.qualified_old_name} is looked up by string at run time")

    def visit_Annotation(self, node: cst.Annotation) -> None:
        """``x: "m.Name"`` is a use too, but its text is never rewritten."""
        scope = self.get_metadata(ScopeProvider, node, None)
        strings = _StringAnnotations()
        node.visit(strings)
        for string in strings.found:
            text = string_literal_value(string)
            if scope is None or text is None:
                continue
            dotted = {d for d in _DOTTED.findall(text) if d.endswith("." + self.op.qualified_old_name.rpartition(".")[2])}
            if any(classify(self.scopes.qualified_names(scope, d) or (), self.op.qualified_old_name) != NO_MATCH for d in dotted):
                self.record(string, ABSTAIN, f"{self.op.qualified_old_name} is used inside a string annotation")


def _binding_problem(visitor: _Base, stmt: cst.ImportFrom, name: str) -> tuple:
    """``(scope, problem)`` for the binding that ``stmt`` creates for ``name``."""
    scope = visitor.get_metadata(ScopeProvider, stmt, None)
    count = len(visitor.scopes.bindings(scope, name)) if scope is not None else 0
    if count != 1:
        return scope, f"{name!r} is bound {count} times in this scope; references are ambiguous"
    return scope, None


def _plan_binding_rename(visitor, stmt: cst.ImportFrom, old: str, new: str) -> Union[list, Unsafe]:
    """The Name nodes to rename with an unaliased from-import of ``old``, or
    why renaming the local binding is unsafe. ``visitor`` supplies metadata,
    the module's names and strings, and the file context."""
    if new in visitor.names_in_module:
        return Unsafe(f"name {new!r} is already used in this module; renaming the binding could collide")
    if old in visitor.strings_in_module:
        return Unsafe(f"string literal {old!r} (e.g. __all__ or getattr) refers to the old name")
    scope, problem = _binding_problem(visitor, stmt, old)
    if problem:
        return Unsafe(problem)
    if isinstance(scope, ClassScope):
        return Unsafe(f"{old!r} is a class attribute here; code outside this module may read it")
    users = visitor.context.reexported.get(old) if isinstance(scope, GlobalScope) else None
    if users:
        return Unsafe(f"{old!r} is re-exported: {', '.join(users)} may take it from this module")
    refs = visitor.scopes.reads(scope, old)
    if isinstance(refs, str):
        return Unsafe(refs)
    if not all(isinstance(ref, cst.Name) for ref in refs):
        return Unsafe(f"{old!r} is referenced from a non-name position (e.g. a string annotation)")
    if not refs and visitor.context.is_package_init and isinstance(scope, GlobalScope):
        return Unsafe(f"{old!r} is imported into a package __init__ and not used there; it looks like a public re-export")
    return refs


# --------------------------------------------------------------------------
# rename_symbol
# --------------------------------------------------------------------------


class RenameSymbolMatcher(_SymbolMatcher):
    METADATA_DEPENDENCIES = (ExpressionContextProvider,)

    # Import statements are handled explicitly; never descend into them.
    def visit_Import(self, node: cst.Import) -> bool:
        return False

    def visit_ImportFrom(self, node: cst.ImportFrom) -> bool:
        if node.relative or node.module is None or isinstance(node.names, cst.ImportStar):
            return False
        if get_full_name_for_node(node.module) != self.op.module:
            return False
        for alias in node.names:
            if get_full_name_for_node(alias.name) != self.op.old_attr:
                continue
            if alias.asname is not None:
                self.record(alias, APPLY, f"from-import of {self.op.qualified_old_name} with local alias")
                continue
            self._rename_bare_import(node, alias)
        return False

    def _rename_bare_import(self, stmt: cst.ImportFrom, alias: cst.ImportAlias) -> None:
        refs = _plan_binding_rename(self, stmt, self.op.old_attr, self.op.new_attr)
        if isinstance(refs, Unsafe):
            self.record(alias, ABSTAIN, str(refs))
        else:
            self.record(alias, APPLY, f"from-import of {self.op.qualified_old_name}; {len(refs)} reference(s) renamed", refs)

    def visit_Attribute(self, node: cst.Attribute) -> Optional[bool]:
        verdict, why = self.identify(node, self.op.qualified_old_name)
        if verdict == NO_MATCH:
            return True
        ctx = self.get_metadata(ExpressionContextProvider, node, ExpressionContext.LOAD)
        if verdict == AMBIGUOUS:
            self.record(node, ABSTAIN, why)
        elif ctx != ExpressionContext.LOAD:
            self.record(node, ABSTAIN, f"{self.op.qualified_old_name} is assigned or deleted here, not just read")
        else:
            self.record(node, APPLY, f"attribute resolves to {self.op.qualified_old_name} via import")
        return False

    def visit_Name(self, node: cst.Name) -> None:
        # Bare names bound by `from m import old` are handled with their import.
        # Under `from m import *` the binding is unresolvable: abstain.
        if self.unresolved_star_name(node, self.op.qualified_old_name, self.facts):
            ctx = self.get_metadata(ExpressionContextProvider, node, None)
            if ctx == ExpressionContext.LOAD:
                self.record(node, ABSTAIN, f"{node.value!r} may come from `from {self.op.module} import *`; binding unresolvable")


class _NameAndStringCollector(cst.CSTVisitor):
    def __init__(self, names: set, strings: set):
        super().__init__()
        self.names, self.strings = names, strings

    def visit_Name(self, node: cst.Name) -> None:
        self.names.add(node.value)

    def visit_SimpleString(self, node: cst.SimpleString) -> None:
        try:
            value = node.evaluated_value
        except Exception:  # pragma: no cover - malformed escapes
            return
        if isinstance(value, str):
            self.strings.add(value)


def _names_and_strings(module: cst.Module) -> tuple:
    names, strings = set(), set()
    module.visit(_NameAndStringCollector(names, strings))
    return names, strings


# --------------------------------------------------------------------------
# replace_call (and rename/add/remove_argument)
# --------------------------------------------------------------------------


def _has_keyword(call: cst.Call, keyword: str) -> bool:
    return any(a.keyword is not None and a.keyword.value == keyword for a in call.args)


def _has_double_star(call: cst.Call) -> bool:
    return any(a.star == "**" for a in call.args)


class ReplaceCallMatcher(_Base):
    def __init__(self, op: ReplaceCall, facts: ImportFacts, scopes: Scopes):
        super().__init__(scopes)
        self.op = op
        self.facts = facts
        self.fstring_quotes = []

    def visit_FormattedString(self, node: cst.FormattedString) -> None:
        self.fstring_quotes.append(node.end)

    def leave_FormattedString(self, original_node: cst.FormattedString) -> None:
        self.fstring_quotes.pop()

    def _is_candidate(self, call: cst.Call) -> bool:
        if self.op.trigger_keyword is None:  # add_argument: calls lacking the keyword
            return not _has_keyword(call, self.op.argument_edits[0].keyword)
        return _has_keyword(call, self.op.trigger_keyword) or _has_double_star(call)

    def visit_Call(self, node: cst.Call) -> None:
        trigger = self.op.trigger_keyword
        if trigger is not None and _has_keyword(node, trigger) and self._passes_target(node):
            self.record(node, ABSTAIN, f"{self.op.target_call} is passed as a value together with {trigger}= "
                                       "(e.g. functools.partial); the call that receives it is not visible")
            return
        if not self._is_candidate(node):
            return
        if self.unresolved_star_name(node.func, self.op.target_call, self.facts):
            self.record(node, ABSTAIN, f"callee may come from a star import of {self.op.target_call.rpartition('.')[0]}; "
                                       "binding unresolvable")
            return
        verdict, why = self.identify(node.func, self.op.target_call)
        if verdict == NO_MATCH:
            return
        if verdict == AMBIGUOUS:
            self.record(node, ABSTAIN, f"callee {why}")
            return
        quotes = tuple(self.fstring_quotes)
        planned = plan_call_edits(node, self.op, quotes)
        if isinstance(planned, Unsafe):
            self.record(node, ABSTAIN, str(planned))
        elif planned.deep_equals(node):
            return  # every edit was a no-op at this site
        else:
            self.record(node, APPLY, f"call resolves to {self.op.target_call} via import; all edits apply")
            self.decisions[-1].fstring_quotes = quotes

    def _passes_target(self, call: cst.Call) -> bool:
        return any(classify(self.qnames(a.value), self.op.target_call) != NO_MATCH
                   for a in call.args if isinstance(a.value, (cst.Name, cst.Attribute)))


# --------------------------------------------------------------------------
# abstain (declared human-decision sites: flag only)
# --------------------------------------------------------------------------


class AbstainMatcher(_Base):
    def __init__(self, op: Abstain, facts: ImportFacts, scopes: Scopes):
        super().__init__(scopes)
        self.op = op
        self.facts = facts

    def visit_Call(self, node: cst.Call) -> None:
        star = self.unresolved_star_name(node.func, self.op.target_call, self.facts)
        verdict, why = self.identify(node.func, self.op.target_call)
        if verdict == NO_MATCH and not star:
            return
        kw = self.op.when_keyword_absent
        if kw is not None and _has_keyword(node, kw):
            return
        notes = ["it may be inside **kwargs"] if kw and _has_double_star(node) else []
        if star:
            notes.append("the callee may come from a star import")
        elif verdict == AMBIGUOUS:
            notes.append(f"callee {why}")
        self.record(node, ABSTAIN, f"declared abstention: {self.op.reason}" + (f" ({'; '.join(notes)})" if notes else ""))


# --------------------------------------------------------------------------
# change_import
# --------------------------------------------------------------------------

_CONDITIONAL = tuple(
    getattr(cst, name)
    for name in ("If", "Else", "Try", "TryStar", "ExceptHandler", "ExceptStarHandler", "Finally", "For", "While", "With", "Match")
)


def _tail_matches(module: str, target: str) -> bool:
    """``module`` could be ``target`` written from inside its own package."""
    return bool(module) and (module == target or target.endswith(f".{module}") or module.endswith(f".{target}"))


def relative_import_may_reach(rel_path: str, level: int, written: str, target: str) -> bool:
    """Whether ``from <dots><written> import x`` in ``rel_path`` may denote
    module ``target``. The package root is unknown, so only tails compare."""
    if written:
        return _tail_matches(written, target)
    return _tail_matches(resolve_relative(rel_path, level, "") or "", target)


class ChangeImportMatcher(_SymbolMatcher):
    METADATA_DEPENDENCIES = (ParentNodeProvider,)

    def visit_Import(self, node: cst.Import) -> bool:
        return False  # `import old_module` stays; uses through it are flagged as attributes

    def visit_ImportFrom(self, node: cst.ImportFrom) -> bool:
        if isinstance(node.names, cst.ImportStar):
            self._visit_star(node)
            return False
        matching = [a for a in node.names if get_full_name_for_node(a.name) == self.op.name]
        if not matching:
            return False
        written = get_full_name_for_node(node.module) if node.module is not None else ""
        if node.relative:
            if relative_import_may_reach(self.context.rel_path, len(node.relative), written, self.op.old_module):
                for alias in matching:
                    self.record(alias, ABSTAIN, f"relative import; cannot prove that it refers to {self.op.old_module}")
        elif written == self.op.old_module:
            self._plan_statement(node, matching)
        return False

    def _visit_star(self, node: cst.ImportFrom) -> None:
        if node.relative or get_full_name_for_node(node.module) != self.op.old_module:
            return
        name, users = self.op.name, self.context.reexported.get(self.op.name)
        if name in self.strings_in_module or users:
            where = f"{', '.join(users)} may take it from this module" if users else "a string literal (e.g. __all__) names it"
            self.record(node, ABSTAIN, f"star import of {self.op.old_module} may re-export {name!r}: {where}")

    def _plan_statement(self, stmt: cst.ImportFrom, matching: list) -> None:
        moving, refs = [], []
        for alias in matching:
            result = self._check_alias(stmt, alias)
            if isinstance(result, Unsafe):
                self.record(alias, ABSTAIN, str(result))
            else:
                moving.append(alias)
                refs.extend(result)
        if not moving:
            return
        line = self.get_metadata(ParentNodeProvider, stmt)
        host = line if isinstance(line, cst.SimpleStatementLine) and len(line.body) == 1 else None
        plan = plan_import_move(stmt, moving, self.op, host)
        for alias in moving:
            if isinstance(plan, Unsafe):
                self.record(alias, ABSTAIN, str(plan))
                continue
            how = "" if self.op.new_name is None else f"; {len(refs)} reference(s) renamed"
            self.record(alias, APPLY, f"from-import of {self.op.qualified_old_name} moves to {self.op.new_module}{how}", refs)
            decision = self.decisions[-1]
            decision.import_move = plan
            decision.before = self.module.code_for_node(stmt)
            decision.after = "\n".join(self.module.code_for_node(s) for s in plan.statements)

    def _check_alias(self, stmt: cst.ImportFrom, alias: cst.ImportAlias) -> Union[list, Unsafe]:
        """References to rename with ``alias`` (usually none), or why not to touch it."""
        if self.op.old_module in self.facts.star_modules:
            return Unsafe(f"`from {self.op.old_module} import *` in the same module may rebind {self.op.name!r}")
        node = self.get_metadata(ParentNodeProvider, stmt)
        while not isinstance(node, (cst.Module, cst.FunctionDef, cst.ClassDef)):
            if isinstance(node, _CONDITIONAL):
                return Unsafe("import is conditional (inside if/try/with/loop); which binding wins is not decidable here")
            node = self.get_metadata(ParentNodeProvider, node)
        local = self.op.name if alias.asname is None else get_full_name_for_node(alias.asname.name)
        _, problem = _binding_problem(self, stmt, local)
        if problem:
            return Unsafe(problem)
        if alias.asname is None and self.op.new_name not in (None, self.op.name):
            return _plan_binding_rename(self, stmt, self.op.name, self.op.new_name)
        return []

    def visit_Attribute(self, node: cst.Attribute) -> Optional[bool]:
        verdict, why = self.identify(node, self.op.qualified_old_name)
        if verdict == NO_MATCH:
            return True
        self.record(node, ABSTAIN, why or f"attribute use of {self.op.qualified_old_name}; only from-imports are moved to "
                                          f"{self.op.new_module}")
        return False

    def visit_Name(self, node: cst.Name) -> None:
        if self.unresolved_star_name(node, self.op.qualified_old_name, self.facts) and self._is_expression(node):
            self.record(node, ABSTAIN, f"{node.value!r} may come from `from {self.op.old_module} import *`; binding unresolvable")

    def _is_expression(self, node: cst.Name) -> bool:
        """Exclude names that are not references: ``x.Name``, ``f(Name=1)``, ``global Name``."""
        parent = self.get_metadata(ParentNodeProvider, node)
        if isinstance(parent, cst.Attribute):
            return parent.value is node
        if isinstance(parent, (cst.Arg, cst.Param)):
            return node is not getattr(parent, "keyword", None) and node is not getattr(parent, "name", None)
        return not isinstance(parent, cst.NameItem)


# --------------------------------------------------------------------------
# Dispatch
# --------------------------------------------------------------------------


def may_have_sites(rule: RuleBundle, facts: ImportFacts, rel_path: str) -> bool:
    """Cheap pre-filter: can any operation have a candidate in this file?"""
    if facts.modules & rule.modules():
        return True
    return any(
        isinstance(op, ChangeImport) and name == op.name
        and (_tail_matches(written, op.old_module) if written
             else any(_tail_matches(".".join(package_parts(rel_path)[:n]), op.old_module)
                      for n in range(len(package_parts(rel_path)) + 1)))
        for op in rule.operations for written, name in facts.relative_imports
    )


def match_operation(wrapper: MetadataWrapper, op, facts: ImportFacts, context: FileContext = FileContext()) -> list:
    scopes = Scopes()
    wrapper.visit(scopes)
    if isinstance(op, RenameSymbol):
        visitor = RenameSymbolMatcher(op, facts, scopes, wrapper.module, context)
    elif isinstance(op, ReplaceCall):
        visitor = ReplaceCallMatcher(op, facts, scopes)
    elif isinstance(op, Abstain):
        visitor = AbstainMatcher(op, facts, scopes)
    elif isinstance(op, ChangeImport):
        visitor = ChangeImportMatcher(op, facts, scopes, wrapper.module, context)
    else:  # pragma: no cover
        raise AssertionError(f"unknown operation {op!r}")
    wrapper.visit(visitor)
    return visitor.decisions
