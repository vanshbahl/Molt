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
from typing import Callable, Optional, Union

import libcst as cst
from libcst.helpers import get_full_name_for_node
from libcst.metadata import (
    ClassScope,
    ComprehensionScope,
    ExpressionContext,
    ExpressionContextProvider,
    FunctionScope,
    GlobalScope,
    ImportAssignment,
    MetadataWrapper,
    ParentNodeProvider,
    PositionProvider,
    QualifiedName,
    QualifiedNameProvider,
    QualifiedNameSource,
    ScopeProvider,
)
from libcst.metadata.scope_provider import AnnotationScope

from .models import (
    Abstain,
    ChangeImport,
    MoveFlagIntoDict,
    RemoveResultMethod,
    RenameSymbol,
    ReplaceCall,
    RuleBundle,
)
from .parser import ImportFacts, package_parts, resolve_relative
from .transformer import (
    CONTAINERS,
    ImportMove,
    Unsafe,
    argument_index,
    literal_bool,
    plan_call_edits,
    plan_flag_move,
    plan_import_move,
    plan_result_method,
    shows_key,
    string_literal_value,
)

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
    resolved: Optional[cst.Dict] = None  # move_flag_into_dict: the literal behind the options variable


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

    def is_declared(self, name: str) -> bool:
        """Whether any scope declares ``name`` global or nonlocal. LibCST files a
        nonlocal write under the wrong scope if the owner is not the direct parent."""
        return any(declared == name for _, declared in self._declared)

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


class _CallEditMatcher(_Base):
    """Keeps track of the f-strings a call is in."""

    def __init__(self, op, facts: ImportFacts, scopes: Scopes):
        super().__init__(scopes)
        self.op = op
        self.facts = facts
        self.fstring_quotes = []
        self.echoed = 0  # depth of ``{expr=}`` fields

    def visit_FormattedString(self, node: cst.FormattedString) -> None:
        self.fstring_quotes.append(node.end)

    def leave_FormattedString(self, original_node: cst.FormattedString) -> None:
        self.fstring_quotes.pop()

    def visit_FormattedStringExpression(self, node: cst.FormattedStringExpression) -> None:
        self.echoed += node.equal is not None

    def leave_FormattedStringExpression(self, original_node: cst.FormattedStringExpression) -> None:
        self.echoed -= original_node.equal is not None

    def apply(self, node: cst.Call, reason: str) -> None:
        if self.echoed:
            self.record(node, ABSTAIN, "the call is in an f-string field with =, which prints its source text; an edit would change the string")
            return
        self.record(node, APPLY, reason)
        self.decisions[-1].fstring_quotes = tuple(self.fstring_quotes)


class ReplaceCallMatcher(_CallEditMatcher):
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
        planned = plan_call_edits(node, self.op, tuple(self.fstring_quotes))
        if isinstance(planned, Unsafe):
            self.record(node, ABSTAIN, str(planned))
        elif planned.deep_equals(node):
            return  # every edit was a no-op at this site
        else:
            self.apply(node, f"call resolves to {self.op.target_call} via import; all edits apply")

    def _passes_target(self, call: cst.Call) -> bool:
        return any(classify(self.qnames(a.value), self.op.target_call) != NO_MATCH
                   for a in call.args if isinstance(a.value, (cst.Name, cst.Attribute)))


# --------------------------------------------------------------------------
# abstain (declared human-decision sites: flag only)
# --------------------------------------------------------------------------


