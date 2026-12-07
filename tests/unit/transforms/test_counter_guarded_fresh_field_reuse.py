"""Counter Guarded Fresh Field Reuse.

In ``count = count + 1; if (count < h) {A} else if (count == h) {B} ...``,
with ``count`` set to 0 in Initialize and ``h`` constant, the call that takes
B follows Initialize (h = 1) or a call that took A. When both leave the field
``f`` freshly drawn and unread, a local draw in B that seeds f's next value
may take f's current value instead.
"""

import pytest

from proof_frog import frog_ast, frog_parser
from proof_frog.transforms._base import PipelineContext
from proof_frog.transforms.sampling import CounterGuardedFreshFieldReuse
from proof_frog.visitors import NameTypeMap

_NAME = "Counter Guarded Fresh Field Reuse"

# Arm A: steps before h return uniform outputs and redraw the chain key.
_ARM_A = """
            BitString<lambda> r <- BitString<lambda>;
            ck <- BitString<lambda>;
            return r;"""

# Arm B: step h derives the output and the next key from a fresh key u.
_ARM_B = """
            BitString<lambda> u <- BitString<lambda>;
            BitString<lambda> o = F.evaluate(u, 1^1);
            ck = F.evaluate(u, 0^1);
            return o;"""

_ARM_B_REUSED = """
            BitString<lambda> u = ck;
            BitString<lambda> o = F.evaluate(u, 1^1);
            ck = F.evaluate(u, 0^1);
            return o;"""

# Arm C: later steps are real chain steps from the field.
_ARM_C = """
            BitString<lambda> o = F.evaluate(ck, 1^1);
            ck = F.evaluate(ck, 0^1);
            return o;"""

_INIT = """
        count = 0;
        ck <- BitString<lambda>;"""


def _game(
    *,
    params: str = "ChainPRF F, Int h",
    fields: str = "",
    init: str = _INIT,
    prefix: str = "count = count + 1;",
    first: str = "count < h",
    second: str = "count == h",
    arm_a: str = _ARM_A,
    arm_b: str = _ARM_B,
    arm_c: str = _ARM_C,
    suffix: str = "",
    oracle_params: str = "",
    extra: str = "",
) -> frog_ast.Game:
    return frog_parser.parse_game(f"""
Game Test({params}) {{
    Int count;
    BitString<lambda> ck;
    {fields}

    Void Initialize() {{{init}
    }}

    BitString<lambda> Next({oracle_params}) {{
        {prefix}
        if ({first}) {{{arm_a}
        }} else if ({second}) {{{arm_b}
        }} else {{{arm_c}
        }}
        {suffix}
    }}
    {extra}
}}""")


def _ctx() -> PipelineContext:
    return PipelineContext(
        variables={},
        proof_let_types=NameTypeMap(),
        proof_namespace={},
        subsets_pairs=[],
    )


def _apply(game: frog_ast.Game) -> tuple[frog_ast.Game, PipelineContext]:
    ctx = _ctx()
    return CounterGuardedFreshFieldReuse().apply(game, ctx), ctx


def _near_misses(ctx: PipelineContext) -> list[str]:
    return [nm.reason for nm in ctx.near_misses if nm.transform_name == _NAME]


# ---------------------------------------------------------------------------
# Fires
# ---------------------------------------------------------------------------


def test_chain_step_reads_fresh_field() -> None:
    result, _ = _apply(_game())
    assert result == _game(arm_b=_ARM_B_REUSED)


def test_guard_operands_swapped() -> None:
    result, _ = _apply(_game(second="h == count"))
    assert result == _game(second="h == count", arm_b=_ARM_B_REUSED)


def test_increment_written_one_plus_count() -> None:
    result, _ = _apply(_game(prefix="count = 1 + count;"))
    assert result == _game(prefix="count = 1 + count;", arm_b=_ARM_B_REUSED)


def test_guard_bound_is_proof_let_int() -> None:
    """After instantiation the bound is a let: name, not a game parameter."""
    game = _game(params="ChainPRF F", first="count < k", second="count == k")
    ctx = _ctx()
    ctx.proof_let_types.set("k", frog_ast.IntType())
    result = CounterGuardedFreshFieldReuse().apply(game, ctx)
    assert result == _game(
        params="ChainPRF F",
        first="count < k",
        second="count == k",
        arm_b=_ARM_B_REUSED,
    )


def test_other_oracle_not_touching_field_is_fine() -> None:
    extra = """
    BitString<lambda> Other(BitString<lambda> x) {
        return F.evaluate(x, 1^1);
    }"""
    result, _ = _apply(_game(extra=extra))
    assert result == _game(extra=extra, arm_b=_ARM_B_REUSED)


