from __future__ import annotations
import copy
import functools
import operator
from dataclasses import dataclass, field as dataclass_field
from abc import ABC, abstractmethod
from typing import (
    Any,
    Optional,
    TypeVar,
    Generic,
    Callable,
    cast,
    final,
    Tuple,
    Dict,
    Sequence,
)
import z3
from sympy import Integer, Symbol, Rational

from . import frog_ast


@dataclass
class InstantiableType:
    name: str
    members: dict[str, frog_ast.ASTNode]
    superclass: str
    # The members declared with the bare kind `Set` (`Set Key = X;`), whose
    # `members` entry is the type they name. Any other field is a value whose
    # entry is its declared type, so `members` alone cannot tell `Set Key =
    # Set<T>;` from `Set<T> Key = ...;`.
    set_aliases: frozenset[str] = dataclass_field(default=frozenset(), compare=False)


@functools.lru_cache(maxsize=None)
def _to_snake_case(camel_case: str) -> str:
    return "".join(["_" + i.lower() if i.isupper() else i for i in camel_case]).lstrip(
        "_"
    )


# ---------------------------------------------------------------------------
# Dispatch and child layout caches
# ---------------------------------------------------------------------------

_NOT_FOUND = object()
_NOT_CACHED = object()

# The caches hold the looked-up functions directly.  Each entry is keyed by the
# visitor or transformer class, which already keeps that class (and so its
# methods) alive for as long as the entry exists; nothing would be freed any
# sooner by holding the methods weakly.
#
# The caches are unbounded and never evict.  Their size is at most (number of
# visitor/transformer classes) x (number of AST node classes), and both are
# fixed once the modules are imported, PROVIDED every visitor and transformer
# class is defined at module level.  A class defined inside a function is a
# new class on every call and would add entries here that are never released,
# so do not define one there (tests/unit/visitors/test_dispatch_fields.py
# checks this).  With no eviction, concurrent use from the web server's and
# the LSP's threads needs no lock: a racing miss just stores the same value
# twice.

# visitor_class -> node_class -> (visit_method | None, leave_method | None)
_VISITOR_METHODS_CACHE: dict[type, dict[type, tuple[Any, Any]]] = {}

# Only fields that can contain AST nodes belong here. Unknown node classes
# retain the dynamic walk, including any attributes added by their callers.
#
# Every Visitor and Transformer descends through these fields and no others. A
# node-holding field left out of its class's entry is skipped without any
# error, and the order within an entry is the traversal order (it must stay the
# constructor's assignment order, which is what the vars() walk followed).
# tests/unit/visitors/test_dispatch_fields.py checks both against frog_ast.
_CHILD_FIELDS: dict[type, tuple[str, ...]] = {
    frog_ast.ASTNode: (),
    frog_ast.Root: (),
    frog_ast.Expression: (),
    frog_ast.Statement: (),
    frog_ast.Type: (),
    frog_ast.IntType: (),
    frog_ast.BoolType: (),
    frog_ast.Void: (),
    frog_ast.ArrayType: ("element_type", "count"),
    frog_ast.MapType: ("key_type", "value_type"),
    frog_ast.SetType: ("parameterization",),
    frog_ast.BitStringType: ("parameterization",),
    frog_ast.ModIntType: ("modulus",),
    frog_ast.GroupType: (),
    frog_ast.GroupElemType: ("group",),
    frog_ast.ProductType: ("types",),
    frog_ast.FunctionType: ("domain_type", "range_type"),
    frog_ast.OptionalType: ("the_type",),
    frog_ast.BinaryOperation: ("left_expression", "right_expression"),
    frog_ast.UnaryOperation: ("expression",),
    frog_ast.Set: ("elements",),
    frog_ast.Field: ("type", "value"),
    frog_ast.Parameter: ("type",),
    frog_ast.MethodSignature: ("return_type", "parameters"),
    frog_ast.Primitive: ("parameters", "fields", "methods"),
    frog_ast.FuncCall: ("func", "args"),
    frog_ast.Variable: (),
    frog_ast.Tuple: ("values",),
    frog_ast.ReturnStatement: ("expression",),
    frog_ast.Block: ("statements",),
    frog_ast.IfStatement: ("conditions", "blocks"),
    frog_ast.FieldAccess: ("the_object",),
    frog_ast.ArrayAccess: ("the_array", "index"),
    frog_ast.Slice: ("the_array", "start", "end"),
    frog_ast.VariableDeclaration: ("type",),
    frog_ast.NumericFor: ("start", "end", "block"),
    frog_ast.GenericFor: ("var_type", "over", "block"),
    frog_ast.Sample: ("the_type", "var", "sampled_from"),
    frog_ast.UniqueSample: ("the_type", "var", "unique_set", "sampled_from"),
    frog_ast.Assignment: ("the_type", "var", "value"),
    frog_ast.DestructuringBinding: ("the_type", "value", "exclusion"),
    frog_ast.Integer: (),
    frog_ast.Boolean: (),
    frog_ast.NoneExpression: (),
    frog_ast.BinaryNum: (),
    frog_ast.BitStringLiteral: ("length",),
    frog_ast.GroupGenerator: ("group",),
    frog_ast.GroupOrder: ("group",),
    frog_ast.Method: ("signature", "block"),
    frog_ast.Import: (),
    frog_ast.Scheme: ("parameters", "fields", "requirements", "methods", "imports"),
    frog_ast.Game: ("parameters", "fields", "methods"),
    frog_ast.ParameterizedGame: ("args",),
    frog_ast.EventTheorem: ("game",),
    frog_ast.ConcreteGame: ("game",),
    frog_ast.Reduction: ("parameters", "fields", "methods", "to_use", "play_against"),
    frog_ast.AdvantageClause: ("bound",),
    frog_ast.AdvantageReference: ("notion", "reduction"),
    frog_ast.ClaimedBound: ("bound",),
    frog_ast.GameFile: ("imports", "games", "advantage"),
    frog_ast.Step: ("challenger", "reduction", "adversary"),
    frog_ast.StepAssumption: ("expression",),
    frog_ast.Induction: ("start", "end", "steps"),
    frog_ast.Lemma: ("game",),
    frog_ast.StructuralRequirement: ("target",),
    frog_ast.ProofFile: (
        "imports",
        "helpers",
        "lets",
        "max_calls",
        "assumptions",
        "lemmas",
        "theorem",
        "steps",
        "requirements",
        "claimed_bound",
    ),
}

# (transformer_class, node_class) -> method | _NOT_FOUND
_TRANSFORM_CACHE: dict[tuple[type, type], Any] = {}

# transformer_class -> method | _NOT_FOUND
_TRANSFORM_FALLBACK_CACHE: dict[type, Any] = {}


def _lookup_visitor_methods(cls: type, node_cls: type) -> tuple[Any, Any]:
    """Resolve the visit/leave hooks of visitor class *cls* for *node_cls*.

    The hook is looked up by the node class's own name first, then by the name
    of each of its AST base classes in MRO order, ending at the generic
    ``visit_ast_node`` / ``leave_ast_node``.  So ``visit_game`` also fires on a
    ``Reduction`` unless the visitor defines ``visit_reduction``.

    ``Transformer`` dispatch does NOT do this (see ``_lookup_transform``).
    """
    methods: list[Any] = []
    for prefix in ("visit_", "leave_"):
        method = None
        for ancestor in node_cls.__mro__:
            if not issubclass(ancestor, frog_ast.ASTNode):
                continue
            method = getattr(cls, prefix + _to_snake_case(ancestor.__name__), None)
            if method is not None:
                break
        if method is None:
            method = getattr(cls, prefix + "ast_node", None)
        methods.append(method)
    return methods[0], methods[1]


def _visitor_methods(cls: type) -> dict[type, tuple[Any, Any]]:
    """The dispatch table of a visitor class, built on first use."""
    methods = _VISITOR_METHODS_CACHE.get(cls)
    if methods is None:
        methods = {}
        pending = [frog_ast.ASTNode]
        while pending:
            node_cls = pending.pop()
            methods[node_cls] = _lookup_visitor_methods(cls, node_cls)
            pending.extend(node_cls.__subclasses__())
        _VISITOR_METHODS_CACHE[cls] = methods
    return methods


def _child_fields(node: frog_ast.ASTNode) -> tuple[str, ...]:
    """Return the structural child fields for a node class."""
    fields = _CHILD_FIELDS.get(type(node))
    return tuple(vars(node)) if fields is None else fields


def _lookup_transform(cls: type, node_cls: type) -> Any:
    """Look up transform method for a (transformer_class, node_class) pair.

    Exact-name only: the hook for a node is ``transform_<its own class name>``.
    Unlike ``_lookup_visitor_methods`` there is no fallback through the node
    class's bases, so ``transform_game`` does not fire on a ``Reduction``.
    """
    key = (cls, node_cls)
    method = _TRANSFORM_CACHE.get(key, _NOT_CACHED)
    if method is _NOT_CACHED:
        snake = _to_snake_case(node_cls.__name__)
        method = getattr(cls, "transform_" + snake, _NOT_FOUND)
        _TRANSFORM_CACHE[key] = method
    return method


def _lookup_transform_fallback(cls: type) -> Any:
    """Look up transform_ast_node fallback for a transformer class."""
    method = _TRANSFORM_FALLBACK_CACHE.get(cls, _NOT_CACHED)
    if method is _NOT_CACHED:
        method = getattr(cls, "transform_ast_node", _NOT_FOUND)
        _TRANSFORM_FALLBACK_CACHE[cls] = method
    return method


def _cow_transform_child(transformer: Any, child: Any) -> Any:
    """Copy-on-write child transformation for Transformer.

    Returns the original object unchanged (by identity) when no
    descendant was modified, enabling fast equality checks upstream.
    """
    if isinstance(child, frog_ast.ASTNode):
        return transformer.transform(child)
    if isinstance(child, list):
        new_items: Optional[list[Any]] = None
        for i, item in enumerate(child):
            new_item = _cow_transform_child(transformer, item)
            if new_item is not item and new_items is None:
                # First change detected — copy preceding unchanged items
                new_items = list(child[:i])
            if new_items is not None:
                new_items.append(new_item)
        return child if new_items is None else new_items
    return child


# Used to represent the return value of our generic visitor
U = TypeVar("U")


class Visitor(ABC, Generic[U]):
    """Read-only traversal with ``visit_<node>`` / ``leave_<node>`` hooks.

    Hooks are named after the snake-cased node class.  Dispatch picks the most
    specific hook the visitor defines along the node class's MRO: the node's
    own class, then each AST base class in turn, then the generic
    ``visit_ast_node`` / ``leave_ast_node``.  A ``visit_game`` hook therefore
    also runs on a ``Reduction`` (a ``Game`` subclass) unless the visitor has
    a ``visit_reduction``; at most one visit hook and one leave hook run per
    node.

    This differs from ``Transformer``, whose ``transform_<node>`` hooks match
    the node's own class name only.

    Children are reached through ``_CHILD_FIELDS``.  A field missing from that
    map is never visited.
    """

    @abstractmethod
    def result(self) -> U:
        pass

    def should_descend(self, _node: frog_ast.ASTNode) -> bool:
        """Whether to recurse into *node*'s children after visiting it.

        Defaults to always descending. Subclasses override to treat a node as
        opaque (its ``visit``/``leave`` hooks still fire, but its subtree is
        skipped) -- e.g. a self-contained declared annotation that the generic
        walk should not analyze.
        """
        return True

    def visit(self, visiting_node: frog_ast.ASTNode) -> U:
        cls = type(self)
        dispatch = _visitor_methods(cls)

        def visit_helper(node: frog_ast.ASTNode) -> None:
            node_cls = type(node)
            methods = dispatch.get(node_cls)
            if methods is None:
                # A node class defined after this visitor's table was built.
                methods = _lookup_visitor_methods(cls, node_cls)
                dispatch[node_cls] = methods
            visit_method, leave_method = methods

            if visit_method is not None:
                visit_method(self, node)

            if self.should_descend(node):
                for attr in _child_fields(node):
                    visit_children(getattr(node, attr))

            if leave_method is not None:
                leave_method(self, node)

        def visit_children(child: Any) -> None:
            if isinstance(child, frog_ast.ASTNode):
                visit_helper(child)
            elif isinstance(child, (list, tuple)):
                for item in child:
                    visit_children(item)

        visit_helper(visiting_node)
        return self.result()


# Used to represent the type of Node that is being transformed

T = TypeVar("T", bound=frog_ast.ASTNode)


class Transformer(ABC):
    """Copy-on-write rewriting with ``transform_<node>`` hooks.

    Dispatch is exact-name: a node is handed to ``transform_<snake-cased name
    of its own class>`` if the transformer defines it.  There is NO fallback
    through the node class's bases, unlike ``Visitor``: ``transform_game`` is
    not called for a ``Reduction``, and a transformer that must handle both
    defines ``transform_reduction`` as well.  Failing an exact match, the
    generic ``transform_ast_node`` is tried and its result used if truthy;
    otherwise the node's children are transformed (``_transform_children``).

    Children are reached through ``_CHILD_FIELDS``.  A field missing from that
    map is never transformed.
    """

    def transform(self, node: T) -> T:
        cls = type(self)
        node_cls = type(node)

        method = _lookup_transform(cls, node_cls)
        if method is not _NOT_FOUND:
            returned: T = method(self, node)
            return returned
        fallback = _lookup_transform_fallback(cls)
        if fallback is not _NOT_FOUND:
            returned = fallback(self, node)
            if returned:
                return returned

        return self._transform_children(node)

    def _transform_children(self, node: T) -> T:
        # Copy-on-write recursion into a node's children, bypassing this
        # transformer's own per-node hooks for *node* itself. Subclasses that
        # override a container hook (e.g. ``transform_game``) to set up state
        # call this to perform the default structural descent.
        new_attrs: dict[str, Any] = {}
        for attr_name in _child_fields(node):
            old_val = getattr(node, attr_name)
            new_val = _cow_transform_child(self, old_val)
            if new_val is not old_val:
                new_attrs[attr_name] = new_val

        if not new_attrs:
            return node

        node_copy = copy.copy(node)
        for attr_name, new_val in new_attrs.items():
            setattr(node_copy, attr_name, new_val)
        return node_copy


class ReplaceTransformer(Transformer):
    def __init__(
        self, search_for: frog_ast.ASTNode, replace_with: frog_ast.ASTNode
    ) -> None:
        self.search_for = search_for
        self.replace_with = replace_with

    def transform_ast_node(self, exp: frog_ast.ASTNode) -> Optional[frog_ast.ASTNode]:
        if exp is self.search_for:
            return self.replace_with
        return None


W = TypeVar("W", bound=frog_ast.ASTNode)


class SearchVisitor(Generic[W], Visitor[Optional[W]]):
    def __init__(self, search_predicate: Callable[[frog_ast.ASTNode], bool]) -> None:
        self.node: Optional[W] = None
        self.search_predicate = search_predicate

    def result(self) -> Optional[W]:
        return self.node

    def leave_ast_node(self, node: frog_ast.ASTNode) -> None:
        if not self.node and self.search_predicate(node):
            # If it matches the search predicate, it must have type W
            self.node = cast(W, node)


