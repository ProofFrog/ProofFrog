"""Declarative pipeline definitions for game canonicalization.

CORE_PIPELINE is the fixed-point transformation loop applied to games.
STANDARDIZATION_PIPELINE runs once after convergence to normalize names.
"""

from __future__ import annotations

from ._base import TransformPass
from .alpha_rename import AlphaRename
from .symbolic import SymbolicComputation
from .sampling import (
    SimplifySplice,
    SliceOfInlineConcat,
    MergeUniformSamples,
    MergeProductSamples,
    SplitProductSample,
)
from .sampling import (
    SplitUniformSamples,
    SingleCallFieldToLocal,
    CounterGuardedFieldToLocal,
    CounterGuardedFreshFieldReuse,
    SinkUniformSample,
    LocalizeInitOnlyFieldSample,
)
from .random_functions import (
    ExtractRFCalls,
    UniqueRFSimplification,
    ChallengeExclusionRFToUniform,
    LocalRFToUniform,
    DistinctConstRFToUniform,
    FreshInputRFToUniform,
    LazyMapToSampledFunction,
    LazyMapPairToSampledFunction,
    LocalFunctionFieldToLet,
)
from .map_iteration import LazyMapScan
from .map_reindex import MapKeyReindex
from .inlining import (
    MergeBareDeclaration,
    RedundantCopy,
    IfSplitBranchAssignment,
    InlineSingleUseVariable,
    DeduplicateDeterministicCalls,
    HoistDuplicateBranchCall,
    CrossMethodFieldAlias,
    HoistDeterministicCallToInitialize,
    SplitOpaqueTupleField,
    InlineSingleUseField,
    HoistGroupExpToInitialize,
    RefactorGroupElemFieldExp,
    ForwardExpressionAlias,
    InlineLocalTupleLiteral,
    HoistFieldPureAlias,
    ExtractRepeatedTupleAccess,
    InlineMultiUsePureExpression,
    CollapseAssignment,
    RedundantFieldCopy,
)
from .algebraic import (
    UniformXorSimplification,
    UniformModIntSimplification,
    UniformGroupElemSimplification,
    SimplifyNotPass,
    BooleanIdentity,
    BooleanAbsorption,
    XorCancellation,
    XorIdentity,
    ModIntSimplification,
    ModIntCancellation,
    UniformModIntRepeatedMask,
    ExpressAfterUpdate,
    CancelThroughLocal,
    BlockedLocalAbsorption,
    NormalizeCommutativeChains,
    FlattenConcatChain,
    ReflexiveComparison,
    InjectiveEqualitySimplify,
    ConcatEqualityDecompose,
    TupleEqualityDecompose,
    GroupElemSimplification,
    GroupElemCancellation,
    GroupElemExponentCombination,
)
from .structural import (
    TopologicalSort,
    RemoveDuplicateFields,
    RemoveUnnecessaryFields,
    UniformBijectionElimination,
)
from .control_flow import (
    IfConditionAliasSubstitution,
    GuardConditionSimplification,
    IfToBooleanAssignment,
    RedundantConditionalReturn,
    AbsorbRedundantEarlyReturn,
    FactorCommonGuard,
    MergeNestedGuard,
    DeadGuardedAssignmentElimination,
    IfFalseReturnToConjunction,
    GuardedTrueReturnToCondition,
    FoldEquivalentReturnBranch,
    EmptyCollectionField,
    FoldLiteralConditions,
    BranchElimination,
    UniqExclusionBranchElimination,
    ElseUnwrap,
    SimplifyReturn,
    SimplifyIf,
    RemoveUnreachable,
    RemoveEmptyIf,
    SinkDeclarationIntoBranch,
    FlagSetToAssignment,
)
from .types import DeadNullGuardElimination, SubsetTypeNormalization
from .state_relations import (
    FieldInvariantElimination,
    GeneratorPowerFieldToExponent,
    OffsetFusion,
    ForwardLiteralFieldWrite,
)
from .tuples import (
    FoldTupleIndex,
    ExpandTuple,
    SimplifyTuple,
    CollapseSingleIndexTuple,
    NormalizeProductLiteral,
    SplitBareTupleDeclarations,
)
from .standardization import (
    VariableStandardize,
    StandardizeParameters,
    StandardizeFieldNames,
    FieldLexMinByRHS,
    BubbleSortFieldAssignments,
    StabilizeIndependentStatements,
)

