from __future__ import annotations
import copy
import dataclasses
import difflib
import functools
import os
import re
import shutil
import sys
from concurrent.futures import Future, ProcessPoolExecutor, as_completed
from enum import Enum, IntEnum
from collections import namedtuple
from collections.abc import Callable, Mapping
from typing import TypeAlias, Tuple, Dict, Optional, TypeVar, Union
import z3
from colorama import Fore
from sympy import Symbol
from . import frog_ast
from . import visitors
from . import dependencies
from . import conditional_calls
from . import evaluation_order
from . import diagnostics
from . import advantage
from . import upto
from . import structural_rules
from . import hop_cache as hop_cache_module
from .transforms._base import (
    NearMiss,
    PipelineContext,
    changing_type_name_counts,
    deduplicate_near_misses,
    fresh_name,
    game_names,
    has_nondeterministic_call,
    run_pipeline,
    run_pipeline_until,
    run_pipeline_with_trace,
    run_standardization,
    _MAX_FIXED_POINT_ITERATIONS,
)
from .transforms.pipelines import CORE_PIPELINE, STANDARDIZATION_PIPELINE
from .transforms.alpha_rename import rename_colliding_binders
from .transforms.assumptions import ApplyAssumptions
from .transforms.structural import (  # pylint: disable=unused-import
    remove_duplicate_fields,
)
from .transforms.standardization import (  # pylint: disable=unused-import
    standardize_field_names,
)

MethodLookup: TypeAlias = Dict[Tuple[str, str], frog_ast.Method]


class WhichGame(Enum):
    NEXT = "next"
    CURRENT = "current"


ProcessedAssumption = namedtuple("ProcessedAssumption", ["assumption", "which"])


@dataclasses.dataclass
class EquivalenceResult:
    """Result of an equivalence check between two games."""

    valid: bool
    failure_detail: str = ""
    diagnosis: diagnostics.Diagnosis | None = None
    verbose_output: str = ""
    # True when the verdict came from the hop cache (see hop_cache.py).
    cached: bool = False
    # Fingerprint of the engine code that produced the verdict, when the task
    # asked for it (a pool worker loads the engine afresh; see hop_cache.py).
    engine_fingerprint: str | None = None


@dataclasses.dataclass
class HopResult:
    """Result of a single hop in a game-hopping proof."""

    step_num: int
    valid: bool
    kind: str
    depth: int
    current_desc: str
    next_desc: str
    failure_detail: str = ""
    diagnosis: diagnostics.Diagnosis | None = None
    # Advantage-bound bookkeeping (populated for assumption/lemma hops):
    # `justification` is the assumed/lemma security game that licenses the hop
    # (e.g. PRFSecurity(F)); `reduction` is the constructed adversary composed
    # with it (Step.reduction); `direction` records the (current, next) sides
    # for rendering (the loss term is the same either way).
    justification: frog_ast.ParameterizedGame | None = None
    reduction: frog_ast.ParameterizedGame | None = None
    direction: tuple[str, str] | None = None
    # True when an equivalence hop was not re-checked: an identical hop was
    # verified by this same engine in an earlier run (see hop_cache.py).
    cached: bool = False


class FailedProof(Exception):
    pass


class UnsupportedLetEntryError(Exception):
    """A ``let:`` entry whose value makes a non-deterministic call
    (``BitString<n> c = R.Draw();``, ``c = H(R.Draw()) + 0^m``).

    A ``let:`` value is a constant (ruling Q13): it is read as its expression
    wherever the entry is used. The entry holds one value, but each use of
    ``R.Draw()`` would make a draw of its own, so such an entry is
    ill-formed. The type checker refuses it, naming the entry, and so does
    :meth:`ProofEngine.set_up_proof_context` for a caller that skips the
    type checker: ``prove`` reports it as a failed proof, the step-inspection
    commands as an error (F-389, F-395, F-400)."""

    def __init__(self, name: str, value: frog_ast.Expression) -> None:
        super().__init__(
            f"let: entry '{name}' = {value} makes a non-deterministic call. "
            "A let: value is a constant, read as its expression wherever the "
            "entry is used, so each use would make the call again; a let: "
            "value may make only deterministic calls (a primitive method "
            "declared deterministic, a Function)."
        )
        self.name = name


@dataclasses.dataclass
class _EquivalenceTask:
    """Data needed to check equivalence of two games in a worker process."""

    current_game_ast: frog_ast.Game
    next_game_ast: frog_ast.Game
    step_assumptions: list[ProcessedAssumption]
    ctx: PipelineContext
    verbosity: Verbosity
    no_diagnose: bool
    proof_let_types: visitors.NameTypeMap
    # Report the worker's engine fingerprint with the result (hop cache on).
    report_fingerprint: bool = False


def _check_equivalent_worker(task: _EquivalenceTask) -> EquivalenceResult:
    """Top-level function for multiprocessing: check equivalence of two games.

    This must be a module-level function so it is picklable. When the task
    asks, the result carries the engine fingerprint of the process that ran
    the check ("" if it cannot be computed, which matches no cache).
    """
    result = _check_equivalent_task(task)
    if task.report_fingerprint:
        try:
            result.engine_fingerprint = hop_cache_module.engine_fingerprint()
        except OSError:
            result.engine_fingerprint = ""
    return result


def _check_equivalent_task(task: _EquivalenceTask) -> EquivalenceResult:
    """Check equivalence of two games for `_check_equivalent_worker`.

    Verbose output is collected into a list and returned in the result
    so the main process can print it in step order.
    """
    normal = task.verbosity >= Verbosity.NORMAL
    verbose = task.verbosity >= Verbosity.VERBOSE
    verbose_lines: list[str] = []
    ctx = task.ctx
    current_game_ast = task.current_game_ast
    next_game_ast = task.next_game_ast
    current_near_misses: list[NearMiss] = []
    next_near_misses: list[NearMiss] = []

    for index, game in enumerate((current_game_ast, next_game_ast)):
        which = WhichGame.CURRENT if index == 0 else WhichGame.NEXT
        ctx.near_misses = []
        # Each game is canonicalized on its own: fields pinned while
        # canonicalizing the current game must not affect the next one, so
        # that a game's canonical form does not depend on its hop partner.
        ctx.pinned_fields = set()

        if verbose:
            label = "CURRENT" if index == 0 else "NEXT"
            verbose_lines.append(f"SIMPLIFYING {label} GAME")
            verbose_lines.append(str(game))

        pipeline = list(CORE_PIPELINE) + [
            ApplyAssumptions(task.step_assumptions, which, task.proof_let_types)
        ]
        game = run_pipeline(
            game,
            pipeline,
            ctx,
            verbose=verbose,
            verbose_lines=verbose_lines,
        )
        game = run_standardization(game, STANDARDIZATION_PIPELINE, ctx)

        if index == 0:
            current_game_ast = game
            current_near_misses = deduplicate_near_misses(ctx.near_misses)
        else:
            next_game_ast = game
            next_near_misses = deduplicate_near_misses(ctx.near_misses)

    if normal:
        verbose_lines.append("CURRENT")
        verbose_lines.append(str(current_game_ast))
        verbose_lines.append("NEXT")
        verbose_lines.append(str(next_game_ast))

    if current_game_ast == next_game_ast:
        if normal:
            verbose_lines.append("Inline Success!")
        captured = "\n".join(verbose_lines) + "\n" if verbose_lines else ""
        return EquivalenceResult(valid=True, verbose_output=captured)

    captured = "\n".join(verbose_lines) + "\n" if verbose_lines else ""

    z3_result = _z3_residual_equivalence(
        current_game_ast,
        next_game_ast,
        task.proof_let_types,
        task.ctx.proof_namespace,
    )
    if z3_result.valid:
        return dataclasses.replace(z3_result, verbose_output=captured)

    parts: list[str] = []
    if z3_result.failure_detail:
        parts.append(z3_result.failure_detail)
    diff_text = _build_equivalence_diff(current_game_ast, next_game_ast)
    parts.append(diff_text)

    diagnosis: diagnostics.Diagnosis | None = None
    if not task.no_diagnose:
        diagnosis = diagnostics.diagnose_failure(
            diff_text, current_near_misses, next_near_misses
        )

    return EquivalenceResult(
        valid=False,
        failure_detail="\n".join(parts),
        diagnosis=diagnosis,
        verbose_output=captured,
    )


def _z3_sort_label(formula: object) -> str:
    """Name the Z3 sort of a `Z3FormulaVisitor` result for a message. The
    visitor leaves a Python `bool` or `int` for a literal and a Python tuple
    for a tuple value."""
    if isinstance(formula, z3.ExprRef):
        return str(formula.sort())
    if isinstance(formula, bool):
        return "Bool"
    if isinstance(formula, int):
        return "Int"
    if isinstance(formula, tuple):
        return "[" + ", ".join(_z3_sort_label(item) for item in formula) + "]"
    return type(formula).__name__


def _z3_check_expression_pair(  # pylint: disable=too-many-arguments,too-many-positional-arguments
    current_game_ast: frog_ast.Game,
    next_game_ast: frog_ast.Game,
    current_expr: frog_ast.Expression,
    next_expr: frog_ast.Expression,
    proof_let_types: visitors.NameTypeMap,
    proof_namespace: frog_ast.Namespace,
    kind: str,
) -> Optional[EquivalenceResult]:
    """Check that two FrogLang expressions are Z3-equivalent. Returns
    None on success, an EquivalenceResult(valid=False) on failure.
    Refuses (returns failure) if either expression contains a
    non-deterministic call -- callers MUST treat the resulting opaque-
    atom Z3 encoding as sound only for deterministic expressions
    (see Z3FormulaVisitor's SOUNDNESS comment).

    `kind` is a short label ("if-condition", "return") used in error
    messages.
    """
    if has_nondeterministic_call(
        current_expr, proof_namespace, proof_let_types
    ) or has_nondeterministic_call(next_expr, proof_namespace, proof_let_types):
        return EquivalenceResult(
            valid=False,
            failure_detail=(
                f"Z3 escape hatch refused: non-deterministic call in {kind}: "
                f"{current_expr} vs {next_expr}"
            ),
        )

    # The game's own declarations shadow a same-named proof let (F-361).
    first_formula = visitors.Z3FormulaVisitor(
        visitors.with_proof_let_types(
            visitors.GetTypeMapVisitor(current_expr).visit(current_game_ast),
            proof_let_types,
        ),
        opaque_func_call_fallback=True,
        proof_namespace=proof_namespace,
    ).visit(current_expr)
    next_formula = visitors.Z3FormulaVisitor(
        visitors.with_proof_let_types(
            visitors.GetTypeMapVisitor(next_expr).visit(next_game_ast),
            proof_let_types,
        ),
        opaque_func_call_fallback=True,
        proof_namespace=proof_namespace,
    ).visit(next_expr)
    if first_formula is None or next_formula is None:
        return EquivalenceResult(
            valid=False,
            failure_detail=(
                f"Could not convert {kind} to Z3 formula: "
                f"{current_expr} vs {next_expr}"
            ),
        )
    # Fail closed (F-365): the two sides can have Z3 sorts that do not
    # compare. The visitor interns a value it cannot model as an atom of the
    # uninterpreted `Opaque` sort, so a Bool comparison it cannot translate
    # (`0 == x + 1` over ModInt) faces a Bool literal on the other side, and
    # `==` raises instead of building a formula. Such a pair is not proved
    # equivalent, so the hop fails with the sorts named.
    try:
        difference = z3.Not(first_formula == next_formula)
    except (z3.Z3Exception, TypeError):
        return EquivalenceResult(
            valid=False,
            failure_detail=(
                f"Could not compare {kind} in Z3: sort mismatch "
                f"({_z3_sort_label(first_formula)} vs "
                f"{_z3_sort_label(next_formula)}): {current_expr} vs {next_expr}"
            ),
        )
    solver = z3.Solver()
    solver.set("timeout", 30000)
    solver.add(difference)
    if solver.check() != z3.unsat:
        return EquivalenceResult(
            valid=False,
            failure_detail=(
                f"Could not prove equivalence of {kind}: "
                f"{current_expr} vs {next_expr}"
            ),
        )
    return None


def _z3_residual_equivalence(
    current_game_ast: frog_ast.Game,
    next_game_ast: frog_ast.Game,
    proof_let_types: visitors.NameTypeMap,
    proof_namespace: frog_ast.Namespace,
) -> EquivalenceResult:
    """Check if two games differ only in if-conditions and/or return
    expressions, where each pair of differing expressions is
    propositionally equivalent under Z3 with FuncCall sub-expressions
    modelled as opaque atoms.

    Standalone version for use in worker processes (mirrored by
    ProofEngine._z3_residual_equivalence).
    """
    neutralized_current = _AllReturnsToTrueTransformer().transform(
        _AllTrueTransformer().transform(current_game_ast)
    )
    neutralized_next = _AllReturnsToTrueTransformer().transform(
        _AllTrueTransformer().transform(next_game_ast)
    )
    if neutralized_current != neutralized_next:
        return EquivalenceResult(
            valid=False,
            failure_detail=(
                "Games differ structurally (not just in if-conditions and returns)"
            ),
        )

    # Walk if-conditions and return statements in positional lockstep.
    #
    # SOUNDNESS (F-328/F-329): each game's statements are enumerated
    # independently, excluding only nodes already yielded from THAT game
    # and excluding them by object IDENTITY. An earlier version filtered
    # both games' searches through a single shared list with structural
    # `==` membership, so a game containing two structurally identical
    # returns (or ifs) had its second occurrence skipped; the walk
    # desynced, hit None, broke out, and fell through to valid=True with
    # a genuinely differing pair never Z3-checked. Positional pairing is
    # licensed by the neutralized-skeleton equality check above: the two
    # games have structurally identical statement skeletons, so the i-th
    # enumerated statement of each game occupies the same structural
    # position. Any residual mismatch (count or condition arity) is a
    # broken invariant and fails CLOSED.
    def _enumerate_lockstep(
        node_type: type[frog_ast.ASTNode],
    ) -> Optional[list[tuple[frog_ast.ASTNode, frog_ast.ASTNode]]]:
        """Enumerate all nodes of `node_type` from both games in visit
        order, paired positionally. Returns None on a count mismatch."""

        def collect(game: frog_ast.Game) -> list[frog_ast.ASTNode]:
            found: list[frog_ast.ASTNode] = []

            def search(node: frog_ast.ASTNode) -> bool:
                return isinstance(node, node_type) and all(
                    node is not seen for seen in found
                )

            while True:
                match = visitors.SearchVisitor[frog_ast.ASTNode](search).visit(game)
                if match is None:
                    return found
                found.append(match)

        current_nodes = collect(current_game_ast)
        next_nodes = collect(next_game_ast)
        if len(current_nodes) != len(next_nodes):
            return None
        return list(zip(current_nodes, next_nodes))

    if_pairs = _enumerate_lockstep(frog_ast.IfStatement)
    if if_pairs is None:
        return EquivalenceResult(
            valid=False,
            failure_detail=(
                "Z3 residual walk: if-statement count mismatch despite "
                "identical neutralized skeletons"
            ),
        )
    for if_current_node, if_next_node in if_pairs:
        assert isinstance(if_current_node, frog_ast.IfStatement)
        assert isinstance(if_next_node, frog_ast.IfStatement)
        if len(if_current_node.conditions) != len(if_next_node.conditions):
            return EquivalenceResult(
                valid=False,
                failure_detail=(
                    "Z3 residual walk: if-condition arity mismatch despite "
                    "identical neutralized skeletons"
                ),
            )
        for i, condition in enumerate(if_current_node.conditions):
            if condition == if_next_node.conditions[i]:
                continue
            failure = _z3_check_expression_pair(
                current_game_ast,
                next_game_ast,
                condition,
                if_next_node.conditions[i],
                proof_let_types,
                proof_namespace,
                "if-condition",
            )
            if failure is not None:
                return failure

    return_pairs = _enumerate_lockstep(frog_ast.ReturnStatement)
    if return_pairs is None:
        return EquivalenceResult(
            valid=False,
            failure_detail=(
                "Z3 residual walk: return-statement count mismatch despite "
                "identical neutralized skeletons"
            ),
        )
    for ret_current_node, ret_next_node in return_pairs:
        assert isinstance(ret_current_node, frog_ast.ReturnStatement)
        assert isinstance(ret_next_node, frog_ast.ReturnStatement)
        if ret_current_node.expression == ret_next_node.expression:
            continue
        failure = _z3_check_expression_pair(
            current_game_ast,
            next_game_ast,
            ret_current_node.expression,
            ret_next_node.expression,
            proof_let_types,
            proof_namespace,
            "return",
        )
        if failure is not None:
            return failure

    return EquivalenceResult(valid=True)


