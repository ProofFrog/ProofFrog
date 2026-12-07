# pylint: disable=duplicate-code
# Counting/search patterns shared with algebraic uniform sampling transformers.
"""Inlining and assignment passes: redundant copy, inline single-use, collapse.

These passes reduce the number of local variables by inlining definitions,
collapsing assignment chains, and eliminating redundant copies, bringing the
AST closer to its minimal canonical form.
"""

from __future__ import annotations

import copy
import functools
from collections.abc import Callable, Sequence
from typing import Optional

from .. import frog_ast
from ..visitors import (
    BlockTransformer,
    NameTypeMap,
    SearchVisitor,
    SubstitutionTransformer,
    Visitor,
    ReplaceTransformer,
    VariableCollectionVisitor,
    referenced_variable_names,
    reassigns_or_rebinds,
    lvalue_base_name,
)
from ._base import (
    method_bound_names as _method_bound_names,
    TransformPass,
    PipelineContext,
    has_nondeterministic_call,
    NearMiss,
    _lookup_primitive_method,
    may_return_before,
    note_type_snapshot,
    type_snapshot_names,
)
from ._coercion import coercing_store_names_for, note_coercing_store
from .alpha_rename import block_binder_names
from ._definedness import (
    calls_game_method,
    initialize_unassigned_fields,
    method_binder_counts,
)


def _contains_potential_undefined_read(node: frog_ast.ASTNode) -> bool:
    """True if *node* contains a map/array index access ``M[k]``.

    Reading an absent map key or an out-of-bounds array index returns an
    unspecified value and cannot fail (FROGLANG_REFERENCE.md section 6.9), so
    relocating such a read across control flow is sound. The passes that
    consult this helper (HoistDuplicateBranchCall, InlineLocalTupleLiteral)
    still decline to hoist, drop or move one, a caution from before that rule
    was stated that costs only completeness.
    """
    return (
        SearchVisitor(lambda n: isinstance(n, frog_ast.ArrayAccess)).visit(node)
        is not None
    )


def _projected_in_next_statement(
    remaining: frog_ast.Block, name: str, index: int
) -> bool:
    """True if ``name[index]`` is read by the first statement of *remaining*,
    and that statement is not a branch or a loop.

    An expression substituted for such a use is evaluated on exactly the
    traces that reach the statement before it, so moving it there from the
    preceding statement keeps a map or array read where it was.
    """
    if not remaining.statements:
        return False
    first = remaining.statements[0]
    if isinstance(
        first, (frog_ast.IfStatement, frog_ast.NumericFor, frog_ast.GenericFor)
    ):
        return False

    def is_projection(node: frog_ast.ASTNode) -> bool:
        return (
            isinstance(node, frog_ast.ArrayAccess)
            and isinstance(node.the_array, frog_ast.Variable)
            and node.the_array.name == name
            and isinstance(node.index, frog_ast.Integer)
            and node.index.num == index
        )

    return SearchVisitor(is_projection).visit(first) is not None


def _use_inside_loop(node: frog_ast.ASTNode, name: str) -> bool:
    """True if *name* is referenced inside a for-loop body within *node*.

    A single SYNTACTIC use of a variable inside a loop is DYNAMICALLY
    evaluated once per iteration. Inlining a non-deterministic expression into
    such a use multiplies its draw (one sample becomes q i.i.d. samples), so a
    single-use inliner must decline when the (declaration-external) use sits
    inside a loop and the inlined expression is non-deterministic (audit
    F-148/F-156/F-162).
    """
    found = False

    def _check(n: frog_ast.ASTNode) -> bool:
        nonlocal found
        if isinstance(n, (frog_ast.NumericFor, frog_ast.GenericFor)) and (
            SearchVisitor(
                lambda x: isinstance(x, frog_ast.Variable) and x.name == name
            ).visit(n.block)
            is not None
        ):
            found = True
        return False

    SearchVisitor(_check).visit(node)
    return found


def _binder_captures_free_var(
    use_stmt: frog_ast.ASTNode, free_var_names: set[str], var_name: str
) -> bool:
    """True if inlining an expression into *use_stmt* would capture a free var.

    A ``for`` binder inside *use_stmt* whose name is one of the inlined
    expression's *free_var_names*, and whose body contains the use of
    *var_name*, would rebind that free variable: after inlining, the free
    variable reads the loop binder instead of its original binding (audit
    F-150 -- `v = i + 1; for (Int i = ...) { ... v ... }`). AlphaRename leaves
    loop binders in place, so this capture survives canonicalization.
    """

    def _check(node: frog_ast.ASTNode) -> bool:
        if isinstance(node, frog_ast.NumericFor):
            binder = node.name
        elif isinstance(node, frog_ast.GenericFor):
            binder = node.var_name
        else:
            return False
        return binder in free_var_names and _use_inside_loop(node, var_name)

    return SearchVisitor(_check).visit(use_stmt) is not None


def _holds_variable(node: frog_ast.ASTNode, name: str) -> bool:
    """True if *node* contains a reference to the variable *name*."""
    return (
        SearchVisitor(
            lambda n: isinstance(n, frog_ast.Variable) and n.name == name
        ).visit(node)
        is not None
    )


def written_before_use_within(
    statement: frog_ast.Statement, var_name: str, names: set[str]
) -> bool:
    """True if a write to a name in *names* can run, inside *statement*,
    before the read of *var_name* that *statement* holds.

    A scan of the statements strictly between a definition and the statement
    holding its use stops before that statement, but a compound statement
    can itself run a write before the use (F-149). See
    :func:`written_before_reached_within` for the region.
    """
    return written_before_reached_within(
        statement, functools.partial(_holds_variable, name=var_name), names
    )


def written_before_reached_within(
    statement: frog_ast.Statement,
    holds: Callable[[frog_ast.ASTNode], bool],
    names: set[str],
) -> bool:
    """True if a write to a name in *names* can run, inside *statement*,
    before one of the evaluation points that *statement* holds, where
    ``holds(node)`` tells whether *node* holds such a point (a use of a
    variable, or one of a group of calls):

    - in a block, a statement before the last one holding a point (each runs
      before that point);
    - in an ``if``, a statement earlier in a branch that holds a point
      (evaluating a condition writes nothing, and only one branch runs);
    - in a loop, a write anywhere in the loop (or a binder of the name),
      since an iteration's writes run before the next iteration's points. A
      point in the loop header counts too: the reference does not say that a
      bound or the iterated collection is evaluated only once.

    Any other statement evaluates everything it reads before its own write.
    Writes are found by :func:`reassigns_or_rebinds` (element and field
    writes, ``<-uniq`` insertions, rebinding declarations and binders).
    """
    if isinstance(statement, frog_ast.Block):
        holding = [
            index for index, inner in enumerate(statement.statements) if holds(inner)
        ]
        last = holding[-1] if holding else len(statement.statements)
        if any(
            reassigns_or_rebinds(names, inner) for inner in statement.statements[:last]
        ):
            return True
        return bool(holding) and written_before_reached_within(
            statement.statements[last], holds, names
        )
    if isinstance(statement, frog_ast.IfStatement):
        return any(
            written_before_reached_within(block, holds, names)
            for block in statement.blocks
            if holds(block)
        )
    if isinstance(statement, (frog_ast.NumericFor, frog_ast.GenericFor)):
        return reassigns_or_rebinds(names, statement)
    return False


def _is_loop_binder(node: frog_ast.ASTNode, name: str) -> bool:
    """True if *name* is bound by a ``for`` binder anywhere within *node*."""

    def _check(n: frog_ast.ASTNode) -> bool:
        return (isinstance(n, frog_ast.NumericFor) and n.name == name) or (
            isinstance(n, frog_ast.GenericFor) and n.var_name == name
        )

    return SearchVisitor(_check).visit(node) is not None


def _name_shadowed_in_method(method: frog_ast.Method, name: str) -> bool:
    """True if *method* introduces a local binding for *name* (parameter,
    typed local declaration, or ``for`` binder) that shadows a same-named game
    field. Name-based movers that splice a bare ``Variable(field)`` (or
    rewrite ``field[k]``) must decline for such a method, else the spliced
    reference is captured by the local binding (audit RC4:
    F-178/F-190). A plain field write does not shadow -- see
    :func:`_method_bound_names`."""
    return name in _method_bound_names(method)


def _stmt_mutates_var(node: frog_ast.ASTNode, name: str) -> bool:
    """True if statement *node* mutates the variable *name*.

    Covers a direct/element/slice/field write (peeled via ``lvalue_base_name``,
    so ``M[k]=v`` / ``X.f=v`` count) AND a ``<-uniq[S]`` draw that implicitly
    inserts the sampled value into its exclusion set ``S`` -- so when *name* is
    ``S`` (or a base of it), the draw grows it and counts as a write (RC2 uniq
    growth; ruling 6.6). The `\\`-set-minus form does NOT grow its set and is
    excluded via ``surface_form``. Also counts a ``for`` binder
    (``NumericFor`` / ``GenericFor``) that rebinds *name*, shadowing it inside
    the loop body (F-183/F-188): the interference scans substitute structurally
    and are not scope-aware, so a binder capturing the name must block the
    rewrite.

    This is the single write-detector for the inlining passes' interference /
    stability scans; using it keeps every scan complete on both blind spots at
    once (audit A.1 element writes + A.2 uniq insertion + loop-binder capture).
    """
    if isinstance(
        node, (frog_ast.Assignment, frog_ast.Sample, frog_ast.UniqueSample)
    ) and (lvalue_base_name(node.var) == name):
        return True
    if (
        isinstance(node, frog_ast.UniqueSample)
        and node.surface_form == "uniq"
        and name in referenced_variable_names(node.unique_set)
    ):
        return True
    if isinstance(node, frog_ast.NumericFor) and node.name == name:
        return True
    if isinstance(node, frog_ast.GenericFor) and node.var_name == name:
        return True
    return False


class _VarCountVisitor(Visitor[int]):
    """Count occurrences of a variable name in an AST subtree."""

    def __init__(self, var_name: str) -> None:
        self._name = var_name
        self._count = 0

    def result(self) -> int:
        return self._count

    def leave_variable(self, var: frog_ast.Variable) -> None:
        if var.name == self._name:
            self._count += 1


# ---------------------------------------------------------------------------
# Transformer classes (moved from visitors.py)
# ---------------------------------------------------------------------------


class RedundantCopyTransformer(BlockTransformer):
    """Eliminates redundant variable copies by substituting the original.

    When a typed assignment ``Type v = w`` creates a simple copy, ``v`` is
    never reassigned afterward, and ``w`` still holds the copied value at
    every read of ``v``, all uses of ``v`` are replaced with ``w`` and the
    copy assignment is removed. ``w`` may be written later: the reads of
    ``v`` must then all come before the first statement that writes or
    rebinds ``w``, or sit in the value of that statement when it is the
    plain overwrite ``w = e;`` (``e`` is evaluated before the store).

    Example::

        BitString<n> ct = c;
        return ct;
      becomes:
        return c;

    and (the copy an inlined callee makes of the value it updates)::

        ModInt<q> old = s;
        s = old + d;
      becomes:
        s = s + d;

    A copy that converts its source (``ModInt<q> v = w;`` with ``w : Int``
    holds ``w`` reduced modulo ``q``) is not redundant; the names such a
    store writes are passed in *coercing* (F-356).
    """

    def __init__(
        self,
        coercing: frozenset[str] = frozenset(),
        ctx: PipelineContext | None = None,
        snapshots: frozenset[str] = frozenset(),
    ) -> None:
        self.coercing = coercing
        # F-420: locals a type names whose value reads a changing variable.
        self.snapshots = snapshots
        self.ctx = ctx

    def _transform_block_wrapper(
        self,
        block: frog_ast.Block,
    ) -> frog_ast.Block:
        for index, statement in enumerate(block.statements):
            # A redundant copy is a plain typed alias ``T v = w;``.
            #
            # F-181: a SAMPLE ``v <- w`` is NOT a copy -- it is a genuine
            # uniform draw (ruling 7.A.8 / SEMANTICS 4.2: sampling from a set
            # variable draws a uniform element). The old ``elif`` treated
            # ``v <- w`` (with ``w`` assigned earlier) as a copy and deleted the
            # draw, substituting the whole set ``w`` for the random element --
            # erasing the randomness (advantage >= 1/2). Only the assignment
            # form is a copy.
            if (
                isinstance(statement, frog_ast.Assignment)
                and statement.the_type is not None
                and isinstance(statement.var, frog_ast.Variable)
                and isinstance(statement.value, frog_ast.Variable)
            ):
                copy_name = statement.var.name
                original_name = statement.value.name
            else:
                continue

            # F-356: `ModInt<q> v = w;` with `w : Int` holds `w mod q`.
            if copy_name in self.coercing:
                note_coercing_store(
                    self.ctx, "Remove Redundant Copies", copy_name, statement.origin
                )
                continue
            if copy_name in self.snapshots:
                note_type_snapshot(
                    self.ctx, "Remove Redundant Copies", copy_name, statement.origin
                )
                continue

            # Self-assignment (e.g., r = r after inlining): just remove it
            if copy_name == original_name:
                return self.transform_block(
                    frog_ast.Block(
                        list(block.statements[:index])
                        + list(block.statements[index + 1 :])
                    )
                )

            def written_to(copy_name: str, node: frog_ast.ASTNode) -> bool:
                # F-179 element/slice/field write + F-180 `<-uniq[S]` growth of
                # the copy source S: both via the shared `_stmt_mutates_var`.
                return _stmt_mutates_var(node, copy_name)

            remaining_block = frog_ast.Block(list(block.statements[index + 1 :]))
            was_written = SearchVisitor[frog_ast.Variable](
                functools.partial(written_to, copy_name)
            ).visit(remaining_block)
            if was_written:
                continue
            original_reassigned = SearchVisitor[frog_ast.Variable](
                functools.partial(written_to, original_name)
            ).visit(remaining_block)
            # When the original is written later, the copy still holds the
            # original's value up to that write. The copy is then redundant
            # only if every read of it happens before the write.
            span = len(remaining_block.statements)
            if original_reassigned:
                read_span = _copy_reads_before_overwrite(
                    remaining_block.statements, copy_name, original_name
                )
                if read_span is None:
                    if self.ctx is not None:
                        self.ctx.near_misses.append(
                            NearMiss(
                                transform_name="Remove Redundant Copies",
                                reason=(
                                    f"Cannot remove copy '{copy_name}' of "
                                    f"'{original_name}': the copy is read after "
                                    f"'{original_name}' is written"
                                ),
                                location=statement.origin,
                                suggestion=(
                                    f"Read '{copy_name}' only before the write to "
                                    f"'{original_name}' (or in the value that "
                                    f"overwrites it)"
                                ),
                                variable=copy_name,
                                method=None,
                            )
                        )
                    continue
                span = read_span

            def copy_used(copy_name: str, node: frog_ast.ASTNode) -> bool:
                return isinstance(node, frog_ast.Variable) and node.name == copy_name

            head = frog_ast.Block(list(remaining_block.statements[:span]))
            while True:
                copy_found = SearchVisitor[frog_ast.Variable](
                    functools.partial(copy_used, copy_name)
                ).visit(head)
                if copy_found is None:
                    break
                head = ReplaceTransformer(
                    copy_found, frog_ast.Variable(original_name)
                ).transform(head)

            return self.transform_block(
                frog_ast.Block(
                    list(block.statements[:index])
                    + list(head.statements)
                    + list(remaining_block.statements[span:])
                )
            )
        return block


def _copy_reads_before_overwrite(
    statements: Sequence[frog_ast.Statement], copy_name: str, original_name: str
) -> int | None:
    """How many of *statements* (those after ``T copy = original;``) read the
    copy while the original still holds the copied value, or ``None``.

    The original is written by a later statement. Let ``S_j`` be the first
    statement that writes or rebinds it (nested writes count). Reading
    ``original`` in place of ``copy`` is exact in ``S_0 .. S_{j-1}``, and in
    the value of ``S_j`` when ``S_j`` is the plain overwrite ``original = e;``
    (``e`` is evaluated before the store). The copy may not be read anywhere
    after that. Returns the length of the prefix to rewrite (``j`` or
    ``j + 1``), or ``None`` when some read of the copy sees a changed
    original.
    """

    def reads_copy(node: frog_ast.ASTNode) -> bool:
        return copy_name in referenced_variable_names(node)

    for j, statement in enumerate(statements):
        if not reassigns_or_rebinds({original_name}, statement):
            continue
        if not any(reads_copy(later) for later in statements[j:]):
            return j
        if any(reads_copy(later) for later in statements[j + 1 :]):
            return None
        if (
            isinstance(statement, frog_ast.Assignment)
            and statement.the_type is None
            and isinstance(statement.var, frog_ast.Variable)
            and statement.var.name == original_name
        ):
            return j + 1
        return None
    return None


class InlineSingleUseVariableTransformer(BlockTransformer):
    """Inlines a declaration `Type v = expr` when v is used exactly once in
    subsequent statements and no variable free in expr can be modified
    between the declaration and that single use site, including inside the
    branch or loop that holds the use (F-149).

    This is more general than RedundantCopyTransformer, which only handles
    simple variable copies (where expr is a plain Variable).

    Example:
        v3 = v1 + G.evaluate(v2);
        return v3 + mL;
    becomes:
        return v1 + G.evaluate(v2) + mL;
    """

    def __init__(
        self,
        ctx: PipelineContext | None = None,
        coercing: frozenset[str] = frozenset(),
        snapshots: frozenset[str] = frozenset(),
    ) -> None:
        self.ctx = ctx
        self.coercing = coercing
        # F-420: locals a type names whose value reads a changing variable.
        self.snapshots = snapshots

    def _transform_block_wrapper(self, block: frog_ast.Block) -> frog_ast.Block:
        for index, statement in enumerate(block.statements):
            if not (
                isinstance(statement, frog_ast.Assignment)
                and statement.the_type is not None
                and isinstance(statement.var, frog_ast.Variable)
                and not isinstance(statement.value, frog_ast.Variable)
                # Tuple literals are handled by ExpandTupleTransformer; inlining
                # them prematurely breaks that pipeline (e.g. c=[a,b]; return c[0]).
                and not isinstance(statement.value, frog_ast.Tuple)
            ):
                continue

            var_name = statement.var.name
            expr = statement.value

            # F-356: `ModInt<q> v = e;` with `e : Int` holds `e mod q`.
            if var_name in self.coercing:
                note_coercing_store(
                    self.ctx, "Inline Single-Use Variable", var_name, statement.origin
                )
                continue
            if var_name in self.snapshots:
                note_type_snapshot(
                    self.ctx, "Inline Single-Use Variables", var_name, statement.origin
                )
                continue

            def uses_var(name: str, node: frog_ast.ASTNode) -> bool:
                return isinstance(node, frog_ast.Variable) and node.name == name

            # The scans below only read the suffix. ReplaceTransformer builds
            # new nodes on a hit, so the original statements can be shared.
            remaining_block = frog_ast.Block(list(block.statements[index + 1 :]))

            # Skip if var is reassigned anywhere in remaining (element/field
            # writes and <-uniq insertion count too, via the shared scanner).
            if reassigns_or_rebinds({var_name}, remaining_block):
                continue

            # Find the first use of var in remaining_block
            first_use_idx = None
            for i, s in enumerate(remaining_block.statements):
                if (
                    SearchVisitor(functools.partial(uses_var, var_name)).visit(s)
                    is not None
                ):
                    first_use_idx = i
                    break

            if first_use_idx is None:
                continue  # var not used; other transformers will clean it up

            # Count total occurrences of var in remaining_block.
            total_uses = _VarCountVisitor(var_name).visit(remaining_block)

            if total_uses != 1:
                if total_uses > 1 and self.ctx is not None:
                    self.ctx.near_misses.append(
                        NearMiss(
                            transform_name="Inline Single-Use Variable",
                            reason=(
                                f"Cannot inline '{var_name}': "
                                f"used {total_uses} times (need exactly 1)"
                            ),
                            location=statement.origin,
                            suggestion=(
                                f"If '{var_name}' should be inlined, restructure "
                                f"so it is used only once"
                            ),
                            variable=var_name,
                            method=None,
                        )
                    )
                continue

            # F-148: the single syntactic use may sit inside a loop the
            # declaration is not in, so it is dynamically evaluated once per
            # iteration. Inlining a NON-DETERMINISTIC expr there multiplies its
            # draw (`c=E.Enc(k,m); for(...){L[i]=c}` -- all L equal -- becomes
            # `for(...){L[i]=E.Enc(k,m)}` -- fresh each). Decline.
            proof_ns = self.ctx.proof_namespace if self.ctx is not None else {}
            proof_lets = self.ctx.proof_let_types if self.ctx is not None else None
            if has_nondeterministic_call(
                expr, proof_ns, proof_lets
            ) and _use_inside_loop(remaining_block.statements[first_use_idx], var_name):
                if self.ctx is not None:
                    self.ctx.near_misses.append(
                        NearMiss(
                            transform_name="Inline Single-Use Variable",
                            reason=(
                                f"Cannot inline '{var_name}': its single use is "
                                f"inside a loop, so inlining the non-deterministic "
                                f"expression would draw a fresh value per iteration"
                            ),
                            location=statement.origin,
                            suggestion=None,
                            variable=var_name,
                            method=None,
                        )
                    )
                continue

            # Collect free variables in expr (complete read-set: sees variables
            # under FieldAccess such as `M` in `|M.keys|`) and check none are
            # mutated between the declaration and the single use site -- where a
            # mutation is any element/slice/field write, a <-uniq insertion, or a
            # loop-binder rebind.
            free_var_names = referenced_variable_names(expr)
            intermediate = frog_ast.Block(
                list(remaining_block.statements[:first_use_idx])
            )
            modified_free_vars = [
                name
                for name in sorted(free_var_names)
                if reassigns_or_rebinds({name}, intermediate)
            ]
            if modified_free_vars:
                if self.ctx is not None:
                    self.ctx.near_misses.append(
                        NearMiss(
                            transform_name="Inline Single-Use Variable",
                            reason=(
                                f"Cannot inline '{var_name}': free variable(s) "
                                f"{', '.join(repr(v) for v in modified_free_vars)} "
                                f"modified between declaration and use"
                            ),
                            location=statement.origin,
                            suggestion=(
                                f"Reorder statements so that "
                                f"{', '.join(repr(v) for v in modified_free_vars)} "
                                f"{'is' if len(modified_free_vars) == 1 else 'are'} "
                                f"not modified between the declaration and use "
                                f"of '{var_name}'"
                            ),
                            variable=var_name,
                            method=None,
                        )
                    )
                continue

            # F-150: the intermediate-block scan above stops before the use
            # statement, so it misses a for-binder INSIDE the use statement
            # that shadows a free variable of expr. Inlining under such a
            # binder captures the free variable (it would read the loop binder
            # instead of its outer binding). Decline.
            if _binder_captures_free_var(
                remaining_block.statements[first_use_idx], free_var_names, var_name
            ):
                if self.ctx is not None:
                    self.ctx.near_misses.append(
                        NearMiss(
                            transform_name="Inline Single-Use Variable",
                            reason=(
                                f"Cannot inline '{var_name}': a loop binder at the "
                                f"use site shadows a free variable of the inlined "
                                f"expression, which would capture it"
                            ),
                            location=statement.origin,
                            suggestion=None,
                            variable=var_name,
                            method=None,
                        )
                    )
                continue

            # F-149: the scan above also stops before the statement holding
            # the use. When that statement is a branch or a loop, a write to
            # a free variable of expr inside it can run before the use: then
            # the inlined expression would read the new value. Decline.
            written_inside = [
                name
                for name in sorted(free_var_names)
                if written_before_use_within(
                    remaining_block.statements[first_use_idx], var_name, {name}
                )
            ]
            if written_inside:
                if self.ctx is not None:
                    names_text = ", ".join(repr(v) for v in written_inside)
                    self.ctx.near_misses.append(
                        NearMiss(
                            transform_name="Inline Single-Use Variable",
                            reason=(
                                f"Cannot inline '{var_name}': free variable(s) "
                                f"{names_text} may be modified inside the "
                                f"statement that uses '{var_name}', before the use "
                                f"(earlier in its branch, or in the loop body "
                                f"around it)"
                            ),
                            location=statement.origin,
                            suggestion=(
                                f"Keep '{var_name}' as a local, or move the write "
                                f"to {names_text} after the use of '{var_name}'"
                            ),
                            variable=var_name,
                            method=None,
                        )
                    )
                continue

            # Perform the inlining: replace every occurrence of var in
            # remaining_block with expr (there is exactly one, verified above)
            expr_copy = copy.deepcopy(expr)
            while True:
                var_node = SearchVisitor(functools.partial(uses_var, var_name)).visit(
                    remaining_block
                )
                if var_node is None:
                    break
                remaining_block = ReplaceTransformer(
                    var_node, copy.deepcopy(expr_copy)
                ).transform(remaining_block)

            # Rebuild: remove the declaration, keep the updated remaining block
            new_block = frog_ast.Block(
                list(block.statements[:index]) + list(remaining_block.statements)
            )
            return self.transform_block(new_block)

        return block


class IfSplitBranchAssignmentTransformer(BlockTransformer):
    """Moves subsequent statements into if-else branches when all branches
    assign the same variable.

    When an if-else has every branch ending with an assignment to the same
    variable ``x``, and subsequent statements use ``x`` without reassigning
    it, those subsequent statements are moved into each branch with ``x``
    replaced by the branch's assigned value.

    Example::

        if (C) { x = A; } else { x = B; }
        return f(x);
      becomes:
        if (C) { return f(A); } else { return f(B); }
    """

    def __init__(
        self,
        ctx: PipelineContext | None = None,
        field_names: set[str] | None = None,
        coercing: frozenset[str] = frozenset(),
    ) -> None:
        self.ctx = ctx
        # Game field names. The rewrite drops each branch's trailing `x = A`
        # assignment (keeping only its value). For a field that store persists
        # across oracle calls and is observable, so dropping it is unsound
        # (F-159); the pass fires only for locals.
        self._field_names: set[str] = field_names or set()
        # F-356: names some store converts into a ModInt; `x = A` then holds
        # `A` reduced modulo the modulus, so `A` cannot replace `x`.
        self._coercing = coercing

    def _transform_block_wrapper(self, block: frog_ast.Block) -> frog_ast.Block:
        for index, statement in enumerate(block.statements):
            if not isinstance(statement, frog_ast.IfStatement):
                continue
            if not statement.has_else_block():
                continue

            # Check all branches end with an assignment to the same variable.
            var_name: str | None = None
            branch_values: list[frog_ast.Expression] = []
            all_match = True
            for blk in statement.blocks:
                if not blk.statements:
                    all_match = False
                    break
                last = blk.statements[-1]
                if not (
                    isinstance(last, frog_ast.Assignment)
                    and isinstance(last.var, frog_ast.Variable)
                ):
                    all_match = False
                    break
                if var_name is None:
                    var_name = last.var.name
                elif last.var.name != var_name:
                    all_match = False
                    break
                branch_values.append(last.value)

            if not all_match or var_name is None:
                continue

            # F-159: the rewrite drops each branch's trailing `var = value`
            # store. If `var` is a game field, that store is observable across
            # oracle calls, so dropping it changes behaviour -- decline.
            if var_name in self._field_names:
                continue

            if var_name in self._coercing:
                note_coercing_store(
                    self.ctx, "If-Split Branch Assignment", var_name, statement.origin
                )
                continue

            # Must have subsequent statements
            subsequent = block.statements[index + 1 :]
            if not subsequent:
                continue

            # Variable must not be reassigned in subsequent statements
            def is_written_to(name: str, node: frog_ast.ASTNode) -> bool:
                # F-161: peel the l-value so an element/slice/field write
                # (`v[i] = e`) counts as a reassignment and blocks the branch
                # substitution.
                return (
                    isinstance(
                        node,
                        (
                            frog_ast.Assignment,
                            frog_ast.Sample,
                            frog_ast.UniqueSample,
                        ),
                    )
                    and lvalue_base_name(node.var) == name
                )

            if (
                SearchVisitor(functools.partial(is_written_to, var_name)).visit(
                    frog_ast.Block(list(subsequent))
                )
                is not None
            ):
                continue

            # F-160: substitution moves each branch value's evaluation from the
            # branch point to every use of `var_name` in the tail. If a FREE
            # VARIABLE of any branch value is reassigned/rebound in the tail,
            # the substituted value would read the mutated variable instead of
            # its branch-time value (`x = y; y = y + 1; return x` -- x captured
            # the OLD y). Decline when the tail could change a branch value.
            value_free_vars: set[str] = set()
            for v in branch_values:
                value_free_vars |= referenced_variable_names(v)
            if value_free_vars and reassigns_or_rebinds(
                value_free_vars, frog_ast.Block(list(subsequent))
            ):
                continue

            # If any branch value contains a non-deterministic call,
            # the variable must be used at most once in subsequent code.
            # Otherwise substitution would duplicate the call, changing
            # single-evaluation to multi-evaluation semantics.
            proof_ns: frog_ast.Namespace = self.ctx.proof_namespace if self.ctx else {}
            proof_let_types = self.ctx.proof_let_types if self.ctx else None
            has_nondet = any(
                has_nondeterministic_call(v, proof_ns, proof_let_types)
                for v in branch_values
            )
            if has_nondet:
                counter = _VarCountVisitor(var_name)
                counter.visit(frog_ast.Block(list(subsequent)))
                if counter.result() > 1:
                    continue
                # F-162: a single SYNTACTIC use inside a loop is evaluated once
                # per iteration, so substituting a non-deterministic branch
                # value there multiplies its draw (`if(c){x=p.f(0)}...;
                # for(i){M[i]=x}` -- all M equal -- becomes
                # `if(c){for(i){M[i]=p.f(0)}}...` -- fresh each). Decline.
                if _use_inside_loop(frog_ast.Block(list(subsequent)), var_name):
                    continue

            # Build new blocks: for each branch, replace trailing assignment
            # with subsequent statements where var is substituted by value
            new_blocks: list[frog_ast.Block] = []
            for blk_idx, blk in enumerate(statement.blocks):
                prefix = list(blk.statements[:-1])
                value = branch_values[blk_idx]
                ast_map = frog_ast.ASTMap[frog_ast.ASTNode](identity=False)
                ast_map.set(frog_ast.Variable(var_name), copy.deepcopy(value))
                substituted = SubstitutionTransformer(ast_map).transform(
                    copy.deepcopy(frog_ast.Block(list(subsequent)))
                )
                new_blocks.append(frog_ast.Block(prefix + list(substituted.statements)))

            new_if = frog_ast.IfStatement(list(statement.conditions), new_blocks)
            # Also remove the declaration of var_name before the if, if any
            prior = list(block.statements[:index])
            cleaned_prior: list[frog_ast.Statement] = []
            for s in prior:
                if isinstance(s, frog_ast.VariableDeclaration) and s.name == var_name:
                    continue
                cleaned_prior.append(s)

            return self.transform_block(frog_ast.Block(cleaned_prior + [new_if]))

        return block