CORE_PIPELINE: list[TransformPass] = [
    AlphaRename(),
    NormalizeProductLiteral(),
    # Must run before Topological Sorting (which prunes dead bare declarations)
    # and Collapse Assignment (which folds their assignments into use
    # sites): once either fires, the split-declaration tuple spelling can
    # no longer be normalized to the decl-with-initializer route (#255).
    SplitBareTupleDeclarations(),
    SplitProductSample(),
    MergeBareDeclaration(),
    SingleCallFieldToLocal(),
    CounterGuardedFieldToLocal(),
    CounterGuardedFreshFieldReuse(),
    SymbolicComputation(),
    SimplifySplice(),
    SliceOfInlineConcat(),
    MergeUniformSamples(),
    MergeProductSamples(),
    SplitUniformSamples(),
    UniformBijectionElimination(),
    FoldTupleIndex(),
    ExtractRepeatedTupleAccess(),
    LazyMapScan(),
    MapKeyReindex(),
    LazyMapToSampledFunction(),
    LazyMapPairToSampledFunction(),
    LocalFunctionFieldToLet(),
    ExtractRFCalls(),
    UniqueRFSimplification(),
    ChallengeExclusionRFToUniform(),
    LocalRFToUniform(),
    DistinctConstRFToUniform(),
    FreshInputRFToUniform(),
    RedundantCopy(),
    IfSplitBranchAssignment(),
    InlineSingleUseVariable(),
    DeduplicateDeterministicCalls(),
    HoistDuplicateBranchCall(),
    ForwardExpressionAlias(),
    UniformXorSimplification(),
    UniformModIntSimplification(),
    UniformModIntRepeatedMask(),
    UniformGroupElemSimplification(),
    TopologicalSort(),
    HoistFieldPureAlias(),
    RemoveDuplicateFields(),
    CrossMethodFieldAlias(),
    HoistDeterministicCallToInitialize(),
    SplitOpaqueTupleField(),
    IfConditionAliasSubstitution(),
    GuardConditionSimplification(),
    IfToBooleanAssignment(),
    RedundantConditionalReturn(),
    UniqExclusionBranchElimination(),
    EmptyCollectionField(),
    FoldLiteralConditions(),
    BranchElimination(),
    InlineLocalTupleLiteral(),
    ElseUnwrap(),
    InlineSingleUseField(),
    LocalizeInitOnlyFieldSample(),
    RemoveUnnecessaryFields(),
    CollapseAssignment(),
    SimplifyReturn(),
    SinkUniformSample(),
    SinkDeclarationIntoBranch(),
    SimplifyIf(),
    DeadNullGuardElimination(),
    SubsetTypeNormalization(),
    CollapseSingleIndexTuple(),
    ExpandTuple(),
    SimplifyNotPass(),
    BooleanIdentity(),
    BooleanAbsorption(),
    XorCancellation(),
    XorIdentity(),
    ModIntSimplification(),
    ModIntCancellation(),
    ExpressAfterUpdate(),
    CancelThroughLocal(),
    BlockedLocalAbsorption(),
    HoistGroupExpToInitialize(),
    RefactorGroupElemFieldExp(),
    GroupElemSimplification(),
    GroupElemCancellation(),
    GroupElemExponentCombination(),
    NormalizeCommutativeChains(),
    FlattenConcatChain(),
    ReflexiveComparison(),
    InjectiveEqualitySimplify(),
    ConcatEqualityDecompose(),
    TupleEqualityDecompose(),
    InlineMultiUsePureExpression(),
    RedundantFieldCopy(),
    SimplifyTuple(),
    RemoveUnreachable(),
    RemoveEmptyIf(),
    FlagSetToAssignment(),
    AbsorbRedundantEarlyReturn(),
    FactorCommonGuard(),
    MergeNestedGuard(),
    DeadGuardedAssignmentElimination(),
    IfFalseReturnToConjunction(),
    GuardedTrueReturnToCondition(),
    FoldEquivalentReturnBranch(),
    ForwardLiteralFieldWrite(),
    FieldInvariantElimination(),
    GeneratorPowerFieldToExponent(),
    OffsetFusion(),
]

STANDARDIZATION_PIPELINE: list[TransformPass] = [
    # Canonicalize oracle parameter names (arg1..argN) first, so an
    # interchangeability hop is insensitive to a non-observable parameter name
    # (e.g. Decaps(c) vs Decaps(ct)). Runs before local/field numbering, whose
    # counters then never need to dodge a parameter name.
    StandardizeParameters(),
    VariableStandardize(),
    StandardizeFieldNames(),
    NormalizeCommutativeChains(),
    BubbleSortFieldAssignments(),
    StabilizeIndependentStatements(),
    VariableStandardize(),
    # Run Phase-3 lex-min with the FINAL local-variable names visible
    # (RHS sort keys depend on names), then re-run statement reordering
    # so field-assignment statements settle on the post-Phase-3 names.
    FieldLexMinByRHS(),
    # FieldLexMinByRHS may have swapped field numbers, which can leave
    # commutative operators (==, !=) with operands no longer in lex-min
    # order; re-normalize so operand ordering matches the post-swap names.
    NormalizeCommutativeChains(),
    BubbleSortFieldAssignments(),
    StabilizeIndependentStatements(),
    # Final VariableStandardize: StabilizeIndependentStatements may have
    # reordered local declarations after the previous
    # VariableStandardize, leaving locals out of v1, v2, ... order.
    # Re-number locals so canonical forms with the same final declaration
    # order use the same names.
    VariableStandardize(),
    # That renumbering can leave the operands of == and != out of order
    # again (StabilizeIndependentStatements moved two if statements whose
    # results a final `r1 == r2` compares). A local is declared before any
    # expression reads it, so swapping operands changes no name.
    NormalizeCommutativeChains(),
]
