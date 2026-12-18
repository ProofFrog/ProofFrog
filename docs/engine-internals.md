# ProofFrog engine internals

How the engine's modules work, and the rules each one keeps, for anyone changing the engine.
Read the section for a module before you change it.
This file is not loaded into every Claude Code session; `CLAUDE.md` keeps the rules that apply across modules and points here.

An `F-<n>` is a soundness finding.
Most have a regression fixture under `tests/integration/soundness_regression_fixtures/`.
A ruling `Q<n>` is a decision about the language; `proof_frog/claude_docs/FROGLANG_REFERENCE.md` states the rule.

Keep one sentence per line: a change to one sentence then conflicts only with a change to the same sentence.

## Modules

### `proof_frog/proof_engine.py`

Proof verification (Z3 + SymPy).
On success, `HopResult` carries per-hop advantage bookkeeping (`justification`, `reduction`, `direction`) and the engine stores the synthesized `advantage_bound`, printed after the summary table.
`instantiate` is capture-avoiding: before substituting a root's parameters it renames any method parameter, typed local or `for` binder that shares a name with a root parameter, root field, namespace name or free name of an argument (fresh `__iN__`), renames a game field that collides with an argument name (and, with `rename_namespace_fields=True`, which `resolve_step_game` passes and the type checker does not, one named like any namespace / `let:` name, except a `Set` alias field; F-361: inside a game its own binding wins, so the field and the `let:` entry must stay apart; a renamed field's own and earlier initializers keep their references), and refuses (`InstantiationCaptureError`, reported as a type error) a scheme/primitive field that would capture an argument name unless it is the self-alias `Int lambda = lambda;`.
A step assumption names a field as written (`R(F, q).count`); `set_up_assumptions` maps it through `instantiated_field_names` so it follows that rename.
A field initializer is a store (F-356): `InstantiationTransformer` reads a field as its initializer (and `S.f` as a scheme field's initializer) only when `visitors.store_keeps_value_of_type` says the store keeps the value (the field's type holds no `ModInt`, or the initializer has the field's type; an `Int` never keeps a `ModInt` part, not even a literal the modulus represents as itself, since a read replaced by it would be `Int` arithmetic), judged with the initializer's type where it is declared (`_field_initializer_types`, before the arguments replace the parameters) against the field's instantiated type; otherwise a game field stays a field, and a scheme field is refused (`visitors.ConvertingFieldInitializerError`, a subclass of `visitors.InstantiationError` like `InstantiationCaptureError`, reported as a type error), because its methods would carry the field's name into the games they are inlined into.
A parameter receives its argument like a store too (F-374): `instantiate` takes each argument's type where it is written (`arg_types`: the engine passes the `let:` types via `ProofEngine._argument_types`, the type checker the types it sees; no list means unknown), and a parameter whose type, with the arguments and namespace substituted, holds a `ModInt` the argument's type does not match (or whose argument's type is unknown) is not substituted (`_converting_parameters`): a game or reduction parameter becomes a game field initialized with the argument, ahead of the game's own fields (renamed like a field when it collides with an argument or namespace name), and a scheme or primitive parameter is refused (`ConvertingParameterError`, a type error).
A parameter one of the root's methods writes is the root's own variable (F-383; `_written_parameters`: `reassigns_or_rebinds` after the binder renaming, so a write to a shadowing local or method parameter does not count): a game or reduction parameter is bound as a game field the same way, and a scheme that writes its parameter is refused (`WrittenParameterError`, a type error).
`InstantiationTransformer.transform_reduction` sets up a reduction like a game, so a reduction field its methods write stays a field (F-045's rule; Transformer dispatch is by exact class).
A field initializer runs once, before any method (F-384): `InstantiationTransformer` reads a field no method writes as its initializer only when `visitors.initializer_may_change` is false (the initializer makes no method call `obj.m(...)` and reads no field of `visitors.written_field_names`, which includes a written parameter's field); otherwise a game or reduction field stays a field holding the value it was given, and a scheme field is refused (`visitors.ChangingFieldInitializerError`, a type error); `_field_alias_value` (`S.f` from outside) applies the same rule.
After instantiating a step's game, or its reduction (resolved by the same method before it is composed), `resolve_step_game` applies `visitors.snapshot_starting_values`: each written field that some initializer reads gets a never-written field `P@start` holding its starting value, the initializers read that instead, and the fields reading only fixed values are then read as their initializers (`InstantiationTransformer({})` once more).
So no initializer reads a written field once the passes run, which decide a field's fate from the method bodies (Inline Single-Use Field dropped a written field read only by an initializer, leaving it dangling).
`resolve_step_game` also renames a challenger's fields to `challenger@<name>` in its fields' initializers and type lengths, not only in its methods, so a kept field's initializer does not read a reduction field of the same name.
A field initializer runs before `Initialize` and has no block to inline a call into, so `InlineTransformer` leaves field initializers alone (`transform_field`), and before inlining `resolve_step_game` runs each initializer that makes an inlinable call as an assignment at the start of `Initialize` (`run_call_initializers_in_initialize`, F-391): the field loses its initializer, a later initializer reading a moved field moves after it, a game without `Initialize` gets `Void Initialize()`, a clashing `Initialize` parameter is renamed, and a moved field named in a type is refused (`UnsupportedFieldInitializerError`).
A reduction resolved before it is composed (`composed_later=True`) keeps its initializers until the composed game moves them, after the challenger's; a challenger call there is refused when the challenger has an `Initialize` (`upto.challenger_call_in_field_initializer`, also in the type checker's placement rule).
`resolve_step_game` then inlines with `inline_calls`, one call per round for at most `_MAX_FIXED_POINT_ITERATIONS` (200) rounds, running `conditional_calls.make_conditional_calls_explicit` and `evaluation_order.order_calls_for_inlining` before each round (its `prepare` argument); a call left after that would be read as a call to an opaque method (always completes, changes no state), so `inline_calls` raises `InliningLimitError` instead, and `_prepare_hops` (or the induction rollover, both through `_resolve_hop_games`) reports the hop as failed with a message naming the cap (F-404).
Likewise, a game that comes out of inlining with a type naming a variable the game changes (`changing_type_name_counts`; the inliner's binding should prevent it) raises `ChangingTypeNameError` (F-420, fail-closed): `apply_pass` only refuses a pass output that adds such a name, and a pass that merely moves a declaration adds none.
Both errors subclass `UnresolvedGameError`, which `_resolve_hop_games` reports as a failed hop.
It reports the inliner's own refusals (`visitors.InliningError`, see the method inliner under `proof_frog/visitors.py`) the same way.
The canonicalization runners only warn at their cap: every pass preserves the game's meaning, so stopping early costs completeness only.

### `proof_frog/conditional_calls.py`

Calls evaluated only conditionally keep their condition (F-372).
`&&` and `||` on `Bool` short-circuit and an `else if` condition is evaluated only when the earlier ones are false, but the method inliner puts a callee's statements in front of the statement holding the call.
`make_conditional_calls_explicit`, run by `resolve_step_game` before each inlining step, rewrites a call in such a position whose inlined body has an effect (a draw `dependencies.may_not_complete` flags, a write to a name the callee does not declare, such as a challenger field or a `<-uniq` exclusion set, or a call with one): `return L && R;` -> `if (L) { return R; } return false;`, `return L || R;` -> `if (L) { return true; } return R;`, another `L && R` -> `Bool t = L; if (t) { t = R; }` in front of the statement (`if (!t)` for `||`; the temporary is named `obj.m@cond@<k>`, two `@` so it is never the name the inliner gives a callee's local `cond`), and an `else if` holding such a call moves into an `else` block.
Before the temporary form moves `L` and `R` in front of the statement, the parts of the statement written before the position that touch what `L` or `R` touch, or what a part bound after them touches, are bound (`evaluation_order`, F-397's rule).
While a reduction is resolved alone (`resolve_step_game(..., composed_with=challenger)`), the challenger's methods are known, not inlined: a challenger call with an effect counts as one, and footprints see the challenger's state.
The statements a rewrite produces are rewritten in turn before the inliner runs (the inliner takes one call between two rewriter runs), so nested positions (`a && (b || f(x))`) and the first condition of an `if` whose `else if` was split off are covered.
A position after a call the inliner takes in this pass waits until the inliner has taken that call, so effects keep their order; a `challenger` call counts only once the reduction is composed (while the reduction is resolved alone the inliner passes over it).
A call with no effect (draws from types, reads of state) is inlined as before.
An `||` whose operands' types are unknown (Boolean or concatenation) raises `UntypedConditionalCallError`.

### `proof_frog/evaluation_order.py`

The parts of a statement run in the order they are written (F-397, and F-372's second review).
The inliner puts a callee's statements in front of the statement holding the call and leaves the returned expression in place, and the conditional-call rewrite hoists `&&` operands, so moved code would run before parts written earlier (`challenger.Read() + challenger.Inc()` read the counter after `Inc`).
`order_calls_for_inlining`, run by `resolve_step_game` after the rewrite and before each inlining step, finds the call the inliner takes next in each statement (`first_inlinable_call`, the inliner's order: a call before its arguments) and binds each earlier part (`EvaluationOrder.locate`: earlier operands and arguments, a call's callee expression before its arguments when it is not a method name, as in `challenger.GetH()(x)`, an element write's indices before its value) whose `Footprint` (names read and written, through the callees' bodies minus their own variables; a `challenger` call with no known body reads and writes `@state:challenger`; primitive and `Function` calls touch nothing) conflicts with the moved code, or with a part bound after it, to a fresh `obj.m@prior@<k>` of its type in front of the statement (`EvaluationOrder.conflicting` examines the parts from last to first and grows the footprint by each piece it binds, since a bound piece moves ahead of the earlier parts left in place; the review of S36's retry built a false accept from binding `challenger.Copy()` ahead of an earlier `challenger.Bump()` whose write it reads): a variable read, a conflicting call whole, or a short-circuit operation holding one.
A part evaluated only conditionally that would need a call bound raises `UnorderedCallError`, as does a binding whose type is unknown; a conflict with an earlier `if` condition splits the `else if` instead.
A part with no conflict stays put, so no corpus canonical form changes.
`ProofEngine.resolve_reduction` resolves a step's reduction alone the way `prove` does (the step-detail display uses it).

### `proof_frog/advantage.py`

Advantage-bound synthesis: a pure fold over a verified proof's `hop_results` (or the proof AST via `synthesize_from_steps`) that composes the triangle-inequality sum of per-hop losses into a SymPy expression over opaque `Adv_i` symbols.
Equivalence hops contribute 0; assumption/lemma/upto hops contribute one term each (repeats collapse to `k * Adv^X(B)`, distinct reductions numbered `B1`, `B2`, ...).
Inductive proofs are reported as unsupported.
No transforms, no Z3.
**Tier 2 (helper-game bounds):** when a `by_assumption` hop's notion resolves to a helper `.game` file carrying a declared `advantage <= ...;` clause, `resolve_statistical` substitutes the clause's game parameters (from the assumption instantiation) and replaces the opaque term with the concrete statistical expression (set cardinalities `|S|` stay opaque positive symbols).
The clause's free variables include per-oracle query counts written `count_<Oracle>`; each is *derived* by statically counting how many times the composed reduction invokes that oracle (`_derive_oracle_count` / `_count_calls_in_statements`: `Initialize` bodies count once, other reduction methods count `count_<method>` times = the theorem game's own per-oracle query count; a numeric loop multiplies by its trip count `max(0, end - start)` (the end is exclusive), a generic loop by the collection's size, `if` branches sum as an upper bound, calls in `if` conditions and loop headers count once; a numeric loop bound naming anything but a reduction parameter nothing in the reduction writes or rebinds leaves the term symbolic, F-435).
So the synthesized bound is stated in the theorem game's query counts (e.g. `count_CTXT`, `count_Solve`), and Initialize-time sampling yields a constant.
An integer `calls <= N` cap pins the surviving counts to `N` (sound, since statistical bounds are monotone in the counts).
Genuine cryptographic assumptions carry no clause and stay symbolic.
**Lemma-bound inlining:** a verified lemma's own bound (`LemmaBound`, recorded by `prove` from the lemma's engine) replaces its opaque term at each lemma or upto hop (`expand_lemma`): the lemma's parameters map to the parent's expressions via the match computed when the lemma entry was checked (`LemmaBound.name_map`), each `count_<Oracle>` of the lemma's theorem game is re-derived through the parent hop's reduction (an event's `__reveal` counts once), and each lemma term is played by the composed reduction.
A bound mentioning a lemma-local parameter the parent cannot name stays opaque with a note.
`prove` prints the pre-inlining form when it differs, and a claimed `bound:` is verified if it bounds either form.
`AdvantageBound.substituted_expression()` gives the fully-inlined SymPy form (for Tier 3).
**Tier 3 (check a claimed bound):** a proof may declare a `bound:` clause (between `theorem:` and `games:`) stating the bound the author believes it establishes: numeric arithmetic over `advantage(<notion> compose <reduction>)` references (the reduction is named from the proof file's declared reductions; `advantage(<notion>)` with no `compose` is a directly-played hop), per-oracle counts `count_<Oracle>` of the theorem game, cardinalities, and `let:` params.
`check_claimed_bound` matches each `advantage(...)` reference to the synthesized term by exact `(notion, reduction)` identity (an unmatched reference becomes fresh nonnegative slack — safe), then decides `claimed - synthesized >= 0` over the nonnegativity region: SymPy for the easy cases, else Z3 over the reals (`_sympy_to_z3` / `_decide_nonnegative`; real region superset of the integer domain, so a `>= 0` proof there is sound; symbolic exponents / `unknown` / timeout => undecided, never verified).
Three-valued: `verified` (claim is a valid upper bound), `not_verified` (provably smaller — fails `prove` unless `--skip-bound`, witness shown), `undecided` (warns only).
The parser wraps the claim in `frog_ast.ClaimedBound` (kept opaque to the generic name-resolution/type-check walk via `Visitor.should_descend`, like `AdvantageClause`); `NameResolutionVisitor._check_claimed_bound` validates well-formedness (declared reduction composing the named notion, `count_` naming a real theorem oracle).

### `proof_frog/hop_cache.py`

`prove --cache` (or `PROOFFROG_HOP_CACHE=1`/`true`/`yes`/`on`; `--no-cache` overrides the variable) skips equivalence hops that this same engine verified in an earlier run, so re-running a proof after editing one reduction re-checks only the hops that changed.
It is off by default and the test suite always runs without it (`tests/conftest.py` drops the variable).
Cached hops print as `ok (cached)` / `cached`, and are always re-checked at `-v` and above.
The cache lives in `~/.cache/prooffrog` (`XDG_CACHE_HOME` respected; `PROOFFROG_CACHE_DIR` overrides) as one file of SHA-256 digests per engine fingerprint (files of the 8 most recent fingerprints are kept; a file over 50,000 entries is rewritten keeping its newest 25,000); it is a trusted input, so never enable it for CI or a release check.

Opt-in on-disk cache of verified equivalence hops.
`structural_digest(obj)` exposes the same encoding as a hex digest (Field Invariant Elimination keys its in-memory verdicts with it).
`HopCache.key` is a SHA-256 over a structural, type-tagged serialization of the two inlined games (in order), the hop's step assumptions, every `PipelineContext` field (except `sort_game_fn` and `near_misses`), and the engine fingerprint (bytes of every `proof_frog/**/*.py` plus the Python, Z3 and SymPy versions).
**Soundness rules:** the serialization is fail-closed (a value of an unknown type raises `Uncacheable`, the key is `None` and the hop is checked normally), only successes are stored, and nothing but digests is written.
A verdict is recorded only if it came from the fingerprinted code: pool workers return their own `engine_fingerprint()` (`EquivalenceResult.engine_fingerprint`, checked by `HopCache.add(verified_by=...)`), and `add` re-hashes the sources and stops recording for the rest of the run if they changed on disk mid-run.
The engine consults it in `_check_equivalent_cached` (sequential path and induction rollover) and `_prove_steps_parallel`; lemma sub-proofs share the parent's cache.
A new input to the equivalence check that does not travel through `PipelineContext` or the step assumptions MUST be added to the key; `tests/unit/engine/test_hop_cache.py` fails when a `PipelineContext` field is added without a matching key-sensitivity case.

### `proof_frog/upto.py`

Identical-until-bad pairs and event theorems (the syntactic half).
`identical_until_bad(pair, flag)` is the lockstep side-condition check: both games walked statement by statement under a path condition of call-free facts (Z3 over Booleans + uninterpreted atoms, deterministic `rlimit`; undecided = failure), return/assigned values and map indices compared by entailment, lvalues and everything else syntactically, arms the facts rule out pruned, both sides raising `flag = true;` at the same statement ends the block.
`check_flag_field` / `check_flag_discipline` (flag reset once at the top of Initialize, then only raised), `raised_only_in_initialize` (W5), `check_challenger_init_placement`.
`flag_game` / `strip` / `with_reveal` build the engine-internal flag games (a side or helper plus a `__reveal` oracle returning the flag or `false`).
`pretty_notion` decodes the synthetic event notion `P#event#bad[#init]`.

### `proof_frog/structural_rules.py`

Syntactic well-formedness rules that need names and scopes but no types; `name_resolution` runs `check_structural_rules` on every parsed file (the checked file and each import) and reports the first violation as a type error.
Walks each game, reduction, scheme and primitive with lexical scopes: a length, modulus or size in a type, the group of `GroupElem<G>` (F-390: Generator Power Field To Exponent and Offset Fusion rebuild `G.generator` from the field's type at each read), and the length of `0^n` / `1^n` may not name a variable that is assigned or drawn anywhere (a `<-uniq[S]` draw writes `S`); a local (typed assignment or draw, bare declaration, `for` binder) may not reuse a parameter name of its method, nor the name of a local still in scope (declared once per block, no inner block shadowing an enclosing local; sibling blocks and a declaration after the inner block ended are fine, and a local may shadow a field or game parameter; ruling of 2026-06-28); a scheme's method may not write a field of the scheme (assignment, draw, element write, `<-uniq[S]` insertion; F-031, ruling of 2026-06-28: a scheme field is read as its initializer and the scheme's methods are inlined into games, so a written field became a bare name of the calling game, dropped as dead or captured by a game field of the same name); a method whose return type is `Void` contains no `return` statement at any depth (ruling Q18, F-407: FrogLang has no bare `return;`, and the inliner dropped the early exit of `return T.Take(b);` when it replaced that statement by a callee body that does not end in a return); a bit-string length written as an integer literal, or as a constant expression of integer literals, is at least 1, in `BitString<k>` and in `0^k` / `1^k`, anywhere in the file (`let:` entries included; ruling Q17: `BitString<0>`, `BitString<1 - 1>` and `0^0` are refused, `BitString<lambda>` is not checked); and no identifier may have the form `__a<N>__` the alpha-renaming pass mints.
In a proof file the rules cover its own intermediate games and reductions.

### `proof_frog/visitors.py`

AST visitor/transformer base classes (`Visitor[U]`, `Transformer`, `BlockTransformer`) and core utility visitors/transformers (substitution, inlining, Z3/SymPy conversion, type maps).
**Proof `let:` types are the outer scope:** every merge of a game's type map with the proof's `let:` types goes through `with_proof_let_types(game_map, lets)`, so a name the game declares keeps the game's type and a `let:` type fills in only undeclared names (`build_game_type_map`, `build_method_type_map`, the residual Z3 check, ApplyAssumptions; F-361).
Never write `game_map + proof_let_types` (`NameTypeMap.__add__` lets its right operand win).
**Capture-aware renaming:** `frog_ast.Variable` is declared `class Variable(Expression, Type)`, so one node class models both a value reference and a user-defined *type* name (a `let:`-bound `Set`, a `Set Key = ...` alias).
A `SubstitutionTransformer` keyed on a bare `Variable(name)` therefore rewrites type positions too, which silently retypes a game.
When the intent is to rename a **value** (a field, a local), use `rename_value_references(node, {old: new})` instead — it consults `TYPE_SLOTS` / `EXPRESSION_ESCAPE_SLOTS` so type positions are skipped while length/size arguments (`BitString<n>`) stay renameable — and guard the minted names with `type_position_names(game)` so a canonical name can never fuse with an in-scope type name.
`rename_value_references` matches on the name alone and sees no binders, so inside a method a rename must also respect scope: the field rename of Standardize Field Names and Field Lex-Min By RHS (`standardization._apply_field_rename`) walks each method with `_ScopedFieldRenamer`, leaving a reference that a method parameter or local binder of the same name covers, and declining the whole rename (near miss) when a renamed field reference would be covered by a binder of its new name (F-326).
A minted name must also be free (F-398): the field rename declines (near miss) when a target `fieldN` is a game parameter, a field it keeps, or a name the game reads where nothing binds it (after instantiation, a proof `let:` entry the game reads), anywhere in the game; Standardize Parameters (`_ParameterStandardizer._rename_method`) declines a method (near miss) when a target `argN` is a body binder (bare declarations included), a field, or any other name the method mentions besides its parameters.
Simplify Ifs compares two branches after `alpha_rename.rename_block_binders` renames each one's binders (typed locals, bare declarations, `for` binders, any depth) by position-sensitive scope to `__alpha_<k>__` names neither branch mentions, so a read of an outer name keeps its name (F-130).
**Method inliner (`InlineTransformer`):** a callee parameter is bound by substituting the argument expression, except an argument that contains a call (`substitutable_argument` is false: it may draw, change a challenger's state or not complete, so it must run exactly once, F-371), a parameter the callee writes (`reassigns_or_rebinds`: an assignment, draw or element write to it, a `<-uniq` insertion into it, or a rebinding; arguments are passed by value, so the write must not reach the caller's variable, F-373), a parameter whose type contains a `ModInt` (`type_contains_mod_int`), and a parameter that a type of the callee's body reads (`type_position_names`: a modulus, length or size) when its argument reads a name the game writes or rebinds: in the node being transformed (or the `written_scope` given, which `apply_reduction` sets to the composed game when it inlines `challenger.Initialize` into the reduction's Initialize alone) or in the body of any method the inliner inlines, since a reduction's `challenger.Inc()` writes the challenger's field only once it is inlined (F-420: a type is read when its declaration runs, so `ModInt<k> v;` inlined as `ModInt<c> v;` with `c` written later let Topological Sorting move the write in front of the store `v = a;` and Merge Bare Declaration merge the declaration after it), which are bound by a typed declaration `T obj.method@param<i> = arg;` before the body (a call to an empty body is replaced by these bindings, F-403); likewise each `return e;` of a callee whose return type contains a `ModInt` becomes `T obj.method@return<i>_<k> = e; return ...;`, so an `Int` passed or returned there keeps its reduction mod `q` (F-356).
Before the arguments go in, every binder of the callee's body (typed locals, bare declarations, `for` binders, any depth) is renamed by scope (`alpha_rename.rename_block_binders_by_name`) to `obj.method@<name><i>`, and every name the inliner mints (locals, `@param`, `@return`) goes through `fresh_name` against `mentioned_names` of the node being transformed and of the callee, so a local never captures a name an argument reads, and a call in a block nested inside an earlier inlined body, at the same statement index, does not reuse that body's names (F-405).
The pipeline forwards such a binding when it keeps its value
Each `return e;` of the callee becomes the caller's statement with the call replaced by `e`, so every `return` must end a path through the callee's body: `_returns_at_path_ends` first moves the statements after an `if` holding a `return` into each of its branches (adding an `else`), at every depth, and drops the statements after a `return`; a `return` left nested elsewhere returned from the caller (F-436).
A `return` inside a loop cannot end a path, so it stays only where the caller's statement is `return <the call>;`: each `return e;` of the callee, wherever it sits, is then that statement with the call replaced by `e` (the lazy random-oracle games' map scans are inlined this way).
The inliner raises `InliningError` (the hop fails) for a `return` inside a loop anywhere else, for a callee that returns a value but has a path that does not end in a `return` (the caller's statement was dropped on that path, F-410; ruling Q19 makes that a type error), and when the copies of the statements after a callee's partially returning `if`s would exceed `_MAX_COPIED_STATEMENTS`.
When the callee's body ends in an `if`, the caller's statement is copied into each leaf; a typed call-site statement (an assignment or a draw, `T v <- T \ call(...);`) declares its variable once before the `if` and is copied untyped (a typed draw copied with its type declared `v` only inside the branches, F-437).

### Visitor dispatch (`proof_frog/visitors.py`)

`Visitor` caches visit and leave methods per visitor class.
`_CHILD_FIELDS` lists structural children for built-in AST classes; custom node classes use a dynamic walk.
Keep the map current when adding AST fields.
**A field missing from the map is silently skipped by every visitor and transformer** (no error, the subtree is just never visited or rewritten), so an attribute added to a `frog_ast` class must go either into its `_CHILD_FIELDS` entry, at its constructor-assignment position (entry order is traversal order), or, if it never holds an AST node, into the scalar allowlist in `tests/unit/visitors/test_dispatch_fields.py`.
The completeness tests there guard this: `test_child_fields_match_constructor_attributes` reads every `frog_ast` constructor and fails on an unaccounted or misordered attribute, and `test_parsed_corpus_holds_nodes_only_in_mapped_fields` checks parsed example files for a node held outside the mapped fields.
**Dispatch asymmetry:** `Visitor` dispatch falls back through the node class's AST base classes (`visit_game` fires on a `Reduction` unless `visit_reduction` exists) before the generic `visit_ast_node` / `leave_ast_node` hook, whereas `Transformer` dispatch is exact-name (`transform_game` does not fire on a `Reduction`; the only fallback is `transform_ast_node`).
The dispatch caches are unbounded and keyed by class, so visitor and transformer classes must be defined at module level, never inside a function (also tested).

### `proof_frog/transforms/`

Modular canonicalization pipeline; each file defines `TransformPass` subclasses in a specific domain (algebraic, sampling, control flow, inlining, symbolic, types, tuples, structural, standardization, assumptions, alpha-rename).
`AlphaRename` runs first in `CORE_PIPELINE` and gives every local binder a fresh, game-wide unique `__aN__` name; it tracks already-claimed `__aN__` names across a pass so a duplicate `__aN__` binder copied across branches (for example by `If-Split Branch Assignment`) receives a fresh name on the next iteration instead of surviving as a name collision.
`pipelines.py` assembles passes into `CORE_PIPELINE` (fixed-point canonicalization) and `STANDARDIZATION_PIPELINE` (post-canonicalization normalization).
`_base.py` provides `TransformPass`, `PipelineContext`, and the `run_pipeline()`/`run_standardization()` runners.
Every runner applies a pass through `apply_pass`, which refuses (keeps the input, near miss naming the pass) an output that names a changing variable in more type positions than its input (`changing_type_name_counts`; F-420): a type must name only values that stay fixed, since the passes compare types by their text and read a store into a declared variable as reading nothing of its type.
`run_pipeline` does not re-apply a pass to a game object it already left unchanged (as long as `ctx.pinned_fields`, the only context state that changes during a run, is also unchanged), and it keeps the input object when a pass returns an equal copy; a pass must therefore be a function of the game and `ctx` alone.
A name a pass adds to a game (a new field or local) comes from `fresh_name(base, game_names(game))`: `game_names` is every parameter, field, bound name (`bound_names`, bare declarations included) and referenced name of the game, and `fresh_name` returns `base` or, on a clash, `base@fresh<k>`.
Split Product Sample (`v@i`), Generator Power Field To Exponent (`P@exp`), Offset Fusion (`P@fused`, `P@exp`, and `D@next<k>`, whose counter skips taken names), Field Invariant Elimination (`a@entry`) and Expand Tuple / Split Bare Tuple Declarations (`v@i` for a product field's or local's components; the method's own names when the transformer runs on a method alone) use it (F-369, F-370(b), F-396); a new pass that mints names must too.
Expand Tuple rewrites a block's statements in order and resolves `v[i]` to the innermost split `v` in scope, so a read before a local's declaration still reads the outer variable; a declaration of `v` that is not split (a typed local, a bare declaration, a method parameter, a `for` binder) hides an outer split `v` for the rest of its scope (F-399).
It rewrites the fields in declaration order too, so a later field's type and initializer read the components of a field split before it, and it does not split a field that its own or an earlier field's initializer reads, or whose initializer is not a tuple literal (F-399).
A local of an optional tuple type initialized with a tuple literal (`[A, B]? t = [a, b];`) holds a tuple, never `None`, and splits like a `[A, B]` local when the rest of its block writes and re-declares it nowhere and reads it only as `t[i]` at a constant index (no `None` test, no whole use; `_can_expand_optional_local`, near miss otherwise; attack-proof prerequisite G5).

### `proof_frog/transforms/symbolic.py`

Symbolic Computation (SymPy folding of Int arithmetic).
A SymPy value goes back into FrogLang only through `sympy_to_expression` / `froglang_text`, which print a power as `(b ^ e)` (SymPy's `str` writes `k**2`, which crashed the parse, F-392) and return None for a value with no Int text (a power whose exponent is not an integer >= 0, a fraction, a float); the length computations of the type checker and the sample passes pass `fractions=True` to keep printing a rational coefficient as a division, as before.
The pass folds `^` only with an exponent that is an integer >= 0, since SymPy's power laws (`k^a * k^b == k^(a + b)`, `k^-1 == 1/k`) need not hold for Int; `FrogToSympyVisitor` and `semantic_analysis.get_sympy_expression` read back such a power.
An operand with no SymPy value (anything but a literal or a proof `let:` Int parameter) blocks folding, with one exception: `e + 0` and `0 + e` become `e` when `e` is an `Int` by the declared types (`_fold_add_zero`: the game's fields, the method's `build_method_type_map`, the `let:` types underneath, `visitors.expression_type`); a `ModInt` operand keeps the `+ 0` (the literal is an `Int`, F-357), as do a `BitString` (`+` is XOR), an untyped one and one reading a name in `redeclared_names`, each with a near miss.

### `proof_frog/transforms/_coercion.py`

Stores that change the stored value (F-356).
The type checker accepts an `Int` wherever a `ModInt<q>` is expected and the stored value is the `Int` reduced mod `q`, so after `ModInt<q> x = b;` (`b : Int`) the variable does not hold `b`.
`coercing_store_names(game, ...)` returns every name some store in the game writes this way (typed declaration, plain assignment, element write, tuple/set literal into a `ModInt` part, field initializer), using method-scoped types and `visitors.expression_type`; an unknown value type counts as converting.
The per-store type rule (`visitors.store_keeps_value_of_type` / `store_may_change_value`) lives in `visitors.py` because instantiation applies it to field initializers too; `store_keeps_value` here applies the same rule: an integer literal is an `Int`, even one the slot's modulus represents as itself (`ModInt<2> x = 1;` read as `1` would turn `x + x == x - x` into `Int` arithmetic, F-375).
Every pass that forwards a stored value (substitutes the RHS for reads, replaces the RHS by the variable, or uses `x == rhs` as a fact) declines for these names with a near miss via `note_coercing_store`: RedundantCopy, InlineSingleUseVariable, InlineMultiUsePureExpression, IfSplitBranchAssignment, InlineLocalTupleLiteral, ForwardExpressionAlias, HoistFieldPureAlias, RedundantFieldCopy (unless the field has the local's exact type), InlineSingleUseField, CrossMethodFieldAlias and HoistDeterministicCallToInitialize (via `_build_local_stable_alias_map`), IfConditionAliasSubstitution, FoldEquivalentReturnBranch, InjectiveEqualitySimplify, ChallengeExclusionRFToUniform (`_build_local_assignments`) and RemoveUnreachable (no path fact).
SimplifyReturn still forwards into a `return`, which converts to the method's return type again.
A new pass that forwards stored values must consult the same set, and also `_base.type_snapshot_names(game)` (F-420): a local bound by `T v = e;` that a type names, whose `e` reads a name the game changes (`_base.changing_names`: written other than by its declaration, or bound twice in one method), is the inliner's snapshot of a modulus or length and is not forwarded (Remove Redundant Copies, Inline Single-Use Variables and Inline Multi-Use Pure Expressions decline it with a near miss via `note_type_snapshot`).

### `proof_frog/transforms/state_relations.py`

Passes that use relations between a game's fields across oracle calls: `FieldInvariantElimination` (removes a field `a` once `a == E` over other fields is *proved* to hold after Initialize and to be preserved by every oracle; the only `E` tried is `a`'s value at the end of an Initialize with one path, over the fields holding its drawn values; the proof symbolically executes each method path by path, with Boolean path facts pruning impossible paths, and compares exit values with `_algebra` normal forms), `GeneratorPowerFieldToExponent` (a group field set to / multiplied by generator powers becomes its exponent), `OffsetFusion` (a fixed `g^e` plus an evolving offset `D` become one evolving secret; kept only if the result drops `D`, i.e. random self-reducibility), `ForwardLiteralFieldWrite` (after `f = c;`, reads of `f` become `c`; for a `ModInt` field only `0`, and only in a statement whose every read of `f` is an operand of `+`, or the right operand of `-`, next to a `ModInt` operand that reads neither `f` nor a name bound twice, since the literal is an `Int` and `D ^ n` or `D + D` would become `Int` arithmetic, F-379).
The verdicts of `_preserves` are memoized on `hop_cache.structural_digest` of the game, the candidate and `_context_fingerprint(ctx)`, never on printed text, which two different games can share (F-370(d)).
The executor treats a store into a type with a `ModInt` part (a tuple included) as changing the value unless `visitors.store_may_change_value` says otherwise, and these passes decline a method (FIE) or a write (GPFE, Offset Fusion) that reads a name the method binds more than once, since they type names with `build_method_type_map` (F-370(g), (j)).
A pass that removes a field keeps it (near miss) when the new game would still name it with nothing in scope to bind it: in another field's type or initializer, a signature, or a type, sampled-from set or literal length outside the locals the pass declares (`_unbound_reference`, F-359/F-360).
`_map_expression` rebuilds a bit-string literal's length (and a group's generator and order) like any subexpression, so the executor reads `1^c` at the current value of `c`.

### `proof_frog/transforms/_algebra.py`

Exact normal forms (ModInt/Int polynomials over atoms via SymPy, group-element products `base^exponent` with exponents folded only for Int or `ModInt<G.order>`), used as a pointwise-equality decision procedure (`Normalizer.equal`, sound but incomplete) and to rebuild a canonical expression (`canonical`) for rewrites that only fire when the result is strictly smaller (`ModIntCancellation`, `CancelThroughLocal`, `ExpressAfterUpdate`).
A `ModInt<q>` value `canonical` rebuilds keeps its type and puts no integer literal next to a `ModInt` operand of `+`, `-` or `*` (FrogLang refuses `u + 1` and `2 * u` for a `ModInt` `u`; an exponent stays an `Int`, and `rebuild_poly`, used for exponents and an update's delta, writes integer coefficients): a coefficient `k <= 4` is `k` copies of the term added up (`u + u` for `2 * u`), and a polynomial with a constant term or a larger coefficient has no such rebuild (F-370(h)), nor has one whose value is a nonzero constant (an integer literal is an `Int`, and `2` is not `2 mod q`; F-357), so `canonical` keeps such an expression as written and records it in `Normalizer.kept_constants`, which those three passes report as a near miss.
A value equal to `0` is rebuilt as `0` (`0 mod q` is `0`) except where an `Int` operand changes the operation: `canonical(expr, position)` keeps it as written too when `position` is given, which `_canonical_children` does for the base of `^` and both operands of `/` (`int_sensitive_operands`; `0 ^ 0` is the `Int` 1, `0 / 0` an `Int` division; F-378).
`ModIntCancellation` rewrites operands one at a time, so it also marks the operand of a unary minus, and of `+`, `-`, `*`, in such a position, and an operand next to an `Int` literal, and leaves a zero it keeps whole.
Atoms (calls included) are compared structurally, so callers must ensure calls are deterministic before asking.
Its callers type names with the method's last-write-wins type map, so they and the other statement-moving algebra passes (`BlockedLocalAbsorption`, `UniformModIntRepeatedMask`) decline a rewrite that reads or binds a name the method binds more than once or that shadows a field or game parameter (`_definedness.redeclared_names`, near miss via `note_redeclared_name`; F-370), and `BlockedLocalAbsorption` rebuilds the type map after each absorption, which may re-declare the local with a new type (F-358).

### `proof_frog/mcp_server.py`

MCP server for tool-based proof interaction.
Works with mcp 1.x (`FastMCP`) and 2.x (`MCPServer`).
Register tools with `@_tool`, not `@mcp.tool()`: it runs one tool call at a time (2.x runs sync tools on worker threads, and the engine and output capture are not thread-safe) and re-raises any exception as a `ToolError`, whose message 2.x passes to the client (it hides other exceptions' messages)

### `proof_frog/web/`

Vanilla ES module web client.
The toolbar exposes file actions, an Insert ▾ dropdown listing wizards applicable to the active file, Parse / Type Check / Run Proof, and engine introspection actions (Describe, Inlined Game).
`wizard.js` registers all wizards in `wizardConfig` and provides modal HTML helpers; modal HTML lives in `index.html`; `insertion.js` has line-scanning helpers for client-side structural insertion points

### `proof_frog/lsp/`

Language Server Protocol implementation (`lsp` command)

  - `server.py` — pygls-based LSP server, feature registration, event handlers
  - `document_state.py` — per-document state tracking (AST, source, parse errors)
  - `diagnostics.py` — parse and semantic analysis error reporting
  - `navigation.py` — go-to-definition, hover, import resolution
  - `completion.py` — completion items, let-binding resolution, signature help
  - `symbols.py` — document symbol provider (Outline panel)
  - `rename.py` — rename support (F2) for local symbols
  - `folding.py` — folding ranges for code blocks and comment groups
  - `proof_features.py` — proof verification, code lens, proof hops tree view

### Lemma entries (`advantage.lemma_instantiation`)

A proof may reference other proof files as **lemmas** via a `lemma:` section between `assume:` and `theorem:`.
Each lemma entry has the form `SecurityProperty(params) by 'path/to/proof.proof';` (or `event bad of Pair(params) by '...';` for an event lemma).
The engine verifies each lemma proof, checks that the lemma file proves the entry (same kind, game file, flag and arity, and the entry's arguments an instance of the lemma theorem's: matched through the lemma's `let:` instantiations, its abstract parameters binding consistently, with matched primitives/schemes resolving to the same files; an abstract constant (`J c;`, `Int n;`) must stand for a parent `let:` constant whose declared type matches its own under the binding, or for an integer expression when it is an `Int` (F-419), and an abstract `Set` may not stand for an optional type, read through the parent's aliases (F-417); `advantage.lemma_instantiation`), and adds the lemma's theorem to the available assumptions.
A lemma file may not rely on a query cap (`calls <= N`).
The lemma's own assumptions are not required in the parent's `assume:` block; with lemma-bound inlining their terms appear in the parent's bound.
Use `--skip-lemmas` on the CLI to bypass lemma verification (and these checks).

## Language rules and where the engine enforces them

The rules themselves are in `proof_frog/claude_docs/FROGLANG_REFERENCE.md`; this section adds the checker or engine code that enforces each one.

The essentials for writing correct FrogLang:

**Types:**
- `Int`, `Bool`, `Void` — primitive types
- `BitString<n>` — bit strings of length `n` (cardinality `2^n`)
- `ModInt<q>` — integers mod `q` with modular arithmetic.
  An `Int` is accepted wherever a `ModInt<q>` is expected (store, argument, return) and is reduced mod `q`; the engine keeps such a conversion as a typed variable rather than reading the variable as the `Int` (`transforms/_coercion.py`)
- `Array<T, n>` — fixed-size arrays indexed `0` to `n-1`
- `Map<K, V>` — finite partial functions (initially empty; looking up an absent key returns an unspecified value)
- `Set<T>` — finite sets (initially empty)
- `Function<D, R>` — deterministic function from D to R; when sampled (`<-`), produces a random function (consistent on repeated inputs, independent across distinct inputs)
- `T?` — optional type (value of `T` or `None`; initially `None`).
  A value of an abstract set is never `None`, so a `Set` parameter may not be instantiated with an optional type, directly or through a `let:` or member alias (`CheckTypeVisitor._check_set_argument_not_optional`; F-417, ruling of 2026-11-21).
  `None` is a value, not a type: it is refused as a `Set` argument and as a `Set` alias value (F-421), and a type requirement (`requires A subsets B` / `A == B`) may not involve an optional type, at any depth (`Set<BitString<8>?>` included; `CheckTypeVisitor._optional_requirement_side`; F-422), since a requirement pair makes its types compatible both ways.
  More generally a name that denotes a value is not a type (F-423, the principle of ruling Q20 beyond draws): with `BitString<8>? c`, `c y` and `Set K = c;` read `c` as its type `BitString<8>?` while the engine read `c` as an abstract never-`None` type, so a value name is refused as a declared type (parameter, field, local, return, `for` binder, draw), as a `Set` alias value, as a `Set` argument and as a side of a type requirement unless it is an `Int` (`requires G.lambda == lambda;` relates lengths).
  A name declared with the bare kind `Set`, a member alias `E.Key` and a primitive, scheme or game name are types; a value inside a length, modulus or group stays an expression (`VariableTypeVisitor.names_a_value`, which records the names each scope frame declares as types, since the name map records a value `K d;` and an alias `Set D = K;` alike; `CheckTypeVisitor._refuse_value_as_type`)
- **No undefined values:** a variable declared without a value holds its type's default (empty `Map`/`Set`, `None` for `T?`, otherwise one fixed unspecified value), and a partial operation (absent map key, array index out of range, division by zero) returns an unspecified value.
  Evaluation never fails, so dropping or moving a read is sound; never assume anything about an unspecified value beyond its being the same each time.
  Full rule: `FROGLANG_REFERENCE.md` section 6.9
- `[T1, T2, ..., Tn]` — tuples; access by constant index `t[0]`, `t[1]`

**Operators (key gotchas):**
- `+` on `BitString<n>` is **XOR**, not addition
- `||` is overloaded: logical OR on `Bool`, concatenation on `BitString`
- `^` is right-associative exponentiation
- `|x|` — cardinality/length (sets, maps, bitstrings, arrays)
- Set operations: `in`, `subsets`, `union`, `\` (difference)
- Bitstring slicing: `a[i : j]` yields `BitString<j - i>`

**Sampling:**
- `Type x <- Type;` — uniform random sample (e.g., `BitString<n> r <- BitString<n>;`)
- `Type x <-uniq[S] Type;` — sample uniformly from `Type \ S` (rejection sampling)
- `M[k] <- Type;` — sample into a map entry
- `Function<D, R> H <- Function<D, R>;` — sample a random function (ROM)
- A sampling domain must be finite: `Bool`, `BitString<n>`, `ModInt<q>`, `Set` members etc. are samplable, but `Int` (unbounded) and optional types `T?` (no weight for `None`) are rejected on both sampling forms, as components of a drawn product or array, and as the range of a drawn `Function<D, R>` (a sampled `let:` entry included; ruling Q10(b); the domain is not drawn from).
  A whole map is never drawn (ruling Q16): a draw whose type is or contains a `Map<K, V>` (directly, through an alias, as a product or array component or as a drawn `Function`'s range) is a type error; use `Function<K, V>` or element draws `M[k] <- V;`.
  A draw's domain is a type, not a value (ruling Q20): `x <- S;` for a name declared `Set<T>` or `Map<K, V>` (field, local, parameter, `let:` entry, a member declared so, `M.keys` / `H.domain`) is a type error in both forms (`CheckTypeVisitor._check_domain_is_a_type`; `InstantiableType.set_aliases` tells a `Set Key = ...;` member, a type, from a value field); a bare `Set` name (`Set K` parameter, `Set Key = ...;`, `E.Key`, `let:` `Set K;`) is a type

**Calls and assignment targets:** a game or reduction may not call its own methods or any game's (only primitive/scheme methods, plus `challenger.` in a reduction; `this.` is scheme-only), nor read a field through a game's name (`G.c` inside `Game G`; the engine read it as a fixed value, F-426), and the target of `=` / `<-` / `<-uniq` is a variable or an element `a[i]` / `M[k]`, never a member access such as `M.keys` or `E.lambda`.
The type checker rejects all three.

**Non-determinism default:** Scheme method calls (e.g., `F.evaluate(k, x)`) are **non-deterministic by default** — each invocation may return a different result even with the same arguments.

**Function<D, R> in proofs:** In a proof's `let:` block, `Function<D, R> H;` declares a known deterministic function (standard model — the adversary can compute it).
`Function<D, R> H <- Function<D, R>;` samples a random function (ROM).
The engine treats `Function` calls as deterministic (same input → same output) and only applies random-function simplifications to sampled Functions that the game never writes again (one `H <- Function<...>;` in Initialize, or a sampled `let:`) and only ever calls directly: a copy `K = H`, passing or returning `H`, or any later assignment or re-sample of `H` blocks them, and so does a primitive instantiation in `let:` that receives a sampled `let:` `H` (`HLeak L = HLeak(m, H);`, directly or through other entries; `ProofEngine.primitive_held_functions`, `PipelineContext.primitive_held_functions`), since the primitive's opaque methods may query `H` where no call shows it (F-387; a scheme's methods are inlined, so their queries are visible calls).
A `let:` value is a constant (ruling Q13, 2026-11-15): any expression that makes no non-deterministic call, read as that expression wherever it is used; an entry whose value makes a non-deterministic call is ill-formed.
So a `let:` entry whose value calls a `let:` function rather than instantiating a primitive or scheme (`BitString<n> c = H(0b0);`) is a value, read as that call at every use (F-389; set-up used to look `H` up as a definition and crash).
The type checker refuses, naming the entry, a value that makes a non-deterministic call anywhere in it (`c = R.Draw()`, `c = H(R.Draw()) + 0^m`; F-395), since each use would draw again: `proof_engine.nondeterministic_let_values` judges calls with `has_nondeterministic_call` and the `let:` types, so a scheme method call counts as non-deterministic.
Proof set-up (`ProofEngine.set_up_proof_context`, shared by `prove`, the step-inspection commands `step-detail` / `inlined-game` / `canonicalization-trace` / `step-after-transform` with their web and MCP versions, and `export-latex`) refuses the same entries before it binds any, for a caller that skips the type checker (`UnsupportedLetEntryError`; `prove` reports a failed proof, the other commands an error; F-400).

**Advantage clause (helper games):** A `.game` file may declare its statistical distinguishing bound with an optional `advantage <= <expr>;` clause between the two games and `export as`.
The bound is numeric arithmetic (`+ - * / ^`, `|S|` cardinality, literals) over the games' shared parameters and per-oracle query counts written `count_<Oracle>` (e.g. `count_Samp`), where `<Oracle>` names a (non-Initialize) method of the games; the semantic checker enforces well-formedness only (it is a *declared* unconditional fact, trusted like the helper game itself).
Genuine cryptographic assumptions get no clause.
Consumed by `advantage.py` (Tier 2), which derives each `count_<Oracle>` from how the composed reduction drives that oracle, yielding a bound in the theorem game's own query counts.

**Claimed bound (proofs):** A `.proof` file may declare a `bound:` clause between `theorem:` and `games:` stating the advantage bound the author believes the proof establishes.
It is numeric arithmetic over three kinds of atom: `advantage(<notion> compose <reduction>)` referencing an assumed/lemma security game against a reduction *named from the proof file* (or `advantage(<notion>)` for a directly-played hop), per-oracle counts `count_<Oracle>` of the theorem game, cardinalities `|Type|`, and `let:` parameters — the same vocabulary the synthesized `Advantage bound:` line prints in.
The reduction is normally written as a **bare name** (`advantage(PRGSec(G) compose R_PRG_L)`) — matched to the synthesized term by reduction name — but its full argument list is also accepted (`R_PRG_L(KEM_PQ, NG, G, H, L, hybrid)`) and matched exactly.
Multi-line clauses (one `+ ...` term per line) are fine (whitespace-insensitive).
After a proof verifies, the engine checks `claimed >= synthesized` symbolically (Tier 3, `advantage.check_claimed_bound`) and reports `verified` / `NOT verified` / `undecided`; a `NOT verified` claim fails `prove` unless `--skip-bound` is passed. "verified" means the claim is a valid (possibly loose) upper bound on what the proof establishes, not an independent security proof.
The LaTeX exporter (`export-latex`) renders the claimed bound in the theorem statement's concrete-security inequality when a `bound:` clause is present (`advantage(...)` -> `\Adv{notion}{reduction}`, `count_<Oracle>` -> `q_{Oracle}`, `/` -> `\frac`), falling back to the synthesized bound otherwise (`proof_renderer._render_claimed_bound`).

**Event theorems and identical-until-bad hops:** A pair file whose games both declare `Bool bad` and agree until `bad = true;` (checked by `upto.identical_until_bad`, in both `check` and `prove`) can be hopped over with a side flip when `event bad of P(a)` is in scope, via `lemma: event bad of P(a) by '...';` or `assume: event bad of P(a);` (assuming `P(a)` directly as well is an error).
The hop is `upto` in the summary table and charges `Pr[bad of P(a)](B)`; an assumed event with an `advantage <= e;` clause on the pair substitutes `e` (read as a bound on Pr[bad]).
A proof with `theorem: event bad of P(a);` starts from a side of the pair (which appears nowhere else); every reduction and intermediate game declares `Bool bad` (the engine appends a `__reveal` oracle to each and so checks the flag hop by hop), and the engine appends a final `flag unreachable` hop (the last game with `__reveal` returning false).
`event bad of P(a) at Initialize` is for a flag raised only in an argument-free Initialize: the chain plays a stripped game with Initialize alone, and helpers define only Initialize.
`ProofEngine._event_chain` rewrites the chain; `_is_by_upto` infers the hop.
Any proof: a reduction calls `challenger.Initialize` at most once and only from its Initialize, and a lemma file must prove the notion its entry names.
A claimed `bound:` names the term `advantage(event bad of P(a) compose R)`.
Full reference: `proof_frog/claude_docs/FROGLANG_REFERENCE.md` section 8.8.

**Method annotations:** Primitive method declarations support `deterministic` and `injective` modifiers (e.g., `deterministic injective BitString<n> Encode(GroupElem g);`).
`deterministic` tells the engine the method always returns the same output for the same inputs (enabling expression aliasing, field hoisting, tuple folding through function calls, same-method call deduplication via `DeduplicateDeterministicCalls`, and cross-method field alias propagation via `CrossMethodFieldAlias`).
`injective` tells the engine the method maps distinct inputs to distinct outputs (enabling the `ChallengeExclusionRFToUniform` transform to see through encoding wrappers).
Methods without these annotations are treated conservatively.
When a scheme extends a primitive, the typechecker requires the scheme's implementation of each method to declare exactly the same `deterministic`/`injective` modifiers (and the same return/parameter types, with `T?` not accepted in place of `T`) as the primitive.

## What the engine considers semantics-preserving

`proof_frog/claude_docs/TRANSFORMS.md` lists every pass; this catalog adds the conditions and the engine details.

- XOR/ModInt with uniform: `u <- BitString<n>; return u + m;` ≡ `u <- BitString<n>; return u;` (when `u` used once)
- XOR cancellation: `x + x` → `0^n`; XOR identity: `x + 0^n` → `x`
- Sample merge: independent `BitString<n>` and `BitString<m>` used only via concatenation → single `BitString<n+m>`
- Sample split: `BitString<n>` accessed only via non-overlapping slices → independent samples per slice
- Random function on distinct inputs (via `<-uniq` sampling) → independent uniform samples
- Random function on fresh `<-uniq[S]` input used only in that call → independent uniform sample, when no other query can be on that input: every other call of the function is on a point drawn by `<-uniq[S]` earlier in its method (not written since), or (`S` a never-reset field) inserted into `S` in Initialize before the draw.
  For a sampled `let:` function, the pass also checks the field initializers of the game it is given: a call there is a query that nothing records, and a copy of the function there is an escape.
  `S` may be `RF.domain`, which holds only the points `<-uniq[RF.domain]` has drawn, not the points RF is merely queried on, so an oracle `Hash(x) { return RF(x); }` blocks the rewrite (`FreshInputRFToUniform`)
- Dead code elimination, constant folding, single-use variable inlining, branch elimination, tuple index folding.
  A draw whose domain may be empty (`x <- T \ E;` or `x <-uniq[E] T;` unless `E` is a set literal smaller than `T`, or a draw from a runtime set value) is never dead and is never moved across a `return`: when the domain is empty the draw does not complete, which the adversary observes (`dependencies.is_possibly_empty_draw` / `may_not_complete`, consulted by the dependency graph, TopologicalSort, RemoveUnnecessaryFields and SinkUniformSample).
  Draws from types stay freely droppable and movable
- An `if` whose branches are all empty, when its conditions make no call other than a call of a `deterministic` primitive method, and index no map/array (`RemoveEmptyIf`)
- A last branch that repeats what follows its `if`: in `if (c1) {B1} ... else if (ck) {Bk} T` with no else, where every run of Bk returns and Bk is T up to the names of their locals, Bk goes (the whole `if` when it is the only branch), when `ck` makes no call other than of a `deterministic` primitive method and indexes no map/array (`SimplifyIf`, `SimplifyIfTailTransformer`).
  A run that reaches the test of `ck` continues with the same code either way, and an earlier branch that falls through to T was not taken on that run; the test of `ck` is no longer evaluated, hence the condition on it (a near miss otherwise)
- A flag raise after a known-false flag: `x = false; S; if (C) { x = true; }` → `x = false; S; x = C;` when S does not mention `x` (`FlagSetToAssignment`)
- A guarded `return true`: `if (C) { S; return true; } return false;` → `if (C) { S; } return C;` when C makes no call and S writes and rebinds no variable C reads (`GuardedTrueReturnToCondition`)
- A test the earlier returns decide: `if (C) { return X; } if (!C) { S } ...` → `if (C) { return X; } S ...` when the path facts imply the second condition and it makes no call (`RemoveUnreachable`, F-413; a write between the tests blocks it).
  Before, the second test stayed and the method appeared to run off its end
- Relations between fields: a field proven equal to an expression of other fields after Initialize and after every oracle (`FieldInvariantElimination`, e.g. `pk == g^sk` kept by every key update) is removed; a group field maintained by generator powers is kept as its exponent; a fixed `g^e` and an additive offset `D` read only together become one evolving secret (`OffsetFusion`)
- ModInt arithmetic whose terms cancel (`sk + ((d + H(x)) - H(x))` -> `sk + d`, also through a pure local), a uniform ModInt used only inside copies of one `e + u` in a single statement (-> `u`), a product sample used only through constant indices (-> independent samples), and `(a * b)^e` -> `a^e * b^e` in a group
- A chain step at `count == h` keyed by the state it overwrites: in an oracle beginning `c = c + 1; if (c < h) {A} else if (c == h) {B} ...` (`c` set to 0 once in Initialize and written nowhere else, `h` a constant `Int`), a draw `T v <- T;` in B that seeds field `f`'s next value (`f = e(v);` before any return or other mention of `f`, `e` reading `v` directly or through locals that top-level declarations in between compute from it, such as `y = F(v); f = y[0 : n];`) becomes `T v = f;`, when Initialize and A both end every run with `f <- T;` and mention `f` no more, and no other method mentions `f` (`CounterGuardedFreshFieldReuse`).
  The call reaching B follows Initialize or a call through A, so `f` holds an unread uniform value.
  This is the glue hop of a hybrid over a stateful chain (`HybBefore(i)` against the challenger's key at step `i`); since the result is snapshot-first (`v = f; f = e(v); return g(v);`), write the real chain step that way in every game
- Branch folding with Initialize facts: `if (P) { return X; } return Y;` → `return Y;` when Z3 proves `P ⇒ (X ↔ Y)`, using the definitions of fields assigned once in Initialize (calls or comparisons over values fixed from then on) and the injectivity of `injective` methods (`FoldEquivalentReturnBranch`)
- A test against `None` of a value that is never `None`: `k == None` -> `false`, `k != None` -> `true`, anywhere in a statement, when `k` is a variable with a non-optional declared type, a call-free tuple literal, or a primitive call with a non-optional return type (`DeadNullGuardElimination`).
  Inlining a method with a `T?` parameter at a call passing a `T` produces these.
  In a conjunction, a `y != None` after an earlier `x == y` (or `y == x`) with `x` such a value is dropped too, when `y` makes no call and reads no map or array (the test only runs once `y` equals `x`)
- A computation used only in one branch: `T x = e; ... if (c) { ... x ... }` -> `... if (c) { T x = e; ... }` when no condition, other branch or later statement mentions `x`, every call in `e` is a primitive or `let:` `Function` call, and nothing in between writes or rebinds a name `e` or the declared type `T` reads (F-420's class) or makes a call that may touch state (`SinkDeclarationIntoBranch`; draws are left to `SinkUniformSample`)
- A bare declaration used only in one branch: `T v; if (c) { v = e; return v; } return Y;` -> `if (c) { T v = e; return v; } return Y;` when no condition of the `if`, no other branch and no later statement mentions `v`, and the branch assigns `v` before any other mention (nested `if` branches too, never loop bodies; `MergeBareDeclaration`).
  A first write that is a draw (`v <- D;`, `v <-uniq[S] D;`, with `D` and `S` not reading `v`) merges the same way: the inliner leaves `T v; ... v <- D;` when the call sits in a typed draw (F-437).
  Inlining a method whose result variable is returned in one branch leaves this shape.
  When that branch holds every mention but no assignment in it can carry the declaration (a read of the default first, a loop, a nested `if` using `v` in several branches), the bare `T v;` moves to the start of the branch: only its scope changes.
  Neither form passes a statement that writes or rebinds a name the declared type reads (F-420: inlining a scheme method's `ModInt<k> v;` with a written field for `k` puts a written name in a type, which F-367's type rule cannot see)
- Independent `if` blocks in either order: two `if`s with no `return` that touch different names (`if (a == None) { r = None; } else { r = a; }` and the same for `b`, `s`) are put in one order by their structure, and each bare declaration moves to just before its first use, so the results are named by the `if` that computes them (`StabilizeIndependentStatements`, standardization).
  Operands of `&&` are not sorted
- An unwritten collection is empty: for a `Set` or `Map` field with no initializer whose every occurrence is `e in F` (with `e` call-free) or `|F|`, the tests fold to `false` and the size to `0` (`EmptyCollectionField`)
- Two fields that always hold the same value become one: they start equal and every write to one is followed, in the same block, by the same write to the other, whole (`f1 = e; f2 = e;`, or `f2 = f1;` after a call or sample) or one element (`A[i] = v; B[i] = v;`, call-free, `i` and `v` reading neither field), with nothing in between that can return, reads the field not yet written, or changes what the value reads (`RemoveDuplicateFields`, via `visitors.SameFieldVisitor`).
  So a reduction's copy of a challenger's table, written entry by entry alongside it, merges into the table