class InlineMultiUsePureExpressionTransformer(BlockTransformer):
    """Inlines a declaration ``Type v = expr`` when expr is a deterministic
    (function-call-free, or deterministic-only) expression, even if v is
    used more than once.

    Unlike ``InlineSingleUseVariableTransformer`` (which only inlines
    single-use variables), this pass handles multi-use variables by
    duplicating the expression at each use site.  This is safe because
    the expression contains no non-deterministic function calls and no
    free variable of the expression is reassigned anywhere after the
    declaration.

    This pass normalises the canonical form so that a multi-use pure
    expression is always represented inline rather than via a named
    variable, regardless of whether the source code named it.

    Expressions containing ``ArrayAccess`` or ``Slice`` nodes are excluded
    because inlining them spreads references to the indexed variable,
    which blocks other transforms (XOR simplification, dead code
    elimination, single-use inlining of the base variable).

    Example::

        BitString<N> v = a || b;
        return F(v, v);
      becomes:
        return F(a || b, a || b);
    """

    def __init__(
        self,
        function_var_names: set[str] | None = None,
        coercing: frozenset[str] = frozenset(),
        ctx: PipelineContext | None = None,
        snapshots: frozenset[str] = frozenset(),
    ) -> None:
        super().__init__()
        self._function_var_names = function_var_names or set()
        # F-356: names some store converts into a ModInt.
        self._coercing = coercing
        # F-420: locals a type names whose value reads a changing variable.
        self._snapshots = snapshots
        self.ctx = ctx

    def _transform_block_wrapper(self, block: frog_ast.Block) -> frog_ast.Block:
        for index, statement in enumerate(block.statements):
            if not (
                isinstance(statement, frog_ast.Assignment)
                and statement.the_type is not None
                and isinstance(statement.var, frog_ast.Variable)
                and not isinstance(statement.value, frog_ast.Variable)
                and not isinstance(statement.value, frog_ast.Tuple)
            ):
                continue

            var_name = statement.var.name
            expr = statement.value

            if var_name in self._coercing:
                note_coercing_store(
                    self.ctx,
                    "Inline Multi-Use Pure Expressions",
                    var_name,
                    statement.origin,
                )
                continue
            if var_name in self._snapshots:
                note_type_snapshot(
                    self.ctx,
                    "Inline Multi-Use Pure Expressions",
                    var_name,
                    statement.origin,
                )
                continue

            # Skip function calls in general — multi-use inlining
            # duplicates the call at every use site, changing the
            # canonical form.  EXCEPTION: calls to a sampled
            # ``Function<D, R>`` proof-let are deterministic in
            # FrogLang (same input → same output) AND their canonical
            # form should match the inline-form of games that don't
            # extract the call to a local; allow inlining for those.
            #
            # F-194: the exception must hold for EVERY call in expr, not just
            # the outermost one. A nested non-deterministic argument -- e.g.
            # `H(P.Sample(0^n))` with `H` a Function-let but `P.Sample(...)`
            # abstract-primitive -- was inlined and its i.i.d. draw duplicated
            # per use. Decline if ANY call (nested included) is not a
            # deterministic Function-let call.
            def _is_non_function_let_call(node: frog_ast.ASTNode) -> bool:
                return isinstance(node, frog_ast.FuncCall) and not (
                    bool(self._function_var_names)
                    and isinstance(node.func, frog_ast.Variable)
                    and node.func.name in self._function_var_names
                )

            if SearchVisitor(_is_non_function_let_call).visit(expr) is not None:
                continue

            # Skip expressions containing array access or slicing.
            # Inlining these spreads references to the indexed variable,
            # preventing dead-code elimination and single-use inlining
            # of function-call results, and breaking algebraic patterns.
            if (
                SearchVisitor(
                    lambda n: isinstance(n, (frog_ast.ArrayAccess, frog_ast.Slice))
                ).visit(expr)
                is not None
            ):
                continue

            def uses_var(name: str, node: frog_ast.ASTNode) -> bool:
                return isinstance(node, frog_ast.Variable) and node.name == name

            remaining_block = frog_ast.Block(
                copy.deepcopy(list(block.statements[index + 1 :]))
            )

            # Skip if var is reassigned (element/field writes and <-uniq
            # insertion are reassignments too, via the shared scanner).
            if reassigns_or_rebinds({var_name}, remaining_block):
                continue

            # Skip if var is not used at all
            if (
                SearchVisitor(functools.partial(uses_var, var_name)).visit(
                    remaining_block
                )
                is None
            ):
                continue

            # Skip if any free variable of expr is mutated between the binding
            # and its use sites: the read-set must see variables under
            # FieldAccess (`M` in `|M.keys|`) and the write-set must see
            # element/slice/field writes, `<-uniq[S]` exclusion-set insertion,
            # and loop-binder shadowing -- otherwise the inlined expression
            # would silently take a different value at the use site.
            if reassigns_or_rebinds(referenced_variable_names(expr), remaining_block):
                continue

            # Replace all occurrences of var with expr
            expr_copy = copy.deepcopy(expr)
            while True:
                var_node = SearchVisitor(functools.partial(uses_var, var_name)).visit(
                    remaining_block
                )
                if var_node is None:
                    break
                remaining_block = ReplaceTransformer(
                    var_node, copy.deepcopy(expr_copy)
                ).transform(remaining_block)

            new_block = frog_ast.Block(
                list(block.statements[:index]) + list(remaining_block.statements)
            )
            return self.transform_block(new_block)

        return block


class CollapseAssignmentTransformer(BlockTransformer):
    """Collapses a declaration followed by a reassignment into a single statement.

    When a variable is declared and later reassigned without its initial value
    being read, the later value is moved into the original declaration.
    Skips statements whose right-hand side contains non-deterministic function
    calls, which may have side effects.

    Example::

        Type v = expr1;
        v = expr2;
      becomes:
        Type v = expr2;
    """

    def __init__(
        self,
        proof_namespace: frog_ast.Namespace | None = None,
        proof_let_types: NameTypeMap | None = None,
        field_names: set[str] | None = None,
    ) -> None:
        self._proof_namespace: frog_ast.Namespace = proof_namespace or {}
        self._proof_let_types = proof_let_types
        # Names of game fields (persist across oracle calls). A field's store
        # is observable on any control-flow exit before it is overwritten, so
        # collapsing two field stores across an intervening return is unsound
        # (F-144). Locals are not observable across calls, so they are exempt.
        self._field_names: set[str] = field_names or set()

    def _transform_block_wrapper(self, block: frog_ast.Block) -> frog_ast.Block:
        for index, statement in enumerate(block.statements):
            if not isinstance(statement, (frog_ast.Assignment, frog_ast.Sample)):
                continue
            if not isinstance(statement.var, frog_ast.Variable):
                continue

            # F-146: the FIRST statement is the one whose value the collapse
            # DELETES (folding the later reassignment onto the declaration). A
            # Sample (`x <- S`) is a side-effecting draw: sampling a
            # possibly-empty domain is an observable termination event (ruling
            # 7.A.5) and `sampled_from` may itself contain a non-deterministic
            # call, so deleting the draw changes observable behaviour. Only a
            # pure-valued Assignment initial is safe to collapse away.
            if isinstance(statement, frog_ast.Sample):
                continue

            # Skip if the statement's value has non-deterministic calls
            if isinstance(statement, frog_ast.Assignment) and has_nondeterministic_call(
                statement.value, self._proof_namespace, self._proof_let_types
            ):
                continue

            def uses_var(var: frog_ast.Variable, node: frog_ast.ASTNode) -> bool:
                return node == var

            uses_var_partial = functools.partial(uses_var, statement.var)
            for later_index, later_statement in enumerate(
                block.statements[index + 1 :]
            ):
                contains_var = SearchVisitor(uses_var_partial).visit(later_statement)
                if contains_var is None:
                    continue
                if not isinstance(
                    later_statement, (frog_ast.Assignment, frog_ast.Sample)
                ):
                    break
                # Skip element mutations (v[i] = expr, M[k] = expr) — the
                # variable is being used, not fully overwritten.
                if not (
                    isinstance(later_statement.var, frog_ast.Variable)
                    and later_statement.var == statement.var
                ):
                    break
                # A *typed* later statement (`Type v <- e`) is a re-DECLARATION,
                # i.e. a new binding (possibly shadowing the earlier `v` if an
                # intervening scope was flattened into this block), not a plain
                # reassignment of the same variable. Folding the declaration's
                # type forward onto it would mis-type the new binding (RC1
                # scope-awareness; SliceOfInlineConcat attack-3b, where a sunk
                # outer `BitString<k> a` collided with an inner
                # `BitString<k+m> a` and produced `BitString<k> a <- ...k+m...`).
                # Only an untyped reassignment is a safe collapse target.
                if later_statement.the_type is not None:
                    break
                # F-144: if the collapse target is a game field and any
                # intervening statement can exit the method (contains a
                # return), the first store is live on that early-exit path
                # (a later oracle call observes the field), so deleting it is
                # unsound. Locals are not observable across calls -> exempt.
                if statement.var.name in self._field_names:
                    intervening = block.statements[index + 1 : index + later_index + 1]
                    if any(
                        SearchVisitor(
                            lambda n: isinstance(n, frog_ast.ReturnStatement)
                        ).visit(s)
                        is not None
                        for s in intervening
                    ):
                        break
                later_rhs = (
                    later_statement.sampled_from
                    if isinstance(later_statement, frog_ast.Sample)
                    else later_statement.value
                )
                if (
                    contains_var
                    and SearchVisitor(uses_var_partial).visit(later_rhs) is not None
                ):
                    break
                if isinstance(later_statement, frog_ast.Sample):
                    replaced_statement: frog_ast.Statement = frog_ast.Sample(
                        statement.the_type,
                        copy.deepcopy(statement.var),
                        copy.deepcopy(later_rhs),
                    )
                else:
                    replaced_statement = frog_ast.Assignment(
                        statement.the_type,
                        copy.deepcopy(statement.var),
                        copy.deepcopy(later_rhs),
                    )
                return self.transform_block(
                    frog_ast.Block(
                        block.statements[:index]
                        + block.statements[index + 1 : index + later_index + 1]
                        + [replaced_statement]
                        + block.statements[index + later_index + 2 :]
                    )
                )

        return block


class RedundantFieldCopyTransformer(BlockTransformer):
    """Eliminates an intermediate local variable used only to assign to a field.

    When a local is declared, used solely to copy its value into a game field,
    and not referenced elsewhere, the local declaration is replaced by
    assigning directly to the field.

    Example::

        Type v <- Type;
        fieldName = v;
      becomes:
        fieldName <- Type;
    """

    def __init__(
        self,
        coercing: frozenset[str] = frozenset(),
        ctx: PipelineContext | None = None,
    ) -> None:
        self.fields: list[str] = []
        self._field_types: dict[str, frog_ast.Type] = {}
        # F-356: names some store converts into a ModInt.
        self._coercing = coercing
        self.ctx = ctx

    def transform_game(self, game: frog_ast.Game) -> frog_ast.Game:
        self.fields = [field.name for field in game.fields]
        self._field_types = {field.name: field.type for field in game.fields}
        new_game = copy.deepcopy(game)
        new_game.methods = [self.transform(method) for method in new_game.methods]
        return new_game

    def _transform_block_wrapper(self, block: frog_ast.Block) -> frog_ast.Block:
        for index, statement in enumerate(block.statements):
            if (
                isinstance(statement, frog_ast.Assignment)
                and isinstance(statement.var, frog_ast.Variable)
                and statement.var.name in self.fields
            ):
                if not isinstance(statement.value, frog_ast.Variable):
                    continue

                def search_for_other_use(
                    var: frog_ast.Variable, node: frog_ast.ASTNode
                ) -> bool:
                    return node == var

                no_other_uses = True
                decl_index = -1
                decl_statement: (
                    frog_ast.Assignment | frog_ast.Sample | frog_ast.UniqueSample
                )
                for other_index, other_statement in enumerate(block.statements):
                    if other_index == index:
                        continue
                    if (
                        isinstance(
                            other_statement,
                            (
                                frog_ast.Sample,
                                frog_ast.Assignment,
                                frog_ast.UniqueSample,
                            ),
                        )
                        and other_statement.the_type is not None
                        and other_statement.var == statement.value
                    ):
                        decl_index = other_index
                        decl_statement = other_statement
                        continue
                    # Check that the local variable being copied has no
                    # other uses besides the field assignment and its
                    # own declaration.  We must check uses of the local
                    # variable (statement.value), not the field
                    # (statement.var), to avoid leaving dangling
                    # references when the local is also used elsewhere.
                    assert isinstance(statement.value, frog_ast.Variable)
                    if (
                        SearchVisitor(
                            functools.partial(search_for_other_use, statement.value)
                        ).visit(other_statement)
                        is not None
                    ):
                        no_other_uses = False
                # decl_index == -1 implies we weren't able to find
                # the declaration of the variable on the RHS of the assignment. This means
                # it is a field, and isn't a redundant copy
                # F-199: the reconstruction below assumes the declaration comes
                # BEFORE the field copy (`decl_index < index`); it slices the
                # block as ``[:decl_index] + [moved] + [decl_index+1:index] +
                # [index+1:]``. If ``decl_index >= index`` those slices overlap
                # / drop statements, the block never shrinks, and the
                # self-recursive transform diverges. Require the ordering.
                if not no_other_uses or decl_index == -1 or decl_index >= index:
                    continue
                # F-356: `T v = e; f = v;` becomes `f = e;`, which converts `e`
                # to the field's type directly. When `v` holds `e` converted
                # (an Int reduced into a ModInt), that is the same value only
                # if the field has exactly the type `T`.
                local_name = statement.value.name
                if local_name in self._coercing and (
                    self._field_types.get(statement.var.name) != decl_statement.the_type
                ):
                    note_coercing_store(
                        self.ctx,
                        "Remove redundant variables for fields",
                        local_name,
                        decl_statement.origin,
                    )
                    continue
                # Check that the field is not accessed (read or written)
                # between the declaration and the field assignment.
                # Moving the assignment earlier would change observable
                # behaviour if the field is referenced in between.
                assert isinstance(statement.var, frog_ast.Variable)
                field_var_name = statement.var.name

                def is_field_ref(
                    node: frog_ast.ASTNode, fn: str = field_var_name
                ) -> bool:
                    return isinstance(node, frog_ast.Variable) and node.name == fn

                field_accessed_between = False
                for between_idx in range(decl_index + 1, index):
                    between_stmt = block.statements[between_idx]
                    if SearchVisitor(is_field_ref).visit(between_stmt) is not None:
                        field_accessed_between = True
                        break
                if field_accessed_between:
                    continue
                # F-197: a control-flow exit (a `return`, possibly nested in
                # an if/for) between the declaration and the field copy means
                # the copy `f = v` is skipped on that early-return trace, so
                # the original never writes the field there. Hoisting the draw
                # into `f <- ...` at the declaration position writes the field
                # unconditionally, changing its value on the early-return
                # trace. Decline. (The between-scan above only saw data refs.)
                control_exit_between = any(
                    SearchVisitor(
                        lambda n: isinstance(n, frog_ast.ReturnStatement)
                    ).visit(block.statements[k])
                    is not None
                    for k in range(decl_index + 1, index)
                )
                if control_exit_between:
                    continue
                modified_statement = copy.deepcopy(decl_statement)
                modified_statement.var = statement.var
                modified_statement.the_type = None
                return self.transform(
                    frog_ast.Block(
                        list(block.statements[:decl_index])
                        + [modified_statement]
                        + list(block.statements[decl_index + 1 : index])
                        + list(block.statements[index + 1 :])
                    )
                )
        return block


class ForwardExpressionAliasTransformer(BlockTransformer):
    """Replaces repeated pure expressions with their named variable.

    When an assignment ``v = expr`` (typed local or field assignment) defines
    a named alias for a deterministic expression (no non-deterministic function
    calls) that is not a plain variable or tuple literal, subsequent
    structurally-identical occurrences of ``expr`` are replaced with ``v``.

    This is safe because the expression is deterministic and neither ``v``
    nor any free variable in ``expr`` is reassigned between the definition
    and use site.

    Example::

        PK1Space v3 = v1[0];
        ...
        return F(v3, v1[0]);
      becomes:
        PK1Space v3 = v1[0];
        ...
        return F(v3, v3);
    """

    def __init__(
        self,
        proof_namespace: frog_ast.Namespace | None = None,
        proof_let_types: NameTypeMap | None = None,
        coercing: frozenset[str] = frozenset(),
        ctx: PipelineContext | None = None,
    ) -> None:
        self.fields: list[str] = []
        self._proof_namespace: frog_ast.Namespace = proof_namespace or {}
        self._proof_let_types = proof_let_types
        # F-356: names some store converts into a ModInt. `v = expr` then
        # holds `expr` reduced modulo the modulus, so neither stands for the
        # other.
        self._coercing = coercing
        self.ctx = ctx

    def transform_game(self, game: frog_ast.Game) -> frog_ast.Game:
        self.fields = [field.name for field in game.fields]
        new_game = copy.deepcopy(game)
        new_game.methods = [self.transform(method) for method in new_game.methods]
        return new_game

    def _transform_block_wrapper(self, block: frog_ast.Block) -> frog_ast.Block:
        for index, statement in enumerate(block.statements):
            if (
                isinstance(statement, frog_ast.Assignment)
                and isinstance(statement.var, frog_ast.Variable)
                and statement.var.name in self._coercing
            ):
                note_coercing_store(
                    self.ctx,
                    "Forward Expression Alias",
                    statement.var.name,
                    statement.origin,
                )
                continue
            is_typed_decl = (
                isinstance(statement, frog_ast.Assignment)
                and statement.the_type is not None
                and isinstance(statement.var, frog_ast.Variable)
            )
            is_field_assign = (
                isinstance(statement, frog_ast.Assignment)
                and statement.the_type is None
                and isinstance(statement.var, frog_ast.Variable)
                and statement.var.name in self.fields
            )
            if not (is_typed_decl or is_field_assign):
                continue
            assert isinstance(statement, frog_ast.Assignment)
            assert isinstance(statement.var, frog_ast.Variable)
            # For field assignments from a variable (field = v or
            # field1 = field2), propagate the source name → field name
            # in subsequent code.
            if is_field_assign and isinstance(statement.value, frog_ast.Variable):
                local_name = statement.value.name
                field_name = statement.var.name
                # F-187: a self-copy `F = F;` is a no-op (F is unchanged).
                # Propagating F -> F rewrites nothing but re-runs this pass on
                # an unchanged block, driving unbounded recursion ("maximum
                # recursion depth exceeded"). Drop the no-op statement (trivially
                # sound) and re-run so the block still converges.
                if local_name == field_name:
                    return self._transform_block_wrapper(
                        frog_ast.Block(
                            list(block.statements[:index])
                            + list(block.statements[index + 1 :])
                        )
                    )
                remaining_block = frog_ast.Block(
                    copy.deepcopy(block.statements[index + 1 :])
                )

                def is_written_to_fv(name: str, node: frog_ast.ASTNode) -> bool:
                    # F-185 element/slice/field write + F-186 `<-uniq[S]`
                    # growth of the retargeted exclusion set: shared detector.
                    return _stmt_mutates_var(node, name)

                # Only propagate if the local is not reassigned after
                if (
                    SearchVisitor(
                        functools.partial(is_written_to_fv, local_name)
                    ).visit(remaining_block)
                    is not None
                ):
                    continue
                # And the field is not reassigned after
                if (
                    SearchVisitor(
                        functools.partial(is_written_to_fv, field_name)
                    ).visit(remaining_block)
                    is not None
                ):
                    continue

                # Find and replace one occurrence of the local variable
                def matches_local(name: str, node: frog_ast.ASTNode) -> bool:
                    return isinstance(node, frog_ast.Variable) and node.name == name

                match = SearchVisitor(
                    functools.partial(matches_local, local_name)
                ).visit(remaining_block)
                if match is not None:
                    remaining_block = ReplaceTransformer(
                        match, frog_ast.Variable(field_name)
                    ).transform(remaining_block)
                    return self._transform_block_wrapper(
                        frog_ast.Block(
                            copy.deepcopy(block.statements[: index + 1])
                            + list(remaining_block.statements)
                        )
                    )
                continue
            if isinstance(statement.value, (frog_ast.Variable, frog_ast.Tuple)):
                continue
            # Skip trivial literals.  Replacing a constant like ``0`` with a
            # named alias is lossy: subsequent passes (e.g. tuple expansion,
            # branch elimination) rely on seeing the constant directly to
            # decide whether to fire.  Aliasing literals also never reduces
            # complexity.
            if isinstance(
                statement.value,
                (
                    frog_ast.Integer,
                    frog_ast.Boolean,
                    frog_ast.BinaryNum,
                    frog_ast.NoneExpression,
                ),
            ):
                continue

            var_name = statement.var.name
            expr = statement.value

            # F-184: a self-referential definition `v = f(v)` (the assigned
            # variable is a free variable of its own RHS) does NOT establish
            # `v == f(v)` afterward -- the assignment changes `v`, so a later
            # occurrence of `f(v)` reads the NEW `v`, not the value `v` now
            # holds (`ctr = ctr + 1; return ctr + 1` must NOT alias to
            # `return ctr`). Never alias such a definition.
            if var_name in referenced_variable_names(expr):
                continue

            # Only handle pure expressions (no non-deterministic function calls)
            if has_nondeterministic_call(
                expr, self._proof_namespace, self._proof_let_types
            ):
                continue

            remaining_block = frog_ast.Block(
                copy.deepcopy(block.statements[index + 1 :])
            )

            # Skip if var is reassigned (element/field writes and <-uniq
            # insertion count too, via the shared scanner).
            if reassigns_or_rebinds({var_name}, remaining_block):
                continue

            # Skip if any free variable of expr is mutated later: a complete
            # read-set (vars under FieldAccess) and write/rebind scan are
            # required so the inlined expression keeps its original value.
            if reassigns_or_rebinds(referenced_variable_names(expr), remaining_block):
                continue

            # Find a structurally-equal occurrence of expr in remaining block
            def matches_expr(
                target: frog_ast.Expression, node: frog_ast.ASTNode
            ) -> bool:
                return (
                    isinstance(node, frog_ast.Expression)
                    and type(node) is type(target)
                    and node == target
                )

            match = SearchVisitor(functools.partial(matches_expr, expr)).visit(
                remaining_block
            )
            if match is None:
                continue

            # Replace this one occurrence (by identity) with the variable
            remaining_block = ReplaceTransformer(
                match, frog_ast.Variable(var_name)
            ).transform(remaining_block)

            return self.transform_block(
                frog_ast.Block(
                    copy.deepcopy(block.statements[: index + 1])
                    + list(remaining_block.statements)
                )
            )

        return block


class _TupleLiteralUseClassifier(Visitor[None]):
    def __init__(self, name: str) -> None:
        self.name = name
        self.total_var_refs = 0
        self.array_access_refs = 0
        self.has_non_constant = False
        self.counts: dict[int, int] = {}

    def result(self) -> None:
        pass

    def visit_variable(self, var: frog_ast.Variable) -> None:
        if var.name == self.name:
            self.total_var_refs += 1

    def visit_array_access(self, aa: frog_ast.ArrayAccess) -> None:
        if (
            isinstance(aa.the_array, frog_ast.Variable)
            and aa.the_array.name == self.name
        ):
            self.array_access_refs += 1
            if isinstance(aa.index, frog_ast.Integer):
                self.counts[aa.index.num] = self.counts.get(aa.index.num, 0) + 1
            else:
                self.has_non_constant = True


class InlineLocalTupleLiteralTransformer(BlockTransformer):
    """Inline a local typed tuple-literal binding when the variable is used
    only at constant indices and not reassigned, substituting each ``v[k]``
    with the corresponding tuple element.

    Bridges a gap between ``ExpandTupleTransformer`` (which fires
    block-locally and can leave outer-scope ``v[i]`` accesses unrewritten
    when ``v`` was originally declared in an if-branch that
    ``BranchElimination`` later collapsed) and
    ``InlineSingleUseVariableTransformer`` (which skips Tuple RHS to avoid
    breaking the tuple-expansion pipeline).

    Fires on ``[T0,...,Tn-1] v = [e0,...,en-1];`` and on the optional form
    ``[T0,...,Tn-1]? v = [e0,...,en-1];``.  A tuple literal is never
    ``None``, so the optional local holds the same value as the
    non-optional one and the same preconditions apply.  A null guard
    ``if (v == None)`` is a bare use of ``v`` (precondition 1), so the
    optional form is inlined only once ``DeadNullGuardElimination`` has
    removed the guard.

    Preconditions:

    1. No bare reference to ``v`` in the remaining block (every reference
       is the ``the_array`` child of an ``ArrayAccess`` node).
    2. Every ``v[k]`` access has ``k`` a constant integer in ``[0, n)``.
    3. ``v`` is not reassigned in the remaining block, and no free
       variable of any ``e_i`` is reassigned anywhere later.
    4. For each index ``i``: if ``v[i]`` is used 2+ times, ``e_i`` must
       be deterministic (no non-deterministic calls); if ``v[i]`` is
       never used, ``e_i`` must also be deterministic (so dropping it is
       safe). When ``v[i]`` is used exactly once, ``e_i`` may have any
       side effects (single substitution preserves the evaluation count).
    5. No ``e_i`` that indexes a map or array (F-157) is dropped or moved:
       it must be projected by the statement right after the declaration,
       and that statement must not be a branch or a loop. Such a read
       cannot fail (FROGLANG_REFERENCE.md section 6.9), so this is more
       cautious than soundness requires.
    6. No ``e_i`` mentions ``v``. Such an element reads a same-named outer
       binding that the declaration shadows; substituting it would put a
       new ``v[...]`` access into the block for the substitution to find
       again.
    """

    def __init__(
        self,
        proof_namespace: frog_ast.Namespace | None = None,
        proof_let_types: NameTypeMap | None = None,
        ctx: PipelineContext | None = None,
        coercing: frozenset[str] = frozenset(),
    ) -> None:
        self._proof_namespace: frog_ast.Namespace = proof_namespace or {}
        self._proof_let_types = proof_let_types
        self.ctx = ctx
        # F-356: names some store converts into a ModInt (here: an Int
        # element of the literal stored into a ModInt component).
        self._coercing = coercing

    @staticmethod
    def _classify_uses(
        var_name: str, block: frog_ast.Block
    ) -> tuple[bool, bool, dict[int, int]]:
        """Walk ``block`` and classify references to ``var_name``.

        Returns ``(has_bare_use, has_non_constant_index, index_counts)``
        where ``index_counts[k]`` is the number of ``var_name[k]`` accesses
        for constant integer ``k``.
        """

        visitor = _TupleLiteralUseClassifier(var_name)
        visitor.visit(block)
        has_bare = visitor.total_var_refs > visitor.array_access_refs
        return has_bare, visitor.has_non_constant, visitor.counts

    def _transform_block_wrapper(self, block: frog_ast.Block) -> frog_ast.Block:
        for index, statement in enumerate(block.statements):
            if not (
                isinstance(statement, frog_ast.Assignment)
                and isinstance(statement.var, frog_ast.Variable)
                and isinstance(statement.value, frog_ast.Tuple)
            ):
                continue
            declared = statement.the_type
            # A tuple literal is never None, so [T0, T1]? binds like [T0, T1].
            if isinstance(declared, frog_ast.OptionalType):
                declared = declared.the_type
            if not isinstance(declared, frog_ast.ProductType):
                continue

            tuple_values = statement.value.values
            unfolded_types = declared.types
            if len(tuple_values) != len(unfolded_types):
                continue

            var_name = statement.var.name
            if var_name in self._coercing:
                note_coercing_store(
                    self.ctx, "Inline Local Tuple Literal", var_name, statement.origin
                )
                continue
            remaining = frog_ast.Block(
                copy.deepcopy(list(block.statements[index + 1 :]))
            )

            has_bare, has_non_const, counts = self._classify_uses(var_name, remaining)
            # Refuse to fire when the variable has no uses in this block:
            # it may be referenced from an enclosing scope (e.g. when this
            # block is the body of an if-branch and the use is in the
            # surrounding method body). Removing the declaration here
            # would leave those outer-scope references dangling.
            if not counts and not has_bare and not has_non_const:
                continue
            if has_bare:
                if self.ctx is not None:
                    self.ctx.near_misses.append(
                        NearMiss(
                            transform_name="Inline Local Tuple Literal",
                            reason=(
                                f"Cannot inline '{var_name}': has a bare use "
                                f"(not as v[k])"
                            ),
                            location=statement.origin,
                            suggestion=(
                                f"Restructure so '{var_name}' is only "
                                f"referenced as '{var_name}[k]'"
                            ),
                            variable=var_name,
                            method=None,
                        )
                    )
                continue
            if has_non_const:
                if self.ctx is not None:
                    self.ctx.near_misses.append(
                        NearMiss(
                            transform_name="Inline Local Tuple Literal",
                            reason=(
                                f"Cannot inline '{var_name}': accessed at a "
                                f"non-constant index"
                            ),
                            location=statement.origin,
                            suggestion=(
                                f"Constant-fold the index expression for "
                                f"'{var_name}[...]' first"
                            ),
                            variable=var_name,
                            method=None,
                        )
                    )
                continue
            if counts and (
                max(counts.keys()) >= len(tuple_values) or min(counts.keys()) < 0
            ):
                continue

            # An element that mentions `v` reads a same-named outer binding
            # (a field or an enclosing local the declaration shadows).
            # Substituting it for `v[k]` would put a fresh `v[...]` into the
            # block, which the substitution loop below would pick up again
            # and never finish. AlphaRename renames the local first, so this
            # is not reached from the pipeline.
            if any(var_name in referenced_variable_names(e_i) for e_i in tuple_values):
                if self.ctx is not None:
                    self.ctx.near_misses.append(
                        NearMiss(
                            transform_name="Inline Local Tuple Literal",
                            reason=(
                                f"Cannot inline '{var_name}': a tuple element "
                                f"refers to an outer variable also named "
                                f"'{var_name}'"
                            ),
                            location=statement.origin,
                            suggestion=(
                                f"Give the local a name other than '{var_name}'"
                            ),
                            variable=var_name,
                            method=None,
                        )
                    )
                continue

            def is_written_to(name: str, node: frog_ast.ASTNode) -> bool:
                # F-152/F-153 tuple-element write (`v[k]=e`) + F-154 `<-uniq[S]`
                # growth of a free-var set S: both via `_stmt_mutates_var`.
                return _stmt_mutates_var(node, name)

            # v itself must not be reassigned later.
            if (
                SearchVisitor(functools.partial(is_written_to, var_name)).visit(
                    remaining
                )
                is not None
            ):
                continue

            # No free variable of any e_i may be reassigned later.
            # F-155: `referenced_variable_names` sees a variable read only via a
            # FieldAccess (e.g. `M` in `|M.keys|`), so a later `M = N` write is
            # detected -- VariableCollectionVisitor suppressed it, leaving the
            # tuple literal inlined across the mutation.
            free_var_reassigned = False
            for e_i in tuple_values:
                if any(
                    SearchVisitor(functools.partial(is_written_to, name)).visit(
                        remaining
                    )
                    is not None
                    for name in referenced_variable_names(e_i)
                ):
                    free_var_reassigned = True
                    break
            if free_var_reassigned:
                if self.ctx is not None:
                    self.ctx.near_misses.append(
                        NearMiss(
                            transform_name="Inline Local Tuple Literal",
                            reason=(
                                f"Cannot inline '{var_name}': a free variable "
                                f"of some tuple element is reassigned later"
                            ),
                            location=statement.origin,
                            suggestion=None,
                            variable=var_name,
                            method=None,
                        )
                    )
                continue

            # Per-element purity check: a non-deterministic element must be
            # used exactly once AND that use must not be inside a loop. A
            # dropped/duplicated element (count != 1) obviously changes the
            # draw count; F-156: a SINGLE syntactic use inside a loop
            # (`v = [P.Sample(), 0]; for(i){acc += v[0]}`) is dynamically
            # evaluated once per iteration, so inlining `v[0] -> P.Sample()`
            # into the loop draws a fresh value each time -- the count-1
            # exemption conflated syntactic occurrence with dynamic eval count.
            purity_blocked = False
            for i, e_i in enumerate(tuple_values):
                count_i = counts.get(i, 0)
                if (
                    count_i != 1 or _use_inside_loop(remaining, var_name)
                ) and has_nondeterministic_call(
                    e_i, self._proof_namespace, self._proof_let_types
                ):
                    purity_blocked = True
                    if self.ctx is not None:
                        self.ctx.near_misses.append(
                            NearMiss(
                                transform_name="Inline Local Tuple Literal",
                                reason=(
                                    f"Cannot inline '{var_name}': element "
                                    f"{i} has a non-deterministic call but "
                                    f"is used {count_i} time(s) "
                                    f"(needs exactly 1)"
                                ),
                                location=statement.origin,
                                suggestion=(
                                    "Hoist the non-deterministic call to "
                                    "its own deterministic local"
                                ),
                                variable=var_name,
                                method=None,
                            )
                        )
                    break
            if purity_blocked:
                continue

            # F-157: an element that indexes a map or array is kept where it
            # is evaluated (more cautious than needed: such a read cannot
            # fail, FROGLANG_REFERENCE.md section 6.9). Inlining drops an
            # element that is never projected, and moves a projected one
            # from the declaration to its uses. Either changes the traces on
            # which the read happens, unless a use sits in the statement
            # right after the declaration, outside any branch or loop.
            undefined_read_index = next(
                (
                    i
                    for i, e_i in enumerate(tuple_values)
                    if _contains_potential_undefined_read(e_i)
                    and not (
                        counts.get(i, 0) >= 1
                        and _projected_in_next_statement(remaining, var_name, i)
                    )
                ),
                None,
            )
            if undefined_read_index is not None:
                if self.ctx is not None:
                    dropped = counts.get(undefined_read_index, 0) == 0
                    self.ctx.near_misses.append(
                        NearMiss(
                            transform_name="Inline Local Tuple Literal",
                            reason=(
                                f"Cannot inline '{var_name}': element "
                                f"{undefined_read_index} indexes a map or "
                                f"array, and inlining would "
                                + (
                                    "drop that read (the element is never used)"
                                    if dropped
                                    else "move that read past a branch, loop "
                                    "or other statement"
                                )
                            ),
                            location=statement.origin,
                            suggestion=(
                                "Bind the indexed value to its own local "
                                "before building the tuple"
                            ),
                            variable=var_name,
                            method=None,
                        )
                    )
                continue

            # Substitute every v[k] occurrence with a deep copy of e_k.
            def matches_indexed_use(target_name: str, node: frog_ast.ASTNode) -> bool:
                return (
                    isinstance(node, frog_ast.ArrayAccess)
                    and isinstance(node.the_array, frog_ast.Variable)
                    and node.the_array.name == target_name
                    and isinstance(node.index, frog_ast.Integer)
                )

            while True:
                aa = SearchVisitor(
                    functools.partial(matches_indexed_use, var_name)
                ).visit(remaining)
                if aa is None:
                    break
                k = aa.index.num
                remaining = ReplaceTransformer(
                    aa, copy.deepcopy(tuple_values[k])
                ).transform(remaining)

            return self.transform_block(
                frog_ast.Block(
                    list(block.statements[:index]) + list(remaining.statements)
                )
            )

        return block


