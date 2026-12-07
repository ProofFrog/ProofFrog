"""Sampling-related passes: splice, merge/split uniform, product samples.

These passes normalize how uniform random sampling is represented, ensuring
that equivalent sampling patterns (split, merged, or spliced) converge to the
same canonical form.
"""

from __future__ import annotations

import copy
import functools
from typing import Optional, cast

from sympy import Symbol, simplify as sympy_simplify

from .. import dependencies
from .. import frog_ast
from ..visitors import (
    Transformer,
    BlockTransformer,
    NameTypeMap,
    SearchVisitor,
    ReplaceTransformer,
    VariableCollectionVisitor,
    FrogToSympyVisitor,
    referenced_variable_names,
    reassigns_or_rebinds,
    lvalue_base_name,
    build_method_type_map,
    expression_type,
    with_proof_let_types,
)
from .symbolic import sympy_to_expression
from ._base import (
    TransformPass,
    PipelineContext,
    NearMiss,
    fresh_name,
    game_names,
    has_nondeterministic_call,
    may_return_before,
)

# ---------------------------------------------------------------------------
# Transformer classes (moved from visitors.py)
# ---------------------------------------------------------------------------


def _concat_operands_in_order(
    node: frog_ast.Expression,
) -> list[frog_ast.Variable]:
    """Flatten an ``||`` concatenation into its leaf operands, left-to-right,
    preserving duplicates.

    Unlike ``VariableCollectionVisitor`` (which deduplicates and is order-blind),
    this returns the operands in the exact positional order they concatenate in,
    with repeats kept -- required for SimplifySplice's positional offset mapping
    to be sound (F-065). Callers guarantee every leaf is a ``Variable`` via an
    ``is_all_concatenated`` check before calling.
    """
    if (
        isinstance(node, frog_ast.BinaryOperation)
        and node.operator is frog_ast.BinaryOperators.OR
    ):
        return _concat_operands_in_order(
            node.left_expression
        ) + _concat_operands_in_order(node.right_expression)
    assert isinstance(node, frog_ast.Variable)
    return [node]


class SimplifySpliceTransformer(BlockTransformer):
    """Replaces slice accesses on a concatenated variable with the originals.

    When a variable is assigned as a concatenation of other variables
    (e.g., ``z = x || y``), subsequent slices that correspond to the
    original components are replaced with direct references to those
    component variables.

    Example::

        z = x || y;
        return z[0 : len1];
      becomes:
        z = x || y;
        return x;
    """

    def __init__(self, variables: dict[str, Symbol | frog_ast.Expression]) -> None:
        self.variables = variables

    def _transform_block_wrapper(self, block: frog_ast.Block) -> frog_ast.Block:
        def is_all_concatenated(node: frog_ast.ASTNode) -> bool:
            if isinstance(node, frog_ast.Variable):
                return True
            if not isinstance(node, frog_ast.BinaryOperation):
                return False
            if node.operator is not frog_ast.BinaryOperators.OR:
                return False

            return is_all_concatenated(node.left_expression) and is_all_concatenated(
                node.right_expression
            )

        for index, statement in enumerate(block.statements):
            if not isinstance(statement, frog_ast.Assignment):
                continue
            if not isinstance(statement.var, frog_ast.Variable):
                continue
            if not isinstance(statement.value, frog_ast.BinaryOperation):
                continue

            if not is_all_concatenated(statement.value):
                continue

            # Get variables all concatenated together, LEFT-TO-RIGHT and WITH
            # DUPLICATES preserved. F-065: VariableCollectionVisitor
            # deduplicates, so `z = a || a || b` collapsed to [a, b]; the
            # positional offsets in Step 2 then mapped the slice at
            # [len_a : len_a+len_b] (physically the SECOND copy of `a`) onto
            # `b`, rewriting `z[len_a : 2*len_a]` to `b` -- a false equivalence
            # when len_a == len_b. Preserving order + duplicates makes each
            # positional slice map to the operand actually occupying that range.
            concatenated_var_names = _concat_operands_in_order(statement.value)

            def find_declaration(variable: str, node: frog_ast.ASTNode) -> bool:
                return (
                    isinstance(node, (frog_ast.Assignment, frog_ast.Sample))
                    and isinstance(node.var, frog_ast.Variable)
                    and node.var.name == variable
                    and isinstance(node.the_type, frog_ast.BitStringType)
                    and node.the_type.parameterization is not None
                )

            # Step 1, find type of variables (to get lengths)

            # The relevant declaration is the one in effect at the concat site:
            # the LAST typed declaration of the component before this statement,
            # not the first match in the whole block. A same-scope
            # redeclaration with a different bit length before the concat would
            # otherwise be missed and the splice would use a stale length
            # (F-067). Visiting the prior statements in reverse makes the first
            # match the most recent declaration.
            prior_reversed = frog_ast.Block(list(reversed(block.statements[:index])))
            lengths: list[Symbol] = []
            for var in concatenated_var_names:
                declaration = SearchVisitor(
                    functools.partial(find_declaration, var.name)
                ).visit(prior_reversed)
                if declaration is None:
                    break
                assert isinstance(declaration, (frog_ast.Assignment, frog_ast.Sample))
                assert isinstance(declaration.the_type, frog_ast.BitStringType)
                assert declaration.the_type.parameterization is not None
                variables_used = VariableCollectionVisitor().visit(
                    declaration.the_type.parameterization
                )
                if len(variables_used) != 1:
                    break
                if variables_used[0].name not in self.variables:
                    break
                lengths.append(
                    FrogToSympyVisitor(self.variables).visit(
                        declaration.the_type.parameterization
                    )
                )

            # We quit because we weren't able to find the length of some variable in our concatenation
            if len(lengths) != len(concatenated_var_names):
                continue

            # Step 2, create slices that map to these vars
            bounds: list[Symbol | int] = [0]
            for length in lengths:
                bounds.append(bounds[-1] + length)
            bound_exprs = [sympy_to_expression(bound, True) for bound in bounds]
            if any(bound is None for bound in bound_exprs):
                continue
            slices = [
                frog_ast.Slice(
                    frog_ast.Variable(statement.var.name),
                    cast(frog_ast.Expression, start),
                    cast(frog_ast.Expression, end),
                )
                for start, end in zip(bound_exprs, bound_exprs[1:])
            ]

            # Step 3, replace, so long as none of the variables are changed

            remaining_block = frog_ast.Block(block.statements[index + 1 :])

            def use_or_reassignment(
                no_touch_vars: list[frog_ast.Variable],
                slices: list[frog_ast.Slice],
                node: frog_ast.ASTNode,
            ) -> bool:
                # A UniqueSample (`x <-uniq[S] T` / `x <- T \ S`) rebinds
                # `x` just like an Assignment/Sample; missing it let a re-bind
                # of the concat result or a component between the concat and
                # its slice go unnoticed, so the slice was rewritten to the
                # stale (pre-rebind) value (F-066).
                return (
                    isinstance(
                        node,
                        (
                            frog_ast.Assignment,
                            frog_ast.Sample,
                            frog_ast.UniqueSample,
                        ),
                    )
                    and (node.var in no_touch_vars)
                ) or node in slices

            made_transformation = False
            while True:
                to_transform = SearchVisitor[
                    frog_ast.Assignment
                    | frog_ast.Sample
                    | frog_ast.UniqueSample
                    | frog_ast.Slice
                ](
                    functools.partial(
                        use_or_reassignment,
                        [statement.var] + concatenated_var_names,
                        slices,
                    )
                ).visit(
                    remaining_block
                )

                if (
                    isinstance(
                        to_transform,
                        (
                            frog_ast.Assignment,
                            frog_ast.Sample,
                            frog_ast.UniqueSample,
                        ),
                    )
                    or to_transform is None
                ):
                    break

                made_transformation = True

                associated_var = concatenated_var_names[slices.index(to_transform)]

                remaining_block = ReplaceTransformer(
                    to_transform, associated_var
                ).transform(remaining_block)
            if not made_transformation:
                continue
            return self.transform_block(
                frog_ast.Block(copy.deepcopy(block.statements[: index + 1]))
                + remaining_block
            )

        return block


class SliceOfInlineConcatTransformer(Transformer):
    """Simplifies ``(a || b)[start:end]`` to ``a`` (or ``b``) when the slice
    bounds match exactly the boundaries of one operand.

    Generalizes ``SimplifySplice`` to the case where the concatenation
    appears INLINE at the slice's argument position (rather than being
    materialized as a named ``z = a || b`` assignment).  This is the
    canonical-form output of inlining a method whose body is
    ``return a || b;`` into a slice context: the inliner substitutes
    the concat directly into the slice without introducing a name, so
    ``SimplifySplice`` (which scans for ``z = a || b`` assignments)
    does not fire.

    Length resolution uses the proof-let / game-field type information
    threaded through ``proof_let_types`` and the surrounding game fields
    visited by ``transform_game``.  For each ``BitString`` operand, the
    parameterization expression is recovered from the type and compared
    structurally against the slice bounds.

    Soundness: identical to ``SimplifySplice`` -- the substitution is the
    standard concat/slice algebraic identity ``(a || b)[0 : |a|] = a``,
    ``(a || b)[|a| : |a| + |b|] = b``.  See
    ``extras/docs/transforms/sampling/SimplifySplice.md`` for the proof
    of the underlying claim.
    """

    def __init__(
        self,
        proof_let_types: NameTypeMap | None = None,
        ctx: PipelineContext | None = None,
    ) -> None:
        self._proof_let_types = proof_let_types
        self._ctx = ctx
        # name → BitString length expression (for fields, parameters,
        # locals visible in the current method scope).
        self._var_lengths: dict[str, frog_ast.Expression] = {}

    def transform_game(self, game: frog_ast.Game) -> frog_ast.Game:
        # Seed with field declarations so field-scoped operands resolve.
        for field in game.fields:
            if isinstance(field.type, frog_ast.BitStringType) and (
                field.type.parameterization is not None
            ):
                self._var_lengths[field.name] = field.type.parameterization
        new_game = copy.deepcopy(game)
        new_game.methods = [self._transform_method(m) for m in new_game.methods]
        return new_game

    def _transform_method(self, method: frog_ast.Method) -> frog_ast.Method:
        # Save / restore so siblings don't see each other's locals.
        saved = dict(self._var_lengths)
        try:
            for param in method.signature.parameters:
                if isinstance(param.type, frog_ast.BitStringType) and (
                    param.type.parameterization is not None
                ):
                    self._var_lengths[param.name] = param.type.parameterization
            # The method body's own declarations are recorded scope-aware by
            # ``transform_block`` as the traversal descends -- a nested
            # redeclaration shadows the outer length only within its own block,
            # and is restored on block exit.  (F-029.)
            return self.transform(method)
        finally:
            self._var_lengths = saved

    @staticmethod
    def _declared_length(
        name_type: frog_ast.Type | None,
    ) -> frog_ast.Expression | None:
        """The ``BitString`` length expression for a declared type, else None."""
        if (
            isinstance(name_type, frog_ast.BitStringType)
            and name_type.parameterization is not None
        ):
            return name_type.parameterization
        return None

    def _record_declaration(self, name: str, name_type: frog_ast.Type | None) -> None:
        """Record (or, when the declared type is not a known-length
        ``BitString``, *shadow-clear*) the length for ``name``.

        Shadow-clearing is the soundness-critical half: a redeclaration of an
        outer ``BitString`` to a non-``BitString`` (or unparameterized) type
        must not leave the outer length in the map, or a slice on the inner
        binding would resolve against the stale outer length."""
        length = self._declared_length(name_type)
        if length is not None:
            self._var_lengths[name] = length
        else:
            self._var_lengths.pop(name, None)

    def transform_block(self, block: frog_ast.Block) -> frog_ast.Block:
        # Scope-aware length tracking: record this block's own declarations
        # (including bare ``VariableDeclaration`` and untyped re-binds, which
        # the previous flat top-level scan missed -- Gaps A and B of F-029),
        # restoring the enclosing scope's lengths on exit.
        saved = dict(self._var_lengths)
        try:
            for stmt in block.statements:
                if isinstance(stmt, frog_ast.VariableDeclaration):
                    self._record_declaration(stmt.name, stmt.type)
                elif (
                    isinstance(
                        stmt,
                        (
                            frog_ast.Assignment,
                            frog_ast.Sample,
                            frog_ast.UniqueSample,
                        ),
                    )
                    and isinstance(stmt.var, frog_ast.Variable)
                    and stmt.the_type is not None
                ):
                    self._record_declaration(stmt.var.name, stmt.the_type)
            return frog_ast.Block(
                [self.transform(statement) for statement in block.statements]
            )
        finally:
            self._var_lengths = saved

    def transform_numeric_for(self, node: frog_ast.NumericFor) -> frog_ast.NumericFor:
        new_start = self.transform(node.start)
        new_end = self.transform(node.end)
        saved = dict(self._var_lengths)
        try:
            # The loop binder is an ``Int`` -- shadow any outer same-named
            # BitString length so a slice on the binder doesn't resolve against
            # the stale outer length.
            self._var_lengths.pop(node.name, None)
            new_block = self.transform(node.block)
        finally:
            self._var_lengths = saved
        return frog_ast.NumericFor(node.name, new_start, new_end, new_block)

    def transform_generic_for(self, node: frog_ast.GenericFor) -> frog_ast.GenericFor:
        new_over = self.transform(node.over)
        saved = dict(self._var_lengths)
        try:
            self._record_declaration(node.var_name, node.var_type)
            new_block = self.transform(node.block)
        finally:
            self._var_lengths = saved
        return frog_ast.GenericFor(node.var_type, node.var_name, new_over, new_block)

    @staticmethod
    def _exprs_equal(a: frog_ast.Expression, b: frog_ast.Expression) -> bool:
        """Structural equality of expressions; safe for compile-time
        constants we care about (Variable, Integer, simple sums)."""
        return a == b

    @classmethod
    def _add(
        cls, a: frog_ast.Expression, b: frog_ast.Expression
    ) -> frog_ast.Expression:
        """Construct ``a + b`` as a BinaryOperation (no constant folding;
        ``SymbolicComputation`` runs elsewhere in the pipeline)."""
        return frog_ast.BinaryOperation(frog_ast.BinaryOperators.ADD, a, b)

    def _operand_length(self, expr: frog_ast.Expression) -> frog_ast.Expression | None:
        """Return the ``BitString`` length expression for *expr* if known,
        else ``None``.  Currently handles ``Variable`` operands and
        slices of known-length variables; recursion through nested
        concats is intentional (a chain of concats has length equal to
        the sum of its components, but we only need single-level
        boundaries here)."""
        if isinstance(expr, frog_ast.Variable):
            return self._var_lengths.get(expr.name)
        if isinstance(expr, frog_ast.Slice):
            # length = end - start
            return frog_ast.BinaryOperation(
                frog_ast.BinaryOperators.SUBTRACT,
                copy.deepcopy(expr.end),
                copy.deepcopy(expr.start),
            )
        return None

    def transform_slice(self, slc: frog_ast.Slice) -> frog_ast.Expression:
        # Recurse into children first.
        new_arr = self.transform(slc.the_array)
        new_start = self.transform(slc.start)
        new_end = self.transform(slc.end)

        if not (
            isinstance(new_arr, frog_ast.BinaryOperation)
            and new_arr.operator is frog_ast.BinaryOperators.OR
        ):
            if (
                new_arr is not slc.the_array
                or new_start is not slc.start
                or new_end is not slc.end
            ):
                return frog_ast.Slice(new_arr, new_start, new_end)
            return slc

        lhs = new_arr.left_expression
        rhs = new_arr.right_expression
        lhs_len = self._operand_length(lhs)
        rhs_len = self._operand_length(rhs)

        # F-030: `(a || b)[..]` -> a (or b) DROPS the other operand. That is
        # sound only when the dropped operand has no observable effect --
        # evaluating a concatenation evaluates both operands, so dropping one
        # that contains a non-deterministic call erases that call. Gate each
        # rewrite on the DROPPED operand being pure. (Previously the pass relied
        # entirely on the external expression-purity + inlining-hoisting
        # invariant; this makes the guard local.)
        def _pure(operand: frog_ast.Expression) -> bool:
            namespace = self._ctx.proof_namespace if self._ctx is not None else {}
            return not has_nondeterministic_call(
                operand, namespace, self._proof_let_types
            )

        # Case 1: slice covers exactly the lhs (start == 0, end == |lhs|).
        if (
            lhs_len is not None
            and isinstance(new_start, frog_ast.Integer)
            and new_start.num == 0
            and self._exprs_equal(new_end, lhs_len)
            and _pure(rhs)
        ):
            return lhs

        # Case 2: slice covers exactly the rhs (start == |lhs|, end == |lhs|+|rhs|).
        if (
            lhs_len is not None
            and rhs_len is not None
            and self._exprs_equal(new_start, lhs_len)
            and self._exprs_equal(new_end, self._add(lhs_len, rhs_len))
            and _pure(lhs)
        ):
            return rhs

        # Near-miss: bounds are present and the slice argument is a concat,
        # but at least one operand's length is not derivable from the
        # surrounding type information, so we cannot match boundaries.
        if self._ctx is not None and (lhs_len is None or rhs_len is None):
            self._ctx.near_misses.append(
                NearMiss(
                    transform_name="Slice of Inline Concat",
                    reason=(
                        "Slice of inline concat not simplified: operand "
                        "length not derivable from surrounding "
                        "BitString<...> type information"
                    ),
                    location=None,
                    suggestion=None,
                    variable=None,
                    method=None,
                )
            )

        if (
            new_arr is not slc.the_array
            or new_start is not slc.start
            or new_end is not slc.end
        ):
            return frog_ast.Slice(new_arr, new_start, new_end)
        return slc


