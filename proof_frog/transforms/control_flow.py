# pylint: disable=duplicate-code
# SimplifyReturnTransformer shares transform_game pattern with inlining module.
"""Control flow passes: branch elimination, if/return simplification, unreachable.

These passes simplify the control flow graph by eliminating dead branches,
merging equivalent branches, inlining trivial returns, and removing
unreachable code after points where all paths have returned.
"""

from __future__ import annotations

import copy
import functools
import itertools
from operator import eq, ge, gt, le, lt, ne
from typing import Any, Callable, Sequence

import z3

from .. import frog_ast
from ..visitors import (
    Transformer,
    Visitor,
    BlockTransformer,
    SearchVisitor,
    SubstitutionTransformer,
    VariableCollectionVisitor,
    Z3FormulaVisitor,
    _OPAQUE_Z3_SORT,
    GetTypeMapVisitor,
    NameTypeMap,
    lvalue_base_name,
    referenced_variable_names,
    reassigns_or_rebinds,
    block_unconditionally_returns,
    type_position_names,
    with_proof_let_types,
)
from ._base import (
    TransformPass,
    PipelineContext,
    NearMiss,
    has_nondeterministic_call,
    may_return_before,
    method_bound_names,
    _lookup_primitive_method,
)
from ._coercion import coercing_store_names_for, note_coercing_store
from .alpha_rename import (
    block_binder_names,
    block_mentioned_names,
    rename_block_binders,
)
from ._definedness import GameDefinedness, method_binder_counts

# ---------------------------------------------------------------------------
# Transformer classes (moved from visitors.py)
# ---------------------------------------------------------------------------


_NON_NONE_LITERALS = (
    frog_ast.Tuple,
    frog_ast.Set,
    frog_ast.Integer,
    frog_ast.Boolean,
    frog_ast.BinaryNum,
    frog_ast.BitStringLiteral,
)

_LITERAL_RELATIONS: dict[frog_ast.BinaryOperators, Callable[[Any, Any], bool]] = {
    frog_ast.BinaryOperators.EQUALS: eq,
    frog_ast.BinaryOperators.NOTEQUALS: ne,
    frog_ast.BinaryOperators.LT: lt,
    frog_ast.BinaryOperators.GT: gt,
    frog_ast.BinaryOperators.LEQ: le,
    frog_ast.BinaryOperators.GEQ: ge,
}


# Node kinds that may appear inside the literal ``L`` of a ``None == L`` fold.
# Anything else (a call, an index, a slice, an unknown node) declines.
_LITERAL_INTERIOR_NODES = _NON_NONE_LITERALS + (
    frog_ast.NoneExpression,
    frog_ast.Variable,
    frog_ast.FieldAccess,
    frog_ast.BinaryOperation,
    frog_ast.UnaryOperation,
)


class FoldLiteralConditionsTransformer(Transformer):
    """Folds comparisons whose value is fixed by literal operands.

    - ``!true`` / ``!false`` becomes ``false`` / ``true``.
    - ``<``, ``>``, ``<=``, ``>=`` on two ``Integer`` literals folds.
      These operators type-check only on ``Int``.
    - ``==`` / ``!=`` on two ``Boolean`` literals folds.
    - ``==`` / ``!=`` on two ``Integer`` literals folds only when the values
      are equal. A literal inlined into a ``ModInt<q>`` slot compares mod
      ``q``, so distinct literals may still be equal.
    - ``None == L`` / ``L == None`` (and ``!=``) folds to ``false`` / ``true``
      when ``L`` is a tuple, set, integer, boolean, or bitstring literal.

    The folds above the last have only literal operands, so they drop no
    evaluation. (``1 == 1`` and ``true == true`` are also
    ``ReflexiveComparison``'s; either pass may fold them.) The last fold
    drops the evaluation of ``L``. Evaluation never fails in FrogLang
    (FROGLANG_REFERENCE.md section 6.9), but the fold is more cautious and
    fires only when ``L`` is built from the nodes below and reads only
    variables that are definitely assigned:

    - ``L`` contains only literals, variables, field accesses and unary or
      binary operations other than division. A call, an index, a slice or
      any other node declines.
    - Every variable ``L`` reads is definitely assigned at that point:

      * a parameter of the enclosing method;
      * a local in lexical scope bound by an initialized declaration
        (``T x = e;``, ``T x <- D;``, ``T x <-uniq[S] D;``) or a loop
        binder;
      * a game field with a declared initializer, or one ``Initialize``
        assigns in a top-level statement that no earlier ``return`` can
        skip (F-349) and no call to a method of the game precedes, read
        from a method other than ``Initialize``;
      * a game parameter or a proof ``let:`` name.

      A name is declined when its binding is ambiguous: the method binds it
      more than once, declares it bare (``T x;``) anywhere, or it names both
      a local and a field (or a game parameter). So are a field assigned
      only by another oracle, any field read inside ``Initialize``, and any
      variable outside a method.

    ``None`` against a variable or call never folds.
    """

    def __init__(self, ctx: PipelineContext | None = None) -> None:
        self.ctx = ctx
        self._game = GameDefinedness(None, ctx)
        self._scope = self._game.for_method(None)

    # -- context ---------------------------------------------------------

    def transform_game(self, game: frog_ast.Game) -> frog_ast.Game:
        saved = (self._game, self._scope)
        self._game = GameDefinedness(game, self.ctx)
        self._scope = self._game.for_method(None)
        try:
            return self._transform_children(game)
        finally:
            self._game, self._scope = saved

    def transform_method(self, method: frog_ast.Method) -> frog_ast.Method:
        saved = self._scope
        self._scope = self._game.for_method(method)
        try:
            return self._transform_children(method)
        finally:
            self._scope = saved

    def transform_block(self, block: frog_ast.Block) -> frog_ast.Block:
        self._scope.enter_block()
        try:
            statements: list[frog_ast.Statement] = []
            changed = False
            for statement in block.statements:
                new_statement = self.transform(statement)
                changed = changed or new_statement is not statement
                statements.append(new_statement)
                self._scope.declare(statement)
        finally:
            self._scope.exit_block()
        if not changed:
            return block
        new_block = copy.copy(block)
        new_block.statements = statements
        return new_block

    def transform_numeric_for(self, loop: frog_ast.NumericFor) -> frog_ast.NumericFor:
        new_loop: frog_ast.NumericFor = self._transform_loop(loop, ("start", "end"))
        return new_loop

    def transform_generic_for(self, loop: frog_ast.GenericFor) -> frog_ast.GenericFor:
        new_loop: frog_ast.GenericFor = self._transform_loop(loop, ("over",))
        return new_loop

    def _transform_loop(self, loop: Any, headers: tuple[str, ...]) -> Any:
        """Transforms a loop with its binder in scope for the body only."""
        new_attrs = {attr: self.transform(getattr(loop, attr)) for attr in headers}
        self._scope.enter_loop(loop)
        try:
            new_attrs["block"] = self.transform(loop.block)
        finally:
            self._scope.exit_loop()
        if all(new_val is getattr(loop, attr) for attr, new_val in new_attrs.items()):
            return loop
        new_loop = copy.copy(loop)
        for attr, new_val in new_attrs.items():
            setattr(new_loop, attr, new_val)
        return new_loop

    # -- definedness -----------------------------------------------------

    def _literal_is_total(self, literal: frog_ast.Expression) -> bool:
        """True if evaluating *literal* cannot fail, so dropping it is
        unobservable. Records a near-miss for a possibly unassigned read."""
        for node in _walk_nodes(literal):
            if not isinstance(node, _LITERAL_INTERIOR_NODES):
                return False
            if (
                isinstance(node, frog_ast.BinaryOperation)
                and node.operator == frog_ast.BinaryOperators.DIVIDE
            ):
                return False
        unassigned = self._scope.unassigned_reads(literal)
        if self.ctx is not None:
            for name, reason in unassigned:
                self.ctx.near_misses.append(
                    NearMiss(
                        transform_name="Fold Literal Conditions",
                        reason=(
                            f"None-vs-literal comparison against '{literal}' "
                            f"not folded: '{name}' may be unassigned when "
                            f"the literal is evaluated ({reason})"
                        ),
                        location=literal.origin,
                        suggestion=(
                            f"Make '{name}' definitely assigned: declare "
                            "a local with a value, or assign a field in a "
                            "top-level statement of Initialize before any "
                            "return or call to a method of the game"
                        ),
                        variable=name,
                        method=self._scope.method_name,
                    )
                )
        return not unassigned

    # -- folds -----------------------------------------------------------

    def transform_unary_operation(
        self, unary_op: frog_ast.UnaryOperation
    ) -> frog_ast.Expression:
        new_op = self._transform_children(unary_op)
        if new_op.operator == frog_ast.UnaryOperators.NOT and isinstance(
            new_op.expression, frog_ast.Boolean
        ):
            return frog_ast.Boolean(not new_op.expression.bool)
        return new_op

    def transform_binary_operation(
        self, binary_op: frog_ast.BinaryOperation
    ) -> frog_ast.Expression:
        new_op = self._transform_children(binary_op)
        op = new_op.operator
        if op not in _LITERAL_RELATIONS:
            return new_op
        left = new_op.left_expression
        right = new_op.right_expression
        relation = _LITERAL_RELATIONS[op]
        is_eq = op in (
            frog_ast.BinaryOperators.EQUALS,
            frog_ast.BinaryOperators.NOTEQUALS,
        )
        if isinstance(left, frog_ast.Integer) and isinstance(right, frog_ast.Integer):
            if is_eq and left.num != right.num:
                self._note_distinct_integers(new_op)
                return new_op
            return frog_ast.Boolean(relation(left.num, right.num))
        if not is_eq:
            return new_op
        if isinstance(left, frog_ast.Boolean) and isinstance(right, frog_ast.Boolean):
            return frog_ast.Boolean(relation(left.bool, right.bool))
        if isinstance(left, frog_ast.NoneExpression):
            other = right
        elif isinstance(right, frog_ast.NoneExpression):
            other = left
        else:
            return new_op
        if isinstance(other, _NON_NONE_LITERALS) and self._literal_is_total(other):
            return frog_ast.Boolean(op == frog_ast.BinaryOperators.NOTEQUALS)
        return new_op

    def _note_distinct_integers(self, comparison: frog_ast.BinaryOperation) -> None:
        """Records why ``0 == 1`` stays: the fold does not know its type."""
        if self.ctx is None:
            return
        self.ctx.near_misses.append(
            NearMiss(
                transform_name="Fold Literal Conditions",
                reason=(
                    f"'{comparison}' not folded: distinct integer literals "
                    "may be equal mod q when compared at type ModInt<q>, "
                    "and the fold does not know the type"
                ),
                location=comparison.origin,
                suggestion=(
                    "Keep the comparison in the adjacent game so both games "
                    "canonicalize to the same condition"
                ),
                variable=None,
                method=self._scope.method_name,
            )
        )


class EmptyCollectionFieldTransformer(Transformer):
    """Folds ``e in F`` to ``false`` and ``|F|`` to ``0`` for the collection
    fields named in *fields*.

    The caller (:class:`EmptyCollectionField`) picks the fields and checks
    afterwards that no other occurrence of them survives. Folding ``e in F``
    drops the evaluation of ``e``. Evaluation is total (FROGLANG_REFERENCE.md
    section 6.9), so that is unobservable unless ``e`` makes a call, which
    may be non-deterministic or sample a random function lazily. An
    ``e in F`` whose ``e`` makes a call is kept, and ``blocked`` records why.
    """

    def __init__(self, fields: frozenset[str]) -> None:
        self.fields = fields
        self.blocked: dict[str, str] = {}

    def transform_binary_operation(
        self, binary_op: frog_ast.BinaryOperation
    ) -> frog_ast.Expression:
        new_op = self._transform_children(binary_op)
        field = new_op.right_expression
        if not (
            new_op.operator == frog_ast.BinaryOperators.IN
            and isinstance(field, frog_ast.Variable)
            and field.name in self.fields
        ):
            return new_op
        call = next(
            (
                node
                for node in _walk_nodes(new_op.left_expression)
                if isinstance(node, frog_ast.FuncCall)
            ),
            None,
        )
        if call is None:
            return frog_ast.Boolean(False)
        self.blocked.setdefault(
            field.name, f"'{new_op}' was kept: its element makes the call '{call}'"
        )
        return new_op

    def transform_unary_operation(
        self, unary_op: frog_ast.UnaryOperation
    ) -> frog_ast.Expression:
        new_op = self._transform_children(unary_op)
        field = new_op.expression
        if (
            new_op.operator == frog_ast.UnaryOperators.SIZE
            and isinstance(field, frog_ast.Variable)
            and field.name in self.fields
        ):
            return frog_ast.Integer(0)
        return new_op


def _collection_field_candidates(
    game: frog_ast.Game, ctx: PipelineContext
) -> frozenset[str]:
    """The ``Set<T>`` and ``Map`` fields of *game* declared without an
    initializer whose name nothing else in scope can bind: no game
    parameter, proof ``let:`` name, method parameter, loop binder or local
    declaration shares it (a typed declaration with a value is also an
    occurrence of the name, which :class:`EmptyCollectionField` rejects
    anyway).

    Nor is any ``X.name`` in the game: a game does not reach its own fields
    through a field access, but the check that no occurrence of the field
    survives sees only bare variables, so such a spelling declines.

    Nor is a field of a scheme in the proof's namespace
    (:func:`_scheme_field_names`). Inlining a scheme method leaves its
    reads of the scheme's own fields as bare names, which a game field of
    the same name captures. Before the scheme-field rule (F-031) a written
    scheme field kept such reads; with it, and with instantiation refusing a
    scheme field whose initializer may change, a remaining bare read is of
    an unwritten field with no initializer, which is empty too. The
    exclusion stays as defense in depth.
    """
    bound = {parameter.name for parameter in game.parameters}
    for method in game.methods:
        bound.update(parameter.name for parameter in method.signature.parameters)
        for node in _walk_nodes(method.block):
            if isinstance(node, frog_ast.NumericFor):
                bound.add(node.name)
            elif isinstance(node, frog_ast.GenericFor):
                bound.add(node.var_name)
            elif isinstance(node, frog_ast.VariableDeclaration):
                bound.add(node.name)
    bound.update(
        node.name
        for node in _walk_nodes(game)
        if isinstance(node, frog_ast.FieldAccess)
    )
    bound.update(_scheme_field_names(ctx))
    return frozenset(
        field.name
        for field in game.fields
        if field.value is None
        and (
            isinstance(field.type, frog_ast.MapType)
            or (
                isinstance(field.type, frog_ast.SetType)
                and field.type.parameterization is not None
            )
        )
        and field.name not in bound
        and field.name not in ctx.proof_namespace
        and ctx.proof_let_types.get(field.name) is None
    )


def _scheme_field_names(ctx: PipelineContext) -> set[str]:
    """The field names of every scheme reachable from the proof's namespace."""
    names: set[str] = set()
    for value in ctx.proof_namespace.values():
        for node in _walk_nodes(value):
            if isinstance(node, frog_ast.Scheme):
                names.update(field.name for field in node.fields)
    return names


def _writes_name(game: frog_ast.Game, name: str) -> bool:
    """True if some statement of *game* assigns, samples into or
    accumulates into (``<-uniq[name]``) the variable *name* or an element
    of it."""
    for node in _walk_nodes(game):
        if (
            isinstance(
                node, (frog_ast.Assignment, frog_ast.Sample, frog_ast.UniqueSample)
            )
            and lvalue_base_name(node.var) == name
        ):
            return True
        if (
            isinstance(node, frog_ast.UniqueSample)
            and lvalue_base_name(node.unique_set) == name
        ):
            return True
    return False


class BranchEliminiationTransformer(BlockTransformer):
    """Removes if/else-if branches whose conditions are statically known.

    When a condition is the literal ``true``, the branch body is inlined
    and all subsequent branches are dropped.  When a condition is the
    literal ``false``, the branch is removed entirely.  If every branch
    is eliminated the whole if-statement is removed.
    """

    def __init__(self, ctx: PipelineContext | None = None) -> None:
        self.ctx = ctx

    def _transform_block_wrapper(
        self,
        block: frog_ast.Block,
    ) -> frog_ast.Block:
        for index, statement in enumerate(block.statements):
            if isinstance(statement, frog_ast.IfStatement):
                if_statement = statement
                new_if_statement = copy.deepcopy(if_statement)

                i = 0
                while True:
                    if i >= len(new_if_statement.conditions):
                        break
                    condition = new_if_statement.conditions[i]
                    if isinstance(condition, frog_ast.Boolean) and condition.bool:
                        new_if_statement.conditions = new_if_statement.conditions[
                            : i + 1
                        ]
                        new_if_statement.blocks = new_if_statement.blocks[: i + 1]
                        if i == len(new_if_statement.conditions) - 1 and i > 0:
                            del new_if_statement.conditions[-1]
                        break
                    if isinstance(condition, frog_ast.Boolean) and not condition.bool:
                        del new_if_statement.conditions[i]
                        del new_if_statement.blocks[i]
                    else:
                        i += 1

                prior_block = frog_ast.Block(block.statements[:index])
                remaining_block = frog_ast.Block(block.statements[index + 1 :])

                if not new_if_statement.blocks:
                    return prior_block + remaining_block

                if (
                    len(new_if_statement.conditions) == 1
                    and isinstance(new_if_statement.conditions[0], frog_ast.Boolean)
                    and new_if_statement.conditions[0].bool
                ):
                    # ``if (true) { B } ...`` -> splice the then-branch B.
                    return self.transform_block(
                        prior_block + new_if_statement.blocks[0] + remaining_block
                    )

                if not new_if_statement.conditions:
                    # No arm condition holds, so the else executes. F-125: splice
                    # ``blocks[-1]`` -- the block ``has_else_block()`` designates
                    # as the else -- not ``blocks[0]``. On the reachable path the
                    # paired condition+block deletion above leaves a single block
                    # (``blocks[-1] == blocks[0]``); the two differ only on a
                    # malformed, directly-constructed ``IfStatement([], [b1, b2])``,
                    # where splicing ``blocks[0]`` would run the wrong block and
                    # drop the else.
                    return self.transform_block(
                        prior_block + new_if_statement.blocks[-1] + remaining_block
                    )

                if new_if_statement != if_statement:
                    return self.transform_block(
                        prior_block
                        + frog_ast.Block([new_if_statement])
                        + remaining_block
                    )

                # Near-miss: if-statement found but no condition is a literal
                if (
                    self.ctx is not None
                    and new_if_statement == if_statement
                    and all(
                        not isinstance(c, frog_ast.Boolean)
                        for c in if_statement.conditions
                    )
                ):
                    self.ctx.near_misses.append(
                        NearMiss(
                            transform_name="Branch Elimination",
                            reason=(
                                "Branch not eliminated: no condition is "
                                "a compile-time constant"
                            ),
                            location=None,
                            suggestion=None,
                            variable=None,
                            method=None,
                        )
                    )
        return block


