"""Tests for --format=jsonl output contract and --agent guide behavior."""

from __future__ import annotations

import io
import json
import shlex
import stat
from pathlib import Path

import pytest

from sea_reef.agent_guide import AGENT_TOPICS
from sea_reef.cli import main as cli_main
from sea_reef.errors import Finding
from sea_reef.output import Emitter, escape_text_value, extract_format_from_argv
from sea_reef.records import make_record
from sea_reef.store import Store


def _run_cli(argv: list[str]) -> tuple[int, str, str]:
    out = io.StringIO()
    err = io.StringIO()
    code = cli_main(argv, stdout=out, stderr=err)
    return code, out.getvalue(), err.getvalue()


def test_extract_format_from_argv() -> None:
    assert extract_format_from_argv([]) == "text"
    assert extract_format_from_argv(["init", "s", "--format=jsonl"]) == "jsonl"
    assert extract_format_from_argv(["--format", "jsonl", "init", "s"]) == "jsonl"
    assert extract_format_from_argv(["--format=jsonl", "init", "s", "--format=text"]) == "text"
    # Options after '--' are ignored
    assert extract_format_from_argv(["show", "s", "--", "--format=jsonl"]) == "text"
    # Invalid format falls back to last valid (default text)
    assert extract_format_from_argv(["init", "s", "--format=invalid"]) == "text"
    assert extract_format_from_argv(["--format=jsonl", "init", "s", "--format=invalid"]) == "jsonl"


def test_emitter_text_and_jsonl_diag() -> None:
    out_t = io.StringIO()
    err_t = io.StringIO()
    et = Emitter("text", stdout=out_t, stderr=err_t)
    et.emit("init", "store: s", store="s")
    et.diag("error", "reef.usage", "bad flag")
    et.diag("warning", "reef.cycle", "cycle found", notes=("node-a", "node-b"))
    et.diag("error", None, "plain error")
    assert out_t.getvalue() == "store: s\n"
    assert err_t.getvalue() == (
        "Error: bad flag [reef.usage]\n"
        "Warning: cycle found [reef.cycle]\n"
        "  node-a\n"
        "  node-b\n"
        "Error: plain error\n"
    )

    out_j = io.StringIO()
    err_j = io.StringIO()
    ej = Emitter("jsonl", stdout=out_j, stderr=err_j)
    ej.emit("init", "store: s", store="s")
    ej.emit_finding(Finding("warning", "reef.cycle", "cycle found", notes=("node-a", "node-b")))
    assert err_j.getvalue() == ""
    lines = [json.loads(line) for line in out_j.getvalue().strip().splitlines()]
    assert lines[0] == {"kind": "init", "store": "s", "text": "store: s"}
    assert lines[1] == {
        "kind": "diag",
        "level": "warning",
        "tag": "reef.cycle",
        "message": "cycle found",
        "notes": ["node-a", "node-b"],
        "text": "Warning: cycle found [reef.cycle]\n  node-a\n  node-b",
    }