class VariableCollectionVisitor(Visitor[list[frog_ast.Variable]]):
    def __init__(self) -> None:
        self.variables: list[frog_ast.Variable] = []
        self.enabled = True

    def result(self) -> list[frog_ast.Variable]:
        return self.variables

    def visit_field_access(self, _: frog_ast.FieldAccess) -> None:
        self.enabled = False

    def leave_field_access(self, _: frog_ast.FieldAccess) -> None:
        self.enabled = True

    def visit_variable(self, node: frog_ast.Variable) -> None:
        if node not in self.variables and self.enabled:
            self.variables.append(node)


class BlockTransformer(Transformer, ABC):
    @final
    def transform_block(self, block: frog_ast.Block) -> frog_ast.Block:
        new_block = self._transform_block_wrapper(block)
        return frog_ast.Block(
            [self.transform(statement) for statement in new_block.statements]
        )

    @abstractmethod
    def _transform_block_wrapper(self, block: frog_ast.Block) -> frog_ast.Block:
        pass


class FrogToSympyVisitor(Visitor[Optional[Symbol | int]]):
    def __init__(self, variables: dict[str, Symbol]) -> None:
        self.stack: list[Symbol | int] = []
        self.variables = variables
        self.failed = False

    def result(self) -> Optional[Symbol | int]:
        return self.stack[0] if not self.failed else None

    def leave_binary_operation(
        self, binary_operation: frog_ast.BinaryOperation
    ) -> None:
        if len(self.stack) < 2:
            self.failed = True
            return
        item1 = self.stack.pop()
        item2 = self.stack.pop()
        if binary_operation.operator == frog_ast.BinaryOperators.ADD:
            self.stack.append(item1 + item2)
        elif binary_operation.operator == frog_ast.BinaryOperators.SUBTRACT:
            self.stack.append(item2 - item1)
        elif binary_operation.operator == frog_ast.BinaryOperators.MULTIPLY:
            self.stack.append(item1 * item2)
        elif binary_operation.operator == frog_ast.BinaryOperators.DIVIDE:
            self.stack.append(Rational(item2, item1))
        elif (
            binary_operation.operator == frog_ast.BinaryOperators.EXPONENTIATE
            and isinstance(item1, (int, Integer))
            and item1 >= 0
        ):
            # ``k ^ 2``, as Symbolic Computation writes ``k * k`` (F-392); a
            # power is read only with an exponent that is an integer >= 0.
            self.stack.append(item2**item1)
        else:
            self.failed = True

    def leave_unary_operation(self, unary_operation: frog_ast.UnaryOperation) -> None:
        if not self.stack or unary_operation.operator != frog_ast.UnaryOperators.MINUS:
            self.failed = True
            return
        self.stack.append(-self.stack.pop())

    def leave_integer(self, integer: frog_ast.Integer) -> None:
        self.stack.append(integer.num)

    def leave_variable(self, var: frog_ast.Variable) -> None:
        if var.name not in self.variables:
            raise KeyError(f"Undefined variable '{var.name}' in expression")
        self.stack.append(self.variables[var.name])


class SubstitutionTransformer(Transformer):
    def __init__(self, replace_map: frog_ast.ASTMap[frog_ast.ASTNode]) -> None:
        self.replace_map = replace_map

    def transform_ast_node(self, node: frog_ast.ASTNode) -> Optional[frog_ast.ASTNode]:
        try:
            return self.replace_map.get(node)
        except KeyError:
            return None


# ---------------------------------------------------------------------------
# Capture-aware renaming of value references (F-337 / issue #252)
# ---------------------------------------------------------------------------

# ``frog_ast.Variable`` is declared ``class Variable(Expression, Type)``: ONE
# node class models both "a reference to a value" and "the name of a
# user-defined type" (a ``let:``-bound ``Set``, a scheme's ``Set Key = ...``
# alias, a group name).  A rename driven by a plain name-keyed
# ``SubstitutionTransformer`` therefore cannot tell the two apart and rewrites
# both, which silently retypes the game.
#
# ``TYPE_SLOTS`` records which attribute of which node holds a TYPE rather than
# a value expression.  A ``Variable`` reached through one of these slots names a
# type and must be left alone by a value rename.  Attributes NOT listed for a
# node stay in expression context -- in particular
# ``BitStringType.parameterization`` / ``ModIntType.modulus`` /
# ``ArrayType.count`` are length/size *expressions* that may legitimately
# reference a renamed value.
TYPE_SLOTS: dict[type, tuple[str, ...]] = {
    # Declaration sites: the declared type of a field, parameter or local.
    frog_ast.Field: ("type",),
    frog_ast.Parameter: ("type",),
    frog_ast.VariableDeclaration: ("type",),
    frog_ast.MethodSignature: ("return_type",),
    frog_ast.GenericFor: ("var_type",),
    frog_ast.Assignment: ("the_type",),
    # ``x <- T`` / ``x <-uniq[S] T``: ``sampled_from`` is the sampling DOMAIN, a
    # type.  ``UniqueSample.unique_set`` is deliberately absent -- it is a real
    # mutable-set lvalue that may well be a field and must keep being renamed.
    frog_ast.Sample: ("the_type", "sampled_from"),
    frog_ast.UniqueSample: ("the_type", "sampled_from"),
    # Type constructors: their type arguments stay in type context.
    frog_ast.ArrayType: ("element_type",),
    frog_ast.MapType: ("key_type", "value_type"),
    frog_ast.SetType: ("parameterization",),
    frog_ast.ProductType: ("types",),
    frog_ast.FunctionType: ("domain_type", "range_type"),
    frog_ast.OptionalType: ("the_type",),
    frog_ast.GroupType: ("group",),
    frog_ast.GroupElemType: ("group",),
}

# Slots that ESCAPE type context back into expression context: a parameterized
# type's length/size/modulus argument is an ordinary ``Int`` expression, and may
# legitimately name the value being renamed (``BitString<n>`` where ``n`` is a
# field).  Every other slot inherits its parent's context, so e.g. the
# ``the_object`` of a ``FieldAccess`` stays a type name in ``E.Key`` but stays a
# value in ``M.keys``.
EXPRESSION_ESCAPE_SLOTS: dict[type, tuple[str, ...]] = {
    frog_ast.BitStringType: ("parameterization",),
    frog_ast.ModIntType: ("modulus",),
    frog_ast.ArrayType: ("count",),
}


def walk_children(
    node: frog_ast.ASTNode, in_type: bool, escape: bool = False
) -> list[tuple[str, Any, bool]]:
    """Yield ``(attr_name, value, child_in_type)`` for *node*'s children.

    ``in_type`` is inherited: once inside a type, stay inside it.  When *escape*
    is set, ``EXPRESSION_ESCAPE_SLOTS`` drops back into expression context --
    used by the renamer, but deliberately NOT by ``type_position_names``, which
    over-approximates the protected set so that a name occurring anywhere under
    a type (including a length expression) is never minted into.
    """
    type_slots = TYPE_SLOTS.get(type(node), ())
    escape_slots = EXPRESSION_ESCAPE_SLOTS.get(type(node), ()) if escape else ()
    return [
        (
            attr,
            getattr(node, attr),
            False if attr in escape_slots else (in_type or attr in type_slots),
        )
        for attr in vars(node)
    ]


def type_position_names(node: Any, in_type: bool = False) -> set[str]:
    """Every ``Variable`` name occurring in a TYPE position within *node*.

    A rename must not mint one of these names: a target that coincides with an
    in-scope type/set name would fuse the renamed value with that type.
    """
    if isinstance(node, frog_ast.Variable):
        return {node.name} if in_type else set()
    if isinstance(node, (list, tuple)):
        names: set[str] = set()
        for item in node:
            names |= type_position_names(item, in_type)
        return names
    if not isinstance(node, frog_ast.ASTNode):
        return set()
    names = set()
    for _, child, child_in_type in walk_children(node, in_type):
        names |= type_position_names(child, child_in_type)
    return names


def rename_value_references(
    node: Any, rename: dict[str, str], in_type: bool = False
) -> Any:
    """Copy-on-write rewrite of ``Variable`` references, skipping type positions.

    The capture-aware replacement for a ``SubstitutionTransformer`` keyed on
    bare ``frog_ast.Variable(name)`` nodes when the intent is to rename a
    *value* (a field, a local): only occurrences that can denote the value are
    rewritten, so a same-named type/set alias survives untouched.
    """
    if isinstance(node, frog_ast.Variable):
        if in_type or node.name not in rename:
            return node
        return frog_ast.Variable(rename[node.name])
    if isinstance(node, list):
        new_items = [rename_value_references(item, rename, in_type) for item in node]
        if all(new is old for new, old in zip(new_items, node)):
            return node
        return new_items
    if not isinstance(node, frog_ast.ASTNode):
        return node
    changed = False
    new_attrs: dict[str, Any] = {}
    for attr, child, child_in_type in walk_children(node, in_type, escape=True):
        new_child = rename_value_references(child, rename, child_in_type)
        new_attrs[attr] = new_child
        if new_child is not child:
            changed = True
    if not changed:
        return node
    node_copy = copy.copy(node)
    for attr, new_child in new_attrs.items():
        setattr(node_copy, attr, new_child)
    return node_copy


def written_field_names(module: frog_ast.ASTNode) -> set[str]:
    """The names of *module*'s fields that one of its methods writes or
    rebinds (:func:`reassigns_or_rebinds`), with or without an initializer."""
    return {
        field.name
        for field in getattr(module, "fields", [])
        if reassigns_or_rebinds({field.name}, module)
    }


def initializer_may_change(
    initializer: frog_ast.ASTNode, written_fields: set[str]
) -> bool:
    """True if evaluating a field's *initializer* again after the fields are
    initialized may not give the value the field was given, so the field
    cannot be read as its initializer (F-384).

    An initializer runs once, before any method, reading the current values
    of the fields it names. A field that a method writes (in *written_fields*)
    may hold another value by the time the field is read, and a method call
    (``obj.m(...)``) may draw, so it can give another value each time it is
    evaluated. A call of a ``Function`` value is deterministic, and one held
    in a field a method writes (a random function drawn in ``Initialize``)
    is a read of that field; a call naming a scheme or primitive
    instantiates it (``UG(K, NG).EncapsKey`` once a parameter is replaced by
    its argument), which evaluates nothing. Otherwise the initializer gives
    the same value wherever it is evaluated, because a field initializer may
    read only the fields declared before it.
    """
    calls_a_method = (
        SearchVisitor[frog_ast.ASTNode](
            lambda node: isinstance(node, frog_ast.FuncCall)
            and isinstance(node.func, frog_ast.FieldAccess)
        ).visit(initializer)
        is not None
    )
    return calls_a_method or bool(
        referenced_variable_names(initializer) & written_fields
    )


def _field_alias_value(
    module: frog_ast.Scheme | frog_ast.Primitive, name: str
) -> Optional[frog_ast.ASTNode]:
    """The initializer of *module*'s field *name*, when ``module.name`` may
    be read as it; None if there is no such field or initializer, if the
    initializer may be stored with a change of value (an ``Int`` reduced
    into a ``ModInt`` field, F-356; its type is not known here), or if
    evaluating it again may give another value (a method call, or a read of
    a field the module writes, F-384)."""
    for field in module.fields:
        if field.name == name:
            if (
                field.value is None
                or not store_keeps_value_of_type(field.type, field.value, lambda: None)
                or initializer_may_change(field.value, written_field_names(module))
            ):
                return None
            return field.value
    return None


class InstantiationError(Exception):
    """Instantiating a game, scheme or primitive cannot give a faithful
    copy; reported to the user as a type error."""


class ConvertingFieldInitializerError(InstantiationError):
    """A scheme field's initializer converts the value it stores (an ``Int``
    into a ``ModInt``), so its reads cannot be replaced by the initializer
    (F-356)."""


class ChangingFieldInitializerError(InstantiationError):
    """A scheme field's initializer calls a method or reads a field one of
    the scheme's methods writes, so evaluating it at a read may not give the
    value the field was given (F-384)."""