class UniqExclusionBranchEliminationTransformer(BlockTransformer):
    """Simplifies ``==`` / ``!=`` expressions whose result follows from
    ``<-uniq[S]`` constraints.

    For ``v <-uniq[S] T;`` in scope, every element of ``S`` is guaranteed
    distinct from ``v`` by FrogLang's exclusion-sampling semantics.  When a
    later expression contains ``v == s`` or ``s == v`` for some ``s`` that
    is structurally equal to an element of ``S`` (or, by transitivity,
    ``s <-uniq[S']`` with ``v`` lexically in ``S'``), the comparison is
    statically ``false``; ``v != s`` is statically ``true``.  This transform
    rewrites those subexpressions to the corresponding Boolean literal so
    that downstream passes (``BooleanIdentity``, ``BranchElimination``)
    fold the surrounding control flow.

    Constraint scope is **block-local**: tracking does not cross method
    boundaries or follow constraints into nested blocks (the transform
    recurses into nested blocks via the standard ``BlockTransformer``
    walk, but each block restarts its own constraint map).  A constraint
    is invalidated as soon as either side (the sampled variable, or any
    name appearing in its exclusion-set elements) is reassigned in the
    same block.

    Soundness: ``<-uniq[S]`` semantics guarantee ``v not in S`` at sample
    time; if neither ``v`` nor any free variable of an ``S`` element has
    been mutated since, the structural equality ``v == s`` is provably
    ``false``.  This is the same reasoning that justifies
    ``FreshInputRFToUniform`` (see TRANSFORMS.md).

    Determinism precondition: an exclusion element that contains a
    non-deterministic call (e.g. an unannotated ``F.eval()``) denotes an
    independent draw.  A later, structurally-identical ``v == F.eval()``
    re-evaluates the call, so the two values are NOT provably distinct and
    the fold to ``false`` would be unsound.  ``_exclusion_elements`` drops
    any such element (and records a near-miss) so it is never tracked as a
    constraint.
    """

    def __init__(self, ctx: PipelineContext | None = None) -> None:
        self.ctx = ctx

    @staticmethod
    def _free_variable_names(expr: frog_ast.Expression) -> set[str]:
        """Return the names of every ``Variable`` node free in *expr*.

        Used to detect when a name appearing in an exclusion-set element
        has been reassigned, which invalidates the constraint.
        """
        names: set[str] = set()

        def _collect(node: frog_ast.ASTNode) -> bool:
            if isinstance(node, frog_ast.Variable):
                names.add(node.name)
            return False

        SearchVisitor(_collect).visit(expr)
        return names

    def _exclusion_elements(
        self, unique_set: frog_ast.Expression
    ) -> tuple[list[frog_ast.Expression], set[str]] | None:
        """Extract the list of exclusion elements from a ``<-uniq[S]`` set.

        Currently handles literal sets ``{a, b, ...}``.  Returns the list
        of elements together with the union of their free-variable names
        (used for invalidation tracking).  Returns ``None`` if the set is
        not a literal or if any element contains a non-deterministic call
        (such an element re-evaluates differently when re-stated in a
        later comparison, so the exclusion does not justify folding).
        """
        if not isinstance(unique_set, frog_ast.Set):
            return None
        namespace = self.ctx.proof_namespace if self.ctx else {}
        let_types = self.ctx.proof_let_types if self.ctx else None
        all_free: set[str] = set()
        for el in unique_set.elements:
            if has_nondeterministic_call(el, namespace, let_types):
                self._note_nondeterministic_element(el)
                return None
            all_free |= self._free_variable_names(el)
        return list(unique_set.elements), all_free

    def _note_nondeterministic_element(self, element: frog_ast.Expression) -> None:
        if self.ctx is None:
            return
        self.ctx.near_misses.append(
            NearMiss(
                transform_name="Uniq Exclusion Branch Elimination",
                reason=(
                    "Exclusion-set element contains a non-deterministic call, "
                    "so a later structurally-identical comparison re-evaluates "
                    "it to an independent value; the equality cannot be folded "
                    "to false"
                ),
                location=None,
                suggestion=None,
                variable=str(element),
                method=None,
            )
        )

    def _note_self_referential_element(self, var_name: str) -> None:
        if self.ctx is None:
            return
        self.ctx.near_misses.append(
            NearMiss(
                transform_name="Uniq Exclusion Branch Elimination",
                reason=(
                    "Exclusion-set element references the sampled variable "
                    "itself, so it denotes the variable's pre-draw value; a "
                    "later equality on that variable cannot be folded to false"
                ),
                location=None,
                suggestion=None,
                variable=var_name,
                method=None,
            )
        )

    @staticmethod
    def _written_var_names(stmt: frog_ast.Statement) -> set[str]:
        """Return the set of variable names written anywhere inside *stmt*.

        Used to invalidate constraints when a tracked variable (or a
        free variable of its exclusion-set elements) is reassigned.

        Walks the full statement, so writes nested in if/for branches
        count, and resolves element writes (``M[k] = v``) and slice
        writes through ``ArrayAccess``/``Slice`` layers to the backing
        variable. Invalidation happens before the statement's conditions
        are rewritten, so an if-statement writing a tracked variable in
        its own branch conservatively forgoes the fold of its own
        condition.
        """
        names: set[str] = set()

        def _collect(node: frog_ast.ASTNode) -> bool:
            if isinstance(
                node, (frog_ast.Assignment, frog_ast.Sample, frog_ast.UniqueSample)
            ):
                # `lvalue_base_name` peels element/slice/field accesses to the
                # written base name, so `M[k] = v`, `a[i:j] = v`, and the
                # `X.f = b;` FieldAccess case (the latter previously invisible)
                # all register a write.
                base = lvalue_base_name(node.var)
                if base is not None:
                    names.add(base)
                # The stateful `x <-uniq[S] T` form implicitly does
                # `S = S union {x}`, an adversary-observable write to S. A
                # constraint whose exclusion element reads S must be
                # invalidated when a later draw mutates S; tracking only
                # `node.var` left that constraint folding against a stale
                # snapshot (F-072). We record the SET lvalue's base name
                # (`S`, or the function of `F.domain`) via `lvalue_base_name`,
                # which is None for a literal set (nothing to insert into) so
                # element variables are not spuriously marked written. The
                # pure `x <- T \ E` form performs no insertion, so it writes
                # nothing beyond its target.
                if (
                    isinstance(node, frog_ast.UniqueSample)
                    and node.surface_form == "uniq"
                ):
                    set_base = lvalue_base_name(node.unique_set)
                    if set_base is not None:
                        names.add(set_base)
            return False

        SearchVisitor(_collect).visit(stmt)
        return names

    def _try_simplify_eq(
        self,
        operator: frog_ast.BinaryOperators,
        left: frog_ast.Expression,
        right: frog_ast.Expression,
        constraints: dict[str, list[frog_ast.Expression]],
    ) -> frog_ast.Expression | None:
        """Return a Boolean literal if (left op right) follows from a
        ``<-uniq`` constraint; ``None`` otherwise.
        """
        if operator not in (
            frog_ast.BinaryOperators.EQUALS,
            frog_ast.BinaryOperators.NOTEQUALS,
        ):
            return None

        # Try left as the sampled var, right as a candidate exclusion element
        # (and symmetric).
        for sampled, candidate in ((left, right), (right, left)):
            if not isinstance(sampled, frog_ast.Variable):
                continue
            elems = constraints.get(sampled.name)
            if elems is None:
                continue
            for el in elems:
                if el == candidate:
                    if operator == frog_ast.BinaryOperators.EQUALS:
                        return frog_ast.Boolean(False)
                    return frog_ast.Boolean(True)
        return None

    def _rewrite_expr(
        self,
        expr: frog_ast.Expression,
        constraints: dict[str, list[frog_ast.Expression]],
    ) -> frog_ast.Expression:
        """Recursively rewrite ``==``/``!=`` subexpressions whose result is
        determined by a ``<-uniq`` constraint, leaving everything else
        unchanged.  Constraints do NOT propagate into nested blocks here
        (those are handled by the BlockTransformer recursion).
        """
        if isinstance(expr, frog_ast.BinaryOperation):
            new_left = self._rewrite_expr(expr.left_expression, constraints)
            new_right = self._rewrite_expr(expr.right_expression, constraints)
            simplified = self._try_simplify_eq(
                expr.operator, new_left, new_right, constraints
            )
            if simplified is not None:
                return simplified
            if (
                new_left is not expr.left_expression
                or new_right is not expr.right_expression
            ):
                return frog_ast.BinaryOperation(expr.operator, new_left, new_right)
            return expr
        if isinstance(expr, frog_ast.UnaryOperation):
            new_inner = self._rewrite_expr(expr.expression, constraints)
            if new_inner is not expr.expression:
                return frog_ast.UnaryOperation(expr.operator, new_inner)
            return expr
        if isinstance(expr, frog_ast.Tuple):
            new_values = [self._rewrite_expr(v, constraints) for v in expr.values]
            if any(nv is not ov for nv, ov in zip(new_values, expr.values)):
                return frog_ast.Tuple(new_values)
            return expr
        if isinstance(expr, frog_ast.FuncCall):
            new_args = [self._rewrite_expr(a, constraints) for a in expr.args]
            if any(na is not oa for na, oa in zip(new_args, expr.args)):
                return frog_ast.FuncCall(expr.func, new_args)
            return expr
        if isinstance(expr, frog_ast.ArrayAccess):
            new_arr = self._rewrite_expr(expr.the_array, constraints)
            new_idx = self._rewrite_expr(expr.index, constraints)
            if new_arr is not expr.the_array or new_idx is not expr.index:
                return frog_ast.ArrayAccess(new_arr, new_idx)
            return expr
        if isinstance(expr, frog_ast.Slice):
            new_arr = self._rewrite_expr(expr.the_array, constraints)
            new_start = self._rewrite_expr(expr.start, constraints)
            new_end = self._rewrite_expr(expr.end, constraints)
            if (
                new_arr is not expr.the_array
                or new_start is not expr.start
                or new_end is not expr.end
            ):
                return frog_ast.Slice(new_arr, new_start, new_end)
            return expr
        return expr

    def _transform_block_wrapper(
        self,
        block: frog_ast.Block,
    ) -> frog_ast.Block:
        # var_name -> exclusion elements (list of Expressions)
        constraints: dict[str, list[frog_ast.Expression]] = {}
        # var_name -> set of free-variable names whose mutation invalidates
        # the constraint
        invalidators: dict[str, set[str]] = {}
        new_stmts: list[frog_ast.Statement] = []
        changed = False
        for stmt in block.statements:
            written = self._written_var_names(stmt)
            # Invalidate any constraint whose sampled var or free-variable
            # of an exclusion element was reassigned BEFORE this statement
            # rewrites its expressions (so a self-shadowing reassignment
            # invalidates first, then we may add a new constraint).
            if written:
                to_drop = []
                for var_name, free_set in invalidators.items():
                    if var_name in written or (free_set & written):
                        to_drop.append(var_name)
                for v in to_drop:
                    constraints.pop(v, None)
                    invalidators.pop(v, None)

            if isinstance(stmt, frog_ast.IfStatement):
                new_conditions = [
                    self._rewrite_expr(c, constraints) for c in stmt.conditions
                ]
                if new_conditions != stmt.conditions:
                    changed = True
                    new_stmts.append(frog_ast.IfStatement(new_conditions, stmt.blocks))
                else:
                    new_stmts.append(stmt)
            elif isinstance(stmt, frog_ast.UniqueSample) and isinstance(
                stmt.var, frog_ast.Variable
            ):
                extracted = self._exclusion_elements(stmt.unique_set)
                if extracted is not None:
                    elems, _ = extracted
                    # F-070: an exclusion element that mentions the sampled
                    # variable itself denotes that variable's PRE-draw value.
                    # After the draw, a later `stmt.var == el` compares the new
                    # value to the new value (true), but the element snapshot
                    # records the dead pre-write value, so folding it to false
                    # is unsound (e.g. `x <-uniq[{x}] T;` then `if (x == x)`).
                    # Drop any such element; the snapshot is unreliable.
                    kept = [
                        el
                        for el in elems
                        if stmt.var.name not in self._free_variable_names(el)
                    ]
                    if len(kept) != len(elems):
                        self._note_self_referential_element(stmt.var.name)
                    if kept:
                        free_vars: set[str] = set()
                        for el in kept:
                            free_vars |= self._free_variable_names(el)
                        constraints[stmt.var.name] = kept
                        invalidators[stmt.var.name] = free_vars
                new_stmts.append(stmt)
            else:
                # Apply the rewrite to other statement-level expressions, e.g.,
                # Assignment RHS, Return, Sample sampled_from, FuncCall args.
                # Done conservatively to avoid touching non-condition contexts
                # in this pass; ``BranchElimination`` only consumes conditions.
                # For simplicity (and to keep the soundness story narrow) we
                # leave non-condition expressions untouched here.
                new_stmts.append(stmt)

        if not changed:
            return block
        return frog_ast.Block(new_stmts)


def _alpha_names(taken: set[str]) -> Callable[[], str]:
    """A supply of the names ``__alpha_1__``, ``__alpha_2__``, ... that are
    not in *taken*, in that order."""
    counter = itertools.count(1)

    def fresh() -> str:
        while True:
            name = f"__alpha_{next(counter)}__"
            if name not in taken:
                return name

    return fresh


def _normalize_block_locals(block: frog_ast.Block, taken: set[str]) -> frog_ast.Block:
    """*block* with every name it binds renamed, in the order the binders
    occur, to the first ``__alpha_<k>__`` names not in *taken*.

    The renaming follows position-sensitive scope (``rename_block_binders``),
    so a read of a field or outer name that precedes a same-named local's
    declaration keeps its name (F-130, A1). *taken* must hold every name the
    compared blocks mention, so a new name never fuses with a name a block
    reads where nothing in it binds that name, such as a field or a proof
    ``let:`` entry literally named ``__alpha_1__`` (F-130, A2)."""
    return rename_block_binders(block, _alpha_names(taken))


def _rename_binders_blindly(block: frog_ast.Block, taken: set[str]) -> frog_ast.Block:
    """*block* with every variable named like one of its binders renamed,
    whatever binding the occurrence resolves to; the comparison Simplify Ifs
    made before F-130's fix. Used only to report a near miss."""
    fresh = _alpha_names(taken)
    ast_map = frog_ast.ASTMap[frog_ast.ASTNode](identity=False)
    for name in block_binder_names(block):
        ast_map.set(frog_ast.Variable(name), frog_ast.Variable(fresh()))
    return SubstitutionTransformer(ast_map).transform(copy.deepcopy(block))


def _unrenamable_binders(block: frog_ast.Block) -> set[str]:
    """Names *block* binds that a renaming of its binders could not follow:
    a binder also named in a type position of the block (the renaming would
    rewrite the type name with it; the type checker reads such a name as the
    local, so only an ill-typed game has one), and the names of a tuple
    destructuring, which the parser desugars before the engine sees it."""
    names = set(block_binder_names(block)) & type_position_names(block)

    def _destructuring(node: frog_ast.ASTNode) -> bool:
        if isinstance(node, frog_ast.DestructuringBinding):
            names.update(node.names)
        return False

    SearchVisitor(_destructuring).visit(block)
    return names


def _alpha_equivalent_blocks(
    a: frog_ast.Block,
    b: frog_ast.Block,
    note: Callable[[str, set[str]], None],
) -> bool:
    """Whether *a* and *b* are the same block up to the names of the
    variables each one binds. *note* receives a near miss when the blocks
    look alike but the comparison cannot accept them."""
    taken = block_mentioned_names(a) | block_mentioned_names(b)
    unrenamable = _unrenamable_binders(a) | _unrenamable_binders(b)
    if unrenamable:
        if _rename_binders_blindly(a, taken) == _rename_binders_blindly(b, taken):
            note(
                "Branches look alike up to the names of their locals, but "
                "a local's name is also used as a type name (or bound by a "
                "tuple destructuring), so the branches are not compared",
                unrenamable,
            )
        return False
    normal_a = _normalize_block_locals(a, taken)
    normal_b = _normalize_block_locals(b, taken)
    if normal_a == normal_b:
        return True
    if _rename_binders_blindly(a, taken) == _rename_binders_blindly(b, taken):
        # Alike only if a read outside a local's scope is taken for it.
        outside = (set(block_binder_names(a)) & block_mentioned_names(normal_a)) | (
            set(block_binder_names(b)) & block_mentioned_names(normal_b)
        )
        note(
            "Branches match only if a read of a name outside the scope of "
            "a same-named local (before its declaration, or after the block "
            "that declares it) is taken for that local; they are kept apart",
            outside,
        )
    return False


class SimplifyIfTransformer(Transformer):
    """Merges adjacent if/else-if branches that have identical bodies.

    When two consecutive branches execute the same block (up to alpha-
    renaming of locally-scoped variables), their conditions are combined
    with OR and one copy of the block is kept.  An else block that
    duplicates the preceding branch is also removed.

    Example::

        if (a) { return x; } else if (b) { return x; }
      becomes:
        if (a || b) { return x; }
    """

    def __init__(self, ctx: PipelineContext | None = None) -> None:
        self.ctx = ctx
        self._method: str | None = None

    def transform_method(self, method: frog_ast.Method) -> frog_ast.Method:
        saved = self._method
        self._method = method.signature.name
        try:
            return self._transform_children(method)
        finally:
            self._method = saved

    def _note(self, reason: str, names: set[str]) -> None:
        if self.ctx is None:
            return
        self.ctx.near_misses.append(
            NearMiss(
                transform_name="Simplify Ifs",
                reason=reason,
                location=None,
                suggestion=None,
                variable=", ".join(sorted(names)) or None,
                method=self._method,
            )
        )

    def _alpha_equivalent(self, a: frog_ast.Block, b: frog_ast.Block) -> bool:
        return _alpha_equivalent_blocks(a, b, self._note)

    def transform_if_statement(
        self, if_statement: frog_ast.IfStatement
    ) -> frog_ast.IfStatement:
        new_blocks: list[frog_ast.Block] = copy.deepcopy(if_statement.blocks)
        new_conditions = copy.deepcopy(if_statement.conditions)
        index = 0
        while index < len(new_blocks) - (1 if not if_statement.has_else_block() else 2):
            if self._alpha_equivalent(new_blocks[index], new_blocks[index + 1]):
                del new_blocks[index]
                new_conditions[index] = frog_ast.BinaryOperation(
                    frog_ast.BinaryOperators.OR,
                    copy.deepcopy(new_conditions[index]),
                    copy.deepcopy(new_conditions[index + 1]),
                )
                del new_conditions[index + 1]
            else:
                index += 1

        if if_statement.has_else_block():
            if self._alpha_equivalent(new_blocks[-1], new_blocks[-2]):
                del new_blocks[-1]
                del new_conditions[-1]

            if not new_conditions:
                new_conditions = [frog_ast.Boolean(True)]
        return frog_ast.IfStatement(new_conditions, new_blocks)


class SimplifyIfTailTransformer(BlockTransformer):
    """Drops the last branch of an ``if`` with no else when the statements
    after the ``if`` repeat it.

    In ``if (c1) {B1} ... else if (ck) {Bk} T`` (the rest of the block),
    where every run of Bk returns and Bk is T up to the names of their
    locals, a run that reaches the test of ``ck`` goes on with the same code
    whether ``ck`` holds or not: Bk if it does, T if it does not (an earlier
    branch that falls through is not taken on that run). So the branch can
    go, and the whole ``if`` when it is the only branch. The test of ``ck``
    is then no longer evaluated, so the rewrite needs ``ck`` to have no
    effect (no call other than of a ``deterministic`` primitive method, no
    map/array index); otherwise it records a near miss. This is the implicit
    form of an else that repeats the branch before it (Simplify If).

    Example::

        if (b) { r <- T; return r; } s <- T; return s;
      becomes:
        s <- T; return s;
    """

    def __init__(self, ctx: PipelineContext | None = None) -> None:
        self.ctx = ctx
        self._method: str | None = None

    def transform_method(self, method: frog_ast.Method) -> frog_ast.Method:
        saved = self._method
        self._method = method.signature.name
        try:
            return self._transform_children(method)
        finally:
            self._method = saved

    def _note(self, reason: str, names: set[str]) -> None:
        if self.ctx is None:
            return
        self.ctx.near_misses.append(
            NearMiss(
                transform_name="Simplify Ifs",
                reason=reason,
                location=None,
                suggestion=None,
                variable=", ".join(sorted(names)) or None,
                method=self._method,
            )
        )

    def _last_branch_repeats_tail(
        self, if_statement: frog_ast.IfStatement, tail: frog_ast.Block
    ) -> bool:
        last = if_statement.blocks[-1]
        return (
            not if_statement.has_else_block()
            and bool(last.statements)
            and isinstance(last.statements[-1], frog_ast.ReturnStatement)
            and len(last.statements) == len(tail.statements)
            and _alpha_equivalent_blocks(last, tail, self._note)
        )

    def _transform_block_wrapper(self, block: frog_ast.Block) -> frog_ast.Block:
        namespace = self.ctx.proof_namespace if self.ctx is not None else {}
        statements = list(block.statements)
        index = 0
        while index < len(statements):
            statement = statements[index]
            if not (
                isinstance(statement, frog_ast.IfStatement)
                and self._last_branch_repeats_tail(
                    statement, frog_ast.Block(statements[index + 1 :])
                )
            ):
                index += 1
                continue
            blocker = _first_effectful_node([statement.conditions[-1]], namespace)
            if blocker is not None:
                self._note(
                    f"The last branch of an if repeats the statements after "
                    f"the if, but dropping it would drop the evaluation of "
                    f"its condition, which evaluates '{blocker}' and may have "
                    f"an effect",
                    set(),
                )
                index += 1
                continue
            if len(statement.blocks) == 1:
                del statements[index]
            else:
                statements[index] = frog_ast.IfStatement(
                    statement.conditions[:-1], statement.blocks[:-1]
                )
        return frog_ast.Block(statements)


def _implied_facts(
    cond: frog_ast.Expression, value: bool
) -> list[tuple[frog_ast.Expression, bool]]:
    """``cond`` with its truth *value*, then what that value forces on parts
    of ``cond``: a false ``a || b`` makes both ``a`` and ``b`` false, a true
    ``a && b`` makes both true, and ``!a`` having a value fixes ``a``."""
    facts = [(cond, value)]
    if (
        isinstance(cond, frog_ast.UnaryOperation)
        and cond.operator == frog_ast.UnaryOperators.NOT
    ):
        facts += _implied_facts(cond.expression, not value)
    elif isinstance(cond, frog_ast.BinaryOperation) and (
        (cond.operator == frog_ast.BinaryOperators.OR and not value)
        or (cond.operator == frog_ast.BinaryOperators.AND and value)
    ):
        facts += _implied_facts(cond.left_expression, value)
        facts += _implied_facts(cond.right_expression, value)
    return facts


def _bool_flags(game: frog_ast.Game | None, method: frog_ast.Method) -> set[str]:
    """The names each of whose declarations in *method* (its parameters and
    typed locals) and in *game* (its parameters and fields) is a ``Bool``.

    Every declaration counts, not only the last one, so a name declared
    ``Bool`` in one block and another type elsewhere is not a flag."""
    types: dict[str, list[frog_ast.Type]] = {}

    def add(name: str, the_type: frog_ast.Type) -> None:
        types.setdefault(name, []).append(the_type)

    if game is not None:
        for parameter in game.parameters:
            add(parameter.name, parameter.type)
        for field in game.fields:
            add(field.name, field.type)
    for parameter in method.signature.parameters:
        add(parameter.name, parameter.type)

    def visit(node: frog_ast.ASTNode) -> bool:
        if (
            isinstance(
                node, (frog_ast.Assignment, frog_ast.Sample, frog_ast.UniqueSample)
            )
            and node.the_type is not None
            and isinstance(node.var, frog_ast.Variable)
        ):
            add(node.var.name, node.the_type)
        elif isinstance(node, frog_ast.VariableDeclaration):
            add(node.name, node.type)
        elif isinstance(node, frog_ast.NumericFor):
            add(node.name, frog_ast.IntType())
        elif isinstance(node, frog_ast.GenericFor):
            add(node.var_name, node.var_type)
        return False

    SearchVisitor(visit).visit(method.block)
    return {
        name
        for name, declared in types.items()
        if all(isinstance(the_type, frog_ast.BoolType) for the_type in declared)
    }