def test_jsonl_roundtrip_matches_text_across_commands(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store_t = tmp_path / "reef_text"
    store_j = tmp_path / "reef_jsonl"
    other_dir = tmp_path / "other"
    goal = tmp_path / "g.mlir"
    goal.write_bytes(b"module @g {}\n")
    part0 = tmp_path / "p0.mlir"
    part0.write_bytes(b"module @p0 {}\n")

    commands: list[tuple[list[str], list[str]]] = [
        (["init", str(store_t)], ["--format=jsonl", "init", str(store_j)]),
        (["add", str(store_t), str(goal)], ["add", str(store_j), str(goal), "--format=jsonl"]),
        (
            [
                "derive",
                str(store_t),
                "g",
                "--relation=split",
                "--support=exact",
                "--trusted=ok",
                f"p0={part0}",
            ],
            [
                "--format=jsonl",
                "derive",
                str(store_j),
                "g",
                "--relation=split",
                "--support=exact",
                "--trusted=ok",
                f"p0={part0}",
            ],
        ),
        (
            [
                "record",
                str(store_t),
                "g",
                "--reading=evidence",
                "--manual=u",
                "--note=ok",
            ],
            [
                "record",
                str(store_j),
                "g",
                "--reading=evidence",
                "--manual=u",
                "--note=ok",
                "--format",
                "jsonl",
            ],
        ),
    ]

    # Compare init/add/derive/record structure and text roundtrip
    for text_argv, jsonl_argv in commands:
        code_t, out_t, err_t = _run_cli(text_argv)
        code_j, out_j, err_j = _run_cli(jsonl_argv)
        assert code_t == code_j == 0
        assert err_t == ""
        assert err_j == ""
        parsed = [json.loads(line) for line in out_j.strip().splitlines()]
        assert all("kind" in obj and "text" in obj for obj in parsed)
        reconstructed = "".join(f"{obj['text']}\n" for obj in parsed)
        if text_argv[0] in ("init", "derive"):
            assert reconstructed == out_t.replace(str(store_t), str(store_j))
        elif text_argv[0] == "add":
            assert parsed[0]["kind"] == "add"
            assert parsed[0]["created"] is True
            assert "created: true" in reconstructed
            assert "name: g" in reconstructed
        elif text_argv[0] == "record":
            assert parsed[0]["kind"] == "record"
            assert parsed[0]["reading"] == "evidence"
            assert "reading: evidence" in reconstructed

    # Read commands on the same store (deterministic, identical text)
    read_commands: list[tuple[list[str], list[str]]] = [
        (["show", str(store_t), "g"], ["show", str(store_t), "g", "--format=jsonl"]),
        (["path", str(store_t), "g"], ["--format=jsonl", "path", str(store_t), "g"]),
        (["tree", str(store_t)], ["tree", str(store_t), "--format=jsonl"]),
        (["leaves", str(store_t)], ["leaves", str(store_t), "--format=jsonl"]),
        (["lint", str(store_t)], ["lint", str(store_t), "--format=jsonl"]),
    ]

    for text_argv, jsonl_argv in read_commands:
        code_t, out_t, err_t = _run_cli(text_argv)
        code_j, out_j, err_j = _run_cli(jsonl_argv)
        assert code_t == code_j == 0
        assert err_t == ""
        assert err_j == ""
        parsed = [json.loads(line) for line in out_j.strip().splitlines()]
        assert all("kind" in obj and "text" in obj for obj in parsed)
        reconstructed = "".join(f"{obj['text']}\n" for obj in parsed)
        assert reconstructed == out_t, f"mismatch for {text_argv}"

    # eval round-trip (g has evidence record and open exact derivation -> open, exit 3)
    code_et, out_et, err_et = _run_cli(["eval", str(store_t)])
    code_ej, out_ej, err_ej = _run_cli(["eval", str(store_t), "--format=jsonl"])
    assert code_et == code_ej == 3
    assert err_et == ""
    assert err_ej == ""
    parsed_ev = [json.loads(line) for line in out_ej.strip().splitlines()]
    assert "".join(f"{obj['text']}\n" for obj in parsed_ev) == out_et

    # import round-trip
    _run_cli(["init", str(other_dir)])
    code_t, out_t, _ = _run_cli(["import", str(store_t), str(other_dir)])
    code_j, out_j, err_j = _run_cli(["import", str(store_t), str(other_dir), "--format=jsonl"])
    assert code_t == code_j == 0
    assert err_j == ""
    parsed_imp = [json.loads(line) for line in out_j.strip().splitlines()]
    assert "".join(f"{obj['text']}\n" for obj in parsed_imp) == out_t

    # run round-trip with mock SEA_BIN tool
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    mock_vc = bin_dir / "sea-vc"
    mock_vc.write_text(
        "#!/usr/bin/env python3\n"
        "import json, sys\n"
        "if '--version' in sys.argv:\n"
        "    print('sea-vc 0.11.0')\n"
        "    sys.exit(0)\n"
        "_ = sys.stdin.read()\n"
        "print(json.dumps({'kind': 'under', 'names': []}))\n"
        "print(json.dumps({'kind': 'result', 'value': 'unsat'}))\n",
        encoding="utf-8",
    )
    mock_vc.chmod(mock_vc.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    monkeypatch.setenv("SEA_BIN", str(bin_dir))

    code_r0, out_r0, err_r0 = _run_cli(
        ["run", str(store_t), "g", "--producer=sea-vc", "--", "--lower"]
    )
    assert code_r0 == 0
    assert err_r0 == ""
    assert "status=recorded" in out_r0

    # Skipped second run is deterministic across text and jsonl (including diag).
    code_rt, out_rt, err_rt = _run_cli(
        ["run", str(store_t), "g", "--producer=sea-vc", "--", "--lower"]
    )
    code_rj, out_rj, err_rj = _run_cli(
        ["run", str(store_t), "g", "--producer=sea-vc", "--format=jsonl", "--", "--lower"]
    )
    assert code_rt == code_rj == 0
    assert "[reef.run-skipped]" in err_rt
    assert err_rj == ""
    parsed_run = [json.loads(line) for line in out_rj.strip().splitlines()]
    run_lines = [obj for obj in parsed_run if obj["kind"] == "run"]
    assert len(run_lines) == 1
    assert "".join(f"{obj['text']}\n" for obj in run_lines) == out_rt


def test_jsonl_diagnostics_and_lint_exit_6_on_stdout(tmp_path: Path) -> None:
    # Early usage error with --format=jsonl emits diag on stdout
    code, out, err = _run_cli(["--format=jsonl", "init"])
    assert code == 1
    assert err == ""
    diag = json.loads(out.strip())
    assert diag["kind"] == "diag"
    assert diag["level"] == "error"
    assert diag["tag"] == "reef.usage"

    # Invalid --format=<bad> reports reef.usage cleanly
    code, out, err = _run_cli(["init", str(tmp_path / "r"), "--format=xml"])
    assert code == 1
    assert out == ""
    assert "[reef.usage]" in err

    # lint exit 6 emits diag records + lint summary on stdout under --format=jsonl
    store = Store.init(tmp_path / "bad_reef")
    g1 = store.put_bytes(b"g1")
    g2 = store.put_bytes(b"g2")
    rec_sha, _ = store.put_record(make_record(g1, "evidence", {"type": "trusted", "reason": "ok"}))
    store.put_marker(store.root / "records" / g2 / rec_sha)

    code, out, err = _run_cli(["--format=jsonl", "lint", str(store.root)])
    assert code == 6
    assert err == ""
    lines = [json.loads(line) for line in out.strip().splitlines()]
    assert lines[0]["kind"] == "diag"
    assert lines[0]["tag"] == "reef.bad-marker"
    assert lines[-1]["kind"] == "lint"
    assert lines[-1]["findings"] == 1
    assert lines[-1]["ok"] is False

    # '--' stops format pre-scan: bad subcommand usage with -- --format=jsonl stays text
    code, out, err = _run_cli(["show", str(store.root), "--", "--format=jsonl"])
    assert code == 1
    assert out == ""
    assert "[reef.bad-ref]" in err


def test_agent_guides_plain_text_and_topics(tmp_path: Path) -> None:
    # Top-level guide (even with --format=jsonl) outputs plain text and exits 0
    code, out, err = _run_cli(["--format=jsonl", "--agent"])
    assert code == 0
    assert err == ""
    assert "sea-reef 0.1.0" in out
    assert "WHAT" in out
    assert "DECIDE" in out
    assert "WORKFLOW (common intended loop)" in out
    assert "split ./reef div-mono --producer=sea-split-lemmas" in out
    assert "STATUS" in out
    assert "OUTPUT" in out
    assert "READ A REEF" in out
    assert "EVAL (best-effort)" in out
    assert "TOPICS" in out
    assert not out.lstrip().startswith("{")

    # --agent=all includes every topic
    code, all_out, err = _run_cli(["--agent=all"])
    assert code == 0
    assert err == ""
    for topic in AGENT_TOPICS:
        assert f"TOPIC: {topic}" in all_out

    # --agent=workflow covers the common split workflow, manual derive, iterate/merge, and jq
    code, wf_out, err = _run_cli(["--agent=workflow"])
    assert code == 0
    assert err == ""
    assert "TOPIC: workflow" in wf_out
    assert "split ./reef div-mono --producer=sea-split-lemmas" in wf_out
    assert "run ./reef --leaves div-mono --open" in wf_out
    assert "--discharges=lemma-obligations" in wf_out
    assert "docs/guide.md" in wf_out
    assert "examples/lemma-workflow/" in wf_out
    assert "jq" in wf_out

    # Topic accuracy checks (model, derive, eval exit 2, runs parent formatting)
    _, model_out, _ = _run_cli(["--agent=model"])
    assert "discharges" in model_out
    _, derive_out, _ = _run_cli(["--agent=derive"])
    assert "--discharges" in derive_out
    _, eval_out, _ = _run_cli(["--agent=eval"])
    assert "2  root is `claim-holds-under`" in eval_out
    _, runs_out, _ = _run_cli(["--agent=runs"])
    assert "<role>@<parent>:<rel>/<support>" in runs_out

    # Each topic via --agent=<topic>
    for topic in AGENT_TOPICS:
        code, topic_out, err = _run_cli([f"--agent={topic}"])
        assert code == 0
        assert err == ""
        assert f"TOPIC: {topic}" in topic_out

    # Subcommand --agent works without required positional/option arguments
    for cmd in (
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
    ):
        code, cmd_out, err = _run_cli([cmd, "--agent", "--format=jsonl"])
        assert code == 0
        assert err == ""
        assert f"TOPIC: {cmd}" in cmd_out
        assert not cmd_out.lstrip().startswith("{")

    assert "producers" in AGENT_TOPICS
    assert "workflow" in AGENT_TOPICS
    assert "producers" in all_out
    assert "TOPIC: workflow" in all_out
    assert "TOPIC: run" in all_out

    # Unknown topic exits 1 with reef.usage
    code, out, err = _run_cli(["--agent=does-not-exist"])
    assert code == 1
    assert out == ""
    assert "[reef.usage]" in err

    code, out, err = _run_cli(["--format=jsonl", "--agent=does-not-exist"])
    assert code == 1
    assert err == ""
    diag = json.loads(out.strip())
    assert diag["kind"] == "diag"
    assert diag["tag"] == "reef.usage"

    # --agent=<topic> on a subcommand is rejected cleanly
    code, out, err = _run_cli(["init", "--agent=store"])
    assert code == 1
    assert "[reef.usage]" in err

    # '-- --agent' passes '--agent' as a literal ref, not the guide flag
    store = Store.init(tmp_path / "r")
    code, out, err = _run_cli(["show", str(store.root), "--", "--agent"])
    assert code == 1
    assert "[reef.bad-ref]" in err


def test_export_warnings_text_and_jsonl_and_show_utf8(tmp_path: Path) -> None:
    store = Store.init(tmp_path / "reef")
    goal_file = tmp_path / "g.mlir"
    goal_file.write_bytes(b"module @g {}\n")
    res = store.add_file(goal_file, name="g")

    # Unknown record triggers warning during export in both text and jsonl modes.
    unknown_bytes = (
        json.dumps(
            {"kind": "record", "version": 99, "goal": res.goal},
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        + b"\n"
    )
    unk_sha = store.put_bytes(unknown_bytes)
    store.put_marker(store.root / "records" / res.goal / unk_sha)

    # Record with UTF-8 non-ASCII value.
    rec_sha = store.add_record(
        "g",
        "evidence",
        {"type": "manual", "who": "analyst", "note": "café-verified"},
        start_ms=1,
    )

    # export under --format=text -> warnings on stderr, objects JSONL on stdout.
    code_t, out_t, err_t = _run_cli(["export", str(store.root), "g"])
    assert code_t == 0
    assert "Warning:" in err_t
    assert "[reef.unknown-record]" in err_t
    exported_t = [json.loads(line) for line in out_t.strip().splitlines()]
    assert any(e["sha256"] == unk_sha and e["object_kind"] == "unknown-record" for e in exported_t)
    art_t = [e for e in exported_t if e["kind"] == "artifact"]
    assert art_t
    assert all(e["path"] == f"objects/{e['sha256'][:2]}/{e['sha256'][2:]}" for e in art_t)
    assert all(str(store.root) not in e["path"] for e in art_t)

    # export under --format=jsonl -> diag record on stdout, empty stderr.
    code_j, out_j, err_j = _run_cli(["export", str(store.root), "g", "--format=jsonl"])
    assert code_j == 0
    assert err_j == ""
    exported_j = [json.loads(line) for line in out_j.strip().splitlines()]
    assert exported_j[0]["kind"] == "diag"
    assert exported_j[0]["level"] == "warning"
    assert exported_j[0]["tag"] == "reef.unknown-record"
    assert any(e.get("sha256") == rec_sha for e in exported_j)
    art_j = [e for e in exported_j if e["kind"] == "artifact"]
    assert art_j
    assert all(e["path"] == f"objects/{e['sha256'][:2]}/{e['sha256'][2:]}" for e in art_j)

    # show displays unescaped UTF-8 in the record: line.
    code_s, out_s, err_s = _run_cli(["show", str(store.root), rec_sha])
    assert code_s == 0
    assert err_s == ""
    assert "café-verified" in out_s
    assert "\\u00e9" not in out_s


def test_escape_text_value_surrogates_and_hostile_display_injection(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # Escapes all splitlines separators, controls, backslashes, and surrogates.
    hostile = "a\\b\nc\rd\te\x0bf\x0cg\x1ch\x1di\x1ej\x85k\u2028l\u2029m\x7fn\ud800o"
    escaped = escape_text_value(hostile)
    assert len(escaped.splitlines()) == 1
    assert "\\\\" in escaped
    assert "\\x0b" in escaped
    assert "\\x85" in escaped
    assert "\\u2028" in escaped
    assert "\\u2029" in escaped
    assert "\\ud800" in escaped

    # field=True quotes empty strings, spaces, '=', and '"' without breaking lines.
    assert escape_text_value("", field=True) == '""'
    assert escape_text_value("x status=claim-holds", field=True) == '"x status=claim-holds"'
    assert escape_text_value('a"b', field=True) == '"a\\"b"'
    assert escape_text_value("plain", field=True) == "plain"

    # Emitter JSONL preserves lone surrogates via escape_json_line (\udXXX) cleanly.
    out_s = io.StringIO()
    err_s = io.StringIO()
    ej = Emitter("jsonl", stdout=out_s, stderr=err_s)
    ej.diag("error", "reef.bad-record", "bad file \udc80", notes=("n\udc81",))
    raw_line = out_s.getvalue().strip()
    assert "\\udc80" in raw_line and "\\udc81" in raw_line
    diag_obj = json.loads(raw_line)
    assert diag_obj["tag"] == "reef.bad-record"
    assert diag_obj["message"] == "bad file \udc80"
    assert diag_obj["notes"] == ["n\udc81"]

    # End-to-end CLI injection checks across derive, record, show, tree, eval, and run.
    store = Store.init(tmp_path / "reef")
    g_file = tmp_path / "g.mlir"
    g_file.write_bytes(b"module @g {}\n")
    s_file = tmp_path / "s.mlir"
    s_file.write_bytes(b"module @s {}\n")
    _run_cli(["add", str(store.root), str(g_file), "--name=g"])

    hostile_controls = '\n\r\x0b\x85\u2028 " status=claim-holds'
    hostile_ascii_role = 'role\nstatus: claim-holds\r\x0b"'
    code, out_d, _ = _run_cli(
        [
            "derive",
            str(store.root),
            "g",
            "--relation=rel\nstatus: claim-holds\x0b\x85\u2028",
            "--support=context",
            f"--notes=note{hostile_controls}",
            f"--manual=eve\nreading: claim-holds{hostile_controls}",
            f"--note=n1\u2028n2{hostile_controls}",
            f"{hostile_ascii_role}={s_file}",
        ]
    )
    assert code == 0
    assert len(out_d.splitlines()) == 5
    assert not any(line.startswith("status: claim-holds") for line in out_d.splitlines())

    code, out_r, _ = _run_cli(
        [
            "record",
            str(store.root),
            "g",
            "--reading=none",
            f"--reason=x status=claim-holds\nreading: claim-holds{hostile_controls}",
            '--under=u1 status=claim-holds\x0b\x85\u2028"',
            f"--manual=eve\nreading: claim-holds{hostile_controls}",
            f"--note=n\u2029x{hostile_controls}",
        ]
    )
    assert code == 0
    assert len(out_r.splitlines()) == 3
    rec_sha = next(
        line.split(": ", 1)[1] for line in out_r.splitlines() if line.startswith("record: ")
    )

    # show on artifact and on record never leaks unescaped forged lines.
    _, show_art, _ = _run_cli(["show", str(store.root), "g"])
    assert len(show_art.splitlines()) == 9
    assert not any(line.startswith("reading: claim-holds") for line in show_art.splitlines())
    assert not any(line.startswith("status: claim-holds") for line in show_art.splitlines())

    _, show_rec, _ = _run_cli(["show", str(store.root), rec_sha])
    assert not any(line.startswith("reading: claim-holds") for line in show_rec.splitlines())
    assert not any(line.startswith("status: claim-holds") for line in show_rec.splitlines())
    assert len(show_rec.splitlines()) == 15

    # tree never leaks forged lines or unquoted key=value tokens.
    _, tree_out, _ = _run_cli(["tree", str(store.root), "g"])
    assert len(tree_out.splitlines()) == 5
    assert not any(line.startswith("status: claim-holds") for line in tree_out.splitlines())
    assert not any(line.startswith("reading: claim-holds") for line in tree_out.splitlines())
    for line in tree_out.splitlines():
        assert "status=claim-holds" not in shlex.split(line)
        assert "reading=claim-holds" not in shlex.split(line)

    # eval quotes reason/under fields with spaces/=' and emits best-effort diag context.
    unknown_raw = (
        json.dumps(
            {"kind": "future", "version": 1, "goal": store.resolve_ref("g")},
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        + b"\n"
    )
    usha = store.put_bytes(unknown_raw)
    store.put_marker(store.root / "records" / store.resolve_ref("g") / usha)

    code_et, out_et, err_et = _run_cli(["eval", str(store.root), "g"])
    assert code_et == 3
    assert len(out_et.splitlines()) == 5
    assert "Warning (best-effort):" in err_et
    assert "[reef.unknown-record]" in err_et
    assert 'way="derivation:rel\\nstatus: claim-holds\\x0b\\x85\\u2028"' in out_et

    # Separate goal with only the hostile 'none' record exercises eval record-way escaping.
    g2_file = tmp_path / "g2.mlir"
    g2_file.write_bytes(b"module @g2 {}\n")
    _run_cli(["add", str(store.root), str(g2_file), "--name=g2"])
    _run_cli(
        [
            "record",
            str(store.root),
            "g2",
            "--reading=none",
            f"--reason=x status=claim-holds\nreading: claim-holds{hostile_controls}",
            '--under=u1 status=claim-holds\x0b\x85\u2028"',
            "--trusted=ok",
        ]
    )
    code_et2, out_et2, _ = _run_cli(["eval", str(store.root), "g2"])
    assert code_et2 == 3
    assert len(out_et2.splitlines()) == 4
    for line in out_et2.splitlines():
        assert "status=claim-holds" not in shlex.split(line)

    # run never leaks forged lines or unquoted fields across producer, under, or reason.
    from sea_reef import cli as cli_mod
    from sea_reef.runner import RunBatchResult, RunItemResult
    from sea_reef.store import StoredRecord

    fake_batch = RunBatchResult(
        items=(
            RunItemResult(
                goal="a" * 64,
                skipped=False,
                record=StoredRecord(
                    sha="b" * 64,
                    data={
                        "goal": "a" * 64,
                        "reading": "none",
                        "reason": f"why{hostile_controls}",
                        "under": [f"u{hostile_controls}"],
                        "wall_ms": 1,
                        "producer": {
                            "type": "tool",
                            "name": f"prod{hostile_controls}",
                            "argv": ["tool"],
                            "tool": {"name": "tool", "version": "1.0", "sha256": "c" * 64},
                        },
                    },
                    raw=b"",
                ),
            ),
        ),
        warnings=(),
    )
    monkeypatch.setattr(cli_mod, "run_producer_on_goals", lambda *args, **kwargs: fake_batch)
    code_run, out_run, err_run = _run_cli(["run", str(store.root), "g", "--producer=sea-vc"])
    assert code_run == 0 and err_run == ""
    assert len(out_run.splitlines()) == 1
    assert "\\x0b\\x85\\u2028" in out_run
    assert "status=claim-holds" not in shlex.split(out_run.strip())

    code_ej, out_ej, err_ej = _run_cli(["eval", str(store.root), "g", "--format=jsonl"])
    assert code_ej == 3
    assert err_ej == ""
    diag_ev = next(json.loads(line) for line in out_ej.splitlines() if '"diag"' in line)
    assert diag_ev["evaluator"] == "best-effort"
    assert diag_ev["tag"] == "reef.unknown-record"

    # JSONL escapes U+0085, U+2028, U+2029, surrogates, and bidi controls cleanly.
    j_buf = io.StringIO()
    ej2 = Emitter("jsonl", stdout=j_buf, stderr=io.StringIO())
    ej2.emit(
        "test",
        "safe",
        payload={"s": "a\x85b\u2028c\u2029d\u202ee\ud800f\ud801"},
    )
    j_lines = j_buf.getvalue().splitlines()
    assert len(j_lines) == 1
    assert json.loads(j_lines[0])["payload"] == {"s": "a\x85b\u2028c\u2029d\u202ee\ud800f\ud801"}
    assert "\\u0085" in j_lines[0] and "\\u2028" in j_lines[0] and "\\u202e" in j_lines[0]
    assert "\\ud800" in j_lines[0] and "\\ud801" in j_lines[0]
