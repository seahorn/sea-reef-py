"""End-to-end tests for sea-reef CLI commands and error handling."""

from __future__ import annotations

import io
import json
import os
import stat
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from sea_reef import main as entry_main
from sea_reef.canonical import encode_canonical_json, sha256_bytes
from sea_reef.cli import main as cli_main
from sea_reef.records import make_record
from sea_reef.store import Store, SubgoalInput


def _run_cli(argv: list[str]) -> tuple[int, str, str]:
    out = io.StringIO()
    err = io.StringIO()
    code = cli_main(argv, stdout=out, stderr=err)
    return code, out.getvalue(), err.getvalue()


def _parse_kv(text: str) -> dict[str, str]:
    result: dict[str, str] = {}
    for line in text.strip().splitlines():
        if ": " in line:
            key, val = line.split(": ", 1)
            result[key] = val
    return result


def test_full_workflow_text_mode(tmp_path: Path) -> None:
    store_dir = tmp_path / "reef"
    other_dir = tmp_path / "other"

    goal_file = tmp_path / "div-mono.mlir"
    goal_file.write_bytes(b"module @div_mono {}\n")
    part0 = tmp_path / "part0.mlir"
    part0.write_bytes(b"module @part0 {}\n")
    part1 = tmp_path / "part1.mlir"
    part1.write_bytes(b"module @part1 {}\n")
    vc_out = tmp_path / "vc.stdout"
    vc_out.write_bytes(b'{"status":"unsat"}\n')
    split_err = tmp_path / "split.stderr"
    split_err.write_bytes(b"split ok\n")
    argv_file = tmp_path / "argv.json"
    argv_file.write_text(
        json.dumps(["sea-vc", "--solver=z3", "--format=jsonl", "-"]),
        encoding="utf-8",
    )
    details_file = tmp_path / "details.json"
    details_file.write_text(
        json.dumps({"status": "unsat", "exit": 0}),
        encoding="utf-8",
    )
    tool_sha = sha256_bytes(b"fake-tool-binary")

    # init
    code, out, err = _run_cli(["init", str(store_dir)])
    assert code == 0
    assert err == ""
    assert _parse_kv(out)["store"] == str(store_dir)

    # idempotent init
    code, out, err = _run_cli(["init", str(store_dir)])
    assert code == 0
    assert err == ""

    # add
    code, out, err = _run_cli(["add", str(store_dir), str(goal_file)])
    assert code == 0
    assert err == ""
    add_kv = _parse_kv(out)
    assert add_kv["name"] == "div-mono"
    assert add_kv["created"] == "true"
    goal_sha = add_kv["goal"]
    assert goal_sha == sha256_bytes(goal_file.read_bytes())

    # idempotent re-add
    code, out, err = _run_cli(["add", str(store_dir), str(goal_file), "--name=div-mono"])
    assert code == 0
    assert _parse_kv(out)["created"] == "false"

    # derive (manual)
    code, out, err = _run_cli(
        [
            "derive",
            str(store_dir),
            "div-mono",
            "--relation=assert-split",
            "--support=exact",
            "--manual=analyst",
            "--note=split assertions",
            f"--output=stderr={split_err}",
            f"part0={part0}",
            f"part1={part1}",
        ]
    )
    assert code == 0
    assert err == ""
    deriv_kv = _parse_kv(out)
    deriv_sha = deriv_kv["derivation"]
    assert deriv_kv["subgoals"].startswith("[") and deriv_kv["subgoals"].endswith("]")
    sub_shas = deriv_kv["subgoals"][1:-1].split(",")
    assert len(sub_shas) == 2

    # derive (trusted) on a second store for import
    assert _run_cli(["init", str(other_dir)])[0] == 0
    extra_goal = tmp_path / "extra.mlir"
    extra_goal.write_bytes(b"module @extra {}\n")
    assert _run_cli(["add", str(other_dir), str(extra_goal)])[0] == 0
    code, _, err = _run_cli(
        [
            "record",
            str(other_dir),
            "extra",
            "--reading=evidence",
            "--trusted=accepted-axiom",
        ]
    )
    assert code == 0
    assert err == ""

    # leaves before recording part1
    code, out, err = _run_cli(["leaves", str(store_dir), "div-mono"])
    assert code == 0
    assert err == ""
    assert out.strip().splitlines() == [
        f"{sub_shas[0]} div-mono/part0",
        f"{sub_shas[1]} div-mono/part1",
    ]

    code, out, err = _run_cli(["leaves", str(store_dir), "div-mono", "--unrecorded"])
    assert code == 0
    assert out.strip().splitlines() == [
        f"{sub_shas[0]} div-mono/part0",
        f"{sub_shas[1]} div-mono/part1",
    ]

    # record (tool) on part0
    code, out, err = _run_cli(
        [
            "record",
            str(store_dir),
            sub_shas[0][:10],
            "--reading=claim-holds",
            "--tool=sea-vc",
            "--tool-version=0.1.0",
            f"--tool-sha256={tool_sha}",
            f"--argv-file={argv_file}",
            "--under=addr0-is-null,inbounds",
            f"--details={details_file}",
            f"--output=stdout={vc_out}",
            "--host-label=worker-1",
            "--wall-ms=42",
        ]
    )
    assert code == 0
    assert err == ""
    rec_kv = _parse_kv(out)
    assert rec_kv["reading"] == "claim-holds"
    rec_sha = rec_kv["record"]

    # leaves --unrecorded now excludes part0
    code, out, err = _run_cli(["leaves", str(store_dir), "div-mono", "--unrecorded"])
    assert code == 0
    assert out.strip().splitlines() == [f"{sub_shas[1]} div-mono/part1"]

    # record (manual, reading=none with reason) on part1
    code, out, err = _run_cli(
        [
            "record",
            str(store_dir),
            sub_shas[1],
            "--reading=none",
            "--reason=timeout",
            "--manual=analyst",
            "--note=timed out",
        ]
    )
    assert code == 0
    assert err == ""

    # show artifact & show record & show derivation
    code, out, err = _run_cli(["show", str(store_dir), "div-mono"])
    assert code == 0
    assert err == ""
    assert f"sha256: {goal_sha}" in out
    assert "kind: artifact" in out
    assert "names: [div-mono]" in out

    code, out, err = _run_cli(["show", str(store_dir), rec_sha])
    assert code == 0
    assert "kind: record" in out
    assert "reading: claim-holds" in out
    assert "under: [addr0-is-null,inbounds]" in out

    code, out, err = _run_cli(["show", str(store_dir), deriv_sha[:12]])
    assert code == 0
    assert "kind: derivation" in out
    assert "relation: assert-split" in out

    # path
    code, out, err = _run_cli(["path", str(store_dir), "div-mono"])
    assert code == 0
    assert err == ""
    expected_path = store_dir / "objects" / goal_sha[:2] / goal_sha[2:]
    assert out.strip() == str(expected_path)

    # tree
    code, out, err = _run_cli(["tree", str(store_dir)])
    assert code == 0
    assert err == ""
    assert f"goal: {goal_sha} names=[div-mono]" in out
    assert f"derivation: {deriv_sha} relation=assert-split support=exact" in out
    assert "subgoal: part0" in out
    assert "reading=claim-holds" in out
    assert "reading=none" in out
    assert "reason=timeout" in out

    # export (always JSONL)
    code, out, err = _run_cli(["export", str(store_dir), "div-mono"])
    assert code == 0
    assert err == ""
    exported = [json.loads(line) for line in out.strip().splitlines()]
    kinds = {entry["kind"] for entry in exported}
    assert kinds == {"artifact", "object"}
    artifact_entries = [e for e in exported if e["kind"] == "artifact"]
    assert any(e["sha256"] == goal_sha and e["names"] == ["div-mono"] for e in artifact_entries)
    assert all(
        e["path"] == f"objects/{e['sha256'][:2]}/{e['sha256'][2:]}" for e in artifact_entries
    )
    object_entries = [e for e in exported if e["kind"] == "object"]
    assert any(
        e["sha256"] == deriv_sha and e["object_kind"] == "derivation" for e in object_entries
    )
    assert any(e["sha256"] == rec_sha and e["object_kind"] == "record" for e in object_entries)

    # import
    code, out, err = _run_cli(["import", str(store_dir), str(other_dir)])
    assert code == 0
    assert err == ""
    imp_kv = _parse_kv(out)
    assert int(imp_kv["objects_copied"]) > 0
    assert int(imp_kv["markers_copied"]) > 0

    # lint clean
    code, out, err = _run_cli(["lint", str(store_dir)])
    assert code == 0
    assert err == ""
    assert out.strip() == "lint: ok"


