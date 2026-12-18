"""Global pre-pipeline alpha-renaming of local binders.

FrogLang uses *position-sensitive* block scoping: a name used before its local
declaration binds to the enclosing (field / outer-local / parameter) scope, and
only from the declaration point onward does it bind to the local.  For example,
in ::

    Int out = x;   // reads the FIELD x (the local x is not declared yet)
    Int x = 0;     // declares the local x
    return out + x;// reads the LOCAL x

the first ``x`` is the field and the second is the local.  This mirrors the
typechecker's scope stack (``semantic_analysis.py`` ``visit_block`` /
``leave_assignment``), which adds a typed binder to the current scope *after*
visiting its right-hand side.

Several high-footfall passes rewrite code by splicing or normalising block-local
declarations (``BranchElimination``'s ``if(true){...}`` splice,
``SimplifyIf``'s branch normalisation).  When a body-local shadows an outer
local or a game field, a name-blind rewrite conflates the two bindings and can
certify a hop a distinguisher refutes (audit findings F-124, F-129).

This pass removes the collision at the root: it gives local binders fresh,
globally-unique names (``__aN__``), rewriting exactly the references that
resolve to them under position-sensitive scope. No later splice or
normalisation then has a same-name collision to mishandle. The post-pipeline
``VariableStandardize`` pass re-washes local names to ``vN``, including return
slots whose bare declarations survive after inlining.

Scope discipline:

* Local binders are renamed -- typed ``Assignment`` / ``Sample`` /
  ``UniqueSample`` and ``VariableDeclaration``. Game fields, game parameters,
  and proof-let / scheme / primitive names are left untouched. A method
  parameter that collides with an outer name is renamed too.
* Only the first occurrence of a name matching ``__aN__`` is skipped on later
  iterations, so the pass is idempotent on its own output while still
  re-freshening duplicate ``__aN__`` binders produced when another pass copies
  a block across branches (such as ``If-Split Branch Assignment``). Other
  ``__``-prefixed binders are always renamed. A ``__aN__`` binder that collides
  with an outer name is renamed anyway.
* Loop binders (``for (Int i ...)``) are masked in the loop-body scope so a
  same-named outer local cannot leak in.

Outer-name collisions (F-339): method parameters and loop binders are not
renamed in general, but one whose name collides with an *outer* name -- a game
field, a game parameter, or a proof-level let / namespace name -- IS renamed to
a fresh ``__aN__``. Many passes decide what a name means by membership in the
field / parameter / let sets and then move an expression between methods
(``InlineSingleUseField`` copies ``c = D.G(D.F(x), y)`` from Initialize into
``O(x) { return c; }``, where ``x`` is the parameter). Removing the collision
here closes that capture for every such pass at once. Parameters are
re-washed to ``argN`` by ``StandardizeParameters``, so a sound proof's
canonical form is unchanged; a renamed loop binder keeps its ``__aN__`` name,
which only matters when the collision occurs. The method signature's types are
left as they are: the typechecker forbids them from naming the method's own
parameters (F-340), so any name they mention here is an outer one (for
example a game parameter that instantiation substituted in).
"""

from __future__ import annotations

import copy
import re
from typing import Callable

from .. import frog_ast
from ..visitors import SearchVisitor, Transformer, referenced_variable_names
from ._base import TransformPass, PipelineContext

# AlphaRename's own fresh-name pattern.  These -- and ONLY these -- are left
# unrenamed on later fixed-point iterations, so renaming converges.  Every
# other binder (including user-written ``__``-prefixed locals) is renamed.
_FRESH = "__a{0}__"
_FRESH_RE = re.compile(r"__a(\d+)__")


class _RefRewriter(Transformer):
    """Rename every ``Variable`` reference whose name is in *mapping*.

    Used on a single statement's reference positions (right-hand sides,
    conditions, loop bounds, lvalue index expressions) with the scope map that
    is active at that statement.  ``FieldAccess`` selectors are plain strings,
    not ``Variable`` nodes, so they are never touched.
    """

    def __init__(self, mapping: dict[str, str]) -> None:
        self.mapping = mapping

    def transform_variable(self, variable: frog_ast.Variable) -> frog_ast.Variable:
        new_name = self.mapping.get(variable.name)
        if new_name is None or new_name == variable.name:
            return variable
        return frog_ast.Variable(new_name)


