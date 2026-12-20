# Notes for agents

sea-reef cannot certify a proof. It is tool-agnostic: it records the trail —
how each artifact was produced, what each decomposition was for, and what each
producer claimed — and checks the store's structural form. Today, an agent or
person reads the stored facts (`show`, `tree`, `export`) and decides what the
reef shows; `eval` is an untrusted best-effort convenience that follows
declared edges and producer readings on a reef you built and trust, never a
verdict.

- Read `docs/reference.md` first for the store layout, canonical JSON format,
  text line grammar, record schemas, exit codes, and scope. Grow the
  code in small steps; each step is usable and tested.
- **Defect rule**: `sea-reef` is used on a store its user built. Within that
  use it promises:
  1. Facts are stored whole: artifacts, each tool call's `argv`, stdout,
     stderr and exit, and producer readings, as given.
  2. Form and hashes are checked on every read.
  3. What display commands print is what is stored, in a form that parses
     back.
  4. `sea-reef` itself adds no local path (`argv[0]` uses bare tool name;
     `add` keeps only the source basename; exports use store-relative paths).
  5. The store is append-only.
  The aim is that a mistake of ours does not pass unnoticed. `sea-reef` does
  not defend against a store or input built to mislead it. When it meets
  something outside what it expects (a malformed store entry, an unusually
  large input) it refuses or warns; it does not try to handle it.
  `sea-reef` does not sandbox tools, does not know what a tool's options do,
  and stores a tool's `argv` and outputs as given (which may hold local
  paths). A wrong producer reading or a wrong `eval` status is a bug in a
  hint. Keep meaning out of the core: tool knowledge belongs to producers'
  readings and to evaluators, and the built-in evaluator is best effort and
  says so.
- uv project: `uv sync`, `uv run sea-reef ...`, `uv run pytest`. Python
  3.12, standard library only at run time; test and lint tools are dev
  dependencies (`uv add --dev ...`).
- The store is append-only: no code path rewrites or deletes a file under
  `objects/` or an index directory. Writes go through `tmp/` and an atomic
  hard-link commit (`reef.io-error` on filesystems without hard links).
- Records are canonical JSON (`docs/reference.md`). Hash the stored bytes;
  never re-encode a stored record.
- Output: line-oriented `key: value` text; `--format=jsonl` for machines;
  errors and warnings with stable kinds `reef.<kind>`.
- Producers live in `src/sea_reef/producers/`, one module each. The core
  does not know any tool.
- Tests run without sea-mlir by default; tests that need `sea-vc`,
  `sea-opt` or `sea-run` are skipped unless the tools are found (`SEA_BIN`
  or `PATH`).
- Commits: Conventional Commits, header at most 72 characters.
- Do not name private projects, clients, or local paths in code, docs,
  tests or commit messages.
- Two-repository workflow: `origin` is private `seahorn/sea-reef-py-dev`
  and `public` is public `seahorn/sea-reef-py`. Develop and test in
  `-dev`; when ready, open a pull request to `public`, pass CI checks,
  merge, and sync `public/main` back to `origin/main`.