def test_lint_exit_6_and_corrupt_store_exit_1(tmp_path: Path) -> None:
    store_dir = tmp_path / "reef"
    store = Store.init(store_dir)
    g1 = store.put_bytes(b"g1")
    # Put record in wrong goal bucket to trigger reef.bad-marker in lint
    g2 = store.put_bytes(b"g2")
    rec_sha, _ = store.put_record(make_record(g1, "evidence", {"type": "trusted", "reason": "ok"}))
    store.put_marker(store.root / "records" / g2 / rec_sha)

    code, out, err = _run_cli(["lint", str(store_dir)])
    assert code == 6
    assert "lint: 1 findings" in out
    assert "[reef.bad-marker]" in err

    # Non-existent store fails with exit 1
    code, out, err = _run_cli(["lint", str(tmp_path / "missing")])
    assert code == 1
    assert out == ""
    assert "[reef.bad-store]" in err


def test_tree_emits_warning_without_failing_and_fails_on_corrupt(tmp_path: Path) -> None:
    store_dir = tmp_path / "reef"
    store = Store.init(store_dir)
    f = tmp_path / "g.mlir"
    f.write_bytes(b"goal bytes\n")
    res = store.add_file(f, name="g")

    # Unknown record version triggers warning reef.unknown-record
    unknown_bytes = (
        json.dumps(
            {"kind": "record", "version": 99, "goal": res.goal},
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        + b"\n"
    )
    usha = store.put_bytes(unknown_bytes)
    store.put_marker(store.root / "records" / res.goal / usha)

    code, out, err = _run_cli(["tree", str(store_dir), "g"])
    assert code == 0
    assert f"goal: {res.goal}" in out
    assert "Warning:" in err
    assert "[reef.unknown-record]" in err

    # Tamper with artifact bytes -> hash mismatch error, exit 1
    store.object_path(res.goal).write_bytes(b"tampered")
    code, out, err = _run_cli(["tree", str(store_dir), "g"])
    assert code == 1
    assert "[reef.hash-mismatch]" in err


def test_show_unknown_record_text_and_jsonl(tmp_path: Path) -> None:
    store_dir = tmp_path / "reef"
    store = Store.init(store_dir)
    f = tmp_path / "g.mlir"
    f.write_bytes(b"goal bytes\n")
    res = store.add_file(f, name="g")

    unknown_bytes = (
        json.dumps(
            {"kind": "record", "version": 99, "goal": res.goal},
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        + b"\n"
    )
    usha = store.put_bytes(unknown_bytes)
    store.put_marker(store.root / "records" / res.goal / usha)

    # Text mode: warning on stderr, clean show output on stdout
    code_t, out_t, err_t = _run_cli(["show", str(store_dir), usha])
    assert code_t == 0
    assert "Warning:" in err_t
    assert "[reef.unknown-record]" in err_t
    assert f"sha256: {usha}" in out_t
    assert "kind: unknown-record" in out_t
    assert '"version":99' in out_t

    # JSONL mode: diag warning + show record on stdout, empty stderr
    code_j, out_j, err_j = _run_cli(["show", str(store_dir), usha, "--format=jsonl"])
    assert code_j == 0
    assert err_j == ""
    lines = [json.loads(line) for line in out_j.strip().splitlines()]
    assert len(lines) == 2
    assert lines[0]["kind"] == "diag"
    assert lines[0]["level"] == "warning"
    assert lines[0]["tag"] == "reef.unknown-record"
    assert lines[1]["kind"] == "show"
    assert lines[1]["sha256"] == usha
    assert lines[1]["object_kind"] == "unknown-record"
    assert lines[1]["record"] == {"goal": res.goal, "kind": "record", "version": 99}


def test_producer_and_argument_validation_errors(tmp_path: Path) -> None:
    store_dir = tmp_path / "reef"
    Store.init(store_dir)
    g = tmp_path / "g.mlir"
    g.write_bytes(b"goal\n")
    p0 = tmp_path / "p0.mlir"
    p0.write_bytes(b"p0\n")
    _run_cli(["add", str(store_dir), str(g), "--name=g"])

    bad_argv = tmp_path / "bad_argv.json"
    bad_argv.write_text('{"not":"a list"}', encoding="utf-8")
    bad_details = tmp_path / "bad_details.json"
    bad_details.write_text("[1,2,3]", encoding="utf-8")
    float_details = tmp_path / "float_details.json"
    float_details.write_text('{"x": 1.5}', encoding="utf-8")
    valid_argv = tmp_path / "argv.json"
    valid_argv.write_text('["tool"]', encoding="utf-8")
    tool_sha = sha256_bytes(b"tool")

    cases: list[tuple[list[str], str]] = [
        # No producer
        (
            ["derive", str(store_dir), "g", "--relation=r", "--support=exact", f"p0={p0}"],
            "reef.usage",
        ),
        # Mixed producers
        (
            [
                "derive",
                str(store_dir),
                "g",
                "--relation=r",
                "--support=exact",
                "--manual=u",
                "--note=n",
                "--trusted=t",
                f"p0={p0}",
            ],
            "reef.usage",
        ),
        # Incomplete manual
        (
            [
                "record",
                str(store_dir),
                "g",
                "--reading=evidence",
                "--manual=u",
            ],
            "reef.usage",
        ),
        # Incomplete tool
        (
            [
                "record",
                str(store_dir),
                "g",
                "--reading=evidence",
                "--tool=sea-vc",
                "--tool-version=0.1",
            ],
            "reef.usage",
        ),
        # Bad tool sha256
        (
            [
                "record",
                str(store_dir),
                "g",
                "--reading=evidence",
                "--tool=sea-vc",
                "--tool-version=0.1",
                "--tool-sha256=not-a-sha",
                f"--argv-file={valid_argv}",
            ],
            "reef.usage",
        ),
        # Bad argv file JSON shape
        (
            [
                "record",
                str(store_dir),
                "g",
                "--reading=evidence",
                "--tool=sea-vc",
                "--tool-version=0.1",
                f"--tool-sha256={tool_sha}",
                f"--argv-file={bad_argv}",
            ],
            "reef.usage",
        ),
        # Missing '=' in role=file
        (
            [
                "derive",
                str(store_dir),
                "g",
                "--relation=r",
                "--support=exact",
                "--trusted=t",
                "not-a-pair",
            ],
            "reef.usage",
        ),
        # Empty role in role=file
        (
            [
                "derive",
                str(store_dir),
                "g",
                "--relation=r",
                "--support=exact",
                "--trusted=t",
                f"={p0}",
            ],
            "reef.usage",
        ),
        # Missing file in role=file
        (
            [
                "derive",
                str(store_dir),
                "g",
                "--relation=r",
                "--support=exact",
                "--trusted=t",
                f"p0={tmp_path / 'does-not-exist.mlir'}",
            ],
            "reef.usage",
        ),
        # Duplicate output role
        (
            [
                "record",
                str(store_dir),
                "g",
                "--reading=evidence",
                "--trusted=t",
                f"--output=out={p0}",
                f"--output=out={p0}",
            ],
            "reef.usage",
        ),
        # reading=none without --reason
        (
            ["record", str(store_dir), "g", "--reading=none", "--trusted=t"],
            "reef.usage",
        ),
        # --reason with reading!=none
        (
            [
                "record",
                str(store_dir),
                "g",
                "--reading=claim-holds",
                "--reason=why",
                "--trusted=t",
            ],
            "reef.usage",
        ),
        # Empty entry in --under
        (
            [
                "record",
                str(store_dir),
                "g",
                "--reading=claim-holds",
                "--under=a,,b",
                "--trusted=t",
            ],
            "reef.usage",
        ),
        # Non-object details JSON
        (
            [
                "record",
                str(store_dir),
                "g",
                "--reading=claim-holds",
                f"--details={bad_details}",
                "--trusted=t",
            ],
            "reef.usage",
        ),
        # Float in details JSON
        (
            [
                "record",
                str(store_dir),
                "g",
                "--reading=claim-holds",
                f"--details={float_details}",
                "--trusted=t",
            ],
            "reef.bad-record",
        ),
        # Negative wall-ms
        (
            [
                "record",
                str(store_dir),
                "g",
                "--reading=claim-holds",
                "--wall-ms=-5",
                "--trusted=t",
            ],
            "reef.usage",
        ),
        # Missing add input file
        (["add", str(store_dir), str(tmp_path / "nope.mlir")], "reef.missing-file"),
        # Unknown subcommand
        (["nonexistent"], "reef.usage"),
        # No arguments
        ([], "reef.usage"),
    ]

    for argv, expected_tag in cases:
        code, _out, err = _run_cli(argv)
        assert code == 1, f"expected exit 1 for {argv!r}, got {code}"
        assert f"[{expected_tag}]" in err, f"expected {expected_tag} in stderr for {argv!r}: {err}"


def test_help_version_and_entry_points(tmp_path: Path) -> None:
    code, out, err = _run_cli(["--help"])
    assert code == 0
    assert err == ""
    assert "sea-reef" in out

    code, out, err = _run_cli(["--version"])
    assert code == 0
    assert "0.1.0" in out

    assert entry_main(["--version"]) == 0

    proc = subprocess.run(
        [sys.executable, "-m", "sea_reef", "init", str(tmp_path / "sub_reef")],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0
    assert "store:" in proc.stdout


def _write_exec(path: Path, text: str) -> None:
    path.write_text(text, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


def test_worked_lemma_workflow_end_to_end_mocked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    examples_dir = Path(__file__).resolve().parent.parent / "examples" / "lemma-workflow"
    div_mono_mlir = examples_dir / "div-mono.mlir"
    main_mlir = examples_dir / "main.mlir"
    lemma_mlir = examples_dir / "lemma-div-mono.mlir"
    assert div_mono_mlir.is_file()
    assert main_mlir.is_file()
    assert lemma_mlir.is_file()

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    _write_exec(
        bin_dir / "sea-vc",
        "#!/usr/bin/env python3\n"
        "import json, sys\n"
        "if '--version' in sys.argv:\n"
        "    print('sea-vc 0.11.0')\n"
        "    sys.exit(0)\n"
        "_ = sys.stdin.read()\n"
        "print(json.dumps({'kind': 'under', 'names': []}))\n"
        "print(json.dumps({'kind': 'result', 'value': 'unsat'}))\n",
    )
    _write_exec(
        bin_dir / "sea-run",
        "#!/usr/bin/env python3\n"
        "import json, sys\n"
        "if '--version' in sys.argv:\n"
        "    print('sea-run 0.11.0')\n"
        "    sys.exit(0)\n"
        "print(json.dumps({'kind': 'stat', 'key': 'fuzz.trials', 'value': '500 steps=1500'}))\n"
        "print(json.dumps({'kind': 'stat', 'key': 'fuzz.status', "
        "'value': 'halted=500 assert-failed=0 assume-blocked=0 step-limit=0 error=0'}))\n",
    )
    monkeypatch.setenv("SEA_BIN", str(bin_dir))

    store_dir = tmp_path / "reef"
    code, _, err = _run_cli(["init", str(store_dir)])
    assert code == 0 and err == ""

    code, _, err = _run_cli(["add", str(store_dir), str(div_mono_mlir), "--name=div-mono"])
    assert code == 0 and err == ""

    code, out, err = _run_cli(
        [
            "derive",
            str(store_dir),
            "div-mono",
            "--relation=lemma-split",
            "--support=exact",
            "--manual=verifier",
            "--note=split main and lemma.div_mono obligations",
            f"main={main_mlir}",
            f"lemma.div_mono={lemma_mlir}",
        ]
    )
    assert code == 0 and err == ""
    deriv_sha = _parse_kv(out)["derivation"]

    code, out, err = _run_cli(["leaves", str(store_dir), "div-mono", "--unrecorded"])
    assert code == 0 and err == ""
    leaf_lines = out.strip().splitlines()
    assert len(leaf_lines) == 2
    main_sha, lemma_sha = (line.split()[0] for line in leaf_lines)

    code, out, err = _run_cli(
        [
            "run",
            str(store_dir),
            lemma_sha,
            "--producer=sea-vc",
            "--",
            "--lower",
            "--solver=bitwuzla",
        ]
    )
    assert code == 0 and err == ""
    assert "producer-reading=claim-holds" in out

    code, out, err = _run_cli(
        [
            "run",
            str(store_dir),
            main_sha,
            "--producer=sea-vc",
            "--",
            "--lower",
            "--solver=z3",
        ]
    )
    assert code == 0 and err == ""
    assert "producer-reading=claim-holds" in out

    code, out, err = _run_cli(
        [
            "run",
            str(store_dir),
            main_sha,
            "--producer=sea-run-fuzz",
            "--",
            "--fuzz=500",
            "--seed=1",
        ]
    )
    assert code == 0 and err == ""
    assert "producer-reading=evidence" in out

    code, out, err = _run_cli(["leaves", str(store_dir), "div-mono", "--unrecorded"])
    assert code == 0 and err == "" and out == ""

    code, out, err = _run_cli(["tree", str(store_dir), "div-mono"])
    assert code == 0 and err == ""
    assert "relation=lemma-split support=exact" in out
    assert "reading=claim-holds" in out
    assert "reading=evidence" in out

    code, out, err = _run_cli(["export", str(store_dir), "div-mono"])
    assert code == 0 and err == ""
    exported = [json.loads(line) for line in out.strip().splitlines()]
    artifacts = [obj for obj in exported if obj["kind"] == "artifact"]
    assert artifacts
    for art in artifacts:
        sha = art["sha256"]
        assert art["path"] == f"objects/{sha[:2]}/{sha[2:]}"
        assert str(store_dir) not in art["path"]

    code, out, err = _run_cli(["lint", str(store_dir)])
    assert code == 0 and err == "" and out.strip() == "lint: ok"

    code, out, err = _run_cli(["eval", str(store_dir), "div-mono"])
    assert code == 0 and err == ""
    assert "eval: best-effort" in out
    assert "status: claim-holds eval=best-effort" in out
    assert "tools=[sea-vc@" in out
    assert "manual=[verifier]" in out
    assert f"hand-declared=[lemma-split@{deriv_sha[:8]}]" in out


def test_cli_edge_cases_and_boundary_validation(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    store_dir = tmp_path / "reef"
    Store.init(store_dir)
    g_file = tmp_path / "g.mlir"
    g_file.write_bytes(b"module @g {}\n")
    sub_file = tmp_path / "sub.mlir"
    sub_file.write_bytes(b"module @sub {}\n")
    _run_cli(["add", str(store_dir), str(g_file), "--name=g"])

    # 1. allow_abbrev=False rejects abbreviated flags like --form=jsonl.
    code, _, err = _run_cli(["--form=jsonl", "lint", str(store_dir)])
    assert code == 1
    assert "[reef.usage]" in err

    # 2. split command rejects missing/unknown --producer as reef.usage.
    code, out, err = _run_cli(["split", str(store_dir), "g", "--producer=bogus"])
    assert code == 1
    assert out == ""
    assert "[reef.usage]" in err

    code_j, out_j, err_j = _run_cli(["--format=jsonl", "split", str(store_dir), "g"])
    assert code_j == 1
    assert err_j == ""
    assert json.loads(out_j.strip())["tag"] == "reef.usage"

    # 3. --producer-name on derive and record; error without --tool.
    argv_file = tmp_path / "argv.json"
    argv_file.write_text('["sea-opt","--sea-split-asserts"]', encoding="utf-8")
    tool_sha = sha256_bytes(b"sea-opt-bin")
    code, out_d, err_d = _run_cli(
        [
            "derive",
            str(store_dir),
            "g",
            "--relation=assert-split",
            "--support=exact",
            "--tool=sea-opt",
            "--producer-name=sea-split-asserts",
            "--tool-version=0.11.0",
            f"--tool-sha256={tool_sha}",
            f"--argv-file={argv_file}",
            f"part0={sub_file}",
        ]
    )
    assert code == 0 and err_d == ""
    deriv_sha = _parse_kv(out_d)["derivation"]
    deriv_data = Store.open(store_dir).show(deriv_sha).data
    assert deriv_data is not None
    assert deriv_data["producer"]["name"] == "sea-split-asserts"
    assert deriv_data["producer"]["tool"]["name"] == "sea-opt"

    code, out_r, err_r = _run_cli(
        [
            "record",
            str(store_dir),
            "g",
            "--reading=evidence",
            "--tool=sea-vc",
            "--producer-name=custom-vc-wrapper",
            "--tool-version=0.11.0",
            f"--tool-sha256={tool_sha}",
            f"--argv-file={argv_file}",
        ]
    )
    assert code == 0 and err_r == ""
    rec_sha = _parse_kv(out_r)["record"]
    rec_data = Store.open(store_dir).show(rec_sha).data
    assert rec_data is not None
    assert rec_data["producer"]["name"] == "custom-vc-wrapper"
    assert rec_data["producer"]["tool"]["name"] == "sea-vc"

    code_bad_pn, _, err_bad_pn = _run_cli(
        [
            "record",
            str(store_dir),
            "g",
            "--reading=evidence",
            "--manual=u",
            "--note=n",
            "--producer-name=oops",
        ]
    )
    assert code_bad_pn == 1
    assert "[reef.usage]" in err_bad_pn

    # 4. Missing/unreadable --details and --argv-file vs invalid JSON vs 5000-digit int.
    code_miss_det, _, err_miss_det = _run_cli(
        [
            "record",
            str(store_dir),
            "g",
            "--reading=evidence",
            "--trusted=t",
            f"--details={tmp_path / 'absent.json'}",
        ]
    )
    assert code_miss_det == 1 and "[reef.missing-file]" in err_miss_det

    big_det = tmp_path / "big_details.json"
    big_det.write_text('{"n":' + ("9" * 5000) + "}", encoding="utf-8")
    code_big, _, err_big = _run_cli(
        [
            "record",
            str(store_dir),
            "g",
            "--reading=evidence",
            "--trusted=t",
            f"--details={big_det}",
        ]
    )
    assert code_big == 1 and "[reef.bad-record]" in err_big

    bad_json_det = tmp_path / "bad_json.json"
    bad_json_det.write_text("{not json", encoding="utf-8")
    code_bj, _, err_bj = _run_cli(
        [
            "record",
            str(store_dir),
            "g",
            "--reading=evidence",
            "--trusted=t",
            f"--details={bad_json_det}",
        ]
    )
    assert code_bj == 1 and "[reef.usage]" in err_bj

    # 5. import distinguishes destination vs source store error.
    code_dest, _, err_dest = _run_cli(["import", str(tmp_path / "missing_dest"), str(store_dir)])
    assert code_dest == 1 and "destination store error" in err_dest
    code_src, _, err_src = _run_cli(["import", str(store_dir), str(tmp_path / "missing_src")])
    assert code_src == 1 and "source store error" in err_src

    # 6. eval <store> <record_sha> refuses stored reef records with reef.bad-ref.
    code_ev_rec, _, err_ev_rec = _run_cli(["eval", str(store_dir), rec_sha])
    assert code_ev_rec == 1 and "[reef.bad-ref]" in err_ev_rec

    # 7. reef.bad-name for '-rf.mlir' and '--name=-rf'.
    dash_file = tmp_path / "-rf.mlir"
    dash_file.write_bytes(b"module @dash {}\n")
    code_dn, _, err_dn = _run_cli(["add", str(store_dir), str(dash_file)])
    assert code_dn == 1 and "[reef.bad-name]" in err_dn

    # 8. BrokenPipeError exits quietly with 0; OSError maps to reef.io-error / reef.missing-file.
    from sea_reef import cli as cli_mod

    def raise_broken_pipe(*_args: object, **_kwargs: object) -> int:
        raise BrokenPipeError("pipe closed")

    def raise_perm_err(*_args: object, **_kwargs: object) -> int:
        raise PermissionError("permission denied")

    orig_lint = cli_mod._HANDLERS["lint"]
    try:
        monkeypatch.setitem(cli_mod._HANDLERS, "lint", raise_broken_pipe)
        code_bp, out_bp, err_bp = _run_cli(["lint", str(store_dir)])
        assert code_bp == 141 and out_bp == "" and err_bp == ""

        monkeypatch.setitem(cli_mod._HANDLERS, "lint", raise_perm_err)
        code_pe, out_pe, err_pe = _run_cli(["lint", str(store_dir)])
        assert code_pe == 1 and out_pe == "" and "[reef.io-error]" in err_pe
    finally:
        monkeypatch.setitem(cli_mod._HANDLERS, "lint", orig_lint)


def test_lint_warnings_only_exit_6_and_cli_input_robustness(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # 1. lint exits 6 when ALL findings are warnings (ambiguous-name + unknown-record).
    s_warn = Store.init(tmp_path / "warn_reef")
    f1 = tmp_path / "a.mlir"
    f2 = tmp_path / "b.mlir"
    f1.write_bytes(b"module @one {}\n")
    f2.write_bytes(b"module @two {}\n")
    g1 = s_warn.add_file(f1, name="shared").goal
    s_warn.add_file(f2, name="shared")
    unk_sha = s_warn.put_bytes(
        encode_canonical_json({"kind": "future-kind", "version": 1, "goal": g1})
    )
    s_warn.put_marker(s_warn.root / "records" / g1 / unk_sha)

    code_wt, out_wt, err_wt = _run_cli(["lint", str(s_warn.root)])
    assert code_wt == 6
    assert "lint: 2 findings" in out_wt
    assert "[reef.ambiguous-name]" in err_wt
    assert "[reef.unknown-record]" in err_wt

    code_wj, out_wj, err_wj = _run_cli(["lint", str(s_warn.root), "--format=jsonl"])
    assert code_wj == 6 and err_wj == ""
    w_objs = [json.loads(line) for line in out_wj.splitlines()]
    assert [o["tag"] for o in w_objs if o["kind"] == "diag"] == [
        "reef.ambiguous-name",
        "reef.unknown-record",
    ]
    assert w_objs[-1]["kind"] == "lint" and w_objs[-1]["findings"] == 2

    # 2. reef.bad-name via CLI add for leading '-', leading '.', and hex-only names.
    ok_mlir = tmp_path / "ok.mlir"
    ok_mlir.write_bytes(b"module @ok {}\n")
    for fname, name_opt in (
        ("-rf.mlir", None),
        ("ok.mlir", "--name=-bad"),
        (".hidden.mlir", None),
        ("ok.mlir", "--name=.hidden"),
        ("deadbeef.mlir", None),
        ("ok.mlir", "--name=deadbeef"),
    ):
        fpath = tmp_path / fname
        if not fpath.exists():
            fpath.write_bytes(b"module {}\n")
        argv = ["add", str(s_warn.root), str(fpath)]
        if name_opt is not None:
            argv.append(name_opt)
        c_bn, _, e_bn = _run_cli(argv)
        assert c_bn == 1 and "[reef.bad-name]" in e_bn

    # 3. 1000-level deep JSON nesting in record --details -> reef.bad-record.
    deep_det = tmp_path / "deep_details.json"
    deep_det.write_text('{"n":' + ("[" * 1000) + "1" + ("]" * 1000) + "}", encoding="utf-8")
    c_deep, _, e_deep = _run_cli(
        [
            "record",
            str(s_warn.root),
            g1,
            "--reading=evidence",
            "--trusted=t",
            f"--details={deep_det}",
        ]
    )
    assert c_deep == 1 and "[reef.bad-record]" in e_deep

    # 4. Missing --argv-file -> reef.missing-file.
    c_miss_argv, _, e_miss_argv = _run_cli(
        [
            "record",
            str(s_warn.root),
            g1,
            "--reading=evidence",
            "--tool=sea-vc",
            "--tool-version=0.1",
            f"--tool-sha256={'a' * 64}",
            f"--argv-file={tmp_path / 'no_argv.json'}",
        ]
    )
    assert c_miss_argv == 1 and "[reef.missing-file]" in e_miss_argv

    # 5. --format=jsonl add with lone-surrogate filename emits clean reef.usage JSONL diag.
    surr_path = tmp_path / os.fsdecode(b"bad\xff.mlir")
    c_surr, out_surr, err_surr = _run_cli(
        ["--format=jsonl", "add", str(s_warn.root), str(surr_path)]
    )
    assert c_surr == 1 and err_surr == ""
    surr_diag = json.loads(out_surr.strip())
    assert surr_diag["kind"] == "diag" and surr_diag["tag"] == "reef.usage"
    assert "file name" in surr_diag["message"]

    # 6. tree and eval handle BrokenPipeError mid-stream quietly with exit 141.
    s_pipe = Store.init(tmp_path / "pipe_reef")
    pg = s_pipe.add_file(ok_mlir, name="pipe_goal").goal
    s_pipe.add_record(pg, "claim-holds", {"type": "trusted", "reason": "ok"}, start_ms=1)

    class _BrokenPipeStream(io.StringIO):
        def __init__(self) -> None:
            super().__init__()
            self._writes = 0

        def write(self, s: str) -> int:
            self._writes += 1
            if self._writes >= 2:
                raise BrokenPipeError("broken pipe")
            return super().write(s)

    for cmd in ("tree", "eval"):
        bp_out = _BrokenPipeStream()
        bp_err = io.StringIO()
        bp_code = cli_main([cmd, str(s_pipe.root), "pipe_goal"], stdout=bp_out, stderr=bp_err)
        assert bp_code == 141 and bp_err.getvalue() == ""

    # 7. init at existing file -> reef.bad-store; unwritable path -> reef.io-error.
    file_target = tmp_path / "not_a_dir"
    file_target.write_text("x", encoding="utf-8")
    c_file_init, _, e_file_init = _run_cli(["init", str(file_target)])
    assert c_file_init == 1 and "[reef.bad-store]" in e_file_init

    # 8. Unreadable files on add/derive/record --output/--details/--argv-file and unwritable init.
    unreadable_file = tmp_path / "unreadable.mlir"
    unreadable_file.write_bytes(b"secret\n")
    unreadable_json = tmp_path / "unreadable.json"
    unreadable_json.write_text("{}", encoding="utf-8")
    real_read_bytes = Path.read_bytes
    real_read_text = Path.read_text
    real_mkdir = Path.mkdir

    def deny_unreadable_bytes(self: Path) -> bytes:
        if self == unreadable_file:
            raise PermissionError("permission denied")
        return real_read_bytes(self)

    def deny_unreadable_text(self: Path, *_args: Any, **_kwargs: Any) -> str:
        if self == unreadable_json:
            raise PermissionError("permission denied")
        return real_read_text(self, encoding="utf-8")

    def deny_init_mkdir(
        self: Path, mode: int = 0o777, parents: bool = False, exist_ok: bool = False
    ) -> None:
        if self.name == "unwritable_init":
            raise PermissionError("permission denied")
        real_mkdir(self, mode=mode, parents=parents, exist_ok=exist_ok)

    monkeypatch.setattr(Path, "read_bytes", deny_unreadable_bytes)
    monkeypatch.setattr(Path, "read_text", deny_unreadable_text)
    monkeypatch.setattr(Path, "mkdir", deny_init_mkdir)

    for argv in (
        ["init", str(tmp_path / "unwritable_init")],
        ["add", str(s_pipe.root), str(unreadable_file)],
        [
            "derive",
            str(s_pipe.root),
            "pipe_goal",
            "--relation=r",
            "--support=proves",
            "--trusted=ok",
            f"sub={unreadable_file}",
        ],
        [
            "record",
            str(s_pipe.root),
            "pipe_goal",
            "--reading=evidence",
            "--trusted=ok",
            f"--output=log={unreadable_file}",
        ],
        [
            "record",
            str(s_pipe.root),
            "pipe_goal",
            "--reading=evidence",
            "--trusted=ok",
            f"--details={unreadable_json}",
        ],
        [
            "record",
            str(s_pipe.root),
            "pipe_goal",
            "--reading=evidence",
            "--tool=sea-vc",
            "--tool-version=0.1",
            f"--tool-sha256={'a' * 64}",
            f"--argv-file={unreadable_json}",
        ],
    ):
        c_io, _, e_io = _run_cli(argv)
        assert c_io == 1 and "[reef.io-error]" in e_io


def test_cli_jsonl_help_version_non_utf8_and_real_broken_pipe(tmp_path: Path) -> None:
    # 1. --format=jsonl --help and --version (top-level and subcommands)
    for argv, expected_kind in (
        (["--format=jsonl", "--version"], "version"),
        (["--format=jsonl", "--help"], "help"),
        (["--format=jsonl", "show", "--help"], "help"),
        (["show", "--help", "--format=jsonl"], "help"),
    ):
        c, out, err = _run_cli(argv)
        assert c == 0 and err == ""
        obj = json.loads(out.strip())
        assert obj["kind"] == expected_kind
        assert isinstance(obj["text"], str) and obj["text"]

    # 2. Non-UTF-8 --relation, --reason, and file name report reef.usage naming the source
    store_dir = tmp_path / "utf8_store"
    Store.init(store_dir)
    gf = tmp_path / "g.mlir"
    gf.write_bytes(b"module @g {}\n")
    _run_cli(["add", str(store_dir), str(gf), "--name=g"])
    bad_str = "bad\udcff"

    c_rel, _, e_rel = _run_cli(
        [
            "derive",
            str(store_dir),
            "g",
            f"--relation={bad_str}",
            "--support=proves",
            "--trusted=t",
            f"s={gf}",
        ]
    )
    assert c_rel == 1 and "[reef.usage]" in e_rel and "--relation" in e_rel

    c_rea, _, e_rea = _run_cli(
        [
            "record",
            str(store_dir),
            "g",
            "--reading=none",
            f"--reason={bad_str}",
            "--trusted=t",
        ]
    )
    assert c_rea == 1 and "[reef.usage]" in e_rea and "--reason" in e_rea

    c_fn, _, e_fn = _run_cli(["add", str(store_dir), str(tmp_path / f"f{bad_str}.mlir")])
    assert c_fn == 1 and "[reef.usage]" in e_fn and "file name" in e_fn

    # 3. Real subprocess BrokenPipeError on eval exits 141 with no traceback
    s_bp = Store.init(tmp_path / "real_bp")
    prev = s_bp.put_bytes(b"module @bp0 {}\n")
    s_bp.add_record(prev, "claim-holds", {"type": "trusted", "reason": "ok"}, start_ms=1)
    for i in range(1, 150):
        nxt = s_bp.put_bytes(f"module @bp{i} {{}}\n".encode())
        s_bp.add_derivation(
            nxt,
            "step",
            "proves",
            {"type": "trusted", "reason": "ok"},
            [SubgoalInput("n", goal_sha=prev)],
        )
        prev = nxt
    root_name = s_bp.put_bytes(b"module @bproot {}\n")
    s_bp.add_derivation(
        root_name,
        "step",
        "proves",
        {"type": "trusted", "reason": "ok"},
        [SubgoalInput("n", goal_sha=prev)],
    )

    proc = subprocess.Popen(
        [sys.executable, "-m", "sea_reef.cli", "eval", str(s_bp.root), root_name],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    assert proc.stdout is not None and proc.stderr is not None
    first_line = proc.stdout.readline()
    assert b"eval: best-effort" in first_line
    proc.stdout.close()
    stderr_bytes = proc.stderr.read()
    proc.stderr.close()
    ret = proc.wait(timeout=5.0)
    assert ret == 141
    assert b"Traceback" not in stderr_bytes


def test_cli_keyboard_interrupt_and_empty_relation(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    store = Store.init(tmp_path / "r3_cli")
    g_file = tmp_path / "g.mlir"
    g_file.write_bytes(b"module @g {}\n")
    store.add_file(g_file, name="g")

    # 1. Empty --relation rejected as reef.usage (exit 1)
    c_rel, _, e_rel = _run_cli(
        [
            "derive",
            str(store.root),
            "g",
            "--relation=",
            "--support=exact",
            "--manual=alice",
        ]
    )
    assert c_rel == 1 and "[reef.usage]" in e_rel

    # 2. KeyboardInterrupt outside run exits 130 with no traceback
    def _raise_kbd(_store: Store, _ref: str) -> object:
        raise KeyboardInterrupt

    monkeypatch.setattr(Store, "show", _raise_kbd)
    c_kbd, _, e_kbd = _run_cli(["show", str(store.root), "g"])
    assert c_kbd == 130
    assert "Traceback" not in e_kbd
