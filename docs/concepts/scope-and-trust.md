# What sea-reef Is (and Is Not) For

Understanding `sea-reef` starts with drawing a sharp line between **preserving verification evidence faithfully** and **acting as an adversarial proof checker**.

`sea-reef` intentionally sits on the first side of that line.

## Capturing runs and data vs evaluating adversarial proofs

| Question | **What `sea-reef` IS for** | **What `sea-reef` IS NOT for** |
|---|---|---|
| **Primary role** | Append-only assurance binder capturing inputs, decompositions, commands, outputs, and readings. | Soundness kernel, trusted proof checker, or automated certification authority. |
| **Threat model** | Defending against *accidental loss, silent overwrite, hash corruption, malformed records, and hidden omissions* in a store you built. | Defending against *malicious or adversarially crafted* records, misleading splits, or forged tool readings. |
| **Tool knowledge** | Runs producer plugins (`sea-vc`, `sea-run-fuzz`, `sea-split-lemmas`) and saves raw `argv`, `stdout`, `stderr`, `exit`, and version SHA-256. | Interpreting what `--lower`, `--unroll=4`, or `--solver=bitwuzla` mean semantically, or checking if solver options unsoundly weakened a query. |
| **Splits (`derive` / `split`)** | Recording subgoal artifacts, role names, `support`, `under`, and `discharges` edges with hash-verified links. | Mathematically proving that subgoals actually imply the parent goal or that `discharges` is sound. |
| **Reading results** | Checking structural form on every read, summarizing declared claims (`eval`), and surfacing `rests-on` dependencies cleanly (`tree`, `runs`, `show`). | Issuing a binary "verified!" stamp without human or independent review of the underlying artifacts and options. |

## What `sea-reef` actually promises

When you operate on a store built by your tools and workflows, `sea-reef` guarantees five concrete invariants:

1. **Facts are stored whole**: Every goal artifact, tool invocation (`argv`, `stdout`, `stderr`, `exit`, `wall_ms`), and producer reading is persisted verbatim under `objects/` as canonical JSON or raw bytes.
2. **Form and hashes are checked on every read**: Every command (`show`, `tree`, `runs`, `leaves`, `export`, `eval`, `import`, `lint`) verifies object SHA-256 digests, canonical JSON encoding, marker validity, and DAG reachability rather than deferring corruption checks.
3. **Display matches storage**: Whatever `show`, `tree`, `runs`, and `eval` print reflects what is actually stored in `objects/`, formatted deterministically in both text and `--format=jsonl`.
4. **No leaked local paths from `sea-reef` itself**: `add` keeps only the source file's basename, `argv[0]` records the bare tool name rather than an absolute binary path, and `export` writes store-relative `objects/...` paths. (Tools themselves may still print paths into `argv` or stdout, which `sea-reef lint --check-paths` scans for before sharing.)
5. **The store is strictly append-only**: No command ever mutates or deletes an existing file in `objects/` or an index directory (`names/`, `by-goal/`, `records/`, `retires/`). Writes stage through `tmp/` with `fsync` and commit via atomic `os.link`.

## The trust boundary

The architecture keeps **structural integrity** inside `sea-reef`'s core and **semantic judgment** outside:

**Figure 1** illustrates this trust boundary: semantic soundness of solvers, splits, and manual claims stays in the left column outside `sea-reef`, the core guarantees structural and hash integrity in the center, and human engineers or auditing agents inspect those stored facts on the right. *(Click to open full size.)*

<figure markdown="span">
[![Three columns separated by a red dashed Trust Boundary: on the left, External Semantics covers solvers, splitters, and manual declarations not checked by sea-reef; in the middle, sea-reef Core enforces whole-fact capture, canonical JSON and SHA-256 verification, and append-only lint checks; on the right, engineers and agents perform direct audits via tree/runs/show/path alongside untrusted best-effort eval.](../assets/trust-boundary.svg)](../assets/trust-boundary.svg)
<figcaption><strong>Figure 1.</strong> The <code>sea-reef</code> trust boundary: the core checks bytes, hashes, and graph form, while semantic soundness and final verdicts remain with external tools, engineers, and auditing agents.</figcaption>
</figure>

If an upstream tool bug produces `claim-holds` on an invalid query, or if a user runs `sea-reef derive --support=exact --discharges=lemma-obligations` on an incomplete split, `sea-reef` will not reject the math — because knowing *whether* two MLIR programs are logically equivalent is the domain of verifiers and proof assistants, not a storage layer.

What `sea-reef` **does** make sure of is that an auditor inspecting the reef sees:

- the exact bytes of every program before and after splitting (`path <sha>`);
- the exact command-line flags (`argv`) passed to every tool invocation;
- whether each claim came from an automated `origin=run` invocation or a hand-entered `origin=record` entry;
- every assumption (`under`) and discharge label (`discharges`) declared along the path.

## Why `eval` is best-effort, never a verdict

`sea-reef eval` walks the store and combines `support`, `reading`, `under`, and `discharges` according to a documented set of aggregation rules. It is helpful for tracking progress during a verification campaign ("what leaves are still open?", "did adding Z3 resolve the conflict?", "are any assumptions still undischarged?").

**It is explicitly untrusted** because:

- It trusts `origin=record` (`--manual`, `--trusted`, and hand-entered tool records), lumping hand-entered claims into `rests-on: ... hand-declared=[...]`.
- It trusts every derivation's declared `support` and `discharges` labels without checking program semantics.
- A clever or dishonest agent writing `sea-reef record ./reef goal --reading=claim-holds --manual=me` can make `eval` return exit `0` — which `eval` immediately exposes in `rests-on: ... manual=[me]`.

For serious review, always follow the human/agent audit sequence instead of stopping at an exit code:

1. `sea-reef lint ./reef` (and `--check-paths` before sharing) — confirm structural health.
2. `sea-reef tree ./reef <goal>` — inspect the full graph, derivation `support`/`discharges`, `origin`, and `under`.
3. `sea-reef runs ./reef <goal>` — review every tool invocation in chronological order with exact `argv`.
4. `sea-reef show ./reef <sha>` and `sea-reef path ./reef <goal_sha>` — inspect raw artifacts and full tool outputs.