class GuardConditionSimplificationTransformer(Transformer):
    """Replaces an if-condition by its known truth value inside its branches.

    Within ``if (C) { then } else { els }``, ``C`` holds throughout ``then``
    and is false throughout ``els`` (when ``C`` is deterministic and none of
    its variables are reassigned in the branch). So occurrences of ``C`` are
    replaced by ``true`` in ``then`` and by ``false`` in ``els``, after which
    boolean-identity / branch-elimination passes finish the simplification.

    Example::

        if (c in S) { v = c in S; } else { v = c in S && w; }
      becomes:
        if (c in S) { v = true; } else { v = false && w; }   (-> v = false)

    This collapses redundant re-tests of a membership/boolean guard -- e.g.
    when a reduction gates an oracle call on a set membership that the
    oracle itself also checks.
    """

    def __init__(self, ctx: PipelineContext | None = None) -> None:
        self.ctx = ctx
        self._game: frog_ast.Game | None = None
        self._flags: set[str] = set()

    def transform_game(self, game: frog_ast.Game) -> frog_ast.Game:
        saved = self._game
        self._game = game
        try:
            return self._transform_children(game)
        finally:
            self._game = saved

    def transform_method(self, method: frog_ast.Method) -> frog_ast.Method:
        saved = self._flags
        self._flags = _bool_flags(self._game, method)
        try:
            return self._transform_children(method)
        finally:
            self._flags = saved

    def _is_deterministic(self, expr: frog_ast.Expression) -> bool:
        namespace = self.ctx.proof_namespace if self.ctx else {}
        let_types = self.ctx.proof_let_types if self.ctx else None
        return not has_nondeterministic_call(expr, namespace, let_types)

    def _note_unstable_guard(self, cond: frog_ast.Expression) -> None:
        if self.ctx is None:
            return
        self.ctx.near_misses.append(
            NearMiss(
                transform_name="Guard Condition Simplification",
                reason=(
                    "Guard not substituted into its branch: a variable the "
                    "guard reads is reassigned, has an element/field/slice "
                    "write, is inserted into via <-uniq, or is rebound by a "
                    "loop in the branch, so the guard's value is not invariant"
                ),
                location=None,
                suggestion=None,
                variable=str(cond),
                method=None,
            )
        )

    def _substitute(
        self,
        block: frog_ast.Block,
        cond: frog_ast.Expression,
        value: bool,
        whole_condition: bool = True,
    ) -> frog_ast.Block:
        """Substitute *cond*'s truth *value* into *block*.

        The whole condition is substituted when *whole_condition* is set (the
        branches of the ``if`` itself, as always). The facts it implies about
        its parts are substituted only for Boolean variables (flags): those
        are what lets a compound guard such as ``revealed || !challenged``
        settle a later ``if (revealed)``, while replacing a comparison by a
        constant would hide it from the passes that reason about it (e.g.
        ``FoldEquivalentReturnBranch``). A part is a flag only if every
        declaration of its name is a ``Bool`` (F-370(f)): ``||`` is also
        bit-string concatenation, and the decomposition does not look at
        operand types."""
        replace_map = frog_ast.ASTMap[frog_ast.ASTNode](identity=False)
        for index, (fact, fact_value) in enumerate(_implied_facts(cond, value)):
            if not (
                (index == 0 and whole_condition)
                or (isinstance(fact, frog_ast.Variable) and fact.name in self._flags)
            ):
                continue
            try:
                replace_map.get(fact)
            except KeyError:
                replace_map.set(copy.deepcopy(fact), frog_ast.Boolean(fact_value))
        return SubstitutionTransformer(replace_map).transform(block)

    def transform_block(self, block: frog_ast.Block) -> frog_ast.Block:
        """After ``if (C) { ...; return e; }`` (no else), the rest of the block
        runs only when ``C`` is false: substitute the values that a false
        ``C`` gives its Boolean flags (``C`` itself only when it is a flag)
        into the statements that follow, up to the first one that may change
        a variable ``C`` reads. A part of ``C`` that is not a flag is left in
        place (see :meth:`_substitute`)."""
        statements = list(block.statements)
        for index, statement in enumerate(statements):
            if not (
                isinstance(statement, frog_ast.IfStatement)
                and len(statement.conditions) == 1
                and not statement.has_else_block()
                and statement.blocks[0].statements
                and isinstance(
                    statement.blocks[0].statements[-1], frog_ast.ReturnStatement
                )
            ):
                continue
            cond = statement.conditions[0]
            if isinstance(cond, frog_ast.Boolean) or not self._is_deterministic(cond):
                continue
            cond_vars = referenced_variable_names(cond)
            end = index + 1
            while end < len(statements) and not reassigns_or_rebinds(
                cond_vars, statements[end]
            ):
                end += 1
            if end == index + 1:
                continue
            prefix = self._substitute(
                frog_ast.Block(statements[index + 1 : end]),
                cond,
                False,
                whole_condition=False,
            )
            statements = (
                statements[: index + 1] + list(prefix.statements) + statements[end:]
            )
        return frog_ast.Block([self.transform(s) for s in statements])

    def transform_if_statement(
        self, if_statement: frog_ast.IfStatement
    ) -> frog_ast.IfStatement:
        new_blocks = list(if_statement.blocks)
        if len(if_statement.conditions) == 1:
            cond = if_statement.conditions[0]
            if self._is_deterministic(cond) and not isinstance(cond, frog_ast.Boolean):
                cond_vars = referenced_variable_names(cond)
                if reassigns_or_rebinds(cond_vars, new_blocks[0]):
                    self._note_unstable_guard(cond)
                else:
                    new_blocks[0] = self._substitute(new_blocks[0], cond, True)
                if if_statement.has_else_block():
                    if reassigns_or_rebinds(cond_vars, new_blocks[1]):
                        self._note_unstable_guard(cond)
                    else:
                        new_blocks[1] = self._substitute(new_blocks[1], cond, False)
        # Recurse into the (possibly substituted) children.
        return frog_ast.IfStatement(
            [self.transform(c) for c in if_statement.conditions],
            [self.transform(b) for b in new_blocks],
        )


class IfToBooleanAssignmentTransformer(BlockTransformer):
    """Collapses an if/else that assigns a boolean literal to one variable.

    ::

        if (C) { x = true; } else { x = false; }   ->   x = C;
        if (C) { x = false; } else { x = true; }   ->   x = !C;

    This turns a control-flow encoding of a boolean back into a plain
    assignment, so downstream passes (e.g. IfSplitBranchAssignment) can treat
    the branch as ending in a direct assignment.

    Binding-kind precondition (RC4 capture guard): the two branch statements
    must denote the SAME binding kind -- both typed declarations
    (``the_type is not None``) or both plain assignments to an existing
    binding (``the_type is None``). A field write in one branch and a
    branch-local typed declaration in the other share a name but write
    DIFFERENT storage; merging them into a single enclosing-scope statement
    hoists the local out of branch scope (capturing later field writes) or
    turns a field write into a fresh local declaration. Such a kind-changing
    merge is declined (with a near miss).
    """

    def __init__(self, ctx: PipelineContext | None = None) -> None:
        self.ctx = ctx

    def _note_kind_mismatch(self, var_name: str) -> None:
        if self.ctx is None:
            return
        self.ctx.near_misses.append(
            NearMiss(
                transform_name="If To Boolean Assignment",
                reason=(
                    "If-to-boolean-assignment declined: the two branches write "
                    "the same name with DIFFERENT binding kinds (one a typed "
                    "local declaration, the other a plain assignment), so they "
                    "denote different storage; merging them would hoist a local "
                    "out of branch scope or rebind a field"
                ),
                location=None,
                suggestion=None,
                variable=var_name,
                method=None,
            )
        )

    def _note_hoist_capture(self, var_name: str) -> None:
        if self.ctx is None:
            return
        self.ctx.near_misses.append(
            NearMiss(
                transform_name="If To Boolean Assignment",
                reason=(
                    "If-to-boolean-assignment declined: both branches declare "
                    "the same typed local, but that name is referenced after "
                    "the if, so hoisting the declaration into the enclosing "
                    "scope would capture a later reference (e.g. a field write)"
                ),
                location=None,
                suggestion=None,
                variable=var_name,
                method=None,
            )
        )

    def _transform_block_wrapper(self, block: frog_ast.Block) -> frog_ast.Block:
        for index, statement in enumerate(block.statements):
            if not isinstance(statement, frog_ast.IfStatement):
                continue
            if len(statement.conditions) != 1 or len(statement.blocks) != 2:
                continue
            if not statement.has_else_block():
                continue
            then_block, else_block = statement.blocks
            if len(then_block.statements) != 1 or len(else_block.statements) != 1:
                continue
            then_stmt = then_block.statements[0]
            else_stmt = else_block.statements[0]
            if not (
                isinstance(then_stmt, frog_ast.Assignment)
                and isinstance(else_stmt, frog_ast.Assignment)
                and isinstance(then_stmt.var, frog_ast.Variable)
                and isinstance(else_stmt.var, frog_ast.Variable)
                and then_stmt.var.name == else_stmt.var.name
                and isinstance(then_stmt.value, frog_ast.Boolean)
                and isinstance(else_stmt.value, frog_ast.Boolean)
                # F-085: compare the branch literals by TRUTH VALUE, not by raw
                # Python payload. A `!=` on the payloads fires on a non-canonical
                # pair such as Boolean(2) vs Boolean(True) (2 != True), even
                # though both mean `true`, then rewrites `x = c` -- a
                # probability-changing merge where the sound result is the
                # constant `x = true`. The parser only builds genuine bools, so
                # this normalises a value only a future transform could produce.
                and bool(then_stmt.value.bool) != bool(else_stmt.value.bool)
            ):
                continue
            # RC4 binding-kind guard: both branches must be the same kind of
            # write -- both typed declarations or both plain assignments. A
            # mixed merge changes which storage is written (field vs local) or
            # hoists a branch-local out of scope, capturing later writes.
            if (then_stmt.the_type is None) != (else_stmt.the_type is None):
                self._note_kind_mismatch(then_stmt.var.name)
                continue
            # RC4 hoist guard: when both branches are typed declarations the
            # merged statement is a typed declaration spliced into the
            # ENCLOSING block, hoisting a branch-local out of branch scope. If
            # the declared name is referenced anywhere in the rest of the
            # enclosing block, the hoisted local would capture that reference
            # (e.g. a later ``flag = true;`` field write becomes a write to the
            # new local). Decline unless the name is unused after the if.
            if then_stmt.the_type is not None:
                rest = block.statements[index + 1 :]
                if any(
                    then_stmt.var.name in referenced_variable_names(s)
                    or reassigns_or_rebinds({then_stmt.var.name}, s)
                    for s in rest
                ):
                    self._note_hoist_capture(then_stmt.var.name)
                    continue
            cond = statement.conditions[0]
            value: frog_ast.Expression = (
                copy.deepcopy(cond) if then_stmt.value.bool else _negate_condition(cond)
            )
            new_assign = frog_ast.Assignment(
                then_stmt.the_type or else_stmt.the_type,
                frog_ast.Variable(then_stmt.var.name),
                value,
            )
            return self.transform_block(
                frog_ast.Block(
                    list(block.statements[:index])
                    + [new_assign]
                    + list(block.statements[index + 1 :])
                )
            )
        return block


class SimplifyReturnTransformer(BlockTransformer):
    """Inlines the value of an assignment into a trailing return statement.

    When a block ends with ``Type v = expr; return v;``, the assignment is
    removed and the return is rewritten as ``return expr;``.  Field variables
    are skipped because their assignment is a meaningful state mutation.

    Example::

        BitString<n> v3 = v1 + G.evaluate(v2);
        return v3;
      becomes:
        return v1 + G.evaluate(v2);
    """

    def __init__(self) -> None:
        self.fields: list[str] = []

    def transform_game(self, game: frog_ast.Game) -> frog_ast.Game:
        self.fields = [field.name for field in game.fields]
        new_game = copy.deepcopy(game)
        new_game.methods = [self.transform(method) for method in new_game.methods]
        return new_game

    def transform_reduction(self, reduction: frog_ast.Reduction) -> frog_ast.Reduction:
        # F-127: a Reduction is a Game subclass but dispatches to
        # ``transform_reduction`` (not ``transform_game``), so without this hook
        # ``self.fields`` stayed empty and the trailing-return inlining below
        # deleted a Reduction field write (``f = 7; return f;`` -> ``return 7;``,
        # dropping an observable state mutation). Populate fields the same way,
        # preserving the Reduction's ``to_use`` / ``play_against`` via deepcopy.
        self.fields = [field.name for field in reduction.fields]
        new_reduction = copy.deepcopy(reduction)
        new_reduction.methods = [
            self.transform(method) for method in new_reduction.methods
        ]
        return new_reduction

    def _transform_block_wrapper(self, block: frog_ast.Block) -> frog_ast.Block:
        if not block.statements:
            return block
        last_statement = block.statements[-1]
        if not isinstance(last_statement, frog_ast.ReturnStatement):
            return block
        if not isinstance(last_statement.expression, frog_ast.Variable):
            return block
        if last_statement.expression.name in self.fields:
            return block
        index = len(block.statements) - 1

        def uses_var(variable: frog_ast.Expression, node: frog_ast.ASTNode) -> bool:
            return variable == node

        uses_var_partial = functools.partial(uses_var, last_statement.expression)
        while index >= 0:
            index -= 1
            statement = block.statements[index]
            if SearchVisitor(uses_var_partial).visit(statement) is None:
                continue
            if not isinstance(statement, (frog_ast.Variable, frog_ast.Assignment)):
                break
            if statement.var != last_statement.expression:
                break
            # Check that no intervening statement modifies a free variable
            # of the expression being inlined.  Without this check, moving
            # `expr` from its original evaluation point to the return point
            # could change its value.  The read-set must see variables under
            # FieldAccess (`M` in `|M.keys|`) and the write-set must see
            # element/slice/field writes, `<-uniq[S]` exclusion-set insertion,
            # and loop-binder shadowing -- so both use the node-kind-complete
            # scanners rather than VariableCollectionVisitor/assigns_variable.
            expr_free_vars = referenced_variable_names(statement.value)
            if expr_free_vars:
                for skipped_idx in range(index + 1, len(block.statements) - 1):
                    skipped = block.statements[skipped_idx]
                    if reassigns_or_rebinds(expr_free_vars, skipped):
                        return block
            return self.transform_block(
                frog_ast.Block(block.statements[:index])
                + frog_ast.Block(block.statements[index + 1 : -1])
                + frog_ast.Block([frog_ast.ReturnStatement(statement.value)])
            )

        return block


class RemoveStatementTransformer(BlockTransformer):
    """Filters out specific statement instances from all blocks.

    Statements are matched by identity, so apply it to the very tree the
    statements were taken from (it is copy-on-write: that tree is left
    unchanged).  A statement structurally equal to one in *to_remove* but
    a different object stays: a structural match also deleted an equal
    write elsewhere in the game that the caller never meant (F-382).
    """

    def __init__(self, to_remove: list[frog_ast.Statement]):
        # The list keeps the statements alive, so their ids stay theirs.
        self.to_remove = to_remove
        self._to_remove_ids = {id(statement) for statement in to_remove}

    def _transform_block_wrapper(self, block: frog_ast.Block) -> frog_ast.Block:
        return frog_ast.Block(
            [
                statement
                for statement in block.statements
                if id(statement) not in self._to_remove_ids
            ]
        )


class FlagSetToAssignmentTransformer(BlockTransformer):
    """Folds a conditional flag raise after a known-false flag into an assignment.

    ::

        x = false; S; if (C) { x = true; }   ->   x = false; S; x = C;

    when no statement of S mentions ``x`` (so ``x`` is false right before
    the if). Afterwards ``x`` equals ``C`` on both sides, and ``C`` is
    evaluated exactly once at the same point, so the rewrite is exact even
    when ``C`` makes calls. The earlier ``x = false`` is then a dead store.
    This is the shape an identical-until-bad pair uses to raise a flag in
    Initialize.
    """

    def __init__(self, ctx: PipelineContext) -> None:
        self.ctx = ctx

    @staticmethod
    def _flag_assignment(stmt: frog_ast.Statement, value: bool) -> str | None:
        if (
            isinstance(stmt, frog_ast.Assignment)
            and stmt.the_type is None
            and isinstance(stmt.var, frog_ast.Variable)
            and stmt.value == frog_ast.Boolean(value)
        ):
            return stmt.var.name
        return None

    def _raised_flag(self, stmt: frog_ast.Statement) -> str | None:
        if (
            isinstance(stmt, frog_ast.IfStatement)
            and len(stmt.conditions) == 1
            and len(stmt.blocks) == 1
            and len(stmt.blocks[0].statements) == 1
        ):
            return self._flag_assignment(stmt.blocks[0].statements[0], True)
        return None

    def _transform_block_wrapper(self, block: frog_ast.Block) -> frog_ast.Block:
        known_false: set[str] = set()
        reset_earlier: set[str] = set()
        new_statements: list[frog_ast.Statement] = []
        for stmt in block.statements:
            flag = self._raised_flag(stmt)
            if flag is not None and flag in known_false:
                assert isinstance(stmt, frog_ast.IfStatement)
                replacement = frog_ast.Assignment(
                    None, frog_ast.Variable(flag), copy.deepcopy(stmt.conditions[0])
                )
                replacement.line_num, replacement.column_num = (
                    stmt.line_num,
                    stmt.column_num,
                )
                new_statements.append(replacement)
                known_false.discard(flag)
                continue
            if flag is not None and flag in reset_earlier:
                self.ctx.near_misses.append(
                    NearMiss(
                        transform_name="Flag Set To Assignment",
                        reason=(
                            f"'if (...) {{ {flag} = true; }}' was not folded into"
                            f" '{flag} = ...;': {flag} is mentioned between its"
                            f" reset to false and the if-statement"
                        ),
                        location=stmt.origin,
                        suggestion=(
                            f"move the statements that mention {flag} after the"
                            " if-statement, or before the reset"
                        ),
                        variable=flag,
                        method=None,
                    )
                )
            mentioned = {
                n.name for n in _walk_nodes(stmt) if isinstance(n, frog_ast.Variable)
            }
            known_false -= mentioned
            reset = self._flag_assignment(stmt, False)
            if reset is not None:
                known_false.add(reset)
                reset_earlier.add(reset)
            new_statements.append(stmt)
        return frog_ast.Block(new_statements)


def _is_deterministic_primitive_call(
    node: frog_ast.ASTNode, namespace: frog_ast.Namespace
) -> bool:
    """A call of a ``deterministic`` method of an instantiated primitive.

    Such a call draws no coins and touches no game state
    (FROGLANG_REFERENCE, evaluation order), so evaluating it has no effect.
    Its arguments are separate nodes and are checked on their own.
    """
    if not isinstance(node, frog_ast.FuncCall):
        return False
    method = _lookup_primitive_method(node.func, namespace)
    return method is not None and method.deterministic


def _first_effectful_node(
    expressions: Sequence[frog_ast.Expression], namespace: frog_ast.Namespace
) -> frog_ast.ASTNode | None:
    """The first node of *expressions* whose evaluation may have an effect,
    so that a pass may not drop it: a call (a method may be non-deterministic,
    a random function lazily sampled) other than a call of a
    ``deterministic`` primitive method, or a map/array index or slice (an
    absent-key read). None when evaluating them has no effect."""
    return next(
        (
            node
            for expression in expressions
            for node in _walk_nodes(expression)
            if isinstance(
                node, (frog_ast.FuncCall, frog_ast.ArrayAccess, frog_ast.Slice)
            )
            and not _is_deterministic_primitive_call(node, namespace)
        ),
        None,
    )


class RemoveEmptyIfTransformer(BlockTransformer):
    """Drops an ``if`` statement whose every arm is empty.

    Such a statement writes nothing and continues at the same point on every
    path, so only the evaluation of its conditions could be observable. It is
    removed when that evaluation has no effect: no call (a method may be
    non-deterministic, a random function lazily sampled) other than a call of
    a ``deterministic`` method of an instantiated primitive, which draws no
    coins and touches no game state, and no map/array indexing (an absent-key
    read). Otherwise the statement is kept and a near-miss recorded.
    """

    def __init__(self, ctx: PipelineContext) -> None:
        self.ctx = ctx

    def _transform_block_wrapper(self, block: frog_ast.Block) -> frog_ast.Block:
        kept: list[frog_ast.Statement] = []
        for statement in block.statements:
            if not (
                isinstance(statement, frog_ast.IfStatement)
                and all(not b.statements for b in statement.blocks)
            ):
                kept.append(statement)
                continue
            blocker = _first_effectful_node(
                statement.conditions, self.ctx.proof_namespace
            )
            if blocker is None:
                continue
            kept.append(statement)
            self.ctx.near_misses.append(
                NearMiss(
                    transform_name="Remove Empty If",
                    reason=(
                        f"an if-statement with only empty branches was kept"
                        f" because its condition evaluates '{blocker}', which"
                        f" may have an effect"
                    ),
                    location=statement.origin,
                    suggestion=(
                        "compute the condition into a local only if its value"
                        " is needed, or drop the empty if-statement"
                    ),
                    variable=None,
                    method=None,
                )
            )
        return frog_ast.Block(kept)