def serialize_diagnosis(
    diag: diagnostics.Diagnosis | None,
) -> dict[str, object] | None:
    """Serialize a Diagnosis to a JSON-compatible dict."""
    if diag is None:
        return None
    return {
        "summary": diag.summary,
        "explanations": [
            {
                "source_description": e.source_description,
                "reason": e.reason,
                "suggestion": e.suggestion,
                "engine_limitation": e.engine_limitation,
            }
            for e in diag.explanations
        ],
        "engine_limitations": diag.engine_limitations,
    }


def _build_equivalence_diff(current: frog_ast.Game, next_game: frog_ast.Game) -> str:
    """Build a human-readable diagnostic showing how two canonical games differ."""
    lines: list[str] = []

    # Compare fields
    if current.fields != next_game.fields:
        lines.append("Fields differ:")
        current_fields = [str(f) for f in current.fields]
        next_fields = [str(f) for f in next_game.fields]
        for diff_line in difflib.unified_diff(
            current_fields,
            next_fields,
            lineterm="",
            fromfile="current",
            tofile="next",
        ):
            lines.append(f"  {diff_line}")

    # Compare methods
    current_methods = {m.signature.name: m for m in current.methods}
    next_methods = {m.signature.name: m for m in next_game.methods}
    all_method_names = list(
        dict.fromkeys(list(current_methods.keys()) + list(next_methods.keys()))
    )

    differing: list[str] = []
    for name in all_method_names:
        if name not in current_methods:
            differing.append(name)
            lines.append(f"Method {name}: only in next game")
        elif name not in next_methods:
            differing.append(name)
            lines.append(f"Method {name}: only in current game")
        elif current_methods[name] != next_methods[name]:
            differing.append(name)

    if differing:
        lines.insert(0, f"Methods that differ: {', '.join(differing)}")

    # Show diff for each differing method present in both games
    for name in differing:
        if name in current_methods and name in next_methods:
            current_lines = str(current_methods[name]).splitlines()
            next_lines = str(next_methods[name]).splitlines()
            lines.append("")
            lines.append(f"--- {name} (current)")
            lines.append(f"+++ {name} (next)")
            for diff_line in difflib.unified_diff(
                current_lines,
                next_lines,
                lineterm="",
                fromfile=f"{name} (current)",
                tofile=f"{name} (next)",
                n=3,
            ):
                # Skip the --- and +++ lines since we already printed them
                if diff_line.startswith("---") or diff_line.startswith("+++"):
                    continue
                lines.append(f"  {diff_line}")

    if not lines:
        lines.append("Canonical forms differ but no specific method differences found")

    return "\n".join(lines)


def _print_failure_detail(detail: str) -> None:
    """Print failure diagnostic detail with indentation and dimmed color."""
    for line in detail.splitlines():
        if line.startswith("+") and not line.startswith("+++"):
            print(f"    {Fore.GREEN}{line}{Fore.RESET}")
        elif line.startswith("-") and not line.startswith("---"):
            print(f"    {Fore.RED}{line}{Fore.RESET}")
        elif line.startswith("@@"):
            print(f"    {Fore.CYAN}{line}{Fore.RESET}")
        else:
            print(f"    {line}")


class _AllTrueTransformer(visitors.Transformer):
    def transform_if_statement(
        self, stmt: frog_ast.IfStatement
    ) -> frog_ast.IfStatement:
        return frog_ast.IfStatement(
            [frog_ast.Boolean(True)] * len(stmt.conditions), stmt.blocks
        )


class _AllReturnsToTrueTransformer(visitors.Transformer):
    """Replaces every `return <expr>;` with `return True;`. Used by the Z3
    residual-equivalence escape hatch to compare two games for structural
    equality modulo their final return expressions, then check the
    expressions themselves under a Z3 formula encoding."""

    def transform_return_statement(
        self, _stmt: frog_ast.ReturnStatement
    ) -> frog_ast.ReturnStatement:
        return frog_ast.ReturnStatement(frog_ast.Boolean(True))


class Verbosity(IntEnum):
    """Verbosity levels for proof engine output."""

    QUIET = 0  # Default: summary table only
    NORMAL = 1  # Show intermediate games (step headers, game forms)
    VERBOSE = 2  # Show every transform applied