def _is_nothing(node: cst.BaseExpression) -> bool:
    """A literal ``None``, ``[]`` or ``()``."""
    return isinstance(node, cst.Name) and node.value == "None" or isinstance(node, (cst.List, cst.Tuple)) and not node.elements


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
        passed = argument_index(node.args, kw, self.op.positional_parameters) if kw is not None else None
        empty = passed is not None and bool(self.op.positional_parameters) and _is_nothing(node.args[passed].value)
        if passed is not None and not empty:
            return
        flag = self.op.unless_argument_false
        if flag is not None and verdict == MATCH and not _has_double_star(node):
            idx = argument_index(node.args, flag, self.op.positional_parameters)
            if idx is not None and literal_bool(node.args[idx].value) is False:
                return  # a later move_flag_into_dict changes or flags this call
        notes = [f"{kw} is passed, but empty"] if empty else ["it may be inside **kwargs"] if kw and _has_double_star(node) else []
        if star:
            notes.append("the callee may come from a star import")
        elif verdict == AMBIGUOUS:
            notes.append(f"callee {why}")
        self.record(node, ABSTAIN, f"declared abstention: {self.op.reason}" + (f" ({'; '.join(notes)})" if notes else ""))


# --------------------------------------------------------------------------
# move_flag_into_dict, remove_result_method
# --------------------------------------------------------------------------


def _possible_values(node: cst.BaseExpression) -> list:
    """The expressions whose value ``node`` may take."""
    if isinstance(node, cst.IfExp):
        return _possible_values(node.body) + _possible_values(node.orelse)
    if isinstance(node, cst.BooleanOperation):
        return _possible_values(node.left) + _possible_values(node.right)
    return _possible_values(node.value) if isinstance(node, cst.NamedExpr) else [node]


class _CallCollector(cst.CSTVisitor):
    """Every call, and every name that receives a value."""

    def __init__(self) -> None:
        super().__init__()
        self.calls, self.assigned = [], []

    def visit_Call(self, node: cst.Call) -> None:
        self.calls.append(node)

    def visit_Assign(self, node: cst.Assign) -> None:
        for target in (t.target for t in node.targets):
            self._pair(target, node.value)

    def _pair(self, target: cst.BaseExpression, value: cst.BaseExpression) -> None:
        if isinstance(target, (cst.Tuple, cst.List)) and isinstance(value, (cst.Tuple, cst.List)):
            pairs = list(zip(target.elements, value.elements))
            if len(target.elements) == len(value.elements) and all(isinstance(el, cst.Element) for pair in pairs for el in pair):
                for left, right in pairs:
                    self._pair(left.value, right.value)
        else:
            self._store(target, value)

    def _store(self, target: cst.BaseExpression, value: cst.BaseExpression) -> None:
        if isinstance(target, cst.Name):
            self.assigned.append((target, value))

    def visit_Param(self, node: cst.Param) -> None:
        if node.default is not None:
            self.assigned += [(node, node.default), (node.name, node.default)]  # LibCST binds the Param node

    def visit_AnnAssign(self, node: cst.AnnAssign) -> None:
        if node.value is not None:
            self._store(node.target, node.value)

    def visit_NamedExpr(self, node: cst.NamedExpr) -> None:
        self._store(node.target, node.value)


class _FlowCollector(_CallCollector):
    """Also what is put into an object that a variable or attribute holds."""

    def __init__(self, key: str):
        super().__init__()
        self.key = key
        self.stored = []  # (Name or Attribute, value), or None as the value if ``key`` itself is set to a non-True value

    def _store(self, target: cst.BaseExpression, value: cst.BaseExpression) -> None:
        super()._store(target, value)
        self._put(target, value)

    def _put(self, holder: cst.BaseExpression, value: cst.BaseExpression, stored_key: Optional[str] = None) -> None:
        while isinstance(holder, cst.Subscript):
            for el in holder.slice:
                if isinstance(el.slice, cst.Index):
                    stored_key = stored_key or string_literal_value(el.slice.value)
            holder = holder.value
        if isinstance(holder, (cst.Tuple, cst.List)):
            for el in holder.elements:
                self._put(el.value, value)
        elif isinstance(holder, (cst.Name, cst.Attribute)):
            switched_off = stored_key == self.key and literal_bool(value) is not True
            self.stored.append((holder, None if switched_off else value))

    def visit_AugAssign(self, node: cst.AugAssign) -> None:
        self._put(node.target, node.value)

    def visit_For(self, node: cst.For) -> None:
        self._put(node.target, node.iter)

    def visit_CompFor(self, node: cst.CompFor) -> None:
        self._put(node.target, node.iter)

    def visit_Call(self, node: cst.Call) -> None:
        super().visit_Call(node)
        if isinstance(node.func, cst.Attribute) and node.args:
            if node.func.attr.value == "update":
                self._put(node.func.value, node)
            elif node.func.attr.value == "setdefault":
                self._put(node.func.value, node.args[-1].value, string_literal_value(node.args[0].value))