def test_initialize_statements_after_draw_not_touching_field() -> None:
    init = _INIT + """
        Int z = 5;"""
    result, _ = _apply(_game(init=init))
    assert result == _game(init=init, arm_b=_ARM_B_REUSED)


def test_new_key_reads_draw_through_local() -> None:
    """The next key is a local computed from u (one KDF call split into the
    next key and the output), not u itself."""
    arm_b = """
            BitString<lambda> u <- BitString<lambda>;
            BitString<lambda> k = F.evaluate(u, 0^1);
            BitString<lambda> o = F.evaluate(u, 1^1);
            ck = k;
            return o;"""
    result, _ = _apply(_game(arm_b=arm_b))
    assert result == _game(
        arm_b=arm_b.replace(
            "BitString<lambda> u <- BitString<lambda>;", "BitString<lambda> u = ck;"
        )
    )


def test_new_key_reads_draw_through_chain_of_locals() -> None:
    arm_b = """
            BitString<lambda> u <- BitString<lambda>;
            BitString<lambda> t = F.evaluate(u, 0^1);
            BitString<lambda> k = F.evaluate(t, 0^1);
            ck = k;
            return F.evaluate(u, 1^1);"""
    result, _ = _apply(_game(arm_b=arm_b))
    assert result == _game(
        arm_b=arm_b.replace(
            "BitString<lambda> u <- BitString<lambda>;", "BitString<lambda> u = ck;"
        )
    )


def test_result_is_stable() -> None:
    """Once B reads the field, the pass does not fire again."""
    once, _ = _apply(_game())
    twice, _ = _apply(once)
    assert twice == once


# ---------------------------------------------------------------------------
# Declines: the field is not fresh when B runs
# ---------------------------------------------------------------------------


def test_arm_a_reveals_field_after_draw() -> None:
    """A returns ck: at count == h the adversary knows ck, so F(ck, 1)
    (reused) is computable while F(u, 1) (fresh) is not."""
    arm_a = """
            ck <- BitString<lambda>;
            return ck;"""
    game = _game(arm_a=arm_a)
    result, ctx = _apply(game)
    assert result == game
    assert _near_misses(ctx)


def test_arm_a_never_redraws_field_but_reads_it() -> None:
    """A returns ck (h >= 2): call 1 reveals ck, call h outputs F(ck, 1)."""
    arm_a = """
            return ck;"""
    game = _game(arm_a=arm_a)
    result, _ = _apply(game)
    assert result == game


def test_arm_a_may_return_before_draw() -> None:
    """Conservative: this A never reads ck, so ck stays fresh when the draw
    is skipped. But an A that read ck and then returned before redrawing it
    would leave a known key, so the pass requires every run of A to reach
    the draw."""
    arm_a = """
            BitString<lambda> r <- BitString<lambda>;
            if (b) {
                return r;
            }
            ck <- BitString<lambda>;
            return r;"""
    game = _game(arm_a=arm_a, oracle_params="Bool b")
    result, _ = _apply(game)
    assert result == game


def test_arm_a_draw_inside_branch_only() -> None:
    """Conservative, as above: the draw runs only when b is true."""
    arm_a = """
            BitString<lambda> r <- BitString<lambda>;
            if (b) {
                ck <- BitString<lambda>;
            }
            return r;"""
    game = _game(arm_a=arm_a, oracle_params="Bool b")
    result, _ = _apply(game)
    assert result == game


def test_initialize_does_not_draw_field() -> None:
    """h = 1: ck is the known constant 0^lambda, so the reused step outputs
    F(0^lambda, 1), which the adversary can compute."""
    init = """
        count = 0;
        ck = 0^lambda;"""
    game = _game(init=init)
    result, _ = _apply(game)
    assert result == game


def test_initialize_copies_field_after_draw() -> None:
    """h = 1: Leak() reveals ck, and the reused step outputs F(ck, 1)."""
    init = _INIT + """
        leak = ck;"""
    extra = """
    BitString<lambda> Leak() {
        return leak;
    }"""
    game = _game(init=init, fields="BitString<lambda> leak;", extra=extra)
    result, _ = _apply(game)
    assert result == game


def test_other_oracle_reads_field() -> None:
    """Call Corrupt() just before step h: it returns ck, and the reused
    step outputs F(ck, 1)."""
    extra = """
    BitString<lambda> Corrupt() {
        return ck;
    }"""
    game = _game(extra=extra)
    result, ctx = _apply(game)
    assert result == game
    assert _near_misses(ctx)


def test_other_oracle_resets_counter() -> None:
    """h = 1: Next, Next (a real step), Reset, Next: the last call takes B
    with ck set by the real step, a value the adversary can compute when
    F(x, b) = x."""
    extra = """
    Void Reset() {
        count = 0;
    }"""
    game = _game(extra=extra)
    result, _ = _apply(game)
    assert result == game


