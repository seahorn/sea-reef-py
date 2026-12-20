"""Tests for sea_reef.runner (skip rule, --rerun, --jobs, and tmp cleanup)."""

from __future__ import annotations

import collections
import io
import json
import stat
import sys
from pathlib import Path

import pytest

from sea_reef.cli import main as cli_main
from sea_reef.errors import ReefError
from sea_reef.runner import run_producer_on_goals
from sea_reef.store import Store, StoredRecord


def _run_cli(argv: list[str]) -> tuple[int, str, str]:
    out = io.StringIO()
    err = io.StringIO()
    code = cli_main(argv, stdout=out, stderr=err)
    return code, out.getvalue(), err.getvalue()


def _write_exec_script(path: Path, body: str) -> Path:
    path.write_text(body, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return path


def _make_sea_vc_script(bin_dir: Path, body: str, version: str = "sea-vc 0.11.0") -> Path:
    script = f"""#!/usr/bin/env python3
import json
import sys

if "--version" in sys.argv:
    print({version!r})
    sys.exit(0)

{body}
"""
    return _write_exec_script(bin_dir / "sea-vc", script)


def test_run_skip_rule_rerun_argv_and_binary_miss(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    store = Store.init(tmp_path / "store")
    goal_file = tmp_path / "g1.mlir"
    goal_file.write_text("module {}", encoding="utf-8")
    added = store.add_file(goal_file)

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    counter_file = tmp_path / "invocations.txt"
    _make_sea_vc_script(
        bin_dir,
        f"""
with open({str(counter_file)!r}, "a", encoding="utf-8") as fh:
    fh.write("run\\n")
_ = sys.stdin.read()
print(json.dumps({{"kind": "under", "names": ["addr0-is-null"]}}))
print(json.dumps({{"kind": "result", "value": "unsat"}}))
""",
    )
    monkeypatch.setenv("SEA_BIN", str(bin_dir))

    batch1 = run_producer_on_goals(store, ["g1"], "sea-vc", ["--lower"], host_label="worker-a")
    assert len(batch1.items) == 1
    assert not batch1.items[0].skipped
    assert batch1.items[0].reading == "claim-holds"
    assert batch1.items[0].under == ("addr0-is-null",)
    assert batch1.warnings == ()
    assert len(counter_file.read_text(encoding="utf-8").splitlines()) == 1

    recs = store.get_records(added.goal)
    assert len(recs) == 1
    assert recs[0].data["host"] == "worker-a"
    assert list((store.root / "tmp").iterdir()) == []

    # Second identical run is skipped.
    batch2 = run_producer_on_goals(store, ["g1"], "sea-vc", ["--lower"], host_label="worker-a")
    assert batch2.items[0].skipped
    assert batch2.items[0].record_sha == batch1.items[0].record_sha
    assert any(w.kind == "reef.run-skipped" for w in batch2.warnings)
    assert len(counter_file.read_text(encoding="utf-8").splitlines()) == 1

    # Changed argv misses skip rule.
    batch3 = run_producer_on_goals(store, ["g1"], "sea-vc", ["--lower", "--simplify"])
    assert not batch3.items[0].skipped
    assert len(counter_file.read_text(encoding="utf-8").splitlines()) == 2

    # rerun=True forces re-execution.
    batch4 = run_producer_on_goals(store, ["g1"], "sea-vc", ["--lower"], rerun=True)
    assert not batch4.items[0].skipped
    assert len(counter_file.read_text(encoding="utf-8").splitlines()) == 3

    # Changed tool binary sha256 misses skip rule.
    _make_sea_vc_script(
        bin_dir,
        f"""
# modified binary contents
with open({str(counter_file)!r}, "a", encoding="utf-8") as fh:
    fh.write("run-v2\\n")
_ = sys.stdin.read()
print(json.dumps({{"kind": "under", "names": []}}))
print(json.dumps({{"kind": "result", "value": "unsat"}}))
""",
    )
    batch5 = run_producer_on_goals(store, ["g1"], "sea-vc", ["--lower"])
    assert not batch5.items[0].skipped
    assert len(counter_file.read_text(encoding="utf-8").splitlines()) == 4
    assert store.lint() == []


def test_run_parallel_jobs_preserves_order_and_handles_duplicates(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    store = Store.init(tmp_path / "store")
    refs: list[str] = []
    for idx in range(6):
        f = tmp_path / f"goal_{idx}.mlir"
        f.write_text(f"module {{ // {idx} }}\n", encoding="utf-8")
        store.add_file(f)
        refs.append(f"goal_{idx}")

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    _make_sea_vc_script(
        bin_dir,
        """
data = sys.stdin.read()
if "// 2" in data:
    print(json.dumps({"kind": "replay", "status": "assert-failed"}))
    print(json.dumps({"kind": "validate", "checked": 1, "mismatches": 0}))
    print(json.dumps({"kind": "result", "value": "sat"}))
else:
    print(json.dumps({"kind": "under", "names": []}))
    print(json.dumps({"kind": "result", "value": "unsat"}))
""",
    )
    monkeypatch.setenv("SEA_BIN", str(bin_dir))

    # Include a duplicate goal ref to verify deduplication within one batch.
    batch = run_producer_on_goals(store, [*refs, "goal_0"], "sea-vc", ["--lower"], jobs=3)
    assert len(batch.items) == 7
    for idx in range(6):
        assert not batch.items[idx].skipped
        expected_reading = "claim-fails" if idx == 2 else "claim-holds"
        assert batch.items[idx].reading == expected_reading
        assert batch.items[idx].goal == store.resolve_ref(f"goal_{idx}")

    assert batch.items[6].skipped
    assert batch.items[6].goal == batch.items[0].goal
    assert batch.items[6].record_sha == batch.items[0].record_sha
    assert any(w.kind == "reef.run-skipped" for w in batch.warnings)
    assert list((store.root / "tmp").iterdir()) == []
    assert store.lint() == []


def test_run_cleans_scratch_on_tool_failure_and_validates_args(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    store = Store.init(tmp_path / "store")
    goal_file = tmp_path / "g.mlir"
    goal_file.write_text("module {}", encoding="utf-8")
    store.add_file(goal_file)

    with pytest.raises(ReefError) as jobs_exc:
        run_producer_on_goals(store, ["g"], "sea-vc", [], jobs=0)
    assert jobs_exc.value.kind == "reef.usage"

    with pytest.raises(ReefError) as refs_exc:
        run_producer_on_goals(store, [], "sea-vc", [])
    assert refs_exc.value.kind == "reef.usage"

    with pytest.raises(ReefError) as host_exc:
        run_producer_on_goals(store, ["g"], "sea-vc", [], host_label="")
    assert host_exc.value.kind == "reef.usage"

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    _make_sea_vc_script(bin_dir, "sys.exit(0)")
    monkeypatch.setenv("SEA_BIN", str(bin_dir))

    # Simulate an exception during producer.run after scratch_dir is created.
    from sea_reef import runner as runner_mod

    class _FailingProducer:
        name = "sea-vc"
        tool_name = "sea-vc"

        def plan_argv(self, tool_options: object) -> list[str]:
            return ["sea-vc", "--format=jsonl", "-"]

        def run(
            self,
            tool: object,
            goal_bytes: bytes,
            tool_options: object,
            scratch_dir: Path,
            *,
            cancel: object = None,
        ) -> object:
            (scratch_dir / "artifact.tmp").write_text("scratch", encoding="utf-8")
            raise ReefError("reef.tool-error", "simulated crash")

    monkeypatch.setattr(runner_mod, "get_run_producer", lambda _name: _FailingProducer())
    fail_batch = run_producer_on_goals(store, ["g"], "sea-vc", [])
    assert fail_batch.has_errors is True
    assert any(f.level == "error" and f.kind == "reef.tool-error" for f in fail_batch.warnings)
    assert len(fail_batch.items) == 1
    assert fail_batch.items[0].error_kind == "reef.tool-error"
    assert list((store.root / "tmp").iterdir()) == []


def test_cli_run_sea_vc_skip_rerun_and_jsonl(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    store = Store.init(tmp_path / "reef")
    for name, body in (("g1", "module { // valid }\n"), ("g2", "module { // ref }\n")):
        p = tmp_path / f"{name}.mlir"
        p.write_text(body, encoding="utf-8")
        store.add_file(p)

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    counter_file = tmp_path / "vc_calls.txt"
    _make_sea_vc_script(
        bin_dir,
        f"""
with open({str(counter_file)!r}, "a", encoding="utf-8") as fh:
    fh.write(" ".join(sys.argv[1:]) + "\\n")
data = sys.stdin.read()
if "// ref" in data:
    print(json.dumps({{"kind": "replay", "status": "assert-failed"}}))
    print(json.dumps({{"kind": "validate", "checked": 1, "mismatches": 0}}))
    print(json.dumps({{"kind": "result", "value": "sat"}}))
else:
    print(json.dumps({{"kind": "under", "names": ["addr0-is-null"]}}))
    print(json.dumps({{"kind": "result", "value": "unsat"}}))
""",
    )
    monkeypatch.setenv("SEA_BIN", str(bin_dir))

    # Multi-goal parallel run with tool options after '--'.
    code, out, err = _run_cli(
        [
            "run",
            str(store.root),
            "g1",
            "g2",
            "--producer=sea-vc",
            "--jobs=2",
            "--host-label=worker1",
            "--",
            "--lower",
            "--solver=z3",
        ]
    )
    assert code == 0
    assert err == ""
    lines = out.strip().splitlines()
    assert len(lines) == 2
    assert (
        "producer-reading=claim-holds status=recorded producer=sea-vc under=[addr0-is-null]"
        in lines[0]
    )
    assert "producer-reading=claim-fails status=recorded producer=sea-vc under=[]" in lines[1]
    assert len(counter_file.read_text(encoding="utf-8").splitlines()) == 2

    g1_recs = store.get_records(store.resolve_ref("g1"))
    g2_recs = store.get_records(store.resolve_ref("g2"))
    assert len(g1_recs) == 1
    assert g1_recs[0].data["host"] == "worker1"
    prev_wall_by_rec = {
        g1_recs[0].sha: g1_recs[0].data["wall_ms"],
        g2_recs[0].sha: g2_recs[0].data["wall_ms"],
    }
    assert g1_recs[0].data["producer"]["argv"] == [
        "sea-vc",
        "--lower",
        "--solver=z3",
        "--format=jsonl",
        "-",
    ]

    # Second identical run skips in JSONL mode, emitting diag + run records matching .text.
    code_j, out_j, err_j = _run_cli(
        [
            "run",
            str(store.root),
            "g1",
            "g2",
            "--producer=sea-vc",
            "--format=jsonl",
            "--",
            "--lower",
            "--solver=z3",
        ]
    )
    assert code_j == 0
    assert err_j == ""
    parsed = [json.loads(line) for line in out_j.strip().splitlines()]
    diags = [obj for obj in parsed if obj["kind"] == "diag"]
    runs = [obj for obj in parsed if obj["kind"] == "run"]
    assert len(diags) == 2
    assert all(d["level"] == "warning" and d["tag"] == "reef.run-skipped" for d in diags)
    assert len(runs) == 2
    assert all(r["skipped"] is True and r["wall_ms"] == prev_wall_by_rec[r["record"]] for r in runs)
    assert runs[0]["tool"]["name"] == "sea-vc"
    assert runs[0]["argv"] == ["sea-vc", "--lower", "--solver=z3", "--format=jsonl", "-"]
    assert len(counter_file.read_text(encoding="utf-8").splitlines()) == 2

    # Compare text roundtrip on skipped run.
    code_t, out_t, err_t = _run_cli(
        [
            "run",
            str(store.root),
            "g1",
            "g2",
            "--producer=sea-vc",
            "--",
            "--lower",
            "--solver=z3",
        ]
    )
    assert code_t == 0
    assert "[reef.run-skipped]" in err_t
    assert "".join(f"{r['text']}\n" for r in runs) == out_t

    # --rerun forces re-execution.
    code_r, out_r, err_r = _run_cli(
        [
            "run",
            str(store.root),
            "g1",
            "--producer=sea-vc",
            "--rerun",
            "--",
            "--lower",
            "--solver=z3",
        ]
    )
    assert code_r == 0
    assert err_r == ""
    assert "status=recorded" in out_r
    assert len(counter_file.read_text(encoding="utf-8").splitlines()) == 3

    # --jobs 0 fails with reef.usage (and emits diag on stdout in jsonl mode).
    code_bad, out_bad, err_bad = _run_cli(
        [
            "run",
            str(store.root),
            "g1",
            "--producer=sea-vc",
            "--jobs",
            "0",
            "--format=jsonl",
        ]
    )
    assert code_bad == 1
    assert err_bad == ""
    bad_diag = json.loads(out_bad.strip())
    assert bad_diag["kind"] == "diag"
    assert bad_diag["tag"] == "reef.usage"

    # Unknown flag before '--' is rejected as reef.usage.
    code_unk, _, err_unk = _run_cli(
        ["run", str(store.root), "g1", "--producer=sea-vc", "--bogus-flag"]
    )
    assert code_unk == 1
    assert "[reef.usage]" in err_unk


def test_cli_run_sea_run_fuzz_feeds_eval(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    store = Store.init(tmp_path / "reef")
    ev_file = tmp_path / "ev.mlir"
    ev_file.write_text("module { // ok }\n", encoding="utf-8")
    store.add_file(ev_file)

    fail_file = tmp_path / "fail.mlir"
    fail_file.write_text("module { // fail }\n", encoding="utf-8")
    store.add_file(fail_file)

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    script = """#!/usr/bin/env python3
import json
import sys
from pathlib import Path

if "--version" in sys.argv:
    print("sea-run 0.11.0")
    sys.exit(0)

goal = Path("goal.mlir").read_text(encoding="utf-8")
if "// fail" in goal:
    Path("out").mkdir(exist_ok=True)
    Path("out/fail.bin").write_bytes(b"\\x05")
    for rec in (
        {"kind": "stat", "key": "fuzz.trials", "value": "2 steps=8"},
        {"kind": "stat", "key": "fuzz.status", "halted": 1, "assert-failed": 1,
         "assume-blocked": 0, "step-limit": 0, "error": 0},
        {"kind": "stat", "key": "fuzz.failure", "trial": 2, "file": "out/fail.bin", "at": "main:1"},
    ):
        print(json.dumps(rec))
else:
    for rec in (
        {"kind": "stat", "key": "fuzz.trials", "value": "50 steps=200"},
        {"kind": "stat", "key": "fuzz.status", "halted": 50, "assert-failed": 0,
         "assume-blocked": 0, "step-limit": 0, "error": 0},
        {"kind": "stat", "key": "fuzz.coverage", "blocks": 3, "blocks-total": 3,
         "edges": 2, "assumes": 0, "assumes-total": 0, "paths": 1},
    ):
        print(json.dumps(rec))
"""
    _write_exec_script(bin_dir / "sea-run", script)
    monkeypatch.setenv("SEA_BIN", str(bin_dir))

    code, out, err = _run_cli(
        [
            "run",
            str(store.root),
            "ev",
            "fail",
            "--producer=sea-run-fuzz",
            "--",
            "--fuzz=50",
            "--seed=1",
        ]
    )
    assert code == 0
    assert err == ""
    lines = out.strip().splitlines()
    assert "producer-reading=evidence status=recorded producer=sea-run-fuzz" in lines[0]
    assert "producer-reading=claim-fails status=recorded producer=sea-run-fuzz" in lines[1]

    # eval on ev -> evidence (exit 3); eval on fail -> claim-fails (exit 4).
    code_ev, out_ev, _ = _run_cli(["eval", str(store.root), "ev"])
    assert code_ev == 3
    assert "status=evidence" in out_ev

    code_bad, out_bad, _ = _run_cli(["eval", str(store.root), "fail"])
    assert code_bad == 4
    assert "status=claim-fails" in out_bad

    # store remains lint-clean.
    code_lint, _, err_lint = _run_cli(["lint", str(store.root)])
    assert code_lint == 0
    assert err_lint == ""


def test_cli_run_sanitizes_inline_newlines(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from sea_reef import cli as cli_mod
    from sea_reef.runner import RunBatchResult, RunItemResult

    store = Store.init(tmp_path / "reef")
    g_sha = "a" * 64
    r_sha = "b" * 64
    fake_batch = RunBatchResult(
        items=(
            RunItemResult(
                goal=g_sha,
                skipped=False,
                record=StoredRecord(
                    sha=r_sha,
                    data={
                        "goal": g_sha,
                        "reading": "none",
                        "reason": "line1\r\nline2",
                        "under": ["u1\nu2", "u3\ru4"],
                        "wall_ms": 12,
                        "producer": {
                            "type": "tool",
                            "name": "prod\nx",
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

    code, out, err = _run_cli(["run", str(store.root), "g", "--producer=sea-vc"])
    assert code == 0
    assert err == ""
    lines = out.splitlines()
    assert len(lines) == 1
    assert 'producer="prod\\nx" tool=tool' in lines[0]
    assert 'under=["u1\\nu2","u3\\ru4"]' in lines[0]
    assert 'reason="line1\\r\\nline2"' in lines[0]


def test_signal_record_does_not_skip_and_per_goal_error_isolation(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    store = Store.init(tmp_path / "reef")
    g1 = tmp_path / "g1.mlir"
    g2 = tmp_path / "g2.mlir"
    g1.write_text("module { // g1 }\n", encoding="utf-8")
    g2.write_text("module { // g2 }\n", encoding="utf-8")
    store.add_file(g1)
    store.add_file(g2)

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    calls = tmp_path / "calls.txt"
    _make_sea_vc_script(
        bin_dir,
        f"""
data = sys.stdin.read()
with open({str(calls)!r}, "a", encoding="utf-8") as fh:
    fh.write(data.strip() + "\\n")
if "// g1" in data and not {str(tmp_path / "recover")!r}.endswith("x"):
    import os, signal
    if not os.path.exists({str(tmp_path / "recovered")!r}):
        signal.signal(signal.SIGINT, signal.SIG_DFL)
        os.kill(os.getpid(), signal.SIGINT)
print(json.dumps({{"kind": "under", "names": []}}))
print(json.dumps({{"kind": "result", "value": "unsat"}}))
""",
    )
    monkeypatch.setenv("SEA_BIN", str(bin_dir))

    # First run: g1 is killed by SIGINT -> records reading=none, reason=signal-2.
    b1 = run_producer_on_goals(store, ["g1"], "sea-vc", ["--lower"])
    assert not b1.has_errors
    assert b1.items[0].reading == "none"
    assert b1.items[0].reason == "signal-2"

    # Second run (without --rerun): signal-2 record is NOT skipped!
    (tmp_path / "recovered").write_text("ok", encoding="utf-8")
    b2 = run_producer_on_goals(store, ["g1"], "sea-vc", ["--lower"])
    assert not b2.items[0].skipped
    assert b2.items[0].reading == "claim-holds"
    assert len(calls.read_text(encoding="utf-8").splitlines()) == 2

    # Per-goal error isolation in both jobs=1 and jobs=2 via CLI.
    from typing import Any

    from sea_reef import runner as runner_mod
    from sea_reef.producers import RunCancel, ToolInfo
    from sea_reef.producers.sea_vc import SeaVcProducer

    real_prod = SeaVcProducer()

    class _PartialFailProducer:
        name = "sea-vc"
        tool_name = "sea-vc"

        def plan_argv(self, tool_options: object) -> list[str]:
            return ["sea-vc", "--format=jsonl", "-"]

        def run(
            self,
            tool: ToolInfo,
            goal_bytes: bytes,
            tool_options: object,
            scratch_dir: Path,
            *,
            cancel: RunCancel | None = None,
        ) -> Any:
            if b"// g1" in goal_bytes:
                raise ReefError("reef.tool-error", "boom on g1")
            return real_prod.run(tool, goal_bytes, [], scratch_dir, cancel=cancel)

    monkeypatch.setattr(runner_mod, "get_run_producer", lambda _name: _PartialFailProducer())

    for jobs in (1, 2):
        code, out, err = _run_cli(
            ["run", str(store.root), "g1", "g2", "--producer=sea-vc", f"--jobs={jobs}", "--rerun"]
        )
        assert code == 1
        assert "[reef.tool-error]" in err
        assert "boom on g1" in err
        assert "producer-reading=claim-holds status=recorded" in out
        assert len(out.strip().splitlines()) == 1

    # Bare argv[0] check on run objects: no bin_dir or store.root path in any object.
    for obj_file in (store.root / "objects").rglob("*"):
        if obj_file.is_file():
            raw = obj_file.read_bytes()
            assert str(bin_dir).encode("utf-8") not in raw
            assert str(store.root).encode("utf-8") not in raw


def test_run_scratch_in_tmp_whole_stdout_and_bare_argv0_scan(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import subprocess as sp
    from typing import Any

    store = Store.init(tmp_path / "reef")
    g_file = tmp_path / "g.mlir"
    g_file.write_bytes(b"module @g {}\n")
    goal_sha = store.add_file(g_file).goal

    bin_dir = tmp_path / "secret_sea_bin"
    bin_dir.mkdir()
    scratch_record_file = tmp_path / "seen_cwd.txt"
    raw_vc_stdout = b'{"kind":"program","name":"g"}\n{"kind":"result","value":"unsat"}\n'

    _make_sea_vc_script(
        bin_dir,
        f"""
from pathlib import Path
Path({str(scratch_record_file)!r}).write_text(str(Path.cwd()), encoding="utf-8")
print("note on stderr", file=sys.stderr)
if "--bogus" in sys.argv:
    print("unknown option", file=sys.stderr)
    sys.exit(1)
sys.stdout.buffer.write({raw_vc_stdout!r})
""",
    )
    monkeypatch.setenv("SEA_BIN", str(bin_dir))

    popen_cmds: list[tuple[list[str], Any]] = []
    real_popen = sp.Popen

    def spy_popen(args: list[str], **kwargs: Any) -> sp.Popen[Any]:
        popen_cmds.append((list(args), kwargs.get("executable")))
        return real_popen(args, **kwargs)

    monkeypatch.setattr(sp, "Popen", spy_popen)

    # Run sea-vc -> scratch dir is under <store>/tmp/, cleaned up after, stdout stored whole.
    code, out, err = _run_cli(["run", str(store.root), "g", "--producer=sea-vc", "--", "--lower"])
    assert code == 0 and err == "" and "producer-reading=claim-holds" in out
    seen_cwd = Path(scratch_record_file.read_text(encoding="utf-8"))
    assert seen_cwd.parent == (store.root / "tmp").resolve()
    assert list((store.root / "tmp").iterdir()) == []
    assert popen_cmds == [
        (["sea-vc", "--version"], str(bin_dir / "sea-vc")),
        (["sea-vc", "--lower", "--format=jsonl", "-"], str(bin_dir / "sea-vc")),
    ]

    recs = store.get_records(goal_sha)
    assert len(recs) == 1
    assert store.read_object_bytes(recs[0].data["outputs"]["stdout"]) == raw_vc_stdout
    assert store.read_object_bytes(recs[0].data["outputs"]["stderr"]) == b"note on stderr\n"

    # Run sea-vc with --bogus and scan ALL objects for paths.
    code_b, _, err_b = _run_cli(["run", str(store.root), "g", "--producer=sea-vc", "--", "--bogus"])
    assert code_b == 0 and err_b == ""
    assert popen_cmds[-1] == (["sea-vc", "--bogus", "--format=jsonl", "-"], str(bin_dir / "sea-vc"))
    for obj_file in (store.root / "objects").rglob("*"):
        if obj_file.is_file():
            raw = obj_file.read_bytes()
            assert str(bin_dir).encode("utf-8") not in raw
            assert str(store.root).encode("utf-8") not in raw


def test_run_pre_read_oserror_isolation_mid_batch_rehash_and_signals(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import os
    import signal
    import subprocess as sp
    import time

    # 1. Per-goal OSError isolation when reading goal object BEFORE execution & during run.
    s_iso = Store.init(tmp_path / "iso")
    g1_sha = s_iso.add_file(
        (tmp_path / "g1.mlir")
        if (tmp_path / "g1.mlir").exists()
        else _write_tmp(tmp_path / "g1.mlir", b"module @g1 {}\n")
    ).goal
    g2_sha = s_iso.add_file(_write_tmp(tmp_path / "g2.mlir", b"module @g2 {}\n")).goal
    g3_sha = s_iso.add_file(_write_tmp(tmp_path / "g3.mlir", b"module @g3 {}\n")).goal

    bin_dir = tmp_path / "bin_iso"
    bin_dir.mkdir()
    _make_sea_vc_script(
        bin_dir,
        """
data = sys.stdin.read()
if "@g2" in data:
    raise PermissionError("during run")
print(json.dumps({"kind": "result", "value": "unsat"}))
""",
    )
    monkeypatch.setenv("SEA_BIN", str(bin_dir))

    real_read_bytes = Store.read_object_bytes

    def fail_g1_read(self: Store, sha: str) -> bytes:
        if sha == g1_sha:
            raise PermissionError("cannot read g1 bytes")
        return real_read_bytes(self, sha)

    monkeypatch.setattr(Store, "read_object_bytes", fail_g1_read)
    batch_iso = run_producer_on_goals(s_iso, [g1_sha, g2_sha, g3_sha], "sea-vc", [])
    monkeypatch.undo()
    assert batch_iso.has_errors is True
    assert batch_iso.items[0].error_kind == "reef.io-error"
    assert (
        batch_iso.items[1].error_kind == "reef.tool-error" or batch_iso.items[1].reading == "none"
    )
    # Mock python subprocess exited 1 on unhandled PermissionError, whereas g3 still succeeded!
    assert batch_iso.items[2].reading == "claim-holds"

    # Also test direct OSError inside producer.run on g2 while g3 still runs cleanly.
    from typing import Any

    from sea_reef import runner as runner_mod
    from sea_reef.producers import RunCancel, ToolInfo
    from sea_reef.producers.sea_vc import SeaVcProducer

    real_vc = SeaVcProducer()

    class _OsErrOnG2:
        name = "sea-vc"
        tool_name = "sea-vc"

        def plan_argv(self, tool_options: object) -> list[str]:
            return ["sea-vc", "--format=jsonl", "-"]

        def run(
            self,
            tool: ToolInfo,
            goal_bytes: bytes,
            tool_options: object,
            scratch_dir: Path,
            *,
            cancel: RunCancel | None = None,
        ) -> Any:
            if b"@g2" in goal_bytes:
                raise PermissionError("scratch perm denied")
            return real_vc.run(tool, goal_bytes, [], scratch_dir, cancel=cancel)

    with monkeypatch.context() as m:
        m.setenv("SEA_BIN", str(bin_dir))
        m.setattr(Store, "read_object_bytes", fail_g1_read)
        m.setattr(runner_mod, "get_run_producer", lambda _n: _OsErrOnG2())
        batch_iso2 = run_producer_on_goals(
            s_iso, [g1_sha, g2_sha, g3_sha], "sea-vc", [], rerun=True
        )
    assert batch_iso2.has_errors is True
    assert batch_iso2.items[0].error_kind == "reef.io-error"
    assert batch_iso2.items[1].error_kind == "reef.io-error"
    assert batch_iso2.items[2].reading == "claim-holds"

    # 2. Mid-batch binary swap: second goal records the updated tool.sha256 & version.
    s_swap = Store.init(tmp_path / "swap")
    sa = s_swap.add_file(_write_tmp(tmp_path / "sa.mlir", b"module @sa {}\n")).goal
    sb = s_swap.add_file(_write_tmp(tmp_path / "sb.mlir", b"module @sb {}\n")).goal
    swap_bin = tmp_path / "bin_swap"
    swap_bin.mkdir()
    vc_path = swap_bin / "sea-vc"
    v2_body = (
        "#!/usr/bin/env python3\n"
        "import json, sys\n"
        "if '--version' in sys.argv:\n"
        "    print('sea-vc 2.0.0')\n"
        "    sys.exit(0)\n"
        "print(json.dumps({'kind': 'result', 'value': 'unsat'}))\n"
    )
    _write_exec_script(
        vc_path,
        "#!/usr/bin/env python3\n"
        "import json, pathlib, sys\n"
        "if '--version' in sys.argv:\n"
        "    print('sea-vc 1.0.0')\n"
        "    sys.exit(0)\n"
        "data = sys.stdin.read()\n"
        "if '@sa' in data:\n"
        f"    pathlib.Path({str(vc_path)!r}).write_text({v2_body!r}, encoding='utf-8')\n"
        "print(json.dumps({'kind': 'result', 'value': 'unsat'}))\n",
    )
    from sea_reef.canonical import sha256_bytes as _sha256

    v1_sha = _sha256(vc_path.read_bytes())
    v2_sha = _sha256(v2_body.encode("utf-8"))
    assert v1_sha != v2_sha
    with monkeypatch.context() as m:
        m.setenv("SEA_BIN", str(swap_bin))
        res_swap = run_producer_on_goals(s_swap, [sa, sb], "sea-vc", [], jobs=1)
    assert res_swap.has_errors is False
    rec_a = s_swap.get_records(sa)[0].data["producer"]["tool"]
    rec_b = s_swap.get_records(sb)[0].data["producer"]["tool"]
    assert rec_a["sha256"] == v1_sha and rec_a["version"] == "sea-vc 1.0.0"
    assert rec_b["sha256"] == v2_sha and rec_b["version"] == "sea-vc 2.0.0"

    # 3. Subprocess SIGINT (jobs=1 and jobs=2 -> exit 130, no traceback, stops goals, clean tmp/)
    #    and SIGTERM (-> exit 143, clean tmp/).
    for sig, expected_code, jobs in (
        (signal.SIGINT, 130, 1),
        (signal.SIGINT, 130, 2),
        (signal.SIGTERM, 143, 1),
    ):
        s_sig = Store.init(tmp_path / f"sig_{sig.value}_{jobs}")
        sig_goals = [
            s_sig.add_file(
                _write_tmp(
                    tmp_path / f"sg_{sig.value}_{jobs}_{i}.mlir", f"module @g{i} {{}}\n".encode()
                )
            ).goal
            for i in range(4)
        ]
        sig_bin = tmp_path / f"bin_sig_{sig.value}_{jobs}"
        sig_bin.mkdir()
        started_dir = tmp_path / f"started_{sig.value}_{jobs}"
        started_dir.mkdir()
        _write_exec_script(
            sig_bin / "sea-vc",
            f"""#!/usr/bin/env python3
import pathlib, sys, time
if '--version' in sys.argv:
    print('sea-vc 0.11.0')
    sys.exit(0)
data = sys.stdin.read()
tag = [w for w in data.split() if w.startswith('@g')][0][1:]
(pathlib.Path({str(started_dir)!r}) / tag).write_text('started', encoding='utf-8')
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
                "run",
                str(s_sig.root),
                *sig_goals,
                "--producer=sea-vc",
                f"--jobs={jobs}",
            ],
            stdout=sp.PIPE,
            stderr=sp.PIPE,
            env=env,
        )
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            if any(started_dir.iterdir()):
                break
            time.sleep(0.02)
        assert any(started_dir.iterdir()), "mock tool never started"
        proc.send_signal(sig)
        stdout_data, stderr_data = proc.communicate(timeout=5.0)
        assert proc.returncode == expected_code
        assert b"Traceback" not in stderr_data
        assert b"Traceback" not in stdout_data
        assert list((s_sig.root / "tmp").iterdir()) == []
        for g in sig_goals:
            assert s_sig.get_records(g) == []
        if jobs == 1:
            assert len(list(started_dir.iterdir())) == 1
        else:
            assert 1 <= len(list(started_dir.iterdir())) <= jobs


def test_run_signal_hardening_wall_ms_preserve_and_hash_cache(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import os
    import signal
    import subprocess as sp
    import time

    from sea_reef import runner as runner_mod
    from sea_reef.producers import hash_file_sha256 as orig_hash_file
    from sea_reef.producers import probe_tool
    from sea_reef.records import make_record

    # 1. Explicit non-zero stored wall_ms=28 is preserved on skipped run (both JSONL and text).
    s_wall = Store.init(tmp_path / "wall_preserve")
    gw = s_wall.add_file(_write_tmp(tmp_path / "gw.mlir", b"module @gw {}\n")).goal
    wall_bin = tmp_path / "wall_bin"
    wall_bin.mkdir()
    _make_sea_vc_script(
        wall_bin,
        'print(json.dumps({"kind": "result", "value": "unsat"}))',
        version="sea-vc 0.11.0",
    )
    monkeypatch.setenv("SEA_BIN", str(wall_bin))
    tool_snap = probe_tool("sea-vc")
    rec_28 = make_record(
        gw,
        "claim-holds",
        {
            "type": "tool",
            "name": "sea-vc",
            "argv": ["sea-vc", "--format=jsonl", "-"],
            "tool": {
                "name": tool_snap.name,
                "version": tool_snap.version,
                "sha256": tool_snap.sha256,
            },
        },
        host="h",
        wall_ms=28,
        start_ms=1,
        origin="run",
    )
    rec_28_sha, _ = s_wall.put_record(rec_28)
    s_wall.put_marker(s_wall.root / "records" / gw / rec_28_sha)

    c_wj, o_wj, e_wj = _run_cli(
        ["run", str(s_wall.root), gw, "--producer=sea-vc", "--format=jsonl"]
    )
    assert c_wj == 0 and e_wj == ""
    w_runs = [json.loads(line) for line in o_wj.splitlines() if json.loads(line)["kind"] == "run"]
    assert len(w_runs) == 1
    assert w_runs[0]["skipped"] is True
    assert w_runs[0]["wall_ms"] == 28
    assert w_runs[0]["record"] == rec_28_sha
    assert w_runs[0]["tool"] == {
        "name": tool_snap.name,
        "version": tool_snap.version,
        "sha256": tool_snap.sha256,
    }

    # 2. Pre-interrupt completed goal emitted + recorded, 2nd SIGINT during cleanup ignored,
    #    and SIGTERM-ignoring grandchildren killed across --jobs=1 and --jobs=3.
    for jobs in (1, 3):
        s_sig = Store.init(tmp_path / f"r3_sig_j{jobs}")
        goals = [
            s_sig.add_file(
                _write_tmp(tmp_path / f"r3sg_{jobs}_{i}.mlir", f"module @g{i} {{}}\n".encode())
            ).goal
            for i in range(4)
        ]
        done0_flag = tmp_path / f"done0_j{jobs}"
        gpid_dir = tmp_path / f"gpids_j{jobs}"
        gpid_dir.mkdir()
        sigterm_seen_dir = tmp_path / f"sigterm_j{jobs}"
        sigterm_seen_dir.mkdir()
        sig_bin = tmp_path / f"r3bin_j{jobs}"
        sig_bin.mkdir()
        # Goal 0 finishes quickly; goals 1..3 spawn SIGTERM-ignoring grandchildren holding pipes
        _write_exec_script(
            sig_bin / "sea-vc",
            f"""#!/usr/bin/env python3
import json, pathlib, signal, subprocess, sys, time
if '--version' in sys.argv:
    print('sea-vc 0.11.0')
    sys.exit(0)
data = sys.stdin.read()
tag = [w for w in data.split() if w.startswith('@g')][0][1:]
if tag == 'g0':
    print(json.dumps({{'kind': 'result', 'value': 'unsat'}}))
    sys.stdout.flush()
    pathlib.Path({str(done0_flag)!r}).write_text('done', encoding='utf-8')
    sys.exit(0)
gp = subprocess.Popen([
    sys.executable, '-c',
    "import os, pathlib, signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); "
    "pathlib.Path({str(gpid_dir)!r} + '/" + tag + "').write_text(str(os.getpid())); time.sleep(30)"
])
# Parent records SIGTERM arrival deterministically before waiting for SIGKILL
def _on_term(_signum, _frame):
    pathlib.Path({str(sigterm_seen_dir)!r} + '/' + tag).write_text('term', encoding='utf-8')

signal.signal(signal.SIGTERM, _on_term)
gp.wait()
""",
        )
        env = dict(os.environ)
        env["SEA_BIN"] = str(sig_bin)
        proc = sp.Popen(
            [
                sys.executable,
                "-m",
                "sea_reef.cli",
                "run",
                str(s_sig.root),
                *goals,
                "--producer=sea-vc",
                f"--jobs={jobs}",
                "--format=jsonl",
            ],
            stdout=sp.PIPE,
            stderr=sp.PIPE,
            env=env,
        )
        # For jobs=1, wait until g0 is done AND g1 grandchild PID is recorded;
        # For jobs=3, wait until g0 is done AND at least 1 slow grandchild PID is recorded.
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            if (
                done0_flag.exists()
                and any(gpid_dir.iterdir())
                and (jobs > 1 or s_sig.get_records(goals[0]))
            ):
                break
            time.sleep(0.02)
        if jobs == 1:
            assert s_sig.get_records(goals[0])
        else:
            # Wait briefly so g0's fast thread stores g0 before sending SIGINT if needed
            d2 = time.monotonic() + 2.0
            while time.monotonic() < d2 and not s_sig.get_records(goals[0]):
                time.sleep(0.01)
            assert s_sig.get_records(goals[0])
        assert any(gpid_dir.iterdir()), "grandchild never started"

        proc.send_signal(signal.SIGINT)
        term_deadline = time.monotonic() + 2.0
        while time.monotonic() < term_deadline and not any(sigterm_seen_dir.iterdir()):
            time.sleep(0.01)
        assert any(sigterm_seen_dir.iterdir()), "cleanup never sent SIGTERM to active tool"
        proc.send_signal(signal.SIGINT)  # 2nd SIGINT during cleanup must not abort cleanup
        stdout_data, stderr_data = proc.communicate(timeout=5.0)
        assert proc.returncode == 130
        assert b"Traceback" not in stderr_data
        assert b"Traceback" not in stdout_data
        assert list((s_sig.root / "tmp").iterdir()) == []
        # Completed goal g0 stored and emitted on stdout as a partial run result
        assert len(s_sig.get_records(goals[0])) == 1
        out_objs = [json.loads(line) for line in stdout_data.decode("utf-8").splitlines()]
        emitted_runs = [o for o in out_objs if o.get("kind") == "run"]
        assert any(o["goal"] == goals[0] and o["skipped"] is False for o in emitted_runs)
        for slow_g in goals[1:]:
            assert s_sig.get_records(slow_g) == []

        # Verify every recorded grandchild is dead (SIGKILLed via process group; accept Z zombie
        # when container PID 1 does not reap reparented grandchildren immediately).
        def _pid_dead(pid: int) -> bool:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                return True
            stat_path = Path(f"/proc/{pid}/stat")
            if stat_path.exists():
                parts = stat_path.read_text(encoding="utf-8", errors="ignore").rsplit(")", 1)
                if len(parts) == 2 and parts[1].lstrip().startswith(("Z", "X")):
                    return True
            return False

        for gpid_file in gpid_dir.iterdir():
            gpid = int(gpid_file.read_text(encoding="utf-8").strip())
            dead = False
            for _ in range(40):
                if _pid_dead(gpid):
                    dead = True
                    break
                time.sleep(0.025)
            assert dead, f"grandchild pid {gpid} survived cleanup"

    # 3. --jobs=2 starts no further goals after SIGINT arrives.
    s_np = Store.init(tmp_path / "r3_nopost_j2")
    np_goals = [
        s_np.add_file(_write_tmp(tmp_path / f"r3np_{i}.mlir", f"module @g{i} {{}}\n".encode())).goal
        for i in range(4)
    ]
    np_started = tmp_path / "np_started"
    np_started.mkdir()
    np_bin = tmp_path / "np_bin"
    np_bin.mkdir()
    _write_exec_script(
        np_bin / "sea-vc",
        f"""#!/usr/bin/env python3
import pathlib, sys, time
if '--version' in sys.argv:
    print('sea-vc 0.11.0')
    sys.exit(0)
data = sys.stdin.read()
tag = [w for w in data.split() if w.startswith('@g')][0][1:]
(pathlib.Path({str(np_started)!r}) / tag).write_text('started', encoding='utf-8')
time.sleep(30)
""",
    )
    env_np = dict(os.environ)
    env_np["SEA_BIN"] = str(np_bin)
    proc_np = sp.Popen(
        [
            sys.executable,
            "-m",
            "sea_reef.cli",
            "run",
            str(s_np.root),
            *np_goals,
            "--producer=sea-vc",
            "--jobs=2",
        ],
        stdout=sp.PIPE,
        stderr=sp.PIPE,
        env=env_np,
    )
    deadline_np = time.monotonic() + 5.0
    while time.monotonic() < deadline_np and len(list(np_started.iterdir())) < 2:
        time.sleep(0.02)
    assert len(list(np_started.iterdir())) == 2
    proc_np.send_signal(signal.SIGINT)
    out_np, err_np = proc_np.communicate(timeout=5.0)
    assert proc_np.returncode == 130
    assert b"Traceback" not in out_np and b"Traceback" not in err_np
    assert len(list(np_started.iterdir())) == 2
    assert list((s_np.root / "tmp").iterdir()) == []

    # 4. hash_file_sha256 stat cache hashes unchanged binary at most once per batch.
    s_cache = Store.init(tmp_path / "r3_hashcache")
    cache_goals = [
        s_cache.add_file(
            _write_tmp(tmp_path / f"hc_{i}.mlir", f"module @hc{i} {{}}\n".encode())
        ).goal
        for i in range(5)
    ]
    hash_calls = 0

    def spy_hash_file(binary: Path, tool_name: str | None = None) -> str:
        nonlocal hash_calls
        hash_calls += 1
        return orig_hash_file(binary, tool_name)

    from sea_reef import producers as producers_mod

    monkeypatch.setattr(producers_mod, "hash_file_sha256", spy_hash_file)
    monkeypatch.setattr(runner_mod, "hash_file_sha256", spy_hash_file)
    batch_hc = run_producer_on_goals(s_cache, cache_goals, "sea-vc", [], rerun=True)
    assert not batch_hc.has_errors and len(batch_hc.items) == 5
    assert hash_calls == 1


def test_run_sighup_detached_grandchild_oserror_isolation_and_inplace_rewrite(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import os
    import signal
    import subprocess as sp
    import time

    from sea_reef.canonical import sha256_bytes
    from sea_reef.producers import probe_tool

    # 1. SIGHUP exits 129, cleans tmp/, and emits reef.interrupted (same for SIGINT -> 130).
    for sig, expected_code in ((signal.SIGHUP, 129), (signal.SIGINT, 130)):
        s_sig = Store.init(tmp_path / f"sig_{sig.name}")
        g = s_sig.add_file(_write_tmp(tmp_path / f"s_{sig.name}.mlir", b"module @s {}\n")).goal
        started = tmp_path / f"started_{sig.name}"
        bin_dir = tmp_path / f"bin_{sig.name}"
        bin_dir.mkdir()
        _write_exec_script(
            bin_dir / "sea-vc",
            f"""#!/usr/bin/env python3
import pathlib, sys, time
if '--version' in sys.argv:
    print('sea-vc 0.11.0')
    sys.exit(0)
sys.stdin.read()
pathlib.Path({str(started)!r}).write_text('started', encoding='utf-8')
time.sleep(20)
""",
        )
        env = dict(os.environ)
        env["SEA_BIN"] = str(bin_dir)

        def _reset_sig(s: signal.Signals = sig) -> None:
            signal.signal(s, signal.SIG_DFL)

        proc = sp.Popen(
            [sys.executable, "-m", "sea_reef.cli", "run", str(s_sig.root), g, "--producer=sea-vc"],
            stdout=sp.PIPE,
            stderr=sp.PIPE,
            env=env,
            preexec_fn=_reset_sig,
        )
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline and not started.exists():
            time.sleep(0.01)
        assert started.exists()
        proc.send_signal(sig)
        out_b, err_b = proc.communicate(timeout=5.0)
        assert proc.returncode == expected_code
        assert b"[reef.interrupted]" in err_b
        assert b"Traceback" not in out_b and b"Traceback" not in err_b
        assert list((s_sig.root / "tmp").iterdir()) == []
        assert s_sig.get_records(g) == []

    # 2. In-process OSError in communicate on goal 1 with jobs=1 does not cancel goal 2.
    s_os = Store.init(tmp_path / "oserror_j1")
    og1 = s_os.add_file(_write_tmp(tmp_path / "og1.mlir", b"module @og1 {}\n")).goal
    og2 = s_os.add_file(_write_tmp(tmp_path / "og2.mlir", b"module @og2 {}\n")).goal
    os_bin = tmp_path / "os_bin"
    os_bin.mkdir()
    _make_sea_vc_script(os_bin, 'print(json.dumps({"kind": "result", "value": "unsat"}))')
    monkeypatch.setenv("SEA_BIN", str(os_bin))

    orig_comm = sp.Popen.communicate
    comm_calls = 0

    def flaky_comm(
        self: sp.Popen[bytes], input: bytes | None = None, timeout: float | None = None
    ) -> tuple[bytes, bytes]:
        nonlocal comm_calls
        out_res = orig_comm(self, input=input, timeout=timeout)
        if input is None:
            return out_res
        comm_calls += 1
        if comm_calls == 1:
            raise OSError("synthetic pipe failure")
        return out_res

    with monkeypatch.context() as mp:
        mp.setattr(sp.Popen, "communicate", flaky_comm)
        batch_os = run_producer_on_goals(s_os, [og1, og2], "sea-vc", [], jobs=1)
    assert batch_os.has_errors is True
    assert batch_os.items[0].error_kind == "reef.tool-error"
    assert batch_os.items[1].reading == "claim-holds"

    # 4. In-place rewrite of tool binary mid-batch with same byte size and restored mtime_ns.
    s_rw = Store.init(tmp_path / "rw_batch")
    rg1 = s_rw.add_file(_write_tmp(tmp_path / "rw1.mlir", b"module @rw1 {}\n")).goal
    rg2 = s_rw.add_file(_write_tmp(tmp_path / "rw2.mlir", b"module @rw2 {}\n")).goal
    rw_bin = tmp_path / "rw_bin"
    rw_bin.mkdir()
    bin_file = rw_bin / "sea-vc"
    payload_v1 = (
        b"#!/usr/bin/env python3\n"
        b"import json, sys\n"
        b"if '--version' in sys.argv:\n"
        b"    print('sea-vc 1.0')\n"
        b"    sys.exit(0)\n"
        b"sys.stdin.read()\n"
        b"print(json.dumps({'kind':'result','value':'unsat'}))\n"
        b"# TAG_A\n"
    )
    payload_v2 = payload_v1.replace(b"# TAG_A\n", b"# TAG_B\n")
    assert len(payload_v1) == len(payload_v2)

    bin_file.write_bytes(payload_v1)
    bin_file.chmod(bin_file.stat().st_mode | stat.S_IXUSR)
    orig_st = bin_file.stat()
    orig_sha = sha256_bytes(payload_v1)
    new_sha = sha256_bytes(payload_v2)
    monkeypatch.setenv("SEA_BIN", str(rw_bin))
    assert probe_tool("sea-vc").sha256 == orig_sha

    orig_comm2 = sp.Popen.communicate
    rw_calls = 0

    def rewrite_after_first(
        self: sp.Popen[bytes], input: bytes | None = None, timeout: float | None = None
    ) -> tuple[bytes, bytes]:
        nonlocal rw_calls
        out_res = orig_comm2(self, input=input, timeout=timeout)
        if input is None:
            return out_res
        rw_calls += 1
        if rw_calls == 1:
            bin_file.write_bytes(payload_v2)
            os.utime(bin_file, ns=(orig_st.st_atime_ns, orig_st.st_mtime_ns))
        return out_res

    with monkeypatch.context() as mp:
        mp.setattr(sp.Popen, "communicate", rewrite_after_first)
        batch_rw = run_producer_on_goals(s_rw, [rg1, rg2], "sea-vc", [], jobs=1)
    assert not batch_rw.has_errors
    assert batch_rw.items[0].tool_sha256 == orig_sha
    assert batch_rw.items[1].tool_sha256 == new_sha


def _write_tmp(path: Path, data: bytes) -> Path:
    path.write_bytes(data)
    return path


def test_run_signal_stress_inherited_sig_ign_blocked_flush_comm_exc_and_diag_fields(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import contextlib
    import fcntl
    import os
    import signal
    import subprocess as sp
    import time
    from collections.abc import Sequence
    from typing import Any

    from sea_reef.producers import (
        RunCancel,
        run_tool_subprocess,
    )

    def _pid_dead(pid: int) -> bool:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        stat_path = Path(f"/proc/{pid}/stat")
        if stat_path.exists():
            parts = stat_path.read_text(encoding="utf-8", errors="ignore").rsplit(")", 1)
            if len(parts) == 2 and parts[1].lstrip().startswith(("Z", "X")):
                return True
        return False

    # 1. Per-goal run error and reef.run-skipped carry full 64-hex `goal` in JSONL diag + notes.
    s_diag = Store.init(tmp_path / "diag_fields")
    g_ok = s_diag.add_file(_write_tmp(tmp_path / "dg_ok.mlir", b"module @dg_ok {}\n")).goal
    g_err = s_diag.add_file(_write_tmp(tmp_path / "dg_err.mlir", b"module @dg_err {}\n")).goal
    diag_bin = tmp_path / "diag_bin"
    diag_bin.mkdir()
    _make_sea_vc_script(
        diag_bin,
        'print(json.dumps({"kind": "result", "value": "unsat"}))',
    )
    monkeypatch.setenv("SEA_BIN", str(diag_bin))
    batch_first = run_producer_on_goals(s_diag, [g_ok], "sea-vc", [])
    matched_rec = batch_first.items[0].record_sha

    real_run_subproc = __import__("sea_reef.producers.sea_vc", fromlist=["SeaVcProducer"])
    orig_vc_run = real_run_subproc.SeaVcProducer.run

    def fail_on_err_goal(
        self: Any,
        tool: Any,
        goal_bytes: bytes,
        tool_options: Sequence[str],
        scratch_dir: Path,
        *,
        cancel: RunCancel | None = None,
    ) -> Any:
        if b"@dg_err" in goal_bytes:
            raise ReefError("reef.tool-error", "synthetic goal fail")
        return orig_vc_run(self, tool, goal_bytes, tool_options, scratch_dir, cancel=cancel)

    with monkeypatch.context() as mp:
        mp.setattr(real_run_subproc.SeaVcProducer, "run", fail_on_err_goal)
        c_df, o_df, e_df = _run_cli(
            ["run", str(s_diag.root), g_ok, g_err, "--producer=sea-vc", "--format=jsonl"]
        )
    assert c_df == 1 and e_df == ""
    diag_objs = [
        json.loads(line) for line in o_df.splitlines() if json.loads(line)["kind"] == "diag"
    ]
    skip_diag = next(d for d in diag_objs if d["tag"] == "reef.run-skipped")
    assert skip_diag["goal"] == g_ok
    assert skip_diag["record"] == matched_rec
    assert any(g_ok in note and matched_rec in note for note in skip_diag["notes"])
    err_diag = next(d for d in diag_objs if d["tag"] == "reef.tool-error")
    assert err_diag["goal"] == g_err
    assert any(g_err in note for note in err_diag["notes"])

    # 2. run_tool_subprocess kills child process group when proc.communicate raises comm_exc.
    comm_pid_file = tmp_path / "comm_exc_child_pid"
    helper_script = (
        f"import os, pathlib, signal, time; "
        f"signal.signal(signal.SIGTERM, signal.SIG_IGN); "
        f"pathlib.Path({str(comm_pid_file)!r}).write_text(str(os.getpid()), encoding='utf-8'); "
        f"time.sleep(30)"
    )
    orig_comm = sp.Popen.communicate

    def bomb_comm(
        self: sp.Popen[bytes], input: bytes | None = None, timeout: float | None = None
    ) -> tuple[bytes, bytes]:
        if comm_pid_file.exists():
            raise RuntimeError("injected communicate failure")
        dl = time.monotonic() + 5.0
        while time.monotonic() < dl and not comm_pid_file.exists():
            time.sleep(0.01)
        raise RuntimeError("injected communicate failure")

    with monkeypatch.context() as mp:
        mp.setattr(sp.Popen, "communicate", bomb_comm)
        with pytest.raises(RuntimeError, match="injected communicate failure"):
            run_tool_subprocess(
                [sys.executable, "-c", helper_script],
                executable=Path(sys.executable),
                input_bytes=None,
                cwd=tmp_path,
                env=dict(os.environ),
                cancel=RunCancel(),
            )
    assert orig_comm is sp.Popen.communicate  # restored
    assert comm_pid_file.exists()
    leaked_pid = int(comm_pid_file.read_text(encoding="utf-8").strip())
    dead_after_comm = False
    for _ in range(40):
        if _pid_dead(leaked_pid):
            dead_after_comm = True
            break
        time.sleep(0.02)
    assert dead_after_comm, f"leaked child pid {leaked_pid} survived comm_exc cleanup"

    # 3. Inherited SIG_IGN (nohup): SIGHUP does NOT interrupt run or split.
    for cmd_mode in ("run", "split"):
        s_nohup = Store.init(tmp_path / f"nohup_{cmd_mode}")
        gf_nh = _write_tmp(
            tmp_path / f"nh_{cmd_mode}.mlir", f"module @nh_{cmd_mode} {{}}\n".encode()
        )
        g_nh = s_nohup.add_file(gf_nh, name="nh").goal
        nh_flag = tmp_path / f"nh_flag_{cmd_mode}"
        nh_bin = tmp_path / f"nh_bin_{cmd_mode}"
        nh_bin.mkdir()
        _make_sea_vc_script(
            nh_bin,
            f"""
import pathlib, time
pathlib.Path({str(nh_flag)!r}).write_text('started', encoding='utf-8')
time.sleep(0.25)
print(json.dumps({{"kind": "result", "value": "unsat"}}))
""",
        )
        man_nh = {
            "format": "sea-split-lemmas",
            "lemmas": 1,
            "parts": [{"role": "lemma.l0", "rests_on": []}],
            "version": 1,
        }
        opt_script = nh_bin / "sea-opt"
        _write_exec_script(
            opt_script,
            f"""#!/usr/bin/env python3
import json, pathlib, sys, time
if '--version' in sys.argv:
    print('sea-opt 0.12.0')
    sys.exit(0)
sys.stdin.read()
arg_s = ' '.join(sys.argv[1:])
if 'which=list' in arg_s:
    pathlib.Path({str(nh_flag)!r}).write_text('started', encoding='utf-8')
    time.sleep(0.25)
    print(json.dumps({man_nh!r}))
else:
    print('module {{ sea.program @lemma.l0 {{}} }}')
""",
        )
        env_nh = dict(os.environ)
        env_nh["SEA_BIN"] = str(nh_bin)
        cmd_nh = (
            [
                sys.executable,
                "-m",
                "sea_reef.cli",
                "run",
                str(s_nohup.root),
                g_nh,
                "--producer=sea-vc",
            ]
            if cmd_mode == "run"
            else [
                sys.executable,
                "-m",
                "sea_reef.cli",
                "split",
                str(s_nohup.root),
                "nh",
                "--producer=sea-split-lemmas",
            ]
        )
        proc_nh = sp.Popen(
            cmd_nh,
            stdout=sp.PIPE,
            stderr=sp.PIPE,
            env=env_nh,
            preexec_fn=lambda: signal.signal(signal.SIGHUP, signal.SIG_IGN),
        )
        dl_nh = time.monotonic() + 5.0
        while time.monotonic() < dl_nh and not nh_flag.exists():
            time.sleep(0.01)
        assert nh_flag.exists()
        proc_nh.send_signal(signal.SIGHUP)
        out_nh, err_nh = proc_nh.communicate(timeout=5.0)
        assert proc_nh.returncode == 0
        assert err_nh == b"" and out_nh
        if cmd_mode == "run":
            assert len(s_nohup.get_records(g_nh)) == 1
        else:
            assert len(s_nohup.get_derivations(g_nh)) == 1

    # 5. Second signal during blocked stdout flush aborts output printing promptly without wedging.
    s_blk = Store.init(tmp_path / "blocked_flush")
    blk_goals = [
        s_blk.add_file(_write_tmp(tmp_path / f"blk_{i}.mlir", f"module @b{i} {{}}\n".encode())).goal
        for i in range(60)
    ]
    blk_bin = tmp_path / "blk_bin"
    blk_bin.mkdir()
    blk_flag = tmp_path / "blk_g59_started"
    _write_exec_script(
        blk_bin / "sea-vc",
        f"""#!/usr/bin/env python3
import json, pathlib, sys, time
if '--version' in sys.argv:
    print('sea-vc 0.11.0')
    sys.exit(0)
data = sys.stdin.read()
if '@b59' in data:
    pathlib.Path({str(blk_flag)!r}).write_text('started', encoding='utf-8')
    time.sleep(20)
print(json.dumps({{'kind': 'result', 'value': 'unsat'}}))
""",
    )
    monkeypatch.setenv("SEA_BIN", str(blk_bin))
    # Pre-seed 59 skipped records with the same binary sha256 (~7 KB JSONL > 4096 pipe buffer)
    run_producer_on_goals(s_blk, blk_goals[:59], "sea-vc", [])
    r_fd, w_fd = os.pipe()
    with contextlib.suppress(OSError):
        fcntl.fcntl(w_fd, 1031, 4096)  # F_SETPIPE_SZ = 1031 on Linux
    env_blk = dict(os.environ)
    env_blk["SEA_BIN"] = str(blk_bin)
    proc_blk = sp.Popen(
        [
            sys.executable,
            "-m",
            "sea_reef.cli",
            "run",
            str(s_blk.root),
            *blk_goals,
            "--producer=sea-vc",
            "--format=jsonl",
        ],
        stdout=w_fd,
        stderr=sp.PIPE,
        env=env_blk,
        preexec_fn=lambda: signal.signal(signal.SIGINT, signal.SIG_DFL),
    )
    os.close(w_fd)
    try:
        dl_b = time.monotonic() + 5.0
        while time.monotonic() < dl_b and not blk_flag.exists():
            time.sleep(0.01)
        assert blk_flag.exists()
        # 1st SIGINT cancels goal 59 and enters begin_emit(); 59 JSONL lines overflow 4KB pipe
        proc_blk.send_signal(signal.SIGINT)
        time.sleep(0.25)
        # 2nd SIGINT during blocked stdout write/flush must abort and exit 130 cleanly
        proc_blk.send_signal(signal.SIGINT)
        ret_blk = proc_blk.wait(timeout=3.0)
        assert ret_blk == 130
        if proc_blk.stderr is not None:
            err_blk = proc_blk.stderr.read()
            assert b"Traceback" not in err_blk
    finally:
        os.close(r_fd)
        if proc_blk.stderr is not None:
            proc_blk.stderr.close()

    # 5. Representative signal matrix across run (jobs=1, jobs=2), split, SIGINT/SIGTERM/SIGHUP.
    sig_cases = (
        ("run", 1, signal.SIGINT, 130),
        ("run", 2, signal.SIGTERM, 143),
        ("split", 1, signal.SIGHUP, 129),
    )
    stress_bin = tmp_path / "stress_bin"
    stress_bin.mkdir()
    stress_started = tmp_path / "stress_started"
    _write_exec_script(
        stress_bin / "sea-vc",
        f"""#!/usr/bin/env python3
import json, pathlib, sys, time
if '--version' in sys.argv:
    pathlib.Path({str(stress_started)!r}).write_text('1', encoding='utf-8')
    print('sea-vc 0.12.0')
    sys.exit(0)
sys.stdin.read()
time.sleep(0.15)
print(json.dumps({{'kind': 'result', 'value': 'unsat'}}))
""",
    )
    stress_manifest = {
        "format": "sea-split-lemmas",
        "lemmas": 1,
        "parts": [{"role": "lemma.s0", "rests_on": []}],
        "version": 1,
    }
    _write_exec_script(
        stress_bin / "sea-opt",
        f"""#!/usr/bin/env python3
import json, pathlib, sys, time
if '--version' in sys.argv:
    pathlib.Path({str(stress_started)!r}).write_text('1', encoding='utf-8')
    print('sea-opt 0.12.0')
    sys.exit(0)
sys.stdin.read()
time.sleep(0.15)
if 'which=list' in ' '.join(sys.argv[1:]):
    print(json.dumps({stress_manifest!r}, indent=2))
else:
    print('module {{ sea.program @lemma.s0 {{}} }}')
""",
    )
    env_st = dict(os.environ)
    env_st["SEA_BIN"] = str(stress_bin)
    for it, (mode, jobs, sig, expected_exit) in enumerate(sig_cases):
        stress_started.unlink(missing_ok=True)
        s_it = Store.init(tmp_path / f"stress_{it}")
        goals_it = [
            s_it.add_file(
                _write_tmp(tmp_path / f"st_{it}_{k}.mlir", f"module @st_{k} {{}}\n".encode())
            ).goal
            for k in range(3)
        ]

        def _reset_it_sig(s: signal.Signals = sig) -> None:
            signal.signal(s, signal.SIG_DFL)

        if mode == "run":
            cmd_it = [
                sys.executable,
                "-m",
                "sea_reef",
                "run",
                str(s_it.root),
                *goals_it,
                "--producer=sea-vc",
                f"--jobs={jobs}",
                "--format=jsonl",
            ]
        else:
            cmd_it = [
                sys.executable,
                "-m",
                "sea_reef",
                "split",
                str(s_it.root),
                goals_it[0],
                "--producer=sea-split-lemmas",
                "--format=jsonl",
            ]

        proc_it = sp.Popen(
            cmd_it,
            stdout=sp.PIPE,
            stderr=sp.PIPE,
            env=env_st,
            preexec_fn=_reset_it_sig,
        )
        dl_st = time.monotonic() + 5.0
        while time.monotonic() < dl_st and not stress_started.exists():
            time.sleep(0.005)
        assert stress_started.exists(), f"iter {it} never entered command guard"
        time.sleep(0.05)
        if proc_it.poll() is None:
            proc_it.send_signal(sig)
        out_it, err_it = proc_it.communicate(timeout=5.0)
        assert b"Traceback" not in out_it and b"Traceback" not in err_it
        assert list((s_it.root / "tmp").iterdir()) == [], f"iter {it} left tmp entries"
        assert s_it.lint() == [], f"iter {it} failed lint"

        objs_it = [json.loads(line) for line in out_it.decode("utf-8").splitlines() if line.strip()]
        interrupt_diags = [
            o for o in objs_it if o.get("kind") == "diag" and o.get("tag") == "reef.interrupted"
        ]
        assert proc_it.returncode == expected_exit
        assert len(interrupt_diags) == 1

        if mode == "run":
            printed_pairs = collections.Counter(
                (o["goal"], o["record"]) for o in objs_it if o.get("kind") == "run"
            )
            stored_pairs = collections.Counter(
                (g, r.sha) for g in goals_it for r in s_it.get_records(g)
            )
            assert printed_pairs == stored_pairs
        else:
            printed_derivs = collections.Counter(
                o["derivation"] for o in objs_it if o.get("kind") == "split"
            )
            stored_derivs = collections.Counter(d.sha for d in s_it.get_derivations(goals_it[0]))
            assert printed_derivs == stored_derivs


def test_run_printed_output_equals_stored_record_on_record_and_skip(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    bin_dir = tmp_path / "bin_stored"
    bin_dir.mkdir()
    _make_sea_vc_script(
        bin_dir,
        """
sys.stdin.read()
print(json.dumps({"kind": "assume", "name": "mem-model"}))
print(json.dumps({"kind": "result", "value": "unsat"}))
""",
        version="sea-vc 0.12.0",
    )
    monkeypatch.setenv("SEA_BIN", str(bin_dir))
    s = Store.init(tmp_path / "run_stored_cmp")
    gf = tmp_path / "g.mlir"
    gf.write_bytes(b"module @g {}\n")
    goal_sha = s.add_file(gf, name="g").goal

    for expected_skipped in (False, True):
        code, out, _err = _run_cli(
            ["run", str(s.root), "g", "--producer=sea-vc", "--format=jsonl", "--", "--lower"]
        )
        assert code == 0
        run_obj = next(
            json.loads(line) for line in out.splitlines() if json.loads(line)["kind"] == "run"
        )
        stored = s.show(run_obj["record"]).data
        assert stored is not None
        assert run_obj["skipped"] is expected_skipped
        assert run_obj["goal"] == stored["goal"] == goal_sha
        assert run_obj["reading"] == stored["reading"]
        assert run_obj["reason"] == stored["reason"]
        assert run_obj["under"] == stored["under"]
        assert run_obj["wall_ms"] == stored["wall_ms"]
        assert run_obj["producer"] == stored["producer"]["name"]
        assert run_obj["tool"] == stored["producer"]["tool"]
        assert run_obj["argv"] == stored["producer"]["argv"]

    gf_txt = tmp_path / "g_txt.mlir"
    gf_txt.write_bytes(b"module @g_txt {}\n")
    s.add_file(gf_txt, name="g_txt")
    for expected_status in ("recorded", "skipped"):
        c_txt, o_txt, _err_txt = _run_cli(
            ["run", str(s.root), "g_txt", "--producer=sea-vc", "--", "--lower"]
        )
        assert c_txt == 0
        assert f"status={expected_status}" in o_txt


def test_signal_during_emit_finishes_on_first_aborts_on_second(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import os
    import signal

    bin_dir = tmp_path / "bin_emit_sig"
    bin_dir.mkdir()
    _make_sea_vc_script(
        bin_dir,
        'sys.stdin.read()\nprint(json.dumps({"kind": "result", "value": "unsat"}))',
        version="sea-vc 0.12.0",
    )
    monkeypatch.setenv("SEA_BIN", str(bin_dir))

    # 1. Single SIGINT during emit lets all committed lines print,
    # emits reef.interrupted, and exits 130.
    s1 = Store.init(tmp_path / "emit_sig1")
    goals1 = [s1.put_bytes(f"module @e1_{i} {{}}\n".encode()) for i in range(2)]

    class _SignalingStdout(io.StringIO):
        def __init__(self, sig_counts: list[int]) -> None:
            super().__init__()
            self._sig_counts = sig_counts
            self._lines_written = 0

        def write(self, text: str) -> int:
            n = super().write(text)
            if "\n" in text:
                self._lines_written += text.count("\n")
                while self._sig_counts and self._lines_written >= self._sig_counts[0]:
                    self._sig_counts.pop(0)
                    os.kill(os.getpid(), signal.SIGINT)
            return n

    out1 = _SignalingStdout([1])
    err1 = io.StringIO()
    code1 = cli_main(
        ["run", str(s1.root), *goals1, "--producer=sea-vc", "--format=jsonl"],
        stdout=out1,
        stderr=err1,
    )
    assert code1 == 130
    objs1 = [json.loads(line) for line in out1.getvalue().splitlines() if line.strip()]
    assert [o["goal"] for o in objs1 if o["kind"] == "run"] == goals1
    assert any(o["kind"] == "diag" and o.get("tag") == "reef.interrupted" for o in objs1)

    # 2. Second SIGINT during emit raises AbortEmitError, aborts remaining output, writes tag.
    s2 = Store.init(tmp_path / "emit_sig2")
    goals2 = [s2.put_bytes(f"module @e2_{i} {{}}\n".encode()) for i in range(3)]
    out2 = _SignalingStdout([1, 2])
    err2 = io.StringIO()
    code2 = cli_main(
        ["run", str(s2.root), *goals2, "--producer=sea-vc", "--format=text"],
        stdout=out2,
        stderr=err2,
    )
    assert code2 == 130
    assert len(out2.getvalue().splitlines()) < 3
    assert "[reef.interrupted]" in err2.getvalue()