class _NameReads(cst.CSTVisitor):
    """The variables an expression reads, and the attributes it takes from anything."""

    def __init__(self) -> None:
        super().__init__()
        self.found, self.attributes = [], set()

    def visit_Name(self, node: cst.Name) -> None:
        self.found.append(node)

    def visit_Attribute_attr(self, node: cst.Attribute) -> None:
        self._before = len(self.found)
        if isinstance(node, cst.Attribute):
            self.attributes.add(node.attr.value)

    def leave_Attribute_attr(self, node: cst.Attribute) -> None:
        del self.found[self._before :]

    visit_Arg_keyword, leave_Arg_keyword = visit_Attribute_attr, leave_Attribute_attr


class _AttributeWrites(cst.CSTVisitor):
    METADATA_DEPENDENCIES = (ExpressionContextProvider,)

    def __init__(self) -> None:
        super().__init__()
        self.names = set()

    def visit_Attribute(self, node: cst.Attribute) -> None:
        if self.get_metadata(ExpressionContextProvider, node, None) in (ExpressionContext.STORE, ExpressionContext.DEL):
            self.names.add(node.attr.value)


class _LoopEffects(cst.CSTVisitor):
    """Whether a loop does anything, apart from calls to the target, that could change an object."""

    def __init__(self, is_target: Callable):
        super().__init__()
        self.is_target, self.found = is_target, False

    def visit_Call(self, node: cst.Call) -> None:
        self.found = self.found or not self.is_target(node)

    def _effect(self, node: cst.CSTNode) -> None:
        self.found = True

    visit_Await = visit_Yield = visit_AugAssign = visit_Del = visit_With = visit_Import = visit_ImportFrom = _effect

    def visit_For(self, node: cst.For) -> None:
        self.found = self.found or node.asynchronous is not None

    def visit_AssignTarget(self, node: cst.AssignTarget) -> None:
        self.found = self.found or not isinstance(node.target, cst.Name)


