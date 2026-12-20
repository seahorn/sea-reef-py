<p align="center">
  <img src="docs/assets/banner.svg" alt="sea-reef: a store of verification cases" width="640">
</p>

<p align="center">
  <b>An append-only, content-addressed store of verification goals, splits, and evidence — built for AI agents as well as people.</b><br>
  SHA-256 object store · multi-solver &amp; fuzzing provenance · union merges · best-effort summary &amp; JSONL export
</p>

<p align="center">
  <a href="https://seahorn.github.io/sea-reef-py/"><img src="https://img.shields.io/badge/docs-seahorn.github.io%2Fsea--reef--py-blue" alt="Documentation"></a>
  <a href="https://github.com/seahorn/sea-reef-py/releases/latest"><img src="https://img.shields.io/github/v/release/seahorn/sea-reef-py" alt="Latest release"></a>
  <a href="https://github.com/seahorn/sea-reef-py/actions/workflows/ci.yml"><img src="https://github.com/seahorn/sea-reef-py/actions/workflows/ci.yml/badge.svg?branch=main" alt="CI"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-Apache--2.0%20WITH%20LLVM--exception-blue" alt="License: Apache-2.0 WITH LLVM-exception"></a>
  <a href="pyproject.toml"><img src="https://img.shields.io/badge/python-3.12%2B%20(stdlib%20only)-3776ab" alt="Python 3.12+, stdlib only"></a>
  <a href="https://github.com/seahorn/sea-mlir"><img src="https://img.shields.io/badge/companion-sea--mlir-lightgrey" alt="sea-mlir"></a>
</p>

---

sea-reef cannot certify a proof. It is tool-agnostic: it records the trail —
how each artifact was produced, what each decomposition was for, and what each
producer claimed — and checks the store's structural form. Today, an agent or
person reads the stored facts (`show`, `tree`, `export`) and decides what the
reef shows; `eval` is an untrusted best-effort convenience that follows
declared edges and producer readings on a reef you built and trust, never a
verdict.

sea-reef keeps every piece of a verification effort in one store: the root
goals, the subgoals they were split into, solver runs, counterexamples,
fuzzing runs, and manual arguments, each named by the SHA-256 of its content.

**Figure 1** shows how those pieces fit together: `sea-reef add` and
`sea-reef split` register goals and decompose them, `sea-reef run` captures
every solver and fuzzer execution into the append-only store, and `lint`, `tree`,
`runs`, `show`, and best-effort `eval` inspect what was recorded:

<p align="center">
  <a href="https://seahorn.github.io/sea-reef-py/">
    <img src="docs/assets/overview.svg" alt="Overview of sea-reef workflow and store architecture" width="820">
  </a>
  <br>
  <sub><b>Figure 1.</b> End-to-end <code>sea-reef</code> workflow separating immutable capture and stored-fact audit from best-effort <code>eval</code> (<a href="https://seahorn.github.io/sea-reef-py/">full documentation</a>).</sub>
</p>

## 🪸 Why a reef

A verification effort outgrows a single solver run as soon as:

- **parts need different engines:** a floating-point or bit-vector lemma
  checked under Bitwuzla next to the main program under z3;
- **claims mix with evidence:** SMT solver claims alongside `sea-run --fuzz`
  trials and manual or trusted arguments;
- **work runs across machines:** unchanged leaves are skipped, and stores from
  separate machines merge by union without locks;
- **someone asks what an answer rests on:** every record preserves exact tool
  binaries, arguments, exit codes, raw outputs, and named assumptions
  separately from the producer's reading.

## 🐠 A first look

Split a module with a lemma (`examples/lemma-workflow/`) via `sea-split-lemmas`,
verify each part under Bitwuzla and z3, record fuzzing evidence, inspect the
stored facts, and summarize:

