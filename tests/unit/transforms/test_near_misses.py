import pytest
from sympy import Symbol
from proof_frog.transforms._base import (
    NearMiss,
    PipelineContext,
    TransformPass,
    deduplicate_near_misses,
)
from proof_frog import frog_parser, frog_ast
from proof_frog.transforms.algebraic import (
    InjectiveEqualitySimplify,
    ModIntSimplification,
    UniformXorSimplification,
    UniformModIntSimplification,
    XorCancellation,
)
from proof_frog.transforms.control_flow import (
    EmptyCollectionField,
    FoldEquivalentReturnBranch,
    FoldLiteralConditions,
    FlagSetToAssignment,
    RemoveEmptyIf,
    BranchElimination,
    GuardConditionSimplification,
    IfToBooleanAssignment,
    IfFalseReturnToConjunction,
    GuardedTrueReturnToCondition,
)
from proof_frog.transforms.inlining import (
    RedundantCopy,
    InlineSingleUseVariable,
    InlineSingleUseField,
    DeduplicateDeterministicCalls,
    ExtractRepeatedTupleAccess,
    HoistDeterministicCallToInitialize,
    InlineMultiUsePureExpression,
)
from proof_frog.transforms.sampling import (
    MergeUniformSamples,
    SplitUniformSamples,
    MergeProductSamples,
    SinkUniformSample,
    SingleCallFieldToLocal,
    CounterGuardedFreshFieldReuse,
)
from proof_frog.transforms.random_functions import (
    ExtractRFCalls,
    LocalRFToUniform,
    DistinctConstRFToUniform,
    FreshInputRFToUniform,
    LazyMapPairToSampledFunction,
    LocalFunctionFieldToLet,
    UniqueRFSimplification,
)
from proof_frog.transforms.structural import (
    RemoveDuplicateFields,
    UniformBijectionElimination,
)
from proof_frog.transforms.tuples import ExpandTuple, SplitBareTupleDeclarations
from proof_frog.transforms.map_iteration import LazyMapScan
from proof_frog.transforms.types import DeadNullGuardElimination
from proof_frog.transforms.alpha_rename import AlphaRename
from proof_frog.transforms.symbolic import SymbolicComputation
from proof_frog.visitors import NameTypeMap


def test_near_miss_dataclass():
    nm = NearMiss(
        transform_name="UniformXorSimplification",
        reason="Variable 'r' used 2 times (need exactly 1)",
        location=None,
        suggestion="Isolate the use of 'r' in a separate intermediate game",
        variable="r",
        method="Encrypt",
    )
    assert nm.transform_name == "UniformXorSimplification"
    assert nm.variable == "r"


def test_pipeline_context_has_near_misses():
    ctx = PipelineContext(
        variables={},
        proof_let_types=None,  # type: ignore[arg-type]
        proof_namespace={},
        subsets_pairs=[],
    )
    assert hasattr(ctx, "near_misses")
    assert ctx.near_misses == []


def test_pipeline_context_near_misses_independent():
    """Each PipelineContext gets its own near_misses list."""
    ctx1 = PipelineContext(
        variables={},
        proof_let_types=None,  # type: ignore[arg-type]
        proof_namespace={},
        subsets_pairs=[],
    )
    ctx2 = PipelineContext(
        variables={},
        proof_let_types=None,  # type: ignore[arg-type]
        proof_namespace={},
        subsets_pairs=[],
    )
    ctx1.near_misses.append(NearMiss("Test", "reason", None, None, None, None))
    assert len(ctx2.near_misses) == 0


def test_deduplicate_near_misses():
    """Near-misses with same (transform, method, variable) are deduplicated."""
    misses = [
        NearMiss("XOR", "reason 1", None, None, "r", "Encrypt"),
        NearMiss("XOR", "reason 2", None, None, "r", "Encrypt"),  # duplicate key
        NearMiss("XOR", "reason 3", None, None, "s", "Encrypt"),  # different variable
        NearMiss(
            "Inline", "reason 4", None, None, "r", "Encrypt"
        ),  # different transform
    ]
    deduped = deduplicate_near_misses(misses)
    assert len(deduped) == 3
    assert deduped[0].reason == "reason 1"
    assert deduped[1].variable == "s"
    assert deduped[2].transform_name == "Inline"


def _make_game(method_body: str) -> object:
    """Parse a minimal game with one method from a method body string."""
    game_src = (
        "Game TestGame() {\n"
        "    BitString<lambda> Encrypt(BitString<lambda> m) {\n"
        f"        {method_body}\n"
        "    }\n"
        "}"
    )
    return frog_parser.parse_game(game_src)


def _make_ctx() -> PipelineContext:
    return PipelineContext(
        variables={},
        proof_let_types=NameTypeMap(),
        proof_namespace={},
        subsets_pairs=[],
    )


def test_xor_near_miss_variable_used_twice():
    """XOR simplification reports near-miss when uniform var is used > 1 time."""
    game = _make_game(
        "BitString<lambda> u <- BitString<lambda>;\n"
        "        BitString<lambda> x = u + m;\n"
        "        return x + u;"
    )
    ctx = _make_ctx()
    xform = UniformXorSimplification()
    result = xform.apply(game, ctx)

    assert result == game  # transform should NOT have fired
    assert len(ctx.near_misses) >= 1
    nm = ctx.near_misses[0]
    assert nm.transform_name == "Uniform XOR Simplification"
    assert "u" in nm.reason
    assert nm.variable == "u"


def test_inline_near_miss_on_int_stored_into_modint():
    """F-356: a declaration that reduces an Int into a ModInt is not inlined,
    and the near miss says why."""
    game = frog_parser.parse_game(
        "Game T(Int q) {\n"
        "    Bool O(Int b, ModInt<q> a) {\n"
        "        ModInt<q> x = b + 1;\n"
        "        return x == a;\n"
        "    }\n"
        "}"
    )
    ctx = _make_ctx()
    assert InlineSingleUseVariable().apply(game, ctx) == game
    misses = [nm for nm in ctx.near_misses if nm.variable == "x"]
    assert len(misses) == 1
    assert misses[0].transform_name == "Inline Single-Use Variable"
    assert "ModInt" in misses[0].reason


@pytest.mark.parametrize("decl", ["ModInt<2> x = 1;", "ModInt<q> x = 0;"])
def test_inline_near_miss_on_int_literal_stored_into_modint(decl):
    """F-375: an integer literal is an Int, even one the modulus represents
    as itself, so a ModInt local holding it is not forwarded as the literal
    (``x + x == x - x`` would become Int arithmetic), and the near miss says
    why."""
    game = frog_parser.parse_game(
        "Game T(Int q) {\n"
        "    Bool O() {\n"
        f"        {decl}\n"
        "        return x + x == x - x;\n"
        "    }\n"
        "}"
    )
    ctx = _make_ctx()
    assert InlineMultiUsePureExpression().apply(game, ctx) == game
    misses = [nm for nm in ctx.near_misses if nm.variable == "x"]
    assert len(misses) == 1
    assert misses[0].transform_name == "Inline Multi-Use Pure Expressions"
    assert "ModInt" in misses[0].reason


def test_near_miss_modint_simplification_keeps_power_of_zero():
    """F-364: a ModInt `x ^ 0` read as a value (here inside a comparison) is
    not rewritten to the Int 1, and the near miss names the power."""
    game = frog_parser.parse_game(
        "Game T(Int q) {\n"
        "    Bool O(ModInt<q> x, ModInt<q> y) {\n"
        "        return x ^ 0 + x ^ 0 == y - y;\n"
        "    }\n"
        "}"
    )
    ctx = _make_ctx()
    result = ModIntSimplification().apply(game, ctx)
    assert "x ^ 0 + x ^ 0 == 0" in str(result)
    misses = [
        nm for nm in ctx.near_misses if nm.transform_name == "ModInt Simplification"
    ]
    assert len(misses) == 2
    assert all("x ^ 0" in nm.reason and nm.method == "O" for nm in misses)


def test_no_near_miss_modint_simplification_power_of_zero_converted():
    """F-364 controls: `x ^ 0` returned as its ModInt type, or multiplied
    into a ModInt operand, is simplified and reports nothing."""
    game = frog_parser.parse_game(
        "Game T(Int q) {\n"
        "    ModInt<q> One(ModInt<q> x) {\n"
        "        return x ^ 0;\n"
        "    }\n"
        "    ModInt<q> Times(ModInt<q> x, ModInt<q> y) {\n"
        "        return x ^ 0 * y;\n"
        "    }\n"
        "}"
    )
    ctx = _make_ctx()
    result = ModIntSimplification().apply(game, ctx)
    assert "return 1;" in str(result)
    assert "return y;" in str(result)
    assert not [
        nm for nm in ctx.near_misses if nm.transform_name == "ModInt Simplification"
    ]


def test_near_miss_modint_simplification_keeps_division_of_zeros():
    """A ModInt division whose operands both reduce to the literal 0 keeps
    them as written (the Int division 0 / 0 is another value), and the near
    miss names the division."""
    game = frog_parser.parse_game(
        "Game T(Int q) {\n"
        "    ModInt<q> O(ModInt<q> x, ModInt<q> y) {\n"
        "        return (x - x) / (y - y);\n"
        "    }\n"
        "}"
    )
    ctx = _make_ctx()
    assert ModIntSimplification().apply(game, ctx) == game
    misses = [
        nm for nm in ctx.near_misses if nm.transform_name == "ModInt Simplification"
    ]
    assert len(misses) == 1
    assert misses[0].method == "O"
    assert "'(x - x) / (y - y)' not simplified" in misses[0].reason
    assert "Int division" in misses[0].reason
    assert misses[0].suggestion is not None
    assert "write the same division in the other game" in misses[0].suggestion


def test_no_near_miss_modint_simplification_division_with_modint_operand():
    game = frog_parser.parse_game(
        "Game T(Int q) {\n"
        "    ModInt<q> O(ModInt<q> x, ModInt<q> y) {\n"
        "        return (x - x) / y;\n"
        "    }\n"
        "}"
    )
    ctx = _make_ctx()
    result = ModIntSimplification().apply(game, ctx)
    assert "return 0 / y;" in str(result)
    assert not [
        nm for nm in ctx.near_misses if nm.transform_name == "ModInt Simplification"
    ]


def test_redundant_copy_near_miss_copy_read_after_overwrite():
    """A copy read after its original is overwritten is kept, and the near
    miss names the copy."""
    game = _make_game(
        "BitString<lambda> old = m;\n"
        "        m = old + m;\n"
        "        return old + m;"
    )
    ctx = _make_ctx()
    assert RedundantCopy().apply(game, ctx) == game
    misses = [nm for nm in ctx.near_misses if nm.variable == "old"]
    assert len(misses) == 1
    assert misses[0].transform_name == "Remove Redundant Copies"
    assert "after 'm' is written" in misses[0].reason


def test_redundant_copy_no_near_miss_when_read_only_in_overwrite():
    """The copy is read only in the value that overwrites the original: the
    pass fires and reports nothing."""
    game = _make_game(
        "BitString<lambda> old = m;\n        m = old + m;\n        return m;"
    )
    ctx = _make_ctx()
    assert RedundantCopy().apply(game, ctx) != game
    assert not ctx.near_misses


def test_xor_no_near_miss_when_no_sample():
    """No near-miss when there's no uniform sample at all."""
    game = _make_game("return m;")
    ctx = _make_ctx()
    UniformXorSimplification().apply(game, ctx)
    assert len(ctx.near_misses) == 0


def test_inline_near_miss_variable_used_twice():
    """Inline single-use reports near-miss when variable used > 1 time."""
    game = _make_game(
        "BitString<lambda> ct = m + m;\n"
        "        BitString<lambda> x = ct + ct;\n"
        "        return x;"
    )
    ctx = _make_ctx()
    InlineSingleUseVariable().apply(game, ctx)

    ct_misses = [nm for nm in ctx.near_misses if nm.variable == "ct"]
    assert len(ct_misses) >= 1
    assert "2" in ct_misses[0].reason or "used" in ct_misses[0].reason.lower()


def test_inline_near_miss_free_var_modified():
    """Inline single-use reports near-miss when free var modified between decl and use."""
    game = _make_game(
        "BitString<lambda> k <- BitString<lambda>;\n"
        "        BitString<lambda> ct = k + m;\n"
        "        k <- BitString<lambda>;\n"
        "        return ct;"
    )
    ctx = _make_ctx()
    InlineSingleUseVariable().apply(game, ctx)

    ct_misses = [nm for nm in ctx.near_misses if nm.variable == "ct"]
    assert len(ct_misses) >= 1
    assert (
        "k" in ct_misses[0].reason.lower() or "modified" in ct_misses[0].reason.lower()
    )


def test_inline_near_miss_free_var_written_inside_use_statement():
    """F-149: a write to a free variable earlier in the branch that holds
    the use blocks the inline, and the near miss names the variable."""
    game = frog_parser.parse_game(
        "Game T() {\n"
        "    Int ctr;\n"
        "    Int O(Bool b) {\n"
        "        Int v = ctr + 1;\n"
        "        if (b) {\n"
        "            ctr = 100;\n"
        "            return v;\n"
        "        }\n"
        "        return 0;\n"
        "    }\n"
        "}"
    )
    ctx = _make_ctx()
    assert InlineSingleUseVariable().apply(game, ctx) == game
    misses = [nm for nm in ctx.near_misses if nm.variable == "v"]
    assert len(misses) == 1
    assert misses[0].transform_name == "Inline Single-Use Variable"
    assert "'ctr'" in misses[0].reason
    assert "inside the statement" in misses[0].reason


def test_inline_no_near_miss_when_branch_writes_other_variable():
    """F-149 control: a write to another variable in the branch neither
    blocks the inline nor reports a near miss."""
    game = frog_parser.parse_game(
        "Game T() {\n"
        "    Int ctr;\n"
        "    Int other;\n"
        "    Int O(Bool b) {\n"
        "        Int v = ctr + 1;\n"
        "        if (b) {\n"
        "            other = 100;\n"
        "            return v;\n"
        "        }\n"
        "        return 0;\n"
        "    }\n"
        "}"
    )
    ctx = _make_ctx()
    assert InlineSingleUseVariable().apply(game, ctx) != game
    assert not [nm for nm in ctx.near_misses if nm.variable == "v"]


def test_extract_tuple_near_miss_shadowed_redeclaration():
    """ExtractRepeatedTupleAccess reports a near-miss (and terminates) when
    the only other occurrence of ``v[i]`` is inside an earlier branch block
    that redeclares ``v``, so it cannot be replaced."""
    game = frog_parser.parse_game(
        """
        Game TestGame() {
            Int Run(Bool choice) {
                if (choice) {
                    [Int, Int] v = [1, 2];
                    return v[1];
                }
                [Int, Int] v = [3, 4];
                return v[1];
            }
        }
        """
    )
    ctx = _make_ctx()
    result = ExtractRepeatedTupleAccess().apply(game, ctx)

    assert result == game  # transform should NOT have fired
    misses = [
        nm
        for nm in ctx.near_misses
        if nm.transform_name == "Extract Repeated Tuple Access"
    ]
    assert len(misses) == 1
    assert misses[0].variable == "v"
    assert "v[1]" in misses[0].reason


def test_extract_slice_near_miss_shadowed_redeclaration():
    """The slice phase of the same pass reports a near-miss (and terminates)
    when the only other occurrence of ``v[A:B]`` is inside an earlier branch
    block that redeclares ``v``."""
    game = frog_parser.parse_game(
        """
        Game TestGame() {
            Int N;
            Int K;
            BitString<K> Run(Bool choice) {
                if (choice) {
                    BitString<N> m <- BitString<N>;
                    return m[0 : K];
                }
                BitString<N> m <- BitString<N>;
                return m[0 : K];
            }
        }
        """
    )
    ctx = _make_ctx()
    result = ExtractRepeatedTupleAccess().apply(game, ctx)

    assert result == game  # transform should NOT have fired
    misses = [
        nm
        for nm in ctx.near_misses
        if nm.transform_name == "Extract Repeated Tuple Access"
    ]
    assert len(misses) == 1
    assert misses[0].variable == "m"
    assert "m[0 : K]" in misses[0].reason


# ---------------------------------------------------------------------------
# UniformModIntSimplification near-miss tests
# ---------------------------------------------------------------------------


def _make_modint_game(method_body: str) -> object:
    """Parse a minimal game with ModInt types."""
    game_src = (
        "Game TestGame() {\n"
        "    ModInt<q> Encrypt(ModInt<q> m) {\n"
        f"        {method_body}\n"
        "    }\n"
        "}"
    )
    return frog_parser.parse_game(game_src)


def test_modint_near_miss_variable_used_twice():
    """ModInt simplification reports near-miss when uniform var used > 1 time."""
    game = _make_modint_game(
        "ModInt<q> u <- ModInt<q>;\n"
        "        ModInt<q> x = u + m;\n"
        "        return x + u;"
    )
    ctx = _make_ctx()
    UniformModIntSimplification().apply(game, ctx)

    assert len(ctx.near_misses) >= 1
    nm = ctx.near_misses[0]
    assert nm.transform_name == "Uniform ModInt Simplification"
    assert "u" in nm.reason
    assert nm.variable == "u"


def test_modint_no_near_miss_when_no_sample():
    """No near-miss when there's no uniform ModInt sample."""
    game = _make_modint_game("return m;")
    ctx = _make_ctx()
    UniformModIntSimplification().apply(game, ctx)
    assert len(ctx.near_misses) == 0


# ---------------------------------------------------------------------------
# XorCancellation near-miss tests
# ---------------------------------------------------------------------------


def test_xor_cancellation_near_miss_modint_context():
    """XOR cancellation reports near-miss when ADD chain is in ModInt context."""
    game_src = (
        "Game TestGame() {\n"
        "    ModInt<q> Compute(ModInt<q> a) {\n"
        "        return a + a;\n"
        "    }\n"
        "}"
    )
    game = frog_parser.parse_game(game_src)
    ctx = _make_ctx()
    XorCancellation().apply(game, ctx)

    assert len(ctx.near_misses) >= 1
    nm = ctx.near_misses[0]
    assert nm.transform_name == "XOR Cancellation"
    assert "modular arithmetic" in nm.reason.lower()


def test_xor_cancellation_no_near_miss_bitstring():
    """No near-miss when ADD chain is in bitstring context (fires normally)."""
    game = _make_game(
        "BitString<lambda> k <- BitString<lambda>;\n" "        return k + k + m;"
    )
    ctx = _make_ctx()
    XorCancellation().apply(game, ctx)
    # Transform should fire, so no near-miss expected
    assert (
        len([nm for nm in ctx.near_misses if nm.transform_name == "XOR Cancellation"])
        == 0
    )


# ---------------------------------------------------------------------------
# BranchElimination near-miss tests
# ---------------------------------------------------------------------------


def test_branch_elimination_near_miss_non_literal_condition():
    """Branch elimination reports near-miss when condition is not a literal."""
    game_src = (
        "Game TestGame() {\n"
        "    BitString<lambda> Encrypt(BitString<lambda> m, Bool b) {\n"
        "        if (b) {\n"
        "            return m;\n"
        "        }\n"
        "        return m;\n"
        "    }\n"
        "}"
    )
    game = frog_parser.parse_game(game_src)
    ctx = _make_ctx()
    BranchElimination().apply(game, ctx)

    assert len(ctx.near_misses) >= 1
    nm = ctx.near_misses[0]
    assert nm.transform_name == "Branch Elimination"
    assert "compile-time constant" in nm.reason.lower()


def test_branch_elimination_no_near_miss_when_no_if():
    """No near-miss when there are no if-statements."""
    game = _make_game("return m;")
    ctx = _make_ctx()
    BranchElimination().apply(game, ctx)
    assert len(ctx.near_misses) == 0


# ---------------------------------------------------------------------------
# InlineSingleUseField near-miss tests
# ---------------------------------------------------------------------------


def test_inline_field_near_miss_cross_method():
    """InlineSingleUseField reports near-miss when a non-pure field with
    local free vars is used across methods."""
    game_src = (
        "Game TestGame() {\n"
        "    Int myfield;\n"
        "    Void Initialize() {\n"
        "        Int x = 42;\n"
        "        myfield = x + 1;\n"
        "    }\n"
        "    Int Query() {\n"
        "        return myfield;\n"
        "    }\n"
        "}"
    )
    game = frog_parser.parse_game(game_src)
    ctx = _make_ctx()
    InlineSingleUseField().apply(game, ctx)

    field_misses = [nm for nm in ctx.near_misses if nm.variable == "myfield"]
    assert len(field_misses) >= 1
    assert "multiple methods" in field_misses[0].reason.lower()


# ---------------------------------------------------------------------------
# LocalRFToUniform near-miss tests
# ---------------------------------------------------------------------------


def test_local_rf_near_miss_called_twice():
    """LocalRFToUniform reports near-miss when RF is called more than once."""
    game_src = (
        "Game TestGame() {\n"
        "    BitString<lambda> Encrypt(BitString<lambda> m) {\n"
        "        Function<BitString<lambda>, BitString<lambda>> RF "
        "<- Function<BitString<lambda>, BitString<lambda>>;\n"
        "        BitString<lambda> a = RF(m);\n"
        "        BitString<lambda> b = RF(m);\n"
        "        return a + b;\n"
        "    }\n"
        "}"
    )
    game = frog_parser.parse_game(game_src)
    ctx = _make_ctx()
    LocalRFToUniform().apply(game, ctx)

    rf_misses = [nm for nm in ctx.near_misses if nm.variable == "RF"]
    assert len(rf_misses) >= 1
    assert "2" in rf_misses[0].reason or "called" in rf_misses[0].reason.lower()


def test_local_rf_no_near_miss_when_no_rf():
    """No near-miss when there's no RF sample."""
    game = _make_game("return m;")
    ctx = _make_ctx()
    LocalRFToUniform().apply(game, ctx)
    assert len(ctx.near_misses) == 0


# ---------------------------------------------------------------------------
# DistinctConstRFToUniform near-miss tests
# ---------------------------------------------------------------------------


def _make_bitstring1_rf_game(body: str) -> object:
    """Parse a game with a BitString<1> Query method for RF-constant tests."""
    src = (
        "Game TestGame() {\n"
        "    BitString<2> Query() {\n"
        f"        {body}\n"
        "    }\n"
        "}"
    )
    return frog_parser.parse_game(src)


def test_distinct_const_rf_near_miss_non_literal_arg():
    """Reports near-miss when an RF argument is not a literal constant."""
    game_src = (
        "Game TestGame() {\n"
        "    BitString<2> Query(BitString<1> x) {\n"
        "        Function<BitString<1>, BitString<1>> RF "
        "<- Function<BitString<1>, BitString<1>>;\n"
        "        return RF(0b0) || RF(x);\n"
        "    }\n"
        "}"
    )
    game = frog_parser.parse_game(game_src)
    ctx = _make_ctx()
    DistinctConstRFToUniform().apply(game, ctx)
    rf_misses = [nm for nm in ctx.near_misses if nm.variable == "RF"]
    assert len(rf_misses) == 1
    assert "literal" in rf_misses[0].reason.lower()


def test_distinct_const_rf_near_miss_duplicate_literal():
    """Reports near-miss when RF is called on duplicate literal constants."""
    game = _make_bitstring1_rf_game(
        "Function<BitString<1>, BitString<1>> RF "
        "<- Function<BitString<1>, BitString<1>>;\n"
        "        return RF(0b0) || RF(0b0);"
    )
    ctx = _make_ctx()
    DistinctConstRFToUniform().apply(game, ctx)
    rf_misses = [nm for nm in ctx.near_misses if nm.variable == "RF"]
    assert len(rf_misses) == 1
    assert "duplicate" in rf_misses[0].reason.lower()


def test_distinct_const_rf_no_near_miss_when_fires():
    """No near-miss when the transform successfully fires."""
    game = _make_bitstring1_rf_game(
        "Function<BitString<1>, BitString<1>> RF "
        "<- Function<BitString<1>, BitString<1>>;\n"
        "        return RF(0b0) || RF(0b1);"
    )
    ctx = _make_ctx()
    DistinctConstRFToUniform().apply(game, ctx)
    rf_misses = [nm for nm in ctx.near_misses if nm.variable == "RF"]
    assert len(rf_misses) == 0


# ---------------------------------------------------------------------------
# UniqueRFSimplification near-miss tests
# ---------------------------------------------------------------------------


def _unique_rf_game(body: str) -> frog_ast.Game:
    return frog_parser.parse_game(f"""
        Game G() {{
            Set<BitString<8>> S;
            Function<BitString<8>, BitString<16>> RF;
            Void Initialize() {{
                RF <- Function<BitString<8>, BitString<16>>;
            }}
            BitString<16> Query(BitString<8> c, Bool b, Set<BitString<8>> E) {{
                {body}
                BitString<16> z = RF(r);
                return z;
            }}
        }}
        """)


def _unique_rf_misses(game: frog_ast.Game, ctx: PipelineContext) -> list[NearMiss]:
    UniqueRFSimplification().apply(game, ctx)
    return [
        nm for nm in ctx.near_misses if nm.transform_name == "Unique RF Simplification"
    ]


@pytest.mark.parametrize(
    "write",
    [
        "if (b) { r = c; }",
        "for (Int i = 0 to 2) { r = c; }",
        "for (BitString<8> r in E) { c = r; }",
        "BitString<8> r;",
        "Set<BitString<8>> L; r <-uniq[L] BitString<8>;",
    ],
)
def test_unique_rf_near_miss_on_written_draw(write: str) -> None:
    game = _unique_rf_game(f"BitString<8> r <-uniq[S] BitString<8>; {write}")
    misses = _unique_rf_misses(game, _make_ctx())
    assert len(misses) == 1
    assert misses[0].method == "Query"
    assert "'RF'" in misses[0].reason and "<-uniq[S]" in misses[0].reason


def test_unique_rf_near_miss_after_alpha_rename() -> None:
    """The local has an `__aN__` name by the time the pass runs.  The
    near-miss names the function and set instead, and leaves `variable` unset
    because canonical diffs rename fields."""
    ctx = _make_ctx()
    game = _unique_rf_game("BitString<8> r <-uniq[S] BitString<8>; if (b) { r = c; }")
    game = AlphaRename().apply(game, ctx)
    misses = _unique_rf_misses(game, ctx)
    assert len(misses) == 1
    assert misses[0].variable is None
    assert "__a" not in misses[0].reason


@pytest.mark.parametrize(
    "body",
    [
        "BitString<8> r <-uniq[S] BitString<8>;",
        "BitString<8> r <-uniq[S] BitString<8>; if (b) { c = r; }",
        "BitString<8> r <-uniq[S] BitString<8>; r = c; r <-uniq[S] BitString<8>;",
    ],
)
def test_unique_rf_no_near_miss_when_fires(body: str) -> None:
    assert not _unique_rf_misses(_unique_rf_game(body), _make_ctx())


def test_unique_rf_no_near_miss_without_draw() -> None:
    """A call on a plain sample was never a fresh query."""
    game = _unique_rf_game("BitString<8> r <- BitString<8>; if (b) { r = c; }")
    assert not _unique_rf_misses(game, _make_ctx())


def test_unique_rf_no_near_miss_on_self_assignment() -> None:
    """`r = RF(r)` reads the drawn `r` before it writes `r`, so the call is a
    fresh query: the pass fires and reports no write."""
    game = frog_parser.parse_game("""
        Game G() {
            Set<BitString<8>> S;
            Function<BitString<8>, BitString<8>> RF;
            Void Initialize() {
                RF <- Function<BitString<8>, BitString<8>>;
            }
            BitString<8> Query() {
                BitString<8> r <-uniq[S] BitString<8>;
                r = RF(r);
                return r;
            }
        }
        """)
    ctx = _make_ctx()
    assert UniqueRFSimplification().apply(game, ctx) != game
    assert not [
        nm for nm in ctx.near_misses if nm.transform_name == "Unique RF Simplification"
    ]


# ---------------------------------------------------------------------------
# ExtractRFCalls near-miss tests
# ---------------------------------------------------------------------------


def _extract_rf_misses(body: str) -> list[NearMiss]:
    game = frog_parser.parse_game(f"""
        Game G() {{
            Set<BitString<8>> S;
            Function<BitString<8>, BitString<8>> RF;
            Void Initialize() {{
                RF <- Function<BitString<8>, BitString<8>>;
            }}
            BitString<8> Query(BitString<8> c, Bool b) {{
                {body}
            }}
        }}
        """)
    ctx = _make_ctx()
    ExtractRFCalls().apply(game, ctx)
    return [nm for nm in ctx.near_misses if nm.transform_name == "Extract RF Calls"]


@pytest.mark.parametrize(
    "body",
    [
        "BitString<8> r <-uniq[S] BitString<8>; "
        "if (b) { r = c; return c + RF(r); } return c;",
        "BitString<8> r <-uniq[S] BitString<8>; "
        "if (b) { return c + RF(r); } return c;",
        "BitString<8> r <-uniq[S] BitString<8>; "
        "for (Int i = 0 to 2) { c = c + RF(r); } return c;",
    ],
)
def test_extract_rf_near_miss_on_unhoisted_call(body: str) -> None:
    misses = _extract_rf_misses(body)
    assert len(misses) == 1
    assert misses[0].method == "Query"
    assert misses[0].variable is None
    assert "'RF'" in misses[0].reason


