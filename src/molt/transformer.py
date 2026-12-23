"""Deterministic LibCST rewrites for matched sites.

Three responsibilities:

* ``plan_call_edits``: the pure function that applies a replace_call's
  argument edits to one ``cst.Call``. The matcher calls it on the original
  node to decide change-vs-abstain; the transformer calls it again on the
  (possibly child-updated) node to build the output. Either every edit
  applies or an :class:`Unsafe` reason is returned: edits are atomic.
* ``plan_import_move``: the pure function that moves names of one
  ``from old import ...`` statement to a new module, splitting it if needed.
* ``SiteRewriter``: a CSTTransformer that replaces exactly the nodes the
  matcher approved, leaving every other byte of the module untouched.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Callable, Optional, Union

import libcst as cst
from libcst import MaybeSentinel

from .models import (
    ArgumentEdit,
    ChangeImport,
    MoveFlagIntoDict,
    RemoveResultMethod,
    RenameSymbol,
    ReplaceCall,
    TypedValue,
)


class Unsafe(str):
    """An abstention reason (a str subclass so it can be reported directly)."""


# --------------------------------------------------------------------------
# Expression helpers
# --------------------------------------------------------------------------


def is_side_effect_free(node: cst.BaseExpression) -> bool:
    """Conservative: literals, bare names, and not/-/+ of those only.

    Attribute access is excluded because properties/descriptors can run code;
    moving such an expression could change evaluation order.
    """
    if isinstance(node, (cst.Name, cst.Integer, cst.Float, cst.Imaginary, cst.SimpleString)):
        return True
    if isinstance(node, cst.ConcatenatedString):
        return is_side_effect_free(node.left) and is_side_effect_free(node.right)
    if isinstance(node, cst.UnaryOperation) and isinstance(node.operator, (cst.Not, cst.Minus, cst.Plus)):
        return is_side_effect_free(node.expression)
    return False


def _is_constant(node: cst.BaseExpression) -> bool:
    """A side-effect-free value that also cannot change between two reads."""
    if isinstance(node, cst.Name):
        return node.value in ("True", "False", "None")
    if isinstance(node, cst.ConcatenatedString):
        return _is_constant(node.left) and _is_constant(node.right)
    if isinstance(node, cst.UnaryOperation):
        return is_side_effect_free(node) and _is_constant(node.expression)
    return is_side_effect_free(node)


def _is_inert(node: cst.BaseExpression) -> bool:
    """Evaluating ``node`` runs no code that could rebind a name.

    Side-effect-free expressions and list/tuple/dict displays of them.
    Attribute access, subscripts, operators, calls, ``:=`` and unpacking can
    all run arbitrary code or rebind names, so they are not inert.
    """
    if is_side_effect_free(node):
        return True
    if isinstance(node, (cst.List, cst.Tuple)):
        return all(isinstance(el, cst.Element) and _is_inert(el.value) for el in node.elements)
    if isinstance(node, cst.Dict):
        # Keys are hashed; only literal keys have a hash known not to run user code.
        return all(isinstance(el, cst.DictElement) and _is_constant(el.key) and _is_inert(el.value) for el in node.elements)
    return False


def string_literal_value(node: cst.BaseExpression):
    """Evaluated value of a plain string literal, else None."""
    if isinstance(node, cst.SimpleString) and "f" not in node.prefix.lower() and "b" not in node.prefix.lower():
        return node.evaluated_value
    return None


_ESCAPES = {"\\": "\\\\", "\n": "\\n", "\r": "\\r", "\t": "\\t"}


def python_string_literal(text: str, quote: str = '"') -> str:
    """An ASCII-only Python literal for ``text``, delimited by ``quote``.

    Not ``json.dumps``: JSON writes non-BMP characters as surrogate pairs,
    which Python reads back as two lone surrogates. ASCII-only output is also
    representable whatever encoding the target file declares.
    """
    out = []
    for ch in text:
        code = ord(ch)
        if ch in _ESCAPES:
            out.append(_ESCAPES[ch])
        elif ch == quote:
            out.append("\\" + ch)
        elif 0x20 <= code < 0x7F:
            out.append(ch)
        elif code <= 0xFF:
            out.append(f"\\x{code:02x}")
        elif code <= 0xFFFF:
            out.append(f"\\u{code:04x}")
        else:
            out.append(f"\\U{code:08x}")
    return quote + "".join(out) + quote


def _string_node(text: str, fstring_quotes: tuple, preferred: str = '"') -> Union[cst.SimpleString, Unsafe]:
    """A literal for ``text`` that is valid at a place inside the f-strings
    delimited by ``fstring_quotes`` (none, normally).

    Before Python 3.12 an expression inside an f-string may contain neither
    the f-string's own delimiter nor a backslash.
    """
    for quote in (preferred, "'" if preferred == '"' else '"'):
        literal = python_string_literal(text, quote)
        if not fstring_quotes or ("\\" not in literal and not any(q in literal for q in fstring_quotes)):
            return cst.SimpleString(literal)
    return Unsafe(f"the call is inside an f-string whose quotes leave no way to write {text!r} that is valid before Python 3.12")


def render_value(value: TypedValue, fstring_quotes: tuple = ()) -> Union[cst.BaseExpression, Unsafe]:
    if value.type == "bool":
        return cst.Name("True" if value.value else "False")
    if value.type == "none":
        return cst.Name("None")
    if value.type == "int":
        literal = cst.Integer(str(abs(value.value)))
        return cst.UnaryOperation(cst.Minus(), literal) if value.value < 0 else literal
    if value.type == "str":
        return _string_node(value.value, fstring_quotes)
    raise AssertionError(f"unknown typed value {value.type!r}")


def _quote_for(elements) -> str:
    for el in elements:
        if isinstance(el, cst.DictElement) and isinstance(el.key, cst.SimpleString):
            return el.key.quote[0]
    return '"'


# --------------------------------------------------------------------------
# Comma-separated list surgery (formatting-preserving)
# --------------------------------------------------------------------------

_NO_SPACE = cst.SimpleWhitespace("")
_ONE_SPACE = cst.SimpleWhitespace(" ")


def _comment_of(ws) -> Optional[cst.Comment]:
    """The comment that ends the line on which this whitespace starts."""
    return ws.first_line.comment if isinstance(ws, cst.ParenthesizedWhitespace) else None


def _own_line_comments(ws) -> list:
    """Comments on lines of their own inside this whitespace."""
    if not isinstance(ws, cst.ParenthesizedWhitespace):
        return []
    return [line for line in ws.empty_lines if line.comment is not None]


def _without_comment(ws):
    if _comment_of(ws) is None:
        return ws
    return ws.with_changes(first_line=ws.first_line.with_changes(whitespace=_NO_SPACE, comment=None))


@dataclass
class _CommaList:
    """Items plus the whitespace *between* them.

    ``gaps[i]`` precedes ``items[i]`` and ``gaps[-1]`` precedes the closing
    bracket. LibCST stores the same whitespace in five different places
    depending on the container and on trailing commas; editing gaps directly
    keeps comments attached to the line they were written on.
    """

    items: list
    gaps: list
    trailing_comma: bool

    @classmethod
    def read(cls, items, opening, closing) -> "_CommaList":
        gaps = [opening] + [item.comma.whitespace_after for item in items[:-1]]
        if items:
            gaps.append(closing)
        return cls(list(items), gaps, bool(items) and isinstance(items[-1].comma, cst.Comma))

    def index(self, keyword: str) -> Optional[int]:
        """Index of the call argument passed as ``keyword=``."""
        for i, arg in enumerate(self.items):
            if arg.keyword is not None and arg.keyword.value == keyword:
                return i
        return None

    def replace(self, idx: int, item) -> "_CommaList":
        return _CommaList(self.items[:idx] + [item] + self.items[idx + 1 :], self.gaps, self.trailing_comma)

    def append(self, item) -> "_CommaList":
        if not self.items:
            return _CommaList([item], [self.gaps[0], _NO_SPACE], False)
        before_last, closing = self.gaps[-2], self.gaps[-1]
        multiline = isinstance(before_last, cst.ParenthesizedWhitespace)
        if multiline and isinstance(closing, cst.ParenthesizedWhitespace):
            # One item per line: the last item keeps its own comment.
            gap = closing.with_changes(indent=before_last.indent, last_line=before_last.last_line)
            closing = _without_comment(closing).with_changes(empty_lines=[])
        elif multiline:
            gap = _without_comment(before_last).with_changes(empty_lines=[])
        else:
            gap = _ONE_SPACE
        return _CommaList(self.items + [item], self.gaps[:-1] + [gap, closing], self.trailing_comma)

    def remove(self, idx: int) -> "_CommaList":
        """Drop one item. A comment ending the item's own line goes with it;
        own-line comments and comments of neighbouring items stay."""
        before, after = self.gaps[idx], self.gaps[idx + 1]
        items = self.items[:idx] + self.items[idx + 1 :]
        before_multi = isinstance(before, cst.ParenthesizedWhitespace)
        after_multi = isinstance(after, cst.ParenthesizedWhitespace)
        if before_multi and after_multi:  # the item had its line(s) to itself
            merged = before.with_changes(
                empty_lines=[*before.empty_lines, *after.empty_lines], indent=after.indent, last_line=after.last_line
            )
        elif before_multi:  # it started a line that goes on
            closes_line = idx == len(self.items) - 1 and _comment_of(before) is None and not _own_line_comments(before)
            merged = after if closes_line and items else before
        elif after_multi:  # it ended a line that began earlier
            commented = _comment_of(after) is not None or _own_line_comments(after)
            merged = after if idx > 0 or commented else before
        else:
            merged = after if idx == len(self.items) - 1 else before
        return _CommaList(items, self.gaps[:idx] + [merged] + self.gaps[idx + 2 :], self.trailing_comma and bool(items))

    def keep_comment(self, idx: int) -> "_CommaList":
        """Move the comment ending item ``idx``'s own line to a line above, so
        that removing the item does not remove it."""
        before, after = self.gaps[idx], self.gaps[idx + 1]
        if not (isinstance(before, cst.ParenthesizedWhitespace) and isinstance(after, cst.ParenthesizedWhitespace)):
            return self
        comment = _comment_of(after)
        if comment is None:
            return self
        line = cst.EmptyLine(indent=before.indent, whitespace=before.last_line, comment=comment)
        gaps = [*self.gaps[:idx], before.with_changes(empty_lines=[*before.empty_lines, line]), _without_comment(after), *self.gaps[idx + 2 :]]
        return _CommaList(self.items, gaps, self.trailing_comma)

    def written_items(self) -> list:
        """Items with commas that carry the gaps; the closing gap is left to
        the caller unless a trailing comma has to hold it."""
        out = []
        for i, item in enumerate(self.items):
            last = i == len(self.items) - 1
            if last and not self.trailing_comma:
                out.append(item.with_changes(comma=MaybeSentinel.DEFAULT))
                continue
            comma = item.comma if isinstance(item.comma, cst.Comma) else cst.Comma()
            out.append(item.with_changes(comma=comma.with_changes(whitespace_after=self.gaps[i + 1])))
        return out


def _read_args(call: cst.Call) -> _CommaList:
    args = list(call.args)
    if not args:
        return _CommaList([], [call.whitespace_before_args], False)
    last = args[-1]
    if isinstance(last.comma, cst.Comma):
        return _CommaList.read(args, call.whitespace_before_args, last.comma.whitespace_after)
    closing = last.whitespace_after_arg
    args[-1] = last.with_changes(whitespace_after_arg=_NO_SPACE)
    return _CommaList.read(args, call.whitespace_before_args, closing)


def _write_args(call: cst.Call, args: _CommaList) -> cst.Call:
    items = args.written_items()
    if items and not args.trailing_comma:
        items[-1] = items[-1].with_changes(whitespace_after_arg=args.gaps[-1])
    return call.with_changes(args=items, whitespace_before_args=args.gaps[0])


def append_dict_element(d: cst.Dict, element: cst.DictElement) -> cst.Dict:
    """Append to a dict display. LibCST keeps the closing gap in ``rbrace``
    even after a trailing comma, unlike calls and imports."""
    elements = _CommaList.read(list(d.elements), d.lbrace.whitespace_after, d.rbrace.whitespace_before)
    updated = elements.append(element)
    items = updated.written_items()
    if updated.trailing_comma:
        items[-1] = items[-1].with_changes(comma=items[-1].comma.with_changes(whitespace_after=_NO_SPACE))
    return d.with_changes(
        lbrace=d.lbrace.with_changes(whitespace_after=updated.gaps[0]),
        elements=items,
        rbrace=d.rbrace.with_changes(whitespace_before=updated.gaps[-1]),
    )


# --------------------------------------------------------------------------
# Edit application
# --------------------------------------------------------------------------


def _keyword_arg(keyword: str, value: cst.BaseExpression) -> cst.Arg:
    return cst.Arg(value=value, keyword=cst.Name(keyword), equal=cst.AssignEqual(_NO_SPACE, _NO_SPACE))


def _parenthesise_sole_generator(args: _CommaList) -> _CommaList:
    """``f(x for x in y)`` may omit the generator's parentheses only while it
    is the sole argument; adding another argument makes them mandatory."""
    if len(args.items) == 1 and isinstance(args.items[0].value, cst.GeneratorExp) and not args.items[0].value.lpar:
        only = args.items[0]
        value = only.value.with_changes(lpar=[cst.LeftParen()], rpar=[cst.RightParen()])
        return args.replace(0, only.with_changes(value=value))
    return args


def _reordering_hazard(args: _CommaList, src: int, dst: int) -> Optional[Unsafe]:
    """Moving ``args[src]`` to the end of the dict display at ``args[dst]``
    must not change what the moved expression evaluates to.

    Constants can move anywhere. A bare name can move only across expressions
    that cannot rebind it: everything evaluated between the two positions has
    to be inert. Moving right crosses the arguments in between and the dict's
    own elements; moving left crosses only the arguments in between.
    """
    keyword = args.items[src].keyword.value
    if not is_side_effect_free(args.items[src].value):
        return Unsafe(f"{keyword}= value is not side-effect free; moving it would change evaluation order")
    if _is_constant(args.items[src].value):
        return None
    crossed = args.items[src + 1 : dst + 1] if src < dst else args.items[dst + 1 : src]
    if any(arg.star or not _is_inert(arg.value) for arg in crossed):
        return Unsafe(f"{keyword}= is a variable, and moving it would change evaluation order: "
                      "an argument in between may run code that rebinds it")
    return None


def _apply_edit(args: _CommaList, edit: ArgumentEdit, fstring_quotes: tuple, parameters: tuple = ()) -> Union[_CommaList, Unsafe]:
    idx = args.index(edit.keyword)

    if edit.kind == "add_keyword":
        if argument_index(args.items, edit.keyword, parameters) is not None:
            return args  # already present: no-op
        if any(arg.star == "*" for arg in args.items):
            return Unsafe(f"call uses *args; {edit.keyword} may already be passed positionally inside it")
        value = render_value(edit.value, fstring_quotes)
        if isinstance(value, Unsafe):
            return value
        return _parenthesise_sole_generator(args).append(_keyword_arg(edit.keyword, value))

    if idx is None:
        return args  # nothing to do for this edit at this site

    arg = args.items[idx]
    if edit.kind == "rename_keyword":
        if argument_index(args.items, edit.new_keyword, parameters) is not None:
            return Unsafe(f"call already passes {edit.new_keyword}=; renaming {edit.keyword}= would duplicate it")
        return args.replace(idx, arg.with_changes(keyword=arg.keyword.with_changes(value=edit.new_keyword)))

    if edit.kind == "remove_keyword":
        if not (_is_inert(arg.value) if edit.literal_containers else is_side_effect_free(arg.value)):
            return Unsafe(f"{edit.keyword}= value may have side effects; removing it would change behaviour")
        return args.remove(idx)

    if edit.kind == "move_keyword_into_dict":
        target_idx = argument_index(args.items, edit.dict_keyword, parameters)
        if target_idx is None:
            if any(a.star == "*" for a in args.items):
                return Unsafe(f"call uses *args; {edit.dict_keyword} may already be passed positionally inside it")
            key_node = _string_node(edit.dict_key, fstring_quotes)
            if isinstance(key_node, Unsafe):
                return key_node
            # Replace in place: same position, so evaluation order is unchanged.
            new_dict = cst.Dict([cst.DictElement(key_node, arg.value)])
            return args.replace(idx, arg.with_changes(keyword=cst.Name(edit.dict_keyword), value=new_dict))
        if edit.when_dict_exists == "abstain":
            return Unsafe(f"call already passes {edit.dict_keyword}= and the rule says to abstain")
        existing = args.items[target_idx].value
        if not isinstance(existing, cst.Dict):
            return Unsafe(f"{edit.dict_keyword}= is not a dict literal; cannot merge {edit.dict_key!r} safely")
        for el in existing.elements:
            if not isinstance(el, cst.DictElement):
                return Unsafe(f"{edit.dict_keyword}= dict contains ** unpacking; key conflicts cannot be ruled out")
            key = string_literal_value(el.key)
            if key is None:
                return Unsafe(f"{edit.dict_keyword}= dict has a non-literal key; key conflicts cannot be ruled out")
            if key == edit.dict_key:
                return Unsafe(f"{edit.dict_keyword}= already sets {edit.dict_key!r}; conflicting values")
        hazard = _reordering_hazard(args, idx, target_idx)
        if hazard is not None:
            return hazard
        key_node = _string_node(edit.dict_key, fstring_quotes, _quote_for(existing.elements))
        if isinstance(key_node, Unsafe):
            return key_node
        element = cst.DictElement(key_node, arg.value)
        merged = args.items[target_idx].with_changes(value=append_dict_element(existing, element))
        return args.replace(target_idx, merged).remove(idx)

    raise AssertionError(f"unknown edit kind {edit.kind!r}")


def plan_call_edits(call: cst.Call, op: ReplaceCall, fstring_quotes: tuple = ()) -> Union[cst.Call, Unsafe]:
    """Apply all of ``op``'s edits to ``call`` atomically, or explain why not.

    ``fstring_quotes`` are the delimiters of the f-strings the call is in."""
    if any(arg.star == "**" for arg in call.args):
        return Unsafe("call uses **kwargs; the affected keywords may be hidden inside it")
    keywords = [arg.keyword.value for arg in call.args if arg.keyword is not None]
    repeated = sorted({kw for kw in keywords if keywords.count(kw) > 1})
    if repeated:
        return Unsafe(f"call repeats keyword {repeated[0]}=, which is a syntax error in Python")
    args = before = _read_args(call)
    for edit in op.argument_edits:
        result = _apply_edit(args, edit, fstring_quotes, op.positional_parameters)
        if isinstance(result, Unsafe):
            return result
        args = result
    return call if args is before else _write_args(call, args)


# --------------------------------------------------------------------------
# Flags that switch off what an options dict controls
# --------------------------------------------------------------------------

CONTAINERS = (cst.List, cst.Tuple, cst.Set, cst.Dict, cst.ListComp, cst.SetComp, cst.DictComp, cst.GeneratorExp,
               cst.SimpleString, cst.ConcatenatedString, cst.FormattedString)


def literal_bool(node: cst.BaseExpression) -> Optional[bool]:
    return {"True": True, "False": False}.get(node.value) if isinstance(node, cst.Name) else None


def argument_index(call_args, name: str, positional_parameters) -> Optional[int]:
    """Index of the argument passed for parameter ``name``, by keyword or by
    position; None if it is not passed or ``*args`` hides the positions."""
    position = list(positional_parameters).index(name) if name in positional_parameters else None
    for i, arg in enumerate(call_args):
        if arg.keyword is not None and arg.keyword.value == name:
            return i
    if position is not None and position < len(call_args):
        if all(a.keyword is None and not a.star for a in call_args[: position + 1]):
            return position
    return None


def _is_plain_read(node: cst.BaseExpression) -> bool:
    """An expression that may be left unevaluated: inert ones and attribute reads."""
    if isinstance(node, cst.Attribute):
        return _is_plain_read(node.value)
    if isinstance(node, (cst.List, cst.Tuple)):
        return all(isinstance(el, cst.Element) and _is_plain_read(el.value) for el in node.elements)
    if isinstance(node, cst.Dict):
        return all(isinstance(el, cst.DictElement) and _is_constant(el.key) and _is_plain_read(el.value) for el in node.elements)
    return is_side_effect_free(node)


def _dict_problem(op: MoveFlagIntoDict, value: cst.BaseExpression, flag: Optional[bool]) -> Optional[Unsafe]:
    """Why the options in ``value`` cannot be shown to leave ``dict_key`` alone.

    A dict that sets it to ``True`` is harmless only if the flag is ``True`` too: the old
    version let the dict win, so a false flag did not switch that check off."""
    if not isinstance(value, cst.Dict):
        return Unsafe(f"{op.dict_keyword}= is not a dict literal or a local variable holding one; it may already set {op.dict_key!r}")
    for el in value.elements:
        key = string_literal_value(el.key) if isinstance(el, cst.DictElement) else None
        if key is None:
            return Unsafe(f"{op.dict_keyword} has ** unpacking or a non-literal key; it may already set {op.dict_key!r}")
        if key == op.dict_key and not (flag is True and literal_bool(el.value) is True):
            return Unsafe(f"{op.dict_keyword} already sets {op.dict_key!r}, which the old version combined with {op.keyword} "
                          "in a way the new one does not; what is meant needs a human")
    return None


def shows_key(node: cst.BaseExpression, key: str) -> bool:
    """Whether ``key`` is visibly given a value other than ``True`` somewhere in
    ``node``: in a dict display, or as a keyword argument as in ``dict(key=...)``."""
    finder = _KeyFinder(key)
    node.visit(finder)
    return finder.found


class _KeyFinder(cst.CSTVisitor):
    def __init__(self, key: str):
        super().__init__()
        self.key, self.found = key, False

    def visit_DictElement(self, node: cst.DictElement) -> None:
        joined = node.key.evaluated_value if isinstance(node.key, cst.ConcatenatedString) else string_literal_value(node.key)
        self.found = self.found or joined == self.key and literal_bool(node.value) is not True

    def visit_Arg(self, node: cst.Arg) -> None:
        named = node.keyword is not None and node.keyword.value == self.key
        self.found = self.found or named and literal_bool(node.value) is not True


def _as_condition(node: cst.BaseExpression) -> cst.BaseExpression:
    """``node`` as the test of a conditional expression."""
    if isinstance(node, (cst.IfExp, cst.Lambda, cst.NamedExpr)) and not node.lpar:
        return node.with_changes(lpar=[cst.LeftParen()], rpar=[cst.RightParen()])
    return node


def _as_argument(node: cst.BaseExpression) -> cst.BaseExpression:
    """``node`` as a keyword argument: ``f(x := 1)`` is valid, ``f(a=x := 1)`` is not."""
    return _as_condition(node) if isinstance(node, cst.NamedExpr) else node


def plan_flag_move(
    call: cst.Call, op: MoveFlagIntoDict, fstring_quotes: tuple = (), resolve: Callable = lambda name: None
) -> Union[cst.Call, Unsafe]:
    """Replace the flag argument, or explain why not. Returns ``call`` itself if
    the call does not pass the flag.

    A false flag made the old callee skip every check ``dict_keyword`` controls,
    and a false ``dict_key`` in the new one does the same. In the old one a
    false ``dict_key`` skipped only its own check, so a call whose dict sets it
    is never edited. So:

    * ``True`` is the default and is dropped;
    * ``False`` becomes ``dict_keyword={"dict_key": False}``;
    * any other value ``v`` becomes ``dict_keyword=<old dict or None> if v else
      {"dict_key": False}``, which evaluates ``v`` once, where it stood before.

    ``resolve`` maps a variable to the dict literal it is known to hold.
    Positional arguments after a positional flag would shift, so they are
    given their names.
    """
    if any(arg.star for arg in call.args):
        return Unsafe(f"call uses * or ** unpacking; {op.keyword} may be hidden inside it")
    names = [arg.keyword.value if arg.keyword is not None else None for arg in call.args]
    positional = names.count(None)
    if positional > len(op.positional_parameters):
        return Unsafe("call has more positional arguments than the rule's positional_parameters")
    names[:positional] = op.positional_parameters[:positional]
    repeated = sorted({n for n in names if names.count(n) > 1})
    if repeated:
        return Unsafe(f"call passes {repeated[0]} more than once, which is an error in Python")
    dict_idx = names.index(op.dict_keyword) if op.dict_keyword in names else None
    existing = call.args[dict_idx].value if dict_idx is not None else None
    literal = resolve(existing) if isinstance(existing, cst.Name) else existing
    if op.keyword not in names:
        return call
    idx = names.index(op.keyword)
    flag = call.args[idx].value
    if idx < positional and isinstance(flag, CONTAINERS):  # not a flag: the call is written for the new signature
        new_names = [n for n in op.positional_parameters if n != op.keyword][:positional]
        if len(new_names) < positional or set(new_names) & set(names[positional:]):
            return Unsafe(f"the value in the position of {op.keyword} fits neither the old signature nor the new one")
        return call

    value = literal_bool(flag)
    if value is None and _is_constant(flag):
        return Unsafe(f"{op.keyword} is a constant other than True or False")

    args = _read_args(call)
    comments = _CommentFinder(skip=flag if value is None else None)
    args.items[idx].with_changes(comma=MaybeSentinel.DEFAULT).visit(comments)
    if comments.found:
        return Unsafe(f"a comment inside the {op.keyword} argument has nowhere to go")
    for i in range(idx + 1, positional):
        arg = args.items[i]
        args = args.replace(i, arg.with_changes(value=_as_argument(arg.value), keyword=cst.Name(names[i]), equal=cst.AssignEqual(_NO_SPACE, _NO_SPACE)))
    if value is not False and existing is not None:
        problem = _dict_problem(op, literal, value)
        if problem is not None:
            return problem
    if value is True:
        return _write_args(call, args.remove(idx))
    if value is False and existing is not None:
        return Unsafe(f"{op.keyword}=False made the old version ignore {op.dict_keyword}; whether to drop it needs a human")
    if value is None and not isinstance(flag, (cst.UnaryOperation, cst.Comparison)):
        # The old callee tested the flag after all arguments were evaluated; the new code tests it before the later ones.
        later = [arg.value for arg in args.items[idx + 1 :] if not _is_plain_read(arg.value)]
        if any(_names_in(flag) & _names_in(node) for node in later):
            return Unsafe(f"an argument after {op.keyword} may change the object that {op.keyword} is taken from")
    preferred = _quote_for(existing.elements) if isinstance(existing, cst.Dict) else '"'
    key = _string_node(op.dict_key, fstring_quotes, preferred)
    if isinstance(key, Unsafe):
        return key
    disabled = cst.Dict([cst.DictElement(key, cst.Name("False"))])
    if value is False:
        return _write_args(call, args.replace(idx, _named(args.items[idx], op.dict_keyword, disabled)))

    enabled = cst.Name("None")
    if existing is not None:
        if not _is_plain_read(existing):
            return Unsafe(f"{op.dict_keyword} contains an expression that may have side effects; it would no longer run when {op.keyword} is false")
        if dict_idx != idx + 1:  # the flag would no longer be evaluated where it was
            crossed = args.items[idx + 1 : dict_idx] if idx < dict_idx else args.items[dict_idx:idx]
            if not is_side_effect_free(flag) or not all(_is_inert(arg.value) for arg in crossed):
                return Unsafe(f"{op.keyword} and {op.dict_keyword} are not next to each other; joining them would change evaluation order")
        enabled = existing
        args = args.keep_comment(idx)
    chosen = cst.IfExp(test=_as_condition(flag), body=enabled, orelse=disabled)
    if dict_idx is None:
        return _write_args(call, args.replace(idx, _named(args.items[idx], op.dict_keyword, chosen)))
    return _write_args(call, args.replace(dict_idx, args.items[dict_idx].with_changes(value=chosen)).remove(idx))


class _NameCollector(cst.CSTVisitor):
    def __init__(self) -> None:
        super().__init__()
        self.names = set()

    def visit_Name(self, node: cst.Name) -> None:
        self.names.add(node.value)


def _names_in(node: cst.CSTNode) -> set:
    collector = _NameCollector()
    node.visit(collector)
    return collector.names - {"True", "False", "None"}


def _named(arg: cst.Arg, keyword: str, value: cst.BaseExpression) -> cst.Arg:
    equal = arg.equal if isinstance(arg.equal, cst.AssignEqual) else cst.AssignEqual(_NO_SPACE, _NO_SPACE)
    return arg.with_changes(keyword=cst.Name(keyword), equal=equal, value=value)


# --------------------------------------------------------------------------
# Dropping a method call on a result
# --------------------------------------------------------------------------


class _CommentFinder(cst.CSTVisitor):
    def __init__(self, skip: Optional[cst.CSTNode]):
        super().__init__()
        self.skip, self.found = skip, False

    def on_visit(self, node: cst.CSTNode) -> bool:
        self.found = self.found or isinstance(node, cst.Comment)
        return node is not self.skip


def plan_result_method(call: cst.Call, op: RemoveResultMethod) -> Union[cst.Call, Unsafe]:
    """``target(...).method(...)`` -> ``target(...)`` for the outer ``call``."""
    inner = call.func.value
    if call.args:
        only = call.args[0]
        plain = len(call.args) == 1 and only.keyword is None and not only.star
        if not plain or string_literal_value(only.value) not in op.allowed_arguments:
            return Unsafe(f".{op.method}() is called with arguments the rule does not list")
    comments = _CommentFinder(inner)
    call.visit(comments)
    if comments.found:
        return Unsafe(f"a comment inside the removed .{op.method}() call has nowhere to go")
    return inner.with_changes(lpar=[*call.lpar, *call.func.lpar, *inner.lpar], rpar=[*inner.rpar, *call.func.rpar, *call.rpar])


# --------------------------------------------------------------------------
# Moving names between from-imports
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class ImportMove:
    """The planned rewrite of one ``from old import ...`` statement.

    ``host`` is the ``SimpleStatementLine`` to split into two lines, or None
    when the statement is rewritten in place (every name moves) or split with
    a semicolon (it shares its line with other statements).
    """

    stmt: cst.ImportFrom
    statements: tuple
    host: Optional[cst.SimpleStatementLine] = None
    leading_comments: tuple = ()
    trailing_comment: Optional[cst.Comment] = None

    def rewrites(self) -> dict:
        if self.host is None:
            return {id(self.stmt): self._replace_statement}
        return {id(self.host): self._split_line}

    def _replace_statement(self, updated: cst.ImportFrom):
        if len(self.statements) == 1:
            return self.statements[0].with_changes(semicolon=updated.semicolon)
        kept, moved = self.statements
        return cst.FlattenSentinel([
            kept.with_changes(semicolon=cst.Semicolon(whitespace_after=_ONE_SPACE)),
            moved.with_changes(semicolon=updated.semicolon),
        ])

    def _split_line(self, updated: cst.SimpleStatementLine):
        kept, moved = self.statements
        trailing = cst.TrailingWhitespace()
        if self.trailing_comment is not None:
            trailing = cst.TrailingWhitespace(whitespace=cst.SimpleWhitespace("  "), comment=self.trailing_comment)
        return cst.FlattenSentinel([
            updated.with_changes(body=[kept.with_changes(semicolon=updated.body[0].semicolon)]),
            cst.SimpleStatementLine(
                body=[moved],
                leading_lines=[cst.EmptyLine(comment=c) for c in self.leading_comments],
                trailing_whitespace=trailing,
            ),
        ])


def dotted_name(path: str) -> Union[cst.Name, cst.Attribute]:
    first, *rest = path.split(".")
    node = cst.Name(first)
    for part in rest:
        node = cst.Attribute(value=node, attr=cst.Name(part))
    return node


def _read_import(stmt: cst.ImportFrom) -> _CommaList:
    names = list(stmt.names)
    last = names[-1]
    if stmt.lpar is None:
        return _CommaList.read(names, _NO_SPACE, _NO_SPACE)
    closing = last.comma.whitespace_after if isinstance(last.comma, cst.Comma) else stmt.rpar.whitespace_before
    return _CommaList.read(names, stmt.lpar.whitespace_after, closing)


def _write_import(stmt: cst.ImportFrom, names: _CommaList) -> cst.ImportFrom:
    items = names.written_items()
    if stmt.lpar is None:
        return stmt.with_changes(names=items)
    rpar = stmt.rpar if names.trailing_comma else stmt.rpar.with_changes(whitespace_before=names.gaps[-1])
    return stmt.with_changes(names=items, lpar=stmt.lpar.with_changes(whitespace_after=names.gaps[0]), rpar=rpar)


def _take_comments(names: _CommaList, idx: int) -> tuple:
    """Detach the comments that belong to ``names.items[idx]`` alone: own-line
    comments directly above it and the one ending its line. A name that shares
    its line with another leaves the comments where they are."""
    before, after = names.gaps[idx], names.gaps[idx + 1]
    starts_line = isinstance(before, cst.ParenthesizedWhitespace) or idx == 0
    ends_line = isinstance(after, cst.ParenthesizedWhitespace)
    if not (starts_line and ends_line):
        return names, [], None
    leading = [line.comment for line in _own_line_comments(before)]
    trailing = _comment_of(after)
    if leading:
        before = before.with_changes(empty_lines=[line for line in before.empty_lines if line.comment is None])
    gaps = names.gaps[:idx] + [before, _without_comment(after)] + names.gaps[idx + 2 :]
    return _CommaList(names.items, gaps, names.trailing_comma), leading, trailing


def plan_import_move(
    stmt: cst.ImportFrom, moving: list, op: ChangeImport, host: Optional[cst.SimpleStatementLine]
) -> Union[ImportMove, Unsafe]:
    """Point the aliases ``moving`` (nodes of ``stmt.names``) at ``op.new_module``.

    ``host`` is the line holding ``stmt`` alone, or None if the statement
    shares its line. Names that are not moving keep their statement.
    """
    new_name = op.new_name or op.name
    ids = {id(alias) for alias in moving}

    def renamed(alias):
        return alias.with_changes(name=alias.name.with_changes(value=new_name))

    if len(ids) == len(stmt.names) or op.new_module == op.old_module:
        names = [renamed(a) if id(a) in ids else a for a in stmt.names]
        module = stmt.module if op.new_module == op.old_module else dotted_name(op.new_module)
        return ImportMove(stmt, (stmt.with_changes(module=module, names=names),))

    names, leading, trailing = _read_import(stmt), [], []
    for alias in moving:
        idx = next(i for i, item in enumerate(names.items) if item is alias)
        names, above, beside = _take_comments(names, idx)
        leading.extend(above)
        trailing.extend([beside] if beside is not None else [])
        names = names.remove(idx)
    if len(trailing) > 1:  # one line can end in one comment only
        leading, trailing = leading + trailing, []
    if host is None and (leading or trailing):
        return Unsafe("the statement shares its line with others, so the comment on the moved name has nowhere to go")
    moved = cst.ImportFrom(
        module=dotted_name(op.new_module),
        names=[renamed(a).with_changes(comma=MaybeSentinel.DEFAULT) for a in moving],
    )
    return ImportMove(stmt, (_write_import(stmt, names), moved), host, tuple(leading), trailing[0] if trailing else None)


# --------------------------------------------------------------------------
# Rewriter
# --------------------------------------------------------------------------


class SiteRewriter(cst.CSTTransformer):
    """Replace approved nodes; ``rewrites`` maps original node -> fn(updated)."""

    def __init__(self, rewrites: dict):
        super().__init__()
        self.rewrites = rewrites
        self.produced = {}

    def on_leave(self, original_node, updated_node):
        fn: Callable = self.rewrites.get(id(original_node))
        if fn is None:
            return updated_node
        new = fn(updated_node)
        self.produced[id(original_node)] = new
        return new


def rewrite_functions(op, decision) -> dict:
    """Map id(node) -> fn(updated_node) for one approved decision."""
    node = decision.node
    if isinstance(op, RenameSymbol):
        new = op.new_attr
        if isinstance(node, cst.Attribute):
            fns = {id(node): lambda upd: upd.with_changes(attr=upd.attr.with_changes(value=new))}
        elif isinstance(node, cst.ImportAlias):
            fns = {id(node): lambda upd: upd.with_changes(name=upd.name.with_changes(value=new))}
        else:  # pragma: no cover
            raise AssertionError(f"rename_symbol cannot rewrite {type(node).__name__}")
        for ref in decision.extra_nodes:
            fns[id(ref)] = lambda upd: upd.with_changes(value=new)
        return fns
    if isinstance(op, ChangeImport):
        fns = dict(decision.import_move.rewrites())
        for ref in decision.extra_nodes:
            fns[id(ref)] = lambda upd: upd.with_changes(value=op.new_name)
        return fns
    if isinstance(op, ReplaceCall):
        def rebuild(upd):
            planned = plan_call_edits(upd, op, decision.fstring_quotes)
            if isinstance(planned, Unsafe):  # structure changed under us: refuse loudly
                raise RuntimeError(f"edit plan became unsafe during rewrite: {planned}")
            return planned
        return {id(node): rebuild}
    if isinstance(op, (MoveFlagIntoDict, RemoveResultMethod)):
        def rebuild_v3(upd):
            planned = (plan_result_method(upd, op) if isinstance(op, RemoveResultMethod)
                       else plan_flag_move(upd, op, decision.fstring_quotes, lambda name: decision.resolved))
            if isinstance(planned, Unsafe):
                raise RuntimeError(f"edit plan became unsafe during rewrite: {planned}")
            return planned
        return {id(node): rebuild_v3}
    raise AssertionError(f"operation {op.op!r} never rewrites")