class SinkDeclarationIntoBranchTransformer(BlockTransformer):
    """Moves ``T x = e;`` into the only branch of a later ``if`` that uses ``x``.

    Let ``S_i`` be ``T x = e;`` and ``S_j`` the first later statement of the
    same block that mentions ``x``. When ``S_j`` is an ``if`` with exactly one
    branch mentioning ``x`` (no condition, no other branch and no statement
    after it mentions ``x``, and that branch binds no ``x``), ``S_i`` moves to
    the start of that branch provided that evaluating ``e`` there, and only
    on paths into the branch, gives the same value and has no effect:

    - every call in ``e`` touches no game state (a method of an instantiated
      primitive or a ``let:`` ``Function``; FROGLANG_REFERENCE, evaluation
      order), so evaluating ``e`` has no effect and its value depends only on
      the names it reads and its own coins;
    - no statement between ``S_i`` and ``S_j`` writes or rebinds a name ``e``
      reads (``reassigns_or_rebinds``, any depth), and neither those
      statements nor the conditions of ``S_j`` make a call that may touch
      state (which could write a field ``e`` reads).

    Then the names ``e`` reads hold the same values at the branch's start as
    at ``S_i``, a path that skips the branch never uses ``x``, and a path into
    it computes ``x`` from the same values. Draws are left to Sink Uniform
    Sample, which checks their domains.
    """

    def __init__(self, ctx: PipelineContext) -> None:
        self.ctx = ctx

    def _stateful_call(self, node: frog_ast.ASTNode) -> frog_ast.FuncCall | None:
        """The first call in *node* that may touch game state, or None."""

        def touches_state(candidate: frog_ast.ASTNode) -> bool:
            if not isinstance(candidate, frog_ast.FuncCall):
                return False
            if _lookup_primitive_method(candidate.func, self.ctx.proof_namespace):
                return False
            if isinstance(candidate.func, frog_ast.Variable) and isinstance(
                self.ctx.proof_let_types.get(candidate.func.name),
                frog_ast.FunctionType,
            ):
                return False
            return True

        found = SearchVisitor(touches_state).visit(node)
        return found if isinstance(found, frog_ast.FuncCall) else None

    def _note(self, name: str, reason: str) -> None:
        self.ctx.near_misses.append(
            NearMiss(
                transform_name="Sink Declaration Into Branch",
                reason=f"'{name}' is used only in one branch of a later if but"
                f" was not moved into it: {reason}",
                location=None,
                suggestion=None,
                variable=name,
                method=None,
            )
        )

    def _transform_block_wrapper(self, block: frog_ast.Block) -> frog_ast.Block:
        statements = list(block.statements)
        for index, statement in enumerate(statements):
            if not (
                isinstance(statement, frog_ast.Assignment)
                and statement.the_type is not None
                and isinstance(statement.var, frog_ast.Variable)
            ):
                continue
            sunk = self._sink(index, statement, statements)
            if sunk is not None:
                return frog_ast.Block(sunk)
        return block

    def _sink(
        self,
        index: int,
        statement: frog_ast.Assignment,
        statements: list[frog_ast.Statement],
    ) -> list[frog_ast.Statement] | None:
        assert isinstance(statement.var, frog_ast.Variable)
        name = statement.var.name
        target_index = next(
            (
                later
                for later in range(index + 1, len(statements))
                if name in referenced_variable_names(statements[later])
            ),
            None,
        )
        if target_index is None:
            return None
        target = statements[target_index]
        if not isinstance(target, frog_ast.IfStatement):
            return None
        rest = statements[target_index + 1 :]
        if any(name in referenced_variable_names(later) for later in rest):
            return None
        if any(
            name in referenced_variable_names(condition)
            for condition in target.conditions
        ):
            return None
        branches = [
            position
            for position, branch in enumerate(target.blocks)
            if name in referenced_variable_names(branch)
        ]
        if len(branches) != 1:
            return None
        branch = branches[0]
        if name in block_binder_names(target.blocks[branch]):
            return None
        call = self._stateful_call(statement.value)
        if call is not None:
            self._note(name, f"its value calls '{call}', which may touch state")
            return None
        # The declared type is read too (F-420's class): inlining a scheme
        # method's `ModInt<k> x = a;` with a written game field `c` for `k`
        # gives `ModInt<c> x = a;`, and moved past `c = c + 1;` the store would
        # reduce `a` modulo the new value.
        assert statement.the_type is not None
        reads = referenced_variable_names(statement.value) | referenced_variable_names(
            statement.the_type
        )
        passed = statements[index + 1 : target_index]
        for between in passed:
            if reassigns_or_rebinds(reads, between):
                self._note(
                    name, f"'{between}' writes or rebinds a name its value reads"
                )
                return None
            call = self._stateful_call(between)
            if call is not None:
                self._note(name, f"'{call}' in between may write state its value reads")
                return None
        for condition in target.conditions:
            call = self._stateful_call(condition)
            if call is not None:
                self._note(
                    name, f"the if condition calls '{call}', which may touch state"
                )
                return None
        blocks = list(target.blocks)
        blocks[branch] = frog_ast.Block([statement] + list(blocks[branch].statements))
        moved = frog_ast.IfStatement(list(target.conditions), blocks)
        return statements[:index] + passed + [moved] + rest


def _walk_nodes(node: object) -> list[frog_ast.ASTNode]:
    """Every AST node reachable from *node* (including itself)."""
    found: list[frog_ast.ASTNode] = []
    stack: list[object] = [node]
    while stack:
        current = stack.pop()
        if isinstance(current, frog_ast.ASTNode):
            found.append(current)
            stack.extend(
                getattr(current, attr) for attr in vars(current) if attr != "origin"
            )
        elif isinstance(current, (list, tuple)):
            stack.extend(current)
    return found


def _facts_imply(
    facts: list[z3.AstRef], formula: z3.BoolRef
) -> z3.CheckSatResult | None:
    """``z3.unsat`` when *facts* imply *formula* (their conjunction with its
    negation has no model); ``None`` when Z3 refuses the formulas."""
    try:
        solver = z3.Solver()
        solver.set("timeout", 30000)
        solver.add(z3.And(*facts, z3.Not(formula)))
        return solver.check()
    except (z3.Z3Exception, TypeError):
        return None


def _top_level_binders(statement: frog_ast.Statement) -> list[str]:
    """The names *statement* declares in the block that holds it: a typed
    assignment or draw, or a bare declaration (a loop's binder and the
    locals of a nested block are scoped to their own block)."""
    if isinstance(statement, frog_ast.VariableDeclaration):
        return [statement.name]
    if (
        isinstance(
            statement, (frog_ast.Assignment, frog_ast.Sample, frog_ast.UniqueSample)
        )
        and statement.the_type is not None
        and isinstance(statement.var, frog_ast.Variable)
    ):
        return [statement.var.name]
    return []


# Consider case where else if condition might have a return but then the if condition doesn't
# Then in order to check whether it's definitely true we need (not A and B) where A is first condition and B is second.


class RemoveUnreachableTransformer(BlockTransformer):
    """Removes statements that follow a point where all execution paths return.

    Handles two cases:

    1. An if/else where every branch contains an unconditional return --
       all subsequent statements are trivially dead.
    2. A sequence of if-statements whose return-bearing branches, taken
       together, cover all possible executions.  Uses Z3 to check whether
       the negation of the accumulated return conditions is unsatisfiable,
       proving that no execution can reach subsequent statements.
    """

    def __init__(
        self, ast: frog_ast.ASTNode, ctx: PipelineContext | None = None
    ) -> None:
        self.ast = ast
        self.ctx = ctx
        self._block_path: dict[int, list[z3.AstRef]] = {}
        self._block_versions: dict[int, dict[str, int]] = {}
        # F-356: a store that converts an Int into a ModInt does not make its
        # target equal to the RHS, so it records no path fact.
        self._coercing: frozenset[str] = (
            coercing_store_names_for(ast, ctx)
            if isinstance(ast, frog_ast.Game)
            else frozenset()
        )

    def _condition_is_nondeterministic(self, cond: frog_ast.Expression) -> bool:
        namespace = self.ctx.proof_namespace if self.ctx else {}
        let_types = self.ctx.proof_let_types if self.ctx else None
        if has_nondeterministic_call(cond, namespace, let_types):
            if self.ctx is not None:
                self.ctx.near_misses.append(
                    NearMiss(
                        transform_name="Remove unreachable blocks of code",
                        reason=(
                            "Return-condition dedup declined: the condition "
                            "contains a non-deterministic call, so a later "
                            "structurally-identical condition re-evaluates to "
                            "an independent value and is not subsumed"
                        ),
                        location=None,
                        suggestion=None,
                        variable=str(cond),
                        method=None,
                    )
                )
            return True
        return False

    def _note_always_taken(
        self, statement: frog_ast.IfStatement, reason: str, suggestion: str | None
    ) -> None:
        if self.ctx is None:
            return
        self.ctx.near_misses.append(
            NearMiss(
                transform_name="Remove unreachable blocks of code",
                reason=f"The if-statement on '{statement.conditions[0]}' {reason}",
                location=statement.origin,
                suggestion=suggestion,
                variable=str(statement.conditions[0]),
                method=None,
            )
        )

    # pylint: disable-next=too-many-arguments,too-many-positional-arguments
    def _replace_always_taken_if(
        self,
        block: frog_ast.Block,
        index: int,
        dead_indices: list[int],
        facts: list[z3.AstRef],
        condition_formula: Callable[[frog_ast.Expression], z3.BoolRef | None],
        opaque_visitor: Z3FormulaVisitor,
    ) -> frog_ast.Block | None:
        """*block* with the if-statement at *index* replaced by its block,
        when *facts* (the path facts there) imply its condition; else None.

        Only an if with one condition and no else is replaced, and only when
        its condition makes no call: evaluating a call may have an effect
        (a draw, a change of state, not completing), which removing the test
        would drop. A condition that only reads is total (reads never fail),
        so once it always holds the test can go. Writes between two tests,
        and writes in a kept branch, are seen through the variable versions
        the facts and the condition are built with.

        A local the replaced block declares at its top level would come into
        scope for the statements after the if, so the if is kept when one of
        them names it (or an earlier statement of *block* declares it). When
        the block returns, the statements after the if are unreachable and
        dropped."""
        statement = block.statements[index]
        assert isinstance(statement, frog_ast.IfStatement)
        condition = statement.conditions[0]
        if any(isinstance(node, frog_ast.FuncCall) for node in _walk_nodes(condition)):
            # With each call read as a fixed value, would the facts imply it?
            formula = opaque_visitor.visit(condition)
            if (
                isinstance(formula, z3.BoolRef)
                and _facts_imply(facts, formula) == z3.unsat
            ):
                self._note_always_taken(
                    statement,
                    "always holds if its calls are read as fixed values, but it"
                    " makes a call, which may have an effect, so the test was"
                    " kept",
                    "compute the call's result into a local before the test,"
                    " or test a value the method already holds",
                )
            return None
        formula = condition_formula(condition)
        if formula is None:
            return None
        verdict = _facts_imply(facts, formula)
        if verdict == z3.unknown:
            self._note_always_taken(
                statement,
                "may always hold, but Z3 could not decide whether the path"
                " facts imply it, so the test was kept",
                None,
            )
            return None
        if verdict != z3.unsat:
            return None
        if len(statement.conditions) > 1 or statement.has_else_block():
            self._note_always_taken(
                statement,
                "always holds, but the if-statement has an else branch, so it"
                " was kept",
                "drop the branches after the first one, which never run",
            )
            return None
        body = list(statement.blocks[0].statements)
        prefix = [
            s for i, s in enumerate(block.statements[:index]) if i not in dead_indices
        ]
        returns = any(
            isinstance(s, frog_ast.ReturnStatement) for s in body
        ) or block_unconditionally_returns(statement.blocks[0])
        rest = [] if returns else list(block.statements[index + 1 :])
        declared = {name for s in body for name in _top_level_binders(s)}
        clash = declared & (
            block_mentioned_names(frog_ast.Block(rest))
            | {name for s in prefix for name in _top_level_binders(s)}
        )
        if clash:
            self._note_always_taken(
                statement,
                f"always holds, but its block declares '{sorted(clash)[0]}',"
                " which another statement of the enclosing block names, so the"
                " block was not moved out of the if-statement",
                "rename the local declared inside the if-statement",
            )
            return None
        return frog_ast.Block(prefix + body + rest)

    def _transform_block_wrapper(self, block: frog_ast.Block) -> frog_ast.Block:
        # Any statement following an unconditional top-level return is
        # unreachable. Truncating here keeps blocks well-formed when an
        # earlier pass flattens an if/else whose branches return into a
        # straight-line sequence with a trailing dead return (e.g. the
        # topological sort emitting `return a; return b;`).
        for index, statement in enumerate(block.statements):
            if isinstance(statement, frog_ast.ReturnStatement) and index + 1 < len(
                block.statements
            ):
                return frog_ast.Block(block.statements[: index + 1])

        def contains_unconditional_return(block: frog_ast.Block) -> bool:
            return any(
                isinstance(statement, frog_ast.ReturnStatement)
                for statement in block.statements
            )

        used_variables = VariableCollectionVisitor().visit(block)
        inherited_versions = self._block_versions.pop(id(block), None)
        variable_version_map = (
            dict(inherited_versions)
            if inherited_versions is not None
            else dict((var.name, 0) for var in used_variables)
        )

        def update_version(node: frog_ast.ASTNode) -> None:
            updated = []

            def assigns_variable_search(search_node: frog_ast.ASTNode) -> bool:
                if not isinstance(
                    search_node,
                    (frog_ast.Assignment, frog_ast.Sample, frog_ast.UniqueSample),
                ):
                    return False
                # Peel element/slice/field accesses to the written base name so
                # nested element writes (`M[0][0] = v`) bump the version too --
                # a depth-1-only check left `M` looking unmodified and let Z3
                # wrongly prove the following statements unreachable.
                base_name = lvalue_base_name(search_node.var)
                if (
                    base_name is not None
                    and base_name in variable_version_map
                    and base_name not in updated
                ):
                    variable_version_map[base_name] += 1
                    updated.append(base_name)
                    return True
                return False

            while SearchVisitor(assigns_variable_search).visit(node) is not None:
                pass

        formula_so_far = None

        formula_visitor = Z3FormulaVisitor(NameTypeMap())

        def condition_formula(condition: frog_ast.Expression) -> z3.BoolRef | None:
            """The condition as a Z3 Boolean, or None. A name the type map
            does not type (a proof ``let:`` Bool) is an opaque constant, and
            a formula over it that is not Boolean gives no path fact: Z3
            would refuse ``Not`` of it (F-393)."""
            formula = formula_visitor.visit(condition)
            if isinstance(formula, bool):
                # A Boolean literal (Z3 casts it where it is used).
                return z3.BoolVal(formula)
            if formula is None or isinstance(formula, z3.BoolRef):
                return formula
            if self.ctx is not None:
                self.ctx.near_misses.append(
                    NearMiss(
                        transform_name="Remove unreachable blocks of code",
                        reason=(
                            f"Condition '{condition}' gives no path fact: it "
                            "does not translate to a Z3 Boolean (it names a "
                            "value whose type the game does not declare, such "
                            "as a proof let: entry)"
                        ),
                        location=None,
                        suggestion=None,
                        variable=str(condition),
                        method=None,
                    )
                )
            return None

        # Inherit path constraints from enclosing block (if any)
        path_constraints: list[z3.AstRef] = self._block_path.pop(id(block), [])

        # Track if-conditions with unconditional returns that have
        # already been seen.  A subsequent if with the same condition
        # is dead code (the earlier check already returned).
        seen_return_conditions: list[frog_ast.Expression] = []
        dead_indices: list[int] = []
        for index, statement in enumerate(block.statements):
            if not isinstance(statement, frog_ast.IfStatement):
                old_versions = dict(variable_version_map)
                # Track assignments as path constraints for nested reasoning
                if (
                    isinstance(statement, frog_ast.Assignment)
                    and lvalue_base_name(statement.var) not in self._coercing
                ):
                    type_map = GetTypeMapVisitor(statement).visit(self.ast)
                    # The stopping point excludes the assignment itself,
                    # so manually add the declared type for the LHS.
                    if statement.the_type is not None and isinstance(
                        statement.var, frog_ast.Variable
                    ):
                        type_map.set(statement.var.name, statement.the_type)
                    formula_visitor.set_type_map(type_map)
                    # Compute RHS with current (pre-assignment) version map
                    formula_visitor.set_variable_version_map(variable_version_map)
                    rhs_formula = formula_visitor.visit(statement.value)
                    # Update version so LHS gets the new version
                    update_version(statement)
                    formula_visitor.set_variable_version_map(variable_version_map)
                    lhs_formula = formula_visitor.visit(statement.var)
                    if (
                        lhs_formula is not None
                        and rhs_formula is not None
                        and not isinstance(lhs_formula, str)
                        and not isinstance(rhs_formula, str)
                    ):
                        try:
                            equality = lhs_formula == rhs_formula
                        except (z3.Z3Exception, TypeError):
                            equality = None
                        # The formula visitor returns non-z3 values (e.g. Python
                        # lists) for product-typed expressions, so `==` yields a
                        # plain Python bool rather than a symbolic equality.
                        # Appending that bool -- always False for two distinct
                        # names -- poisons the whole constraint set, so the
                        # dead-branch solver finds every later guard
                        # unsatisfiable and wrongly eliminates live branches
                        # (e.g. an adversary-chosen `if (b) {...}`). Only record
                        # genuine symbolic z3 equalities; dropping a fact merely
                        # makes the dead-code check more conservative, which is
                        # sound.
                        if isinstance(equality, z3.BoolRef):
                            path_constraints.append(equality)
                else:
                    update_version(statement)
                # If any variable was modified, invalidate syntactic
                # condition tracking (the same expression may now
                # evaluate differently).
                if variable_version_map != old_versions:
                    seen_return_conditions.clear()
                continue

            if statement.has_else_block() and all(
                contains_unconditional_return(if_block) for if_block in statement.blocks
            ):
                new_stmts = [
                    s
                    for i, s in enumerate(block.statements[: index + 1])
                    if i not in dead_indices
                ]
                return frog_ast.Block(new_stmts)

            # Syntactic check: if all conditions match a previously-seen
            # return condition AND the if has an unconditional return and
            # no else, the if-statement is dead.
            if (
                not statement.has_else_block()
                and all(contains_unconditional_return(b) for b in statement.blocks)
                and all(cond in seen_return_conditions for cond in statement.conditions)
            ):
                dead_indices.append(index)
                continue

            type_map = GetTypeMapVisitor(statement).visit(self.ast)
            formula_visitor.set_type_map(type_map)
            formula_visitor.set_variable_version_map(variable_version_map)

            # Z3-based check for more complex subsumption
            if (
                formula_so_far is not None or path_constraints
            ) and not statement.has_else_block():
                all_conditions_dead = True
                for condition in statement.conditions:
                    cond_formula = condition_formula(condition)
                    if cond_formula is None:
                        all_conditions_dead = False
                        break
                    try:
                        dead_solver = z3.Solver()
                        dead_solver.set("timeout", 30000)
                        dead_constraints = list(path_constraints)
                        if formula_so_far is not None:
                            dead_constraints.append(z3.Not(formula_so_far))
                        dead_constraints.append(cond_formula)
                        dead_solver.add(z3.And(*dead_constraints))
                        check_result = dead_solver.check()
                    except (z3.Z3Exception, TypeError):
                        # Defense-in-depth: if the formula visitor yields an
                        # ill-sorted term for some condition (so z3.And raises
                        # a sort mismatch / boolean-conversion error), treat it
                        # as "cannot prove dead" and keep the branch -- the
                        # conservative, sound choice. Mirrors the guards at the
                        # two sibling z3 call sites in this file.
                        all_conditions_dead = False
                        break
                    if check_result != z3.unsat:
                        all_conditions_dead = False
                        break
                if all_conditions_dead and all(
                    contains_unconditional_return(b) for b in statement.blocks
                ):
                    dead_indices.append(index)
                    continue

            # F-413: an if whose condition the path facts imply always runs
            # its block when it is reached, so it is replaced by that block.
            # Otherwise, after a run of returning ifs that together cover
            # every execution, the last if of the run stays in place with a
            # condition that always holds, and the method appears to run off
            # its end.
            if formula_so_far is not None or path_constraints:
                facts = list(path_constraints)
                if formula_so_far is not None:
                    facts.append(z3.Not(formula_so_far))
                taken = self._replace_always_taken_if(
                    block,
                    index,
                    dead_indices,
                    facts,
                    condition_formula,
                    Z3FormulaVisitor(
                        type_map,
                        dict(variable_version_map),
                        opaque_func_call_fallback=True,
                    ),
                )
                if taken is not None:
                    return taken

            solver = z3.Solver()
            solver.set("timeout", 30000)

            # Save formula_so_far before this statement's return guards are added,
            # so inner block tagging uses only constraints from prior statements.
            formula_before_stmt = formula_so_far
            condition_formulae: list[z3.AstRef] = []
            for condition_index, condition in enumerate(statement.conditions):
                individual_formula = condition_formula(condition)
                if individual_formula is None:
                    break
                if contains_unconditional_return(statement.blocks[condition_index]):
                    to_get_here = (
                        individual_formula
                        if not condition_formulae
                        else z3.And(
                            *(
                                z3.Not(condition_formula)
                                for condition_formula in condition_formulae
                            ),
                            individual_formula,
                        )
                    )
                    formula_so_far = (
                        z3.Or(to_get_here, formula_so_far)
                        if formula_so_far is not None
                        else to_get_here
                    )
                condition_formulae.append(individual_formula)

            # Track conditions that lead to unconditional returns. A
            # non-deterministic condition is NOT tracked: a later,
            # structurally-identical condition re-evaluates the call to an
            # independent value, so the earlier return does not subsume it
            # and deduping it (Case B above) would delete a live draw.
            for condition_index, condition in enumerate(statement.conditions):
                if contains_unconditional_return(statement.blocks[condition_index]):
                    if self._condition_is_nondeterministic(condition):
                        continue
                    seen_return_conditions.append(condition)

            # An assignment inside a KEPT if-branch (e.g. `if (b==0){ x=0; }`)
            # may change a variable's value on some path.  Unlike a top-level
            # assignment (handled above), the branch write would otherwise never
            # bump the variable's Z3 version or invalidate syntactic tracking, so
            # a later `if (x==0) return` is wrongly judged dead against a stale
            # `x==0` fact (audit F-105, Case B).  Bump the versions of variables
            # written in the branches and drop any seen return-condition that
            # references one of them.
            pre_branch_versions = dict(variable_version_map)
            for branch in statement.blocks:
                update_version(branch)
            branch_writes = {
                name
                for name, ver in variable_version_map.items()
                if ver != pre_branch_versions.get(name)
            }
            if branch_writes:
                seen_return_conditions[:] = [
                    cond
                    for cond in seen_return_conditions
                    if not (referenced_variable_names(cond) & branch_writes)
                ]

            # Tag inner blocks with accumulated path constraints
            for cond_idx, cond in enumerate(statement.conditions):
                if cond_idx < len(statement.blocks):
                    inner_path = list(path_constraints)
                    if formula_before_stmt is not None:
                        inner_path.append(z3.Not(formula_before_stmt))
                    # Add preceding if-conditions as negated (we didn't take those branches)
                    for prev_idx in range(cond_idx):
                        prev_formula = condition_formula(statement.conditions[prev_idx])
                        if prev_formula is not None:
                            inner_path.append(z3.Not(prev_formula))
                    cond_formula = condition_formula(cond)
                    if cond_formula is not None:
                        inner_path.append(cond_formula)
                    self._block_path[id(statement.blocks[cond_idx])] = inner_path
                    self._block_versions[id(statement.blocks[cond_idx])] = dict(
                        variable_version_map
                    )

            update_version(statement)
            if formula_so_far is not None:
                solver.add(z3.Not(formula_so_far))
            satisfiable = solver.check()
            solver.reset()
            if satisfiable == z3.unsat:
                new_stmts = [
                    s
                    for i, s in enumerate(block.statements[: index + 1])
                    if i not in dead_indices
                ]
                return frog_ast.Block(new_stmts)

        if dead_indices:
            return frog_ast.Block(
                [s for i, s in enumerate(block.statements) if i not in dead_indices]
            )
        return block