class ProofEngine:
    def __init__(  # pylint: disable=too-many-arguments,too-many-positional-arguments
        self,
        verbose: bool | Verbosity = False,
        no_diagnose: bool = False,
        skip_lemmas: bool = False,
        parallel: bool = True,
        skip_bound: bool = False,
        hop_cache: hop_cache_module.HopCache | None = None,
    ) -> None:
        # Verified-hop cache (opt-in; None = every hop is checked).
        self.hop_cache = hop_cache
        self.definition_namespace: frog_ast.Namespace = {}
        self.proof_namespace: frog_ast.Namespace = {}
        self.proof_let_types: visitors.NameTypeMap = visitors.NameTypeMap()
        self.subsets_pairs: list[tuple[frog_ast.Type, frog_ast.Type]] = []
        self.equality_pairs: set[tuple[str, str]] = set()

        if isinstance(verbose, bool):
            self.verbosity = Verbosity.VERBOSE if verbose else Verbosity.QUIET
        else:
            self.verbosity = verbose
        self.no_diagnose = no_diagnose
        self.skip_lemmas = skip_lemmas
        self.skip_bound = skip_bound
        # Allow disabling parallelism via env var (e.g. for sandboxed
        # environments that block ProcessPoolExecutor).
        if os.environ.get("PROOFFROG_SEQUENTIAL"):
            parallel = False
        self.parallel = parallel
        self.step_assumptions: list[ProcessedAssumption] = []
        self.hop_results: list[HopResult] = []
        self.advantage_bound: advantage.AdvantageBound | None = None
        # The bound before lemma bounds were inlined (None when identical).
        self.advantage_bound_raw: advantage.AdvantageBound | None = None
        # Bounds established by verified lemma proofs, keyed by the lemma's
        # notion key (str), for inlining into this proof's bound.
        self._lemma_bounds: dict[str, advantage.LemmaBound] = {}
        self.variables: dict[str, Symbol | frog_ast.Expression] = {}
        self.method_lookup: MethodLookup = {}
        self.max_calls: Optional[int] = None
        self.sampled_let_names: set[str] = set()
        # Sampled let: functions a primitive instantiation receives (see
        # :func:`_functions_held_by_primitives`).
        self.primitive_held_functions: dict[str, str] = {}
        self.requirements: list[frog_ast.StructuralRequirement] = []
        self._total_steps = 0
        self._current_step = 0
        # Event-theorem proofs: display labels for the engine-internal steps
        # (keyed by their default rendering) and the top-level hop number of
        # the terminal "flag unreachable" hop.
        self._display_overrides: dict[str, str] = {}
        self._event_terminal_hop: int | None = None
        # Events licensing `upto` hops, keyed by str(event.game).
        self._events_in_scope: dict[str, frog_ast.EventTheorem] = {}

    def add_definition(self, name: str, root: frog_ast.Root) -> None:
        self.definition_namespace[name] = root

    def _step_display(self, step: frog_ast.Step) -> str:
        """Format a step for display, omitting the adversary and semicolon."""
        if step.reduction:
            default = f"{step.challenger} compose {step.reduction}"
        else:
            default = str(step.challenger)
        return self._display_overrides.get(default, default)

    def _event_chain(
        self, proof_file: frog_ast.ProofFile, event: frog_ast.EventTheorem
    ) -> list[frog_ast.ProofStep]:
        """Rewrite an event theorem's games list into the flag-game chain.

        Pr[flag] in the pair side of the first step equals the advantage of
        the adversary that plays and then calls ``__reveal`` against that
        side's flag game (``Real`` reveals the flag, ``Ideal`` says false).
        The first step becomes the flag game's ``Real``; every helper
        (reduction or intermediate game) gets a ``__reveal`` returning its
        own ``Bool <flag>`` field, so equivalence hops preserve the joint
        distribution of transcript and flag and assumption hops charge the
        helper as usual. A terminal step repeats the last game with
        ``__reveal`` returning false: the hop into it holds exactly when the
        flag can no longer be raised there, and the sum of the hop losses
        then bounds Pr[flag] (Shoup 2004; Bellare-Rogaway 2006).
        """
        first = proof_file.steps[0]
        assert isinstance(first, frog_ast.Step)
        assert isinstance(first.challenger, frog_ast.ConcreteGame)
        pair = self.definition_namespace[event.game.name]
        assert isinstance(pair, frog_ast.GameFile)
        notion = event.notion()
        build = upto.strip if event.at_initialize else upto.flag_game
        self.definition_namespace[notion.name] = build(
            pair, first.challenger.which, event.flag, notion.name
        )
        for helper in proof_file.helpers:
            self.definition_namespace[helper.name] = upto.with_reveal(
                helper, frog_ast.Variable(event.flag)
            )
            self.definition_namespace[helper.name + upto.SILENCED] = upto.with_reveal(
                helper, frog_ast.Boolean(False)
            )

        steps: list[frog_ast.ProofStep] = list(proof_file.steps)
        real = frog_ast.Step(
            frog_ast.ConcreteGame(notion, "Real"), None, first.adversary
        )
        self._display_overrides[str(real.challenger)] = str(first.challenger)
        steps[0] = real

        last = next(s for s in reversed(steps) if isinstance(s, frog_ast.Step))
        last_display = self._step_display(last)
        terminal: frog_ast.Step
        if last.reduction is not None:
            silenced = frog_ast.ParameterizedGame(
                last.reduction.name + upto.SILENCED, list(last.reduction.args)
            )
            terminal = frog_ast.Step(last.challenger, silenced, last.adversary)
        elif isinstance(last.challenger, frog_ast.ParameterizedGame):
            terminal = frog_ast.Step(
                frog_ast.ParameterizedGame(
                    last.challenger.name + upto.SILENCED, list(last.challenger.args)
                ),
                None,
                last.adversary,
            )
        else:
            terminal = frog_ast.Step(
                frog_ast.ConcreteGame(notion, "Ideal"), None, last.adversary
            )
        default = (
            f"{terminal.challenger} compose {terminal.reduction}"
            if terminal.reduction
            else str(terminal.challenger)
        )
        self._display_overrides[default] = f"{last_display} with {event.flag} silenced"
        steps.append(terminal)
        self._event_terminal_hop = self._count_hops(steps)
        return steps

    @staticmethod
    def _count_hops(steps: list[frog_ast.ProofStep]) -> int:
        """Count the number of hops in a list of proof steps."""
        count = 0
        for i in range(len(steps) - 1):
            if isinstance(steps[i], frog_ast.StepAssumption):
                continue
            # Skip past any assumptions between this step and the next
            j = i + 1
            while j < len(steps) and isinstance(steps[j], frog_ast.StepAssumption):
                j += 1
            if j < len(steps):
                count += 1
                # If the next step is an induction, count its internal hops
                # plus the induction rollover
                next_step = steps[j]
                if isinstance(next_step, frog_ast.Induction):
                    count += ProofEngine._count_hops(next_step.steps)
                    count += 1  # induction rollover
        return count

    def set_up_proof_context(self, proof_file: frog_ast.ProofFile) -> None:
        """Populate engine state from a parsed proof file.

        Loads helper games, sampled-let names, `requires:` block,
        instantiates let-bindings into `proof_namespace`, records types,
        seeds `variables`/`max_calls`, builds the method lookup, and
        extracts subset relations. Shared by the prover and the
        diagnostic CLI/web commands so both see the same simplification
        context. Raises :class:`UnsupportedLetEntryError` for the first
        ``let:`` value that makes a non-deterministic call.
        """
        for game in proof_file.helpers:
            self.definition_namespace[game.name] = game

        # Ill-formed (ruling Q13): each use would make the call again. The
        # type checker refuses it too; set-up refuses it for every caller
        # that skips the type checker (`prove` and the step-inspection
        # commands alike), before building any state (F-389, F-395, F-400).
        refused = nondeterministic_let_values(
            proof_file.lets, proof_file.sampled_let_names, self.definition_namespace
        )
        if refused:
            assert refused[0].value is not None
            raise UnsupportedLetEntryError(refused[0].name, refused[0].value)

        # Here, we are substituting the lets with the parameters they are given
        self.sampled_let_names = proof_file.sampled_let_names
        self.requirements = list(proof_file.requirements)
        for let in proof_file.lets:
            self.proof_let_types.set(let.name, let.type)
            # Sampled lets (e.g. Function<D,R> H <- Function<D,R>) have no value
            if let.name in self.sampled_let_names:
                self.proof_namespace[let.name] = None
                continue
            # An entry such as `BitString<n> c = H(0b0);` (H a let: function)
            # calls a function, not a primitive or scheme: it is a value.
            if (
                isinstance(let.value, frog_ast.FuncCall)
                and isinstance(let.value.func, frog_ast.Variable)
                and let.value.func.name in self.definition_namespace
            ):
                definition = copy.deepcopy(
                    self.definition_namespace[let.value.func.name]
                )
                # Necessary because mypy doesn't allow for union types with typevar functions
                if isinstance(definition, frog_ast.Primitive):
                    self.proof_namespace[let.name] = instantiate(
                        definition,
                        let.value.args,
                        self.proof_namespace,
                        arg_types=self._argument_types(let.value.args),
                    )
                elif isinstance(definition, frog_ast.Scheme):
                    self.proof_namespace[let.name] = instantiate(
                        definition,
                        let.value.args,
                        self.proof_namespace,
                        arg_types=self._argument_types(let.value.args),
                    )
                else:
                    raise TypeError("Must instantiate either a Primitive or Scheme ")
            else:
                # A value, read as its expression at every use: exact, since
                # the check above leaves only values that make no
                # non-deterministic call (`c = H(0b0)`, F-389).
                self.proof_namespace[let.name] = copy.deepcopy(let.value)
                # For abstract primitive-typed lets (e.g. `TrapdoorTest T;`
                # with no initializer), bind the primitive itself into
                # proof_namespace[let.name] so that method-annotation
                # lookups on calls like `T.Eval(...)` resolve to the
                # primitive's method signatures.
                if let.value is None and isinstance(let.type, frog_ast.Variable):
                    defn = self.definition_namespace.get(let.type.name)
                    if isinstance(defn, (frog_ast.Primitive, frog_ast.Scheme)):
                        self.proof_namespace[let.name] = copy.deepcopy(defn)
                if isinstance(let.type, frog_ast.IntType):
                    if let.value is not None:
                        self.variables[let.name] = let.value
                    else:
                        sympy_symbol: Symbol = Symbol(let.name)  # type: ignore
                        self.variables[let.name] = sympy_symbol
        self.primitive_held_functions = _functions_held_by_primitives(
            proof_file.lets, self.sampled_let_names, self.definition_namespace
        )

        if proof_file.max_calls is not None:
            if isinstance(proof_file.max_calls, frog_ast.Integer):
                self.max_calls = proof_file.max_calls.num
            elif isinstance(proof_file.max_calls, frog_ast.Variable):
                val = self.variables.get(proof_file.max_calls.name)
                if isinstance(val, frog_ast.Integer):
                    self.max_calls = val.num

        self.get_method_lookup()
        self._extract_subsets_pairs(proof_file)

    def prove(self, proof_file: frog_ast.ProofFile, proof_path: str = "") -> None:
        try:
            self.set_up_proof_context(proof_file)
        except UnsupportedLetEntryError as e:
            print(Fore.RED + str(e) + Fore.RESET)
            print(
                Fore.RED
                + f"Proof Failed! (let: entry '{e.name}' is not supported)"
                + Fore.RESET
            )
            raise FailedProof(str(e)) from e

        theorem: frog_ast.ParameterizedGame
        steps: list[frog_ast.ProofStep]
        is_event = isinstance(proof_file.theorem, frog_ast.EventTheorem)
        if isinstance(proof_file.theorem, frog_ast.EventTheorem):
            steps = self._event_chain(proof_file, proof_file.theorem)
            theorem = proof_file.theorem.notion()
        else:
            steps = proof_file.steps
            theorem = proof_file.theorem

        first_step = steps[0]
        final_step = steps[-1]

        assert isinstance(first_step, frog_ast.Step)
        assert isinstance(final_step, frog_ast.Step)
        assert isinstance(first_step.challenger, frog_ast.ConcreteGame)
        assert isinstance(final_step.challenger, frog_ast.ConcreteGame)

        assert isinstance(first_step.challenger, frog_ast.ConcreteGame)
        assert isinstance(final_step.challenger, frog_ast.ConcreteGame)

        if first_step.challenger.game != theorem:
            print(
                Fore.RED
                + "Proof must start with a game matching the theorem's security game"
            )
            print(Fore.RED + f"  Theorem expects: {proof_file.theorem}")
            print(
                Fore.RED
                + f"  First step uses: {first_step.challenger.game}"
                + Fore.RESET
            )

        # Process lemmas: verify each lemma proof and add its theorem as an assumption
        effective_assumptions = [frog_ast.notion_key(a) for a in proof_file.assumptions]
        lemma_games: set[str] = set()
        for lemma in proof_file.lemmas:
            if self.skip_lemmas:
                print(
                    f"{Fore.CYAN}Lemma: {lemma.game} "
                    f"by '{lemma.proof_path}' ... skipped{Fore.RESET}\n"
                )
                effective_assumptions.append(frog_ast.notion_key(lemma.game))
                lemma_games.add(str(frog_ast.notion_key(lemma.game)))
                continue

            lemma_path = os.path.join(os.path.dirname(proof_path), lemma.proof_path)
            print(f"Lemma: {lemma.game} by '{lemma.proof_path}'")
            try:
                lemma_file, lemma_engine = _verify_proof_file_with_engine(
                    lemma_path,
                    verbosity=self.verbosity,
                    no_diagnose=True,
                    skip_lemmas=self.skip_lemmas,
                    hop_cache=self.hop_cache,
                )
                print(f"{Fore.GREEN}Lemma verified.{Fore.RESET}\n")
            except (FailedProof, Exception) as e:
                print(f"{Fore.RED}Lemma FAILED: {e}{Fore.RESET}")
                raise FailedProof(f"Lemma {lemma.game} failed verification") from e
            match = _lemma_mismatch(
                lemma_file,
                lemma_path,
                lemma,
                proof_file,
                proof_path,
                self.proof_namespace,
            )
            if isinstance(match, str):
                print(f"{Fore.RED}{match}{Fore.RESET}")
                print(f"{Fore.RED}Proof Failed! (lemma {lemma.game}){Fore.RESET}")
                raise FailedProof(match)
            if lemma_engine.advantage_bound is not None:
                self._lemma_bounds[str(frog_ast.notion_key(lemma.game))] = (
                    advantage.LemmaBound(
                        theorem=frog_ast.notion_key(lemma_file.theorem),
                        bound=lemma_engine.advantage_bound,
                        lets=list(lemma_file.lets),
                        name_map=match.name_map,
                    )
                )

            effective_assumptions.append(frog_ast.notion_key(lemma.game))
            lemma_games.add(str(frog_ast.notion_key(lemma.game)))

        self._register_events_in_scope(proof_file)
        print(f"Theorem: {proof_file.theorem}\n")

        self.hop_results = []
        self._total_steps = self._count_hops(steps)
        self._current_step = 0
        self.prove_steps(
            steps,
            effective_assumptions,
            lemma_games=lemma_games if lemma_games else None,
        )

        print()
        self._print_summary_table()
        cached_hops = sum(1 for r in self.hop_results if r.cached)
        if cached_hops:
            print(
                f"\n  {cached_hops} equivalence hop(s) not re-checked: verified by "
                "this engine in an earlier run (--no-cache re-checks them)."
            )
        print()

        # Level 2: Print full diagnostics for failed hops
        if not self.no_diagnose:
            self._print_diagnostics()

        failed_steps = [r for r in self.hop_results if not r.valid]
        if failed_steps:
            step_nums = ", ".join(str(r.step_num) for r in failed_steps)
            print(
                Fore.RED
                + f"Proof Failed! ({len(failed_steps)} step(s) failed: {step_nums})"
                + Fore.RESET
            )
            raise FailedProof()

        # An event theorem's chain is complete once every hop, including the
        # terminal "flag unreachable" hop, has passed.
        if is_event or (
            first_step.challenger.game == final_step.challenger.game
            and first_step.challenger.which != final_step.challenger.which
            and first_step.adversary == final_step.adversary
        ):
            self.advantage_bound = advantage.synthesize_from_hop_results(
                self.hop_results,
                definition_lookup=self.definition_namespace,
                max_calls=proof_file.max_calls,
                lemma_bounds=self._lemma_bounds or None,
            )
            if self._lemma_bounds:
                raw = advantage.synthesize_from_hop_results(
                    self.hop_results,
                    definition_lookup=self.definition_namespace,
                    max_calls=proof_file.max_calls,
                )
                if raw.render() != self.advantage_bound.render():
                    self.advantage_bound_raw = raw
            self._print_advantage_bound(theorem)
            if not self._check_claimed_bound(proof_file):
                raise FailedProof()
            print(Fore.GREEN + "Proof Succeeded!" + Fore.RESET)
            return

        reasons: list[str] = []
        if first_step.challenger.game != final_step.challenger.game:
            reasons.append(
                f"first and last steps use different games "
                f"({first_step.challenger.game} vs {final_step.challenger.game})"
            )
        elif first_step.challenger.which == final_step.challenger.which:
            reasons.append(
                f"first and last steps use the same side "
                f"({first_step.challenger.which})"
            )
        if first_step.adversary != final_step.adversary:
            reasons.append(
                f"first and last steps use different adversaries "
                f"({first_step.adversary} vs {final_step.adversary})"
            )
        reason_str = "; ".join(reasons) if reasons else "unknown reason"
        print(
            Fore.RED
            + "Proof Failed! Individual hops verified, but the proof is "
            + f"incomplete: {reason_str}"
            + Fore.RESET
        )
        raise FailedProof()

    def _print_step_status(self, hop_desc: str, result: str, color: str) -> None:
        """Print a single-line step status."""
        width = len(str(self._total_steps))
        step_str = f"Step {self._current_step:>{width}}/{self._total_steps}"
        prefix = f"  {step_str}  "
        suffix = f" ... {color}{result}{Fore.RESET}"
        line = f"{prefix}{hop_desc}{suffix}"
        terminal_width = shutil.get_terminal_size().columns
        if len(prefix) + len(hop_desc) + len(f" ... {result}") > terminal_width:
            indent = " " * len(prefix)
            hop_desc = hop_desc.replace(" -> ", f"\n{indent}-> ")
            print(f"{prefix}{hop_desc}{suffix}")
        else:
            print(line)

    def _print_summary_table(self) -> None:
        """Print a summary table of all hop results."""
        # Filter to top-level steps only
        results = [r for r in self.hop_results if r.depth == 0]
        if not results:
            return

        # Compute column widths
        step_width = max(len(str(r.step_num)) for r in results)
        step_width = max(step_width, 4)  # minimum "Step" header width

        hop_descs: list[str] = []
        for r in results:
            hop_descs.append(f"{r.current_desc} -> {r.next_desc}")

        type_labels: list[str] = []
        for r in results:
            if r.kind == "by_assumption":
                type_labels.append("assumption")
            elif r.kind == "by_lemma":
                type_labels.append("lemma")
            elif r.kind == "by_upto":
                type_labels.append("upto")
            elif r.kind == "induction_rollover":
                type_labels.append("rollover")
            elif r.step_num == self._event_terminal_hop:
                type_labels.append("flag unreachable")
            else:
                type_labels.append("equivalence")
        type_width = max(len(t) for t in type_labels)
        type_width = max(type_width, 4)  # minimum "Type" header width

        result_width = 6  # "Result" header width

        # Determine hop column width, capping to fit terminal
        terminal_width = shutil.get_terminal_size().columns
        fixed_width = 2 + step_width + 2 + 2 + type_width + 2 + result_width
        max_hop_width = max(terminal_width - fixed_width, 20)
        full_hop_width = max(len(d) for d in hop_descs)
        full_hop_width = max(full_hop_width, 3)  # minimum "Hop" header width
        needs_wrap = full_hop_width > max_hop_width
        if needs_wrap:
            # Use the max width of just the first part (before ->)
            first_parts = [d.split(" -> ", 1)[0] for d in hop_descs]
            hop_width = max(len(p) for p in first_parts)
            hop_width = max(hop_width, 3)
        else:
            hop_width = full_hop_width

        # Print table
        header = (
            f"  {'Step':>{step_width}}  "
            f"{'Hop':<{hop_width}}  "
            f"{'Type':<{type_width}}  "
            f"{'Result':<{result_width}}"
        )
        separator = (
            f"  {'-' * step_width}  "
            f"{'-' * hop_width}  "
            f"{'-' * type_width}  "
            f"{'-' * result_width}"
        )

        print(header)
        print(separator)

        hop_indent = " " * (2 + step_width + 2)
        for r, hop_desc, type_label in zip(results, hop_descs, type_labels):
            if r.kind == "by_assumption":
                result_str = Fore.CYAN + "assume" + Fore.RESET
            elif r.kind == "by_lemma":
                result_str = Fore.CYAN + "lemma" + Fore.RESET
            elif r.kind == "by_upto" and r.valid:
                result_str = Fore.CYAN + "upto" + Fore.RESET
            elif r.valid:
                result_str = Fore.GREEN + ("cached" if r.cached else "ok") + Fore.RESET
            else:
                result_str = Fore.RED + "FAILED" + Fore.RESET

            if needs_wrap and len(hop_desc) > hop_width:
                # Split at " -> " and put continuation on next line
                parts = hop_desc.split(" -> ", 1)
                first_line = parts[0]
                print(
                    f"  {r.step_num:>{step_width}}  "
                    f"{first_line:<{hop_width}}  "
                    f"{type_label:<{type_width}}  "
                    f"{result_str}"
                )
                if len(parts) > 1:
                    print(f"{hop_indent}-> {parts[1]}")
            else:
                print(
                    f"  {r.step_num:>{step_width}}  "
                    f"{hop_desc:<{hop_width}}  "
                    f"{type_label:<{type_width}}  "
                    f"{result_str}"
                )

    def _print_advantage_bound(self, theorem: frog_ast.ParameterizedGame) -> None:
        """Print the synthesized advantage bound for a successful proof.

        The left side is the theorem's own distinguishing advantage against
        the adversary ``A``; the right side is the triangle-inequality sum of
        per-hop losses. An inductive (currently unsupported) proof prints an
        explanatory note instead of a bound.
        """
        bound = self.advantage_bound
        if bound is None:
            return
        lhs = (
            f"Pr[{upto.pretty_notion(theorem)}](A)"
            if upto.is_event_notion(theorem)
            else f"Adv^{theorem}(A)"
        )
        if not bound.supported:
            print(f"Advantage bound: {lhs} <= (not synthesized: {bound.note})")
            return
        print(f"Advantage bound: {lhs} <= {bound.render()}")
        if self.advantage_bound_raw is not None:
            print(
                f"  (before inlining lemma bounds: {self.advantage_bound_raw.render()})"
            )
        for note in bound.notes:
            print(f"  note: {note}")

    def _check_claimed_bound(self, proof_file: frog_ast.ProofFile) -> bool:
        """Check the proof's claimed ``bound:`` against the synthesized bound.

        Returns False (failing the proof) only when the claim is provably
        smaller than the synthesized bound and ``--skip-bound`` was not passed;
        an undecided comparison prints a warning but does not fail. A proof with
        no ``bound:`` clause, or no synthesized bound, always returns True.
        """
        claim = proof_file.claimed_bound
        if claim is None or self.advantage_bound is None:
            return True
        result = advantage.check_claimed_bound(claim.bound, self.advantage_bound)
        if result.status != "verified" and self.advantage_bound_raw is not None:
            # A claim may name a lemma's own term (the form before inlining);
            # it is a valid bound if it bounds either form.
            raw_result = advantage.check_claimed_bound(
                claim.bound, self.advantage_bound_raw
            )
            if raw_result.status == "verified" or (
                raw_result.status == "undecided" and result.status == "not_verified"
            ):
                result = raw_result
        if result.status == "verified":
            print(Fore.GREEN + f"Claimed bound verified: {result.detail}." + Fore.RESET)
            return True
        if result.status == "undecided":
            print(Fore.YELLOW + f"Claimed bound: {result.detail}." + Fore.RESET)
            return True
        # not_verified
        witness = ", ".join(f"{k} = {v}" for k, v in sorted(result.witness.items()))
        print(
            Fore.RED
            + f"Claimed bound NOT verified: {result.detail}"
            + (f" (e.g. at {witness})" if witness else "")
            + Fore.RESET
        )
        if self.skip_bound:
            print(Fore.YELLOW + "  (continuing anyway: --skip-bound)" + Fore.RESET)
            return True
        return False

    def _print_failure_inline(self, equiv_result: EquivalenceResult) -> None:
        """Print Level 1 inline summary and Level 3 verbose detail for a failure."""
        if equiv_result.diagnosis is not None:
            diag = equiv_result.diagnosis
            indent = "  " + " " * (len(str(self._total_steps)) * 2 + 9)
            print(f"{indent}{Fore.YELLOW}{diag.summary}{Fore.RESET}")
        if self.verbosity >= Verbosity.VERBOSE and equiv_result.failure_detail:
            _print_failure_detail(equiv_result.failure_detail)
        if self.verbosity >= Verbosity.VERBOSE and equiv_result.diagnosis is not None:
            diag = equiv_result.diagnosis
            if diag.explanations:
                print("    Near-misses:")
                for expl in diag.explanations:
                    print(f"      - {expl.reason}")

    def _print_diagnostics(self) -> None:
        """Print Level 2 diagnostic output for failed hops."""
        # A failed hop without a diagnosis is an `upto` hop whose side
        # condition fails, or a hop with a game that was not resolved
        # (F-404); its failure detail says why.
        failed = [
            r
            for r in self.hop_results
            if not r.valid and (r.diagnosis is not None or r.failure_detail)
        ]
        if not failed:
            return

        for result in failed:
            if result.diagnosis is None:
                print()
                print(
                    f"  {Fore.RED}Step {result.step_num} failed:{Fore.RESET} "
                    f"{result.current_desc} -> {result.next_desc}"
                )
                print(f"    {result.failure_detail}")
                continue
            diag = result.diagnosis
            print()
            print(
                f"  {Fore.RED}Step {result.step_num} failed:{Fore.RESET} "
                f"{result.current_desc} -> {result.next_desc}"
            )

            for expl in diag.explanations:
                print()
                print(f"    {expl.source_description}:")
                print(f"    {Fore.YELLOW}Possible cause:{Fore.RESET} {expl.reason}")
                if expl.suggestion:
                    print(f"    {Fore.CYAN}Possible fix:{Fore.RESET} {expl.suggestion}")

            for limitation in diag.engine_limitations:
                print()
                print(
                    f"    {Fore.MAGENTA}Possible engine limitation:{Fore.RESET} "
                    f"{limitation}"
                )

    @dataclasses.dataclass
    class _PreparedHop:
        """A hop prepared for verification (either assumption-based or equivalence)."""

        step_num: int
        current_desc: str
        next_desc: str
        # For assumption/lemma hops:
        kind: str = ""  # "by_assumption", "by_lemma", or "" for equivalence
        # For assumption/lemma hops, advantage-bound bookkeeping:
        justification: frog_ast.ParameterizedGame | None = None
        reduction: frog_ast.ParameterizedGame | None = None
        direction: tuple[str, str] | None = None
        # For equivalence hops:
        current_game_ast: frog_ast.Game | None = None
        next_game_ast: frog_ast.Game | None = None
        step_assumptions: list[ProcessedAssumption] = dataclasses.field(
            default_factory=list
        )
        # For induction entry hops, the original step index:
        induction_step_index: int | None = None
        # For `upto` hops: why the side condition failed ("" when it holds).
        failure: str = ""
        # For equivalence hops over a side flip of a flagged pair: a hint
        # naming the event routes that would license the hop.
        hint: str = ""

    def _prepare_hops(
        self,
        steps: list[frog_ast.ProofStep],
        assumed_indistinguishable: list[frog_ast.ParameterizedGame],
        _depth: int = 0,
        lemma_games: set[str] | None = None,
    ) -> list[_PreparedHop]:
        """Walk steps and prepare all hops for verification without running them.

        Returns a list of _PreparedHop in order. Inductions are flagged
        via induction_step_index so the caller can handle them.
        """
        prepared: list[ProofEngine._PreparedHop] = []
        step_num = 0

        for i in range(0, len(steps) - 1):
            hop_assumptions: list[frog_ast.StepAssumption] = []
            if isinstance(steps[i], frog_ast.StepAssumption):
                continue

            step_num += 1
            current_step = steps[i]
            i += 1
            assumption = steps[i]
            while isinstance(assumption, frog_ast.StepAssumption):
                hop_assumptions.append(assumption)
                i += 1
                if i >= len(steps):
                    return prepared
                assumption = steps[i]

            next_step = steps[i]

            if isinstance(current_step, frog_ast.Step) and isinstance(
                next_step, frog_ast.Step
            ):
                justification = self._is_by_indistinguishability(
                    current_step, next_step, assumed_indistinguishable
                )
                if justification is not None:
                    is_lemma = (
                        lemma_games is not None
                        and isinstance(current_step.challenger, frog_ast.ConcreteGame)
                        and str(current_step.challenger.game) in lemma_games
                    )
                    direction: tuple[str, str] | None = None
                    if isinstance(
                        current_step.challenger, frog_ast.ConcreteGame
                    ) and isinstance(next_step.challenger, frog_ast.ConcreteGame):
                        direction = (
                            current_step.challenger.which,
                            next_step.challenger.which,
                        )
                    prepared.append(
                        ProofEngine._PreparedHop(
                            step_num=step_num,
                            current_desc=self._step_display(current_step),
                            next_desc=self._step_display(next_step),
                            kind="by_lemma" if is_lemma else "by_assumption",
                            justification=justification,
                            reduction=current_step.reduction,
                            direction=direction,
                        )
                    )
                    continue
                event, failure = self._is_by_upto(current_step, next_step)
                if event is not None:
                    assert isinstance(current_step.challenger, frog_ast.ConcreteGame)
                    assert isinstance(next_step.challenger, frog_ast.ConcreteGame)
                    prepared.append(
                        ProofEngine._PreparedHop(
                            step_num=step_num,
                            current_desc=self._step_display(current_step),
                            next_desc=self._step_display(next_step),
                            kind="by_upto",
                            justification=event.notion(),
                            reduction=current_step.reduction,
                            direction=(
                                current_step.challenger.which,
                                next_step.challenger.which,
                            ),
                            failure=failure,
                        )
                    )
                    continue
            elif isinstance(current_step, frog_ast.Step) and isinstance(
                next_step, frog_ast.Induction
            ):
                first_inductive_step = next_step.steps[0]
                assert isinstance(first_inductive_step, frog_ast.Step)
                ast_map = frog_ast.ASTMap[frog_ast.ASTNode](identity=False)
                ast_map.set(frog_ast.Variable(next_step.name), next_step.start)
                first_inductive_step = visitors.SubstitutionTransformer(
                    ast_map
                ).transform(first_inductive_step)
                next_step = first_inductive_step
            elif isinstance(current_step, frog_ast.Induction) and isinstance(
                next_step, frog_ast.Step
            ):
                last_inductive_step = next(
                    step
                    for step in current_step.steps[::-1]
                    if isinstance(step, frog_ast.Step)
                )
                assert isinstance(last_inductive_step, frog_ast.Step)
                ast_map = frog_ast.ASTMap(identity=False)
                ast_map.set(frog_ast.Variable(current_step.name), current_step.end)
                last_inductive_step = visitors.SubstitutionTransformer(
                    ast_map
                ).transform(last_inductive_step)
                current_step = last_inductive_step

            assert isinstance(current_step, frog_ast.Step)
            assert isinstance(next_step, frog_ast.Step)

            induction_step_index = (
                i if isinstance(steps[i], frog_ast.Induction) else None
            )
            resolved = self._resolve_hop_games(current_step, next_step)
            if isinstance(resolved, str):
                prepared.append(
                    ProofEngine._PreparedHop(
                        step_num=step_num,
                        current_desc=self._step_display(current_step),
                        next_desc=self._step_display(next_step),
                        induction_step_index=induction_step_index,
                        failure=resolved,
                    )
                )
                continue
            current_game_ast, next_game_ast = resolved

            self.set_up_assumptions(hop_assumptions, current_step, next_step)

            prepared.append(
                ProofEngine._PreparedHop(
                    step_num=step_num,
                    current_desc=self._step_display(current_step),
                    next_desc=self._step_display(next_step),
                    current_game_ast=current_game_ast,
                    next_game_ast=next_game_ast,
                    step_assumptions=list(self.step_assumptions),
                    induction_step_index=induction_step_index,
                    hint=self._upto_hint(current_step, next_step),
                )
            )
        return prepared

    def _resolve_hop_games(
        self, current_step: frog_ast.Step, next_step: frog_ast.Step
    ) -> tuple[frog_ast.Game, frog_ast.Game] | str:
        """The two games of an equivalence hop, or, when one of them could
        not be resolved (F-404), why not: the hop then fails."""
        games: list[frog_ast.Game] = []
        for step in (current_step, next_step):
            try:
                games.append(self._get_game_ast(step.challenger, step.reduction))
            except (UnresolvedGameError, visitors.InliningError) as e:
                return f"{self._step_display(step)}: {e}"
        return games[0], games[1]

    def _register_events_in_scope(self, proof_file: frog_ast.ProofFile) -> None:
        """Record the assumed/lemma events and register their flag games.

        The flag game is registered under the event's synthetic name so bound
        synthesis can resolve a clause declared on the pair (Tier 2).
        """
        self._events_in_scope = {}
        notions: list[frog_ast.Notion] = [
            *proof_file.assumptions,
            *(lemma.game for lemma in proof_file.lemmas),
        ]
        for notion in notions:
            if not isinstance(notion, frog_ast.EventTheorem):
                continue
            self._events_in_scope[str(notion.game)] = notion
            pair = self.definition_namespace.get(notion.game.name)
            key = notion.notion().name
            if isinstance(pair, frog_ast.GameFile) and key not in (
                self.definition_namespace
            ):
                self.definition_namespace[key] = upto.flag_game(
                    pair, pair.games[0].name, notion.flag, key
                )

    def _is_by_upto(
        self, current_step: frog_ast.Step, next_step: frog_ast.Step
    ) -> tuple[frog_ast.EventTheorem | None, str]:
        """An `upto` hop: a side flip over a pair whose event is in scope.

        Returns the licensing event (None if the hop is not of this kind) and
        a failure message when the pair is not identical until the event's
        flag (or, for `at Initialize`, the extra conditions fail); "" when
        the hop is licensed.
        """
        flip = advantage.side_flip_game(current_step, next_step)
        if flip is None or current_step.adversary != next_step.adversary:
            return None, ""
        event = self._events_in_scope.get(str(flip))
        if event is None:
            return None, ""
        pair = self.definition_namespace.get(event.game.name)
        if not isinstance(pair, frog_ast.GameFile):
            return event, f"{event.game.name} is not a game pair"
        err = upto.identical_until_bad(pair, event.flag)
        if err is not None:
            return event, (
                f"{event.game.name} is not identical until {event.flag}: {err}"
            )
        if event.at_initialize:
            for game in pair.games:
                if not upto.raised_only_in_initialize(game, event.flag):
                    return event, (
                        f"{game.name} raises {event.flag} outside Initialize"
                    )
                if game.get_method("Initialize").signature.parameters:
                    return event, f"{game.name}.Initialize takes parameters"
            if current_step.reduction is not None:
                red = self.definition_namespace.get(current_step.reduction.name)
                if isinstance(red, frog_ast.Reduction):
                    message = upto.check_challenger_init_placement(red)
                    if message is not None:
                        return event, message
        return event, ""

    def _upto_hint(self, current_step: frog_ast.Step, next_step: frog_ast.Step) -> str:
        """A hint for a side flip over a non-assumed pair with a Bool field."""
        flip = advantage.side_flip_game(current_step, next_step)
        if flip is None:
            return ""
        pair = self.definition_namespace.get(flip.name)
        if not isinstance(pair, frog_ast.GameFile):
            return ""
        left, right = pair.games
        flags = [
            f.name
            for f in left.fields
            if isinstance(f.type, frog_ast.BoolType)
            and any(
                g.name == f.name and isinstance(g.type, frog_ast.BoolType)
                for g in right.fields
            )
        ]
        if not flags:
            return ""
        flag = flags[0]
        return (
            f"{flip} looks like an identical-until-{flag} pair; to hop over it,"
            f" put \"lemma: event {flag} of {flip} by '<proof>';\" or"
            f' "assume: event {flag} of {flip};" in scope'
        )

    def _make_task(self, hop: _PreparedHop) -> _EquivalenceTask:
        """Build an _EquivalenceTask from a prepared hop."""
        assert hop.current_game_ast is not None
        assert hop.next_game_ast is not None
        return _EquivalenceTask(
            current_game_ast=hop.current_game_ast,
            next_game_ast=hop.next_game_ast,
            step_assumptions=hop.step_assumptions,
            ctx=self._build_context(),
            verbosity=self.verbosity,
            no_diagnose=self.no_diagnose,
            proof_let_types=self.proof_let_types,
            report_fingerprint=self.hop_cache is not None,
        )

    def _report_hop(
        self,
        hop: _PreparedHop,
        equiv_result: EquivalenceResult,
        depth: int,
    ) -> None:
        """Print status and append to hop_results for an equivalence hop."""
        self._current_step += 1
        hop_desc = f"{hop.current_desc} -> {hop.next_desc}"
        if self.verbosity >= Verbosity.NORMAL:
            print(f"===STEP {hop.step_num}===")
            print(f"Current: {hop.current_desc}")
            print(f"Hop To: {hop.next_desc}\n")
        if equiv_result.valid:
            self._print_step_status(
                hop_desc, "ok (cached)" if equiv_result.cached else "ok", Fore.GREEN
            )
        elif hop.failure:  # a game was not resolved (F-404)
            self._print_step_status(hop_desc, "FAILED", Fore.RED)
            print(f"    {Fore.YELLOW}{hop.failure}{Fore.RESET}")
        else:
            self._print_step_status(hop_desc, "FAILED", Fore.RED)
            self._print_failure_inline(equiv_result)
            if hop.hint:
                print(f"    {Fore.CYAN}Hint:{Fore.RESET} {hop.hint}")
        self.hop_results.append(
            HopResult(
                step_num=hop.step_num,
                valid=equiv_result.valid,
                kind="equivalent",
                depth=depth,
                current_desc=hop.current_desc,
                next_desc=hop.next_desc,
                failure_detail=equiv_result.failure_detail,
                diagnosis=equiv_result.diagnosis,
                cached=equiv_result.cached,
            )
        )

    def _report_assumption_hop(
        self,
        hop: _PreparedHop,
        depth: int,
    ) -> None:
        """Print status and append to hop_results for an assumption/lemma hop."""
        self._current_step += 1
        hop_label = {
            "by_lemma": "by lemma",
            "by_upto": "up to bad",
        }.get(hop.kind, "by assumption")
        if self.verbosity >= Verbosity.NORMAL:
            print(f"===STEP {hop.step_num}===")
            print(f"Current: {hop.current_desc}")
            print(f"Hop To: {hop.next_desc}\n")
            print(f"Valid {hop_label}" if not hop.failure else hop.failure)
        hop_desc = f"{hop.current_desc} -> {hop.next_desc}"
        if hop.failure:
            self._print_step_status(hop_desc, f"FAILED ({hop_label})", Fore.RED)
            print(f"    {Fore.YELLOW}{hop.failure}{Fore.RESET}")
        else:
            self._print_step_status(hop_desc, hop_label, Fore.CYAN)
        self.hop_results.append(
            HopResult(
                step_num=hop.step_num,
                valid=not hop.failure,
                failure_detail=hop.failure,
                kind=hop.kind,
                depth=depth,
                current_desc=hop.current_desc,
                next_desc=hop.next_desc,
                justification=hop.justification,
                reduction=hop.reduction,
                direction=hop.direction,
            )
        )

    def prove_steps(
        self,
        steps: list[frog_ast.ProofStep],
        assumed_indistinguishable: list[frog_ast.ParameterizedGame],
        _depth: int = 0,
        lemma_games: set[str] | None = None,
    ) -> None:
        prepared = self._prepare_hops(
            steps, assumed_indistinguishable, _depth, lemma_games
        )

        has_induction = any(h.induction_step_index is not None for h in prepared)
        use_parallel = (
            self.parallel
            and not has_induction
            and _depth == 0
            and sum(1 for h in prepared if not h.kind) >= 4
        )

        if use_parallel:
            self._prove_steps_parallel(prepared, _depth)
        else:
            self._prove_steps_sequential(
                prepared, steps, assumed_indistinguishable, _depth, lemma_games
            )

    def _prove_steps_parallel(
        self,
        prepared: list[_PreparedHop],
        _depth: int,
    ) -> None:
        """Dispatch equivalence checks to a process pool."""
        # Collect equivalence tasks for parallel dispatch
        equiv_indices: list[int] = []
        tasks: list[_EquivalenceTask] = []
        results: dict[int, EquivalenceResult] = {}
        cache_keys: dict[int, str | None] = {}
        for idx, hop in enumerate(prepared):
            if not hop.kind and hop.failure:  # a game was not resolved
                results[idx] = EquivalenceResult(
                    valid=False, failure_detail=hop.failure
                )
            elif not hop.kind:  # equivalence hop
                task = self._make_task(hop)
                # The worker reads `task.proof_let_types` as well as the
                # context's copy; the key covers only the latter, so a task
                # where they are not the same object is never cached.
                cache_keys[idx] = (
                    self._hop_cache_key(
                        task.ctx,
                        task.current_game_ast,
                        task.next_game_ast,
                        task.step_assumptions,
                    )
                    if task.proof_let_types is task.ctx.proof_let_types
                    else None
                )
                if self._hop_cache_hit(cache_keys[idx]):
                    results[idx] = EquivalenceResult(valid=True, cached=True)
                    continue
                equiv_indices.append(idx)
                tasks.append(task)

        total = len(tasks)
        if total < 4:
            # Too few uncached hops left to be worth a process pool.
            for idx, task in zip(equiv_indices, tasks):
                results[idx] = _check_equivalent_worker(task)
        else:
            results.update(self._run_tasks_in_pool(equiv_indices, tasks))
        if self.hop_cache is not None:
            for idx in equiv_indices:
                if results[idx].valid:
                    self.hop_cache.add(
                        cache_keys[idx], verified_by=results[idx].engine_fingerprint
                    )

        # Report all hops in order, printing captured verbose output
        for idx, hop in enumerate(prepared):
            if hop.kind:
                self._report_assumption_hop(hop, _depth)
            else:
                result = results[idx]
                if result.verbose_output:
                    sys.stdout.write(result.verbose_output)
                self._report_hop(hop, result, _depth)

    def _run_tasks_in_pool(
        self, equiv_indices: list[int], tasks: list[_EquivalenceTask]
    ) -> dict[int, EquivalenceResult]:
        """Run equivalence checks in a process pool, with a progress bar."""
        total = len(tasks)
        results: dict[int, EquivalenceResult] = {}
        with ProcessPoolExecutor() as executor:
            future_to_idx: dict[Future[EquivalenceResult], int] = {}
            for idx, task in zip(equiv_indices, tasks):
                future_to_idx[executor.submit(_check_equivalent_worker, task)] = idx

            done_count = 0
            is_tty = sys.stderr.isatty()
            if is_tty:
                self._print_progress_bar(done_count, total)
            for future in as_completed(future_to_idx):
                idx = future_to_idx[future]
                results[idx] = future.result()
                done_count += 1
                if is_tty:
                    self._print_progress_bar(done_count, total)
            if is_tty:
                # Clear the progress bar line
                sys.stderr.write("\r" + " " * shutil.get_terminal_size().columns + "\r")
                sys.stderr.flush()
        return results

    @staticmethod
    def _print_progress_bar(done: int, total: int) -> None:
        """Print a progress bar to stderr."""
        terminal_width = shutil.get_terminal_size().columns
        pct = done / total if total > 0 else 1.0
        label = f"  Checking {done}/{total} "
        # Reserve space for label + [] + percentage
        suffix = f" {pct:>4.0%}"
        bar_width = terminal_width - len(label) - len(suffix) - 2  # 2 for []
        bar_width = max(bar_width, 10)
        filled = int(bar_width * pct)
        progress = "\u2588" * filled + "\u2591" * (bar_width - filled)
        sys.stderr.write(f"\r{label}[{progress}]{suffix}")
        sys.stderr.flush()

    def _prove_steps_sequential(
        self,
        prepared: list[_PreparedHop],
        steps: list[frog_ast.ProofStep],
        assumed_indistinguishable: list[frog_ast.ParameterizedGame],
        _depth: int,
        lemma_games: set[str] | None,
    ) -> None:
        """Process hops sequentially (original behavior)."""
        for hop in prepared:
            if hop.kind:
                self._report_assumption_hop(hop, _depth)
                continue

            self.step_assumptions = hop.step_assumptions
            if hop.failure:
                equiv_result = EquivalenceResult(
                    valid=False, failure_detail=hop.failure
                )
            else:
                equiv_result = self._check_equivalent_cached(
                    hop.current_game_ast, hop.next_game_ast  # type: ignore[arg-type]
                )
            self._report_hop(hop, equiv_result, _depth)

            if hop.induction_step_index is not None:
                the_induction = steps[hop.induction_step_index]
                assert isinstance(the_induction, frog_ast.Induction)
                self.proof_let_types.set(the_induction.name, frog_ast.IntType())
                self.prove_steps(
                    the_induction.steps,
                    assumed_indistinguishable,
                    _depth=_depth + 1,
                    lemma_games=lemma_games,
                )
                # Check induction roll over
                first_step = the_induction.steps[0]
                assert isinstance(first_step, frog_ast.Step)
                rollover_assumptions: list[frog_ast.StepAssumption] = []
                last_step: frog_ast.Step
                for step in the_induction.steps[::-1]:
                    if isinstance(step, frog_ast.StepAssumption):
                        rollover_assumptions.append(step)
                    elif isinstance(step, frog_ast.Step):
                        last_step = step
                        break
                ast_map = frog_ast.ASTMap[frog_ast.ASTNode](identity=False)
                ast_map.set(
                    frog_ast.Variable(the_induction.name),
                    frog_ast.BinaryOperation(
                        frog_ast.BinaryOperators.ADD,
                        frog_ast.Variable(the_induction.name),
                        frog_ast.Integer(1),
                    ),
                )
                first_step = visitors.SubstitutionTransformer(ast_map).transform(
                    first_step
                )
                rollover_games = self._resolve_hop_games(last_step, first_step)
                self._current_step += 1
                rollover_current_desc = self._step_display(last_step)
                rollover_next_desc = self._step_display(first_step)
                if self.verbosity >= Verbosity.NORMAL:
                    print("CHECKING INDUCTION ROLLOVER")
                    print(f"Current: {rollover_current_desc}")
                    print(f"Hop To: {rollover_next_desc}\n")
                if isinstance(rollover_games, str):
                    rollover_result = EquivalenceResult(
                        valid=False, failure_detail=rollover_games
                    )
                else:
                    self.set_up_assumptions(rollover_assumptions, last_step, first_step)
                    rollover_result = self._check_equivalent_cached(*rollover_games)
                rollover_hop = (
                    f"[rollover] {rollover_current_desc} -> {rollover_next_desc}"
                )
                if rollover_result.valid:
                    self._print_step_status(
                        rollover_hop,
                        "ok (cached)" if rollover_result.cached else "ok",
                        Fore.GREEN,
                    )
                elif isinstance(rollover_games, str):
                    self._print_step_status(rollover_hop, "FAILED", Fore.RED)
                    print(f"    {Fore.YELLOW}{rollover_games}{Fore.RESET}")
                else:
                    self._print_step_status(rollover_hop, "FAILED", Fore.RED)
                    self._print_failure_inline(rollover_result)
                self.hop_results.append(
                    HopResult(
                        step_num=hop.step_num,
                        valid=rollover_result.valid,
                        kind="induction_rollover",
                        depth=_depth,
                        current_desc=rollover_current_desc,
                        next_desc=rollover_next_desc,
                        failure_detail=rollover_result.failure_detail,
                        diagnosis=rollover_result.diagnosis,
                        cached=rollover_result.cached,
                    )
                )
                self.proof_let_types.remove(the_induction.name)

    def set_up_assumptions(
        self,
        assumptions: list[frog_ast.StepAssumption],
        current_step: frog_ast.Step,
        next_step: frog_ast.Step,
    ) -> None:
        self.step_assumptions = []
        for assumption in assumptions:
            expression = assumption.expression

            def found_field_access(
                games: tuple[
                    frog_ast.ConcreteGame | frog_ast.ParameterizedGame,
                    frog_ast.ParameterizedGame | None,
                    frog_ast.ConcreteGame | frog_ast.ParameterizedGame,
                    frog_ast.ParameterizedGame | None,
                ],
                node: frog_ast.ASTNode,
            ) -> bool:
                return (
                    isinstance(node, frog_ast.FieldAccess) and node.the_object in games
                )

            found_field_access_partial = functools.partial(
                found_field_access,
                (
                    current_step.challenger,
                    current_step.reduction,
                    next_step.challenger,
                    next_step.reduction,
                ),
            )

            assumption_field = visitors.SearchVisitor[frog_ast.FieldAccess](
                found_field_access_partial
            ).visit(expression)
            applies_to = WhichGame.CURRENT
            while assumption_field is not None:
                assert isinstance(
                    assumption_field.the_object,
                    (frog_ast.ParameterizedGame, frog_ast.ConcreteGame),
                )
                # The field as the resolved game names it: instantiation
                # renames a field named like a `let:` entry (F-361).
                field_name = self._instantiated_field_name(
                    assumption_field.the_object, assumption_field.name
                )
                new_var = frog_ast.Variable(
                    get_challenger_field_name(field_name)
                    if (
                        assumption_field.the_object == current_step.challenger
                        and current_step.reduction
                    )
                    or (
                        assumption_field.the_object == next_step.challenger
                        and next_step.reduction
                    )
                    else field_name
                )
                if assumption_field.the_object in (
                    next_step.challenger,
                    next_step.reduction,
                ):
                    applies_to = WhichGame.NEXT
                expression = visitors.ReplaceTransformer(
                    assumption_field, new_var
                ).transform(expression)
                assumption_field = visitors.SearchVisitor[frog_ast.FieldAccess](
                    found_field_access_partial
                ).visit(expression)
            self.step_assumptions.append(
                ProcessedAssumption(assumption=expression, which=applies_to)
            )

    def _build_context(self) -> PipelineContext:
        return PipelineContext(
            variables=self.variables,
            proof_let_types=self.proof_let_types,
            proof_namespace=self.proof_namespace,
            subsets_pairs=self.subsets_pairs,
            equality_pairs=self.equality_pairs,
            sort_game_fn=self.sort_game,
            max_calls=self.max_calls,
            sampled_let_names=self.sampled_let_names,
            primitive_held_functions=dict(self.primitive_held_functions),
            requirements=list(self.requirements),
        )

    def _hop_cache_key(
        self,
        ctx: PipelineContext,
        current_game_ast: frog_ast.Game,
        next_game_ast: frog_ast.Game,
        step_assumptions: list[ProcessedAssumption],
    ) -> str | None:
        """The hop's cache digest, or None when caching is off or impossible."""
        if self.hop_cache is None:
            return None
        return self.hop_cache.key(
            ctx, current_game_ast, next_game_ast, step_assumptions
        )

    def _hop_cache_hit(self, key: str | None) -> bool:
        """True if the hop *key* may be reported verified without checking.

        At NORMAL verbosity and above the user asked to see the canonical
        games, so the hop is always re-checked (and still recorded).
        """
        return (
            self.hop_cache is not None
            and self.verbosity < Verbosity.NORMAL
            and self.hop_cache.lookup(key)
        )

    def _check_equivalent_cached(
        self, current_game_ast: frog_ast.Game, next_game_ast: frog_ast.Game
    ) -> EquivalenceResult:
        """`check_equivalent`, consulting and updating the hop cache.

        Only a success is ever stored, so a failing hop is always re-checked
        and its diagnostics are never served from the cache.
        """
        if self.hop_cache is None:
            return self.check_equivalent(current_game_ast, next_game_ast)
        key = self._hop_cache_key(
            self._build_context(),
            current_game_ast,
            next_game_ast,
            self.step_assumptions,
        )
        if self._hop_cache_hit(key):
            return EquivalenceResult(valid=True, cached=True)
        result = self.check_equivalent(current_game_ast, next_game_ast)
        if result.valid:
            self.hop_cache.add(key)
        return result

    def check_equivalent(
        self, current_game_ast: frog_ast.Game, next_game_ast: frog_ast.Game
    ) -> EquivalenceResult:
        ctx = self._build_context()
        current_near_misses: list[NearMiss] = []
        next_near_misses: list[NearMiss] = []

        for index, game in enumerate((current_game_ast, next_game_ast)):
            which = WhichGame.CURRENT if index == 0 else WhichGame.NEXT
            ctx.near_misses = []  # Reset for each game
            # Each game is canonicalized on its own: fields pinned while
            # canonicalizing the current game must not affect the next one, so
            # that a game's canonical form does not depend on its hop partner.
            ctx.pinned_fields = set()

            if self.verbosity >= Verbosity.VERBOSE:
                label = "CURRENT" if index == 0 else "NEXT"
                print(f"SIMPLIFYING {label} GAME")
                print(game)

            pipeline = list(CORE_PIPELINE) + [
                ApplyAssumptions(self.step_assumptions, which, self.proof_let_types)
            ]
            game = run_pipeline(
                game,
                pipeline,
                ctx,
                verbose=self.verbosity >= Verbosity.VERBOSE,
            )
            game = run_standardization(game, STANDARDIZATION_PIPELINE, ctx)

            if index == 0:
                current_game_ast = game
                current_near_misses = deduplicate_near_misses(ctx.near_misses)
            else:
                next_game_ast = game
                next_near_misses = deduplicate_near_misses(ctx.near_misses)

        if self.verbosity >= Verbosity.NORMAL:
            print("CURRENT")
            print(current_game_ast)
            print("NEXT")
            print(next_game_ast)

        if current_game_ast == next_game_ast:
            if self.verbosity >= Verbosity.NORMAL:
                print("Inline Success!")
            return EquivalenceResult(valid=True)

        z3_result = _z3_residual_equivalence(
            current_game_ast,
            next_game_ast,
            self.proof_let_types,
            self.proof_namespace,
        )
        if z3_result.valid:
            return z3_result

        # Build diagnostic: combine Z3 reason with method-by-method diff
        parts: list[str] = []
        if z3_result.failure_detail:
            parts.append(z3_result.failure_detail)
        diff_text = _build_equivalence_diff(current_game_ast, next_game_ast)
        parts.append(diff_text)

        diagnosis: diagnostics.Diagnosis | None = None
        if not self.no_diagnose:
            diagnosis = diagnostics.diagnose_failure(
                diff_text, current_near_misses, next_near_misses
            )

        return EquivalenceResult(
            valid=False,
            failure_detail="\n".join(parts),
            diagnosis=diagnosis,
        )

    def canonicalize_game(self, game: frog_ast.Game) -> frog_ast.Game:
        """Apply the same simplification pipeline as check_equivalent() (without
        step-specific assumptions) and the final standardization steps, returning
        the canonical form of the game as printed by the prove command."""
        ctx = self._build_context()
        game = run_pipeline(game, CORE_PIPELINE, ctx)
        game = run_standardization(game, STANDARDIZATION_PIPELINE, ctx)
        return game

    def canonicalize_game_with_trace(
        self, game: frog_ast.Game
    ) -> tuple[frog_ast.Game, dict[str, object]]:
        """Same pipeline as canonicalize_game, but records which transforms
        fired at each iteration of the fixed-point loop."""
        ctx = self._build_context()
        game, trace = run_pipeline_with_trace(game, CORE_PIPELINE, ctx)
        game = run_standardization(game, STANDARDIZATION_PIPELINE, ctx)
        return game, {
            "iterations": [
                {
                    "iteration": it.iteration,
                    "transforms_applied": it.transforms_applied,
                }
                for it in trace.iterations
            ],
            "total_iterations": len(trace.iterations),
            "converged": trace.converged,
        }

    def canonicalize_until_transform(
        self, game: frog_ast.Game, transform_name: str
    ) -> tuple[frog_ast.Game, bool, list[str]]:
        """Apply transforms up to and including *transform_name* (first
        iteration only) and return the resulting game."""
        ctx = self._build_context()
        return run_pipeline_until(
            game, CORE_PIPELINE, STANDARDIZATION_PIPELINE, ctx, transform_name
        )

    def apply_reduction(
        self,
        challenger: frog_ast.Game,
        reduction: frog_ast.Reduction,
    ) -> frog_ast.Game:
        name = "Inlined"
        parameters = challenger.parameters
        new_fields = [
            frog_ast.Field(
                field.type, get_challenger_field_name(field.name), field.value
            )
            for field in challenger.fields
        ]
        fields = new_fields + copy.deepcopy(reduction.fields)
        methods = copy.deepcopy(reduction.methods)
        reduced_game = frog_ast.Game((name, parameters, fields, methods))

        if challenger.has_method("Initialize") and not reduced_game.has_method(
            "Initialize"
        ):
            reduced_game.methods.insert(0, challenger.get_method("Initialize"))
        elif challenger.has_method("Initialize"):
            # Must combine two methods together
            # Do so by inserting a challenger.Initialize() call at the beginning
            # and then using the inline transformer
            challenger_initialize = challenger.get_method("Initialize")
            reduction_initialize = reduced_game.get_method("Initialize")
            call_initialize = frog_ast.FuncCall(
                frog_ast.FieldAccess(frog_ast.Variable("challenger"), "Initialize"),
                [],
            )

            # Check if the reduction already calls challenger.Initialize()
            already_calls = (
                visitors.SearchVisitor(upto.is_challenger_init_call).visit(
                    reduction_initialize
                )
                is not None
            )

            if already_calls:
                # Reduction already calls challenger.Initialize() — just inline it
                pass
            elif isinstance(challenger_initialize.signature.return_type, frog_ast.Void):
                # Case A: Challenger returns Void — call as statement
                reduction_initialize.block = (
                    frog_ast.Block([call_initialize]) + reduction_initialize.block
                )
            elif reduction_initialize.signature.parameters:
                # Case B: Challenger returns non-Void and reduction has a
                # parameter to receive it (existing convention)
                param = reduction_initialize.signature.parameters[0]
                reduction_initialize.block = (
                    frog_ast.Block(
                        [
                            frog_ast.Assignment(
                                param.type,
                                frog_ast.Variable(param.name),
                                call_initialize,
                            )
                        ]
                    )
                    + reduction_initialize.block
                )
                reduction_initialize.signature.parameters = (
                    reduction_initialize.signature.parameters[1:]
                )
                reduction_initialize.signature.return_type = (
                    challenger_initialize.signature.return_type
                )
            else:
                # Case C: Challenger returns non-Void but reduction has no
                # parameters — assign to temp variable and discard
                reduction_initialize.block = (
                    frog_ast.Block(
                        [
                            frog_ast.Assignment(
                                copy.deepcopy(
                                    challenger_initialize.signature.return_type
                                ),
                                frog_ast.Variable("_init_result"),
                                call_initialize,
                            )
                        ]
                    )
                    + reduction_initialize.block
                )
            reduction_initialize = visitors.InlineTransformer(
                {("challenger", "Initialize"): challenger_initialize},
                written_scope=reduced_game,
            ).transform(reduction_initialize)
            reduced_game.methods[0] = reduction_initialize

        return reduced_game

    def resolve_step_game(
        self,
        challenger: frog_ast.ParameterizedGame | frog_ast.ConcreteGame,
        reduction: Optional[frog_ast.ParameterizedGame] = None,
        *,
        composed_later: bool = False,
        composed_with: Optional[frog_ast.Game] = None,
    ) -> frog_ast.Game:
        """Resolve a proof step's game to an inlined AST.

        Instantiates the challenger, composes the reduction when given, and
        inlines method calls to a fixed point. Public seam shared by the
        prover, the diagnostic CLI/web helpers, and the LaTeX exporter so they
        all use one resolution path. Names are *not* canonicalized (use
        ``canonicalize_game`` for that).

        *composed_later* is set when the game is a reduction resolved before
        it is composed: its field initializers that make a call stay where
        they are until the composed game moves them into Initialize, where
        the challenger's Initialize is known (F-391). *composed_with* is then
        the challenger it will be composed with (instantiated, its fields
        renamed): its methods are known while the reduction is resolved, so
        the parts of a statement keep their order around its challenger calls
        (F-372, F-397), but they are inlined only once composed.
        """
        root, args = self._step_game_definition(challenger)
        game = instantiate(
            root, args, self.proof_namespace, True, self._argument_types(args)
        )
        # No initializer may read a field a method writes once the passes
        # run (F-384): such a read gets a snapshot of the starting value.
        # A reduction's fields get theirs here too, since the reduction is
        # resolved by this method (below) before it is composed.
        game = visitors.snapshot_starting_values(game)

        lookup = dict(self.method_lookup)
        if reduction:
            game = self._renamed_challenger(game)
            reduction_ast = self.resolve_step_game(
                reduction, composed_later=True, composed_with=game
            )
            assert isinstance(reduction_ast, frog_ast.Reduction)
            # The reduction's field initializers run before its Initialize,
            # so a challenger call there would precede challenger.Initialize
            # (the type checker refuses it too).
            message = upto.challenger_call_in_field_initializer(
                reduction_ast, game.has_method("Initialize")
            )
            if message is not None:
                raise UnsupportedFieldInitializerError(message)
            lookup.update(get_challenger_method_lookup(game))
            game = self.apply_reduction(game, reduction_ast)

        if not composed_later:
            game = run_call_initializers_in_initialize(game, lookup)
        namespace = self.proof_namespace
        let_types = self.proof_let_types

        def prepare(current: frog_ast.Game) -> frog_ast.Game:
            # A call evaluated only conditionally (the right operand of a
            # Boolean `&&` or `||`, an `else if` condition) whose body has an
            # effect gets explicit control flow first, since the inliner puts
            # a callee's statements in front of the statement holding the
            # call (F-372).
            current = conditional_calls.make_conditional_calls_explicit(
                current, lookup, namespace, let_types, composed_with
            )
            # The inliner puts a callee's statements in front of the
            # statement holding the call: a part of that statement evaluated
            # before the call that touches what the callee touches is bound
            # to a variable first (F-397).
            return evaluation_order.order_calls_for_inlining(
                current, lookup, namespace, let_types, composed_with
            )

        game = inline_calls(game, lookup, prepare=prepare)
        if not composed_later:
            # Fail closed (F-420): a changing name in a type would let the
            # passes move a write past a store that reads the type.
            changing = changing_type_name_counts(game)
            if changing:
                raise ChangingTypeNameError(sorted(changing))
        return game

    def _renamed_challenger(self, game: frog_ast.Game) -> frog_ast.Game:
        """*game*, an instantiated challenger, with its fields read as
        ``challenger@<name>`` in its methods and in its fields' initializers
        and type lengths, as the game composed with a reduction names them
        (:meth:`apply_reduction` renames the fields themselves)."""
        # Ensure independent methods list before mutation
        game = copy.copy(game)
        game.methods = list(game.methods)
        # Capture-aware (F-337): a name-keyed substitution would also rewrite
        # a same-named TYPE (``Variable`` is both Expression and Type), so a
        # challenger field ``KA`` typed by a ``let:``-bound set ``KA`` would
        # have its type prefixed too.
        field_prefix = {
            field.name: get_challenger_field_name(field.name) for field in game.fields
        }
        for index, method in enumerate(game.methods):
            game.methods[index] = visitors.rename_value_references(method, field_prefix)
        # A field the instantiation kept (written, F-045; converting,
        # F-356; or initialized by a method call, F-384) may have an
        # initializer naming another challenger field, one no method
        # writes, and a length in a field's type may name one: they follow
        # the rename, or they would name nothing, or a reduction field of
        # the same name (F-384). A ``Set`` field's initializer is a type,
        # renamed only in its lengths.
        game.fields = [
            frog_ast.Field(
                visitors.rename_value_references(field.type, field_prefix, True),
                field.name,
                visitors.rename_value_references(
                    field.value,
                    field_prefix,
                    isinstance(field.type, frog_ast.SetType),
                ),
            )
            for field in game.fields
        ]
        return game

    def resolve_reduction(
        self,
        challenger: frog_ast.ParameterizedGame | frog_ast.ConcreteGame,
        reduction: frog_ast.ParameterizedGame,
    ) -> frog_ast.Game:
        """The reduction of a step resolved alone, as :meth:`resolve_step_game`
        resolves it before composing it with *challenger*: its scheme calls
        inlined, its challenger calls kept (the step-detail display shows it)."""
        root, args = self._step_game_definition(challenger)
        game = instantiate(
            root, args, self.proof_namespace, True, self._argument_types(args)
        )
        game = self._renamed_challenger(visitors.snapshot_starting_values(game))
        return self.resolve_step_game(
            reduction, composed_later=True, composed_with=game
        )

    def _argument_types(
        self, args: list[frog_ast.Expression]
    ) -> list[Optional[frog_ast.Type]]:
        """The type of each instantiation argument written in the proof (None
        if unknown), so that :func:`instantiate` can tell an argument its
        parameter would convert (F-374)."""
        return [
            visitors.expression_type(arg, self.proof_let_types, self.proof_namespace)
            for arg in args
        ]

    def _step_game_definition(
        self, game: frog_ast.ParameterizedGame | frog_ast.ConcreteGame
    ) -> tuple[frog_ast.Game, list[frog_ast.Expression]]:
        """The definition a proof step's game instantiates, and its arguments."""
        if isinstance(game, frog_ast.ConcreteGame):
            game_file = self.definition_namespace[game.game.name]
            assert isinstance(game_file, frog_ast.GameFile)
            return game_file.get_game(game.which), game.game.args
        game_node = self.definition_namespace[game.name]
        assert isinstance(game_node, frog_ast.Game)
        return game_node, game.args

    def _instantiated_field_name(
        self, game: frog_ast.ParameterizedGame | frog_ast.ConcreteGame, name: str
    ) -> str:
        """The name field *name* of the step game *game* has once
        :meth:`resolve_step_game` has instantiated it."""
        root, args = self._step_game_definition(game)
        return instantiated_field_names(root, args, self.proof_namespace).get(
            name, name
        )

    # Takes in a game from a proof step, and returns the AST associated with that game
    def _get_game_ast(
        self,
        challenger: frog_ast.ParameterizedGame | frog_ast.ConcreteGame,
        reduction: Optional[frog_ast.ParameterizedGame] = None,
    ) -> frog_ast.Game:
        return self.resolve_step_game(challenger, reduction)

    def get_method_lookup(self) -> None:
        self.method_lookup = {}

        for name, node in self.proof_namespace.items():
            if isinstance(node, frog_ast.Scheme):
                rewritten = rewrite_this_in_scheme(name, copy.deepcopy(node))
                for method in rewritten.methods:
                    self.method_lookup[(name, method.signature.name)] = method

    def _theorem_dependency_cone(self, proof_file: frog_ast.ProofFile) -> set[str]:
        """Names of the let-bindings the proof body actually depends on.

        Seeded from every name referenced in the theorem, the games
        sequence (steps) and the helper games/reductions, then closed
        transitively through let-value composition (so a component scheme
        reached only as an argument of another instantiation is included).
        A let-binding referenced nowhere but the ``let:`` block itself --
        e.g. a decoy scheme instantiated solely to smuggle a ``requires``
        equality into the global pool -- is excluded.
        """
        used: set[str] = set()
        seeds: list[frog_ast.ASTNode] = [proof_file.theorem, *proof_file.steps]
        seeds.extend(proof_file.helpers)
        for seed in seeds:
            used |= visitors.referenced_variable_names(seed)
        lets_by_name = {let.name: let for let in proof_file.lets}
        worklist = list(used)
        while worklist:
            name = worklist.pop()
            let = lets_by_name.get(name)
            if let is None or let.value is None:
                continue
            for ref in visitors.referenced_variable_names(let.value):
                if ref not in used:
                    used.add(ref)
                    worklist.append(ref)
        return used

    def _extract_subsets_pairs(self, proof_file: frog_ast.ProofFile) -> None:
        """Extract type constraint pairs from the schemes the proof uses.

        Both ``==`` and ``subsets`` constraints are collected.  They are
        safe for normalizing type annotations (widening is harmless).
        However, only ``==`` pairs are safe for normalizing sampling
        distributions (``sampled_from``), because ``subsets`` allows
        A ⊊ B where replacing ``x <- A`` with ``x <- B`` would change
        the distribution.  The pair is tagged via ``equality_pairs`` so
        the normalizer can distinguish them.

        F-333: a ``requires`` constraint is honored ONLY when its scheme is
        in the theorem's dependency cone (see ``_theorem_dependency_cone``).
        A scheme's ``requires A == B`` is a hypothesis of *that scheme's*
        well-definedness -- legitimate because the scheme under test (and
        the reductions/intermediate games composing it) quantify over
        instantiations satisfying it. Harvesting from *every* let-bound
        scheme into a single global pool let a never-composed decoy scheme
        inject an equality license (e.g. ``Y == Z`` over two independent
        opaque proof parameters) that then rewrote the sampling domain of an
        UNRELATED theorem game -- silently narrowing an unconditional
        theorem to the diagonal. Scoping to the cone rejects that hop while
        leaving every scheme the theorem actually composes unaffected.
        """
        used_names = self._theorem_dependency_cone(proof_file)
        for name, node in self.proof_namespace.items():
            if name not in used_names:
                continue
            if isinstance(node, frog_ast.Scheme):
                for req in node.requirements:
                    if not isinstance(req, frog_ast.BinaryOperation):
                        continue
                    if not (
                        isinstance(req.left_expression, frog_ast.Type)
                        and isinstance(req.right_expression, frog_ast.Type)
                    ):
                        continue
                    if req.operator == frog_ast.BinaryOperators.EQUALS:
                        self.subsets_pairs.append(
                            (req.left_expression, req.right_expression)
                        )
                        self.equality_pairs.add(
                            (str(req.left_expression), str(req.right_expression))
                        )
                    elif req.operator == frog_ast.BinaryOperators.SUBSETS:
                        self.subsets_pairs.append(
                            (req.left_expression, req.right_expression)
                        )

    def _is_by_indistinguishability(
        self,
        current_step: frog_ast.Step,
        next_step: frog_ast.Step,
        assumed_indistinguishable: list[frog_ast.ParameterizedGame],
    ) -> frog_ast.ParameterizedGame | None:
        """Return the assumed game licensing this hop, or None if not one.

        A hop is by indistinguishability when both steps play the same
        underlying (assumed) security game against the same adversary,
        with the same reduction (or none), differing only in the side.
        The returned ``ParameterizedGame`` is the matched assumption, used
        as the ``justification`` for advantage-bound synthesis.
        """
        if not isinstance(
            current_step.challenger, frog_ast.ConcreteGame
        ) or not isinstance(next_step.challenger, frog_ast.ConcreteGame):
            return None
        if (
            current_step.challenger.game == next_step.challenger.game
            and current_step.adversary == next_step.adversary
            and current_step.challenger.game in assumed_indistinguishable
            and (
                not current_step.reduction
                or (
                    current_step.reduction
                    and current_step.reduction == next_step.reduction
                )
            )
        ):
            return current_step.challenger.game
        return None

    def sort_game(
        self,
        game: frog_ast.Game,
        kept_draws: Optional[list[tuple[str, frog_ast.Statement]]] = None,
    ) -> frog_ast.Game:
        """Sort each method of *game* by its dependency graph and drop the
        statements nothing observable depends on (:meth:`sort_block`).

        A draw kept only because its domain may be empty is appended to
        *kept_draws* as ``(method name, draw)`` when given.
        """
        new_game = copy.deepcopy(game)
        value_names = dependencies.game_value_names(game)
        for method in new_game.methods:
            method_kept: list[frog_ast.Statement] = []
            method.block = self.sort_block(game, method.block, value_names, method_kept)
            if kept_draws is not None:
                kept_draws.extend((method.signature.name, draw) for draw in method_kept)
        return new_game

    def sort_block(
        self,
        game: frog_ast.Game,
        block: frog_ast.Block,
        value_names: Optional[set[str]] = None,
        kept_draws: Optional[list[frog_ast.Statement]] = None,
    ) -> frog_ast.Block:
        if value_names is None:
            value_names = dependencies.game_value_names(game)
        graph = dependencies.generate_dependency_graph(
            block, game.fields, self.proof_namespace, value_names
        )

        def is_return(node: frog_ast.ASTNode) -> bool:
            # By identity: a top-level return of this very block.
            return isinstance(node, frog_ast.ReturnStatement) and any(
                node is statement for statement in block.statements
            )

        def contains_return(statement: frog_ast.Statement) -> bool:
            return (
                visitors.SearchVisitor(
                    lambda n: isinstance(n, frog_ast.ReturnStatement)
                ).visit(statement)
                is not None
            )

        dfs_stack: list[dependencies.Node] = []
        # Use identity-keyed visited set to handle duplicate statements
        dfs_visited_ids: set[int] = set()
        dfs_sorted_statements: list[frog_ast.Statement] = []

        def do_dfs() -> None:
            while dfs_stack:
                node = dfs_stack.pop()
                stmt_id = id(node.statement)
                if stmt_id not in dfs_visited_ids:
                    dfs_sorted_statements.append(node.statement)
                    dfs_visited_ids.add(stmt_id)
                    for neighbour in node.in_neighbours:
                        dfs_stack.append(neighbour)

        return_node = graph.find_node(is_return)
        if return_node is not None:
            dfs_stack.append(return_node)
            do_dfs()

        dfs_sorted_statements.reverse()

        for statement in block.statements:

            def uses_field(node: frog_ast.ASTNode) -> bool:
                return isinstance(node, frog_ast.Variable) and node.name in [
                    field.name for field in game.fields
                ]

            found = visitors.SearchVisitor(uses_field).visit(statement)
            if id(statement) not in dfs_visited_ids and found is not None:
                dfs_stack.append(graph.get_node(statement))
                do_dfs()

        # Rescue any statement that contains a return anywhere within it but
        # has not been reached above. The two loops above seed only from a
        # top-level ReturnStatement and from field-referencing statements, so
        # an if/else whose branches each return -- with nothing after it and no
        # field reference -- is missed by both. In the dependency graph such a
        # return lives *inside* the if/else node, so there is no standalone
        # return node to find; the if/else nonetheless determines the method's
        # result and must not be dropped. Without this rescue the sort
        # collapsed the method to an empty body, making semantically distinct
        # methods compare equal (soundness bug #221). Statements that genuinely
        # contain no return remain prunable as dead code.
        for statement in block.statements:
            if id(statement) not in dfs_visited_ids and contains_return(statement):
                dfs_stack.append(graph.get_node(statement))
                do_dfs()

        # Keep every statement that may not complete: it holds a draw whose
        # domain may be empty (`x <- T \ E` with E covering T), and whether
        # the method completes is observable even when nothing reads the
        # draw. Seeding only from returns and field references pruned such a
        # draw over a local exclusion set as dead code (F-305).
        for statement in block.statements:
            if id(statement) not in dfs_visited_ids and dependencies.may_not_complete(
                statement, value_names
            ):
                if kept_draws is not None:
                    kept_draws.extend(
                        dependencies.possibly_empty_draws(statement, value_names)
                    )
                dfs_stack.append(graph.get_node(statement))
                do_dfs()

        sorted_statements: list[frog_ast.Statement] = []
        stack: list[dependencies.Node] = []

        for statement in dfs_sorted_statements:
            if not graph.get_node(statement).in_neighbours:
                stack.insert(0, graph.get_node(statement))

        while stack:
            node = stack.pop()
            sorted_statements.append(node.statement)
            # Nodes compare by identity, so a placed statement releases only
            # the edges to itself, not those to an equal statement elsewhere.
            for other_node in graph.nodes:
                if node in other_node.in_neighbours:
                    other_node.in_neighbours.remove(node)
                    if not other_node.in_neighbours:
                        stack.insert(0, other_node)

        return frog_ast.Block(sorted_statements)