class SliceOfInlineConcat(TransformPass):
    name = "Slice of Inline Concat"

    def apply(self, game: frog_ast.Game, ctx: PipelineContext) -> frog_ast.Game:
        return SliceOfInlineConcatTransformer(
            proof_let_types=ctx.proof_let_types,
            ctx=ctx,
        ).transform(game)


class MergeUniformSamplesTransformer(BlockTransformer):
    """Merges independent uniform BitString samples that are concatenated.

    Transforms:
        BitString<len1> x <- BitString<len1>;
        BitString<len2> y <- BitString<len2>;
        return x || y;
    Into:
        BitString<len1 + len2> x <- BitString<len1 + len2>;
        return x;

    This captures the mathematical fact that concatenating independent
    uniform random bitstrings produces a uniform random bitstring of the
    combined length.
    """

    def __init__(
        self,
        variables: dict[str, Symbol | frog_ast.Expression],
        ctx: PipelineContext | None = None,
    ) -> None:
        self.variables = variables
        self.ctx = ctx

    @staticmethod
    def _flatten_concat(
        node: frog_ast.Expression,
    ) -> list[frog_ast.Variable] | None:
        """Flatten a tree of || operations into a list of leaf variables."""
        if isinstance(node, frog_ast.Variable):
            return [node]
        if (
            isinstance(node, frog_ast.BinaryOperation)
            and node.operator is frog_ast.BinaryOperators.OR
        ):
            left = MergeUniformSamplesTransformer._flatten_concat(node.left_expression)
            right = MergeUniformSamplesTransformer._flatten_concat(
                node.right_expression
            )
            if left is not None and right is not None:
                return left + right
        return None

    def _transform_block_wrapper(self, block: frog_ast.Block) -> frog_ast.Block:
        for index, statement in enumerate(block.statements):
            # Find concatenation expressions in returns or assignments
            concat_expr: frog_ast.Expression | None = None
            if isinstance(statement, frog_ast.ReturnStatement):
                concat_expr = statement.expression
            elif (
                isinstance(statement, frog_ast.Assignment)
                and statement.the_type is not None
            ):
                concat_expr = statement.value
            else:
                continue

            if not isinstance(concat_expr, frog_ast.BinaryOperation):
                continue
            if concat_expr.operator is not frog_ast.BinaryOperators.OR:
                continue

            # Flatten the concatenation tree to get leaf variables
            leaf_vars = self._flatten_concat(concat_expr)
            if leaf_vars is None or len(leaf_vars) < 2:
                continue

            # All leaf variables must be distinct (independent samples)
            leaf_names = [v.name for v in leaf_vars]
            if len(leaf_names) != len(set(leaf_names)):
                continue

            # For each leaf variable, find its Sample declaration
            sample_indices: list[int] = []
            lengths: list[Symbol | int] = []
            all_valid = True

            for var in leaf_vars:
                found = False
                for si in range(index):
                    s = block.statements[si]
                    if not (
                        isinstance(s, frog_ast.Sample)
                        and isinstance(s.var, frog_ast.Variable)
                        and s.var.name == var.name
                        and isinstance(s.the_type, frog_ast.BitStringType)
                        and s.the_type.parameterization is not None
                        and isinstance(s.sampled_from, frog_ast.BitStringType)
                        and s.sampled_from.parameterization is not None
                    ):
                        continue

                    # Verify uniform sampling: type param == sampled_from param.
                    # Length names unknown to the engine (e.g. a mutable game
                    # field, not a let constant) make ``FrogToSympyVisitor``
                    # raise ``KeyError``; treat that as "cannot verify" and
                    # decline rather than crash.
                    try:
                        type_len = FrogToSympyVisitor(self.variables).visit(
                            s.the_type.parameterization
                        )
                        sample_len = FrogToSympyVisitor(self.variables).visit(
                            s.sampled_from.parameterization
                        )
                    except KeyError:
                        all_valid = False
                        break
                    if type_len is None or sample_len is None or type_len != sample_len:
                        all_valid = False
                        break

                    sample_indices.append(si)
                    lengths.append(type_len)
                    found = True
                    break

                if not found or not all_valid:
                    all_valid = False
                    break

            if not all_valid:
                continue

            # Check each variable is used only in the concatenation
            all_single_use = True
            sample_index_set = set(sample_indices)
            for vi, var in enumerate(leaf_vars):

                def uses_var(name: str, node: frog_ast.ASTNode) -> bool:
                    return isinstance(node, frog_ast.Variable) and node.name == name

                # Check all statements except the sample declaration and
                # the concatenation statement itself
                other_stmts = [
                    s
                    for si, s in enumerate(block.statements)
                    if si not in (sample_indices[vi], index)
                ]
                other_block = frog_ast.Block(other_stmts)
                if (
                    SearchVisitor(functools.partial(uses_var, var.name)).visit(
                        other_block
                    )
                    is not None
                ):
                    all_single_use = False
                    break

            if not all_single_use:
                if self.ctx is not None and len(leaf_vars) >= 2:
                    self.ctx.near_misses.append(
                        NearMiss(
                            transform_name="Merge Uniform Samples",
                            reason=(
                                f"Samples '{leaf_vars[0].name}' and "
                                f"'{leaf_vars[1].name}' not merged: not "
                                f"used exclusively via concatenation"
                            ),
                            location=None,
                            suggestion=None,
                            variable=leaf_vars[0].name,
                            method=None,
                        )
                    )
                continue

            # RC5 domain-invariance: the merge re-anchors every component sample
            # at the concatenation position. If any statement between a
            # component's original sample and that position writes a name in the
            # component's sampled type parameterization (e.g. a length symbol
            # ``n`` for ``BitString<n>``, possibly a method-local shadowing a
            # let Int), the component's sampling domain would change, so the
            # merge is unsound. Decline.
            domain_safe = True
            for vi, var in enumerate(leaf_vars):
                sample_stmt = block.statements[sample_indices[vi]]
                assert isinstance(sample_stmt, frog_ast.Sample)
                if not _domain_invariant_between(
                    sample_stmt, sample_indices[vi] + 1, index, block
                ):
                    domain_safe = False
                    if self.ctx is not None:
                        self.ctx.near_misses.append(
                            NearMiss(
                                transform_name="Merge Uniform Samples",
                                reason=(
                                    f"Samples not merged: a name in the "
                                    f"sampled type of '{var.name}' is written "
                                    f"between its sample and the concatenation, "
                                    f"which would change its sampling domain"
                                ),
                                location=None,
                                suggestion=None,
                                variable=var.name,
                                method=None,
                            )
                        )
                    break
            if not domain_safe:
                continue

            # Compute combined length
            combined_length = sum(lengths[1:], lengths[0])
            combined_length_expr = sympy_to_expression(combined_length, True)
            if combined_length_expr is None:
                continue
            combined_type = frog_ast.BitStringType(combined_length_expr)
            # Build new block
            new_var = frog_ast.Variable(leaf_vars[0].name)
            new_sample = frog_ast.Sample(
                combined_type,
                new_var,
                cast(
                    frog_ast.Expression,
                    frog_ast.BitStringType(copy.deepcopy(combined_length_expr)),
                ),
            )

            new_statements: list[frog_ast.Statement] = []
            for si, s in enumerate(block.statements):
                if si in sample_index_set:
                    continue  # Remove individual samples
                if si == index:
                    # Insert merged sample, then the statement with concat replaced
                    new_statements.append(new_sample)
                    if isinstance(statement, frog_ast.ReturnStatement):
                        new_statements.append(
                            frog_ast.ReturnStatement(copy.deepcopy(new_var))
                        )
                    elif isinstance(statement, frog_ast.Assignment):
                        new_statements.append(
                            frog_ast.Assignment(
                                statement.the_type,
                                copy.deepcopy(statement.var),
                                copy.deepcopy(new_var),
                            )
                        )
                else:
                    new_statements.append(s)

            return self.transform_block(frog_ast.Block(new_statements))

        return block


