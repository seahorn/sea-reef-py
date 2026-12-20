---
template: home.html
title: sea-reef
hide:
  - navigation
  - toc
---

<p class="lead">Verification work rarely finishes in a single tool invocation. A hard property gets split into lemmas, retried across solvers and fuzzers, handed between agents, and revisited after code changes. Without a structured store, all that remains is a terminal scrollback and a single exit code. <strong>sea-reef</strong> is the append-only binder that keeps the entire trail intact.</p>

Think of `sea-reef` as a **lab notebook and assurance-case binder** for verification. **Figure 1** shows how the pieces fit together: `sea-reef add` and `sea-reef split` (highlighted in teal) register goals and decompose them through external tools (`sea-opt`), `sea-reef run` captures every solver and fuzzer execution verbatim into the append-only reef store, and engineers or agents inspect the stored facts with `lint`, `tree`, `runs`, and `show` — with `eval` offering a best-effort summary on top. *(Click any figure to open it at full size.)*

<figure markdown="span">
[![Three vertical lanes: on the left, Goals and Splits adds div-mono.mlir and splits it via sea-reef split into lemma.div_mono and main; in the middle, External Producers runs sea-opt, sea-vc with Bitwuzla and z3, and sea-run-fuzz through sea-reef run; on the right, Reef Store and Review saves immutable objects and zero-byte index markers for human and agent audit alongside best-effort eval.](assets/overview.svg)](assets/overview.svg)
<figcaption><strong>Figure 1.</strong> End-to-end <code>sea-reef</code> workflow: highlighted <code>sea-reef</code> commands record source goals, splits, and external tool runs into the append-only store, separating stored-fact audit from best-effort <code>eval</code>.</figcaption>
</figure>

## Why a verification reef? (as shown in Figure 1)

- **Runs and splits are first-class data, not ephemeral logs**: Every `add`, `split`, `derive`, `run`, and `record` writes immutable canonical JSON or raw artifact bytes keyed by SHA-256. Failures, resource timeouts, fuzzing runs, and competing proof strategies stay side-by-side without overwriting earlier attempts.
- **Built on the assurance-case model**: Goals decompose along explicit derivations down to tool or manual evidence, carrying explicit assumptions (`under`) and explicit discharge obligations (`discharges`). See [The assurance case model](concepts/assurance-case.md).
- **Clear separation between recording and judgment**: `sea-reef` is tool-agnostic. It promises faithful capture and structural integrity (`lint`, hashes, canonical JSON, cycle checks) on a store you built and trust — it is **not** a proof kernel or an adversarial verifier. See [What sea-reef is (and isn't) for](concepts/scope-and-trust.md).
- **Human-readable and agent-native**: Every inspection command speaks line-oriented text (`tree`, `runs`, `show`, `eval`, `lint`) as well as deterministic `--format=jsonl` streams and built-in `--agent` manuals. See [Using sea-reef with agents](agents.md).

## Start here

- **[The assurance case model](concepts/assurance-case.md)**: How goals, splits, assumptions, `discharges`, and multiple solvers fit together using the assurance-case analogy.
- **[What sea-reef is (and isn't) for](concepts/scope-and-trust.md)**: Why `sea-reef` captures runs faithfully instead of pretending to evaluate adversarial proofs.
- **[Architecture & data flows](concepts/architecture.md)**: Diagrams and walkthroughs for atomic commits, `eval` assumption flow, parallel multi-agent `import`, and name retirement.
- **[Worked example](guide.md)**: End-to-end walkthrough on `div-mono.mlir` with `sea-split-lemmas`, `sea-vc`, and `sea-run-fuzz`.
- **[Using sea-reef with agents](agents.md)**: Designing automated loops with `--agent`, `--format=jsonl`, `--leaves`, and stable exit codes.
- **[Reference](reference.md)**: Exact on-disk store layout, canonical JSON schemas, CLI grammar, exit codes, and `reef.<kind>` diagnostics.
