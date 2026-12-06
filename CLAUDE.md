# ProofFrog Dev — Claude Instructions

## Dev Setup

```bash
python3 -m venv .venv
.venv/bin/pip install -e ".[dev]"
```

## Commands

- **Run tests**: `pytest` (runs in parallel via `pytest-xdist` `-n auto` by default; use `-n0` to disable).
  Don't use `--timeout`.
  Long-running tests are marked `slow` (e.g. the LaTeX-export pdflatex compile sweep in `tests/unit/export/latex/test_pdflatex_sweep.py`, skipped without `pdflatex` on PATH); deselect with `-m "not slow"`.
- **All CI checks**: `make lint` — runs `black --check`, `mypy`, and `pylint` in sequence (must all pass before committing)
- **Auto-format**: `make format` — runs `black` to reformat in place, then re-run `make lint`
- **CLI**: `python -m proof_frog [version|parse|check|prove|describe|step-detail|inlined-game|canonicalization-trace|step-after-transform|export-latex|download-examples|web|lsp|mcp] <file>`
- **Build package**: `make build` — regenerates parser, stamps examples pin, then runs `flit build`.
  Always use this instead of bare `flit build`.
- **Build VSCode extension**: `make vscode-extension`
- **Package VSCode extension**: `make vscode-vsix`
- **Regenerate parser**: `make parser` — regenerates ANTLR parsing code from grammar files into `proof_frog/parsing/`
- **Stamp examples pin**: `make examples-pin` — writes `proof_frog/_examples_pin.py` with the git submodule commit SHA (used by `download-examples` command).
  Run automatically by `make build`.
- **Stamp git SHA**: `make git-sha` — writes `proof_frog/_git_sha.py` with the short commit SHA of `HEAD` (used by the `version` command to annotate dev builds).
  Run automatically by `make build`.
  The `version` command prefers a live `git rev-parse` and falls back to this stamped file.

## Sandbox compatibility

Claude Code's sandbox blocks `ProcessPoolExecutor`, which the proof engine uses for parallel equivalence checking.
To work around this, the engine honors the `PROOFFROG_SEQUENTIAL` environment variable: if set, `ProofEngine.__init__` forces `parallel=False` regardless of the constructor argument.
This variable is set in `.claude/settings.local.json` so every command Claude spawns in this repo runs the engine sequentially.
Users running the engine outside Claude are unaffected.
If you need to test parallel behavior from a Claude-spawned shell, prefix the command with `env -u PROOFFROG_SEQUENTIAL`.

## Verified-hop cache (opt-in)

`prove --cache` (or `PROOFFROG_HOP_CACHE=1`; `--no-cache` overrides the variable) skips equivalence hops that this same engine verified in an earlier run; cached hops print as `ok (cached)` and are re-checked at `-v` and above.
It is off by default and the test suite always runs without it (`tests/conftest.py` drops the variable).
It is a trusted input, so never enable it for CI or a release check.
Location, eviction and key: `docs/engine-internals.md`.

## CI Checks (must pass before committing)

These checks run on every push and PR to `main`, and on each merge-queue entry.
PRs land through the merge queue ("Merge when ready"), which tests each PR on top of `main` and the PRs queued ahead of it; the checks below are required.
Always run `make lint` locally first.

- `black --check proof_frog` — enforces formatting (Python 3.10 compatible style)
- `mypy proof_frog --no-warn-unused-ignores` — strict type checking
- `pylint proof_frog` — style/quality linting (target: 10.00/10)
- `cd vscode-extension && npx tsc --noEmit` — TypeScript type checking for the VSCode extension (run by `make lint`; no CI workflow runs it)
- `test.yml`'s `mcp` job installs the optional `mcp` extra (once with 1.x, once with 2.x) and runs the MCP server tests, which skip in the main test job

`black`, `mypy` and `pylint` are pinned to a minor series in the `dev` extra of `pyproject.toml`, so CI and a fresh `pip install -e ".[dev]"` use the same checkers.
Upgrade them in a PR of their own, fixing whatever the new release flags.
If `make lint` reports something CI does not, check that `.venv` has the pinned versions.

### Patterns for suppressions
- ANTLR-generated `ErrorListener` subclasses need `# type: ignore[misc]` on the class line and `# type: ignore[override, no-untyped-def]` on `syntaxError`
- Flask route functions inside `create_app` should use `-> Any:` return type (avoids `no-untyped-def` and `return-value` errors)
- Intentional broad `except Exception` catches in web/server code: `# pylint: disable=broad-exception-caught`
- Accesses to `_`-prefixed engine methods from outside the class: use a `# pylint: disable=protected-access` / `# pylint: enable=protected-access` block
- Lazy imports inside a function body (e.g. CLI subcommands): add `# pylint: disable=import-outside-toplevel` as the first line inside the function
- Cross-file duplicate-code warnings between related modules: add `# pylint: disable=duplicate-code` at module level with an explanatory comment
- `match` blocks that assign a union type: declare `var: TypeA | TypeB | TypeC` before the `match` so mypy doesn't infer the type from the first case only

