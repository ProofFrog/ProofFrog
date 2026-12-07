"""F-436 and F-410: a callee's ``return`` never returns from the caller.

The method inliner puts a callee's body in front of the statement holding
the call and turns each ``return e;`` of the callee into that statement with
the call replaced by ``e``. It found those returns only at the end of the
body or at the end of the branches of a final ``if``, after moving the
statements that follow an early-returning ``if`` into an ``else`` (only for
an ``if`` at the top of the body whose every branch returns).

F-436: a ``return`` anywhere else stayed in the inlined body, so it returned
from the caller. ``if (a) { if (b) { return true; } return false; }`` left
``return true;`` in the caller, and ``Bool r = S.F(a, b); return !r;``
returned ``true`` when ``F`` returns ``true``. A ``return`` inside a loop
leaked the same way.

F-410: a callee that runs off its end on some path (``if (b) { return 1; }``)
lost the caller's statement on that path: ``return S.F(b);`` became the
callee's body, and the caller went on past it.

The inliner now moves the statements after an ``if`` that returns on some
path into each of its branches (adding an ``else``), at every depth, so
every ``return`` of the callee ends a path of its body. A ``return`` inside
a loop stays only where the caller's statement is ``return <the call>;``,
where each ``return e;`` of the callee is that statement with the call
replaced by ``e``. It refuses (``visitors.InliningError``, the hop fails) a
callee with a ``return`` inside a loop anywhere else, and a value-returning
callee with a path that does not end in a ``return``.
"""

from __future__ import annotations

import pytest

from proof_frog import frog_ast, frog_parser
from proof_frog.visitors import InlineTransformer, InliningError, SearchVisitor

_SCHEME = """
Scheme S(Int n) extends P {
    Bool F(Bool a, Bool b) {
        if (a) {
            if (b) {
                return true;
            }
            return false;
        }
        return false;
    }

    Int G(Bool a, Bool b) {
        Int x = 0;
        if (a) {
            if (b) {
                return 1;
            }
            x = 2;
        }
        x = x + 1;
        return x;
    }

    Int H(Bool a, Bool b) {
        if (a) {
            return 1;
        } else if (b) {
            if (a) {
                return 2;
            }
        }
        return 3;
    }

    Bool Simple(Bool c) {
        if (c) {
            return false;
        }
        return true;
    }

    Int Chain(Bool a, Bool b) {
        if (a) {
            return 1;
        } else if (b) {
            return 2;
        } else {
            return 3;
        }
    }

    Bool Loop(Bool a) {
        for (Int i = 0 to 1) {
            if (a) {
                return true;
            }
        }
        return false;
    }

    Bool Each(Bool a, Set<Int> E) {
        for (Int e in E) {
            if (a) {
                return true;
            }
        }
        return false;
    }

    Bool LoopOnly(Bool a) {
        for (Int i = 0 to 1) {
            if (a) {
                return true;
            }
        }
    }

    Int LoopInBranch(Bool a, Bool c) {
        Int x = 0;
        if (c) {
            for (Int i = 0 to 1) {
                if (a) {
                    return 1;
                }
            }
            x = 2;
        }
        return x;
    }

    Set<BitString<1>> Excl(Bool c) {
        if (c) {
            if (c) {
                return {0b0};
            }
        }
        return {0b1};
    }

    Set<BitString<1>> ExclTop(Bool c) {
        if (c) {
            return {0b0};
        }
        return {0b1};
    }

    Int Partial(Bool b) {
        if (b) {
            return 1;
        }
    }

    Int PartialChain(Bool b, Bool c) {
        if (b) {
            return 1;
        } else if (c) {
            return 2;
        }
    }

    Int PartialNested(Bool b, Bool c) {
        if (b) {
            if (c) {
                return 1;
            }
        } else {
            return 2;
        }
    }

    Void Tick(Bool a, Bool b) {
        if (a) {
            if (b) {
                return true;
            }
            Bool y = b;
        }
        Bool z = a;
    }

    Int Dead() {
        return 1;
        Int y = 2;
    }
}
"""


def _inline(caller_src: str, steps: int = 20) -> frog_ast.Game:
    scheme = frog_parser.parse_scheme_file(_SCHEME)
    lookup = {("S", m.signature.name): m for m in scheme.methods}
    game = frog_parser.parse_game(caller_src)
    for _ in range(steps):
        new_game = InlineTransformer(lookup).transform(game)
        if new_game == game:
            break
        game = new_game
    return game


