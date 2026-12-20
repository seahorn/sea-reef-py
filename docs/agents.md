# Using sea-reef with Agents

AI coding agents and automated verification harnesses are primary users of `sea-reef`. Just like `sea-mlir`, every `sea-reef` command is designed to be self-describing, machine-parseable, and predictable in an iterative loop.

## Agent design principles

1. **Zero-setup inline documentation (`--agent`)**:
   Agents should not need to read source files to remember flags, record schemas, or exit codes:
   - `sea-reef --agent`: compact cheat sheet covering `WHAT`, `DECIDE`, common workflows, `STATUS`, `OUTPUT`, and `TOPICS`.
   - `sea-reef --agent=<topic>`: deep dive on a concept (`store`, `model`, `producers`, `workflow`, `output`, `status`) or any subcommand (`eval`, `run`, `split`, `derive`, etc.).
   - `sea-reef --agent=all`: complete reference dump in plain text.
   - `sea-reef <cmd> --agent`: per-command contract and JSONL fields.

2. **Exact `--format=jsonl` parity**:
   Passing `--format=jsonl` (either before or after the subcommand) emits one JSON object per line on `stdout` — including diagnostics as `kind: "diag"` records. Every emitted JSON object carries a `"text"` field, so `jq -r .text` reproduces human text mode line-for-line while letting tools filter structured fields like `.goal`, `.status`, `.record`, or `.under`.

3. **Deterministic exit codes**:
   An agent loop can branch directly on `$?`:

   | Exit code | Meaning |
   |---:|---|
   | `0` | Success / `lint` clean / `eval`: unconditional `claim-holds` |
   | `1` | Usage error, missing/corrupt store, or read-check error |
   | `2` | `eval`: `claim-holds-under` (assumption still undischarged) |
   | `3` | `eval`: `open` or `evidence` only (or empty store) |
   | `4` | `eval`: `claim-fails` |
   | `5` | `eval`: `conflict` (`claim-holds` and `claim-fails`) |
   | `6` | `lint` found one or more structural or path issues |

4. **Stable `reef.<kind>` diagnostic tags**:
   Machine consumers can react reliably to `reef.dangling`, `reef.run-skipped`, `reef.tool-not-found`, `reef.cycle`, `reef.hash-mismatch`, and `reef.path-leak` without fragile regexes over prose.

## Multi-agent and single-agent loops

In both single-agent loops and parallel multi-agent setups, workers operate against immutable goal hashes and stream `--format=jsonl` telemetry. **Figure 1** shows how two workers explore different solvers or leaves in independent stores, merge verified records via `sea-reef import`, iterate cleanly on edited programs with `sea-reef retire`, and pass `sea-reef lint --check-paths` before handoff. *(Click to open full size.)*

<figure markdown="span">
[![Three columns showing independent AI workers running Bitwuzla and z3/fuzz on a shared goal, merging via sea-reef import into a shared reef, iterating with sea-reef retire and add, and passing human/agent audit with lint --check-paths and tree.](assets/multi-agent.svg)](assets/multi-agent.svg)
<figcaption><strong>Figure 1.</strong> Multi-agent workflow: workers run independently on content-addressed goals, merge with <code>sea-reef import</code>, retire stale bindings with <code>sea-reef retire</code>, and verify hygiene before handoff.</figcaption>
</figure>

## Practical agent patterns

### Discover open obligations in JSONL

```bash
sea-reef --format=jsonl leaves ./reef div-mono --open | jq -r .goal
```

### Batch-run open leaves across cores

`--leaves` expands all unsplit leaves (or `--open` / `--unrecorded` subsets) and skips previously identical tool runs automatically:

```bash
sea-reef run ./reef --leaves div-mono --open --jobs=4 --producer=sea-vc -- --lower
```

### Catch stale source edits automatically

Pass file paths directly to `run`, `show`, or `eval` instead of guessing hashes after an edit:

```bash
sea-reef run ./reef mod.mlir --producer=sea-vc -- --lower
```

If `mod.mlir` was modified since `add`, `sea-reef` exits `1` with `reef.dangling` so your agent knows to register the updated file (`--name=mod.v2` or `retire` the old name) rather than accidentally proving an older version.

### Check hygiene before handing off a store

```bash
sea-reef lint ./reef --check-paths
```

This verifies every object hash, canonical JSON record, index marker, DAG cycle boundary, and warns if any tool `argv` or stdout captured a local filesystem path (`reef.path-leak`).