# I want to be able to instantiate primitives and schemes
# What does this entail? For primitives, all I have are fields and
# method signatures. So I'd like to:
# 1 - Set fields to values gotten from the proof namespace
# 2 - Change method signatures: either those that rely on external values,
#     or those that refer to the fields
# 3 - For schemes, might need to change things in the method bodies.

T = TypeVar("T", bound=Union[frog_ast.Primitive, frog_ast.Scheme, frog_ast.Game])


class InstantiationCaptureError(visitors.InstantiationError):
    """Instantiation would let a scheme or primitive field capture a name in
    an instantiation argument (F-341)."""


_INSTANTIATION_FRESH_RE = re.compile(r"__i(\d+)__")


def _avoid_instantiation_capture(
    root: T,
    args: list[frog_ast.Expression],
    namespace: frog_ast.Namespace,
    rename_namespace_fields: bool = False,
    bound_parameters: frozenset[str] = frozenset(),
) -> T:
    """Rename the bindings inside *root* that the name-keyed substitutions of
    :func:`instantiate` would otherwise capture (F-341).

    ``instantiate`` replaces *root*'s parameters with *args*, then
    ``InstantiationTransformer`` replaces names bound in *namespace* and
    field aliases, all by name and across method bodies. So:

    * a method parameter, typed local or ``for`` binder named like a root
      parameter, a root field, a namespace name, or a free name of an argument
      is renamed to a fresh ``__iN__`` (otherwise ``Int O(Int n) { return n; }``
      loses its argument, or an argument ``lambda`` is captured by a parameter
      ``lambda``);
    * a GAME field named like a free name of an argument is renamed (fields
      are internal to a game), and with *rename_namespace_fields* so is one
      named like a namespace name. A proof's ``let:`` names are the outer
      scope of every game, so inside the game the field wins; the rename
      keeps it that way once inlined scheme code that reads the ``let:``
      name lands next to it, and once later passes look the name up in the
      proof's ``let:`` types or namespace (F-361). A ``Set`` alias field is
      left alone there: ``InstantiationTransformer`` substitutes its value
      for every reference, so none is left to collide. A renamed field's own
      initializer and the earlier fields' initializers keep their
      references, since they are evaluated before the field is bound. A
      scheme or primitive field cannot be renamed (it is
      part of the interface, read as ``E.field``), so such a collision is
      refused unless the field just re-exports that same name, as in
      ``Int lambda = lambda;`` instantiated with ``lambda``, which is checked
      after substitution by :func:`instantiate`.
    * a game parameter in *bound_parameters*, which :func:`instantiate`
      binds as a game field instead of substituting (an argument the
      parameter's type would convert, or a parameter the game writes), is
      renamed by the field rule above, since it becomes a field.
    """
    arg_names: set[str] = set()
    for arg in args:
        arg_names |= visitors.referenced_variable_names(arg)
    field_names = {field.name for field in root.fields}
    colliding = frozenset(
        {param.name for param in root.parameters}
        | field_names
        | set(namespace)
        | arg_names
    )
    taken = visitors.referenced_variable_names(root) | set(colliding)
    existing = [int(m) for m in _INSTANTIATION_FRESH_RE.findall(str(root) + str(args))]
    counter = [max(existing) + 1 if existing else 0]

    def fresh() -> str:
        while True:
            name = f"__i{counter[0]}__"
            counter[0] += 1
            if name not in taken:
                taken.add(name)
                return name

    new_root = copy.copy(root)
    if isinstance(new_root, (frog_ast.Game, frog_ast.Scheme)):
        new_root.methods = [
            rename_colliding_binders(method, colliding, fresh)
            for method in new_root.methods
        ]
    if isinstance(new_root, frog_ast.Game):
        shadowed = set(arg_names)
        if rename_namespace_fields:
            shadowed |= set(namespace) - {
                field.name for field in root.fields if field.type == frog_ast.SetType()
            }
        field_rename = {name: fresh() for name in sorted(field_names & shadowed)}
        if field_rename:
            new_root.fields = _rename_game_fields(new_root.fields, field_rename)
            new_root.methods = [
                visitors.rename_value_references(method, field_rename)
                for method in new_root.methods
            ]
        parameter_rename = {
            name: fresh() for name in sorted(set(bound_parameters) & shadowed)
        }
        if parameter_rename:
            new_root.parameters = [
                frog_ast.Parameter(
                    visitors.rename_value_references(param, parameter_rename).type,
                    parameter_rename.get(param.name, param.name),
                )
                for param in new_root.parameters
            ]
            new_root.fields = [
                visitors.rename_value_references(field, parameter_rename)
                for field in new_root.fields
            ]
            new_root.methods = [
                visitors.rename_value_references(method, parameter_rename)
                for method in new_root.methods
            ]
    return new_root