class InstantiationTransformer(Transformer):
    def __init__(
        self,
        namespace: frog_ast.Namespace,
        field_value_types: Optional[dict[str, Optional[frog_ast.Type]]] = None,
    ) -> None:
        self.namespace = dict(namespace)
        # Field names that are reassigned somewhere in the module currently being
        # transformed. Their initializer must NOT be substituted into method
        # bodies: a field `Int c = 0` that is later mutated (`c = c + 1`) is
        # genuine state, not a constant alias, so replacing reads of `c` with `0`
        # would silently drop the mutation (see audit F-045).
        self._mutable_fields: set[str] = set()
        # Every field a method of the current module writes, with or without
        # an initializer. A field whose initializer reads one of them holds
        # that field's value at initialization (F-384): ``GroupElem<G> Q =
        # P;`` with ``P`` drawn later keeps P's starting value, so a read of
        # ``Q`` must not become a read of the current ``P``: a game or
        # reduction keeps such a field as a field, and a scheme with one is
        # refused. That includes a game parameter the game writes, which
        # instantiation binds as a written field (F-383).
        self._written_fields: set[str] = set()
        # The type of each field initializer where it is declared (None if
        # unknown), with the module's parameters already substituted
        # (:func:`proof_engine.instantiate` supplies it). A field whose
        # initializer is not listed has an unknown initializer type.
        self._field_value_types = dict(field_value_types or {})
        self._module: Optional[frog_ast.ASTNode] = None

    def _instantiate_module(self, node: T) -> T:
        saved = (self._mutable_fields, self._written_fields, self._module)
        self._written_fields = written_field_names(node)
        self._mutable_fields = {
            field.name
            for field in getattr(node, "fields", [])
            if field.value is not None and field.name in self._written_fields
        }
        self._module = node
        try:
            return self._transform_children(node)
        finally:
            self._mutable_fields, self._written_fields, self._module = saved

    def _initializer_keeps_value(self, field: frog_ast.Field) -> bool:
        """True if *field*'s initializer is stored unchanged, so the field
        can be read as its initializer. An initializer is a store into the
        field: an ``Int`` stored into a ``ModInt<q>`` field is reduced
        modulo ``q`` (F-356), so such a field does not hold its
        initializer. That includes an integer literal (``ModInt<2> f =
        1;``): replaced by the literal, a read would be an ``Int``."""
        assert field.value is not None
        declared = self._field_value_types.get(field.name)

        def value_type() -> Optional[frog_ast.Type]:
            if declared is None:
                return None
            resolved = self.transform(declared)
            return resolved if isinstance(resolved, frog_ast.Type) else None

        return store_keeps_value_of_type(field.type, field.value, value_type)

    def transform_game(self, game: frog_ast.Game) -> frog_ast.ASTNode:
        return self._instantiate_module(game)

    def transform_reduction(self, reduction: frog_ast.Reduction) -> frog_ast.ASTNode:
        # Transformer dispatch is by exact class, so without this a reduction
        # skipped the module set-up: a field its methods write was read as
        # its initializer (``Int c = 0;`` with ``c = c + 1;`` became
        # ``0 = 0 + 1;``).
        return self._instantiate_module(reduction)

    def transform_scheme(self, scheme: frog_ast.Scheme) -> frog_ast.ASTNode:
        return self._instantiate_module(scheme)

    def transform_field(self, field: frog_ast.Field) -> frog_ast.ASTNode:
        new_field = frog_ast.Field(
            self.transform(field.type),
            field.name,
            self.transform(field.value) if field.value else None,
        )
        # Set field aliases: convert Tuple of types to ProductType so that
        # Variable substitutions produce a Type node, not an Expression.
        ns_value: frog_ast.ASTNode | None = new_field.value
        if (
            isinstance(ns_value, frog_ast.Tuple)
            and ns_value.values
            and all(isinstance(v, frog_ast.Type) for v in ns_value.values)
        ):
            ns_value = frog_ast.ProductType(
                [v for v in ns_value.values if isinstance(v, frog_ast.Type)]
            )
        # A reassigned field is genuine state, not a constant alias: do not
        # register its initializer for substitution into reads (audit F-045).
        # A pre-existing namespace binding (a proof-let constant) is left intact.
        if field.name in self._mutable_fields:
            self.namespace.pop(field.name, None)
        elif field.value is not None and initializer_may_change(
            field.value, self._written_fields
        ):
            # The initializer ran once, before any method: evaluated again at
            # a read, it would draw again, or see the current value of a field
            # a method has written since (F-384). A game field stays a field
            # holding the value it was given (:func:`snapshot_starting_values`
            # later gives such a read its own field). A scheme's methods
            # would carry the field's name into the games they are inlined
            # into, so refuse.
            if isinstance(self._module, frog_ast.Scheme):
                raise ChangingFieldInitializerError(
                    f"Cannot instantiate {self._module.name}: the initializer "
                    f"of its field '{field.name}', {field.value}, calls a "
                    "method or reads a field one of the scheme's methods "
                    "writes. A field initializer runs once, before any "
                    "method, and the engine can only read a scheme field as "
                    "its initializer, which would evaluate it again at every "
                    "read. Declare the value as a local in the methods that "
                    "use it."
                )
            self.namespace.pop(field.name, None)
        elif new_field.value is not None and not self._initializer_keeps_value(
            new_field
        ):
            # The field holds its initializer converted to its type (an Int
            # reduced into a ModInt), not the initializer, so its reads must
            # not be replaced by the initializer (F-356). A game field stays
            # a field. A scheme's methods would carry the field's name into
            # every game they are inlined into, so refuse.
            if isinstance(self._module, frog_ast.Scheme):
                raise ConvertingFieldInitializerError(
                    f"Cannot instantiate {self._module.name}: its field "
                    f"'{field.name}' stores its initializer {field.value} in "
                    f"type {new_field.type}, so the field does not hold the "
                    "initializer: an Int stored in a ModInt is reduced modulo "
                    "the modulus, and arithmetic on the field is modular, "
                    "while on an Int, even a literal, it is not. The engine "
                    "can only read a scheme field as its initializer. Give "
                    f"the initializer the type {new_field.type}, or declare "
                    "the value as a local in the methods that use it."
                )
            self.namespace.pop(field.name, None)
        else:
            self.namespace[field.name] = ns_value
        return new_field

    def transform_variable(self, variable: frog_ast.Variable) -> frog_ast.ASTNode:
        if variable.name in self.namespace:
            value = self.namespace[variable.name]
            if (
                not isinstance(
                    value, (frog_ast.Scheme, frog_ast.Primitive, InstantiableType)
                )
                and value is not None
            ):
                result = copy.deepcopy(value)
                # Convert Tuple of types to ProductType for type-position substitution
                if (
                    isinstance(result, frog_ast.Tuple)
                    and result.values
                    and all(isinstance(v, frog_ast.Type) for v in result.values)
                ):
                    return frog_ast.ProductType(
                        [v for v in result.values if isinstance(v, frog_ast.Type)]
                    )
                return result
        return variable

    def transform_field_access(
        self, field_access: frog_ast.FieldAccess
    ) -> frog_ast.ASTNode:
        if (
            isinstance(field_access.the_object, frog_ast.Variable)
            and field_access.the_object.name in self.namespace
        ):
            value = self.namespace[field_access.the_object.name]
            if isinstance(value, InstantiableType):
                if field_access.name in value.members and not isinstance(
                    value.members[field_access.name], frog_ast.MethodSignature
                ):
                    return copy.deepcopy(value.members[field_access.name])
            elif isinstance(value, (frog_ast.Scheme, frog_ast.Primitive)):
                the_field = _field_alias_value(value, field_access.name)
                if the_field is not None:
                    result = copy.deepcopy(the_field)
                    # Convert Tuple of types to ProductType for Set field aliases
                    if (
                        isinstance(result, frog_ast.Tuple)
                        and result.values
                        and all(isinstance(v, frog_ast.Type) for v in result.values)
                    ):
                        return frog_ast.ProductType(
                            [v for v in result.values if isinstance(v, frog_ast.Type)]
                        )
                    return result
        # Handle FuncCall.field case, e.g. UG(K, NG, H, G).EncapsKey.
        # After SubstitutionTransformer replaces a scheme parameter with a FuncCall,
        # type-position field accesses like K.EncapsKey become
        # FuncCall("UG", [K, NG, H, G]).EncapsKey. Look up the field in the named
        # scheme and substitute the scheme's parameters with the FuncCall's args.
        if (
            isinstance(field_access.the_object, frog_ast.FuncCall)
            and isinstance(field_access.the_object.func, frog_ast.Variable)
            and field_access.the_object.func.name in self.namespace
        ):
            func_call = field_access.the_object
            assert isinstance(func_call.func, frog_ast.Variable)
            scheme_def = self.namespace[func_call.func.name]
            if isinstance(scheme_def, (frog_ast.Scheme, frog_ast.Primitive)):
                the_field = _field_alias_value(scheme_def, field_access.name)
                if the_field is not None:
                    result = copy.deepcopy(the_field)
                    # Substitute scheme parameters with the FuncCall's actual args
                    param_map = frog_ast.ASTMap[frog_ast.ASTNode](identity=False)
                    for idx, param in enumerate(scheme_def.parameters):
                        if idx < len(func_call.args):
                            param_map.set(
                                frog_ast.Variable(param.name),
                                copy.deepcopy(func_call.args[idx]),
                            )
                    result = SubstitutionTransformer(param_map).transform(result)
                    # Further resolve any remaining FieldAccess nodes through the
                    # current namespace (e.g. Variable("K").EncapsKey -> EncapsKeySpace
                    # when K is a concrete instantiated scheme in the namespace).
                    result = InstantiationTransformer(self.namespace).transform(result)
                    # Convert Tuple of types to ProductType for Set field aliases
                    if (
                        isinstance(result, frog_ast.Tuple)
                        and result.values
                        and all(isinstance(v, frog_ast.Type) for v in result.values)
                    ):
                        return frog_ast.ProductType(
                            [v for v in result.values if isinstance(v, frog_ast.Type)]
                        )
                    return result
        return field_access


def snapshot_starting_values(game: frog_ast.Game) -> frog_ast.Game:
    """*game* (instantiated) with each field that a method writes and some
    field initializer reads given a snapshot: a field ``P@start`` that no
    method writes, declared just before ``P`` and holding P's starting value
    (P's initializer, or, with none, the default of its type, one fixed
    value of the type). Every initializer then reads ``P@start`` instead of
    ``P``, P starts out as ``P@start``, and the fields that now read only
    values fixed for the whole game are read as their initializers
    (:class:`InstantiationTransformer` once more).

    An initializer reads the fields declared before it at their values then
    (F-384), and the snapshot holds exactly those values for the whole game.
    Afterwards no initializer reads a field a method writes: a shape that the
    passes, which decide a field's fate from the method bodies, mishandle
    (Inline Single-Use Field dropped a written field read only by another
    field's initializer, leaving that initializer naming an undeclared
    field). A ``Set`` field's initializer is a type, renamed only in its
    lengths. *game* is returned unchanged when no initializer reads a
    written field.
    """
    written = written_field_names(game)
    read_by_initializers: set[str] = set()
    for field in game.fields:
        if field.value is not None:
            read_by_initializers |= referenced_variable_names(field.value)
    targets = [
        field.name
        for field in game.fields
        if field.name in written and field.name in read_by_initializers
    ]
    if not targets:
        return game
    taken = {field.name for field in game.fields} | referenced_variable_names(game)
    snapshot: dict[str, str] = {}
    for name in targets:
        fresh = f"{name}@start"
        suffix = 0
        while fresh in taken:
            suffix += 1
            fresh = f"{name}@start{suffix}"
        taken.add(fresh)
        snapshot[name] = fresh
    fields: list[frog_ast.Field] = []
    for field in game.fields:
        value = rename_value_references(
            field.value, snapshot, isinstance(field.type, frog_ast.SetType)
        )
        if field.name not in snapshot:
            fields.append(frog_ast.Field(field.type, field.name, value))
            continue
        start = snapshot[field.name]
        fields.append(frog_ast.Field(copy.deepcopy(field.type), start, value))
        fields.append(
            frog_ast.Field(
                field.type,
                field.name,
                None if value is None else frog_ast.Variable(start),
            )
        )
    new_game = copy.copy(game)
    new_game.fields = fields
    # The field initializer types are not recorded here, so a field of a
    # ModInt type counts as converting and stays a field.
    result = InstantiationTransformer({}).transform(new_game)
    assert isinstance(result, frog_ast.Game)
    return result


class InliningError(Exception):
    """A call the inliner cannot replace by its callee's body without
    changing what the caller does. The game is then not resolved, and a hop
    that needs it fails."""


def block_unconditionally_returns(block: frog_ast.Block) -> bool:
    """True if every execution path through *block* ends with a return."""
    if not block.statements:
        return False
    last = block.statements[-1]
    if isinstance(last, frog_ast.ReturnStatement):
        return True
    if isinstance(last, frog_ast.IfStatement) and last.has_else_block():
        return all(block_unconditionally_returns(b) for b in last.blocks)
    return False


def _contains_return(node: frog_ast.ASTNode) -> bool:
    return (
        SearchVisitor[frog_ast.ASTNode](
            lambda n: isinstance(n, frog_ast.ReturnStatement)
        ).visit(node)
        is not None
    )


# The most statements `_returns_at_path_ends` copies into branches for one
# callee: each `if` that returns on some but not all paths doubles the
# statements after it, so a run of them grows exponentially.
_MAX_COPIED_STATEMENTS = 10_000


def _returns_at_path_ends(
    stmts: list[frog_ast.Statement],
    callee: str,
    keep_loop_returns: bool,
    budget: Optional[list[int]] = None,
) -> list[frog_ast.Statement]:
    """*stmts*, a method body, rewritten so that each ``return`` is the last
    statement of a path through it: the last statement of the list, or,
    recursively, of a branch of a final ``if`` that has an ``else``.

    The statements after an ``if`` holding a ``return`` move into each of
    its branches, and an ``if`` without an ``else`` gets one holding them::

        [S0, if (C) { B }, S1, ..., Sn]  ->  [S0, if (C) { B; S1; ...; Sn }
                                                  else { S1; ...; Sn }]

    at every depth, so a ``return`` nested in ``B`` ends a path, and the
    statements after a ``return`` (which never run) are dropped. Each branch
    runs exactly the statements it ran before, in the same order. A path
    that ran off the end of *stmts* still does. The inliner turns each
    ``return`` it finds at the end of a path into the caller's statement;
    a ``return`` it left elsewhere returned from the caller (F-436).

    A ``return`` inside a loop cannot end a path: the loop's remaining
    iterations cannot move into a branch. With *keep_loop_returns* (the
    caller's statement is ``return <the call>;``, so each ``return e;`` of
    the callee, wherever it sits, is that statement with the call replaced
    by ``e``), such a loop stays as it is, and the statements after it are
    a path that may still need to return. Otherwise it raises
    :class:`InliningError`, as it does when the copies would exceed
    ``_MAX_COPIED_STATEMENTS`` (*budget* holds what is left of it).
    """
    if budget is None:
        budget = [_MAX_COPIED_STATEMENTS]
    loop_types = (frog_ast.NumericFor, frog_ast.GenericFor)
    for index, statement in enumerate(stmts):
        if isinstance(statement, frog_ast.ReturnStatement):
            return stmts[: index + 1]
        if not _contains_return(statement):
            continue
        if keep_loop_returns and isinstance(statement, loop_types):
            continue
        if not isinstance(statement, frog_ast.IfStatement):
            where = (
                "inside a loop"
                if isinstance(statement, loop_types)
                else f"inside the statement {statement}"
            )
            raise InliningError(
                f"cannot inline {callee}: it has a return {where}. The engine"
                " inlines such a method only where the caller returns the"
                f" call's value (`return {callee}(...);`), or once each of"
                " its returns ends a path through its body; return once,"
                " after the loop (an engine limit)."
            )
        rest = stmts[index + 1 :]
        blocks = list(statement.blocks)
        if not statement.has_else_block():
            blocks.append(frog_ast.Block([]))
        budget[0] -= len(rest) * len(blocks)
        if budget[0] < 0:
            raise InliningError(
                f"cannot inline {callee}: making each of its returns end a path"
                " copies the statements after an if into each branch, and its"
                " ifs that return on some paths but not all need too many"
                " copies (an engine limit)."
            )
        new_blocks = [
            frog_ast.Block(
                _returns_at_path_ends(
                    list(block.statements) + copy.deepcopy(rest),
                    callee,
                    keep_loop_returns,
                    budget,
                )
            )
            for block in blocks
        ]
        return stmts[:index] + [
            frog_ast.IfStatement(list(statement.conditions), new_blocks)
        ]
    return stmts


def _replace_returns_in_if(
    if_stmt: frog_ast.IfStatement,
    call_exp: frog_ast.FuncCall,
    call_site_stmt: frog_ast.Statement,
) -> frog_ast.IfStatement:
    """Replace each leaf return in an IfStatement with the call-site
    statement, substituting the call expression with the return value."""
    new_blocks: list[frog_ast.Block] = []
    for block in if_stmt.blocks:
        if not block.statements:
            new_blocks.append(block)
            continue
        last = block.statements[-1]
        if isinstance(last, frog_ast.ReturnStatement):
            # deepcopy creates a fresh statement; find the FuncCall in the
            # copy by equality so ReplaceTransformer can match by identity.
            copied_stmt = copy.deepcopy(call_site_stmt)

            def _matches_call(
                n: frog_ast.ASTNode, target: frog_ast.FuncCall = call_exp
            ) -> bool:
                return isinstance(n, frog_ast.FuncCall) and n == target

            call_in_copy = SearchVisitor(_matches_call).visit(copied_stmt)
            if call_in_copy is not None:
                changed = ReplaceTransformer(call_in_copy, last.expression).transform(
                    copied_stmt
                )
            else:
                changed = copied_stmt
            new_blocks.append(frog_ast.Block(list(block.statements[:-1]) + [changed]))
        elif isinstance(last, frog_ast.IfStatement):
            inner = _replace_returns_in_if(last, call_exp, call_site_stmt)
            new_blocks.append(frog_ast.Block(list(block.statements[:-1]) + [inner]))
        else:
            new_blocks.append(block)
    return frog_ast.IfStatement(list(if_stmt.conditions), new_blocks)


def substitutable_argument(arg: frog_ast.Expression) -> bool:
    """True if the inliner may substitute *arg* for the callee's parameter
    instead of binding it to a variable: *arg* calls no method or function.

    A call evaluates its argument once, before the callee's body;
    substitution evaluates the argument expression wherever the callee reads
    the parameter, as often as it reads it (and not at all when it never
    reads it). A call in the argument may draw, change a challenger's
    state, or not complete, so substituting it can turn one draw into two
    or drop the call altogether (F-371). An expression without calls has no
    effect and always completes, and it gives the value it had at the call
    wherever the callee reads it, because nothing in the callee writes the
    caller's variables, as long as the callee does not assign the parameter
    itself. (``Int`` into ``ModInt`` parameters are bound separately, F-356,
    and so is a parameter the callee writes, which is its own copy of the
    argument.)
    """
    return (
        SearchVisitor[frog_ast.ASTNode](
            lambda node: isinstance(node, frog_ast.FuncCall)
        ).visit(arg)
        is None
    )