@pytest.mark.parametrize(
    "body",
    [
        # The call is in the statement itself and is hoisted.
        "BitString<8> r <-uniq[S] BitString<8>; return c + RF(r);",
        "BitString<8> r <-uniq[S] BitString<8>; "
        "if (RF(r) == c) { return c; } return r;",
        # No `<-uniq` draw for UniqueRFSimplification to pair the call with.
        "if (b) { return c + RF(c); } return c;",
    ],
)
def test_extract_rf_no_near_miss(body: str) -> None:
    assert not _extract_rf_misses(body)


# ---------------------------------------------------------------------------
# DeduplicateDeterministicCalls near-miss tests
# ---------------------------------------------------------------------------


def _make_nondet_namespace() -> dict:
    """Namespace with primitive G whose ``evaluate`` is NOT deterministic."""
    prim = frog_parser.parse_primitive_file("""
        Primitive G(Int n) {
            BitString<n> evaluate(BitString<n> x);
        }
        """)
    return {"G": prim}


def _make_det_namespace() -> dict:
    """Namespace with primitive G whose ``evaluate`` is deterministic."""
    prim = frog_parser.parse_primitive_file("""
        Primitive G(Int n) {
            deterministic BitString<n> evaluate(BitString<n> x);
        }
        """)
    return {"G": prim}


def test_dedup_near_miss_nondeterministic_duplicates():
    """DeduplicateDeterministicCalls reports near-miss for duplicate
    non-deterministic calls."""
    game_src = (
        "Game TestGame() {\n"
        "    BitString<n> Compute(BitString<n> k) {\n"
        "        return [G.evaluate(k), G.evaluate(k)];\n"
        "    }\n"
        "}"
    )
    game = frog_parser.parse_game(game_src)
    ctx = PipelineContext(
        variables={},
        proof_let_types=NameTypeMap(),
        proof_namespace=_make_nondet_namespace(),
        subsets_pairs=[],
    )
    DeduplicateDeterministicCalls().apply(game, ctx)

    dedup_misses = [
        nm
        for nm in ctx.near_misses
        if nm.transform_name == "Deduplicate Deterministic Calls"
    ]
    assert len(dedup_misses) >= 1
    assert "not annotated deterministic" in dedup_misses[0].reason


def test_dedup_no_near_miss_when_deterministic():
    """No near-miss when duplicates ARE deterministic (transform fires)."""
    game_src = (
        "Game TestGame() {\n"
        "    BitString<n> Compute(BitString<n> k) {\n"
        "        return [G.evaluate(k), G.evaluate(k)];\n"
        "    }\n"
        "}"
    )
    game = frog_parser.parse_game(game_src)
    ctx = PipelineContext(
        variables={},
        proof_let_types=NameTypeMap(),
        proof_namespace=_make_det_namespace(),
        subsets_pairs=[],
    )
    DeduplicateDeterministicCalls().apply(game, ctx)

    dedup_misses = [
        nm
        for nm in ctx.near_misses
        if nm.transform_name == "Deduplicate Deterministic Calls"
    ]
    assert len(dedup_misses) == 0


def test_dedup_near_miss_nondeterministic_argument():
    """F-363: equal deterministic calls whose argument draws fresh coins are
    not merged, and the pass says why."""
    prim = frog_parser.parse_primitive_file("""
        Primitive R(Int q) {
            ModInt<q> Draw();
            deterministic ModInt<q> Det(ModInt<q> x);
        }
        """)
    game_src = (
        "Game TestGame(Int q) {\n"
        "    [ModInt<q>, ModInt<q>] Compute() {\n"
        "        return [R.Det(R.Draw()), R.Det(R.Draw())];\n"
        "    }\n"
        "}"
    )
    game = frog_parser.parse_game(game_src)
    ctx = PipelineContext(
        variables={},
        proof_let_types=NameTypeMap(),
        proof_namespace={"R": prim},
        subsets_pairs=[],
    )
    result = DeduplicateDeterministicCalls().apply(game, ctx)

    assert result == frog_parser.parse_game(game_src)
    dedup_misses = [
        nm
        for nm in ctx.near_misses
        if nm.transform_name == "Deduplicate Deterministic Calls"
    ]
    assert len(dedup_misses) == 1
    assert "R.Det(R.Draw())" in dedup_misses[0].reason
    assert "not annotated deterministic" in dedup_misses[0].reason
    assert dedup_misses[0].suggestion is not None


def _dedup_written_misses(body: str) -> list:
    game_src = (
        "Game TestGame() {\n"
        "    [BitString<n>, BitString<n>] Compute(BitString<n> k) {\n"
        f"        {body}\n"
        "    }\n"
        "}"
    )
    game = frog_parser.parse_game(game_src)
    ctx = PipelineContext(
        variables={},
        proof_let_types=NameTypeMap(),
        proof_namespace=_make_det_namespace(),
        subsets_pairs=[],
    )
    DeduplicateDeterministicCalls().apply(game, ctx)
    return [
        nm
        for nm in ctx.near_misses
        if nm.transform_name == "Deduplicate Deterministic Calls"
        and "may be written between the calls" in nm.reason
    ]


def test_dedup_near_miss_argument_written_in_loop():
    """F-385: two equal deterministic calls in a loop that writes their
    argument are not merged, and the pass says why."""
    misses = _dedup_written_misses(
        "BitString<n> a = k; BitString<n> b = k;"
        " for (Int i = 0 to 1) { a = G.evaluate(k); k = a; b = G.evaluate(k); }"
        " return [a, b];"
    )
    assert misses
    assert "G.evaluate(k)" in misses[0].reason
    assert misses[0].suggestion is not None


def test_dedup_no_written_near_miss_when_argument_stable():
    """No such near miss when the loop never writes the argument (the calls
    merge)."""
    assert not _dedup_written_misses(
        "BitString<n> a = k; BitString<n> b = k;"
        " for (Int i = 0 to 1) { a = G.evaluate(k); b = G.evaluate(k); }"
        " return [a, b];"
    )


# --- Uniform Bijection Elimination near-miss tests ---


def _make_bijection_ctx(
    primitives: dict[str, str] | None = None,
) -> PipelineContext:
    ns: dict[str, frog_ast.Primitive | None] = {}
    if primitives:
        for name, src in primitives.items():
            ns[name] = frog_parser.parse_primitive_file(src)
    return PipelineContext(
        variables={},
        proof_let_types=NameTypeMap(),
        proof_namespace=ns,
        subsets_pairs=[],
    )


def test_bijection_near_miss_mixed_uses():
    """Near-miss when uniform var has some qualifying wraps but also bare uses."""
    game = frog_parser.parse_game(
        "Game TestGame() {\n"
        "    BitString<256> Compute() {\n"
        "        BitString<256> x <- BitString<256>;\n"
        "        BitString<256> a = K.Encode(x);\n"
        "        return x;\n"
        "    }\n"
        "}"
    )
    ctx = _make_bijection_ctx(
        {
            "K": (
                "Primitive K() {"
                "  deterministic injective BitString<256> Encode(BitString<256> v);"
                "}"
            )
        }
    )
    UniformBijectionElimination().apply(game, ctx)

    bijection_misses = [
        nm
        for nm in ctx.near_misses
        if nm.transform_name == "Uniform Bijection Elimination"
    ]
    assert len(bijection_misses) == 1
    assert bijection_misses[0].variable == "x"
    assert "1 of 2" in bijection_misses[0].reason


def test_bijection_no_near_miss_when_eligible():
    """No near-miss when transform fires (all uses are qualifying wraps)."""
    game = frog_parser.parse_game(
        "Game TestGame() {\n"
        "    BitString<256> Compute() {\n"
        "        BitString<256> x <- BitString<256>;\n"
        "        return K.Encode(x);\n"
        "    }\n"
        "}"
    )
    ctx = _make_bijection_ctx(
        {
            "K": (
                "Primitive K() {"
                "  deterministic injective BitString<256> Encode(BitString<256> v);"
                "}"
            )
        }
    )
    UniformBijectionElimination().apply(game, ctx)

    bijection_misses = [
        nm
        for nm in ctx.near_misses
        if nm.transform_name == "Uniform Bijection Elimination"
    ]
    assert len(bijection_misses) == 0


def test_bijection_no_near_miss_when_no_wraps():
    """No near-miss when there are zero qualifying wraps (nothing close)."""
    game = frog_parser.parse_game(
        "Game TestGame() {\n"
        "    BitString<256> Compute() {\n"
        "        BitString<256> x <- BitString<256>;\n"
        "        return x;\n"
        "    }\n"
        "}"
    )
    ctx = _make_bijection_ctx({})
    UniformBijectionElimination().apply(game, ctx)

    bijection_misses = [
        nm
        for nm in ctx.near_misses
        if nm.transform_name == "Uniform Bijection Elimination"
    ]
    assert len(bijection_misses) == 0


def _make_hoist_ctx() -> PipelineContext:
    prim = frog_parser.parse_primitive_file("""
        Primitive G(Int n) {
            deterministic BitString<n> evaluate(BitString<n> x);
        }
        """)
    return PipelineContext(
        variables={},
        proof_let_types=NameTypeMap(),
        proof_namespace={"G": prim, "GG": prim},
        subsets_pairs=[],
    )


def test_hoist_near_miss_field_reassigned_in_oracle():
    """Hoist reports a near-miss when an arg-field is reassigned outside Initialize."""
    game = frog_parser.parse_game("""
        Game Foo(G GG) {
            BitString<n> seed;
            Void Initialize() {
                seed <- BitString<n>;
            }
            BitString<n> Get1() {
                return GG.evaluate(seed);
            }
            Void Reset() {
                seed <- BitString<n>;
            }
        }
        """)
    ctx = _make_hoist_ctx()
    HoistDeterministicCallToInitialize().apply(game, ctx)

    hoist_misses = [
        nm
        for nm in ctx.near_misses
        if nm.transform_name == "Hoist Deterministic Call to Initialize"
    ]
    assert len(hoist_misses) >= 1
    nm = hoist_misses[0]
    assert "seed" in nm.reason


def test_hoist_no_near_miss_when_hoisting_succeeds():
    """No near-miss is reported when the transform fires."""
    game = frog_parser.parse_game("""
        Game Foo(G GG) {
            BitString<n> seed;
            Void Initialize() {
                seed <- BitString<n>;
            }
            BitString<n> Get1() {
                return GG.evaluate(seed);
            }
            BitString<n> Get2() {
                return GG.evaluate(seed);
            }
        }
        """)
    ctx = _make_hoist_ctx()
    HoistDeterministicCallToInitialize().apply(game, ctx)

    hoist_misses = [
        nm
        for nm in ctx.near_misses
        if nm.transform_name == "Hoist Deterministic Call to Initialize"
    ]
    assert len(hoist_misses) == 0


from proof_frog.transforms.random_functions import LazyMapToSampledFunction


def _lazy_map_ctx() -> PipelineContext:
    return PipelineContext(
        variables={},
        proof_let_types=NameTypeMap(),
        proof_namespace={},
        subsets_pairs=[],
    )


def test_lazy_map_near_miss_cardinality_use() -> None:
    game = frog_parser.parse_game("""
        Game G() {
            Map<BitString<8>, BitString<16>> T;
            Int Size() {
                return |T|;
            }
            BitString<16> Hash(BitString<8> x) {
                if (x in T) {
                    return T[x];
                }
                BitString<16> s <- BitString<16>;
                T[x] = s;
                return s;
            }
        }
        """)
    ctx = _lazy_map_ctx()
    result = LazyMapToSampledFunction().apply(game, ctx)
    assert result == game
    assert any(
        nm.transform_name == "Lazy Map To Sampled Function"
        and nm.method == "Size"
        and nm.variable == "T"
        for nm in ctx.near_misses
    )


def test_lazy_map_near_miss_explicit_initialize() -> None:
    game = frog_parser.parse_game("""
        Game G() {
            Map<BitString<8>, BitString<16>> T;
            Void Initialize() {
                T[0b00000000] = 0b0000000000000000;
            }
            BitString<16> Hash(BitString<8> x) {
                if (x in T) {
                    return T[x];
                }
                BitString<16> s <- BitString<16>;
                T[x] = s;
                return s;
            }
        }
        """)
    ctx = _lazy_map_ctx()
    LazyMapToSampledFunction().apply(game, ctx)
    assert any(
        nm.transform_name == "Lazy Map To Sampled Function"
        and nm.method == "Initialize"
        and nm.variable == "T"
        for nm in ctx.near_misses
    )


def test_lazy_map_no_near_miss_when_no_idiom() -> None:
    game = frog_parser.parse_game("""
        Game G() {
            Map<BitString<8>, BitString<16>> T;
            Int Size() {
                return |T|;
            }
        }
        """)
    ctx = _lazy_map_ctx()
    LazyMapToSampledFunction().apply(game, ctx)
    assert not any(
        nm.transform_name == "Lazy Map To Sampled Function" for nm in ctx.near_misses
    )


from proof_frog.transforms.map_iteration import LazyMapScan


def _lazy_scan_ctx() -> PipelineContext:
    return PipelineContext(
        variables={},
        proof_let_types=NameTypeMap(),
        proof_namespace={},
        subsets_pairs=[],
    )


def test_lazy_scan_near_miss_if_with_else() -> None:
    game = frog_parser.parse_game("""
        Game G() {
            Map<BitString<8>, BitString<16>> M;
            BitString<16> Oracle(BitString<8> arg) {
                for ([BitString<8>, BitString<16>] e in M.entries) {
                    if (e[0] == arg) {
                        return e[1];
                    } else {
                        return 0b0000000000000000;
                    }
                }
                return 0b0000000000000000;
            }
        }
        """)
    ctx = _lazy_scan_ctx()
    result = LazyMapScan().apply(game, ctx)
    assert result == game
    assert any(
        nm.transform_name == "Lazy Map Scan"
        and nm.method == "Oracle"
        and nm.variable == "M"
        and "else" in nm.reason
        for nm in ctx.near_misses
    )


def test_lazy_scan_near_miss_key_references_loop_var() -> None:
    game = frog_parser.parse_game("""
        Game G() {
            Map<BitString<8>, BitString<8>> M;
            BitString<8> Oracle() {
                for ([BitString<8>, BitString<8>] e in M.entries) {
                    if (e[0] == e[1]) {
                        return e[0];
                    }
                }
                return 0b00000000;
            }
        }
        """)
    ctx = _lazy_scan_ctx()
    LazyMapScan().apply(game, ctx)
    assert any(
        nm.transform_name == "Lazy Map Scan"
        and nm.method == "Oracle"
        and "loop variable" in nm.reason
        for nm in ctx.near_misses
    )


def test_lazy_scan_no_near_miss_when_no_scan() -> None:
    game = frog_parser.parse_game("""
        Game G() {
            Map<BitString<8>, BitString<16>> M;
            Int Size() {
                return |M|;
            }
        }
        """)
    ctx = _lazy_scan_ctx()
    LazyMapScan().apply(game, ctx)
    assert not any(nm.transform_name == "Lazy Map Scan" for nm in ctx.near_misses)


_TRAPDOOR_TEST_PRIMITIVE_SRC = """
Primitive T(Set I, Set Y) {
    Set Input = I;
    Set Image = Y;
    deterministic injective Bool Test(Input x, Image y);
}
"""


_NON_INJECTIVE_PRIMITIVE_SRC = """
Primitive T(Set I, Set Y) {
    Set Input = I;
    Set Image = Y;
    deterministic Bool Test(Input x, Image y);
}
"""


def _register_primitive(ctx: PipelineContext, src: str) -> None:
    prim = frog_parser.parse_string(src, frog_ast.FileType.PRIMITIVE)
    ctx.proof_namespace[prim.name] = prim
    ctx.proof_namespace["TT"] = prim


def test_lazy_scan_injective_near_miss_not_injective() -> None:
    game = frog_parser.parse_game("""
        Game G(T TT) {
            Map<TT.Image, BitString<8>> M;
            BitString<8> Oracle(TT.Input c) {
                for ([TT.Image, BitString<8>] e in M.entries) {
                    if (TT.Test(c, e[0])) {
                        return e[1];
                    }
                }
                return 0b00000000;
            }
        }
        """)
    ctx = _lazy_scan_ctx()
    _register_primitive(ctx, _NON_INJECTIVE_PRIMITIVE_SRC)
    LazyMapScan().apply(game, ctx)
    assert any(
        nm.transform_name == "Lazy Map Scan"
        and nm.method == "Oracle"
        and nm.variable == "M"
        and "not annotated injective" in nm.reason
        for nm in ctx.near_misses
    )


def test_lazy_scan_injective_near_miss_callee_not_primitive() -> None:
    game = frog_parser.parse_game("""
        Game G() {
            Map<BitString<8>, BitString<8>> M;
            BitString<8> Oracle(BitString<8> c) {
                for ([BitString<8>, BitString<8>] e in M.entries) {
                    if (TT.Test(c, e[0])) {
                        return e[1];
                    }
                }
                return 0b00000000;
            }
        }
        """)
    ctx = _lazy_scan_ctx()
    LazyMapScan().apply(game, ctx)
    assert any(
        nm.transform_name == "Lazy Map Scan"
        and nm.method == "Oracle"
        and "not a primitive method" in nm.reason
        for nm in ctx.near_misses
    )


def test_lazy_scan_injective_no_near_miss_when_valid() -> None:
    game = frog_parser.parse_game("""
        Game G(T TT) {
            Map<TT.Image, BitString<8>> M;
            BitString<8> Oracle(TT.Input c) {
                for ([TT.Image, BitString<8>] e in M.entries) {
                    if (TT.Test(c, e[0])) {
                        return e[1];
                    }
                }
                return 0b00000000;
            }
        }
        """)
    ctx = _lazy_scan_ctx()
    _register_primitive(ctx, _TRAPDOOR_TEST_PRIMITIVE_SRC)
    LazyMapScan().apply(game, ctx)
    assert not any(nm.transform_name == "Lazy Map Scan" for nm in ctx.near_misses)


# --- MapKeyReindex near-miss tests --------------------------------------------


from proof_frog.transforms.map_reindex import MapKeyReindex  # noqa: E402


def _ctx_for_map_reindex(prim_src: str) -> PipelineContext:
    prim = frog_parser.parse_string(prim_src, frog_ast.FileType.PRIMITIVE)
    return PipelineContext(
        variables={},
        proof_let_types=NameTypeMap(),
        proof_namespace={"T": prim, "TT": prim},
        subsets_pairs=[],
    )


def test_map_key_reindex_near_miss_non_injective():
    prim_src = """
    Primitive T(Set I, Set Y) {
        Set Input = I;
        Set Image = Y;
        deterministic Image Eval(Input x);
    }
    """
    game_src = """
    Game G(T TT) {
        Map<TT.Input, BitString<16>> M;
        Void Store(TT.Input a, BitString<16> s) { M[a] = s; }
        BitString<16>? Lookup(TT.Input a) {
            if (TT.Eval(a) in M) { return M[TT.Eval(a)]; }
            return None;
        }
    }
    """
    ctx = _ctx_for_map_reindex(prim_src)
    game = frog_parser.parse_game(game_src)
    MapKeyReindex().apply(game, ctx)
    misses = [nm for nm in ctx.near_misses if nm.transform_name == "Map Key Reindex"]
    assert misses, "expected a near-miss for non-injective f"
    assert any("injective" in nm.reason for nm in misses)



def test_map_key_reindex_near_miss_context_arg_uniq_insertion():
    """F-424: a <-uniq[K] draw outside Initialize writes the context arg K."""
    prim_src = """
    Primitive T() {
        deterministic injective BitString<8> Eval(Set<BitString<8>> K, BitString<8> x);
    }
    """
    game_src = """
    Game G(T TT) {
        Set<BitString<8>> K;
        Map<BitString<8>, BitString<16>> M;
        Void Store(BitString<8> a, BitString<16> s) { M[a] = s; }
        Void Grow() { BitString<8> r <-uniq[K] BitString<8>; }
        BitString<16>? Scan(BitString<8> y) {
            for ([BitString<8>, BitString<16>] e in M.entries) {
                if (TT.Eval(K, e[0]) == y) { return e[1]; }
            }
            return None;
        }
    }
    """
    ctx = _ctx_for_map_reindex(prim_src)
    game = frog_parser.parse_game(game_src)
    assert MapKeyReindex().apply(game, ctx) == game
    misses = [nm for nm in ctx.near_misses if nm.transform_name == "Map Key Reindex"]
    assert any("context arg is mutated outside Initialize" in nm.reason for nm in misses)

def test_map_key_reindex_near_miss_non_deterministic():
    prim_src = """
    Primitive T(Set I, Set Y) {
        Set Input = I;
        Set Image = Y;
        injective Image Eval(Input x);
    }
    """
    game_src = """
    Game G(T TT) {
        Map<TT.Input, BitString<16>> M;
        Void Store(TT.Input a, BitString<16> s) { M[a] = s; }
        BitString<16>? Lookup(TT.Input a) {
            if (TT.Eval(a) in M) { return M[TT.Eval(a)]; }
            return None;
        }
    }
    """
    ctx = _ctx_for_map_reindex(prim_src)
    game = frog_parser.parse_game(game_src)
    MapKeyReindex().apply(game, ctx)
    misses = [nm for nm in ctx.near_misses if nm.transform_name == "Map Key Reindex"]
    assert misses, "expected a near-miss for non-deterministic f"
    assert any("deterministic" in nm.reason for nm in misses)


def test_map_key_reindex_near_miss_bare_e0():
    prim_src = """
    Primitive T(Set I, Set Y) {
        Set Input = I;
        Set Image = Y;
        deterministic injective Image Eval(Input x);
    }
    """
    game_src = """
    Game G(T TT) {
        Map<TT.Input, BitString<16>> M;
        Void Store(TT.Input a, BitString<16> s) { M[a] = s; }
        TT.Input Leak() {
            for ([TT.Input, BitString<16>] e in M.entries) {
                return e[0];
            }
            return 0;
        }
    }
    """
    ctx = _ctx_for_map_reindex(prim_src)
    game = frog_parser.parse_game(game_src)
    MapKeyReindex().apply(game, ctx)
    misses = [nm for nm in ctx.near_misses if nm.transform_name == "Map Key Reindex"]
    assert misses, "expected a near-miss for bare e[0] use"
    assert any("e[0]" in nm.reason or "wrapper" in nm.reason for nm in misses)


_MAP_REINDEX_SAME_TYPE_PRIMITIVE = """
Primitive T() {
    deterministic injective BitString<8> Eval(BitString<8> x);
}
"""


_MAP_REINDEX_SCAN = """
    Bool Scan(BitString<8> y) {
        for ([BitString<8>, Int] e in M.entries) {
            if (TT.Eval(e[0]) == y) { return true; }
        }
        return false;
    }
"""


def _map_reindex_misses(*methods: str) -> list[NearMiss]:
    body = "\n".join(methods)
    game = frog_parser.parse_game(f"""
        Game G(T TT) {{
            Map<BitString<8>, Int> M;
            {body}
        }}
        """)
    ctx = _ctx_for_map_reindex(_MAP_REINDEX_SAME_TYPE_PRIMITIVE)
    assert MapKeyReindex().apply(game, ctx) == game
    return [nm for nm in ctx.near_misses if nm.transform_name == "Map Key Reindex"]


def test_map_key_reindex_near_miss_raw_write_with_wrapped_read():
    misses = _map_reindex_misses(
        "Void Store(BitString<8> a) { M[a] = 0; }",
        "Bool Has(BitString<8> b) { return TT.Eval(b) in M; }",
    )
    assert len(misses) == 1
    assert misses[0].method == "Store"
    assert misses[0].variable == "M"
    assert "in 'Has' already applies the wrapper" in misses[0].reason


def test_map_key_reindex_near_miss_scan_with_wrapped_write():
    misses = _map_reindex_misses(
        "Void Put(BitString<8> b) { M[TT.Eval(b)] = 0; }",
        _MAP_REINDEX_SCAN,
    )
    assert len(misses) == 1
    assert misses[0].method == "Scan"
    assert "in 'Put' already applies the wrapper" in misses[0].reason


def test_map_key_reindex_near_miss_map_used_whole():
    misses = _map_reindex_misses(
        "Void Store(BitString<8> a) { M[a] = 0; }",
        "Map<BitString<8>, Int> Dump() { return M; }",
        _MAP_REINDEX_SCAN,
    )
    assert len(misses) == 1
    assert misses[0].method == "Dump"
    assert misses[0].variable == "M"
    assert "used other than through" in misses[0].reason


def test_map_key_reindex_near_miss_loop_tuple_used_whole():
    misses = _map_reindex_misses(
        "Void Store(BitString<8> a) { M[a] = 0; }",
        """
        [BitString<8>, Int]? Leak() {
            for ([BitString<8>, Int] e in M.entries) { return e; }
            return None;
        }
        """,
        _MAP_REINDEX_SCAN,
    )
    assert len(misses) == 1
    assert misses[0].method == "Leak"
    assert "loop tuple 'e'" in misses[0].reason


_MAP_REINDEX_KEYED_PRIMITIVE = """
Primitive T() {
    deterministic injective BitString<8> Eval(BitString<8> k, BitString<8> x);
}
"""


def _map_reindex_keyed_misses(*methods: str) -> list[NearMiss]:
    body = "\n".join(methods)
    game = frog_parser.parse_game(f"""
        Game G(T TT) {{
            BitString<8> k;
            Map<BitString<8>, Int> M;
            {body}
            Bool Scan(BitString<8> y) {{
                for ([BitString<8>, Int] e in M.entries) {{
                    if (TT.Eval(k, e[0]) == y) {{ return true; }}
                }}
                return false;
            }}
        }}
        """)
    ctx = _ctx_for_map_reindex(_MAP_REINDEX_KEYED_PRIMITIVE)
    assert MapKeyReindex().apply(game, ctx) == game
    return [nm for nm in ctx.near_misses if nm.transform_name == "Map Key Reindex"]


def test_map_key_reindex_near_miss_initialize_write_before_context_arg():
    misses = _map_reindex_keyed_misses(
        "Void Initialize() { BitString<8> z = 0^8; M[z] = 0; k <- BitString<8>; }"
    )
    assert len(misses) == 1
    assert misses[0].method == "Initialize"
    assert "'k'" in misses[0].reason
    assert "before it is set" in misses[0].reason


def test_map_key_reindex_near_miss_context_arg_shadowed():
    misses = _map_reindex_keyed_misses(
        "Void Initialize() { k <- BitString<8>; }",
        "Void Store(BitString<8> a, BitString<8> k) { M[a] = 0; }",
    )
    assert len(misses) == 1
    assert misses[0].method == "Store"
    assert "binds a local named 'k'" in misses[0].reason


def test_map_key_reindex_no_near_miss_when_reindexed():
    game = frog_parser.parse_game(f"""
        Game G(T TT) {{
            Map<BitString<8>, Int> M;
            Void Store(BitString<8> a) {{ M[a] = 0; }}
            {_MAP_REINDEX_SCAN}
        }}
        """)
    ctx = _ctx_for_map_reindex(_MAP_REINDEX_SAME_TYPE_PRIMITIVE)
    assert MapKeyReindex().apply(game, ctx) != game
    assert not [nm for nm in ctx.near_misses if nm.transform_name == "Map Key Reindex"]


def _lazy_pair_ctx() -> PipelineContext:
    return PipelineContext(
        variables={},
        proof_let_types=NameTypeMap(),
        proof_namespace={},
        subsets_pairs=[],
    )


def test_lazy_map_pair_near_miss_cardinality():
    game_src = """
    Game G() {
        Map<BitString<8>, BitString<16>> M1;
        Map<BitString<8>, BitString<16>> M2;
        Int Count() { return |M1|; }
        BitString<16> Query(BitString<8> k) {
            if (k in M1) { return M1[k]; }
            else if (k in M2) { return M2[k]; }
            BitString<16> s <- BitString<16>;
            M1[k] = s;
            return s;
        }
    }
    """
    game = frog_parser.parse_game(game_src)
    ctx = _lazy_pair_ctx()
    LazyMapPairToSampledFunction().apply(game, ctx)
    misses = [
        nm
        for nm in ctx.near_misses
        if nm.transform_name == "Lazy Map Pair to Sampled Function"
    ]
    assert misses
    assert any("outside the lazy-lookup idiom" in nm.reason for nm in misses)


def test_lazy_map_pair_near_miss_missing_guard():
    game_src = """
    Game G() {
        Map<BitString<8>, BitString<16>> M1;
        Map<BitString<8>, BitString<16>> M2;
        BitString<16> QueryA(BitString<8> k) {
            if (k in M1) { return M1[k]; }
            BitString<16> s <- BitString<16>;
            M1[k] = s;
            return s;
        }
        BitString<16> QueryB(BitString<8> k) {
            if (k in M2) { return M2[k]; }
            BitString<16> s <- BitString<16>;
            M2[k] = s;
            return s;
        }
    }
    """
    game = frog_parser.parse_game(game_src)
    ctx = _lazy_pair_ctx()
    LazyMapPairToSampledFunction().apply(game, ctx)
    misses = [
        nm
        for nm in ctx.near_misses
        if nm.transform_name == "Lazy Map Pair to Sampled Function"
    ]
    assert misses
    assert any("disjointness" in nm.reason or "guard" in nm.reason for nm in misses)


