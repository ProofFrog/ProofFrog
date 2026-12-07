"""F-435: a numeric loop's oracle calls are counted by its trip count,
``max(0, end - start)`` (the end is exclusive), and a loop bound that names
anything but an unwritten reduction parameter leaves the count unbounded.

The count used to be ``end - start + 1``: a loop that never runs
(``for (Int i = 2 to 0)``) counted ``-1`` times, cancelling a live query,
so a helper's statistical term dropped out and a claimed ``bound: 0`` was
verified for a game the adversary distinguishes. A bound naming a local is
read as a free nonnegative symbol, which can also undercount (``for (Int i
= k to 0)`` with ``k = 0 - 7`` counted ``max(0, -k) = 0``)."""

import pytest
import sympy

from proof_frog import advantage, frog_ast, frog_parser


def _reduction(method_body: str, parameters: str = "Int n") -> frog_ast.Reduction:
    proof = frog_parser.parse_string(
        f"""
        Reduction R({parameters}) compose H() against Th().Adversary {{
            Void CTXT() {{
                {method_body}
            }}
        }}
        proof:
        theorem:
            Th();
        games:
            Th().Left against Th().Adversary;
            Th().Right against Th().Adversary;
        """,
        frog_ast.FileType.PROOF,
    )
    assert isinstance(proof, frog_ast.ProofFile)
    reduction = proof.helpers[0]
    assert isinstance(reduction, frog_ast.Reduction)
    return reduction


def _count(reduction: frog_ast.Reduction) -> sympy.Expr:
    return advantage._derive_oracle_count(  # pylint: disable=protected-access
        reduction, "Samp"
    )


COUNT_CTXT = sympy.Symbol("count_CTXT", nonnegative=True)


def test_loop_that_never_runs_counts_zero() -> None:
    reduction = _reduction(
        "for (Int i = 2 to 0) { Bool z = challenger.Samp(); }\n"
        "Bool y = challenger.Samp();"
    )
    assert _count(reduction) == COUNT_CTXT


def test_empty_loop_counts_zero() -> None:
    reduction = _reduction(
        "for (Int i = 3 to 3) { Bool z = challenger.Samp(); }\n"
        "Bool y = challenger.Samp();"
    )
    assert _count(reduction) == COUNT_CTXT


def test_loop_runs_end_minus_start_times() -> None:
    reduction = _reduction("for (Int i = 0 to n) { Bool z = challenger.Samp(); }")
    assert _count(reduction) == COUNT_CTXT * sympy.Symbol("n", nonnegative=True)
    literal = _reduction("for (Int i = 1 to 4) { Bool z = challenger.Samp(); }")
    assert _count(literal) == 3 * COUNT_CTXT


@pytest.mark.parametrize(
    "body",
    [
        # A local in the bound.
        "Int k = 0 - 7;\nfor (Int i = k to 0) { Bool z = challenger.Samp(); }",
        # An enclosing loop's variable in the bound.
        "for (Int i = 0 to n) { for (Int j = 0 to i) "
        "{ Bool z = challenger.Samp(); } }",
        # A parameter the reduction writes.
        "n = 0 - 7;\nfor (Int i = n to 0) { Bool z = challenger.Samp(); }",
        # A local shadowing the parameter.
        "Int n = 0 - 7;\nfor (Int i = n to 0) { Bool z = challenger.Samp(); }",
    ],
)
def test_loop_bound_naming_a_non_parameter_is_unbounded(body: str) -> None:
    with pytest.raises(
        advantage._UnconvertibleBound
    ):  # pylint: disable=protected-access
        _count(_reduction(body))


def test_loop_without_oracle_calls_is_not_inspected() -> None:
    """A loop whose body makes no call to the oracle adds nothing, whatever
    its bounds name."""
    reduction = _reduction(
        "Int k = 5;\nfor (Int i = 0 to k) { Int z = i; }\nBool y = challenger.Samp();"
    )
    assert _count(reduction) == COUNT_CTXT