class MergeProductSamplesTransformer(BlockTransformer):
    """Merges independent uniform samples combined into a tuple into a single
    product-type sample.

    Transforms:
        A a <- A;
        B b <- B;
        return [a, b];
    Into:
        A * B a <- A * B;
        return a;

    This captures the mathematical fact that sampling each component of a
    product type independently and combining them is equivalent to sampling
    the product type jointly.
    """

    def __init__(self, ctx: PipelineContext | None = None) -> None:
        self.ctx = ctx

    def _transform_block_wrapper(self, block: frog_ast.Block) -> frog_ast.Block:
        for index, statement in enumerate(block.statements):
            # Find tuple expressions in return statements only.
            # We do not merge in assignments because the assigned variable
            # may be accessed via element indices (e.g. k[0], k[1]), which
            # would prevent other simplifications like XOR simplification.
            if not isinstance(statement, frog_ast.ReturnStatement):
                continue
            tuple_expr = statement.expression

            if not isinstance(tuple_expr, frog_ast.Tuple):
                continue
            if len(tuple_expr.values) < 2:
                continue

            # Each element must be a distinct variable
            leaf_vars: list[frog_ast.Variable] = []
            all_vars = True
            for val in tuple_expr.values:
                if not isinstance(val, frog_ast.Variable):
                    all_vars = False
                    break
                leaf_vars.append(val)
            if not all_vars:
                continue

            leaf_names = [v.name for v in leaf_vars]
            if len(leaf_names) != len(set(leaf_names)):
                continue

            # For each leaf variable, find its Sample declaration
            sample_indices: list[int] = []
            component_types: list[frog_ast.Type] = []
            all_valid = True

            for var in leaf_vars:
                found = False
                for si in range(index):
                    s = block.statements[si]
                    if not (
                        isinstance(s, frog_ast.Sample)
                        and isinstance(s.var, frog_ast.Variable)
                        and s.var.name == var.name
                        and s.the_type is not None
                        and isinstance(s.the_type, frog_ast.Type)
                    ):
                        continue

                    # Verify uniform sampling: declared type == sampled-from type
                    if s.the_type != s.sampled_from:
                        all_valid = False
                        break

                    sample_indices.append(si)
                    component_types.append(s.the_type)
                    found = True
                    break

                if not found or not all_valid:
                    all_valid = False
                    break

            if not all_valid:
                continue

            # Check each variable is used only in the tuple
            all_single_use = True
            for vi, var in enumerate(leaf_vars):

                def uses_var(name: str, node: frog_ast.ASTNode) -> bool:
                    return isinstance(node, frog_ast.Variable) and node.name == name

                other_stmts = [
                    s
                    for si, s in enumerate(block.statements)
                    if si not in (sample_indices[vi], index)
                ]
                other_block = frog_ast.Block(other_stmts)
                if (
                    SearchVisitor(functools.partial(uses_var, var.name)).visit(
                        other_block
                    )
                    is not None
                ):
                    all_single_use = False
                    break

            if not all_single_use:
                continue

            # RC5 domain-invariance: each component sample is deleted and the
            # combined product sample is re-anchored at the return site. If any
            # statement between a component's original sample and the return
            # writes a name in that component's sampled type parameterization
            # (e.g. ``n`` in ``BitString<n>`` mutated by ``n = 8;``), the
            # component's sampling domain would change, so the merge is unsound.
            # Decline.
            domain_safe = True
            for vi, var in enumerate(leaf_vars):
                sample_stmt = block.statements[sample_indices[vi]]
                assert isinstance(sample_stmt, frog_ast.Sample)
                if not _domain_invariant_between(
                    sample_stmt, sample_indices[vi] + 1, index, block
                ):
                    domain_safe = False
                    if self.ctx is not None:
                        self.ctx.near_misses.append(
                            NearMiss(
                                transform_name="Merge Product Samples",
                                reason=(
                                    f"Samples not merged: a name in the "
                                    f"sampled type of '{var.name}' is written "
                                    f"between its sample and the return, which "
                                    f"would change its sampling domain"
                                ),
                                location=None,
                                suggestion=None,
                                variable=var.name,
                                method=None,
                            )
                        )
                    break
            if not domain_safe:
                continue

            product_type: frog_ast.Type = frog_ast.ProductType(
                [copy.deepcopy(t) for t in component_types]
            )

            new_var = frog_ast.Variable(leaf_vars[0].name)
            new_sample = frog_ast.Sample(
                product_type,
                new_var,
                frog_ast.Tuple(
                    [
                        cast(frog_ast.Expression, copy.deepcopy(t))
                        for t in component_types
                    ]
                ),
            )

            # Build new block
            sample_index_set = set(sample_indices)
            new_statements: list[frog_ast.Statement] = []
            for si, s in enumerate(block.statements):
                if si in sample_index_set:
                    continue  # Remove individual samples
                if si == index:
                    new_statements.append(new_sample)
                    new_statements.append(
                        frog_ast.ReturnStatement(copy.deepcopy(new_var))
                    )
                else:
                    new_statements.append(s)

            return self.transform_block(frog_ast.Block(new_statements))

        return block


class _SliceReplacer(Transformer):
    """Replaces Slice nodes of a specific variable with new variables,
    matching by sympy-resolved bounds rather than object identity."""

    def __init__(
        self,
        var_name: str,
        bound_to_var: list[tuple[Symbol | int, Symbol | int, frog_ast.Variable]],
        variables: dict[str, Symbol | frog_ast.Expression],
    ) -> None:
        self.var_name = var_name
        self.bound_to_var = bound_to_var
        self.variables = variables

    def transform_slice(self, node: frog_ast.Slice) -> frog_ast.ASTNode:
        # Default: recurse into children (the_array, start, end) so nested
        # slices of the target variable are still found.  Returning ``None``
        # here would propagate as the new value via Transformer.transform's
        # specific-method dispatch and corrupt the AST.
        def _fallthrough() -> frog_ast.ASTNode:
            new_array = self.transform(node.the_array)
            new_start = self.transform(node.start)
            new_end = self.transform(node.end)
            if (
                new_array is node.the_array
                and new_start is node.start
                and new_end is node.end
            ):
                return node
            return frog_ast.Slice(new_array, new_start, new_end)

        if not (
            isinstance(node.the_array, frog_ast.Variable)
            and node.the_array.name == self.var_name
        ):
            return _fallthrough()
        start = FrogToSympyVisitor(self.variables).visit(node.start)
        end = FrogToSympyVisitor(self.variables).visit(node.end)
        if start is None or end is None:
            return _fallthrough()
        for b_start, b_end, new_var in self.bound_to_var:
            if (
                sympy_simplify(start - b_start) == 0
                and sympy_simplify(end - b_end) == 0
            ):
                return copy.deepcopy(new_var)
        return _fallthrough()


def _collect_block_names(block: frog_ast.Block) -> set[str]:
    """Collect every variable/binder name appearing anywhere in *block*.

    This is a deliberately conservative superset used as a fresh-name
    avoid-set: it includes all ``Variable`` references plus the binder
    targets that do not surface as ``Variable`` nodes (``VariableDeclaration``,
    loop binders, and ``DestructuringBinding`` targets). Minting against this
    set guarantees a newly introduced name cannot capture or be captured by
    any existing binding in scope (F-034)."""
    names: set[str] = set()

    def _visit(node: frog_ast.ASTNode) -> bool:
        if isinstance(node, frog_ast.Variable):
            names.add(node.name)
        elif isinstance(node, frog_ast.VariableDeclaration):
            names.add(node.name)
        elif isinstance(node, frog_ast.NumericFor):
            names.add(node.name)
        elif isinstance(node, frog_ast.GenericFor):
            names.add(node.var_name)
        elif isinstance(node, frog_ast.DestructuringBinding):
            names.update(node.names)
        return False

    SearchVisitor(_visit).visit(block)
    return names


def _fresh_split_name(prefix: str, index: int, avoid: set[str]) -> str:
    """Mint ``{prefix}_{index}`` but bump the index until the name is not in
    *avoid*, so the minted split-piece name is genuinely fresh in scope
    (F-034). The split keeps firing; only the suffix changes on collision."""
    i = index
    candidate = f"{prefix}_{i}"
    while candidate in avoid:
        i += 1
        candidate = f"{prefix}_{i}"
    return candidate


def _block_redeclares_name(block: frog_ast.Block, name: str, except_idx: int) -> bool:
    """True if *name* is declared/bound at any top-level statement of *block*
    other than *except_idx*.

    F-035: ``_SliceReplacer`` rewrites slices of *name* across the WHOLE block
    by name + bound match, but the sound rewrite must only touch the binding
    produced by the sample at ``except_idx``. A same-scope redeclaration of
    *name* (a typed sample/assignment/declaration, or a destructuring target)
    introduces a DIFFERENT binding whose slices would be wrongly rewritten to
    the split pieces. Declining only on this actual redeclaration hazard keeps
    the common single-declaration case firing."""
    for idx, stmt in enumerate(block.statements):
        if idx == except_idx:
            continue
        if (
            isinstance(
                stmt,
                (frog_ast.Sample, frog_ast.Assignment, frog_ast.UniqueSample),
            )
            and stmt.the_type is not None
            and isinstance(stmt.var, frog_ast.Variable)
            and stmt.var.name == name
        ):
            return True
        if isinstance(stmt, frog_ast.VariableDeclaration) and stmt.name == name:
            return True
        if isinstance(stmt, frog_ast.DestructuringBinding) and name in stmt.names:
            return True
    return False


