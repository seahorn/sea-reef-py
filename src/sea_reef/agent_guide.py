"""Terse, agent-friendly plain-text guides for sea-reef."""

from __future__ import annotations

from sea_reef import __version__
from sea_reef.errors import ReefError

CONCEPT_TOPICS: tuple[str, ...] = ("store", "model", "producers", "workflow", "output", "status")
COMMAND_TOPICS: tuple[str, ...] = (
    "init",
    "add",
    "retire",
    "derive",
    "record",
    "run",
    "split",
    "show",
    "path",
    "tree",
    "leaves",
    "runs",
    "export",
    "import",
    "lint",
    "eval",
)
AGENT_TOPICS: tuple[str, ...] = (*CONCEPT_TOPICS, *COMMAND_TOPICS)

_MAIN_GUIDE = f"""\
sea-reef {__version__}: append-only, content-addressed verification reef

WHAT
  sea-reef cannot certify a proof. It is tool-agnostic: it records the trail —
  how each artifact was produced, what each decomposition was for, and what each
  producer claimed — and checks the store's structural form. Today, an agent or
  person reads the stored facts (`show`, `tree`, `export`) and decides what the
  reef shows; `eval` is an untrusted best-effort convenience that follows
  declared edges and producer readings on a reef you built and trust, never a
  verdict.

DECIDE (goal -> command)
  Create/open store               -> sea-reef init <dir>
  Register a goal file            -> sea-reef add <store> <file> [--name=<n>]
  Retire an old name binding      -> sea-reef retire <store> <name> [<goal>] [--reason=...]
  Split with a built-in producer  -> sea-reef split <store> <goal> --producer=<p> [-- <opts>]
  Link a split into subgoals      -> sea-reef derive <store> <goal> --relation=<t> --support=<s> ...
  Record a tool/manual/trusted claim -> sea-reef record <store> <goal> --reading=<r> ...
  Run a built-in producer         -> sea-reef run <store> [<goal>...] --producer=<p> [--leaves]
  Inspect one object/name/record  -> sea-reef show <store> <ref>
  Locate object bytes on disk     -> sea-reef path <store> <ref>
  View goal/derivation/record tree -> sea-reef tree <store> [<goal>]
  List unsplit leaf goals         -> sea-reef leaves <store> [<goal>] [--open|--unrecorded]
  Time-ordered runs overview      -> sea-reef runs <store> [<goal>]
  Stream metadata as JSONL (not import input) -> sea-reef export <store> [<goal>]
  Merge another store dir by union -> sea-reef import <store> <other>
  Verify hashes, markers, cycles  -> sea-reef lint <store>
  Summarize declared claims (untrusted) -> sea-reef eval <store> [<goal>] [--only=<status,...>]

WORKFLOW (common intended loop)
  Single goal:
    sea-reef init ./reef && sea-reef add ./reef mod.mlir --name=mod
    sea-reef run ./reef mod --producer=sea-run-fuzz -- --fuzz=500 --seed=1
    sea-reef run ./reef mod --producer=sea-vc -- --lower --solver=z3
    sea-reef runs ./reef mod && sea-reef eval ./reef mod

  Split & multi-solver (sea-mlir v0.12.0+):
    sea-reef init ./reef && sea-reef add ./reef div-mono.mlir --name=div-mono
    sea-reef split ./reef div-mono --producer=sea-split-lemmas
    sea-reef leaves ./reef div-mono --open
    sea-reef run ./reef div-mono/lemma.div_mono --producer=sea-vc -- --lower --solver=bitwuzla
    sea-reef run ./reef div-mono/main --producer=sea-vc -- --lower --solver=z3
    # batch remaining open leaves in parallel:
    sea-reef run ./reef --leaves div-mono --open --jobs=4 --producer=sea-vc -- --lower
    sea-reef tree ./reef div-mono && sea-reef eval ./reef div-mono && sea-reef lint ./reef

  Iterate & share:
    Pass file paths as <goal> to catch stale edits (`reef.dangling`), version
    names or `retire` old bindings, run `lint --check-paths` before sharing,
    and merge another store directory with `sea-reef import <store> <other>`.

STATUS (exit codes)
  0  success / lint clean / eval: every goal's claim holds unconditionally as declared
  1  usage, missing/corrupt store, or read-check error
  2  eval: claim-holds-under (holds only under non-empty `under` assumptions)
  3  eval: open or evidence (or empty store)
  4  eval: claim-fails
  5  eval: conflict (claim-holds and claim-fails, or propagated subgoal conflict)
  6  lint reported one or more findings

OUTPUT (--format=text|jsonl)
  text   line-oriented `key: value` on stdout; diagnostics on stderr
  jsonl  one JSON object per line on stdout (including `kind:"diag"` records);
         each record carries `"text"` so `jq -r .text` matches text output
  Note: `--format` works before or after the subcommand; `--agent` is always plain text.

READ A REEF
  1. Verify structural integrity first with `lint` (read checks also run on reads).
  2. View the goal/derivation/record graph with `tree`, or per-goal chronological
     runs with `runs`; find open leaves with `leaves --open` (or `--unrecorded`).
  3. Inspect raw records, `origin` (`run` vs `record`), `producer`, `argv`,
     `under`, `outputs`, and `details` via `show <ref>` (or bytes via `path <ref>`).
  4. Stream reachable metadata with `export` (store-relative `objects/...`
     paths; not an input to `import`; artifact bytes stay in `<store>/objects/`).
  5. Only on a reef you built and trust, `eval` offers a quick best-effort walk.

EVAL (best-effort)
  Checks:      combines declared derivation `support` and record `reading` per goal,
               marks conditional holds as `claim-holds-under` (exit 2), flags
               unconditional `claim-holds`+`claim-fails` `conflict` (exit 5),
               propagates subgoal `conflict` through `proves`, `refutes`, `exact`,
               ignores cyclic derivations (`reef.cycle`), summarizes `rests-on`
               (counting hand-entered `origin=record` tool entries in `hand-declared`).
  Does NOT:    validate tool semantics, `argv` options, or outputs, check
               whether `support` is valid for `relation`, or decide by itself
               that an `under` assumption is met (it drops one only where a
               derivation declares it in `discharges`);
               trusts `hand-declared` splits and records.

TOPICS
  Concepts:
    store      directory layout, canonical JSON, naming, refs, marker rules
    model      object kinds, readings, support, discharges, glossary
    producers  built-in sea-vc, sea-run-fuzz, sea-split-lemmas, reserved flags
    workflow   end-to-end split/manual/iterate/merge recipes + jq snippets
    output     text grammar, jsonl parity, escaping, full-SHA rules
    status     exit codes and all reef.<kind> diagnostic tags
  Commands: init, add, retire, derive, record, run, split, show, path, tree,
            leaves, runs, export, import, lint, eval
  Run: sea-reef --agent=<topic> | sea-reef --agent=all | sea-reef <cmd> --agent"""