# ---------------------------------------------------------------------------
# TransformPass wrappers
# ---------------------------------------------------------------------------


class RedundantCopy(TransformPass):
    name = "Remove Redundant Copies"

    def apply(self, game: frog_ast.Game, ctx: PipelineContext) -> frog_ast.Game:
        return RedundantCopyTransformer(
            coercing_store_names_for(game, ctx),
            ctx,
            snapshots=type_snapshot_names(game),
        ).transform(game)


class IfSplitBranchAssignment(TransformPass):
    name = "If-Split Branch Assignment"

    def apply(self, game: frog_ast.Game, ctx: PipelineContext) -> frog_ast.Game:
        return IfSplitBranchAssignmentTransformer(
            ctx,
            field_names={f.name for f in game.fields},
            coercing=coercing_store_names_for(game, ctx),
        ).transform(game)


class InlineSingleUseVariable(TransformPass):
    name = "Inline Single-Use Variables"

    def apply(self, game: frog_ast.Game, ctx: PipelineContext) -> frog_ast.Game:
        return InlineSingleUseVariableTransformer(
            ctx,
            coercing_store_names_for(game, ctx),
            snapshots=type_snapshot_names(game),
        ).transform(game)


class CollapseAssignment(TransformPass):
    name = "Collapse Assignment"

    def apply(self, game: frog_ast.Game, ctx: PipelineContext) -> frog_ast.Game:
        return CollapseAssignmentTransformer(
            proof_namespace=ctx.proof_namespace,
            proof_let_types=ctx.proof_let_types,
            field_names={f.name for f in game.fields},
        ).transform(game)


class ForwardExpressionAlias(TransformPass):
    name = "Forward Expression Alias"

    def apply(self, game: frog_ast.Game, ctx: PipelineContext) -> frog_ast.Game:
        return ForwardExpressionAliasTransformer(
            proof_namespace=ctx.proof_namespace,
            proof_let_types=ctx.proof_let_types,
            coercing=coercing_store_names_for(game, ctx),
            ctx=ctx,
        ).transform(game)


class InlineLocalTupleLiteral(TransformPass):
    name = "Inline Local Tuple Literal"

    def apply(self, game: frog_ast.Game, ctx: PipelineContext) -> frog_ast.Game:
        return InlineLocalTupleLiteralTransformer(
            proof_namespace=ctx.proof_namespace,
            proof_let_types=ctx.proof_let_types,
            ctx=ctx,
            coercing=coercing_store_names_for(game, ctx),
        ).transform(game)


class ExtractRepeatedTupleAccessTransformer(BlockTransformer):
    """Extract repeated ``var[constant]`` accesses and slice expressions.

    **Tuple phase.** When ``v[i]`` (variable + integer index) appears
    2+ times *after ``v``'s definition* in a block and ``v`` is declared
    with a product (tuple) type, inserts ``Ti __cse_v_i__ = v[i];`` right
    after ``v``'s assignment and replaces every occurrence with the new
    variable. Also fires when ``v`` is a ``GenericFor`` loop binder,
    inserting the extraction at the top of the loop body. This
    symmetrises games whose
    loop body source writes ``m = e[0]`` explicitly against games whose
    loop body obtains the same accesses via inlining a helper method.

    Method parameters of product (tuple) type ARE eligible:
    ``transform_method`` records them in ``_scope_types`` so a game whose
    source writes ``v = ct0[1]`` matches one that accesses ``ct0[1]``
    inline (a block-local declaration of the same name still shadows the
    parameter).

    Game fields of product type are eligible too, in methods other than
    ``Initialize``, so a game that re-derives a tuple an oracle reads at one
    index (``v = f[1]`` after inlining) matches one that reads ``f[1]``
    inline. Moving a field read to the top of the block is sound if the read
    returns the value every later read in the block returns; a field is used
    only when (a) it is definitely assigned before any oracle runs (a
    declared initializer, or a top-level ``Initialize`` assignment that no
    earlier ``return`` can skip and no call to a method of the game
    precedes: ``initialize_unassigned_fields``), a caution that soundness
    does not need, since an unassigned read yields the type's default and
    cannot fail (FROGLANG_REFERENCE.md section 6.9); (b) the method binds
    no parameter, local or loop binder of the same name; (c) the block
    writes or rebinds the field nowhere (element writes included); and (d)
    the block calls no method of the game, which could write the field
    between two reads. When these conditions are all that stand in the way
    of an extraction, the first that fails (in the order b, c, d, a) is
    reported as a near miss.

    **Slice phase.** When a ``v[A:B]`` slice expression (variable base,
    syntactically-equal bounds) appears 2+ times *after ``v``'s
    definition* in a block, inserts
    ``BitString<B - A> __cse_slice_v_N__ = v[A:B];`` at the definition
    point (after ``v``'s block-local assignment, or at position 0 for
    method parameters / fields / enclosing-scope bases) and replaces
    every matching slice with the new variable. Method parameters are
    eligible here as well.

    The slice phase symmetrises canonical forms between games that
    hoist a named slice at source level (``k2enc = m[A:B];`` then using
    ``k2enc`` in multiple branches) against games whose scan-loop body
    obtains the same slice via inlining a helper + concat-equality
    decomposition.

    **Why both phases count only post-definition occurrences.** The
    replacement step rewrites only the statements following the base's
    definition, so an occurrence at or before it -- e.g. inside an
    earlier branch block that redeclares the same name, which is a
    *different* variable -- can never be replaced. Counting such an
    occurrence makes the hoist fire without reducing the count: the
    inserted extraction itself contains a fresh ``v[i]`` / ``v[A:B]``,
    which pairs with the unreachable occurrence and re-fires the hoist
    on the next pass, recursing until the interpreter's recursion
    limit. Restricting the count to the region replacement reaches can
    only ever *decline* a hoist -- and it cannot change the outcome of
    any run that previously terminated, since every configuration it
    declines is exactly one that used to diverge.
    """

    def __init__(
        self,
        proof_namespace: frog_ast.Namespace | None = None,
        proof_let_types: NameTypeMap | None = None,
        ctx: PipelineContext | None = None,
    ) -> None:
        super().__init__()
        self.ctx = ctx
        # Loop-binder types visible from the enclosing ``GenericFor``.
        # Extraction for these is inserted at position 0 of the loop body.
        self._scope_types: dict[str, frog_ast.Type] = {}
        self._proof_namespace: frog_ast.Namespace = proof_namespace or {}
        self._proof_let_types = proof_let_types
        # The game being transformed, its product-typed fields, and why each
        # one an oracle may find unassigned is (reported, never used).
        self._game: Optional[frog_ast.Game] = None
        self._field_types: dict[str, frog_ast.ProductType] = {}
        self._field_gaps: dict[str, str] = {}
        # In the current method: the fields every read of that name refers
        # to, the fields whose name the method also binds as a local or loop
        # binder, and the method name.
        self._field_scope: set[str] = set()
        self._shadowed_fields: set[str] = set()
        self._method_name: Optional[str] = None

    def transform_game(self, game: frog_ast.Game) -> frog_ast.Game:
        saved = (self._game, self._field_types, self._field_gaps)
        self._game = game
        self._field_types = {
            field.name: field.type
            for field in game.fields
            if isinstance(field.type, frog_ast.ProductType)
        }
        gaps = initialize_unassigned_fields(game)
        self._field_gaps = {
            name: gaps[name] for name in self._field_types if name in gaps
        }
        try:
            return self._transform_children(game)
        finally:
            self._game, self._field_types, self._field_gaps = saved

    def _field_near_miss(self, field: str, idx_val: int, reason: str) -> None:
        """Report a repeated ``field[idx_val]`` left unextracted."""
        if self.ctx is None:
            return
        self.ctx.near_misses.append(
            NearMiss(
                transform_name="Extract Repeated Tuple Access",
                reason=f"Cannot extract field access '{field}[{idx_val}]': {reason}",
                location=None,
                suggestion=None,
                variable=field,
                method=self._method_name,
            )
        )

    def _field_extractable(
        self,
        field: str,
        idx_val: int,
        block: frog_ast.Block,
        block_facts: dict[str, bool],
    ) -> bool:
        """Whether the repeated read ``field[idx_val]`` in *block* may be
        extracted to the top of the block.

        Called after every check that declines silently for any base, so a
        near miss names a condition that actually blocks the extraction.
        *block_facts* caches, per block, whether it calls a method of the
        game (key ``""``) and whether it writes or rebinds each field (key:
        the field name).
        """
        if field in self._shadowed_fields:
            self._field_near_miss(
                field,
                idx_val,
                f"the method also binds a local or loop binder named '{field}',"
                " and the pass does not take a field whose name the method"
                " binds",
            )
            return False
        if field not in block_facts:
            block_facts[field] = reassigns_or_rebinds({field}, block)
        if block_facts[field]:
            self._field_near_miss(
                field, idx_val, "the block writes or rebinds the field"
            )
            return False
        if "" not in block_facts:
            assert self._game is not None
            block_facts[""] = calls_game_method(self._game, block)
        if block_facts[""]:
            self._field_near_miss(
                field,
                idx_val,
                "the block calls a method of the game, which may write the field",
            )
            return False
        gap = self._field_gaps.get(field)
        if gap is not None:
            self._field_near_miss(
                field,
                idx_val,
                f"the field may be unassigned when the oracle runs, because {gap}",
            )
            return False
        return True

    def _record_unreachable_occurrences(  # pylint: disable=too-many-arguments,too-many-positional-arguments
        self,
        block: frog_ast.Block,
        target: str,
        var_name: str,
        def_idx: int,
        total: int,
        reachable: int,
    ) -> None:
        """Report a hoist declined because too few occurrences of ``target``
        follow ``var_name``'s definition, so the rest are unreachable to the
        replacement step (see the class docstring).

        ``def_idx >= 0`` holds at every call site: a scope-external base has
        ``def_idx == -1``, and then every occurrence index exceeds it, so
        ``reachable == total >= 2`` and the decline cannot trigger. The guard
        below is kept regardless -- a negative index would silently resolve to
        the *last* statement of the block and report a misleading location if
        that invariant is ever broken.
        """
        if self.ctx is None:
            return
        self.ctx.near_misses.append(
            NearMiss(
                transform_name="Extract Repeated Tuple Access",
                reason=(
                    f"Cannot extract {target}: appears {total} times but only"
                    f" {reachable} after the definition of '{var_name}'"
                ),
                location=(block.statements[def_idx].origin if def_idx >= 0 else None),
                suggestion=None,
                variable=var_name,
                method=None,
            )
        )

    def transform_generic_for(self, gf: frog_ast.GenericFor) -> frog_ast.GenericFor:
        new_over = self.transform(gf.over)
        saved = dict(self._scope_types)
        try:
            self._scope_types[gf.var_name] = gf.var_type
            new_block = self.transform(gf.block)
        finally:
            self._scope_types = saved
        if new_block is gf.block and new_over is gf.over:
            return gf
        return frog_ast.GenericFor(gf.var_type, gf.var_name, new_over, new_block)

    @staticmethod
    def _has_full_reconstruction(
        var_name: str, base_type: frog_ast.ProductType, block: frog_ast.Block
    ) -> bool:
        """Return True iff ``block`` contains a tuple literal whose values
        are exactly ``[var_name[0], var_name[1], ..., var_name[n-1]]`` in
        order, where ``n = len(base_type.types)``.

        Such a literal would be folded back to ``var_name`` by
        ``SimplifyTuple``; CSE'ing any of its index accesses would block
        that fold.
        """
        n = len(base_type.types)

        def is_full_recon(node: frog_ast.ASTNode) -> bool:
            if not isinstance(node, frog_ast.Tuple):
                return False
            if len(node.values) != n:
                return False
            for i, val in enumerate(node.values):
                if not (
                    isinstance(val, frog_ast.ArrayAccess)
                    and isinstance(val.the_array, frog_ast.Variable)
                    and val.the_array.name == var_name
                    and isinstance(val.index, frog_ast.Integer)
                    and val.index.num == i
                ):
                    return False
            return True

        return SearchVisitor(is_full_recon).visit(block) is not None

    def transform_method(self, method: frog_ast.Method) -> frog_ast.Method:
        """Expose ProductType method parameters and game fields for
        tuple-extraction.

        Symmetrises games whose source-level code already extracts
        ``v = ct0[1]`` against games whose source uses the param access
        ``ct0[1]`` inline.  Block-local declarations still shadow params
        on name collision.

        Outside ``Initialize``, a product-typed field whose name the method
        does not bind (as a parameter, local or loop binder) is in scope for
        the whole method; one that an oracle may find unassigned is tracked
        for its near miss but never used as a base. A field whose name the
        method binds is left out altogether: every read of the name is then
        of the parameter, or may be of the local. (In the pipeline
        ``AlphaRename`` runs first and renames every such binder.)
        """
        saved = dict(self._scope_types)
        saved_fields = (self._field_scope, self._shadowed_fields, self._method_name)
        try:
            self._method_name = method.signature.name
            self._field_scope = set()
            self._shadowed_fields = set()
            if method.signature.name != "Initialize":
                bound = method_binder_counts(method)
                parameters = {param.name for param in method.signature.parameters}
                for name, field_type in self._field_types.items():
                    if name in parameters:
                        continue
                    if name in bound:
                        self._shadowed_fields.add(name)
                        continue
                    self._field_scope.add(name)
                    if name not in self._field_gaps:
                        self._scope_types[name] = field_type
            for param in method.signature.parameters:
                if isinstance(param.type, frog_ast.ProductType):
                    self._scope_types[param.name] = param.type
            new_block = self.transform(method.block)
        finally:
            self._scope_types = saved
            self._field_scope, self._shadowed_fields, self._method_name = saved_fields
        if new_block is method.block:
            return method
        return frog_ast.Method(method.signature, new_block)

    def _transform_block_wrapper(self, block: frog_ast.Block) -> frog_ast.Block:
        var_types: dict[str, frog_ast.Type] = dict(self._scope_types)
        # Sentinel -1 = scope-external (insert at top of this block).
        var_def_idx: dict[str, int] = {name: -1 for name in var_types}
        # NOTE: this loop keeps the LAST block-local declaration of a name,
        # whereas the slice phase below stops at the FIRST. Each phase is
        # self-consistent -- the same index drives both the occurrence count
        # and the insertion point -- but the two are not interchangeable.
        for idx, stmt in enumerate(block.statements):
            if (
                isinstance(stmt, frog_ast.Assignment)
                and isinstance(stmt.var, frog_ast.Variable)
                and stmt.the_type is not None
            ):
                var_types[stmt.var.name] = stmt.the_type
                var_def_idx[stmt.var.name] = idx

        # Count occurrences of each (var_name, index) ArrayAccess pattern,
        # tracking the statement index of each so that only those after the
        # base's definition count toward the threshold (class docstring:
        # "Why both phases count only post-definition occurrences").
        access_stmt_idxs: dict[tuple[str, int], list[int]] = {}
        for stmt_idx, stmt in enumerate(block.statements):

            def counter(node: frog_ast.ASTNode, stmt_idx: int = stmt_idx) -> bool:
                if (
                    isinstance(node, frog_ast.ArrayAccess)
                    and isinstance(node.the_array, frog_ast.Variable)
                    and isinstance(node.index, frog_ast.Integer)
                ):
                    key = (node.the_array.name, node.index.num)
                    access_stmt_idxs.setdefault(key, []).append(stmt_idx)
                return False

            SearchVisitor(counter).visit(stmt)

        # Find first pattern with 2+ replaceable uses whose base var has a
        # product type
        block_facts: dict[str, bool] = {}
        for (var_name, idx_val), occurrence_idxs in access_stmt_idxs.items():
            if len(occurrence_idxs) < 2:
                continue
            # A read of a game field: one in scope for the whole method, or
            # one whose name the method binds, but not in this block. Either
            # way the base is scope-external here.
            is_field = var_name in self._field_scope or (
                var_name in self._shadowed_fields and var_name not in var_types
            )
            def_idx = var_def_idx.get(var_name, -1)
            base_type = (
                self._field_types[var_name] if is_field else var_types.get(var_name)
            )
            if not isinstance(base_type, frog_ast.ProductType):
                continue
            if idx_val < 0 or idx_val >= len(base_type.types):
                continue

            count = sum(1 for i in occurrence_idxs if i > def_idx)
            if count < 2:
                self._record_unreachable_occurrences(
                    block,
                    f"'{var_name}[{idx_val}]'",
                    var_name,
                    def_idx,
                    len(occurrence_idxs),
                    count,
                )
                continue

            # Skip if the base variable is reassigned after its definition
            def _is_reassigned(name: str, node: frog_ast.ASTNode) -> bool:
                # F-233: peel the l-value so an element write `v[0]=e` (state
                # mutation) blocks the CSE; a bare-Variable check missed it and
                # `return v` was left reading the pre-mutation value.
                return (
                    isinstance(
                        node,
                        (
                            frog_ast.Assignment,
                            frog_ast.Sample,
                            frog_ast.UniqueSample,
                        ),
                    )
                    and lvalue_base_name(node.var) == name
                )

            # A field is checked over the whole block by _field_extractable
            # below, with reassigns_or_rebinds, which catches every write this
            # scan does.
            remaining_after_def = frog_ast.Block(list(block.statements[def_idx + 1 :]))
            if (
                not is_field
                and SearchVisitor(functools.partial(_is_reassigned, var_name)).visit(
                    remaining_after_def
                )
                is not None
            ):
                continue

            # Don't CSE when the variable's full tuple-literal
            # reconstruction ``[v[0], v[1], ..., v[n-1]]`` appears
            # somewhere in the block: extracting one index would block
            # ``SimplifyTuple``'s ``[v[0], v[1], ...] -> v`` fold-back,
            # leaving the canonical form less reduced.
            if self._has_full_reconstruction(var_name, base_type, block):
                continue

            # The field conditions come last, so a near miss is recorded only
            # when nothing above declines.
            if is_field and not self._field_extractable(
                var_name, idx_val, block, block_facts
            ):
                continue

            elem_type = base_type.types[idx_val]
            cse_name = f"__cse_{var_name}_{idx_val}__"
            target_access = frog_ast.ArrayAccess(
                frog_ast.Variable(var_name), frog_ast.Integer(idx_val)
            )

            # Create the extraction: elem_type cse_name = var[idx];
            new_assignment = frog_ast.Assignment(
                elem_type,
                frog_ast.Variable(cse_name),
                copy.deepcopy(target_access),
            )

            # Insert after the base variable's definition
            insert_at = def_idx + 1

            # Replace all occurrences of var[idx] with the CSE variable
            new_stmts = list(block.statements[:insert_at])
            new_stmts.append(new_assignment)

            remaining = frog_ast.Block(list(block.statements[insert_at:]))

            def _match_access(
                target: frog_ast.Expression, node: frog_ast.ASTNode
            ) -> bool:
                return node == target

            while True:
                match = SearchVisitor(
                    functools.partial(_match_access, target_access)
                ).visit(remaining)
                if match is None:
                    break
                remaining = ReplaceTransformer(
                    match, frog_ast.Variable(cse_name)
                ).transform(remaining)

            new_stmts.extend(remaining.statements)
            return self.transform_block(frog_ast.Block(new_stmts))

        # Slice-extraction phase: extract repeated ``v[A:B]`` slices
        # (variable base, syntactically-equal bounds) into a local
        # ``BitString<B - A> cse = v[A:B];``. Mirrors the tuple path
        # but uses structural equality on the full Slice expression.
        # Unlike the tuple path, method parameters are eligible as
        # bases (SimplifyTuple only folds ArrayAccess, not Slice, so
        # hoisting a slice of a param doesn't interact).
        # As in the tuple phase, track the statement index of each occurrence
        # so that only post-definition ones count toward the threshold.
        slice_occurrences: list[tuple[int, frog_ast.Slice]] = []
        for stmt_idx, stmt in enumerate(block.statements):

            def slice_collector(
                node: frog_ast.ASTNode, stmt_idx: int = stmt_idx
            ) -> bool:
                if isinstance(node, frog_ast.Slice) and isinstance(
                    node.the_array, frog_ast.Variable
                ):
                    slice_occurrences.append((stmt_idx, node))
                return False

            SearchVisitor(slice_collector).visit(stmt)

        # Group by structural equality.
        slice_groups: list[tuple[frog_ast.Slice, list[int]]] = []
        for stmt_idx, sl in slice_occurrences:
            for idx, (rep, idxs) in enumerate(slice_groups):
                if sl == rep:
                    idxs.append(stmt_idx)
                    break
            else:
                slice_groups.append((sl, [stmt_idx]))

        for rep_slice, occurrence_idxs in slice_groups:
            if len(occurrence_idxs) < 2:
                continue
            # F-235: the slice BOUNDS must be deterministic. A non-deterministic
            # call in a bound (`v[I.Cut():j]`) means two structurally-equal
            # slices are actually independent draws (i.i.d. per ruling 7.A.6);
            # merging them into one shared local correlates the draws.
            if has_nondeterministic_call(
                rep_slice.start, self._proof_namespace, self._proof_let_types
            ) or has_nondeterministic_call(
                rep_slice.end, self._proof_namespace, self._proof_let_types
            ):
                continue
            assert isinstance(rep_slice.the_array, frog_ast.Variable)
            var_name = rep_slice.the_array.name

            # Determine insertion point: after block-local def if any,
            # else at top (scope-external: param / field / enclosing).
            def_idx = -1
            for idx, stmt in enumerate(block.statements):
                if (
                    isinstance(
                        stmt,
                        (
                            frog_ast.Assignment,
                            frog_ast.Sample,
                            frog_ast.UniqueSample,
                        ),
                    )
                    and isinstance(stmt.var, frog_ast.Variable)
                    and stmt.var.name == var_name
                    and stmt.the_type is not None
                ):
                    def_idx = idx
                    break

            # Only occurrences the replacement step can actually reach may
            # count toward the 2+ threshold.
            count = sum(1 for i in occurrence_idxs if i > def_idx)
            if count < 2:
                self._record_unreachable_occurrences(
                    block,
                    f"the slice '{rep_slice}'",
                    var_name,
                    def_idx,
                    len(occurrence_idxs),
                    count,
                )
                continue

            # Skip if any of the slice's free variables -- the base AND the
            # bound expressions' variables -- is reassigned or rebound after
            # the def. Reassignment invalidates the hoist:
            #   - F-233: an element/slice write to the base (peeled l-value);
            #   - F-231: a bound variable reassigned between two occurrences
            #     (`v[t:t+n] ... t = n; ... v[t:t+n]`) makes the two slices span
            #     different ranges even though they are structurally equal;
            #   - F-234: a bound variable that is a `for` binder (rebound per
            #     iteration / per sibling scope) -- the shared, node-kind-complete
            #     `reassigns_or_rebinds` detects binders too.
            slice_free = referenced_variable_names(rep_slice)
            check_from = def_idx + 1 if def_idx >= 0 else 0
            remaining_block = frog_ast.Block(list(block.statements[check_from:]))
            if reassigns_or_rebinds(slice_free, remaining_block):
                continue

            insert_at = def_idx + 1 if def_idx >= 0 else 0

            # Build a CSE name that does not collide with prior hoists
            # on the same base variable (different (start, end) pairs in
            # the same block would otherwise alias). Use a counter over
            # existing assignments whose name matches the prefix.
            prefix = f"__cse_slice_{var_name}_"
            existing = 0
            for stmt in block.statements:
                if (
                    isinstance(stmt, frog_ast.Assignment)
                    and isinstance(stmt.var, frog_ast.Variable)
                    and stmt.var.name.startswith(prefix)
                ):
                    existing += 1
            cse_name = f"{prefix}{existing}__"
            length_expr = frog_ast.BinaryOperation(
                frog_ast.BinaryOperators.SUBTRACT,
                copy.deepcopy(rep_slice.end),
                copy.deepcopy(rep_slice.start),
            )
            elem_type = frog_ast.BitStringType(length_expr)

            new_assignment = frog_ast.Assignment(
                elem_type,
                frog_ast.Variable(cse_name),
                copy.deepcopy(rep_slice),
            )

            new_stmts = list(block.statements[:insert_at])
            new_stmts.append(new_assignment)
            remaining = frog_ast.Block(list(block.statements[insert_at:]))

            def _match_slice(target: frog_ast.Slice, node: frog_ast.ASTNode) -> bool:
                return node == target

            while True:
                match = SearchVisitor(functools.partial(_match_slice, rep_slice)).visit(
                    remaining
                )
                if match is None:
                    break
                remaining = ReplaceTransformer(
                    match, frog_ast.Variable(cse_name)
                ).transform(remaining)

            new_stmts.extend(remaining.statements)
            return self.transform_block(frog_ast.Block(new_stmts))

        return block


