# Changelog

## [0.1.0] - 2026-12-19

First public release of `sea-reef`, an append-only, content-addressed store for
verification goals, decompositions, and claims.

### Added

- **Core append-only store (`sea-reef init`, `add`, `retire`, `derive`, `record`, `import`)**:
  - SHA-256 content-addressed `objects/` with canonical JSON validation on both
    write and read (`add`, `retire`, `derivation`, `record`), depth-64 nesting
    bound, int64 range checks, and strict zero-byte index marker classification.
  - Atomic staging in `tmp/` via `fsync` and `os.link` commits, plus
    verified union merges (`import`) and portable metadata streaming (`export`).
  - Flexible `<ref>` resolution accepting full 64-hex SHAs, `>=8`-hex prefixes,
    active goal names, percent-decoded derivation role paths (`<root>/<role>...`),
    and local file paths (hashed against stored objects to detect stale inputs).
  - Append-only name retirement (`retire` records under `retires/<name>/`) and
    timed binding inspection (`show <name>`).
- **Built-in producers (`run`, `split`)**:
  - `sea-vc` (`claim-holds`, `claim-fails`, `none` with `under` assumptions),
    `sea-run-fuzz` (`claim-fails`, `evidence`, `none`), and `sea-split-lemmas`
    (`sea-opt --sea-split-lemmas`, recording `calls` and manifest `outputs`).
  - Parallel `--jobs` execution, skip-unchanged matching against `origin=run`
    records (`--rerun` to override), `--leaves [--open|--unrecorded]` batch
    targeting, and clean multi-signal (`SIGHUP`/`SIGINT`/`SIGTERM`) handling.
- **Inspection, structural checks, & best-effort evaluation (`show`, `path`, `tree`, `leaves`, `runs`, `lint`, `eval`)**:
  - `lint` with full object/marker/reference/cycle checks and `--check-paths`.
  - Chronological `runs` overview and enriched `show`/`tree` displays (`origin`,
    `argv`, `tool-version`, `exit`, `start`, `source`, `rests-on`, `discharges`,
    `summary:`).
  - Best-effort `eval` across `proves`, `refutes`, `exact`, and `context`
    derivations, SCC cycle detection, conditional holds (`claim-holds-under`,
    exit `2`), declared `discharges` label removal, `rests-on` auditing
    (`hand-declared` for manual/trusted steps and hand-entered tool records),
    and `--only` status filtering.
  - Reversible plain-text line grammar, full `--format=jsonl` parity, and
    built-in `--agent` plain-text documentation.