def _count_field_assigns_recursive(node: frog_ast.ASTNode, field_name: str) -> int:
    """Count how many times *field_name* is assigned/sampled anywhere in the AST."""
    count = 0

    def _counter(n: frog_ast.ASTNode) -> bool:
        nonlocal count
        # Peel element/slice/field accesses: an element write `M[k] = v`
        # mutates the field, so a field that is also element-written must not
        # be miscounted as single-assignment (and therefore inlined as a
        # constant).
        if (
            isinstance(n, (frog_ast.Assignment, frog_ast.Sample, frog_ast.UniqueSample))
            and lvalue_base_name(n.var) == field_name
        ):
            count += 1
        return False  # never stop early — visit all nodes

    SearchVisitor(_counter).visit(node)
    return count


class IfConditionAliasSubstitutionTransformer(BlockTransformer):
    """Substitutes field references with local/parameter aliases inside if-branches.

    When a condition is ``A == B`` where A is a local variable or method
    parameter and B is a field (or vice-versa), B is replaced by A within
    the if-branch body.  This brings the if-branch into the same form as
    the else-branch, enabling ``SimplifyIf`` to merge identical branches and
    ``BranchElimination`` to collapse the resulting trivially-true conditional.

    Additionally, when a single-assignment field's definition contains the
    comparison field, the field reference is first inlined (replaced with
    its defining expression) in the if-branch before the alias substitution.
    This handles cross-method patterns like::

        Initialize: field4 = KEM.Decaps(field7, field1);
        Decaps:     if (v5 == field1) { return F(field4, ...); }

    which becomes ``F(KEM.Decaps(field7, v5), ...)`` after inlining + alias,
    matching the else-branch ``F(KEM.Decaps(field7, v5), ...)``.

    Only the first (if) branch is rewritten; else-if and else blocks are
    left untouched because the equality guarantee only holds in the branch
    whose condition asserts it.
    """

    def __init__(
        self,
        proof_namespace: frog_ast.Namespace | None = None,
        proof_let_types: NameTypeMap | None = None,
        coercing: frozenset[str] = frozenset(),
        ctx: PipelineContext | None = None,
    ) -> None:
        self.field_names: list[str] = []
        self.param_names: list[str] = []
        # Maps field name -> its assigned expression (only for single-assignment fields
        # whose definition is composed entirely of other fields)
        self.field_definitions: dict[str, frog_ast.Expression] = {}
        self._proof_namespace: frog_ast.Namespace = proof_namespace or {}
        self._proof_let_types = proof_let_types
        # F-356: fields some store converts into a ModInt.
        self._coercing = coercing
        self.ctx = ctx

    def transform_game(self, game: frog_ast.Game) -> frog_ast.Game:
        self.field_names = [field.name for field in game.fields]
        self._collect_field_definitions(game)
        new_game = copy.deepcopy(game)
        new_game.methods = [self._transform_method(m) for m in new_game.methods]
        return new_game

    def _collect_field_definitions(self, game: frog_ast.Game) -> None:
        """Collect single-assignment field definitions across all methods.

        Uses recursive search to count assignments in nested blocks
        (if-branches, etc.), not just top-level statements.
        """
        assign_counts: dict[str, int] = {}
        definitions: dict[str, frog_ast.Expression] = {}
        # Method that holds each field's (single, top-level) defining assignment.
        def_methods: dict[str, str] = {}

        # Definitions an earlier return in their method may skip (F-349).
        skippable: set[str] = set()
        # Parameters and locals of Initialize, where every kept definition is.
        init_local_names: set[str] = set()

        for method in game.methods:
            if method.signature.name == "Initialize":
                init_local_names |= set(method_binder_counts(method))
            # Collect top-level definitions (for the expression value)
            for idx, stmt in enumerate(method.block.statements):
                if (
                    isinstance(stmt, frog_ast.Assignment)
                    and isinstance(stmt.var, frog_ast.Variable)
                    and stmt.var.name in self.field_names
                ):
                    definitions[stmt.var.name] = stmt.value
                    def_methods[stmt.var.name] = method.signature.name
                    if may_return_before(method.block.statements, idx):
                        skippable.add(stmt.var.name)

            # Count ALL assignments recursively (including nested blocks)
            for field_name in self.field_names:
                count = _count_field_assigns_recursive(method.block, field_name)
                assign_counts[field_name] = assign_counts.get(field_name, 0) + count

        # Keep only single-assignment fields whose definitions reference
        # only other fields (not locals/params from the assigning method)
        # and contain no non-deterministic function calls (inlining would
        # create a fresh evaluation that may return a different value).
        self.field_definitions = {}
        for name, expr in definitions.items():
            if assign_counts.get(name, 0) != 1:
                continue
            # Flow-sensitivity (F-076): a single ASSIGNMENT SITE is not a single
            # runtime write.  A field assigned once in an oracle (`SetA(){ A=B; }`)
            # is rewritten on every call, and the adversary controls call order,
            # so `A == B` (its definition) holds only at the instant SetA ran --
            # a later `SetB` leaves A a stale snapshot.  The alias `A -> def(A)`
            # is stable only when A is written exactly once in Initialize (which
            # runs once, deterministically, before any oracle) AND every field in
            # def(A) is likewise written only in Initialize.
            if def_methods.get(name) != "Initialize":
                continue
            # F-349: an earlier return in Initialize may skip the definition,
            # leaving the field at its initial value.
            if name in skippable:
                continue
            # F-356: a ModInt field assigned an Int holds it reduced modulo
            # the modulus, not its definition.
            if name in self._coercing:
                note_coercing_store(
                    self.ctx,
                    "If Condition Alias Substitution",
                    name,
                    None,
                    "Initialize",
                )
                continue
            used_names = {v.name for v in VariableCollectionVisitor().visit(expr)}
            if not used_names <= set(self.field_names):
                continue
            # A name read only through a member access (`M` in `|M.keys|`,
            # `KEM` in `KEM.Decaps(...)`) is missed by the collector above. A
            # field read that way is game state like any other, so it is held
            # to the same discipline below; any other such name must not be
            # local to Initialize, where the definition would be out of scope.
            member_only = referenced_variable_names(expr) - used_names
            if member_only & init_local_names:
                continue
            read_fields = used_names | (member_only & set(self.field_names))
            # Referenced fields must also be single-assignment — if a
            # referenced field is reassigned after this definition, the
            # stored value diverges from the current field value.
            if not all(assign_counts.get(n, 0) == 1 for n in read_fields):
                continue
            # ...and that single assignment must be in Initialize too, so the
            # referenced field cannot be re-set by an interleaved oracle call.
            if not all(def_methods.get(n) == "Initialize" for n in read_fields):
                continue
            if has_nondeterministic_call(
                expr, self._proof_namespace, self._proof_let_types
            ):
                continue
            self.field_definitions[name] = expr

    def _transform_method(self, method: frog_ast.Method) -> frog_ast.Method:
        self.param_names = [p.name for p in method.signature.parameters]
        if method.signature.name != "Initialize":
            return self.transform(method)
        # F-349: a branch in Initialize may run before a definition.
        definitions = self.field_definitions
        self.field_definitions = {}
        try:
            return self.transform(method)
        finally:
            self.field_definitions = definitions

    def _transform_block_wrapper(self, block: frog_ast.Block) -> frog_ast.Block:
        for index, statement in enumerate(block.statements):
            if not isinstance(statement, frog_ast.IfStatement):
                continue
            if len(statement.conditions) < 1:
                continue
            condition = statement.conditions[0]
            if not isinstance(condition, frog_ast.BinaryOperation):
                continue
            if condition.operator != frog_ast.BinaryOperators.EQUALS:
                continue

            # alias_pairs: each (field_variable, replacement_expression) means
            # the field equals the replacement within this branch, so the
            # field may be rewritten to the replacement there. Covers both
            # `local == field` (single field) and `param == [f0, ..., fn]`
            # (a tuple of fields equal to a param, yielding f_i -> param[i]).
            alias_pairs = self._alias_substitutions(condition)
            if not alias_pairs:
                continue

            new_branch = copy.deepcopy(statement.blocks[0])
            field_var_names = {f.name for f, _ in alias_pairs}

            # Phase 1: Inline single-assignment fields whose definitions
            # mention any comparison field.
            for dep_field, dep_expr in self.field_definitions.items():
                dep_vars = VariableCollectionVisitor().visit(dep_expr)
                if not any(v.name in field_var_names for v in dep_vars):
                    continue
                inline_map = frog_ast.ASTMap[frog_ast.ASTNode](identity=False)
                inline_map.set(frog_ast.Variable(dep_field), copy.deepcopy(dep_expr))
                new_branch = SubstitutionTransformer(inline_map).transform(new_branch)

            # Phase 2: Substitute each comparison field with its replacement.
            # The substitution ``field -> replacement`` is valid only while the
            # field still equals the replacement, i.e. until EITHER side is
            # written. Stop at the first statement that writes (anywhere, incl.
            # nested blocks and element/slice/field writes -- F-075 A2/A3) any
            # comparison field OR any free variable of a replacement expression
            # (reassigning the local breaks ``field == local`` -- A4). Keep that
            # statement and everything after it unsubstituted.
            alias_map = frog_ast.ASTMap[frog_ast.ASTNode](identity=False)
            invalidating_names = set(field_var_names)
            for field_expr, replacement in alias_pairs:
                alias_map.set(field_expr, replacement)
                invalidating_names |= referenced_variable_names(replacement)
            new_stmts: list[frog_ast.Statement] = []
            for stmt_idx, branch_stmt in enumerate(new_branch.statements):
                if reassigns_or_rebinds(invalidating_names, branch_stmt):
                    # Stop substituting: keep this and all remaining as-is
                    new_stmts.extend(new_branch.statements[stmt_idx:])
                    break
                new_stmts.append(
                    SubstitutionTransformer(alias_map).transform(branch_stmt)
                )
            new_branch = frog_ast.Block(new_stmts)

            if new_branch == statement.blocks[0]:
                continue

            new_if = copy.deepcopy(statement)
            new_if.blocks[0] = new_branch
            return self.transform_block(
                frog_ast.Block(block.statements[:index])
                + frog_ast.Block([new_if])
                + frog_ast.Block(block.statements[index + 1 :])
            )
        return block

    def _alias_substitutions(
        self, condition: frog_ast.BinaryOperation
    ) -> list[tuple[frog_ast.Variable, frog_ast.Expression]]:
        """Return field -> replacement substitutions implied by an equality
        guard, valid within the (then) branch the guard asserts.

        Two shapes qualify:

        * ``local == field`` -> ``[(field, local)]`` (the original behaviour).
        * ``param == [f0, ..., fn]`` where ``param`` is a local/parameter
          variable and every ``f_i`` is a field -> ``[(f_i, param[i]), ...]``.
          This arises after a field whose value is a tuple (e.g. a public key
          ``pkS = [.., ..]``) is expanded to its literal, turning a
          ``pk == pkS`` guard into ``pk == [f0, f1]``; rewriting ``f_i`` to
          ``param[i]`` inside the branch brings it into the same form as the
          fall-through, letting the redundant branch collapse.
        """
        left = condition.left_expression
        right = condition.right_expression

        local_expr, field_expr = self._classify_alias_pair(left, right)
        if local_expr is not None and field_expr is not None:
            assert isinstance(field_expr, frog_ast.Variable)
            return [(field_expr, local_expr)]

        tuple_pairs = self._classify_tuple_alias(
            left, right
        ) or self._classify_tuple_alias(right, left)
        return tuple_pairs or []

    def _classify_tuple_alias(
        self,
        maybe_param: frog_ast.Expression,
        maybe_tuple: frog_ast.Expression,
    ) -> list[tuple[frog_ast.Variable, frog_ast.Expression]] | None:
        """Return ``[(f_i, param[i]), ...]`` when *maybe_param* is a plain
        local/parameter variable and *maybe_tuple* is a tuple literal whose
        every element is a field variable; otherwise None."""
        if not (
            isinstance(maybe_param, frog_ast.Variable)
            and maybe_param.name not in self.field_names
        ):
            return None
        if not isinstance(maybe_tuple, frog_ast.Tuple) or not maybe_tuple.values:
            return None
        if not all(self._is_field(v) for v in maybe_tuple.values):
            return None
        pairs: list[tuple[frog_ast.Variable, frog_ast.Expression]] = []
        for i, element in enumerate(maybe_tuple.values):
            assert isinstance(element, frog_ast.Variable)
            pairs.append(
                (
                    element,
                    frog_ast.ArrayAccess(
                        copy.deepcopy(maybe_param), frog_ast.Integer(i)
                    ),
                )
            )
        return pairs

    def _classify_alias_pair(
        self,
        left: frog_ast.Expression,
        right: frog_ast.Expression,
    ) -> tuple[frog_ast.Expression | None, frog_ast.Expression | None]:
        """Return (local_or_param, field) if the pair qualifies, else (None, None)."""
        left_is_local = self._is_local_or_param(left)
        right_is_field = self._is_field(right)
        if left_is_local and right_is_field:
            return left, right

        right_is_local = self._is_local_or_param(right)
        left_is_field = self._is_field(left)
        if right_is_local and left_is_field:
            return right, left

        return None, None

    def _is_local_or_param(self, expr: frog_ast.Expression) -> bool:
        if isinstance(expr, frog_ast.Variable):
            return expr.name not in self.field_names
        # Also accept parameter[constant] (tuple-element access on a param)
        if (
            isinstance(expr, frog_ast.ArrayAccess)
            and isinstance(expr.the_array, frog_ast.Variable)
            and isinstance(expr.index, frog_ast.Integer)
            and expr.the_array.name in self.param_names
        ):
            return True
        return False

    def _is_field(self, expr: frog_ast.Expression) -> bool:
        return isinstance(expr, frog_ast.Variable) and expr.name in self.field_names


class RedundantConditionalReturnTransformer(BlockTransformer):
    """Removes an if-without-else whose body duplicates the fall-through.

    Detects the pattern::

        if (cond) { B }     // B returns on every path
        B                   // the same statements B follow immediately

    and simplifies it to just ``B``, since the guard is redundant: when
    ``cond`` holds the body ``B`` runs and returns; when it does not, the
    identical fall-through ``B`` runs and returns. The simplest instance is
    ``if (cond) { return X; } return X;`` (a single-statement body), but the
    body may be any block that unconditionally returns -- e.g.::

        if (pk == pkS) { if (Verify(..)) return ss; return None; }
        if (Verify(..)) return ss;
        return None;

    collapses to ``if (Verify(..)) return ss; return None;``. (This arises
    after IfConditionAliasSubstitution rewrites a redundant case-split branch
    into the same form as its fall-through.)

    Determinism precondition: dropping the guard discards an evaluation of
    ``cond``.  If ``cond`` contains a non-deterministic call, evaluating it
    has an observable effect (e.g. consuming a fresh draw / advancing a
    counter), so the guard is NOT redundant and the fold is declined.
    """

    def __init__(self, ctx: PipelineContext | None = None) -> None:
        self.ctx = ctx

    def _transform_block_wrapper(self, block: frog_ast.Block) -> frog_ast.Block:
        for index, statement in enumerate(block.statements):
            if not isinstance(statement, frog_ast.IfStatement):
                continue
            if statement.has_else_block():
                continue
            if len(statement.conditions) != 1:
                continue
            # Dropping the if discards an evaluation of its condition. A
            # non-deterministic condition is observable, so the guard is
            # not redundant -- decline the fold.
            if self._condition_is_nondeterministic(statement.conditions[0]):
                continue
            if_body = statement.blocks[0]
            if not if_body.statements:
                continue
            # The body must return on every path; otherwise control would
            # fall through to the statements after the if and run them in
            # addition to the body, so the guard would not be redundant.
            if not block_unconditionally_returns(if_body):
                continue
            # The statements immediately following the if must match the body
            # exactly. (Anything after that copy is dead, since the body
            # unconditionally returns, and is cleaned up by dead-code passes.)
            body_len = len(if_body.statements)
            following = block.statements[index + 1 : index + 1 + body_len]
            if list(if_body.statements) != list(following):
                continue
            # Drop the if; the identical fall-through copy remains.
            return self.transform_block(
                frog_ast.Block(block.statements[:index])
                + frog_ast.Block(block.statements[index + 1 :])
            )
        return block

    def _condition_is_nondeterministic(self, cond: frog_ast.Expression) -> bool:
        namespace = self.ctx.proof_namespace if self.ctx else {}
        let_types = self.ctx.proof_let_types if self.ctx else None
        if has_nondeterministic_call(cond, namespace, let_types):
            if self.ctx is not None:
                self.ctx.near_misses.append(
                    NearMiss(
                        transform_name="Redundant Conditional Return",
                        reason=(
                            "Redundant-guard fold declined: the if-condition "
                            "contains a non-deterministic call whose evaluation "
                            "is observable, so the guard is not redundant"
                        ),
                        location=None,
                        suggestion=None,
                        variable=str(cond),
                        method=None,
                    )
                )
            return True
        return False


class AbsorbRedundantEarlyReturnTransformer(BlockTransformer):
    """Absorbs an early ``if (P) { return X; }`` into following if-statements
    when the trailing top-level return value is structurally identical to ``X``.

    Pattern (left → right within a single block)::

        if (P) { return X; }
        if (Q1) { ... }    // intervening if-statements (no else block)
        ...
        if (Qk) { ... }
        return X;          // structurally identical X

    is rewritten to::

        if (!P && Q1) { ... }
        ...
        if (!P && Qk) { ... }
        return X;

    Soundness: when ``P`` holds, the original returns ``X`` immediately at the
    early return. In the rewrite, every intervening condition becomes
    ``!P && Qi``, which is false because ``!P`` is false; control falls
    through to the trailing ``return X``. ``X`` evaluates to the same value
    in both cases because no top-level statement between the early return
    and the trailing return modifies its free variables -- only
    if-statements appear there, and their bodies do not run when ``P``
    holds (their guards include ``!P``). When ``!P`` holds, the rewritten
    guards reduce to ``Qi``, matching the original.

    Scope: this transform fires only on the outermost block of each method
    body, never on nested if-bodies. When the same pattern arises inside
    a nested if-body, the enclosing condition typically already constrains
    ``P`` to be unreachable, and ``RemoveUnreachable`` will eliminate the
    early-return branch entirely (preserving canonical equivalence with
    proofs whose intermediate games omit the redundant ``!P`` conjunct).
    Absorbing the conjunct in nested contexts would introduce a stale
    ``!P`` that no other transform can drop.
    """

    def __init__(self, ctx: PipelineContext | None = None) -> None:
        self.ctx = ctx
        self._nesting_depth = 0

    def transform_if_statement(
        self, if_statement: frog_ast.IfStatement
    ) -> frog_ast.IfStatement:
        # Recurse into branches with depth incremented so the nested blocks
        # don't trigger absorption.
        self._nesting_depth += 1
        try:
            new_blocks = [self.transform_block(b) for b in if_statement.blocks]
            new_conditions = [self.transform(c) for c in if_statement.conditions]
        finally:
            self._nesting_depth -= 1
        return frog_ast.IfStatement(new_conditions, new_blocks)

    def transform_numeric_for(
        self, for_stmt: frog_ast.NumericFor
    ) -> frog_ast.NumericFor:
        self._nesting_depth += 1
        try:
            new_block = self.transform_block(for_stmt.block)
            new_start = self.transform(for_stmt.start)
            new_end = self.transform(for_stmt.end)
        finally:
            self._nesting_depth -= 1
        return frog_ast.NumericFor(for_stmt.name, new_start, new_end, new_block)

    def transform_generic_for(
        self, for_stmt: frog_ast.GenericFor
    ) -> frog_ast.GenericFor:
        self._nesting_depth += 1
        try:
            new_block = self.transform_block(for_stmt.block)
            new_over = self.transform(for_stmt.over)
        finally:
            self._nesting_depth -= 1
        return frog_ast.GenericFor(
            for_stmt.var_type, for_stmt.var_name, new_over, new_block
        )

    def _transform_block_wrapper(self, block: frog_ast.Block) -> frog_ast.Block:
        if self._nesting_depth > 0:
            return block
        for index, statement in enumerate(block.statements):
            if not _is_simple_early_return_if(statement):
                continue
            assert isinstance(statement, frog_ast.IfStatement)
            early_p = statement.conditions[0]
            # Determinism precondition: the rewrite duplicates ``!P`` into
            # every intervening guard. If ``P`` contains a non-deterministic
            # call, those k copies denote independent evaluations (and the
            # original evaluated ``P`` exactly once), so absorbing it is
            # unsound -- decline.
            if self._early_p_is_nondeterministic(early_p):
                continue
            return_stmt = statement.blocks[0].statements[0]
            assert isinstance(return_stmt, frog_ast.ReturnStatement)
            early_x = return_stmt.expression

            # Find the first top-level trailing return whose expression
            # structurally equals X. Allow only IfStatements (no else
            # block) between the early return and that trailing return.
            trailing_idx = _find_matching_trailing_return(
                block.statements, index + 1, early_x
            )
            if trailing_idx is None:
                continue

            # Soundness (F-110): the rewrite re-evaluates ``!P`` at each
            # intervening guard.  The docstring's argument that this is
            # equivalent assumes ``P``'s value is unchanged between the early
            # return and the trailing return.  But an intervening if-BODY may
            # write a free variable of ``P`` (e.g. ``if (a) { flag = 1; }`` with
            # ``P == flag == 1``): in the original the LATER bodies still run
            # unconditionally, while the rewrite gates them on a now-false
            # ``!P``.  Decline if any intervening statement reassigns a free
            # variable of ``P``.
            p_free_vars = referenced_variable_names(early_p)
            intervening = frog_ast.Block(
                list(block.statements[index + 1 : trailing_idx])
            )
            if reassigns_or_rebinds(p_free_vars, intervening):
                if self.ctx is not None:
                    self.ctx.near_misses.append(
                        NearMiss(
                            transform_name="Absorb Redundant Early Return",
                            reason=(
                                "Early-return absorption declined: an intervening "
                                "if-body reassigns a free variable of the early "
                                "guard P, so re-evaluating !P at the later guards "
                                "no longer matches the original control flow"
                            ),
                            location=None,
                            suggestion=None,
                            variable=str(early_p),
                            method=None,
                        )
                    )
                continue

            # Build !P with light surface simplification (== ↔ !=); deeper
            # simplification happens via SimplifyNot / NormalizeCommutativeChains.
            neg_p = _negate_condition(early_p)

            new_intermediate: list[frog_ast.Statement] = []
            for k in range(index + 1, trailing_idx):
                inner_if = block.statements[k]
                assert isinstance(inner_if, frog_ast.IfStatement)
                new_conditions: list[frog_ast.Expression] = [
                    frog_ast.BinaryOperation(
                        frog_ast.BinaryOperators.AND,
                        copy.deepcopy(neg_p),
                        cond,
                    )
                    for cond in inner_if.conditions
                ]
                new_intermediate.append(
                    frog_ast.IfStatement(new_conditions, list(inner_if.blocks))
                )

            new_stmts: list[frog_ast.Statement] = (
                list(block.statements[:index])
                + new_intermediate
                + list(block.statements[trailing_idx:])
            )
            return self.transform_block(frog_ast.Block(new_stmts))
        return block

    def _early_p_is_nondeterministic(self, early_p: frog_ast.Expression) -> bool:
        namespace = self.ctx.proof_namespace if self.ctx else {}
        let_types = self.ctx.proof_let_types if self.ctx else None
        if has_nondeterministic_call(early_p, namespace, let_types):
            if self.ctx is not None:
                self.ctx.near_misses.append(
                    NearMiss(
                        transform_name="Absorb Redundant Early Return",
                        reason=(
                            "Early-return absorption declined: the early-return "
                            "guard contains a non-deterministic call, so "
                            "duplicating its negation into the intervening "
                            "guards would create independent re-evaluations"
                        ),
                        location=None,
                        suggestion=None,
                        variable=str(early_p),
                        method=None,
                    )
                )
            return True
        return False