class ExtractRepeatedTupleAccess(TransformPass):
    """Extract repeated tuple element accesses and slice expressions."""

    name = "Extract Repeated Tuple Access"

    def apply(self, game: frog_ast.Game, ctx: PipelineContext) -> frog_ast.Game:
        return ExtractRepeatedTupleAccessTransformer(
            proof_namespace=ctx.proof_namespace,
            proof_let_types=ctx.proof_let_types,
            ctx=ctx,
        ).transform(game)


class InlineMultiUsePureExpression(TransformPass):
    name = "Inline Multi-Use Pure Expressions"

    def apply(self, game: frog_ast.Game, ctx: PipelineContext) -> frog_ast.Game:
        function_var_names: set[str] = set()
        if ctx.proof_let_types is not None:
            for pair in ctx.proof_let_types.type_map:
                if isinstance(pair.type, frog_ast.FunctionType):
                    function_var_names.add(pair.name)
        return InlineMultiUsePureExpressionTransformer(
            function_var_names=function_var_names,
            coercing=coercing_store_names_for(game, ctx),
            ctx=ctx,
            snapshots=type_snapshot_names(game),
        ).transform(game)


class RedundantFieldCopy(TransformPass):
    name = "Remove redundant variables for fields"

    def apply(self, game: frog_ast.Game, ctx: PipelineContext) -> frog_ast.Game:
        return RedundantFieldCopyTransformer(
            coercing_store_names_for(game, ctx), ctx
        ).transform(game)


class HoistFieldPureAliasTransformer(BlockTransformer):
    """Hoists field assignments of pure expressions before their first use.

    When a field assignment ``field = pure_expr`` (where pure_expr contains no
    non-deterministic function calls) appears AFTER a statement that uses the
    same ``pure_expr`` as a subexpression, this transform moves the field
    assignment to just before that earlier use and replaces the subexpression
    with the field variable.

    This ensures consistent canonical forms between compositions (where
    the field assignment may be ordered after a function call using the
    same subexpression) and intermediate games (where the field assignment
    naturally precedes the function call).

    Example::

        [SS, CT] v3 = KEM1.Encaps(v1[0]);
        field5 = v1[0];
      becomes:
        field5 = v1[0];
        [SS, CT] v3 = KEM1.Encaps(field5);
    """

    def __init__(
        self,
        proof_namespace: frog_ast.Namespace | None = None,
        proof_let_types: NameTypeMap | None = None,
        coercing: frozenset[str] = frozenset(),
        ctx: PipelineContext | None = None,
    ) -> None:
        self.fields: list[str] = []
        self._proof_namespace: frog_ast.Namespace = proof_namespace or {}
        self._proof_let_types: NameTypeMap | None = proof_let_types
        # F-356: names some store converts into a ModInt.
        self._coercing = coercing
        self.ctx = ctx

    def transform_game(self, game: frog_ast.Game) -> frog_ast.Game:
        self.fields = [field.name for field in game.fields]
        new_game = copy.deepcopy(game)
        new_game.methods = [self.transform(method) for method in new_game.methods]
        return new_game

    def _transform_block_wrapper(self, block: frog_ast.Block) -> frog_ast.Block:
        for i, statement in enumerate(block.statements):
            # Only handle field assignments from pure expressions
            if not (
                isinstance(statement, frog_ast.Assignment)
                and statement.the_type is None
                and isinstance(statement.var, frog_ast.Variable)
                and statement.var.name in self.fields
            ):
                continue
            expr = statement.value
            field_name = statement.var.name
            # F-356: the field holds `expr` reduced into its ModInt type, so
            # it cannot replace an earlier occurrence of `expr`.
            if field_name in self._coercing:
                note_coercing_store(
                    self.ctx, "Hoist Field Pure Alias", field_name, statement.origin
                )
                continue
            # Skip tuples, literals, and field-to-field copies
            if isinstance(
                expr,
                (
                    frog_ast.Tuple,
                    frog_ast.Integer,
                    frog_ast.Boolean,
                    frog_ast.NoneExpression,
                    frog_ast.BitStringLiteral,
                ),
            ):
                continue
            # Allow array accesses (original pattern) and local-variable copies
            # (scheme-inlining pattern where a local is copied to a field).
            # Field-to-field copies are skipped to avoid changing canonical forms
            # of games that are already matching.
            if isinstance(expr, frog_ast.Variable):
                if expr.name in self.fields:
                    continue  # field = other_field: skip
                # field = local_var: check it has a typed declaration in this block
                has_typed_decl = any(
                    isinstance(s, (frog_ast.Assignment, frog_ast.Sample))
                    and s.the_type is not None
                    and isinstance(s.var, frog_ast.Variable)
                    and s.var.name == expr.name
                    for s in block.statements[:i]
                )
                if not has_typed_decl:
                    continue  # not a local: skip
            elif not isinstance(expr, frog_ast.ArrayAccess):
                continue
            # Only handle pure expressions (no non-deterministic function calls)
            if has_nondeterministic_call(
                expr, self._proof_namespace, self._proof_let_types
            ):
                continue

            # Look for a structurally-equal subexpression in earlier statements
            def matches_expr(
                target: frog_ast.Expression, node: frog_ast.ASTNode
            ) -> bool:
                return (
                    isinstance(node, frog_ast.Expression)
                    and type(node) is type(target)
                    and node == target
                )

            def _search_use_positions(
                stmt: frog_ast.Statement,
                matcher: Callable[[frog_ast.ASTNode], bool],
            ) -> frog_ast.Expression | None:
                """Search only in use-position sub-expressions, skipping
                assignment targets (LHS) to avoid corrupting def sites."""
                if isinstance(stmt, frog_ast.Assignment):
                    return SearchVisitor(matcher).visit(stmt.value)
                if isinstance(stmt, (frog_ast.Sample, frog_ast.UniqueSample)):
                    return None
                return SearchVisitor(matcher).visit(stmt)

            def _modifies_var(name: str, node: frog_ast.ASTNode) -> bool:
                """Check if a statement modifies a variable, including nested
                element / slice / field mutations (`v[i][j] = e`, `X.f = e`;
                F-166) and `<-uniq[S]` growth of the exclusion set (F-167) --
                via the shared `_stmt_mutates_var`."""
                return _stmt_mutates_var(node, name)

            for j in range(i):
                earlier = block.statements[j]
                match = _search_use_positions(
                    earlier, functools.partial(matches_expr, expr)
                )
                if match is None:
                    continue

                # Verify the field is not referenced between j and i
                def refs_field(name: str, node: frog_ast.ASTNode) -> bool:
                    return isinstance(node, frog_ast.Variable) and node.name == name

                conflict = False
                for k in range(j, i):
                    if (
                        SearchVisitor(functools.partial(refs_field, field_name)).visit(
                            block.statements[k]
                        )
                        is not None
                    ):
                        conflict = True
                        break
                if conflict:
                    continue
                # Definedness uses the FieldAccess-SUPPRESSED read-set: a name
                # reached only through a field/array access (`M` in `|M.keys|`)
                # or a method call (`F` in `F.Eval(k)`) does not itself need a
                # prior local definition -- it is a field or a let/scheme
                # constant, always available. Requiring it to be assigned-before
                # would wrongly decline every hoist of a scheme call.
                defn_names = {
                    v.name
                    for v in VariableCollectionVisitor().visit(copy.deepcopy(expr))
                }
                all_defined = True
                for name in defn_names:
                    if name in self.fields:
                        continue
                    # Check that `name` is assigned in some statement before j

                    def assigns_var(name: str, node: frog_ast.ASTNode) -> bool:
                        return (
                            isinstance(
                                node,
                                (
                                    frog_ast.Sample,
                                    frog_ast.Assignment,
                                    frog_ast.UniqueSample,
                                ),
                            )
                            and isinstance(node.var, frog_ast.Variable)
                            and node.var.name == name
                        )

                    found_def = False
                    for k in range(j):
                        if (
                            SearchVisitor(functools.partial(assigns_var, name)).visit(
                                block.statements[k]
                            )
                            is not None
                        ):
                            found_def = True
                            break
                    if not found_def:
                        all_defined = False
                        break
                if not all_defined:
                    continue
                # Verify free variables are not modified between j and i.
                # This ensures the expression evaluates to the same value
                # at the hoist target (before j) as at the original
                # position i.  Field-type free variables must also be
                # checked — a field modified between j and i would cause
                # the hoisted expression to evaluate to a stale value.
                # F-168: use the COMPLETE read-set (`referenced_variable_names`,
                # NOT the FieldAccess-suppressing VariableCollectionVisitor) so
                # a variable read only via a view -- `M` in `h ^ |M.keys|` -- is
                # checked; otherwise a `M[7]=1` between j and i is missed and
                # the hoisted value is stale.
                stable = True
                for name in referenced_variable_names(expr):
                    for k in range(j, i):
                        if (
                            SearchVisitor(functools.partial(_modifies_var, name)).visit(
                                block.statements[k]
                            )
                            is not None
                        ):
                            stable = False
                            break
                    if not stable:
                        break
                if not stable:
                    continue
                # F-165: control-flow barrier. The field write at position i
                # is hoisted to before j. If any statement in [j, i) can exit
                # the method early (a `return`, possibly nested in an if/for),
                # then on that early-return trace the ORIGINAL write at i never
                # runs (control returned first) while the hoisted write does --
                # so the field is assigned on a trace where it previously kept
                # its prior value, observable by another oracle (A1_sep). Only
                # hoist when control from j always reaches i.
                if any(
                    SearchVisitor(
                        lambda n: isinstance(n, frog_ast.ReturnStatement)
                    ).visit(block.statements[k])
                    is not None
                    for k in range(j, i)
                ):
                    continue
                # Hoist: move field assignment to before position j,
                # replace the subexpression in position j with the field.
                # Re-find the match in a deep copy (ReplaceTransformer uses
                # identity, so we need a node from the same copy).
                new_earlier = copy.deepcopy(earlier)
                match_in_copy = _search_use_positions(
                    new_earlier, functools.partial(matches_expr, expr)
                )
                if match_in_copy is None:
                    continue
                new_earlier = ReplaceTransformer(
                    match_in_copy, frog_ast.Variable(field_name)
                ).transform(new_earlier)
                new_stmts = (
                    list(block.statements[:j])
                    + [copy.deepcopy(statement)]
                    + [new_earlier]
                    + list(block.statements[j + 1 : i])
                    + list(block.statements[i + 1 :])
                )
                return self._transform_block_wrapper(frog_ast.Block(new_stmts))
        return block


class HoistFieldPureAlias(TransformPass):
    name = "Hoist Field Pure Alias"

    def apply(self, game: frog_ast.Game, ctx: PipelineContext) -> frog_ast.Game:
        return HoistFieldPureAliasTransformer(
            proof_namespace=ctx.proof_namespace,
            proof_let_types=ctx.proof_let_types,
            coercing=coercing_store_names_for(game, ctx),
            ctx=ctx,
        ).transform(game)


def _count_assigns_recursive(node: frog_ast.ASTNode, name: str) -> int:
    """Count all assignments/samples to *name* recursively in the AST.

    Peels element/slice/field accesses via :func:`lvalue_base_name` so an
    in-place mutation (``B[0] = 5``, ``B.f = v``) counts as an assignment to
    ``B`` -- otherwise a single-use-field stability check would treat a
    later-mutated free-variable field as stable and inline a stale snapshot
    across methods (audit F-079).

    A ``<-uniq[S]`` draw also counts as an assignment to ``S``: it implicitly
    inserts the drawn value into the exclusion set (``S = S union {x}``), so a
    set field used as a uniq domain is mutated on every draw. Without this,
    the single-use-field check treats such a set as stable and either inlines
    a stale snapshot of it across methods (F-213) or eliminates it entirely,
    rewriting ``<-uniq[S]`` to ``<-uniq[{}]`` and destroying distinctness
    (F-212).
    """
    count = 0

    def _counter(n: frog_ast.ASTNode) -> bool:
        nonlocal count
        if (
            isinstance(n, (frog_ast.Assignment, frog_ast.Sample, frog_ast.UniqueSample))
            and lvalue_base_name(n.var) == name
        ):
            count += 1
        if (
            isinstance(n, frog_ast.UniqueSample)
            and n.surface_form == "uniq"
            and name in referenced_variable_names(n.unique_set)
        ):
            count += 1
        return False

    SearchVisitor(_counter).visit(node)
    return count


class InlineSingleUseFieldTransformer(BlockTransformer):
    """Inlines a field assignment ``fieldA = expr`` when fieldA is used exactly
    once across all methods and no free variable in expr is modified between the
    definition and the single use site.

    After inlining, the field declaration is removed from the game.

    This complements ``InlineSingleUseVariableTransformer`` which only handles
    typed local declarations (``Type v = expr``).  This transform handles
    untyped field assignments where the field becomes a single-use alias after
    other transforms (e.g. ``IfConditionAliasSubstitution``) eliminate uses.

    Example::

        Game Test() {
            Int field4;
            Int ct_PQ;
            Void Initialize() {
                ct_PQ = 42;
                field4 = ct_PQ;
            }
        }

    becomes::

        Game Test() {
            Int field4;
            Void Initialize() {
                field4 = 42;
            }
        }
    """

    def __init__(
        self,
        proof_namespace: frog_ast.Namespace | None = None,
        ctx: PipelineContext | None = None,
    ) -> None:
        self.field_names: list[str] = []
        self._proof_namespace: frog_ast.Namespace = proof_namespace or {}
        self.ctx = ctx

    def _transform_block_wrapper(self, block: frog_ast.Block) -> frog_ast.Block:
        return block  # All work done in transform_game

    def transform_game(self, game: frog_ast.Game) -> frog_ast.Game:
        self.field_names = [field.name for field in game.fields]
        changed = True
        result = game
        pinned = self.ctx.pinned_fields if self.ctx is not None else set()
        while changed:
            changed = False
            # Try inlining declared fields. Pinned fields (registered by a
            # producing pass via ``PipelineContext.pinned_fields``) are
            # considered only for same-method inlining; cross-method inlining
            # of a pinned field would re-expose the pattern the producer was
            # canonicalizing, preventing the fixed-point loop from converging.
            # ``_try_inline_field`` enforces the same-method-only restriction
            # when the field is pinned.
            for field_name in list(self.field_names):
                new_game = self._try_inline_field(
                    result, field_name, is_pinned=field_name in pinned
                )
                if new_game is not None:
                    result = new_game
                    self.field_names = [f.name for f in result.fields]
                    changed = True
                    break
            if changed:
                continue
            # Try inlining orphaned untyped variables: variables that have
            # untyped assignments but are NOT in the fields list (happens when
            # RemoveUnnecessaryFields removes a field declaration but leaves
            # the assignment statement).
            for orphan in self._find_orphaned_vars(result):
                new_game = self._try_inline_field(result, orphan, is_pinned=False)
                if new_game is not None:
                    result = new_game
                    self.field_names = [f.name for f in result.fields]
                    changed = True
                    break
        return result

    def _find_orphaned_vars(self, game: frog_ast.Game) -> list[str]:
        """Find variables with untyped assignments that are not in the fields list."""
        orphans: list[str] = []
        for method in game.methods:
            for stmt in method.block.statements:
                if (
                    isinstance(stmt, frog_ast.Assignment)
                    and stmt.the_type is None
                    and isinstance(stmt.var, frog_ast.Variable)
                    and stmt.var.name not in self.field_names
                    and stmt.var.name not in orphans
                ):
                    orphans.append(stmt.var.name)
        return orphans

    def _try_inline_field(
        self, game: frog_ast.Game, field_name: str, is_pinned: bool = False
    ) -> frog_ast.Game | None:
        """Try to inline a single field. Returns new game or None.

        When *is_pinned* is True, cross-method inlining is rejected: a
        producing pass (e.g. ``HoistDeterministicCallToInitialize``) has
        asked that this field survive because re-inlining it across
        methods would re-expose the pattern the producer was canonicalizing,
        causing the fixed-point loop to oscillate. Same-method inlining is
        still allowed because the producer targets non-Initialize calls,
        and same-method substitution doesn't introduce such calls.
        """

        # 1. Find the single assignment to this field across all methods.
        #    Count recursively to catch assignments inside nested blocks
        #    (if-branches, etc.) that a shallow top-level scan would miss.
        assign_count = 0
        assign_method_idx = -1
        assign_stmt_idx = -1
        assign_expr: frog_ast.Expression | None = None

        for mi, method in enumerate(game.methods):
            # Count ALL assignments (including nested) for soundness
            method_assign_count = _count_assigns_recursive(method.block, field_name)
            assign_count += method_assign_count
            # Track the top-level assignment location for inlining
            for si, stmt in enumerate(method.block.statements):
                if (
                    isinstance(stmt, frog_ast.Assignment)
                    and stmt.the_type is None
                    and isinstance(stmt.var, frog_ast.Variable)
                    and stmt.var.name == field_name
                ):
                    assign_method_idx = mi
                    assign_stmt_idx = si
                    assign_expr = stmt.value

        if assign_count != 1 or assign_expr is None:
            return None

        # 1a. F-356: a ModInt field assigned an Int holds it reduced modulo
        # the modulus, not the assigned expression.
        if field_name in coercing_store_names_for(game, self.ctx):
            note_coercing_store(
                self.ctx,
                "Inline Single-Use Field",
                field_name,
                method=game.methods[assign_method_idx].signature.name,
            )
            return None

        # 1b. A self-referential assignment (``c = c + 1``) is accumulator
        # state, not a single-use alias: the field reads its own previous value,
        # so it cannot be eliminated by substituting the definition into uses
        # (doing so both loses the cross-call accumulation and -- because the
        # value mentions the field -- makes inlining non-terminating).
        def _refs_self(node: frog_ast.ASTNode) -> bool:
            return isinstance(node, frog_ast.Variable) and node.name == field_name

        if SearchVisitor(_refs_self).visit(assign_expr) is not None:
            if self.ctx is not None:
                self.ctx.near_misses.append(
                    NearMiss(
                        transform_name="Inline Single-Use Field",
                        reason=(
                            f"Cannot inline field '{field_name}': its defining "
                            f"expression references the field itself (accumulator "
                            f"state, not a single-use alias)"
                        ),
                        location=None,
                        suggestion=None,
                        variable=field_name,
                        method=None,
                    )
                )
            return None

        # 2. Count total uses of field_name across the entire game
        def uses_field(node: frog_ast.ASTNode) -> bool:
            return isinstance(node, frog_ast.Variable) and node.name == field_name

        # F-219: a field used inside ANOTHER field's declared type (`q` in
        # `Array<Int, q>`) is a type parameter -- genuine size/shape state --
        # not a value use. The whole-game use count below WOULD count such an
        # occurrence, but the replacement step rewrites only method bodies, so
        # the field's defining assignment and declaration would be deleted while
        # the dangling type reference survives (`Array<Int, q>` with `q` gone).
        # Inlining a value into a type is never valid, so decline outright.
        for fld in game.fields:
            if SearchVisitor(uses_field).visit(fld.type) is not None:
                return None

        # F-228 (route 2): a method that locally binds `field_name` (parameter,
        # typed local, or `for` binder) shadows the field, so an occurrence of
        # the name there reads the LOCAL, not the field -- it is not a field use
        # and must never be a substitution target (inlining the field value
        # into `Chal(Int e) { h ^ e }` where `e` is the parameter freezes the
        # per-call exponent to the Initialize-time field value). Exclude such
        # methods from both the use count and the inlining.
        shadowing_midxs = {
            mi
            for mi, m in enumerate(game.methods)
            if _name_shadowed_in_method(m, field_name)
        }

        total_uses = 0
        count_game = copy.deepcopy(game)
        # Don't count the definition itself — replace the LHS variable name
        # so uses_field won't match it.
        count_def = count_game.methods[assign_method_idx].block.statements[
            assign_stmt_idx
        ]
        assert isinstance(count_def, frog_ast.Assignment)
        count_def.var = frog_ast.Variable("__placeholder__")
        # Neutralize shadowed occurrences so they are not counted as field uses.
        for mi in shadowing_midxs:
            neu = count_game.methods[mi]
            while True:
                hit = SearchVisitor(uses_field).visit(neu.block)
                if hit is None:
                    break
                neu = frog_ast.Method(
                    neu.signature,
                    ReplaceTransformer(
                        hit, frog_ast.Variable(field_name + "__shadowed__")
                    ).transform(neu.block),
                )
            count_game.methods[mi] = neu

        while True:
            found = SearchVisitor(uses_field).visit(count_game)
            if found is None:
                break
            total_uses += 1
            count_game = ReplaceTransformer(
                found, frog_ast.Variable(field_name + "__counted__")
            ).transform(count_game)

        if total_uses == 0:
            return None

        # For multi-use fields, only inline if the expression is pure
        # (no non-deterministic function calls), so duplicating it is safe.
        is_pure = not has_nondeterministic_call(
            assign_expr,
            self._proof_namespace,
            self.ctx.proof_let_types if self.ctx else None,
        )
        if total_uses > 1 and not is_pure:
            if self.ctx is not None:
                self.ctx.near_misses.append(
                    NearMiss(
                        transform_name="Inline Single-Use Field",
                        reason=(
                            f"Cannot inline field '{field_name}': "
                            f"used {total_uses} times but expression "
                            f"contains non-deterministic calls"
                        ),
                        location=None,
                        suggestion=None,
                        variable=field_name,
                        method=None,
                    )
                )
            return None

        # 3. All uses must be in the same method as the definition —
        # cross-method inlining is wrong because field values are stored once.
        all_same_method = True
        for mi, method in enumerate(game.methods):
            if mi == assign_method_idx:
                continue
            for si, stmt in enumerate(method.block.statements):
                if SearchVisitor(uses_field).visit(stmt) is not None:
                    all_same_method = False
                    break
            if not all_same_method:
                break

        # Cross-method inlining is allowed when the expression is pure and
        # all its free variables are other fields (which persist across method
        # calls with the same value), so substitution is semantics-preserving.
        cross_method = False
        if not all_same_method:
            if is_pinned:
                # Producer pinned this field; reject cross-method inline to
                # avoid oscillation with the producer's re-fire.
                return None
            # F-216: cross-method inlining substitutes the field's definition
            # into a use in ANOTHER method. That is sound only if the def runs
            # before any oracle can observe the field -- i.e. the def is in
            # Initialize (which runs once, before every oracle). If the def is
            # in an oracle, the adversary can call the USING oracle first and
            # observe the field's UNINITIALIZED value, which the inlined RHS
            # would mask (ATK-4: `b = 5` in Store, `return b` in Get; a
            # Get-before-Store call reads an undefined `b`, not 5).
            if game.methods[assign_method_idx].signature.name != "Initialize":
                if self.ctx is not None:
                    self.ctx.near_misses.append(
                        NearMiss(
                            transform_name="Inline Single-Use Field",
                            reason=(
                                f"Cannot inline field '{field_name}' across "
                                f"methods: its single definition is in "
                                f"'{game.methods[assign_method_idx].signature.name}'"
                                f", not Initialize, so another oracle could "
                                f"observe it uninitialized before that method "
                                f"runs"
                            ),
                            location=None,
                            suggestion=None,
                            variable=field_name,
                            method=None,
                        )
                    )
                return None
            # F-349: Initialize may return before the definition, leaving the
            # field at its initial value for every later oracle.
            if may_return_before(
                game.methods[assign_method_idx].block.statements, assign_stmt_idx
            ):
                if self.ctx is not None:
                    self.ctx.near_misses.append(
                        NearMiss(
                            transform_name="Inline Single-Use Field",
                            reason=(
                                f"Cannot inline field '{field_name}' across "
                                f"methods: Initialize may return before its "
                                f"definition"
                            ),
                            location=None,
                            suggestion=(
                                "Move the definition above any return in " "Initialize"
                            ),
                            variable=field_name,
                            method="Initialize",
                        )
                    )
                return None
            if not is_pure:
                if self.ctx is not None:
                    self.ctx.near_misses.append(
                        NearMiss(
                            transform_name="Inline Single-Use Field",
                            reason=(
                                f"Cannot inline field '{field_name}': "
                                f"used across multiple methods and expression "
                                f"contains non-deterministic calls"
                            ),
                            location=None,
                            suggestion=None,
                            variable=field_name,
                            method=None,
                        )
                    )
                return None
            # All free variables in the expression must be fields (accessible
            # from any method) — local variables would be out of scope.
            # Additionally, each free-variable field must:
            #   - be assigned at most once in the entire game (stable value)
            #   - be assigned in the same method and BEFORE the current
            #     field's assignment (so its value was already determined)
            # F-218: use the FieldAccess-complete read-set so a view-carried
            # read (`0 in M.keys`) contributes its backing field `M`. The
            # VariableCollectionVisitor skips variables under a FieldAccess, so
            # such an expression yielded an EMPTY free-var set and both
            # stability gates below became vacuous -- letting a field whose RHS
            # reads a mutated map inline cross-method as if it were stable.
            # Subtract proof-namespace names: a primitive object like `G` in
            # `G.evaluate(1)` is a FieldAccess object that
            # referenced_variable_names reports but is not a game variable whose
            # stability matters (VariableCollectionVisitor skipped it).
            free_vars = referenced_variable_names(assign_expr) - set(
                self._proof_namespace
            )
            # Use the game's actual fields (not ``self.field_names``,
            # which is only refreshed at the ``transform_game`` level).
            field_name_set = {f.name for f in game.fields}
            # Promotion branch: when some free vars are Initialize-locals
            # rather than fields, try to promote them to fields so the
            # cross-method inline can then fire.  See
            # ``InlineSingleUseFieldViaLocalPromotion.md``.
            #
            # Gate: only attempt promotion when the field's RHS is a
            # top-level bitstring concatenation (``||`` chain).  This is
            # the shape used for Hash-input layouts that
            # ``ConcatEqualityDecompose`` matches against a slice-wise
            # equality on the use side.  Other shapes (e.g. tuple
            # projections ``v[0]``) do not benefit from promotion and
            # can perturb the canonical form that already works via
            # other routes.
            is_concat_chain = (
                isinstance(assign_expr, frog_ast.BinaryOperation)
                and assign_expr.operator == frog_ast.BinaryOperators.OR
            )
            local_fv_names: list[str] = sorted(
                n for n in free_vars if n not in field_name_set
            )
            if local_fv_names and is_concat_chain:
                promoted = self._try_promote_locals(
                    game,
                    field_name,
                    local_fv_names,
                    assign_method_idx,
                    assign_stmt_idx,
                )
                if promoted is None:
                    return None
                return self._try_inline_field(promoted, field_name)
            can_cross_method = True
            for fv in sorted(free_vars):
                if fv not in field_name_set:
                    can_cross_method = False
                    break
                # Check that this free-variable field is assigned/sampled
                # at most once across the whole game (stable value).
                fv_assign_count = sum(
                    _count_assigns_recursive(m.block, fv) for m in game.methods
                )
                if fv_assign_count > 1:
                    can_cross_method = False
                    break
                # The free var's assignment must be in the same method and
                # before the current field's assignment, so the value was
                # determined before capture.
                fv_assigned_before = False
                method_stmts = game.methods[assign_method_idx].block.statements
                for si in range(assign_stmt_idx):
                    stmt = method_stmts[si]
                    if (
                        isinstance(
                            stmt,
                            (
                                frog_ast.Assignment,
                                frog_ast.Sample,
                                frog_ast.UniqueSample,
                            ),
                        )
                        and isinstance(stmt.var, frog_ast.Variable)
                        and stmt.var.name == fv
                    ):
                        fv_assigned_before = True
                        break
                if not fv_assigned_before:
                    can_cross_method = False
                    break
            if not can_cross_method:
                if self.ctx is not None:
                    self.ctx.near_misses.append(
                        NearMiss(
                            transform_name="Inline Single-Use Field",
                            reason=(
                                f"Cannot inline field '{field_name}': "
                                f"used across multiple methods and expression "
                                f"references non-field or reassigned variables"
                            ),
                            location=None,
                            suggestion=None,
                            variable=field_name,
                            method=None,
                        )
                    )
                return None
            # Also check: no use of the field before its assignment in
            # the assignment method (same as step 4 for same-method path).
            for si in range(assign_stmt_idx):
                stmt = game.methods[assign_method_idx].block.statements[si]
                if SearchVisitor(uses_field).visit(stmt) is not None:
                    can_cross_method = False
                    break
            if not can_cross_method:
                if self.ctx is not None:
                    self.ctx.near_misses.append(
                        NearMiss(
                            transform_name="Inline Single-Use Field",
                            reason=(
                                f"Cannot inline field '{field_name}': "
                                f"used across multiple methods with "
                                f"use-before-def in assignment method"
                            ),
                            location=None,
                            suggestion=None,
                            variable=field_name,
                            method=None,
                        )
                    )
                return None
            cross_method = True

        if not cross_method:
            # 4. Check that no use occurs before the definition (use-before-def).
            #    If a field is used at position u < d in the same method, the use
            #    reads the field value from a *previous* invocation; inlining the
            #    current call's expression would be semantically wrong.
            first_use_idx = -1
            last_use_idx = -1
            for si, stmt in enumerate(game.methods[assign_method_idx].block.statements):
                if si == assign_stmt_idx:
                    continue
                if SearchVisitor(uses_field).visit(stmt) is not None:
                    if first_use_idx == -1:
                        first_use_idx = si
                    last_use_idx = si

            if 0 <= first_use_idx < assign_stmt_idx:
                return None

            # 5. Check that no free variable in expr is modified between
            #    def and last use
            if last_use_idx >= 0:
                # F-218: FieldAccess-complete read-set (sees `M` in `0 in
                # M.keys`) so the interference window is not vacuous for
                # view-carried reads; drop proof-namespace objects (`G` in
                # `G.evaluate(..)`) which are not game variables.
                free_vars = referenced_variable_names(assign_expr) - set(
                    self._proof_namespace
                )
                # F-215: include the LAST-USE statement in the scan. The slice
                # `[assign+1 : last_use]` excluded it, so a write to a free var
                # INSIDE a compound last-use statement -- executed before the
                # field's use within that statement (`if (c) { ctr = 100;
                # return A; }`) -- escaped, and inlining `A -> ctr` then read the
                # post-write value. Scanning the whole last-use statement is
                # conservatively sound: it may also flag a write that happens
                # AFTER the use in that statement (where inlining would be safe),
                # but that only costs a missed simplification, never soundness.
                intermediate_stmts = game.methods[assign_method_idx].block.statements[
                    assign_stmt_idx + 1 : last_use_idx + 1
                ]
                intermediate = frog_ast.Block(list(intermediate_stmts))

                # F-214: use the complete shared scanner so the interference
                # window catches a nested element/slice/field write AND a
                # `<-uniq[S]` insertion that grows S (ATK-3/ATK-3u) -- the
                # private bare-Variable scan missed both. (The F-079 counter
                # fix never reached this step-5 scan.)
                if reassigns_or_rebinds(free_vars, intermediate):
                    return None

        # 6. Perform the inlining — replace occurrences across methods.
        #    In the assignment method, only replace uses AFTER the assignment
        #    (uses before the def read a prior value and must not be replaced).
        new_game = copy.deepcopy(game)

        for mi, method in enumerate(new_game.methods):
            if mi in shadowing_midxs:
                continue  # occurrences here are the shadowing local, not the field
            new_stmts = list(method.block.statements)
            for si, stmt in enumerate(new_stmts):
                if mi == assign_method_idx and si <= assign_stmt_idx:
                    continue
                while True:
                    field_node = SearchVisitor(uses_field).visit(stmt)
                    if field_node is None:
                        break
                    stmt = ReplaceTransformer(
                        field_node, copy.deepcopy(assign_expr)
                    ).transform(stmt)
                new_stmts[si] = stmt
            method.block = frog_ast.Block(new_stmts)

        # Remove the definition statement
        method = new_game.methods[assign_method_idx]
        method.block = frog_ast.Block(
            list(method.block.statements[:assign_stmt_idx])
            + list(method.block.statements[assign_stmt_idx + 1 :])
        )

        # Remove the field declaration
        new_game.fields = [f for f in new_game.fields if f.name != field_name]

        return new_game

    # pylint: disable=too-many-arguments,too-many-positional-arguments
    def _try_promote_locals(
        self,
        game: frog_ast.Game,
        field_name: str,
        local_names: list[str],
        assign_method_idx: int,
        assign_stmt_idx: int,
    ) -> frog_ast.Game | None:
        """Promote each local in ``local_names`` to a game field so the
        cross-method inlining path can treat its RHS as referencing only
        fields.  Returns the promoted game, or ``None`` if any local is
        not a promotion candidate (emitting a ``NearMiss`` describing
        which precondition failed).

        A local ``L`` is a promotion candidate iff:

        1. Its sole defining statement is a top-level ``Sample``,
           ``UniqueSample``, or typed ``Assignment`` in the same method
           as the field being inlined, at an index strictly less than
           ``assign_stmt_idx``.
        2. ``_count_assigns_recursive`` over the whole game returns 1 for
           ``L`` (no reassignments anywhere).

        The soundness argument (see design doc
        ``2026-04-22-promote-locals-for-cross-method-inline-design.md``)
        relies on Initialize executing exactly once per game lifecycle,
        so a single top-level definition in Initialize has the same
        lifetime as a field assigned in Initialize.
        """
        method = game.methods[assign_method_idx]
        method_stmts = method.block.statements
        existing_field_names = {f.name for f in game.fields}
        reserved = set(existing_field_names)
        promotions: list[tuple[str, str, frog_ast.Type, int, frog_ast.Statement]] = []
        for local_name in local_names:
            # Total assignments across whole game must equal 1.
            total = sum(
                _count_assigns_recursive(m.block, local_name) for m in game.methods
            )
            if total != 1:
                if self.ctx is not None:
                    self.ctx.near_misses.append(
                        NearMiss(
                            transform_name="Inline Single-Use Field",
                            reason=(
                                f"Cannot promote local '{local_name}' for "
                                f"cross-method inlining of field "
                                f"'{field_name}': reassigned {total} times "
                                f"(need exactly 1)"
                            ),
                            location=None,
                            suggestion=None,
                            variable=local_name,
                            method=None,
                        )
                    )
                return None
            # Locate the defining statement: top-level typed
            # Sample/UniqueSample/Assignment in the same method, before
            # the field's assignment.
            def_idx = -1
            def_stmt: frog_ast.Statement | None = None
            for si in range(assign_stmt_idx):
                stmt = method_stmts[si]
                if (
                    isinstance(
                        stmt,
                        (
                            frog_ast.Sample,
                            frog_ast.UniqueSample,
                            frog_ast.Assignment,
                        ),
                    )
                    and stmt.the_type is not None
                    and isinstance(stmt.var, frog_ast.Variable)
                    and stmt.var.name == local_name
                ):
                    def_idx = si
                    def_stmt = stmt
                    break
            if def_stmt is None:
                # Distinguish: defined later (in this method, after the
                # field) vs not at top level in this method at all.
                defined_later = False
                defined_nested = False
                for si in range(assign_stmt_idx, len(method_stmts)):
                    stmt = method_stmts[si]
                    if (
                        isinstance(
                            stmt,
                            (
                                frog_ast.Sample,
                                frog_ast.UniqueSample,
                                frog_ast.Assignment,
                            ),
                        )
                        and stmt.the_type is not None
                        and isinstance(stmt.var, frog_ast.Variable)
                        and stmt.var.name == local_name
                    ):
                        defined_later = True
                        break
                if not defined_later:
                    # Count == 1, but no top-level typed def in this
                    # method at all — it must be inside a nested block
                    # or be an untyped assignment.
                    defined_nested = True
                if self.ctx is not None:
                    if defined_later:
                        reason = (
                            f"Cannot promote local '{local_name}' for "
                            f"cross-method inlining of field "
                            f"'{field_name}': defined after field's "
                            f"assignment"
                        )
                    elif defined_nested:
                        reason = (
                            f"Cannot promote local '{local_name}' for "
                            f"cross-method inlining of field "
                            f"'{field_name}': defined in a nested block "
                            f"or via an untyped assignment, not at top "
                            f"level"
                        )
                    else:
                        reason = (
                            f"Cannot promote local '{local_name}' for "
                            f"cross-method inlining of field "
                            f"'{field_name}': defining statement is not "
                            f"a sample or typed assignment"
                        )
                    self.ctx.near_misses.append(
                        NearMiss(
                            transform_name="Inline Single-Use Field",
                            reason=reason,
                            location=None,
                            suggestion=None,
                            variable=local_name,
                            method=None,
                        )
                    )
                return None
            assert isinstance(
                def_stmt,
                (frog_ast.Sample, frog_ast.UniqueSample, frog_ast.Assignment),
            )
            assert def_stmt.the_type is not None
            i = 0
            while f"_promoted_{local_name}_{i}" in reserved:
                i += 1
            new_name = f"_promoted_{local_name}_{i}"
            reserved.add(new_name)
            promotions.append(
                (local_name, new_name, def_stmt.the_type, def_idx, def_stmt)
            )

        # Build the promoted game.
        new_game = copy.deepcopy(game)
        for local_name, new_name, ftype, _, _ in promotions:
            new_game.fields.append(frog_ast.Field(copy.deepcopy(ftype), new_name, None))
        new_stmts = list(new_game.methods[assign_method_idx].block.statements)
        for local_name, new_name, _, def_idx, _ in promotions:
            old = new_stmts[def_idx]
            if isinstance(old, frog_ast.Sample):
                new_stmts[def_idx] = frog_ast.Sample(
                    None,
                    frog_ast.Variable(new_name),
                    copy.deepcopy(old.sampled_from),
                )
            elif isinstance(old, frog_ast.UniqueSample):
                new_stmts[def_idx] = frog_ast.UniqueSample(
                    None,
                    frog_ast.Variable(new_name),
                    copy.deepcopy(old.unique_set),
                    copy.deepcopy(old.sampled_from),
                    old.surface_form,
                )
            elif isinstance(old, frog_ast.Assignment):
                new_stmts[def_idx] = frog_ast.Assignment(
                    None,
                    frog_ast.Variable(new_name),
                    copy.deepcopy(old.value),
                )
        new_game.methods[assign_method_idx].block = frog_ast.Block(new_stmts)
        for local_name, new_name, _, _, _ in promotions:
            matcher = functools.partial(
                lambda name, node: (
                    isinstance(node, frog_ast.Variable) and node.name == name
                ),
                local_name,
            )
            while True:
                found = SearchVisitor(matcher).visit(new_game)
                if found is None:
                    break
                new_game = ReplaceTransformer(
                    found, frog_ast.Variable(new_name)
                ).transform(new_game)
        return new_game