class MoveFlagMatcher(_CallEditMatcher):
    METADATA_DEPENDENCIES = (ParentNodeProvider,)

    def __init__(self, op: MoveFlagIntoDict, facts: ImportFacts, scopes: Scopes, written_attributes: set):
        super().__init__(op, facts, scopes)
        self.written_attributes = written_attributes
        self.exposes_locals = False

    def visit_Module(self, node: cst.Module) -> None:
        collector = _FlowCollector(self.op.dict_key)
        node.visit(collector)
        self.values = {}
        for target, value in collector.assigned:
            self.values.setdefault(id(target), []).append(value)
        self.stored = {}  # what is put into the objects of variables and attributes with this name
        for holder, value in collector.stored:
            name = holder.value if isinstance(holder, cst.Name) else holder.attr.value
            self.stored.setdefault((type(holder), name), []).append((holder, value))
        self.exposes_locals = any(isinstance(c.func, cst.Name) and c.func.value in ("locals", "vars", "eval", "exec") for c in collector.calls)

    def _literal_behind(self, name: cst.Name, flag: Optional[cst.BaseExpression]) -> Optional[cst.Dict]:
        """The dict literal a local variable holds when the call runs, or None.

        ``name = {...}`` must be a statement of its own, earlier in the block
        that contains the call; the name must have no other binding or read. So
        no other reference exists, and the assignment has run. The old callee
        may itself have stored the flag in the dict, which matters if the call
        runs again with the same dict: in a loop, the flag must not change.
        """
        if self.exposes_locals or self.scopes.is_declared(name.value):
            return None
        scope = self.get_metadata(ScopeProvider, name, None)
        if not isinstance(scope, FunctionScope) or self.scopes.owner(scope, name.value) is not scope:
            return None
        bindings = self.scopes.bindings(scope, name.value)
        target = getattr(bindings[0], "node", None) if len(bindings) == 1 else None
        if not isinstance(target, cst.Name):
            return None
        reads = self.scopes.reads(scope, name.value)
        if not isinstance(reads, list) or [id(r) for r in reads] != [id(name)]:
            return None

        assignment = self._parent(target)
        if isinstance(assignment, cst.AssignTarget):
            assignment = self._parent(assignment)
            if len(assignment.targets) != 1:
                return None
        if not isinstance(assignment, (cst.Assign, cst.AnnAssign)) or not isinstance(assignment.value, cst.Dict):
            return None
        line = self._parent(assignment)
        block = self._parent(line)
        if not isinstance(block, cst.IndentedBlock):
            return None
        node, loops = name, []
        while self._parent(node) is not block:
            node = self._parent(node)
            if node is None:
                return None
            if isinstance(node, (cst.For, cst.While)):
                loops.append(node)
        order = [id(statement) for statement in block.body]
        if order.index(id(line)) >= order.index(id(node)):
            return None
        if loops and (flag is None or not self._is_constant_in(flag, loops[-1])):
            return None
        return assignment.value

    def _parent(self, node: cst.CSTNode) -> Optional[cst.CSTNode]:
        return self.get_metadata(ParentNodeProvider, node, None)

    def _is_constant_in(self, node: cst.BaseExpression, loop: cst.CSTNode) -> bool:
        """Whether ``node`` has one value for all iterations of ``loop``.

        True for literals, and for imported names and their attributes if the
        file never assigns them and the loop calls nothing but the target. The
        last is an assumption: another thread could change a setting meanwhile.
        A local name does not qualify: it may hold a list that grows, or be
        rebound while a generator is suspended.
        """
        if isinstance(node, cst.UnaryOperation):
            return isinstance(node.operator, cst.Not) and self._is_constant_in(node.expression, loop)
        if isinstance(node, cst.BooleanOperation):
            return self._is_constant_in(node.left, loop) and self._is_constant_in(node.right, loop)
        if literal_bool(node) is not None:
            return True
        root = node
        while isinstance(root, cst.Attribute):
            if root.attr.value in self.written_attributes:
                return False
            root = root.value
        scope = self.get_metadata(ScopeProvider, root, None) if isinstance(root, cst.Name) else None
        if scope is None or self.scopes.is_declared(root.value):
            return False
        owner = self.scopes.owner(scope, root.value)
        bindings = self.scopes.bindings(owner, root.value)
        if owner not in (scope, scope.globals) or len(bindings) != 1 or not isinstance(bindings[0], ImportAssignment):
            return False
        effects = _LoopEffects(lambda call: self.identify(call.func, self.op.target_call)[0] == MATCH)
        loop.visit(effects)
        return not effects.found

    def _turns_key_off(self, node: cst.BaseExpression) -> bool:
        """Whether the options may visibly set ``dict_key`` to something other than ``True``:
        in the expression, or in a value of a variable or attribute it is made from."""
        pending, seen = [node], set()
        while pending:
            value = pending.pop()
            if id(value) in seen:
                continue
            seen.add(id(value))
            if shows_key(value, self.op.dict_key):
                return True
            reads = _NameReads()
            value.visit(reads)
            stored = [v for name in reads.attributes for _, v in self.stored.get((cst.Attribute, name), [])]
            # ``self.x`` may also be a variable of the class body.
            stored += [v for name in reads.attributes for holder, v in self.stored.get((cst.Name, name), [])
                       if isinstance(self.get_metadata(ScopeProvider, holder, None), ClassScope)]
            for name in reads.found:
                scope = self.get_metadata(ScopeProvider, name, None)
                if scope is None:
                    continue
                owner = self.scopes.owner(scope, name.value)
                stored += [v for holder, v in self.stored.get((cst.Name, name.value), [])
                           if self.scopes.owner(self.get_metadata(ScopeProvider, holder), name.value) is owner]
                bound = (b if isinstance(b, cst.CSTNode) else getattr(b, "node", None) for b in self.scopes.bindings(owner, name.value))
                stored += [v for b in bound for v in self.values.get(id(b), [])]
            if None in stored:
                return True
            pending += stored
        return False

    def _holds_container(self, node: cst.BaseExpression) -> bool:
        """Whether ``node`` is a variable that this file only ever sets to a list, tuple, dict or string."""
        scope = self.get_metadata(ScopeProvider, node, None) if isinstance(node, cst.Name) else None
        if scope is None:
            return False
        bindings = self.scopes.bindings(self.scopes.owner(scope, node.value), node.value)
        values = [self.values.get(id(b if isinstance(b, cst.CSTNode) else getattr(b, "node", None))) for b in bindings]
        return bool(values) and all(v and isinstance(v[0], CONTAINERS) for v in values)

    def _hands_over_flag(self, call: cst.Call) -> bool:
        """``partial(target, ..., flag)``: the target and a flag for it are both arguments."""
        position = self.op.positional_parameters.index(self.op.keyword)
        for i, arg in enumerate(call.args):
            if isinstance(arg.value, (cst.Name, cst.Attribute)) and classify(self.qnames(arg.value), self.op.target_call) != NO_MATCH:
                rest = call.args[i + 1 : i + 2 + position]
                by_position = (arg.keyword is None and len(rest) > position and all(a.keyword is None and not a.star for a in rest)
                               and not isinstance(rest[-1].value, (cst.List, cst.Tuple)))
                if by_position or _has_keyword(call, self.op.keyword):
                    return True
        return False

    def visit_Call(self, node: cst.Call) -> None:
        keyword = self.op.keyword
        if self._hands_over_flag(node):
            self.record(node, ABSTAIN, f"{self.op.target_call} is passed as a value together with {keyword} "
                                       "(e.g. functools.partial); the call that receives it is not visible")
            return
        star = self.unresolved_star_name(node.func, self.op.target_call, self.facts)
        verdict, why = self.identify(node.func, self.op.target_call)
        if verdict == NO_MATCH and not star:
            return
        found = []
        flag = argument_index(node.args, keyword, self.op.positional_parameters)

        def resolve(name: cst.Name) -> Optional[cst.Dict]:
            found.append(self._literal_behind(name, node.args[flag].value if flag is not None else None))
            return found[-1]

        if flag is not None and node.args[flag].keyword is None and self._holds_container(node.args[flag].value):
            return  # not a flag: the call is written for the new signature
        planned = plan_flag_move(node, self.op, tuple(self.fstring_quotes), resolve)
        if planned is node:  # the flag is not passed
            options = argument_index(node.args, self.op.dict_keyword, self.op.positional_parameters)
            if options is None or not self._turns_key_off(node.args[options].value):
                return
            planned = Unsafe(f"{self.op.dict_keyword} may set {self.op.dict_key!r} to a false value; the old version still ran its "
                             "other checks then, so what is meant needs a human")
        if star:
            self.record(node, ABSTAIN, f"callee may come from a star import of {self.op.target_call.rpartition('.')[0]}; "
                                       "binding unresolvable")
        elif verdict == AMBIGUOUS:
            self.record(node, ABSTAIN, f"callee {why}")
        elif isinstance(planned, Unsafe):
            self.record(node, ABSTAIN, str(planned))
        else:
            self.apply(node, f"call resolves to {self.op.target_call} via import; {keyword} can be replaced")
            self.decisions[-1].resolved = found[-1] if found else None