def test_lazy_map_pair_near_miss_mismatched_types():
    game_src = """
    Game G() {
        Map<BitString<8>, BitString<16>> M1;
        Map<BitString<8>, BitString<32>> M2;
        BitString<16> QueryA(BitString<8> k) {
            if (k in M1) { return M1[k]; }
            BitString<16> s <- BitString<16>;
            M1[k] = s;
            return s;
        }
        BitString<32> QueryB(BitString<8> k) {
            if (k in M2) { return M2[k]; }
            BitString<32> s <- BitString<32>;
            M2[k] = s;
            return s;
        }
    }
    """
    game = frog_parser.parse_game(game_src)
    ctx = _lazy_pair_ctx()
    LazyMapPairToSampledFunction().apply(game, ctx)
    misses = [
        nm
        for nm in ctx.near_misses
        if nm.transform_name == "Lazy Map Pair to Sampled Function"
    ]
    assert misses
    assert any("type" in nm.reason for nm in misses)


# ---------------------------------------------------------------------------
# LocalFunctionFieldToLet near-misses
# ---------------------------------------------------------------------------


_BS8_TO_BS16 = frog_ast.FunctionType(
    frog_ast.BitStringType(frog_ast.Integer(8)),
    frog_ast.BitStringType(frog_ast.Integer(16)),
)


def _local_fn_ctx(
    *, sampled: set[str] = frozenset(), declared: set[str] = frozenset()
) -> PipelineContext:
    types = NameTypeMap()
    for name in sampled:
        types.set(name, _BS8_TO_BS16)
    for name in declared:
        types.set(name, _BS8_TO_BS16)
    return PipelineContext(
        variables={},
        proof_let_types=types,
        proof_namespace={},
        subsets_pairs=[],
        sampled_let_names=set(sampled),
    )


def _local_fn_misses(ctx: PipelineContext) -> list:
    return [
        nm
        for nm in ctx.near_misses
        if nm.transform_name == "Local Function Field To Let"
    ]


def test_local_fn_near_miss_reassigned() -> None:
    game = frog_parser.parse_game("""
        Game G() {
            Function<BitString<8>, BitString<16>> F;
            Void Initialize() {
                F <- Function<BitString<8>, BitString<16>>;
            }
            BitString<16> Hash(BitString<8> x) {
                F <- Function<BitString<8>, BitString<16>>;
                return F(x);
            }
        }
        """)
    ctx = _local_fn_ctx(sampled={"H"})
    LocalFunctionFieldToLet().apply(game, ctx)
    misses = _local_fn_misses(ctx)
    assert misses
    assert any("assigned outside" in nm.reason for nm in misses)


def test_local_fn_near_miss_non_call_use() -> None:
    game = frog_parser.parse_game("""
        Game G() {
            Function<BitString<8>, BitString<16>> F;
            Void Initialize() {
                F <- Function<BitString<8>, BitString<16>>;
            }
            Bool Eq() {
                return F == F;
            }
            BitString<16> Hash(BitString<8> x) { return F(x); }
        }
        """)
    ctx = _local_fn_ctx(sampled={"H"})
    LocalFunctionFieldToLet().apply(game, ctx)
    misses = _local_fn_misses(ctx)
    assert misses
    assert any("non-call" in nm.reason for nm in misses)


def test_local_fn_near_miss_h_referenced() -> None:
    game = frog_parser.parse_game("""
        Game G() {
            Function<BitString<8>, BitString<16>> F;
            Void Initialize() {
                F <- Function<BitString<8>, BitString<16>>;
            }
            BitString<16> Hash(BitString<8> x) { return F(x); }
            BitString<16> Other(BitString<8> y) { return H(y); }
        }
        """)
    ctx = _local_fn_ctx(sampled={"H"})
    LocalFunctionFieldToLet().apply(game, ctx)
    misses = _local_fn_misses(ctx)
    assert misses
    assert any("referenced in method" in nm.reason for nm in misses)


def test_local_fn_near_miss_declared_not_sampled() -> None:
    game = frog_parser.parse_game("""
        Game G() {
            Function<BitString<8>, BitString<16>> F;
            Void Initialize() {
                F <- Function<BitString<8>, BitString<16>>;
            }
            BitString<16> Hash(BitString<8> x) { return F(x); }
        }
        """)
    ctx = _local_fn_ctx(declared={"H"})
    LocalFunctionFieldToLet().apply(game, ctx)
    misses = _local_fn_misses(ctx)
    assert misses
    assert any("declared (known deterministic)" in nm.reason for nm in misses)


def test_local_fn_near_miss_h_collides_with_method_parameter() -> None:
    # F-011: H matches a sampled let, but an oracle PARAMETER is named H.
    # `_h_referenced_in_game` scans only method bodies, so without the
    # signature-parameter guard the capture-unaware F->H rename would bind
    # the secret RF onto the adversary-supplied parameter H.  The pass must
    # DECLINE (no rewrite) and report a near-miss.
    game = frog_parser.parse_game("""
        Game G() {
            Function<BitString<8>, BitString<16>> F;
            Void Initialize() {
                F <- Function<BitString<8>, BitString<16>>;
            }
            BitString<16> Eval(Function<BitString<8>, BitString<16>> H, BitString<8> x) {
                return F(x);
            }
        }
        """)
    ctx = _local_fn_ctx(sampled={"H"})
    result = LocalFunctionFieldToLet().apply(game, ctx)
    # Declined: field F is untouched.
    assert any(fld.name == "F" for fld in result.fields)
    misses = _local_fn_misses(ctx)
    assert misses
    assert any("collides with a parameter of method" in nm.reason for nm in misses)


def test_local_fn_near_miss_h_collides_with_game_parameter() -> None:
    # F-011: H matches a sampled let but is also bound as a game parameter.
    game = frog_parser.parse_game("""
        Game G(Function<BitString<8>, BitString<16>> H) {
            Function<BitString<8>, BitString<16>> F;
            Void Initialize() {
                F <- Function<BitString<8>, BitString<16>>;
            }
            BitString<16> Hash(BitString<8> x) { return F(x); }
        }
        """)
    ctx = _local_fn_ctx(sampled={"H"})
    result = LocalFunctionFieldToLet().apply(game, ctx)
    assert any(fld.name == "F" for fld in result.fields)
    misses = _local_fn_misses(ctx)
    assert misses
    assert any("collides with a game parameter" in nm.reason for nm in misses)


def test_local_fn_sound_control_no_collision_fires() -> None:
    # SOUND control: H is a sampled let unused anywhere in the game (no
    # parameter, no body reference).  The pass MUST still fire: F is folded
    # onto H, the field and its Initialize sample are dropped, and every
    # call F(x) becomes H(x).
    game = frog_parser.parse_game("""
        Game G() {
            Function<BitString<8>, BitString<16>> F;
            Void Initialize() {
                F <- Function<BitString<8>, BitString<16>>;
            }
            BitString<16> Eval(Function<BitString<8>, BitString<16>> K, BitString<8> x) {
                return F(x);
            }
        }
        """)
    ctx = _local_fn_ctx(sampled={"H"})
    result = LocalFunctionFieldToLet().apply(game, ctx)
    # Fired: field F dropped, no leftover F reference, H now called.
    assert not any(fld.name == "F" for fld in result.fields)
    body = str(result)
    assert "return H(x)" in body
    assert "F(x)" not in body


# ---------------------------------------------------------------------------
# ConcatEqualityDecompose near-miss
# ---------------------------------------------------------------------------


from proof_frog.transforms.algebraic import (  # noqa: E402
    ConcatEqualityDecompose,
)


def _concat_ctx() -> PipelineContext:
    return PipelineContext(
        variables={},
        proof_let_types=NameTypeMap(),
        proof_namespace={},
        subsets_pairs=[],
    )


def test_concat_equality_decompose_near_miss_unknown_length() -> None:
    """A term without a statically-derivable BitString length should emit
    a near-miss explaining that length derivation failed."""
    game = frog_parser.parse_game("""
        Game G() {
            Bool Q(BitString<16> x, BitString<8> a) {
                return x == (a || unknown);
            }
        }
        """)
    ctx = _concat_ctx()
    ConcatEqualityDecompose().apply(game, ctx)
    misses = [
        nm for nm in ctx.near_misses if nm.transform_name == "Concat Equality Decompose"
    ]
    assert misses
    assert any("statically-derivable" in nm.reason for nm in misses)


def test_concat_equality_decompose_no_near_miss_when_fires() -> None:
    """When every term has a derivable length, the transform fires and
    emits no near-miss."""
    game = frog_parser.parse_game("""
        Game G() {
            Bool Q(BitString<16> x, BitString<8> a, BitString<8> b) {
                return x == (a || b);
            }
        }
        """)
    ctx = _concat_ctx()
    ConcatEqualityDecompose().apply(game, ctx)
    misses = [
        nm for nm in ctx.near_misses if nm.transform_name == "Concat Equality Decompose"
    ]
    assert not misses


# ---------------------------------------------------------------------------
# HoistGroupExpToInitialize near-misses
# ---------------------------------------------------------------------------


from proof_frog.transforms.inlining import (  # noqa: E402
    HoistGroupExpToInitialize,
    RefactorGroupElemFieldExp,
)

_HGE_NAME = "Hoist GroupElem Exponent To Initialize"


def _hge_ctx() -> PipelineContext:
    prim = frog_parser.parse_primitive_file("""
        Primitive G(Int n) {
            BitString<n> rand();
            deterministic ModInt<n> det_exp();
        }
        """)
    return PipelineContext(
        variables={},
        proof_let_types=NameTypeMap(),
        proof_namespace={"G": prim, "GG": prim, "H": prim},
        subsets_pairs=[],
    )


def test_hge_near_miss_nondeterministic_base_rhs() -> None:
    """When the GroupElem base field's Initialize RHS contains a non-
    deterministic call AND there's a real ``field ^ X`` use site, emit a
    near-miss explaining the determinism gap."""
    game = frog_parser.parse_game("""
        Game G(Group GG, H HH) {
            ModInt<GG.order> sk;
            GroupElem<GG> pk;

            Void Initialize() {
                sk <-uniq[{0}] ModInt<GG.order>;
                pk = GG.generator ^ HH.det_exp();
            }
            Bool Q(GroupElem<GG> z) {
                return z == pk ^ sk;
            }
        }
        """)
    # The primitive ``H`` is intentionally NOT registered in the
    # namespace so that ``HH.det_exp()`` is treated as non-deterministic
    # (no ``deterministic`` annotation visible at lookup time).
    ctx = PipelineContext(
        variables={},
        proof_let_types=NameTypeMap(),
        proof_namespace={},
        subsets_pairs=[],
    )
    HoistGroupExpToInitialize().apply(game, ctx)
    misses = [nm for nm in ctx.near_misses if nm.transform_name == _HGE_NAME]
    assert misses, "expected a non-deterministic-RHS near-miss"
    nm = misses[0]
    assert nm.variable == "pk"
    assert "non-deterministic" in nm.reason


def test_hge_near_miss_exponent_uses_local() -> None:
    """When the exponent of ``field ^ X`` references a method-local
    variable (not a field or parameter), emit a near-miss naming it."""
    game = frog_parser.parse_game("""
        Game G(Group GG) {
            GroupElem<GG> pk;

            Void Initialize() {
                ModInt<GG.order> b <- ModInt<GG.order>;
                pk = GG.generator ^ b;
            }
            GroupElem<GG> Apply(ModInt<GG.order> k) {
                ModInt<GG.order> tmp = k;
                return pk ^ tmp;
            }
        }
        """)
    ctx = _hge_ctx()
    HoistGroupExpToInitialize().apply(game, ctx)
    misses = [nm for nm in ctx.near_misses if nm.transform_name == _HGE_NAME]
    assert misses, "expected an unstable-exponent near-miss"
    nm = next(m for m in misses if m.variable == "tmp")
    assert "stable" in nm.reason
    assert nm.method == "Apply"


def test_hge_near_miss_free_var_mutated_after_base() -> None:
    """When a free variable of the base or exponent is reassigned after
    the base's assignment (here: in another oracle), emit a near-miss."""
    game = frog_parser.parse_game("""
        Game G(Group GG) {
            ModInt<GG.order> sk;
            GroupElem<GG> pk;

            Void Initialize() {
                sk <-uniq[{0}] ModInt<GG.order>;
                ModInt<GG.order> b <- ModInt<GG.order>;
                pk = GG.generator ^ b;
            }
            Void Refresh() {
                sk <-uniq[{0}] ModInt<GG.order>;
            }
            Bool Q(GroupElem<GG> z) {
                return z == pk ^ sk;
            }
        }
        """)
    ctx = _hge_ctx()
    HoistGroupExpToInitialize().apply(game, ctx)
    misses = [nm for nm in ctx.near_misses if nm.transform_name == _HGE_NAME]
    assert any(nm.variable == "sk" and "mutated" in nm.reason for nm in misses)


def test_hge_no_near_miss_when_hoist_succeeds() -> None:
    """A clean hoist must not produce any HGE near-miss."""
    game = frog_parser.parse_game("""
        Game G(Group GG) {
            ModInt<GG.order> sk;
            GroupElem<GG> pk;

            Void Initialize() {
                sk <-uniq[{0}] ModInt<GG.order>;
                ModInt<GG.order> b <- ModInt<GG.order>;
                pk = GG.generator ^ b;
            }
            Bool Q(GroupElem<GG> z) {
                return z == pk ^ sk;
            }
        }
        """)
    ctx = _hge_ctx()
    HoistGroupExpToInitialize().apply(game, ctx)
    assert not [nm for nm in ctx.near_misses if nm.transform_name == _HGE_NAME]


def test_hge_no_near_miss_when_no_field_caret_use_site() -> None:
    """Silent for ineligible fields when nothing tries to hoist them."""
    game = frog_parser.parse_game("""
        Game G(Group GG, H HH) {
            GroupElem<GG> pk;

            Void Initialize() {
                pk = GG.generator ^ HH.det_exp();
            }
            GroupElem<GG> Get() {
                return pk;
            }
        }
        """)
    ctx = PipelineContext(
        variables={},
        proof_let_types=NameTypeMap(),
        proof_namespace={},
        subsets_pairs=[],
    )
    HoistGroupExpToInitialize().apply(game, ctx)
    # No ``pk ^ X`` anywhere: no diagnostic, even though the RHS is
    # non-deterministic.
    assert not [nm for nm in ctx.near_misses if nm.transform_name == _HGE_NAME]


# ---------------------------------------------------------------------------
# RefactorGroupElemFieldExp near-misses
# ---------------------------------------------------------------------------


_RGFE_NAME = "Refactor GroupElem Field Exponent"


def _rgfe_ctx() -> PipelineContext:
    return PipelineContext(
        variables={},
        proof_let_types=NameTypeMap(),
        proof_namespace={},
        subsets_pairs=[],
    )


def test_rgfe_near_miss_exponent_not_multiplication() -> None:
    """``field1``'s exponent is a binary operation but not multiplication
    (here, addition); diagnose that the power-of-power identity does
    not apply."""
    game = frog_parser.parse_game("""
        Game G(Group GG) {
            GroupElem<GG> field1;
            GroupElem<GG> field2;

            Void Initialize() {
                ModInt<GG.order> a <- ModInt<GG.order>;
                ModInt<GG.order> b <- ModInt<GG.order>;
                field2 = GG.generator ^ a;
                field1 = GG.generator ^ (a + b);
            }
        }
        """)
    ctx = _rgfe_ctx()
    RefactorGroupElemFieldExp().apply(game, ctx)
    misses = [nm for nm in ctx.near_misses if nm.transform_name == _RGFE_NAME]
    assert any(
        nm.variable == "field1" and "multiplication" in nm.reason for nm in misses
    )
    assert all(nm.method == "Initialize" for nm in misses)


def test_rgfe_near_miss_no_matching_second_field() -> None:
    """``field1 = g ^ (a * b)`` but no peer field's exponent equals ``a``
    or ``b``: diagnose that no peer matches either factor."""
    game = frog_parser.parse_game("""
        Game G(Group GG) {
            GroupElem<GG> field1;
            GroupElem<GG> field2;

            Void Initialize() {
                ModInt<GG.order> a <- ModInt<GG.order>;
                ModInt<GG.order> b <- ModInt<GG.order>;
                ModInt<GG.order> c <- ModInt<GG.order>;
                field2 = GG.generator ^ c;
                field1 = GG.generator ^ (a * b);
            }
        }
        """)
    ctx = _rgfe_ctx()
    RefactorGroupElemFieldExp().apply(game, ctx)
    misses = [nm for nm in ctx.near_misses if nm.transform_name == _RGFE_NAME]
    assert any(nm.variable == "field1" and "no peer" in nm.reason for nm in misses)


def test_rgfe_no_near_miss_when_fires() -> None:
    """Successful refactor must not emit any near-miss for either field."""
    game = frog_parser.parse_game("""
        Game G(Group GG) {
            GroupElem<GG> field1;
            GroupElem<GG> field2;

            Void Initialize() {
                ModInt<GG.order> a <- ModInt<GG.order>;
                ModInt<GG.order> b <- ModInt<GG.order>;
                field2 = GG.generator ^ a;
                field1 = GG.generator ^ (a * b);
            }
        }
        """)
    ctx = _rgfe_ctx()
    RefactorGroupElemFieldExp().apply(game, ctx)
    assert not [nm for nm in ctx.near_misses if nm.transform_name == _RGFE_NAME]


def test_rgfe_no_near_miss_when_only_one_candidate_field() -> None:
    """Single GroupElem field with non-multiplication exponent: nothing
    to refactor against, so stay silent."""
    game = frog_parser.parse_game("""
        Game G(Group GG) {
            GroupElem<GG> field1;

            Void Initialize() {
                ModInt<GG.order> a <- ModInt<GG.order>;
                field1 = GG.generator ^ a;
            }
        }
        """)
    ctx = _rgfe_ctx()
    RefactorGroupElemFieldExp().apply(game, ctx)
    assert not [nm for nm in ctx.near_misses if nm.transform_name == _RGFE_NAME]


def test_rgfe_near_miss_shared_factor_written_in_branch() -> None:
    """F-386: ``a`` is redrawn inside an ``if`` between ``field1 = g ^ (a *
    b)`` and ``field2 = g ^ a``, so the shared factor may differ at the two
    assignments. The decline names the write, not a missing peer."""
    game = frog_parser.parse_game("""
        Game G(Group GG) {
            GroupElem<GG> field1;
            GroupElem<GG> field2;
            Bool c;

            Void Initialize() {
                c <- Bool;
                ModInt<GG.order> a <- ModInt<GG.order>;
                ModInt<GG.order> b <- ModInt<GG.order>;
                field1 = GG.generator ^ (a * b);
                if (c) {
                    a <- ModInt<GG.order>;
                }
                field2 = GG.generator ^ a;
            }
        }
        """)
    before = str(game)
    ctx = _rgfe_ctx()
    after = RefactorGroupElemFieldExp().apply(game, ctx)
    assert str(after) == before
    misses = [nm for nm in ctx.near_misses if nm.transform_name == _RGFE_NAME]
    assert any(
        nm.variable == "field1"
        and nm.method == "Initialize"
        and "field2" in nm.reason
        and "write a" in nm.reason
        for nm in misses
    )
    assert not any("no peer" in nm.reason for nm in misses)


_GCS_NAME = "Guard Condition Simplification"


def test_gcs_near_miss_when_guard_set_mutated() -> None:
    """Guard not folded when an element write mutates the guard set: a
    near-miss is recorded at the decline point."""
    game = frog_parser.parse_game("""
        Game G() {
            Map<Int, Int> M;

            Int O(Int k) {
                if (k in M) {
                    return 0;
                } else {
                    M[k] = 1;
                    if (k in M) {
                        return 100;
                    } else {
                        return 200;
                    }
                }
            }
        }
        """)
    ctx = _make_ctx()
    GuardConditionSimplification().apply(game, ctx)
    gcs = [nm for nm in ctx.near_misses if nm.transform_name == _GCS_NAME]
    assert len(gcs) >= 1
    assert "k in M" in gcs[0].variable


def test_gcs_no_near_miss_when_guard_stable() -> None:
    """Stable guard re-tested with no intervening write: the pass fires and
    emits no near-miss."""
    game = frog_parser.parse_game("""
        Game G() {
            Int O(Int k, Set<Int> S) {
                if (k in S) {
                    if (k in S) {
                        return 1;
                    }
                    return 2;
                }
                return 0;
            }
        }
        """)
    ctx = _make_ctx()
    GuardConditionSimplification().apply(game, ctx)
    gcs = [nm for nm in ctx.near_misses if nm.transform_name == _GCS_NAME]
    assert len(gcs) == 0


# --- Lazy Map Scan near-miss tests (F-142 non-deterministic-key guard) ---


_LMS_NAME = "Lazy Map Scan"


def _lms_ctx(primitive_src: str) -> PipelineContext:
    prim = frog_parser.parse_primitive_file(primitive_src)
    return PipelineContext(
        variables={},
        proof_let_types=NameTypeMap(),
        proof_namespace={"ND": prim, "NN": prim},
        subsets_pairs=[],
    )


def test_lazy_map_scan_near_miss_nondeterministic_key():
    """LazyMapScan reports a near-miss and declines when the scan key is a
    non-deterministic call (verdict F-142, §8)."""
    game = frog_parser.parse_game("""
        Game G(ND NN) {
            Map<BitString<8>, BitString<16>> M;
            BitString<16> Oracle() {
                for ([BitString<8>, BitString<16>] e in M.entries) {
                    if (e[0] == NN.draw()) {
                        return e[1];
                    }
                }
                return 0b0000000000000000;
            }
        }
        """)
    ctx = _lms_ctx("""
        Primitive ND() {
            BitString<8> draw();
        }
        """)
    result = LazyMapScan().apply(game, ctx)
    assert result == game
    lms = [nm for nm in ctx.near_misses if nm.transform_name == _LMS_NAME]
    assert len(lms) >= 1
    assert "non-deterministic call" in lms[0].reason


def test_lazy_map_scan_no_near_miss_deterministic_key():
    """No near-miss when the scan key is a ``deterministic`` primitive call
    (the transform fires)."""
    game = frog_parser.parse_game("""
        Game G(ND NN) {
            Map<BitString<8>, BitString<16>> M;
            BitString<16> Oracle(BitString<8> arg) {
                for ([BitString<8>, BitString<16>] e in M.entries) {
                    if (e[0] == NN.eval(arg)) {
                        return e[1];
                    }
                }
                return 0b0000000000000000;
            }
        }
        """)
    ctx = _lms_ctx("""
        Primitive ND() {
            deterministic BitString<8> eval(BitString<8> x);
        }
        """)
    result = LazyMapScan().apply(game, ctx)
    assert result != game  # transform fired
    lms = [nm for nm in ctx.near_misses if nm.transform_name == _LMS_NAME]
    assert len(lms) == 0


# ---------------------------------------------------------------------------
# RC3 determinism-guard near-miss tests (control_flow.py).
#
# Each control-flow pass that declines a rewrite because the relevant
# expression contains a non-deterministic call appends a NearMiss naming the
# pass. These tests confirm the near-miss is emitted at the decline point.
# ---------------------------------------------------------------------------

from proof_frog.transforms.control_flow import (
    UniqExclusionBranchElimination as _RC3_UniqExcl,
    RedundantConditionalReturn as _RC3_RCR,
    DeadGuardedAssignmentElimination as _RC3_DGAE,
    RemoveUnreachable as _RC3_RU,
    AbsorbRedundantEarlyReturn as _RC3_AER,
    IfFalseReturnToConjunction as _RC3_IFRC,
    FoldEquivalentReturnBranch as _RC3_FERB,
)
from proof_frog.transforms.random_functions import (
    ChallengeExclusionRFToUniform as _RC3_ChalExcl,
)


def _rc3_ctx(**namespace) -> PipelineContext:
    return PipelineContext(
        variables={},
        proof_let_types=NameTypeMap(),
        proof_namespace=dict(namespace),
        subsets_pairs=[],
    )


def _rc3_nondet_prim():
    return frog_parser.parse_primitive_file(
        "Primitive P(Int n) { BitString<n> eval(); Bool f(Int x); }"
    )


def test_rc3_uniq_exclusion_near_miss():
    game = frog_parser.parse_game("""
        Game G(P F, Int n) {
            Bool Oracle() {
                BitString<n> b <-uniq[{F.eval()}] BitString<n>;
                if (b == F.eval()) {
                    return true;
                }
                return false;
            }
        }
        """)
    ctx = _rc3_ctx(P=_rc3_nondet_prim(), F=_rc3_nondet_prim())
    _RC3_UniqExcl().apply(game, ctx)
    assert any(
        nm.transform_name == "Uniq Exclusion Branch Elimination"
        for nm in ctx.near_misses
    )


def test_rc3_redundant_conditional_return_near_miss():
    game = frog_parser.parse_game("""
        Game G(P F, Int n) {
            Int O(Int x) {
                if (F.f(x)) {
                    return 1;
                }
                return 1;
            }
        }
        """)
    ctx = _rc3_ctx(P=_rc3_nondet_prim(), F=_rc3_nondet_prim())
    _RC3_RCR().apply(game, ctx)
    assert any(
        nm.transform_name == "Redundant Conditional Return" for nm in ctx.near_misses
    )


def test_rc3_dead_guarded_assignment_near_miss():
    game = frog_parser.parse_game("""
        Game G(P F, Int n) {
            Int O(Int x, Bool c) {
                Bool v = false;
                if (F.f(x)) {
                    v = c;
                }
                if (v) {
                    if (F.f(x)) {
                        return 0;
                    }
                    return 1;
                }
                return 0;
            }
        }
        """)
    ctx = _rc3_ctx(P=_rc3_nondet_prim(), F=_rc3_nondet_prim())
    _RC3_DGAE().apply(game, ctx)
    assert any(
        nm.transform_name == "Dead Guarded Assignment Elimination"
        for nm in ctx.near_misses
    )


def test_rc3_remove_unreachable_near_miss():
    game = frog_parser.parse_game("""
        Game G(P F, Int n) {
            Int O(Int x) {
                if (F.f(x)) {
                    return 1;
                }
                if (F.f(x)) {
                    return 2;
                }
                return 3;
            }
        }
        """)
    ctx = _rc3_ctx(P=_rc3_nondet_prim(), F=_rc3_nondet_prim())
    _RC3_RU().apply(game, ctx)
    assert any(
        nm.transform_name == "Remove unreachable blocks of code"
        for nm in ctx.near_misses
    )


def test_rc3_absorb_early_return_near_miss():
    game = frog_parser.parse_game("""
        Game G(P F, Int n) {
            Int O(Int x, Bool q) {
                if (F.f(x)) {
                    return 7;
                }
                if (q) {
                    return 5;
                }
                return 7;
            }
        }
        """)
    ctx = _rc3_ctx(P=_rc3_nondet_prim(), F=_rc3_nondet_prim())
    _RC3_AER().apply(game, ctx)
    assert any(
        nm.transform_name == "Absorb Redundant Early Return" for nm in ctx.near_misses
    )


def test_rc3_if_false_return_near_miss():
    game = frog_parser.parse_game("""
        Game G(P F, Int n) {
            Bool Test(Int x) {
                if (x == 0) {
                    return false;
                }
                return F.f(x);
            }
        }
        """)
    ctx = _rc3_ctx(P=_rc3_nondet_prim(), F=_rc3_nondet_prim())
    _RC3_IFRC().apply(game, ctx)
    assert any(
        nm.transform_name == "If False Return To Conjunction" for nm in ctx.near_misses
    )


def test_rc3_fold_equivalent_return_near_miss():
    game = frog_parser.parse_game("""
        Game Collapse(P F, Int n) {
            BitString<n> a;
            Void Initialize() {
                a = F.eval();
            }
            BitString<n> O(BitString<n> k) {
                if (a == k) {
                    return F.eval();
                }
                return a;
            }
        }
        """)
    ctx = _rc3_ctx(P=_rc3_nondet_prim(), F=_rc3_nondet_prim())
    _RC3_FERB().apply(game, ctx)
    assert any(
        nm.transform_name == "Fold Equivalent Return Branch" for nm in ctx.near_misses
    )


def test_rc3_challenge_exclusion_known_function_near_miss():
    """ChallengeExclusionRFToUniform declines on a KNOWN function (``H = F``,
    not sampled) and records a near-miss (verdict vector a)."""
    game = frog_parser.parse_game("""
        Game G(Int n, Function<BitString<n>, BitString<n>> F) {
            Function<BitString<n>, BitString<n>> H;
            BitString<n> cf;
            BitString<n> field;
            BitString<n> Initialize() {
                H = F;
                cf <- BitString<n>;
                field = H(cf);
                return cf;
            }
            BitString<n>? Query(BitString<n> param) {
                if (param == cf) {
                    return None;
                }
                return H(param);
            }
        }
        """)
    ctx = _rc3_ctx()
    _RC3_ChalExcl().apply(game, ctx)
    assert any(
        nm.transform_name == "Challenge Exclusion RF To Uniform"
        and "sampled random function" in nm.reason
        for nm in ctx.near_misses
    )