def _bind_returns(
    block: frog_ast.Block,
    return_type: frog_ast.Type,
    new_name: Callable[[], str],
) -> frog_ast.Block:
    """Rewrite every ``return e;`` in *block* (at any depth) into
    ``T r = e; return r;`` with *return_type* ``T`` and ``r`` the next name
    *new_name* gives, which must be fresh.

    The inliner replaces a call by the expression its callee returns; when
    the return type converts the returned value (an ``Int`` returned as a
    ``ModInt<q>`` is reduced modulo ``q``), the typed temporary keeps that
    conversion at the call site (F-356).
    """
    new_statements: list[frog_ast.Statement] = []
    for statement in block.statements:
        if (
            isinstance(statement, frog_ast.ReturnStatement)
            and statement.expression is not None
        ):
            temp = new_name()
            new_statements.append(
                frog_ast.Assignment(
                    copy.deepcopy(return_type),
                    frog_ast.Variable(temp),
                    statement.expression,
                )
            )
            new_statements.append(frog_ast.ReturnStatement(frog_ast.Variable(temp)))
        elif isinstance(statement, frog_ast.IfStatement):
            new_statements.append(
                frog_ast.IfStatement(
                    list(statement.conditions),
                    [
                        _bind_returns(inner, return_type, new_name)
                        for inner in statement.blocks
                    ],
                )
            )
        elif isinstance(statement, (frog_ast.NumericFor, frog_ast.GenericFor)):
            loop = copy.copy(statement)
            loop.block = _bind_returns(statement.block, return_type, new_name)
            new_statements.append(loop)
        else:
            new_statements.append(statement)
    return frog_ast.Block(new_statements)


def mentioned_names(node: frog_ast.ASTNode) -> set[str]:
    """Every name *node* mentions: each variable it references (type
    positions included) and each name it declares (parameters, fields,
    typed locals, bare declarations, ``for`` binders)."""
    names: set[str] = set()

    def _collect(inner: frog_ast.ASTNode) -> bool:
        if isinstance(inner, frog_ast.Variable):
            names.add(inner.name)
        elif isinstance(
            inner,
            (frog_ast.Parameter, frog_ast.Field, frog_ast.VariableDeclaration),
        ):
            names.add(inner.name)
        elif isinstance(inner, frog_ast.NumericFor):
            names.add(inner.name)
        elif isinstance(inner, frog_ast.GenericFor):
            names.add(inner.var_name)
        elif isinstance(inner, frog_ast.DestructuringBinding):
            names.update(inner.names)
        return False

    SearchVisitor(_collect).visit(node)
    return names


class InlineTransformer(Transformer):
    """Inline one call to a method of *method_lookup* (the first one met)
    into the node it transforms, and set ``finished``.

    The callee's body goes into the caller's block before the statement
    holding the call. Every variable the body brings in has a new name, the
    callee's locals (any depth, ``for`` binders included) and the bindings
    of parameters and returned values, made fresh against every name the
    node being transformed and the callee mention: the callee's locals are
    renamed before the arguments are put in for the parameters, so no local
    captures a name an argument reads, and a body inlined inside a block
    where an earlier inlined body's variables are in scope does not reuse
    their names (F-405)."""

    def __init__(
        self,
        method_lookup: Dict[Tuple[str, str], frog_ast.Method],
        written_scope: Optional[frog_ast.ASTNode] = None,
    ) -> None:
        self.blocks: list[frog_ast.Block] = []
        self.statement_index = 0
        self.method_lookup = method_lookup
        self.finished = False
        self._root: Optional[frog_ast.ASTNode] = None
        self._root_names: Optional[set[str]] = None
        # Where to look for writes to an argument's names (F-420): the node
        # transformed unless the caller transforms one method of a larger
        # game (`ProofEngine.apply_reduction` and `challenger.Initialize`).
        self._written_scope = written_scope

    def transform(self, node: T) -> T:
        if self._root is None:
            # The node the transformer was called on: the caller whose names
            # a new name must avoid.
            self._root = node
        return super().transform(node)

    def _caller_names(self) -> set[str]:
        if self._root_names is None:
            assert self._root is not None
            self._root_names = mentioned_names(self._root)
        return self._root_names

    def _reads_written_name(self, arg: frog_ast.Expression) -> bool:
        """True if *arg* reads a name that the game writes or rebinds
        anywhere (any method, any depth): the node being transformed (or the
        *written_scope* given), and the bodies of the methods this inliner
        inlines, whose writes reach the game only once they are inlined (a
        reduction's `challenger.Inc()` after `challenger.Test(...)`). A
        conservative test of whether the argument's value can change after
        the call."""
        names = referenced_variable_names(arg)
        if not names:
            return False
        scope = self._written_scope if self._written_scope is not None else self._root
        assert scope is not None
        return reassigns_or_rebinds(names, scope) or any(
            reassigns_or_rebinds(names, method)
            for method in self.method_lookup.values()
        )

    def transform_block(self, block: frog_ast.Block) -> frog_ast.Block:
        if self.finished:
            return block

        block_copy = copy.copy(block)
        block_copy.statements = list(block.statements)
        self.blocks.append(block_copy)
        for index, statement in enumerate(block.statements):
            self.statement_index = index
            transformed = self.transform(statement)
            if self.blocks[-1] is block_copy:
                block_copy.statements[index] = transformed  # type: ignore
        result = self.blocks.pop()
        if result is block_copy and all(
            old is new for old, new in zip(block.statements, block_copy.statements)
        ):
            return block
        return result

    def transform_field(self, field: frog_ast.Field) -> frog_ast.Field:
        # A field initializer has no block to put a callee's body in.
        # ``ProofEngine.resolve_step_game`` first moves an initializer that
        # makes an inlinable call into Initialize (F-391); an initializer
        # left here is that of a reduction resolved before it is composed.
        return field

    def transform_func_call(self, exp: frog_ast.FuncCall) -> frog_ast.FuncCall:
        is_inlinable_call = (
            isinstance(exp.func, frog_ast.FieldAccess)
            and isinstance(exp.func.the_object, frog_ast.Variable)
            and (exp.func.the_object.name, exp.func.name) in self.method_lookup
        )
        if self.finished:
            return exp

        if not is_inlinable_call:
            # The call itself isn't inlinable, but its arguments (or function
            # expression) may contain nested inlinable scheme-method calls.
            # Fall through to copy-on-write recursion so those get inlined.
            new_func = self.transform(exp.func)
            new_args: list[frog_ast.Expression] = []
            changed = new_func is not exp.func
            for arg in exp.args:
                if self.finished:
                    # A nested inline has fired; preserve remaining args as-is
                    # so the single-inline-per-pass invariant is maintained.
                    new_args.append(arg)
                    continue
                new_arg = self.transform(arg)
                if new_arg is not arg:
                    changed = True
                new_args.append(new_arg)
            if not changed:
                return exp
            new_exp = copy.copy(exp)
            new_exp.func = new_func
            new_exp.args = new_args
            return new_exp

        assert isinstance(exp.func, frog_ast.FieldAccess)
        assert isinstance(exp.func.the_object, frog_ast.Variable)

        # Lazy import to avoid a cycle with transforms/.
        # pylint: disable=import-outside-toplevel,cyclic-import
        from .transforms._base import fresh_name
        from .transforms.alpha_rename import rename_block_binders_by_name

        called_method = copy.deepcopy(
            self.method_lookup[(exp.func.the_object.name, exp.func.name)]
        )

        # Every variable the callee's body brings into the caller gets a name
        # that neither the caller nor the callee mentions (F-405). The name is
        # `obj.method@<name><index of the call's statement>` unless that is
        # taken: a call inside a block nested in an earlier inlined body can
        # sit at the same index, with the earlier body's variables in scope.
        taken = self._caller_names() | mentioned_names(called_method)
        fresh_prefix = exp.func.the_object.name + "." + exp.func.name + "@"
        fresh_suffix = str(self.statement_index)
        # Each local the callee declares, at any depth (`for` binders and
        # bare declarations included), is renamed by scope before the
        # arguments are put in for the parameters, so that no local captures
        # a name an argument reads: `if (c) { Bool b = false; return v; }`
        # with `v := b` must not return the local `b`.
        called_method.block = rename_block_binders_by_name(
            called_method.block,
            lambda local: fresh_name(fresh_prefix + local + fresh_suffix, taken),
        )
        # A call evaluates each argument once, before the callee's body, and
        # stores it in the parameter. Substituting the argument expression for
        # the parameter is the same only when the argument calls nothing
        # (`substitutable_argument`). An argument with a call is bound to a
        # variable of the parameter's type, so a draw is drawn once even when
        # the callee reads its parameter twice (F-371), and still made when
        # the callee never reads it.
        # F-356: a parameter (or return) type that contains a ModInt converts
        # an Int argument (returned value) by reducing it modulo the modulus.
        # Substituting the argument for the parameter, or the returned
        # expression for the call, would drop that reduction, so such a value
        # is bound even when it is a variable or a literal.
        # A parameter the callee writes (assigns, samples into, writes an
        # element of, inserts into with `<-uniq`, or rebinds) is bound too:
        # arguments are passed by value, so the callee's parameter is its own
        # copy. Substituting the argument would turn the callee's write into a
        # write to the caller's variable (`x = 0^n;` becoming `y = 0^n;`, or
        # `X[k] = v;` writing the caller's map).
        # F-420: a parameter read in a type of the callee's body (a modulus,
        # a length, an array size) is bound when its argument reads a
        # variable the game writes. A type is read when its declaration runs:
        # after `ModInt<k> v;` every store into `v` reduces modulo the value
        # `k` had then. Substituted, the type would name the game's variable
        # (`ModInt<c> v;`), and a later store `v = a;` would read `c` in no
        # way the passes see, so a write to `c` could be moved in front of
        # the store or the declaration merged with the store after the write.
        # Bound, the type names a variable nothing writes.
        body_type_names = type_position_names(called_method.block)
        # The pipeline forwards a binding when it provably keeps its value.
        bindings: list[frog_ast.Statement] = []
        arguments: frog_ast.Namespace = {}
        for param, arg in zip(called_method.signature.parameters, exp.args):
            if (
                type_contains_mod_int(param.type)
                or not substitutable_argument(arg)
                or reassigns_or_rebinds({param.name}, called_method.block)
                or (param.name in body_type_names and self._reads_written_name(arg))
            ):
                bound = fresh_name(fresh_prefix + param.name + fresh_suffix, taken)
                bindings.append(
                    frog_ast.Assignment(
                        copy.deepcopy(param.type),
                        frog_ast.Variable(bound),
                        copy.deepcopy(arg),
                    )
                )
                arguments[param.name] = frog_ast.Variable(bound)
            else:
                arguments[param.name] = arg
        transformed_method = InstantiationTransformer(arguments).transform(
            called_method
        )
        return_type = called_method.signature.return_type
        if type_contains_mod_int(return_type):
            returns_bound = [0]

            def return_name() -> str:
                index = returns_bound[0]
                returns_bound[0] += 1
                return fresh_name(f"{fresh_prefix}return{fresh_suffix}_{index}", taken)

            transformed_method = copy.copy(transformed_method)
            transformed_method.block = _bind_returns(
                transformed_method.block, return_type, return_name
            )

        # Every return of the callee must end a path through its body, so
        # that each is replaced by the caller's statement below and none
        # returns from the caller (F-436). A callee that returns a value must
        # return on every path: on a path that runs off its end the caller's
        # statement would be dropped and the caller would go on (F-410). A
        # Void callee's call is a statement of its own, which is dropped on
        # every path (a return, which the type checker refuses there, becomes
        # the statement with the call replaced by the returned expression).
        callee_name = f"{exp.func.the_object.name}.{exp.func.name}"
        call_site_stmt = self.blocks[-1].statements[self.statement_index]
        normalized = _returns_at_path_ends(
            list(transformed_method.block.statements),
            callee_name,
            keep_loop_returns=isinstance(call_site_stmt, frog_ast.ReturnStatement)
            and call_site_stmt.expression is exp,
        )
        if not isinstance(
            return_type, frog_ast.Void
        ) and not block_unconditionally_returns(frog_ast.Block(normalized)):
            raise InliningError(
                f"cannot inline {callee_name}: a path through it does not end"
                f" in a return, but it returns {return_type}. A method that"
                " returns a value must return on every path; end each path"
                " with a return, or the method with one."
            )

        block_to_transform = self.blocks.pop()

        statements_so_far = list(block_to_transform.statements[: self.statement_index])

        statements_after = list(
            block_to_transform.statements[self.statement_index + 1 :]
        )

        if not normalized:
            # Empty method body (e.g. a Void Initialize with no statements):
            # the call does nothing once its arguments are evaluated, so the
            # call site is replaced by the bindings alone. An argument that
            # makes a call still runs once (F-403): its draw may not complete,
            # or may change a challenger's state.
            self.blocks.append(
                frog_ast.Block(statements_so_far + bindings + statements_after)
            )
            self.finished = True
            return exp

        # After the normalization above, normalized[:-1] holds no return,
        # except inside a loop where the caller's statement is `return exp;`.
        statements_so_far += bindings + list(normalized[:-1])

        final_statement = normalized[-1]

        if isinstance(final_statement, frog_ast.ReturnStatement):
            returned_exp = final_statement.expression

            changed_statement = ReplaceTransformer(exp, returned_exp).transform(
                call_site_stmt
            )

            self.blocks.append(
                frog_ast.Block(
                    statements_so_far + [changed_statement] + statements_after
                )
            )
        elif isinstance(final_statement, frog_ast.IfStatement):
            # All returns are at leaves of this if-else tree. Each leaf
            # `return X` is rewritten to the call-site statement with the
            # call replaced by X. When the call site is a *typed declaration*
            # `Type v = call(...)`, that would place a fresh `Type v = X`
            # declaration inside every branch. If `v` is then used after the
            # if (e.g. `... = AK.Decaps(...); if (g) return None; return v;`),
            # those branch-local declarations break block-scoped copy /
            # dead-code transforms (FrogLang hoists declarations to method
            # scope, but RedundantCopy/InlineSingleUseVariable only scan the
            # current block). Hoist the declaration out of the branches and
            # emit plain (untyped) assignments at the leaves instead, which
            # those transforms handle correctly.
            # A typed draw (`T v <- T \ call(...);`) declares its variable
            # too: copied into each leaf with its type, it declared `v` only
            # inside the branches, and a later read of `v` named a variable
            # declared nowhere in scope (F-437).
            decl_stmts: list[frog_ast.Statement] = []
            site_stmt: frog_ast.Statement = call_site_stmt
            if (
                isinstance(
                    call_site_stmt,
                    (frog_ast.Assignment, frog_ast.Sample, frog_ast.UniqueSample),
                )
                and call_site_stmt.the_type is not None
            ):
                if not isinstance(call_site_stmt.var, frog_ast.Variable):
                    raise InliningError(
                        f"cannot inline {callee_name} in {call_site_stmt}: the"
                        " statement declares something other than a variable"
                    )
                decl_stmts = [
                    frog_ast.VariableDeclaration(
                        call_site_stmt.the_type, call_site_stmt.var.name
                    )
                ]
                site_stmt = copy.copy(call_site_stmt)
                site_stmt.the_type = None
            new_if = _replace_returns_in_if(
                final_statement,
                exp,
                site_stmt,
            )
            self.blocks.append(
                frog_ast.Block(
                    statements_so_far + decl_stmts + [new_if] + statements_after
                )
            )
        else:
            self.blocks.append(
                frog_ast.Block(statements_so_far + [final_statement] + statements_after)
            )

        self.finished = True

        return exp