class InlineSingleUseField(TransformPass):
    name = "Inline Single-Use Field"

    def apply(self, game: frog_ast.Game, ctx: PipelineContext) -> frog_ast.Game:
        return InlineSingleUseFieldTransformer(
            proof_namespace=ctx.proof_namespace, ctx=ctx
        ).transform(game)


# ---------------------------------------------------------------------------
# HoistGroupExpToInitialize — cache field^X computations as new fields
# ---------------------------------------------------------------------------


def _locate_initialize_index(game: frog_ast.Game) -> int | None:
    """Return the index of the ``Initialize`` method in ``game.methods``, or
    ``None`` if no method named ``Initialize`` exists.  Shared by every
    Initialize-targeting pass in this module (HoistGroupExpToInitialize,
    RefactorGroupElemFieldExp, HoistDeterministicCallToInitialize,
    SplitOpaqueTupleField)."""
    for mi, method in enumerate(game.methods):
        if method.signature.name == "Initialize":
            return mi
    return None


def _is_groupelem_field(fld: frog_ast.Field) -> bool:
    return isinstance(fld.type, frog_ast.GroupElemType)


def _free_var_names(expr: frog_ast.Expression) -> set[str]:
    # F-168/F-227: use the FieldAccess-complete scanner so a read through a
    # field/array/slice access (`M.keys`, `M[k]`, `X.f`) counts as a free
    # reference to its base. `VariableCollectionVisitor` suppresses those
    # bases, so a hoist/alias could move an expression while missing its
    # dependency on (or a later write to) the accessed field.
    return referenced_variable_names(expr)


def _stmt_writes_var(stmt: frog_ast.Statement, name: str) -> bool:
    """True if *stmt* (top-level only) assigns/samples to ``name``."""
    return (
        isinstance(stmt, (frog_ast.Assignment, frog_ast.Sample, frog_ast.UniqueSample))
        and isinstance(stmt.var, frog_ast.Variable)
        and stmt.var.name == name
    )


class _GroupExpFinder(Visitor[Optional[frog_ast.BinaryOperation]]):
    """Find the first ``Variable(name) ^ <expr>`` BinaryOperation in a tree."""

    def __init__(self, base_field_name: str) -> None:
        self._base_field_name = base_field_name
        self._found: Optional[frog_ast.BinaryOperation] = None

    def result(self) -> Optional[frog_ast.BinaryOperation]:
        return self._found

    def leave_binary_operation(self, node: frog_ast.BinaryOperation) -> None:
        if self._found is not None:
            return
        if node.operator != frog_ast.BinaryOperators.EXPONENTIATE:
            return
        if (
            isinstance(node.left_expression, frog_ast.Variable)
            and node.left_expression.name == self._base_field_name
        ):
            self._found = node


class HoistGroupExpToInitializeTransformer:
    """Hoist ``<F> ^ <X>`` expressions into a fresh field assigned in Init,
    where ``F`` is a single-write ``GroupElem<G>`` field with a pure
    deterministic RHS and ``X`` is a stable expression.

    Soundness: the new field captures the value of ``F.rhs ^ X`` at
    Initialize-end.  This is semantics-preserving when:

    1. ``F`` is assigned exactly once, at top level of ``Initialize``.
    2. ``F``'s RHS contains no non-deterministic call.
    3. Every free variable of ``X`` is a game field or game parameter
       (cross-method-visible, stable across oracle calls).
    4. None of the free variables of ``F.rhs`` or ``X`` are reassigned
       after ``F``'s definition (in or outside ``Initialize``).

    The new field's RHS is the inlined form ``F.rhs ^ X`` so that the
    immediately-following ``GroupElem Simplification`` pass can fold any
    nested power-of-power.

    Motivation: closes the gap where ``field1 = G.generator ^ v1`` and a
    use site ``field1 ^ field2`` would otherwise hide the nested
    ``(g^v1)^field2`` pattern from the algebraic simplifier.
    """

    def __init__(self, ctx: PipelineContext) -> None:
        self.ctx = ctx

    def transform(self, game: frog_ast.Game) -> frog_ast.Game:
        result = game
        changed = True
        while changed:
            changed = False
            new_game = self._try_one_hoist(result)
            if new_game is not None:
                result = new_game
                changed = True
        return result

    # pylint: disable-next=too-many-return-statements,too-many-locals,too-many-branches
    def _try_one_hoist(self, game: frog_ast.Game) -> frog_ast.Game | None:
        init_idx = _locate_initialize_index(game)
        if init_idx is None:
            return None

        # Defensive guard: if Initialize has an early return (nested in if/for,
        # or any non-terminal ReturnStatement), splicing a new assignment could
        # be skipped on the early-return path.  Well-typed FrogLang Void
        # Initialize methods cannot produce this shape through the parser, but
        # AST-level consumers could.  Mirrors HoistDeterministicCallToInitialize.
        init_stmts_for_guard = game.methods[init_idx].block.statements
        if _has_early_return_in_init(init_stmts_for_guard):
            return None

        field_names = {f.name for f in game.fields}
        param_names = {p.name for p in game.parameters}

        # Walk every GroupElem field eligible to be a base.
        for fld in game.fields:
            if not _is_groupelem_field(fld):
                continue
            base_info = self._eligible_base(game, fld.name, init_idx)
            if base_info is None:
                # Only diagnose when there's actually a ``<fld> ^ X`` use
                # site that would have been hoisted but for the failure;
                # silent otherwise to keep diagnostics signal-rich.
                if self._field_has_exp_use(game, fld.name, init_idx):
                    nd_stmt = self._initialize_assignment_is_nondeterministic(
                        game, fld.name, init_idx
                    )
                    if nd_stmt is not None:
                        self.ctx.near_misses.append(
                            NearMiss(
                                transform_name=(
                                    "Hoist GroupElem Exponent To Initialize"
                                ),
                                reason=(
                                    f"Field {fld.name!r}'s Initialize "
                                    "assignment has a non-deterministic "
                                    "RHS; cannot hoist (the cached value "
                                    "could differ from the per-oracle live "
                                    "computation)."
                                ),
                                location=nd_stmt.origin,
                                suggestion=(
                                    "Replace the non-deterministic call "
                                    "in the field's RHS with a "
                                    "deterministic one, or hoist that "
                                    "call first via "
                                    "Hoist Deterministic Call to "
                                    "Initialize."
                                ),
                                variable=fld.name,
                                method="Initialize",
                            )
                        )
                continue
            base_assign_idx, base_rhs = base_info

            # Look for `<base> ^ X` in any non-Init method.
            for mi, method in enumerate(game.methods):
                if mi == init_idx:
                    continue
                hit = _GroupExpFinder(fld.name).visit(method.block)
                if hit is None:
                    continue
                exp_x = hit.right_expression
                # X must be stable: free vars all in fields or params, AND not
                # locally shadowed in this method. F-228: a parameter or `for`
                # binder of `method` reusing a field's name makes the per-call
                # binding masquerade as the stable field, so the exponent is
                # wrongly frozen to the Initialize-time field value. Treat any
                # shadowed free var as unstable.
                method_bound = _method_bound_names(method)
                unstable = sorted(
                    n
                    for n in _free_var_names(exp_x)
                    if (n not in field_names and n not in param_names)
                    or n in method_bound
                )
                if unstable:
                    self.ctx.near_misses.append(
                        NearMiss(
                            transform_name=("Hoist GroupElem Exponent To Initialize"),
                            reason=(
                                f"Exponent of {fld.name!r} ^ X in method "
                                f"{method.signature.name!r} has free "
                                f"variable {unstable[0]!r} that is not a "
                                "game field or parameter; the exponent "
                                "must be stable across oracle calls."
                            ),
                            location=hit.origin,
                            suggestion=(
                                f"Promote {unstable[0]!r} to a game field "
                                "assigned only in Initialize, or rephrase "
                                "the exponent to use only fields and "
                                "parameters."
                            ),
                            variable=unstable[0],
                            method=method.signature.name,
                        )
                    )
                    continue
                # Free vars of base_rhs and X must not be mutated after the
                # base's definition.
                free_all = _free_var_names(base_rhs) | _free_var_names(exp_x)
                mutated = self._free_vars_stable_after_base(
                    game, init_idx, base_assign_idx, free_all
                )
                if mutated:
                    bad = sorted(mutated)[0]
                    self.ctx.near_misses.append(
                        NearMiss(
                            transform_name=("Hoist GroupElem Exponent To Initialize"),
                            reason=(
                                f"Free variable {bad!r} of the base or "
                                "exponent is mutated after the base's "
                                f"assignment in Initialize (or in another "
                                "method); hoisting would cache a stale "
                                "value."
                            ),
                            location=hit.origin,
                            suggestion=(
                                f"Stop reassigning {bad!r} after the "
                                "base's definition, or move the offending "
                                "write into Initialize before the base."
                            ),
                            variable=bad,
                            method=method.signature.name,
                        )
                    )
                    continue
                if any(n == fld.name for n in _free_var_names(exp_x)):
                    continue  # avoid degenerate self-reference
                fresh = self._fresh_name(field_names)
                # Mark as pinned so ``InlineSingleUseField`` leaves it
                # alone — see ``PipelineContext.pinned_fields``.
                self.ctx.pinned_fields.add(fresh)
                return self._build_hoisted_game(
                    game,
                    init_idx,
                    base_assign_idx,
                    base_rhs,
                    exp_x,
                    fresh,
                    target_method_idx=mi,
                    target_node=hit,
                )
        return None

    @staticmethod
    def _fresh_name(existing: set[str]) -> str:
        i = 0
        while True:
            name = f"_hge_{i}"
            if name not in existing:
                return name
            i += 1

    def _eligible_base(
        self, game: frog_ast.Game, field_name: str, init_idx: int
    ) -> tuple[int, frog_ast.Expression] | None:
        total = sum(_count_assigns_recursive(m.block, field_name) for m in game.methods)
        if total != 1:
            return None
        init_stmts = list(game.methods[init_idx].block.statements)
        for si, stmt in enumerate(init_stmts):
            if (
                isinstance(stmt, frog_ast.Assignment)
                and stmt.the_type is None
                and isinstance(stmt.var, frog_ast.Variable)
                and stmt.var.name == field_name
            ):
                if has_nondeterministic_call(
                    stmt.value, self.ctx.proof_namespace, self.ctx.proof_let_types
                ):
                    return None
                return si, stmt.value
        return None

    @staticmethod
    def _free_vars_stable_after_base(
        game: frog_ast.Game,
        init_idx: int,
        base_assign_idx: int,
        names: set[str],
    ) -> set[str]:
        """Return the subset of *names* that is mutated after the base
        assignment (in Initialize after ``base_assign_idx``, or in any
        other method).  An empty set means the names are stable, i.e. the
        precondition holds."""
        if not names:
            return set()

        def writes_to(node: frog_ast.ASTNode) -> set[str]:
            hits: set[str] = set()

            def _visit(n: frog_ast.ASTNode) -> bool:
                if isinstance(
                    n,
                    (frog_ast.Assignment, frog_ast.Sample, frog_ast.UniqueSample),
                ):
                    if isinstance(n.var, frog_ast.Variable) and n.var.name in names:
                        hits.add(n.var.name)
                    else:
                        # ``arr[i] = v`` / ``M[k] = v`` mutates the base
                        # container named by the root Variable — treat as a
                        # write to that name.
                        root = n.var
                        while isinstance(root, frog_ast.ArrayAccess):
                            root = root.the_array
                        if isinstance(root, frog_ast.Variable) and root.name in names:
                            hits.add(root.name)
                return False

            SearchVisitor(_visit).visit(node)
            return hits

        mutated: set[str] = set()
        init_stmts = game.methods[init_idx].block.statements
        for si in range(base_assign_idx + 1, len(init_stmts)):
            mutated |= writes_to(init_stmts[si])
        for mi, method in enumerate(game.methods):
            if mi == init_idx:
                continue
            for stmt in method.block.statements:
                mutated |= writes_to(stmt)
        return mutated

    @staticmethod
    def _field_has_exp_use(game: frog_ast.Game, field_name: str, init_idx: int) -> bool:
        """True iff some non-Initialize method contains ``field_name ^ X``."""
        for mi, method in enumerate(game.methods):
            if mi == init_idx:
                continue
            if _GroupExpFinder(field_name).visit(method.block) is not None:
                return True
        return False

    def _initialize_assignment_is_nondeterministic(
        self, game: frog_ast.Game, field_name: str, init_idx: int
    ) -> frog_ast.Assignment | None:
        """If *field_name* is assigned at top level of Initialize with a
        non-deterministic RHS, return that Assignment; else None."""
        init_stmts = game.methods[init_idx].block.statements
        for stmt in init_stmts:
            if (
                isinstance(stmt, frog_ast.Assignment)
                and stmt.the_type is None
                and isinstance(stmt.var, frog_ast.Variable)
                and stmt.var.name == field_name
            ):
                # Caller established ``_eligible_base`` returned None; among
                # the silent reasons (no assignment / not top-level / not
                # GroupElem), non-determinism is the only one we surface.
                if has_nondeterministic_call(
                    stmt.value,
                    self.ctx.proof_namespace,
                    self.ctx.proof_let_types,
                ):
                    return stmt
                return None
        return None

    # pylint: disable-next=too-many-arguments,too-many-positional-arguments
    def _build_hoisted_game(
        self,
        game: frog_ast.Game,
        init_idx: int,
        base_assign_idx: int,
        base_rhs: frog_ast.Expression,
        exp_x: frog_ast.Expression,
        fresh_name: str,
        target_method_idx: int,
        target_node: frog_ast.BinaryOperation,
    ) -> frog_ast.Game:
        new_game = copy.deepcopy(game)
        # Append field declaration.
        new_field = frog_ast.Field(
            the_type=frog_ast.GroupElemType(
                copy.deepcopy(_first_group_arg(base_rhs, exp_x))
            ),
            name=fresh_name,
            value=None,
        )
        new_game.fields = list(new_game.fields) + [new_field]
        # Insert assignment in Initialize right after base's def.
        init = new_game.methods[init_idx]
        init_stmts = list(init.block.statements)
        new_assign = frog_ast.Assignment(
            the_type=None,
            var=frog_ast.Variable(fresh_name),
            value=frog_ast.BinaryOperation(
                frog_ast.BinaryOperators.EXPONENTIATE,
                copy.deepcopy(base_rhs),
                copy.deepcopy(exp_x),
            ),
        )
        init_stmts.insert(base_assign_idx + 1, new_assign)
        init.block = frog_ast.Block(init_stmts)
        # Replace the matched expression in the target method with the new
        # field reference.  Re-find by structural equality (target_node was
        # found on the original `game`, not on `new_game`).
        target_method = new_game.methods[target_method_idx]

        def _matches_target(n: frog_ast.ASTNode) -> bool:
            return isinstance(n, frog_ast.BinaryOperation) and n == target_node

        match = SearchVisitor(_matches_target).visit(target_method.block)
        if match is not None:
            target_method.block = ReplaceTransformer(
                match, frog_ast.Variable(fresh_name)
            ).transform(target_method.block)
        return new_game


def _first_group_arg(
    *exprs: frog_ast.Expression,
) -> frog_ast.Expression:
    """Best-effort: extract the ``G`` from a ``GroupGenerator(G)`` if any of
    *exprs* contains one; else default to ``Variable('G')``.

    The new field's type only needs to be a syntactic ``GroupElem<G>`` for
    the typechecker; later passes infer types from context.
    """
    for e in exprs:

        def _find(n: frog_ast.ASTNode) -> bool:
            return isinstance(n, frog_ast.GroupGenerator)

        gen = SearchVisitor(_find).visit(e)
        if isinstance(gen, frog_ast.GroupGenerator):
            return copy.deepcopy(gen.group)
    return frog_ast.Variable("G")


class HoistGroupExpToInitialize(TransformPass):
    name = "Hoist GroupElem Exponent To Initialize"

    def apply(self, game: frog_ast.Game, ctx: PipelineContext) -> frog_ast.Game:
        return HoistGroupExpToInitializeTransformer(ctx).transform(game)


# ---------------------------------------------------------------------------
# RefactorGroupElemFieldExp — rewrite ``g^(a*b)`` field RHS as ``F^b`` when
# another field already holds ``g^a``.
# ---------------------------------------------------------------------------


def _exp_with_generator_base(
    expr: frog_ast.Expression,
) -> Optional[tuple[frog_ast.Expression, frog_ast.Expression]]:
    """If *expr* is ``<group>.generator ^ <e>``, return ``(<group>, <e>)``.

    The group is returned (F-222) so callers can refuse to pair two
    generator-based fields whose groups differ: ``g_G^(a*b)`` must not be
    refactored as ``(g_H^a)^b`` -- that crosses groups and is ill-typed.
    """
    if not isinstance(expr, frog_ast.BinaryOperation):
        return None
    if expr.operator != frog_ast.BinaryOperators.EXPONENTIATE:
        return None
    base = expr.left_expression
    if (
        isinstance(base, frog_ast.FieldAccess)
        and base.name == "generator"
        and isinstance(base.the_object, frog_ast.Variable)
    ):
        return (base.the_object, expr.right_expression)
    if isinstance(base, frog_ast.GroupGenerator):
        return (base.group, expr.right_expression)
    return None