def _rename_game_fields(
    fields: list[frog_ast.Field], rename: dict[str, str]
) -> list[frog_ast.Field]:
    """*fields* with each field in *rename* renamed, and the references to it
    in the declarations after it renamed with it. A field's own initializer
    and the ones before it are evaluated before it is bound, so a same-named
    reference there (a game parameter) is left alone."""
    in_scope: dict[str, str] = {}
    renamed: list[frog_ast.Field] = []
    for field in fields:
        new_field = (
            visitors.rename_value_references(field, in_scope) if in_scope else field
        )
        if field.name in rename:
            new_field = frog_ast.Field(
                new_field.type, rename[field.name], new_field.value
            )
            in_scope[field.name] = rename[field.name]
        renamed.append(new_field)
    return renamed


class ConvertingParameterError(visitors.InstantiationError):
    """A scheme or primitive parameter would store its argument with a change
    of value (an ``Int`` into a ``ModInt``), so its reads cannot be replaced
    by the argument."""


def _converting_parameters(
    root: frog_ast.Game | frog_ast.Scheme | frog_ast.Primitive,
    args: list[frog_ast.Expression],
    namespace: frog_ast.Namespace,
    arg_types: Optional[list[Optional[frog_ast.Type]]],
) -> dict[int, Optional[frog_ast.Type]]:
    """The parameters of *root* that store their argument with a change of
    value, by index, each with its type in the caller's terms.

    A parameter receives its argument like a store (F-374): the type checker
    accepts an ``Int`` argument for a ``ModInt<q>`` parameter, and the
    parameter then holds the ``Int`` reduced modulo ``q``, so it cannot be
    read as the argument. The parameter's type is taken with the arguments
    and *namespace* substituted, and the argument's type from *arg_types*
    (its type where the argument is written; None, or no list, if unknown).
    An unknown argument type counts as converting wherever the parameter's
    type holds a ``ModInt``.
    """
    ast_map = frog_ast.ASTMap[frog_ast.ASTNode](identity=False)
    for index, parameter in enumerate(root.parameters[: len(args)]):
        ast_map.set(frog_ast.Variable(parameter.name), copy.deepcopy(args[index]))
    substitution = visitors.SubstitutionTransformer(ast_map)
    resolver = visitors.InstantiationTransformer(namespace)

    def resolved(the_type: Optional[frog_ast.ASTNode]) -> Optional[frog_ast.Type]:
        if the_type is None:
            return None
        result = resolver.transform(copy.deepcopy(the_type))
        return result if isinstance(result, frog_ast.Type) else None

    converting: dict[int, Optional[frog_ast.Type]] = {}
    for index, parameter in enumerate(root.parameters[: len(args)]):
        slot = resolved(substitution.transform(parameter.type))
        if slot is None:
            if not visitors.type_contains_mod_int(parameter.type):
                continue
            converting[index] = None
            continue
        if not visitors.type_contains_mod_int(slot):
            continue
        given = arg_types[index] if arg_types and index < len(arg_types) else None
        if not visitors.store_keeps_value_of_type(
            slot, args[index], lambda given=given: resolved(given)  # type: ignore[misc]
        ):
            converting[index] = slot
    return converting