def _is_simple_early_return_if(stmt: frog_ast.Statement) -> bool:
    """True iff ``stmt`` is ``if (P) { return X; }`` with no else, no else-if,
    body of length 1, and the body's sole statement is a value-bearing
    ReturnStatement.
    """
    if not isinstance(stmt, frog_ast.IfStatement):
        return False
    if len(stmt.conditions) != 1:
        return False
    if stmt.has_else_block():
        return False
    body = stmt.blocks[0]
    if len(body.statements) != 1:
        return False
    only = body.statements[0]
    return isinstance(only, frog_ast.ReturnStatement) and only.expression is not None


def _find_matching_trailing_return(
    statements: Sequence[frog_ast.Statement],
    start: int,
    expected: frog_ast.Expression,
) -> int | None:
    """Find the index of the first top-level ``return X'`` statement at or
    after ``start`` whose expression structurally equals ``expected``,
    provided every statement strictly before it (from ``start``) is an
    ``IfStatement`` without a final else block. Returns ``None`` if any
    other statement type, an else-bearing if, or a non-matching return is
    encountered first.
    """
    for k in range(start, len(statements)):
        s = statements[k]
        if isinstance(s, frog_ast.ReturnStatement):
            if s.expression is not None and s.expression == expected:
                return k
            return None
        if not isinstance(s, frog_ast.IfStatement):
            return None
        if s.has_else_block():
            return None
    return None


def _negate_condition(cond: frog_ast.Expression) -> frog_ast.Expression:
    """Build a logical negation of ``cond``, preferring the surface form the
    canonicalization pipeline already favors: ``a == b`` ↔ ``a != b``, and
    eliminating a leading ``!`` if present. Otherwise wrap in ``!(cond)`` and
    let ``SimplifyNot`` rewrite further.
    """
    if isinstance(cond, frog_ast.BinaryOperation):
        if cond.operator == frog_ast.BinaryOperators.EQUALS:
            return frog_ast.BinaryOperation(
                frog_ast.BinaryOperators.NOTEQUALS,
                copy.deepcopy(cond.left_expression),
                copy.deepcopy(cond.right_expression),
            )
        if cond.operator == frog_ast.BinaryOperators.NOTEQUALS:
            return frog_ast.BinaryOperation(
                frog_ast.BinaryOperators.EQUALS,
                copy.deepcopy(cond.left_expression),
                copy.deepcopy(cond.right_expression),
            )
    if (
        isinstance(cond, frog_ast.UnaryOperation)
        and cond.operator == frog_ast.UnaryOperators.NOT
    ):
        return copy.deepcopy(cond.expression)
    return frog_ast.UnaryOperation(frog_ast.UnaryOperators.NOT, copy.deepcopy(cond))


class IfFalseReturnToConjunctionTransformer(BlockTransformer):
    """Absorbs an early ``if (P) { return false; }`` into a trailing
    ``return BoolExpr;`` at the top level of the same block.

    Pattern (left → right within a single block)::

        if (P) { return false; }
        return BoolExpr;

    is rewritten to::

        return !P && BoolExpr;

    Soundness: when ``P`` holds, the original returns ``false``
    immediately; in the rewrite the locals execute unconditionally and
    the return becomes ``false && BoolExpr = false``. When ``!P`` holds,
    both forms run the same locals and return ``BoolExpr``. Equivalence
    therefore holds iff the intervening statements are side-effect-free,
    which we approximate by accepting only typed-local declarations
    (``Type v = expr;``) — these introduce a fresh local from a pure
    expression and have no observable effect outside the method.
    Sample statements, field writes, and reassignments are rejected.

    Companion to ``AbsorbRedundantEarlyReturn``: that pass handles the
    case where the trailing return value is structurally identical to
    the early return value; this pass handles the specific case where
    the early return value is the literal ``false``.

    Gap G guard: each accepted typed-local declaration's RHS expression
    must be evaluation-pure (no non-deterministic / state-mutating
    FuncCall). Without this guard, a helper that mutates a game-visible
    field-typed Map (e.g. a manually-written guarded-lazy-RO) could be
    hoisted past the early return, populating state that the original
    skipped on the ``P`` branch.
    """

    def __init__(self, ctx: PipelineContext) -> None:
        self.ctx = ctx

    def _transform_block_wrapper(self, block: frog_ast.Block) -> frog_ast.Block:
        n = len(block.statements)
        for index in range(n - 1):
            stmt = block.statements[index]
            if not isinstance(stmt, frog_ast.IfStatement):
                continue
            if len(stmt.conditions) != 1 or stmt.has_else_block():
                continue
            body = stmt.blocks[0]
            if len(body.statements) != 1:
                continue
            inner = body.statements[0]
            if not isinstance(inner, frog_ast.ReturnStatement):
                continue
            if not (
                isinstance(inner.expression, frog_ast.Boolean)
                and inner.expression.bool is False
            ):
                continue
            # Determinism precondition: the guard ``P`` is moved into the
            # trailing conjunction (``BoolExpr && !P``), so it is re-evaluated
            # on the path where the original short-circuited at the early
            # ``return false``. A non-deterministic ``P`` is observable; the
            # rewrite would run it where the original did not -- decline.
            if self._guard_is_nondeterministic(stmt.conditions[0]):
                continue
            # Trailing return must be the last statement in the block,
            # with only side-effect-free typed-local declarations between
            # the if and it.
            trailing_idx = self._find_pure_trailing_return(block.statements, index + 1)
            if trailing_idx is None:
                continue
            trailing = block.statements[trailing_idx]
            assert isinstance(trailing, frog_ast.ReturnStatement)
            # F-117: ``trailing.expression is None`` is a Python None test for a
            # bare ``return;``. It does NOT catch a FrogLang ``None`` literal
            # (``frog_ast.NoneExpression``), which a well-typed ``T?`` method may
            # return. Conjoining it (``!P && None``) is type-invalid and would
            # canonicalize a well-typed game into a meaningless one, so decline
            # -- the rewrite's soundness argument assumes a boolean trailing.
            if trailing.expression is None or isinstance(
                trailing.expression, frog_ast.NoneExpression
            ):
                continue
            # RC4 capture/movement guard: the negated guard ``!P`` is moved
            # from BEFORE the intervening declarations to AFTER them (into the
            # trailing conjunction). If any intervening statement reassigns or
            # rebinds a variable that ``P`` reads -- e.g. a shadowing local
            # declaration ``Int a = ...;`` capturing an ``a`` free in ``P`` --
            # then ``!P`` evaluated after the move reads the wrong binding.
            guard_vars = referenced_variable_names(stmt.conditions[0])
            intervening = block.statements[index + 1 : trailing_idx]
            if any(reassigns_or_rebinds(guard_vars, s) for s in intervening):
                self._note_guard_capture(stmt.conditions[0])
                continue
            # Determinism precondition: the trailing expression ``Q`` is
            # conjoined and thus EVALUATED on the ``P``-true path that the
            # original skipped (the original returned ``false`` immediately).
            # A non-deterministic ``Q`` is observable there -- decline.
            if self._guard_is_nondeterministic(trailing.expression):
                continue
            neg_p = _negate_condition(stmt.conditions[0])
            # Place the original return expression FIRST and the
            # negated guard last; this matches the natural order in
            # which the source-level "Q && ct != ctStar"-style
            # binding-game checks are written, so canonicalization of
            # the two sides of a hop converges without needing a
            # global AND-chain sort (which proved too disruptive to
            # other proofs).
            new_return_expr = frog_ast.BinaryOperation(
                frog_ast.BinaryOperators.AND,
                copy.deepcopy(trailing.expression),
                neg_p,
            )
            new_stmts: list[frog_ast.Statement] = (
                list(block.statements[:index])
                + list(block.statements[index + 1 : trailing_idx])
                + [frog_ast.ReturnStatement(new_return_expr)]
                + list(block.statements[trailing_idx + 1 :])
            )
            return self.transform_block(frog_ast.Block(new_stmts))
        return block

    def _find_pure_trailing_return(
        self,
        statements: Sequence[frog_ast.Statement],
        start: int,
    ) -> int | None:
        for idx in range(start, len(statements)):
            s = statements[idx]
            if isinstance(s, frog_ast.ReturnStatement):
                return idx
            if (
                isinstance(s, frog_ast.Assignment)
                and s.the_type is not None
                and isinstance(s.var, frog_ast.Variable)
            ):
                # Typed-local declaration; the RHS must additionally be
                # evaluation-pure. ``has_nondeterministic_call`` flags any
                # FuncCall whose callee is not an annotated-deterministic
                # primitive method or a ``Function<D, R>`` variable, which
                # is exactly the set of calls that may mutate game-visible
                # state (Sample, field assignment, map/array writes
                # through helper bodies).
                if has_nondeterministic_call(
                    s.value,
                    self.ctx.proof_namespace,
                    self.ctx.proof_let_types,
                ):
                    return None
                continue
            return None
        return None

    def _note_guard_capture(self, guard: frog_ast.Expression) -> None:
        self.ctx.near_misses.append(
            NearMiss(
                transform_name="If False Return To Conjunction",
                reason=(
                    "If-false-to-conjunction declined: a variable read by the "
                    "guard is reassigned or rebound (e.g. a shadowing local "
                    "declaration) by a statement between the early return and "
                    "the trailing return, so moving the negated guard past it "
                    "would read the wrong binding"
                ),
                location=None,
                suggestion=None,
                variable=str(guard),
                method=None,
            )
        )

    def _guard_is_nondeterministic(self, expr: frog_ast.Expression) -> bool:
        if has_nondeterministic_call(
            expr, self.ctx.proof_namespace, self.ctx.proof_let_types
        ):
            self.ctx.near_misses.append(
                NearMiss(
                    transform_name="If False Return To Conjunction",
                    reason=(
                        "If-false-to-conjunction declined: the guard or the "
                        "trailing return expression contains a non-deterministic "
                        "call, which the rewrite would evaluate on the path that "
                        "the original early-return short-circuited"
                    ),
                    location=None,
                    suggestion=None,
                    variable=str(expr),
                    method=None,
                )
            )
            return True
        return False


def _is_bool_return(stmt: frog_ast.Statement, value: bool) -> bool:
    return (
        isinstance(stmt, frog_ast.ReturnStatement)
        and isinstance(stmt.expression, frog_ast.Boolean)
        and bool(stmt.expression.bool) is value
    )


class GuardedTrueReturnToConditionTransformer(BlockTransformer):
    """Folds a guarded ``return true;`` into a return of the guard itself.

    Pattern (an if-statement immediately followed by ``return false;`` in
    the same block)::

        if (C) { S; return true; }        ->   if (C) { S; }
        return false;                          return C;

        if (C) { return true; }           ->   return C;
        return false;

    Both forms return the branch condition: the value returned is ``true``
    exactly when ``C`` held at the if. This is the shape the conditional-call
    rewrite gives ``return L && R;`` once ``R`` is inlined to ``true``, next
    to the same oracle written with a separate ``return L;``.

    Soundness: when ``C`` is false, the original returns ``false``; the
    rewrite skips the if and returns ``C``, evaluated again in the same state,
    so ``false``. When ``C`` is true, both run ``S``; a ``return`` inside
    ``S`` exits both the same way, and otherwise the original returns
    ``true`` while the rewrite returns ``C`` evaluated after ``S``. The
    preconditions make the second evaluation of ``C`` equal to the first:

    - ``C`` makes no call (a call may draw, change state or not complete,
      so evaluating it twice is not evaluating it once), so evaluating it has
      no effect and, every expression being total (FROGLANG_REFERENCE 6.9),
      depends only on the variables it reads;
    - ``S`` writes none of those variables (assignment, draw, element write,
      ``<-uniq`` insertion) and rebinds none of them
      (``reassigns_or_rebinds``).

    The if must have one condition and no else block; ``return false;`` must
    be the very next statement, so nothing runs between the if and it.
    """

    _NAME = "Guarded True Return To Condition"

    def __init__(self, ctx: PipelineContext | None = None) -> None:
        self.ctx = ctx
        self._method: str | None = None

    def transform_method(self, method: frog_ast.Method) -> frog_ast.Method:
        saved = self._method
        self._method = method.signature.name
        try:
            return self._transform_children(method)
        finally:
            self._method = saved

    def _note(self, stmt: frog_ast.IfStatement, reason: str, suggestion: str) -> None:
        if self.ctx is None:
            return
        cond = stmt.conditions[0]
        self.ctx.near_misses.append(
            NearMiss(
                transform_name=self._NAME,
                reason=(
                    f"'if ({cond}) {{ ...; return true; }} return false;' was not"
                    f" folded into 'if ({cond}) {{ ... }} return {cond};': " + reason
                ),
                location=stmt.origin,
                suggestion=suggestion,
                variable=str(cond),
                method=self._method,
            )
        )

    def _transform_block_wrapper(self, block: frog_ast.Block) -> frog_ast.Block:
        statements = block.statements
        for index in range(len(statements) - 1):
            stmt = statements[index]
            if not isinstance(stmt, frog_ast.IfStatement):
                continue
            if len(stmt.conditions) != 1 or stmt.has_else_block():
                continue
            body = stmt.blocks[0].statements
            if not body or not _is_bool_return(body[-1], True):
                continue
            if not _is_bool_return(statements[index + 1], False):
                continue
            cond = stmt.conditions[0]
            if any(isinstance(node, frog_ast.FuncCall) for node in _walk_nodes(cond)):
                self._note(
                    stmt,
                    "the condition makes a call, which the fold would evaluate"
                    " a second time",
                    "bind the call's result to a local before the if",
                )
                continue
            prefix = frog_ast.Block(list(body[:-1]))
            if reassigns_or_rebinds(referenced_variable_names(cond), prefix):
                self._note(
                    stmt,
                    "the branch writes or rebinds a variable the condition"
                    " reads, so the condition may be false after the branch",
                    "return the value the branch leaves rather than true",
                )
                continue
            folded: list[frog_ast.Statement] = []
            if prefix.statements:
                folded.append(frog_ast.IfStatement([copy.deepcopy(cond)], [prefix]))
            folded.append(frog_ast.ReturnStatement(copy.deepcopy(cond)))
            return self.transform_block(
                frog_ast.Block(
                    list(statements[:index]) + folded + list(statements[index + 2 :])
                )
            )
        return block


