# Architecture & Data Flows

This page illustrates the main data paths inside `sea-reef`: how work flows through commands, how objects land safely on disk, how `eval` resolves assumptions and conflicts, and how separate reefs merge.

## 1. End-to-end verification workflow

A typical workflow starts with one source file, splits it into smaller proof obligations, dispatches solvers and fuzzers across leaves, and audits the resulting reef. **Figure 1** summarizes this end-to-end flow across source goals, external producers, and store inspection commands. *(Click any figure to open it at full size.)*

<figure markdown="span">
[![End-to-end sea-reef workflow showing source goal ingestion via sea-reef add, splitting via sea-reef split and sea-opt, solver and fuzzer execution via sea-reef run, immutable reef storage, and human or agent audit via lint, tree, runs, show, and best-effort eval.](../assets/overview.svg)](../assets/overview.svg)
<figcaption><strong>Figure 1.</strong> End-to-end data flow from source goal addition and splitting through multi-solver runs and stored-fact auditing.</figcaption>
</figure>

Key properties of this loop:

- **Incremental**: Re-running `sea-reef run` or `sea-reef split` checks existing `origin=run` records for a matching `(goal, producer, normalized argv, tool binary SHA-256)`. Unchanged runs skip immediately (`reef.run-skipped`) unless `--rerun` is passed.
- **Role-addressable**: Subgoals don't need manual `add --name=...` steps; reference them directly by path, such as `div-mono/lemma.div_mono` or `div-mono/main`.
- **Stale-file aware**: If you pass a filesystem path (like `mod.mlir`) as `<goal>` instead of a bound name, `sea-reef` hashes the file bytes right then. If you edited the file on disk without re-adding it, commands catch the mismatch immediately (`reef.dangling`).

## 2. Append-only atomic commit & store layout

To prevent torn writes, silent overwrites, or out-of-sync indexes, every mutation follows the staging-and-link protocol and directory layout in **Figure 2**:

<figure markdown="span">
[![Two panels showing the atomic commit pipeline (encode payload, stage in tmp/ with fsync and SHA-256, commit via atomic os.link, and verify on every read with sea-reef lint) mapped to the on-disk directory layout (format, tmp/, objects/<64-hex-sha>, and zero-byte index markers).](../assets/store-commit.svg)](../assets/store-commit.svg)
<figcaption><strong>Figure 2.</strong> Crash-safe staging in <code>tmp/</code>, atomic <code>os.link</code> commits into immutable <code>objects/</code>, zero-byte index markers, and read-time verification.</figcaption>
</figure>

On disk, the store tree shown on the right side of Figure 2 looks like:

```text
<store>/
  format            # canonical store version ("1")
  tmp/              # staging directory for fsync + atomic os.link
  objects/<sha>     # immutable content-addressed bytes and canonical JSON records
  names/<name>/<sha>
  retires/<name>/<sha>
  by-goal/<goal_sha>/<deriv_or_record_sha>
  records/<record_sha>
```

Because index directories (`names/`, `by-goal/`, `records/`, `retires/`) hold only **zero-byte files** whose paths encode relationships, two invariants hold:

1. No record ever gets overwritten in place (records have unique `created` / `start` timestamps or distinct salts when needed, and objects are immutable once linked).
2. Any partial write left in `tmp/` after a crash never pollutes `objects/` or the indexes, and every read validates the store's integrity (`lint` checks the entire store at once).

## 3. How `eval` propagates claims, `under`, `discharges`, and conflicts

`eval` is a deterministic, linear-time DAG/SCC walk over declared derivations and records. **Figure 3** compares the three core outcomes — **discharged assumption** (`exit 0`), **open assumption** (`claim-holds-under`, `exit 2`), and **conflicting claims** (`conflict`, `exit 5`):

<figure markdown="span">
[![Three side-by-side eval cases: Case 1 shows lemma unconditional claim-holds and main conditional under=[lemma-obligations] discharged at an exact derivation to produce claim-holds (exit 0); Case 2 shows an undischarged loop-bound=5 assumption yielding claim-holds-under (exit 2); Case 3 shows Solver A claim-holds vs Solver B/Fuzz claim-fails bubbling up as conflict (exit 5).](../assets/eval-flow.svg)](../assets/eval-flow.svg)
<figcaption><strong>Figure 3.</strong> How <code>sea-reef eval</code> distinguishes discharged assumptions (<code>exit 0</code>), conditional holds (<code>claim-holds-under</code>, <code>exit 2</code>), and solver/fuzzer disagreements (<code>conflict</code>, <code>exit 5</code>).</figcaption>
</figure>

Specifically, `eval` applies these rules in order:

1. **At each leaf goal**:
   - An unconditional `claim-holds` beats a conditional `claim-holds-under` from another solver on the same goal.
   - An unconditional `claim-holds` paired with `claim-fails` produces **`conflict` (exit `5`)**.
   - Only `evidence` (like a clean fuzzing pass) or `none` leaves the status as `evidence` / `open` (exit `3`).
2. **Across derivations (`support` edges)**:
   - Under `proves` or `exact`, a parent succeeds if **every** subgoal holds. Any label listed in `derivation.discharges` is stripped from the combined `under` set **only when all subgoals hold**.
   - Under `exact`, any failing subgoal makes the parent `claim-fails` (exit `4`).
   - Under `refutes`, a `claim-holds` or `claim-fails` on any subgoal flips to refutation depending on the subgoal result.
   - Under `context`, subgoal results stay informational and do not claim or refute the parent.
   - Cycles in derivations are detected via Tarjan's strongly connected components, flagged with `reef.cycle`, and excluded from bottom-up proof credit.
3. **Store-wide vs single-goal exit codes**:
   - Passing a specific `<goal>` returns the status of that root goal.
   - Omitting `<goal>` evaluates all root goals and returns the worst status observed across the store.

## 4. Multi-agent collaboration (`import`) & name lifecycle (`retire`)

Because `sea-reef` is content-addressed and append-only, parallel workers or separate machines do not need a shared lock server to work on parts of the same verification target. **Figure 4** shows how autonomous agents run in independent stores, merge via `sea-reef import`, retire stale names safely, and hand off a path-checked store:

<figure markdown="span">
[![Three columns: Distributed Workers (Agent A running Bitwuzla and Agent B running z3 + fuzz in separate reefs on a shared goal), Verified Merge and History (sea-reef import into ./main, plus sea-reef retire and add for new versions), and Review and Handoff (human and agent lead audit via lint --check-paths, tree, runs, eval, and portable export).](../assets/multi-agent.svg)](../assets/multi-agent.svg)
<figcaption><strong>Figure 4.</strong> Parallel agent execution, verified union merges with <code>sea-reef import</code>, non-destructive name iteration with <code>sea-reef retire</code>, and final handoff auditing.</figcaption>
</figure>

- **Verified union merge (`import`)**: `sea-reef import <dst> <src>` first validates every object, canonical JSON record, and marker in `<src>`, checks `--check-paths` if requested, and copies missing immutable objects and markers atomically into `<dst>`. If an object hash already exists in `<dst>` with different bytes, `import` refuses loudly (`reef.hash-mismatch`).
- **Safe renaming / retirement (`retire`)**: Because nothing is deleted, replacing `mod` works by appending a `retire` record (`retires/<name>/<sha>`) rather than unlinking `names/mod/...`. Future lookups by `mod` stop treating that retired SHA as active, while `show mod` still displays the binding and retirement history cleanly.
