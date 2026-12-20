# sea-reef Reference

sea-reef cannot certify a proof. It is tool-agnostic: it records the trail —
how each artifact was produced, what each decomposition was for, and what each
producer claimed — and checks the store's structural form. Today, an agent or
person reads the stored facts (`show`, `tree`, `export`) and decides what the
reef shows; `eval` is an untrusted best-effort convenience that follows
declared edges and producer readings on a reef you built and trust, never a
verdict.

## Promises

`sea-reef` is used on a store its user built. Within that use it promises:

1. **Facts are stored whole.** Artifacts, each tool call's `argv`, stdout,
   stderr, and exit, and producer readings are preserved as given without
   rewriting stored bytes.
2. **Form and hashes are checked on every read.** Object hashes, canonical JSON
   form, and record schemas are verified on reads as well as during `lint` and
   `import`.
3. **What display commands print is what is stored, in a form that parses
   back.** Text and JSONL outputs match stored values and escape delimiters and
   control characters so stored strings parse back without injecting fake
   fields or lines.
4. **`sea-reef` itself adds no local path.** `add` stores only the source
   file's basename, built-in producers launch tools with a bare `argv[0]`
   inside a scratch directory under `tmp/`, and `export` emits store-relative
   paths. (A tool's own `argv` options and printed outputs are stored verbatim
   and may still hold local paths.)
5. **The store is append-only.** Objects and markers are written via `tmp/` and
   atomic hard links (`objects/` and index files are never modified or deleted).

The aim is that a mistake of ours does not pass unnoticed. `sea-reef` does not
defend against a store or input built to mislead it; when it meets something
outside what it expects (a malformed store entry, an unusually large input) it
refuses or warns rather than trying to handle it. `sea-reef` does not sandbox
external tools, does not interpret tool options, and does not keep extra files a
tool writes inside the temporary scratch directory.

## Store Layout

```text
<store>/
  reef.json                        {"format":"sea-reef","version":1}
  objects/<aa>/<rest-of-sha>       raw artifacts and canonical JSON records
  names/<name>/<add-sha>           empty marker binding <name> to an add record
  retires/<name>/<retire-sha>      empty marker retiring a name->goal binding
  derivations/<goal-sha>/<sha>     empty marker for derivation <sha> of <goal>
  records/<goal-sha>/<sha>         empty marker for record <sha> about <goal>
  tmp/                             staging and scratch directory (never merged)
```

- **Append-only**: objects and index markers are staged in `tmp/`, `fsync`-ed,
  and committed via `os.link` (followed by `fsync` of the target directory).
  Filesystems without hard-link support are refused with `reef.io-error`.
  Existing files under `objects/`, `names/`, `derivations/`, and `records/`
  are never overwritten or deleted.
- **Content addressing**: every object is named by the lowercase 64-hex SHA-256
  of its exact stored bytes. Artifacts are stored as given.
- **Canonical JSON**: records (`add`, `derivation`, `record`) and every JSON
  object reached through an index marker (of any `kind` or `version`) must
  equal `json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8") + b"\n"`.
  Duplicate JSON keys and UTF-8 BOM are rejected, keys must be ASCII, floats are
  rejected, integers must fit in signed 64-bit (`[-2^63, 2^63 - 1]`; booleans
  are distinct from integers), and container nesting depth is bounded at
  `MAX_JSON_DEPTH = 64` on both write and read. Stored bytes are hashed directly
  and never re-encoded.
- **Names and references**: names use `[A-Za-z0-9._-]`, cannot start with `.` or
  `-`, and cannot consist solely of hex digits. A CLI `<ref>` accepts a full
  64-hex SHA-256, unique `>=8`-hex prefix, unique active name, derivation role
  path (`<root>/<role>[/<role>...]` using `%25`/`%2F`-encoded role segments),
  or local file path (hashed on the fly; fails loudly with `reef.dangling` if
  those bytes were never added to the store). Adding different bytes under an
  existing name warns `reef.ambiguous-name`; `show <name>` lists timed bindings,
  and `sea-reef retire` retires an old binding (to version inputs, use distinct
  names like `foo.v1`/`foo.v2`, retire stale bindings, or record supersession
  notes; re-adding previously retired bytes re-activates them).