class ResultMethodMatcher(_CallEditMatcher):
    def __init__(self, op: RemoveResultMethod, facts: ImportFacts, scopes: Scopes):
        super().__init__(op, facts, scopes)
        self.called = set()  # ids of ``x.method`` nodes that are called
        self.holders = set()  # ids of names assigned the target's result

    def visit_Module(self, node: cst.Module) -> None:
        collector = _CallCollector()
        node.visit(collector)
        self.called = {id(call.func) for call in collector.calls}
        self.holders = {id(target) for target, value in collector.assigned if self._may_be_result(value)}

    def _may_be_result(self, node: cst.BaseExpression) -> bool:
        return any(self._target_call(value)[0] != NO_MATCH for value in _possible_values(node))

    def _target_call(self, node: cst.BaseExpression) -> tuple:
        """``(verdict, why)`` for an expression that may be ``target(...)``."""
        if not isinstance(node, cst.Call):
            return NO_MATCH, ""
        if self.unresolved_star_name(node.func, self.op.target_call, self.facts):
            return AMBIGUOUS, f"may come from a star import of {self.op.target_call.rpartition('.')[0]}"
        return self.identify(node.func, self.op.target_call)

    def visit_Call(self, node: cst.Call) -> None:
        if not isinstance(node.func, cst.Attribute) or node.func.attr.value != self.op.method:
            return
        verdict, why = self._target_call(node.func.value)
        if verdict == NO_MATCH:
            return
        if verdict == AMBIGUOUS:
            self.record(node, ABSTAIN, f"callee {why}")
            return
        planned = plan_result_method(node, self.op)
        if isinstance(planned, Unsafe):
            self.record(node, ABSTAIN, str(planned))
        else:
            self.apply(node, f"result of {self.op.target_call}, resolved via import; .{self.op.method}() can be dropped")

    def visit_Attribute(self, node: cst.Attribute) -> None:
        if node.attr.value != self.op.method:
            return
        if isinstance(node.value, cst.Name):
            scope = self.get_metadata(ScopeProvider, node.value, None)
            if scope is None:
                return
            owner = self.scopes.owner(scope, node.value.value)
            if any(id(b if isinstance(b, cst.CSTNode) else getattr(b, "node", None)) in self.holders
                   for b in self.scopes.bindings(owner, node.value.value)):
                self.record(node, ABSTAIN, f"{node.value.value} may hold the result of {self.op.target_call}; "
                                           f"whether .{self.op.method} still applies needs a human")
        elif not isinstance(node.value, cst.Call):
            if self._may_be_result(node.value):
                self.record(node, ABSTAIN, f"the value before .{self.op.method} may be the result of {self.op.target_call}; "
                                           f"whether .{self.op.method} still applies needs a human")
        elif id(node) not in self.called and self._target_call(node.value)[0] != NO_MATCH:
            self.record(node, ABSTAIN, f".{self.op.method} of a {self.op.target_call} result is not called here")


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