class SplitUniformSampleTransformer(BlockTransformer):
    """Splits a uniform BitString sample accessed only via non-overlapping
    slices into multiple independent samples.

    Transforms:
        BitString<len1 + len2> z <- BitString<len1 + len2>;
        ... z[0 : len1] ... z[len1 : len1 + len2] ...
    Into:
        BitString<len1> z_0 <- BitString<len1>;
        BitString<len2> z_1 <- BitString<len2>;
        ... z_0 ... z_1 ...

    The slices do not need to cover the full range. Unused portions of the
    sample are simply discarded, which is sound because unused random bits
    do not affect the distribution of the used bits.
    """

    def __init__(
        self,
        variables: dict[str, Symbol | frog_ast.Expression],
        ctx: PipelineContext | None = None,
    ) -> None:
        self.variables = variables
        self.ctx = ctx

    @staticmethod
    def _pos(expr: Symbol | int, pos_subs: dict[Symbol, Symbol]) -> Symbol | int:
        """Substitute positive symbol assumptions if expr is symbolic."""
        if pos_subs and hasattr(expr, "subs"):
            return expr.subs(pos_subs)
        return expr

    @staticmethod
    def _nonneg_width_syms(
        slice_bounds: list[tuple[Symbol | int, Symbol | int]],
    ) -> set[str]:
        """Names of symbols provably >= 0 from being (a positive multiple of) a
        slice WIDTH.

        A slice ``z[a:b]`` yields ``BitString<b - a>``, so ``b - a >= 0`` by
        well-formedness. A symbol that is exactly a slice width (or a positive
        integer multiple of one) is therefore nonnegative. This is the sound,
        robust source of positivity for the disjointness test (F-033): a signed
        offset like ``c`` in ``z[n+c : n+c+n]`` is never itself a width (that
        slice's width is ``n``), so ``c`` is not assumed nonnegative and the
        overlap at ``c = -n`` is caught. Using slice widths avoids traversing
        declaration type annotations (which the AST visitors do not descend
        into) and works uniformly for field-access lengths like ``H.lambda``.
        """
        names: set[str] = set()
        for start, end in slice_bounds:
            width = sympy_simplify(end - start)
            if getattr(width, "is_Symbol", False):
                names.add(width.name)  # type: ignore[union-attr]
            elif getattr(width, "is_Mul", False):
                coeff, rest = width.as_coeff_Mul()  # type: ignore[union-attr]
                if coeff.is_positive and getattr(rest, "is_Symbol", False):
                    names.add(rest.name)
        return names

    @staticmethod
    def _check_overlaps(
        slice_bounds: list[tuple[Symbol | int, Symbol | int]],
        pos_subs: dict[Symbol, Symbol],
    ) -> bool:
        """Check if any pair of slices overlap, using positive substitutions."""
        pos = SplitUniformSampleTransformer._pos
        for i, (start_i, end_i) in enumerate(slice_bounds):
            for j in range(i + 1, len(slice_bounds)):
                start_j, end_j = slice_bounds[j]
                # No overlap if end_i <= start_j or end_j <= start_i
                gap_ij = sympy_simplify(pos(start_j, pos_subs) - pos(end_i, pos_subs))
                gap_ji = sympy_simplify(pos(start_i, pos_subs) - pos(end_j, pos_subs))
                if not gap_ij.is_nonnegative and not gap_ji.is_nonnegative:
                    return True
        return False

    def _transform_block_wrapper(self, block: frog_ast.Block) -> frog_ast.Block:
        for sample_idx, statement in enumerate(block.statements):
            if not (
                isinstance(statement, frog_ast.Sample)
                and isinstance(statement.var, frog_ast.Variable)
                and isinstance(statement.the_type, frog_ast.BitStringType)
                and statement.the_type.parameterization is not None
                and isinstance(statement.sampled_from, frog_ast.BitStringType)
                and statement.sampled_from.parameterization is not None
            ):
                continue

            var_name = statement.var.name

            # Check it's uniform sampling. The length expressions may reference
            # names not known to the engine (e.g. a mutable game field ``n`` in
            # ``BitString<n>`` that is not a let constant); ``FrogToSympyVisitor``
            # raises ``KeyError`` on such names. Treat that as "cannot determine
            # length" and decline rather than crash.
            try:
                total_len = FrogToSympyVisitor(self.variables).visit(
                    statement.the_type.parameterization
                )
                sample_len = FrogToSympyVisitor(self.variables).visit(
                    statement.sampled_from.parameterization
                )
            except KeyError:
                continue
            if total_len is None or sample_len is None or total_len != sample_len:
                continue

            # F-035: the bare-use guard below scans only the post-sample
            # statements, but ``_SliceReplacer`` rewrites slices of ``var_name``
            # across the WHOLE block by name + bound match. A same-scope
            # REDECLARATION of ``var_name`` (before or after this sample)
            # introduces a different binding whose slices would be wrongly
            # rewritten to the split pieces (attack6f). Decline only on this
            # actual redeclaration hazard; the common single-declaration case
            # still fires.
            if _block_redeclares_name(block, var_name, sample_idx):
                if self.ctx is not None:
                    self.ctx.near_misses.append(
                        NearMiss(
                            transform_name="Split Uniform Samples",
                            reason=(
                                f"Sample '{var_name}' not split: the name is "
                                f"redeclared elsewhere in the same block, so a "
                                f"block-wide slice rewrite could capture the "
                                f"wrong binding"
                            ),
                            location=statement.origin,
                            suggestion=None,
                            variable=var_name,
                            method=None,
                        )
                    )
                continue

            # Collect all usages of this variable in the rest of the block
            remaining_stmts = block.statements[sample_idx + 1 :]

            # Find all Slice nodes that reference this variable
            slices: list[frog_ast.Slice] = []

            def collect_slices(
                name: str,
                node: frog_ast.ASTNode,
            ) -> bool:
                return isinstance(node, frog_ast.Slice) and (
                    isinstance(node.the_array, frog_ast.Variable)
                    and node.the_array.name == name
                )

            def is_bare_var_use(
                name: str,
                node: frog_ast.ASTNode,
            ) -> bool:
                """Check if a variable is used outside of a Slice context."""
                return isinstance(node, frog_ast.Variable) and node.name == name

            remaining_block = frog_ast.Block(remaining_stmts)

            # Collect all slices of this variable from the original block.
            # We search, collect (by identity), then replace-in-copy to
            # find the next one, but track the originals for later replacement.
            replaced_block = remaining_block
            while True:
                found_slice = SearchVisitor(
                    functools.partial(collect_slices, var_name)
                ).visit(replaced_block)
                if found_slice is None:
                    break
                assert isinstance(found_slice, frog_ast.Slice)
                slices.append(found_slice)
                # Replace found slice in search copy to find next one
                replaced_block = ReplaceTransformer(
                    found_slice, frog_ast.Variable("__placeholder__")
                ).transform(replaced_block)

            if not slices:
                continue

            # Check there are no bare variable uses (non-slice uses)
            # After replacing all slices, any remaining use of var_name
            # means it's used in a non-slice context
            if (
                SearchVisitor(functools.partial(is_bare_var_use, var_name)).visit(
                    replaced_block
                )
                is not None
            ):
                continue

            # Flow-sensitivity (F-032): the bounds are resolved by NAME to a
            # single sympy symbol, so two textually-identical slices
            # ``z[i : i+4]`` resolve to the same bounds and get deduplicated --
            # but if the index ``i`` is reassigned between them (``i = i + 4``),
            # they denote DIFFERENT, non-overlapping slices at run time, and
            # collapsing them to one fresh piece changes the distribution
            # (``z[0:4] xor z[4:8]`` is uniform, ``z[i] xor z[i]`` is 0).
            # Decline when any variable in a slice's bounds is reassigned in the
            # region the slices span.
            bound_vars: set[str] = set()
            for s in slices:
                bound_vars |= referenced_variable_names(s.start)
                bound_vars |= referenced_variable_names(s.end)
            if bound_vars and reassigns_or_rebinds(bound_vars, remaining_block):
                if self.ctx is not None:
                    self.ctx.near_misses.append(
                        NearMiss(
                            transform_name="Split Uniform Samples",
                            reason=(
                                f"Sample '{var_name}' not split: a slice-bound "
                                f"variable is reassigned between slice uses, so "
                                f"textually-identical slices denote different "
                                f"ranges at run time"
                            ),
                            location=statement.origin,
                            suggestion=None,
                            variable=var_name,
                            method=None,
                        )
                    )
                continue

            # Resolve slice bounds to sympy
            slice_bounds: list[tuple[Symbol | int, Symbol | int]] = []
            all_resolved = True
            for s in slices:
                start = FrogToSympyVisitor(self.variables).visit(s.start)
                end = FrogToSympyVisitor(self.variables).visit(s.end)
                if start is None or end is None:
                    all_resolved = False
                    break
                slice_bounds.append((start, end))

            if not all_resolved:
                continue

            # Deduplicate slices with identical bounds. Multiple occurrences
            # of the same slice (e.g. v[n:2n] used twice) should map to one
            # replacement variable, since non-overlapping slices of a uniform
            # sample are independent.
            unique_bounds: list[tuple[Symbol | int, Symbol | int]] = []
            for sb in slice_bounds:
                if not any(
                    sympy_simplify(sb[0] - ub[0]) == 0
                    and sympy_simplify(sb[1] - ub[1]) == 0
                    for ub in unique_bounds
                ):
                    unique_bounds.append(sb)

            # BitString parameters are always non-negative. Create
            # positive symbol substitutions for sympy sign reasoning.
            all_syms: set[Symbol] = set()
            for sb in unique_bounds:
                for expr in sb:
                    if hasattr(expr, "free_symbols"):
                        all_syms.update(expr.free_symbols)
            # F-036: the sampled length bounds the slices; its symbols (e.g. a
            # BitString<n> length) also need positive assumptions for the
            # in-bounds check below.
            if hasattr(sample_len, "free_symbols"):
                all_syms.update(sample_len.free_symbols)
            pos_subs = {
                s: Symbol(s.name, positive=True) for s in all_syms if not s.is_positive
            }

            # F-036: a slice that reads OUTSIDE the sampled range
            # ``[0, sample_len]`` (`z[4:8]` on BitString<4>) is an undefined
            # out-of-bounds read (SEMANTICS partial-operation convention), NOT
            # an independent uniform sub-sample -- splitting it would fabricate
            # a fresh uniform for undefined bits. Decline only when a slice is
            # PROVABLY out of bounds (`start < 0` or `end > sample_len`); an
            # indeterminate symbolic bound is left to fire (a well-typed slice
            # is in range), matching the pass's existing symbolic tolerance.
            pos = self._pos
            out_of_bounds = False
            for start, end in unique_bounds:
                start_oob = sympy_simplify(pos(start, pos_subs)).is_negative
                end_oob = sympy_simplify(
                    pos(sample_len, pos_subs) - pos(end, pos_subs)
                ).is_negative
                if start_oob or end_oob:
                    out_of_bounds = True
                    break
            if out_of_bounds:
                if self.ctx is not None:
                    self.ctx.near_misses.append(
                        NearMiss(
                            transform_name="Split Uniform Samples",
                            reason=(
                                f"Sample '{var_name}' not split: a slice reads "
                                f"outside the sampled range [0, {sample_len}] "
                                f"(an undefined out-of-bounds read, not an "
                                f"independent uniform sub-sample)"
                            ),
                            location=statement.origin,
                            suggestion=None,
                            variable=var_name,
                            method=None,
                        )
                    )
                continue

            # Check unique slices are non-overlapping. Two slices [a,b) and
            # [c,d) don't overlap if b <= c or d <= a. Gaps are allowed
            # (unused portions are discarded).
            #
            # F-033: the disjointness gap must be provably nonnegative for ALL
            # legal parameter values, and the sign facts well-formedness supplies
            # are that each BitString LENGTH is >= 0 -- including every slice
            # WIDTH (`z[a:b]` yields `BitString<b-a>`). A symbol that is (a
            # positive multiple of) a slice width is therefore nonnegative; a
            # symbol occurring only as an offset (e.g. `c` in `z[n+c:n+c+n]`,
            # whose width is `n`) has unconstrained sign. Assuming every free
            # symbol positive (as the OOB check does, where it is conservative)
            # is UNSOUND here: for `z[0:n]` vs `z[n+c:n+c+n]` the gap `c` is
            # declared >= 0, certifying the slices disjoint -- but at c = -n
            # (legal: the sampled length n+n+c = n is nonnegative) both slices
            # are `z[0:n]`, the same bits. Restrict the positivity assumption for
            # the disjointness test to slice-width symbols.
            nonneg_names = self._nonneg_width_syms(unique_bounds)
            disjoint_pos_subs = {
                s: repl for s, repl in pos_subs.items() if s.name in nonneg_names
            }
            overlaps = self._check_overlaps(unique_bounds, disjoint_pos_subs)
            if overlaps:
                if self.ctx is not None:
                    self.ctx.near_misses.append(
                        NearMiss(
                            transform_name="Split Uniform Samples",
                            reason=(
                                f"Sample '{var_name}' not split: "
                                f"slices are overlapping or incomplete"
                            ),
                            location=statement.origin,
                            suggestion=None,
                            variable=var_name,
                            method=None,
                        )
                    )
                continue

            # All checks pass - create replacement samples and substitution map
            new_samples: list[frog_ast.Sample] = []
            # Map from (start_sympy, end_sympy) -> new variable
            bound_to_var: list[tuple[Symbol | int, Symbol | int, frog_ast.Variable]] = (
                []
            )

            # F-034: mint split-piece names that are genuinely fresh in scope.
            # The raw ``f"{var_name}_{i}"`` could collide with a pre-existing
            # binding of that exact name (e.g. an author's ``z_0``), and the
            # whole-block ``_SliceReplacer`` rewrite would then capture/rebind
            # it (attack3). Build an avoid-set from every name in the block
            # (plus the sampled name itself), and bump the suffix until fresh;
            # the split keeps firing.
            avoid_names = _collect_block_names(block) | {var_name}

            part_len_exprs = [
                sympy_to_expression(end - start, True) for start, end in unique_bounds
            ]
            if any(part is None for part in part_len_exprs):
                continue

            for i, (start, end) in enumerate(unique_bounds):
                part_len_expr = part_len_exprs[i]
                assert part_len_expr is not None
                part_type = frog_ast.BitStringType(part_len_expr)
                new_var_name = _fresh_split_name(var_name, i, avoid_names)
                avoid_names.add(new_var_name)
                new_var = frog_ast.Variable(new_var_name)
                new_sample = frog_ast.Sample(
                    part_type,
                    new_var,
                    cast(
                        frog_ast.Expression,
                        frog_ast.BitStringType(copy.deepcopy(part_len_expr)),
                    ),
                )
                new_samples.append(new_sample)
                bound_to_var.append((start, end, new_var))

            # Build new block: replace original sample with new samples
            new_statements: list[frog_ast.Statement] = []
            for si, stmt in enumerate(block.statements):
                if si == sample_idx:
                    new_statements.extend(new_samples)
                else:
                    new_statements.append(stmt)

            new_block = frog_ast.Block(new_statements)

            # Replace slice usages by matching on bounds
            new_block = _SliceReplacer(
                var_name, bound_to_var, self.variables
            ).transform(new_block)

            return self.transform_block(new_block)

        return block


# ---------------------------------------------------------------------------
# TransformPass wrappers
# ---------------------------------------------------------------------------


def _method_is_internally_called(game: frog_ast.Game, method_name: str) -> bool:
    """True if any method body contains a call to *method_name* -- a bare
    ``method_name(...)`` or a qualified ``X.method_name(...)`` /
    ``this.method_name(...)`` sibling call."""

    def is_call(node: frog_ast.ASTNode) -> bool:
        if not isinstance(node, frog_ast.FuncCall):
            return False
        func = node.func
        if isinstance(func, frog_ast.Variable):
            return func.name == method_name
        if isinstance(func, frog_ast.FieldAccess):
            return func.name == method_name
        return False

    for method in game.methods:
        if SearchVisitor(is_call).visit(method.block) is not None:
            return True
    return False


def _single_call_field_to_local(
    game: frog_ast.Game, ctx: PipelineContext | None = None
) -> frog_ast.Game:
    """When each oracle is called at most once, push field-initialized uniform
    samples down to local variables in the oracle that uses them.

    A field is eligible if:
    - It is uniformly sampled (<-) in Initialize
    - That sample is the only statement in Initialize that references the field
    - The field is referenced in exactly one non-Initialize method
    - The field is not written to in that method
    """
    if not game.has_method("Initialize"):
        return game

    init_method = game.get_method("Initialize")

    # Collect eligible fields: (field, init_sample_idx, init_sample, target_method_name)
    eligible: list[tuple[frog_ast.Field, int, frog_ast.Sample, str]] = []

    for field in game.fields:
        # Skip fields with structured types (Function, Sets, Maps)
        # that interact with other transforms in ways that depend on being fields
        if isinstance(
            field.type,
            (frog_ast.FunctionType, frog_ast.SetType, frog_ast.MapType),
        ):
            continue

        # Step 1: Find the uniform sample of this field in Initialize
        init_sample: Optional[frog_ast.Sample] = None
        init_sample_idx: Optional[int] = None
        init_sample_count = 0
        field_used_elsewhere_in_init = False

        for idx, stmt in enumerate(init_method.block.statements):
            if (
                isinstance(stmt, frog_ast.Sample)
                and isinstance(stmt.var, frog_ast.Variable)
                and stmt.var.name == field.name
                and stmt.the_type is None
            ):
                init_sample = stmt
                init_sample_idx = idx
                init_sample_count += 1
            elif _references_name(stmt, field.name):
                field_used_elsewhere_in_init = True

        # Reject if no sample, multiple samples, or field used elsewhere
        if init_sample is None or init_sample_count > 1 or field_used_elsewhere_in_init:
            continue

        # F-349: Initialize may return before the sample, leaving the field
        # at its initial value; the relocated sample would draw it anyway.
        assert init_sample_idx is not None
        if may_return_before(init_method.block.statements, init_sample_idx):
            continue

        # Reject if any oracle shadows the field name with a parameter/local:
        # name-only reference detection cannot tell field from binding, and the
        # prepended local sample would clobber the binding (F-055).
        if _name_shadowed_in_any_oracle(game, field.name):
            continue

        # Step 2: Find which non-Initialize methods reference this field
        using_methods: list[str] = []
        for method in game.methods:
            if method.signature.name == "Initialize":
                continue
            if _references_name(method.block, field.name):
                using_methods.append(method.signature.name)

        if len(using_methods) != 1:
            continue

        # Step 3: Check the field is not written to in the using method
        # (recursive check to catch assignments inside if-branches etc.)
        target_method_name = using_methods[0]
        target_method = game.get_method(target_method_name)
        if _is_written_in_recursive(target_method.block, field.name):
            continue

        # F-056: the localization is sound only if the read site runs at most
        # once.  If the using method is invoked by a SIBLING method (a call
        # `X.Helper()` / `this.Helper()` / `Helper()` inside another oracle),
        # one adversary call to that sibling triggers an extra execution of the
        # read site -- so the persistent field (read repeatedly) is no longer
        # interchangeable with a per-call fresh local.  This holds under any
        # `calls <= N` reading, so decline conservatively.
        if _method_is_internally_called(game, target_method_name):
            if ctx is not None:
                ctx.near_misses.append(
                    NearMiss(
                        transform_name="Single Call Field To Local",
                        reason=(
                            f"Field '{field.name}' not localized: its read site "
                            f"'{target_method_name}' is called by another method, "
                            f"so it can execute more than once and a per-call "
                            f"local sample would diverge from the persistent field"
                        ),
                        location=None,
                        suggestion=None,
                        variable=field.name,
                        method=None,
                    )
                )
            continue

        # RC5 domain-invariance: moving the sample out of Initialize and into
        # the calling oracle re-evaluates its sampling domain at the new anchor.
        # The original draw fixed the domain at Initialize time; if any name in
        # the field's sampled type parameterization (e.g. ``q`` in
        # ``ModInt<q>``) is written *after* the sample -- either later in
        # Initialize (ATT-1) or by any other method between Initialize and the
        # call (ATT-2) -- the relocated draw would use a different domain.
        # Decline.
        assert init_sample_idx is not None
        domain_names = _collect_type_parameter_names(field.type)
        if isinstance(init_sample.sampled_from, frog_ast.Type):
            domain_names |= _collect_type_parameter_names(init_sample.sampled_from)
        if domain_names:
            init_after = frog_ast.Block(
                init_method.block.statements[init_sample_idx + 1 :]
            )
            written_after_in_init = _statement_writes_any(init_after, domain_names)
            written_in_other_method = any(
                _statement_writes_any(m.block, domain_names)
                for m in game.methods
                if m.signature.name != "Initialize"
            )
            if written_after_in_init or written_in_other_method:
                if ctx is not None:
                    ctx.near_misses.append(
                        NearMiss(
                            transform_name="Single Call Field To Local",
                            reason=(
                                f"Field '{field.name}' not localized: a name in "
                                f"its sampled type is written after the sample, "
                                f"so moving the sample would change its "
                                f"sampling domain"
                            ),
                            location=None,
                            suggestion=None,
                            variable=field.name,
                            method=None,
                        )
                    )
                continue

        eligible.append((field, init_sample_idx, init_sample, target_method_name))

    if not eligible:
        return game

    # Apply all transformations at once
    eligible_names = {f.name for f, _, _, _ in eligible}
    init_remove_indices = {idx for _, idx, _, _ in eligible}

    new_game = copy.deepcopy(game)
    new_game.fields = [f for f in new_game.fields if f.name not in eligible_names]

    # Remove the samples from Initialize
    new_init = new_game.get_method("Initialize")
    new_init.block = frog_ast.Block(
        [
            s
            for i, s in enumerate(new_init.block.statements)
            if i not in init_remove_indices
        ]
    )

    # Group eligible fields by target method and prepend local samples
    by_method: dict[str, list[frog_ast.Sample]] = {}
    for field, _, init_sample, target_method_name in eligible:
        local_sample = frog_ast.Sample(
            copy.deepcopy(field.type),
            frog_ast.Variable(field.name),
            copy.deepcopy(init_sample.sampled_from),
        )
        by_method.setdefault(target_method_name, []).append(local_sample)

    for method_name, samples in by_method.items():
        target = new_game.get_method(method_name)
        target.block = frog_ast.Block(samples) + target.block

    return new_game