class WrittenParameterError(visitors.InstantiationError):
    """A scheme writes one of its own parameters in a method body, so its
    reads cannot be replaced by the argument (F-383)."""


def _written_parameters(
    root: frog_ast.Game | frog_ast.Scheme | frog_ast.Primitive,
    args: list[frog_ast.Expression],
    namespace: frog_ast.Namespace,
) -> list[int]:
    """The parameters of *root* that one of its methods writes, by index.

    A parameter receives its argument by value (F-383): inside a game it is
    a variable of the game's own that starts out holding the argument, so a
    write to it (an assignment, a draw, an element write, a ``<-uniq``
    insertion) changes what later reads of it see, and those reads cannot
    all be replaced by the argument. A method parameter, local or ``for``
    binder of the same name shadows the parameter, so a write to it does not
    count: the writes are looked for after :func:`_avoid_instantiation_capture`
    has renamed such binders.
    """
    if not isinstance(root, (frog_ast.Game, frog_ast.Scheme)):
        return []
    parameters = root.parameters[: len(args)]
    candidates = {
        parameter.name
        for parameter in parameters
        if any(
            visitors.reassigns_or_rebinds({parameter.name}, method)
            for method in root.methods
        )
    }
    if not candidates:
        return []
    renamed = _avoid_instantiation_capture(root, args, namespace)
    return [
        index
        for index, parameter in enumerate(parameters)
        if parameter.name in candidates
        and any(
            visitors.reassigns_or_rebinds({parameter.name}, method)
            for method in renamed.methods
        )
    ]


