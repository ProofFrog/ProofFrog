import pytest

from proof_frog.diagnostics import (
    classify_diff,
    match_near_misses,
    diagnose_failure,
    detect_commutativity_diff,
    detect_associativity_diff,
    detect_field_order_diff,
    detect_extra_temporary_diff,
    detect_if_condition_reorder_diff,
    detect_unfolded_negation_diff,
    detect_possibly_empty_draw_diff,
    detect_power_of_zero_diff,
    detect_guarded_bool_return_diff,
    detect_snapshot_step_diff,
    DiffHunk,
)
from proof_frog.transforms._base import NearMiss


def test_classify_method_diff():
    diff_text = (
        "Methods that differ: Encrypt\n"
        "--- Encrypt (current)\n"
        "+++ Encrypt (next)\n"
        "  @@ -1,3 +1,3 @@\n"
        "   BitString<lambda> Encrypt(BitString<lambda> m) {\n"
        "  -    return r + m;\n"
        "  +    return r;\n"
        "   }"
    )
    hunks = classify_diff(diff_text)
    assert len(hunks) == 1
    assert hunks[0].method == "Encrypt"
    assert any("return r + m;" in line for line in hunks[0].current_lines)
    assert any("return r;" in line for line in hunks[0].next_lines)


def test_classify_multiple_methods():
    diff_text = (
        "Methods that differ: Encrypt, Decrypt\n"
        "--- Encrypt (current)\n"
        "+++ Encrypt (next)\n"
        "  @@ -1,3 +1,3 @@\n"
        "  -    return r + m;\n"
        "  +    return r;\n"
        "\n"
        "--- Decrypt (current)\n"
        "+++ Decrypt (next)\n"
        "  @@ -1,3 +1,3 @@\n"
        "  -    return ct + k;\n"
        "  +    return ct;"
    )
    hunks = classify_diff(diff_text)
    assert len(hunks) == 2
    assert hunks[0].method == "Encrypt"
    assert hunks[1].method == "Decrypt"


def test_classify_empty_diff():
    diff_text = "Canonical forms differ but no specific method differences found"
    hunks = classify_diff(diff_text)
    assert hunks == []


def test_match_near_miss_to_hunk():
    hunks = [
        DiffHunk(
            method="Encrypt",
            current_lines=["-    return r + m;"],
            next_lines=["+    return r;"],
        )
    ]
    near_misses = [
        NearMiss(
            transform_name="Uniform XOR Simplification",
            reason="XOR-with-uniform did not fire for 'r': used 2 times",
            location=None,
            suggestion="Isolate the use of 'r'",
            variable="r",
            method="Encrypt",
        )
    ]
    matched = match_near_misses(hunks, near_misses)
    assert len(matched) == 1
    assert matched[0][0] is hunks[0]
    assert matched[0][1] is near_misses[0]


def test_no_match_different_method():
    hunks = [
        DiffHunk(method="Decrypt", current_lines=["-    return r;"], next_lines=[])
    ]
    near_misses = [NearMiss("XOR", "reason", None, None, "r", "Encrypt")]
    matched = match_near_misses(hunks, near_misses)
    assert len(matched) == 0


def test_diagnose_failure_produces_summary():
    diff_text = (
        "Methods that differ: Encrypt\n"
        "--- Encrypt (current)\n"
        "+++ Encrypt (next)\n"
        "  @@ -1,3 +1,3 @@\n"
        "  -    return r + m;\n"
        "  +    return r;"
    )
    near_misses = [
        NearMiss(
            transform_name="Uniform XOR Simplification",
            reason="XOR-with-uniform did not fire for 'r': used 2 times (need exactly 1)",
            location=None,
            suggestion="Isolate the use of 'r'",
            variable="r",
            method="Encrypt",
        )
    ]
    diagnosis = diagnose_failure(diff_text, near_misses, near_misses)
    assert diagnosis.summary != ""
    assert len(diagnosis.explanations) >= 1
    assert "r" in diagnosis.explanations[0].reason