class FoldEquivalentReturnBranchTransformer(BlockTransformer):
    """Folds ``if (P) { return X; } return Y;`` to ``return Y;`` when Z3
    proves ``P ⇒ (X ↔ Y)`` with FuncCalls modelled as opaque atoms.

    Pattern (left → right within a single block, only when the if has no
    else and the body is exactly a single ``return X;``)::

        if (P) { return X; }
        return Y;

    is rewritten to::

        return Y;

    Soundness: when P holds, the original returns X; the rewrite returns Y.
    The Z3 check establishes ``P ⇒ X == Y``, so X and Y agree under P.
    When !P holds, the original falls through to ``return Y;`` (the if-body
    is skipped); the rewrite also returns Y. Equivalence holds because no
    statement between the if and the trailing return modifies free
    variables — the pattern requires the if to be IMMEDIATELY followed by
    the trailing return.

    Gap-F guard: refuses to fold if any of P, X, Y contains a non-
    deterministic call (mirroring ``BooleanAbsorption`` and the
    equivalence-engine escape hatch). Without this guard, dropping an
    early return could elide a counter advance or other observable
    side-effect in the if-body's evaluation of X.

    Z3 modelling: this pass uses ``opaque_func_call_fallback=True`` so
    deterministic ``FuncCall`` and BitString-concat shapes that Z3 cannot
    mix become memoized opaque atoms keyed on ``str(node)``. To bridge
    the common pattern where P contains direct equalities ``a == b`` and
    Y references ``b`` while X references ``a`` (or vice versa), the pass
    first applies syntactic substitution from the top-level conjuncts of P
    to both X and Y. After substitution, ``H(b)`` and ``H(a)`` become
    structurally identical and intern to the same opaque atom — a sound
    consequence of treating each conjunct ``a == b`` from P as a Z3
    assertion ``a == b`` in the model under which X and Y are evaluated.

    Closes the canonical-form gap where the bare-game side of a binding
    proof is branchless but the reduction-composed side carries an
    explicit case-split if-statement whose body is semantically equal to
    the trailing return under the case-B condition.
    """

    def __init__(self, ctx: PipelineContext, ast: frog_ast.ASTNode) -> None:
        self.ctx = ctx
        self.ast = ast
        self._init_field_rhs: list[tuple[frog_ast.Variable, frog_ast.Expression]] = []
        # Names the method being transformed binds (F-346): an expansion
        # whose free names include one of them would be captured there.
        self._bound_names: set[str] = set()
        self._in_initialize = False
        if isinstance(ast, frog_ast.Game):
            self._init_field_rhs = self._collect_init_field_rhs(ast)

    def transform_method(self, method: frog_ast.Method) -> frog_ast.Method:
        self._bound_names = method_bound_names(method)
        # Inside Initialize a fold site may run before a definition.
        self._in_initialize = method.signature.name == "Initialize"
        try:
            return self._transform_children(method)
        finally:
            self._bound_names = set()
            self._in_initialize = False

    def _injectivity_facts(
        self, visitor: Z3FormulaVisitor, exprs: Sequence[frog_ast.Expression]
    ) -> list[Any]:
        """``c1 == c2 => args(c1) == args(c2)`` for calls to the same method.

        Sound for a method the primitive declares ``injective`` (distinct
        inputs give distinct outputs); the pass already refuses inputs with
        non-deterministic calls, so each call denotes one value.
        """
        calls: list[tuple[frog_ast.FuncCall, frog_ast.MethodSignature]] = []
        for expr in exprs:
            for node in _walk_nodes(expr):
                if isinstance(node, frog_ast.FuncCall) and node.args:
                    method = _lookup_primitive_method(
                        node.func, self.ctx.proof_namespace
                    )
                    if (
                        method is not None
                        and method.injective
                        and len(method.parameters) == len(node.args)
                    ):
                        calls.append((node, method))
        facts = []
        for i, (first, method) in enumerate(calls):
            for second, _ in calls[i + 1 :]:
                if first.func != second.func or first == second:
                    continue
                encoded = [visitor.visit(first), visitor.visit(second)]
                arg_pairs = []
                for param, a, b in zip(method.parameters, first.args, second.args):
                    pair = (
                        _faithful_z3_term(visitor.visit(a), param.type),
                        _faithful_z3_term(visitor.visit(b), param.type),
                    )
                    if pair[0] is None or pair[1] is None:
                        break
                    arg_pairs.append(pair)
                if len(arg_pairs) != len(method.parameters):
                    continue
                if not all(isinstance(t, z3.ExprRef) for t in encoded):
                    continue
                try:
                    facts.append(
                        z3.Implies(
                            encoded[0] == encoded[1],
                            z3.And(*[a == b for a, b in arg_pairs]),
                        )
                    )
                except (z3.Z3Exception, TypeError):
                    continue
        return facts

    def _usable_init_field_rhs(
        self,
    ) -> list[tuple[frog_ast.Variable, frog_ast.Expression]]:
        """The Initialize definitions whose names mean the same here (F-346)."""
        if self._in_initialize:
            return []
        usable = []
        for field_var, rhs in self._init_field_rhs:
            captured = sorted(
                ({field_var.name} | referenced_variable_names(rhs)) & self._bound_names
            )
            if captured:
                self.ctx.near_misses.append(
                    NearMiss(
                        transform_name="Fold Equivalent Return Branch",
                        reason=(
                            f"Init-only field RHS not expanded: {', '.join(captured)}"
                            " is bound in this method, so the expansion would"
                            " refer to a different variable"
                        ),
                        location=None,
                        suggestion=None,
                        variable=field_var.name,
                        method=None,
                    )
                )
                continue
            usable.append((field_var, rhs))
        return usable

    def _collect_init_field_rhs(
        self,
        game: frog_ast.Game,
    ) -> list[tuple[frog_ast.Variable, frog_ast.Expression]]:
        """Collect ``F → rhs`` substitutions for fields F that are
        single-write in Initialize with a deterministic FuncCall RHS and
        no other writes in the game.

        A FuncCall RHS containing a non-deterministic call is rejected: the
        substitution would expand the field to a textual copy of the call,
        and a later comparison treats the two copies as the same value even
        though each invocation draws independently.
        """
        field_names = {f.name for f in game.fields}
        # Count the values each field can take across all methods: writes,
        # element writes and `<-uniq` insertions.
        counts: dict[str, int] = {}
        for method in game.methods:
            for name in field_names:
                counts[name] = counts.get(name, 0) + _local_value_count(method, name)
        init = next((m for m in game.methods if m.signature.name == "Initialize"), None)
        if init is None:
            return []
        coercing = coercing_store_names_for(game, self.ctx)
        result: list[tuple[frog_ast.Variable, frog_ast.Expression]] = []
        for def_index, stmt in enumerate(init.block.statements):
            if not (
                isinstance(stmt, frog_ast.Assignment)
                and stmt.the_type is None
                and isinstance(stmt.var, frog_ast.Variable)
                and stmt.var.name in field_names
            ):
                continue
            if counts.get(stmt.var.name, 0) != 1:
                continue
            # F-356: a ModInt field assigned an Int holds it reduced modulo
            # the modulus, not the RHS.
            if stmt.var.name in coercing:
                note_coercing_store(
                    self.ctx,
                    "Fold Equivalent Return Branch",
                    stmt.var.name,
                    stmt.origin,
                    "Initialize",
                )
                continue
            # A definition is a call (`F = D(x)`) or a comparison
            # (`F = a == b`, e.g. an identical-until-bad flag folded by
            # FlagSetToAssignment).
            # The definition must run whenever Initialize completes: an
            # earlier statement that can return would skip it, leaving the
            # field at its initial value.
            if may_return_before(init.block.statements, def_index):
                continue
            if not isinstance(stmt.value, frog_ast.FuncCall) and not (
                isinstance(stmt.value, frog_ast.BinaryOperation)
                and stmt.value.operator
                in (frog_ast.BinaryOperators.EQUALS, frog_ast.BinaryOperators.NOTEQUALS)
            ):
                continue
            # Reject a non-deterministic FuncCall RHS: expanding the field
            # to a textual copy of the call would let the comparison fold
            # two independent invocations into one.
            if has_nondeterministic_call(
                stmt.value,
                self.ctx.proof_namespace,
                self.ctx.proof_let_types,
            ):
                self.ctx.near_misses.append(
                    NearMiss(
                        transform_name="Fold Equivalent Return Branch",
                        reason=(
                            "Init-only field RHS not expanded: the field is "
                            "assigned a non-deterministic call, so substituting "
                            "the call text would equate independent draws"
                        ),
                        location=None,
                        suggestion=None,
                        variable=stmt.var.name,
                        method=None,
                    )
                )
                continue
            # Soundness (F-120): the recorded `F -> rhs` is only valid where
            # `rhs` evaluates to the SAME value it had in Initialize.  If a field
            # referenced by `rhs` (e.g. the key `k` in `G = F.eval(k)`) is
            # reassigned in an oracle (`k = kp`), then at the fold site `rhs`
            # denotes `F.eval(kp)`, not the stored `F.eval(k_init)` -- so the
            # substitution would equate `G` with a different value.  Require every
            # FIELD referenced by the RHS to be single-write (only its Initialize
            # assignment).
            rhs_field_refs = referenced_variable_names(stmt.value) & field_names
            # F-345: a field the RHS reads must hold one value from the
            # definition on: never written, or written exactly once, by a
            # top-level Initialize statement BEFORE the definition (a write
            # in an oracle, or after the definition, changes it).
            if any(
                counts.get(name, 0) > 1
                or (
                    counts.get(name, 0) == 1
                    and not any(
                        _local_value_count(earlier, name)
                        for earlier in init.block.statements[:def_index]
                    )
                )
                for name in rhs_field_refs
            ):
                self.ctx.near_misses.append(
                    NearMiss(
                        transform_name="Fold Equivalent Return Branch",
                        reason=(
                            "Init-only field RHS not expanded: a field referenced "
                            "by the RHS is reassigned outside Initialize or after "
                            "the definition, so the stored value no longer matches "
                            "the RHS at the fold site"
                        ),
                        location=None,
                        suggestion=None,
                        variable=stmt.var.name,
                        method=None,
                    )
                )
                continue
            # Soundness (F-342): the same applies to Initialize LOCALS the RHS
            # reads. The recorded text `F.eval(x)` names whatever `x` holds
            # when the field is assigned; if `x` is re-sampled or reassigned
            # in Initialize (before or after), another field's RHS can have
            # the same text for a different value, and the comparison below
            # would equate the two fields. Require each such local to take a
            # single value in Initialize.
            # An Initialize local shadowing a field would be read as the
            # field once the RHS is expanded in another method.
            shadowing = sorted(
                (referenced_variable_names(stmt.value) & field_names)
                & method_bound_names(init)
            )
            if shadowing:
                self.ctx.near_misses.append(
                    NearMiss(
                        transform_name="Fold Equivalent Return Branch",
                        reason=(
                            "Init-only field RHS not expanded: the Initialize"
                            f" local(s) {', '.join(shadowing)} it reads shadow a"
                            " field of the same name"
                        ),
                        location=None,
                        suggestion=None,
                        variable=stmt.var.name,
                        method=None,
                    )
                )
                continue
            rhs_locals = referenced_variable_names(stmt.value) - field_names
            rebound = sorted(
                name for name in rhs_locals if _local_value_count(init, name) > 1
            )
            if rebound:
                self.ctx.near_misses.append(
                    NearMiss(
                        transform_name="Fold Equivalent Return Branch",
                        reason=(
                            "Init-only field RHS not expanded: the Initialize"
                            f" local(s) {', '.join(rebound)} it reads take more"
                            " than one value in Initialize, so the RHS text does"
                            " not identify the stored value"
                        ),
                        location=None,
                        suggestion=None,
                        variable=stmt.var.name,
                        method=None,
                    )
                )
                continue
            result.append((stmt.var, stmt.value))
        return result

    def _transform_block_wrapper(self, block: frog_ast.Block) -> frog_ast.Block:
        for index in range(len(block.statements) - 1):
            stmt = block.statements[index]
            if not isinstance(stmt, frog_ast.IfStatement):
                continue
            if stmt.has_else_block() or len(stmt.conditions) != 1:
                continue
            body = stmt.blocks[0]
            if len(body.statements) != 1:
                continue
            inner = body.statements[0]
            if not isinstance(inner, frog_ast.ReturnStatement):
                continue
            x_expr = inner.expression
            if x_expr is None:
                continue
            trailing = block.statements[index + 1]
            if not isinstance(trailing, frog_ast.ReturnStatement):
                continue
            y_expr = trailing.expression
            if y_expr is None:
                continue
            p_expr = stmt.conditions[0]
            # Gap-F: refuse on any non-deterministic call.
            if (
                has_nondeterministic_call(
                    p_expr,
                    self.ctx.proof_namespace,
                    self.ctx.proof_let_types,
                )
                or has_nondeterministic_call(
                    x_expr,
                    self.ctx.proof_namespace,
                    self.ctx.proof_let_types,
                )
                or has_nondeterministic_call(
                    y_expr,
                    self.ctx.proof_namespace,
                    self.ctx.proof_let_types,
                )
            ):
                continue
            # Apply syntactic equality substitution from top-level
            # conjuncts of P. For each conjunct of the form `a == b`
            # (where one side is a Variable), replace that Variable with
            # the other side in X and Y. This bridges the common case
            # where Y references one side of an equality stated in P and
            # X references the other.
            sub_pairs: list[tuple[frog_ast.Expression, frog_ast.Expression]] = []
            for conjunct in _flatten_top_level_and(p_expr):
                if (
                    isinstance(conjunct, frog_ast.BinaryOperation)
                    and conjunct.operator == frog_ast.BinaryOperators.EQUALS
                ):
                    a = conjunct.left_expression
                    b = conjunct.right_expression
                    if isinstance(b, frog_ast.Variable) and not isinstance(
                        a, frog_ast.Variable
                    ):
                        sub_pairs.append((b, a))
                    elif isinstance(a, frog_ast.Variable) and not isinstance(
                        b, frog_ast.Variable
                    ):
                        sub_pairs.append((a, b))
                    elif isinstance(a, frog_ast.Variable) and isinstance(
                        b, frog_ast.Variable
                    ):
                        if a.name < b.name:
                            sub_pairs.append((b, a))
                        else:
                            sub_pairs.append((a, b))
            # Augment with single-write Init-only field RHS expansions
            # so the comparison can see through hoisted-call fields.
            # ``ASTMap.set`` is last-write-wins, so we put init_field_rhs
            # first and sub_pairs last: where both cover the same field
            # (e.g. P asserts ``field_a == field_b`` while init also
            # rewrites ``field_b`` to a hoisted-call RHS), the equality
            # from P takes priority. This keeps P's connection between
            # field atoms intact in Z3 — overriding with the hoisted-call
            # RHS would replace one side of the equality with a structure
            # Z3 cannot relate to the other side's atom.
            usable_init = self._usable_init_field_rhs()
            if usable_init:
                # Expand the Initialize definitions in P as well, so a guard
                # on hoisted fields (`f1 == f2`) is stated over the values
                # they were computed from.
                p_map: frog_ast.ASTMap[frog_ast.ASTNode] = frog_ast.ASTMap(
                    identity=False
                )
                for field_var, rhs in usable_init:
                    p_map.set(field_var, copy.deepcopy(rhs))
                p_expr = SubstitutionTransformer(p_map).transform(copy.deepcopy(p_expr))
            all_sub_pairs: list[tuple[frog_ast.Expression, frog_ast.Expression]] = list(
                usable_init
            ) + list(sub_pairs)
            if all_sub_pairs:
                # Iterate substitution to a fixed point so chains like
                # `_hoisted_0 → EncodeEK(ek_T_0)` followed by P's
                # `ek_T_1 → ek_T_0` propagate fully.
                x_sub = copy.deepcopy(x_expr)
                y_sub = copy.deepcopy(y_expr)
                for _ in range(8):
                    sub_map: frog_ast.ASTMap[frog_ast.ASTNode] = frog_ast.ASTMap(
                        identity=False
                    )
                    for k, v in all_sub_pairs:
                        sub_map.set(k, copy.deepcopy(v))
                    new_x = SubstitutionTransformer(sub_map).transform(
                        copy.deepcopy(x_sub)
                    )
                    new_y = SubstitutionTransformer(sub_map).transform(
                        copy.deepcopy(y_sub)
                    )
                    if new_x == x_sub and new_y == y_sub:
                        break
                    x_sub = new_x
                    y_sub = new_y
            else:
                x_sub = x_expr
                y_sub = y_expr
            # Build Z3 formulas with opaque-FuncCall fallback.
            type_map = GetTypeMapVisitor(stmt).visit(self.ast)
            visitor = Z3FormulaVisitor(
                with_proof_let_types(type_map, self.ctx.proof_let_types),
                variable_version_map={},
                opaque_func_call_fallback=True,
                # Enable the in-visitor non-determinism backstop: any P/X/Y
                # containing a non-deterministic call must not be modelled as
                # an opaque atom (which would fold independent draws). The
                # primary Gap-F guard above already refuses such inputs; this
                # is defense-in-depth on the substituted expressions.
                proof_namespace=self.ctx.proof_namespace,
            )
            p_formula = visitor.visit(p_expr)
            x_formula = visitor.visit(x_sub)
            y_formula = visitor.visit(y_sub)
            if (
                p_formula is None
                or x_formula is None
                or y_formula is None
                or isinstance(p_formula, str)
                or isinstance(x_formula, str)
                or isinstance(y_formula, str)
            ):
                continue
            try:
                solver = z3.Solver()
                solver.set("timeout", 30000)
                # Check Not(P => (X == Y)) is UNSAT, i.e., P AND X != Y is UNSAT.
                solver.add(z3.And(p_formula, x_formula != y_formula))
                for fact in self._injectivity_facts(visitor, (p_expr, x_sub, y_sub)):
                    solver.add(fact)
                if solver.check() != z3.unsat:
                    continue
            except (z3.Z3Exception, TypeError):
                continue
            # Fold: drop the if-statement entirely, keep the trailing return.
            new_stmts = list(block.statements[:index]) + list(
                block.statements[index + 1 :]
            )
            return self.transform_block(frog_ast.Block(new_stmts))
        return block


def _local_value_count(node: frog_ast.ASTNode, name: str) -> int:
    """How many values *name* can take in *node* (a method, block or statement).

    Counts assignments and samples to it (including element writes), a
    ``<-uniq[name]`` draw (which inserts into it), and being a loop variable
    (which takes one value per iteration, counted as two). A bare
    declaration is not a value. A method parameter never written counts 0.
    """
    count = _count_field_assigns_recursive(node, name)

    def _other_writes(node: frog_ast.ASTNode) -> bool:
        nonlocal count
        if (
            isinstance(node, frog_ast.UniqueSample)
            and lvalue_base_name(node.unique_set) == name
        ):
            count += 1
        elif (isinstance(node, frog_ast.NumericFor) and node.name == name) or (
            isinstance(node, frog_ast.GenericFor) and node.var_name == name
        ):
            count += 2
        return False

    SearchVisitor(_other_writes).visit(node)
    return count


def _faithful_z3_term(term: object, param_type: frog_ast.Type) -> Any:
    """*term* as a Z3 expression denoting the argument's actual value, or None.

    An injectivity fact concludes that the Z3 encodings of two arguments are
    equal, which is sound only if each encoding denotes the argument's real
    value: an ``Int`` or ``Bool`` term for a parameter of that type, or an
    opaque constant otherwise. Anything else (a Python tuple for a product,
    integer arithmetic standing for a ``ModInt`` value, which Z3 would not
    reduce mod q) is refused.
    """
    if isinstance(param_type, frog_ast.IntType):
        if isinstance(term, bool):
            return None
        if isinstance(term, int):
            return z3.IntVal(term)
        if isinstance(term, z3.ArithRef) and term.is_int():
            return term
        return None
    if isinstance(param_type, frog_ast.BoolType):
        if isinstance(term, bool):
            return z3.BoolVal(term)
        return term if isinstance(term, z3.BoolRef) else None
    if isinstance(term, z3.ExprRef) and term.sort() == _OPAQUE_Z3_SORT:
        return term
    return None


def _flatten_top_level_and(expr: frog_ast.Expression) -> list[frog_ast.Expression]:
    """Flatten a left-associated ``A && B && C`` chain into [A, B, C]."""
    if (
        isinstance(expr, frog_ast.BinaryOperation)
        and expr.operator == frog_ast.BinaryOperators.AND
    ):
        return _flatten_top_level_and(expr.left_expression) + _flatten_top_level_and(
            expr.right_expression
        )
    return [expr]


class ElseUnwrapTransformer(BlockTransformer):
    """Unwraps else blocks when the if-branch unconditionally returns.

    Converts::

        if (C) { ...; return X; } else { S1; S2; }

    into::

        if (C) { ...; return X; }
        S1;
        S2;

    This recovers the ``if-return-then-rest`` pattern used in canonical forms.
    """

    def _transform_block_wrapper(self, block: frog_ast.Block) -> frog_ast.Block:
        for index, statement in enumerate(block.statements):
            if not isinstance(statement, frog_ast.IfStatement):
                continue
            # Only single-condition if-else (no else-if chains)
            if len(statement.conditions) != 1:
                continue
            if not statement.has_else_block():
                continue
            # F-123: has_else_block() only checks for a block surplus
            # (len(blocks) > len(conditions)); it accepts a malformed
            # IfStatement([C], [B0, B1, B2]) where blocks[1] is spliced as the
            # else and blocks[2] would be silently dropped. A well-formed
            # single-else if has exactly len(conditions)+1 blocks. Require it.
            if len(statement.blocks) != len(statement.conditions) + 1:
                continue
            # True branch must unconditionally return
            if not block_unconditionally_returns(statement.blocks[0]):
                continue

            # Remove the else block, splice its statements after the if
            else_block = statement.blocks[1]
            new_if = frog_ast.IfStatement(
                list(statement.conditions), [statement.blocks[0]]
            )
            return self.transform_block(
                frog_ast.Block(
                    list(block.statements[:index])
                    + [new_if]
                    + list(else_block.statements)
                    + list(block.statements[index + 1 :])
                )
            )
        return block


class FactorCommonGuardTransformer(BlockTransformer):
    """Transpose a P-first nested-if into V-first by factoring a shared inner
    guard out of an outer guard's arm and the fall-through.

    Recognizes (the outer ``if (P)`` has no else and returns on every path)::

        if (P) {
            if (V) { A }     // A returns on every path
            RET              // RET returns; the V-false case under P
        }
        if (V) { B }         // SAME condition V; B returns on every path
        RET                  // identical trailing RET; the V-false case under !P

    and rewrites it::

        if (V) {
            if (P) { A } else { B }
        }
        RET

    Every ``(P, V)`` combination yields the same result in both forms, so this
    is semantics-preserving. Its purpose is canonical normalization: a
    reduction Decaps that delegates verification to a challenger only for the
    challenge key produces a P-first nesting, whereas the corresponding game
    Decaps is V-first; collapsing both to the V-outer shape lets equivalent
    games match.

    Guard: ``P`` must contain no non-deterministic call. The transpose
    evaluates ``P`` only when ``V`` holds (instead of always), so a
    side-effecting / non-deterministic ``P`` could change behavior. ``V`` is
    evaluated exactly once in both forms, so it is unrestricted.
    """

    def __init__(self, ctx: PipelineContext | None = None) -> None:
        self.ctx = ctx

    def _is_deterministic(self, expr: frog_ast.Expression) -> bool:
        namespace = self.ctx.proof_namespace if self.ctx else {}
        let_types = self.ctx.proof_let_types if self.ctx else None
        return not has_nondeterministic_call(expr, namespace, let_types)

    def _transform_block_wrapper(self, block: frog_ast.Block) -> frog_ast.Block:
        stmts = block.statements
        for index in range(len(stmts) - 1):
            outer = stmts[index]
            if not isinstance(outer, frog_ast.IfStatement):
                continue
            if outer.has_else_block() or len(outer.conditions) != 1:
                continue
            outer_body = outer.blocks[0]
            if len(outer_body.statements) < 2:
                continue
            if not block_unconditionally_returns(outer_body):
                continue
            inner = outer_body.statements[0]
            if not isinstance(inner, frog_ast.IfStatement):
                continue
            if inner.has_else_block() or len(inner.conditions) != 1:
                continue
            if not block_unconditionally_returns(inner.blocks[0]):
                continue
            tail_p = list(outer_body.statements[1:])

            fall = stmts[index + 1]
            if not isinstance(fall, frog_ast.IfStatement):
                continue
            if fall.has_else_block() or len(fall.conditions) != 1:
                continue
            if fall.conditions[0] != inner.conditions[0]:
                continue
            if not block_unconditionally_returns(fall.blocks[0]):
                continue
            tail_fall = list(stmts[index + 2 :])
            # The V-false behavior must be identical whether or not P holds.
            if tail_p != tail_fall:
                continue

            p_cond = outer.conditions[0]
            v_cond = inner.conditions[0]
            if not self._is_deterministic(p_cond):
                continue

            new_inner = frog_ast.IfStatement(
                [copy.deepcopy(p_cond)],
                [
                    copy.deepcopy(inner.blocks[0]),
                    copy.deepcopy(fall.blocks[0]),
                ],
            )
            new_if = frog_ast.IfStatement(
                [copy.deepcopy(v_cond)], [frog_ast.Block([new_inner])]
            )
            return self.transform_block(
                frog_ast.Block(list(stmts[:index]) + [new_if] + tail_p)
            )
        return block