class _AlphaRenamer:
    """Renames local binders to fresh ``__aN__`` names within one game.

    With *only_locals* set, a typed local is renamed only if its name is in
    that set (others keep their name), and *fresh* supplies the new names,
    given the name of the binder being renamed;
    :func:`rename_colliding_binders` uses this for capture-avoiding
    instantiation.
    """

    def __init__(
        self,
        outer_names: frozenset[str] = frozenset(),
        only_locals: frozenset[str] | None = None,
        fresh: Callable[[str], str] | None = None,
    ) -> None:
        self._counter = 0
        self._outer_names: frozenset[str] = outer_names
        self._only_locals = only_locals
        self._fresh_fn = fresh
        self._claimed: set[str] = set()

    def _fresh(self, name: str) -> str:
        """A new name for the binder *name*."""
        if self._fresh_fn is not None:
            return self._fresh_fn(name)
        # A proof-let name can look fresh without appearing in the game text,
        # so the counter alone cannot keep a minted name clear of it.
        while True:
            name = _FRESH.format(self._counter)
            self._counter += 1
            if name not in self._outer_names and name not in self._claimed:
                return name

    def rename_game(self, game: frog_ast.Game) -> frog_ast.Game:
        # Start the counter above any ``__aN__`` already present, so a binder
        # introduced by an earlier fixed-point iteration (or by a downstream
        # pass that inlines user-named locals) never gets a fresh name that
        # collides with one already minted.  Without this, the loop never
        # converges: each iteration re-mints ``__a0__`` for a different binder.
        existing = [int(m) for m in _FRESH_RE.findall(str(game))]
        self._counter = (max(existing) + 1) if existing else 0
        self._claimed = set()
        self._outer_names = (
            self._outer_names
            | {f.name for f in game.fields}
            | {p.name for p in game.parameters}
        )
        new_methods = [self._rename_method(method) for method in game.methods]
        new_game = frog_ast.Game((game.name, game.parameters, game.fields, new_methods))
        return new_game

    def _rename_method(self, method: frog_ast.Method) -> frog_ast.Method:
        """Rename the method body, first giving any parameter that collides
        with an outer name a fresh name (F-339)."""
        signature = method.signature
        param_map: dict[str, str] = {}
        for param in signature.parameters:
            is_fresh = self._only_locals is None and bool(
                _FRESH_RE.fullmatch(param.name)
            )
            if param.name in self._outer_names or (
                is_fresh and param.name in self._claimed
            ):
                fresh = self._fresh(param.name)
                self._claimed.add(fresh)
                param_map[param.name] = fresh
            elif is_fresh:
                self._claimed.add(param.name)
        if not param_map:
            return frog_ast.Method(signature, self._rename_block(method.block, []))
        new_signature = copy.copy(signature)
        new_signature.parameters = [
            frog_ast.Parameter(param.type, param_map.get(param.name, param.name))
            for param in signature.parameters
        ]
        return frog_ast.Method(
            new_signature, self._rename_block(method.block, [], initial=param_map)
        )

    def _binder_name(self, name: str) -> str:
        """The name a loop binder gets: fresh if it collides with an outer
        name (F-339) or repeats an already-claimed ``__aN__`` binder, else
        unchanged. ``_fresh`` never mints an outer or claimed name, so this
        converges."""
        is_fresh = self._only_locals is None and bool(_FRESH_RE.fullmatch(name))
        if name in self._outer_names or (is_fresh and name in self._claimed):
            fresh = self._fresh(name)
            self._claimed.add(fresh)
            return fresh
        if is_fresh:
            self._claimed.add(name)
        return name

    def _rename_block(
        self,
        block: frog_ast.Block,
        enclosing: list[dict[str, str]],
        initial: dict[str, str] | None = None,
    ) -> frog_ast.Block:
        """Rename one block.

        *enclosing* is the list of scope maps from enclosing blocks (innermost
        last).  *initial* seeds this block's own scope (used to mask a loop
        binder or method parameter inside the body).
        """
        local: dict[str, str] = dict(initial) if initial else {}
        scopes = enclosing + [local]
        new_statements: list[frog_ast.Statement] = []
        for statement in block.statements:
            new_statements.append(self._rename_statement(statement, scopes, local))
        return frog_ast.Block(new_statements)

    def _active(self, scopes: list[dict[str, str]]) -> dict[str, str]:
        """Flatten the scope stack (innermost wins)."""
        merged: dict[str, str] = {}
        for scope in scopes:
            merged.update(scope)
        return merged

    def _rewrite(
        self, node: frog_ast.Expression, scopes: list[dict[str, str]]
    ) -> frog_ast.Expression:
        return _RefRewriter(self._active(scopes)).transform(node)

    def _rewrite_type(
        self, the_type: frog_ast.Type | None, scopes: list[dict[str, str]]
    ) -> frog_ast.Type | None:
        """Rewrite name references inside a type annotation (e.g. the ``n`` in
        ``BitString<n>``) through the active scope.

        A binder's declared type is evaluated in the scope BEFORE the binder
        itself binds, so callers pass ``scopes`` as it stands before
        ``_maybe_bind``. Without this, a length/parameter naming a shadowing
        local re-binds to the outer field and the recorded type is falsified
        (audit F-239; and the ``sampled_from`` sibling F-238)."""
        if the_type is None:
            return None
        return _RefRewriter(self._active(scopes)).transform(the_type)

    def _maybe_bind(self, name: str, local: dict[str, str]) -> str | None:
        """Allocate a fresh name for binder *name* and record it, or skip.

        Returns the fresh name, or ``None`` if *name* should not be renamed.

        The ONLY names left alone are AlphaRename's OWN already-minted fresh
        names (``__aN__``, matched by :data:`_FRESH_RE`): re-renaming them
        every fixed-point iteration would never converge. Every other binder
        -- including a *user-written* ``__``-prefixed local -- IS renamed. The
        old code skipped every ``__``-prefixed name on the assumption they were
        all engine-internal; a victim who named a local ``__x`` was then left
        un-renamed, so the capture AlphaRename exists to prevent survived and a
        downstream name-blind splice (BranchElimination) conflated the shadow
        -- an advantage-1 false accept (audit F-237). Other engine temporaries
        (``__cse_slice_...``, ``__rf_extract_...``) are just as capture-prone
        and are safely renamed too: their producing passes re-mint by a
        within-block counter, so a renamed temp is never re-matched.

        A fresh-looking name that collides with an outer name (a field, a game
        parameter, a proof-let name) is renamed like a loop binder (F-339).
        Kept, it shadows the outer binding, and a later reorder or splice can
        conflate the two. ``_fresh`` skips outer names, so this converges.
        """
        if self._only_locals is not None and name not in self._only_locals:
            # Not a name being renamed: bind it to itself so it still masks a
            # same-named outer binding inside its scope.
            local[name] = name
            return None
        if (
            _FRESH_RE.fullmatch(name)
            and name not in self._outer_names
            and name not in self._claimed
        ):
            # Already an AlphaRename fresh name seen for the first time in
            # this game: keep it (identity binding so a later same-name
            # reference resolves to it) to guarantee fixed-point convergence.
            # A repeated ``__aN__`` binder (e.g. after If-Split Branch
            # Assignment duplicates a block across branches) falls through and
            # gets a fresh name so local binder names stay globally unique.
            self._claimed.add(name)
            local[name] = name
            return None
        fresh = self._fresh(name)
        self._claimed.add(fresh)
        local[name] = fresh
        return fresh

    def _rename_statement(  # pylint: disable=too-many-return-statements
        self,
        statement: frog_ast.Statement,
        scopes: list[dict[str, str]],
        local: dict[str, str],
    ) -> frog_ast.Statement:
        if isinstance(statement, frog_ast.Assignment):
            return self._rename_assignment(statement, scopes, local)
        if isinstance(statement, frog_ast.Sample):
            return self._rename_sample(statement, scopes, local)
        if isinstance(statement, frog_ast.UniqueSample):
            return self._rename_unique_sample(statement, scopes, local)
        if isinstance(statement, frog_ast.VariableDeclaration):
            new_type = self._rewrite_type(statement.type, scopes)
            fresh = self._maybe_bind(statement.name, local)
            name = fresh if fresh is not None else statement.name
            assert new_type is not None
            return frog_ast.VariableDeclaration(new_type, name)
        if isinstance(statement, frog_ast.ReturnStatement):
            return frog_ast.ReturnStatement(self._rewrite(statement.expression, scopes))
        if isinstance(statement, frog_ast.IfStatement):
            return self._rename_if(statement, scopes)
        if isinstance(statement, frog_ast.NumericFor):
            return self._rename_numeric_for(statement, scopes)
        if isinstance(statement, frog_ast.GenericFor):
            return self._rename_generic_for(statement, scopes)
        # Any other statement (e.g. a bare FuncCall) only references names; it
        # never binds.  Rewrite its references with the active scope.
        return _RefRewriter(self._active(scopes)).transform(statement)

    def _rename_assignment(
        self,
        statement: frog_ast.Assignment,
        scopes: list[dict[str, str]],
        local: dict[str, str],
    ) -> frog_ast.Assignment:
        new_value = self._rewrite(statement.value, scopes)
        new_type = self._rewrite_type(statement.the_type, scopes)
        if statement.the_type is not None and isinstance(
            statement.var, frog_ast.Variable
        ):
            fresh = self._maybe_bind(statement.var.name, local)
            new_var: frog_ast.Expression = (
                frog_ast.Variable(fresh) if fresh is not None else statement.var
            )
        else:
            # Untyped reassignment or non-Variable lvalue (e.g. M[i], obj.f):
            # not a binder.  Rewrite the lvalue's references with the scope as
            # it stands (the target name, if a renamed local, must follow).
            new_var = self._rewrite(statement.var, scopes)
        return frog_ast.Assignment(new_type, new_var, new_value)

    def _rename_sample(
        self,
        statement: frog_ast.Sample,
        scopes: list[dict[str, str]],
        local: dict[str, str],
    ) -> frog_ast.Sample:
        new_from = self._rewrite(statement.sampled_from, scopes)
        new_type = self._rewrite_type(statement.the_type, scopes)
        if statement.the_type is not None and isinstance(
            statement.var, frog_ast.Variable
        ):
            fresh = self._maybe_bind(statement.var.name, local)
            new_var: frog_ast.Expression = (
                frog_ast.Variable(fresh) if fresh is not None else statement.var
            )
        else:
            new_var = self._rewrite(statement.var, scopes)
        return frog_ast.Sample(new_type, new_var, new_from)

    def _rename_unique_sample(
        self,
        statement: frog_ast.UniqueSample,
        scopes: list[dict[str, str]],
        local: dict[str, str],
    ) -> frog_ast.UniqueSample:
        new_set = self._rewrite(statement.unique_set, scopes)
        new_type = self._rewrite_type(statement.the_type, scopes)
        if statement.the_type is not None and isinstance(
            statement.var, frog_ast.Variable
        ):
            fresh = self._maybe_bind(statement.var.name, local)
            new_var: frog_ast.Expression = (
                frog_ast.Variable(fresh) if fresh is not None else statement.var
            )
        else:
            new_var = self._rewrite(statement.var, scopes)
        # `sampled_from` (the draw's domain type in `<-uniq[S] T` / `<- T \ E`)
        # can reference a shadowed field or local; it must be rewritten
        # through the active scope like the exclusion set, or the domain
        # re-binds to the wrong name (audit F-238). It is a Type, so it goes
        # through `_rewrite_type` (cf. Sample.sampled_from, an Expression).
        new_from = self._rewrite_type(statement.sampled_from, scopes)
        assert new_from is not None
        return frog_ast.UniqueSample(
            new_type,
            new_var,
            new_set,
            new_from,
            statement.surface_form,
        )

    def _rename_if(
        self, statement: frog_ast.IfStatement, scopes: list[dict[str, str]]
    ) -> frog_ast.IfStatement:
        new_conditions = [self._rewrite(c, scopes) for c in statement.conditions]
        new_blocks = [self._rename_block(b, scopes) for b in statement.blocks]
        return frog_ast.IfStatement(new_conditions, new_blocks)

    def _rename_numeric_for(
        self, statement: frog_ast.NumericFor, scopes: list[dict[str, str]]
    ) -> frog_ast.NumericFor:
        new_start = self._rewrite(statement.start, scopes)
        new_end = self._rewrite(statement.end, scopes)
        # The loop binder masks a same-named outer local inside the body; it is
        # renamed only when it collides with an outer name (F-339).
        name = self._binder_name(statement.name)
        body = self._rename_block(
            statement.block, scopes, initial={statement.name: name}
        )
        return frog_ast.NumericFor(name, new_start, new_end, body)

    def _rename_generic_for(
        self, statement: frog_ast.GenericFor, scopes: list[dict[str, str]]
    ) -> frog_ast.GenericFor:
        new_over = self._rewrite(statement.over, scopes)
        # The binder's type is evaluated in the enclosing scope, like a
        # declaration's (F-239): a length naming a renamed local must follow
        # it, or it re-binds to a same-named outer name.
        new_type = self._rewrite_type(statement.var_type, scopes)
        assert new_type is not None
        name = self._binder_name(statement.var_name)
        body = self._rename_block(
            statement.block, scopes, initial={statement.var_name: name}
        )
        return frog_ast.GenericFor(new_type, name, new_over, body)