def test_rc4_split_uniform_redeclaration_near_miss():
    """F-035: SplitUniformSamples declines when the sampled name is redeclared
    in the same block (a block-wide slice rewrite would capture the wrong
    binding) and records a near-miss."""
    game = frog_parser.parse_game("""
        Game TestGame() {
            BitString<4> Query() {
                BitString<8> z = 0b10101010;
                BitString<4> w = z[0 : 4];
                BitString<8> z <- BitString<8>;
                BitString<4> a = z[0 : 4];
                return a;
            }
        }
        """)
    ctx = _make_ctx()
    result = SplitUniformSamples().apply(game, ctx)
    assert result == game  # declined
    assert any(
        nm.transform_name == "Split Uniform Samples"
        and "redeclared" in nm.reason
        and nm.variable == "z"
        for nm in ctx.near_misses
    )


def test_rc4_split_uniform_no_near_miss_clean_case():
    """No redeclaration: the split fires and emits no redeclaration near-miss."""
    game = frog_parser.parse_game("""
        Game TestGame() {
            BitString<lambda> Query() {
                BitString<2 * lambda> z <- BitString<2 * lambda>;
                BitString<lambda> a = z[0 : lambda];
                BitString<lambda> b = z[lambda : 2 * lambda];
                return a;
            }
        }
        """)
    ctx = PipelineContext(
        variables={"lambda": Symbol("lambda")},
        proof_let_types=NameTypeMap(),
        proof_namespace={},
        subsets_pairs=[],
    )
    result = SplitUniformSamples().apply(game, ctx)
    assert result != game  # fired
    assert not any(
        nm.transform_name == "Split Uniform Samples" and "redeclared" in nm.reason
        for nm in ctx.near_misses
    )


# ---------------------------------------------------------------------------
# RC4 capture / non-fresh-binding near misses (control_flow.py)
# ---------------------------------------------------------------------------


def test_if_to_boolean_assignment_near_miss_mixed_kind():
    """F-084: a field write in one branch and a branch-local typed declaration
    in the other share a name but differ in binding kind -- decline with a
    near miss."""
    game = frog_parser.parse_game("""
        Game G() {
            Bool flag;
            Void SetFlag(Bool c) {
                if (c) {
                    flag = true;
                } else {
                    Bool flag = false;
                }
            }
        }
        """)
    ctx = _make_ctx()
    result = IfToBooleanAssignment().apply(game, ctx)
    assert result == game  # declined
    assert any(
        nm.transform_name == "If To Boolean Assignment" and "binding kinds" in nm.reason
        for nm in ctx.near_misses
    )


def test_if_to_boolean_assignment_near_miss_hoist_capture():
    """F-084: both branches declare a typed local but the name is referenced
    after the if (a field write), so hoisting would capture it -- decline."""
    game = frog_parser.parse_game("""
        Game G() {
            Bool flag;
            Void SetFlag(Bool c) {
                if (c) {
                    Bool flag = true;
                } else {
                    Bool flag = false;
                }
                flag = true;
            }
        }
        """)
    ctx = _make_ctx()
    result = IfToBooleanAssignment().apply(game, ctx)
    assert result == game  # declined
    assert any(
        nm.transform_name == "If To Boolean Assignment" and "capture" in nm.reason
        for nm in ctx.near_misses
    )


def test_if_to_boolean_assignment_no_near_miss_when_fires():
    """F-084 control: both branches plainly assign the same existing binding,
    so the rewrite fires and records no near miss."""
    game = frog_parser.parse_game("""
        Game G() {
            Void Store(Bool c) {
                Bool x = false;
                if (c) {
                    x = true;
                } else {
                    x = false;
                }
            }
        }
        """)
    ctx = _make_ctx()
    result = IfToBooleanAssignment().apply(game, ctx)
    assert result != game  # fired
    assert not any(
        nm.transform_name == "If To Boolean Assignment" for nm in ctx.near_misses
    )


def test_if_false_return_to_conjunction_near_miss_guard_capture():
    """F-114: an intervening declaration rebinds a variable the guard reads, so
    moving the negated guard past it would read the wrong binding -- decline."""
    game = frog_parser.parse_game("""
        Game G(Int n) {
            Bool O(Int a, Int b) {
                if (a == b) {
                    return false;
                }
                Int a = b + 1;
                return a == 0 || a == 1;
            }
        }
        """)
    ctx = _make_ctx()
    result = IfFalseReturnToConjunction().apply(game, ctx)
    assert result == game  # declined
    assert any(
        nm.transform_name == "If False Return To Conjunction"
        and "wrong binding" in nm.reason
        for nm in ctx.near_misses
    )


def test_if_false_return_to_conjunction_no_near_miss_when_capture_free():
    """F-114 control: the intervening declaration introduces a fresh name not
    read by the guard, so the rewrite fires with no capture near miss."""
    game = frog_parser.parse_game("""
        Game G(Int n) {
            Bool O(Int a, Int b) {
                if (a == b) {
                    return false;
                }
                Int z = a + b;
                return z == 0 || z == 1;
            }
        }
        """)
    ctx = _make_ctx()
    result = IfFalseReturnToConjunction().apply(game, ctx)
    assert result != game  # fired
    assert not any(
        nm.transform_name == "If False Return To Conjunction"
        and "wrong binding" in nm.reason
        for nm in ctx.near_misses
    )


def _make_ctx_with_n() -> PipelineContext:
    ctx = PipelineContext(
        variables={"n": Symbol("n")},
        proof_let_types=NameTypeMap(),
        proof_namespace={},
        subsets_pairs=[],
    )
    return ctx


def test_sink_uniform_near_miss_on_domain_write() -> None:
    """RC5: SinkUniformSample reports a near-miss when the if-branch it would
    sink past writes the sampled domain name ``n``."""
    game = frog_parser.parse_game("""
        Game G() {
            Int n;
            Void Initialize() { n = 1; }
            ModInt<n> O(Bool b) {
                ModInt<n> x <- ModInt<n>;
                if (b) { n = 2; }
                return x;
            }
        }
        """)
    ctx = _make_ctx()
    result = SinkUniformSample().apply(game, ctx)
    assert result == game  # declined
    assert any(
        nm.transform_name == "Sink Uniform Sample" and nm.variable == "x"
        for nm in ctx.near_misses
    )


def test_sink_uniform_no_near_miss_when_clean() -> None:
    """RC5 control: an unrelated write does not produce the domain near-miss
    (and the sink fires)."""
    game = frog_parser.parse_game("""
        Game G() {
            Int n;
            Int junk;
            Void Initialize() { n = 2; }
            ModInt<n> O(Bool b) {
                ModInt<n> x <- ModInt<n>;
                if (b) { junk = 5; }
                return x;
            }
        }
        """)
    ctx = _make_ctx()
    result = SinkUniformSample().apply(game, ctx)
    assert result != game  # fired
    assert not any(nm.transform_name == "Sink Uniform Sample" for nm in ctx.near_misses)


def test_sink_uniform_near_miss_on_scope_escape() -> None:
    """F-042: SinkUniformSample reports a near-miss when the sample variable is
    referenced outside the block it would be sunk within (out-of-scope AST)."""
    game = frog_parser.parse_game("""
        Game G() {
            Bool O(Bool a, Bool b) {
                if (a) {
                    ModInt<2> x <- ModInt<2>;
                    if (b) { ModInt<2> y = x; }
                }
                return x == 0;
            }
        }
        """)
    ctx = _make_ctx()
    result = SinkUniformSample().apply(game, ctx)
    assert result == game  # declined
    assert any(
        nm.transform_name == "Sink Uniform Sample"
        and nm.variable == "x"
        and "out of scope" in nm.reason
        for nm in ctx.near_misses
    )


def test_merge_uniform_near_miss_on_domain_write() -> None:
    """RC5: MergeUniformSamples reports a near-miss when ``n`` is written
    between the two ``BitString<n>`` samples it would merge."""
    game = frog_parser.parse_game("""
        Game G() {
            BitString<n + n> O() {
                BitString<n> x <- BitString<n>;
                n = 10;
                BitString<n> y <- BitString<n>;
                return x || y;
            }
        }
        """)
    ctx = _make_ctx_with_n()
    result = MergeUniformSamples().apply(game, ctx)
    assert result == game  # declined
    assert any(
        nm.transform_name == "Merge Uniform Samples" and "sampling domain" in nm.reason
        for nm in ctx.near_misses
    )


def test_merge_product_near_miss_on_domain_write() -> None:
    """RC5: MergeProductSamples reports a near-miss when a component's domain
    name ``n`` is written between its sample and the return."""
    game = frog_parser.parse_game("""
        Game G() {
            Int n;
            Void Initialize() { n = 4; }
            [BitString<n>, BitString<n>] O() {
                BitString<n> a <- BitString<n>;
                n = 8;
                BitString<n> b <- BitString<n>;
                return [a, b];
            }
        }
        """)
    ctx = _make_ctx()
    result = MergeProductSamples().apply(game, ctx)
    assert result == game  # declined
    assert any(
        nm.transform_name == "Merge Product Samples" and "sampling domain" in nm.reason
        for nm in ctx.near_misses
    )


def test_single_call_field_to_local_near_miss_on_domain_write() -> None:
    """RC5: SingleCallFieldToLocal reports a near-miss when the field's sampled
    domain ``q`` is mutated after the sample in Initialize."""
    game = frog_parser.parse_game("""
        Game G() {
            Int q;
            ModInt<q> x;
            Void Initialize() { q = 2; x <- ModInt<q>; q = 3; }
            ModInt<q> Get() { return x; }
        }
        """)
    ctx = _make_ctx()
    ctx.max_calls = 1
    result = SingleCallFieldToLocal().apply(game, ctx)
    assert result == game  # declined
    assert any(
        nm.transform_name == "Single Call Field To Local" and nm.variable == "x"
        for nm in ctx.near_misses
    )


def test_expand_tuples_near_miss_f321_swap_reassignment():
    """Expand Tuples reports a near-miss when a whole-variable tuple
    reassignment reads the variable in its own RHS (F-321): sequential
    component assignments would overwrite components the RHS still needs."""
    game = _make_game(
        "[Int, Int] v = [1, 2];\n"
        "        v = [v[1], v[0]];\n"
        "        return m;"
    )
    ctx = _make_ctx()
    result = ExpandTuple().apply(game, ctx)

    assert result == game  # transform should NOT have fired
    matching = [nm for nm in ctx.near_misses if nm.variable == "v"]
    assert matching
    nm = matching[0]
    assert nm.transform_name == "Expand Tuples"
    assert "right-hand side" in nm.reason
    assert nm.method == "Encrypt"


def test_split_bare_tuple_declarations_near_miss_non_constant_index():
    """Split Bare Tuple Declarations reports a near-miss when a bare
    product-typed local is accessed at a non-constant index."""
    game = _make_game(
        "[Int, Int] v;\n"
        "        v = [1, 2];\n"
        "        Int i = 0;\n"
        "        Int x = v[i];\n"
        "        return m;"
    )
    ctx = _make_ctx()
    SplitBareTupleDeclarations().apply(game, ctx)

    matching = [nm for nm in ctx.near_misses if nm.variable == "v"]
    assert matching
    nm = matching[0]
    assert nm.transform_name == "Split Bare Tuple Declarations"
    assert "constant" in nm.reason
    assert nm.method == "Encrypt"


def test_split_bare_tuple_declarations_no_near_miss_when_it_fires():
    """No near-miss when the bare declaration splits cleanly."""
    game = _make_game(
        "[Int, Int] v;\n"
        "        v = [1, 2];\n"
        "        return m;"
    )
    ctx = _make_ctx()
    SplitBareTupleDeclarations().apply(game, ctx)
    assert not [nm for nm in ctx.near_misses if nm.variable == "v"]


def test_expand_tuples_near_miss_f399_field_read_by_earlier_initializer():
    """Expand Tuples reports a near-miss when a field declared before a
    product field reads it in its initializer (F-399): that initializer runs
    before the product field's, so it cannot read a component instead."""
    game = frog_parser.parse_game("""
        Game T() {
            BitString<8> x = w[1];
            [BitString<8>, BitString<8>] w = [0^8, 1^8];
            BitString<8> Q() {
                x = 0^8;
                return w[0];
            }
        }
        """)
    ctx = _make_ctx()
    result = ExpandTuple().apply(game, ctx)

    assert result == game  # transform should NOT have fired
    matching = [nm for nm in ctx.near_misses if nm.variable == "w"]
    assert matching
    assert matching[0].transform_name == "Expand Tuples"
    assert "field 'x'" in matching[0].reason


def test_expand_tuples_near_miss_f399_own_initializer_reads_field():
    """Expand Tuples reports a near-miss when a product field's initializer
    reads the field itself (F-399)."""
    game = frog_parser.parse_game("""
        Game T() {
            [BitString<8>, BitString<8>] w = [w[1], 0^8];
            BitString<8> Q() {
                return w[0];
            }
        }
        """)
    ctx = _make_ctx()
    result = ExpandTuple().apply(game, ctx)

    assert result == game
    matching = [nm for nm in ctx.near_misses if nm.variable == "w"]
    assert matching
    assert "its own declaration" in matching[0].reason


def test_expand_tuples_near_miss_f399_non_literal_field_initializer():
    """Expand Tuples reports a near-miss (and does not crash) when a product
    field's initializer is not a tuple literal (F-399)."""
    game = frog_parser.parse_game("""
        Game T() {
            [BitString<8>, BitString<8>] w = P.Pair();
            BitString<8> Q() {
                return w[0];
            }
        }
        """)
    ctx = _make_ctx()
    result = ExpandTuple().apply(game, ctx)

    assert result == game
    matching = [nm for nm in ctx.near_misses if nm.variable == "w"]
    assert matching
    assert "not a tuple literal" in matching[0].reason


def test_expand_tuples_no_f399_near_miss_when_a_later_field_reads_it():
    """No near-miss when only a later field's initializer reads the product
    field: the split goes ahead and the initializer reads the component."""
    game = frog_parser.parse_game("""
        Game T() {
            [BitString<8>, BitString<8>] w = [0^8, 1^8];
            BitString<8> x = w[1];
            BitString<8> Q() {
                x = 0^8;
                return w[0];
            }
        }
        """)
    ctx = _make_ctx()
    ExpandTuple().apply(game, ctx)
    assert not [nm for nm in ctx.near_misses if nm.variable == "w"]


def test_cross_method_alias_near_miss_shadowed_match():
    """CrossMethodFieldAlias reports a near-miss when a call matches the
    Initialize-cached field structurally but a parameter rebinds its argument
    (F-338)."""
    from proof_frog.transforms.inlining import (  # pylint: disable=import-outside-toplevel
        CrossMethodFieldAlias,
    )

    game = frog_parser.parse_game("""
        Game Foo(G GG) {
            BitString<n> seed;
            BitString<n> c;
            Void Initialize() {
                seed <- BitString<n>;
                c = GG.evaluate(seed);
            }
            BitString<n> Get(BitString<n> seed) {
                return GG.evaluate(seed);
            }
        }
        """)
    ctx = _make_hoist_ctx()
    out = CrossMethodFieldAlias().apply(game, ctx)

    assert "return GG.evaluate(seed);" in str(out)
    misses = [
        nm for nm in ctx.near_misses if nm.transform_name == "Cross Method Field Alias"
    ]
    assert len(misses) == 1
    assert misses[0].method == "Get"
    assert "rebound" in misses[0].reason


def test_hoist_near_miss_initialize_rebinds_arg():
    """Hoist reports a near-miss when Initialize rebinds a name the call reads
    (F-338)."""
    game = frog_parser.parse_game("""
        Game Foo(G GG) {
            BitString<n> seed;
            BitString<n> Initialize() {
                seed <- BitString<n>;
                BitString<n> seed = 0^n;
                return seed;
            }
            BitString<n> Get1() {
                return GG.evaluate(seed);
            }
        }
        """)
    ctx = _make_hoist_ctx()
    out = HoistDeterministicCallToInitialize().apply(game, ctx)

    assert "_hoisted" not in str(out)
    misses = [
        nm
        for nm in ctx.near_misses
        if nm.transform_name == "Hoist Deterministic Call to Initialize"
    ]
    assert len(misses) == 1
    assert misses[0].method == "Initialize"


def test_remove_empty_if_near_miss_on_indexed_condition():
    ctx = PipelineContext(
        variables={},
        proof_let_types=NameTypeMap(),
        proof_namespace={},
        subsets_pairs=[],
    )
    game = frog_parser.parse_game("""
        Game G() {
            Map<Int, Bool> M;
            Int O(Int x) {
                if (M[x]) {
                }
                return x;
            }
        }
        """)
    RemoveEmptyIf().apply(game, ctx)
    misses = [nm for nm in ctx.near_misses if nm.transform_name == "Remove Empty If"]
    assert misses and "M[x]" in misses[0].reason


def test_flag_set_to_assignment_near_miss_on_intervening_mention():
    ctx = PipelineContext(
        variables={},
        proof_let_types=NameTypeMap(),
        proof_namespace={},
        subsets_pairs=[],
    )
    game = frog_parser.parse_game("""
        Game G(Set S) {
            S a; S b; Bool bad; Bool seen;
            Void Initialize() {
                bad = false;
                seen = bad;
                if (a == b) {
                    bad = true;
                }
            }
        }
        """)
    FlagSetToAssignment().apply(game, ctx)
    assert any(
        nm.transform_name == "Flag Set To Assignment" and nm.variable == "bad"
        for nm in ctx.near_misses
    )


def test_fold_equivalent_return_branch_near_miss_on_rebound_init_local():
    """F-342: an Initialize local read by a field's RHS takes two values."""
    prim = frog_parser.parse_primitive_file(
        "Primitive D(Int n) { deterministic BitString<n> eval(BitString<n> x); }"
    )
    ctx = PipelineContext(
        variables={},
        proof_let_types=NameTypeMap(),
        proof_namespace={"D": prim, "F": prim},
        subsets_pairs=[],
    )
    game = frog_parser.parse_game("""
        Game G(D F, Int n) {
            BitString<n> G1;
            BitString<n> H1;
            Void Initialize() {
                BitString<n> x <- BitString<n>;
                G1 = F.eval(x);
                x <- BitString<n>;
                H1 = F.eval(x);
            }
            BitString<n> O(Bool flag) {
                if (flag) {
                    return G1;
                }
                return H1;
            }
        }
        """)
    FoldEquivalentReturnBranch().apply(game, ctx)
    assert any(
        nm.transform_name == "Fold Equivalent Return Branch"
        and "Initialize local(s) x" in nm.reason
        for nm in ctx.near_misses
    )


def test_fold_equivalent_return_branch_near_miss_on_rhs_field_written_later():
    """F-345: a field the Init-only RHS reads is written after the definition."""
    prim = frog_parser.parse_primitive_file(
        "Primitive D(Int n) { deterministic BitString<n> eval(BitString<n> x); }"
    )
    ctx = PipelineContext(
        variables={},
        proof_let_types=NameTypeMap(),
        proof_namespace={"D": prim, "F": prim},
        subsets_pairs=[],
    )
    game = frog_parser.parse_game("""
        Game G(D F, Int n) {
            BitString<n> k; BitString<n> G1;
            Void Initialize() { G1 = F.eval(k); k <- BitString<n>; }
            BitString<n> O(Bool flag) { if (flag) { return G1; } return F.eval(k); }
        }
        """)
    FoldEquivalentReturnBranch().apply(game, ctx)
    assert any(
        nm.transform_name == "Fold Equivalent Return Branch"
        and "after the definition" in nm.reason
        for nm in ctx.near_misses
    )


def test_injective_equality_near_miss_on_captured_definition():
    """F-347: the comparison's method binds a name the definition reads."""
    prim = frog_parser.parse_primitive_file(
        "Primitive T(Int n) { deterministic injective BitString<n> eval(BitString<n> x); }"
    )
    ctx = PipelineContext(
        variables={},
        proof_let_types=NameTypeMap(),
        proof_namespace={"T": prim, "F": prim},
        subsets_pairs=[],
    )
    game = frog_parser.parse_game("""
        Game G(T F, Int n) {
            BitString<n> K;
            BitString<n> A;
            Void Initialize() { K <- BitString<n>; A = F.eval(K); }
            Bool Test(BitString<n> K) { return A == F.eval(K); }
        }
        """)
    InjectiveEqualitySimplify().apply(game, ctx)
    assert any(
        nm.transform_name == "Injective Equality Simplify" and "bound in this method" in nm.reason
        for nm in ctx.near_misses
    )


def test_fold_equivalent_return_branch_near_miss_on_init_local_shadowing_field():
    """An Initialize local shadows the field its definition's name refers to."""
    prim = frog_parser.parse_primitive_file(
        "Primitive E(Int n) { deterministic injective BitString<n> enc(BitString<n> x); }"
    )
    ctx = PipelineContext(
        variables={},
        proof_let_types=NameTypeMap(),
        proof_namespace={"E": prim, "F": prim},
        subsets_pairs=[],
    )
    game = frog_parser.parse_game("""
        Game G(E F, Int n) {
            BitString<n> a;
            BitString<n> f1;
            Void Initialize() {
                BitString<n> a <- BitString<n>;
                f1 = F.enc(a);
            }
            BitString<n> O(Bool c) {
                if (c) {
                    return f1;
                }
                return F.enc(a);
            }
        }
        """)
    FoldEquivalentReturnBranch().apply(game, ctx)
    assert any(
        nm.transform_name == "Fold Equivalent Return Branch"
        and "shadow a field" in nm.reason
        for nm in ctx.near_misses
    )


def test_injective_equality_near_miss_on_coerced_modint_argument():
    """F-348: an Int argument for a ModInt<q> parameter is reduced mod q."""
    prim = frog_parser.parse_primitive_file(
        "Primitive M(Int q, Int n) { deterministic injective BitString<n> encm(ModInt<q> x); }"
    )
    ctx = PipelineContext(
        variables={},
        proof_let_types=NameTypeMap(),
        proof_namespace={"M": prim, "E": prim},
        subsets_pairs=[],
    )
    game = frog_parser.parse_game("""
        Game G(M E, Int q, Int n) {
            Void Initialize() { }
            Bool O() { return E.encm(1) == E.encm(q + 1); }
        }
        """)
    InjectiveEqualitySimplify().apply(game, ctx)
    assert any(
        nm.transform_name == "Injective Equality Simplify" and "may not have its type" in nm.reason
        for nm in ctx.near_misses
    )


def test_inline_single_use_field_near_miss_on_skippable_definition():
    """F-349: Initialize may return before the field's definition."""
    ctx = _make_ctx()
    game = frog_parser.parse_game("""
        Game G() {
            Int G = 0;
            Bool Initialize() {
                Bool c <- Bool;
                if (c) { return true; }
                G = 5;
                return false;
            }
            Int O() { return G; }
        }
        """)
    InlineSingleUseField().apply(game, ctx)
    assert any(
        nm.transform_name == "Inline Single-Use Field" and "may return before" in nm.reason
        for nm in ctx.near_misses
    )


def test_local_fn_near_miss_sample_skippable_by_initialize_return() -> None:
    """F-349: Initialize may return before sampling F."""
    game = frog_parser.parse_game("""
        Game G() {
            Function<BitString<8>, BitString<16>> F;
            Bool Initialize() {
                Bool c <- Bool;
                if (c) { return true; }
                F <- Function<BitString<8>, BitString<16>>;
                return false;
            }
            BitString<16> Hash(BitString<8> x) {
                return F(x);
            }
        }
        """)
    ctx = _local_fn_ctx(sampled={"H"})
    result = LocalFunctionFieldToLet().apply(game, ctx)
    assert result == game
    assert any("read before its sample" in nm.reason for nm in _local_fn_misses(ctx))


@pytest.mark.parametrize(
    "initializer, reason",
    [
        (
            "H(0^8)",
            "Candidate let binding 'H' is referenced in the initializer of "
            "field 'y'",
        ),
        ("F(0^8)", "Field 'F' may be read before its sample: a field initializer"),
    ],
)
def test_local_fn_near_miss_field_initializer(initializer: str, reason: str) -> None:
    """Field initializers run before Initialize: one that queries H, or reads
    F before its sample, blocks the rewrite."""
    game = frog_parser.parse_game(f"""
        Game G() {{
            Function<BitString<8>, BitString<16>> F;
            BitString<16> y = {initializer};
            Void Initialize() {{
                F <- Function<BitString<8>, BitString<16>>;
            }}
            BitString<16> Peek() {{
                return y;
            }}
            BitString<16> Hash(BitString<8> x) {{
                return F(x);
            }}
        }}
        """)
    ctx = _local_fn_ctx(sampled={"H"})
    assert LocalFunctionFieldToLet().apply(game, ctx) == game
    assert any(reason in nm.reason for nm in _local_fn_misses(ctx))


# ---------------------------------------------------------------------------
# FoldLiteralConditions
# ---------------------------------------------------------------------------


def _fold_literal_misses(ctx: PipelineContext) -> list[NearMiss]:
    return [
        nm for nm in ctx.near_misses if nm.transform_name == "Fold Literal Conditions"
    ]


def test_fold_literal_near_miss_field_assigned_only_by_another_oracle() -> None:
    """``None == [x, f]`` stays because Query may run before Store assigns f."""
    game = frog_parser.parse_game("""
        Game G() {
            Bool f;
            Void Store(Bool v) { f = v; }
            Bool Query(Int x) { return None == [x, f]; }
        }
        """)
    ctx = _make_ctx()
    assert FoldLiteralConditions().apply(game, ctx) == game
    misses = _fold_literal_misses(ctx)
    assert [(nm.variable, nm.method) for nm in misses] == [("f", "Query")]
    assert "'f' may be unassigned" in misses[0].reason
    assert "Initialize does not assign" in misses[0].reason
    assert misses[0].suggestion is not None and "Initialize" in misses[0].suggestion


def test_fold_literal_near_miss_bare_declared_local() -> None:
    game = frog_parser.parse_game("""
        Game G() {
            Bool Query(Int x, Bool c) {
                Bool y;
                if (c) { y = true; }
                return [x, y] != None;
            }
        }
        """)
    ctx = _make_ctx()
    assert FoldLiteralConditions().apply(game, ctx) == game
    misses = _fold_literal_misses(ctx)
    assert [(nm.variable, nm.method) for nm in misses] == [("y", "Query")]
    assert "declared without a value" in misses[0].reason


def test_fold_literal_near_miss_initialize_may_return_first() -> None:
    """F-349: Initialize may return before assigning f."""
    game = frog_parser.parse_game("""
        Game G() {
            Bool f;
            Bool Initialize() {
                Bool c <- Bool;
                if (c) { return true; }
                f = false;
                return false;
            }
            Bool Query(Int x) { return None == [x, f]; }
        }
        """)
    ctx = _make_ctx()
    assert FoldLiteralConditions().apply(game, ctx) == game
    misses = _fold_literal_misses(ctx)
    assert [nm.variable for nm in misses] == ["f"]
    assert "before any return" in misses[0].reason


def test_fold_literal_near_miss_ambiguous_field_and_local() -> None:
    game = frog_parser.parse_game("""
        Game G() {
            Bool f;
            Bool Query(Int x) {
                Bool f = true;
                return None == [x, f];
            }
        }
        """)
    ctx = _make_ctx()
    assert FoldLiteralConditions().apply(game, ctx) == game
    misses = _fold_literal_misses(ctx)
    assert [nm.variable for nm in misses] == ["f"]
    assert "both a local and a game field" in misses[0].reason


def test_fold_literal_no_near_miss_when_fold_fires() -> None:
    game = frog_parser.parse_game("""
        Game G() {
            Bool f;
            Void Initialize() { f = false; }
            Bool Query(Int x) { return None == [x, f]; }
        }
        """)
    ctx = _make_ctx()
    assert FoldLiteralConditions().apply(game, ctx) != game
    assert not _fold_literal_misses(ctx)


def test_fold_literal_no_near_miss_for_none_against_variable() -> None:
    """``None == v`` is not a literal comparison: nothing almost fired."""
    game = frog_parser.parse_game("""
        Game G() {
            Bool Query(Int? v) { return None == v; }
        }
        """)
    ctx = _make_ctx()
    assert FoldLiteralConditions().apply(game, ctx) == game
    assert not _fold_literal_misses(ctx)


def test_fold_literal_near_miss_distinct_integer_literals() -> None:
    """``0 == 1`` stays: at ModInt<q> the literals may be equal mod q."""
    game = frog_parser.parse_game("""
        Game G() {
            Int Query(Int x) {
                if (0 == 1) { return 0; }
                return x;
            }
        }
        """)
    ctx = _make_ctx()
    assert FoldLiteralConditions().apply(game, ctx) == game
    misses = _fold_literal_misses(ctx)
    assert [(nm.variable, nm.method) for nm in misses] == [(None, "Query")]
    assert "0 == 1" in misses[0].reason
    assert "ModInt" in misses[0].reason


def test_fold_literal_no_near_miss_for_equal_integer_literals() -> None:
    game = frog_parser.parse_game("""
        Game G() {
            Bool Query(Int x) { return 1 == 1; }
        }
        """)
    ctx = _make_ctx()
    assert FoldLiteralConditions().apply(game, ctx) != game
    assert not _fold_literal_misses(ctx)