def test_detect_commutativity_or():
    """Detects operand reorder for || (not normalized by engine)."""
    hunk = DiffHunk(
        method="Query",
        current_lines=["-    return a || b;"],
        next_lines=["+    return b || a;"],
    )
    assert detect_commutativity_diff(hunk) is True


def test_detect_commutativity_add_not_detected():
    """+ is normalized by engine, so detector should NOT fire for it."""
    hunk = DiffHunk(
        method="Encrypt",
        current_lines=["-    return a + b;"],
        next_lines=["+    return b + a;"],
    )
    assert detect_commutativity_diff(hunk) is False


def test_detect_associativity_and():
    """Detects parenthesization difference for && (not normalized by engine)."""
    hunk = DiffHunk(
        method="Query",
        current_lines=["-    return (a && b) && c;"],
        next_lines=["+    return a && (b && c);"],
    )
    assert detect_associativity_diff(hunk) is True


def test_detect_associativity_add_not_detected():
    """+ is normalized by engine, so detector should NOT fire for it."""
    hunk = DiffHunk(
        method="Encrypt",
        current_lines=["-    return (a + b) + c;"],
        next_lines=["+    return a + (b + c);"],
    )
    assert detect_associativity_diff(hunk) is False


def test_detect_field_order():
    hunk = DiffHunk(
        method="Initialize",
        current_lines=["-    x = 0;", "-    y = 1;"],
        next_lines=["+    y = 1;", "+    x = 0;"],
    )
    assert detect_field_order_diff(hunk) is True


def test_detect_field_order_false_different_content():
    hunk = DiffHunk(
        method="Initialize",
        current_lines=["-    x = 0;"],
        next_lines=["+    y = 1;"],
    )
    assert detect_field_order_diff(hunk) is False


# --- Extra temporary variable detector ---


def test_detect_extra_temporary():
    """Detects assign-then-return vs direct return."""
    hunk = DiffHunk(
        method="Encrypt",
        current_lines=["-    BitString<n> ct = k + m;", "-    return ct;"],
        next_lines=["+    return k + m;"],
    )
    assert detect_extra_temporary_diff(hunk) is True


def test_detect_extra_temporary_reversed():
    """Works in either direction."""
    hunk = DiffHunk(
        method="Encrypt",
        current_lines=["-    return k + m;"],
        next_lines=["+    BitString<n> ct = k + m;", "+    return ct;"],
    )
    assert detect_extra_temporary_diff(hunk) is True


def test_detect_extra_temporary_false_both_direct():
    """Two direct returns should not match."""
    hunk = DiffHunk(
        method="Encrypt",
        current_lines=["-    return k + m;"],
        next_lines=["+    return k;"],
    )
    assert detect_extra_temporary_diff(hunk) is False


def test_detect_extra_temporary_false_both_assign():
    """Two assign-then-return patterns should not match."""
    hunk = DiffHunk(
        method="Encrypt",
        current_lines=["-    BitString<n> ct = k + m;", "-    return ct;"],
        next_lines=["+    BitString<n> ct = k;", "+    return ct;"],
    )
    assert detect_extra_temporary_diff(hunk) is False


# --- If-condition reorder detector ---


def test_detect_if_condition_reorder():
    """Detects reordered if/else-if branches."""
    hunk = DiffHunk(
        method="Query",
        current_lines=[
            "-    if (x == 0) { return a; }",
            "-    else if (x == 1) { return b; }",
        ],
        next_lines=[
            "+    if (x == 1) { return b; }",
            "+    else if (x == 0) { return a; }",
        ],
    )
    assert detect_if_condition_reorder_diff(hunk) is True


def test_detect_if_condition_reorder_false():
    """Different branch bodies should not match."""
    hunk = DiffHunk(
        method="Query",
        current_lines=[
            "-    if (x == 0) { return a; }",
            "-    else if (x == 1) { return b; }",
        ],
        next_lines=[
            "+    if (x == 0) { return c; }",
            "+    else if (x == 1) { return d; }",
        ],
    )
    assert detect_if_condition_reorder_diff(hunk) is False


# --- Unfolded negation detector ---


