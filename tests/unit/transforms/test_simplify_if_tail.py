"""Simplify Ifs: a last branch that repeats the statements after the if.

In ``if (c1) {B1} ... else if (ck) {Bk} T`` with no else, where every run of
Bk returns and Bk is T up to the names of their locals, a run that reaches
the test of ck goes on with the same code whether ck holds or not, so the
branch can go (the whole if, when it is the only branch). The test of ck is
then no longer evaluated, so ck may have no effect.
"""

from proof_frog import frog_ast, frog_parser
from proof_frog.transforms._base import PipelineContext
from proof_frog.transforms.control_flow import SimplifyIf
from proof_frog.visitors import NameTypeMap


def _ctx() -> PipelineContext:
    return PipelineContext(
        variables={},
        proof_let_types=NameTypeMap(),
        proof_namespace={},
        subsets_pairs=[],
    )


def _simplify(source: str) -> tuple[frog_ast.Game, PipelineContext]:
    ctx = _ctx()
    return SimplifyIf().apply(frog_parser.parse_game(source), ctx), ctx


def _misses(ctx: PipelineContext) -> list[str]:
    return [nm.reason for nm in ctx.near_misses if nm.transform_name == "Simplify Ifs"]


# ---------------------------------------------------------------------------
# Fires
# ---------------------------------------------------------------------------


def test_only_branch_repeats_tail() -> None:
    result, _ = _simplify("""
        Game G() {
            BitString<8> O(Bool c) {
                if (c) {
                    BitString<8> r <- BitString<8>;
                    return r;
                }
                BitString<8> s <- BitString<8>;
                return s;
            }
        }""")
    assert result == frog_parser.parse_game("""
        Game G() {
            BitString<8> O(Bool c) {
                BitString<8> s <- BitString<8>;
                return s;
            }
        }""")


def test_last_of_several_branches_repeats_tail() -> None:
    result, _ = _simplify("""
        Game G() {
            Int O(Bool a, Bool b, Int x) {
                if (a) {
                    return 1;
                } else if (b) {
                    return x;
                }
                return x;
            }
        }""")
    assert result == frog_parser.parse_game("""
        Game G() {
            Int O(Bool a, Bool b, Int x) {
                if (a) {
                    return 1;
                }
                return x;
            }
        }""")


def test_earlier_branch_falls_through() -> None:
    """An earlier branch that does not return continues with the tail in
    both games; the dropped branch is reached only when it was not taken."""
    result, _ = _simplify("""
        Game G() {
            Int x;
            Int O(Bool a, Bool b) {
                if (a) {
                    x = 1;
                } else if (b) {
                    return x;
                }
                return x;
            }
        }""")
    assert result == frog_parser.parse_game("""
        Game G() {
            Int x;
            Int O(Bool a, Bool b) {
                if (a) {
                    x = 1;
                }
                return x;
            }
        }""")


def test_nested_in_a_branch() -> None:
    """The step arm of a hybrid: the branch and the tail each return a
    fresh uniform output."""
    result, _ = _simplify("""
        Game G(Int h) {
            Int count;
            BitString<8> k;
            BitString<8> O(Bool challenge) {
                count = count + 1;
                if (count == h) {
                    k <- BitString<8>;
                    if (challenge) {
                        BitString<8> r <- BitString<8>;
                        return r;
                    }
                    BitString<8> s <- BitString<8>;
                    return s;
                }
                return k;
            }
        }""")
    assert result == frog_parser.parse_game("""
        Game G(Int h) {
            Int count;
            BitString<8> k;
            BitString<8> O(Bool challenge) {
                count = count + 1;
                if (count == h) {
                    k <- BitString<8>;
                    BitString<8> s <- BitString<8>;
                    return s;
                }
                return k;
            }
        }""")


def test_branches_merged_then_repeat_tail() -> None:
    result, _ = _simplify("""
        Game G() {
            Int O(Bool a, Bool b, Int x) {
                if (a) {
                    return x;
                } else if (b) {
                    return x;
                }
                return x;
            }
        }""")
    assert result == frog_parser.parse_game("""
        Game G() {
            Int O(Bool a, Bool b, Int x) {
                return x;
            }
        }""")


# ---------------------------------------------------------------------------
# Declines
# ---------------------------------------------------------------------------


def test_branch_that_does_not_return_is_kept() -> None:
    """The branch falls through to the tail: with d and c, x grows by 2 in
    the original and by 1 without the branch."""
    source = """
        Game G() {
            Int x;
            Int O(Bool c, Bool d) {
                if (d) {
                    if (c) {
                        x = x + 1;
                    }
                    x = x + 1;
                }
                return x;
            }
        }"""
    result, _ = _simplify(source)
    assert result == frog_parser.parse_game(source)


def test_earlier_branch_repeating_tail_is_kept() -> None:
    """Only the last branch: dropping the first would send a run with a and
    b to the second branch."""
    source = """
        Game G() {
            Int O(Bool a, Bool b, Int x, Int y) {
                if (a) {
                    return x;
                } else if (b) {
                    return y;
                }
                return x;
            }
        }"""
    result, _ = _simplify(source)
    assert result == frog_parser.parse_game(source)


def test_tail_differs() -> None:
    source = """
        Game G() {
            Int O(Bool c, Int x, Int y) {
                if (c) {
                    return x;
                }
                return y;
            }
        }"""
    result, ctx = _simplify(source)
    assert result == frog_parser.parse_game(source)
    assert not _misses(ctx)


def test_if_with_else_is_not_the_shape() -> None:
    source = """
        Game G() {
            Int x;
            Int O(Bool c) {
                if (c) {
                    return x;
                } else {
                    x = 2;
                }
                return x;
            }
        }"""
    result, _ = _simplify(source)
    assert result == frog_parser.parse_game(source)


def test_condition_with_call_is_kept() -> None:
    """Dropping the branch drops the evaluation of its condition, and a call
    may have an effect (near miss: test_near_misses.py)."""
    source = """
        Game G(Gen S) {
            Int O(Int x) {
                if (S.Coin()) {
                    return x;
                }
                return x;
            }
        }"""
    result, _ = _simplify(source)
    assert result == frog_parser.parse_game(source)


def test_condition_indexing_a_map_is_kept() -> None:
    source = """
        Game G() {
            Map<Int, Bool> M;
            Int O(Int x) {
                if (M[x]) {
                    return x;
                }
                return x;
            }
        }"""
    result, _ = _simplify(source)
    assert result == frog_parser.parse_game(source)