def _dead_null_guard_misses(body: str) -> list[NearMiss]:
    ctx = PipelineContext(
        variables={},
        proof_let_types=NameTypeMap(),
        proof_namespace={},
        subsets_pairs=[],
    )
    game = frog_parser.parse_game(f"""
        Game G() {{
            Int Test(Int x, Bool c) {{
                Int? v = x;
                {body}
                return 1;
            }}
        }}
        """)
    DeadNullGuardElimination().apply(game, ctx)
    return [
        nm
        for nm in ctx.near_misses
        if nm.transform_name == "Dead Null Guard Elimination"
    ]


@pytest.mark.parametrize(
    "write, kind",
    [
        ("if (c) { v = None; }", "an assignment"),
        ("for (Int v = 0 to 2) { x = v; }", "a loop binder"),
        ("Int? v;", "a redeclaration"),
    ],
)
def test_dead_null_guard_near_miss_on_later_write(write: str, kind: str) -> None:
    """The guard on a local initialised non-null is kept because a later
    statement may write the local."""
    misses = _dead_null_guard_misses(f"{write} if (v == None) {{ return 0; }}")
    assert len(misses) == 1
    assert misses[0].variable == "v"
    assert misses[0].method == "Test"
    assert kind in misses[0].reason


def test_dead_null_guard_near_miss_on_write_after_guard() -> None:
    misses = _dead_null_guard_misses("if (v == None) { return 0; } v = None;")
    assert len(misses) == 1 and "an assignment" in misses[0].reason


def test_dead_null_guard_near_miss_describes_renamed_local() -> None:
    """AlphaRename runs first, so the local usually has an `__aN__` name that
    never appears in the canonical diff.  The near-miss then leaves
    `variable` unset, so the diagnostic matcher keeps it, and describes the
    local by its declaration."""
    ctx = PipelineContext(
        variables={},
        proof_let_types=NameTypeMap(),
        proof_namespace={},
        subsets_pairs=[],
    )
    game = frog_parser.parse_game("""
        Game G() {
            Int Test(Int x, Bool c) {
                Int? v = x;
                if (c) { v = None; }
                if (v == None) { return 0; }
                return 1;
            }
        }
        """)
    game = AlphaRename().apply(game, ctx)
    DeadNullGuardElimination().apply(game, ctx)
    misses = [
        nm
        for nm in ctx.near_misses
        if nm.transform_name == "Dead Null Guard Elimination"
    ]
    assert len(misses) == 1
    assert misses[0].variable is None
    assert misses[0].method == "Test"
    assert "'Int?'" in misses[0].reason and "'x'" in misses[0].reason
    assert "__a" not in misses[0].reason


def _dead_null_guard_game_misses(source: str) -> list[NearMiss]:
    ctx = PipelineContext(
        variables={},
        proof_let_types=NameTypeMap(),
        proof_namespace={},
        subsets_pairs=[],
    )
    DeadNullGuardElimination().apply(frog_parser.parse_game(source), ctx)
    return [
        nm
        for nm in ctx.near_misses
        if nm.transform_name == "Dead Null Guard Elimination"
    ]


def test_dead_null_guard_near_miss_none_test_name_bound_twice() -> None:
    """A test against None outside a guard is folded only when the operand's
    declared type is trusted; `w` is bound as `Int?` and as `Int`."""
    misses = _dead_null_guard_game_misses("""
        Game G() {
            Bool Test(Int? w, Bool c) {
                if (c) {
                    Int w = 1;
                }
                return c && w != None;
            }
        }
        """)
    assert len(misses) == 1
    assert misses[0].variable == "w"
    assert misses[0].method == "Test"
    assert "under more than one type" in misses[0].reason


def test_dead_null_guard_near_miss_none_test_unassigned_read() -> None:
    """The same caution as for guards: `r` may be unassigned when Query runs
    before Store."""
    misses = _dead_null_guard_game_misses("""
        Game G() {
            Bool r;
            Void Store(Bool v) { r = v; }
            Bool Query(Bool c) {
                return c && r != None;
            }
        }
        """)
    assert len(misses) == 1
    assert misses[0].method == "Query"
    assert "compares with None" in misses[0].reason
    assert "reads 'r', which may be unassigned" in misses[0].reason


def test_dead_null_guard_no_near_miss_when_none_test_folds() -> None:
    misses = _dead_null_guard_game_misses("""
        Game G() {
            Bool Test(Int x, Bool c) {
                return c && x != None;
            }
        }
        """)
    assert not misses


def _dead_null_guard_tuple_misses(body: str, rename: bool = False) -> list[NearMiss]:
    ctx = PipelineContext(
        variables={},
        proof_let_types=NameTypeMap(),
        proof_namespace={},
        subsets_pairs=[],
    )
    game = frog_parser.parse_game(f"""
        Game G() {{
            Int Test(Int x, Int y, Bool c) {{
                [Int, Int]? v = [x, y];
                {body}
                return 1;
            }}
        }}
        """)
    if rename:
        game = AlphaRename().apply(game, ctx)
    DeadNullGuardElimination().apply(game, ctx)
    return [
        nm
        for nm in ctx.near_misses
        if nm.transform_name == "Dead Null Guard Elimination"
    ]


@pytest.mark.parametrize(
    "write, kind",
    [
        ("if (c) { v = None; }", "an assignment"),
        ("if (c) { v = [y, x]; }", "an assignment"),
        ("v[0] = 5;", "an element write"),
    ],
)
def test_dead_null_guard_near_miss_on_written_tuple_literal(
    write: str, kind: str
) -> None:
    """A tuple literal is non-null, so a guard kept on an optional local
    initialised to one, because of a later write, is reported like any
    other."""
    misses = _dead_null_guard_tuple_misses(f"{write} if (v == None) {{ return 0; }}")
    assert len(misses) == 1
    assert misses[0].variable == "v"
    assert misses[0].method == "Test"
    assert kind in misses[0].reason


def test_dead_null_guard_near_miss_describes_renamed_tuple_local() -> None:
    misses = _dead_null_guard_tuple_misses(
        "if (c) { v = None; } if (v == None) { return 0; }", rename=True
    )
    assert len(misses) == 1
    assert misses[0].variable is None
    assert "'[Int, Int]?'" in misses[0].reason and "'[x, y]'" in misses[0].reason
    assert "__a" not in misses[0].reason


def test_dead_null_guard_no_near_miss_when_tuple_literal_guard_removed() -> None:
    assert not _dead_null_guard_tuple_misses("if (v == None) { return 0; }")


def test_dead_null_guard_no_near_miss_when_guard_removed() -> None:
    assert not _dead_null_guard_misses("if (v == None) { return 0; }")


def test_dead_null_guard_no_near_miss_without_guard() -> None:
    """A written local with no guard on it is not a declined rewrite."""
    assert not _dead_null_guard_misses("if (c) { v = None; }")


def test_dead_null_guard_no_near_miss_for_local_initialised_none() -> None:
    """A guard on a genuinely nullable local is not a near-miss."""
    ctx = PipelineContext(
        variables={},
        proof_let_types=NameTypeMap(),
        proof_namespace={},
        subsets_pairs=[],
    )
    game = frog_parser.parse_game("""
        Game G() {
            Int Test(Int x) {
                Int? v = None;
                v = x;
                if (v == None) { return 0; }
                return 1;
            }
        }
        """)
    DeadNullGuardElimination().apply(game, ctx)
    assert not ctx.near_misses


def _inline_tuple_literal_misses(body: str) -> list[NearMiss]:
    # pylint: disable=import-outside-toplevel
    from proof_frog.transforms.inlining import InlineLocalTupleLiteral

    ctx = _make_ctx()
    game = frog_parser.parse_game(f"""
        Game G() {{
            [Int, Int] v;
            [Int, Int] w;
            Map<Int, Int> M;
            Int Test(Int y, Bool c) {{
                {body}
            }}
        }}
        """)
    InlineLocalTupleLiteral().apply(game, ctx)
    return [
        nm for nm in ctx.near_misses if nm.transform_name == "Inline Local Tuple Literal"
    ]


def test_inline_local_tuple_literal_near_miss_on_self_reference() -> None:
    """An element that reads an outer `v` cannot be substituted for the
    local's `v[k]`: the pass declines and says why."""
    misses = _inline_tuple_literal_misses("[Int, Int] v = [v[0], y]; return v[0];")
    assert len(misses) == 1
    assert misses[0].variable == "v"
    assert "outer variable also named 'v'" in misses[0].reason


def test_inline_local_tuple_literal_no_near_miss_without_self_reference() -> None:
    assert not _inline_tuple_literal_misses("[Int, Int] v = [w[0], y]; return v[0];")


@pytest.mark.parametrize(
    "body, what",
    [
        ("[Int, Int] v = [M[y], 1]; return v[1];", "drop that read"),
        ("[Int, Int]? v = [M[y], 1]; return v[1];", "drop that read"),
        (
            "[Int, Int] v = [M[y], 1]; if (c) { return v[0]; } return v[1];",
            "move that read",
        ),
    ],
)
def test_inline_local_tuple_literal_near_miss_on_undefined_read(
    body: str, what: str
) -> None:
    """F-157: an element that indexes a map is not dropped or moved."""
    misses = _inline_tuple_literal_misses(body)
    assert len(misses) == 1
    assert misses[0].variable == "v"
    assert "element 0 indexes a map or array" in misses[0].reason
    assert what in misses[0].reason


def test_inline_local_tuple_literal_no_near_miss_when_read_stays_put() -> None:
    assert not _inline_tuple_literal_misses(
        "[Int, Int] v = [M[y], 1]; return v[0] + v[1];"
    )


def _dead_null_guard_unassigned_misses(initialize: str, body: str) -> list[NearMiss]:
    ctx = _make_ctx()
    game = frog_parser.parse_game(f"""
        Game G() {{
            Bool f;
            {initialize}
            Void Store(Bool v) {{ f = v; }}
            Int Query(Int x) {{
                {body}
                return x;
            }}
        }}
        """)
    DeadNullGuardElimination().apply(game, ctx)
    return [
        nm
        for nm in ctx.near_misses
        if nm.transform_name == "Dead Null Guard Elimination"
    ]


@pytest.mark.parametrize(
    "body, what",
    [
        ("if ([x, f] == None) { return 0; }", "the expression it tests"),
        (
            "[Int, Bool]? t = [x, f]; if (t == None) { return 0; }",
            "the initialiser of the local it tests",
        ),
    ],
)
def test_dead_null_guard_near_miss_on_unassigned_read(body: str, what: str) -> None:
    """A guard that can never fire is kept because removing it would drop
    the read of a field only another oracle assigns."""
    misses = _dead_null_guard_unassigned_misses("", body)
    assert len(misses) == 1
    assert misses[0].variable == "f"
    assert misses[0].method == "Query"
    assert what in misses[0].reason
    assert "reads 'f', which may be unassigned" in misses[0].reason
    assert "Initialize does not assign" in misses[0].reason


@pytest.mark.parametrize(
    "body",
    [
        "if ([x, f] == None) { return 0; }",
        "[Int, Bool]? t = [x, f]; if (t == None) { return 0; }",
    ],
)
def test_dead_null_guard_no_near_miss_when_read_assigned(body: str) -> None:
    assert not _dead_null_guard_unassigned_misses(
        "Void Initialize() { f = false; }", body
    )


def _symbolic_misses(expression: str) -> list[NearMiss]:
    ctx = _make_ctx_with_n()
    game = frog_parser.parse_game(f"""
        Game G() {{
            Int Test(Int x) {{
                return {expression};
            }}
        }}
        """)
    SymbolicComputation().apply(game, ctx)
    return [nm for nm in ctx.near_misses if nm.transform_name == "Symbolic Computation"]


@pytest.mark.parametrize(
    "expression, operand",
    [
        ("5 - -3", "-3"),
        ("-2 + 2", "-2"),
        ("n + -n", "-n"),
        ("-2 + -n", "-2"),
    ],
)
def test_symbolic_near_miss_on_negated_operand(expression: str, operand: str) -> None:
    """The pass does not evaluate a negation, so arithmetic on ``-c`` stays."""
    misses = _symbolic_misses(expression)
    assert len(misses) == 1
    assert misses[0].variable is None
    assert misses[0].method == "Test"
    assert f"'{expression}' not folded" in misses[0].reason
    assert f"operand '{operand}' is a negation" in misses[0].reason
    # The negation may not be the author's, so the wording must not assume it.
    assert "written in the game or left by an earlier fold" in misses[0].reason
    assert misses[0].suggestion is not None
    assert "Make both games reach the same arithmetic" in misses[0].suggestion


def test_symbolic_near_miss_on_negation_from_earlier_fold() -> None:
    """``3 - 5`` folds to ``-2``; once inlined, ``-2 + 2`` is blocked by a
    negation the author never wrote, and the near miss still reports it."""
    ctx = _make_ctx()
    game = frog_parser.parse_game("""
        Game G() {
            Int Test() {
                Int y = 3 - 5;
                return y + 2;
            }
        }
        """)
    game = SymbolicComputation().apply(game, ctx)
    assert not ctx.near_misses
    game = InlineSingleUseVariable().apply(game, ctx)
    SymbolicComputation().apply(game, ctx)
    misses = [
        nm for nm in ctx.near_misses if nm.transform_name == "Symbolic Computation"
    ]
    assert len(misses) == 1
    assert misses[0].method == "Test"
    assert "'-2 + 2' not folded" in misses[0].reason
    assert "operand '-2' is a negation" in misses[0].reason
    assert "left by an earlier fold" in misses[0].reason
    assert misses[0].suggestion is not None
    assert "Make both games reach the same arithmetic" in misses[0].suggestion


@pytest.mark.parametrize(
    "expression",
    [
        "5 - 3",
        "x + -3",  # x has no value either way
        "-x + 3",  # x is not a constant
        "x == -3",  # not arithmetic
        "|0b11| * 5",  # not a negation
    ],
)
def test_symbolic_no_near_miss(expression: str) -> None:
    assert not _symbolic_misses(expression)


def test_symbolic_no_near_miss_on_bit_string_literal() -> None:
    """XOR of bit-string literals is not arithmetic the pass skipped."""
    ctx = _make_ctx()
    game = frog_parser.parse_game("""
        Game G() {
            BitString<2> Test() {
                return 1^2 + 0^2;
            }
        }
        """)
    SymbolicComputation().apply(game, ctx)
    assert not ctx.near_misses


@pytest.mark.parametrize("expression", ["0 / 0", "5 / 0", "(2 - 1) / 0"])
def test_symbolic_near_miss_on_division_by_zero(expression: str) -> None:
    """Division by zero has an unspecified value, so ``c / 0`` is not folded
    (Python's floor division used to raise and abort the proof)."""
    misses = _symbolic_misses(expression)
    assert len(misses) == 1
    assert misses[0].method == "Test"
    assert misses[0].variable is None
    reason = misses[0].reason
    assert "not folded: division by zero has an unspecified value" in reason
    assert misses[0].suggestion is not None
    assert "write the same division in the other game" in misses[0].suggestion


@pytest.mark.parametrize("expression", ["0 / 5", "6 / 3", "n / 0", "x / 0"])
def test_symbolic_no_near_miss_on_division(expression: str) -> None:
    """Folded divisions, and divisions the pass never evaluates (a symbolic
    or unknown dividend), report nothing."""
    assert not _symbolic_misses(expression)


def _duplicate_fields_misses(source: str) -> list[NearMiss]:
    ctx = _make_ctx()
    RemoveDuplicateFields().apply(frog_parser.parse_game(source), ctx)
    return [
        nm for nm in ctx.near_misses if nm.transform_name == "Remove Duplicate Fields"
    ]


@pytest.mark.parametrize(
    "fields, why",
    [
        (
            "BitString<1> h = 0b0; BitString<1> n = 0b1;",
            "they start from different initializers",
        ),
        ("BitString<1> h = 0b0; BitString<1> n;", "they start from different"),
        (
            "BitString<1> h = S.F(); BitString<1> n = S.F();",
            "their initializers make calls",
        ),
    ],
)
def test_duplicate_fields_near_miss_on_initial_values(fields: str, why: str) -> None:
    """Every write pairs, so only the initial values block the merge."""
    misses = _duplicate_fields_misses(f"""
        Game G() {{
            {fields}
            Void Flip() {{
                h = h + 0b1;
                n = n + 0b1;
            }}
            BitString<1> Get() {{
                return n;
            }}
        }}
        """)
    assert len(misses) == 1
    assert misses[0].variable is None
    assert misses[0].method is None
    assert "Fields 'h' and 'n' not merged: every write updates both alike" in (
        misses[0].reason
    )
    assert why in misses[0].reason


@pytest.mark.parametrize(
    "fields, body, why",
    [
        ("Map<Int, Int> A; Map<Int, Int> B;", "A[k] = 1;", "an element write"),
        (
            "Map<Int, Int> A; Map<Int, Int> B;",
            "A[k] = 1; B[k] = 2;",
            "an element write changes 'A' alone: no write 'B[k] = 1;' follows "
            "it in the same block",
        ),
        (
            "Map<Int, Int> A; Map<Int, Int> B;",
            "A[k] = 1; k = 2; B[k] = 1;",
            "an element write changes 'A' alone: a statement before "
            "'B[k] = 1;' changes 'k', which the write reads",
        ),
        (
            "Map<Int, Int> A; Map<Int, Int> B;",
            "A[k] = 1; Int y = |B|; B[k] = 1;",
            "an element write changes 'A' alone: a statement before "
            "'B[k] = 1;' uses 'A' or 'B'",
        ),
        (
            "Map<Int, Int> A; Map<Int, Int> B;",
            "A[|A|] = 1; B[|A|] = 1;",
            "an element write changes 'A' alone: its index or value reads 'A'",
        ),
        (
            "Map<Int, Int> A; Map<Int, Int> B;",
            "A[k] = S.F(); B[k] = S.F();",
            "an element write changes 'A' alone: it makes a call",
        ),
        (
            "Set<Int> S; BitString<8> A; BitString<8> B;",
            "A <-uniq[S] BitString<8>;",
            "an exclusion sample changes 'A' alone",
        ),
        (
            "Set<BitString<8>> A; Set<BitString<8>> B;",
            "BitString<8> x <-uniq[A] BitString<8>;",
            "a '<-uniq' sample inserts into 'A' alone",
        ),
        (
            "Int A; Int B;",
            "for (Int A = 0 to 3) { k = k + B; }",
            "a loop binder rebinds 'A'",
        ),
        ("Int A; Int B;", "Int B = 1;", "a local declaration rebinds 'B'"),
    ],
)
def test_duplicate_fields_near_miss_on_unpaired_write(
    fields: str, body: str, why: str
) -> None:
    """Every other write pairs, so this write alone blocks the merge."""
    misses = _duplicate_fields_misses(f"""
        Game G() {{
            {fields}
            Void Put(Int k) {{
                {body}
            }}
        }}
        """)
    assert len(misses) == 1
    assert misses[0].variable is None
    assert misses[0].method == "Put"
    assert misses[0].reason.startswith("Fields 'A' and 'B' not merged: ")
    assert why in misses[0].reason


@pytest.mark.parametrize(
    "body, suggestion",
    [
        ("A[k] = 1; k = 2; B[k] = 1;", "Write the same element of the other field"),
        ("A[k] = 1;", "Write the same element of the other field"),
        ("A[k] = S.F(); B[k] = S.F();", "Store the call's result in a local"),
        ("A[|A|] = 1; B[|A|] = 1;", "Read the field into a local"),
    ],
)
def test_duplicate_fields_near_miss_suggestion_for_element_write(
    body: str, suggestion: str
) -> None:
    misses = _duplicate_fields_misses(f"""
        Game G() {{
            Map<Int, Int> A;
            Map<Int, Int> B;
            Void Put(Int k) {{
                {body}
            }}
        }}
        """)
    assert len(misses) == 1
    assert misses[0].suggestion is not None
    assert suggestion in misses[0].suggestion


@pytest.mark.parametrize(
    "fields, body",
    [
        # Merged.
        ("Int A = 0; Int B = 0;", "A = A + k; B = B + k;"),
        ("Map<Int, Int> A; Map<Int, Int> B;", "A[k] = 1; B[k] = 1;"),
        # A write to one field only.
        ("Int A = 0; Int B = 1;", "A = k;"),
        ("Map<Int, Int> A; Map<Int, Int> B;", "A[k] = 1; B = A;"),
    ],
)
def test_duplicate_fields_no_near_miss(fields: str, body: str) -> None:
    assert not _duplicate_fields_misses(f"""
        Game G() {{
            {fields}
            Void Put(Int k) {{
                {body}
            }}
        }}
        """)


def test_duplicate_fields_no_near_miss_for_never_written_constants() -> None:
    """No write pairs the fields: they are two different constants."""
    assert not _duplicate_fields_misses("""
        Game G() {
            Int a = 1;
            Int b = 2;
            Int Get() {
                return a + b;
            }
        }
        """)


def test_duplicate_fields_constants_do_not_hide_real_near_miss() -> None:
    """Never-written constants `a`, `b` report nothing, so after dedupe the
    surviving near miss is the one for `c`, `d`, which every write updates
    alike."""
    misses = deduplicate_near_misses(_duplicate_fields_misses("""
        Game G() {
            Int a = 1;
            Int b = 2;
            Int c = 0;
            Int d = 5;
            Void Flip() {
                c = c + 1;
                d = d + 1;
            }
            Int Get() {
                return a + b + d;
            }
        }
        """))
    assert len(misses) == 1
    assert "Fields 'c' and 'd' not merged" in misses[0].reason


def _challenge_exclusion_misses(initialize: str) -> list[NearMiss]:
    ctx = _rc3_ctx()
    game = frog_parser.parse_game(f"""
        Game G(Bool c) {{
            Function<BitString<2>, BitString<2>> e;
            BitString<2> U;
            BitString<2> p;
            Void Initialize() {{
                e <- Function<BitString<2>, BitString<2>>;
                U = 0b00;
                {initialize}
            }}
            BitString<2> Hash(BitString<2> pm) {{
                if (pm == U) {{
                    return 0^2;
                }}
                return e(pm);
            }}
        }}
        """)
    _RC3_ChalExcl().apply(game, ctx)
    return [
        nm
        for nm in ctx.near_misses
        if nm.transform_name == "Challenge Exclusion RF To Uniform"
    ]


@pytest.mark.parametrize(
    "initialize, name",
    [
        ("p = e(U); U = 0b11;", "U"),
        ("BitString<2> x = U; if (c) { x = 0b11; } p = e(x);", "x"),
        ("BitString<2> x = U; U <- BitString<2>; p = e(x);", "U"),
    ],
)
def test_challenge_exclusion_near_miss_on_rewritten_argument(
    initialize: str, name: str
) -> None:
    """The Initialize call is kept because Initialize may write something its
    argument depends on after reading it."""
    misses = _challenge_exclusion_misses(initialize)
    assert len(misses) == 1
    assert misses[0].variable == "e"
    assert misses[0].method == "Initialize"
    assert f"may write '{name}' after the argument" in misses[0].reason


def test_challenge_exclusion_no_near_miss_on_stable_argument() -> None:
    assert not _challenge_exclusion_misses("BitString<2> x = U; p = e(x);")


def _challenge_exclusion_oracle_misses(hash_body: str) -> list[NearMiss]:
    ctx = _rc3_ctx()
    game = frog_parser.parse_game(f"""
        Game G(Bool c) {{
            Function<BitString<2>, BitString<2>> e;
            BitString<2> U;
            BitString<2> p;
            Void Initialize() {{
                e <- Function<BitString<2>, BitString<2>>;
                U = 0b00;
                p = e(U);
            }}
            BitString<2> Hash(BitString<2> pm) {{
                {hash_body}
            }}
        }}
        """)
    _RC3_ChalExcl().apply(game, ctx)
    return [
        nm
        for nm in ctx.near_misses
        if nm.transform_name == "Challenge Exclusion RF To Uniform"
    ]


@pytest.mark.parametrize(
    "hash_body, name",
    [
        (
            "BitString<2> q = pm; pm = 0b11; "
            "if (pm == U) { return 0^2; } return e(q);",
            "pm",
        ),
        (
            "BitString<2> q = pm; if (pm == U) { return 0^2; } "
            "if (c) { q = U; } return e(q);",
            "q",
        ),
    ],
)
def test_challenge_exclusion_near_miss_on_oracle_rewritten_value(
    hash_body: str, name: str
) -> None:
    """The Initialize call is kept because the oracle may write something its
    guard or its random-function argument reads."""
    misses = _challenge_exclusion_oracle_misses(hash_body)
    assert len(misses) == 1
    assert misses[0].variable == "e"
    assert misses[0].method == "Hash"
    assert f"may write '{name}', which its exclusion guard" in misses[0].reason


def test_challenge_exclusion_no_near_miss_on_stable_oracle_value() -> None:
    assert not _challenge_exclusion_oracle_misses(
        "BitString<2> q = pm; if (pm == U) { return 0^2; } return e(q);"
    )


def _fresh_input_misses(initialize: str, oracle: str = "") -> list[NearMiss]:
    ctx = _make_ctx()
    game = frog_parser.parse_game(f"""
        Game G() {{
            Function<BitString<2>, BitString<2>> H;
            Set<BitString<2>> seen;
            BitString<2> y;
            Void Initialize() {{
                H <- Function<BitString<2>, BitString<2>>;
                {initialize}
            }}
            {oracle}
            BitString<2> Fresh() {{
                BitString<2> v <-uniq[seen] BitString<2>;
                return H(v);
            }}
        }}
        """)
    FreshInputRFToUniform().apply(game, ctx)
    return [
        nm for nm in ctx.near_misses if nm.transform_name == "Fresh Input RF To Uniform"
    ]


@pytest.mark.parametrize(
    "initialize, oracle, method, name",
    [
        (
            "BitString<2> u = 0b00; seen = seen union {u}; u = 0b11; y = H(u);",
            "",
            "Initialize",
            "u",
        ),
        (
            "",
            "BitString<2> Hash(BitString<2> x) "
            "{ seen = seen union {x}; x = 0b00; return H(x); }",
            "Hash",
            "x",
        ),
        (
            "",
            "BitString<2> Hash(BitString<2> x) "
            "{ BitString<2> w <-uniq[seen] BitString<2>; w = x; return H(w); }",
            "Hash",
            "w",
        ),
    ],
)
def test_fresh_input_near_miss_on_rewritten_insertion(
    initialize: str, oracle: str, method: str, name: str
) -> None:
    """Fresh keeps H(v) because a method may change the value it inserted
    into seen before querying H on it."""
    misses = _fresh_input_misses(initialize, oracle)
    assert len(misses) == 1
    assert misses[0].variable == "H"
    assert f"'{method}' inserts '{name}' into 'seen' but may change it" in (
        misses[0].reason
    )


def test_fresh_input_near_miss_on_uninserted_call() -> None:
    misses = _fresh_input_misses(
        "", "BitString<2> Hash(BitString<2> x) { return H(x); }"
    )
    assert len(misses) == 1
    assert "does not add its argument" in misses[0].reason
    # The fix is to record every query in seen, not to switch to
    # <-uniq[H.domain], which holds no query either.
    assert misses[0].suggestion == (
        "Draw every point the random function is queried on (its matching "
        "component) with <-uniq[seen], or insert it into 'seen' in Initialize "
        "before the draw"
    )


def test_fresh_input_no_near_miss_on_recorded_value() -> None:
    assert not _fresh_input_misses(
        "BitString<2> u = 0b00; seen = seen union {u}; y = H(u);"
    )


@pytest.mark.parametrize(
    "oracle, inserted",
    [
        (
            "BitString<2> Hash(BitString<2> x) "
            "{ seen = seen union {S.f(x)}; return H(S.f(x)); }",
            "S.f(x)",
        ),
        (
            "BitString<2> Hash() { seen = seen union {S.G()}; return H(S.G()); }",
            "S.G()",
        ),
    ],
)
def test_fresh_input_near_miss_on_nondeterministic_insertion(
    oracle: str, inserted: str
) -> None:
    """Hash inserts one value of a non-deterministic call and queries H on
    another evaluation, so Fresh keeps H(v)."""
    misses = _fresh_input_misses("", oracle)
    assert len(misses) == 1
    assert misses[0].variable == "H"
    assert f"'Hash' inserts '{inserted}' into 'seen'" in misses[0].reason
    assert "not annotated deterministic" in misses[0].reason


def _fresh_input_domain_misses(initialize: str, oracle: str = "") -> list[NearMiss]:
    ctx = _make_ctx()
    game = frog_parser.parse_game(f"""
        Game G() {{
            Function<BitString<2>, BitString<2>> H;
            BitString<2> y;
            Void Initialize() {{
                H <- Function<BitString<2>, BitString<2>>;
                {initialize}
            }}
            {oracle}
            BitString<2> Fresh() {{
                BitString<2> v <-uniq[H.domain] BitString<2>;
                return H(v);
            }}
        }}
        """)
    FreshInputRFToUniform().apply(game, ctx)
    return [
        nm for nm in ctx.near_misses if nm.transform_name == "Fresh Input RF To Uniform"
    ]