class RefactorGroupElemFieldExpTransformer:
    """Express ``Field1 = g^(a*b)`` as ``Field1 = Field2 ^ b`` when there
    is a separate ``Field2 = g^a`` already, both assigned at top level of
    ``Initialize`` and ``Field2`` defined first.

    Bridges otherwise-canonical games where one side directly uses
    ``Field1`` in a comparison against ``c^b`` and the other side has the
    comparison structurally eliminated.  After refactoring, the
    :class:`InjectiveEqualitySimplify` field-RHS substitution path can
    re-express the comparison using cross-method-visible fields only.

    Soundness: ``g^(a*b) = (g^a)^b = Field2^b`` and both fields'
    Initialize-time values are otherwise identical to before.
    """

    def __init__(self, ctx: PipelineContext) -> None:
        self.ctx = ctx

    def transform(self, game: frog_ast.Game) -> frog_ast.Game:
        result = game
        changed = True
        while changed:
            changed = False
            new_game = self._try_one(result)
            if new_game is not None:
                result = new_game
                changed = True
        return result

    def _try_one(self, game: frog_ast.Game) -> frog_ast.Game | None:
        init_idx = _locate_initialize_index(game)
        if init_idx is None:
            return None
        init_stmts = list(game.methods[init_idx].block.statements)
        # F-224: if Initialize has an early return (nested in if/for), the
        # field assignments this pass reasons over may run on only some
        # traces, and moving f2 across the early return changes which traces
        # define it -- turning a read of the default into a read of the
        # assigned value (attack A5). Three sibling Initialize-targeting
        # passes carry this guard; refuse to refactor when Initialize can
        # return early.
        if _has_early_return_in_init(init_stmts):
            return None
        gen_field_assigns: dict[
            str, tuple[int, frog_ast.Expression, frog_ast.Expression]
        ] = {}
        for si, stmt in enumerate(init_stmts):
            if not (
                isinstance(stmt, frog_ast.Assignment)
                and stmt.the_type is None
                and isinstance(stmt.var, frog_ast.Variable)
            ):
                continue
            name = stmt.var.name
            fld = next((f for f in game.fields if f.name == name), None)
            if fld is None or not isinstance(fld.type, frog_ast.GroupElemType):
                continue
            total = sum(_count_assigns_recursive(m.block, name) for m in game.methods)
            if total != 1:
                continue
            gen = _exp_with_generator_base(stmt.value)
            if gen is None:
                continue
            group, exponent = gen
            gen_field_assigns[name] = (si, exponent, group)

        for f1_name, (f1_idx, f1_exp, f1_group) in gen_field_assigns.items():
            if not isinstance(f1_exp, frog_ast.BinaryOperation):
                # Bare exponent like ``g ^ a`` — not a Field1 candidate;
                # such fields plausibly serve as Field2.  Stay silent.
                continue
            if f1_exp.operator != frog_ast.BinaryOperators.MULTIPLY:
                # Almost-fires shape: the exponent is a BinaryOperation
                # (e.g., ``a + b`` or ``a - b``) but not multiplication,
                # so the power-of-power identity doesn't apply.
                if any(other_name != f1_name for other_name in gen_field_assigns):
                    self.ctx.near_misses.append(
                        NearMiss(
                            transform_name=("Refactor GroupElem Field Exponent"),
                            reason=(
                                f"Field {f1_name!r}'s generator exponent "
                                "is a binary operation but not "
                                "multiplication; the power-of-power "
                                "identity ``(g^a)^b = g^(a*b)`` only "
                                "applies when the exponent is a product."
                            ),
                            location=init_stmts[f1_idx].origin,
                            suggestion=(
                                f"Rewrite {f1_name!r}'s exponent as a "
                                "product ``a * b`` so that a peer field "
                                "holding ``g ^ a`` (or ``g ^ b``) can be "
                                "substituted for the base."
                            ),
                            variable=f1_name,
                            method="Initialize",
                        )
                    )
                continue
            matched_any = False
            diagnosed = False
            for f2_name, (f2_idx, f2_exp, f2_group) in gen_field_assigns.items():
                if f2_name == f1_name:
                    continue
                # F-222: both fields are `<group>.generator ^ ...`, but the
                # power-of-power refactor `Field1 = Field2 ^ other` is only
                # valid when the two generators are in the SAME group. Pairing
                # `G.generator^(a*b)` with `H.generator^a` would rewrite the
                # GroupElem<G> field as `(GroupElem<H>)^b` -- cross-group and
                # ill-typed.
                if f1_group != f2_group:
                    continue
                a, b = f1_exp.left_expression, f1_exp.right_expression
                other: Optional[frog_ast.Expression] = None
                if f2_exp == a:
                    other = b
                elif f2_exp == b:
                    other = a
                if other is None:
                    continue
                # F-223: the SHARED exponent factor (`f2_exp`, structurally
                # equal to `a` or `b`) must be deterministic. If it contains a
                # non-deterministic call, `Field2 = g^<factor>` and the same
                # factor inside `Field1 = g^(a*b)` are independent i.i.d. draws
                # (ruling 7.A.6), so rewriting `Field1 = Field2 ^ other` would
                # correlate them -- unsound despite the syntactic `==` match.
                if has_nondeterministic_call(
                    f2_exp, self.ctx.proof_namespace, self.ctx.proof_let_types
                ):
                    continue
                # F-221: the shared factor must have the SAME value at f1's
                # position and f2's position. If any of its free variables is
                # reassigned in the interval between the two field
                # assignments, `Field2 = g^<factor>` (evaluated at f2) and the
                # `<factor>` inside `Field1 = g^(a*b)` (evaluated at f1) are
                # DIFFERENT values -- rewriting `Field1 = Field2 ^ other` then
                # conflates two independent draws (attack2 re-samples `x`
                # between `A = g^(x*x)` and `B = g^x`). `_defined_before` only
                # checks defined-before, not unchanged-since. F-386: a write
                # nested in an `if` or a loop between them counts too, so each
                # statement is searched (`reassigns_or_rebinds`), not just its
                # own node.
                lo, hi = sorted((f1_idx, f2_idx))
                factor_free = referenced_variable_names(f2_exp)
                writer = next(
                    (
                        k
                        for k in range(lo + 1, hi)
                        if reassigns_or_rebinds(factor_free, init_stmts[k])
                    ),
                    None,
                )
                if writer is not None:
                    diagnosed = True
                    self.ctx.near_misses.append(
                        NearMiss(
                            transform_name=("Refactor GroupElem Field Exponent"),
                            reason=(
                                f"Fields {f1_name!r} and {f2_name!r} share "
                                f"the exponent factor {f2_exp}, but a "
                                "statement between their assignments can "
                                f"write {', '.join(sorted(factor_free))} "
                                "(possibly inside a branch or loop), so the "
                                "factor may differ at the two assignments "
                                f"and {f1_name!r} cannot be rewritten as "
                                f"{f2_name!r} ^ {other}."
                            ),
                            location=init_stmts[writer].origin,
                            suggestion=(
                                "Assign both fields on the same side of the "
                                "statement that changes the factor, or give "
                                "the new value a variable of its own."
                            ),
                            variable=f1_name,
                            method="Initialize",
                        )
                    )
                    continue
                matched_any = True
                # Soundness: at f1's def, f2 must already hold its value.
                # If f2 is currently after f1, try to move f2 just before f1
                # — provided f2's free vars are all defined strictly before
                # f1's current position.
                stmts = list(init_stmts)
                f1_target_idx = f1_idx
                if f2_idx > f1_idx:
                    f2_free = {
                        v.name
                        for v in VariableCollectionVisitor().visit(
                            copy.deepcopy(stmts[f2_idx])
                        )
                    }
                    f2_free.discard(f2_name)
                    if not self._defined_before(stmts, f1_idx, f2_free):
                        continue
                    # F-225: moving f2's assignment up past an intervening
                    # statement that READS f2 changes that read's value -- it
                    # would see f2's new (assigned) value instead of the
                    # prior one. Attack A6: `A=g^(x*3); C=B; B=g^x;` -- `C=B`
                    # reads an unassigned B (its unspecified default); hoisting
                    # B above it makes C read g^x instead.
                    if any(
                        f2_name in referenced_variable_names(init_stmts[k])
                        for k in range(f1_idx, f2_idx)
                    ):
                        continue
                    f2_stmt = stmts.pop(f2_idx)
                    # f2 was after f1; insert before f1 at f1_idx (new index).
                    stmts.insert(f1_idx, f2_stmt)
                    f1_target_idx = f1_idx + 1
                new_assign = copy.deepcopy(stmts[f1_target_idx])
                assert isinstance(new_assign, frog_ast.Assignment)
                new_assign.value = frog_ast.BinaryOperation(
                    frog_ast.BinaryOperators.EXPONENTIATE,
                    frog_ast.Variable(f2_name),
                    copy.deepcopy(other),
                )
                stmts[f1_target_idx] = new_assign
                new_game = copy.deepcopy(game)
                new_game.methods[init_idx].block = frog_ast.Block(stmts)
                return new_game
            # No peer ``Field2 = g ^ a`` exists with ``a`` structurally
            # equal to either operand of ``f1_exp = a * b``.  Only
            # diagnose when there is another candidate field at all —
            # otherwise the transform is structurally inapplicable — and
            # when no peer was already diagnosed above.
            if (
                not matched_any
                and not diagnosed
                and any(other_name != f1_name for other_name in gen_field_assigns)
            ):
                self.ctx.near_misses.append(
                    NearMiss(
                        transform_name=("Refactor GroupElem Field Exponent"),
                        reason=(
                            f"Field {f1_name!r} has generator exponent "
                            f"product but no peer GroupElem field's "
                            "exponent matches either factor."
                        ),
                        location=init_stmts[f1_idx].origin,
                        suggestion=(
                            "Add or expose a single-write GroupElem field "
                            "whose exponent equals one factor of "
                            f"{f1_name!r}'s product so the decomposition "
                            "``Field1 = Field2 ^ other`` can apply."
                        ),
                        variable=f1_name,
                        method="Initialize",
                    )
                )
        return None

    @staticmethod
    def _defined_before(
        stmts: list[frog_ast.Statement], idx: int, names: set[str]
    ) -> bool:
        """True if every name in *names* is assigned by some statement in
        ``stmts[:idx]``."""
        if not names:
            return True
        remaining = set(names)
        for i in range(idx):
            stmt = stmts[i]
            if (
                isinstance(
                    stmt, (frog_ast.Assignment, frog_ast.Sample, frog_ast.UniqueSample)
                )
                and isinstance(stmt.var, frog_ast.Variable)
                and stmt.var.name in remaining
            ):
                remaining.remove(stmt.var.name)
                if not remaining:
                    return True
        return not remaining


class RefactorGroupElemFieldExp(TransformPass):
    name = "Refactor GroupElem Field Exponent"

    def apply(self, game: frog_ast.Game, ctx: PipelineContext) -> frog_ast.Game:
        return RefactorGroupElemFieldExpTransformer(ctx).transform(game)


class _DeterministicCallCollector(Visitor[list[frog_ast.FuncCall]]):
    """Collect all FuncCall nodes that call deterministic primitive methods.

    When *function_var_names* is non-empty, also collect FuncCall nodes whose
    callee is a ``Variable(name)`` with ``name in function_var_names`` — these
    represent calls to ``Function<D, R>`` variables, which FrogLang treats as
    deterministic (SEMANTICS.md: calling a sampled Function<D,R> twice with
    the same input returns the same output).
    """

    def __init__(
        self,
        proof_namespace: frog_ast.Namespace,
        function_var_names: set[str] | None = None,
    ) -> None:
        self._proof_namespace = proof_namespace
        self._function_var_names = function_var_names or set()
        self._calls: list[frog_ast.FuncCall] = []

    def result(self) -> list[frog_ast.FuncCall]:
        return self._calls

    def visit_func_call(self, node: frog_ast.FuncCall) -> None:
        m = _lookup_primitive_method(node.func, self._proof_namespace)
        if m is not None and m.deterministic:
            self._calls.append(node)
            return
        if (
            isinstance(node.func, frog_ast.Variable)
            and node.func.name in self._function_var_names
        ):
            self._calls.append(node)


class _AllPrimitiveFuncCallCollector(Visitor[list[frog_ast.FuncCall]]):
    """Collect all FuncCall nodes that call any primitive method."""

    def __init__(self, proof_namespace: frog_ast.Namespace) -> None:
        self._proof_namespace = proof_namespace
        self._calls: list[frog_ast.FuncCall] = []

    def result(self) -> list[frog_ast.FuncCall]:
        return self._calls

    def visit_func_call(self, node: frog_ast.FuncCall) -> None:
        if _lookup_primitive_method(node.func, self._proof_namespace) is not None:
            self._calls.append(node)


class DeduplicateDeterministicCallsTransformer(BlockTransformer):
    """Extract duplicate deterministic FuncCalls into a shared local variable.

    Within a single block, finds duplicate calls to ``deterministic`` primitive
    methods with structurally equal arguments, extracts the first occurrence
    into a fresh ``__determ_N__`` variable, and replaces all occurrences.
    The arguments must themselves be deterministic (no call to a method not
    annotated ``deterministic``) and keep their value between the calls.

    Scans top-level statements *and* if-statement conditions. If-conditions
    are always evaluated when the if-statement is reached, so extracting a
    deterministic call from a condition to a let-binding immediately before
    the if-statement is semantics-preserving (under argument stability) — the
    call evaluates the same number of times and on the same argument values.
    If-statement *bodies* are not scanned at this level; they are nested
    blocks handled by ``BlockTransformer`` recursion.

    Example::

        return [G.evaluate(k), G.evaluate(k)];
      becomes:
        BitString<n> __determ_0__ = G.evaluate(k);
        return [__determ_0__, __determ_0__];
    """

    def __init__(
        self,
        proof_namespace: frog_ast.Namespace,
        ctx: PipelineContext | None = None,
        function_var_names: set[str] | None = None,
        proof_let_types: NameTypeMap | None = None,
    ) -> None:
        self.proof_namespace = proof_namespace
        self._ctx = ctx
        self._function_var_names = function_var_names or set()
        self._proof_let_types = proof_let_types
        self.counter = 0

    def _transform_block_wrapper(self, block: frog_ast.Block) -> frog_ast.Block:
        # Collect all deterministic calls from top-level statements, plus
        # if-statement *conditions* (always evaluated when the if is reached,
        # so extracting a deterministic call from a condition to a top-level
        # let preserves the number of evaluations and the value, given
        # argument stability). If-statement *bodies* are not scanned here:
        # BlockTransformer recurses into them as their own blocks.
        all_calls: list[frog_ast.FuncCall] = []
        for statement in block.statements:
            collector = _DeterministicCallCollector(
                self.proof_namespace, self._function_var_names
            )
            if isinstance(statement, frog_ast.IfStatement):
                # F-200: only the FIRST condition is always evaluated when the
                # if is reached. An else-if condition (`conditions[1:]`) is
                # reached only when every earlier condition was false, so a call
                # extracted from it to a pre-if local would be evaluated on
                # traces the earlier guards short-circuited past -- e.g. moving
                # `F.Eval(M[x])` out of `else if (...)` past a `!(x in M)` guard
                # makes the absent-key read unconditional.
                if statement.conditions:
                    collector.visit(statement.conditions[0])
            else:
                collector.visit(statement)
            all_calls.extend(collector.result())

        if not all_calls:
            # Check for near-miss: duplicate non-deterministic calls
            if self._ctx is not None:
                self._report_nondet_near_misses(block)
            return block

        # Group by structural equality; find first group with 2+ occurrences
        groups: list[list[frog_ast.FuncCall]] = []
        for call in all_calls:
            placed = False
            for group in groups:
                if call == group[0]:
                    group.append(call)
                    placed = True
                    break
            if not placed:
                groups.append([call])

        dup_group: list[frog_ast.FuncCall] | None = None
        for group in groups:
            if len(group) >= 2:
                # F-363 / F-202: each occurrence evaluates its own arguments,
                # so equal calls return the same value only if the arguments
                # do too. `[R.Det(R.Draw()), R.Det(R.Draw())]` draws twice.
                if self._has_nondeterministic_argument(group[0]):
                    self._note_nondeterministic_argument(group[0])
                    continue
                # Verify no variable the calls read can be written between
                # the merged call's place and any call of this group.
                if self._args_stable_across_calls(block, group):
                    dup_group = group
                    break
                self._note_argument_written(group[0])

        if dup_group is None:
            return block

        # Look up the return type for the new assignment
        representative = dup_group[0]
        m = _lookup_primitive_method(representative.func, self.proof_namespace)
        if m is not None:
            return_type = copy.deepcopy(m.return_type)
        elif (
            isinstance(representative.func, frog_ast.Variable)
            and representative.func.name in self._function_var_names
            and self._proof_let_types is not None
        ):
            ftype = self._proof_let_types.get(representative.func.name)
            assert isinstance(ftype, frog_ast.FunctionType)
            return_type = copy.deepcopy(ftype.range_type)
        else:
            # Should not happen — collector only emits primitive-deterministic
            # or function-var calls.
            return block

        # Advance counter past any existing __determ_N__ names in the block
        # to avoid colliding with names created by earlier pipeline iterations.
        for stmt in block.statements:
            if isinstance(
                stmt, (frog_ast.Assignment, frog_ast.Sample, frog_ast.UniqueSample)
            ) and isinstance(stmt.var, frog_ast.Variable):
                existing = stmt.var.name
                if existing.startswith("__determ_") and existing.endswith("__"):
                    try:
                        n = int(existing[len("__determ_") : -len("__")])
                    except ValueError:
                        continue
                    if n >= self.counter:
                        self.counter = n + 1

        var_name = f"__determ_{self.counter}__"
        self.counter += 1

        # Create the new assignment statement
        new_assignment = frog_ast.Assignment(
            return_type,  # type: ignore[arg-type]
            frog_ast.Variable(var_name),
            copy.deepcopy(representative),
        )

        # Find the first statement containing a duplicate call (in a top-level
        # statement or an if-condition) and insert before it.
        insert_index: int | None = None
        for index, statement in enumerate(block.statements):
            collector = _DeterministicCallCollector(
                self.proof_namespace, self._function_var_names
            )
            if isinstance(statement, frog_ast.IfStatement):
                # F-200: match only the first (always-evaluated) condition, so
                # the insert point is never chosen from an else-if occurrence.
                if statement.conditions:
                    collector.visit(statement.conditions[0])
            else:
                collector.visit(statement)
            for found_call in collector.result():
                if found_call == representative:
                    insert_index = index
                    break
            if insert_index is not None:
                break

        assert insert_index is not None

        # Replace all occurrences in the block
        new_block = block
        for call in dup_group:
            new_block = ReplaceTransformer(call, frog_ast.Variable(var_name)).transform(
                new_block
            )

        # Insert the new assignment before the first occurrence
        new_stmts = (
            list(new_block.statements[:insert_index])
            + [new_assignment]
            + list(new_block.statements[insert_index:])
        )

        # Recurse to handle remaining duplicate groups
        return self.transform_block(frog_ast.Block(new_stmts))

    def _has_nondeterministic_argument(self, call: frog_ast.FuncCall) -> bool:
        """True if an argument of *call* calls a method that is not
        deterministic, so two occurrences of *call* may receive different
        argument values.

        The proof's let types are passed so that a call to a ``let:``-bound
        ``Function<D, R>`` counts as deterministic. A method-local binding of
        the same name needs no special case: whatever ``Function`` value it
        holds is also deterministic, and a write to it between the two calls
        is caught by ``_args_stable_across_calls``, which reads the callee
        name as an argument variable."""
        let_types = self._proof_let_types
        if let_types is None and self._ctx is not None:
            let_types = self._ctx.proof_let_types
        return any(
            has_nondeterministic_call(arg, self.proof_namespace, let_types)
            for arg in call.args
        )

    def _note_nondeterministic_argument(self, call: frog_ast.FuncCall) -> None:
        if self._ctx is None:
            return
        self._ctx.near_misses.append(
            NearMiss(
                transform_name="Deduplicate Deterministic Calls",
                reason=(
                    f"Duplicate deterministic call {call} not merged: an "
                    "argument calls a method that is not annotated "
                    "deterministic, so each occurrence evaluates it "
                    "independently"
                ),
                location=None,
                suggestion=(
                    "If both calls are meant to use the same argument value, "
                    "compute it once into a local variable and pass that"
                ),
                variable=None,
                method=None,
            )
        )

    def _args_stable_across_calls(
        self,
        block: frog_ast.Block,
        call_group: list[frog_ast.FuncCall],
    ) -> bool:
        """True if every free variable of the calls in *call_group* keeps its
        value from the merged call's place (just before the first statement
        of *block* holding one of the calls) to every evaluation of every
        call in the group.

        Each statement from the first one holding a call up to the last one
        holding a call runs before that last call, so a write anywhere in
        them breaks stability: the first statement's own write
        (``k = F.Eval(k);``, F-201), and a branch body after a call in its
        ``if`` condition. Inside the last statement holding a call, a write
        breaks it when it can run before one of the calls there
        (:func:`written_before_reached_within`): an earlier statement of its
        branch, or anywhere in a loop around a call, since an iteration's
        writes run before the next iteration's calls (F-385: both calls in
        one loop that writes the argument). Writes are found by
        :func:`reassigns_or_rebinds`, so an element write (F-203), a
        ``<-uniq[S]`` draw growing a set the argument reads, and a loop
        binder or declaration of the name (whose scope the merged call would
        leave) count too.
        """
        representative = call_group[0]
        # F-204: use `referenced_variable_names` (not VariableCollectionVisitor,
        # which suppresses variables under a FieldAccess), so an argument like
        # `|M.keys|` contributes `M` and a later `M[w]=v` write is detected.
        # The callee's names count as well (a local Function variable).
        names = referenced_variable_names(representative.func)
        for arg in representative.args:
            names |= referenced_variable_names(arg)
        if not names:
            return True

        def holds_call(node: frog_ast.ASTNode) -> bool:
            return (
                SearchVisitor(
                    lambda inner: any(inner is call for call in call_group)
                ).visit(node)
                is not None
            )

        holding = [
            index
            for index, statement in enumerate(block.statements)
            if holds_call(statement)
        ]
        if not holding:
            return True
        region = frog_ast.Block(list(block.statements[holding[0] : holding[-1] + 1]))
        return not written_before_reached_within(region, holds_call, names)

    def _note_argument_written(self, call: frog_ast.FuncCall) -> None:
        if self._ctx is None:
            return
        self._ctx.near_misses.append(
            NearMiss(
                transform_name="Deduplicate Deterministic Calls",
                reason=(
                    f"Duplicate deterministic call {call} not merged: a "
                    "variable it reads may be written between the calls "
                    "(between the statements holding them, earlier in the "
                    "branch holding one, or in a loop around one)"
                ),
                location=None,
                suggestion=(
                    "If both calls are meant to read the same value, compute "
                    "the call once into a local variable before the write"
                ),
                variable=None,
                method=None,
            )
        )

    def _report_nondet_near_misses(self, block: frog_ast.Block) -> None:
        """Report near-misses for duplicate non-deterministic calls."""
        assert self._ctx is not None

        all_calls: list[frog_ast.FuncCall] = []
        for statement in block.statements:
            collector = _AllPrimitiveFuncCallCollector(self.proof_namespace)
            if isinstance(statement, frog_ast.IfStatement):
                for condition in statement.conditions:
                    collector.visit(condition)
            else:
                collector.visit(statement)
            all_calls.extend(collector.result())

        # Group by structural equality
        groups: list[list[frog_ast.FuncCall]] = []
        for call in all_calls:
            placed = False
            for group in groups:
                if call == group[0]:
                    group.append(call)
                    placed = True
                    break
            if not placed:
                groups.append([call])

        for group in groups:
            if len(group) < 2:
                continue
            call = group[0]
            m = _lookup_primitive_method(call.func, self.proof_namespace)
            if m is None or not m.deterministic:
                self._ctx.near_misses.append(
                    NearMiss(
                        transform_name="Deduplicate Deterministic Calls",
                        reason=(
                            f"Duplicate call to {call.func} found but method "
                            f"is not annotated deterministic"
                        ),
                        location=None,
                        suggestion=(
                            "Add 'deterministic' annotation to the primitive "
                            "method declaration"
                        ),
                        variable=None,
                        method=None,
                    )
                )


class DeduplicateDeterministicCalls(TransformPass):
    name = "Deduplicate Deterministic Calls"

    def apply(self, game: frog_ast.Game, ctx: PipelineContext) -> frog_ast.Game:
        return DeduplicateDeterministicCallsTransformer(
            proof_namespace=ctx.proof_namespace, ctx=ctx
        ).transform(game)


class HoistDuplicateBranchCallTransformer(BlockTransformer):
    """Hoist a deterministic call duplicated across exclusive branches.

    When the same deterministic primitive call appears (with structurally
    equal arguments) in several mutually-exclusive branch returns, e.g.::

        if (pk == pkS) { if (c in C) { return K.Decaps(sk, c); } return None; }
        if (Verify(..)) { return K.Decaps(sk, c); }
        return None;

    the two calls are extracted to a single local computed before the
    branches::

        SharedSecret t = K.Decaps(sk, c);
        if (pk == pkS) { if (c in C) { return t; } return None; }
        if (Verify(..)) { return t; }
        return None;

    A deterministic call returns the same value regardless of when it runs and
    has no observable side effect, so computing it eagerly is sound (the engine
    already hoists deterministic calls in HoistDeterministicCallToInitialize).
    This normalizes the canonical form to the hoisted shape that
    ``InlineMultiUsePureExpression`` preserves (it deliberately leaves
    function-call results named rather than inlining them), so two games that
    reach the same branch structure by different routes agree.

    Only fires when every argument variable is available at the hoist point:
    a game field/parameter, or a top-level local assigned exactly once before
    the first branch containing the call, and never reassigned.
    """

    def __init__(
        self,
        proof_namespace: frog_ast.Namespace,
        function_var_names: set[str] | None = None,
    ) -> None:
        self.proof_namespace = proof_namespace
        self._function_var_names = function_var_names or set()
        self.counter = 0

    @staticmethod
    def _writes(name: str, node: frog_ast.ASTNode) -> bool:
        # F-207 nested element/slice/field/map write + F-208 `<-uniq[S]` growth
        # of S: both via the shared `_stmt_mutates_var`. Otherwise a hoisted
        # call reads the pre-write value.
        return _stmt_mutates_var(node, name)

    def _transform_block_wrapper(self, block: frog_ast.Block) -> frog_ast.Block:
        # Only consider deterministic calls that are the ENTIRE expression of
        # a `return` statement. Hoisting a call out of an arbitrary in-branch
        # position can change whether that branch later simplifies; restricting
        # to return positions keeps this transform to the narrow case where a
        # value is computed solely to be returned from several exclusive
        # branches (so eager evaluation has no downstream effect).
        return_calls: list[frog_ast.FuncCall] = []
        for ret in _iter_matches(
            block, lambda n: isinstance(n, frog_ast.ReturnStatement)
        ):
            assert isinstance(ret, frog_ast.ReturnStatement)
            if not isinstance(ret.expression, frog_ast.FuncCall):
                continue
            collector = _DeterministicCallCollector(
                self.proof_namespace, self._function_var_names
            )
            collector.visit(ret.expression)
            found = collector.result()
            if found and found[0] == ret.expression:
                return_calls.append(ret.expression)
        calls = return_calls
        if not calls:
            return block

        groups: list[list[frog_ast.FuncCall]] = []
        for call in calls:
            for group in groups:
                if call == group[0]:
                    group.append(call)
                    break
            else:
                groups.append([call])

        for group in groups:
            if len(group) < 2:
                continue
            rep = group[0]

            def _is_rep(
                node: frog_ast.ASTNode, target: frog_ast.FuncCall = rep
            ) -> bool:
                return node == target

            containing = [
                index
                for index, stmt in enumerate(block.statements)
                if SearchVisitor(_is_rep).visit(stmt) is not None
            ]
            if not containing:
                continue
            insert_index = containing[0]
            if not self._args_available(block, rep, insert_index):
                continue
            # F-206: hoisting the call before the branches evaluates it on the
            # fall-through trace too. If its argument can perform an undefined
            # read (`M[c]` on an absent key), the eager evaluation aborts on a
            # trace where the original returned a value. Decline.
            if _contains_potential_undefined_read(rep):
                continue
            return_type = self._return_type(rep)
            if return_type is None:
                continue

            var_name = self._fresh_hoist_name(block)
            new_block = block
            for call in group:
                new_block = ReplaceTransformer(
                    call, frog_ast.Variable(var_name)
                ).transform(new_block)
            new_assignment = frog_ast.Assignment(
                return_type, frog_ast.Variable(var_name), copy.deepcopy(rep)
            )
            new_stmts = (
                list(new_block.statements[:insert_index])
                + [new_assignment]
                + list(new_block.statements[insert_index:])
            )
            return self.transform_block(frog_ast.Block(new_stmts))
        return block

    def _args_available(
        self, block: frog_ast.Block, rep: frog_ast.FuncCall, insert_index: int
    ) -> bool:
        # F-209: `referenced_variable_names` sees variables under FieldAccess
        # (e.g. `M` in a `|M.keys|` argument), so a `M = N` / `M[k]=v` between
        # the call and the hoist point is no longer vacuously available.
        arg_vars: set[str] = set()
        for arg in rep.args:
            arg_vars |= referenced_variable_names(arg)
        # F-210: `self._writes` does not recognise a `for` binder, so an
        # argument that is actually a loop variable (`F.enc(i)` inside
        # `for (Int i ...)`) reads total_writes == 0 and looks like an outer
        # constant -- letting the call hoist above the loop, out of the
        # binder's scope. A loop binder rebinds the arg per iteration, so the
        # call is not available for hoisting.
        if any(_is_loop_binder(block, name) for name in arg_vars):
            return False
        for name in arg_vars:
            total_writes = 0
            for stmt in block.statements:
                total_writes += sum(
                    1
                    for _ in _iter_matches(stmt, functools.partial(self._writes, name))
                )
            if total_writes == 0:
                continue  # field / parameter / outer constant
            # Must be assigned only at the top level, before the hoist point.
            top_writes = [
                index
                for index, stmt in enumerate(block.statements)
                if self._writes(name, stmt)
            ]
            if len(top_writes) != total_writes:
                return False  # some write is nested inside a branch
            if any(index >= insert_index for index in top_writes):
                return False  # assigned at/after the hoist point
        return True

    def _fresh_hoist_name(self, block: frog_ast.Block) -> str:
        # F-211(a): mint a name fresh w.r.t. every name already present in
        # this block. The per-instance counter resets each pipeline iteration
        # (a fresh transformer per ``apply``), so a ``__hoist_N__`` produced by
        # an EARLIER iteration and preserved by InlineMultiUsePureExpression is
        # still a live statement in the block; reusing the index would emit a
        # second, differently-valued declaration of the same name -- a
        # capture-unsafe clobber (RC4 fresh-naming discipline). Advance the
        # counter past any collision before minting. (``apply`` additionally
        # seeds the counter above the game-wide max so nested-block mints stay
        # fresh w.r.t. survivors in enclosing scopes.)
        existing = {
            node.name
            for node in _iter_matches(block, lambda n: isinstance(n, frog_ast.Variable))
            if isinstance(node, frog_ast.Variable)
        }
        while f"__hoist_{self.counter}__" in existing:
            self.counter += 1
        name = f"__hoist_{self.counter}__"
        self.counter += 1
        return name

    def _return_type(self, call: frog_ast.FuncCall) -> frog_ast.Type | None:
        method = _lookup_primitive_method(call.func, self.proof_namespace)
        if method is not None:
            return copy.deepcopy(method.return_type)
        return None


class _MatchingNodeCollector(Visitor[list[frog_ast.ASTNode]]):
    def __init__(self, predicate: Callable[[frog_ast.ASTNode], bool]) -> None:
        self.predicate = predicate
        self.found: list[frog_ast.ASTNode] = []

    def result(self) -> list[frog_ast.ASTNode]:
        return self.found

    def leave_ast_node(self, node: frog_ast.ASTNode) -> None:
        if self.predicate(node):
            self.found.append(node)


def _iter_matches(
    node: frog_ast.ASTNode, predicate: Callable[[frog_ast.ASTNode], bool]
) -> list[frog_ast.ASTNode]:
    """Return every descendant (and *node* itself) satisfying *predicate*."""
    return _MatchingNodeCollector(predicate).visit(node)


def _max_hoist_index(node: frog_ast.ASTNode) -> int:
    """Largest ``N`` among ``__hoist_N__`` variable names in *node*, else -1."""
    max_idx = -1
    for var in _iter_matches(node, lambda n: isinstance(n, frog_ast.Variable)):
        assert isinstance(var, frog_ast.Variable)
        name = var.name
        if name.startswith("__hoist_") and name.endswith("__"):
            middle = name[len("__hoist_") : -len("__")]
            if middle.isdigit():
                max_idx = max(max_idx, int(middle))
    return max_idx


class HoistDuplicateBranchCall(TransformPass):
    name = "Hoist Duplicate Branch Call"

    def apply(self, game: frog_ast.Game, ctx: PipelineContext) -> frog_ast.Game:
        transformer = HoistDuplicateBranchCallTransformer(
            proof_namespace=ctx.proof_namespace
        )
        # F-211(a): seed the counter above any ``__hoist_N__`` already in the
        # game (produced by an earlier fixed-point iteration) so freshly minted
        # names never clobber a surviving declaration in an enclosing scope.
        transformer.counter = _max_hoist_index(game) + 1
        return transformer.transform(game)


# ---------------------------------------------------------------------------
# Cross-method deterministic field alias
# ---------------------------------------------------------------------------


