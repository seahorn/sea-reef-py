"""Tests for the producer framework, sea-vc, and sea-run-fuzz adapters."""

from __future__ import annotations

import json
import stat
import sys
from pathlib import Path
from typing import Any

import pytest

from sea_reef.canonical import encode_canonical_json, validate_canonical_value
from sea_reef.errors import ReefError
from sea_reef.producers import (
    SanitizeDepthError,
    clean_tool_env,
    find_tool_binary,
    get_run_producer,
    list_run_producers,
    parse_jsonl_lines_checked,
    probe_tool,
    sanitize_no_floats,
)
from sea_reef.producers.sea_run_fuzz import SeaRunFuzzProducer
from sea_reef.producers.sea_vc import SeaVcProducer


def _write_exec_script(path: Path, body: str) -> Path:
    path.write_text(body, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return path


def _make_mock_sea_vc(bin_dir: Path, handler_py: str, version: str = "sea-vc 0.11.0") -> Path:
    script = f"""#!/usr/bin/env python3
import json
import os
import signal
import sys

if "--version" in sys.argv:
    print({version!r})
    sys.exit(0)

{handler_py}
"""
    return _write_exec_script(bin_dir / "sea-vc", script)


def _make_mock_sea_run(bin_dir: Path, handler_py: str, version: str = "sea-run 0.11.0") -> Path:
    script = f"""#!/usr/bin/env python3
import json
import os
import signal
import sys
from pathlib import Path
from typing import Any

if "--version" in sys.argv:
    print({version!r})
    sys.exit(0)

{handler_py}
"""
    return _write_exec_script(bin_dir / "sea-run", script)


def test_registry_and_env_helpers(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    assert list_run_producers() == ("sea-run-fuzz", "sea-vc")
    assert get_run_producer("sea-vc").tool_name == "sea-vc"
    assert get_run_producer("sea-run-fuzz").tool_name == "sea-run"
    with pytest.raises(ReefError) as exc_info:
        get_run_producer("no-such-producer")
    assert exc_info.value.kind == "reef.usage"

    monkeypatch.setenv("SEA_LOG", "debug")
    monkeypatch.setenv("SEA_LOG_FILE", "out.log")
    monkeypatch.setenv("SEA_MLIR_PROFILE_PATH", "prof")
    monkeypatch.setenv("KEEP_ME", "yes")
    env = clean_tool_env()
    assert "SEA_LOG" not in env
    assert "SEA_LOG_FILE" not in env
    assert "SEA_MLIR_PROFILE_PATH" not in env
    assert env["KEEP_ME"] == "yes"

    raw = b'\n{"kind":"ok"}\nnot-json\n[1,2,3]\n{"a":1}\n'
    recs, had_err = parse_jsonl_lines_checked(raw)
    assert recs == [{"kind": "ok"}, {"a": 1}] and had_err is True

    monkeypatch.setenv("SEA_BIN", str(tmp_path))
    monkeypatch.setenv("PATH", "")
    with pytest.raises(ReefError) as missing_exc:
        find_tool_binary("sea-vc")
    assert missing_exc.value.kind == "reef.tool-not-found"

    tool_path = _write_exec_script(tmp_path / "sea-vc", f"#!{sys.executable}\nprint()\n")
    assert find_tool_binary("sea-vc") == tool_path
    info = probe_tool("sea-vc")
    assert info.version == "unknown"

    # Multi-line --version output captures ONLY the first non-empty line.
    _write_exec_script(
        tmp_path / "sea-vc",
        f"#!{sys.executable}\nprint('\\nsea-vc 0.11.0\\nLLVM version 19.0.0\\n')\n",
    )
    assert probe_tool("sea-vc").version == "sea-vc 0.11.0"

    # Also verify PATH fallback when SEA_BIN does not contain the binary.
    path_dir = tmp_path / "on_path"
    path_dir.mkdir()
    path_tool = _write_exec_script(
        path_dir / "sea-run", f"#!{sys.executable}\nprint('sea-run 0.11.0')\n"
    )
    monkeypatch.setenv("PATH", str(path_dir))
    assert find_tool_binary("sea-run") == path_tool

    _write_exec_script(
        tmp_path / "sea-vc",
        f"#!{sys.executable}\nimport sys\nsys.exit(2)\n",
    )
    with pytest.raises(ReefError) as err_exc:
        probe_tool("sea-vc")
    assert err_exc.value.kind == "reef.tool-error"


def test_sea_vc_plan_argv() -> None:
    prod = SeaVcProducer()
    assert prod.plan_argv(["--lower", "--solver=z3"]) == [
        "sea-vc",
        "--lower",
        "--solver=z3",
        "--format=jsonl",
        "-",
    ]
    assert prod.plan_argv(["--lower", "--range-fold=check"]) == [
        "sea-vc",
        "--lower",
        "--range-fold=check",
        "--format=jsonl",
        "-",
    ]
    for bad in ("--format", "--format=text", "-"):
        with pytest.raises(ReefError) as exc_info:
            prod.plan_argv([bad])
        assert exc_info.value.kind == "reef.usage"


def test_sea_vc_unsat_under_and_floats_and_env(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    _make_mock_sea_vc(
        bin_dir,
        """
assert "SEA_LOG" not in os.environ
assert "SEA_LOG_FILE" not in os.environ
assert "SEA_MLIR_PROFILE_PATH" not in os.environ
goal = sys.stdin.read()
assert goal == "GOAL-MLIR"
recs = [
    {"kind": "program", "name": "demo", "vc_float": 0.25},
    {"kind": "stat", "key": "vc-time", "value": 0.123},
    {"kind": "stat", "key": "assume.addr0-is-null", "null-uses": 0, "flag": True},
    {"kind": "stat", "key": "assume.unroll-bound", "cuts": 2, "solve-time": 0.5},
    {"kind": "stat", "key": "assume.approx-fp", "weight": 0.5},
    {"kind": "diag", "level": "warning", "tag": "overflow-assume", "message": "w"},
    {"kind": "stat", "key": "vc.range-fold", "wrap-flags": 1},
    {"kind": "split-asserts.under", "under": "part-a, part-b, none"},
    {"kind": "result", "value": "unsat", "time": 0.01},
]
for r in recs:
    print(json.dumps(r))
""",
    )
    monkeypatch.setenv("SEA_BIN", str(bin_dir))
    monkeypatch.setenv("SEA_LOG", "all")
    monkeypatch.setenv("SEA_LOG_FILE", "x.log")
    monkeypatch.setenv("SEA_MLIR_PROFILE_PATH", "p")

    tool = probe_tool("sea-vc")
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    out = SeaVcProducer().run(tool, b"GOAL-MLIR", ["--lower", "--solver=z3"], scratch)

    assert out.reading == "claim-holds"
    assert out.reason is None
    assert out.under == (
        "approx-fp",
        "overflow-assume",
        "part-a",
        "part-b",
        "unroll-bound",
        "wrap-flags",
    )
    assert out.details["status"] == "unsat"
    assert out.details["exit"] == 0
    assert out.details["under_source"] == "producer"
    assert out.details["solver"] == "z3"
    assert out.details["program"] == {"kind": "program", "name": "demo"}
    assert out.details["result"] == {"kind": "result", "value": "unsat"}
    validate_canonical_value(out.details)
    assert b'"kind": "program"' in out.outputs["stdout"]
    assert b'"value": "unsat"' in out.outputs["stdout"]
    assert "ledger" in out.outputs
    assert b"assume.unroll-bound" in out.outputs["ledger"]

    # Explicit kind:"under" from sea-vc overrides producer collection.
    _make_mock_sea_vc(
        bin_dir,
        """
print(json.dumps({"kind": "stat", "key": "assume.ignored", "count": 5}))
print(json.dumps({"kind": "under", "names": ["explicit-b", "explicit-a"]}))
print(json.dumps({"kind": "result", "value": "unsat"}))
""",
    )
    tool2 = probe_tool("sea-vc")
    out2 = SeaVcProducer().run(tool2, b"GOAL", [], scratch)
    assert out2.reading == "claim-holds"
    assert out2.under == ("explicit-a", "explicit-b")
    assert out2.details["under_source"] == "sea-vc"


def test_sea_vc_sat_unknown_other_exit_codes_and_follows_tool(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    monkeypatch.setenv("SEA_BIN", str(bin_dir))
    prod = SeaVcProducer()

    # Confirmed sat
    _make_mock_sea_vc(
        bin_dir,
        """
print(json.dumps({"kind": "replay", "status": "assert-failed"}))
print(json.dumps({"kind": "validate", "checked": 1, "mismatches": 0, "dontcare": 0}))
print(json.dumps({"kind": "result", "value": "sat"}))
""",
    )
    out = prod.run(probe_tool("sea-vc"), b"G", ["--lower"], scratch)
    assert out.reading == "claim-fails"
    assert out.reason is None
    assert out.details["status"] == "sat"
    assert out.details["replay_status"] == "assert-failed"

    # Unconfirmed sat (missing replay)
    _make_mock_sea_vc(bin_dir, 'print(json.dumps({"kind": "result", "value": "sat"}))')
    out = prod.run(probe_tool("sea-vc"), b"G", [], scratch)
    assert out.reading == "none"
    assert out.reason == "unconfirmed-sat"

    # Unconfirmed sat (validate mismatches != 0)
    _make_mock_sea_vc(
        bin_dir,
        """
print(json.dumps({"kind": "replay", "status": "assert-failed"}))
print(json.dumps({"kind": "validate", "checked": 1, "mismatches": 1}))
print(json.dumps({"kind": "result", "value": "sat"}))
""",
    )
    out = prod.run(probe_tool("sea-vc"), b"G", [], scratch)
    assert out.reading == "none"
    assert out.reason == "unconfirmed-sat"

    # rc=0 with no verdict
    _make_mock_sea_vc(bin_dir, 'print(json.dumps({"kind": "result", "value": "none"}))')
    out = prod.run(probe_tool("sea-vc"), b"G", [], scratch)
    assert out.reading == "none"
    assert out.reason == "no-verdict"
    assert out.details["status"] == "error"

    # Unknown reasons (rc 3, 8, 9, 10)
    cases = [
        (3, [{"kind": "stat", "key": "solve-timeout"}], "timeout"),
        (3, [{"kind": "stat", "key": "mem-limit"}], "mem-limit"),
        (8, [], "budget"),
        (9, [], "unroll-bound"),
        (10, [], "summary-cex"),
        (3, [], "unknown"),
    ]
    for rc, recs, expected_reason in cases:
        lines = "\n".join(f"print(json.dumps({r!r}))" for r in recs)
        _make_mock_sea_vc(bin_dir, f"{lines}\nsys.exit({rc})")
        out = prod.run(probe_tool("sea-vc"), b"G", [], scratch)
        assert out.reading == "none"
        assert out.reason == expected_reason
        assert out.details["status"] == "unknown"

    # rc 4 inconclusive, rc 1 error, rc 2 bug, rc 5/6/7 untrusted, rc 11 crash, signal < 0
    _make_mock_sea_vc(bin_dir, "sys.exit(4)")
    out = prod.run(probe_tool("sea-vc"), b"G", [], scratch)
    assert (out.reading, out.reason, out.details["status"]) == (
        "none",
        "inconclusive",
        "inconclusive",
    )

    _make_mock_sea_vc(
        bin_dir,
        'print(json.dumps({"kind": "result", "value": "error", "reason": "bad-input"}))\n'
        "sys.exit(1)",
    )
    out = prod.run(probe_tool("sea-vc"), b"G", [], scratch)
    assert (out.reading, out.reason, out.details["status"]) == ("none", "bad-input", "error")

    _make_mock_sea_vc(bin_dir, "sys.exit(2)")
    out = prod.run(probe_tool("sea-vc"), b"G", [], scratch)
    assert (out.reading, out.reason, out.details["status"]) == ("none", "bug", "bug")

    for code in (5, 6, 7):
        _make_mock_sea_vc(bin_dir, f"sys.exit({code})")
        out = prod.run(probe_tool("sea-vc"), b"G", [], scratch)
        assert (out.reading, out.reason, out.details["status"]) == (
            "none",
            "untrusted",
            "untrusted",
        )

    _make_mock_sea_vc(bin_dir, "sys.exit(11)")
    out = prod.run(probe_tool("sea-vc"), b"G", [], scratch)
    assert (out.reading, out.reason, out.details["status"]) == ("none", "crash", "crash")

    _make_mock_sea_vc(bin_dir, "os.kill(os.getpid(), signal.SIGKILL)")
    out = prod.run(probe_tool("sea-vc"), b"G", [], scratch)
    assert out.reading == "none"
    assert out.reason == "signal-9"
    assert out.details["status"] == "crash"
    assert out.details["signal"] == 9

    # Producer follows sea-vc's own output without an option allowlist:
    # --reach with result=none -> reading=none, reason=no-verdict;
    # --range-fold=check with result=unsat -> reading=claim-holds.
    _make_mock_sea_vc(
        bin_dir,
        'print(json.dumps({"kind": "result", "value": "none"}))',
    )
    out = prod.run(probe_tool("sea-vc"), b"G", ["--lower", "--reach"], scratch)
    assert out.reading == "none"
    assert out.reason == "no-verdict"
    assert out.details["status"] == "error"

    _make_mock_sea_vc(
        bin_dir,
        """
print(json.dumps({"kind": "under", "names": ["addr0-is-null"]}))
print(json.dumps({"kind": "result", "value": "unsat"}))
""",
    )
    out = prod.run(probe_tool("sea-vc"), b"G", ["--lower", "--range-fold=check"], scratch)
    assert out.reading == "claim-holds"
    assert out.reason is None
    assert out.under == ("addr0-is-null",)
    assert out.details["status"] == "unsat"

    # Non-zero exit with contradictory sat/unsat result record -> untrusted
    for bad_rc, bad_val in ((1, "unsat"), (3, "sat")):
        _make_mock_sea_vc(
            bin_dir,
            f'print(json.dumps({{"kind": "result", "value": {bad_val!r}}}))\nsys.exit({bad_rc})',
        )
        out = prod.run(probe_tool("sea-vc"), b"G", [], scratch)
        assert (out.reading, out.reason, out.details["status"]) == (
            "none",
            "untrusted",
            "untrusted",
        )


def test_sea_run_fuzz_plan_argv_and_classifications(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    prod = SeaRunFuzzProducer()
    assert prod.plan_argv(["--seed=7"]) == [
        "sea-run",
        "goal.mlir",
        "--seed=7",
        "--fuzz=1000",
        "--fuzz-out=out",
        "--format=jsonl",
    ]
    assert prod.plan_argv(["--fuzz=200"]) == [
        "sea-run",
        "goal.mlir",
        "--fuzz=200",
        "--fuzz-out=out",
        "--format=jsonl",
    ]
    for bad in ("--format", "--format=text", "--fuzz-out", "--fuzz-out=other"):
        with pytest.raises(ReefError) as exc_info:
            prod.plan_argv([bad])
        assert exc_info.value.kind == "reef.usage"

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    monkeypatch.setenv("SEA_BIN", str(bin_dir))

    # Evidence with realistic sea-run 0.11.0 fuzz.trials string
    _make_mock_sea_run(
        bin_dir,
        """
assert Path("goal.mlir").read_bytes() == b"FUZZ-GOAL"
for rec in (
    {
        "kind": "stat",
        "key": "fuzz.trials",
        "value": "54 seeds=0 time=0.001 execs/s=72779 steps=323 steps/s=435326",
    },
    {
        "kind": "stat",
        "key": "fuzz.status",
        "halted": 50,
        "assert-failed": 0,
        "assume-blocked": 4,
        "step-limit": 0,
        "error": 0,
    },
    {
        "kind": "stat",
        "key": "fuzz.coverage",
        "blocks": 12,
        "blocks-total": 15,
        "edges": 18,
        "assumes": 2,
        "assumes-total": 2,
        "paths": 9,
    },
):
    print(json.dumps(rec))
""",
    )
    scratch1 = tmp_path / "s1"
    scratch1.mkdir()
    out = prod.run(probe_tool("sea-run"), b"FUZZ-GOAL", ["--seed=42"], scratch1)
    assert out.reading == "evidence"
    assert out.reason is None
    assert out.details["seed"] == 42
    assert out.details["trials"] == 54
    assert out.details["steps"] == 323
    assert out.details["status"]["halted"] == 50
    assert out.details["coverage"]["blocks"] == 12
    validate_canonical_value(out.details)

    # Failure in stdout derives claim-fails directly without reading scratch files.
    _make_mock_sea_run(
        bin_dir,
        """
for rec in (
    {"kind": "stat", "key": "fuzz.trials", "value": "3 steps=10"},
    {
        "kind": "stat",
        "key": "fuzz.status",
        "halted": 2,
        "assert-failed": 1,
        "assume-blocked": 0,
        "step-limit": 0,
        "error": 0,
    },
    {"kind": "stat", "key": "fuzz.failure", "trial": 3, "file": "out/fail0.bin", "at": "main:4"},
):
    print(json.dumps(rec))
""",
    )
    scratch2 = tmp_path / "s2"
    scratch2.mkdir()
    out = prod.run(probe_tool("sea-run"), b"G", [], scratch2)
    assert out.reading == "claim-fails"
    assert out.reason is None
    assert "failing_input" not in out.outputs
    assert out.details["failure_trial"] == 3
    assert out.details["failure_at"] == "main:4"
    assert out.details["failure_kind"] == "assert-failed"

    # Untrusted scratch file paths (relative traversal or external secret file) are never read.
    secret = tmp_path / "secret.txt"
    secret.write_text("do-not-read", encoding="utf-8")
    _make_mock_sea_run(
        bin_dir,
        f"""
rec = {{"kind": "stat", "key": "fuzz.failure", "trial": 1, "file": {str(secret)!r}, "at": "x"}}
print(json.dumps(rec))
""",
    )
    scratch3_abs = tmp_path / "s3_abs"
    scratch3_abs.mkdir()
    out_abs = prod.run(probe_tool("sea-run"), b"G", [], scratch3_abs)
    assert out_abs.reading == "claim-fails"
    assert "failing_input" not in out_abs.outputs

    # Non-zero exit with valid fuzz.status or fuzz.failure NEVER reads evidence or claim-fails.
    for rc_fail in (1, 2):
        _make_mock_sea_run(
            bin_dir,
            f"""
print(json.dumps({{
    "kind": "stat", "key": "fuzz.status",
    "halted": 50, "assert-failed": 0, "assume-blocked": 0, "step-limit": 0, "error": 0,
}}))
sys.exit({rc_fail})
""",
        )
        sc_nz1 = tmp_path / f"sc_nz_ev_{rc_fail}"
        sc_nz1.mkdir()
        out_nz1 = prod.run(probe_tool("sea-run"), b"G", [], sc_nz1)
        assert out_nz1.reading == "none"
        assert out_nz1.reason == "error"

        _make_mock_sea_run(
            bin_dir,
            f"""
Path("out").mkdir(exist_ok=True)
Path("out/failure-1.txt").write_bytes(b"witness")
print(json.dumps({{
    "kind": "stat", "key": "fuzz.status",
    "halted": 1, "assert-failed": 1, "assume-blocked": 0, "step-limit": 0, "error": 0,
}}))
print(json.dumps({{
    "kind": "stat", "key": "fuzz.failure",
    "trial": 1, "file": "out/failure-1.txt", "at": "main:1",
}}))
sys.exit({rc_fail})
""",
        )
        sc_nz2 = tmp_path / f"sc_nz_cf_{rc_fail}"
        sc_nz2.mkdir()
        out_nz2 = prod.run(probe_tool("sea-run"), b"G", [], sc_nz2)
        assert out_nz2.reading == "none"
        assert out_nz2.reason == "error"
        assert "failing_input" not in out_nz2.outputs

    # memory-safety rc=4
    _make_mock_sea_run(
        bin_dir,
        """
print(json.dumps({"kind": "stat", "key": "fuzz.memory-safety", "trial": 2, "at": "load:1"}))
sys.exit(4)
""",
    )
    scratch4 = tmp_path / "s4"
    scratch4.mkdir()
    out = prod.run(probe_tool("sea-run"), b"G", [], scratch4)
    assert out.reading == "none"
    assert out.reason == "memory-safety"

    # no-run-reached-the-end (halted == 0)
    _make_mock_sea_run(
        bin_dir,
        """
rec = {
    "kind": "stat",
    "key": "fuzz.status",
    "halted": 0,
    "assert-failed": 0,
    "assume-blocked": 10,
    "step-limit": 0,
    "error": 0,
}
print(json.dumps(rec))
""",
    )
    scratch5 = tmp_path / "s5"
    scratch5.mkdir()
    out = prod.run(probe_tool("sea-run"), b"G", [], scratch5)
    assert out.reading == "none"
    assert out.reason == "no-run-reached-the-end"

    # replay-mismatch (non-zero rc)
    _make_mock_sea_run(
        bin_dir,
        """
rec = {"kind": "diag", "level": "error", "tag": "fuzz.replay-mismatch", "message": "mismatch"}
print(json.dumps(rec))
sys.exit(1)
""",
    )
    scratch6 = tmp_path / "s6"
    scratch6.mkdir()
    out = prod.run(probe_tool("sea-run"), b"G", [], scratch6)
    assert out.reading == "none"
    assert out.reason == "replay-mismatch"

    # rc == 0 with replay-mismatch + fuzz.failure -> replay-mismatch (never refutation)
    _make_mock_sea_run(
        bin_dir,
        """
for rec in (
    {"kind": "diag", "level": "error", "tag": "fuzz.replay-mismatch", "message": "mismatch"},
    {"kind": "stat", "key": "fuzz.failure", "trial": 1, "file": "out/f.bin", "at": "main:0"},
    {
        "kind": "stat",
        "key": "fuzz.status",
        "halted": 10,
        "assert-failed": 1,
        "assume-blocked": 0,
        "step-limit": 0,
        "error": 0,
    },
):
    print(json.dumps(rec))
""",
    )
    scratch7 = tmp_path / "s7"
    scratch7.mkdir()
    out = prod.run(probe_tool("sea-run"), b"G", [], scratch7)
    assert out.reading == "none"
    assert out.reason == "replay-mismatch"

    # rc == 0 with memory-error / assert-failed / lemma-violated / error -> never evidence
    status_guards = [
        ({"halted": 10, "memory-error": 1}, "memory-safety"),
        ({"halted": 10, "assert-failed": 1}, "unconfirmed-failure"),
        ({"halted": 10, "lemma-violated": 1}, "unconfirmed-failure"),
        ({"halted": 10, "error": 1}, "error"),
    ]
    for idx, (extra, expected_reason) in enumerate(status_guards):
        rec = {
            "kind": "stat",
            "key": "fuzz.status",
            "halted": 0,
            "assert-failed": 0,
            "assume-blocked": 0,
            "step-limit": 0,
            "error": 0,
            **extra,
        }
        _make_mock_sea_run(bin_dir, f"print(json.dumps({rec!r}))")
        scratch_g = tmp_path / f"sg{idx}"
        scratch_g.mkdir()
        out = prod.run(probe_tool("sea-run"), b"G", [], scratch_g)
        assert out.reading == "none"
        assert out.reason == expected_reason

    # fuzz.lemma-violated (rc == 0) -> claim-fails and failure_kind from stdout alone
    _make_mock_sea_run(
        bin_dir,
        """
for rec in (
    {"kind": "stat", "key": "fuzz.trials", "value": "5 steps=15"},
    {
        "kind": "stat",
        "key": "fuzz.status",
        "halted": 4,
        "assert-failed": 0,
        "lemma-violated": 1,
        "assume-blocked": 0,
        "step-limit": 0,
        "error": 0,
    },
    {
        "kind": "stat",
        "key": "fuzz.lemma-violated",
        "trial": 5,
        "file": "out/lemma_fail.bin",
        "at": "lemma:bad_gt",
    },
):
    print(json.dumps(rec))
""",
    )
    scratch8 = tmp_path / "s8"
    scratch8.mkdir()
    out = prod.run(probe_tool("sea-run"), b"G", [], scratch8)
    assert out.reading == "claim-fails"
    assert out.reason is None
    assert "failing_input" not in out.outputs
    assert out.details["status"]["lemma-violated"] == 1
    assert out.details["failure_trial"] == 5
    assert out.details["failure_at"] == "lemma:bad_gt"
    assert out.details["failure_kind"] == "lemma-violated"


def test_sanitize_no_floats_handles_int64_bounds_bools_and_surrogates() -> None:
    huge = 1 << 80
    neg_huge = -(1 << 80)
    raw = {
        "ok_int": 42,
        "ok_bool": True,
        "huge_int": huge,
        "neg_huge_int": neg_huge,
        "drop_float": 1.25,
        "bad_str": "prefix-\ud800-suffix",
        "nested": [1, 2.5, False, huge, "x\udfffy"],
        "non_ascii_λ": "ignored",
    }
    cleaned = sanitize_no_floats(raw)
    assert cleaned == {
        "ok_int": 42,
        "ok_bool": True,
        "huge_int": str(huge),
        "neg_huge_int": str(neg_huge),
        "bad_str": "prefix-?-suffix",
        "nested": [1, False, str(huge), "x?y"],
    }
    validate_canonical_value(cleaned)
    encoded = encode_canonical_json(cleaned)
    assert encoded.endswith(b"\n")


def test_bare_argv0_tool_name_and_arbitrary_options(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # Arbitrary options (including path-like options) are accepted by plan_argv as facts.
    for opts in (
        ["--fuzz=50", "--solver=z3", "--z3-param=x=1", "--range-fold=check"],
        ["--fuzz-coverage-out=out/cov.json"],
        ["--opt=/", "--opt=x:1", "--corpus=../rel"],
    ):
        assert "--format=jsonl" in SeaVcProducer().plan_argv(opts)
        assert "--format=jsonl" in SeaRunFuzzProducer().plan_argv(opts)

    # probe_tool and run pass bare tool name as argv[0] and full path via executable=.
    import subprocess as sp

    bin_dir = tmp_path / "secret_tool_install_dir"
    bin_dir.mkdir()
    _make_mock_sea_vc(
        bin_dir,
        """
print("stderr line", file=sys.stderr)
print(json.dumps({"kind": "result", "value": "error", "reason": "bad-opt"}))
sys.exit(1)
""",
        version="sea-vc 0.11.0",
    )
    _make_mock_sea_run(
        bin_dir,
        """
print("stderr line", file=sys.stderr)
sys.exit(1)
""",
        version="sea-run 0.11.0",
    )
    monkeypatch.setenv("SEA_BIN", str(bin_dir))

    recorded_calls: list[tuple[list[str], Any]] = []
    real_popen = sp.Popen

    def spy_popen(args: list[str], **kwargs: Any) -> sp.Popen[Any]:
        recorded_calls.append((list(args), kwargs.get("executable")))
        return real_popen(args, **kwargs)

    monkeypatch.setattr(sp, "Popen", spy_popen)

    scratch_vc = tmp_path / "scratch_vc"
    scratch_vc.mkdir()
    out_vc = SeaVcProducer().run(probe_tool("sea-vc"), b"G", ["--bogus"], scratch_vc)
    assert out_vc.outputs["stderr"] == b"stderr line\n"
    assert str(bin_dir).encode("utf-8") not in out_vc.outputs["stderr"]
    assert str(scratch_vc).encode("utf-8") not in out_vc.outputs["stderr"]

    scratch_run = tmp_path / "scratch_run"
    scratch_run.mkdir()
    out_run = SeaRunFuzzProducer().run(probe_tool("sea-run"), b"G", ["--bogus"], scratch_run)
    assert out_run.outputs["stderr"] == b"stderr line\n"
    assert str(bin_dir).encode("utf-8") not in out_run.outputs["stderr"]
    assert str(scratch_run).encode("utf-8") not in out_run.outputs["stderr"]

    assert recorded_calls == [
        (["sea-vc", "--version"], str(bin_dir / "sea-vc")),
        (["sea-vc", "--bogus", "--format=jsonl", "-"], str(bin_dir / "sea-vc")),
        (["sea-run", "--version"], str(bin_dir / "sea-run")),
        (
            ["sea-run", "goal.mlir", "--bogus", "--fuzz=1000", "--fuzz-out=out", "--format=jsonl"],
            str(bin_dir / "sea-run"),
        ),
    ]


def test_sea_vc_and_sea_run_fuzz_edge_case_readings(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    monkeypatch.setenv("SEA_BIN", str(bin_dir))
    vc = SeaVcProducer()

    # 1. unroll-cuts.assume.* in under and ledger, plus diag vc.solve-timeout.
    _make_mock_sea_vc(
        bin_dir,
        """
print(json.dumps({"kind": "stat", "key": "unroll-cuts.assume.cut-bound", "cuts": 1}))
print(json.dumps({"kind": "result", "value": "unsat"}))
""",
    )
    out_uc = vc.run(probe_tool("sea-vc"), b"G", ["--unroll-check-cuts"], scratch)
    assert out_uc.reading == "claim-holds"
    assert out_uc.under == ("unroll-cuts.cut-bound",)
    assert b"unroll-cuts.assume.cut-bound" in out_uc.outputs["ledger"]

    _make_mock_sea_vc(
        bin_dir,
        """
print(json.dumps({"kind": "diag", "level": "warning", "tag": "vc.solve-timeout", "message": "t"}))
sys.exit(3)
""",
    )
    out_to = vc.run(probe_tool("sea-vc"), b"G", [], scratch)
    assert (out_to.reading, out_to.reason, out_to.details["status"]) == (
        "none",
        "timeout",
        "unknown",
    )

    # 2. Multiple result records -> reading="none", reason="multiple-results".
    _make_mock_sea_vc(
        bin_dir,
        """
print(json.dumps({"kind": "result", "value": "sat"}))
print(json.dumps({"kind": "result", "value": "unsat"}))
""",
    )
    out_mult = vc.run(probe_tool("sea-vc"), b"G", [], scratch)
    assert (out_mult.reading, out_mult.reason, out_mult.details["status"]) == (
        "none",
        "multiple-results",
        "error",
    )
    assert out_mult.details["result_count"] == 2

    # 3. --split-asserts confirmed sat via split-verdict / split-asserts.part.
    _make_mock_sea_vc(
        bin_dir,
        """
print(json.dumps({"kind": "split-asserts.part", "part": 0, "result": "sat", "status": 0}))
print(json.dumps({"kind": "split-verdict", "result": "sat"}))
print(json.dumps({"kind": "result", "value": "sat"}))
""",
    )
    out_split_sat = vc.run(probe_tool("sea-vc"), b"G", ["--split-asserts"], scratch)
    assert out_split_sat.reading == "claim-fails"
    assert out_split_sat.reason is None

    # With replay-mismatch diag, split-asserts sat stays unconfirmed.
    _make_mock_sea_vc(
        bin_dir,
        """
print(json.dumps({"kind": "diag", "level": "error", "tag": "vc.replay-mismatch", "message": "m"}))
print(json.dumps({"kind": "split-verdict", "result": "sat"}))
print(json.dumps({"kind": "result", "value": "sat"}))
""",
    )
    out_split_mm = vc.run(probe_tool("sea-vc"), b"G", ["--split-asserts"], scratch)
    assert out_split_mm.reading == "none"
    assert out_split_mm.reason == "unconfirmed-sat"

    # 4. sea-run-fuzz derives claim-fails from stdout alone (ignores missing failing_input file).
    _make_mock_sea_run(
        bin_dir,
        """
rec = {"kind": "stat", "key": "fuzz.failure", "trial": 1, "file": "out/absent.bin", "at": "main:0"}
print(json.dumps(rec))
""",
    )
    scratch_rf = tmp_path / "scratch_rf"
    scratch_rf.mkdir()
    out_rf = SeaRunFuzzProducer().run(probe_tool("sea-run"), b"G", [], scratch_rf)
    assert out_rf.reading == "claim-fails"
    assert out_rf.reason is None
    assert "failing_input" not in out_rf.outputs


def test_v011_exact_jsonl_fixtures_and_whole_stdout(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    monkeypatch.setenv("SEA_BIN", str(bin_dir))

    # Captured real v0.11.0 sea-vc unsat fixture
    # (stat.tool.version, assume.* with 0 uses, no kind=tool/status).
    vc_unsat_lines = [
        (
            '{"kind":"stat","key":"tool.version","value":"sea-mlir 0.11.0 (v0.11.0)",'
            '"text":"tool.version: sea-mlir 0.11.0 (v0.11.0)"}'
        ),
        '{"kind":"program","name":"valid","text":"program: @valid"}',
        '{"kind":"stat","key":"vc-time","value":0.005,"text":"vc-time: 0.005"}',
        (
            '{"kind":"stat","key":"assume.addr0-is-null","value":"vc",'
            '"null-uses":0,"text":"assume.addr0-is-null: vc null-uses=0"}'
        ),
        '{"kind":"stat","key":"solver-answer","value":"unsat","text":"solver-answer: unsat"}',
        '{"kind":"result","value":"unsat","text":"result: unsat"}',
    ]
    vc_unsat_raw = ("\n".join(vc_unsat_lines) + "\n").encode("utf-8")
    _make_mock_sea_vc(
        bin_dir,
        f"sys.stdout.buffer.write({vc_unsat_raw!r})",
    )
    sc1 = tmp_path / "sc1"
    sc1.mkdir()
    out_unsat = SeaVcProducer().run(probe_tool("sea-vc"), b"G", ["--lower"], sc1)
    assert out_unsat.reading == "claim-holds"
    assert out_unsat.under == ()  # null-uses=0 does not count as used
    assert out_unsat.outputs["stdout"] == vc_unsat_raw
    assert out_unsat.details["status"] == "unsat"
    assert out_unsat.details["exit"] == 0

    # Captured real v0.11.0 sea-vc sat fixture.
    vc_sat_lines = [
        (
            '{"kind":"stat","key":"tool.version","value":"sea-mlir 0.11.0 (v0.11.0)",'
            '"text":"tool.version: sea-mlir 0.11.0 (v0.11.0)"}'
        ),
        '{"kind":"program","name":"failing","text":"program: @failing"}',
        (
            '{"kind":"nondet","site":0,"callee":"nondet_i8","width":8,"value":10,'
            '"text":"nondet: site=0 callee=nondet_i8 width=8 value=10"}'
        ),
        (
            '{"kind":"replay","status":"assert-failed","at":"<stdin>:5:11",'
            '"loc":"loc(\\"<stdin>\\":6:5)","op":"<stdin>:6:5",'
            '"text":"replay: assert-failed\\nreplay: assert-at: <stdin>:5:11\\n'
            'at: loc(\\"<stdin>\\":6:5)\\nreplay: assert-op: <stdin>:6:5"}'
        ),
        (
            '{"kind":"validate","checked":3,"mismatches":0,"dontcare":0,'
            '"text":"validate: checked=3 mismatches=0 dontcare=0"}'
        ),
        '{"kind":"result","value":"sat","text":"result: sat"}',
    ]
    vc_sat_raw = ("\n".join(vc_sat_lines) + "\n").encode("utf-8")
    _make_mock_sea_vc(
        bin_dir,
        f"sys.stdout.buffer.write({vc_sat_raw!r})",
    )
    sc2 = tmp_path / "sc2"
    sc2.mkdir()
    out_sat = SeaVcProducer().run(probe_tool("sea-vc"), b"G", ["--lower"], sc2)
    assert out_sat.reading == "claim-fails"
    assert out_sat.outputs["stdout"] == vc_sat_raw
    assert out_sat.details["replay_status"] == "assert-failed"
    assert out_sat.details["exit"] == 0

    # Captured real v0.12.0 sea-run --fuzz=10 --seed=1 --format=jsonl fixture
    # (captured directly without --fuzz-out=out)
    # (verifies stdout-only reading without scratch file).
    fuzz_fail_lines = [
        '{"kind":"program","name":"p","text":"program: @p"}',
        (
            '{"kind":"nondet","site":0,"callee":"x","width":8,"value":154,"origin":"input",'
            '"text":"nondet: site=0 callee=x width=8 value=154 origin=input"}'
        ),
        (
            '{"kind":"status","status":"assert-failed","loc":"loc(\\"goal.mlir\\":1:109)",'
            '"at":"goal.mlir:1:84","op":"goal.mlir:1:109","text":"status: assert-failed\\n'
            'at: loc(\\"goal.mlir\\":1:109)\\nassert-at: goal.mlir:1:84\\n'
            'assert-op: goal.mlir:1:109"}'
        ),
        '{"kind":"stat","key":"steps","value":4,"text":"steps: 4"}',
        (
            '{"kind":"stat","key":"fuzz.failure","value":1,"trial":1,"at":"goal.mlir:1:109",'
            '"time":0.000,"text":"fuzz.failure: 1 trial=1 at=goal.mlir:1:109 time=0.000"}'
        ),
        (
            '{"kind":"stat","key":"fuzz.trials","value":"1 seeds=0 time=0.000 execs/s=10534 '
            'steps=4 steps/s=42136","text":"fuzz.trials: 1 seeds=0 time=0.000 '
            'execs/s=10534 steps=4 steps/s=42136"}'
        ),
        (
            '{"kind":"stat","key":"fuzz.ranges","value":0,"value-sites":1,"assumes":0,"skipped":0,'
            '"draws":0,"mode":"mix","share":0.5,"range-trials":0,"unread":0,"text":"fuzz.ranges: 0 '
            'value-sites=1 assumes=0 skipped=0 draws=0 mode=mix share=0.5 range-trials=0 unread=0"}'
        ),
        (
            '{"kind":"stat","key":"fuzz.status","halted":0,"assert-failed":1,"assume-blocked":0,'
            '"step-limit":0,"error":0,"text":"fuzz.status: halted=0 assert-failed=1 '
            'assume-blocked=0 step-limit=0 error=0"}'
        ),
        (
            '{"kind":"stat","key":"fuzz.coverage","blocks":1,"blocks-total":1,"edges":1,"assumes":0,'
            '"assumes-total":0,"paths":1,"text":"fuzz.coverage: blocks=1 blocks-total=1 edges=1 '
            'assumes=0 assumes-total=0 paths=1"}'
        ),
        (
            '{"kind":"stat","key":"fuzz.corpus","value":1,"seeds":0,"skipped-lines":0,"files":0,'
            '"dictionary":3,"keep":"blocks","kept-blocks":1,"kept-cmp":0,"kept-frontier":0,'
            '"dropped":0,"text":"fuzz.corpus: 1 seeds=0 skipped-lines=0 files=0 dictionary=3 '
            'keep=blocks kept-blocks=1 kept-cmp=0 kept-frontier=0 dropped=0"}'
        ),
        (
            '{"kind":"stat","key":"fuzz.frontier","deepest":0,"trial":1,"end":"assert-failed",'
            '"mean":0.00,"assumes":0,"passed":0,"closed":0,"unreached":0,"text":"fuzz.frontier: '
            "deepest=0 trial=1 end=assert-failed mean=0.00 assumes=0 passed=0 "
            'closed=0 unreached=0"}'
        ),
        (
            '{"kind":"stat","key":"fuzz.cmp","value":1,"reached":1,"buckets":"1/7",'
            '"outcomes":"1/2","assume":"0/0","branch":"0/0","value_":"1/7","text":"fuzz.cmp: 1 '
            'reached=1 buckets=1/7 outcomes=1/2 assume=0/0 branch=0/0 value=1/7"}'
        ),
    ]
    fuzz_fail_raw = ("\n".join(fuzz_fail_lines) + "\n").encode("utf-8")
    _make_mock_sea_run(
        bin_dir,
        f"sys.stdout.buffer.write({fuzz_fail_raw!r})",
    )
    sc3 = tmp_path / "sc3"
    sc3.mkdir()
    out_ff = SeaRunFuzzProducer().run(probe_tool("sea-run"), b"G", ["--fuzz=10", "--seed=1"], sc3)
    assert out_ff.reading == "claim-fails"
    assert "failing_input" not in out_ff.outputs
    assert out_ff.outputs["stdout"] == fuzz_fail_raw
    assert out_ff.details["failure_trial"] == 1
    assert out_ff.details["failure_at"] == "goal.mlir:1:109"
    assert out_ff.details["exit"] == 0

    # Non-zero sea-vc exit records exact details["exit"].
    _make_mock_sea_vc(bin_dir, "sys.exit(3)")
    sc_e3 = tmp_path / "sc_e3"
    sc_e3.mkdir()
    out_e3 = SeaVcProducer().run(probe_tool("sea-vc"), b"G", [], sc_e3)
    assert out_e3.details["exit"] == 3
    assert out_e3.reading == "none"

    # Fuzz run killed by signal -> signal-9, details.exit == -9, details.signal == 9.
    _make_mock_sea_run(bin_dir, "import os, signal\nos.kill(os.getpid(), signal.SIGKILL)")
    sc_sig = tmp_path / "sc_sig"
    sc_sig.mkdir()
    out_sig = SeaRunFuzzProducer().run(probe_tool("sea-run"), b"G", [], sc_sig)
    assert out_sig.reading == "none"
    assert out_sig.reason == "signal-9"
    assert out_sig.details["exit"] == -9
    assert out_sig.details["signal"] == 9

    # sea-run-fuzz exit 0 without fuzz.status -> reason == "no-summary".
    _make_mock_sea_run(bin_dir, 'print(json.dumps({"kind": "program", "name": "g"}))')
    sc_nosum = tmp_path / "sc_nosum"
    sc_nosum.mkdir()
    out_nosum = SeaRunFuzzProducer().run(probe_tool("sea-run"), b"G", [], sc_nosum)
    assert out_nosum.reading == "none"
    assert out_nosum.reason == "no-summary"
    assert out_nosum.details["exit"] == 0

    # 10000-deep JSON line in stdout (sea-vc and sea-run-fuzz) -> stores stdout whole,
    # reading="none".
    deep_line = (b"[" * 10000) + b"1" + (b"]" * 10000) + b"\n"
    _make_mock_sea_vc(bin_dir, f"sys.stdout.buffer.write({deep_line!r})")
    sc_deep_vc = tmp_path / "sc_deep_vc"
    sc_deep_vc.mkdir()
    out_deep_vc = SeaVcProducer().run(probe_tool("sea-vc"), b"G", [], sc_deep_vc)
    assert out_deep_vc.outputs["stdout"] == deep_line
    assert out_deep_vc.reading == "none"
    assert out_deep_vc.reason == "parse-error"

    _make_mock_sea_run(bin_dir, f"sys.stdout.buffer.write({deep_line!r})")
    sc_deep_rf = tmp_path / "sc_deep_rf"
    sc_deep_rf.mkdir()
    out_deep_rf = SeaRunFuzzProducer().run(probe_tool("sea-run"), b"G", [], sc_deep_rf)
    assert out_deep_rf.outputs["stdout"] == deep_line
    assert out_deep_rf.reading == "none"
    assert out_deep_rf.reason == "parse-error"

    # Non-JSON line (or non-dict JSON line) in tool output counts as parse-error.
    _make_mock_sea_vc(
        bin_dir,
        'print("NOT-JSON")\nprint(json.dumps({"kind": "result", "value": "unsat"}))',
    )
    sc_nonj_vc = tmp_path / "sc_nonj_vc"
    sc_nonj_vc.mkdir()
    out_nonj_vc = SeaVcProducer().run(probe_tool("sea-vc"), b"G", [], sc_nonj_vc)
    assert out_nonj_vc.reading == "none"
    assert out_nonj_vc.reason == "parse-error"
    assert b"NOT-JSON\n" in out_nonj_vc.outputs["stdout"]

    _make_mock_sea_run(
        bin_dir,
        (
            'print("NOT-JSON")\n'
            'print(json.dumps({"kind": "stat", "key": "fuzz.status", "halted": 5, '
            '"assert-failed": 0, "assume-blocked": 0, "step-limit": 0, "error": 0}))'
        ),
    )
    sc_nonj_rf = tmp_path / "sc_nonj_rf"
    sc_nonj_rf.mkdir()
    out_nonj_rf = SeaRunFuzzProducer().run(probe_tool("sea-run"), b"G", [], sc_nonj_rf)
    assert out_nonj_rf.reading == "none"
    assert out_nonj_rf.reason == "parse-error"
    assert b"NOT-JSON\n" in out_nonj_rf.outputs["stdout"]

    # sanitize_no_floats rejects excessive depth with SanitizeDepthError instead of sentinel str.
    too_deep: Any = 1
    for _ in range(60):
        too_deep = {"k": too_deep}
    with pytest.raises(SanitizeDepthError):
        sanitize_no_floats(too_deep)

    deep_res_payload = (
        json.dumps({"kind": "result", "value": "unsat", "nested": too_deep}).encode("utf-8") + b"\n"
    )
    _make_mock_sea_vc(bin_dir, f"sys.stdout.buffer.write({deep_res_payload!r})")
    sc_san_vc = tmp_path / "sc_san_vc"
    sc_san_vc.mkdir()
    out_san_vc = SeaVcProducer().run(probe_tool("sea-vc"), b"G", [], sc_san_vc)
    assert out_san_vc.reading == "none"
    assert out_san_vc.reason == "parse-error"
    assert out_san_vc.outputs["stdout"] == deep_res_payload


def test_producers_lone_surrogate_and_non_object_jsonl_parse_error(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    monkeypatch.setenv("SEA_BIN", str(bin_dir))

    # 1. Lone surrogate inside JSON string yields parse-error with stdout preserved whole.
    surr_vc_payload = b'{"kind":"result","value":"unsat","under":["bad\\ud800"]}\n'
    _make_mock_sea_vc(bin_dir, f"sys.stdout.buffer.write({surr_vc_payload!r})")
    sc_svc = tmp_path / "sc_svc"
    sc_svc.mkdir()
    out_svc = SeaVcProducer().run(probe_tool("sea-vc"), b"G", [], sc_svc)
    assert out_svc.reading == "none"
    assert out_svc.reason == "parse-error"
    assert out_svc.outputs["stdout"] == surr_vc_payload

    surr_rf_payload = (
        b'{"kind":"stat","key":"fuzz.status","halted":1,"assert-failed":0,'
        b'"assume-blocked":0,"step-limit":0,"error":0,"note":"\\ud800"}\n'
    )
    _make_mock_sea_run(bin_dir, f"sys.stdout.buffer.write({surr_rf_payload!r})")
    sc_srf = tmp_path / "sc_srf"
    sc_srf.mkdir()
    out_srf = SeaRunFuzzProducer().run(probe_tool("sea-run"), b"G", [], sc_srf)
    assert out_srf.reading == "none"
    assert out_srf.reason == "parse-error"
    assert out_srf.outputs["stdout"] == surr_rf_payload

    # 2. Valid JSON array line ([1]) yields parse-error in both producers.
    arr_payload = b"[1]\n"
    _make_mock_sea_vc(bin_dir, f"sys.stdout.buffer.write({arr_payload!r})")
    sc_avc = tmp_path / "sc_avc"
    sc_avc.mkdir()
    out_avc = SeaVcProducer().run(probe_tool("sea-vc"), b"G", [], sc_avc)
    assert out_avc.reading == "none"
    assert out_avc.reason == "parse-error"

    _make_mock_sea_run(bin_dir, f"sys.stdout.buffer.write({arr_payload!r})")
    sc_arf = tmp_path / "sc_arf"
    sc_arf.mkdir()
    out_arf = SeaRunFuzzProducer().run(probe_tool("sea-run"), b"G", [], sc_arf)
    assert out_arf.reading == "none"
    assert out_arf.reason == "parse-error"


def test_sea_vc_v013_uf_and_axiom_classifications(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    bin_dir = tmp_path / "bin_v013"
    bin_dir.mkdir()
    scratch = tmp_path / "scratch_v013"
    scratch.mkdir()
    monkeypatch.setenv("SEA_BIN", str(bin_dir))
    prod = SeaVcProducer()

    # 1. rc == 10 with uf-unconfirmed -> reason="uf-unconfirmed" and uf_cex stored in details.
    _make_mock_sea_vc(
        bin_dir,
        """
print(json.dumps({"kind": "replay", "status": "assert-failed"}))
print(json.dumps({"kind": "validate", "checked": 4, "mismatches": 0, "dontcare": 0}))
print(json.dumps({"kind": "uf-cex", "diffs": 1, "status": "halted", "value": "unconfirmed"}))
print(json.dumps({"kind": "result", "value": "unknown", "reason": "uf-unconfirmed"}))
sys.exit(10)
""",
    )
    out = prod.run(probe_tool("sea-vc"), b"G", ["--lower", "--fp-math=uf"], scratch)
    assert (out.reading, out.reason, out.details["status"]) == (
        "none",
        "uf-unconfirmed",
        "unknown",
    )
    assert out.details["uf_cex"] == {
        "kind": "uf-cex",
        "diffs": 1,
        "status": "halted",
        "value": "unconfirmed",
    }
    validate_canonical_value(out.details)

    # rc == 10 with uf-cex=unconfirmed alone (no result.reason) still -> reason="uf-unconfirmed".
    _make_mock_sea_vc(
        bin_dir,
        """
print(json.dumps({"kind": "uf-cex", "value": "unconfirmed"}))
print(json.dumps({"kind": "result", "value": "unknown"}))
sys.exit(10)
""",
    )
    out = prod.run(probe_tool("sea-vc"), b"G", ["--lower", "--fp-math=uf"], scratch)
    assert (out.reading, out.reason, out.details["status"]) == (
        "none",
        "uf-unconfirmed",
        "unknown",
    )

    # rc == 10 with empty records / summary-cex -> still "summary-cex".
    _make_mock_sea_vc(bin_dir, "sys.exit(10)")
    out = prod.run(probe_tool("sea-vc"), b"G", [], scratch)
    assert (out.reading, out.reason, out.details["status"]) == ("none", "summary-cex", "unknown")

    _make_mock_sea_vc(
        bin_dir,
        'print(json.dumps({"kind": "summary-cex", "loops": 1}))\nsys.exit(10)',
    )
    out = prod.run(probe_tool("sea-vc"), b"G", [], scratch)
    assert (out.reading, out.reason, out.details["status"]) == ("none", "summary-cex", "unknown")

    # 2. rc == 4 with result.reason == "uf-axiom-violated" -> preserves uf-axiom-violated.
    _make_mock_sea_vc(
        bin_dir,
        """
print(json.dumps({"kind": "result", "value": "unknown", "reason": "uf-axiom-violated"}))
sys.exit(4)
""",
    )
    out = prod.run(probe_tool("sea-vc"), b"G", ["--lower", "--fp-math=uf"], scratch)
    assert (out.reading, out.reason, out.details["status"]) == (
        "none",
        "uf-axiom-violated",
        "inconclusive",
    )

    # rc == 4 without result.reason -> "inconclusive".
    _make_mock_sea_vc(bin_dir, "sys.exit(4)")
    out = prod.run(probe_tool("sea-vc"), b"G", [], scratch)
    assert (out.reading, out.reason, out.details["status"]) == (
        "none",
        "inconclusive",
        "inconclusive",
    )

    # 3. rc == 0 confirmed sat with uf-cex=model -> claim-fails under ("uf-model",).
    _make_mock_sea_vc(
        bin_dir,
        """
print(json.dumps({"kind": "replay", "status": "assert-failed"}))
print(json.dumps({"kind": "validate", "checked": 4, "mismatches": 0, "dontcare": 0}))
print(json.dumps({"kind": "uf-cex", "value": "model", "model_only": "f"}))
print(json.dumps({"kind": "result", "value": "sat"}))
""",
    )
    out = prod.run(probe_tool("sea-vc"), b"G", ["--lower"], scratch)
    assert (out.reading, out.reason, out.under, out.details["status"]) == (
        "claim-fails",
        None,
        ("uf-model",),
        "sat",
    )
    assert out.details["uf_cex"] == {
        "kind": "uf-cex",
        "value": "model",
        "model_only": "f",
    }
    validate_canonical_value(out.details)

    # 4. rc == 0 confirmed sat with uf-cex=confirmed and table=<op> -> under ("uf-model",).
    _make_mock_sea_vc(
        bin_dir,
        """
print(json.dumps({"kind": "replay", "status": "assert-failed"}))
print(json.dumps({"kind": "validate", "checked": 4, "mismatches": 0, "dontcare": 0}))
print(json.dumps({
    "kind": "uf-cex",
    "value": "confirmed",
    "path": "same",
    "table": "sea.fp.rsqrt.f32.rne.ulp1",
}))
print(json.dumps({"kind": "result", "value": "sat"}))
""",
    )
    out = prod.run(probe_tool("sea-vc"), b"G", ["--lower", "--fp-math=uf"], scratch)
    assert (out.reading, out.reason, out.under) == ("claim-fails", None, ("uf-model",))
    assert out.details["uf_cex"]["table"] == "sea.fp.rsqrt.f32.rne.ulp1"

    # 5. rc == 0 confirmed sat with uf-cex=confirmed (no table/model_only) -> under ().
    _make_mock_sea_vc(
        bin_dir,
        """
print(json.dumps({"kind": "replay", "status": "assert-failed"}))
print(json.dumps({"kind": "validate", "checked": 4, "mismatches": 0, "dontcare": 0}))
print(json.dumps({"kind": "uf-cex", "value": "confirmed", "path": "same"}))
print(json.dumps({"kind": "result", "value": "sat"}))
""",
    )
    out = prod.run(probe_tool("sea-vc"), b"G", ["--lower", "--fp-math=uf"], scratch)
    assert (out.reading, out.reason, out.under) == ("claim-fails", None, ())
    assert out.details["uf_cex"] == {"kind": "uf-cex", "value": "confirmed", "path": "same"}

    # 6. --split-asserts part with result="sat", uf="model" -> claim-fails under ("uf-model",).
    _make_mock_sea_vc(
        bin_dir,
        """
print(
    json.dumps(
        {
            "kind": "split-asserts.part",
            "part": 0,
            "result": "sat",
            "status": 0,
            "uf": "model",
        }
    )
)
print(json.dumps({"kind": "split-verdict", "result": "sat"}))
print(json.dumps({"kind": "result", "value": "sat"}))
""",
    )
    out = prod.run(probe_tool("sea-vc"), b"G", ["--lower", "--split-asserts"], scratch)
    assert (out.reading, out.reason, out.under) == ("claim-fails", None, ("uf-model",))