@pytest.mark.parametrize(
    "initialize, oracle, method, point",
    [
        ("", "BitString<2> Hash(BitString<2> x) { return H(x); }", "Hash", "x"),
        ("y = H(0b00);", "", "Initialize", "0b00"),
        # A draw overwritten before the query (this near miss used to go
        # through the insertion branch, placed where diagnoses hide it).
        (
            "",
            "BitString<2> Hash(BitString<2> a) { "
            "BitString<2> x <-uniq[H.domain] BitString<2>; x = a; return H(x); }",
            "Hash",
            "x",
        ),
        # A draw the walk does not see: made in another method.
        (
            "y <-uniq[H.domain] BitString<2>;",
            "BitString<2> Hash() { return H(y); }",
            "Hash",
            "y",
        ),
    ],
)
def test_fresh_input_near_miss_on_undrawn_rf_domain_query(
    initialize: str, oracle: str, method: str, point: str
) -> None:
    """F-002: H.domain holds only the points <-uniq[H.domain] drew, so a query
    of H on any point not drawn there earlier in the same method may be on
    v, and Fresh keeps H(v)."""
    misses = _fresh_input_domain_misses(initialize, oracle)
    assert len(misses) == 1
    assert (
        f"'{method}' queries 'H' on '{point}', which no earlier "
        f"<-uniq[H.domain] draw in '{method}' fixes" in misses[0].reason
    )
    assert f"'{point}' may be the point drawn here" in misses[0].reason
    # Fields are renamed in canonical diffs: no variable filter.  The near
    # miss sits where the rewrite was declined.
    assert misses[0].variable is None
    assert misses[0].method == "Fresh"
    assert misses[0].suggestion is not None
    assert "drawn with <-uniq[H.domain] earlier in the same method" in (
        misses[0].suggestion
    )


@pytest.mark.parametrize(
    "exclusion, initialize, suggestion",
    [
        ("H.domain", "", "Make the query in a method, on a point drawn there"),
        # The insertion is there already; a field initializer's query still
        # does not count, so the near miss must not suggest inserting it.
        (
            "seen",
            "seen = seen union {0b00};",
            "or in Initialize after inserting the point into 'seen', before "
            "the draw",
        ),
    ],
)
def test_fresh_input_near_miss_on_query_in_field_initializer(
    exclusion: str, initialize: str, suggestion: str
) -> None:
    """A sampled let: H is the random function in field initializers, and a
    query there never counts, with either kind of exclusion set."""
    ctx = _make_ctx()
    ctx.proof_let_types.set(
        "H",
        frog_ast.FunctionType(
            frog_ast.BitStringType(frog_ast.Integer(2)),
            frog_ast.BitStringType(frog_ast.Integer(2)),
        ),
    )
    ctx.sampled_let_names = {"H"}
    game = frog_parser.parse_game(f"""
        Game G() {{
            Set<BitString<2>> seen;
            BitString<2> y = H(0b00);
            Void Initialize() {{
                {initialize}
            }}
            BitString<2> Peek() {{
                return y;
            }}
            BitString<2> Fresh() {{
                BitString<2> v <-uniq[{exclusion}] BitString<2>;
                return H(v);
            }}
        }}
        """)
    FreshInputRFToUniform().apply(game, ctx)
    misses = [
        nm for nm in ctx.near_misses if nm.transform_name == "Fresh Input RF To Uniform"
    ]
    assert len(misses) == 1
    assert misses[0].reason.startswith(
        "the initializer of field 'y' queries 'H' on '0b00', and a query in a "
        "field initializer never counts"
    )
    assert "does not add its argument" not in misses[0].reason
    assert misses[0].suggestion is not None
    assert suggestion in misses[0].suggestion
    assert "insert it into" not in misses[0].suggestion
    assert misses[0].variable is None
    assert misses[0].method == "Fresh"


def test_fresh_input_near_miss_does_not_quote_minted_names() -> None:
    """An alpha-renamed local (__a0__) is not a name the user wrote, so the
    near miss describes the point instead of quoting it."""
    misses = _fresh_input_domain_misses(
        "",
        "BitString<2> Hash(BitString<2> a) { "
        "BitString<2> __a0__ <-uniq[H.domain] BitString<2>; __a0__ = a; "
        "return H(__a0__); }",
    )
    assert len(misses) == 1
    assert "'Hash' queries 'H' on a point that no earlier <-uniq[H.domain] draw" in (
        misses[0].reason
    )
    assert "that point may be the point drawn here" in misses[0].reason
    assert "__a0__" not in misses[0].reason


@pytest.mark.parametrize(
    "exclusion, oracle, reason, suggestion",
    [
        # Another function's hidden set says nothing about H's queries.
        (
            "K.domain",
            "",
            "'K.domain' is neither 'H.domain' nor a game field",
            "Draw the input with <-uniq[H.domain], or from a never-reset field set",
        ),
        # A method parameter is not kept between calls.
        (
            "S",
            "",
            "'S' is neither 'H.domain' nor a game field",
            "Draw the input with <-uniq[H.domain], or from a never-reset field set",
        ),
        # A field set that an oracle resets.
        (
            "seen",
            "Void Reset() { seen = {}; }",
            "'seen' is assigned other than by 'seen = seen union {..}'",
            "Only add to 'seen'",
        ),
    ],
)
def test_fresh_input_near_miss_on_unsuitable_exclusion_set(
    exclusion: str, oracle: str, reason: str, suggestion: str
) -> None:
    """When the exclusion set itself is the problem, the near miss says so
    rather than blaming a call site."""
    ctx = _make_ctx()
    game = frog_parser.parse_game(f"""
        Game G() {{
            Function<BitString<2>, BitString<2>> H;
            Function<BitString<2>, BitString<2>> K;
            Set<BitString<2>> seen;
            Void Initialize() {{
                H <- Function<BitString<2>, BitString<2>>;
                K <- Function<BitString<2>, BitString<2>>;
            }}
            {oracle}
            BitString<2> Fresh(Set<BitString<2>> S) {{
                BitString<2> v <-uniq[{exclusion}] BitString<2>;
                return H(v);
            }}
        }}
        """)
    FreshInputRFToUniform().apply(game, ctx)
    misses = [
        nm for nm in ctx.near_misses if nm.transform_name == "Fresh Input RF To Uniform"
    ]
    assert len(misses) == 1
    assert reason in misses[0].reason
    assert misses[0].suggestion is not None
    assert suggestion in misses[0].suggestion


def test_fresh_input_no_near_miss_when_every_rf_domain_query_is_drawn() -> None:
    assert not _fresh_input_domain_misses(
        "BitString<2> u <-uniq[H.domain] BitString<2>; y = H(u);",
        "BitString<2> Hash() { BitString<2> x <-uniq[H.domain] BitString<2>; "
        "return H(x); }",
    )


# ---------------------------------------------------------------------------
# ExtractRepeatedTupleAccess: tuple-typed field bases
# ---------------------------------------------------------------------------


def _extract_field_misses(methods: str, init: str) -> list[NearMiss]:
    game = frog_parser.parse_game(
        f"""
        Game TestGame() {{
            [Int, Int] f;
            Void Initialize() {{ {init} }}
            {methods}
        }}
        """
    )
    ctx = _make_ctx()
    result = ExtractRepeatedTupleAccess().apply(game, ctx)
    assert result == game  # transform should NOT have fired
    return [
        nm
        for nm in ctx.near_misses
        if nm.transform_name == "Extract Repeated Tuple Access"
    ]


@pytest.mark.parametrize(
    "methods, init, reason",
    [
        (
            "Void Store() { f = K.Get(); } Int Q() { return f[1] + f[1]; }",
            "",
            "may be unassigned when the oracle runs, because Initialize does"
            " not assign it",
        ),
        (
            "Int Q() { Int x = f[1]; f = K.Get(); return x + f[1]; }",
            "f = K.Get();",
            "writes or rebinds the field",
        ),
        (
            "Void Reset() { f = K.Get(); }"
            " Int Q() { Int x = f[1]; Reset(); return x + f[1]; }",
            "f = K.Get();",
            "calls a method of the game",
        ),
        # Initialize runs Q before it assigns f.
        (
            "Int Q(Bool c) { if (c) { return 0; } return f[1] + f[1]; }",
            "Int r = TestGame.Q(true); f = K.Get();",
            "because Initialize calls a method of the game before assigning it",
        ),
        # Initialize does assign f at top level, but a local of the same name
        # may be what the assignment targets.
        (
            "Int Q() { return f[1] + f[1]; }",
            "[Int, Int] f = K.Get(); f = K.Get();",
            "because Initialize also binds a local named 'f'",
        ),
        # Q binds a local named f in a branch, so the pass leaves the field
        # alone in the whole method, though the reads after the branch are of
        # the field.
        (
            "Int Q(Bool c) { if (c) { [Int, Int] f = K.Get(); return f[0]; }"
            " return f[1] + f[1]; }",
            "f = K.Get();",
            "the method also binds a local or loop binder named 'f'",
        ),
        (
            "Int Q(Set<[Int, Int]> S) { for ([Int, Int] f in S) { }"
            " return f[1] + f[1]; }",
            "f = K.Get();",
            "the method also binds a local or loop binder named 'f'",
        ),
    ],
)
def test_extract_field_near_miss(methods: str, init: str, reason: str) -> None:
    """A repeated read of a tuple field that the pass declines to extract is
    reported, naming the field, the oracle and the unmet condition."""
    misses = _extract_field_misses(methods, init)
    assert len(misses) == 1
    assert misses[0].variable == "f"
    assert misses[0].method == "Q"
    assert "f[1]" in misses[0].reason
    assert reason in misses[0].reason


@pytest.mark.parametrize(
    "methods, init",
    [
        # A parameter named f: every read of f in Q is of the parameter.
        ("Int Q(Array<Int, 2> f) { return f[1] + f[1]; }", ""),
        # The full reconstruction [f[0], f[1]] declines the extraction for
        # any base, so the unassigned field is not what blocks it.
        (
            "Void Store() { f = K.Get(); }"
            " [Int, Int] Q() { Int x = f[1] + f[1]; return [f[0], f[1]]; }",
            "",
        ),
        # An index outside the tuple declines for any base as well.
        (
            "Void Store() { f = K.Get(); } Int Q() { return f[2] + f[2]; }",
            "",
        ),
    ],
)
def test_extract_field_no_near_miss_when_another_rule_declines(
    methods: str, init: str
) -> None:
    """A field condition is reported only when it is what blocks the
    extraction."""
    assert not _extract_field_misses(methods, init)
@pytest.mark.parametrize(
    "oracle, inserted",
    [
        (
            "BitString<2> Hash(BitString<2> x) "
            "{ seen = seen union {x}; return H(x); }",
            "x",
        ),
        (
            "BitString<2> Hash() { seen = seen union {0b00}; return H(0b00); }",
            "0b00",
        ),
        # Sound because of the guard, but the gate does not read it.
        (
            "BitString<2> Hash(BitString<2> x) { if (x in seen) { return 0b00; } "
            "seen = seen union {x}; return H(x); }",
            "x",
        ),
    ],
)
def test_fresh_input_near_miss_on_oracle_recorded_query(
    oracle: str, inserted: str
) -> None:
    """Hash records its query in seen, but the adversary may call Hash after
    Fresh draws v, so Fresh keeps H(v) and the near miss names the site."""
    misses = _fresh_input_misses("", oracle)
    assert len(misses) == 1
    assert misses[0].variable == "H"
    assert (
        f"'Hash' inserts '{inserted}' into 'seen' before calling 'H' on it, "
        "but the adversary may call 'Hash' after 'v' is drawn"
    ) in misses[0].reason
    assert misses[0].suggestion is not None
    assert "in Initialize before the draw" in misses[0].suggestion


def test_fresh_input_near_miss_on_initialize_query_after_draw() -> None:
    """Initialize draws w and then records and queries 0b00, which w may
    equal.  Fresh's draw comes after all of Initialize and still fires."""
    misses = _fresh_input_misses(
        "BitString<2> w <-uniq[seen] BitString<2>; y = H(w); "
        "seen = seen union {0b00}; y = y + H(0b00);"
    )
    assert len(misses) == 1
    assert (
        "'Initialize' inserts '0b00' into 'seen' before calling 'H' on it, "
        "but Initialize calls it after drawing 'w'"
    ) in misses[0].reason


_RF_FN = "Function<BitString<2>, BitString<2>>"


def _rf_eligibility_misses(
    transform: TransformPass, oracles: str, fields: str = "", initialize: str = ""
) -> list[NearMiss]:
    """Near misses of *transform* on a game whose Q queries H on a fresh
    <-uniq[seen] draw (UniqueRF / FreshInput shape) and whose Initialize may
    evaluate H at the challenge cf (ChallengeExclusion shape)."""
    ctx = _make_ctx()
    game = frog_parser.parse_game(f"""
        Game G() {{
            {_RF_FN} H;
            Set<BitString<2>> seen;
            {fields}
            Void Initialize() {{
                H <- {_RF_FN};
                {initialize}
            }}
            {oracles}
            BitString<2> Q() {{
                BitString<2> v <-uniq[seen] BitString<2>;
                BitString<2> z = H(v);
                return z;
            }}
        }}
        """)
    transform.apply(game, ctx)
    return [nm for nm in ctx.near_misses if nm.transform_name == transform.name]


@pytest.mark.parametrize(
    "transform", [UniqueRFSimplification(), FreshInputRFToUniform()]
)
@pytest.mark.parametrize(
    "oracles, fields, initialize, method",
    [
        (f"Void Reset({_RF_FN} F) {{ H = F; }}", "", "", "Reset"),
        ("", f"{_RF_FN} K;", f"K <- {_RF_FN}; H = K;", "Initialize"),
        (f"Void Reset() {{ H <- {_RF_FN}; }}", "", "", "Reset"),
    ],
)
def test_rf_near_miss_on_write_outside_sample(
    transform: TransformPass, oracles: str, fields: str, initialize: str, method: str
) -> None:
    """A write to H besides its sample makes H ineligible, and the near miss
    names the writing method."""
    misses = _rf_eligibility_misses(transform, oracles, fields, initialize)
    written = [nm for nm in misses if "writes or rebinds 'H'" in nm.reason]
    assert len(written) == 1
    assert f"'{method}' writes or rebinds 'H'" in written[0].reason
    # Fields are renamed in canonical diffs: no variable filter.  The near
    # miss sits where the rewrite was declined.
    assert written[0].variable is None
    assert written[0].method == "Q"
    assert written[0].suggestion is not None
    assert "never assign it again" in written[0].suggestion


@pytest.mark.parametrize(
    "transform", [UniqueRFSimplification(), FreshInputRFToUniform()]
)
@pytest.mark.parametrize(
    "oracles, fields, initialize",
    [
        (f"BitString<2> Hash(BitString<2> x) {{ {_RF_FN} K = H; return K(x); }}", "", ""),
        ("BitString<2> Hash(BitString<2> x) { return K(x); }", f"{_RF_FN} K;", "K = H;"),
        (f"{_RF_FN} Reveal() {{ return H; }}", "", ""),
    ],
)
def test_rf_near_miss_on_escaping_value(
    transform: TransformPass, oracles: str, fields: str, initialize: str
) -> None:
    misses = _rf_eligibility_misses(transform, oracles, fields, initialize)
    escaped = [nm for nm in misses if "function value escapes" in nm.reason]
    assert len(escaped) == 1
    assert escaped[0].variable is None


@pytest.mark.parametrize(
    "transform", [UniqueRFSimplification(), FreshInputRFToUniform()]
)
def test_rf_no_eligibility_near_miss_on_direct_calls(transform: TransformPass) -> None:
    """Writes to another Function field and direct calls to H report no
    eligibility near miss."""
    misses = _rf_eligibility_misses(
        transform,
        f"Void Reset({_RF_FN} F) {{ G = F; }} "
        "BitString<2> Hash() { BitString<2> u <-uniq[seen] BitString<2>; "
        "return H(u); }",
        f"{_RF_FN} G;",
    )
    assert not [
        nm
        for nm in misses
        if "writes or rebinds" in nm.reason or "function value escapes" in nm.reason
    ]


def test_unique_rf_near_miss_on_unanalyzed_call() -> None:
    """A query to H left in an else-if condition is not checked against the
    draws, so UniqueRF declines and names the call."""
    misses = _rf_eligibility_misses(
        UniqueRFSimplification(),
        "Bool Probe(Bool b, BitString<2> x, BitString<2> y) "
        "{ if (b) { return false; } else if (H(x) == y) { return true; } "
        "return false; }",
    )
    assert len(misses) == 1
    assert "the call 'H(x)' is not a standalone assignment" in misses[0].reason
    assert misses[0].variable is None
    assert misses[0].method == "Q"


def test_challenge_exclusion_near_miss_on_rf_written_before_call() -> None:
    misses = _rf_eligibility_misses(
        _RC3_ChalExcl(),
        "BitString<2>? Query(BitString<2> x) { if (x == cf) { return None; } "
        "return H(x); }",
        f"{_RF_FN} K; BitString<2> cf; BitString<2> y;",
        f"K <- {_RF_FN}; cf <- BitString<2>; H = K; y = H(cf);",
    )
    written = [nm for nm in misses if "writes or rebinds 'H'" in nm.reason]
    assert len(written) == 1
    assert "'Initialize' writes or rebinds 'H'" in written[0].reason
    assert written[0].method == "Initialize"
# ---------------------------------------------------------------------------
# Draws whose domain may be empty (F-303, F-305, F-318, F-327)
# ---------------------------------------------------------------------------


def _possibly_empty_draw_game(probe_body: str) -> frog_ast.Game:
    return frog_parser.parse_game(f"""
        Game G() {{
            Set<BitString<1>> E;
            Void Add(BitString<1> x) {{
                E = E union {{x}};
            }}
            Int Size() {{
                return |E|;
            }}
            Void Probe() {{
                {probe_body}
            }}
        }}
        """)


def _structural_pass_misses(pass_name: str, probe_body: str) -> list[NearMiss]:
    from proof_frog.proof_engine import ProofEngine
    from proof_frog.transforms.structural import (
        RemoveUnnecessaryFields,
        TopologicalSort,
    )

    ctx = _make_ctx()
    ctx.sort_game_fn = ProofEngine().sort_game
    transform = {
        "Topological Sorting": TopologicalSort(),
        "Remove unnecessary statements and fields": RemoveUnnecessaryFields(),
    }[pass_name]
    transform.apply(_possibly_empty_draw_game(probe_body), ctx)
    return [nm for nm in ctx.near_misses if nm.transform_name == pass_name]


@pytest.mark.parametrize(
    "pass_name",
    ["Topological Sorting", "Remove unnecessary statements and fields"],
)
def test_dead_possibly_empty_draw_kept_near_miss(pass_name: str) -> None:
    """A draw whose result is unused but whose domain may be empty is kept,
    and the pass says why, naming the draw, its target and its oracle."""
    misses = _structural_pass_misses(
        pass_name,
        "Set<BitString<1>> L; L = L union {0b0};"
        " BitString<1> junk <- BitString<1> \\ L;",
    )
    assert len(misses) == 1
    assert misses[0].variable == "junk"
    assert misses[0].method == "Probe"
    assert "may be empty" in misses[0].reason
    assert "BitString<1> \\ L" in misses[0].reason


@pytest.mark.parametrize(
    "pass_name",
    ["Topological Sorting", "Remove unnecessary statements and fields"],
)
@pytest.mark.parametrize(
    "probe_body",
    [
        # A draw from a type is dropped, not kept.
        "BitString<1> junk <- BitString<1>;",
        # So is a draw from a type minus a literal it cannot cover.
        "BitString<1> junk <- BitString<1> \\ {0b0};",
    ],
)
def test_dead_draw_from_non_empty_domain_no_near_miss(
    pass_name: str, probe_body: str
) -> None:
    assert not _structural_pass_misses(pass_name, probe_body)


def test_sink_uniform_sample_near_miss_possibly_empty_domain() -> None:
    """SinkUniformSample declines to move a draw from a runtime set into the
    branch that uses it, and reports it."""
    game = frog_parser.parse_game("""
        Game G() {
            Set<BitString<1>> S;
            Int O(Bool b) {
                Set<BitString<1>> x <- S;
                if (b) {
                    return |x|;
                }
                return 0;
            }
        }
        """)
    ctx = _make_ctx()
    result = SinkUniformSample().apply(game, ctx)
    assert result == game
    misses = [
        nm for nm in ctx.near_misses if nm.transform_name == "Sink Uniform Sample"
    ]
    assert len(misses) == 1
    assert misses[0].variable == "x"
    assert "may be empty" in misses[0].reason


# ---------------------------------------------------------------------------
# State relations, ModInt cancellation and group power distribution
# ---------------------------------------------------------------------------


def _group_ctx() -> PipelineContext:
    lets = NameTypeMap()
    group = frog_ast.Variable("G")
    lets.set("G", frog_ast.GroupType())
    lets.set(
        "H",
        frog_ast.FunctionType(
            frog_ast.GroupElemType(group),
            frog_ast.ModIntType(frog_ast.FieldAccess(group, "order")),
        ),
    )
    return PipelineContext(
        variables={}, proof_let_types=lets, proof_namespace={}, subsets_pairs=[]
    )


def _names(ctx: PipelineContext) -> set[str]:
    return {nm.transform_name for nm in ctx.near_misses}


def test_near_miss_group_power_with_call_in_exponent() -> None:
    from proof_frog.transforms.algebraic import GroupElemSimplification

    game = frog_parser.parse_game(
        """
        Game T(Group G) {
            GroupElem<G> f(GroupElem<G> pk, GroupElem<G> m) {
                return (pk * m) ^ F.Sample();
            }
        }
        """
    )
    ctx = _group_ctx()
    GroupElemSimplification().apply(game, ctx)
    assert "GroupElem Simplification" in _names(ctx)


def test_near_miss_field_invariant_not_preserved() -> None:
    from proof_frog.transforms.state_relations import FieldInvariantElimination

    game = frog_parser.parse_game(
        """
        Game T(Group G) {
            GroupElem<G> pk;
            ModInt<G.order> sk;
            GroupElem<G> Initialize() {
                ModInt<G.order> x <- ModInt<G.order>;
                pk = G.generator ^ x;
                sk = x;
                return pk;
            }
            GroupElem<G> Upd(ModInt<G.order> d) {
                pk = pk * G.generator ^ d;
                sk = sk + d + d;
                return pk;
            }
            ModInt<G.order> Reveal() {
                return sk;
            }
        }
        """
    )
    ctx = _group_ctx()
    FieldInvariantElimination().apply(game, ctx)
    misses = [nm for nm in ctx.near_misses if nm.transform_name == "Field Invariant Elimination"]
    assert misses and misses[0].method == "Upd"


def test_near_miss_group_field_not_generator_power() -> None:
    from proof_frog.transforms.state_relations import GeneratorPowerFieldToExponent

    game = frog_parser.parse_game(
        """
        Game T(Group G) {
            GroupElem<G> pk;
            GroupElem<G> Initialize() {
                ModInt<G.order> x <- ModInt<G.order>;
                pk = G.generator ^ x;
                return pk;
            }
            GroupElem<G> Upd(GroupElem<G> c) {
                pk = pk * c;
                return pk;
            }
        }
        """
    )
    ctx = _group_ctx()
    GeneratorPowerFieldToExponent().apply(game, ctx)
    assert "Generator Power Field To Exponent" in _names(ctx)


def test_near_miss_offset_read_on_its_own() -> None:
    from proof_frog.transforms.state_relations import OffsetFusion

    game = frog_parser.parse_game(
        """
        Game T(Group G) {
            GroupElem<G> P;
            ModInt<G.order> D;
            GroupElem<G> Initialize() {
                D = 0;
                ModInt<G.order> a <- ModInt<G.order>;
                P = G.generator ^ a;
                return P;
            }
            [GroupElem<G>, ModInt<G.order>] Shift(ModInt<G.order> d) {
                D = D + d;
                return [P * G.generator ^ D, D];
            }
        }
        """
    )
    ctx = _group_ctx()
    assert OffsetFusion().apply(game, ctx) == game
    assert "Offset Fusion" in _names(ctx)


def _removed_field_misses(ctx: PipelineContext, transform: str) -> list[NearMiss]:
    return [
        nm
        for nm in ctx.near_misses
        if nm.transform_name == transform and "Removing field" in nm.reason
    ]


def test_near_miss_invariant_field_named_by_another_field() -> None:
    from proof_frog.transforms.state_relations import FieldInvariantElimination

    game = frog_parser.parse_game(
        """
        Game T(Group G) {
            Int a;
            Int b;
            Int q = a;
            Void Initialize(Int s) {
                b = s;
                a = s + 1;
            }
            Int Step() {
                a = a + 1;
                b = b + 1;
                return a + q;
            }
        }
        """
    )
    ctx = _group_ctx()
    assert FieldInvariantElimination().apply(game, ctx) == game
    (miss,) = _removed_field_misses(ctx, "Field Invariant Elimination")
    assert miss.variable == "a" and "field 'q'" in miss.reason


def test_near_miss_invariant_field_named_in_a_type_before_its_local() -> None:
    from proof_frog.transforms.state_relations import FieldInvariantElimination

    game = frog_parser.parse_game(
        """
        Game T(Group G) {
            Int a;
            Int b;
            Void Initialize(Int s) {
                b = s;
                a = s + 1;
            }
            Int Samp() {
                BitString<a> x <- BitString<a>;
                a = a + 1;
                b = b + 1;
                return |x|;
            }
        }
        """
    )
    ctx = _group_ctx()
    assert FieldInvariantElimination().apply(game, ctx) == game
    (miss,) = _removed_field_misses(ctx, "Field Invariant Elimination")
    assert miss.variable == "a" and miss.method == "Samp"


def test_near_miss_group_field_named_by_another_field() -> None:
    from proof_frog.transforms.state_relations import GeneratorPowerFieldToExponent

    game = frog_parser.parse_game(
        """
        Game T(Group G) {
            GroupElem<G> P;
            GroupElem<G> Q = P;
            Void Initialize() {
                ModInt<G.order> e <- ModInt<G.order>;
                P = G.generator ^ e;
            }
            GroupElem<G> Upd(ModInt<G.order> d) {
                P = P * G.generator ^ d;
                return Q;
            }
        }
        """
    )
    ctx = _group_ctx()
    assert GeneratorPowerFieldToExponent().apply(game, ctx) == game
    (miss,) = _removed_field_misses(ctx, "Generator Power Field To Exponent")
    assert miss.variable == "P" and "field 'Q'" in miss.reason


def test_near_miss_fixed_key_named_by_another_field() -> None:
    from proof_frog.transforms.state_relations import OffsetFusion

    game = frog_parser.parse_game(
        """
        Game T(Group G) {
            GroupElem<G> P;
            ModInt<G.order> D;
            GroupElem<G> Q = P;
            Void Initialize() {
                ModInt<G.order> e <- ModInt<G.order>;
                P = G.generator ^ e;
                D = 0;
            }
            GroupElem<G> Shift(ModInt<G.order> r) {
                D = D + r;
                return P * G.generator ^ D;
            }
            GroupElem<G> GetQ() {
                return Q;
            }
        }
        """
    )
    ctx = _group_ctx()
    assert OffsetFusion().apply(game, ctx) == game
    misses = _removed_field_misses(ctx, "Offset Fusion")
    assert misses and all(
        nm.variable == "P" and "field 'Q'" in nm.reason for nm in misses
    )


def test_near_miss_modint_cancellation_blocked_by_nondeterminism() -> None:
    from proof_frog.transforms.algebraic import ModIntCancellation

    game = frog_parser.parse_game(
        """
        Game T(Group G) {
            ModInt<G.order> f(ModInt<G.order> d) {
                return (d + F.Sample()) - F.Sample();
            }
        }
        """
    )
    ctx = _group_ctx()
    ctx.proof_namespace["F"] = frog_parser.parse_primitive_file(
        "Primitive P(Group G) { ModInt<G.order> Sample(); }"
    )
    assert ModIntCancellation().apply(game, ctx) == game
    assert "ModInt Cancellation" in _names(ctx)


def _kept_constant_reasons(ctx: PipelineContext, transform: str) -> list[str]:
    return [
        nm.reason
        for nm in ctx.near_misses
        if nm.transform_name == transform and "kept as written" in nm.reason
    ]


def test_near_miss_modint_cancellation_keeps_nonzero_constant() -> None:
    # F-357: (x + 1 + 1) - x is 2 mod q; the Int literal 2 would drop the
    # reduction, so the whole expression is not rewritten to it.
    from proof_frog.transforms.algebraic import ModIntCancellation

    game = frog_parser.parse_game(
        """
        Game T(Int q) {
            Bool f(ModInt<q> x, ModInt<q> y) {
                return ((x + 1) + 1) - x == y;
            }
        }
        """
    )
    ctx = _group_ctx()
    result = ModIntCancellation().apply(game, ctx)
    assert "2 ==" not in str(result)
    reasons = _kept_constant_reasons(ctx, "ModInt Cancellation")
    assert reasons and "constant 2 in ModInt<q>" in reasons[0]