_TOPIC_GUIDES: dict[str, str] = {
    "store": """\
TOPIC: store

WHAT
  Append-only directory layout under <store>/:
    reef.json                   {"format":"sea-reef","version":1}
    objects/<aa>/<rest-of-sha>  immutable artifacts and canonical JSON records
    names/<name>/<add-sha>      empty marker files binding <name> to add records
    retires/<name>/<retire-sha> empty marker files retiring name->goal bindings
    derivations/<goal>/<sha>    empty marker files for derivations of <goal>
    records/<goal>/<sha>        empty marker files for claim records about <goal>
    tmp/                        staging directory; never merged or committed

RULES
  - Objects are named by lowercase 64-hex sha256 of their exact stored bytes.
  - Records are canonical JSON (sorted keys, compact separators, UTF-8 + newline,
    ASCII keys, no floats, signed 64-bit ints, max depth 64); canonical form is
    checked on every object reached through a marker regardless of kind/version.
  - Writes stage in tmp/, fsync, and link atomically via `os.link` (filesystems
    without hard links are refused with `reef.io-error`); existing objects and
    markers are verified and never overwritten or deleted.
  - References (<ref>/<goal>) accept: a full 64-hex sha, unique >=8-hex prefix,
    unique active name, role path (`<root>/<role>[/<role>...]`, percent-decoded),
    or file path (hashed on the fly; fails with `reef.dangling` if not in store).
    Names allow `[A-Za-z0-9._-]`, cannot start with `.` or `-`, and cannot be hex-only.

WATCH
  - Adding modified bytes under an existing name warns `reef.ambiguous-name`
    (inspect bindings with `show <name>`). Version inputs with distinct names
    (e.g. `foo.v1`, `foo.v2`), retire stale bindings with `retire`, or note
    supersession in `derive`/`record`. Re-adding retired bytes re-activates them.
  - `lint` exits `6` whenever it reports any finding, including warnings alone
    (such as `reef.stale-tmp` during a live `run`, `reef.ambiguous-name`,
    `reef.unknown-record`, or `reef.cycle`).
  - Strict marker rule: an object is a record of kind K iff its bytes are
    canonical JSON with kind K AND a zero-byte marker sits in K's index dir
    under the bucket its own fields name (for unknown kind, any index whose bucket
    field matches). Any other marker — including one targeting non-canonical
    JSON, BOM, floats, big ints, or nesting > 64 — is a `reef.bad-marker`
    warning (skipped on reads, even if name resolution fails) while the object
    remains an artifact; `lint` flags `reef.bad-marker` as an error and `import`
    refuses error-level `lint` findings. All goal-expecting commands refuse
    record SHAs with `reef.bad-ref`.
  - Store checks run on every read, not only during `lint`.""",
    "model": """\
TOPIC: model

WHAT
  Four object kinds in the reef (plus raw artifacts):
    1. artifact    raw file bytes; a goal is an artifact referenced by derivations/records
    2. add/retire  bind or retire a human-friendly `<name>` for a goal sha
    3. derivation  goal -> non-empty subgoals ([{role, goal, fields}]), free-text
                   `relation` tag, maker-declared `support`, optional
                   `discharges`, and `producer`
    4. record      claim about one goal: `reading`, `under` assumptions, `reason`
                   (set iff reading=none), `origin` (`run` vs `record`),
                   `producer`, `outputs`, `details`, host/times

VALUES
  support   proves | refutes | exact | context
  reading   claim-holds | claim-fails | evidence | none
  origin    run (from `sea-reef run`) | record (from `sea-reef record`)
  producer  tool (name, argv, tool.{name,version,sha256}) | manual (who, note) | trusted (reason)

GLOSSARY
  way            one alternative path to justify a goal (a claim record or a derivation)
  support        how a derivation connects subgoal results to the parent goal (`proves`,
                 `refutes`, `exact`, or `context`)
  discharges     optional sorted list of `under` labels accounted for by all subgoals together
  reading        producer's claim on one goal (`claim-holds`, `claim-fails`, `evidence`, `none`)
  under          named assumptions a claim depends on (e.g. `unroll-bound`, `lemma-obligations`)
  rests-on       merged basis printed by `eval`: tool hashes, `under`, manual/trusted/hand-declared
  hand-declared  manual/trusted derivations OR hand-entered (`origin=record`) tool records
  evidence       support short of a claim (e.g. fuzzing trials: exit 3, never proves/conflicts)
  context        derivation support that only yields `evidence` at most, never `claim-holds`
  open           a goal with neither `claim-holds`/`claim-holds-under` nor `claim-fails`

RULES
  - `sea-reef` checks structural form only; it does not interpret `relation`,
    verify `support`, or validate tool outputs.
  - Derivations omit timestamps so identical splits hash to the same sha.
  - `reason` is required and non-empty iff `reading=none`; null otherwise.

WATCH
  - When reading a reef as an agent, inspect `origin`, `producer`, `under`,
    `outputs`, and `details` directly; do not treat `reading` or `support` as verified truth.""",
    "producers": """\
TOPIC: producers

WHAT
  Built-in producers (`sea-vc`, `sea-run-fuzz`, `sea-split-lemmas`) live in
  `src/sea_reef/producers/`.
  Each builds tool argv with a bare `argv[0]`, executes the tool in
  `<store>/tmp/` without sandboxing, stores stdout/stderr whole, and records a
  best-effort reading or derivation (`details`/`fields` have no floats).

ENVIRONMENT
  - Discovers tool binaries via `SEA_BIN` first, then `PATH`.
  - Strips `SEA_LOG`, `SEA_LOG_FILE`, and `SEA_MLIR_PROFILE_PATH` before running tools;
    other environment variables are inherited.
  - Runs in an absolute temporary scratch directory under `<store>/tmp/`; all
    files written in scratch are discarded after the run even when named in `argv`
    (interpreter script tools still receive their full script path in `argv[0]`
    from the kernel).
  - Producer-reserved flags rejected: `sea-vc` reserves `--format` and `-`;
    `sea-run-fuzz` reserves `--format` and `--fuzz-out`;
    `sea-split-lemmas` reserves `--sea-split-lemmas`, `-o`, `--pass-pipeline`,
    and `-`.
  - `argv` and tool stdout/stderr are stored as given and may hold local paths;
    run `sea-reef lint <store> --check-paths` (best-effort) before sharing a store.

READINGS
  sea-vc (goal on stdin, `--format=jsonl -`):
    - reading follows what `sea-vc` itself reported; option semantics are NOT
      checked by the producer (`argv` is recorded as a fact for checkers)
    - exit 0 + `unsat` -> `claim-holds` (with sorted `under` names)
    - exit 0 + `sat` + replay-confirmed -> `claim-fails`
    - unknown/timeout/error/unconfirmed-sat -> `none` with reason

  sea-run-fuzz (`goal.mlir` in scratch dir, `--fuzz-out=out --format=jsonl`):
    - assertion/lemma failure in stdout (exit 0) -> `claim-fails`
    - memory-safety finding (or exit 4) -> `none` (`reason=memory-safety`)
    - no failure with `halted > 0` -> `evidence`
    - `halted == 0` -> `none` (`reason=no-run-reached-the-end`)

  sea-split-lemmas (`sea-opt --sea-split-lemmas`, goal on stdin):
    - declares `relation=lemma-split` and `support=exact` as producer hints
      (subgoals receive no names)
    - queries `--sea-split-lemmas=which=list manifest=- ... - -o /dev/null` and
      extracts each non-empty part with `--mlir-print-debuginfo` (unless
      `--emit-bytecode` is passed); records every tool call (`argv`, `exit`,
      `stdout`, `stderr`) in derivation `calls` and omits any non-canonical
      manifest field with a note rather than altering values
    - stores the manifest JSON under `outputs.manifest` and per-part metadata
      (`argv`, `rests_on`, optional `engine`, `z3_params`, `lemma`, `program`,
      `programs`) verbatim in subgoal `fields` (note: `main` often carries
      `under=[lemma-obligations]` from `sea-vc`; `tree` prints each part's
      `rests-on=[...]`; the derivation declares `discharges=[lemma-obligations]`
      when every lemma a part rests on is a part of the split, so the goal is
      `claim-holds` once all parts hold)
    - skips empty `main` parts when `programs == []`; refuses 0-lemma modules
      with `reef.split-no-lemmas`

  Note: `tool.sha256` hashes the executable binary only, not dynamically linked
  solver libraries (e.g. libz3).""",
    "workflow": """\
TOPIC: workflow

WHAT
  Common intended verification workflows: splitting a module, running parts
  across solvers and fuzzers, iterating on inputs, inspecting, merging, and
  summarizing. Worked example: `docs/guide.md` and `examples/lemma-workflow/`.

SPLIT & MULTI-SOLVER WORKFLOW (sea-mlir v0.12.0+)
  1. Initialize store and register root goal:
       sea-reef init ./reef
       sea-reef add ./reef examples/lemma-workflow/div-mono.mlir --name=div-mono
  2. Split automatically (`discharges=[lemma-obligations]` set when closed):
       sea-reef split ./reef div-mono --producer=sea-split-lemmas
  3. Find open leaf goals:
       sea-reef leaves ./reef div-mono --open
  4. Run built-in producers on role paths (or batch with `--leaves`):
       sea-reef run ./reef div-mono/lemma.div_mono --producer=sea-vc -- --lower --solver=bitwuzla
       sea-reef run ./reef div-mono/main --producer=sea-vc -- --lower --solver=z3
       sea-reef run ./reef div-mono/main --producer=sea-run-fuzz -- --fuzz=500 --seed=1
       # Or run all open leaves together:
       sea-reef run ./reef --leaves div-mono --open --jobs=4 --producer=sea-vc -- --lower
  5. Verify integrity, inspect, export, and evaluate:
       sea-reef lint ./reef
       sea-reef tree ./reef div-mono
       sea-reef runs ./reef div-mono
       sea-reef show ./reef <record_sha>
       sea-reef export ./reef div-mono > reef.jsonl
       sea-reef eval ./reef div-mono

MANUAL SPLIT WORKFLOW (`derive`)
  When splitting by hand (or without `sea-split-lemmas`), link parts directly:
    sea-reef derive ./reef div-mono --relation=lemma-split --support=exact \\
      --discharges=lemma-obligations --manual=verifier \\
      --note="split main and lemma.div_mono obligations" \\
      main=examples/lemma-workflow/main.mlir \\
      lemma.div_mono=examples/lemma-workflow/lemma-div-mono.mlir

ITERATE & MERGE
  - Pass a file path directly to `run`/`eval`/`show` to catch stale edits (`reef.dangling`).
  - Version updated files with distinct names (`mod.v2`) or `sea-reef retire ./reef mod`.
  - Check for path strings before sharing (`lint --check-paths`), then union-merge
    another store directory with `sea-reef import ./reef ./remote-reef`.

JQ SNIPPETS
  sea-reef --format=jsonl leaves ./reef div-mono --open | jq -r .goal
  sea-reef --format=jsonl eval ./reef div-mono | jq -c 'select(.kind=="eval.status")'
  sea-reef export ./reef div-mono | jq -c 'select(.kind=="artifact") | {sha256,path,names}'""",
    "output": """\
TOPIC: output

WHAT
  All commands except `--agent` honor `--format=text|jsonl` (including `--help`
  and `--version`; `export` always writes JSONL objects/artifacts, with
  `--format` controlling where diagnostics go).
  Place `--format` before or after the subcommand (last valid value before `--` wins).

MODES
  --format=text   default; structured `<head>: <positional...> <key>=<value>...`
                  lines (heads: init/add/retire/derive/record/run/show/goal/subgoal/
                  derivation/record/binding/lint/path-check/eval/node/status/summary;
                  `path` prints bare lines; `leaves` prints `<sha> <label>`) and
                  `[...]` lists (`[]` empty) on stdout; diagnostics on stderr
  --format=jsonl  one compact JSON object per line on stdout; every object has
                  `"kind"` and `"text"`; diagnostics emit `"kind":"diag"` on stdout
                  (per-goal `run` diagnostics carry `"goal"`); JSON lines escape
                  DEL/C1/U+0085/U+2028/U+2029/surrogates/Cf as `\\uXXXX` (lone
                  surrogates preserved via `\\udXXX`; non-BMP `Cf` encoded as
                  surrogate pairs)
  `export`        always emits raw JSONL object/artifact lines on stdout (not importable)
  `--agent`       always emits plain text on stdout and exits 0

GRAMMAR NOTES
  - Whole-line values (`key: <val>`) quote all-space or `"`-leading values; inline
    `key=val` values quote the entire RHS when escaping is needed (`way=`, `producer=`
    with `tool=` when `producer.name != producer.tool.name`).
  - `tree` prints raw `subgoal: <role>`; `eval` prints percent-encoded `node: <label>`.
  - Full-SHA vs abbreviations: printable matching IDs (`eval` `node:`/`status:`
    `<goal>`, `way=shared:<goal_sha>`, `tree`, `show`, `leaves`) use full 64-hex
    SHA-256; short forms (`run: <goal8> record=<rec8>`, `way=record:<rec8>`,
    `tools=[<name>@<sha12>]`, `hand-declared=[<relation>@<sha8>]`, depth-capped
    `@<parent-sha8>/...`) are display abbreviations only.
  - Diagnostics follow `Error: <msg> [<tag>]` or `Warning: <msg> [<tag>]` (and
    `(best-effort)` during `eval`); `reef.<kind>` is always the last `[...]` group.

TYPICAL
  sea-reef --format=jsonl tree ./reef | jq -r .text
  sea-reef lint ./reef --format=jsonl | jq -c 'select(.kind=="diag")'
  sea-reef eval ./reef --format=jsonl | jq -c 'select(.kind=="eval.status") | {status,rests_on}'
  sea-reef export ./reef | jq -c 'select(.object_kind=="record") | .record.reading'

WATCH
  - Diagnostics follow `Error: <msg> [<tag>]` or `Warning: <msg> [<tag>]` with
    stable `reef.<kind>` tags.""",
    "status": """\
TOPIC: status

WHAT
  Exit codes and diagnostic tags across sea-reef commands.

EXIT CODES
  0    command succeeded (`lint`: 0 findings; `eval`: every claim holds unconditionally)
  1    usage error (`reef.usage`), missing file/ref, corrupt store, or read error
  2    `eval` concluded `claim-holds-under` (holds under non-empty `under` assumptions)
  3    `eval` concluded `open` or `evidence` (or store has no goals)
  4    `eval` concluded `claim-fails`
  5    `eval` detected `conflict` (unconditional `claim-holds` and `claim-fails` ways,
       or propagated subgoal conflict)
  6    `lint` reported one or more findings (including warnings alone)
  129  `run`/`split` terminated by SIGHUP
  130  `run`/`split` (or CLI startup) interrupted by SIGINT (Ctrl-C)
  141  BrokenPipeError on stdout
  143  `run`/`split` terminated by SIGTERM

  In both store-wide and single-goal `eval`, exit code is the highest status across
  all non-alternative `node:` lines printed (`5 > 4 > 3 > 2 > 0`; `claim-holds-under`
  counts on root lines only so subgoal assumptions discharged above do not trigger exit 2).

TAGS
  reef.hash-mismatch    object bytes do not match its sha256 path
  reef.missing-object   marker points to an object missing from objects/
  reef.bad-marker       invalid/non-record marker, wrong bucket, or mismatched kind/goal
  reef.bad-record       malformed JSON or missing/invalid v1 record field
  reef.unknown-record   unknown kind, version, support, or reading (warning)
  reef.bad-derivation   empty subgoals or invalid derivation structure
  reef.dangling         unresolved ref or missing referenced goal/output object
  reef.cycle            derivation lies on a cycle in derivation edges (warning)
  reef.ambiguous-name   name resolves to multiple distinct goal shas
  reef.ambiguous-ref    hex prefix matches multiple objects
  reef.bad-ref          malformed reference or non-sha where sha expected
  reef.bad-name         invalid goal name
  reef.missing-file     input file missing or not a regular file
  reef.bad-store        missing or invalid <store>/reef.json or directory layout
  reef.stale-tmp        entry in tmp/ during lint (may belong to a running cmd; warning)
  reef.record-as-goal   classified record sha used as goal/subgoal (warning)
  reef.check-paths-skipped  --check-paths skipped an object exceeding 16 MiB (warning)
  reef.interrupted      goal execution aborted when run was interrupted by signal
  reef.usage            invalid CLI flags, non-UTF-8 arg, or missing/conflicting options
  reef.run-skipped      matching record already exists for goal (warning)
  reef.split-skipped    matching split derivation already exists for goal (warning)
  reef.split-no-lemmas  module contains no sea.lemma to split
  reef.split-empty      split producer returned zero subgoal parts
  reef.tool-error       tool binary read, --version, or launch failure
  reef.tool-not-found   tool binary not found via SEA_BIN or PATH
  reef.io-error         host I/O or missing hard-link support at command/store boundary""",
    "init": """\
TOPIC: init

WHAT
  Initialize a new sea-reef store at <dir>, or validate/re-open an existing one.

TYPICAL
  sea-reef init ./reef
  sea-reef init ./reef --format=jsonl

RULES
  - Succeeds idempotently on an existing valid sea-reef store.
  - Fails with `reef.bad-store` if <dir> is a non-empty non-store directory or file.

EXIT
  0 on success; 1 on usage or store error.""",
    "add": """\
TOPIC: add

WHAT
  Store <file> bytes in objects/ and bind a name via an `add` record + marker.

TYPICAL
  sea-reef add ./reef goal.mlir
  sea-reef add ./reef goal.mlir --name=div-mono
  sea-reef add ./reef goal.mlir --format=jsonl

RULES
  - Default name is <file> basename without its last extension.
  - Names allow [A-Za-z0-9._-], cannot start with '.' or '-', and cannot be hex-only.
  - Re-adding identical bytes under the same name is idempotent (created=false).

WATCH
  - Re-adding modified bytes under the same name creates a new `add` record, warns
    `reef.ambiguous-name`, and makes the name ambiguous for single-goal commands
    until retired with `retire`. Re-adding previously retired bytes re-activates them.""",
    "retire": """\
TOPIC: retire

WHAT
  Retire an active name->goal binding in <store> without deleting any objects
  or markers (writes an append-only `retire` record under retires/<name>/).

TYPICAL
  sea-reef retire ./reef div-mono
  sea-reef retire ./reef div-mono <old_sha> --reason="superseded by v2"

RULES
  - Without <goal>, succeeds iff <name> has exactly one active binding.
  - With <goal>, verifies <goal> is currently bound to <name>; retires it
    (idempotent if already retired without a newer re-add).
  - Resolving ambiguity via `retire` clears the `reef.ambiguous-name` warning.
  - Re-adding the retired bytes later creates a newer `add` record that
    re-activates the binding.""",
    "derive": """\
TOPIC: derive

WHAT
  Record a derivation splitting <goal> into one or more <role>=<file> subgoals.

TYPICAL
  sea-reef derive ./reef div-mono --relation=assert-split --support=exact \\
    --manual=reviewer --note="split into two assertions" \\
    part0=part0.mlir part1=part1.mlir

  sea-reef derive ./reef div-mono --relation=lemma-split --support=proves \\
    --discharges=lemma-obligations --tool=sea-opt --tool-version=0.1 \\
    --tool-sha256=<64-hex> --argv-file=argv.json --output=stderr=split.err \\
    main=main.mlir lemma=lemma.mlir

RULES
  - `--relation=<tag>` and `--support=proves|refutes|exact|context` are required.
  - `--discharges=<label>` (comma-separated, repeatable) declares `under` labels
    accounted for by all subgoals together when all subgoals hold.
  - Specify exactly one producer mode:
      manual:  --manual=<who> --note=<text>
      trusted: --trusted=<reason>
      tool:    --tool=<name> [--producer-name=<p>] --tool-version=<v>
               --tool-sha256=<sha> --argv-file=<json>
  - `<argv-file>` must contain a JSON array of strings.
  - Subgoal and `--output` files are hashed and stored as artifacts before linking.

  - Subgoal files keep their source basename in `fields.source` (`tree` displays it).

WATCH
  - At least one `<role>=<file>` subgoal is required.""",
    "record": """\
TOPIC: record

WHAT
  Store a claim record about <goal> with its facts and producer reading.

TYPICAL
  sea-reef record ./reef div-mono --reading=claim-holds \\
    --tool=sea-vc --tool-version=0.1 --tool-sha256=<64-hex> --argv-file=argv.json \\
    --under=addr0-is-null --details=details.json --output=stdout=vc.out

  sea-reef record ./reef div-mono --reading=none --reason=timeout \\
    --manual=analyst --note="solver timed out after 30s" --wall-ms=30000

RULES
  - `origin` is always set to `record` (`origin=run` is reserved for `sea-reef run`).
    Hand-entered tool records (`origin=record`) are counted under `hand-declared`
    in `eval` and are never skipped over by `sea-reef run`.
  - Compute `--tool-sha256` with: `sha256sum "$(command -v <tool>)"`.
  - `--reading` must be one of: claim-holds, claim-fails, evidence, none.
  - `--reason=<text>` is required when `--reading=none` and forbidden otherwise.
  - Specify exactly one producer mode (`--manual`, `--trusted`, or `--tool`;
    `--producer-name=<p>` sets `producer.name` independently of `--tool`).
  - `--under` accepts comma-separated names (repeatable).
  - `--details=<file>` must be a JSON object without floats or non-ASCII keys.
  - `--host-label` defaults to `unlabeled`; `--wall-ms` defaults to 0.""",
    "run": """\
TOPIC: run

WHAT
  Run a built-in producer (`sea-vc` or `sea-run-fuzz`) across one or more goals
  (or reachable leaves via `--leaves`), storing tool outputs and `origin=run`
  claim records into <store>. Text output prints `producer-reading=<r>`,
  `argv=[...]` (and `tool=<t>` when it differs from producer) on each `run:` line.

TYPICAL
  sea-reef run ./reef g1 g2 --producer=sea-vc -- --lower --solver=z3
  sea-reef run ./reef --leaves div-mono --open --producer=sea-vc -- --lower
  sea-reef run ./reef g1 --producer=sea-run-fuzz -- --fuzz=1000 --seed=1
  sea-reef run ./reef g1 g2 --producer=sea-vc --jobs=4 --host-label=worker1 -- --lower
  sea-reef run ./reef g1 --producer=sea-vc --rerun -- --lower

RULES
  - `--leaves` resolves each given root goal (or whole store if omitted) to leaf
    goals; combine with `--open` or `--unrecorded` to filter, exiting `0` cleanly
    if zero leaves match.
  - A goal with an existing `origin=run` record matching the same producer,
    planned argv, and tool binary sha256 is skipped (`reef.run-skipped`) unless
    `--rerun` is passed (hand-entered `origin=record` entries never skip runs).
    In `--format=jsonl`, `reef.run-skipped` and per-goal error `diag` records
    carry full 64-hex `"goal"`.
  - Duplicate goal refs in the same invocation are also skipped unless `--rerun`
    is passed.
  - Inherited `SIG_IGN` (e.g. `nohup`) is preserved; a second signal during a
    blocked stdout flush aborts output printing immediately.
  - Options after `--` pass to the tool (except reserved `--format` / `-` on
    `sea-vc` and `--format` / `--fuzz-out` on `sea-run-fuzz`). Tools are not
    sandboxed, receive an absolute `tmp/` cwd and inherited env, and all scratch
    files are discarded after the run.

EXIT
  0    all goals recorded or skipped (regardless of readings)
  1    usage error, missing/corrupt store, per-goal error, or tool-launch error
  129  terminated by SIGHUP; running tools stopped, committed records kept
  130  interrupted by SIGINT (Ctrl-C); running tools stopped, committed records kept
  143  terminated by SIGTERM; running tools stopped, committed records kept""",
    "split": """\
TOPIC: split

WHAT
  Run a built-in split producer (`sea-split-lemmas`) on a single goal artifact,
  storing child goal artifacts, manifest output, and a tool-produced derivation.

TYPICAL
  sea-reef split ./reef div-mono --producer=sea-split-lemmas
  sea-reef split ./reef div-mono --producer=sea-split-lemmas --rerun
  sea-reef split ./reef div-mono --producer=sea-split-lemmas -- --emit-bytecode

RULES
  - Skips if a matching derivation (lowest SHA) exists for the same producer,
    executed list argv, and tool binary sha256 (`reef.split-skipped`) unless `--rerun`.
  - Preserves inherited `SIG_IGN` (e.g. `nohup`) and aborts a blocked output flush
    on a second signal.
  - Emits `derivation`, `goal`, `relation`, `support`, `producer: tool:<name>`,
    optional `tool`, `status: recorded|skipped`, `created: true|false`, `subgoals`,
    plus one `subgoal: <role> goal=<sha> fields=<canonical-json>` line per part
    (`split.subgoal` in JSONL with structured `producer` on `split`).
    When every lemma named in `rests_on` is a part of the split, the derivation
    declares `discharges=[lemma-obligations]`.
  - Options after `--` pass to the underlying tool (excluding reserved flags
    `--sea-split-lemmas`, `-o`, `--pass-pipeline`, and `-`).

EXIT
  0    derivation recorded or skipped
  1    usage error, missing/corrupt store, no lemmas (`reef.split-no-lemmas`), or tool failure
  129  terminated by SIGHUP (committed derivation kept; in-flight work not recorded)
  130  interrupted by SIGINT (committed derivation kept; in-flight work not recorded)
  143  terminated by SIGTERM (committed derivation kept; in-flight work not recorded)""",
    "show": """\
TOPIC: show

WHAT
  Inspect any object or ambiguous/retired name in <store> by name, role path,
  file path, full sha256, or >=8-hex prefix.

TYPICAL
  sea-reef show ./reef div-mono
  sea-reef show ./reef div-mono/main
  sea-reef show ./reef 3f2a9c01 --format=jsonl

RULES
  - For artifacts, displays sha256, size, names, derivations, and records in
    start-time order with `origin=` and tool `argv=`.
  - For ambiguous or retired names, lists all bindings with timestamps and status.
  - For records (`add`, `retire`, `derivation`, `record`), displays parsed fields;
    `record` also shows `origin:`, `argv:`, `tool-version:`, `exit:`, `start:`,
    and `outputs:`.
  - Verifies object hashes and referenced records on read.""",
    "path": """\
TOPIC: path

WHAT
  Resolve <ref> and print its object file path under <store>/objects/.

TYPICAL
  sea-reef path ./reef div-mono
  cat "$(sea-reef path ./reef div-mono)"
  sea-reef path ./reef 3f2a9c01 --format=jsonl

RULES
  - Verifies the object exists and matches its sha256 before printing the path.""",
    "tree": """\
TOPIC: tree

WHAT
  Display goals, their derivations, subgoals, and records with readings.

TYPICAL
  sea-reef tree ./reef
  sea-reef tree ./reef div-mono
  sea-reef tree ./reef --format=jsonl

RULES
  - Without <goal>, starts from named roots (sorted by name) and unnamed roots.
  - Subgoals print `source=<basename>` (if stored) and `rests-on=[...]` (if non-empty).
  - Records are sorted chronologically by `start_ms` and print `origin=` and tool `argv=`.
  - Emits a final `summary: roots=<R> goals=<G> derivations=<D> records=<M>` line.
  - Performs read checks; cycles and unknown records emit warnings without
    failing, while corrupt hashes or bad records fail with exit 1.
  - A DAG subgoal reached along multiple paths is expanded once and printed with
    `shared-ref=<goal_sha>` on subsequent occurrences.""",
    "leaves": """\
TOPIC: leaves

WHAT
  List reachable leaf goals (goals with no derivation) as `<sha256> <label>`.

TYPICAL
  sea-reef leaves ./reef
  sea-reef leaves ./reef div-mono --open
  sea-reef leaves ./reef div-mono --unrecorded --format=jsonl

RULES
  - `--open` filters to leaf goals without a `claim-holds` or `claim-fails` record.
  - `--unrecorded` filters to leaf goals that also have no claim record at all.
  - Stops at cycles (emitting a warning) and deduplicates repeated leaf shas.""",
    "runs": """\
TOPIC: runs

WHAT
  Display a per-goal overview of recorded runs in chronological (`start_ms`) order,
  showing each goal's names, parent roles (`<role>@<parent>:<rel>/<support>`), and
  every record's `reading`, `origin`, `under`, `reason`, `start`, `wall_ms`,
  `producer`, and `argv`.

TYPICAL
  sea-reef runs ./reef
  sea-reef runs ./reef div-mono
  sea-reef runs ./reef --format=jsonl""",
    "export": """\
TOPIC: export

WHAT
  Stream all reachable metadata (artifacts and records) as JSONL, one line per object.
  Note: `export` JSONL is NOT an input format to `import` (use `import <store> <other-dir>`).

TYPICAL
  sea-reef export ./reef > reef.jsonl
  sea-reef export ./reef div-mono

RULES
  - Output is always JSONL (artifacts with sha256/size/path/names; records with
    sha256/object_kind/size/record).
  - Artifact `path` is store-relative (`objects/<aa>/<rest-of-sha>`) so exports
    remain portable across hosts and store locations.
  - Read-check warnings are emitted as diagnostics; corrupt objects fail exit 1.""",
    "import": """\
TOPIC: import

WHAT
  Verify and union-merge objects and markers from another store directory <other>
  into <store> (takes a store directory, not `export` JSONL output).

TYPICAL
  sea-reef import ./reef ./remote-reef
  sea-reef import ./reef ./remote-reef --format=jsonl

RULES
  - Verifies every source object's sha256 and marker integrity before writing.
  - Existing objects and markers are checked and never overwritten.
  - Preserves retired name markers and warns `reef.ambiguous-name` if a merged
    name now points to multiple active goals.
  - Unknown record kinds/versions are copied without dropping data.""",
    "lint": """\
TOPIC: lint

WHAT
  Check full structural integrity of <store>: manifest, object hashes, markers,
  record schemas/canonical form, references, derivation non-emptiness, cycles,
  ambiguous names, and `tmp/` entries (only clear `tmp/` manually when no
  sea-reef command is running). With `--check-paths`, also run a best-effort
  heuristic scan for objects holding absolute-looking path strings (without
  modifying the store or changing exit code; capped at 64 paths per object and
  512 chars per path, emitting `truncated=true` when either cap is hit).

TYPICAL
  sea-reef lint ./reef
  sea-reef lint ./reef --check-paths
  sea-reef lint ./reef --format=jsonl

EXIT
  0  clean (zero findings)
  6  one or more findings reported (including warnings alone, e.g. `reef.stale-tmp`
     during a live `run`)
  1  store could not be opened or invalid CLI usage""",
    "eval": """\
TOPIC: eval

WHAT
  Best-effort evaluation of one root goal (or all root goals) in <store>.
  Every line of output explicitly marks itself `best-effort`.

TYPICAL
  sea-reef eval ./reef
  sea-reef eval ./reef --only=open,claim-fails
  sea-reef eval ./reef div-mono
  sea-reef eval ./reef div-mono --format=jsonl

RULES
  - Store-wide roots: `eval <store>` selects non-subgoal roots (named sorted by
    name, then unnamed), unvisited cycle entry points, and any remaining unshown
    goal in the store (named-first, then unnamed retaining parent path label)
    so every goal gets a non-alternative `node:` line. In both store-wide and
    single-goal `eval`, exit code is the worst non-alternative `node:` status
    printed (`5 > 4 > 3 > 2 > 0`; `claim-holds-under` counts on root lines
    only). `--only=<status,...>` filters displayed root trees without changing
    the exit code, and a final `summary:` line counts all roots by status.
  - Conditional holds: `claim-holds` with non-empty `under` evaluates to
    `claim-holds-under` (exit `2`), propagating through `proves` / `exact`. A
    bounded `claim-holds-under` alongside `claim-fails` yields `claim-fails`
    (exit `4`, not a conflict), whereas unconditional `claim-holds` +
    `claim-fails` yields `conflict` (exit `5`).
  - Trusts declared derivation `support` and record `reading`; it does NOT check
    tool semantics, inspect `argv` or tool outputs, or decide by itself that an
    `under` assumption is met.
  - Discharges: a derivation may declare `discharges=[<label>,...]`
    (`derive --discharges=<label>`). When all its subgoals hold, those labels
    are dropped from what the goal rests on; other labels stay. A subgoal that
    is `claim-holds-under` sets the exit code only through its root.
  - Record readings: `claim-holds`->`claim-holds` (or `claim-holds-under` if
    `under` is non-empty), `claim-fails`->`claim-fails`, `evidence`->`evidence`,
    `none`->`open` (unknown kind/version/support/reading records are skipped with
    `reef.unknown-record` on read before `eval` runs).
  - Cycle rule (SCC): any derivation one of whose subgoals lies on a cycle with
    its goal (same SCC) counts for nothing with `reef.cycle` (yielding `open`,
    `way=cycle` if no other ways remain, or `cycle-ignored=<n>` alongside another
    way). Each goal has one status and all `way=shared:<goal_sha>` back-references
    match full 64-hex SHAs on `node:` lines unambiguously (sharing applies across
    roots in one `eval` call).
  - Support rules:
      proves:  any `conflict` -> `conflict`; all `claim-holds` -> `claim-holds`;
               all hold/`claim-holds-under` -> `claim-holds-under`; all
               hold/evidence -> `evidence`; else `open` (`claim-fails` subgoals
               remain visible and drive exit 4 via unified node rule)
      refutes: any `conflict` -> `conflict`; any `claim-fails` -> `claim-fails`;
               all hold/`claim-holds-under` -> `evidence`; else `open`
      exact:   any `conflict` -> `conflict`; else combines `proves` and `refutes`
      context: `evidence` at most (never `claim-holds`, `claim-fails`, or `conflict`)
  - Combining ways on a goal: unconditional `claim-holds` + `claim-fails` ->
    `conflict` (printing both alternatives with `conflict-way=1` and
    `conflict-way=2`); subgoal `conflict` propagating through `proves`, `refutes`,
    or `exact` beats a goal's own record; else strongest wins (`conflict` >
    `claim-fails` > `claim-holds` > `claim-holds-under` > `evidence` > `open`;
    tie-breaks compare capped additive `under` then `manual+trusted+hand-declared`
    counts).
  - Shared DAG subgoals & label cap: when a subgoal is reached along multiple paths,
    it is expanded once and subsequent occurrences print `way=shared:<goal_sha>`.
    Beyond depth 32, labels anchor to `@<parent-sha8>/<role>`.
  - Read `rests-on:` to audit the basis: `tools` (executable sha256 only, full
    sha256 in jsonl), `under` (undischarged assumptions), `manual`, `trusted`,
    and `hand-declared` (manual/trusted derivations AND hand-entered
    `origin=record` tool records).

EXIT
  0  every non-alternative node holds (with root `under` discharged)
  2  root is `claim-holds-under` (holds under undischarged `under` assumptions)
  3  open or evidence (or empty store with no goals)
  4  any displayed non-alternative node is `claim-fails`
  5  any displayed non-alternative node is `conflict` (5 > 4 > 3 > 2 > 0)
  1  store/read error or invalid usage""",
}


def get_agent_guide(topic: str | None = None) -> str:
    """Return the plain-text agent guide for None (overview), 'all', or one topic."""
    if topic is None:
        return _MAIN_GUIDE
    if topic == "all":
        sections = [_MAIN_GUIDE, *(_TOPIC_GUIDES[name] for name in AGENT_TOPICS)]
        return "\n\n---\n\n".join(sections)
    guide = _TOPIC_GUIDES.get(topic)
    if guide is None:
        raise ReefError("reef.usage", f"unknown agent guide topic: {topic}")
    return guide