_OPAQUE_Z3_SORT = z3.DeclareSort("Opaque")


def _z3_var_for_type(name: str, var_type: frog_ast.Type) -> z3.ExprRef:
    """Create a Z3 variable of the appropriate sort for a FrogLang type."""
    # NOTE (F-106): ``IntType`` maps to ``z3.Int`` (unbounded integers, the
    # exact FrogLang semantics), but ``ModIntType`` does NOT.  ``ModInt<q>``
    # arithmetic reduces mod q, which ``z3.Int`` does not model, so encoding
    # `+`/`-`/`*` over a z3.Int makes wraparound-true conditions falsely
    # unsat.  Modelling a ModInt value as an uninterpreted opaque constant is
    # a sound over-approximation (Z3 treats it as a free variable, so it can
    # only ever prove FEWER formulas UNSAT, never more): arithmetic over two
    # opaque consts raises in Z3 and falls back to "untranslatable", while
    # genuine same-atom equality (``x == x``) is still recognised.
    if isinstance(var_type, frog_ast.IntType):
        return z3.Int(name)
    if isinstance(var_type, frog_ast.BoolType):
        return z3.Bool(name)
    return z3.Const(name, _OPAQUE_Z3_SORT)


# SOUNDNESS: Z3FormulaVisitor models AST sub-expressions it cannot translate
# natively (FuncCall, BinaryOperation type mismatches like `||` over BitString)
# as memoized opaque Z3 constants keyed on the AST. Two textually identical
# occurrences in the same expression -- and across two visitor invocations on
# two games -- map to the same Z3 const, so propositional reasoning over the
# atoms is sound when (and only when) every such occurrence denotes the same
# value. That holds for deterministic FuncCalls trivially. It does NOT hold
# for non-deterministic FuncCalls (e.g. `KEM.KeyGen()`): two textual copies
# would denote independent samples, but memoization would unsoundly equate
# them. Callers MUST refuse to use this visitor when either expression
# contains a non-deterministic call (see `transforms._base.has_nondeterministic_call`).
class Z3FormulaVisitor(Visitor[z3.AstRef]):
    # Don't just append Int(var.name), need mapping from name to new name in this formula
    def __init__(
        self,
        type_map: NameTypeMap,
        variable_version_map: Optional[dict[str, int]] = None,
        opaque_func_call_fallback: bool = False,
        proof_namespace: Optional[frog_ast.Namespace] = None,
    ) -> None:
        self.stack: list[Any] = []
        self.type_map = type_map
        self.variable_version_map = variable_version_map
        # Opt-in: when True, FuncCall expressions and BinaryOperations whose
        # operand types Z3 cannot mix (e.g. `||` over BitString operands)
        # are modelled as memoized opaque Z3 constants instead of None.
        # Used by the equivalence-check escape hatch for return-expression
        # diffs. See the SOUNDNESS comment above the class. Existing
        # callers (e.g. canonicalization transforms RemoveUnreachable,
        # ApplyAssumptions) leave this False to preserve their pre-existing
        # "untranslatable -> None" behavior.
        self.opaque_func_call_fallback = opaque_func_call_fallback
        # Defense-in-depth for `opaque_func_call_fallback=True`: when a
        # namespace is provided, `visit()` refuses (returns None) on any
        # expression containing a non-deterministic call. The primary guard
        # lives in `_z3_check_expression_pair`; this is the in-visitor
        # backstop so future callers that opt into the fallback cannot
        # silently reintroduce unsoundness by skipping the precondition.
        self.proof_namespace = proof_namespace
        self._opaque_atoms: dict[str, z3.AstRef] = {}
        self._opaque_num = 0

    def visit(self, visiting_node: frog_ast.ASTNode) -> Optional[z3.AstRef]:
        if (
            self.opaque_func_call_fallback
            and self.proof_namespace is not None
            and isinstance(visiting_node, frog_ast.Expression)
        ):
            # Lazy import to avoid a cycle with transforms/_base.py.
            # pylint: disable=import-outside-toplevel,cyclic-import
            from .transforms._base import has_nondeterministic_call

            if has_nondeterministic_call(
                visiting_node, self.proof_namespace, self.type_map
            ):
                self.stack = []
                return None
        return super().visit(visiting_node)

    def _intern_opaque(
        self,
        node: frog_ast.ASTNode,
        sort: z3.SortRef = _OPAQUE_Z3_SORT,
    ) -> z3.AstRef:
        """Return a memoized opaque Z3 constant for *node*. Two
        structurally identical nodes (same `str(node)`, which traverses
        the AST) under the same SSA `variable_version_map` share the
        constant. The chosen `sort` defaults to the project-wide opaque
        uninterpreted sort. Pass `z3.BoolSort()` for nodes whose AST type
        is Bool (so the result composes cleanly inside `&&`/`||` chains).

        Z3 interns constants by `(name, sort)`, so two visitor instances
        that produce the same memo key produce constants Z3 treats as
        the same atom -- which is what `_z3_residual_equivalence` relies
        on when comparing formulas built independently for two games.
        """
        version_key = str(sorted((self.variable_version_map or {}).items()))
        sort_key = sort.name() if hasattr(sort, "name") else str(sort)
        key = f"{sort_key}@{version_key}@{str(node)}"
        if key in self._opaque_atoms:
            return self._opaque_atoms[key]
        # Use the FULL structural key as the Z3 const name. Z3 interns
        # constants by `(name, sort)`, so two visitor instances producing
        # the same key yield the same Z3 constant; using the full key
        # (rather than a truncated hash) guarantees no accidental atom
        # collisions between structurally distinct sub-expressions.
        atom = z3.Const(f"@@@opaque@{key}", sort)
        self._opaque_num += 1
        self._opaque_atoms[key] = atom
        return atom

    def result(self) -> Optional[z3.AstRef]:
        value = self.stack[-1] if self.stack else None
        self.stack = []
        return value

    def set_type_map(self, type_map: NameTypeMap) -> None:
        self.type_map = type_map

    def set_variable_version_map(self, version_map: dict[str, int]) -> None:
        self.variable_version_map = version_map

    def visit_variable(self, var: frog_ast.Variable) -> None:
        name = var.name
        if self.variable_version_map and name in self.variable_version_map:
            name = f"{name}@z3@{self.variable_version_map[name]}"
        var_type = self.type_map.get(var.name)
        # ModIntType is deliberately NOT modelled as z3.Int -- see _z3_var_for_type
        # (F-106): mod-q arithmetic differs from unbounded Int, so a ModInt is
        # interned as an opaque const (the final ``else`` branch) instead.
        if isinstance(var_type, frog_ast.IntType):
            self.stack.append(z3.Int(name))
        elif isinstance(var_type, frog_ast.BoolType):
            self.stack.append(z3.Bool(name))
        elif isinstance(var_type, frog_ast.ProductType):
            components = tuple(
                _z3_var_for_type(f"{name}@{i}", t) for i, t in enumerate(var_type.types)
            )
            self.stack.append(components)
        else:
            self.stack.append(z3.Const(name, _OPAQUE_Z3_SORT))

    def visit_integer(self, node: frog_ast.Integer) -> None:
        self.stack.append(node.num)

    def visit_boolean(self, node: frog_ast.Boolean) -> None:
        self.stack.append(node.bool)

    def leave_tuple(self, node: frog_ast.Tuple) -> None:
        n = len(node.values)
        items = []
        for _ in range(n):
            items.append(self.stack.pop() if self.stack else None)
        items.reverse()
        if any(item is None for item in items):
            self.stack.append(None)
        else:
            self.stack.append(tuple(items))

    def leave_product_type(self, node: frog_ast.ProductType) -> None:
        # A ProductType can reach the formula visitor in EXPRESSION position:
        # instantiation converts an all-Variable tuple literal (e.g. an
        # inlined oracle argument `[ss, ct]`) into a ProductType because
        # Variable is both Expression and Type. Without this handler the
        # node's visited children leaked onto the stack (the same defect the
        # Slice handler fixes above), so an enclosing equality popped the two
        # nearest components and produced a WRONG formula -- e.g.
        # `[a, b] == [c, d]` became `c == d`. Treat it exactly like a Tuple
        # literal: pop one item per member and push the component tuple.
        # NormalizeProductLiteral rewrites these nodes to Tuples during
        # canonicalization; this handler is defense-in-depth for visitor
        # uses on not-yet-normalized ASTs.
        n = len(node.types)
        items = []
        for _ in range(n):
            items.append(self.stack.pop() if self.stack else None)
        items.reverse()
        if any(item is None for item in items):
            self.stack.append(None)
        else:
            self.stack.append(tuple(items))

    def leave_set(self, node: frog_ast.Set) -> None:
        # Set literals are not modeled. Without this handler the elements
        # leaked onto the stack, so `{a, b} == {c, b}` encoded as `c == b`.
        # Pop them and intern the whole literal as an opaque atom, like a
        # Set-typed variable. An untranslatable element (e.g. a call) refuses.
        items = [self.stack.pop() if self.stack else None for _ in node.elements]
        if any(item is None for item in items):
            self.stack.append(None)
        else:
            # Deliberately not gated on `opaque_func_call_fallback`, unlike
            # `leave_slice` / `leave_bit_string_literal`: `in` / `subsets`
            # atoms and Set-typed variables are encoded ungated too.
            self.stack.append(self._intern_opaque(node))

    def _leave_member_access(
        self,
        node: frog_ast.FieldAccess | frog_ast.GroupGenerator | frog_ast.GroupOrder,
    ) -> None:
        # Member accesses are not modeled. Without a handler the receiver's
        # item stood for the whole access, so `G.generator == G.identity`
        # encoded as `G == G` and Z3 proved it. Pop the receiver and intern
        # the whole access as one opaque atom: distinct members get distinct
        # atoms, and the key's SSA versions give `M.keys` a new atom after
        # a write to `M`. An untranslatable receiver (e.g. a call) refuses.
        receiver = self.stack.pop() if self.stack else None
        if receiver is None:
            self.stack.append(None)
        else:
            self.stack.append(self._intern_opaque(node))

    def leave_field_access(self, node: frog_ast.FieldAccess) -> None:
        self._leave_member_access(node)

    def leave_group_generator(self, node: frog_ast.GroupGenerator) -> None:
        self._leave_member_access(node)

    def leave_group_order(self, node: frog_ast.GroupOrder) -> None:
        self._leave_member_access(node)

    def leave_array_access(self, _node: frog_ast.ArrayAccess) -> None:
        index = self.stack.pop() if self.stack else None
        array = self.stack.pop() if self.stack else None
        element = None
        if isinstance(array, tuple):
            if isinstance(index, int) and 0 <= index < len(array):
                element = array[index]
        self.stack.append(element)

    def leave_slice(self, node: frog_ast.Slice) -> None:
        # Bit-slicing is not modelled in Z3 here. Previously the Slice node had
        # NO handler at all, so its three visited children (array, start, end)
        # were left on the stack and `result()` returned the topmost -- the
        # END expression -- as the slice's "formula". Two slices of the same
        # width (`(a||b)[0:2n]` and `(a||c)[0:2n]`) then collapsed to the same
        # atom and compared *equal*, a soundness hole. Pop the three children
        # and intern the WHOLE slice as a single opaque atom: structurally
        # distinct slices get distinct atoms (sound; merely incomplete -- the
        # genuine `(a||b)[0:|a|]=a` identity is handled by the AST pass).
        children = [self.stack.pop() if self.stack else None for _ in range(3)]
        if self.opaque_func_call_fallback and not any(c is None for c in children):
            self.stack.append(self._intern_opaque(node))
        else:
            self.stack.append(None)

    def leave_bit_string_literal(self, node: frog_ast.BitStringLiteral) -> None:
        # A bitstring literal (`0^n` / `1^n`) is a deterministic constant not
        # modelled natively in Z3. Its `length` child was visited and left on
        # the stack; pop it. With opaque fallback on, intern the WHOLE literal
        # as a memoized opaque atom so two structurally identical literals
        # share an atom (`0^n` == `0^n`), while distinct ones (`0^n` vs `1^n`,
        # `0^n` vs `0^m`) get distinct atoms. Without a handler the `length`
        # subexpression masqueraded as the literal's value, so `t == [0^n, 0^n]`
        # produced `t@0 == n` -- an opaque-vs-Int sort-mismatch crash when
        # compared against an opaque tuple component (issue #235).
        if self.stack:
            self.stack.pop()
        if self.opaque_func_call_fallback:
            self.stack.append(self._intern_opaque(node))
        else:
            self.stack.append(None)

    def leave_unary_operation(self, operation: frog_ast.UnaryOperation) -> None:
        if operation.operator == frog_ast.UnaryOperators.SIZE:
            # `|x|` is not modelled, but the operand's visited item must
            # still be popped: leaving it on the stack misaligns every
            # enclosing operation's pops (the same stack-discipline defect
            # the Slice handler above describes).
            if self.stack:
                self.stack.pop()
            self.stack.append(None)
            return
        if not self.stack:
            self.stack.append(None)
            return

        val = self.stack.pop()
        if val is None:
            self.stack.append(None)
            return

        try:
            if operation.operator == frog_ast.UnaryOperators.NOT:
                self.stack.append(z3.Not(val))
            else:
                self.stack.append(-val)
        except (z3.Z3Exception, TypeError):
            # The operand has a sort the operator does not accept: a ModInt
            # (modelled as an opaque constant, never as an integer) under
            # `-`, or a non-Bool under `!`. Fall back exactly as
            # leave_binary_operation does instead of crashing.
            if self.opaque_func_call_fallback:
                self.stack.append(self._intern_opaque(operation))
            else:
                self.stack.append(None)

    def leave_binary_operation(self, operation: frog_ast.BinaryOperation) -> None:
        operators = {
            frog_ast.BinaryOperators.ADD: operator.add,
            frog_ast.BinaryOperators.SUBTRACT: operator.sub,
            frog_ast.BinaryOperators.MULTIPLY: operator.mul,
            frog_ast.BinaryOperators.DIVIDE: operator.truediv,
            frog_ast.BinaryOperators.EQUALS: operator.eq,
            frog_ast.BinaryOperators.NOTEQUALS: operator.ne,
            frog_ast.BinaryOperators.LT: operator.lt,
            frog_ast.BinaryOperators.GT: operator.gt,
            frog_ast.BinaryOperators.GEQ: operator.ge,
            frog_ast.BinaryOperators.LEQ: operator.le,
            frog_ast.BinaryOperators.OR: z3.Or,
            frog_ast.BinaryOperators.AND: z3.And,
        }
        right_item = self.stack.pop() if self.stack else None
        left_item = self.stack.pop() if self.stack else None
        if (
            right_item is not None
            and left_item is not None
            and operation.operator
            in set([frog_ast.BinaryOperators.IN, frog_ast.BinaryOperators.SUBSETS])
        ):
            # A set membership/subset test is a deterministic Bool that Z3
            # cannot model natively, so intern the WHOLE operation as a
            # memoized opaque Bool atom keyed on its full structural string
            # (plus the SSA version map). Two structurally identical tests
            # under the same versions share the atom -- so `(k in S) || !(k in
            # S)` still resolves -- while distinct tests (`k in S` vs `k2 in
            # S`) get distinct atoms.
            #
            # SOUNDNESS (F-330/F-331): the previous code asserted
            # `variable_version_map is not None` (crashing the residual
            # escape hatch, which builds the visitor with no version map --
            # F-330) and named the atom `@@@unknown_boolean{counter}` from a
            # PER-INSTANCE counter. `_z3_check_expression_pair` builds one
            # visitor per game, so both counters started at 0 and `k in S`
            # (game 1) collided with `k2 in S` (game 2) as the same atom -- a
            # cross-instance false accept (F-331). Structural interning via
            # `_intern_opaque` fixes both: it tolerates a None version map and
            # its Z3 const name is the structural key, so cross-instance
            # atoms match iff the expressions match.
            self.stack.append(self._intern_opaque(operation, sort=z3.BoolSort()))
            return

        # Handle tuple equality/inequality
        if isinstance(left_item, tuple) and isinstance(right_item, tuple):
            if len(left_item) != len(right_item):
                self.stack.append(None)
                return
            if operation.operator == frog_ast.BinaryOperators.EQUALS:
                self.stack.append(
                    z3.And(*(l == r for l, r in zip(left_item, right_item)))
                )
                return
            if operation.operator == frog_ast.BinaryOperators.NOTEQUALS:
                self.stack.append(
                    z3.Or(*(l != r for l, r in zip(left_item, right_item)))
                )
                return
            self.stack.append(None)
            return

        if (
            operation.operator == frog_ast.BinaryOperators.DIVIDE
            and isinstance(left_item, int)
            and isinstance(right_item, int)
        ):
            # Two Python integers would be divided by Python's true division:
            # a float, not FrogLang's integer division, and an exception for
            # `c / 0` (an unspecified value determined by its operands, which
            # Symbolic Computation leaves unfolded). Not modelled.
            if self.opaque_func_call_fallback:
                self.stack.append(self._intern_opaque(operation))
            else:
                self.stack.append(None)
            return

        if (
            right_item is not None
            and left_item is not None
            and not isinstance(left_item, str)
            and not isinstance(right_item, str)
            and not isinstance(left_item, tuple)
            and not isinstance(right_item, tuple)
            and operation.operator in operators
        ):
            try:
                self.stack.append(operators[operation.operator](left_item, right_item))
            except (z3.Z3Exception, TypeError):
                # Z3 rejects this operator/operand combination (e.g.
                # `||` over BitString operands modelled as opaque consts:
                # `z3.Or` expects Bool args). Fall back to an opaque atom
                # only when explicitly opted in; otherwise preserve the
                # historical "untranslatable -> None" behavior so existing
                # canonicalization transforms (RemoveUnreachable,
                # ApplyAssumptions) that use this visitor unchanged.
                if self.opaque_func_call_fallback:
                    self.stack.append(self._intern_opaque(operation))
                else:
                    self.stack.append(None)
        else:
            self.stack.append(None)

    def leave_func_call(self, node: frog_ast.FuncCall) -> None:
        # A FuncCall pushes one stack item per child: one for `func` (which
        # itself recurses through e.g. a `FieldAccess` whose receiver
        # `visit_variable` pushes one item), plus one per arg. We must pop
        # all of them so the FuncCall contributes exactly one net stack item
        # (the visitor contract that every expression leaves the stack one
        # taller). The opt-out path historically *failed* to do this: it
        # returned without popping, leaking the children and leaving the
        # last-visited argument on top of the stack. Consumers then read
        # that leaked argument as the FuncCall's "formula" (the comment here
        # used to claim they saw None, but they did not), which is both
        # semantically wrong and frequently ill-sorted -- a non-Bool atom
        # used as a Bool condition crashes downstream Z3 combinators
        # (z3.And / z3.Not / Solver.add) with "sort mismatch" or "cannot be
        # converted into a Z3 Boolean value".
        n = 1 + len(node.args)
        popped = [self.stack.pop() if self.stack else None for _ in range(n)]
        # Opt-out (the default for canonicalization callers such as
        # RemoveUnreachable and ApplyAssumptions): model a FuncCall as
        # untranslatable. Returning None is the sound, conservative choice --
        # those callers already treat None as "cannot reason about this
        # expression" and simply decline to fire. Crucially, this avoids
        # treating a (by-default non-deterministic) call as a fixed value.
        if not self.opaque_func_call_fallback:
            self.stack.append(None)
            return
        # Opt-in (equivalence-check escape hatch): memoize the call as an
        # opaque atom. If any popped child is None, propagate failure rather
        # than papering over an upstream translation gap. Determinism is
        # enforced outside the visitor by the equivalence helper, which
        # refuses to invoke us on expressions with non-deterministic calls.
        if any(item is None for item in popped):
            self.stack.append(None)
            return
        self.stack.append(self._intern_opaque(node))