def nondeterministic_let_values(
    lets: list[frog_ast.Field],
    sampled: set[str],
    definitions: Mapping[str, Optional[frog_ast.ASTNode]],
) -> list[frog_ast.Field]:
    """Each entry of *lets* whose value makes a non-deterministic call, in
    order.

    A ``let:`` value is a constant (ruling Q13): it is read as its expression
    wherever the entry is used, so a value that makes a non-deterministic
    call anywhere in it (``c = R.Draw()``, ``c = H(R.Draw()) + 0^m``) would
    make the call again at each use, though the entry holds one value. Such
    an entry is ill-formed (F-389, F-395). An entry that instantiates a
    primitive or scheme of *definitions* is not a value, and neither is a
    sampled entry or one without a value.

    A call is judged as the passes judge it (:func:`has_nondeterministic_call`
    with the ``let:`` types): a primitive method declared ``deterministic``
    and a call of a ``let:`` ``Function`` are deterministic; any other call,
    a scheme method included, is not. Each entry sees the entries before it,
    as set-up builds them.
    """
    namespace: frog_ast.Namespace = {}
    let_types = visitors.NameTypeMap()
    refused: list[frog_ast.Field] = []
    for let in lets:
        let_types.set(let.name, let.type)
        if let.name in sampled:
            continue
        if let.value is None:
            # `Drawer R;`: R's methods are the primitive's.
            if isinstance(let.type, frog_ast.Variable):
                definition = definitions.get(let.type.name)
                if isinstance(definition, (frog_ast.Primitive, frog_ast.Scheme)):
                    namespace[let.name] = definition
            continue
        if (
            isinstance(let.value, frog_ast.FuncCall)
            and isinstance(let.value.func, frog_ast.Variable)
            and let.value.func.name in definitions
        ):
            definition = definitions[let.value.func.name]
            if isinstance(definition, (frog_ast.Primitive, frog_ast.Scheme)):
                namespace[let.name] = definition
            continue
        if has_nondeterministic_call(let.value, namespace, let_types):
            refused.append(let)
    return refused


def _functions_held_by_primitives(
    lets: list[frog_ast.Field],
    sampled: set[str],
    definitions: frog_ast.Namespace,
) -> dict[str, str]:
    """Each sampled ``let:`` function that a primitive instantiation in
    *lets* receives, mapped to the name of the entry holding that
    instantiation.

    A primitive's methods are opaque: given ``HLeak L = HLeak(m, H);``, a
    game calling ``L.Leak()`` may learn values of ``H`` that no call
    ``H(...)`` in the game shows, so a pass that reasons about every query of
    ``H`` must not take ``H`` for a random function only the game queries
    (F-387). A scheme's methods are inlined into the game, so their queries
    are calls the passes see. A function also reaches a primitive inside an
    argument, through the ``let:`` entries that argument names (a scheme
    instantiated with it, a value computed from it), at any depth.
    """
    carried: dict[str, set[str]] = {name: {name} for name in sampled}

    def carried_by(node: frog_ast.ASTNode) -> set[str]:
        names: set[str] = set()
        for name in visitors.referenced_variable_names(node):
            names |= carried.get(name, set())
        return names

    held: dict[str, str] = {}
    for let in lets:
        if let.name in sampled or let.value is None:
            continue
        carried[let.name] = carried_by(let.value)
        for call in _primitive_instantiations(let.value, definitions):
            for arg in call.args:
                for name in sorted(carried_by(arg)):
                    held.setdefault(name, let.name)
    return held


def _primitive_instantiations(
    node: frog_ast.ASTNode, definitions: frog_ast.Namespace
) -> list[frog_ast.FuncCall]:
    """Every call in *node*, at any depth, that instantiates a primitive of
    *definitions* (``HLeak(m, H)``)."""
    calls: list[frog_ast.FuncCall] = []

    def collect(inner: frog_ast.ASTNode) -> bool:
        if (
            isinstance(inner, frog_ast.FuncCall)
            and isinstance(inner.func, frog_ast.Variable)
            and isinstance(definitions.get(inner.func.name), frog_ast.Primitive)
        ):
            calls.append(inner)
        return False

    visitors.SearchVisitor(collect).visit(node)
    return calls


def instantiate(
    root: T,
    args: list[frog_ast.Expression],
    namespace: frog_ast.Namespace,
    rename_namespace_fields: bool = False,
    arg_types: Optional[list[Optional[frog_ast.Type]]] = None,
) -> T:
    """*root* with its parameters replaced by *args* and the names *namespace*
    binds substituted, capture-avoiding (:func:`_avoid_instantiation_capture`).

    *rename_namespace_fields* also renames a game field named like a
    namespace name, so that the field and the proof's ``let:`` entry stay
    apart in the canonicalization that follows (F-361). The engine passes it
    when it resolves a proof step; the type checker does not need it, since
    it resolves names by scope.

    *arg_types* gives each argument's type where the argument is written
    (None for unknown; no list: all unknown). A parameter that would store
    its argument with a change of value (an ``Int`` into a ``ModInt``,
    :func:`_converting_parameters`) is not replaced by the argument: a game
    parameter becomes a game field initialized with the argument, ahead of
    the game's own fields, and a scheme or primitive parameter is refused
    (:class:`ConvertingParameterError`), because its methods would carry the
    parameter's name into the games they are inlined into.

    A parameter that one of *root*'s methods writes (:func:`_written_parameters`)
    is not replaced by the argument either, since the write must reach the
    later reads: a game or reduction parameter becomes a game field the same
    way, and a scheme is refused (:class:`WrittenParameterError`).
    """
    converting = _converting_parameters(root, args, namespace, arg_types)
    if converting and not isinstance(root, frog_ast.Game):
        index, slot = next(iter(converting.items()))
        given = arg_types[index] if arg_types and index < len(arg_types) else None
        raise ConvertingParameterError(
            f"Cannot instantiate {root.name}: its parameter "
            f"'{root.parameters[index].name}' of type "
            f"{slot if slot is not None else root.parameters[index].type} "
            f"is given {args[index]} (of type "
            f"{given if given is not None else 'unknown'}), which it stores with "
            "a change of value: an Int stored in a ModInt is reduced modulo the "
            "modulus, and arithmetic on the parameter is modular, while on an "
            "Int, even a literal, it is not. The engine can only read a scheme "
            "or primitive parameter as its argument. Pass an argument of the "
            "parameter's type."
        )
    written = _written_parameters(root, args, namespace)
    if written and not isinstance(root, frog_ast.Game):
        raise WrittenParameterError(
            f"Cannot instantiate {root.name}: one of its methods writes its "
            f"parameter '{root.parameters[written[0]].name}'. A parameter "
            "holds the value it is given, and the engine can only read a "
            "scheme parameter as its argument, so a scheme may not assign, "
            "draw into, write an element of or insert with <-uniq into its own "
            "parameter. Declare a local copy in the method that changes it."
        )
    # The game parameters that stay names: each becomes a game field
    # initialized with its argument.
    bound = sorted(set(converting) | set(written))
    bound_names = frozenset(root.parameters[index].name for index in bound)
    root = _avoid_instantiation_capture(
        root, args, namespace, rename_namespace_fields, bound_names
    )
    arg_names: set[str] = set()
    for arg in args:
        arg_names |= visitors.referenced_variable_names(arg)
    ast_map = frog_ast.ASTMap[frog_ast.ASTNode](identity=False)
    for index, parameter in enumerate(root.parameters):
        if index in bound:
            continue
        ast_map.set(frog_ast.Variable(parameter.name), copy.deepcopy(args[index]))
    substitution = visitors.SubstitutionTransformer(ast_map)
    field_value_types: dict[str, Optional[frog_ast.Type]] = {}
    for name, value_type in _field_initializer_types(root).items():
        substituted = None if value_type is None else substitution.transform(value_type)
        field_value_types[name] = (
            substituted if isinstance(substituted, frog_ast.Type) else None
        )
    new_root = substitution.transform(root)
    # Ensure independent copy before mutation — transform may share lists
    new_root = copy.copy(new_root)
    new_root.parameters = []
    if bound:
        # A converting game parameter holds its argument converted to its
        # type, and a written one holds what was last written to it, so each
        # stays a name: a field initialized with the argument, which
        # InstantiationTransformer keeps as a field (a written field is state,
        # F-045; a converting one's initializer type is not recorded, so it
        # counts as converting) and which the forwarding passes do not
        # forward. A field whose initializer reads a written one holds its
        # starting value, so InstantiationTransformer keeps it too (F-384).
        bound_fields: list[frog_ast.Field] = []
        for index in bound:
            parameter = root.parameters[index]
            bound_type = substitution.transform(copy.deepcopy(parameter.type))
            assert isinstance(bound_type, frog_ast.Type)
            bound_fields.append(
                frog_ast.Field(bound_type, parameter.name, copy.deepcopy(args[index]))
            )
        new_root.fields = bound_fields + list(new_root.fields)
    if not isinstance(new_root, frog_ast.Game):
        for field in new_root.fields:
            if field.name in arg_names and field.value != frog_ast.Variable(field.name):
                raise InstantiationCaptureError(
                    f"Cannot instantiate {root.name}: its field '{field.name}' "
                    f"has the same name as '{field.name}' in the instantiation "
                    "arguments, so the argument would be read as the field. "
                    "Rename the field or the argument."
                )
    return visitors.InstantiationTransformer(namespace, field_value_types).transform(
        new_root
    )


