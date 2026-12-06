# Engine / transforms — dev instructions

This file is auto-loaded when working under `proof_frog/transforms/`.
How each module here works is in [../../docs/engine-internals.md](../../docs/engine-internals.md); read a module's section before changing it.

## Soundness mindset

A transform is sound only if, for every input game, its output is *interchangeable* with the input under FrogLang semantics, i.e. induces the same distribution over all possible adversary outputs across every sequence of oracle calls.
The bar is high.

- Be skeptical.
  Try to construct an adversarial sequence that distinguishes the input from the output before convincing yourself the transform is sound.
- The full FrogLang semantics reference is [../claude_docs/FROGLANG_REFERENCE.md](../claude_docs/FROGLANG_REFERENCE.md).

## When you add or modify a `TransformPass`

1. **Tests**: add both positive (the transform fires when it should) and negative (it does NOT fire on adjacent unsound shapes) unit tests in `tests/unit/transforms/`.
   A soundness fix also lands with a regression proof fixture in `tests/integration/test_soundness_regressions.py`.
2. **Near-miss instrumentation**: at each key precondition-failure point where the transform *almost* fires but doesn't, append a `NearMiss` to `ctx.near_misses` (from `PipelineContext`).
   This feeds the diagnostic engine's explanation of why a hop didn't validate.
   Add unit tests for near-miss reporting in `tests/unit/transforms/test_near_misses.py`.
3. **Engine limitation registry**: if the transform has known gaps (cases it ought to handle but doesn't), update the registry in `proof_frog/diagnostics.py`.
4. **Public transform index**: update [../claude_docs/TRANSFORMS.md](../claude_docs/TRANSFORMS.md) (the capability list shipped via `download-examples`) with the new pass name and a one-line description.
5. **Pipeline placement**: `pipelines.py` controls ordering of `CORE_PIPELINE` (fixed-point loop) and `STANDARDIZATION_PIPELINE` (one-shot after convergence).
   Think about ordering effects before inserting a new pass.
6. **Internals**: describe the pass's conditions in its module's section of `docs/engine-internals.md`, one sentence per line.

## Rules every pass keeps

- **A pass is a function of the game and `ctx` alone.**
  `run_pipeline` does not re-apply a pass to a game object it already left unchanged, and keeps the input object when a pass returns an equal copy.
- **New names are fresh.**
  A field or local a pass adds is named `fresh_name(base, game_names(game))`, never a fixed string.
- **Forwarding a stored value.**
  A pass that substitutes a variable's stored value for its reads (or the variable for the value, or uses `x == rhs` as a fact) declines, with a near miss, for the names in `_coercion.coercing_store_names` (a store that reduces an `Int` mod `q`) and `_base.type_snapshot_names` (a local a type names whose value reads a changing name; F-420).
- **Types name only fixed values.**
  Every runner applies a pass through `apply_pass`, which refuses an output that names a changing variable in more type positions than its input.
- **Draws that may not complete.**
  A draw whose domain may be empty (`dependencies.is_possibly_empty_draw` / `may_not_complete`) is never removed as dead and never moved across a `return`.
- **Calls.**
  `_algebra` compares atoms, calls included, by structure, so make sure a call is deterministic before asking whether two expressions are equal.
  Moving or reordering a call is sound only if it touches no state (`challenger.` calls do).
- **Never compare or key on printed text.**
  Two different games can print the same; use `hop_cache.structural_digest`.
- **Back from SymPy only through `symbolic.sympy_to_expression` / `froglang_text`**, which refuse values with no `Int` text.
- **Scope.**
  A method may bind a name more than once, and a local may shadow a field.
  Passes that type names with `build_method_type_map` decline a rewrite that reads or binds such a name (`_definedness.redeclared_names`).

## Verifying changes mid-session

The `prooffrog` MCP server is a long-running process and **caches the engine code at startup**.
After editing under `proof_frog/transforms/` (or any other engine module), do not trust MCP `prove` / `check` / `get_step_detail` results.
Use the CLI instead:

- `.venv/bin/python -m proof_frog prove <file>`
- `.venv/bin/python -m proof_frog step-detail <file> <step_index>`
- `.venv/bin/python -m proof_frog canonicalization-trace <file> <step_index>`
- `.venv/bin/python -m proof_frog step-after-transform <file> <step_index> "<TransformName>"`

All accept `--json`/`-j`.
With an editable install (`pip install -e .`) the CLI picks up `.py` edits without reinstalling.
See [../claude_docs/MCP_GUIDE.md](../claude_docs/MCP_GUIDE.md) for the full CLI-fallback table.

## Sanity check

Before declaring a transform done, run the full integration suite:

```
.venv/bin/python -m pytest tests/integration/test_proofs.py tests/integration/test_soundness_regressions.py
```

This re-runs every `examples/**/*.proof` and every soundness regression, the best protection against unsoundness that passes unit tests but breaks a real proof.