```console
$ uv run sea-reef init ./reef
$ uv run sea-reef add ./reef examples/lemma-workflow/div-mono.mlir --name=div-mono
$ uv run sea-reef split ./reef div-mono --producer=sea-split-lemmas

$ uv run sea-reef leaves ./reef div-mono --open
<main_sha> div-mono/main
<lemma_sha> div-mono/lemma.div_mono

$ uv run sea-reef run ./reef div-mono/lemma.div_mono --producer=sea-vc -- --lower --solver=bitwuzla
run: <lemma8> record=<rec8> producer-reading=claim-holds status=recorded producer=sea-vc under=[] wall_ms=<ms> argv=[sea-vc,--lower,"--solver=bitwuzla","--format=jsonl",-]
$ uv run sea-reef run ./reef div-mono/main --producer=sea-vc -- --lower --solver=z3
run: <main8> record=<rec8> producer-reading=claim-holds status=recorded producer=sea-vc under=[lemma-obligations] wall_ms=<ms> argv=[sea-vc,--lower,"--solver=z3","--format=jsonl",-]
$ uv run sea-reef run ./reef div-mono/main --producer=sea-run-fuzz -- --fuzz=500 --seed=1
run: <main8> record=<rec8> producer-reading=evidence status=recorded producer=sea-run-fuzz tool=sea-run under=[] wall_ms=<ms> argv=[sea-run,goal.mlir,"--fuzz=500","--seed=1","--fuzz-out=out","--format=jsonl"]

$ uv run sea-reef lint ./reef
lint: ok
$ uv run sea-reef tree ./reef div-mono
$ uv run sea-reef runs ./reef div-mono
$ uv run sea-reef show ./reef <rec8>

$ uv run sea-reef eval ./reef div-mono
eval: best-effort
node: div-mono <sha> status=claim-holds eval=best-effort way=derivation:lemma-split support=exact producer=tool:sea-split-lemmas tool=sea-opt discharges=[lemma-obligations]
node: div-mono/main <sha> status=claim-holds-under eval=best-effort way=record:<rec8> origin=run producer=tool:sea-vc under=[lemma-obligations]
node: div-mono/lemma.div_mono <sha> status=claim-holds eval=best-effort way=record:<rec8> origin=run producer=tool:sea-vc under=[]
status: claim-holds eval=best-effort goal=div-mono <sha> rests-on: tools=[sea-opt@<sha12>,sea-vc@<sha12>] under=[] manual=[] trusted=[] hand-declared=[]
summary: eval=best-effort roots=1 claim-holds=1 claim-holds-under=0 evidence=0 open=0 claim-fails=0 conflict=0
```

Because `sea-split-lemmas` declares `discharges=[lemma-obligations]` and both
parts hold, `eval` discharges `lemma-obligations` and exits `0` (`claim-holds`).
For manual or custom decompositions, link local files by hand with
`sea-reef derive ... [--discharges=...]`.

`eval` is explicitly labeled `best-effort`: it follows declared `support` and
readings to give a quick summary, and prints `rests-on:` so a reader or a
strict external evaluator can audit every tool hash, assumption, and
hand-declared step.

## 🧰 What is in the box

| command | what it does |
|---|---|
| `init`, `add`, `retire` | initialize a store, register goal artifacts by SHA-256, and retire old name bindings |
| `derive`, `record` | link hand-made/external derivations (`--discharges`) and `origin=record` claim records |
| `run`, `split` | run built-in producers (`--leaves [--open]`, `--jobs`, skip unchanged) or split goals via `sea-split-lemmas` |
| `show`, `path`, `tree`, `leaves`, `runs` | inspect objects/name bindings, goal trees, open leaves (`<sha> <label>`), and chronological runs |
| `lint` | check every hash, marker, schema, reference, cycle, and active name (`0` clean, `6` findings, `1` error) |
| `eval` | best-effort summary (`0` unconditional hold, `2` hold-under, `3` open/evidence, `4` claim-fails, `5` conflict; `--only`) |
| `export`, `import` | stream reachable metadata as JSONL (`export`, not for `import`); merge another store dir by union (`import`) |

Built-in producers live in [`src/sea_reef/producers/`](src/sea_reef/producers/)
(core `sea-reef` knows no tools):

