# The Assurance Case Model

Formal verification tools answer one question at a time: *does this query hold under these flags right now?* Real verification campaigns ask a broader question:

> *How do all of our source programs, decompositions, lemma proofs, solver runs, fuzzing campaigns, and assumptions actually fit together to support our top-level claim?*

To answer that without baking tool-specific proof rules into the core, `sea-reef` borrows its data model from **assurance cases** (similar to Goal Structuring Notation, or GSN, used in safety-critical engineering).

## The assurance case analogy

An assurance case is a structured argument binder built for an engineer or reviewer. It does not claim magic certainty on its own; instead, it lays out:

1. The **claim** you want to justify.
2. The **strategy** used to decompose that claim into smaller obligations — plus which assumptions that decomposition justifies.
3. The **evidence** (proofs, test runs, inspections) attached to each leaf.
4. Any remaining **assumptions** or manual steps the argument rests on.

| Assurance Case Concept | `sea-reef` Primitive | What it means in practice |
|---|---|---|
| **Top-level Claim** | Goal artifact (`add`) | Immutable content (e.g., an MLIR module) identified by its SHA-256 and optionally bound to a name (`div-mono`). |
| **Strategy / Decomposition** | Derivation (`split`, `derive`) | Links a parent goal through a named `relation` (`lemma-split`, `slice`, `unroll`, etc.) to one or more subgoals, with a declared `support` role. |
| **Discharged Assumption** | `discharges` on a derivation | Names an assumption label (such as `lemma-obligations`) that this decomposition eliminates once all of its subgoals hold. |
| **Solution / Evidence** | Record (`run`, `record`) | Captures one tool execution (`origin=run`: `argv`, stdout, stderr, exit, timing) or manual entry (`origin=record`), together with a producer `reading` (`claim-holds`, `claim-fails`, `evidence`, `none`). |
| **Open Context / Side Condition** | `under` on a record | Lists explicit assumptions a tool depended on (for example, Z3 proved `main` conditional on `under=[lemma-obligations]`). |
| **Open Work Item** | Open leaf (`leaves --open`) | A subgoal with no derivation and no decisive `claim-holds` / `claim-fails` record yet. |
| **Case Binder** | Reef store (`./reef`) | Append-only directory holding `objects/` and zero-byte index markers. |

## A concrete case: splitting a lemma from `main`

Suppose `div-mono.mlir` defines both a program `@main` and a helper lemma `@div_mono` that `@main` applies. Neither `main` nor `lemma.div_mono` tells the whole story in isolation:

- Proving `main` alone assumes the lemma is true (`under=[lemma-obligations]`).
- Proving `lemma.div_mono` establishes the lemma unconditionally (`under=[]`).
- Running `sea-run-fuzz` on `main` gathers concrete execution `evidence`, which is useful sanity data even though fuzzing cannot certify all inputs.

**Figure 1** shows how `div-mono` forms a concrete assurance case rooted at the top-level claim: the `lemma-split` strategy (created via `sea-reef split`) connects the `main` caller obligation and the `lemma.div_mono` subgoal down to `sea-vc` and `sea-run-fuzz` evidence, discharging `lemma-obligations` at the root once every subgoal holds. *(Click to open full size.)*

<figure markdown="span">
[![Assurance case hierarchy for div-mono showing four roles from top to bottom: Goal div-mono (claim-holds), Strategy lemma-split via sea-reef split with discharges=[lemma-obligations], Subgoals lemma.div_mono and main, and leaf Evidence runs via sea-reef run with Bitwuzla claim-holds, z3 under=[lemma-obligations], and sea-run-fuzz evidence.](../assets/assurance-case.svg)](../assets/assurance-case.svg)
<figcaption><strong>Figure 1.</strong> The <code>div-mono</code> assurance case in <code>sea-reef</code>: Bitwuzla proves <code>lemma.div_mono</code> unconditionally, Z3 proves <code>main</code> under <code>[lemma-obligations]</code> with supporting fuzz evidence, and the <code>lemma-split</code> derivation discharges <code>lemma-obligations</code> at the root.</figcaption>
</figure>

Read Figure 1 from bottom to top — the binder tells a clear story to a reviewer (and to `eval`):

1. `div-mono/lemma.div_mono` holds unconditionally according to `sea-vc` with Bitwuzla.
2. `div-mono/main` holds according to `sea-vc` with Z3, **conditional on** `lemma-obligations` — backed by `sea-run-fuzz` execution evidence.
3. Because the `lemma-split` derivation connects `main` and `lemma.div_mono` with `support=exact` and declares `discharges=[lemma-obligations]`, and every subgoal holds, the `lemma-obligations` assumption is discharged at `div-mono`.
4. Nothing is hidden: `rests-on` still lists `tools=[sea-opt@...,sea-vc@...]` so anyone reviewing the case sees every tool involved.

## Why append-only beats "last green run wins"

In an assurance case, **negative runs and competing strategies are signal, not clutter**:

- **Multiple ways per goal**: You can split one goal with `sea-split-lemmas` *and* record an alternative manual abstraction split with `derive`. Each derivation is an independent "way" attached to the same goal SHA-256.
- **Multiple solvers per leaf**: Running Z3, Bitwuzla, and `sea-run-fuzz` on the same subgoal adds three distinct records in `objects/`. If Z3 proves a goal holds and Bitwuzla or the fuzzer finds it fails, both records stay visible and `eval` raises `conflict` (exit `5`) instead of silently overwriting the disagreement.
- **History is never rewritten**: Even when you `retire` a binding (say `mod` when moving to a fixed version `mod.v2`), the old goal, its failed runs, and its name-retirement marker remain inspectable for post-mortem analysis.

## How derivations and records classify facts

Each derivation declares a **support** role describing how its subgoals relate to its parent goal, and each record carries a **reading** summarizing what a producer or human reported:

### Derivation `support` kinds

- **`proves`**: If every subgoal's claim holds, the parent claim holds. Failures on a subgoal leave that path inconclusive unless refuted elsewhere.
- **`refutes`**: If any subgoal holds or fails in the counterexample sense, it refutes the parent claim (used for bug-finding / refutation splits).
- **`exact`**: Bidirectional decomposition (if every subgoal holds, the parent holds; if any subgoal fails, the parent fails). `sea-split-lemmas` uses `exact`.
- **`context`**: Records supporting artifacts or background runs (such as extracts, minimized reproducers, or trace artifacts) without propagating pass/fail claims upward.

### Record `reading` kinds

- **`claim-holds`**: The producer or manual reviewer claims the goal's property holds (optionally qualified by `under=[...]`).
- **`claim-fails`**: The producer found a counterexample or failing assertion (`sea-vc` or `sea-run-fuzz`).
- **`evidence`**: Useful execution or coverage data (such as a clean fuzz campaign) that supports confidence without claiming exhaustive proof.
- **`none`**: Inconclusive run (`unknown`, timeout, crash, or tool error) — still stored whole so you have the `argv`, stdout, stderr, and exit code for debugging.

!!! note "Tool meaning stays out of the core"
    `sea-reef` stores `support`, `reading`, `under`, and `discharges` as structured data and trusts the producers and users who created the reef. For why that boundary exists, see [What sea-reef is (and isn't) for](scope-and-trust.md).