def _field_initializer_types(
    root: frog_ast.Game | frog_ast.Scheme | frog_ast.Primitive,
) -> dict[str, Optional[frog_ast.Type]]:
    """The type of each of *root*'s field initializers where it is written,
    from *root*'s parameter and field declarations (None if unknown).

    An initializer is a store into its field (F-356): ``ModInt<q> f = q;``
    with ``q : Int`` holds ``q`` reduced modulo ``q``, so instantiation may
    read the field as its initializer only when the two types agree. The
    type is taken before the arguments replace the parameters, because only
    *root*'s own declarations say what its names are.
    """
    type_map = visitors.NameTypeMap()
    for parameter in root.parameters:
        type_map.set(parameter.name, parameter.type)
    for field in root.fields:
        type_map.set(field.name, field.type)
    return {
        field.name: visitors.expression_type(field.value, type_map)
        for field in root.fields
        if isinstance(field.value, frog_ast.Expression)
        and field.type != frog_ast.SetType()
    }


def instantiated_field_names(
    root: frog_ast.Game,
    args: list[frog_ast.Expression],
    namespace: frog_ast.Namespace,
) -> dict[str, str]:
    """For each field of *root* that ``instantiate(root, args, namespace,
    rename_namespace_fields=True)`` renames, its new name.

    A step assumption names a game's field as written in the game
    (``R(F, q).count``), so it must be put through the same rename to keep
    reading the field."""
    renamed = _avoid_instantiation_capture(root, args, namespace, True)
    return {
        old.name: new.name
        for old, new in zip(root.fields, renamed.fields)
        if old.name != new.name
    }


def rewrite_this_in_scheme(name: str, scheme: frog_ast.Scheme) -> frog_ast.Scheme:
    """Rewrite Variable('this') to Variable(name) in all method bodies."""
    ast_map = frog_ast.ASTMap[frog_ast.ASTNode](identity=False)
    ast_map.set(frog_ast.Variable("this"), frog_ast.Variable(name))
    for index, method in enumerate(scheme.methods):
        scheme.methods[index] = visitors.SubstitutionTransformer(ast_map).transform(
            method
        )
    return scheme


def get_challenger_method_lookup(challenger: frog_ast.Game) -> MethodLookup:
    return dict(
        zip(
            (("challenger", method.signature.name) for method in challenger.methods),
            challenger.methods,
        )
    )


def get_challenger_field_name(name: str) -> str:
    return f"challenger@{name}"


class UnsupportedFieldInitializerError(Exception):
    """A field initializer the engine cannot run in Initialize (F-391)."""


class UnresolvedGameError(Exception):
    """A proof step's game the engine cannot check: a hop that needs it
    fails, with this error's message.

    The inliner's own refusals (`visitors.InliningError`, e.g. a callee
    return inside a loop, F-436) are reported the same way."""


class ChangingTypeNameError(UnresolvedGameError):
    """A game whose types name a variable that changes while the game runs,
    after inlining (F-420).

    The passes compare types by their text and read a store into a declared
    variable as reading nothing of its type, so they rely on every name in a
    type holding a fixed value (the type checker refuses anything else in
    source files, F-367). The inliner keeps that true by binding a callee
    parameter read in a type to a fresh variable, and the passes may not
    break it (`apply_pass`); a game that comes out of inlining with such a
    name anyway is not checked, so no pass can move a write past a store
    that reads the type."""

    def __init__(self, names: list[str]) -> None:
        super().__init__(
            f"after inlining, a type names {', '.join(names)}, which the game "
            "changes; the engine checks a game only when the names in its "
            "types hold fixed values (an engine limit)"
        )
        self.names = names


class InliningLimitError(UnresolvedGameError):
    """A game whose method calls the engine did not finish inlining (F-404).

    The engine inlines one call per round, for at most
    ``_MAX_FIXED_POINT_ITERATIONS`` rounds. A call left after that is read
    by the passes as a call to an opaque method, which always completes and
    changes no state, so it is dropped when its result is unused. But the
    callee's body is known: it may draw from a set that can be empty, which
    does not complete, or change state. So such a game is not resolved, and
    a hop that needs it fails."""

    def __init__(self, rounds: int, call: frog_ast.FuncCall | None) -> None:
        left = f"{call} is still a call" if call is not None else "calls are left"
        super().__init__(
            f"inlining did not finish within {rounds} rounds (one method call "
            f"is inlined per round): {left}. The engine checks a game only "
            "once all its calls are inlined (an engine limit)."
        )
        self.rounds = rounds


def _first_inlinable_call(
    node: frog_ast.ASTNode, lookup: MethodLookup
) -> frog_ast.FuncCall | None:
    found = visitors.SearchVisitor[frog_ast.ASTNode](
        lambda n: isinstance(n, frog_ast.FuncCall)
        and isinstance(n.func, frog_ast.FieldAccess)
        and isinstance(n.func.the_object, frog_ast.Variable)
        and (n.func.the_object.name, n.func.name) in lookup
    ).visit(node)
    assert found is None or isinstance(found, frog_ast.FuncCall)
    return found


def _makes_inlinable_call(node: frog_ast.ASTNode, lookup: MethodLookup) -> bool:
    return _first_inlinable_call(node, lookup) is not None


def inline_calls(
    game: frog_ast.Game,
    lookup: MethodLookup,
    max_rounds: int | None = None,
    prepare: Callable[[frog_ast.Game], frog_ast.Game] | None = None,
) -> frog_ast.Game:
    """Inline the calls to *lookup*'s methods in *game*'s methods, one call
    per round, until none is left.

    *prepare*, when given, rewrites the game before each round:
    ``resolve_step_game`` passes the rewrites that keep the inliner's
    hoisting sound (F-372). A round that changes nothing, *prepare* included,
    ends the loop.

    Raises :class:`InliningLimitError` when calls are still left after
    *max_rounds* rounds (by default ``_MAX_FIXED_POINT_ITERATIONS``): the game
    is then not resolved (F-404). A field initializer is not inlined into
    (``InlineTransformer.transform_field``), so its calls do not count.
    """
    rounds = _MAX_FIXED_POINT_ITERATIONS if max_rounds is None else max_rounds

    def one_round(current: frog_ast.Game) -> frog_ast.Game:
        if prepare is not None:
            current = prepare(current)
        return visitors.InlineTransformer(lookup).transform(current)

    for _ in range(rounds):
        new_game = one_round(game)
        if new_game == game:
            return game
        game = new_game
    if one_round(game) == game:
        return game
    left = next(
        (
            call
            for method in game.methods
            if (call := _first_inlinable_call(method, lookup)) is not None
        ),
        None,
    )
    raise InliningLimitError(rounds, left)


def run_call_initializers_in_initialize(
    game: frog_ast.Game, lookup: MethodLookup
) -> frog_ast.Game:
    """*game* with each field initializer that makes a call the inliner
    inlines (a key of *lookup*) run as an assignment at the start of
    ``Initialize`` instead (F-391).

    The initializers run once, in declaration order, before ``Initialize``
    (ruling Q8), and a method call in one is made once. An initializer has
    no block for the inliner to put the callee's body in, so the field is
    declared without it, holding its type's default, and assigned first
    thing in ``Initialize``: the same value, provided nothing reads the
    field in between. Only a later initializer can, so one that reads a
    moved field moves too, after it; the moved assignments keep the fields'
    order. A game without ``Initialize`` gets ``Void Initialize()``, which
    runs before any oracle, as the initializers do. An ``Initialize``
    parameter named like a moved field, or like a name a moved initializer
    reads, is renamed first so that it does not capture the reference. A
    moved field named by a length, modulus, size or group in a type would
    give the type a different meaning before ``Initialize``: refused.
    """
    moved: list[frog_ast.Field] = []
    moved_names: set[str] = set()
    for field in game.fields:
        if field.value is None:
            continue
        if _makes_inlinable_call(field.value, lookup) or (
            visitors.referenced_variable_names(field.value) & moved_names
        ):
            moved.append(field)
            moved_names.add(field.name)
    if not moved:
        return game
    in_types = sorted(moved_names & structural_rules.size_names(game))
    if in_types:
        raise UnsupportedFieldInitializerError(
            f"field '{in_types[0]}' is initialized by a method call and named"
            " in a type; move the call into Initialize"
        )
    used = set(moved_names)
    assignments: list[frog_ast.Statement] = []
    for field in moved:
        assert field.value is not None
        used |= visitors.referenced_variable_names(field.value)
        assignments.append(
            frog_ast.Assignment(
                None, frog_ast.Variable(field.name), copy.deepcopy(field.value)
            )
        )
    new_game = copy.copy(game)
    new_game.fields = [
        (
            frog_ast.Field(field.type, field.name, None)
            if field.name in moved_names
            else field
        )
        for field in game.fields
    ]
    new_game.methods = list(game.methods)
    if not game.has_method("Initialize"):
        new_game.methods.insert(
            0,
            frog_ast.Method(
                frog_ast.MethodSignature("Initialize", frog_ast.Void(), []),
                frog_ast.Block(assignments),
            ),
        )
        return new_game
    index = next(
        i for i, m in enumerate(game.methods) if m.signature.name == "Initialize"
    )
    initialize = game.methods[index]
    taken = game_names(game)
    rename = {
        param.name: fresh_name(param.name, taken)
        for param in initialize.signature.parameters
        if param.name in used
    }
    signature = copy.copy(initialize.signature)
    signature.parameters = [
        (
            frog_ast.Parameter(param.type, rename[param.name])
            if param.name in rename
            else param
        )
        for param in initialize.signature.parameters
    ]
    block = visitors.rename_value_references(initialize.block, rename)
    new_game.methods[index] = frog_ast.Method(
        signature, frog_ast.Block(assignments) + block
    )
    return new_game


def _get_file_type_for_import(file_name: str) -> frog_ast.FileType:
    """Determine the file type from a file's extension."""
    extension = os.path.splitext(file_name)[1].strip(".")
    return frog_ast.FileType(extension)


def _lemma_mismatch(  # pylint: disable=too-many-arguments,too-many-positional-arguments
    lemma_file: frog_ast.ProofFile,
    lemma_path: str,
    lemma: frog_ast.Lemma,
    proof_file: frog_ast.ProofFile,
    proof_path: str,
    proof_namespace: Optional[frog_ast.Namespace] = None,
) -> advantage.LemmaInstantiation | str:
    """How a verified lemma file establishes its entry, or why it does not.

    The file must not rely on a query cap (``calls <= N``). Its theorem must
    be the entry's notion: the same kind (game or event), game, flag and
    ``at Initialize``; its game must resolve to the
    same imported file; and the entry's arguments must be an instance of the
    theorem's (``advantage.lemma_instantiation``), with every primitive or
    scheme matched on the way resolving to the same file on both sides.
    """
    proven, claimed = lemma_file.theorem, lemma.game
    if lemma_file.max_calls is not None:
        # The lemma holds only for adversaries within its query cap, which
        # the parent's hops do not respect in general (the constructed
        # adversary may query more).
        return (
            f"Lemma file '{lemma.proof_path}' proves '{proven}' only under"
            f" `calls <= {lemma_file.max_calls}`, which a lemma entry cannot"
            f" rely on"
        )
    key_p, key_c = frog_ast.notion_key(proven), frog_ast.notion_key(claimed)
    if type(proven) is not type(claimed) or key_p.name != key_c.name:
        return f"Lemma file '{lemma.proof_path}' proves '{proven}', not '{claimed}'"
    game_name = frog_ast.notion_game(proven).name
    lemma_game_path = _imported_file_path(lemma_file, lemma_path, game_name)
    if lemma_game_path is None or lemma_game_path != _imported_file_path(
        proof_file, proof_path, game_name
    ):
        return (
            f"Lemma file '{lemma.proof_path}' proves '{proven}' about a different"
            f" file named {game_name} than this proof imports"
        )
    match = advantage.lemma_instantiation(
        key_p.args,
        lemma_file.lets,
        lemma_file.sampled_let_names,
        key_c.args,
        proof_file.lets,
        proof_file.sampled_let_names,
        proof_namespace,
    )
    if isinstance(match, str):
        return (
            f"Lemma file '{lemma.proof_path}' proves '{proven}', which does not"
            f" cover '{claimed}': {match}"
        )
    for callee in sorted(match.callees):
        callee_path = _imported_file_path(lemma_file, lemma_path, callee)
        if callee_path is None or callee_path != _imported_file_path(
            proof_file, proof_path, callee
        ):
            return (
                f"Lemma file '{lemma.proof_path}' instantiates a different file"
                f" named {callee} than this proof imports"
            )
    return match


def _imported_file(
    proof_file: frog_ast.ProofFile, proof_path: str, export_name: str
) -> tuple[str, frog_ast.Root] | None:
    """The resolved path and root of the file imported as *export_name*."""
    # pylint: disable=import-outside-toplevel,cyclic-import
    from . import frog_parser

    for imp in proof_file.imports:
        resolved = frog_parser.resolve_import_path(imp.filename, proof_path)
        try:
            root = frog_parser.parse_file(resolved)
        except Exception:  # pylint: disable=broad-exception-caught
            continue
        if (imp.rename or root.get_export_name()) == export_name:
            return os.path.realpath(resolved), root
    return None


def _imported_file_path(
    proof_file: frog_ast.ProofFile, proof_path: str, export_name: str
) -> str | None:
    """The resolved path of the file *proof_file* imports as *export_name*."""
    imported = _imported_file(proof_file, proof_path, export_name)
    return None if imported is None else imported[0]


def verify_proof_file(
    proof_path: str,
    verbosity: Verbosity = Verbosity.QUIET,
    no_diagnose: bool = True,
    skip_lemmas: bool = False,
    skip_bound: bool = False,
) -> frog_ast.ProofFile:
    """Parse, load imports, and verify a proof file. Returns the ProofFile on success."""
    proof_file, _ = _verify_proof_file_with_engine(
        proof_path, verbosity, no_diagnose, skip_lemmas, skip_bound
    )
    return proof_file


def _verify_proof_file_with_engine(  # pylint: disable=too-many-arguments,too-many-positional-arguments
    proof_path: str,
    verbosity: Verbosity = Verbosity.QUIET,
    no_diagnose: bool = True,
    skip_lemmas: bool = False,
    skip_bound: bool = False,
    hop_cache: hop_cache_module.HopCache | None = None,
) -> tuple[frog_ast.ProofFile, "ProofEngine"]:
    """As :func:`verify_proof_file`, also returning the engine (for its bound)."""
    # pylint: disable=import-outside-toplevel,cyclic-import
    from . import frog_parser, semantic_analysis

    proof_file = frog_parser.parse_proof_file(proof_path)
    semantic_analysis.check_well_formed(proof_file, proof_path)

    engine = ProofEngine(
        verbosity,
        no_diagnose=no_diagnose,
        skip_lemmas=skip_lemmas,
        skip_bound=skip_bound,
        hop_cache=hop_cache,
    )

    for imp in proof_file.imports:
        resolved = frog_parser.resolve_import_path(imp.filename, proof_path)
        file_type = _get_file_type_for_import(resolved)
        root: frog_ast.Root
        match file_type:
            case frog_ast.FileType.PRIMITIVE:
                root = frog_parser.parse_primitive_file(resolved)
            case frog_ast.FileType.SCHEME:
                root = frog_parser.parse_scheme_file(resolved)
            case frog_ast.FileType.GAME:
                root = frog_parser.parse_game_file(resolved)
            case _:
                raise FailedProof(f"Cannot import {resolved} in lemma proof")
        name = imp.rename if imp.rename else root.get_export_name()
        engine.add_definition(name, root)

    engine.prove(proof_file, proof_path)
    return proof_file, engine