| producer | wraps | readings |
|---|---|---|
| `sea-vc` | `sea-vc --format=jsonl -` | `unsat` (exit 0) → `claim-holds` (with `under`), replay-confirmed `sat` (exit 0) → `claim-fails`, other/unknown/errors → `none` |
| `sea-run-fuzz` | `sea-run --fuzz --format=jsonl` | failure/violated lemma → `claim-fails`, clean halt → `evidence`, blocked/memory → `none` |
| `sea-split-lemmas` | `sea-opt --sea-split-lemmas` | splits `main` + `lemma.<L>` parts on stdout (`support=exact`, `discharges=[lemma-obligations]`, `calls` recorded) |

## 🤖 Built for agents

- `--agent` (`--agent=<topic>`, `--agent=all`, `<cmd> --agent`) prints terse,
  copy-pasteable plain-text guides;
- `--format=jsonl` outputs one JSON object per line with `"text"` matching
  plain text output (`jq -r .text`), and streams diagnostics in order on stdout
  as `kind: "diag"`;
- errors and warnings use stable `reef.<kind>` tags and documented exit codes;
- `sea-reef` itself adds no local path (`add` keeps only the basename, `argv[0]`
  uses the bare tool name, and `export` emits store-relative artifact paths);
  use `lint --check-paths` before sharing a store to scan for paths inside tool
  `argv` or outputs;
- identical tool runs (`producer`, `argv`, tool binary SHA-256) are skipped
  with `reef.run-skipped`.

## 📦 Quickstart & development

Requires Python 3.12+ and [uv](https://docs.astral.sh/uv/) (standard library
only at runtime). Run from source or install the CLI with `uv tool install .`:

```console
uv sync
uv run sea-reef --agent
uv run sea-reef --help
uv run pytest
```

To also run the live `sea-mlir` integration tests (`sea-vc` and `sea-run` on
`PATH` or `SEA_BIN`):

```console
SEA_BIN=/path/to/sea-mlir/bin uv run pytest
uv run ruff check src tests
uv run mypy src tests
```

## 🗺️ Documentation

The documentation is published at **[seahorn.github.io/sea-reef-py](https://seahorn.github.io/sea-reef-py/)** (built with MkDocs Material from [`docs/`](docs/index.md), pinned toolchain in [`docs/requirements.txt`](docs/requirements.txt)):

- [Documentation home](https://seahorn.github.io/sea-reef-py/): overview and verification flow ([source](docs/index.md))
- [The assurance case model](https://seahorn.github.io/sea-reef-py/concepts/assurance-case/): how goals, decompositions, evidence, `under`, and `discharges` map to an assurance binder
- [What sea-reef is (and isn't) for](https://seahorn.github.io/sea-reef-py/concepts/scope-and-trust/): capturing runs faithfully vs adversarial proof evaluation, and why `eval` is best-effort
- [Architecture & data flows](https://seahorn.github.io/sea-reef-py/concepts/architecture/): diagrams for atomic commits, `eval` propagation, multi-agent `import`, and `retire`
- [Using sea-reef with agents](https://seahorn.github.io/sea-reef-py/agents/): `--agent`, `--format=jsonl`, `--leaves`, exit codes, and automated loops
- [Worked example guide](https://seahorn.github.io/sea-reef-py/guide/) and
  [`examples/lemma-workflow/`](examples/lemma-workflow/): lemma split, z3 +
  Bitwuzla runs, fuzzing, inspection, export, and best-effort evaluation
- [Reference](https://seahorn.github.io/sea-reef-py/reference/): store layout, canonical JSON, record
  schemas, CLI commands, `reef.<kind>` diagnostic tags, exit codes, and known
  limits
- [Agent development notes](AGENTS.md)
- [License](LICENSE) (`Apache-2.0 WITH LLVM-exception`)

To build or preview the docs locally:

```console
pip install -r docs/requirements.txt
mkdocs build --strict
mkdocs serve
```

## 🐢 Status

`v0.1.0`: core append-only store, `lint`, `import`/`export`, name `retire`,
best-effort `eval` with assumption `discharges`, `sea-vc`/`sea-run-fuzz`
producers, `run --leaves --jobs`, `split` (`sea-split-lemmas`), `runs`
overview, `--agent`, `--format=jsonl`, and the worked guide are ready for initial
use. Automated `sea-split-asserts` awaits upstream `sea-mlir` pass options;
custom/manual splits are recorded with `sea-reef derive`.