def _references_name(node: frog_ast.ASTNode, name: str) -> bool:
    """Check if an AST node contains any reference to a variable name."""

    def check(n: frog_ast.ASTNode) -> bool:
        return isinstance(n, frog_ast.Variable) and n.name == name

    return SearchVisitor(check).visit(node) is not None


def _method_binds_name(method: frog_ast.Method, name: str) -> bool:
    """True if *method* binds *name* as a parameter or declares it as a local
    (typed sample/assignment/declaration, or a loop binder), shadowing a
    same-named game field within the method.

    ``_references_name`` is name-only and cannot tell a field reference from a
    same-named parameter/local. When a method shadows the field name, its
    ``name`` occurrences are the binding, not the field -- and prepending a
    localized ``name <- ...`` sample there would clobber the binding (F-050,
    F-055). The field-to-local passes must not localize such a field."""
    if any(p.name == name for p in method.signature.parameters):
        return True

    found = [False]

    def _visit(n: frog_ast.ASTNode) -> bool:
        if isinstance(n, frog_ast.VariableDeclaration) and n.name == name:
            found[0] = True
        elif (
            isinstance(n, (frog_ast.Sample, frog_ast.Assignment, frog_ast.UniqueSample))
            and n.the_type is not None
            and isinstance(n.var, frog_ast.Variable)
            and n.var.name == name
        ):
            found[0] = True
        elif isinstance(n, frog_ast.NumericFor) and n.name == name:
            found[0] = True
        elif isinstance(n, frog_ast.GenericFor) and n.var_name == name:
            found[0] = True
        return False

    SearchVisitor(_visit).visit(method.block)
    return found[0]


def _count_name_references(node: frog_ast.ASTNode, name: str) -> int:
    """Count occurrences of *name* as a variable reference in *node*.

    Uses the same name-only predicate as ``_references_name`` so the count is
    consistent with this pass's liveness checks."""
    count = [0]

    def _p(n: frog_ast.ASTNode) -> bool:
        if isinstance(n, frog_ast.Variable) and n.name == name:
            count[0] += 1
        return False

    SearchVisitor(_p).visit(node)
    return count[0]


def _count_name_declarations(node: frog_ast.ASTNode, name: str) -> int:
    """Count local declarations that bind *name* in *node* (typed
    sample/assignment/declaration, or a loop binder). Mirrors the
    declaration-detection in ``_method_binds_name``."""
    count = [0]

    def _p(n: frog_ast.ASTNode) -> bool:
        if isinstance(n, frog_ast.VariableDeclaration) and n.name == name:
            count[0] += 1
        elif (
            isinstance(n, (frog_ast.Sample, frog_ast.Assignment, frog_ast.UniqueSample))
            and n.the_type is not None
            and isinstance(n.var, frog_ast.Variable)
            and n.var.name == name
        ):
            count[0] += 1
        elif isinstance(n, frog_ast.NumericFor) and n.name == name:
            count[0] += 1
        elif isinstance(n, frog_ast.GenericFor) and n.var_name == name:
            count[0] += 1
        return False

    SearchVisitor(_p).visit(node)
    return count[0]


def _name_shadowed_in_any_oracle(game: frog_ast.Game, name: str) -> bool:
    """True if any non-Initialize method binds *name* (see _method_binds_name)."""
    return any(
        m.signature.name != "Initialize" and _method_binds_name(m, name)
        for m in game.methods
    )


class SingleCallFieldToLocal(TransformPass):
    """When max_calls == 1, push field-initialized uniform samples to locals."""

    name = "Single Call Field To Local"

    def apply(self, game: frog_ast.Game, ctx: PipelineContext) -> frog_ast.Game:
        if ctx.max_calls is None or ctx.max_calls > 1:
            return game
        return _single_call_field_to_local(game, ctx)


def _localize_init_only_field_samples(game: frog_ast.Game) -> frog_ast.Game:
    """Convert field samples to typed local samples when the field is only
    used within Initialize.

    A field is eligible if:
    - It is uniformly sampled (<-) in Initialize (exactly once)
    - It is NOT referenced in any non-Initialize method
    - Initialize is called at most once (which is always true)

    The sample ``fieldX <- Type;`` becomes ``Type fieldX <- Type;`` (a typed
    local sample) and the field declaration is removed.
    """
    if not game.has_method("Initialize"):
        return game

    init_method = game.get_method("Initialize")
    eligible: list[tuple[frog_ast.Field, int]] = []

    for field in game.fields:
        # Find the sample of this field in Initialize
        init_sample_idx: Optional[int] = None
        sample_count = 0

        for idx, stmt in enumerate(init_method.block.statements):
            if (
                isinstance(stmt, frog_ast.Sample)
                and isinstance(stmt.var, frog_ast.Variable)
                and stmt.var.name == field.name
                and stmt.the_type is None
            ):
                init_sample_idx = idx
                sample_count += 1

        if sample_count != 1 or init_sample_idx is None:
            continue

        # Gap A1: the sample must be the field's FIRST access inside Initialize.
        # If any earlier statement reads the field, it reads the field's
        # declared initializer value (SEMANTICS §6.2 step 1); deleting the
        # field declaration would dangle that read.
        read_before_sample = any(
            _references_name(stmt, field.name)
            for stmt in init_method.block.statements[:init_sample_idx]
        )
        if read_before_sample:
            continue

        # Check: field NOT referenced in any non-Initialize method body.
        used_outside = False
        for method in game.methods:
            if method.signature.name == "Initialize":
                continue
            if _references_name(method.block, field.name):
                used_outside = True
                break
            # Gap A3 (defense): a reference in a non-Initialize method's
            # signature (parameter/return type parameterization) also keeps the
            # field live.
            if any(
                _references_name(param.type, field.name)
                for param in method.signature.parameters
            ) or _references_name(method.signature.return_type, field.name):
                used_outside = True
                break

        if used_outside:
            continue

        # Gap A2: the field may be referenced only in ANOTHER field's
        # initializer expression (set before Initialize runs).  Deleting the
        # field would dangle that initializer.
        referenced_in_initializer = any(
            other.value is not None
            and other.name != field.name
            and _references_name(other.value, field.name)
            for other in game.fields
        )
        if referenced_in_initializer:
            continue

        eligible.append((field, init_sample_idx))

    if not eligible:
        return game

    eligible_names = {f.name for f, _ in eligible}

    new_game = copy.deepcopy(game)
    new_game.fields = [f for f in new_game.fields if f.name not in eligible_names]

    # Convert untyped field samples to typed local samples
    new_init = new_game.get_method("Initialize")
    new_stmts = list(new_init.block.statements)
    for f, idx in eligible:
        stmt = new_stmts[idx]
        assert isinstance(stmt, frog_ast.Sample)
        new_stmts[idx] = frog_ast.Sample(
            copy.deepcopy(f.type),
            frog_ast.Variable(f.name),
            copy.deepcopy(stmt.sampled_from),
        )
    new_init.block = frog_ast.Block(new_stmts)

    return new_game


class LocalizeInitOnlyFieldSample(TransformPass):
    """Convert field samples to local samples when the field is only used
    in Initialize."""

    name = "Localize Init-Only Field Sample"

    def apply(self, game: frog_ast.Game, ctx: PipelineContext) -> frog_ast.Game:
        return _localize_init_only_field_samples(game)


# ---------------------------------------------------------------------------
# Counter-guarded field to local
# ---------------------------------------------------------------------------


def _find_counter_fields(game: frog_ast.Game) -> set[str]:
    """Find Int fields that are initialized to 0."""
    if not game.has_method("Initialize"):
        return set()
    init_method = game.get_method("Initialize")
    counter_fields: set[str] = set()
    int_field_names = {
        f.name for f in game.fields if isinstance(f.type, frog_ast.IntType)
    }
    for stmt in init_method.block.statements:
        if (
            isinstance(stmt, frog_ast.Assignment)
            and isinstance(stmt.var, frog_ast.Variable)
            and stmt.var.name in int_field_names
            and isinstance(stmt.value, frog_ast.Integer)
            and stmt.value.num == 0
        ):
            counter_fields.add(stmt.var.name)
    return counter_fields


def _has_counter_increment(
    block: frog_ast.Block, counter_names: set[str]
) -> Optional[str]:
    """Check if a block contains ``counter = counter + 1`` (in either
    operand order) and return the name."""
    for stmt in block.statements:
        if (
            isinstance(stmt, frog_ast.Assignment)
            and isinstance(stmt.var, frog_ast.Variable)
            and stmt.var.name in counter_names
            and stmt.the_type is None
            and isinstance(stmt.value, frog_ast.BinaryOperation)
            and stmt.value.operator is frog_ast.BinaryOperators.ADD
        ):
            left = stmt.value.left_expression
            right = stmt.value.right_expression
            # Accept both `counter + 1` and `1 + counter`
            # (NormalizeCommutativeChains reorders integer literals to the
            # left of variables, so after canonicalization the shape may be
            # `1 + counter`).
            var_operand: Optional[frog_ast.ASTNode] = None
            int_operand: Optional[frog_ast.ASTNode] = None
            if isinstance(left, frog_ast.Variable) and isinstance(
                right, frog_ast.Integer
            ):
                var_operand, int_operand = left, right
            elif isinstance(right, frog_ast.Variable) and isinstance(
                left, frog_ast.Integer
            ):
                var_operand, int_operand = right, left
            if (
                var_operand is not None
                and int_operand is not None
                and isinstance(var_operand, frog_ast.Variable)
                and var_operand.name == stmt.var.name
                and isinstance(int_operand, frog_ast.Integer)
                and int_operand.num == 1
            ):
                return stmt.var.name
    return None


def _all_refs_in_counter_guarded_branches(
    block: frog_ast.Block,
    field_name: str,
    counter_name: str,
    mutable_names: set[str],
) -> bool:
    """Check that every reference to *field_name* is inside a branch guarded
    by ``counter_name == <expr>`` where ``<expr>`` is constant across calls.

    Returns ``False`` if:
    - the field is referenced outside counter-guarded branches or in an else block
    - more than one counter-guarded branch references the field (the field
      would be read on multiple calls with different counter values)
    - any if-condition references the field (conditions are evaluated every call)
    - the guard expression references mutable state (fields or method params),
      which could let the branch fire on multiple calls

    *mutable_names* is the set of variable names that can change between oracle
    calls (game fields and method parameters).
    """
    # A local assigned (transitively) from a field or parameter is itself
    # adversary-controlled / non-constant across calls, even though it is
    # neither a field nor a param.  A guard `ctr == t` with `t = x` (x a
    # parameter) can then fire on EVERY call, so the field would be read every
    # call rather than once (audit F-049).  Treat such tainted locals as
    # mutable for the guard-constancy check below.
    tainted: set[str] = set(mutable_names)
    changed = True
    while changed:
        changed = False
        for stmt in block.statements:
            if (
                isinstance(stmt, frog_ast.Assignment)
                and isinstance(stmt.var, frog_ast.Variable)
                and stmt.var.name not in tainted
                and referenced_variable_names(stmt.value) & tainted
            ):
                tainted.add(stmt.var.name)
                changed = True

    past_increment = False
    guarded_branch_count = 0
    for stmt in block.statements:
        # Track whether we've passed the counter increment
        if (
            isinstance(stmt, frog_ast.Assignment)
            and isinstance(stmt.var, frog_ast.Variable)
            and stmt.var.name == counter_name
        ):
            past_increment = True
            continue

        if isinstance(stmt, frog_ast.IfStatement) and past_increment:
            # Reject if *any* condition references the field — conditions
            # are evaluated on every oracle call, so the field would be read
            # on every call rather than just the guarded one.
            for condition in stmt.conditions:
                if _references_name(condition, field_name):
                    return False

            for cond_idx, condition in enumerate(stmt.conditions):
                branch_block = stmt.blocks[cond_idx]
                if not _references_name(branch_block, field_name):
                    continue
                # Branch uses the field — condition must be counter == expr
                # (equality is commutative; accept either operand order).
                if not (
                    isinstance(condition, frog_ast.BinaryOperation)
                    and condition.operator is frog_ast.BinaryOperators.EQUALS
                ):
                    return False
                left = condition.left_expression
                right = condition.right_expression
                guard_expr: Optional[frog_ast.ASTNode] = None
                if isinstance(left, frog_ast.Variable) and left.name == counter_name:
                    guard_expr = right
                elif (
                    isinstance(right, frog_ast.Variable) and right.name == counter_name
                ):
                    guard_expr = left
                if guard_expr is None:
                    return False
                # The guard expression (the non-counter side of the ==) must
                # be constant across oracle calls.  Reject if it references any
                # game field, method parameter, or a local tainted by one (a
                # `t = x` indirection -- audit F-049), since those can differ
                # between calls and would let the branch fire multiple times.
                for mname in tainted:
                    if _references_name(guard_expr, mname):
                        return False
                guarded_branch_count += 1
            # Else block must not reference the field
            if stmt.has_else_block() and _references_name(stmt.blocks[-1], field_name):
                return False
            continue

        # Reference outside an if-statement
        if _references_name(stmt, field_name):
            return False

    # The field must be read in at most one counter-guarded branch across
    # the entire method.  Multiple branches (even with different counter
    # values) means the field is read on multiple calls — unsound.
    if guarded_branch_count > 1:
        return False

    return past_increment


