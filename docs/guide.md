# Worked Example: Lemma Split, Multi-Solver Claims, Fuzzing, and Audit

sea-reef cannot certify a proof. It is tool-agnostic: it records the trail —
how each artifact was produced, what each decomposition was for, and what each
producer claimed — and checks the store's structural form. Today, an agent or
person reads the stored facts (`show`, `tree`, `export`) and decides what the
reef shows; `eval` is an untrusted best-effort convenience that follows
declared edges and producer readings on a reef you built and trust, never a
verdict.

This guide walks through the intended `sea-reef` workflow on the worked
example under [`examples/lemma-workflow/`](https://github.com/seahorn/sea-reef-py/tree/main/examples/lemma-workflow):

- `div-mono.mlir`: a module with a lemma `@div_mono` and a `@main` program
  that applies it.
- `main.mlir`: the main program obligation (checking the lemma precondition and
  assuming its postcondition).
- `lemma-div-mono.mlir`: the lemma obligation (`@lemma.div_mono`), checking that
  unsigned division by 4 preserves `ule`.

Before running built-in producers (`sea-split-lemmas`, `sea-vc`, and
`sea-run-fuzz`), ensure `sea-opt`, `sea-vc`, and `sea-run` (`sea-mlir`
v0.12.0+) are available on `PATH` or via `SEA_BIN`.

## 1. Initialize the store and add the root goal

```console
uv run sea-reef init ./reef
uv run sea-reef add ./reef examples/lemma-workflow/div-mono.mlir --name=div-mono
```

`add` stores the raw MLIR bytes under `objects/` by sha256 and binds the name
`div-mono` to that goal.

## 2. Split the module with `split`

Split `div-mono` automatically into its `main` and `lemma.div_mono` parts using
`sea-split-lemmas`:

```console
uv run sea-reef split ./reef div-mono --producer=sea-split-lemmas
```

This runs `sea-opt --sea-split-lemmas`, records all tool calls and the JSON
manifest under `outputs.manifest`, stores each extracted part in `objects/`,
and links them under `div-mono` with `support=exact` and
`discharges=[lemma-obligations]`.

### Alternative: splitting by hand with `derive`

When splitting a goal manually (or with an external pass), link local files with
`derive`:

```console
uv run sea-reef derive ./reef div-mono \
  --relation=lemma-split \
  --support=exact \
  --discharges=lemma-obligations \
  --manual=verifier \
  --note="split main and lemma.div_mono obligations" \
  main=examples/lemma-workflow/main.mlir \
  lemma.div_mono=examples/lemma-workflow/lemma-div-mono.mlir
```

`--discharges=lemma-obligations` declares that solving all subgoals together
accounts for the `lemma-obligations` assumption (`derive` stores each subgoal
file's basename in `fields.source`).

## 3. Find open work with `leaves --open`

List leaf goals reachable from `div-mono` that do not yet have a `claim-holds`
or `claim-fails` record (or use `--unrecorded` for completely unrecorded leaves):

```console
uv run sea-reef leaves ./reef div-mono --open
```

Each line prints `<sha256> <role-path>` (`div-mono/main` and
`div-mono/lemma.div_mono`), and role paths work directly as goal arguments
to `run`, `show`, `tree`, and `eval`. You can also target all open leaves at once
with `uv run sea-reef run ./reef --leaves div-mono --open ...`.

## 4. Run `sea-vc` on `lemma.div_mono` under Bitwuzla

Run `sea-vc` with Bitwuzla on `div-mono/lemma.div_mono`:

```console
uv run sea-reef run ./reef div-mono/lemma.div_mono --producer=sea-vc -- --lower --solver=bitwuzla
```

This prints `producer-reading=claim-holds` and `argv=[...]` when `sea-vc`
exits 0 with `unsat`. Running the exact same command again skips execution
(`reef.run-skipped`) because an `origin=run` record with the same producer, argv,
and tool executable sha256 already exists (pass `--rerun` to force re-execution;
hand-entered `origin=record` entries never skip runs).

Note: `tool.sha256` hashes the executable binary only, not dynamically linked
solver libraries (such as `libz3`), so upgrading a shared library alone still
matches the skip rule unless `--rerun` is passed.

## 5. Run `sea-vc` on `main` under z3

Run `sea-vc` with z3 on `div-mono/main`:

```console
uv run sea-reef run ./reef div-mono/main --producer=sea-vc -- --lower --solver=z3
```

Note that when `sea-vc` verifies `main` from `sea-split-lemmas`, it reports
`under=[lemma-obligations]` because `@main` assumes sibling lemma
postconditions (`tree` prints `rests-on=[...]` on each split subgoal showing which
sibling parts it rests on). Read alone, `main` is `claim-holds-under`. The split
derivation declares `discharges=[lemma-obligations]`, so once `main` and every
lemma part hold, the goal itself is `claim-holds` (exit `0`). Any other
assumption, such as `unroll-bound`, stays and gives `claim-holds-under`
(exit `2`).

## 6. Fuzz `main` with `sea-run-fuzz`

Record fuzzing evidence alongside the z3 claim on `div-mono/main`:

```console
uv run sea-reef run ./reef div-mono/main --producer=sea-run-fuzz -- --fuzz=500 --seed=1
```

If all trials pass with at least one halted execution, `sea-run-fuzz` records
`reading=evidence` (`producer-reading=evidence` in `run` output) along with
trial, status, and coverage counts in `details`.

## 7. Read and inspect the reef (`lint`, `tree`, `runs`, `show`, `export`)

Read the stored facts directly before summarizing. Verify structural integrity,
inspect the tree, chronological per-goal runs overview, and individual records
(`origin`, `producer`, `argv`, `under`, `outputs`, `details`), and stream the
reachable metadata as JSONL (note: `export` JSONL is not an input to `import`;
`import` merges another store directory):

```console
uv run sea-reef lint ./reef
uv run sea-reef tree ./reef div-mono
uv run sea-reef runs ./reef div-mono
uv run sea-reef show ./reef <record_sha>
uv run sea-reef export ./reef div-mono > div-mono.jsonl
```

`lint` verifies every object hash, marker, record schema, reference,
non-empty derivation, cycle, and name uniqueness (`lint: ok`, exit 0).

Every `artifact` line in `div-mono.jsonl` carries a store-relative `path`
(`objects/<aa>/<rest>`) so `sea-reef export` itself adds no host paths. Note that
`export` holds no artifact bytes, only store-relative paths; a strict checker
inspecting artifact contents needs the store's `objects/` directory too.
Filter the export with `jq`:

```console
jq -c 'select(.kind=="artifact") | {sha256,path,names}' div-mono.jsonl
jq -c 'select(.kind=="object" and .object_kind=="record") | {goal:.record.goal,reading:.record.reading,producer:.record.producer.name,argv:.record.producer.argv}' div-mono.jsonl
```

## 8. Best-effort evaluation (`eval`)

Once you have inspected or built the reef yourself, you can run the built-in
best-effort evaluator as a convenience:

```console
uv run sea-reef eval ./reef div-mono
```

Example output shape:

```text
eval: best-effort
node: div-mono <sha256> status=claim-holds eval=best-effort way=derivation:lemma-split support=exact producer=tool:sea-split-lemmas tool=sea-opt discharges=[lemma-obligations]
node: div-mono/main <sha256> status=claim-holds-under eval=best-effort way=record:<rec8> origin=run producer=tool:sea-vc under=[lemma-obligations]
node: div-mono/lemma.div_mono <sha256> status=claim-holds eval=best-effort way=record:<rec8> origin=run producer=tool:sea-vc under=[]
status: claim-holds eval=best-effort goal=div-mono <sha256> rests-on: tools=[sea-opt@<sha12>,sea-vc@<sha12>] under=[] manual=[] trusted=[] hand-declared=[]
summary: eval=best-effort roots=1 claim-holds=1 claim-holds-under=0 evidence=0 open=0 claim-fails=0 conflict=0
```

Notice what `eval` reports and what it intentionally leaves to the reader:

- Every line is labeled `best-effort`. Exit `0` means the root goal holds
  unconditionally as declared (`2` means `claim-holds-under` with undischarged
  `under` assumptions). Here `div-mono/main` has `under=[lemma-obligations]`,
  which the `lemma-split` derivation discharges once both `main` and
  `lemma.div_mono` hold.
- `rests-on:` lists the `tools` (with executable binary sha256 prefixes in text
  and full sha256 in `--format=jsonl`; dynamically linked solver libraries are
  not hashed), undischarged `under` assumptions, `manual` / `trusted` entries,
  and `hand-declared` derivations or `origin=record` tool entries.
- `eval` trusts the declared `support=exact` and `discharges` on the split and
  the `claim-holds` readings recorded by `sea-vc`. A strict checker reading
  `div-mono.jsonl` and `./reef/objects/` would check tool binary hashes, verify
  the recorded `argv` options, verify that the `lemma-split` transformation
  matches `div-mono.mlir`, and verify that any `under` assumptions were
  discharged.

## 9. Using `--format=jsonl` and `--agent`

Any command (except `export` and `--agent`) supports `--format=jsonl`, where
every line is a JSON object carrying `"kind"` and `"text"`:

```console
uv run sea-reef --format=jsonl leaves ./reef div-mono --unrecorded | jq -r .goal
uv run sea-reef --format=jsonl eval ./reef div-mono | jq -c 'select(.kind=="eval.status") | {status,rests_on}'
```

For terse plain-text reference inside agent or shell sessions, use `--agent`:

```console
uv run sea-reef --agent
uv run sea-reef --agent=workflow
uv run sea-reef eval --agent
```

## 10. Common Workflows

1. **Direct single-goal fuzz & verify:**
   ```console
   uv run sea-reef init ./reef && uv run sea-reef add ./reef mod.mlir --name=mod
   uv run sea-reef run ./reef mod --producer=sea-run-fuzz -- --fuzz=500 --seed=1
   uv run sea-reef run ./reef mod --producer=sea-vc -- --lower --solver=z3
   uv run sea-reef runs ./reef mod && uv run sea-reef eval ./reef mod
   ```
2. **Batch all open leaves in parallel after a split:**
   ```console
   uv run sea-reef split ./reef div-mono --producer=sea-split-lemmas
   uv run sea-reef run ./reef --leaves div-mono --open --jobs=4 --producer=sea-vc -- --lower
   uv run sea-reef eval ./reef div-mono
   ```
3. **Iterate safely on edited inputs:**
   Pass the file path directly (`uv run sea-reef run ./reef mod.mlir ...`): `sea-reef`
   hashes the file on disk and refuses with `reef.dangling` if those bytes were not
   added yet. Use versioned names (`mod.v2`) or retire old bindings (`uv run sea-reef retire ./reef mod <old_sha>`).
4. **Check and merge stores across machines:**
   ```console
   uv run sea-reef lint ./reef --check-paths
   uv run sea-reef import ./reef ./remote-reef
   ```

## 11. Glossary & Reference Hints

- **`way` / `reading` / `support` / `discharges`**: a `way` is one claim `record` (with a `reading` like `claim-holds` or `evidence`) or a `derivation` (with declared `support`: `proves`, `refutes`, `exact`, or `context`, plus optional `discharges` naming `under` labels accounted for by all subgoals together).
- **`under` / `rests-on` / `hand-declared`**: `under` lists assumptions a reading relies on; `rests-on` summarizes all transitive tool hashes, undischarged `under`, manual/trusted makers, and `hand-declared` entries (manual/trusted derivations and hand-entered `origin=record` tool entries).
- **Tool SHA-256 hint**: compute `--tool-sha256` for `record`/`derive --tool=...` with `sha256sum "$(command -v <tool>)"`.