## Architecture

How each engine module works, and the rules it keeps, is in `docs/engine-internals.md`, one section per module.
Read the section before changing a module.
`proof_frog/transforms/CLAUDE.md` holds the rules for writing a transform and loads when you work in that directory.

- `proof_frog/proof_frog.py` — CLI entry point (`version`, `parse`, `check`, `prove`, `describe`, `step-detail`, `inlined-game`, `canonicalization-trace`, `step-after-transform`, `export-latex`, `download-examples`, `web`, `lsp`, `mcp` commands)
- `proof_frog/frog_ast.py` — AST node definitions
- `proof_frog/frog_parser.py` — ANTLR-based parser
- `proof_frog/proof_engine.py` — Proof verification (Z3 + SymPy): capture-avoiding instantiation, resolving and inlining each step's game, checking hops, advantage bookkeeping
- `proof_frog/conditional_calls.py` — Keeps a call that runs only conditionally (`&&`, `||`, `else if`) conditional when the inliner moves its body (F-372)
- `proof_frog/evaluation_order.py` — Keeps the parts of a statement running in the order written when inlining moves code ahead of them (F-397)
- `proof_frog/advantage.py` — Advantage-bound synthesis from a verified proof, helper-game bounds, lemma-bound inlining, and checking a claimed `bound:`
- `proof_frog/hop_cache.py` — Opt-in on-disk cache of verified equivalence hops
- `proof_frog/upto.py` — Identical-until-bad pairs and event theorems
- `proof_frog/semantic_analysis.py` — Type checking / semantic analysis
- `proof_frog/structural_rules.py` — Syntactic well-formedness rules that need names and scopes but no types
- `proof_frog/visitors.py` — AST visitor/transformer base classes and core utilities (substitution, renaming, the method inliner, Z3/SymPy conversion, type maps)
- `proof_frog/transforms/` — Modular canonicalization pipeline: `TransformPass` subclasses by domain, assembled in `pipelines.py` into `CORE_PIPELINE` (fixed point) and `STANDARDIZATION_PIPELINE`; `_base.py` has `TransformPass`, `PipelineContext` and the runners
- `proof_frog/diagnostics.py` — Diagnostic engine for proof hop failures (diff classification, near-miss matching, explanation generation, engine limitation detection)
- `proof_frog/describe.py` — Human-readable descriptions of primitives/schemes/games
- `proof_frog/dependencies.py` — Dependency resolution for proof files
- `proof_frog/mcp_server.py` — MCP server for tool-based proof interaction (mcp 1.x and 2.x).
  Register tools with `@_tool`, not `@mcp.tool()`: it serializes tool calls and passes exception messages to the client
- `proof_frog/web_server.py` — Flask web server (`web` command, branch `ds-web`).
  Exposes `/api/file-metadata` (GET + POST), `/api/parse`, `/api/check`, `/api/prove`, `/api/inline`, `/api/describe`, `/api/inlined-game`, and `/api/scaffold/{intermediate-game,reduction,reduction-hop}` for the toolbar Insert dropdown
- `proof_frog/scaffolding.py` — AST-based code-generation helpers used by the web wizard scaffold endpoints.
  Uses `visitors.SubstitutionTransformer` to do formal-parameter substitution when cloning game/reduction stubs (avoids `proof_engine.instantiate` because that inlines field-level type aliases too eagerly)
- `proof_frog/web/` — Vanilla ES module web client (toolbar, Insert ▾ wizards in `wizard.js`, modal HTML in `index.html`)
- `proof_frog/lsp/` — Language Server Protocol implementation (`lsp` command, pygls)
- `proof_frog/claude_docs/` — Agent docs shipped to users by `download-examples`: `FROGLANG_REFERENCE.md` (language semantics), `TRANSFORMS.md` (what each pass does), `WRITING_PROOFS.md`, `MCP_GUIDE.md`
- `vscode-extension/` — VSCode extension (TypeScript) for syntax highlighting and LSP client
- `proof_frog/parsing/` — ANTLR-generated code; do not edit manually

## Engine rules

Every transformation must preserve FrogLang semantics: its output must be interchangeable with its input for every adversary.
Before believing a rewrite is sound, try to build an adversary that tells the two apart, and add both positive and negative unit tests.
These rules apply across modules; each was learned from a false accept:

- **Every engine soundness fix lands with a public regression test**: the proof that demonstrated the false accept (plus a positive control where one exists), added as a fixture to `tests/integration/test_soundness_regressions.py`, or a dedicated test that fails without the fix.
  A test or reproduction that exists only outside this repository does not count, because CI cannot run it.
- **AST fields.** A `frog_ast` attribute missing from `visitors._CHILD_FIELDS` is silently skipped by every visitor and transformer.
  Add a new attribute there, at its constructor position, or, if it never holds a node, to the scalar allowlist in `tests/unit/visitors/test_dispatch_fields.py`.
- **Dispatch.** `Visitor` dispatch falls back through the node's base classes (`visit_game` fires on a `Reduction`); `Transformer` dispatch is by exact class name.
  Define visitor and transformer classes at module level, never inside a function.
- **Proof `let:` types are the outer scope.** Merge a game's type map with the `let:` types only through `with_proof_let_types(game_map, lets)`; never write `game_map + proof_let_types`, which lets the `let:` type win.
- **Renaming values.** `frog_ast.Variable` is both a value reference and a type name, so a `SubstitutionTransformer` keyed on a `Variable` also rewrites types.
  Rename a field or local with `rename_value_references`, respect binders in scope, and mint names that are free.
- **`Int` into `ModInt`.** An `Int` stored, passed or returned where a `ModInt<q>` is expected is reduced mod `q`, so the variable does not hold the `Int` it was given.
  Code that forwards a stored value must check `transforms/_coercion.py`; never treat an integer literal as a `ModInt`.
- **Evaluation never fails.** A partial operation (absent map key, out-of-range index, division by zero) returns an unspecified value, so dropping or moving a read is sound, but never assume anything about that value beyond its being the same each time.
  A draw whose domain may be empty may not complete, which the adversary observes: it is never dead and never moves across a `return` (`dependencies.may_not_complete`).
- **Hop cache key.** A new input to the equivalence check that does not travel through `PipelineContext` or the step assumptions must be added to `HopCache.key`; `tests/unit/engine/test_hop_cache.py` fails on a new `PipelineContext` field without a key case.
- **The MCP server is stale after an engine edit.** It loads the engine once at startup; after changing engine code, use the CLI (`prove`, `step-detail`, `canonicalization-trace`, `step-after-transform`).
- **Engine limitations.** The engine is incomplete and may have bugs.
  If a step that should canonicalize does not, stop and tell the user rather than working around it.

## File Types

- `.primitive` — cryptographic primitive definitions
- `.scheme` — cryptographic scheme definitions
- `.game` — game definitions
- `.proof` — game-hopping proof scripts

## Conventions

- **Never commit to git unless explicitly asked by the user.**
- Python 3.11+, built with Flit (`pyproject.toml`)
- `parsing/` directory is excluded from black, mypy, and pylint
- Proof imports and lemma paths resolve relative to the importing file's directory (`resolve_import_path` in `proof_frog/frog_parser.py`)
- Tests live in `tests/`, organized into `tests/integration/` (proof runs, CLI, AST checks, web server endpoints, wizard scaffolding) and `tests/unit/` (by area: engine, transforms, typechecking, visitors, parsing, other); `tests/integration/test_proofs.py` runs all `examples/**/*.proof` files as subprocesses; `tests/integration/test_web_server.py` covers `/api/file-metadata`; `tests/integration/test_scaffolding.py` covers wizard scaffold endpoints with smoke / parse-splice / type-check-splice levels; `tests/integration/test_soundness_regressions.py` runs end-to-end regression proofs for fixed soundness (and completeness) bugs, one fixture directory per finding under `soundness_regression_fixtures/` (verdict `reject` for a refused hop, `accept` for a proof that must verify, `type_error` for a construct the type checker now refuses, with the expected message in `TYPE_ERROR`)
- Only use ASCII characters in primitive/scheme/game/proof files.
- LSP server uses `pygls` and communicates over stdio; uses full document sync (`TextDocumentSyncKind.Full`)
- The LSP caches a `last_good_ast` per document so completion/hover work even when the file has syntax errors
- When adding or modifying a `TransformPass`, follow `proof_frog/transforms/CLAUDE.md` (near-miss instrumentation, limitation registry, `TRANSFORMS.md`).
- **Where documentation goes.** Update this file when commands, test layout or conventions change, or for a new rule that someone editing a *different* file must follow.
  Describe how a module works in its section of `docs/engine-internals.md` (one sentence per line), and language rules in `proof_frog/claude_docs/FROGLANG_REFERENCE.md`.
  Do not add a module's mechanism or fix history here.