def _is_written_in_recursive(node: frog_ast.ASTNode, name: str) -> bool:
    """Check if *name* is written anywhere in the AST.

    F-058: peel the full l-value via ``lvalue_base_name`` so an element / slice /
    field write to the name (``M[k] = v``, ``M[k][j] = v``, ``obj.f = v``) counts,
    and include ``UniqueSample`` writes -- the previous bare-``Variable`` +
    ``Assignment``/``Sample`` check missed both, so a field mutated only via an
    element write or a ``<-uniq`` draw looked unwritten.
    """

    def check(n: frog_ast.ASTNode) -> bool:
        return (
            isinstance(n, (frog_ast.Assignment, frog_ast.Sample, frog_ast.UniqueSample))
            and lvalue_base_name(n.var) == name
        )

    return SearchVisitor(check).visit(node) is not None


def _count_assignments_recursive(node: frog_ast.ASTNode, name: str) -> int:
    """Count how many times *name* is written anywhere in the AST.

    F-052: kept consistent with ``_is_written_in_recursive`` -- peel the full
    l-value via ``lvalue_base_name`` (so an element / slice / field write like
    ``ctr[i] = v`` counts) and include ``UniqueSample`` (``ctr <-uniq[E] Int``).
    The previous bare-``Variable`` + ``Assignment``/``Sample`` check
    undercounted, so a counter written a second time via a ``<-uniq`` draw or an
    element write looked written exactly once and the ``!= 1`` guard passed --
    letting the pass fire while the write-once monotonicity premise was broken.
    Overcounting only declines (sound); it never fires the pass spuriously.
    """
    count = 0

    def counter(n: frog_ast.ASTNode) -> bool:
        nonlocal count
        if (
            isinstance(n, (frog_ast.Assignment, frog_ast.Sample, frog_ast.UniqueSample))
            and lvalue_base_name(n.var) == name
        ):
            count += 1
        return False

    SearchVisitor(counter).visit(node)
    return count


def _collect_type_parameter_names(typ: Optional[frog_ast.Type]) -> set[str]:
    """Collect every variable name appearing in a Type's parameterization.

    ``BitString<n + 1>`` -> ``{n}``; ``ModInt<q>`` -> ``{q}``; a product/tuple
    type -> the union over its components. These are the *free names that
    determine the sampling domain*: if any of them is written between a
    sample's original position and a position it is moved/merged to, the
    sample's distribution would change, so the move/merge is unsound
    (RC5 domain-mutation blindness).
    """
    if typ is None:
        return set()
    names: set[str] = set()

    def _collect(n: frog_ast.ASTNode) -> bool:
        if isinstance(n, frog_ast.Variable):
            names.add(n.name)
        return False

    SearchVisitor(_collect).visit(typ)
    return names


def _statement_writes_any(node: frog_ast.ASTNode, names: set[str]) -> bool:
    """True if *node* contains any write (assignment/sample) whose lvalue base
    name is in *names*.

    Unlike the name-only ``_is_written_in_recursive``, this resolves the *base*
    of element/field lvalues, so writes such as ``M[i] = v``, ``obj.f = v`` and
    ``<-uniq`` samples are also recognized when the base name is in *names*.
    """
    if not names:
        return False

    def _lvalue_base_name(target: frog_ast.Expression) -> Optional[str]:
        # Resolve the base variable name written by an lvalue. For element /
        # field writes (``M[i]``, ``obj.f``) the *base* container is the thing
        # mutated, so that is the name we attribute the write to.
        current: frog_ast.Expression = target
        while True:
            if isinstance(current, frog_ast.ArrayAccess):
                current = current.the_array
            elif isinstance(current, frog_ast.Slice):
                current = current.the_array
            elif isinstance(current, frog_ast.FieldAccess):
                current = current.the_object
            else:
                break
        if isinstance(current, frog_ast.Variable):
            return current.name
        return None

    def _check(n: frog_ast.ASTNode) -> bool:
        if isinstance(n, (frog_ast.Assignment, frog_ast.Sample, frog_ast.UniqueSample)):
            base = _lvalue_base_name(n.var)
            return base is not None and base in names
        return False

    return SearchVisitor(_check).visit(node) is not None


def _domain_invariant_between(
    sample: frog_ast.Sample,
    start_idx: int,
    end_idx: int,
    block: frog_ast.Block,
) -> bool:
    """Return True (SAFE to move/merge) when none of the names that parameterize
    *sample*'s sampled domain are written in ``block.statements[start_idx:end_idx]``.

    Return False (UNSAFE, decline) when any such name is written in that region.
    A sample whose type has no free names (e.g. ``BitString<8>``, ``Bool``) is
    always safe. This is the RC5 domain-invariance check: moving or merging a
    sample across a write to a name in its sampled type's parameterization
    changes its distribution and is therefore unsound.
    """
    # Names that determine the sampling domain. Use both the declared type and
    # the sampled-from expression: for a typed sample they should agree, but a
    # sample-from-type form carries the domain in ``sampled_from``.
    names = _collect_type_parameter_names(sample.the_type)
    if isinstance(sample.sampled_from, frog_ast.Type):
        names |= _collect_type_parameter_names(sample.sampled_from)
    if not names:
        return True

    for stmt in block.statements[start_idx:end_idx]:
        if _statement_writes_any(stmt, names):
            return False
    return True


def _counter_guarded_field_to_local(game: frog_ast.Game) -> frog_ast.Game:
    """Convert fields to locals when only read inside counter-guarded branches.

    A field is eligible if:

    - It is uniformly sampled (``<-``) in Initialize (bare sample, no type)
    - That sample is the only reference to the field in Initialize
    - The field is referenced in exactly one non-Initialize method
    - The field is not written to in that method
    - All references are inside if-branches guarded by ``counter == <expr>``,
      where *counter* is an Int field initialized to 0 and incremented by 1
      before the if-statement

    Since each ``counter == val`` branch fires at most once (counter is
    strictly increasing), the field is read at most once total, making the
    conversion to a local sample sound.
    """
    if not game.has_method("Initialize"):
        return game

    counter_fields = _find_counter_fields(game)
    if not counter_fields:
        return game

    init_method = game.get_method("Initialize")

    eligible: list[tuple[frog_ast.Field, int, frog_ast.Sample, str]] = []

    for field in game.fields:
        if field.name in counter_fields:
            continue

        # Step 1: Find the uniform sample of this field in Initialize
        init_sample: Optional[frog_ast.Sample] = None
        init_sample_idx: Optional[int] = None
        init_sample_count = 0
        field_used_elsewhere_in_init = False

        for idx, stmt in enumerate(init_method.block.statements):
            if (
                isinstance(stmt, frog_ast.Sample)
                and isinstance(stmt.var, frog_ast.Variable)
                and stmt.var.name == field.name
                and stmt.the_type is None
            ):
                init_sample = stmt
                init_sample_idx = idx
                init_sample_count += 1
            elif _references_name(stmt, field.name):
                field_used_elsewhere_in_init = True

        # Reject if no sample, multiple samples, or field used elsewhere
        if init_sample is None or init_sample_count > 1 or field_used_elsewhere_in_init:
            continue

        # F-349: Initialize may return before the sample, leaving the field
        # at its initial value; the relocated sample would draw it anyway.
        assert init_sample_idx is not None
        if may_return_before(init_method.block.statements, init_sample_idx):
            continue

        # Reject if any oracle shadows the field name with a parameter/local
        # (F-050): name-only reference detection conflates the field with the
        # binding, and the prepended local sample would clobber it.
        if _name_shadowed_in_any_oracle(game, field.name):
            continue

        # F-051: the field's init-sample domain is deep-copied verbatim into
        # the target oracle. A genuine *type* domain (``BitString<n>``,
        # ``ModInt<q>``, ...) is a fixed set, but an EXPRESSION domain -- e.g.
        # sampling an element from a set variable ``k <- S`` -- re-evaluates
        # under the oracle's scope, where ``S`` may be mutated or
        # adversary-influenced between Initialize and the call, so relocating
        # the draw changes its distribution. Decline. (``Expression`` subclasses
        # ``Type`` in frog_ast, so the genuine-type test is ``Type and not
        # Expression`` -- here, decline exactly when it IS an ``Expression``.
        # Reachable only via typechecker-rejected set-variable field samples;
        # latent defense-in-depth.)
        if isinstance(init_sample.sampled_from, frog_ast.Expression):
            continue

        # Step 2: Find which non-Initialize methods reference this field
        using_methods: list[str] = []
        for method in game.methods:
            if method.signature.name == "Initialize":
                continue
            if _references_name(method.block, field.name):
                using_methods.append(method.signature.name)

        if len(using_methods) != 1:
            continue

        # Step 3: Check the field is not written to in the using method
        target_method_name = using_methods[0]
        target_method = game.get_method(target_method_name)
        if _is_written_in_recursive(target_method.block, field.name):
            continue

        # Step 4: Check counter is incremented and not modified elsewhere
        counter_name = _has_counter_increment(target_method.block, counter_fields)
        if counter_name is None:
            continue

        # The counter must only be assigned once in the target method (the
        # increment).  If the counter is reset or modified elsewhere (even
        # inside branches), the guard branch could fire multiple times,
        # making field-to-local unsound.
        counter_assign_count = _count_assignments_recursive(
            target_method.block, counter_name
        )
        if counter_assign_count != 1:
            continue

        # The counter must not be written in any other oracle method.
        # If another method resets or modifies the counter, the
        # monotonicity argument breaks and the guarded branch could
        # fire on multiple calls.
        counter_modified_elsewhere = False
        for method in game.methods:
            if method.signature.name in ("Initialize", target_method_name):
                continue
            if _is_written_in_recursive(method.block, counter_name):
                counter_modified_elsewhere = True
                break
        if counter_modified_elsewhere:
            continue

        # Step 5: Check all references are inside counter-guarded branches
        # with constant guard expressions (no fields or method params)
        mutable_names = {f.name for f in game.fields} | {
            p.name for p in target_method.signature.parameters
        }
        if not _all_refs_in_counter_guarded_branches(
            target_method.block, field.name, counter_name, mutable_names
        ):
            continue

        assert init_sample_idx is not None
        eligible.append((field, init_sample_idx, init_sample, target_method_name))

    if not eligible:
        return game

    # Apply transformations (same pattern as _single_call_field_to_local)
    eligible_names = {f.name for f, _, _, _ in eligible}
    init_remove_indices = {idx for _, idx, _, _ in eligible}

    new_game = copy.deepcopy(game)
    new_game.fields = [f for f in new_game.fields if f.name not in eligible_names]

    new_init = new_game.get_method("Initialize")
    new_init.block = frog_ast.Block(
        [
            s
            for i, s in enumerate(new_init.block.statements)
            if i not in init_remove_indices
        ]
    )

    by_method: dict[str, list[frog_ast.Sample]] = {}
    for field, _, init_sample, target_method_name in eligible:
        local_sample = frog_ast.Sample(
            copy.deepcopy(field.type),
            frog_ast.Variable(field.name),
            copy.deepcopy(init_sample.sampled_from),
        )
        by_method.setdefault(target_method_name, []).append(local_sample)

    for method_name, samples in by_method.items():
        target = new_game.get_method(method_name)
        target.block = frog_ast.Block(samples) + target.block

    return new_game


class CounterGuardedFieldToLocal(TransformPass):
    """Push field samples to locals when only used in counter-guarded branches."""

    name = "Counter Guarded Field To Local"

    def apply(self, game: frog_ast.Game, ctx: PipelineContext) -> frog_ast.Game:
        return _counter_guarded_field_to_local(game)


# ---------------------------------------------------------------------------
# Counter-guarded fresh field reuse
# ---------------------------------------------------------------------------

_FRESH_REUSE = "Counter Guarded Fresh Field Reuse"


def _written_names(game: frog_ast.Game) -> set[str]:
    """Base names of every write target in the game's methods. A
    ``x <-uniq[S] T`` draw writes ``S`` as well as ``x``: it inserts the
    drawn value, so ``|S|`` changes between calls."""
    names: set[str] = set()

    def _collect(node: frog_ast.ASTNode) -> bool:
        if isinstance(
            node, (frog_ast.Assignment, frog_ast.Sample, frog_ast.UniqueSample)
        ):
            base = lvalue_base_name(node.var)
            if base is not None:
                names.add(base)
        if isinstance(node, frog_ast.UniqueSample):
            names.update(referenced_variable_names(node.unique_set))
        return False

    for method in game.methods:
        SearchVisitor(_collect).visit(method.block)
    return names