def test_counter_written_in_an_arm() -> None:
    """A resets the counter: as with a Reset oracle, count == h can follow
    a real step."""
    arm_a = """
            BitString<lambda> r <- BitString<lambda>;
            ck <- BitString<lambda>;
            count = 0;
            return r;"""
    game = _game(arm_a=arm_a)
    result, _ = _apply(game)
    assert result == game


def test_counter_set_twice_in_initialize() -> None:
    """Conservative: from any start, the call before count == h has count
    h - 1 and takes A, or there is none. The pass keeps to the counter shape
    Counter Guarded Field To Local matches: set to 0 once in Initialize."""
    init = _INIT + """
        count = 7;"""
    game = _game(init=init)
    result, _ = _apply(game)
    assert result == game


def test_increment_not_first_statement() -> None:
    """Only the increment-then-if shape is matched (statements before the
    increment could read the field)."""
    game = _game(prefix="Int z = 1;\n        count = count + 1;")
    result, _ = _apply(game)
    assert result == game


def test_first_guard_bound_differs() -> None:
    """g = h - 1: the call with count h - 1 takes the real branch, which
    sets ck = F(ck_prev, 0); with F(x, b) = x the adversary knows it."""
    """With count < g first, the call before count == h need not take A."""
    game = _game(params="ChainPRF F, Int g, Int h", first="count < g")
    result, _ = _apply(game)
    assert result == game


def test_first_guard_not_less_than() -> None:
    """Only count < h is matched first (count <= h makes the second arm
    unreachable)."""
    game = _game(first="count <= h")
    result, _ = _apply(game)
    assert result == game


def test_guard_bound_is_oracle_parameter() -> None:
    """The adversary picks h per call: with h = 1 on a late call the branch
    runs after real steps, when ck may be known."""
    game = _game(
        params="ChainPRF F",
        first="count < h",
        second="count == h",
        oracle_params="Int h",
    )
    result, _ = _apply(game)
    assert result == game


def test_guard_bound_is_written_field() -> None:
    """h grows on each real step, so count == h can follow a real step."""
    arm_c = _ARM_C.replace("return o;", "h = h + 1;\n            return o;")
    game = _game(params="ChainPRF F", fields="Int h;", arm_c=arm_c)
    result, _ = _apply(game)
    assert result == game


def test_guard_bound_is_size_of_unique_sample_set() -> None:
    """|S| grows with each `<-uniq[S]` draw of another oracle: a call with
    count > |S| can return ck, and count == |S| can hold on a later call."""
    game = _game(
        params="ChainPRF F",
        fields="Set<BitString<lambda>> S;",
        first="count < |S|",
        second="count == |S|",
        arm_c="""
            return ck;""",
        extra="""
    BitString<lambda> Grow() {
        BitString<lambda> x <-uniq[S] BitString<lambda>;
        return x;
    }""",
    )
    result, ctx = _apply(game)
    assert result == game
    assert any("may change between calls" in r for r in _near_misses(ctx))


def test_guard_bound_not_int() -> None:
    """A ModInt bound compares modulo q: count == h holds again after q
    calls, after real steps."""
    game = _game(params="ChainPRF F, ModInt<q> h")
    result, _ = _apply(game)
    assert result == game


def test_guard_bound_makes_call() -> None:
    """A non-deterministic bound may differ between calls."""
    game = _game(first="count < F.size()", second="count == F.size()")
    result, _ = _apply(game)
    assert result == game


def test_statement_after_if_reads_field() -> None:
    """A falls through to `return ck;`, revealing the key B then reuses."""
    arm_a = """
            BitString<lambda> r <- BitString<lambda>;
            ck <- BitString<lambda>;"""
    game = _game(arm_a=arm_a, suffix="return ck;")
    result, _ = _apply(game)
    assert result == game


# ---------------------------------------------------------------------------
# Declines: arm B uses the field or its draw in a way the reuse would change
# ---------------------------------------------------------------------------


def test_arm_b_reads_field_before_draw() -> None:
    """B returns ck and would then also step from it: the output and the
    next key are correlated."""
    arm_b = """
            BitString<lambda> w = ck;
            BitString<lambda> u <- BitString<lambda>;
            ck = F.evaluate(u, 0^1);
            return w;"""
    game = _game(arm_b=arm_b)
    result, _ = _apply(game)
    assert result == game


def test_arm_b_may_return_before_overwrite() -> None:
    """With b true, B returns u = ck and leaves it as the chain key: the
    next real step outputs F(u, 1), which the adversary can compute."""
    arm_b = """
            BitString<lambda> u <- BitString<lambda>;
            if (b) {
                return u;
            }
            ck = F.evaluate(u, 0^1);
            return F.evaluate(u, 1^1);"""
    game = _game(arm_b=arm_b, oracle_params="Bool b")
    result, _ = _apply(game)
    assert result == game