class AllConstantFieldAccesses(Visitor[bool]):
    def __init__(self, tuple_name: str):
        self.tuple_name = tuple_name
        self.all_constant = True

    def result(self) -> bool:
        return self.all_constant

    def visit_array_access(self, array_access: frog_ast.ArrayAccess) -> None:
        if not isinstance(array_access.the_array, frog_ast.Variable):
            return
        if array_access.the_array.name != self.tuple_name:
            return
        if not isinstance(array_access.index, frog_ast.Integer):
            self.all_constant = False

    def visit_assignment(self, assignment: frog_ast.Assignment) -> None:
        if not isinstance(assignment.var, frog_ast.Variable):
            return
        if assignment.var.name != self.tuple_name:
            return
        if frog_ast.tuple_literal_values(assignment.value) is None:
            self.all_constant = False

    def visit_sample(self, sample: frog_ast.Sample) -> None:
        self._decline_on_whole_var_write(sample.var)

    def visit_unique_sample(self, sample: frog_ast.UniqueSample) -> None:
        self._decline_on_whole_var_write(sample.var)

    def _decline_on_whole_var_write(self, target: frog_ast.ASTNode) -> None:
        # F-322: a whole-variable sample of the tuple (``v <- ...`` /
        # ``v <-uniq[S] ...``) draws the aggregate atomically; ExpandTuple
        # cannot split it into per-component draws (an element sample
        # ``v[0] <- T`` keeps its ArrayAccess lvalue and is handled by
        # ``visit_array_access``). Decline so the field/local is left intact.
        if isinstance(target, frog_ast.Variable) and target.name == self.tuple_name:
            self.all_constant = False


class FieldOrderingVisitor(Visitor[dict[str, str]]):
    def __init__(self) -> None:
        self.field_num = 0
        self.fields: list[str] = []
        self.field_rename_map: dict[str, str] = {}
        self.in_initialize = False

    def result(self) -> dict[str, str]:
        # Some fields may not be used anywhere apart from Initialize
        # so we will just name any remaining ones sequentially w.r.t to definition order
        for field_name in self.fields:
            if field_name not in self.field_rename_map:
                self.field_num += 1
                self.field_rename_map[field_name] = f"field{self.field_num}"
        return self.field_rename_map

    def visit_method_signature(
        self, method_signature: frog_ast.MethodSignature
    ) -> None:
        if method_signature.name == "Initialize":
            self.in_initialize = True

    def leave_method(self, __: frog_ast.Method) -> None:
        self.in_initialize = False

    def visit_field(self, field: frog_ast.Field) -> None:
        self.fields.append(field.name)

    def visit_variable(self, var: frog_ast.Variable) -> None:
        if (
            var.name in self.fields
            and var.name not in self.field_rename_map
            and not self.in_initialize
        ):
            self.field_num += 1
            self.field_rename_map[var.name] = f"field{self.field_num}"


@dataclass
class NameTypePair:
    name: str
    type: frog_ast.Type


class NameTypeMap:
    def __init__(self) -> None:
        self.type_map: list[NameTypePair] = []

    def set(self, name: str, the_type: frog_ast.Type) -> None:
        for index, item in enumerate(self.type_map):
            if item.name == name:
                self.type_map[index] = NameTypePair(item.name, the_type)
                return
        self.type_map.append(NameTypePair(name=name, type=the_type))

    def get(self, name: str) -> Optional[frog_ast.Type]:
        for item in self.type_map:
            if item.name == name:
                return item.type
        return None

    def remove(self, name: str) -> None:
        for index, item in enumerate(self.type_map):
            if item.name == name:
                del self.type_map[index]
                return

    def __add__(self, other: NameTypeMap) -> NameTypeMap:
        new_map = NameTypeMap()
        for val in self.type_map:
            new_map.set(val.name, val.type)
        for val in other.type_map:
            new_map.set(val.name, val.type)
        return new_map


def with_proof_let_types(
    type_map: NameTypeMap, proof_let_types: Optional[NameTypeMap]
) -> NameTypeMap:
    """*type_map* (a game's declarations) with *proof_let_types* filled in
    underneath it.

    A proof's ``let:`` names are the outer scope of every game in the proof,
    so a name the game declares itself (a field, parameter or local) keeps
    the game's type, and a ``let:`` type applies only to a name the game
    does not declare. ``NameTypeMap.__add__`` lets its right operand win, so
    the old ``type_map + proof_let_types`` let a ``let:`` entry that is not
    passed to the game retype a same-named game field (F-361: a field
    ``GroupElem<H> t`` read as the let ``GroupElem<G> t`` folded
    ``(t ^ x) ^ y`` into ``t ^ (x * y)`` in the wrong group order).
    """
    if proof_let_types is None:
        return type_map
    return proof_let_types + type_map


F = TypeVar("F", bound=Callable[..., Any])


def _test_stop(func: F) -> F:
    def wrapper(self: GetTypeMapVisitor, param: frog_ast.ASTNode) -> None:
        if param is self.stopping_point:
            self.stopped = True
        if not self.stopped:
            func(self, param)

    return cast(F, wrapper)


class GetTypeMapVisitor(Visitor[NameTypeMap]):
    def __init__(self, stopping_point: frog_ast.ASTNode):
        self.stopping_point = stopping_point
        self.stopped = False
        self.type_map = NameTypeMap()

    def result(self) -> NameTypeMap:
        return self.type_map

    @_test_stop
    def visit_field(self, field: frog_ast.Field) -> None:
        self.type_map.set(field.name, field.type)

    @_test_stop
    def visit_assignment(self, assignment: frog_ast.Assignment) -> None:
        if assignment.the_type is not None:
            assert isinstance(assignment.var, frog_ast.Variable)
            self.type_map.set(assignment.var.name, assignment.the_type)

    @_test_stop
    def visit_sample(self, sample: frog_ast.Sample) -> None:
        if sample.the_type is not None:
            assert isinstance(sample.var, frog_ast.Variable)
            self.type_map.set(sample.var.name, sample.the_type)

    @_test_stop
    def visit_unique_sample(self, unique_sample: frog_ast.UniqueSample) -> None:
        if unique_sample.the_type is not None:
            assert isinstance(unique_sample.var, frog_ast.Variable)
            self.type_map.set(unique_sample.var.name, unique_sample.the_type)

    @_test_stop
    def visit_variable_declaration(
        self, variable_declaration: frog_ast.VariableDeclaration
    ) -> None:
        self.type_map.set(variable_declaration.name, variable_declaration.type)

    @_test_stop
    def visit_parameter(self, parameter: frog_ast.Parameter) -> None:
        self.type_map.set(parameter.name, parameter.type)

    @_test_stop
    def visit_ast_node(self, node: frog_ast.ASTNode) -> None:
        pass


def build_game_type_map(
    game: frog_ast.Game, proof_let_types: Optional[NameTypeMap] = None
) -> NameTypeMap:
    """Build a NameTypeMap containing all variable types declared in a game.

    Collects types from fields, method parameters, assignments, and samples.
    Optionally merges with proof-level let types, which apply only to names
    the game does not declare (:func:`with_proof_let_types`).

    WARNING: this map is *game-wide and scope-blind*. Because
    :meth:`NameTypeMap.set` is last-write-wins, a parameter or local named
    ``x`` in one method silently overwrites a same-named binding of a
    *different* type in a sibling method. A transform that looks up the type
    of a bare name appearing inside a specific method body must NOT use this
    map -- it would read a sibling method's type (audit
    F-255/F-256/F-261/F-263/F-269/F-270/F-287/F-308). Use
    :func:`build_method_type_map` (or the :class:`MethodScopedTypeMapMixin`)
    for that. This function remains correct for callers that only need the
    game's *fields* (module-global, one type each) or that genuinely want the
    union of all declarations regardless of scope.
    """
    # Use a dummy stopping point that won't match any real node to collect everything
    dummy = frog_ast.Boolean(True)
    type_map = GetTypeMapVisitor(dummy).visit(game)
    return with_proof_let_types(type_map, proof_let_types)


def build_method_type_map(
    game: frog_ast.Game,
    method: frog_ast.Method,
    proof_let_types: Optional[NameTypeMap] = None,
) -> NameTypeMap:
    """Build a NameTypeMap scoped to a single *method* of *game*.

    Contains the game's fields (module-global) plus only *method*'s own
    parameters and local declarations -- crucially NOT other methods'
    params/locals. A method-local binding shadowing a field name wins within
    the method. Optionally merges proof-level let types, which apply only to
    names neither the game nor the method declares
    (:func:`with_proof_let_types`, as in :func:`build_game_type_map`).

    This is the sound, scope-correct replacement for
    :func:`build_game_type_map` whenever a transform reasons about the type of
    a *bare name* appearing inside a method body. The flat game-wide map
    conflated same-named parameters across sibling methods, letting one
    method's declaration launder a wrong type onto another's operand -- an
    unsound rewrite (audit F-256/F-261/F-263/F-270/F-308) as well as a
    completeness-corrupting one (F-255/F-269/F-287).
    """
    dummy = frog_ast.Boolean(True)
    field_map = NameTypeMap()
    for field in game.fields:
        field_map.set(field.name, field.type)
    method_map = GetTypeMapVisitor(dummy).visit(method)
    # field_map + method_map: a method-local shadowing a field wins; both
    # shadow a proof let of the same name.
    return with_proof_let_types(field_map + method_map, proof_let_types)


def type_contains_mod_int(the_type: Optional[frog_ast.ASTNode]) -> bool:
    """True if a value of *the_type* has a ``ModInt`` part (the type itself,
    or an element, key, value, component or range of it).

    These are the types an ``Int`` value can be stored into with a change of
    value: ``ModInt<q> x = b;`` with ``b : Int`` stores ``b`` reduced modulo
    ``q`` (and likewise for an element of a ``Set<ModInt<q>>``, a component
    of a tuple, and so on). Every other coercion the type checker accepts
    (``T`` into ``T?``, a subset type into its superset) keeps the value.
    """
    if the_type is None:
        return False
    return (
        SearchVisitor[frog_ast.ASTNode](
            lambda node: isinstance(node, frog_ast.ModIntType)
        ).visit(the_type)
        is not None
    )