def _is_fresh_draw(stmt: frog_ast.Statement, field: frog_ast.Field) -> bool:
    """``f <- T;`` for the field *f* of type *T*: a uniform draw of the whole
    field from its own declared type."""
    return (
        isinstance(stmt, frog_ast.Sample)
        and stmt.the_type is None
        and isinstance(stmt.var, frog_ast.Variable)
        and stmt.var.name == field.name
        and stmt.sampled_from == field.type
    )


def _ends_with_fresh_draw(
    statements: list[frog_ast.Statement], field: frog_ast.Field
) -> bool:
    """True if every completing run of *statements* ends with *field* drawn
    uniformly and not mentioned since: the last statement that mentions the
    field is a top-level ``f <- T;``, and no earlier statement may return."""
    last = None
    for idx, stmt in enumerate(statements):
        if _references_name(stmt, field.name):
            last = idx
    return (
        last is not None
        and _is_fresh_draw(statements[last], field)
        and not may_return_before(statements, last)
    )


def _whole_write_count(node: frog_ast.ASTNode, name: str) -> int:
    """Occurrences of *name* as the whole target of a write (``name = e;``,
    ``name <- T;``)."""
    count = [0]

    def _p(n: frog_ast.ASTNode) -> bool:
        if (
            isinstance(n, (frog_ast.Assignment, frog_ast.Sample, frog_ast.UniqueSample))
            and isinstance(n.var, frog_ast.Variable)
            and n.var.name == name
        ):
            count[0] += 1
        return False

    SearchVisitor(_p).visit(node)
    return count[0]


def _reads_name(nodes: list[frog_ast.ASTNode], name: str) -> bool:
    """True if some node mentions *name* other than as a whole write target."""
    return any(
        _count_name_references(node, name) > _whole_write_count(node, name)
        for node in nodes
    )


def _has_call(node: frog_ast.ASTNode) -> bool:
    return (
        SearchVisitor(lambda n: isinstance(n, frog_ast.FuncCall)).visit(node)
        is not None
    )


def _reusable_type(the_type: frog_ast.Type, written: set[str]) -> bool:
    """A field type whose values the pass may hand from a draw of the field
    to a local: no name in it is ever written (each draw is from the same
    set), and it is not a function, map, set or optional type."""
    if _collect_type_parameter_names(the_type) & written:
        return False
    excluded = (
        frog_ast.FunctionType,
        frog_ast.MapType,
        frog_ast.SetType,
        frog_ast.OptionalType,
    )
    return SearchVisitor(lambda n: isinstance(n, excluded)).visit(the_type) is None


def _counter_arm_guards(
    oracle: frog_ast.Method, counter_fields: set[str]
) -> Optional[tuple[str, frog_ast.Expression, frog_ast.IfStatement]]:
    """Match ``c = c + 1; if (c < h) {A} else if (c == h) {B} ...`` as the
    first two statements of *oracle*; return ``(c, h, the if)``."""
    statements = oracle.block.statements
    if len(statements) < 2:
        return None
    counter = _has_counter_increment(frog_ast.Block([statements[0]]), counter_fields)
    if_stmt = statements[1]
    if counter is None or not isinstance(if_stmt, frog_ast.IfStatement):
        return None
    if len(if_stmt.conditions) < 2:
        return None
    first, second = if_stmt.conditions[0], if_stmt.conditions[1]
    if not (
        isinstance(first, frog_ast.BinaryOperation)
        and first.operator is frog_ast.BinaryOperators.LT
        and first.left_expression == frog_ast.Variable(counter)
    ):
        return None
    bound = first.right_expression
    if not (
        isinstance(second, frog_ast.BinaryOperation)
        and second.operator is frog_ast.BinaryOperators.EQUALS
        and (
            (
                second.left_expression == frog_ast.Variable(counter)
                and second.right_expression == bound
            )
            or (
                second.right_expression == frog_ast.Variable(counter)
                and second.left_expression == bound
            )
        )
    ):
        return None
    return counter, bound, if_stmt


def _computed_from(statements: list[frog_ast.Statement], local: str) -> set[str]:
    """*local* and the locals that top-level declarations ``T w = e;`` in
    *statements* compute from it, directly or through each other."""
    names = {local}
    for stmt in statements:
        if (
            isinstance(stmt, frog_ast.Assignment)
            and stmt.the_type is not None
            and isinstance(stmt.var, frog_ast.Variable)
            and any(_references_name(stmt.value, name) for name in names)
        ):
            names.add(stmt.var.name)
    return names


def _reuse_candidates(
    arm: frog_ast.Block, fields: list[frog_ast.Field]
) -> list[tuple[int, frog_ast.Field]]:
    """Top-level draws ``T v <- T;`` in *arm* that seed a field ``f`` of type
    ``T``: no statement before the draw mentions ``f``, the first statement
    after it that mentions ``f`` is ``f = e;`` with ``e`` not reading ``f``
    and reading ``v`` or a local computed from ``v`` in between
    (``y = F(v); f = y[0 : n];``), and no statement in between may return."""
    candidates: list[tuple[int, frog_ast.Field]] = []
    statements = arm.statements
    for j, stmt in enumerate(statements):
        if not (
            isinstance(stmt, frog_ast.Sample)
            and stmt.the_type is not None
            and isinstance(stmt.var, frog_ast.Variable)
            and stmt.sampled_from == stmt.the_type
        ):
            continue
        local = stmt.var.name
        for field in fields:
            if field.type != stmt.the_type or field.name == local:
                continue
            if any(_references_name(s, field.name) for s in statements[:j]):
                continue
            later = [
                k
                for k in range(j + 1, len(statements))
                if _references_name(statements[k], field.name)
            ]
            if not later:
                continue
            write = statements[later[0]]
            seeds = _computed_from(list(statements[j + 1 : later[0]]), local)
            if not (
                isinstance(write, frog_ast.Assignment)
                and write.the_type is None
                and write.var == frog_ast.Variable(field.name)
                and any(_references_name(write.value, name) for name in seeds)
                and not _references_name(write.value, field.name)
            ):
                continue
            if may_return_before(statements[j + 1 :], later[0] - j - 1):
                continue
            candidates.append((j, field))
    return candidates


def _counter_is_monotone(
    game: frog_ast.Game, oracle: frog_ast.Method, counter: str
) -> Optional[str]:
    """Why the counter's value in *oracle* may not count its calls, or None.

    Initialize must set it to 0 once (at top level, before any return),
    *oracle* must write it only by the increment, and no other method may
    write it or bind its name."""
    init = game.get_method("Initialize")
    if _count_assignments_recursive(init.block, counter) != 1:
        return f"Initialize writes the counter '{counter}' more than once"
    zero = next(
        idx
        for idx, stmt in enumerate(init.block.statements)
        if isinstance(stmt, frog_ast.Assignment)
        and stmt.var == frog_ast.Variable(counter)
    )
    if may_return_before(init.block.statements, zero):
        return f"Initialize may return before setting '{counter}' to 0"
    if _count_assignments_recursive(oracle.block, counter) != 1:
        return f"'{oracle.signature.name}' writes the counter '{counter}' again"
    if _method_binds_name(init, counter) or _method_binds_name(oracle, counter):
        return f"a method binds the counter's name '{counter}'"
    for method in game.methods:
        name = method.signature.name
        if name in ("Initialize", oracle.signature.name):
            continue
        if _is_written_in_recursive(method.block, counter):
            return f"'{name}' writes the counter '{counter}'"
    return None


def _bound_is_constant(
    game: frog_ast.Game,
    oracle: frog_ast.Method,
    counter: str,
    bound: frog_ast.Expression,
    ctx: PipelineContext,
) -> Optional[str]:
    """Why the guard bound ``h`` may differ between calls or not be an
    ``Int``, or None."""
    names = referenced_variable_names(bound)
    params = {p.name for p in oracle.signature.parameters}
    if _has_call(bound):
        return f"the guard bound '{bound}' makes a call"
    if names & (_written_names(game) | params | {counter}):
        return f"the guard bound '{bound}' may change between calls"
    # Instantiation usually replaces the game's parameters; a game that
    # still has them declares their types too (beneath its own names).
    param_map = NameTypeMap()
    for param in game.parameters:
        param_map.set(param.name, param.type)
    type_map = with_proof_let_types(
        param_map + build_method_type_map(game, oracle), ctx.proof_let_types
    )
    if not isinstance(
        expression_type(bound, type_map, ctx.proof_namespace), frog_ast.IntType
    ):
        return f"the guard bound '{bound}' is not known to be an Int"
    return None


def _field_not_fresh(
    game: frog_ast.Game,
    oracle: frog_ast.Method,
    if_stmt: frog_ast.IfStatement,
    field: frog_ast.Field,
) -> Optional[str]:
    """Why *field* may not hold an unread uniform draw when the second arm
    of *if_stmt* starts, or None."""
    name = field.name
    init = game.get_method("Initialize")
    if not _reusable_type(field.type, _written_names(game)):
        return (
            f"'{name}' has a type whose draws may differ between calls, or "
            "a function, map, set or optional type"
        )
    if _method_binds_name(init, name) or _method_binds_name(oracle, name):
        return f"a method binds the field's name '{name}'"
    for method in game.methods:
        if method.signature.name in ("Initialize", oracle.signature.name):
            continue
        if _references_name(method, name):
            return (
                f"method '{method.signature.name}' mentions '{name}', so it "
                "may read or change the field between the draw and its use"
            )
    if not _ends_with_fresh_draw(list(init.block.statements), field):
        return (
            f"Initialize does not end with '{name}' freshly drawn: the last "
            f"statement mentioning it must be '{name} <- {field.type};' "
            "at top level"
        )
    if not _ends_with_fresh_draw(list(if_stmt.blocks[0].statements), field):
        return (
            f"the first branch does not end every run with '{name}' freshly "
            f"drawn: its last statement mentioning it must be "
            f"'{name} <- {field.type};' at top level, with no return before"
        )
    if any(_references_name(s, name) for s in oracle.block.statements[2:]):
        return f"a statement after the if mentions '{name}'"
    return None


def _counter_guarded_fresh_field_reuse(
    game: frog_ast.Game, ctx: PipelineContext
) -> frog_ast.Game:
    """Let a chain step at ``count == h`` start from the field it overwrites.

    In an oracle that begins ``c = c + 1; if (c < h) {A} else if (c == h)
    {B} ...``, with ``c`` set to 0 once in Initialize and written nowhere
    else, and ``h`` an ``Int`` that cannot change, the call that takes B
    follows Initialize (when ``h`` is 1) or a call that took A (with count
    ``h - 1``). If Initialize and A both end with ``f <- T;`` and mention
    ``f`` no more, and no other method or later statement mentions ``f``,
    then ``f`` holds a uniform value nothing has read when B starts. A draw
    ``T v <- T;`` in B, followed by ``f = e;`` (``e`` not reading ``f``)
    before any other mention of ``f`` or any return, may then become
    ``T v = f;``: the old value of ``f`` is read nowhere else, so it is a
    uniform value independent of everything the adversary sees, just like a
    fresh draw.

    The rewrite fires only when ``f`` is read outside B (otherwise ``f`` is
    dead and other passes remove it) and when ``f``'s new value reads ``v``
    or a local computed from ``v`` (``y = F(v); f = y[0 : n];``), so
    equivalent games with uniform branches keep their local draws.
    """
    if not game.has_method("Initialize"):
        return game
    counter_fields = _find_counter_fields(game)
    if not counter_fields:
        return game
    for oracle in game.methods:
        if oracle.signature.name == "Initialize":
            continue
        matched = _counter_arm_guards(oracle, counter_fields)
        if matched is None:
            continue
        counter, bound, if_stmt = matched
        fields = [f for f in game.fields if f.name != counter]
        candidates = _reuse_candidates(if_stmt.blocks[1], fields)
        if not candidates:
            continue
        reason = _counter_is_monotone(game, oracle, counter) or _bound_is_constant(
            game, oracle, counter, bound, ctx
        )
        outside_second_branch: list[frog_ast.ASTNode] = [
            *if_stmt.conditions,
            if_stmt.blocks[0],
            *if_stmt.blocks[2:],
            *oracle.block.statements[2:],
        ]
        for j, field in candidates:
            why = reason or _field_not_fresh(game, oracle, if_stmt, field)
            if why is not None:
                ctx.near_misses.append(
                    NearMiss(
                        transform_name=_FRESH_REUSE,
                        reason=(
                            f"The draw in the '{counter} == {bound}' branch was "
                            f"not replaced by the field '{field.name}': {why}"
                        ),
                        location=None,
                        suggestion=None,
                        variable=field.name,
                        method=oracle.signature.name,
                    )
                )
                continue
            if not _reads_name(outside_second_branch, field.name):
                # The field is dead (only written): reading it would keep it.
                continue
            new_game = copy.deepcopy(game)
            new_oracle = new_game.get_method(oracle.signature.name)
            new_if = new_oracle.block.statements[1]
            assert isinstance(new_if, frog_ast.IfStatement)
            arm = list(new_if.blocks[1].statements)
            draw = arm[j]
            assert isinstance(draw, frog_ast.Sample)
            arm[j] = frog_ast.Assignment(
                draw.the_type, draw.var, frog_ast.Variable(field.name)
            )
            new_if.blocks[1] = frog_ast.Block(arm)
            return new_game
    return game


class CounterGuardedFreshFieldReuse(TransformPass):
    """Let a counter-guarded chain step start from the fresh field it
    overwrites (see :func:`_counter_guarded_fresh_field_reuse`)."""

    name = _FRESH_REUSE

    def apply(self, game: frog_ast.Game, ctx: PipelineContext) -> frog_ast.Game:
        return _counter_guarded_fresh_field_reuse(game, ctx)