def rename_colliding_binders(
    method: frog_ast.Method, names: frozenset[str], fresh: Callable[[], str]
) -> frog_ast.Method:
    """Rename every binder of *method* whose name is in *names* -- parameters,
    typed locals and ``for`` binders -- to names from *fresh*, rewriting the
    references that resolve to each binder under position-sensitive scoping.
    Other binders and all references to outer names are left alone. Used to
    make instantiation capture-avoiding (F-341)."""
    renamer = _AlphaRenamer(
        outer_names=names, only_locals=names, fresh=lambda _name: fresh()
    )
    return renamer._rename_method(method)  # pylint: disable=protected-access


def block_binder_names(block: frog_ast.Block) -> list[str]:
    """The names *block* binds at any depth, each once, in the order a
    traversal meets their binders: typed locals (``T x = e;``, ``T x <- S;``,
    ``T x <-uniq[S] T;``), bare declarations ``T x;`` and ``for`` binders."""
    names: dict[str, None] = {}

    def _collect(node: frog_ast.ASTNode) -> bool:
        if isinstance(node, frog_ast.VariableDeclaration):
            names.setdefault(node.name)
        elif isinstance(node, frog_ast.NumericFor):
            names.setdefault(node.name)
        elif isinstance(node, frog_ast.GenericFor):
            names.setdefault(node.var_name)
        elif (
            isinstance(
                node, (frog_ast.Assignment, frog_ast.Sample, frog_ast.UniqueSample)
            )
            and node.the_type is not None
            and isinstance(node.var, frog_ast.Variable)
        ):
            names.setdefault(node.var.name)
        return False

    SearchVisitor(_collect).visit(block)
    return list(names)