@pytest.mark.parametrize(
    "current, next_line",
    [
        ("return arg1 + -3;", "return arg1 - 3;"),
        ("return 2 + -2;", "return 0;"),
        ("Int v1 = n * -2;", "Int v1 = 0 - 2 * n;"),
        ("return n + -n;", "return 0;"),
        ("return G.lambda + -1;", "return G.lambda - 1;"),
    ],
)
def test_detect_unfolded_negation(current: str, next_line: str) -> None:
    """Equal Int arithmetic, kept apart only by a negated operand."""
    hunk = DiffHunk(
        method="Test",
        current_lines=[f"-    {current}"],
        next_lines=[f"+    {next_line}"],
    )
    assert detect_unfolded_negation_diff(hunk) is True
    reversed_hunk = DiffHunk(
        method="Test",
        current_lines=[f"-    {next_line}"],
        next_lines=[f"+    {current}"],
    )
    assert detect_unfolded_negation_diff(reversed_hunk) is True


@pytest.mark.parametrize(
    "current, next_line",
    [
        ("return arg1 + -3;", "return arg1 - 4;"),  # not equal
        ("return arg1 + 3;", "return 3 + arg1;"),  # no negation
        ("return arg1 + -3;", "return arg1 / 1 - 3;"),  # division
        ("Int v1 = arg1 + -3;", "Int v2 = arg1 - 3;"),  # different targets
        ("return arg1 + -3;", "Int v1 = arg1 - 3;"),
        ("return -(arg1 + 3);", "return 0 - arg1 - 3;"),  # not a constant
        ("return k + -m;", "return [k, m];"),  # not arithmetic
    ],
)
def test_detect_unfolded_negation_false(current: str, next_line: str) -> None:
    hunk = DiffHunk(
        method="Test",
        current_lines=[f"-    {current}"],
        next_lines=[f"+    {next_line}"],
    )
    assert detect_unfolded_negation_diff(hunk) is False


def test_detect_unfolded_negation_needs_single_lines() -> None:
    hunk = DiffHunk(
        method="Test",
        current_lines=["-    Int v1 = arg1 + -3;", "-    return v1;"],
        next_lines=["+    return arg1 - 3;"],
    )
    assert detect_unfolded_negation_diff(hunk) is False


def test_diagnose_failure_reports_unfolded_negation() -> None:
    diff_text = (
        "Methods that differ: Test\n"
        "--- Test (current)\n"
        "+++ Test (next)\n"
        "  @@ -1,3 +1,3 @@\n"
        "  -    return arg1 + -3;\n"
        "  +    return arg1 - 3;"
    )
    diagnosis = diagnose_failure(diff_text, [], [])
    assert len(diagnosis.engine_limitations) == 1
    assert "does not evaluate a negation" in diagnosis.engine_limitations[0]
    assert diagnosis.explanations[0].engine_limitation is True


@pytest.mark.parametrize(
    "current_lines, next_lines",
    [
        # A dead exclusion draw kept on one side.
        (
            ["-    BitString<1> v1 <- BitString<1> \\ field1;", "-    return 0;"],
            ["+    return 0;"],
        ),
        (
            ["-    return 0;"],
            ["+    BitString<n> v1 <-uniq[field1] BitString<n>;", "+    return 0;"],
        ),
    ],
)
def test_detect_possibly_empty_draw(
    current_lines: list[str], next_lines: list[str]
) -> None:
    hunk = DiffHunk(method="Draw", current_lines=current_lines, next_lines=next_lines)
    assert detect_possibly_empty_draw_diff(hunk) is True


@pytest.mark.parametrize(
    "current_lines, next_lines",
    [
        # A draw from a type is not the reason.
        (
            ["-    BitString<1> v1 <- BitString<1>;", "-    return 0;"],
            ["+    return 0;"],
        ),
        # The other lines differ too.
        (
            ["-    BitString<1> v1 <- BitString<1> \\ field1;", "-    return 1;"],
            ["+    return 0;"],
        ),
        # The same draw on both sides, in the same place.
        (
            ["-    BitString<1> v1 <- BitString<1> \\ field1;", "-    return 1;"],
            ["+    BitString<1> v1 <- BitString<1> \\ field1;", "+    return 0;"],
        ),
    ],
)
def test_detect_possibly_empty_draw_false(
    current_lines: list[str], next_lines: list[str]
) -> None:
    hunk = DiffHunk(method="Draw", current_lines=current_lines, next_lines=next_lines)
    assert detect_possibly_empty_draw_diff(hunk) is False