## Domain Knowledge

ProofFrog checks the validity of transitions in a cryptographic game hopping proof (in the reduction security paradigm, part of the provable security paradigm), written in a domain-specific language called **FrogLang**.

- A **primitive** (`.primitive`, grammar `proof_frog/antlr/Primitive.g4`) declares the sets and methods of a cryptographic operation.
  A **scheme** (`.scheme`) instantiates a primitive, often built from other primitives; its methods may call each other with `this.`, which proof verification rewrites to the scheme's instance name.
- A **game** (`.game`) is a set of stateful methods: optional fields, an `Initialize` run once, and oracles the adversary calls.
  A **security property** is a pair of games (two "sides"), stated left/right: the adversary tries to tell the sides apart.
- A **proof** (`.proof`) has a `let:` section (sets, schemes), `assume:` (properties assumed of the underlying primitives), optionally `lemma:` (other proof files whose theorems become available), a `theorem:`, and a sequence of `games:` from one side of the theorem's property (composed with the target scheme) to the other.
- Each hop is either an **interchangeability** hop, where the engine shows the two adjacent games equivalent by canonicalizing their code, or a **reduction** hop, justified by a reduction to an assumed property whose two sides, composed with the reduction, are interchangeable with the adjacent games.
  Intermediate games and reductions are written out at the top of the proof file.
- **Inlining** composes two modules by inserting a method's body where it is called.
  The engine checks interchangeability by inlining and then rewriting each game's AST into a canonical form, with help from Z3 and SymPy.
- An **induction** argument is a loop of games that moves gradually from one game to another.

## FrogLang essentials

The full semantics is in `proof_frog/claude_docs/FROGLANG_REFERENCE.md`.
The points most often gotten wrong:

- `+` on `BitString<n>` is XOR; `||` is logical OR on `Bool` and concatenation on `BitString`; `^` is right-associative exponentiation; `|x|` is a size or length.
- An `Int` is accepted wherever a `ModInt<q>` is expected and is reduced mod `q`.
- Scheme method calls are non-deterministic by default.
  A primitive method marked `deterministic` returns the same output for the same inputs; `injective` maps distinct inputs to distinct outputs.
  A scheme implementing a primitive repeats its modifiers exactly.
- `Function<D, R>` calls are deterministic.
  In a proof's `let:`, `Function<D, R> H;` is a known function and `Function<D, R> H <- Function<D, R>;` a random function (ROM).
- A sampling domain must be a finite type (`x <- S;` for a `Set` value is an error; so is drawing `Int`, an optional type or a whole `Map`).
  `x <-uniq[S] T;` samples from `T \ S`.
- A variable declared without a value holds its type's default (empty `Map`/`Set`, `None` for `T?`, otherwise a fixed unspecified value).
- A `let:` value is a constant: it may make no non-deterministic call.
- A game or reduction may call only primitive and scheme methods (plus `challenger.` in a reduction).
  A reduction calls `challenger.Initialize` at most once, from its own `Initialize`, before any other challenger call.

## Writing proofs

Read `CLAUDE_MCP.md` at the start of any session involving proof work, and `proof_frog/claude_docs/WRITING_PROOFS.md` for the workflow.
In addition:

- **Scope discipline**: Do exactly what is asked and nothing more.
  If asked to add an intermediate game, add it — do not also think ahead about what reductions will be needed or comment on upcoming proof steps.
  Work on reductions only when explicitly asked to.
- **Assumptions**: If the user specifies a particular set of security assumptions to use, stick to those unless stuck.
  It is okay to suggest or automatically add helper assumptions from `examples/Games/Helpers/` (e.g. `Probability/UniqueSampling.game`), which encode statistical facts that hold unconditionally.
  Genuine cryptographic assumptions about specific primitives (e.g. `examples/Games/Hash/Regularity.game`) should only be introduced when the user agrees, since they are real security assumptions, not free facts.
- **Naming and comments**: Use names from the cryptographic literature, not `v0`, `v1`.
  Start a proof file with comments giving the main result, the proof idea and the sequence of games, and explain each reduction and intermediate game.
- **Canonical forms**: Write an intermediate game from the `canonical` field of `get_step_detail` or `get_inlined_game` (not `output`, which has internal names).
  Prefer type aliases like `E.Ciphertext` over raw sizes.
- **Reductions**: A reduction's parameters include everything needed to instantiate the composed security game, even if unused.
  Each reduction hop takes four consecutive game entries (game, side 1 composed with the reduction, side 2 composed with it, game), and an assumption hop may go in either direction.
- Use only ASCII characters in FrogLang files.