def store_may_change_value(  # pylint: disable=too-many-return-statements
    target: Optional[frog_ast.Type], value_type: Optional[frog_ast.Type]
) -> bool:
    """True if storing a value of *value_type* into a slot of type *target*
    may change the value, i.e. an ``Int`` part of the value may land in a
    ``ModInt`` part of the slot. An unknown *value_type* (None) may."""
    if not type_contains_mod_int(target):
        return False
    if value_type is None:
        return True
    if isinstance(target, frog_ast.ModIntType):
        return not isinstance(value_type, frog_ast.ModIntType)
    if isinstance(target, frog_ast.OptionalType):
        inner = (
            value_type.the_type
            if isinstance(value_type, frog_ast.OptionalType)
            else value_type
        )
        return store_may_change_value(target.the_type, inner)
    if isinstance(target, frog_ast.ProductType):
        if isinstance(value_type, frog_ast.ProductType) and len(
            value_type.types
        ) == len(target.types):
            return any(
                store_may_change_value(slot, part)
                for slot, part in zip(target.types, value_type.types)
            )
        return True
    if isinstance(target, frog_ast.SetType):
        if isinstance(value_type, frog_ast.SetType):
            return store_may_change_value(
                target.parameterization, value_type.parameterization
            )
        return True
    if isinstance(target, frog_ast.ArrayType):
        if isinstance(value_type, frog_ast.ArrayType):
            return store_may_change_value(target.element_type, value_type.element_type)
        return True
    if isinstance(target, frog_ast.MapType):
        if isinstance(value_type, frog_ast.MapType):
            return store_may_change_value(
                target.key_type, value_type.key_type
            ) or store_may_change_value(target.value_type, value_type.value_type)
        return True
    if isinstance(target, frog_ast.FunctionType):
        if isinstance(value_type, frog_ast.FunctionType):
            return store_may_change_value(
                target.domain_type, value_type.domain_type
            ) or store_may_change_value(target.range_type, value_type.range_type)
        return True
    return True


def store_keeps_value_of_type(
    target_type: frog_ast.Type,
    value: frog_ast.ASTNode,
    value_type: Callable[[], Optional[frog_ast.Type]],
) -> bool:
    """True if storing *value* into a slot of *target_type* keeps the value
    exactly, so the slot can be read as *value*.

    *value_type* gives the value's type (None if unknown); it is called only
    when the answer depends on it. False when an ``Int`` part of the value may
    be stored into a ``ModInt`` part of the slot (F-356), including when the
    value's type is unknown there. That includes an integer literal the
    modulus represents as itself (``1`` into ``ModInt<2>``): the stored number
    is the same, but a read replaced by the literal is an ``Int``, so the
    arithmetic around it would no longer be taken modulo the modulus
    (``f + f == f - f`` is true for ``ModInt<2> f = 1;``, ``1 + 1 == 1 - 1``
    is false).
    """
    if not type_contains_mod_int(target_type):
        return True
    if isinstance(value, frog_ast.NoneExpression) and isinstance(
        target_type, frog_ast.OptionalType
    ):
        return True
    return not store_may_change_value(target_type, value_type())


_COMPARISON_OPERATORS = frozenset(
    {
        frog_ast.BinaryOperators.EQUALS,
        frog_ast.BinaryOperators.NOTEQUALS,
        frog_ast.BinaryOperators.LT,
        frog_ast.BinaryOperators.GT,
        frog_ast.BinaryOperators.LEQ,
        frog_ast.BinaryOperators.GEQ,
        frog_ast.BinaryOperators.AND,
        frog_ast.BinaryOperators.IN,
        frog_ast.BinaryOperators.SUBSETS,
    }
)

_ARITHMETIC_OPERATORS = frozenset(
    {
        frog_ast.BinaryOperators.ADD,
        frog_ast.BinaryOperators.SUBTRACT,
        frog_ast.BinaryOperators.MULTIPLY,
        frog_ast.BinaryOperators.DIVIDE,
    }
)


def _member_type(
    container: Optional[frog_ast.Type], name: str
) -> Optional[frog_ast.Type]:
    """Type of ``container.name`` for the built-in members of a map, a group
    and a sampled function, or None."""
    if isinstance(container, frog_ast.MapType):
        if name == "keys":
            return frog_ast.SetType(container.key_type)
        if name == "values":
            return frog_ast.SetType(container.value_type)
        if name == "entries":
            return frog_ast.SetType(
                frog_ast.ProductType([container.key_type, container.value_type])
            )
    if isinstance(container, frog_ast.FunctionType) and name == "domain":
        return frog_ast.SetType(container.domain_type)
    return None


def expression_type(  # pylint: disable=too-many-return-statements,too-many-branches
    expr: frog_ast.Expression,
    type_map: NameTypeMap,
    proof_namespace: Optional[frog_ast.Namespace] = None,
) -> Optional[frog_ast.Type]:
    """Infer the type of *expr* from the declarations in *type_map*.

    Returns None when the type cannot be determined, including for an
    operation the type checker would refuse (``Int`` and ``ModInt`` operands
    mixed), so a caller deciding soundness must treat None as unknown. The
    map must be scoped to the method *expr* sits in (see
    :func:`build_method_type_map`).
    """
    # pylint: disable=too-many-statements
    if isinstance(expr, frog_ast.Variable):
        return type_map.get(expr.name)
    if isinstance(expr, frog_ast.Integer):
        return frog_ast.IntType()
    if isinstance(expr, frog_ast.Boolean):
        return frog_ast.BoolType()
    if isinstance(expr, frog_ast.BinaryNum):
        return frog_ast.BitStringType(frog_ast.Integer(expr.length))
    if isinstance(expr, frog_ast.BitStringLiteral):
        return frog_ast.BitStringType(expr.length)
    if isinstance(expr, frog_ast.GroupOrder):
        return frog_ast.IntType()
    if isinstance(expr, frog_ast.GroupGenerator):
        return frog_ast.GroupElemType(expr.group)
    if isinstance(expr, frog_ast.UnaryOperation):
        if expr.operator == frog_ast.UnaryOperators.NOT:
            return frog_ast.BoolType()
        if expr.operator == frog_ast.UnaryOperators.SIZE:
            return frog_ast.IntType()
        return expression_type(expr.expression, type_map, proof_namespace)
    if isinstance(expr, frog_ast.BinaryOperation):
        if expr.operator in _COMPARISON_OPERATORS:
            return frog_ast.BoolType()
        left = expression_type(expr.left_expression, type_map, proof_namespace)
        if expr.operator in (
            frog_ast.BinaryOperators.UNION,
            frog_ast.BinaryOperators.SETMINUS,
        ):
            return left
        right = expression_type(expr.right_expression, type_map, proof_namespace)
        if left is None or right is None:
            return None
        if expr.operator == frog_ast.BinaryOperators.OR:
            if isinstance(left, frog_ast.BoolType) and isinstance(
                right, frog_ast.BoolType
            ):
                return left
            if isinstance(left, frog_ast.BitStringType) and isinstance(
                right, frog_ast.BitStringType
            ):
                return frog_ast.BitStringType()
            return None
        if expr.operator == frog_ast.BinaryOperators.EXPONENTIATE:
            # A ModInt or GroupElem base keeps its type; Int ^ Int is Int.
            if isinstance(left, frog_ast.IntType) and not isinstance(
                right, frog_ast.IntType
            ):
                return None
            return left
        if expr.operator in _ARITHMETIC_OPERATORS:
            # Both operands have one kind: Int with Int, ModInt with ModInt,
            # and so on. A mix only arises in a rewritten game and has no
            # type.
            if isinstance(left, frog_ast.IntType) != isinstance(
                right, frog_ast.IntType
            ):
                return None
            if isinstance(left, frog_ast.ModIntType) != isinstance(
                right, frog_ast.ModIntType
            ):
                return None
            return left
        return None
    if isinstance(expr, frog_ast.Tuple):
        component_types: list[frog_ast.Type] = []
        for value in expr.values:
            value_type = expression_type(value, type_map, proof_namespace)
            if value_type is None:
                return None
            component_types.append(value_type)
        return frog_ast.ProductType(component_types)
    if isinstance(expr, frog_ast.Set):
        element_types = [
            expression_type(element, type_map, proof_namespace)
            for element in expr.elements
        ]
        if not element_types or any(t is None for t in element_types):
            return None
        if any(t != element_types[0] for t in element_types):
            return None
        return frog_ast.SetType(element_types[0])
    if isinstance(expr, frog_ast.ArrayAccess):
        base = expression_type(expr.the_array, type_map, proof_namespace)
        if isinstance(base, frog_ast.MapType):
            return base.value_type
        if isinstance(base, frog_ast.ArrayType):
            return base.element_type
        if isinstance(base, frog_ast.ProductType) and isinstance(
            expr.index, frog_ast.Integer
        ):
            if 0 <= expr.index.num < len(base.types):
                return base.types[expr.index.num]
        if isinstance(base, frog_ast.BitStringType):
            return frog_ast.BitStringType(frog_ast.Integer(1))
        return None
    if isinstance(expr, frog_ast.Slice):
        return frog_ast.BitStringType()
    if isinstance(expr, frog_ast.FieldAccess):
        if isinstance(expr.the_object, frog_ast.Variable):
            object_type = type_map.get(expr.the_object.name)
            if isinstance(object_type, frog_ast.GroupType):
                if expr.name == "order":
                    return frog_ast.IntType()
                if expr.name in ("generator", "identity"):
                    return frog_ast.GroupElemType(expr.the_object)
                return None
            member = _member_type(object_type, expr.name)
            if member is not None:
                return member
            instance = (proof_namespace or {}).get(expr.the_object.name)
            if isinstance(instance, (frog_ast.Scheme, frog_ast.Primitive)):
                for field in instance.fields:
                    if field.name == expr.name and not isinstance(
                        field.type, frog_ast.SetType
                    ):
                        return field.type
            return None
        return _member_type(
            expression_type(expr.the_object, type_map, proof_namespace), expr.name
        )
    if isinstance(expr, frog_ast.FuncCall):
        if isinstance(expr.func, frog_ast.Variable):
            func_type = type_map.get(expr.func.name)
            if isinstance(func_type, frog_ast.FunctionType):
                return func_type.range_type
            return None
        if isinstance(expr.func, frog_ast.FieldAccess) and isinstance(
            expr.func.the_object, frog_ast.Variable
        ):
            instance = (proof_namespace or {}).get(expr.func.the_object.name)
            if isinstance(instance, (frog_ast.Scheme, frog_ast.Primitive)):
                for method in instance.methods:
                    signature = (
                        method.signature
                        if isinstance(method, frog_ast.Method)
                        else method
                    )
                    if signature.name == expr.func.name:
                        return _resolve_member_type(instance, signature.return_type)
        return None
    return None


def _resolve_member_type(
    instance: frog_ast.Scheme | frog_ast.Primitive, the_type: frog_ast.Type
) -> frog_ast.Type:
    """Resolve a type name declared by *instance* (``Set Key = ModInt<q>;``)
    to the type it stands for; any other type is returned unchanged."""
    if isinstance(the_type, frog_ast.Variable):
        for field in instance.fields:
            if field.name == the_type.name and isinstance(field.value, frog_ast.Type):
                return field.value
    return the_type


_MethodScopedT = TypeVar("_MethodScopedT", bound="MethodScopedTypeMapMixin")


class MethodScopedTypeMapMixin(Transformer):
    """Mixin for a Transformer that consults ``self.type_map`` for the types
    of bare names inside method bodies.

    It overrides ``transform_method`` to swap ``self.type_map`` to a map
    scoped to that method (fields + only that method's params/locals + proof
    lets, via :func:`build_method_type_map`) for the duration of that method's
    traversal, then restore it. This removes the cross-method name-collision
    hazard of the flat game-wide :func:`build_game_type_map` (audit
    F-255/F-256/F-261/F-263/F-269/F-270/F-287/F-308).

    A concrete transformer opts in by (1) inheriting this mixin, (2) storing
    its working map in ``self.type_map``, and (3) calling
    :meth:`scope_to_game` with the game + proof-let types before traversal.
    If ``scope_to_game`` is never called (``_scope_game is None``), the mixin
    is inert and the transformer keeps its original game-wide map -- a safe
    fallback, never a silent behavior change.
    """

    _scope_game: Optional[frog_ast.Game] = None
    _scope_let_types: Optional[NameTypeMap] = None

    def scope_to_game(
        self: _MethodScopedT,
        game: frog_ast.Game,
        proof_let_types: Optional[NameTypeMap],
    ) -> _MethodScopedT:
        """Record the game + proof-let types so ``transform_method`` can build
        per-method scoped type maps. Returns ``self`` for call chaining."""
        self._scope_game = game
        self._scope_let_types = proof_let_types
        return self

    def transform_method(self, method: frog_ast.Method) -> frog_ast.ASTNode:
        if self._scope_game is None:
            return self._transform_children(method)
        # Swap ``self.type_map`` to the method-scoped map for this subtree.
        # ``getattr``/``setattr`` are used so the mixin does not fix the
        # declared type of the concrete transformer's ``type_map`` attribute
        # (subclasses declare it themselves, some Optional, some required).
        saved = getattr(self, "type_map", None)
        setattr(
            self,
            "type_map",
            build_method_type_map(self._scope_game, method, self._scope_let_types),
        )
        try:
            return self._transform_children(method)
        finally:
            setattr(self, "type_map", saved)


def assigns_variable(
    used_variables: list[frog_ast.Variable], node: frog_ast.ASTNode
) -> bool:
    if not isinstance(
        node, (frog_ast.Assignment, frog_ast.Sample, frog_ast.UniqueSample)
    ):
        return False
    # Peel element/slice/field accesses so nested element writes (`M[0][0]=v`)
    # and field writes (`X.f=v`) -- not just depth-1 `M[k]=v` -- count as a
    # write to the base variable.
    base = lvalue_base_name(node.var)
    return base is not None and base in {v.name for v in used_variables}


def lvalue_base_name(target: frog_ast.ASTNode) -> Optional[str]:
    """Base variable name written by an l-value, peeling element, slice, and
    field accesses.

    Returns ``M`` for ``M``, ``M[k]``, ``M[i][j]``, ``a[i : j]``, ``X.f``, and
    ``X.f[k]``; returns ``None`` when the l-value bottoms out in a non-Variable
    (e.g. a tuple-literal destructuring target).  This is the single source of
    truth for "which variable does this assignment/sample target ultimately
    mutate", so element/slice/field writes are not mistaken for no-ops.
    """
    while True:
        if isinstance(target, (frog_ast.ArrayAccess, frog_ast.Slice)):
            target = target.the_array
        elif isinstance(target, frog_ast.FieldAccess):
            target = target.the_object
        else:
            break
    return target.name if isinstance(target, frog_ast.Variable) else None


def referenced_variable_names(node: frog_ast.ASTNode) -> set[str]:
    """Names of every ``Variable`` referenced anywhere in *node*, including the
    base object of field/array/slice accesses (``M`` in ``M.keys`` / ``M[k]``).

    Unlike :class:`VariableCollectionVisitor` this does **not** skip
    field-access subtrees: a guard such as ``k in M.keys`` genuinely reads
    ``M``, so soundness checks that need the complete read-set of an expression
    must use this rather than ``VariableCollectionVisitor`` (which suppresses
    collection inside any ``FieldAccess``).
    """
    names: set[str] = set()

    def _collect(inner: frog_ast.ASTNode) -> bool:
        if isinstance(inner, frog_ast.Variable):
            names.add(inner.name)
        return False

    SearchVisitor(_collect).visit(node)
    return names


class _OrderedReferenceVisitor(Visitor[list[frog_ast.Variable]]):
    def __init__(self) -> None:
        self.variables: list[frog_ast.Variable] = []
        self.seen: set[str] = set()

    def result(self) -> list[frog_ast.Variable]:
        return self.variables

    def visit_variable(self, inner: frog_ast.Variable) -> None:
        if inner.name not in self.seen:
            self.seen.add(inner.name)
            self.variables.append(inner)