def block_mentioned_names(block: frog_ast.Block) -> set[str]:
    """Every name *block* mentions: each variable it reads or writes (type
    positions included) and each name it binds."""
    return referenced_variable_names(block) | set(block_binder_names(block))


def rename_block_binders(
    block: frog_ast.Block, fresh: Callable[[], str]
) -> frog_ast.Block:
    """Rename every binder *block* declares, at any depth (typed locals, bare
    declarations and ``for`` binders), to the names *fresh* returns, in the
    order the binders occur, rewriting exactly the references that resolve to
    each binder under position-sensitive scoping. A reference that resolves
    to a name the block does not bind (a field, a parameter, a ``let:`` name,
    or a read before a same-named local is declared) is left alone.

    *fresh* must return names *block* does not mention, so a new name never
    captures such a reference. Simplify Ifs compares two branches this way
    up to the names of their locals (F-130)."""
    return rename_block_binders_by_name(block, lambda _name: fresh())


def rename_block_binders_by_name(
    block: frog_ast.Block, fresh: Callable[[str], str]
) -> frog_ast.Block:
    """:func:`rename_block_binders`, with each binder's new name
    ``fresh(name)`` for the name the binder declares. Each binder, two
    declarations of one name included, is given its own name.

    The method inliner renames a callee's locals this way before it puts
    the arguments in for the parameters (F-405)."""
    renamer = _AlphaRenamer(
        outer_names=frozenset(block_mentioned_names(block)), fresh=fresh
    )
    # Every binder's name is an "outer" name here, so each one, loop binders
    # and ``__aN__`` names included, gets a name from *fresh*.
    return renamer._rename_block(block, [])  # pylint: disable=protected-access


class AlphaRename(TransformPass):
    name = "Alpha Rename"

    def apply(self, game: frog_ast.Game, ctx: PipelineContext) -> frog_ast.Game:
        outer = set(ctx.proof_namespace or {})
        if ctx.proof_let_types is not None:
            outer |= {pair.name for pair in ctx.proof_let_types.type_map}
        return _AlphaRenamer(frozenset(outer)).rename_game(game)