def test_arm_b_overwrite_reads_field() -> None:
    """The new key reads the old ck as well as u: reusing ck as u
    correlates the two terms."""
    arm_b = """
            BitString<lambda> u <- BitString<lambda>;
            ck = F.evaluate(u, 0^1) + ck;
            return F.evaluate(u, 1^1);"""
    game = _game(arm_b=arm_b)
    result, _ = _apply(game)
    assert result == game


def test_arm_b_local_between_draw_and_overwrite_reads_field() -> None:
    """The local the new key reads also reads the old ck: reusing ck as u
    correlates the two terms, as when the new key reads ck directly."""
    arm_b = """
            BitString<lambda> u <- BitString<lambda>;
            BitString<lambda> k = F.evaluate(u, 0^1) + ck;
            ck = k;
            return F.evaluate(u, 1^1);"""
    game = _game(arm_b=arm_b)
    result, _ = _apply(game)
    assert result == game


def test_new_key_reads_local_not_computed_from_draw() -> None:
    """The local the new key reads does not depend on u: the pass leaves
    the draw (as for a redraw of the field)."""
    arm_b = """
            BitString<lambda> u <- BitString<lambda>;
            BitString<lambda> k = F.evaluate(x, 0^1);
            ck = k;
            return F.evaluate(u, 1^1);"""
    game = _game(arm_b=arm_b, oracle_params="BitString<lambda> x")
    result, ctx = _apply(game)
    assert result == game
    assert not _near_misses(ctx)


def test_arm_b_never_overwrites_field() -> None:
    """ck keeps u's value, so the next real step outputs F(u, 1) after
    step h output F(u, 1): equal outputs."""
    arm_b = """
            BitString<lambda> u <- BitString<lambda>;
            return F.evaluate(u, 1^1);"""
    game = _game(arm_b=arm_b)
    result, _ = _apply(game)
    assert result == game


def test_arm_b_overwrite_only_in_branch() -> None:
    """With b false ck keeps u's value, as above."""
    arm_b = """
            BitString<lambda> u <- BitString<lambda>;
            if (b) {
                ck = F.evaluate(u, 0^1);
            }
            return F.evaluate(u, 1^1);"""
    game = _game(arm_b=arm_b, oracle_params="Bool b")
    result, _ = _apply(game)
    assert result == game


def test_arm_b_draw_inside_loop() -> None:
    """A draw in a loop runs several times; reusing ck would make the draws
    equal."""
    arm_b = """
            BitString<lambda> o = 0^lambda;
            for (Int j = 0 to 2) {
                BitString<lambda> u <- BitString<lambda>;
                o = o + F.evaluate(u, 1^1);
            }
            ck = F.evaluate(o, 0^1);
            return o;"""
    game = _game(arm_b=arm_b)
    result, _ = _apply(game)
    assert result == game


def test_arm_b_draw_of_other_type() -> None:
    """u is not a value of ck's type."""
    arm_b = """
            BitString<2 * lambda> u <- BitString<2 * lambda>;
            ck = F.evaluate(u[0 : lambda], 0^1);
            return F.evaluate(u[lambda : 2 * lambda], 1^1);"""
    game = _game(arm_b=arm_b)
    result, _ = _apply(game)
    assert result == game


def test_new_key_independent_of_draw() -> None:
    """A redraw of the field that does not use u: the pass leaves it."""
    arm_b = """
            BitString<lambda> u <- BitString<lambda>;
            ck <- BitString<lambda>;
            return u;"""
    game = _game(arm_b=arm_b)
    result, ctx = _apply(game)
    assert result == game
    assert not _near_misses(ctx)


def test_field_never_read_elsewhere() -> None:
    """A field only written is dead: reading it would keep it alive."""
    arm_c = """
            BitString<lambda> o <- BitString<lambda>;
            ck <- BitString<lambda>;
            return o;"""
    game = _game(arm_c=arm_c)
    result, _ = _apply(game)
    assert result == game


def test_field_type_length_written() -> None:
    """Draws of BitString<n> with n written are draws from different sets."""
    source = (
        _game()
        .__str__()
        .replace("BitString<lambda>", "BitString<n>")
        .replace("Int count;", "Int count;\n  Int n;")
        .replace("count = 0;", "count = 0;\n    n = 4;")
    )
    game = frog_parser.parse_game(source)
    result, _ = _apply(game)
    assert result == game


@pytest.mark.parametrize(
    "shadow", ["Int count = 3;", "BitString<lambda> ck = 0^lambda;"]
)
def test_oracle_shadows_counter_or_field(shadow: str) -> None:
    extra = f"""
    Void Other() {{
        {shadow}
    }}"""
    game = _game(extra=extra)
    result, _ = _apply(game)
    # Other binds the name: name-based checks cannot tell it from the field.
    assert result == game