def _returns(node: frog_ast.ASTNode) -> list[str]:
    """The printed expression of every ``return`` in *node*, in order."""
    found: list[str] = []

    def _collect(inner: frog_ast.ASTNode) -> bool:
        if isinstance(inner, frog_ast.ReturnStatement):
            found.append(str(inner.expression))
        return False

    SearchVisitor(_collect).visit(node)
    return found


def _body(method: frog_ast.Method) -> str:
    return "{ " + " ".join(str(method.block).split()) + " }"


# ---------------------------------------------------------------------------
# F-436: every return of the callee ends a path of the inlined body
# ---------------------------------------------------------------------------


def test_f436_nested_return_does_not_return_from_caller() -> None:
    """The attack's shape: the inner ``return true;`` stayed in the caller."""
    method = _inline(
        "Game T(Int n) { Bool O(Bool a, Bool b) " "{ Bool r = S.F(a, b); return !r; } }"
    ).get_method("O")
    assert set(_returns(method)) == {"!(r)"}
    assert _body(method) == (
        "{ Bool r; if (a) { if (b) { r = true; } else { r = false; } }"
        " else { r = false; } return !(r); }"
    )


def test_f436_statements_after_a_partial_return_run_in_each_branch() -> None:
    """``x = 2;`` and what follows the outer ``if`` run only when ``b`` is
    false, and the final statements also run when ``a`` is false."""
    method = _inline(
        "Game T(Int n) { Int O(Bool a, Bool b) "
        "{ Int r = S.G(a, b); return r + 10; } }"
    ).get_method("O")
    assert set(_returns(method)) == {"r + 10"}
    assert _body(method) == (
        "{ Int S.G@x0 = 0; Int r; if (a) { if (b) { r = 1; } else"
        " { S.G@x0 = 2; S.G@x0 = S.G@x0 + 1; r = S.G@x0; } }"
        " else { S.G@x0 = S.G@x0 + 1; r = S.G@x0; } return r + 10; }"
    )


def test_f436_partial_return_in_else_if_branch() -> None:
    method = _inline(
        "Game T(Int n) { Int O(Bool a, Bool b) { return S.H(a, b); } }"
    ).get_method("O")
    assert _returns(method) == ["1", "2", "3", "3"]
    assert _body(method) == (
        "{ if (a) { return 1; } else if (b) { if (a) { return 2; }"
        " else { return 3; } } else { return 3; } }"
    )


def test_f436_returned_call_in_caller_with_nested_return() -> None:
    """``return S.F(a, b);``: each path returns the callee's value."""
    method = _inline(
        "Game T(Int n) { Bool O(Bool a, Bool b) { return S.F(a, b); } }"
    ).get_method("O")
    assert _returns(method) == ["true", "false", "false"]


def test_f436_unreachable_statements_after_a_return_are_dropped() -> None:
    method = _inline("Game T(Int n) { Int O() { return S.Dead() + 1; } }").get_method(
        "O"
    )
    assert _body(method) == "{ return 1 + 1; }"


@pytest.mark.parametrize(
    "caller",
    [
        "Game T(Int n) { Bool O(Bool a) { Bool r = S.Loop(a); return !r; } }",
        "Game T(Int n) { Bool O(Bool a, Set<Int> E) "
        "{ Bool r = S.Each(a, E); return !r; } }",
        # The call is part of the returned value, not all of it.
        "Game T(Int n) { Bool O(Bool a) { return !S.Loop(a); } }",
    ],
)
def test_f436_return_inside_a_loop_is_refused(caller: str) -> None:
    with pytest.raises(InliningError, match="inside a loop"):
        _inline(caller)


def test_f436_loop_return_kept_where_the_caller_returns_the_call() -> None:
    """In ``return S.Loop(a);`` each ``return e;`` of the callee is the
    caller's statement with the call replaced by ``e``, wherever it sits."""
    method = _inline(
        "Game T(Int n) { Bool O(Bool a) { return S.Loop(a); } }"
    ).get_method("O")
    assert _body(method) == (
        "{ for (Int S.Loop@i0 = 0 to 1) { if (a) { return true; } }" " return false; }"
    )


def test_f436_loop_return_in_a_branch_where_the_caller_returns_the_call() -> None:
    method = _inline(
        "Game T(Int n) { Int O(Bool a, Bool c) { return S.LoopInBranch(a, c); } }"
    ).get_method("O")
    assert _body(method) == (
        "{ Int S.LoopInBranch@x0 = 0; if (c) { for (Int S.LoopInBranch@i0 = 0"
        " to 1) { if (a) { return 1; } } S.LoopInBranch@x0 = 2;"
        " return S.LoopInBranch@x0; } else { return S.LoopInBranch@x0; } }"
    )