def test_near_miss_express_after_update_keeps_nonzero_constant() -> None:
    # F-357: the moved value's exponent (y + 1) - y is 1 mod q.
    from proof_frog.transforms.algebraic import ExpressAfterUpdate

    game = frog_parser.parse_game(
        """
        Game T(Group G, Int q) {
            ModInt<q> f;
            GroupElem<G> Get(ModInt<q> d, ModInt<q> y) {
                GroupElem<G> pk = G.generator ^ ((y + 1) - y) * G.generator ^ (f + d);
                f = f + d;
                return pk;
            }
        }
        """
    )
    ctx = _group_ctx()
    result = ExpressAfterUpdate().apply(game, ctx)
    assert "G.generator ^ 1" not in str(result)
    reasons = _kept_constant_reasons(ctx, "Express After Update")
    assert reasons and "constant 1 in ModInt<q>" in reasons[0]


def test_near_miss_cancel_through_local_keeps_nonzero_constant() -> None:
    # F-357: substituting v = x + 5 makes the exponent (x + 5) - x, which is
    # 5 mod q; the rewrite to g ^ 5 is refused. Before it, (x + 5) * (x + 5)
    # is kept for its constant term (F-370(h)).
    from proof_frog.transforms.algebraic import CancelThroughLocal

    game = frog_parser.parse_game(
        """
        Game T(Group G, Int q, Function<GroupElem<G>, ModInt<q>> H) {
            ModInt<q> w;
            ModInt<q> Get(ModInt<q> x) {
                ModInt<q> v = x + 5;
                w = v * v;
                return x + H(G.generator ^ (v - x));
            }
        }
        """
    )
    ctx = _group_ctx()
    assert CancelThroughLocal().apply(game, ctx) == game
    reasons = _kept_constant_reasons(ctx, "Cancel Through Local")
    assert len(reasons) == 2
    assert "'(x + 5) * (x + 5)'" in reasons[0] and "constant term" in reasons[0]
    assert "constant 5 in ModInt<q>" in reasons[1]


def test_near_miss_modint_cancellation_keeps_zero_power_base() -> None:
    # F-378: x - x is 0 mod q, but as the base of a power the Int literal 0
    # would make (x - x) ^ 0 the Int power 0 ^ 0.
    from proof_frog.transforms.algebraic import ModIntCancellation

    game = frog_parser.parse_game(
        """
        Game T(Int q) {
            Bool f(ModInt<q> x, ModInt<q> y) {
                return (x - x) ^ 0 + (x - x) ^ 0 == y;
            }
        }
        """
    )
    ctx = _group_ctx()
    assert ModIntCancellation().apply(game, ctx) == game
    reasons = _kept_constant_reasons(ctx, "ModInt Cancellation")
    assert any(
        "is 0 in ModInt<q>" in r and "the base of a power" in r for r in reasons
    )


def test_near_miss_cancel_through_local_keeps_zero_division_operand() -> None:
    # F-378: substituting v = x makes the operands (x - x) and (y - y), both
    # 0 mod q; the rewrite to the Int division 0 / 0 is refused.
    from proof_frog.transforms.algebraic import CancelThroughLocal

    game = frog_parser.parse_game(
        """
        Game T(Int q) {
            ModInt<q> w;
            ModInt<q> Get(ModInt<q> x, ModInt<q> y) {
                ModInt<q> v = x;
                w = v * v;
                return (v - x) / (y - y);
            }
        }
        """
    )
    ctx = _group_ctx()
    assert CancelThroughLocal().apply(game, ctx) == game
    reasons = _kept_constant_reasons(ctx, "Cancel Through Local")
    assert any(
        "is 0 in ModInt<q>" in r and "an operand of a division" in r
        for r in reasons
    )


def test_near_miss_repeated_mask_with_different_partners() -> None:
    from proof_frog.transforms.algebraic import UniformModIntRepeatedMask

    game = frog_parser.parse_game(
        """
        Game T(Group G) {
            ModInt<G.order> s;
            [GroupElem<G>, ModInt<G.order>] f(ModInt<G.order> e) {
                ModInt<G.order> u <- ModInt<G.order>;
                return [G.generator ^ (s + u), e + u];
            }
        }
        """
    )
    ctx = _group_ctx()
    assert UniformModIntRepeatedMask().apply(game, ctx) == game
    assert "Uniform ModInt Repeated Mask" in _names(ctx)


def _redeclared_reasons(ctx: PipelineContext, transform: str) -> list[NearMiss]:
    return [
        nm
        for nm in ctx.near_misses
        if nm.transform_name == transform and "more than once" in nm.reason
    ]


def test_near_miss_blocked_local_absorption_redeclared_local() -> None:
    # F-370(a): x is declared again (bare) between the blocker and the use.
    from proof_frog.transforms.algebraic import BlockedLocalAbsorption

    game = frog_parser.parse_game(
        """
        Game T(Group G) {
            ModInt<G.order> sk;
            [GroupElem<G>, ModInt<G.order>] f(ModInt<G.order> d) {
                ModInt<G.order> x = sk;
                sk = sk + d;
                ModInt<G.order> x;
                return [G.generator ^ sk, x + d];
            }
        }
        """
    )
    ctx = _group_ctx()
    assert BlockedLocalAbsorption().apply(game, ctx) == game
    misses = _redeclared_reasons(ctx, "Blocked Local Absorption")
    assert misses and misses[0].variable == "x" and misses[0].method == "f"


def test_near_miss_repeated_mask_redeclared_uniform() -> None:
    # F-370(a): u is declared again (bare) after the draw.
    from proof_frog.transforms.algebraic import UniformModIntRepeatedMask

    game = frog_parser.parse_game(
        """
        Game T(Group G) {
            ModInt<G.order> s;
            [GroupElem<G>, ModInt<G.order>] f() {
                ModInt<G.order> u <- ModInt<G.order>;
                ModInt<G.order> u;
                return [G.generator ^ (s + u), s + u];
            }
        }
        """
    )
    ctx = _group_ctx()
    assert UniformModIntRepeatedMask().apply(game, ctx) == game
    misses = _redeclared_reasons(ctx, "Uniform ModInt Repeated Mask")
    assert misses and misses[0].variable == "u"


def test_near_miss_express_after_update_redeclared_local() -> None:
    # F-370(a): v is declared again (bare) between the value and the update.
    from proof_frog.transforms.algebraic import ExpressAfterUpdate

    game = frog_parser.parse_game(
        """
        Game T(Int q) {
            ModInt<q> f;
            ModInt<q> Get(ModInt<q> d) {
                ModInt<q> v = f + d;
                ModInt<q> v;
                f = f + d;
                return v;
            }
        }
        """
    )
    ctx = _group_ctx()
    assert ExpressAfterUpdate().apply(game, ctx) == game
    misses = _redeclared_reasons(ctx, "Express After Update")
    assert misses and misses[0].variable == "v"


def test_near_miss_cancel_through_local_local_shadows_field() -> None:
    # F-370(a): the local v shadows the field v its initializer reads.
    from proof_frog.transforms.algebraic import CancelThroughLocal

    game = frog_parser.parse_game(
        """
        Game T(Int q) {
            ModInt<q> v;
            ModInt<q> Get(ModInt<q> d) {
                ModInt<q> v = v + d;
                return v - d;
            }
        }
        """
    )
    ctx = _group_ctx()
    assert CancelThroughLocal().apply(game, ctx) == game
    misses = _redeclared_reasons(ctx, "Cancel Through Local")
    assert misses and misses[0].variable == "v"


def test_near_miss_modint_cancellation_redeclared_operand() -> None:
    # F-370(a): a and e are ModInt locals in the if block and group elements
    # after it; typed as group elements, (a / e) * e cancelled to a.
    from proof_frog.transforms.algebraic import ModIntCancellation

    game = frog_parser.parse_game(
        """
        Game T(Group G, Int q) {
            ModInt<q> f(Bool c, ModInt<q> b, ModInt<q> d, GroupElem<G> h) {
                if (c) {
                    ModInt<q> a = d * d;
                    ModInt<q> e = d + d;
                    return b + ((a / e) * e);
                }
                GroupElem<G> a = h;
                GroupElem<G> e = h;
                return d;
            }
        }
        """
    )
    ctx = _group_ctx()
    assert ModIntCancellation().apply(game, ctx) == game
    misses = _redeclared_reasons(ctx, "ModInt Cancellation")
    assert misses and misses[0].variable == "a"


def test_near_miss_modint_cancellation_keeps_large_coefficient() -> None:
    # F-370(h): (5u + s) - s is 5u; with no Int literal next to a ModInt the
    # rebuild would be five copies of u added up, past the cap, so the
    # expression is kept as written.
    from proof_frog.transforms.algebraic import ModIntCancellation

    game = frog_parser.parse_game(
        """
        Game T(Int q) {
            ModInt<q> f(ModInt<q> u, ModInt<q> s) {
                return ((((u + u) + u) + u) + u + s) - s;
            }
        }
        """
    )
    ctx = _group_ctx()
    result = ModIntCancellation().apply(game, ctx)
    assert "5 *" not in str(result)
    reasons = _kept_constant_reasons(ctx, "ModInt Cancellation")
    assert reasons and "large coefficient" in reasons[0]


def test_near_miss_gpfe_redeclared_exponent_local() -> None:
    # F-370(j): d is declared in both branches; typed by the method's
    # last-write-wins map, its type may not be the one each write reads.
    from proof_frog.transforms.state_relations import GeneratorPowerFieldToExponent

    game = frog_parser.parse_game(
        """
        Game T(Group G) {
            GroupElem<G> h;
            Void Initialize() {
                ModInt<G.order> e <- ModInt<G.order>;
                h = G.generator ^ e;
            }
            GroupElem<G> Upd(Bool c, ModInt<G.order> r) {
                if (c) { ModInt<G.order> d = r; h = h * G.generator ^ d; }
                else { ModInt<G.order> d = r + r; h = h * G.generator ^ d; }
                return h;
            }
        }
        """
    )
    ctx = _group_ctx()
    assert GeneratorPowerFieldToExponent().apply(game, ctx) == game
    misses = _redeclared_reasons(ctx, "Generator Power Field To Exponent")
    assert misses and misses[0].variable == "d"


def test_near_miss_offset_fusion_redeclared_exponent_local() -> None:
    # F-370(j): Initialize declares e twice, and P's write reads e.
    from proof_frog.transforms.state_relations import OffsetFusion

    game = frog_parser.parse_game(
        """
        Game T(Group G) {
            GroupElem<G> P;
            ModInt<G.order> D;
            Void Initialize(Bool c) {
                ModInt<G.order> e <- ModInt<G.order>;
                P = G.generator ^ e;
                D = 0;
                if (c) { ModInt<G.order> e <- ModInt<G.order>; D = e; }
            }
            GroupElem<G> Shift(ModInt<G.order> r) {
                D = D + r;
                return P * G.generator ^ D;
            }
        }
        """
    )
    ctx = _group_ctx()
    assert OffsetFusion().apply(game, ctx) == game
    misses = _redeclared_reasons(ctx, "Offset Fusion")
    assert misses and misses[0].variable == "e"


# ---------------------------------------------------------------------------
# Merge Bare Declaration
# ---------------------------------------------------------------------------


def _merge_bare_declaration_misses(body: str) -> list[NearMiss]:
    from proof_frog.transforms.inlining import MergeBareDeclaration

    game = frog_parser.parse_game(
        f"Game T() {{\n Int f(Int a, Bool b) {{\n{body}\n}}\n}}"
    )
    ctx = _make_ctx()
    assert MergeBareDeclaration().apply(game, ctx) == game
    return [
        nm for nm in ctx.near_misses if nm.transform_name == "Merge Bare Declaration"
    ]


def test_near_miss_merge_bare_declaration_value_reads_default() -> None:
    misses = _merge_bare_declaration_misses("Int v;\nv = v + a;\nreturn v;")
    assert len(misses) == 1
    assert misses[0].variable == "v"
    assert "reads the variable" in misses[0].reason


def test_near_miss_merge_bare_declaration_draw_reads_default() -> None:
    from proof_frog.transforms.inlining import MergeBareDeclaration

    game = frog_parser.parse_game(
        "Game T() {\n BitString<8> f(BitString<8> a) {\n"
        "BitString<8> v;\nv <- BitString<8> \\ {v};\nreturn v;\n}\n}"
    )
    ctx = _make_ctx()
    assert MergeBareDeclaration().apply(game, ctx) == game
    misses = [
        nm for nm in ctx.near_misses if nm.transform_name == "Merge Bare Declaration"
    ]
    assert len(misses) == 1
    assert misses[0].variable == "v"
    assert "reads the variable" in misses[0].reason


def test_near_miss_merge_bare_declaration_mentioned_in_between() -> None:
    misses = _merge_bare_declaration_misses(
        "Int v;\nInt w = v + 1;\nv = a;\nreturn v + w;"
    )
    assert len(misses) == 1
    assert misses[0].variable == "v"
    assert "between the declaration and the assignment" in misses[0].reason


def test_near_miss_merge_bare_declaration_two_branches() -> None:
    misses = _merge_bare_declaration_misses(
        "Int v;\nif (b) {\nv = a;\nreturn v;\n} else {\nv = 1;\nreturn v;\n}"
    )
    assert len(misses) == 1
    assert misses[0].variable == "v"
    assert "more than one branch" in misses[0].reason


def test_near_miss_merge_bare_declaration_branch_reads_default() -> None:
    # Above the if, the declaration first moves to the start of the branch
    # (no near miss); there, the read of the default blocks the merge.
    misses = _merge_bare_declaration_misses(
        "if (b) {\nInt v;\nInt w = v;\nv = a;\nreturn v + w;\n}\nreturn 0;"
    )
    assert len(misses) == 1
    assert misses[0].variable == "v"
    assert "between the declaration and the assignment" in misses[0].reason


@pytest.mark.parametrize(
    "body",
    [
        # No top-level assignment to merge with.
        "Int v;\nif (b) {\nv = a;\n} else {\nv = 0;\n}\nreturn v;",
        # Read after the if: the declaration must stay outside it.
        "Int v;\nif (b) {\nv = a;\n}\nreturn v;",
        # The branches are the first write; the later assignment an update.
        "Int v;\nif (b) {\nv = a;\n} else {\nv = 0;\n}\nv = v + 1;\nreturn v;",
        # The branches' draws are the first write; the later assignment an
        # update. (A draw at the top level is merged, F-437.)
        "BitString<8> v;\nif (b) {\nv <- BitString<8>;\n} else {\nv = 0^8;\n}\n"
        "v = v + 0^8;\nreturn v;",
    ],
)
def test_no_near_miss_merge_bare_declaration_when_no_merge_was_close(
    body: str,
) -> None:
    assert not _merge_bare_declaration_misses(body)


# ---------------------------------------------------------------------------
# Stabilize Independent Statements
# ---------------------------------------------------------------------------


def test_near_miss_stabilize_tied_independent_ifs() -> None:
    """Two independent ifs with the same structure up to the names they
    write keep the input order, which the near miss says."""
    from proof_frog.transforms.standardization import StabilizeIndependentStatements

    game = frog_parser.parse_game(
        "Game T() {\n Bool f(Int p) {\n"
        "if (p == 0) { a = 1; } if (p == 0) { b = 1; } return a == b;\n}\n}"
    )
    ctx = _make_ctx()
    StabilizeIndependentStatements().apply(game, ctx)
    misses = [
        nm
        for nm in ctx.near_misses
        if nm.transform_name == "Stabilize Independent Statements"
    ]
    assert len(misses) == 1
    assert "same structure" in misses[0].reason


def test_no_near_miss_stabilize_distinct_ifs() -> None:
    from proof_frog.transforms.standardization import StabilizeIndependentStatements

    game = frog_parser.parse_game(
        "Game T() {\n Bool f(Int p, Int q) {\n"
        "if (q == 0) { a = 1; } if (p == 0) { b = 1; } return a == b;\n}\n}"
    )
    ctx = _make_ctx()
    StabilizeIndependentStatements().apply(game, ctx)
    assert not [
        nm
        for nm in ctx.near_misses
        if nm.transform_name == "Stabilize Independent Statements"
    ]


def test_near_miss_forward_literal_field_write_keeps_modint_zero() -> None:
    # F-379: the Int literal 0 for a ModInt field is not put into a power's
    # base, where it would make an Int power.
    from proof_frog.transforms.state_relations import ForwardLiteralFieldWrite

    game = frog_parser.parse_game(
        """
        Game T(Int q) {
            ModInt<q> D;
            ModInt<q> Probe(Int n) {
                D = 0;
                return D ^ n;
            }
        }
        """
    )
    ctx = _make_ctx()
    assert ForwardLiteralFieldWrite().apply(game, ctx) == game
    misses = [
        nm
        for nm in ctx.near_misses
        if nm.transform_name == "Forward Literal Field Write"
    ]
    assert len(misses) == 1
    assert misses[0].variable == "D" and misses[0].method == "Probe"
    assert "the literal 0 is an Int" in misses[0].reason


def test_fresh_rf_near_miss_let_function_held_by_primitive() -> None:
    # F-387: a primitive instantiation in the let: block that receives H may
    # query it in its opaque methods.
    ctx = _make_ctx()
    ctx.proof_let_types.set(
        "H",
        frog_ast.FunctionType(
            frog_ast.BitStringType(frog_ast.Integer(2)),
            frog_ast.BitStringType(frog_ast.Integer(2)),
        ),
    )
    ctx.sampled_let_names = {"H"}
    ctx.primitive_held_functions = {"H": "L"}
    game = frog_parser.parse_game("""
        Game G() {
            Set<BitString<2>> seen;
            BitString<2> Fresh() {
                BitString<2> v <-uniq[seen] BitString<2>;
                return H(v);
            }
        }
        """)
    assert FreshInputRFToUniform().apply(game, ctx) == game
    misses = [
        nm for nm in ctx.near_misses if nm.transform_name == "Fresh Input RF To Uniform"
    ]
    assert len(misses) == 1
    assert misses[0].reason == (
        "Random function 'H' not simplified: the let: entry 'L' passes it to a "
        "primitive, whose methods may query 'H' where no call in the game shows it"
    )
    assert misses[0].suggestion is not None
    assert "let: entry 'L'" in misses[0].suggestion
    assert misses[0].method == "Fresh"


def test_local_fn_near_miss_let_held_by_primitive() -> None:
    # F-387: the only sampled let of F's type is held by a primitive.
    game = frog_parser.parse_game("""
        Game G() {
            Function<BitString<8>, BitString<16>> F;
            Void Initialize() {
                F <- Function<BitString<8>, BitString<16>>;
            }
            BitString<16> Hash(BitString<8> x) { return F(x); }
        }
        """)
    ctx = _local_fn_ctx(sampled={"H"})
    ctx.primitive_held_functions = {"H": "L"}
    assert LocalFunctionFieldToLet().apply(game, ctx) == game
    misses = _local_fn_misses(ctx)
    assert len(misses) == 1
    assert misses[0].variable == "F"
    assert "passes each to a primitive (entry 'L')" in misses[0].reason


# ---------------------------------------------------------------------------
# F-392: Symbolic Computation leaves a power without FrogLang text unfolded
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "expression",
    [
        "2 ^ (0 - 1)",
        "n ^ (0 - 1)",
        "n ^ n",
    ],
)
def test_symbolic_near_miss_on_power_without_froglang_text(expression: str) -> None:
    misses = _symbolic_misses(expression)
    assert len(misses) == 1, misses
    assert misses[0].method == "Test"
    assert "not folded" in misses[0].reason
    assert "exponents known to be >= 0" in misses[0].reason
    assert misses[0].suggestion is not None
    assert "exponent that is a literal >= 0" in misses[0].suggestion


@pytest.mark.parametrize("expression", ["n * n", "n * n * n + 1", "2 ^ 3"])
def test_symbolic_no_near_miss_on_printable_power(expression: str) -> None:
    assert not _symbolic_misses(expression)


# ---------------------------------------------------------------------------
# F-393: Remove Unreachable gives a condition that is not a Z3 Boolean no
# path fact (a proof let: Bool, which the game's type map does not type)
# ---------------------------------------------------------------------------


def _ru_misses(ctx: PipelineContext) -> list[NearMiss]:
    return [
        nm
        for nm in ctx.near_misses
        if nm.transform_name == "Remove unreachable blocks of code"
        and "gives no path fact" in nm.reason
    ]


def test_remove_unreachable_near_miss_on_untyped_bool_condition() -> None:
    from proof_frog.transforms.control_flow import RemoveUnreachable

    # fl is a proof let: Bool the game does not declare. Used to raise
    # Z3Exception "Value cannot be converted into a Z3 Boolean value".
    game = frog_parser.parse_game("""
        Game G() {
            Int Get() {
                if (fl) {
                    return 1;
                }
                return 0;
            }
        }
        """)
    ctx = _make_ctx()
    assert RemoveUnreachable().apply(game, ctx) == game
    misses = _ru_misses(ctx)
    assert misses
    assert misses[0].variable == "fl"
    assert "Condition 'fl' gives no path fact" in misses[0].reason


def test_remove_unreachable_no_near_miss_on_declared_bool_condition() -> None:
    from proof_frog.transforms.control_flow import RemoveUnreachable

    game = frog_parser.parse_game("""
        Game G(Bool fl) {
            Int Get() {
                if (fl) {
                    return 1;
                }
                if (true) {
                    return 2;
                }
                return 0;
            }
        }
        """)
    ctx = _make_ctx()
    RemoveUnreachable().apply(game, ctx)
    assert not _ru_misses(ctx)


# ---------------------------------------------------------------------------
# F-394: Injective Equality Simplify and Concat Equality Decompose do not
# read a local again after the method writes a parameter its value reads
# ---------------------------------------------------------------------------

_F394_INJECTIVE_PRIMITIVE_SRC = """
Primitive T(Int n) {
    deterministic injective BitString<n> Enc1(BitString<n> x);
}
"""


def _f394_misses(ctx: PipelineContext, transform_name: str) -> list[NearMiss]:
    return [
        nm
        for nm in ctx.near_misses
        if nm.transform_name == transform_name and "which method" in nm.reason
    ]


def test_injective_equality_near_miss_on_written_parameter() -> None:
    game = frog_parser.parse_game("""
        Game G(Int n) {
            [Bool, BitString<n>] Probe(BitString<n> k, BitString<n> m) {
                BitString<n> v = T.Enc1(k);
                k = m;
                return [v == T.Enc1(m), k];
            }
        }
        """)
    ctx = _make_ctx()
    ctx.proof_namespace["T"] = frog_parser.parse_primitive_file(
        _F394_INJECTIVE_PRIMITIVE_SRC
    )
    InjectiveEqualitySimplify().apply(game, ctx)
    misses = _f394_misses(ctx, "Injective Equality Simplify")
    assert len(misses) == 1
    assert misses[0].variable == "v"
    assert misses[0].method == "Probe"
    assert "parameter 'k', which method 'Probe' writes" in misses[0].reason
    assert misses[0].suggestion is not None
    assert "new local" in misses[0].suggestion


def test_injective_equality_no_near_miss_on_unwritten_parameter() -> None:
    game = frog_parser.parse_game("""
        Game G(Int n) {
            [Bool, BitString<n>] Probe(BitString<n> k, BitString<n> m) {
                BitString<n> v = T.Enc1(k);
                BitString<n> t = m;
                return [v == T.Enc1(m), t];
            }
        }
        """)
    ctx = _make_ctx()
    ctx.proof_namespace["T"] = frog_parser.parse_primitive_file(
        _F394_INJECTIVE_PRIMITIVE_SRC
    )
    InjectiveEqualitySimplify().apply(game, ctx)
    assert not _f394_misses(ctx, "Injective Equality Simplify")


def test_concat_equality_near_miss_on_written_parameter() -> None:
    from proof_frog.transforms.algebraic import ConcatEqualityDecompose

    game = frog_parser.parse_game("""
        Game G(Int n) {
            [Bool, BitString<n>] Probe(BitString<n> a, BitString<n> b, BitString<n + n> x) {
                BitString<n + n> v = a || b;
                a = b;
                return [v == x, a];
            }
        }
        """)
    ctx = _make_ctx()
    ConcatEqualityDecompose().apply(game, ctx)
    misses = _f394_misses(ctx, "Concat Equality Decompose")
    assert len(misses) == 1
    assert misses[0].variable == "v"
    assert misses[0].method == "Probe"
    assert "parameter 'a', which method 'Probe' writes" in misses[0].reason


def test_concat_equality_no_near_miss_on_unwritten_parameter() -> None:
    from proof_frog.transforms.algebraic import ConcatEqualityDecompose

    game = frog_parser.parse_game("""
        Game G(Int n) {
            [Bool, BitString<n>] Probe(BitString<n> a, BitString<n> b, BitString<n + n> x) {
                BitString<n + n> v = a || b;
                return [v == x, b];
            }
        }
        """)
    ctx = _make_ctx()
    ConcatEqualityDecompose().apply(game, ctx)
    assert not _f394_misses(ctx, "Concat Equality Decompose")


# ---------------------------------------------------------------------------
# F-401: Injective Equality Simplify and Concat Equality Decompose do not
# read a local again when it, or a name its value reads, has two bindings
# ---------------------------------------------------------------------------


def test_injective_equality_near_miss_on_local_shadowing_field() -> None:
    # The local f shadows the field f that v's value reads.
    game = frog_parser.parse_game("""
        Game G(Int n) {
            BitString<n> f;
            [Bool, BitString<n>] Probe(BitString<n> m) {
                BitString<n> v = T.Enc1(f);
                BitString<n> f = m;
                return [v == T.Enc1(m), f];
            }
        }
        """)
    ctx = _make_ctx()
    ctx.proof_namespace["T"] = frog_parser.parse_primitive_file(
        _F394_INJECTIVE_PRIMITIVE_SRC
    )
    assert InjectiveEqualitySimplify().apply(game, ctx) == game
    misses = _redeclared_reasons(ctx, "Injective Equality Simplify")
    assert len(misses) == 1
    assert misses[0].variable == "f"
    assert misses[0].method == "Probe"


def test_injective_equality_near_miss_on_binding_named_like_field() -> None:
    # The binding v shadows the field v, read before the declaration.
    game = frog_parser.parse_game("""
        Game G(Int n) {
            BitString<n> v;
            [Bool, BitString<n>] Probe(BitString<n> m, BitString<n> x) {
                Bool b = v == T.Enc1(m);
                BitString<n> v = T.Enc1(x);
                return [b, v];
            }
        }
        """)
    ctx = _make_ctx()
    ctx.proof_namespace["T"] = frog_parser.parse_primitive_file(
        _F394_INJECTIVE_PRIMITIVE_SRC
    )
    assert InjectiveEqualitySimplify().apply(game, ctx) == game
    misses = _redeclared_reasons(ctx, "Injective Equality Simplify")
    assert len(misses) == 1
    assert misses[0].variable == "v"


def test_injective_equality_no_redeclared_near_miss_without_shadowing() -> None:
    game = frog_parser.parse_game("""
        Game G(Int n) {
            BitString<n> f;
            [Bool, BitString<n>] Probe(BitString<n> m) {
                BitString<n> v = T.Enc1(f);
                BitString<n> g = m;
                return [v == T.Enc1(m), g];
            }
        }
        """)
    ctx = _make_ctx()
    ctx.proof_namespace["T"] = frog_parser.parse_primitive_file(
        _F394_INJECTIVE_PRIMITIVE_SRC
    )
    InjectiveEqualitySimplify().apply(game, ctx)
    assert not _redeclared_reasons(ctx, "Injective Equality Simplify")


def test_concat_equality_near_miss_on_local_shadowing_field() -> None:
    from proof_frog.transforms.algebraic import ConcatEqualityDecompose

    game = frog_parser.parse_game("""
        Game G(Int n) {
            BitString<n> f;
            [Bool, BitString<n>] Probe(BitString<n> b, BitString<n + n> x) {
                BitString<n + n> v = f || b;
                BitString<n> f = b;
                return [v == x, f];
            }
        }
        """)
    ctx = _make_ctx()
    assert ConcatEqualityDecompose().apply(game, ctx) == game
    misses = _redeclared_reasons(ctx, "Concat Equality Decompose")
    assert len(misses) == 1
    assert misses[0].variable == "f"
    assert misses[0].method == "Probe"


def test_concat_equality_no_redeclared_near_miss_without_shadowing() -> None:
    from proof_frog.transforms.algebraic import ConcatEqualityDecompose

    game = frog_parser.parse_game("""
        Game G(Int n) {
            BitString<n> f;
            [Bool, BitString<n>] Probe(BitString<n> b, BitString<n + n> x) {
                BitString<n + n> v = f || b;
                BitString<n> g = b;
                return [v == x, g];
            }
        }
        """)
    ctx = _make_ctx()
    ConcatEqualityDecompose().apply(game, ctx)
    assert not _redeclared_reasons(ctx, "Concat Equality Decompose")


# ---------------------------------------------------------------------------
# F-326: a field rename that a method's own binder would capture is declined
# ---------------------------------------------------------------------------


def _f326_misses(ctx: PipelineContext, transform_name: str) -> list[NearMiss]:
    return [nm for nm in ctx.near_misses if nm.transform_name == transform_name]


def test_standardize_field_names_near_miss_on_capturing_parameter() -> None:
    from proof_frog.transforms.standardization import StandardizeFieldNames

    game = frog_parser.parse_game("""
        Game G() {
            Bool x;
            Bool Oracle(Bool field1) {
                return x;
            }
        }
        """)
    ctx = _make_ctx()
    result = StandardizeFieldNames().apply(game, ctx)
    assert [f.name for f in result.fields] == ["x"]
    misses = _f326_misses(ctx, "Standardize Field Names")
    assert misses
    assert misses[0].method == "Oracle"
    assert misses[0].variable == "field1"
    assert "would make 'Oracle' read its own 'field1'" in misses[0].reason