@pytest.mark.parametrize(
    "current_lines, next_lines, expected",
    [
        # F-364: a kept ModInt power of zero against an expression without one.
        (["-    return arg1 ^ 0 + arg2;"], ["+    return 1 + arg2;"], True),
        (["-    return arg2;"], ["+    return arg1 ^ 0 * arg3 + arg2;"], True),
        # The same power on both sides is not the difference.
        (["-    return arg1 ^ 0 + arg2;"], ["+    return arg1 ^ 0 + arg3;"], False),
        # A bit-string literal 0^n is not a power, and 05 is not the exponent 0.
        (["-    return 0^lambda;"], ["+    return arg1;"], False),
        (["-    return arg1 ^ 05;"], ["+    return arg1;"], False),
    ],
)
def test_detect_power_of_zero(
    current_lines: list[str], next_lines: list[str], expected: bool
) -> None:
    hunk = DiffHunk(method="Probe", current_lines=current_lines, next_lines=next_lines)
    assert detect_power_of_zero_diff(hunk) is expected


@pytest.mark.parametrize(
    "current_lines, next_lines, expected",
    [
        # Guarded returns of literals against a return of the condition: the
        # swapped form Guarded True Return To Condition does not fold.
        (
            ["-      return false;", "-    return true;"],
            ["+    return !(arg1);"],
            True,
        ),
        (["-    return arg1;"], ["+      return true;", "+    return false;"], True),
        # Literal returns on both sides are not this difference.
        (["-    return true;"], ["+    return false;"], False),
        # Neither side returns a literal.
        (["-    return arg1;"], ["+    return arg2;"], False),
        # A literal return against a hunk with no return at all.
        (["-      return true;"], ["+    field1 = 0;"], False),
    ],
)
def test_detect_guarded_bool_return(
    current_lines: list[str], next_lines: list[str], expected: bool
) -> None:
    hunk = DiffHunk(method="Probe", current_lines=current_lines, next_lines=next_lines)
    assert detect_guarded_bool_return_diff(hunk) is expected


@pytest.mark.parametrize(
    "current_lines, next_lines, expected",
    [
        # A chain step from a snapshot of field1 against one from field1
        # itself (the hunk of a reused fresh key against a real step).
        (
            [
                "-BitString<lambda> v2 = F.evaluate(field1, 1^1);",
                "-field1 = F.evaluate(field1, 0^1);",
                "-return v2;",
            ],
            [
                "+BitString<lambda> v2 = field1;",
                "+field1 = F.evaluate(v2, 0^1);",
                "+return F.evaluate(v2, 1^1);",
            ],
            True,
        ),
        # The same, sides swapped.
        (
            ["-Int v1 = s;", "-s = v1 + 1;", "-return v1 * 2;"],
            ["+Int v1 = s * 2;", "+s = s + 1;", "+return v1;"],
            True,
        ),
        # Both sides snapshot-first: not this difference.
        (
            ["-Int v1 = s;", "-s = v1 + 1;", "-return v1;"],
            ["+Int v1 = s;", "+s = v1 + 2;", "+return v1;"],
            False,
        ),
        # A copy that is not followed by an update of its source.
        (
            ["-Int v1 = s;", "-return v1;"],
            ["+s = s + 1;", "+return s;"],
            False,
        ),
    ],
)
def test_detect_snapshot_step(
    current_lines: list[str], next_lines: list[str], expected: bool
) -> None:
    hunk = DiffHunk(method="Probe", current_lines=current_lines, next_lines=next_lines)
    assert detect_snapshot_step_diff(hunk) is expected