def _is_stable_arg(  # pylint: disable=too-many-arguments, too-many-positional-arguments
    expr: frog_ast.Expression,
    field_names: set[str],
    param_names: set[str],
    proof_namespace: frog_ast.Namespace | None = None,
    function_var_names: set[str] | None = None,
    proof_let_names: set[str] | None = None,
    local_alias_names: set[str] | None = None,
    shadowed_names: set[str] | None = None,
) -> bool:
    """Return True if *expr* is stable across method invocations.

    An expression is stable if it depends only on game fields, game parameters,
    constants, and deterministic calls whose arguments are themselves stable.

    When *proof_namespace* / *function_var_names* are provided, nested
    ``FuncCall`` nodes are accepted as stable iff the callee is a primitive
    method annotated ``deterministic`` or a ``Function<D, R>`` variable named
    in *function_var_names*, and every argument is recursively stable.

    When *proof_let_names* is provided, ``Variable`` nodes whose name appears
    in that set are treated as stable: proof-level ``let:`` bindings are
    compile-time constants from the game's perspective.

    When *local_alias_names* is provided, ``Variable`` nodes whose name appears
    in that set are treated as stable. The caller is responsible for ensuring
    each name in this set is bound exactly once (in the relevant method's top
    level) to an expression that is itself stable, so that the variable's value
    is invariant across the lifetime of the game state it depends on.

    When *shadowed_names* is provided, a ``Variable`` whose name appears in it
    is NEVER stable, even if it matches a field/parameter name: the target
    method locally binds that name (parameter / local / ``for`` binder), so the
    occurrence refers to the per-call binding, not the game field (audit F-173).
    """
    if isinstance(
        expr,
        (
            frog_ast.Integer,
            frog_ast.Boolean,
            frog_ast.BitStringLiteral,
            frog_ast.NoneExpression,
        ),
    ):
        return True

    def _recurse(sub: frog_ast.Expression) -> bool:
        return _is_stable_arg(
            sub,
            field_names,
            param_names,
            proof_namespace,
            function_var_names,
            proof_let_names,
            local_alias_names,
            shadowed_names,
        )

    if isinstance(expr, frog_ast.Variable):
        # A verified single-assignment local alias (the caller guarantees it is
        # bound once to a stable expression) is stable and takes precedence: a
        # shadowing per-call binding (loop binder / parameter) is never a
        # verified alias, so this does not weaken the F-173 shadow check below.
        if local_alias_names is not None and expr.name in local_alias_names:
            return True
        if shadowed_names is not None and expr.name in shadowed_names:
            return False
        return (
            expr.name in field_names
            or expr.name in param_names
            or (proof_let_names is not None and expr.name in proof_let_names)
        )
    if isinstance(expr, frog_ast.FieldAccess):
        return _recurse(expr.the_object)
    if isinstance(expr, frog_ast.BinaryOperation):
        return _recurse(expr.left_expression) and _recurse(expr.right_expression)
    if isinstance(expr, frog_ast.UnaryOperation):
        return _recurse(expr.expression)
    if isinstance(expr, frog_ast.ArrayAccess):
        return _recurse(expr.the_array) and _recurse(expr.index)
    if isinstance(expr, frog_ast.Slice):
        return _recurse(expr.the_array) and _recurse(expr.start) and _recurse(expr.end)
    if isinstance(expr, frog_ast.FuncCall):
        is_det_primitive = False
        if proof_namespace is not None:
            m = _lookup_primitive_method(expr.func, proof_namespace)
            if m is not None and m.deterministic:
                is_det_primitive = True
        is_function_var = (
            function_var_names is not None
            and isinstance(expr.func, frog_ast.Variable)
            and expr.func.name in function_var_names
            and (shadowed_names is None or expr.func.name not in shadowed_names)
        )
        if not (is_det_primitive or is_function_var):
            return False
        return all(_recurse(a) for a in expr.args)
    return False


def _collect_field_names_in_args(
    expr: frog_ast.Expression, field_names: set[str]
) -> set[str]:
    """Return the set of field names referenced in *expr*.

    Descends through field accesses, unary/binary operators, and nested
    ``FuncCall`` nodes (including the callee variable itself, so that a
    ``Function<D, R>`` game field used as a nested callee is reported).
    """
    if isinstance(expr, frog_ast.Variable):
        if expr.name in field_names:
            return {expr.name}
        return set()
    if isinstance(expr, frog_ast.FieldAccess):
        return _collect_field_names_in_args(expr.the_object, field_names)
    if isinstance(expr, frog_ast.BinaryOperation):
        return _collect_field_names_in_args(
            expr.left_expression, field_names
        ) | _collect_field_names_in_args(expr.right_expression, field_names)
    if isinstance(expr, frog_ast.UnaryOperation):
        return _collect_field_names_in_args(expr.expression, field_names)
    if isinstance(expr, frog_ast.ArrayAccess):
        return _collect_field_names_in_args(
            expr.the_array, field_names
        ) | _collect_field_names_in_args(expr.index, field_names)
    if isinstance(expr, frog_ast.Slice):
        return (
            _collect_field_names_in_args(expr.the_array, field_names)
            | _collect_field_names_in_args(expr.start, field_names)
            | _collect_field_names_in_args(expr.end, field_names)
        )
    if isinstance(expr, frog_ast.FuncCall):
        result: set[str] = set()
        if isinstance(expr.func, frog_ast.Variable) and expr.func.name in field_names:
            result.add(expr.func.name)
        for a in expr.args:
            result |= _collect_field_names_in_args(a, field_names)
        return result
    return set()


def _fields_assigned_in_block(block: frog_ast.Block, field_names: set[str]) -> set[str]:
    """Return field names that are assigned anywhere in *block* (recursively)."""
    assigned: set[str] = set()
    for stmt in block.statements:
        if isinstance(
            stmt, (frog_ast.Assignment, frog_ast.Sample, frog_ast.UniqueSample)
        ):
            # F-172/F-176: peel the full l-value via `lvalue_base_name` so a
            # nested element write (`M[a][b] = v`), a slice write, or a field
            # write (`X.f = v`) is attributed to its base field -- the manual
            # depth-1 ArrayAccess check missed all of these.
            base = lvalue_base_name(stmt.var)
            if base is not None and base in field_names:
                assigned.add(base)
            # F-175: a `<-uniq[S]` draw implicitly inserts into its exclusion
            # set S, so a set FIELD used as S is mutated every call.
            if isinstance(stmt, frog_ast.UniqueSample) and stmt.surface_form == "uniq":
                assigned |= referenced_variable_names(stmt.unique_set) & field_names
        if isinstance(stmt, frog_ast.IfStatement):
            for blk in stmt.blocks:
                assigned |= _fields_assigned_in_block(blk, field_names)
        if isinstance(stmt, (frog_ast.NumericFor, frog_ast.GenericFor)):
            assigned |= _fields_assigned_in_block(stmt.block, field_names)
    return assigned


def _fields_assigned_after(
    statements: Sequence[frog_ast.Statement],
    after_idx: int,
    field_names: set[str],
) -> set[str]:
    """Return field names assigned in *statements* after index *after_idx*.

    Checks both top-level and nested (if/for) statements that appear after
    the statement at *after_idx*.
    """
    tail_block = frog_ast.Block(list(statements[after_idx + 1 :]))
    return _fields_assigned_in_block(tail_block, field_names)


def _build_local_stable_alias_map(  # pylint: disable=too-many-arguments, too-many-positional-arguments
    method: frog_ast.Method,
    field_names: set[str],
    param_names: set[str],
    proof_namespace: frog_ast.Namespace | None,
    function_var_names: set[str] | None,
    proof_let_names: set[str] | None,
    coercing: frozenset[str] = frozenset(),
) -> dict[str, frog_ast.Expression]:
    """Return a map from local variable name -> RHS expression for top-level
    single-assignment locals in *method* whose RHS is stable.

    "Stable" means the RHS depends only on game fields, parameters, proof-level
    let-bindings, constants, deterministic primitive calls (over stable args),
    Function<D,R> calls (over stable args), and other locals already proven
    stable. Iterates to a fixed point so chains like ``a = NG.Generator();
    b = NG.Exp(a, field2);`` produce both ``a`` and ``b`` as aliases.

    Excluded:
    - Locals re-assigned more than once.
    - Sampled / UniqueSample-bound locals (their value is non-deterministic).
    - Names with an outer binding: game fields, game parameters, proof-level
      let names, and the method's own parameters. Before its one top-level
      write such a name still holds the outer value (a reassigned parameter
      holds the caller's argument), so expanding an earlier use through the
      RHS would be wrong (F-338).
    - Self-assignments (``x = x``), which are no-ops left by other transforms.
    - A RHS that reads a name the method binds locally (parameter, typed
      local, ``for`` binder) other than an earlier verified alias. Such a name
      is per-call even when it collides with a field name, and the expanded
      call is later evaluated at game scope, where it would mean the field
      (F-338; the alias-RHS sibling of F-173).
    - A RHS that reads a field written again later in the method: expanding a
      later use through the RHS would read the stale value (F-338).
    - Locals read before their one top-level write (``Int t; r = P.f(t);
      t = x0;``). There the local still holds its type's default
      (FROGLANG_REFERENCE.md section 6.9), not the RHS, so expanding that
      earlier use through the RHS would be wrong (F-177).
    - Names in *coercing*: a store converts an Int into their ModInt type,
      so they hold the RHS reduced modulo the modulus (F-356).
    """
    method_params = {p.name for p in method.signature.parameters}
    outer_names = field_names | param_names | method_params | (proof_let_names or set())
    bound_names = _method_bound_names(method)
    bindings: dict[str, frog_ast.Expression] = {}
    def_index: dict[str, int] = {}
    statements = method.block.statements
    for idx, stmt in enumerate(statements):
        if not isinstance(stmt, frog_ast.Assignment):
            continue
        if not isinstance(stmt.var, frog_ast.Variable):
            continue
        name = stmt.var.name
        if name in outer_names or name in coercing:
            continue
        if isinstance(stmt.value, frog_ast.Variable) and stmt.value.name == name:
            # Skip self-assignments.
            continue
        bindings[name] = stmt.value
        def_index[name] = idx

    # Count every write anywhere in the method (nested if/for bodies, samples,
    # element/slice/field writes via ``lvalue_base_name``, ``<-uniq[S]``
    # growth of S, and ``for`` binders), ignoring ``x = x`` no-ops. A name
    # with any write besides its one top-level definition is not a stable
    # alias: expanding a use of ``x`` through a stale RHS would be wrong in
    # either branch of an ``if (c) { x = h; }`` or after ``x[0] = v``.
    def _write_count(name: str) -> int:
        count = 0

        def _counter(n: frog_ast.ASTNode) -> bool:
            nonlocal count
            if (
                isinstance(n, frog_ast.Assignment)
                and isinstance(n.var, frog_ast.Variable)
                and isinstance(n.value, frog_ast.Variable)
                and n.var.name == n.value.name
            ):
                return False
            if _stmt_mutates_var(n, name):
                count += 1
            return False

        SearchVisitor(_counter).visit(method.block)
        return count

    single_assignment = {name for name in bindings if _write_count(name) == 1}
    # Any earlier mention of a single-assignment local is a read: an earlier
    # write would make it a second write.
    single_assignment = {
        name
        for name in single_assignment
        if not any(
            name in referenced_variable_names(earlier)
            for earlier in statements[: def_index[name]]
        )
    }

    aliases: dict[str, frog_ast.Expression] = {}
    while True:
        changed = False
        for name, expr in bindings.items():
            if name in aliases:
                continue
            if name not in single_assignment:
                continue
            if not _is_stable_arg(
                expr,
                field_names,
                param_names,
                proof_namespace,
                function_var_names,
                proof_let_names,
                local_alias_names=set(aliases),
                shadowed_names=bound_names,
            ):
                continue
            # Every alias the RHS reads must be defined before it.
            if any(
                def_index[dep] >= def_index[name]
                for dep in referenced_variable_names(expr) & set(aliases)
            ):
                continue
            # Aliases the RHS reads were checked the same way at their own
            # (earlier) definitions, so checking the RHS's direct field reads
            # covers the whole expansion.
            if _fields_assigned_after(
                statements,
                def_index[name],
                _collect_field_names_in_args(expr, field_names),
            ):
                continue
            aliases[name] = expr
            changed = True
        if not changed:
            break
    return aliases


def _expand_aliases(
    expr: frog_ast.ASTNode,
    aliases: dict[str, frog_ast.Expression],
) -> frog_ast.ASTNode:
    """Recursively expand local stable aliases in *expr* to a fixed point.

    Pure substitution. No side-effects on the input.
    """
    if not aliases:
        return expr
    prev: frog_ast.ASTNode | None = None
    current: frog_ast.ASTNode = expr
    for _ in range(32):  # bound in case of pathological aliases
        if prev is not None and prev == current:
            break
        prev = current
        sm: frog_ast.ASTMap[frog_ast.ASTNode] = frog_ast.ASTMap(identity=False)
        for n, v in aliases.items():
            sm.set(frog_ast.Variable(n), copy.deepcopy(v))
        current = SubstitutionTransformer(sm).transform(current)
    return current


def _call_resolves_at_game_scope(  # pylint: disable=too-many-arguments, too-many-positional-arguments
    call: frog_ast.FuncCall,
    method: frog_ast.Method,
    aliases: dict[str, frog_ast.Expression],
    field_names: set[str],
    param_names: set[str],
    proof_namespace: frog_ast.Namespace | None,
    function_var_names: set[str] | None,
    proof_let_names: set[str] | None,
) -> bool:
    """True if *call*, as written in *method*, denotes the same value as its
    alias-expanded form evaluated at game scope (in a field cached by
    Initialize).

    Every free name must be either a verified stable alias of *method* (see
    :func:`_build_local_stable_alias_map`) or a field / game parameter / proof
    let name that *method* does not rebind. The cross-method passes match calls
    structurally, so a call ``E.f(k)`` in a method with a parameter ``k`` looks
    identical to the game-scope ``E.f(k)`` over the field ``k`` while meaning
    something else (F-338; F-173 guarded only the method a candidate was found
    in, not the methods it was replaced in).
    """
    shadowed = _method_bound_names(method)
    if isinstance(call.func, frog_ast.Variable) and call.func.name in shadowed:
        return False
    return all(
        _is_stable_arg(
            a,
            field_names,
            param_names,
            proof_namespace=proof_namespace,
            function_var_names=function_var_names,
            proof_let_names=proof_let_names,
            local_alias_names=set(aliases),
            shadowed_names=shadowed,
        )
        for a in call.args
    )


class CrossMethodFieldAliasTransformer:
    """Replace deterministic calls in oracles with field references.

    When a field assignment ``field_x = det_call(stable_args)`` exists in one
    method (typically Initialize) and the same ``det_call(stable_args)`` appears
    in another method, this transformer replaces the call in the other method
    with ``field_x``.

    This does NOT introduce new fields — it reuses existing field assignments.
    This is safe because the field already exists in both games being compared,
    so the canonical form is not structurally altered.
    """

    def __init__(
        self,
        proof_namespace: frog_ast.Namespace,
        ctx: PipelineContext | None = None,
        proof_let_types: NameTypeMap | None = None,
        function_var_names: set[str] | None = None,
    ) -> None:
        self.proof_namespace = proof_namespace
        self._ctx = ctx
        self._proof_let_types = proof_let_types
        self._function_var_names = function_var_names or set()

    def transform(self, game: frog_ast.Game) -> frog_ast.Game:
        field_names = {f.name for f in game.fields}
        param_names = {p.name for p in game.parameters}
        proof_let_names: set[str] = (
            {pair.name for pair in self._proof_let_types.type_map}
            if self._proof_let_types is not None
            else set()
        )

        # Build per-method stable-alias maps once. A "stable alias" is a
        # top-level single-assignment local whose RHS depends only on stable
        # things (fields, params, let-bindings, constants, deterministic
        # calls over stable args, and other already-stable aliases).
        # Common case: CSE introduces ``v1 = NG.Generator();`` and reuses v1
        # in multiple field RHSs and oracle expressions; expanding through v1
        # makes the cross-method match succeed.
        coercing = coercing_store_names_for(game, self._ctx)
        method_aliases: list[dict[str, frog_ast.Expression]] = [
            _build_local_stable_alias_map(
                m,
                field_names,
                param_names,
                self.proof_namespace,
                None,
                proof_let_names,
                coercing,
            )
            for m in game.methods
        ]

        # Phase 1: Collect field assignments with deterministic RHS
        # (field_name, det_call, method_idx, expanded_call)
        field_aliases: list[tuple[str, frog_ast.FuncCall, int, frog_ast.FuncCall]] = []
        for midx, method in enumerate(game.methods):
            init_aliases = method_aliases[midx]
            for sidx, stmt in enumerate(method.block.statements):
                if not (
                    isinstance(stmt, frog_ast.Assignment)
                    and stmt.the_type is None
                    and isinstance(stmt.var, frog_ast.Variable)
                    and stmt.var.name in field_names
                    and isinstance(stmt.value, frog_ast.FuncCall)
                ):
                    continue
                call = stmt.value
                m = _lookup_primitive_method(call.func, self.proof_namespace)
                if m is None or not m.deterministic:
                    continue
                if not call.args:
                    continue
                # F-356: a ModInt field assigned an Int-valued call holds the
                # call's value reduced modulo the modulus, so it cannot
                # replace the call.
                if stmt.var.name in coercing:
                    note_coercing_store(
                        self._ctx,
                        "Cross-Method Field Alias",
                        stmt.var.name,
                        stmt.origin,
                        method.signature.name,
                    )
                    continue
                if not all(
                    _is_stable_arg(
                        a,
                        field_names,
                        param_names,
                        proof_namespace=self.proof_namespace,
                        proof_let_names=proof_let_names,
                        local_alias_names=set(init_aliases),
                        shadowed_names=_method_bound_names(method),
                    )
                    for a in call.args
                ):
                    continue

                # Soundness check: the alias must be in Initialize.
                # If it's in an oracle, the adversary could call the
                # replacement-target oracle before the alias-source oracle,
                # reading an uninitialized field.
                if method.signature.name != "Initialize":
                    continue

                # F-174: if Initialize has an early return (nested in an
                # if/for), the field assignment may be skipped on that trace,
                # leaving the field undefined; rewriting another oracle's
                # `det_call(args)` to read that field would then read an
                # uninitialized value on the early-return path. Three sibling
                # Initialize-targeting passes already carry this guard; add it
                # here too.
                if _has_early_return_in_init(list(method.block.statements)):
                    if self._ctx is not None:
                        self._ctx.near_misses.append(
                            NearMiss(
                                transform_name="Cross Method Field Alias",
                                reason=(
                                    "Initialize has an early return (nested in "
                                    "if/for); the aliased field assignment may "
                                    "be skipped, so cross-method reads of it "
                                    "could see an uninitialized value"
                                ),
                                location=stmt.origin,
                                suggestion=None,
                                variable=stmt.var.name,
                                method="Initialize",
                            )
                        )
                    continue

                # Compute the expanded form of the call (with stable locals
                # resolved). Use this for downstream cross-method matching
                # and for collecting the underlying field dependencies, so
                # that the no-reassignment guards apply to the real fields.
                expanded_call_node = _expand_aliases(copy.deepcopy(call), init_aliases)
                assert isinstance(expanded_call_node, frog_ast.FuncCall)
                expanded_call = expanded_call_node

                # Soundness check: the alias field and all argument fields
                # must not be reassigned after the alias statement in this
                # method, and must not be assigned in any other method.
                arg_fields: set[str] = set()
                for a in expanded_call.args:
                    arg_fields |= _collect_field_names_in_args(a, field_names)
                guarded_fields = {stmt.var.name} | arg_fields

                # Check no reassignment after the alias in the source method
                modified_after = _fields_assigned_after(
                    method.block.statements, sidx, guarded_fields
                )
                if modified_after:
                    continue

                # Check no assignment in any other method
                modified_elsewhere = False
                for oidx, other_method in enumerate(game.methods):
                    if oidx == midx:
                        continue
                    if _fields_assigned_in_block(other_method.block, guarded_fields):
                        modified_elsewhere = True
                        break
                if modified_elsewhere:
                    continue

                field_aliases.append((stmt.var.name, call, midx, expanded_call))

        if not field_aliases:
            return game

        # Phase 2: For each field alias, check if the same call (modulo local
        # alias expansion) appears in other methods and replace it.
        for alias_field_name, alias_call, alias_midx, expanded_call in field_aliases:
            result = self._try_replace(
                game,
                alias_field_name,
                alias_call,
                alias_midx,
                expanded_call,
                method_aliases,
            )
            if result is not None:
                return result

        return game

    def _try_replace(  # pylint: disable=too-many-arguments, too-many-positional-arguments
        self,
        game: frog_ast.Game,
        alias_field_name: str,
        alias_call: frog_ast.FuncCall,
        alias_midx: int,
        expanded_call: frog_ast.FuncCall,
        method_aliases: list[dict[str, frog_ast.Expression]],
    ) -> frog_ast.Game | None:
        """Try to replace *alias_call* with *alias_field_name* in another method.

        Matches calls modulo stable-local-alias expansion: a target call ``c``
        matches if either ``c == alias_call`` literally, or
        ``expand(c, target_aliases) == expand(alias_call, init_aliases)``.
        """
        del alias_call  # alias_call is referenced only via expanded_call now
        field_names = {f.name for f in game.fields}
        param_names = {p.name for p in game.parameters}
        proof_let_names: set[str] = (
            {pair.name for pair in self._proof_let_types.type_map}
            if self._proof_let_types is not None
            else set()
        )
        for midx, method in enumerate(game.methods):
            if midx == alias_midx:
                continue
            # F-178: the replacement splices `Variable(alias_field_name)` into
            # this method. If the method locally binds that name (parameter,
            # local, or `for` binder), the spliced variable is captured by the
            # binding instead of referring to the field. Skip such a method.
            if _name_shadowed_in_method(method, alias_field_name):
                continue
            target_aliases = method_aliases[midx]
            collector = _DeterministicCallCollector(
                self.proof_namespace, self._function_var_names
            )
            collector.visit(method.block)
            matches = [
                c
                for c in collector.result()
                if _expand_aliases(copy.deepcopy(c), target_aliases) == expanded_call
            ]
            # F-338: a structural match is only the field's value if every
            # name in the call means in this method what it means in
            # Initialize (no parameter / local / binder rebinds it).
            target_call = next(
                (
                    c
                    for c in matches
                    if _call_resolves_at_game_scope(
                        c,
                        method,
                        target_aliases,
                        field_names,
                        param_names,
                        self.proof_namespace,
                        self._function_var_names,
                        proof_let_names,
                    )
                ),
                None,
            )
            if target_call is None:
                if matches and self._ctx is not None:
                    self._ctx.near_misses.append(
                        NearMiss(
                            transform_name="Cross Method Field Alias",
                            reason=(
                                f"Call matches field {alias_field_name!r} "
                                "cached in Initialize, but a name in it is "
                                "rebound in this method (parameter, local or "
                                "loop binder), so it does not denote the "
                                "field's value"
                            ),
                            location=matches[0].origin,
                            suggestion=(
                                "Rename the method's parameter or local so it "
                                "does not reuse a game field's name"
                            ),
                            variable=alias_field_name,
                            method=method.signature.name,
                        )
                    )
                continue
            # Found a match — replace and return
            new_game = copy.deepcopy(game)
            new_collector = _DeterministicCallCollector(
                self.proof_namespace, self._function_var_names
            )
            new_collector.visit(new_game.methods[midx].block)
            for new_call in new_collector.result():
                if new_call == target_call:
                    new_game.methods[midx] = ReplaceTransformer(
                        new_call,
                        frog_ast.Variable(alias_field_name),
                    ).transform(new_game.methods[midx])
                    return new_game
        return None


class _AliasAwareReplacer(ReplaceTransformer):
    """Replace any node whose alias-expanded form equals *match_node*.

    Used by HoistDeterministicCallToInitialize to rewrite occurrences of a
    hoisted call in Initialize's return expression even when the candidate
    is reached only through one or more local-variable aliases defined
    earlier in Initialize.
    """

    def __init__(
        self,
        match_node: frog_ast.ASTNode,
        replacement: frog_ast.ASTNode,
        expand: Callable[[frog_ast.ASTNode], frog_ast.ASTNode],
    ) -> None:
        super().__init__(match_node, replacement)
        self._match_expanded = match_node
        self._expand = expand

    def transform_ast_node(self, exp: frog_ast.ASTNode) -> Optional[frog_ast.ASTNode]:
        # Cheap pre-check: avoid expanding leaves that clearly can't match.
        if isinstance(exp, (frog_ast.FuncCall, frog_ast.Variable)):
            if self._expand(exp) == self._match_expanded:
                return copy.deepcopy(self.replace_with)
        return None


def _has_early_return_in_init(stmts: Sequence[frog_ast.Statement]) -> bool:
    """Return True if *stmts* contains a ReturnStatement that is not the
    terminal top-level statement. Any return nested inside an if/for block
    counts as "early"; a ReturnStatement at the end of the top-level list
    does not.
    """
    for i, stmt in enumerate(stmts):
        if isinstance(stmt, frog_ast.ReturnStatement):
            if i != len(stmts) - 1:
                return True
            continue
        if isinstance(stmt, frog_ast.IfStatement):
            for blk in stmt.blocks:
                if _contains_return(blk.statements):
                    return True
        elif isinstance(stmt, (frog_ast.NumericFor, frog_ast.GenericFor)):
            if _contains_return(stmt.block.statements):
                return True
    return False


def _contains_return(stmts: Sequence[frog_ast.Statement]) -> bool:
    for stmt in stmts:
        if isinstance(stmt, frog_ast.ReturnStatement):
            return True
        if isinstance(stmt, frog_ast.IfStatement):
            for blk in stmt.blocks:
                if _contains_return(blk.statements):
                    return True
        elif isinstance(stmt, (frog_ast.NumericFor, frog_ast.GenericFor)):
            if _contains_return(stmt.block.statements):
                return True
    return False