def test_standardize_field_names_no_near_miss_on_shadowing_parameter() -> None:
    """A parameter named like a field that is renamed away is not a
    capture: its reads stay the parameter's, and no near miss is recorded."""
    from proof_frog.transforms.standardization import StandardizeFieldNames

    game = frog_parser.parse_game("""
        Game G() {
            Int x;
            Int Oracle(Int x) {
                return x;
            }
            Int Peek() {
                return x;
            }
        }
        """)
    ctx = _make_ctx()
    result = StandardizeFieldNames().apply(game, ctx)
    assert [f.name for f in result.fields] == ["field1"]
    assert "return x;" in str(result.methods[0])
    assert "return field1;" in str(result.methods[1])
    assert not _f326_misses(ctx, "Standardize Field Names")


def test_field_lex_min_near_miss_on_capturing_parameter() -> None:
    from proof_frog.transforms.standardization import FieldLexMinByRHS

    game = frog_parser.parse_game("""
        Game G() {
            Int field1;
            Int field2;
            Void Initialize() {
                field1 = 2;
                field2 = 1;
            }
            Int Oracle(Int field2) {
                return field1 + field2;
            }
        }
        """)
    ctx = _make_ctx()
    result = FieldLexMinByRHS().apply(game, ctx)
    assert result is game
    misses = _f326_misses(ctx, "Field Lex-Min By RHS")
    assert misses
    assert misses[0].method == "Oracle"
    assert misses[0].variable == "field2"


# ---------------------------------------------------------------------------
# F-398: a canonical name the game reads but does not bind is taken
# ---------------------------------------------------------------------------


def test_standardize_field_names_near_miss_on_free_target_name() -> None:
    from proof_frog.transforms.standardization import StandardizeFieldNames

    game = frog_parser.parse_game("""
        Game G() {
            Int x;
            Int Oracle() {
                return field1;
            }
            Int Peek() {
                return x;
            }
        }
        """)
    ctx = _make_ctx()
    result = StandardizeFieldNames().apply(game, ctx)
    assert [f.name for f in result.fields] == ["x"]
    misses = _f326_misses(ctx, "Standardize Field Names")
    assert misses
    assert misses[0].method == "Oracle"
    assert misses[0].variable == "field1"
    assert "'Oracle' reads 'field1', which is not one of the game's fields" in (
        misses[0].reason
    )
    assert misses[0].suggestion is not None
    assert "not of the form field<N>" in misses[0].suggestion


def test_standardize_field_names_near_miss_on_free_name_outside_methods() -> None:
    from proof_frog.transforms.standardization import StandardizeFieldNames

    game = frog_parser.parse_game("""
        Game G() {
            Int x;
            Int y = field2;
            Int Peek() {
                return x + y;
            }
        }
        """)
    ctx = _make_ctx()
    StandardizeFieldNames().apply(game, ctx)
    misses = _f326_misses(ctx, "Standardize Field Names")
    assert misses
    assert misses[0].method is None
    assert misses[0].variable == "field2"
    assert "a game parameter's or field's declaration reads 'field2'" in (
        misses[0].reason
    )


def test_standardize_field_names_no_near_miss_on_free_non_target_name() -> None:
    from proof_frog.transforms.standardization import StandardizeFieldNames

    game = frog_parser.parse_game("""
        Game G() {
            Int x;
            Int Oracle() {
                return c;
            }
            Int Peek() {
                return x;
            }
        }
        """)
    ctx = _make_ctx()
    result = StandardizeFieldNames().apply(game, ctx)
    assert [f.name for f in result.fields] == ["field1"]
    assert not _f326_misses(ctx, "Standardize Field Names")


def test_standardize_parameters_near_miss_on_free_target_name() -> None:
    from proof_frog.transforms.standardization import StandardizeParameters

    game = frog_parser.parse_game("""
        Game G() {
            Int Oracle(Int m) {
                return arg1;
            }
        }
        """)
    ctx = _make_ctx()
    result = StandardizeParameters().apply(game, ctx)
    assert "Int Oracle(Int m)" in str(result)
    misses = _f326_misses(ctx, "Standardize Parameters")
    assert len(misses) == 1
    assert misses[0].method == "Oracle"
    assert misses[0].variable == "arg1"
    assert "a name the method reads but does not bind" in misses[0].reason


def test_standardize_parameters_near_miss_on_binder_target_name() -> None:
    from proof_frog.transforms.standardization import StandardizeParameters

    game = frog_parser.parse_game("""
        Game G() {
            Int arg1;
            Int Oracle(Int m) {
                return m + arg1;
            }
        }
        """)
    ctx = _make_ctx()
    StandardizeParameters().apply(game, ctx)
    misses = _f326_misses(ctx, "Standardize Parameters")
    assert len(misses) == 1
    assert misses[0].variable == "arg1"
    assert "a field or a name the method binds" in misses[0].reason


def test_standardize_parameters_no_near_miss_on_free_non_target_name() -> None:
    from proof_frog.transforms.standardization import StandardizeParameters

    game = frog_parser.parse_game("""
        Game G() {
            Int Oracle(Int m) {
                return m + c;
            }
        }
        """)
    ctx = _make_ctx()
    result = StandardizeParameters().apply(game, ctx)
    assert "Int Oracle(Int arg1)" in str(result)
    assert not _f326_misses(ctx, "Standardize Parameters")


# ---------------------------------------------------------------------------
# Simplify Ifs: branches compared up to their binders' names, by scope (F-130)
# ---------------------------------------------------------------------------


def _simplify_if_misses(game_src: str) -> tuple[frog_ast.Game, list[NearMiss]]:
    from proof_frog.transforms.control_flow import SimplifyIf

    game = frog_parser.parse_game(game_src)
    ctx = _make_ctx()
    result = SimplifyIf().apply(game, ctx)
    return result, [nm for nm in ctx.near_misses if nm.transform_name == "Simplify Ifs"]


def test_simplify_if_near_miss_on_read_outside_local_scope() -> None:
    # F-130 A1: alike only if the reads of the fields x and z, before the
    # same-named locals are declared, were taken for those locals.
    game_src = """
        Game G() {
            Int x;
            Int z;
            Int Probe(Bool c) {
                if (c) {
                    Int out = x;
                    Int x = 0;
                    return out + x;
                } else {
                    Int out = z;
                    Int z = 0;
                    return out + z;
                }
            }
        }
        """
    result, misses = _simplify_if_misses(game_src)
    assert result == frog_parser.parse_game(game_src)
    assert len(misses) == 1
    assert misses[0].method == "Probe"
    assert misses[0].variable == "x, z"
    assert "outside the scope of a same-named local" in misses[0].reason


def test_simplify_if_near_miss_on_local_used_as_type_name() -> None:
    game_src = """
        Game G(Set K, Set J) {
            Int Probe(Bool c) {
                if (c) {
                    Int K = 0;
                    K y <- K;
                    return K;
                } else {
                    Int J = 0;
                    J y <- J;
                    return J;
                }
            }
        }
        """
    result, misses = _simplify_if_misses(game_src)
    assert result == frog_parser.parse_game(game_src)
    assert len(misses) == 1
    assert misses[0].variable == "J, K"
    assert "also used as a type name" in misses[0].reason


def test_simplify_if_no_near_miss_on_free_name_like_minted_name() -> None:
    # The branches differ (y || __alpha_1__ against x || x): no near miss.
    _, misses = _simplify_if_misses("""
        Game G() {
            BitString<16> s;
            Void Probe(Bool b) {
                if (b) {
                    BitString<8> x <- BitString<8>;
                    s = x || x;
                } else {
                    BitString<8> y <- BitString<8>;
                    s = y || __alpha_1__;
                }
            }
        }
        """)
    assert not misses


def test_simplify_if_no_near_miss_when_branches_merge() -> None:
    result, misses = _simplify_if_misses("""
        Game G() {
            Int Probe(Bool c) {
                if (c) {
                    Int a = 7;
                    return a;
                } else {
                    Int b = 7;
                    return b;
                }
            }
        }
        """)
    assert "if (true)" in str(result)
    assert not misses


def test_simplify_if_near_miss_on_tail_branch_with_effectful_condition() -> None:
    # The last branch repeats the statements after the if, but dropping it
    # would drop the call in its condition.
    game_src = """
        Game G(Gen S) {
            Int Probe(Int x) {
                if (S.Coin()) {
                    return x;
                }
                return x;
            }
        }
        """
    result, misses = _simplify_if_misses(game_src)
    assert result == frog_parser.parse_game(game_src)
    assert len(misses) == 1
    assert misses[0].method == "Probe"
    assert "repeats the statements after the if" in misses[0].reason
    assert "S.Coin()" in misses[0].reason


def test_simplify_if_near_miss_on_tail_branch_with_map_index_condition() -> None:
    game_src = """
        Game G() {
            Map<Int, Bool> M;
            Int Probe(Int x) {
                if (M[x]) {
                    return x;
                }
                return x;
            }
        }
        """
    result, misses = _simplify_if_misses(game_src)
    assert result == frog_parser.parse_game(game_src)
    assert len(misses) == 1
    assert "M[x]" in misses[0].reason


def _guarded_true_return_misses(game_src: str) -> tuple[object, list[NearMiss]]:
    game = frog_parser.parse_game(game_src)
    ctx = _make_ctx()
    result = GuardedTrueReturnToCondition().apply(game, ctx)
    misses = [
        nm
        for nm in ctx.near_misses
        if nm.transform_name == "Guarded True Return To Condition"
    ]
    return result, misses


def test_guarded_true_return_near_miss_on_call_in_condition() -> None:
    game_src = """
        Game G() {
            Int c;
            Bool Test(Int x) {
                if (F.Check(x)) {
                    c = c + 1;
                    return true;
                }
                return false;
            }
        }
        """
    result, misses = _guarded_true_return_misses(game_src)
    assert result == frog_parser.parse_game(game_src)
    assert len(misses) == 1
    assert misses[0].method == "Test"
    assert misses[0].variable == "F.Check(x)"
    assert "makes a call" in misses[0].reason


def test_guarded_true_return_near_miss_on_branch_writing_condition() -> None:
    game_src = """
        Game G() {
            Map<Int, Int> M;
            Bool Test(Int k, Int v) {
                if (!(k in M)) {
                    M[k] = v;
                    return true;
                }
                return false;
            }
        }
        """
    result, misses = _guarded_true_return_misses(game_src)
    assert result == frog_parser.parse_game(game_src)
    assert len(misses) == 1
    assert misses[0].method == "Test"
    assert "writes or rebinds a variable the condition reads" in misses[0].reason


def test_guarded_true_return_no_near_miss_when_folded() -> None:
    result, misses = _guarded_true_return_misses("""
        Game G() {
            Int c;
            Bool Test(Bool b) {
                if (b) {
                    c = c + 1;
                    return true;
                }
                return false;
            }
        }
        """)
    assert "return b;" in str(result)
    assert not misses


def test_guarded_true_return_no_near_miss_on_other_shapes() -> None:
    # Neither an else block nor swapped literals is a near miss: the shape
    # does not match at all.
    _, misses = _guarded_true_return_misses("""
        Game G() {
            Int c;
            Bool Test(Bool b) {
                if (b) {
                    c = c + 1;
                    return false;
                }
                return true;
            }
        }
        """)
    assert not misses


# ---------------------------------------------------------------------------
# Symbolic Computation drops ``+ 0`` next to an Int only
# ---------------------------------------------------------------------------


def _plus_zero_misses(source: str) -> tuple[frog_ast.Game, list[NearMiss]]:
    ctx = _make_ctx()
    game = SymbolicComputation().apply(frog_parser.parse_game(source), ctx)
    return game, [
        nm for nm in ctx.near_misses if nm.transform_name == "Symbolic Computation"
    ]


def test_symbolic_near_miss_on_plus_zero_with_mod_int_operand() -> None:
    game, misses = _plus_zero_misses("""
        Game G() {
            ModInt<q> Test(ModInt<q> u) {
                return u + 0;
            }
        }
        """)
    assert "return u + 0;" in str(game)
    assert len(misses) == 1
    assert misses[0].method == "Test"
    assert "'u + 0' not folded: 'u' is a ModInt<q>" in misses[0].reason
    assert "dropped only next to an Int" in misses[0].reason
    assert misses[0].suggestion is not None
    assert "Write the same addition in the other game" in misses[0].suggestion


def test_symbolic_near_miss_on_plus_zero_with_bit_string_operand() -> None:
    game, misses = _plus_zero_misses("""
        Game G() {
            BitString<8> Test(BitString<8> s) {
                return 0 + s;
            }
        }
        """)
    assert "return 0 + s;" in str(game)
    assert len(misses) == 1
    assert "'0 + s' not folded: 's' is a BitString<8>" in misses[0].reason


def test_symbolic_near_miss_on_plus_zero_with_untyped_operand() -> None:
    game, misses = _plus_zero_misses("""
        Game G() {
            Int Test() {
                return y + 0;
            }
        }
        """)
    assert "return y + 0;" in str(game)
    assert len(misses) == 1
    assert "'y + 0' not folded: the type of 'y' is not known" in misses[0].reason


def test_symbolic_near_miss_on_plus_zero_with_redeclared_name() -> None:
    # x is an Int in one branch and a ModInt after it: the method's type map
    # gives it one type, so neither reading is trusted.
    game, misses = _plus_zero_misses("""
        Game G() {
            Int Test(Bool b) {
                if (b) {
                    Int x = 1;
                    return x + 0;
                }
                ModInt<q> x = 2;
                return 5;
            }
        }
        """)
    assert "return x + 0;" in str(game)
    assert len(misses) == 1
    assert misses[0].variable == "x"
    assert "declares more than once or which shadows a field" in misses[0].reason


def test_symbolic_no_near_miss_on_plus_zero_with_int_operand() -> None:
    game, misses = _plus_zero_misses("""
        Game G() {
            Int c;
            Int Test(Int x) {
                return (c + 0) + (0 + x);
            }
        }
        """)
    assert "return c + x;" in str(game)
    assert not misses


# ---------------------------------------------------------------------------
# F-413: Remove Unreachable replaces an if whose condition the path facts
# imply by its block; it reports where it declines
# ---------------------------------------------------------------------------


def _always_taken_misses(source: str) -> tuple[frog_ast.Game, list[NearMiss]]:
    from proof_frog.transforms.control_flow import RemoveUnreachable

    ctx = _make_ctx()
    game = RemoveUnreachable().apply(frog_parser.parse_game(source), ctx)
    return game, [
        nm
        for nm in ctx.near_misses
        if nm.transform_name == "Remove unreachable blocks of code"
        and nm.reason.startswith("The if-statement on")
    ]


def test_remove_unreachable_always_taken_near_miss_on_call() -> None:
    source = """
        Game G(F f) {
            Set<Int> S;
            Int Test(Int x) {
                if (x in S) {
                    return 1;
                }
                if (!(x in S) || F.Get(x) in S) {
                    return 2;
                }
                return 3;
            }
        }
        """
    game, misses = _always_taken_misses(source)
    assert game == frog_parser.parse_game(source)
    assert len(misses) == 1
    assert misses[0].variable == "!(x in S) || F.Get(x) in S"
    assert "makes a call" in misses[0].reason


def test_remove_unreachable_always_taken_near_miss_on_else() -> None:
    source = """
        Game G() {
            Int c;
            Int Test(Bool b) {
                if (b) {
                    return 1;
                }
                if (!b) {
                    c = 1;
                } else {
                    c = 2;
                }
                return c;
            }
        }
        """
    game, misses = _always_taken_misses(source)
    assert game == frog_parser.parse_game(source)
    assert len(misses) == 1
    assert "has an else branch" in misses[0].reason


def test_remove_unreachable_always_taken_near_miss_on_declared_name() -> None:
    source = """
        Game G() {
            Int c;
            Int y;
            Int Test(Bool b) {
                if (b) {
                    return 1;
                }
                if (!b) {
                    Int y = 2;
                    c = y;
                }
                return y;
            }
        }
        """
    game, misses = _always_taken_misses(source)
    assert game == frog_parser.parse_game(source)
    assert len(misses) == 1
    assert "its block declares 'y'" in misses[0].reason


def test_remove_unreachable_always_taken_no_near_miss_when_replaced() -> None:
    game, misses = _always_taken_misses("""
        Game G() {
            Set<Int> S;
            Int Test(Int x) {
                if (x in S) {
                    return 1;
                }
                if (!(x in S)) {
                    return 2;
                }
                return 3;
            }
        }
        """)
    assert "return 2;" in str(game)
    assert "!(x in S)" not in str(game)
    assert not misses


def test_remove_unreachable_always_taken_no_near_miss_when_not_implied() -> None:
    source = """
        Game G() {
            Set<Int> S;
            Set<Int> T;
            Int Test(Int x) {
                if (x in S) {
                    return 1;
                }
                if (!(x in T) || F.Get(x) in S) {
                    return 2;
                }
                if (!(x in T)) {
                    return 3;
                }
                return 4;
            }
        }
        """
    game, misses = _always_taken_misses(source)
    assert "return 4;" in str(game)
    assert not misses


# ---------------------------------------------------------------------------
# EmptyCollectionField
# ---------------------------------------------------------------------------


def _empty_field_misses(ctx: PipelineContext) -> list[NearMiss]:
    return [
        nm for nm in ctx.near_misses if nm.transform_name == "Empty Collection Field"
    ]


def test_empty_field_near_miss_element_makes_call() -> None:
    """C is never written, but dropping E.f(x) would drop a call."""
    game = frog_parser.parse_game("""
        Game G() {
            Set<Int> C;
            Bool Query(Int x) { return E.f(x) in C; }
        }
        """)
    ctx = _make_ctx()
    assert EmptyCollectionField().apply(game, ctx) == game
    misses = _empty_field_misses(ctx)
    assert [nm.variable for nm in misses] == ["C"]
    assert "never written" in misses[0].reason
    assert "makes the call" in misses[0].reason


def test_empty_field_near_miss_field_copied() -> None:
    """C is never written, but it is read other than in a membership test."""
    game = frog_parser.parse_game("""
        Game G() {
            Set<Int> C;
            Set<Int> Leak() { return C; }
            Bool Query(Int x) { return x in C; }
        }
        """)
    ctx = _make_ctx()
    assert EmptyCollectionField().apply(game, ctx) == game
    misses = _empty_field_misses(ctx)
    assert [nm.variable for nm in misses] == ["C"]
    assert "used other than in 'e in C' or '|C|'" in misses[0].reason


def test_empty_field_near_miss_scheme_field_name() -> None:
    """C is never written but shares its name with a field of a scheme in
    the proof, so the pass skips it and says why."""
    scheme = frog_parser.parse_scheme_file("""
        Scheme Sch() extends P {
            Set<Int> C;
            Bool Check(Int x) { return x in C; }
        }
        """)
    game = frog_parser.parse_game("""
        Game G() {
            Set<Int> C;
            Bool Query(Int x) { return x in C; }
        }
        """)
    ctx = _make_ctx()
    ctx.proof_namespace["E"] = scheme
    assert EmptyCollectionField().apply(game, ctx) == game
    misses = _empty_field_misses(ctx)
    assert [nm.variable for nm in misses] == ["C"]
    assert "scheme in the proof has a field of the same name" in misses[0].reason


def test_empty_field_no_near_miss_when_field_is_written() -> None:
    """A written field is simply not empty: nothing to report."""
    game = frog_parser.parse_game("""
        Game G() {
            Set<Int> C;
            Void Corrupt(Int i) { C = C union {i}; }
            Bool Query(Int x) { return x in C; }
        }
        """)
    ctx = _make_ctx()
    assert EmptyCollectionField().apply(game, ctx) == game
    assert not _empty_field_misses(ctx)


# ---------------------------------------------------------------------------
# F-420: a local that a type names keeps its value when the value reads a
# variable the game changes.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "pass_, body",
    [
        (
            RedundantCopy(),
            "Int k = c; ModInt<k> v = a; c = c + 1; return v == v;",
        ),
        (
            InlineSingleUseVariable(),
            "Int k = c + 1; ModInt<k> v = a; c = c + 1; return v == v;",
        ),
        (
            InlineMultiUsePureExpression(),
            "Int k = c + 1; ModInt<k> v = a; ModInt<k> w = a + a; "
            "c = c + 1; return v == w;",
        ),
    ],
)
def test_type_snapshot_near_miss(pass_: TransformPass, body: str) -> None:
    game = frog_parser.parse_game(
        "Game G() { Int c = 2; Bool f(Int a) { " + body + " } }"
    )
    ctx = _make_ctx()
    assert pass_.apply(game, ctx) == game
    misses = [nm for nm in ctx.near_misses if nm.variable == "k"]
    assert misses, ctx.near_misses
    assert misses[0].transform_name == pass_.name
    assert "a type names it" in misses[0].reason


@pytest.mark.parametrize(
    "pass_, body",
    [
        (RedundantCopy(), "Int k = c; ModInt<k> v = a; return v == v;"),
        (
            InlineSingleUseVariable(),
            "Int k = c + 1; ModInt<k> v = a; return v == v;",
        ),
    ],
)
def test_type_snapshot_forwards_a_fixed_value(pass_: TransformPass, body: str) -> None:
    """``c`` never changes: forwarding it into the type is fine."""
    game = frog_parser.parse_game(
        "Game G() { Int c = 2; Bool f(Int a) { " + body + " } }"
    )
    ctx = _make_ctx()
    assert pass_.apply(game, ctx) != game
    assert not [nm for nm in ctx.near_misses if nm.variable == "k"]


# ---------------------------------------------------------------------------
# Normalize Commutative Chains
# ---------------------------------------------------------------------------


def test_near_miss_commutative_chain_with_stateful_call() -> None:
    from proof_frog.transforms.algebraic import NormalizeCommutativeChains

    game = frog_parser.parse_game(
        "Game T() {\n Bool f(Int k) {\n return challenger.Get() == k;\n }\n}"
    )
    ctx = _make_ctx()
    assert NormalizeCommutativeChains().apply(game, ctx) == game
    misses = [
        nm
        for nm in ctx.near_misses
        if nm.transform_name == "Normalize Commutative Chains"
    ]
    assert len(misses) == 1
    assert "challenger.Get()" in misses[0].reason


def test_no_near_miss_commutative_chain_with_primitive_call() -> None:
    from proof_frog.transforms.algebraic import NormalizeCommutativeChains

    prim = frog_parser.parse_primitive_file(
        "Primitive P() {\n Int KeyGen();\n}"
    )
    game = frog_parser.parse_game(
        "Game T() {\n Bool f(Int k) {\n return F.KeyGen() == k;\n }\n}"
    )
    ctx = _make_ctx()
    ctx.proof_namespace["F"] = prim
    NormalizeCommutativeChains().apply(game, ctx)
    assert not [
        nm
        for nm in ctx.near_misses
        if nm.transform_name == "Normalize Commutative Chains"
    ]


def test_no_near_miss_commutative_chain_for_non_commutative_operator() -> None:
    """Only `+`, `*`, `==` and `!=` are sorted, so a stateful call under `-`
    is not a near miss of this pass."""
    from proof_frog.transforms.algebraic import NormalizeCommutativeChains

    game = frog_parser.parse_game(
        "Game T() {\n Int f(Int k) {\n return challenger.Get() - k;\n }\n}"
    )
    ctx = _make_ctx()
    NormalizeCommutativeChains().apply(game, ctx)
    assert not [
        nm
        for nm in ctx.near_misses
        if nm.transform_name == "Normalize Commutative Chains"
    ]


# ---------------------------------------------------------------------------
# Sink Declaration Into Branch
# ---------------------------------------------------------------------------


def _sink_declaration_misses(body: str) -> list[NearMiss]:
    from proof_frog.transforms.control_flow import SinkDeclarationIntoBranch

    game = frog_parser.parse_game(
        f"Game T() {{\n Int f(Int a, Bool b) {{\n{body}\n}}\n}}"
    )
    ctx = _make_ctx()
    assert SinkDeclarationIntoBranch().apply(game, ctx) == game
    return [
        nm
        for nm in ctx.near_misses
        if nm.transform_name == "Sink Declaration Into Branch"
    ]


def test_near_miss_sink_declaration_stateful_value() -> None:
    misses = _sink_declaration_misses(
        "Int x = challenger.Get();\nif (b) {\nreturn x;\n}\nreturn 0;"
    )
    assert len(misses) == 1
    assert misses[0].variable == "x"
    assert "challenger.Get()" in misses[0].reason


def test_near_miss_sink_declaration_write_in_between() -> None:
    misses = _sink_declaration_misses(
        "Int x = a + 1;\na = 5;\nif (b) {\nreturn x;\n}\nreturn a;"
    )
    assert len(misses) == 1
    assert "writes or rebinds" in misses[0].reason


def test_no_near_miss_sink_declaration_two_branches() -> None:
    assert not _sink_declaration_misses(
        "Int x = a + 1;\nif (b) {\nreturn x;\n} else {\nreturn x + 1;\n}"
    )


# ---------------------------------------------------------------------------
# Dead Null Guard Elimination: a redundant `y != None` conjunct (G6)
# ---------------------------------------------------------------------------


def test_near_miss_null_conjunct_with_map_read() -> None:
    from proof_frog.transforms.types import DeadNullGuardElimination

    game = frog_parser.parse_game(
        "Game T() {\n Bool f(BitString<8> x, Map<Int, BitString<8>?> M) {\n"
        " return x == M[0] && M[0] != None;\n }\n}"
    )
    ctx = _make_ctx()
    assert DeadNullGuardElimination().apply(game, ctx) == game
    misses = [
        nm
        for nm in ctx.near_misses
        if nm.transform_name == "Dead Null Guard Elimination"
        and "two occurrences" in nm.reason
    ]
    assert len(misses) == 1
    assert "M[0]" in misses[0].reason


# ---------------------------------------------------------------------------
# G5: an optional tuple local initialized with a tuple literal splits only
# when it is read element by element and never written again.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "body, reason",
    [
        (
            "[Int, Int]? t = [a, a]; if (t == None) { return 0; } return t[0];",
            "compared with None, or used whole",
        ),
        (
            "[Int, Int]? t = [a, a]; t = [a, 1]; return t[0];",
            "written or re-declared",
        ),
    ],
)
def test_expand_optional_tuple_local_near_miss(body: str, reason: str) -> None:
    game = frog_parser.parse_game("Game G() { Int f(Int a) { " + body + " } }")
    ctx = _make_ctx()
    assert ExpandTuple().apply(game, ctx) == game
    misses = [
        nm
        for nm in ctx.near_misses
        if nm.transform_name == "Expand Tuples" and nm.variable == "t"
    ]
    assert misses and reason in misses[0].reason, ctx.near_misses


_CHAIN_GAME = """
    Game G(ChainPRF F, Int h) {
        Int count;
        BitString<lambda> ck;
        Void Initialize() {
            count = 0;
            ck <- BitString<lambda>;
        }
        BitString<lambda> Next() {
            count = count + 1;
            if (count < h) {
                BitString<lambda> r <- BitString<lambda>;
                ck <- BitString<lambda>;
                return r;
            } else if (count == h) {
                BitString<lambda> u <- BitString<lambda>;
                ck = F.evaluate(u, 0^1);
                return F.evaluate(u, 1^1);
            } else {
                BitString<lambda> k = ck;
                ck = F.evaluate(k, 0^1);
                return F.evaluate(k, 1^1);
            }
        }
        EXTRA
    }
"""


def _fresh_reuse_misses(ctx: PipelineContext) -> list[NearMiss]:
    return [
        nm
        for nm in ctx.near_misses
        if nm.transform_name == "Counter Guarded Fresh Field Reuse"
    ]


def test_fresh_reuse_near_miss_when_another_oracle_reads_field() -> None:
    """A Corrupt oracle reading the chain key: the step-h draw is kept."""
    game = frog_parser.parse_game(
        _CHAIN_GAME.replace("EXTRA", "BitString<lambda> Corrupt() { return ck; }")
    )
    ctx = _make_ctx()
    assert CounterGuardedFreshFieldReuse().apply(game, ctx) == game
    misses = _fresh_reuse_misses(ctx)
    assert [(nm.variable, nm.method) for nm in misses] == [("ck", "Next")]
    assert "method 'Corrupt' mentions 'ck'" in misses[0].reason


def test_fresh_reuse_near_miss_when_counter_reset() -> None:
    game = frog_parser.parse_game(
        _CHAIN_GAME.replace("EXTRA", "Void Reset() { count = 0; }")
    )
    ctx = _make_ctx()
    assert CounterGuardedFreshFieldReuse().apply(game, ctx) == game
    misses = _fresh_reuse_misses(ctx)
    assert len(misses) == 1
    assert "'Reset' writes the counter 'count'" in misses[0].reason


def test_fresh_reuse_no_near_miss_when_it_fires() -> None:
    game = frog_parser.parse_game(_CHAIN_GAME.replace("EXTRA", ""))
    ctx = _make_ctx()
    assert CounterGuardedFreshFieldReuse().apply(game, ctx) != game
    assert not _fresh_reuse_misses(ctx)