class SinkUniformSampleTransformer(BlockTransformer):
    """Move a uniform sample from before an if/else into the branch that uses it.

    When a uniformly sampled variable is only referenced inside a single
    branch of a following if/else (and not in any condition or after the
    if/else), the sample is moved inside that branch.  This is always
    sound because uniform sampling is independent of the branch condition.
    """

    def __init__(self, ctx: PipelineContext | None = None) -> None:
        self.ctx = ctx
        self._current_method: frog_ast.Method | None = None
        # Names bound to runtime values in the game (fields, parameters,
        # locals): a draw from one of them may have an empty domain.
        self._value_names: set[str] | None = None

    def transform_game(self, game: frog_ast.Game) -> frog_ast.Game:
        self._value_names = dependencies.game_value_names(game)
        result = self._transform_children(game)
        assert isinstance(result, frog_ast.Game)
        return result

    def transform_method(self, method: frog_ast.Method) -> frog_ast.Method:
        # Capture the enclosing method so the sink guard can tell whether a
        # block-local sample variable escapes the block being transformed
        # (F-042). Descend normally afterwards.
        self._current_method = method
        result = self._transform_children(method)
        assert isinstance(result, frog_ast.Method)
        return result

    def _method_value_names(self) -> set[str]:
        if self._value_names is not None:
            return self._value_names
        method = self._current_method
        if method is None:
            return set()
        return {
            param.name for param in method.signature.parameters
        } | dependencies.bound_value_names(method.block)

    def _decline_empty_domain_near_miss(self, var_name: str) -> None:
        if self.ctx is not None:
            self.ctx.near_misses.append(
                NearMiss(
                    transform_name="Sink Uniform Sample",
                    reason=(
                        f"Sample '{var_name}' not sunk: its domain is a runtime "
                        f"value that may be empty, so the draw may not complete, "
                        f"and moving it would change the traces on which it "
                        f"fails to"
                    ),
                    location=None,
                    suggestion=None,
                    variable=var_name,
                    method=None,
                )
            )

    def _variable_escapes_block(self, block: frog_ast.Block, var_name: str) -> bool:
        """Defense-in-depth scope guard (F-042).

        A freshly *typed* sample (``Type x <- Type``) declares ``var_name`` with
        block-local scope, so the within-block liveness analysis below is exact
        for well-typed input -- per-block scoping (semantic_analysis) guarantees
        ``var_name`` is never referenced outside ``block``. If the enclosing
        method nonetheless references ``var_name`` outside ``block`` with no
        governing outer declaration, the AST is out of scope (the typechecker
        rejects it) and sinking would leave that outside use reading a variable
        now defined on only one path. Decline. On well-typed input this never
        fires (there are no such outside references), so it is pure
        defense-in-depth against a malformed AST reaching the pass directly."""
        method = self._current_method
        if method is None:
            return False
        refs_in_method = _count_name_references(method.block, var_name)
        refs_in_block = _count_name_references(block, var_name)
        if refs_in_method <= refs_in_block:
            return False  # no references outside this block -> safe to sink
        # Outside references exist. They are safe only if a *separate* outer
        # declaration governs them (legitimate shadowing); otherwise they would
        # bind to this block-local declaration -> escape.
        decls_in_method = _count_name_declarations(method.block, var_name)
        decls_in_block = _count_name_declarations(block, var_name)
        return decls_in_method <= decls_in_block

    def _decline_scope_near_miss(self, var_name: str) -> None:
        if self.ctx is not None:
            self.ctx.near_misses.append(
                NearMiss(
                    transform_name="Sink Uniform Sample",
                    reason=(
                        f"Sample '{var_name}' not sunk: the variable is "
                        f"referenced outside the block it would be sunk within, "
                        f"with no governing outer declaration (out of scope)"
                    ),
                    location=None,
                    suggestion=None,
                    variable=var_name,
                    method=None,
                )
            )

    def _decline_near_miss(self, var_name: str) -> None:
        if self.ctx is not None:
            self.ctx.near_misses.append(
                NearMiss(
                    transform_name="Sink Uniform Sample",
                    reason=(
                        f"Sample '{var_name}' not sunk: a name in its sampled "
                        f"type is written in the region it would be moved "
                        f"across, which would change its sampling domain"
                    ),
                    location=None,
                    suggestion=None,
                    variable=var_name,
                    method=None,
                )
            )

    def _transform_block_wrapper(self, block: frog_ast.Block) -> frog_ast.Block:
        for idx, stmt in enumerate(block.statements):
            if not (
                isinstance(stmt, frog_ast.Sample)
                and isinstance(stmt.var, frog_ast.Variable)
                and stmt.the_type is not None
            ):
                continue

            var_name = stmt.var.name

            # The very next non-sample statement must be an IfStatement,
            # and no intermediate statement may reference the variable.
            next_idx = idx + 1
            intermediate_refs_var = False
            while next_idx < len(block.statements) and isinstance(
                block.statements[next_idx], frog_ast.Sample
            ):
                if _references_name(block.statements[next_idx], var_name):
                    intermediate_refs_var = True
                    break
                next_idx += 1
            if intermediate_refs_var:
                continue
            if next_idx >= len(block.statements):
                continue
            next_stmt = block.statements[next_idx]
            if not isinstance(next_stmt, frog_ast.IfStatement):
                continue

            # Check var is not used in the condition or after the if
            used_in_condition = any(
                _references_name(c, var_name) for c in next_stmt.conditions
            )
            if used_in_condition:
                continue

            after_if = frog_ast.Block(block.statements[next_idx + 1 :])
            after_uses = _references_name(after_if, var_name)

            # Find which branches reference the variable
            using_branches: list[int] = []
            for bi, branch_block in enumerate(next_stmt.blocks):
                if _references_name(branch_block, var_name):
                    using_branches.append(bi)

            # RC5 domain-invariance: names in the moved sample's sampled type
            # parameterization. Determine the region the sample is moved across.
            sample_stmt = stmt

            if (len(using_branches) == 1 and not after_uses) or (
                not using_branches and after_uses
            ):
                # A draw from a runtime set value may have an empty domain and
                # then does not complete, which is observable: sinking it into
                # a branch, or past an `if` that may return, changes the traces
                # on which that happens. Draws from types are unaffected.
                if dependencies.is_possibly_empty_draw(
                    sample_stmt, self._method_value_names()
                ):
                    self._decline_empty_domain_near_miss(var_name)
                    continue

            if len(using_branches) == 1 and not after_uses:
                # F-042 scope guard: never sink a variable that escapes this
                # block (only reachable via a malformed, out-of-scope AST).
                if self._variable_escapes_block(block, var_name):
                    self._decline_scope_near_miss(var_name)
                    continue
                # Sink into the one branch that uses the variable. The sample
                # crosses the skipped intermediate statements [idx+1:next_idx];
                # if any of them writes a name in the sample's sampled type, the
                # domain would change at the new position. Decline.
                if not _domain_invariant_between(sample_stmt, idx + 1, next_idx, block):
                    self._decline_near_miss(var_name)
                    continue

                target_bi = using_branches[0]
                new_if = copy.deepcopy(next_stmt)
                new_if.blocks[target_bi] = (
                    frog_ast.Block([copy.deepcopy(stmt)]) + new_if.blocks[target_bi]
                )

                new_stmts = (
                    list(block.statements[:idx])
                    + list(block.statements[idx + 1 : next_idx])
                    + [new_if]
                    + list(block.statements[next_idx + 1 :])
                )
                return self.transform_block(frog_ast.Block(new_stmts))

            if not using_branches and after_uses:
                # F-042 scope guard: never sink a variable that escapes this
                # block (only reachable via a malformed, out-of-scope AST).
                if self._variable_escapes_block(block, var_name):
                    self._decline_scope_near_miss(var_name)
                    continue
                # Sink past the if-stmt: the sample is used only after the
                # if, and the if references nothing that involves the sample
                # variable (checked: not in conditions, not in any branch).
                # Moving a uniform sample past control flow that does not
                # observe it is sound (sampling is independent of branch
                # outcomes). Any early-return path in the if makes the
                # sample dead code anyway.
                #
                # RC5 domain-invariance: the sample crosses the skipped
                # intermediates AND the entire if-statement. If any of those
                # write a name in the sample's sampled type parameterization
                # (e.g. a branch ``n = 2;`` for a ``ModInt<n>`` sample), the
                # domain would re-evaluate at the new position. Decline.
                domain_safe = _domain_invariant_between(
                    sample_stmt, idx + 1, next_idx, block
                )
                if domain_safe:
                    names = _collect_type_parameter_names(sample_stmt.the_type)
                    if isinstance(sample_stmt.sampled_from, frog_ast.Type):
                        names |= _collect_type_parameter_names(sample_stmt.sampled_from)
                    if _statement_writes_any(next_stmt, names):
                        domain_safe = False
                if not domain_safe:
                    self._decline_near_miss(var_name)
                    continue

                new_stmts = (
                    list(block.statements[:idx])
                    + list(block.statements[idx + 1 : next_idx])
                    + [next_stmt, stmt]
                    + list(block.statements[next_idx + 1 :])
                )
                return self.transform_block(frog_ast.Block(new_stmts))

        return block


class SinkUniformSample(TransformPass):
    """Sink uniform samples into if-branches when only used in one branch."""

    name = "Sink Uniform Sample"

    def apply(self, game: frog_ast.Game, ctx: PipelineContext) -> frog_ast.Game:
        return SinkUniformSampleTransformer(ctx).transform(game)


class SimplifySplice(TransformPass):
    name = "Simplifying Splices"

    def apply(self, game: frog_ast.Game, ctx: PipelineContext) -> frog_ast.Game:
        return SimplifySpliceTransformer(ctx.variables).transform(game)


class MergeUniformSamples(TransformPass):
    name = "Merge Uniform Samples"

    def apply(self, game: frog_ast.Game, ctx: PipelineContext) -> frog_ast.Game:
        return MergeUniformSamplesTransformer(ctx.variables, ctx).transform(game)


class MergeProductSamples(TransformPass):
    name = "Merge Product Samples"

    def apply(self, game: frog_ast.Game, ctx: PipelineContext) -> frog_ast.Game:
        return MergeProductSamplesTransformer(ctx).transform(game)


class SplitUniformSamples(TransformPass):
    name = "Split Uniform Samples"

    def apply(self, game: frog_ast.Game, ctx: PipelineContext) -> frog_ast.Game:
        return SplitUniformSampleTransformer(ctx.variables, ctx).transform(game)


class _IndexToComponent(Transformer):
    """Replaces ``v[i]`` (constant ``i``) by the component variable ``names[i]``."""

    def __init__(self, var_name: str, names: list[str]) -> None:
        self.var_name = var_name
        self.names = names

    def transform_ast_node(self, exp: frog_ast.ASTNode) -> Optional[frog_ast.ASTNode]:
        if (
            isinstance(exp, frog_ast.ArrayAccess)
            and isinstance(exp.the_array, frog_ast.Variable)
            and exp.the_array.name == self.var_name
            and isinstance(exp.index, frog_ast.Integer)
            and 0 <= exp.index.num < len(self.names)
        ):
            return frog_ast.Variable(self.names[exp.index.num])
        return None


class SplitProductSampleTransformer(BlockTransformer):
    """Splits ``[T0, ..., Tn] v <- [T0, ..., Tn];`` into one sample per
    component when every later use of ``v`` is ``v[i]`` with a constant
    ``i`` and ``v`` is never written again.

    Sound: the uniform distribution on a product of types is the product of
    the uniform distributions on the components, so the components of one
    product draw are independent uniform draws.

    Each component is a new local named ``v@i``, or another fresh name when
    the game already binds or mentions ``v@i`` (a field ExpandTuple made from
    a product field ``v``, a bare declaration from SplitBareTupleDeclarations):
    reusing it would capture that binding's reads (F-369).
    """

    def __init__(self, names_in_game: set[str]) -> None:
        self.names_in_game = names_in_game
        self.taken: set[str] = set(names_in_game)

    def transform_method(self, method: frog_ast.Method) -> frog_ast.Method:
        # The components are locals of this method: fresh against every name
        # of the game and the components already made in this method.
        self.taken = set(self.names_in_game)
        return self._transform_children(method)

    def _transform_block_wrapper(self, block: frog_ast.Block) -> frog_ast.Block:
        statements = list(block.statements)
        for index, statement in enumerate(statements):
            if not (
                isinstance(statement, frog_ast.Sample)
                and isinstance(statement.var, frog_ast.Variable)
                and isinstance(statement.the_type, frog_ast.ProductType)
            ):
                continue
            # The domain is the product type itself (a ProductType, or a
            # Tuple of types when written in the source), never a value.
            components = frog_ast.tuple_literal_values(statement.sampled_from)
            if components is None or list(components) != list(statement.the_type.types):
                continue
            name = statement.var.name
            types = list(statement.the_type.types)
            rest = frog_ast.Block(statements[index + 1 :])
            if reassigns_or_rebinds({name}, rest):
                continue
            taken = set(self.taken)
            names = [fresh_name(f"{name}@{i}", taken) for i in range(len(types))]
            new_rest = _IndexToComponent(name, names).transform(rest)
            if name in referenced_variable_names(new_rest):
                continue
            self.taken = taken
            samples: list[frog_ast.Statement] = [
                frog_ast.Sample(
                    copy.deepcopy(component),
                    frog_ast.Variable(n),
                    cast(frog_ast.Expression, copy.deepcopy(component)),
                )
                for n, component in zip(names, types)
            ]
            return self.transform_block(
                frog_ast.Block(statements[:index] + samples + list(new_rest.statements))
            )
        return frog_ast.Block([self.transform(statement) for statement in statements])


class SplitProductSample(TransformPass):
    name = "Split Product Sample"

    def apply(self, game: frog_ast.Game, ctx: PipelineContext) -> frog_ast.Game:
        return SplitProductSampleTransformer(game_names(game)).transform(game)