def referenced_variables_in_order(
    node: frog_ast.ASTNode,
) -> list[frog_ast.Variable]:
    """Variables referenced in *node* in first-appearance (pre-order) order,
    deduplicated by name -- the FieldAccess-complete analogue of
    :class:`VariableCollectionVisitor`.  Used where iteration order is
    observable (e.g. dependency-edge order)."""

    return _OrderedReferenceVisitor().visit(node)


def reassigns_or_rebinds(names: set[str], node: frog_ast.ASTNode) -> bool:
    """True if *node* contains a statement that could change the value or
    binding of any name in *names*.

    Node-kind-complete write/rebind detection: an occurrence counts when it is

    - a write (``Assignment`` / ``Sample`` / ``UniqueSample``) whose l-value
      base (see :func:`lvalue_base_name`) is one of *names* -- including
      element, slice, and field writes (``M[k] = v``, ``a[i : j] = v``,
      ``X.f = v``);
    - an insertion into an exclusion set: ``x <-uniq[S] T`` where ``S``
      references one of *names* (the draw implicitly adds ``x`` to ``S``); the
      pure set-difference surface form ``x <- T \\ S`` performs no insertion and
      is therefore not treated as a write;
    - a loop binder (``for (Int i = ...)`` / ``for (T e in ...)``) that rebinds
      one of *names*, shadowing it;
    - a bare local re-declaration (``VariableDeclaration``: ``T x;`` with no
      initializer) that rebinds one of *names*, shadowing the outer binding
      (F-196: a typed ``T x = e;`` is an ``Assignment`` and already caught by
      the l-value case above, but a no-initializer declaration was not, so a
      structural substitution could still capture the inner binding);
    - a tuple write: a ``DestructuringBinding`` (``[T1, T2] [a, b] = e;``,
      kept only by a ``desugar=False`` parse) naming one of *names*, or a write
      whose l-value is a tuple literal (``[a, b] = e;``) with an element that
      writes one of them.

    Conservative by design: any such occurrence anywhere in *node* -- including
    nested branches and loop bodies -- counts, because callers substitute
    structurally and are not scope-aware.
    """

    def _writes(target: frog_ast.ASTNode) -> bool:
        if isinstance(target, frog_ast.Tuple):
            return any(_writes(value) for value in target.values)
        return lvalue_base_name(target) in names

    def _mutates(inner: frog_ast.ASTNode) -> bool:
        if isinstance(
            inner, (frog_ast.Assignment, frog_ast.Sample, frog_ast.UniqueSample)
        ) and _writes(inner.var):
            return True
        if isinstance(inner, frog_ast.DestructuringBinding) and (
            set(inner.names) & names
        ):
            return True
        if (
            isinstance(inner, frog_ast.UniqueSample)
            and inner.surface_form == "uniq"
            and bool(referenced_variable_names(inner.unique_set) & names)
        ):
            return True
        if isinstance(inner, frog_ast.NumericFor) and inner.name in names:
            return True
        if isinstance(inner, frog_ast.GenericFor) and inner.var_name in names:
            return True
        if isinstance(inner, frog_ast.VariableDeclaration) and inner.name in names:
            return True
        return False

    return SearchVisitor(_mutates).visit(node) is not None


def _statement_can_exit(statement: frog_ast.Statement) -> bool:
    """True if *statement* can cause an early method exit (contains a return).

    Used by SameFieldVisitor (F-298): a return between two paired field writes
    means the second write is skippable on the early-exit path, so the fields
    are not equal on every trace and must not be merged.
    """
    return (
        SearchVisitor(lambda n: isinstance(n, frog_ast.ReturnStatement)).visit(
            statement
        )
        is not None
    )


def _unpaired_field_write(
    statement: frog_ast.Statement, names: tuple[str, str]
) -> bool:
    """True if *statement* writes or rebinds a name in *names* other than by
    an untyped assignment or sample to the whole variable.

    SameFieldVisitor pairs only those whole writes.  This covers the rest:
    element writes, ``<-uniq`` and ``\\`` samples, insertion into a
    ``<-uniq`` exclusion set, local declarations and loop binders.  A write
    whose l-value has no variable base counts too.
    """
    if isinstance(statement, frog_ast.NumericFor):
        return statement.name in names
    if isinstance(statement, frog_ast.GenericFor):
        return statement.var_name in names
    if isinstance(statement, frog_ast.VariableDeclaration):
        return statement.name in names
    if not isinstance(
        statement, (frog_ast.Assignment, frog_ast.Sample, frog_ast.UniqueSample)
    ):
        return False
    if (
        isinstance(statement, frog_ast.UniqueSample)
        and statement.surface_form == "uniq"
        and referenced_variable_names(statement.unique_set) & set(names)
    ):
        return True
    base = lvalue_base_name(statement.var)
    if base is not None and base not in names:
        return False
    return (
        isinstance(statement, frog_ast.UniqueSample)
        or statement.the_type is not None
        or not isinstance(statement.var, frog_ast.Variable)
    )


def _element_write_base(
    statement: frog_ast.Statement, names: tuple[str, str]
) -> Optional[str]:
    """The field written if *statement* is an untyped assignment to one
    element ``X[e] = v;`` of a field ``X`` in *names*, else None.

    Only these element writes can pair (SameFieldVisitor); a sample into an
    element, a slice write and a write to a nested element ``X[i][j]`` cannot.
    """
    if not (
        isinstance(statement, frog_ast.Assignment)
        and statement.the_type is None
        and isinstance(statement.var, frog_ast.ArrayAccess)
        and isinstance(statement.var.the_array, frog_ast.Variable)
        and statement.var.the_array.name in names
    ):
        return None
    return statement.var.the_array.name


_PAIR_ELEMENT_WRITE_SUGGESTION = (
    "Write the same element of the other field right after it, with nothing "
    "in between that can return, uses either field, or changes what the "
    "write reads"
)


class SameFieldVisitor(Visitor[Optional[list[frog_ast.Statement]]]):
    """Checks that every write keeps two fields equal.

    The result is the list of second writes of each pair, which the caller
    deletes, or None.  Initial values are the caller's to check.

    A pair is two writes in one block: whole writes ``f1 = e; ... f2 = e;``
    (or a copy ``f2 = f1;``), or writes of one element
    ``A[i] = v; ... B[i] = v;`` (see ``_pair_element_write``).
    """

    def __init__(self, field_name_pair: tuple[str, str]):
        self.field_name_pair = field_name_pair
        self.are_same = True
        self.paired_statements: list[frog_ast.Statement] = []
        # Writes the pairing does not model, with their method names and,
        # for an element write that could pair, why it did not and what
        # would make it pair.
        self.unpaired_writes: list[
            tuple[frog_ast.Statement, Optional[str], Optional[tuple[str, str]]]
        ] = []
        self._method_name: Optional[str] = None

    def _pair_element_write(
        self, statements: Sequence[frog_ast.Statement], index: int
    ) -> Optional[tuple[str, str]]:
        """Pair the element write ``statements[index]``, ``A[i] = v;`` for a
        field ``A`` of the pair, with a later ``B[i] = v;`` in the same block
        that writes the same element of the other field ``B``.  Return None
        if it pairs, else why not and what would make it pair.

        The two writes store the same value at the same key of two equal
        fields, so the fields are equal again after the second, and nothing
        in between can see them differ, provided that:

        - neither write makes a call (a call may return something else the
          second time), and ``i`` and ``v`` read neither field;
        - no statement in between can return (the second write would be
          skipped), uses either field (it would see them differ), or writes
          or rebinds a name that ``i`` or ``v`` reads (the second write
          would store another value or at another key).

        Evaluation is total and a partial operation's value is determined by
        its operands (FROGLANG_REFERENCE section 6.9), so ``i`` and ``v``
        evaluate to the same values at both writes.
        """
        statement = statements[index]
        assert isinstance(statement, frog_ast.Assignment)
        assert isinstance(statement.var, frog_ast.ArrayAccess)
        pair = set(self.field_name_pair)
        written = _element_write_base(statement, self.field_name_pair)
        other = (pair - {written}).pop()
        if (
            SearchVisitor(lambda node: isinstance(node, frog_ast.FuncCall)).visit(
                statement
            )
            is not None
        ):
            return (
                "it makes a call, which may store another value the second time",
                "Store the call's result in a local before the first write, "
                "and write that local to both fields",
            )
        read = referenced_variable_names(
            statement.var.index
        ) | referenced_variable_names(statement.value)
        if read & pair:
            return (
                f"its index or value reads '{sorted(read & pair)[0]}'",
                "Read the field into a local before the first write, and use "
                "that local in both writes",
            )
        partner = frog_ast.Assignment(
            None,
            frog_ast.ArrayAccess(frog_ast.Variable(other), statement.var.index),
            statement.value,
        )
        later_statements = statements[index + 1 :]
        if not any(later == partner for later in later_statements):
            return (
                f"no write '{partner}' follows it in the same block",
                _PAIR_ELEMENT_WRITE_SUGGESTION,
            )
        for later in later_statements:
            if later == partner and not any(
                later is paired for paired in self.paired_statements
            ):
                self.paired_statements.append(later)
                return None
            if _statement_can_exit(later):
                return (
                    f"a statement before '{partner}' can return",
                    _PAIR_ELEMENT_WRITE_SUGGESTION,
                )
            if referenced_variable_names(later) & pair or reassigns_or_rebinds(
                pair, later
            ):
                return (
                    f"a statement before '{partner}' uses '{written}' or '{other}'",
                    _PAIR_ELEMENT_WRITE_SUGGESTION,
                )
            changed = sorted(
                name for name in read if reassigns_or_rebinds({name}, later)
            )
            if changed:
                return (
                    f"a statement before '{partner}' changes '{changed[0]}', "
                    f"which the write reads",
                    _PAIR_ELEMENT_WRITE_SUGGESTION,
                )
        return (
            f"no write '{partner}' follows it in the same block",
            _PAIR_ELEMENT_WRITE_SUGGESTION,
        )

    def result(self) -> Optional[list[frog_ast.Statement]]:
        if not self.are_same or self.unpaired_writes:
            return None
        return self.paired_statements

    def visit_method(self, method: frog_ast.Method) -> None:
        self._method_name = method.signature.name
        # A parameter of either name hides that field in this method.
        if any(
            parameter.name in self.field_name_pair
            for parameter in method.signature.parameters
        ):
            self.are_same = False

    def visit_block(self, block: frog_ast.Block) -> None:
        if not self.are_same:
            return

        for index, statement in enumerate(block.statements):
            # F-299: match by IDENTITY, not structural equality. A `statement in
            # self.paired_statements` test uses ASTNode.__eq__, so a DIFFERENT
            # but identical-looking unpaired twin write in another oracle
            # (`f2 = 1` with no matching `f1 = 1`) is wrongly treated as already
            # paired and skipped from analysis, yielding a false "always equal".
            # The visitor runs on the original game, so the genuinely-paired
            # instances are identity-comparable here.
            if any(statement is paired for paired in self.paired_statements):
                continue

            # Recorded rather than returned on, so the caller can tell a
            # merge refused only for these.
            if _unpaired_field_write(statement, self.field_name_pair):
                why_unpaired = None
                if _element_write_base(statement, self.field_name_pair):
                    why_unpaired = self._pair_element_write(block.statements, index)
                    if why_unpaired is None:
                        continue
                self.unpaired_writes.append(
                    (statement, self._method_name, why_unpaired)
                )
                continue

            if not isinstance(statement, (frog_ast.Sample, frog_ast.Assignment)):
                continue
            if not isinstance(statement.var, frog_ast.Variable):
                continue
            if statement.var.name not in self.field_name_pair:
                continue

            assigned_name = statement.var.name
            pair_name = (
                self.field_name_pair[0]
                if assigned_name == self.field_name_pair[1]
                else self.field_name_pair[1]
            )

            def contains_func(node: frog_ast.ASTNode) -> bool:
                return isinstance(node, frog_ast.FuncCall)

            has_func_call = SearchVisitor(contains_func).visit(
                statement
            ) is not None or isinstance(statement, frog_ast.Sample)

            if has_func_call:
                # Assignments with function calls can't be matched by
                # expression equality (the call may return different
                # values each time).  However, a direct copy of the
                # field IS safe: field1 = K.f(); field2 = field1.
                def reads_pair_fc(pn: str, node: frog_ast.ASTNode) -> bool:
                    return isinstance(node, frog_ast.Variable) and node.name == pn

                copy_paired = False
                for subsequent_statement in block.statements[index + 1 :]:
                    # A typed write declares a local, so it cannot pair.
                    if (
                        isinstance(subsequent_statement, frog_ast.Assignment)
                        and subsequent_statement.the_type is None
                        and isinstance(subsequent_statement.var, frog_ast.Variable)
                        and subsequent_statement.var.name == pair_name
                        and isinstance(subsequent_statement.value, frog_ast.Variable)
                        and subsequent_statement.value.name == assigned_name
                    ):
                        copy_paired = True
                        self.paired_statements.append(subsequent_statement)
                        break
                    # F-298: an intervening statement that can exit the method
                    # (contains a return) makes the pair write AFTER it
                    # adversary-skippable -- on the early-exit path the first
                    # field is written but the pair is not, so they are not equal
                    # forever. Stop pairing across it.
                    if _statement_can_exit(subsequent_statement):
                        break
                    if (
                        SearchVisitor(
                            functools.partial(reads_pair_fc, pair_name)
                        ).visit(subsequent_statement)
                        is not None
                    ):
                        break
                if copy_paired:
                    continue
                self.are_same = False
                return

            def reads_pair(pair_name: str, node: frog_ast.ASTNode) -> bool:
                return isinstance(node, frog_ast.Variable) and node.name == pair_name

            assert isinstance(statement, frog_ast.Assignment)
            # Not VariableCollectionVisitor, which skips the receiver of a
            # member access: a write to `M` between `g = A[|M.keys|]` and
            # `f = A[|M.keys|]` went unseen and the fields were merged.
            used_variables = [
                frog_ast.Variable(name)
                for name in sorted(referenced_variable_names(statement.value))
            ]

            assigns_variable_partial = functools.partial(
                assigns_variable, used_variables
            )

            reads_pair_partial = functools.partial(reads_pair, pair_name)
            ast_map = frog_ast.ASTMap[frog_ast.ASTNode](identity=False)
            ast_map.set(statement.var, frog_ast.Variable(pair_name))
            paired_value = SubstitutionTransformer(ast_map).transform(statement.value)

            paired = False
            for subsequent_statement in block.statements[index + 1 :]:
                if (
                    isinstance(subsequent_statement, frog_ast.Assignment)
                    and subsequent_statement.the_type is None
                    and isinstance(subsequent_statement.var, frog_ast.Variable)
                    and subsequent_statement.var.name == pair_name
                    and subsequent_statement.value in (paired_value, statement.var)
                ):
                    paired = True
                    self.paired_statements.append(subsequent_statement)
                    break

                # F-298: an intervening statement that can exit the method
                # (contains a return) makes the pair write after it
                # adversary-skippable -- on the early-exit path the first field
                # is written but the pair is not, so the two fields are not equal
                # forever. Do not pair across it.
                if _statement_can_exit(subsequent_statement):
                    self.are_same = False
                    return

                if (
                    SearchVisitor(assigns_variable_partial).visit(subsequent_statement)
                    is not None
                ) or (
                    SearchVisitor(reads_pair_partial).visit(subsequent_statement)
                ) is not None:
                    self.are_same = False
                    return
            if not paired:
                self.are_same = False
                return