def test_f410_loop_callee_running_off_its_end_is_refused() -> None:
    """``return S.LoopOnly(a);`` keeps the loop's return, but the path past
    the loop does not return."""
    with pytest.raises(InliningError, match="does not end in a return"):
        _inline("Game T(Int n) { Bool O(Bool a) { return S.LoopOnly(a); } }")


# ---------------------------------------------------------------------------
# F-410: a value-returning callee must return on every path
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("callee", ["Partial(b)", "PartialChain(b, c)"])
def test_f410_callee_running_off_its_end_is_refused(callee: str) -> None:
    with pytest.raises(InliningError, match="does not end in a return"):
        _inline(f"Game T(Int n) {{ Int O(Bool b, Bool c) {{ return S.{callee}; }} }}")


def test_f410_callee_running_off_a_nested_branch_is_refused() -> None:
    with pytest.raises(InliningError, match="does not end in a return"):
        _inline(
            "Game T(Int n) { Int O(Bool b, Bool c) "
            "{ Int r = S.PartialNested(b, c); return r; } }"
        )


def test_f436_void_callee_nested_return_does_not_return_from_caller() -> None:
    """The type checker refuses a ``return`` in a ``Void`` method (ruling
    Q18); the inliner does not rely on it: the nested ``return`` stayed in
    the caller."""
    method = _inline(
        "Game T(Int n) { Void O(Bool a, Bool b) { S.Tick(a, b); } }"
    ).get_method("O")
    assert not _returns(method)


# ---------------------------------------------------------------------------
# Shapes that were handled already are inlined as before
# ---------------------------------------------------------------------------


def test_top_level_early_return_still_folds_into_else() -> None:
    method = _inline(
        "Game T(Int n) { Bool O(Bool c) { Bool r = S.Simple(c); return r; } }"
    ).get_method("O")
    assert _body(method) == (
        "{ Bool r; if (c) { r = false; } else { r = true; } return r; }"
    )


def test_final_if_else_chain_unchanged() -> None:
    method = _inline(
        "Game T(Int n) { Int O(Bool a, Bool b) { return S.Chain(a, b); } }"
    ).get_method("O")
    assert _body(method) == (
        "{ if (a) { return 1; } else if (b) { return 2; } else { return 3; } }"
    )


# ---------------------------------------------------------------------------
# F-437: a typed call-site statement declares its variable once, before the if
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("callee", ["Excl", "ExclTop"])
def test_f437_typed_sample_call_site_is_declared_before_the_if(callee: str) -> None:
    """``BitString<1> v <- BitString<1> \\ S.Excl(c);`` was copied with its
    type into each leaf, so ``v`` was declared in each branch and the
    ``return v;`` after the ``if`` read a name declared nowhere in scope."""
    method = _inline(
        "Game T(Int n) { BitString<1> O(Bool c) "
        f"{{ BitString<1> v <- BitString<1> \\ S.{callee}(c); return v; }} }}"
    ).get_method("O")
    first, branches, last = method.block.statements
    assert isinstance(first, frog_ast.VariableDeclaration)
    assert first.name == "v"
    assert isinstance(branches, frog_ast.IfStatement)
    assert str(last) == "return v;"
    draws: list[frog_ast.Sample] = []

    def _collect(node: frog_ast.ASTNode) -> bool:
        if isinstance(node, (frog_ast.Sample, frog_ast.UniqueSample)):
            draws.append(node)  # type: ignore[arg-type]
        return False

    SearchVisitor(_collect).visit(branches)
    assert len(draws) == (3 if callee == "Excl" else 2)
    assert all(draw.the_type is None for draw in draws)
    assert all(str(draw.var) == "v" for draw in draws)


# ---------------------------------------------------------------------------
# The statements after a partially returning if are copied into each branch;
# a callee whose copies would grow past a cap is refused, not inlined slowly
# ---------------------------------------------------------------------------


def test_copies_past_the_cap_are_refused() -> None:
    ifs = "".join(f"if (a) {{ if (b) {{ return {k}; }} }}\n" for k in range(20))
    scheme = frog_parser.parse_scheme_file(
        f"Scheme S(Int n) extends P {{ Int Many(Bool a, Bool b) {{ {ifs} return 99; }} }}"
    )
    lookup = {("S", m.signature.name): m for m in scheme.methods}
    game = frog_parser.parse_game(
        "Game T(Int n) { Int O(Bool a, Bool b) { Int r = S.Many(a, b); return r; } }"
    )
    with pytest.raises(InliningError, match="too many"):
        InlineTransformer(lookup).transform(game)