def read_scopes(wrapper: MetadataWrapper) -> Scopes:
    scopes = Scopes()
    wrapper.visit(scopes)
    return scopes


def match_operation(wrapper: MetadataWrapper, op, facts: ImportFacts, scopes: Scopes, context: FileContext = FileContext()) -> list:
    """The operation's decisions. ``facts`` and ``scopes`` must come from the same ``wrapper``."""
    if isinstance(op, RenameSymbol):
        visitor = RenameSymbolMatcher(op, facts, scopes, wrapper.module, context)
    elif isinstance(op, ReplaceCall):
        visitor = ReplaceCallMatcher(op, facts, scopes)
    elif isinstance(op, Abstain):
        visitor = AbstainMatcher(op, facts, scopes)
    elif isinstance(op, MoveFlagIntoDict):
        writes = _AttributeWrites()
        wrapper.visit(writes)
        visitor = MoveFlagMatcher(op, facts, scopes, writes.names)
    elif isinstance(op, RemoveResultMethod):
        visitor = ResultMethodMatcher(op, facts, scopes)
    elif isinstance(op, ChangeImport):
        visitor = ChangeImportMatcher(op, facts, scopes, wrapper.module, context)
    else:  # pragma: no cover
        raise AssertionError(f"unknown operation {op!r}")
    wrapper.visit(visitor)
    return visitor.decisions