- **Marker & classification rule**: an object is a record of kind `K` only if
  (a) its bytes are canonical JSON with `kind` `K`, and (b) a zero-byte marker
  for it sits in `K`'s index directory under the bucket its own fields name
  (`names/` for `add`, `retires/` for `retire`, `derivations/` for `derivation`,
  `records/` for `record`;
  for an unknown `kind`, any index whose bucket field matches). Any other marker
  — including one pointing at non-canonical JSON, a UTF-8 BOM, floats, big ints,
  or containers deeper than `MAX_JSON_DEPTH` — is `reef.bad-marker`: a warning
  (`; skipped`) on reads, never an error, and it changes nothing about how the
  object is read (read warnings are preserved even if name resolution later
  fails). An object with no matching zero-byte marker is an artifact, whatever
  its bytes look like; a goal with index entries of its own is shown as a goal.
  Canonical JSON objects with matching `kind` + bucket and invalid v1 schema
  fields (`reef.bad-record`), hash mismatches (`reef.hash-mismatch`), and
  missing marker targets (`reef.missing-object`) fail reads with exit code `1`
  (by design, one corrupt or schema-invalid `add` record in a scanned name
  directory fails reads loudly). `show` scans index directories linearly in
  `O(buckets)` for stray or invalid markers and emits a `reef.bad-marker`
  warning if a classified record also has `derivations/<sha>/` or
  `records/<sha>/` index entries of its own; `lint` emits a
  `reef.record-as-goal` warning if any classified record SHA is used as a goal or
  subgoal. All goal-expecting commands (`eval`, `tree`, `leaves`, `export`,
  `split`, `run`, `derive`, `record`) refuse record SHAs with `reef.bad-ref`.
  `lint` reports stray or bad markers as error findings (`reef.bad-marker`, exit
  `6`), and `import` refuses error-level `lint` findings (while warnings such
  as `reef.stale-tmp`, `reef.ambiguous-name`, `reef.cycle`,
  `reef.unknown-record`, and record-used-as-goal warnings do not block
  `import`).
- **Temporary directory (`tmp/`)**: holds atomic staging files and active `run`
  scratch directories. It is never merged by `import`, and leftover entries
  under `tmp/` should only be cleared manually when no `sea-reef` command is
  currently running against the store.
- **Union merge**: `sea-reef import <store> <other>` verifies every source
  object's SHA-256 and marker integrity before copying missing objects and
  markers.

## Record Schemas (`version: 1`)

### Glossary

- **`way`**: one justification path for a goal (a claim `record` or a `derivation`).
- **`support`**: maker-declared relationship from subgoals to parent goal (`proves`, `refutes`, `exact`, or `context`).
- **`discharges`**: optional sorted list of `under` labels that all subgoals of a derivation account for together when every subgoal holds.
- **`reading`**: producer's claim about one goal (`claim-holds`, `claim-fails`, `evidence`, `none`).
- **`under`**: sorted list of named assumptions a reading depends on (for example `unroll-bound` or `lemma-obligations`); non-empty `under` makes a hold `claim-holds-under` (exit `2`).
- **`evidence` vs `context`**: `evidence` is support short of a claim (such as clean fuzz trials; exit `3`); `context` is a derivation support whose outcome is at most `evidence`, never `claim-holds`, `claim-fails`, or `conflict`.
- **`rests-on` / `hand-declared`**: merged dependency summary on `eval` (`tools`, `under`, `manual`, `trusted`, and `hand-declared`, which counts both manual/trusted derivations and hand-entered `origin=record` tool entries).

### `add`

