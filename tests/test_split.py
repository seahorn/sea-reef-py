"""Tests for `sea-reef split`, `SplitProducer`, and `sea-split-lemmas`."""

from __future__ import annotations

import io
import json
import os
import signal
import stat
import subprocess as sp
import sys
import time
from pathlib import Path

import pytest

from sea_reef.cli import main as cli_main
from sea_reef.errors import ReefError
from sea_reef.evaluator import evaluate_store
from sea_reef.producers import get_split_producer, list_split_producers
from sea_reef.producers.sea_split_lemmas import SeaSplitLemmasProducer
from sea_reef.runner import split_goal
from sea_reef.store import Store


def _run_cli(argv: list[str]) -> tuple[int, str, str]:
    out = io.StringIO()
    err = io.StringIO()
    code = cli_main(argv, stdout=out, stderr=err)
    return code, out.getvalue(), err.getvalue()


def _write_exec_script(path: Path, body: str) -> Path:
    path.write_text(body, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return path


def _make_mock_sea_opt(bin_dir: Path, body: str, version: str = "sea-opt 0.12.0") -> Path:
    script = f"""#!/usr/bin/env python3
import json
import sys

if "--version" in sys.argv:
    print({version!r})
    sys.exit(0)

{body}
"""
    return _write_exec_script(bin_dir / "sea-opt", script)


def test_split_registry_and_plan_argv() -> None:
    assert "sea-split-lemmas" in list_split_producers()
    prod = get_split_producer("sea-split-lemmas")
    assert prod.name == "sea-split-lemmas"
    assert prod.tool_name == "sea-opt"

    with pytest.raises(ReefError) as exc_unk:
        get_split_producer("missing-splitter")
    assert exc_unk.value.kind == "reef.usage"

    assert SeaSplitLemmasProducer().plan_argv([]) == [
        "sea-opt",
        "--sea-split-lemmas=which=list manifest=-",
        "-",
        "-o",
        os.devnull,
    ]
    assert SeaSplitLemmasProducer().plan_argv(["--emit-bytecode", "--verify-each"]) == [
        "sea-opt",
        "--sea-split-lemmas=which=list manifest=-",
        "--emit-bytecode",
        "--verify-each",
        "-",
        "-o",
        os.devnull,
    ]
    assert SeaSplitLemmasProducer().plan_argv([]) != SeaSplitLemmasProducer().plan_argv(
        ["--mlir-print-debuginfo"]
    )
    for bad in (
        "--sea-split-lemmas",
        "--sea-split-lemmas=which=main",
        "-o",
        "-o=/tmp/x",
        "--pass-pipeline",
        "--pass-pipeline=builtin.module()",
        "-",
    ):
        with pytest.raises(ReefError) as exc_res:
            SeaSplitLemmasProducer().plan_argv([bad])
        assert exc_res.value.kind == "reef.usage"


def test_split_sea_split_lemmas_mocked_multi_part_skip_rerun_and_eval(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    store = Store.init(tmp_path / "reef")
    g_file = tmp_path / "lemmas.mlir"
    g_file.write_bytes(b"module { sea.lemma @a {} sea.lemma @b {} sea.program @p {} }\n")
    goal_sha = store.add_file(g_file, name="mod").goal

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    call_log = tmp_path / "opt_calls.txt"
    manifest_obj = {
        "format": "sea-split-lemmas",
        "lemmas": 2,
        "parts": [
            {
                "programs": [{"name": "p", "rests_on": ["lemma.b"]}],
                "rests_on": ["lemma.b"],
                "role": "main",
            },
            {
                "engine": "bitwuzla",
                "lemma": "a",
                "program": "lemma.a",
                "rests_on": [],
                "role": "lemma.a",
            },
            {
                "lemma": "b",
                "program": "lemma.b",
                "rests_on": ["lemma.a"],
                "role": "lemma.b",
                "z3_params": ["sat.smt=true"],
            },
        ],
        "version": 1,
    }
    _make_mock_sea_opt(
        bin_dir,
        f"""
stdin_data = sys.stdin.read()
with open({str(call_log)!r}, "a", encoding="utf-8") as fh:
    fh.write(" ".join(sys.argv[1:]) + "\\n")
arg_s = " ".join(sys.argv[1:])
if "which=list manifest=-" in arg_s:
    sys.stdout.write(json.dumps({manifest_obj!r}, indent=2) + "\\n")
elif "which=main" in arg_s:
    sys.stdout.write(
        "module {{ sea.program @p attributes {{sea.lemmas = [\\"b\\"]}} {{}} }} loc(#loc)\\n"
    )
elif "which=lemma.a" in arg_s:
    sys.stdout.write("module {{ sea.program @lemma.a {{}} }} loc(#loc)\\n")
elif "which=lemma.b" in arg_s:
    sys.stdout.write(
        "module {{ sea.program @lemma.b attributes {{sea.lemmas = [\\"a\\"]}} {{}} }} loc(#loc)\\n"
    )
else:
    sys.stderr.write("unexpected args: " + arg_s + "\\n")
    sys.exit(2)
""",
    )
    monkeypatch.setenv("SEA_BIN", str(bin_dir))

    # First split in text mode
    c1, o1, e1 = _run_cli(["split", str(store.root), "mod", "--producer=sea-split-lemmas"])
    assert c1 == 0 and e1 == ""
    assert f"goal: {goal_sha}" in o1
    assert "relation: lemma-split" in o1
    assert "support: exact" in o1
    assert "producer: tool:sea-split-lemmas" in o1
    assert "tool: sea-opt" in o1
    assert "status: recorded" in o1
    assert "created: true" in o1
    assert "fields=" in o1
    assert len(call_log.read_text(encoding="utf-8").splitlines()) == 4

    # Verify stored derivation, calls, manifest output, and per-subgoal fields
    derivs = store.get_derivations(goal_sha)
    assert len(derivs) == 1
    d_data = derivs[0].data
    assert d_data["relation"] == "lemma-split"
    assert d_data["support"] == "exact"
    assert d_data["producer"]["name"] == "sea-split-lemmas"
    assert d_data["producer"]["argv"] == [
        "sea-opt",
        "--sea-split-lemmas=which=list manifest=-",
        "-",
        "-o",
        os.devnull,
    ]
    assert d_data["producer"]["tool"]["name"] == "sea-opt"
    assert len(d_data["calls"]) == 4
    assert "manifest" in d_data["outputs"]
    stored_manifest = json.loads(
        store.read_object_bytes(d_data["outputs"]["manifest"]).decode("utf-8")
    )
    assert stored_manifest == manifest_obj
    sub_fields = {sg["role"]: sg["fields"] for sg in d_data["subgoals"]}
    assert sub_fields["lemma.a"]["engine"] == "bitwuzla"
    assert sub_fields["lemma.b"]["z3_params"] == ["sat.smt=true"]
    assert sub_fields["lemma.a"]["argv"] == [
        "sea-opt",
        "--mlir-print-debuginfo",
        "--sea-split-lemmas=which=lemma.a",
        "-",
    ]
    for sg_meta in d_data["subgoals"]:
        expected_fields_tok = json.dumps(
            sg_meta["fields"], sort_keys=True, separators=(",", ":"), ensure_ascii=False
        )
        sub_line = next(
            line
            for line in o1.splitlines()
            if line.startswith(f"subgoal: {sg_meta['role']} goal={sg_meta['goal']} ")
        )
        _, parsed_fields_json = sub_line.split(" fields=", 1)
        assert json.loads(json.loads(parsed_fields_json)) == json.loads(expected_fields_tok)
    assert list((store.root / "tmp").iterdir()) == []

    # Repeat identical split skips without re-running sea-opt split commands
    c2, o2, e2 = _run_cli(
        ["split", str(store.root), "mod", "--producer=sea-split-lemmas", "--format=jsonl"]
    )
    assert c2 == 0 and e2 == ""
    assert len(call_log.read_text(encoding="utf-8").splitlines()) == 4
    objs2 = [json.loads(line) for line in o2.splitlines()]
    skip_diag = next(
        o for o in objs2 if o["kind"] == "diag" and o.get("tag") == "reef.split-skipped"
    )
    assert goal_sha in skip_diag["message"]
    split_j = next(o for o in objs2 if o["kind"] == "split")
    assert split_j["skipped"] is True
    assert split_j["created"] is False
    assert split_j["producer"]["name"] == "sea-split-lemmas"
    assert split_j["producer"]["tool"]["name"] == "sea-opt"
    assert split_j["derivation"] == derivs[0].sha
    assert [s["role"] for s in objs2 if s["kind"] == "split.subgoal"] == [
        "main",
        "lemma.a",
        "lemma.b",
    ]

    # --rerun forces execution; identical outputs report created: false
    c3, o3, _ = _run_cli(
        ["split", str(store.root), "mod", "--producer=sea-split-lemmas", "--rerun"]
    )
    assert c3 == 0 and "status: recorded" in o3 and "created: false" in o3
    assert len(call_log.read_text(encoding="utf-8").splitlines()) == 8

    # Binary swap changes tool sha256 -> not skipped even without --rerun; created: true
    _make_mock_sea_opt(
        bin_dir,
        f"""
with open({str(call_log)!r}, "a", encoding="utf-8") as fh:
    fh.write("v2 " + " ".join(sys.argv[1:]) + "\\n")
arg_s = " ".join(sys.argv[1:])
if "which=list manifest=-" in arg_s:
    sys.stdout.write(json.dumps({manifest_obj!r}, indent=2) + "\\n")
elif "which=main" in arg_s:
    sys.stdout.write("module {{ sea.program @p {{}} }}\\n")
elif "which=lemma.a" in arg_s:
    sys.stdout.write("module {{ sea.program @lemma.a {{}} }}\\n")
else:
    sys.stdout.write("module {{ sea.program @lemma.b {{}} }}\\n")
""",
        version="sea-opt 0.12.1",
    )
    c4, o4, _ = _run_cli(["split", str(store.root), "mod", "--producer=sea-split-lemmas"])
    assert c4 == 0 and "status: recorded" in o4 and "created: true" in o4
    assert len(call_log.read_text(encoding="utf-8").splitlines()) == 12

    # Evaluate when all subgoals have trusted claim-holds -> root claim-holds with hand_declared=()
    for sg in d_data["subgoals"]:
        store.add_record(sg["goal"], "claim-holds", {"type": "trusted", "reason": "ok"})
    res_eval = evaluate_store(store, "mod")
    assert res_eval.roots[0].status == "claim-holds"
    assert res_eval.roots[0].rests_on.hand_declared == ()


def test_split_edge_cases_errors_lemma_only_and_signal(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    store = Store.init(tmp_path / "reef_err")
    g_f = tmp_path / "g.mlir"
    g_f.write_bytes(b"module @g {}\n")
    goal_sha = store.add_file(g_f, name="g").goal
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    monkeypatch.setenv("SEA_BIN", str(bin_dir))

    # 1. Zero lemmas -> reef.split-no-lemmas
    zero_manifest = {
        "format": "sea-split-lemmas",
        "lemmas": 0,
        "parts": [{"role": "main", "programs": [{"name": "g", "rests_on": []}], "rests_on": []}],
        "version": 1,
    }
    _make_mock_sea_opt(
        bin_dir, f'sys.stdout.write(json.dumps({zero_manifest!r}, indent=2) + "\\n")'
    )
    with pytest.raises(ReefError) as exc_nl:
        split_goal(store, "g", "sea-split-lemmas", [])
    assert exc_nl.value.kind == "reef.split-no-lemmas"
    assert store.get_derivations(goal_sha) == []

    # 2. Lemma-only module skips empty `main` (`programs: []`) and keeps only lemma parts
    lem_only_manifest = {
        "format": "sea-split-lemmas",
        "lemmas": 1,
        "parts": [
            {"programs": [], "rests_on": [], "role": "main"},
            {"lemma": "only_l", "program": "lemma.only_l", "rests_on": [], "role": "lemma.only_l"},
        ],
        "version": 1,
    }
    _make_mock_sea_opt(
        bin_dir,
        f"""
arg_s = " ".join(sys.argv[1:])
if "which=list" in arg_s:
    sys.stdout.write(json.dumps({lem_only_manifest!r}, indent=2) + "\\n")
elif "which=lemma.only_l" in arg_s:
    sys.stdout.write("module {{ sea.program @lemma.only_l {{}} }}\\n")
else:
    sys.stderr.write("should not request empty main\\n")
    sys.exit(3)
""",
    )
    res_lo = split_goal(store, "g", "sea-split-lemmas", [])
    assert [sg.role for sg in res_lo.subgoals] == ["lemma.only_l"]

    # 3. Tool failure preserves stderr notes as reef.tool-error
    _make_mock_sea_opt(
        bin_dir,
        'sys.stderr.write("Error: split-lemmas.lowered [split-lemmas.lowered]\\n"); sys.exit(1)',
    )
    g2_sha = store.put_bytes(b"module @lowered {}\n")
    with pytest.raises(ReefError) as exc_err:
        split_goal(store, g2_sha, "sea-split-lemmas", [])
    assert exc_err.value.kind == "reef.tool-error"
    assert any("split-lemmas.lowered" in n for n in exc_err.value.notes)
    assert list((store.root / "tmp").iterdir()) == []

    # 4. Malformed manifest JSON -> reef.tool-error
    _make_mock_sea_opt(bin_dir, 'sys.stdout.write("{not json")')
    with pytest.raises(ReefError) as exc_badj:
        split_goal(store, g2_sha, "sea-split-lemmas", [])
    assert exc_badj.value.kind == "reef.tool-error"

    # 5. Record ref rejected with reef.bad-ref
    rec_sha = store.add_record(goal_sha, "evidence", {"type": "trusted", "reason": "ok"})
    with pytest.raises(ReefError) as exc_rec:
        split_goal(store, rec_sha, "sea-split-lemmas", [])
    assert exc_rec.value.kind == "reef.bad-ref"

    # 6. SIGINT during split exits 130 cleanly, leaves no derivation, and cleans tmp/
    s_sig = Store.init(tmp_path / "split_sig")
    gf_sig = tmp_path / "sig_g.mlir"
    gf_sig.write_bytes(b"module @sig {}\n")
    g_sig = s_sig.add_file(gf_sig, name="sigg").goal
    sig_bin = tmp_path / "sig_bin"
    sig_bin.mkdir()
    started = tmp_path / "split_started"
    _make_mock_sea_opt(
        sig_bin,
        f"""
import pathlib, time
pathlib.Path({str(started)!r}).write_text("1", encoding="utf-8")
time.sleep(30)
""",
    )
    env = dict(os.environ)
    env["SEA_BIN"] = str(sig_bin)
    proc = sp.Popen(
        [
            sys.executable,
            "-m",
            "sea_reef.cli",
            "split",
            str(s_sig.root),
            "sigg",
            "--producer=sea-split-lemmas",
        ],
        stdout=sp.PIPE,
        stderr=sp.PIPE,
        env=env,
    )
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline and not started.exists():
        time.sleep(0.02)
    assert started.exists(), "mock sea-opt never started"
    proc.send_signal(signal.SIGINT)
    out_s, err_s = proc.communicate(timeout=5.0)
    assert proc.returncode == 130
    assert b"Traceback" not in out_s and b"Traceback" not in err_s
    assert s_sig.get_derivations(g_sig) == []
    assert list((s_sig.root / "tmp").iterdir()) == []


def _parse_split_subgoal_line(line: str) -> tuple[str, str, dict[str, object]]:
    """Parse `subgoal: <role> goal=<sha> fields=<json-token>` deterministically."""
    assert line.startswith("subgoal: ")
    pos = len("subgoal: ")

    def _read_tok(start: int) -> tuple[str, int]:
        if line[start] == '"':
            i = start + 1
            chars: list[str] = []
            while i < len(line):
                ch = line[i]
                if ch == '"':
                    return "".join(chars), i + 1
                if ch == "\\":
                    esc = line[i + 1]
                    if esc in ("\\", '"'):
                        chars.append(esc)
                        i += 2
                    elif esc == "n":
                        chars.append("\n")
                        i += 2
                    elif esc == "r":
                        chars.append("\r")
                        i += 2
                    elif esc == "t":
                        chars.append("\t")
                        i += 2
                    elif esc == "x":
                        chars.append(chr(int(line[i + 2 : i + 4], 16)))
                        i += 4
                    elif esc == "u":
                        chars.append(chr(int(line[i + 2 : i + 6], 16)))
                        i += 6
                    elif esc == "U":
                        chars.append(chr(int(line[i + 2 : i + 10], 16)))
                        i += 10
                    else:
                        raise AssertionError(f"unknown escape \\{esc}")
                else:
                    chars.append(ch)
                    i += 1
            raise AssertionError("unterminated quoted token")
        end = start
        while end < len(line) and line[end] != " ":
            end += 1
        return line[start:end], end

    role, pos = _read_tok(pos)
    assert line[pos : pos + 6] == " goal="
    goal_sha, pos = _read_tok(pos + 6)
    assert line[pos : pos + 8] == " fields="
    fields_raw, pos = _read_tok(pos + 8)
    assert pos == len(line)
    parsed_fields = json.loads(fields_raw)
    assert isinstance(parsed_fields, dict)
    return role, goal_sha, parsed_fields


def test_split_records_calls_stderr_hostile_manifest_empty_part_and_signals(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    monkeypatch.setenv("SEA_BIN", str(bin_dir))

    # 1. Calls capture argv/exit/stdout/stderr for list + every part, exported & imported cleanly,
    #    and option differences (e.g. --mlir-print-debuginfo) prevent false skips.
    s_calls = Store.init(tmp_path / "calls_store")
    g_bytes = b"module @calls_mod {}\n"
    gf = tmp_path / "calls_mod.mlir"
    gf.write_bytes(g_bytes)
    s_calls.add_file(gf, name="calls-mod")

    manifest = {
        "format": "sea-split-lemmas",
        "lemmas": 1,
        "parts": [
            {"role": "main", "rests_on": ["lemma.a"], "programs": [{"name": "p"}]},
            {"role": "lemma.a", "rests_on": [], "engine": "z3"},
        ],
        "version": 1,
    }
    _make_mock_sea_opt(
        bin_dir,
        f"""
data = sys.stdin.read()
arg_s = " ".join(sys.argv[1:])
if "which=list" in arg_s:
    sys.stderr.write("list stderr diagnostic\\n")
    sys.stdout.write(json.dumps({manifest!r}, indent=2) + "\\n")
elif "which=main" in arg_s:
    sys.stderr.write("main stderr warning\\n")
    sys.stdout.write("MAIN:" + "|".join(sys.argv[1:]) + ":" + data)
elif "which=lemma.a" in arg_s:
    sys.stdout.write("LEMA:" + "|".join(sys.argv[1:]) + ":" + data)
else:
    sys.exit(2)
""",
    )
    res_a = split_goal(s_calls, "calls-mod", "sea-split-lemmas", [])
    deriv_a = s_calls.show(res_a.derivation_sha).data
    assert deriv_a is not None
    calls_a = deriv_a["calls"]
    assert len(calls_a) == 3
    assert calls_a[0]["argv"][:2] == ["sea-opt", "--sea-split-lemmas=which=list manifest=-"]
    assert calls_a[0]["exit"] == 0
    assert s_calls.read_object_bytes(calls_a[0]["stderr"]) == b"list stderr diagnostic\n"
    assert s_calls.read_object_bytes(calls_a[1]["stderr"]) == b"main stderr warning\n"
    assert s_calls.read_object_bytes(calls_a[2]["stderr"]) == b""

    # Re-running every recorded argv on g_bytes reproduces call stdout byte-for-byte.
    sea_opt_bin = bin_dir / "sea-opt"
    for call in calls_a:
        rerun_proc = sp.run(
            [str(sea_opt_bin), *call["argv"][1:]],
            input=g_bytes,
            capture_output=True,
            check=False,
        )
        assert rerun_proc.returncode == call["exit"]
        assert rerun_proc.stdout == s_calls.read_object_bytes(call["stdout"])
        assert rerun_proc.stderr == s_calls.read_object_bytes(call["stderr"])

    # lint / export / import / show verify and preserve every stderr/stdout call artifact
    assert s_calls.lint() == []
    assert s_calls.scan_paths() == []
    c_sh, o_sh, _ = _run_cli(["show", str(s_calls.root), res_a.derivation_sha])
    assert c_sh == 0 and "calls: 3" in o_sh
    exp_shas = {entry.sha for entry in s_calls.collect_export("calls-mod").entries}
    for call in calls_a:
        assert call["stdout"] in exp_shas and call["stderr"] in exp_shas
    dst_imp = Store.init(tmp_path / "calls_imp")
    dst_imp.import_from(s_calls.root)
    assert dst_imp.lint() == []
    assert dst_imp.read_object_bytes(calls_a[0]["stderr"]) == b"list stderr diagnostic\n"

    # Explicit --mlir-print-debuginfo changes executed list argv -> does NOT falsely skip
    res_b = split_goal(s_calls, "calls-mod", "sea-split-lemmas", ["--mlir-print-debuginfo"])
    assert res_b.skipped is False

    # Different stderr gives different derivation SHA
    _make_mock_sea_opt(
        bin_dir,
        f"""
data = sys.stdin.read()
arg_s = " ".join(sys.argv[1:])
if "which=list" in arg_s:
    sys.stderr.write("list stderr diagnostic V2\\n")
    sys.stdout.write(json.dumps({manifest!r}, indent=2) + "\\n")
elif "which=main" in arg_s:
    sys.stdout.write("MAIN:" + "|".join(sys.argv[1:]) + ":" + data)
elif "which=lemma.a" in arg_s:
    sys.stdout.write("LEMA:" + "|".join(sys.argv[1:]) + ":" + data)
""",
    )
    res_c = split_goal(s_calls, "calls-mod", "sea-split-lemmas", [], rerun=True)
    assert res_c.derivation_sha != res_a.derivation_sha

    # 2. Empty stdout on a part call fails with reef.tool-error and leaves no derivation.
    s_emp = Store.init(tmp_path / "empty_part")
    ge = s_emp.put_bytes(b"module @emp {}\n")
    _make_mock_sea_opt(
        bin_dir,
        f"""
arg_s = " ".join(sys.argv[1:])
if "which=list" in arg_s:
    sys.stdout.write(json.dumps({manifest!r}, indent=2) + "\\n")
elif "which=main" in arg_s:
    sys.stdout.write("module {{}}\\n")
elif "which=lemma.a" in arg_s:
    pass
""",
    )
    with pytest.raises(ReefError) as exc_empty:
        split_goal(s_emp, ge, "sea-split-lemmas", [])
    assert exc_empty.value.kind == "reef.tool-error"
    assert "empty stdout" in exc_empty.value.message
    assert s_emp.get_derivations(ge) == []

    # 3. Manifest with non-canonical float fields omits them with notes; UTF-8 roles round-trip.
    s_host = Store.init(tmp_path / "float_split")
    gh_f = tmp_path / "host.mlir"
    gh_f.write_bytes(b"module @host {}\n")
    gh = s_host.add_file(gh_f, name="host").goal
    float_manifest = {
        "format": "sea-split-lemmas",
        "lemmas": 1,
        "parts": [
            {"role": "main"},
            {"role": "lemma.a=b", "lemma": "a=b", "engine": 1.5, "z3_params": [2.0]},
            {"role": "lemma.été", "lemma": "été", "rests_on": ["main"]},
        ],
        "version": 1,
    }
    _make_mock_sea_opt(
        bin_dir,
        f"""
raw_man = {json.dumps(float_manifest, ensure_ascii=False)!r}
arg_s = " ".join(sys.argv[1:])
if "which=list" in arg_s:
    sys.stdout.buffer.write(raw_man.encode("utf-8"))
else:
    sys.stdout.write("module {{ sea.program @part {{}} }}\\n")
""",
    )
    c_h, o_h, e_h = _run_cli(["split", str(s_host.root), "host", "--producer=sea-split-lemmas"])
    assert c_h == 0 and e_h == "", f"out={o_h!r} err={e_h!r}"
    stored_h = s_host.get_derivations(gh)[0].data
    assert "engine" not in stored_h["subgoals"][1]["fields"]
    assert "z3_params" not in stored_h["subgoals"][1]["fields"]
    assert "omitted non-canonical manifest field" in str(stored_h["notes"])
    assert "lemma.a=b.engine" in str(stored_h["notes"])
    assert "lemma.a=b.z3_params" in str(stored_h["notes"])
    sub_lines = [line for line in o_h.splitlines() if line.startswith("subgoal: ")]
    assert len(sub_lines) == 3
    for idx, sub_line in enumerate(sub_lines):
        parsed_role, parsed_goal, parsed_fields = _parse_split_subgoal_line(sub_line)
        assert parsed_role == stored_h["subgoals"][idx]["role"]
        assert parsed_goal == stored_h["subgoals"][idx]["goal"]
        assert parsed_fields == stored_h["subgoals"][idx]["fields"]

    # 4. Signals on split: SIGHUP (129) and SIGTERM (143)
    for sig, exp_code in ((signal.SIGHUP, 129), (signal.SIGTERM, 143)):
        s_hs = Store.init(tmp_path / f"split_sig_{sig.value}")
        hg_f = tmp_path / f"hs_{sig.value}.mlir"
        hg_f.write_bytes(b"module @hs {}\n")
        hg = s_hs.add_file(hg_f, name="hs").goal
        h_flag = tmp_path / f"h_flag_{sig.value}"
        _make_mock_sea_opt(
            bin_dir,
            f"""
import pathlib, time
pathlib.Path({str(h_flag)!r}).write_text("1", encoding="utf-8")
time.sleep(20)
""",
        )
        env_h = dict(os.environ)
        env_h["SEA_BIN"] = str(bin_dir)

        def _reset_sig(s: signal.Signals = sig) -> None:
            signal.signal(s, signal.SIG_DFL)

        proc_h = sp.Popen(
            [
                sys.executable,
                "-m",
                "sea_reef.cli",
                "split",
                str(s_hs.root),
                "hs",
                "--producer=sea-split-lemmas",
            ],
            stdout=sp.PIPE,
            stderr=sp.PIPE,
            env=env_h,
            preexec_fn=_reset_sig,
        )
        dl = time.monotonic() + 5.0
        while time.monotonic() < dl and not h_flag.exists():
            time.sleep(0.01)
        assert h_flag.exists()
        proc_h.send_signal(sig)
        o_hs, e_hs = proc_h.communicate(timeout=5.0)
        assert proc_h.returncode == exp_code
        assert b"[reef.interrupted]" in e_hs
        assert b"Traceback" not in o_hs and b"Traceback" not in e_hs
        assert s_hs.get_derivations(hg) == []
        assert list((s_hs.root / "tmp").iterdir()) == []

    # 5. Derivation `calls` validation (bad shapes rejected; dangling refs caught by lint/import)
    from sea_reef.canonical import encode_canonical_json, sha256_bytes
    from sea_reef.records import make_derivation_record, make_manual_producer

    s_val = Store.init(tmp_path / "calls_validate")
    gv = s_val.put_bytes(b"module @v {}\n")
    sv = s_val.put_bytes(b"module @sv {}\n")
    prod_v = make_manual_producer("m", "")
    with pytest.raises(ReefError) as exc_badc:
        make_derivation_record(
            gv,
            "split",
            "exact",
            prod_v,
            [{"role": "p", "goal": sv}],
            calls=[{"argv": [], "exit": 0, "stdout": sv, "stderr": sv}],
        )
    assert exc_badc.value.kind == "reef.bad-derivation"

    missing_err = sha256_bytes(b"never-stored-stderr")
    bad_d = make_derivation_record(
        gv,
        "split",
        "exact",
        prod_v,
        [{"role": "p", "goal": sv}],
        calls=[{"argv": ["sea-opt"], "exit": 0, "stdout": sv, "stderr": missing_err}],
    )
    bad_d_sha = s_val.put_bytes(encode_canonical_json(bad_d))
    s_val.put_marker(s_val.root / "derivations" / gv / bad_d_sha)
    assert any(f.kind == "reef.dangling" for f in s_val.lint())
    s_val_dst = Store.init(tmp_path / "calls_val_dst")
    with pytest.raises(ReefError) as exc_impd:
        s_val_dst.import_from(s_val.root)
    assert exc_impd.value.kind == "reef.dangling"


_MULTI_PART_MANIFEST = {
    "format": "sea-split-lemmas",
    "lemmas": 1,
    "parts": [
        {"role": "main", "rests_on": ["lemma.a"]},
        {"role": "lemma.a", "rests_on": []},
    ],
    "version": 1,
}


def test_split_printed_producer_and_fields_equal_stored(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    bin_dir = tmp_path / "bin_sp_stored"
    bin_dir.mkdir()
    _make_mock_sea_opt(
        bin_dir,
        f"""
sys.stdin.read()
if "which=list" in " ".join(sys.argv[1:]):
    sys.stderr.write("list-err\\n")
    sys.stdout.write(json.dumps({_MULTI_PART_MANIFEST!r}, indent=2) + "\\n")
else:
    sys.stdout.write("module {{}} // " + " ".join(sys.argv[1:]) + "\\n")
""",
    )
    monkeypatch.setenv("SEA_BIN", str(bin_dir))
    s = Store.init(tmp_path / "sp_stored")
    gf = tmp_path / "g.mlir"
    gf.write_bytes(b"module @g {}\n")
    g = s.add_file(gf, name="g").goal
    for expected_skipped in (False, True):
        code, out, _err = _run_cli(
            ["split", str(s.root), "g", "--producer=sea-split-lemmas", "--format=jsonl"]
        )
        assert code == 0
        objs = [json.loads(line) for line in out.splitlines()]
        sp = next(o for o in objs if o["kind"] == "split")
        assert sp["skipped"] is expected_skipped
        stored = s.show(sp["derivation"]).data
        assert stored is not None
        assert stored["producer"]["tool"]["version"] == "sea-opt 0.12.0"
        assert sp["producer"] == stored["producer"]
        assert sp["goal"] == stored["goal"] == g
        subs = [o for o in objs if o["kind"] == "split.subgoal"]
        assert all(o["derivation"] == sp["derivation"] for o in subs)
        assert [(o["role"], o["goal"], o["fields"]) for o in subs] == [
            (x["role"], x["goal"], x["fields"]) for x in stored["subgoals"]
        ]

        code_t, out_t, _err_t = _run_cli(["split", str(s.root), "g", "--producer=sea-split-lemmas"])
        assert code_t == 0
        lines_t = out_t.splitlines()
        assert f"derivation: {sp['derivation']}" in lines_t
        assert "status: skipped" in lines_t
        sub_lines_t = [line for line in lines_t if line.startswith("subgoal: ")]
        assert [_parse_split_subgoal_line(line) for line in sub_lines_t] == [
            (x["role"], x["goal"], x["fields"]) for x in stored["subgoals"]
        ]


def test_split_bytes_stdin_argv_and_manifest_whole(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    bin_dir = tmp_path / "bin_whole"
    bin_dir.mkdir()
    log_dir = tmp_path / "log_whole"
    log_dir.mkdir()
    man_text = json.dumps(_MULTI_PART_MANIFEST, indent=2) + "\n"
    _make_mock_sea_opt(
        bin_dir,
        f"""
import os
data = sys.stdin.buffer.read()
n = len(os.listdir({str(log_dir)!r}))
open(os.path.join({str(log_dir)!r}, f"{{n:02d}}.json"), "w").write(
    json.dumps({{"argv": sys.argv[1:], "stdin": data.decode("latin-1")}})
)
if "which=list" in " ".join(sys.argv[1:]):
    sys.stdout.write({man_text!r})
else:
    sys.stdout.write("module {{}}  \\n\\n")
""",
    )
    monkeypatch.setenv("SEA_BIN", str(bin_dir))
    s = Store.init(tmp_path / "sp_whole")
    goal_bytes = b"module @g {}"
    g = s.put_bytes(goal_bytes)
    opts = ["--some-opt", "x y"]
    res = split_goal(s, g, "sea-split-lemmas", opts)
    d = s.show(res.derivation_sha).data
    assert d is not None
    logs = [json.loads(p.read_text(encoding="utf-8")) for p in sorted(log_dir.iterdir())]
    assert len(logs) == len(d["calls"]) == 3
    for lg, call in zip(logs, d["calls"], strict=True):
        assert lg["stdin"].encode("latin-1") == goal_bytes
        assert lg["argv"] == call["argv"][1:]
        for opt in opts:
            assert opt in call["argv"]
    assert s.read_object_bytes(d["outputs"]["manifest"]) == man_text.encode("utf-8")
    assert s.read_object_bytes(d["calls"][0]["stdout"]) == man_text.encode("utf-8")
    for sg, call in zip(d["subgoals"], d["calls"][1:], strict=True):
        assert s.read_object_bytes(sg["goal"]) == s.read_object_bytes(call["stdout"])
        assert s.read_object_bytes(sg["goal"]) == b"module {}  \n\n"
        assert sg["fields"]["argv"] == call["argv"]


def test_split_text_status_skipped_on_skip(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    bin_dir = tmp_path / "bin_skip_txt"
    bin_dir.mkdir()
    _make_mock_sea_opt(
        bin_dir,
        f"""
sys.stdin.read()
if "which=list" in " ".join(sys.argv[1:]):
    sys.stdout.write(json.dumps({_MULTI_PART_MANIFEST!r}, indent=2) + "\\n")
else:
    sys.stdout.write("module {{}}\\n")
""",
    )
    monkeypatch.setenv("SEA_BIN", str(bin_dir))
    s = Store.init(tmp_path / "sp_skip_txt")
    gf = tmp_path / "g.mlir"
    gf.write_bytes(b"module @g {}\n")
    s.add_file(gf, name="g")
    _run_cli(["split", str(s.root), "g", "--producer=sea-split-lemmas"])
    code, out, _err = _run_cli(["split", str(s.root), "g", "--producer=sea-split-lemmas"])
    assert code == 0
    assert "status: skipped" in out.splitlines()
    assert "created: false" in out.splitlines()


def test_derivation_calls_reader_and_writer_validation(tmp_path: Path) -> None:
    from sea_reef.canonical import encode_canonical_json, sha256_bytes
    from sea_reef.records import make_derivation_record, make_manual_producer
    from sea_reef.store import SubgoalInput

    s = Store.init(tmp_path / "calls_rw_val")
    g = s.put_bytes(b"module @g {}\n")
    sub = s.put_bytes(b"module @s {}\n")
    prod = make_manual_producer("m", "")

    # Writer rejects missing stdout/stderr objects in calls before storing the derivation.
    missing_sha = sha256_bytes(b"absent-stream")
    for field_name in ("stdout", "stderr"):
        call_entry = {"argv": ["t"], "exit": 0, "stdout": sub, "stderr": sub}
        call_entry[field_name] = missing_sha
        with pytest.raises(ReefError) as exc_w:
            s.add_derivation(
                g,
                "r",
                "exact",
                prod,
                [SubgoalInput("p", goal_sha=sub)],
                calls=[call_entry],
            )
        assert exc_w.value.kind == "reef.missing-object"
    assert s.get_derivations(g) == []

    # Reader validates every bad calls shape via lint and tree with reef.bad-derivation.
    base_d = make_derivation_record(g, "r", "exact", prod, [{"role": "p", "goal": sub}])
    bad_calls_cases: list[object] = [
        [1],
        [],
        [{"argv": [], "exit": 0, "stdout": sub, "stderr": sub}],
        [{"argv": ["t"], "exit": "1", "stdout": sub, "stderr": sub}],
        [{"argv": ["t"], "exit": True, "stdout": sub, "stderr": sub}],
        [{"argv": ["t"], "exit": 0, "stdout": sub, "stderr": "x"}],
    ]
    for bad in bad_calls_cases:
        d = dict(base_d)
        d["calls"] = bad
        d_sha = s.put_bytes(encode_canonical_json(d))
        s.put_marker(s.root / "derivations" / g / d_sha)

    lint_kinds = [f.kind for f in s.lint()]
    assert lint_kinds.count("reef.bad-derivation") >= len(bad_calls_cases)
    code_tree, _out_tree, err_tree = _run_cli(["tree", str(s.root), g])
    assert code_tree == 1
    assert "[reef.bad-derivation]" in err_tree


def test_split_v013_manifest_axioms_preserved_and_axiom_only_refused(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    bin_dir = tmp_path / "bin_v013_sp"
    bin_dir.mkdir()
    v013_manifest = {
        "axioms": [{"check": "none", "lemma": "g_ge", "role": "axiom"}],
        "format": "sea-split-lemmas",
        "lemmas": 1,
        "parts": [
            {
                "axioms": ["g_ge"],
                "programs": [{"axioms": ["g_ge"], "name": "main", "rests_on": ["lemma.id_add"]}],
                "rests_on": ["lemma.id_add"],
                "role": "main",
            },
            {
                "lemma": "id_add",
                "program": "lemma.id_add",
                "rests_on": [],
                "role": "lemma.id_add",
            },
        ],
        "version": 1,
    }
    _make_mock_sea_opt(
        bin_dir,
        f"""
sys.stdin.read()
arg_s = " ".join(sys.argv[1:])
if "which=list" in arg_s:
    sys.stdout.write(json.dumps({v013_manifest!r}, indent=2) + "\\n")
elif "which=main" in arg_s:
    sys.stdout.write("module {{ sea.program @main {{}} }} loc(#loc)\\n")
elif "which=lemma.id_add" in arg_s:
    sys.stdout.write("module {{ sea.program @lemma.id_add {{}} }} loc(#loc)\\n")
""",
        version="sea-opt 0.13.0",
    )
    monkeypatch.setenv("SEA_BIN", str(bin_dir))
    s = Store.init(tmp_path / "sp_v013")
    mf = tmp_path / "mixed.mlir"
    mf.write_bytes(
        b"module { sea.lemma @g_ge axiom {} sea.lemma @id_add {} sea.program @main {} }\n"
    )
    s.add_file(mf, name="mixed")

    code, out, err = _run_cli(
        ["split", str(s.root), "mixed", "--producer=sea-split-lemmas", "--format=jsonl"]
    )
    assert code == 0 and err == ""
    objs = [json.loads(line) for line in out.splitlines()]
    sp = next(o for o in objs if o["kind"] == "split")
    subs = [o for o in objs if o["kind"] == "split.subgoal"]
    assert subs[0]["role"] == "main"
    assert subs[0]["fields"]["axioms"] == ["g_ge"]
    stored = s.show(sp["derivation"]).data
    assert stored is not None
    assert stored["discharges"] == ["lemma-obligations"]
    assert stored["subgoals"][0]["fields"]["axioms"] == ["g_ge"]

    # Axiom-only manifest (lemmas == 0, axioms present) -> reef.split-no-lemmas.
    axiom_only_manifest = {
        "axioms": [{"check": "none", "lemma": "g_ge", "role": "axiom"}],
        "format": "sea-split-lemmas",
        "lemmas": 0,
        "parts": [
            {
                "axioms": ["g_ge"],
                "programs": [{"axioms": ["g_ge"], "name": "main", "rests_on": []}],
                "rests_on": [],
                "role": "main",
            }
        ],
        "version": 1,
    }
    _make_mock_sea_opt(
        bin_dir,
        f"sys.stdin.read()\nsys.stdout.write(json.dumps({axiom_only_manifest!r}) + '\\n')",
        version="sea-opt 0.13.0",
    )
    af = tmp_path / "axiom_only.mlir"
    af.write_bytes(b"module { sea.lemma @g_ge axiom {} sea.program @main {} }\n")
    s.add_file(af, name="ax")
    c_ax, o_ax, e_ax = _run_cli(
        ["split", str(s.root), "ax", "--producer=sea-split-lemmas", "--format=jsonl"]
    )
    assert c_ax == 1 and e_ax == ""
    diag = json.loads(o_ax.strip())
    assert diag["kind"] == "diag" and diag["tag"] == "reef.split-no-lemmas"