class MergeNestedGuardTransformer(BlockTransformer):
    """Merge a nested guard whose only effect is an inner early return.

    Recognizes (the outer ``if (P)`` has no else and returns on every path)::

        if (P) {
            if (Q) { BODY }   // BODY returns on every path
            TAIL              // the !Q case under P; returns on every path
        }
        TAIL                  // identical trailing TAIL; the !P case

    and rewrites it::

        if (P && Q) { BODY }
        TAIL

    Sound because every ``(P, Q)`` case yields the same result: ``P and Q``
    -> BODY; ``P and not Q`` -> TAIL; ``not P`` -> TAIL. This collapses the
    P-first nesting left behind once ``FactorCommonGuard`` has hoisted the
    shared verification guard, matching the conjunction guard written
    directly in the corresponding game (e.g. ``if (pk == pkS && c notin C)``).

    Guard: ``P`` and ``Q`` must contain no non-deterministic call, since the
    rewrite evaluates them as ``P && Q`` rather than as separate nested
    conditions.
    """

    def __init__(self, ctx: PipelineContext | None = None) -> None:
        self.ctx = ctx

    def _is_deterministic(self, expr: frog_ast.Expression) -> bool:
        namespace = self.ctx.proof_namespace if self.ctx else {}
        let_types = self.ctx.proof_let_types if self.ctx else None
        return not has_nondeterministic_call(expr, namespace, let_types)

    def _transform_block_wrapper(self, block: frog_ast.Block) -> frog_ast.Block:
        stmts = block.statements
        for index in range(len(stmts) - 1):
            outer = stmts[index]
            if not isinstance(outer, frog_ast.IfStatement):
                continue
            if outer.has_else_block() or len(outer.conditions) != 1:
                continue
            outer_body = outer.blocks[0]
            if len(outer_body.statements) < 2:
                continue
            if not block_unconditionally_returns(outer_body):
                continue
            inner = outer_body.statements[0]
            if not isinstance(inner, frog_ast.IfStatement):
                continue
            if inner.has_else_block() or len(inner.conditions) != 1:
                continue
            if not block_unconditionally_returns(inner.blocks[0]):
                continue
            tail_p = list(outer_body.statements[1:])
            tail_fall = list(stmts[index + 1 :])
            if not tail_p or tail_p != tail_fall:
                continue

            p_cond = outer.conditions[0]
            q_cond = inner.conditions[0]
            if not (self._is_deterministic(p_cond) and self._is_deterministic(q_cond)):
                continue

            merged_cond = frog_ast.BinaryOperation(
                frog_ast.BinaryOperators.AND,
                copy.deepcopy(p_cond),
                copy.deepcopy(q_cond),
            )
            new_if = frog_ast.IfStatement(
                [merged_cond], [copy.deepcopy(inner.blocks[0])]
            )
            return self.transform_block(
                frog_ast.Block(list(stmts[:index]) + [new_if] + tail_p)
            )
        return block


class _BlockNodeCollector(Visitor[list[frog_ast.ASTNode]]):
    def __init__(self) -> None:
        self.nodes: list[frog_ast.ASTNode] = []

    def result(self) -> list[frog_ast.ASTNode]:
        return self.nodes

    def leave_ast_node(self, node: frog_ast.ASTNode) -> None:
        self.nodes.append(node)


def _iter_block_nodes(block: frog_ast.Block) -> list[frog_ast.ASTNode]:
    """Return every AST node in *block* (the block and all descendants)."""
    return _BlockNodeCollector().visit(block)


def _condition_literal(cond: frog_ast.Expression, holds: bool) -> tuple[str, bool]:
    """Normalize a known-true/known-false condition to a ``(base, polarity)``
    literal. ``!(X)`` flips the polarity, so ``X`` known-false and ``!(X)``
    known-true both yield ``(str(X), False)``. Used to compare path facts
    against the conjuncts of a guard."""
    base: frog_ast.Expression = cond
    polarity = holds
    while (
        isinstance(base, frog_ast.UnaryOperation)
        and base.operator == frog_ast.UnaryOperators.NOT
    ):
        base = base.expression
        polarity = not polarity
    return (str(base), polarity)


class DeadGuardedAssignmentEliminationTransformer(BlockTransformer):
    """Kills a boolean assignment whose value cannot be observed.

    When a block has the shape::

        ... assignments to v ...
        if (v) { if (G) { return R }; ... }
        return R                       // same R as the inner guarded return

    then on any path where ``G`` holds the result is ``R`` regardless of
    ``v``: if ``v`` is true the inner guard returns ``R``; if ``v`` is false
    the fall-through returns ``R``. So an assignment ``v = E`` reached only
    under path conditions that entail ``G`` is a dead store -- its value is
    replaced by ``false`` (enabling boolean simplification / IfToBoolean).

    This is the backward-dead-store counterpart to the forward guard
    reasoning the other passes do; it arises when a reduction's membership
    rejection (``if (pk == pkS && c notin C) ...``) dominates a real-
    verification call that the simulated game performs only on recorded
    ciphertexts.

    Determinism precondition: the kill matches the inner guard ``G`` (by
    normalized string equality) against path facts derived from earlier
    conditions.  If ``G`` contains a non-deterministic call, the path fact
    records ONE evaluation while the inner guard performs a SECOND,
    independent one; string equality wrongly treats them as the same value.
    The kill is declined when ``G`` is non-deterministic.
    """

    def __init__(self, ctx: PipelineContext | None = None) -> None:
        self.ctx = ctx
        # Field names and their read counts across the WHOLE game, populated by
        # ``transform_game``.  Empty when the transformer is driven on a bare
        # block (unit tests): then every name is treated as a method-local and
        # the block-scoped read count applies.
        self._field_names: set[str] = set()
        self._field_read_counts: dict[str, int] = {}

    def transform_game(self, game: frog_ast.Game) -> frog_ast.Game:
        self._field_names = {f.name for f in game.fields}
        # A field persists across oracle calls, so a read of it in ANY method
        # observes the value.  Count reads of each field over every method
        # block (F-099): a field whose value is read in a sibling oracle is not
        # dead even though the block-scoped count over one method is 1.
        self._field_read_counts = {
            name: sum(self._read_count(m.block, name) for m in game.methods)
            for name in self._field_names
        }
        new_game = copy.copy(game)
        new_game.methods = [self.transform(m) for m in game.methods]
        return new_game

    def _transform_block_wrapper(self, block: frog_ast.Block) -> frog_ast.Block:
        for index, statement in enumerate(block.statements):
            use = self._match_guarded_use(statement, block.statements[index + 1 :])
            if use is None:
                continue
            v_name, guard = use
            # Determinism precondition: the kill compares the inner guard
            # against earlier path facts by normalized string equality. A
            # non-deterministic guard re-evaluates independently of the path
            # fact, so the entailment does not hold -- decline the kill.
            if self._guard_is_nondeterministic(guard):
                continue
            # Soundness: the assignment's value may only be killed if `v` is
            # read solely by the matched `if (v)` guard. Any other read of `v`
            # would observe the rewritten `false` value. Count reads (variable
            # occurrences that are not an assignment target); exactly one --
            # the guard condition -- is required. A FIELD additionally persists
            # across oracle calls (F-099), so:
            #   - its value may be read in a sibling/later oracle -> the read
            #     count must span the whole game (not just this block); and
            #   - a guarded/conditional assignment leaves the field carrying its
            #     previous-call value into the guard read, so the kill is sound
            #     only if the field is UNCONDITIONALLY assigned before the guard
            #     in this call (definite assignment overwrites any stale value).
            if v_name in self._field_names:
                if self._field_read_counts.get(v_name, 0) != 1:
                    continue
                prefix_stmts = block.statements[:index]
                if not any(
                    isinstance(s, frog_ast.Assignment)
                    and isinstance(s.var, frog_ast.Variable)
                    and s.var.name == v_name
                    for s in prefix_stmts
                ):
                    continue
            elif self._read_count(block, v_name) != 1:
                continue
            # Soundness (F-098): the kill replaces `v = E` (sitting under path
            # condition P) with `v = false`, justified by "P entails the inner
            # guard G, and under G the output is R regardless of v".  That
            # entailment compares G by string equality against earlier path
            # facts, treating them as timeless.  It only holds if every variable
            # in G has the SAME value at the assignment site and at the `if (v)`
            # use site.  If a variable in G is reassigned anywhere in the prefix
            # (e.g. `y = y + 1;` between `if (y==1){ v=c; }` and `if (v){ if
            # (y==1) ... }`), the path fact is stale and the entailment fails --
            # decline.
            prefix = list(block.statements[:index])
            guard_vars = referenced_variable_names(guard)
            if reassigns_or_rebinds(guard_vars, frog_ast.Block(prefix)):
                if self.ctx is not None:
                    self.ctx.near_misses.append(
                        NearMiss(
                            transform_name="Dead Guarded Assignment Elimination",
                            reason=(
                                "Dead-store kill declined: a variable in the "
                                "dominating guard is reassigned before the use, "
                                "so the earlier path fact is stale and no longer "
                                "entails the guard at the use site"
                            ),
                            location=None,
                            suggestion=None,
                            variable=v_name,
                            method=None,
                        )
                    )
                continue
            guard_lits = [
                _condition_literal(g, True) for g in _flatten_top_level_and(guard)
            ]
            new_prefix = [self._kill(s, v_name, guard_lits, []) for s in prefix]
            if new_prefix != prefix:
                return self.transform_block(
                    frog_ast.Block(new_prefix + list(block.statements[index:]))
                )
        return block

    def _guard_is_nondeterministic(self, guard: frog_ast.Expression) -> bool:
        namespace = self.ctx.proof_namespace if self.ctx else {}
        let_types = self.ctx.proof_let_types if self.ctx else None
        if has_nondeterministic_call(guard, namespace, let_types):
            if self.ctx is not None:
                self.ctx.near_misses.append(
                    NearMiss(
                        transform_name="Dead Guarded Assignment Elimination",
                        reason=(
                            "Dead-store kill declined: the dominating guard "
                            "contains a non-deterministic call, so the path "
                            "fact from an earlier evaluation does not entail "
                            "the guard's independent re-evaluation"
                        ),
                        location=None,
                        suggestion=None,
                        variable=str(guard),
                        method=None,
                    )
                )
            return True
        return False

    @staticmethod
    def _read_count(block: frog_ast.Block, name: str) -> int:
        """Number of read occurrences of *name* (Variable nodes that are not
        the assignment/sample target)."""
        total = 0
        writes = 0
        for node in _iter_block_nodes(block):
            if isinstance(node, frog_ast.Variable) and node.name == name:
                total += 1
            if (
                isinstance(
                    node,
                    (frog_ast.Assignment, frog_ast.Sample, frog_ast.UniqueSample),
                )
                and isinstance(node.var, frog_ast.Variable)
                and node.var.name == name
            ):
                writes += 1
        return total - writes

    @staticmethod
    def _match_guarded_use(
        statement: frog_ast.Statement,
        rest: Sequence[frog_ast.Statement],
    ) -> tuple[str, frog_ast.Expression] | None:
        if (
            not isinstance(statement, frog_ast.IfStatement)
            or statement.has_else_block()
            or len(statement.conditions) != 1
        ):
            return None
        guard_var = statement.conditions[0]
        if not isinstance(guard_var, frog_ast.Variable):
            return None
        body = statement.blocks[0]
        if not body.statements:
            return None
        inner = body.statements[0]
        if (
            not isinstance(inner, frog_ast.IfStatement)
            or inner.has_else_block()
            or len(inner.conditions) != 1
            or len(inner.blocks[0].statements) != 1
        ):
            return None
        inner_return = inner.blocks[0].statements[0]
        if not isinstance(inner_return, frog_ast.ReturnStatement):
            return None
        # The fall-through must be exactly `return R` with the same R.
        if len(rest) != 1 or not isinstance(rest[0], frog_ast.ReturnStatement):
            return None
        if rest[0].expression != inner_return.expression:
            return None
        return (guard_var.name, inner.conditions[0])

    def _kill(
        self,
        statement: frog_ast.Statement,
        var_name: str,
        guard_lits: list[tuple[str, bool]],
        path: list[tuple[str, bool]],
    ) -> frog_ast.Statement:
        if (
            isinstance(statement, frog_ast.Assignment)
            and isinstance(statement.var, frog_ast.Variable)
            and statement.var.name == var_name
            and not isinstance(statement.value, frog_ast.Boolean)
            and all(lit in path for lit in guard_lits)
        ):
            return frog_ast.Assignment(
                statement.the_type, statement.var, frog_ast.Boolean(False)
            )
        if isinstance(statement, frog_ast.IfStatement):
            new_blocks: list[frog_ast.Block] = []
            for block_index, branch in enumerate(statement.blocks):
                branch_path = list(path)
                if block_index < len(statement.conditions):
                    for prior in range(block_index):
                        branch_path.append(
                            _condition_literal(statement.conditions[prior], False)
                        )
                    branch_path.append(
                        _condition_literal(statement.conditions[block_index], True)
                    )
                else:
                    for cond in statement.conditions:
                        branch_path.append(_condition_literal(cond, False))
                new_blocks.append(
                    frog_ast.Block(
                        [
                            self._kill(s, var_name, guard_lits, branch_path)
                            for s in branch.statements
                        ]
                    )
                )
            return frog_ast.IfStatement(list(statement.conditions), new_blocks)
        return statement


# ---------------------------------------------------------------------------
# TransformPass wrappers
# ---------------------------------------------------------------------------


class IfConditionAliasSubstitution(TransformPass):
    name = "If Condition Alias Substitution"

    def apply(self, game: frog_ast.Game, ctx: PipelineContext) -> frog_ast.Game:
        return IfConditionAliasSubstitutionTransformer(
            proof_namespace=ctx.proof_namespace,
            proof_let_types=ctx.proof_let_types,
            coercing=coercing_store_names_for(game, ctx),
            ctx=ctx,
        ).transform(game)


class GuardConditionSimplification(TransformPass):
    name = "Guard Condition Simplification"

    def apply(self, game: frog_ast.Game, ctx: PipelineContext) -> frog_ast.Game:
        return GuardConditionSimplificationTransformer(ctx).transform(game)


class IfToBooleanAssignment(TransformPass):
    name = "If To Boolean Assignment"

    def apply(self, game: frog_ast.Game, ctx: PipelineContext) -> frog_ast.Game:
        return IfToBooleanAssignmentTransformer(ctx).transform(game)


class RedundantConditionalReturn(TransformPass):
    name = "Redundant Conditional Return"

    def apply(self, game: frog_ast.Game, ctx: PipelineContext) -> frog_ast.Game:
        return RedundantConditionalReturnTransformer(ctx).transform(game)


class AbsorbRedundantEarlyReturn(TransformPass):
    name = "Absorb Redundant Early Return"

    def apply(self, game: frog_ast.Game, ctx: PipelineContext) -> frog_ast.Game:
        return AbsorbRedundantEarlyReturnTransformer(ctx).transform(game)


class FactorCommonGuard(TransformPass):
    name = "Factor Common Guard"

    def apply(self, game: frog_ast.Game, ctx: PipelineContext) -> frog_ast.Game:
        return FactorCommonGuardTransformer(ctx).transform(game)


class MergeNestedGuard(TransformPass):
    name = "Merge Nested Guard"

    def apply(self, game: frog_ast.Game, ctx: PipelineContext) -> frog_ast.Game:
        return MergeNestedGuardTransformer(ctx).transform(game)


class DeadGuardedAssignmentElimination(TransformPass):
    name = "Dead Guarded Assignment Elimination"

    def apply(self, game: frog_ast.Game, ctx: PipelineContext) -> frog_ast.Game:
        return DeadGuardedAssignmentEliminationTransformer(ctx).transform(game)


class IfFalseReturnToConjunction(TransformPass):
    name = "If False Return To Conjunction"

    def apply(self, game: frog_ast.Game, ctx: PipelineContext) -> frog_ast.Game:
        return IfFalseReturnToConjunctionTransformer(ctx).transform(game)


class GuardedTrueReturnToCondition(TransformPass):
    name = "Guarded True Return To Condition"

    def apply(self, game: frog_ast.Game, ctx: PipelineContext) -> frog_ast.Game:
        return GuardedTrueReturnToConditionTransformer(ctx).transform(game)


class FoldEquivalentReturnBranch(TransformPass):
    name = "Fold Equivalent Return Branch"

    def apply(self, game: frog_ast.Game, ctx: PipelineContext) -> frog_ast.Game:
        return FoldEquivalentReturnBranchTransformer(ctx, game).transform(game)


class FoldLiteralConditions(TransformPass):
    name = "Fold Literal Conditions"

    def apply(self, game: frog_ast.Game, ctx: PipelineContext) -> frog_ast.Game:
        return FoldLiteralConditionsTransformer(ctx).transform(game)


class EmptyCollectionField(TransformPass):
    """A collection field nothing writes is empty: ``e in F`` is ``false``
    and ``|F|`` is ``0``.

    A ``Set`` or ``Map`` field declared without an initializer starts empty
    (FROGLANG_REFERENCE.md section 6.9). The pass folds a field ``F`` only
    if, after folding, no occurrence of ``F`` is left anywhere in the game.
    So every occurrence was ``e in F`` or ``|F|``: nothing assigns, samples
    into, accumulates into (``<-uniq[F]``), iterates over, copies or passes
    ``F``, and ``F`` is empty at every point of every run. A field whose
    name a game parameter, ``let:`` name, method parameter, loop binder,
    local declaration or scheme field could also mean is never folded (see
    :func:`_collection_field_candidates`), nor is an ``e in F`` whose ``e``
    makes a call (then ``F`` keeps an occurrence).

    Typical source: a reduction that never forwards a challenger's
    ``Corrupt`` oracle leaves the challenger's corruption set ``C`` with
    only its membership tests.
    """

    name = "Empty Collection Field"

    def apply(self, game: frog_ast.Game, ctx: PipelineContext) -> frog_ast.Game:
        fields = _collection_field_candidates(game, ctx)
        self._note_scheme_field_collisions(game, ctx)
        while fields:
            transformer = EmptyCollectionFieldTransformer(fields)
            new_game = transformer.transform(game)
            survivors = fields & {
                node.name
                for node in _walk_nodes(new_game)
                if isinstance(node, frog_ast.Variable)
            }
            if not survivors:
                return new_game
            for name in sorted(survivors):
                if _writes_name(game, name):
                    continue
                ctx.near_misses.append(
                    NearMiss(
                        transform_name=self.name,
                        reason=(
                            f"field '{name}' is never written, so it is always"
                            " empty, but it was not folded: "
                            + transformer.blocked.get(
                                name,
                                f"'{name}' is used other than in"
                                f" 'e in {name}' or '|{name}|'",
                            )
                        ),
                        location=None,
                        suggestion=(
                            f"Use '{name}' only in membership tests"
                            f" 'e in {name}' whose element makes no call, or"
                            f" as '|{name}|'"
                        ),
                        variable=name,
                        method=None,
                    )
                )
            fields = fields - survivors
        return game

    def _note_scheme_field_collisions(
        self, game: frog_ast.Game, ctx: PipelineContext
    ) -> None:
        """A near miss for each unwritten collection field skipped only
        because a scheme in the proof has a field of the same name."""
        scheme_fields = _scheme_field_names(ctx)
        for field in game.fields:
            if (
                field.name in scheme_fields
                and field.value is None
                and isinstance(field.type, (frog_ast.SetType, frog_ast.MapType))
                and not _writes_name(game, field.name)
            ):
                ctx.near_misses.append(
                    NearMiss(
                        transform_name=self.name,
                        reason=(
                            f"field '{field.name}' is never written, but a scheme"
                            " in the proof has a field of the same name, which"
                            " an inlined scheme method could mean"
                        ),
                        location=field.origin,
                        suggestion=(
                            f"Rename the game field '{field.name}' so it shares"
                            " no name with a scheme field"
                        ),
                        variable=field.name,
                        method=None,
                    )
                )


class BranchElimination(TransformPass):
    name = "Branch Elimination"

    def apply(self, game: frog_ast.Game, ctx: PipelineContext) -> frog_ast.Game:
        return BranchEliminiationTransformer(ctx).transform(game)


class UniqExclusionBranchElimination(TransformPass):
    name = "Uniq Exclusion Branch Elimination"

    def apply(self, game: frog_ast.Game, ctx: PipelineContext) -> frog_ast.Game:
        return UniqExclusionBranchEliminationTransformer(ctx).transform(game)


class ElseUnwrap(TransformPass):
    name = "Else Unwrap"

    def apply(self, game: frog_ast.Game, ctx: PipelineContext) -> frog_ast.Game:
        return ElseUnwrapTransformer().transform(game)


class SimplifyReturn(TransformPass):
    name = "Simplify Returns"

    def apply(self, game: frog_ast.Game, ctx: PipelineContext) -> frog_ast.Game:
        return SimplifyReturnTransformer().transform(game)


class SimplifyIf(TransformPass):
    name = "Simplify Ifs"

    def apply(self, game: frog_ast.Game, ctx: PipelineContext) -> frog_ast.Game:
        game = SimplifyIfTransformer(ctx).transform(game)
        return SimplifyIfTailTransformer(ctx).transform(game)


class FlagSetToAssignment(TransformPass):
    name = "Flag Set To Assignment"

    def apply(self, game: frog_ast.Game, ctx: PipelineContext) -> frog_ast.Game:
        return FlagSetToAssignmentTransformer(ctx).transform(game)


class RemoveEmptyIf(TransformPass):
    name = "Remove Empty If"

    def apply(self, game: frog_ast.Game, ctx: PipelineContext) -> frog_ast.Game:
        return RemoveEmptyIfTransformer(ctx).transform(game)


class SinkDeclarationIntoBranch(TransformPass):
    """``T x = e; ... if (c) { ... x ... }`` -> ``... if (c) { T x = e; ... }``
    when only that branch uses ``x`` and evaluating ``e`` there changes
    nothing (see :class:`SinkDeclarationIntoBranchTransformer`)."""

    name = "Sink Declaration Into Branch"

    def apply(self, game: frog_ast.Game, ctx: PipelineContext) -> frog_ast.Game:
        return SinkDeclarationIntoBranchTransformer(ctx).transform(game)


class RemoveUnreachable(TransformPass):
    name = "Remove unreachable blocks of code"

    def apply(self, game: frog_ast.Game, ctx: PipelineContext) -> frog_ast.Game:
        return RemoveUnreachableTransformer(game, ctx).transform(game)