Binds a name to a goal artifact (storing only the source file's basename):

```json
{"goal":"<sha256>","kind":"add","name":"div-mono","source":"div-mono.mlir","time_ms":1700000000000,"version":1}
```

### `retire`

Retires an active name->goal binding without deleting any existing objects or markers:

```json
{"goal":"<sha256>","kind":"retire","name":"div-mono","reason":"superseded by v2","time_ms":1700000001000,"version":1}
```

### `derivation`

Links a `goal` to one or more `subgoals` (`[{"role": "<str>", "goal": "<sha256>", "fields": {...}}]`)
under a free-text `relation`, a maker-declared `support`, optional `notes`
(`str | null`), `outputs` (`{role: sha256}`), optional `calls`
(`[{"argv": [...], "exit": 0, "stdout": "<sha256>", "stderr": "<sha256>"}]`),
and a `producer` (`tool`, `manual`, or `trusted`). When `calls` is present, it
must be a non-empty list of objects, each with a non-empty string list `argv`,
a signed 64-bit integer `exit` (booleans rejected; always `0` in recorded
splits because a failing call aborts before writing), and full 64-hex SHA-256
`stdout` and `stderr` references to existing stored objects (unknown keys inside
a call object are ignored). Derivations omit timestamps so identical splits hash
to the same SHA-256. Split subgoals receive no names, and `sea-split-lemmas`
declares `relation="lemma-split"` and `support="exact"` as producer-declared
hints. A derivation may carry an optional `discharges` field: a non-empty
sorted list of distinct `under` labels that its subgoals account for together
(`derive --discharges=<label>`, repeatable). When every subgoal of such a
derivation holds, `eval` drops those labels from what the goal rests on; a
subgoal's own `node:` line still shows them. `sea-split-lemmas` declares
`discharges=["lemma-obligations"]` when every lemma a part rests on is itself a
part of the split. `tree`, `eval` and `show` print `discharges=[...]`.
`sea-reef split` skips using the lowest-SHA matching derivation by
`(producer.name, executed list argv, tool.sha256)`:

```json
{"calls":[{"argv":["sea-opt","--sea-split-lemmas=which=list manifest=-","-","-o","/dev/null"],"exit":0,"stderr":"<sha>","stdout":"<sha>"},{"argv":["sea-opt","--mlir-print-debuginfo","--sea-split-lemmas=which=main","-"],"exit":0,"stderr":"<sha>","stdout":"<sha>"}],"goal":"<sha256>","kind":"derivation","notes":null,"outputs":{"manifest":"<sha>"},"producer":{"argv":["sea-opt","--sea-split-lemmas=which=list manifest=-","-","-o","/dev/null"],"name":"sea-split-lemmas","tool":{"name":"sea-opt","sha256":"<bin_sha>","version":"sea-opt 0.12.0"},"type":"tool"},"relation":"lemma-split","subgoals":[{"fields":{"argv":["sea-opt","--mlir-print-debuginfo","--sea-split-lemmas=which=main","-"]},"goal":"<sub_sha>","role":"main"}],"support":"exact","version":1}
```

- `support` values:
  - `proves`: if every subgoal's claim holds, the goal's claim holds.
  - `refutes`: if any subgoal's claim fails, the goal's claim fails; if every
    subgoal's claim holds, that gives `evidence` for the goal.
  - `exact`: combines `proves` and `refutes`.
  - `context`: `evidence` at most; never `claim-holds`, `claim-fails`, or
    `conflict`.

### `record`

Records facts and a producer reading about a single `goal`:

```json
{"details":{"exit":0,"status":"unsat"},"goal":"<sha256>","host":"unlabeled","kind":"record","origin":"run","outputs":{"stderr":"<sha>","stdout":"<sha>"},"producer":{"argv":["sea-vc","--lower","--format=jsonl","-"],"name":"sea-vc","tool":{"name":"sea-vc","sha256":"<bin_sha>","version":"sea-vc 0.11.0"},"type":"tool"},"reading":"claim-holds","reason":null,"start_ms":1700000000000,"under":[],"version":1,"wall_ms":12}
```

- `reading`:
  - `claim-holds`: the producer claims the goal holds (becomes
    `claim-holds-under` in `eval` if `under` is non-empty).
  - `claim-fails`: the producer claims the goal fails (e.g., replay-confirmed
    witness).
  - `evidence`: support short of a holding claim (e.g., clean fuzz trials).
  - `none`: no claim; `reason` is required and non-empty iff `reading == "none"`
    (`null` otherwise).
- `under`: sorted list of unique non-empty assumption names reported for the
  reading. When splitting lemmas with `sea-vc`, a main part that relies on
  postconditions of sibling lemmas carries `under=["lemma-obligations"]`; `tree`
  prints `rests-on=[...]` on each split subgoal showing which sibling parts it
  depends on.
- `origin`: `"run"` (written by `sea-reef run`) or `"record"` (written by
  `sea-reef record`; optional on older v1 records, which default to
  `"record"`). `sea-reef run` skips only against `"run"` records, and `eval`
  includes `"record"` tool entries under `hand-declared`.
- `producer`:
  - `tool`: `{"type":"tool","name":...,"argv":[...],"tool":{"name":...,"version":...,"sha256":...}}`
  - `manual`: `{"type":"manual","who":...,"note":...}`
  - `trusted`: `{"type":"trusted","reason":...}`
- `details`: canonical JSON object (producer-specific, no floats, within
  `MAX_JSON_DEPTH`).
- `outputs`: `{role: sha256}` map of stored output artifacts.
- `host`, `start_ms`, `wall_ms`: host label (default `unlabeled`), UTC epoch ms,
  and elapsed ms.

**Growth rules**: unknown extra keys on known v1 records are ignored; records
with unknown `kind`, `version`, `support`, or `reading` emit
`reef.unknown-record` warnings and are skipped on read (so `eval` does not see
them), while `import` preserves them as valid objects. Unknown-kind canonical
records are accepted in any index whose bucket field matches. Canonical JSON
encoding is enforced on every object reached through an index marker regardless
of `kind` or `version`; non-canonical bytes yield `reef.bad-marker`.

## Text Line Grammar

Plain-text output follows a reversible line grammar so stored values parse back
unambiguously without injecting fields, lists, or subgoal hierarchies:

1. **Base character escaping**:
   - `\` → `\\`, `\n` → `\n`, `\r` → `\r`, `\t` → `\t`
   - C0 controls (`0x00`–`0x1F` other than `\n`/`\r`/`\t`), DEL (`0x7F`), and
     C1 controls (`0x80`–`0x9F`, including `U+0085`) → `\xNN`
   - `U+2028`, `U+2029`, surrogates (`U+D800`–`U+DFFF`), and Unicode category
     `Cf` formatting/bidi/zero-width characters (`U+061C`, `U+200B`,
     `U+200E`–`U+200F`, `U+202A`–`U+202E`, `U+2066`–`U+2069`, `U+FEFF`, etc.)
     → `\uNNNN` (or `\UNNNNNNNN` above BMP)
2. **Whole-line scalars**: single-value `key: <value>` lines (such as `store:`,
   `name:`, `goal:`, `retire:`, `source:`, `relation:`, `support:`, `origin:`,
   `producer:`, `tool:`, `tool-version:`, `notes:`, `reading:`, `reason:`,
   `host:`, `start:`, `exit:`, `path:`, `sha256:`, `kind:`, `status:`,
   `size:`, `time_ms:`, `wall_ms:`, `calls:`, `subgoals:`, `derivations:`,
   `records:`, `bindings:`, and bare `path` / `<sha> <label>` `leaves` output
   lines) and diagnostic message/note lines
   apply base escaping directly to the end of the line. To keep space-only
   strings visible and injective, a non-empty whole-line value consisting solely
   of spaces (or starting with `"`) is enclosed in `"..."` with internal `"`
   escaped as `\"`.
3. **Structured token lines and heads**: every structured output line starts with
   `<indent><head>: <positional-tokens...> <key>=<value>...`.
   - Command head forms:
     - `init` / `add` / `retire` / `derive` / `record` / `import` emit multi-line or
       single-line `key: <value>` records (and `subgoals: [...]` on `derive`;
       `path` prints bare lines; `leaves` prints `<sha256> <label>`).
     - `run`: `run: <goal8> record=<rec8> producer-reading=<r> status=<recorded|skipped> producer=<p>[ tool=<t>] under=[...] wall_ms=<ms> argv=[...][ reason=<r>]`
       (`producer=<p>` prints the bare producer name, e.g. `sea-vc`; in
       `--format=jsonl`, `run` carries `"producer"` as a string alongside a
       `"tool"` object, whereas `show`, `tree`, and `export` carry `"producer"` as a
       structured object)
     - `split`: `derivation: <sha>`, `goal: <sha>`, `relation: <r>`,
       `support: <s>`, `producer: <brief>` (`tool:<name>`), optional
       `tool: <tool.name>`, `status: recorded|skipped`,
       `created: true|false`, `subgoals: [<sub_sha>,...]` followed by
       `subgoal: <role> goal=<sha> fields=<canonical-json-token>` (every SHA is
       full 64-hex; `fields=` holds the subgoal's opaque canonical JSON `fields`
       escaped as one scalar token; in `--format=jsonl`, `"split"` carries
       `"derivation"`, `"goal"`, `"relation"`, `"support"`, structured
       `"producer"`, `"skipped"`, `"created"`, and `"subgoals"`, and each
       `"split.subgoal"` carries `"derivation"`, `"role"`, `"goal"`, and
       `"fields"`)
     - `show` (artifact summary lines, records sorted by `start_ms`):
       `derivation: <sha> relation=<r> support=<s> producer=<p>[ tool=<t>] subgoals=<n>`
       `record: <sha> reading=<r> origin=<run|record> producer=<p>[ tool=<t>][ argv=[...]]`
       (and on ambiguous/retired names: `binding: <goal_sha> add=<add_sha> time=<utc> time_ms=<ms> source=<src> status=<active|retired>[ retired=<utc> retired_ms=<ms>][ reason=<r>]`)
     - `tree`: `goal: <sha> names=[...][ cycle=true]`, `subgoal: <role> goal=<sha> names=[...][ source=<basename>][ rests-on=[...]][ shared-ref=<goal_sha>][ cycle=true]`, `derivation: <sha> relation=<r> support=<s> producer=<p>[ tool=<t>][ discharges=[...]]`, `record: <sha> reading=<r> origin=<run|record> producer=<p>[ tool=<t>][ argv=[...]] under=[...][ reason=<r>]`, followed by `summary: roots=<R> goals=<G> derivations=<D> records=<M>`
     - `runs`: `goal: <sha> names=[...] parents=[<role>@<parent>:<rel>/<support>,...]` followed by indented `  run: <rec_sha> reading=<r> origin=<run|record> under=[...][ reason=<r>] start=<utc> wall_ms=<ms> producer=<p>[ tool=<t>][ argv=[...]]`
     - `lint`: `path-check: <sha> kind=<k> paths=[...][ truncated=true]` (with `--check-paths`), `lint: ok` or `lint: <N> findings`
     - `eval`: `eval: best-effort`, `node: <label> <goal> status=<s> eval=best-effort[ conflict-way=<1|2>][ cycle-ignored=<n>] way=<w>[ support=<s>][ producer=<p>[ tool=<t>]][ discharges=[...]]` (or `way=record:... origin=<run|record> producer=<p>[ tool=<t>] under=[...][ reason=<r>]`), `status: <s> eval=best-effort goal=<label> <goal> rests-on: tools=[...] under=[...] manual=[...] trusted=[...] hand-declared=[...]`, and `summary: eval=best-effort roots=<N> claim-holds=<c0> claim-holds-under=<c1> evidence=<c2> open=<c3> claim-fails=<c4> conflict=<c5>[ shown=<M>]` (or `status: open eval=best-effort reason=no-goals` on an empty store; `tree` prints raw `subgoal: <role>` per edge, whereas `eval` prints percent-encoded path labels on `node: <label>`)
   - Scalar/key-value escaping: a positional token or `key=value` value is written
     bare iff it is non-empty and contains no whitespace, `\`, `"`, `=`, `,`, `[`,
     `]`, or base-escaped characters. Otherwise the **entire value after `=`**
     (or entire positional token) is enclosed in double quotes `"..."` with base
     escaping plus `"` → `\"` (quotes never open mid-token).
   - Sub-grammars:
     - `producer=<val>` encodes `tool:<producer.name>`, `manual:<who>`, or
       `trusted`. When `producer.type == "tool"` and
       `producer.name != producer.tool.name`, structured lines also emit
       `tool=<producer.tool.name>` (and `show` emits `tool: <tool.name>`).
     - `way=<val>` on `eval` `node:` lines is one of `derivation:<relation>`,
       `record:<rec8>`, `shared:<goal_sha>`, `cycle`, `conflict`, or `none`.
4. **Lists** (`names:`, `under:`, `subgoals:` on `derive`, `names=`, `under=`,
   `tools=`, `manual=`, `trusted=`, `hand-declared=`, `paths=`):
   - Empty list: `[]` (distinct from every 1-element list, such as `[-]`).
   - Non-empty list: `[elem1,elem2,...]`, where each element uses the scalar
     token rule above. On `eval` text `rests-on:`, `tools=[<name>@<sha12>]`,
     `manual=[...]` deduplicates author names, and
     `hand-declared=[<relation>@<sha8>]` (split on the last `@`).
5. **Path labels, full-SHA rule & back-references**:
   - **Full-SHA rule**: any printed ID that another line or reader must match
     (`eval` `node:` and `status:` `<goal>`, `way=shared:<goal_sha>`, `tree`
     `goal:`/`subgoal:`/`shared-ref=`, `show`, `leaves`) is a full 64-hex
     SHA-256. Short forms (`run: <goal8> record=<rec8>`, `way=record:<rec8>`,
     `tools=[<name>@<sha12>]`, `hand-declared=[<relation>@<sha8>]`, and
     depth-capped `@<parent-sha8>/...` labels) are display abbreviations only,
     never back-references; their full SHAs appear in `--format=jsonl` or
     `show`.
   - `eval` `label` (and JSONL `eval.node` `label`): each role segment encodes
     `%` → `%25` and `/` → `%2F` before joining with `/` (`root/role1/role2`).
     When `eval` depth exceeds `32`, labels anchor to `@<parent-sha8>/<role>` to
     keep output size linear on deep chains.
   - `shared_of`, `eval` `way=shared:<goal_sha>`, and `tree`
     `shared-ref=<goal_sha>` refer back by the full 64-hex goal SHA-256 so
     back-references remain unambiguous even under conflicts or arbitrary roles.
6. **Single-line JSON outputs** (`show` `record:` line, `export`, and
   `--format=jsonl`): the `record:` line prints the stored UTF-8 record bytes
   (never re-encoded), and DEL (`\u007f`), C1 controls (`\u0080`–`\u009f`,
   including `U+0085`), `U+2028`, `U+2029`, surrogates (`\udXXX`), and Unicode
   category `Cf` characters are escaped as `\uXXXX` (or JSON surrogate pairs
   above BMP) so `str.splitlines()` never splits a JSON line and distinct lone
   surrogates stay distinguishable.
7. **Diagnostics**:
   - Standard diagnostics print `Error: <msg> [<tag>]` or
     `Warning: <msg> [<tag>]` to stderr (`  <note>` for continuation lines).
     The stable `reef.<kind>` tag is always the final bracketed `[...]` group
     at the end of the first diagnostic line.
   - During `eval`, diagnostics print `Error (best-effort): <msg> [<tag>]`,
     `Warning (best-effort): <msg> [<tag>]`, and `  (best-effort) <note>`.

## CLI Commands and Output

| command | summary |
|---|---|
| `sea-reef init <dir>` | initialize or open a store |
| `sea-reef add <store> <file> [--name=<n>]` | store artifact bytes and bind a name |
| `sea-reef retire <store> <name> [<goal>] [--reason=<text>]` | retire an active name binding |
| `sea-reef derive <store> <goal> --relation=<t> --support=<s> [--discharges=<l>] <producer> [--producer-name=<name>] <role>=<file>...` | record a derivation and store subgoal files (with `fields.source`) |
| `sea-reef record <store> <goal> --reading=<r> <producer> [--producer-name=<name>] [--under=...] [--reason=...] [--details=<json>] [--output=<role>=<file>...]` | store an `origin=record` claim record |
| `sea-reef run <store> (<goal>... \| --leaves [<goal>...]) [--open\|--unrecorded] --producer=<p> [--jobs=<n>] [--host-label=<l>] [--rerun] -- [<tool-opts>]` | run a built-in producer (`sea-vc`, `sea-run-fuzz`) |
| `sea-reef split <store> <goal> --producer=<p> [--rerun] -- [<tool-opts>]` | run a built-in split producer (`sea-split-lemmas`) and record subgoals |
| `sea-reef show <store> <ref>` | inspect an artifact, name bindings, add/retire record, derivation, or claim record |
| `sea-reef path <store> <ref>` | print the object path under `<store>/objects/` |
| `sea-reef tree <store> [<goal>]` | display the goal, derivation, and record tree (DAG repeats use `shared-ref=<goal_sha>`, cycles mark `cycle=true`) |
| `sea-reef leaves <store> [<goal>] [--open\|--unrecorded]` | list leaf goal `<sha256> <label>` lines |
| `sea-reef runs <store> [<goal>]` | overview of runs per goal in chronological `start_ms` order |
| `sea-reef export <store> [<goal>]` | stream reachable metadata as JSONL (not an input to `import`) |
| `sea-reef import <store> <other>` | verify and union-merge `<other>` store directory into `<store>` |
| `sea-reef lint <store> [--check-paths]` | check structural integrity (and optionally run a best-effort scan for path-like strings) |
| `sea-reef eval <store> [<goal>] [--only=<status,...>]` | best-effort summary over declared edges and readings |

- **`run` / `split` output & exit codes**: `run` emits one line per goal:
  `run: <goal8> record=<rec8> producer-reading=<r> status=<recorded|skipped> producer=<p>[ tool=<t>] under=[...] wall_ms=<ms> argv=[...][ reason=<r>]`
  (skipped runs preserve the matched record's `wall_ms`),
  and exits `0` when all goals are recorded or skipped (regardless of tool exit
  status or reading), `1` on usage/store/tool-launch or per-goal read errors,
  `129` on `SIGHUP`, `130` on `SIGINT` (Ctrl-C), or `143` on `SIGTERM`
  (cancelling running tool process groups, keeping and printing any records or
  derivations committed prior to the interrupt while recording nothing for
  interrupted in-flight work, emitting a `reef.interrupted` diagnostic, and
  cleaning `tmp/`).
- **`export` lines**: emits `{"kind":"artifact","sha256":...,"size":...,"path":"objects/<aa>/<rest>","names":[...]}`
  for artifacts and `{"kind":"object","sha256":...,"object_kind":...,"size":...,"record":{...}}`
  for records.
- **`eval` JSONL fields**: `eval.node` carries `label`, `goal`, `status`,
  `way_kind`, and `shared_of` (full goal SHA when `way_kind=="shared"`), or
  `conflict_way` (`1` or `2` for alternatives of a direct conflict;
  `conflict-way=1|2` in text), and `ignored_cycles` (`cycle-ignored=<n>` in
  text when cyclic derivations were dropped alongside another way).
  `eval.status` carries `rests_on` for each root.
- **`--format=text|jsonl`**: honored by all commands (including `--help` and
  `--version`), except `export` always writes JSONL entries on stdout (with
  `--format` controlling diagnostics) and `--agent` is always plain text.

## `eval` Best-Effort Rules

- **Root selection & store-wide coverage**: when `<goal>` is given, `eval`
  evaluates that single goal artifact (refusing record SHAs with `reef.bad-ref`).
  When omitted (`eval <store>`), `eval` selects roots in order — named
  non-subgoal roots sorted by name, unnamed indexed non-subgoal roots sorted
  by SHA, and unvisited cycle entry points (named-first by name, then SHA) —
  and then promotes any remaining unshown goal in the store (named-first, then
  unnamed retaining parent role-path labels) so every goal in the store gets a
  non-alternative `node:` line. In both single-goal and store-wide `eval`, the
  exit code is the worst status across all non-alternative `node:` lines printed
  (`5 > 4 > 3 > 2 > 0`), where `claim-holds-under` counts on root lines only. `--only=<status,...>` filters displayed root trees
  without changing the exit code, and `summary:` prints root status counts.
- **Record readings & conditional holds**: `claim-holds` with empty `under` →
  `claim-holds` (exit `0`), `claim-holds` with non-empty `under` →
  `claim-holds-under` (exit `2`; a subgoal that holds under an assumption does
  not set the exit code by itself, only through its root, so an assumption
  discharged by a derivation above it leaves exit `0`), `claim-fails` →
  `claim-fails` (exit `4`),
  `evidence` → `evidence` (exit `3`), `none` → `open` (exit `3`). Records with
  unknown `kind`, `version`, `support`, or `reading` are skipped with
  `reef.unknown-record` on read before `eval` runs. Hand-entered tool records
  (`origin="record"`) are listed under `hand-declared`.
- **Cycle rule (SCC)**: any derivation one of whose subgoals lies in the same
  strongly connected component (on a cycle with its goal, including
  self-derivations) counts for nothing and emits a `reef.cycle` warning; if that
  leaves a goal with no ways, it evaluates to `open` (`way=cycle`), otherwise
  the node carries `cycle-ignored=<n>`. Each goal has a single status
  regardless of path, sharing applies across roots within one `eval` call, and
  `way=shared:<goal_sha>` back-references always match the single expanded node.
- **Support rules & tie-breaking**: follows `proves`, `refutes`, `exact`, and
  `context`; unconditional `claim-holds` + `claim-fails` on the same goal
  produces `conflict` (exit `5`) with both best alternatives shown
  (`conflict-way=1`, `conflict-way=2`), whereas `claim-holds-under` +
  `claim-fails` resolves to `claim-fails` (exit `4`, not a solver conflict);
  and subgoal `conflict` propagates through `proves`, `refutes`, and `exact`,
  overriding the parent goal's own record. When choosing among ways of equal
  status, tie-breaking compares capped additive counts (`under`, then
  `manual + trusted + hand-declared`) summed across subgoals as a fast
  best-effort approximation of union size rather than computing an exact DAG
  union at every node.

## Diagnostic Tags (`reef.<kind>`)

| tag | meaning |
|---|---|
| `reef.hash-mismatch` | object bytes do not match its SHA-256 path |
| `reef.missing-object` | index marker points to a missing object |
| `reef.bad-marker` | invalid/non-empty/wrong-bucket/non-record marker or wrong kind/goal |
| `reef.bad-record` | invalid JSON, non-canonical constraint violation, or bad v1 field |
| `reef.unknown-record` | unknown `kind`, `version`, `support`, or `reading` (warning) |
| `reef.bad-derivation` | empty subgoals or invalid derivation structure |
| `reef.dangling` | unresolved ref or missing referenced goal/output object |
| `reef.cycle` | derivation lies on a cycle in the derivation graph (warning) |
| `reef.ambiguous-name` | name resolves to multiple distinct goal SHA-256s |
| `reef.ambiguous-ref` | hex prefix matches multiple objects |
| `reef.bad-ref` | malformed reference or non-SHA string where SHA expected |
| `reef.bad-name` | invalid goal name |
| `reef.missing-file` | input file missing or not a regular file |
| `reef.bad-store` | missing/invalid `<store>/reef.json` or directory layout |
| `reef.stale-tmp` | entry found in `tmp/` during `lint` (may belong to a running command; warning) |
| `reef.record-as-goal` | classified record SHA used as a goal or subgoal (warning) |
| `reef.check-paths-skipped` | `--check-paths` skipped an object exceeding the 16 MiB scan limit (warning) |
| `reef.interrupted` | goal execution aborted because the batch was interrupted by signal |
| `reef.usage` | invalid CLI flags, non-UTF-8 arguments, or conflicting/missing options |
| `reef.run-skipped` | matching `(producer, argv, tool.sha256)` record exists (warning) |
| `reef.split-skipped` | matching `(producer, argv, tool.sha256)` derivation exists (warning) |
| `reef.split-no-lemmas` | goal contains no `sea.lemma` to split |
| `reef.split-empty` | split producer produced no subgoal parts |
| `reef.tool-error` | tool binary read, `--version`, or launch failure |
| `reef.tool-not-found` | tool binary not found in `SEA_BIN` or `PATH` |
| `reef.io-error` | host I/O error (or missing hard-link support) at store/command boundary |

## Exit Codes

| code | meaning |
|---|---|
| `0` | command succeeded; `lint` clean; `eval`: every goal's claim holds unconditionally as declared |
| `1` | usage error, missing/corrupt store, missing/bad ref, or read/tool-launch error |
| `2` | `eval`: `claim-holds-under` (holds only under non-empty `under` assumptions) |
| `3` | `eval`: `open` or `evidence` (or store has no goals) |
| `4` | `eval`: some or every goal's claim fails (`claim-fails`) |
| `5` | `eval`: `conflict` (unconditional `claim-holds` and `claim-fails` ways, or propagated subgoal conflict) |
| `6` | `lint`: one or more findings reported, including warnings alone such as `reef.stale-tmp` during a live `run` (`--check-paths` output does not alter exit code) |
| `129` | terminated by `SIGHUP` during `run` or `split` |
| `130` | interrupted by `SIGINT` (Ctrl-C) during `run`, `split`, or CLI startup |
| `141` | `BrokenPipeError` on stdout |
| `143` | terminated by `SIGTERM` during `run` or `split` |

In both store-wide `eval <store>` and single-goal `eval <store> <goal>`, the
exit code is the highest status (`5 > 4 > 3 > 2 > 0`) across all non-alternative
`node:` lines printed (`claim-holds-under` counts on root lines only).

## Known Limits

- **Tool execution is not sandboxed**: options after `--` are passed to the
  tool without interpretation except reserved producer flags (`sea-vc` reserves
  `--format` and `-`; `sea-run-fuzz` reserves `--format` and `--fuzz-out`;
  `sea-split-lemmas` reserves `--sea-split-lemmas`, `-o`, `--pass-pipeline`,
  and `-`). The
  tool runs inside an absolute temporary working directory under `<store>/tmp/`,
  inherits environment variables (except stripped profiling/logging overrides),
  and on Linux an interpreter script receives its script path as `argv[0]` from
  the kernel. Tool `argv` and stdout/stderr are stored whole (which may hold
  local paths). All files written inside the temporary scratch directory are
  discarded after the run even when named in `argv`; built-in producers classify
  solely from stdout/exit code. Run `sea-reef lint <store> --check-paths`
  before sharing a store for a best-effort heuristic scan (`file:///...`,
  multi-segment `/...`, `~.../...`, and Windows drive paths `C:\...`; excludes
  exact `/dev/null` used by `sea-split-lemmas`, and may miss attached flags such
  as `-I/abs/path`, single-segment `/tmp`, or UNC paths). `--check-paths` caps
  output at 64 distinct paths per object and 512 characters per path, emitting
  `truncated=true` (on text `path-check:` lines and JSONL `lint.path` objects)
  when either cap is hit, and skips scanning objects larger than 16 MiB with
  a `reef.check-paths-skipped` warning.
- **Signal handling & process bounds**: `run` and `split` respect inherited
  `SIG_IGN` (such as `nohup` ignoring `SIGHUP`), cancel active tool process
  groups non-destructively via a single guard around work and store commit,
  flush only committed records, and abort a wedged output flush on a second
  signal. Detached grandchildren that leave the tool's process group are not
  killed, and binary hash-to-exec on tool launch has an inherent TOCTOU window
  if the binary is modified mid-run.
- **`tool.sha256` hashes only the executable binary**: dynamically linked
  solver libraries (for example `libz3`) are not hashed. Upgrading a shared
  library without changing the tool binary yields the same `tool.sha256` and
  still triggers `reef.run-skipped` unless `--rerun` is passed.
- **`eval` is untrusted best-effort**: it trusts declared `support` and
  producer `reading` values, does not inspect tool options or raw outputs, and
  does not work out by itself which `under` assumptions are met: it removes an
  assumption only where a derivation declares it in `discharges`. On a goal, a `conflict` on a subgoal
  propagates up through `proves`, `refutes`, and `exact` derivations and beats
  the goal's own record.
- **`export` contains no artifact bytes**: exported `artifact` entries carry
  store-relative paths (`objects/<aa>/<rest>`); a strict checker inspecting
  artifact contents needs access to `<store>/objects/` as well.