class HoistDeterministicCallToInitializeTransformer:
    """Hoist a deterministic call into Initialize and cache it in a new field.

    When a deterministic call ``f(stable_args)`` appears in a non-Initialize
    method and none of its fields are reassigned outside Initialize, introduce
    a new field ``<fresh> = f(stable_args);`` at the end of Initialize and
    replace every structurally-equal occurrence of the call with ``<fresh>``.

    This is the create-field counterpart of ``CrossMethodFieldAlias``, which
    only reuses fields that already exist.
    """

    def __init__(
        self,
        proof_namespace: frog_ast.Namespace,
        ctx: PipelineContext | None = None,
        proof_let_types: NameTypeMap | None = None,
    ) -> None:
        self.proof_namespace = proof_namespace
        self._ctx = ctx
        self._proof_let_types = proof_let_types

    def _function_var_types(self, game: frog_ast.Game) -> dict[str, frog_ast.Type]:
        """Return name->range_type for every Function<D,R> variable in scope.

        Includes game fields, game parameters, and proof-level let-bindings.
        """
        out: dict[str, frog_ast.Type] = {}
        for f in game.fields:
            if isinstance(f.type, frog_ast.FunctionType):
                out[f.name] = f.type.range_type
        for p in game.parameters:
            if isinstance(p.type, frog_ast.FunctionType):
                out[p.name] = p.type.range_type
        if self._proof_let_types is not None:
            for pair in self._proof_let_types.type_map:
                if isinstance(pair.type, frog_ast.FunctionType):
                    out[pair.name] = pair.type.range_type
        return out

    def transform(self, game: frog_ast.Game) -> frog_ast.Game:
        field_names = {f.name for f in game.fields}
        param_names = {p.name for p in game.parameters}
        function_var_return_types = self._function_var_types(game)
        function_var_names = set(function_var_return_types)
        proof_let_names: set[str] = (
            {pair.name for pair in self._proof_let_types.type_map}
            if self._proof_let_types is not None
            else set()
        )
        # F-356: no local that holds its RHS converted into a ModInt is
        # expanded through that RHS.
        coercing = coercing_store_names_for(game, self._ctx)

        init_idx = _locate_initialize_index(game)
        if init_idx is None:
            return game

        # Soundness guard: an "early" return (nested inside if/for) would
        # skip an appended hoisted assignment and leave the new field
        # uninitialized while oracles still read it. A terminal top-level
        # return (the common case for non-Void Initialize in composed
        # reductions) is safe: we insert the hoisted assignment *before* it.
        init_block_stmts = list(game.methods[init_idx].block.statements)
        if _has_early_return_in_init(init_block_stmts):
            if self._ctx is not None:
                self._ctx.near_misses.append(
                    NearMiss(
                        transform_name=("Hoist Deterministic Call to Initialize"),
                        reason=(
                            "Initialize has an early return (nested in "
                            "if/for); appending a hoisted assignment would "
                            "be skipped on the early-return path"
                        ),
                        location=None,
                        suggestion=(
                            "Restructure Initialize so any return is the "
                            "terminal top-level statement"
                        ),
                        variable=None,
                        method="Initialize",
                    )
                )
            return game
        # Locate the terminal return (if present). Any hoisted assignment
        # will be spliced just before it.
        init_terminal_return_idx: int | None = None
        if init_block_stmts and isinstance(
            init_block_stmts[-1], frog_ast.ReturnStatement
        ):
            init_terminal_return_idx = len(init_block_stmts) - 1

        # Calls already cached in a field, compared in alias-expanded form so
        # that ``field8 = NG.Exp(v1, x);`` (with ``v1 = NG.Generator();``) is
        # recognised as caching ``NG.Exp(NG.Generator(), x)``.
        init_aliases = _build_local_stable_alias_map(
            game.methods[init_idx],
            field_names,
            param_names,
            self.proof_namespace,
            function_var_names,
            proof_let_names,
            coercing,
        )
        existing_aliased_calls: list[frog_ast.ASTNode] = []
        for stmt in game.methods[init_idx].block.statements:
            if (
                isinstance(stmt, frog_ast.Assignment)
                and stmt.the_type is None
                and isinstance(stmt.var, frog_ast.Variable)
                and stmt.var.name in field_names
                and isinstance(stmt.value, frog_ast.FuncCall)
            ):
                existing_aliased_calls.append(
                    _expand_aliases(copy.deepcopy(stmt.value), init_aliases)
                )

        candidate: frog_ast.FuncCall | None = None
        candidate_return_type: frog_ast.Type | None = None
        for midx, method in enumerate(game.methods):
            if midx == init_idx:
                continue
            # See through the oracle's own stable locals: a top-level
            # single-assignment local whose RHS is stable (typically the
            # ``v = NG.Generator();`` that CSE leaves behind) does not make a
            # call unstable, and the call is hoisted in its alias-expanded
            # form (``NG.Exp(NG.Generator(), x)``) so Initialize never refers
            # to an oracle local. Without this, whether ``NG.Exp(g, x)`` got
            # cached depended on whether some *other* method happened to
            # already hold it in a field, and the two sides of a hop could
            # canonicalize differently.
            oracle_aliases = _build_local_stable_alias_map(
                method,
                field_names,
                param_names,
                self.proof_namespace,
                function_var_names,
                proof_let_names,
                coercing,
            )
            collector = _DeterministicCallCollector(
                self.proof_namespace, function_var_names=function_var_names
            )
            collector.visit(method.block)
            for call in collector.result():
                # Resolve return type: primitive method or Function<D,R> variable
                return_type: frog_ast.Type | None = None
                m = _lookup_primitive_method(call.func, self.proof_namespace)
                if m is not None:
                    return_type = m.return_type
                elif (
                    isinstance(call.func, frog_ast.Variable)
                    and call.func.name in function_var_return_types
                ):
                    return_type = function_var_return_types[call.func.name]
                if return_type is None:
                    continue
                if not call.args:
                    continue
                if not _call_resolves_at_game_scope(
                    call,
                    method,
                    oracle_aliases,
                    field_names,
                    param_names,
                    self.proof_namespace,
                    function_var_names,
                    proof_let_names,
                ):
                    continue
                expanded_node = _expand_aliases(copy.deepcopy(call), oracle_aliases)
                assert isinstance(expanded_node, frog_ast.FuncCall)
                expanded_call = expanded_node
                if any(expanded_call == ea for ea in existing_aliased_calls):
                    continue
                # F-338: the hoisted assignment is evaluated in Initialize,
                # so no name in the call may be rebound there either (an
                # Initialize local `k` would capture the field `k`).
                if not _call_resolves_at_game_scope(
                    expanded_call,
                    game.methods[init_idx],
                    {},
                    field_names,
                    param_names,
                    self.proof_namespace,
                    function_var_names,
                    proof_let_names,
                ):
                    if self._ctx is not None:
                        self._ctx.near_misses.append(
                            NearMiss(
                                transform_name=(
                                    "Hoist Deterministic Call to Initialize"
                                ),
                                reason=(
                                    "Cannot hoist call: Initialize rebinds a "
                                    "name it reads (parameter or local with a "
                                    "field's name)"
                                ),
                                location=call.origin,
                                suggestion=(
                                    "Rename the Initialize local or parameter "
                                    "so it does not reuse a game field's name"
                                ),
                                variable=None,
                                method="Initialize",
                            )
                        )
                    continue
                arg_fields: set[str] = set()
                for a in expanded_call.args:
                    arg_fields |= _collect_field_names_in_args(a, field_names)
                # For Function<D,R> calls, the callee variable itself is state
                # we depend on — if it's a game field it must not be mutated
                # outside Initialize, same requirement as the arguments.
                if (
                    isinstance(expanded_call.func, frog_ast.Variable)
                    and expanded_call.func.name in field_names
                ):
                    arg_fields.add(expanded_call.func.name)
                mutated = self._fields_mutated_outside_init(game, init_idx, arg_fields)
                if mutated:
                    if self._ctx is not None:
                        self._ctx.near_misses.append(
                            NearMiss(
                                transform_name=(
                                    "Hoist Deterministic Call to Initialize"
                                ),
                                reason=(
                                    f"Cannot hoist call: field "
                                    f"{sorted(mutated)[0]!r} is reassigned "
                                    "outside Initialize"
                                ),
                                location=call.origin,
                                suggestion=(
                                    "Stop reassigning the field, or move the "
                                    "call into the same method that reassigns it"
                                ),
                                variable=sorted(mutated)[0],
                                method=method.signature.name,
                            )
                        )
                    continue
                candidate = expanded_call
                candidate_return_type = return_type
                break
            if candidate is not None:
                break

        if candidate is None or candidate_return_type is None:
            return game

        # F-169: the fresh field name must avoid EVERY name in scope anywhere
        # in the game, not just existing field names -- the hoisted field is
        # spliced into oracle bodies, where a like-named oracle parameter (or
        # local/binder) would capture it (`_hoisted_0` collides with a
        # parameter `_hoisted_0`, collapsing a one-time-pad to a constant).
        occupied_names = set(field_names) | set(param_names)
        for occ_method in game.methods:
            occupied_names |= {p.name for p in occ_method.signature.parameters}
            occupied_names |= referenced_variable_names(occ_method.block)
        new_name = self._fresh_field_name(occupied_names)
        new_game = copy.deepcopy(game)
        new_game.fields.append(frog_ast.Field(candidate_return_type, new_name, None))
        # Pin the newly introduced field so ``Inline Single-Use Field`` leaves
        # it alone on subsequent iterations — inlining it back would just
        # re-expose the pattern and cause this pass to re-fire, preventing
        # the fixed-point loop from converging.
        if self._ctx is not None:
            self._ctx.pinned_fields.add(new_name)
        init_method = new_game.methods[init_idx]
        hoisted_stmt = frog_ast.Assignment(
            None, frog_ast.Variable(new_name), copy.deepcopy(candidate)
        )
        init_stmts = list(init_method.block.statements)
        if init_terminal_return_idx is not None:
            # Insert just before the terminal return so the new field is set
            # on every path that reaches the return.
            init_stmts.insert(init_terminal_return_idx, hoisted_stmt)
        else:
            init_stmts.append(hoisted_stmt)
        init_method.block = frog_ast.Block(init_stmts)

        # When Initialize has a terminal return, rewrite matches of the
        # candidate inside that return expression — including through local
        # aliases defined earlier in Initialize (e.g. ``x = e; return f(x);``
        # where f(expand(x)) == candidate). Without this, the hoisted field
        # has only a single use on one side of an interchangeability hop,
        # allowing Inline Single-Use Field to fold it back and introducing
        # asymmetry.
        if init_terminal_return_idx is not None:
            new_init = new_game.methods[init_idx]
            new_stmts = list(new_init.block.statements)
            ret_stmt = new_stmts[-1]
            assert isinstance(ret_stmt, frog_ast.ReturnStatement)
            # Stable single-assignment aliases of the original Initialize
            # (before the hoisted statement was spliced in). The shared
            # helper requires the complete write count to be 1 (F-170) and
            # rejects an alias whose RHS reads a field Initialize writes again
            # before the return (F-338: ``x = k; k = 2; return f(x);`` must
            # not become ``return f(k)`` evaluated after ``k = 2``).
            stable_aliases = _build_local_stable_alias_map(
                game.methods[init_idx],
                field_names,
                param_names,
                self.proof_namespace,
                function_var_names,
                proof_let_names,
                coercing,
            )

            def _expand(expr: frog_ast.ASTNode) -> frog_ast.ASTNode:
                return _expand_aliases(expr, stable_aliases)

            expanded_candidate = _expand(copy.deepcopy(candidate))

            replacer = _AliasAwareReplacer(
                match_node=expanded_candidate,
                replacement=frog_ast.Variable(new_name),
                expand=_expand,
            )
            new_ret_expr = replacer.transform(ret_stmt.expression)
            new_stmts[-1] = frog_ast.ReturnStatement(new_ret_expr)
            new_init.block = frog_ast.Block(new_stmts)

        for midx, _ in enumerate(new_game.methods):
            if midx == init_idx:
                continue
            while True:
                method = new_game.methods[midx]
                # The candidate is alias-expanded; match each oracle call in
                # its own expanded form (``NG.Exp(v, x)`` with a top-level
                # ``v = NG.Generator();`` matches ``NG.Exp(NG.Generator(), x)``).
                # F-338: replace only where the call means what the hoisted
                # field caches. A method that rebinds a name the call reads
                # (e.g. a parameter ``k`` shadowing the field ``k``) keeps it.
                method_aliases = _build_local_stable_alias_map(
                    method,
                    field_names,
                    param_names,
                    self.proof_namespace,
                    function_var_names,
                    proof_let_names,
                    coercing,
                )
                collector = _DeterministicCallCollector(
                    self.proof_namespace, function_var_names=function_var_names
                )
                collector.visit(method.block)
                target = next(
                    (
                        c
                        for c in collector.result()
                        if _expand_aliases(copy.deepcopy(c), method_aliases)
                        == candidate
                        and _call_resolves_at_game_scope(
                            c,
                            method,
                            method_aliases,
                            field_names,
                            param_names,
                            self.proof_namespace,
                            function_var_names,
                            proof_let_names,
                        )
                    ),
                    None,
                )
                if target is None:
                    break
                new_game.methods[midx] = ReplaceTransformer(
                    target, frog_ast.Variable(new_name)
                ).transform(method)

        return new_game

    @staticmethod
    def _fields_mutated_outside_init(
        game: frog_ast.Game, init_idx: int, fields: set[str]
    ) -> set[str]:
        mutated: set[str] = set()
        if not fields:
            return mutated
        for midx, method in enumerate(game.methods):
            if midx == init_idx:
                continue
            mutated |= _fields_assigned_in_block(method.block, fields)
        return mutated

    @staticmethod
    def _fresh_field_name(existing: set[str]) -> str:
        i = 0
        while f"_hoisted_{i}" in existing:
            i += 1
        return f"_hoisted_{i}"


class HoistDeterministicCallToInitialize(TransformPass):
    name = "Hoist Deterministic Call to Initialize"

    def apply(self, game: frog_ast.Game, ctx: PipelineContext) -> frog_ast.Game:
        return HoistDeterministicCallToInitializeTransformer(
            proof_namespace=ctx.proof_namespace,
            ctx=ctx,
            proof_let_types=ctx.proof_let_types,
        ).transform(game)


class CrossMethodFieldAlias(TransformPass):
    name = "Cross-Method Field Alias"

    def apply(self, game: frog_ast.Game, ctx: PipelineContext) -> frog_ast.Game:
        function_var_names: set[str] = set()
        if ctx.proof_let_types is not None:
            for pair in ctx.proof_let_types.type_map:
                if isinstance(pair.type, frog_ast.FunctionType):
                    function_var_names.add(pair.name)
        return CrossMethodFieldAliasTransformer(
            proof_namespace=ctx.proof_namespace,
            ctx=ctx,
            proof_let_types=ctx.proof_let_types,
            function_var_names=function_var_names,
        ).transform(game)


class SplitOpaqueTupleFieldTransformer:
    """Split a tuple-typed field whose RHS is an opaque (non-literal) call.

    Symmetrises canonical forms across reductions where a tuple-returning
    deterministic call is stored in a field and only individual components
    are projected. ``ExtractRepeatedTupleAccess`` and ``TupleIndexFolding``
    handle tuple *literals* (``[a, b]``); they do not see through opaque
    function-call RHSs that happen to return a tuple, e.g.
    ``pq_keys = challenger.Generate();`` where ``pq_keys`` is later used
    only as ``pq_keys[0]`` and ``pq_keys[1]``.
    """

    def __init__(self, ctx: PipelineContext | None = None) -> None:
        self._ctx = ctx

    def transform(self, game: frog_ast.Game) -> frog_ast.Game:
        # Iterate over a copy of the field list since we mutate fields.
        for field in list(game.fields):
            if not isinstance(field.type, frog_ast.ProductType):
                continue
            new_game = self._try_split_field(game, field)
            if new_game is not None:
                # Splitting one field per pass keeps the diff small and
                # lets the fixed-point loop reach this transform again
                # on the next iteration to handle further fields.
                return new_game
        return game

    def _try_split_field(
        self, game: frog_ast.Game, field: frog_ast.Field
    ) -> frog_ast.Game | None:
        # F-190: the split rewrites `field[k]` reads across all methods into
        # new per-index fields, keyed purely on the name `field`. If any method
        # locally binds that name (parameter / typed local / `for` binder), a
        # shadowed `p[k]` read would be wrongly rewritten into a per-index
        # field. Decline the split entirely when the name is shadowed anywhere.
        if any(_name_shadowed_in_method(m, field.name) for m in game.methods):
            return None
        # 1. Find every assignment to *field* across all methods. Reject if
        # any sits at non-top level (inside if/for) or if there is more than
        # one top-level assignment in total.
        top_level_assigns: list[tuple[int, int, frog_ast.Assignment]] = []
        total_assigns = 0
        for midx, method in enumerate(game.methods):
            for sidx, stmt in enumerate(method.block.statements):
                if (
                    isinstance(stmt, frog_ast.Assignment)
                    and isinstance(stmt.var, frog_ast.Variable)
                    and stmt.var.name == field.name
                ):
                    top_level_assigns.append((midx, sidx, stmt))
            nested_match = SearchVisitor(
                functools.partial(_is_field_assignment, field.name)
            ).visit(method.block)
            # Count of assignments to field anywhere in the method. We use a
            # second scan to compute the total because SearchVisitor.visit
            # returns only the first hit.
            total_assigns += _count_field_assignments(method.block, field.name)
            if nested_match is None:
                continue
        if total_assigns != len(top_level_assigns):
            # Some assignment is inside a nested block.
            return None
        if len(top_level_assigns) != 1:
            return None
        assign_midx, assign_sidx, assignment = top_level_assigns[0]

        # 2. Reject literal-tuple RHS: existing TupleIndexFolding handles it.
        if isinstance(assignment.value, frog_ast.Tuple):
            return None

        # 3. Reject if RHS references the field itself (would create a dangling
        # reference once the field is removed).
        if _VarCountVisitor(field.name).visit(assignment.value) > 0:
            return None

        # 4. Collect all read-uses of *field*. Every read must be of the
        # form ``field[k]`` with constant integer ``k``. Whole-tuple reads
        # (``return field;``, ``field == other_field``) disqualify.
        used_indices: set[int] = set()
        if not _all_reads_are_const_indexed(
            game, field.name, assign_midx, assign_sidx, used_indices
        ):
            return None
        if not used_indices:
            # No reads at all -- leave it for RemoveUnnecessaryFields.
            return None

        # 4. Soundness guard: if the assignment lives in Initialize and
        # Initialize has an early return, splitting could leave per-index
        # fields uninitialized while other methods still read them.
        if game.methods[assign_midx].signature.name == "Initialize":
            init_stmts = list(game.methods[assign_midx].block.statements)
            if _has_early_return_in_init(init_stmts):
                if self._ctx is not None:
                    self._ctx.near_misses.append(
                        NearMiss(
                            transform_name="Split Opaque Tuple Field",
                            reason=(
                                "Initialize has an early return (nested in "
                                "if/for); splitting would leave per-index "
                                "fields uninitialized on the early-return path"
                            ),
                            location=assignment.origin,
                            suggestion=(
                                "Restructure Initialize so any return is the "
                                "terminal top-level statement"
                            ),
                            variable=field.name,
                            method="Initialize",
                        )
                    )
                return None

        # F-189: an INITIALIZED tuple field must not silently become an
        # unassigned one. A tuple-literal initializer (`[1, 2]`) is decomposed
        # into per-component initializers below; a non-decomposable initializer
        # (an opaque call) cannot be split into components without duplicating
        # it, so decline rather than drop the initializer (which would replace
        # the initial value by the type's unspecified default -- attack
        # init_drop).
        if field.value is not None and not isinstance(field.value, frog_ast.Tuple):
            if self._ctx is not None:
                self._ctx.near_misses.append(
                    NearMiss(
                        transform_name="Split Opaque Tuple Field",
                        reason=(
                            f"Field '{field.name}' has a non-tuple-literal "
                            f"initializer that cannot be decomposed into "
                            f"per-index initializers; splitting would drop it"
                        ),
                        location=None,
                        suggestion=None,
                        variable=field.name,
                        method=None,
                    )
                )
            return None

        # 5. Build the rewritten game.
        assert isinstance(field.type, frog_ast.ProductType)
        component_types = field.type.types
        # F-193: a constant tuple index out of range (`field[5]` on a 2-tuple)
        # is a malformed/undefined read. The typechecker shields it from source,
        # but earlier AST transforms can synthesize one; ``component_types[k]``
        # below would then raise IndexError. Decline instead of crashing.
        if any(k < 0 or k >= len(component_types) for k in used_indices):
            return None
        new_field_names: dict[int, str] = {}
        existing_names = {f.name for f in game.fields}
        for k in sorted(used_indices):
            new_field_names[k] = self._fresh_name(f"{field.name}_{k}", existing_names)
            existing_names.add(new_field_names[k])

        new_game = copy.deepcopy(game)
        # Replace the original field with per-index fields (preserve order).
        new_fields: list[frog_ast.Field] = []
        for f in new_game.fields:
            if f.name == field.name:
                for k in sorted(used_indices):
                    # F-189: carry the k-th component of a tuple-literal
                    # initializer so the split field keeps its initial value.
                    init_k = (
                        copy.deepcopy(field.value.values[k])
                        if isinstance(field.value, frog_ast.Tuple)
                        else None
                    )
                    new_fields.append(
                        frog_ast.Field(component_types[k], new_field_names[k], init_k)
                    )
            else:
                new_fields.append(f)
        new_game.fields = new_fields

        # Pin the new fields to prevent oscillation with InlineSingleUseField.
        if self._ctx is not None:
            for k in sorted(used_indices):
                self._ctx.pinned_fields.add(new_field_names[k])

        # Rewrite the assignment site: introduce ``_tup`` local, then set
        # each per-index field. ``_tup`` name avoids collision with fields
        # and existing method-locals.
        method = new_game.methods[assign_midx]
        local_names = _collect_local_names(method.block)
        tup_name = self._fresh_name("_tup", existing_names | local_names)
        new_stmts = list(method.block.statements)
        # Keep the same RHS expression (deepcopy via the new_game copy).
        original_assign = new_stmts[assign_sidx]
        assert isinstance(original_assign, frog_ast.Assignment)
        rhs = original_assign.value
        replacement_stmts: list[frog_ast.Statement] = [
            frog_ast.Assignment(
                copy.deepcopy(field.type),
                frog_ast.Variable(tup_name),
                rhs,
            )
        ]
        for k in sorted(used_indices):
            replacement_stmts.append(
                frog_ast.Assignment(
                    None,
                    frog_ast.Variable(new_field_names[k]),
                    frog_ast.ArrayAccess(
                        frog_ast.Variable(tup_name), frog_ast.Integer(k)
                    ),
                )
            )
        new_stmts = (
            new_stmts[:assign_sidx] + replacement_stmts + new_stmts[assign_sidx + 1 :]
        )
        method.block = frog_ast.Block(new_stmts)

        # Rewrite every ``field[k]`` read across all methods to ``field_k``.
        # The replacement statements we just inserted contain no references
        # to the original field (RHS guard above), so no skip is needed.
        for m in new_game.methods:
            new_block = _rewrite_indexed_reads(m.block, field.name, new_field_names)
            if new_block is not m.block:
                m.block = new_block

        return new_game

    @staticmethod
    def _fresh_name(prefix: str, existing: set[str]) -> str:
        if prefix not in existing:
            return prefix
        i = 0
        while f"{prefix}_{i}" in existing:
            i += 1
        return f"{prefix}_{i}"


def _is_field_assignment(field_name: str, node: frog_ast.ASTNode) -> bool:
    return (
        isinstance(node, frog_ast.Assignment)
        and isinstance(node.var, frog_ast.Variable)
        and node.var.name == field_name
    )


def _count_field_assignments(node: frog_ast.ASTNode, field_name: str) -> int:
    count = 0

    def visit(n: frog_ast.ASTNode) -> bool:
        nonlocal count
        if _is_field_assignment(field_name, n):
            count += 1
        return False

    SearchVisitor(visit).visit(node)
    return count


def _all_reads_are_const_indexed(
    game: frog_ast.Game,
    field_name: str,
    assign_midx: int,
    assign_sidx: int,
    used_indices: set[int],
) -> bool:
    """Return True if every read of ``field_name`` is ``field_name[k]`` for
    integer-constant ``k`` (and record those ``k`` in *used_indices*).

    The unique top-level assignment at (assign_midx, assign_sidx) is excluded
    from the scan: it writes the field, and a write inside its own RHS is not
    a read of the field for our purposes (and the RHS being a non-literal
    is enforced separately).
    """
    for midx, method in enumerate(game.methods):
        for sidx, stmt in enumerate(method.block.statements):
            if midx == assign_midx and sidx == assign_sidx:
                # The assignment statement itself: scan only its RHS.
                assert isinstance(stmt, frog_ast.Assignment)
                if not _check_reads_in(stmt.value, field_name, used_indices):
                    return False
                continue
            if not _check_reads_in(stmt, field_name, used_indices):
                return False
    return True


def _check_reads_in(
    node: frog_ast.ASTNode, field_name: str, used_indices: set[int]
) -> bool:
    """Walk *node*; for every Variable(field_name) ensure its parent is
    ArrayAccess(_, Integer(k)) and record k. Return False on any other
    occurrence.
    """
    # We do this by looking for every Variable occurrence and walking the
    # parent chain via a custom recursive descent: instead, simpler is to
    # find every Variable and require that occurrence to be inside an
    # ArrayAccess whose base is that variable. Implementation: scan all
    # ArrayAccess(field, Integer(k)) and record; then count remaining
    # Variable(field) occurrences and compare.
    indexed_count = 0

    def collect_indexed(n: frog_ast.ASTNode) -> bool:
        nonlocal indexed_count
        if (
            isinstance(n, frog_ast.ArrayAccess)
            and isinstance(n.the_array, frog_ast.Variable)
            and n.the_array.name == field_name
            and isinstance(n.index, frog_ast.Integer)
        ):
            used_indices.add(n.index.num)
            indexed_count += 1
        return False

    SearchVisitor(collect_indexed).visit(node)

    # Now count all Variable occurrences with this name.
    total = _VarCountVisitor(field_name).visit(node)
    # Each indexed access contains one Variable(field) occurrence. If the
    # count of bare Variable occurrences exceeds the indexed-access count,
    # there's a non-projection use.
    return total == indexed_count


def _collect_local_names(block: frog_ast.Block) -> set[str]:
    names: set[str] = set()

    def visit(n: frog_ast.ASTNode) -> bool:
        if isinstance(n, frog_ast.Variable):
            names.add(n.name)
        return False

    SearchVisitor(visit).visit(block)
    return names


def _rewrite_indexed_reads(
    block: frog_ast.Block,
    field_name: str,
    new_field_names: dict[int, str],
) -> frog_ast.Block:
    """Replace every ``field_name[k]`` (constant ``k``) with
    ``Variable(new_field_names[k])`` everywhere in *block*.
    """
    changed = False
    new_stmts: list[frog_ast.Statement] = []
    for stmt in block.statements:
        new_stmt: frog_ast.Statement = stmt
        while True:
            target = SearchVisitor(
                functools.partial(_match_indexed_read, field_name, set(new_field_names))
            ).visit(new_stmt)
            if target is None:
                break
            assert isinstance(target, frog_ast.ArrayAccess)
            assert isinstance(target.index, frog_ast.Integer)
            new_stmt = ReplaceTransformer(
                target, frog_ast.Variable(new_field_names[target.index.num])
            ).transform(new_stmt)
            changed = True
        new_stmts.append(new_stmt)
    if not changed:
        return block
    return frog_ast.Block(new_stmts)


def _match_indexed_read(
    field_name: str, valid_indices: set[int], node: frog_ast.ASTNode
) -> bool:
    return (
        isinstance(node, frog_ast.ArrayAccess)
        and isinstance(node.the_array, frog_ast.Variable)
        and node.the_array.name == field_name
        and isinstance(node.index, frog_ast.Integer)
        and node.index.num in valid_indices
    )


class SplitOpaqueTupleField(TransformPass):
    name = "Split Opaque Tuple Field"

    def apply(self, game: frog_ast.Game, ctx: PipelineContext) -> frog_ast.Game:
        return SplitOpaqueTupleFieldTransformer(ctx=ctx).transform(game)


class MergeBareDeclaration(TransformPass):
    """``T v; ... v = e;`` becomes ``... T v = e;``.

    The bare declaration's default value is never read when nothing between
    it and the first assignment (in the same block, at the top level)
    mentions ``v`` and ``e`` does not read ``v``; the two forms are then the
    same program. Inlining a method with an early return leaves exactly this
    shape once all but one of the result variable's assignments have been
    removed, and the merged form is what the rest of the pipeline expects.
    A draw ``v <- D;`` or ``v <-uniq[S] D;`` is a first write too, and is
    merged the same way when ``D`` (and ``S``) do not read ``v``: the
    inliner leaves ``T v; ... v <- D;`` when the call sits in a typed draw
    (F-437).

    The assignment may also sit in one branch of a later ``if``:
    ``T v; ... if (c) { ... v = e; ... } ...`` becomes
    ``... if (c) { ... T v = e; ... } ...`` when that branch holds every
    mention of ``v`` after the declaration (no condition of the ``if``, no
    other branch and no later statement mentions it) and does not bind
    ``v`` itself; the branch is searched the same way, so the assignment
    may sit in nested ``if`` branches. A path that skips the branch never
    reads ``v``, and a path through it reaches the assignment before any
    mention. Loop bodies are not entered.

    When that branch holds every mention but no assignment in it can carry
    the declaration (its first mention reads the default, sits in a loop, or
    is a nested ``if`` using ``v`` in several branches), the bare ``T v;``
    itself moves to the start of the branch, as deep as the search reaches.
    A path that skips the branch never mentions ``v``, and a path through it
    starts the branch with ``v`` at its default either way, so only the
    scope changes. Two games that differ only in where such a declaration
    sits then reach the same canonical form.
    """

    name = "Merge Bare Declaration"

    def apply(self, game: frog_ast.Game, ctx: PipelineContext) -> frog_ast.Game:
        return _MergeBareDeclarationTransformer(ctx).transform(game)


def _is_plain_assignment_to(statement: frog_ast.Statement, name: str) -> bool:
    """*statement* is an untyped assignment or draw whose target is *name*."""
    return (
        isinstance(
            statement, (frog_ast.Assignment, frog_ast.Sample, frog_ast.UniqueSample)
        )
        and statement.the_type is None
        and statement.var == frog_ast.Variable(name)
    )


def _written_value_parts(
    statement: frog_ast.Assignment | frog_ast.Sample | frog_ast.UniqueSample,
) -> list[frog_ast.ASTNode]:
    """The parts of a write that are evaluated: what it stores or draws from."""
    if isinstance(statement, frog_ast.Assignment):
        return [statement.value]
    if isinstance(statement, frog_ast.Sample):
        return [statement.sampled_from]
    return [statement.unique_set, statement.sampled_from]


class _MergeBareDeclarationTransformer(BlockTransformer):
    def __init__(self, ctx: PipelineContext | None = None) -> None:
        self.ctx = ctx

    def _note_not_merged(self, name: str, reason: str) -> None:
        if self.ctx is None:
            return
        self.ctx.near_misses.append(
            NearMiss(
                transform_name="Merge Bare Declaration",
                reason=f"Bare declaration not merged with its assignment: {reason}",
                location=None,
                suggestion=None,
                variable=name,
                method=None,
            )
        )

    def _transform_block_wrapper(self, block: frog_ast.Block) -> frog_ast.Block:
        statements = list(block.statements)
        for index, statement in enumerate(statements):
            if not isinstance(statement, frog_ast.VariableDeclaration):
                continue
            merged = self._merge_into(
                statement.name, statement.type, statements[index + 1 :]
            )
            if merged is not None:
                return frog_ast.Block(statements[:index] + merged)
        return block

    def _merge_into(
        self,
        name: str,
        the_type: frog_ast.Type,
        statements: list[frog_ast.Statement],
    ) -> list[frog_ast.Statement] | None:
        """*statements* with the first assignment to *name* turned into a
        declaration of type *the_type*, or None when the declaration's
        default value might be read (or the assignment is not found).

        F-420: the declaration may not pass a statement that writes or
        rebinds a name its type reads. The type checker refuses a type length
        or modulus naming a written variable (F-367), but inlining can create
        one: a scheme method's `ModInt<k> v;` over its own parameter `k`
        becomes `ModInt<c> v;` for an argument `c` the game writes. Carried
        past `c = c + 1;`, the type would change.
        """
        type_names = referenced_variable_names(the_type)
        for later, candidate in enumerate(statements):
            if type_names and reassigns_or_rebinds(type_names, candidate):
                self._note_not_merged(
                    name,
                    f"'{candidate}' writes or rebinds a name the declared type"
                    f" '{the_type}' reads",
                )
                return None
            if _is_plain_assignment_to(candidate, name):
                assert isinstance(
                    candidate,
                    (frog_ast.Assignment, frog_ast.Sample, frog_ast.UniqueSample),
                )
                if any(
                    name in referenced_variable_names(part)
                    for part in _written_value_parts(candidate)
                ):
                    self._note_not_merged(
                        name,
                        "the assigned value (or the drawn-from set) reads the "
                        "variable, i.e. the declaration's default value",
                    )
                    return None
                merged = copy.copy(candidate)
                merged.the_type = copy.deepcopy(the_type)
                return statements[:later] + [merged] + statements[later + 1 :]
            if name not in referenced_variable_names(candidate):
                continue
            rest = statements[later + 1 :]
            if isinstance(candidate, frog_ast.IfStatement):
                branch = self._sole_branch(name, candidate, rest)
                if branch is not None:
                    misses_before = (
                        len(self.ctx.near_misses) if self.ctx is not None else 0
                    )
                    inner = self._merge_into(
                        name, the_type, list(candidate.blocks[branch].statements)
                    )
                    if inner is None:
                        # No assignment in the branch can carry the
                        # declaration. Move it, still bare, to the start of
                        # the branch: a path that skips the branch never
                        # mentions the variable, and a path through it
                        # starts the branch with the variable at its default
                        # either way. The attempt's near misses are dropped,
                        # since the declaration did move.
                        if self.ctx is not None:
                            del self.ctx.near_misses[misses_before:]
                        inner = [
                            frog_ast.VariableDeclaration(copy.deepcopy(the_type), name)
                        ] + list(candidate.blocks[branch].statements)
                    blocks = list(candidate.blocks)
                    blocks[branch] = frog_ast.Block(inner)
                    new_if = frog_ast.IfStatement(list(candidate.conditions), blocks)
                    return statements[:later] + [new_if] + rest
            # Near miss only for a read of the default value before the
            # assignment; a statement that writes the variable is its first
            # write, and a later assignment an update.
            if not reassigns_or_rebinds({name}, candidate) and any(
                _is_plain_assignment_to(other, name) for other in rest
            ):
                self._note_not_merged(
                    name,
                    "a statement between the declaration and the "
                    "assignment reads the variable",
                )
            return None
        return None

    def _sole_branch(
        self,
        name: str,
        statement: frog_ast.IfStatement,
        rest: list[frog_ast.Statement],
    ) -> int | None:
        """The index of the only branch of *statement* that mentions *name*,
        when no condition of *statement*, no other branch and no statement
        of *rest* (those after it) mentions *name*, and that branch does not
        bind *name*; otherwise None."""
        if any(name in referenced_variable_names(other) for other in rest):
            return None
        if any(
            name in referenced_variable_names(condition)
            for condition in statement.conditions
        ):
            return None
        branches = [
            position
            for position, branch in enumerate(statement.blocks)
            if name in referenced_variable_names(branch)
        ]
        if len(branches) != 1:
            self._note_not_merged(
                name,
                "every use is inside one if statement, but in more than one "
                "branch of it",
            )
            return None
        if name in block_binder_names(statement.blocks[branches[0]]):
            return None
        return branches[0]
