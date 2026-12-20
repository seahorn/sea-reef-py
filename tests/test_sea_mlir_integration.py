"""Real sea-mlir integration tests (skipped unless sea-vc and sea-run are found)."""

from __future__ import annotations

import io
import json
from pathlib import Path

import pytest

from sea_reef.cli import main as cli_main
from sea_reef.errors import ReefError
from sea_reef.producers import find_tool_binary
from sea_reef.store import Store


def _has_sea_tools() -> bool:
    for tool_name in ("sea-vc", "sea-run"):
        try:
            find_tool_binary(tool_name)
        except ReefError:
            return False
    return True


pytestmark = pytest.mark.skipif(
    not _has_sea_tools(),
    reason="requires sea-vc and sea-run via SEA_BIN or PATH",
)

_VALID_MLIR = """\
module {
  sea.program @valid {
    %x = sea.nondet "nondet_i8" [0] : i8
    %c0 = sea.const 0 : i8
    %ok = sea.icmp uge, %x, %c0 : i8
    sea.assert %ok
    sea.halt
  }
}
"""

_FAILING_MLIR = """\
module {
  sea.program @failing {
    %x = sea.nondet "nondet_i8" [0] : i8
    %c10 = sea.const 10 : i8
    %ok = sea.icmp ult, %x, %c10 : i8
    sea.assert %ok
    sea.halt
  }
}
"""

_BLOCKED_MLIR = """\
module {
  sea.program @blocked {
    %x = sea.nondet "nondet_i8" [0] : i8
    %c0 = sea.const 0 : i8
    %false = sea.icmp ne, %c0, %c0 : i8
    %true = sea.icmp eq, %c0, %c0 : i8
    sea.assume %false
    sea.assert %true
    sea.halt
  }
}
"""

_LEMMA_FAIL_MLIR = """\
module {
  sea.lemma @bad_gt requires {
    ^bb0(%a: i8):
      %t = sea.const 1 : i1
      sea.yield %t : i1
  } body {
    ^bb0(%a: i8):
      sea.lemma.end
  } ensures {
    ^bb0(%a: i8):
      %c10 = sea.const 10 : i8
      %ok = sea.icmp ult, %a, %c10 : i8
      sea.yield %ok : i1
  }
  sea.program @lemma_fail {
    %x = sea.nondet "nondet_i8" [0] : i8
    sea.apply @bad_gt(%x : i8)
    %t = sea.const 1 : i1
    sea.assert %t
    sea.halt
  }
}
"""


_LOOP_MLIR = """\
module {
  sea.program @loop_under {
    %x = sea.nondet "x" [0] : i8
    sea.br ^hdr(%x : i8)
  ^hdr(%i: i8):
    %c5 = sea.const 5 : i8
    %cond = sea.icmp ult, %i, %c5 : i8
    sea.cond_br %cond, ^body, ^exit
  ^body:
    %c1 = sea.const 1 : i8
    %next = sea.add %i, %c1 : i8
    sea.br ^hdr(%next : i8)
  ^exit:
    %ok = sea.icmp uge, %i, %c5 : i8
    sea.assert %ok
    sea.halt
  }
}
"""


def _run_cli(argv: list[str]) -> tuple[int, str, str]:
    out = io.StringIO()
    err = io.StringIO()
    code = cli_main(argv, stdout=out, stderr=err)
    return code, out.getvalue(), err.getvalue()


def test_sea_mlir_integration_end_to_end(tmp_path: Path) -> None:
    store_dir = tmp_path / "reef"
    code, _, err = _run_cli(["init", str(store_dir)])
    assert code == 0 and err == ""

    valid_path = tmp_path / "valid.mlir"
    valid_path.write_text(_VALID_MLIR, encoding="utf-8")
    failing_path = tmp_path / "failing.mlir"
    failing_path.write_text(_FAILING_MLIR, encoding="utf-8")
    blocked_path = tmp_path / "blocked.mlir"
    blocked_path.write_text(_BLOCKED_MLIR, encoding="utf-8")
    lemma_fail_path = tmp_path / "lemma_fail.mlir"
    lemma_fail_path.write_text(_LEMMA_FAIL_MLIR, encoding="utf-8")
    loop_path = tmp_path / "loop_under.mlir"
    loop_path.write_text(_LOOP_MLIR, encoding="utf-8")

    for path in (valid_path, failing_path, blocked_path, lemma_fail_path, loop_path):
        c, _, e = _run_cli(["add", str(store_dir), str(path)])
        assert c == 0 and e == ""

    # Capture raw bytes emitted by real sea-vc via subprocess.Popen spy.
    import subprocess as sp
    from typing import Any

    captured_vc_stdout: list[bytes] = []
    real_popen = sp.Popen

    class _TeePopen(sp.Popen[bytes]):
        def communicate(
            self, input: bytes | None = None, timeout: float | None = None
        ) -> tuple[bytes, bytes]:
            out_b, err_b = super().communicate(input=input, timeout=timeout)
            captured_vc_stdout.append(out_b)
            return out_b, err_b

    def spy_popen(args: Any, **kwargs: Any) -> sp.Popen[bytes]:
        if isinstance(args, list) and args and args[0] == "sea-vc" and "--format=jsonl" in args:
            return _TeePopen(args, **kwargs)
        return real_popen(args, **kwargs)

    # 1. Valid program: sea-vc claim-holds -> eval claim-holds (exit 0)
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(sp, "Popen", spy_popen)
        code, out, err = _run_cli(
            ["run", str(store_dir), "valid", "--producer=sea-vc", "--format=jsonl", "--", "--lower"]
        )
    assert code == 0 and err == ""
    run_rec = json.loads(out.strip())
    assert run_rec["kind"] == "run"
    assert run_rec["reading"] == "claim-holds"
    assert run_rec["skipped"] is False

    store = Store.open(store_dir)
    valid_rec = store.show(run_rec["record"]).data
    assert valid_rec is not None
    assert valid_rec["details"]["status"] == "unsat"
    assert valid_rec["details"]["exit"] == 0
    assert valid_rec["under"] == []
    assert "stdout" in valid_rec["outputs"] and "stderr" in valid_rec["outputs"]
    assert store.object_path(valid_rec["outputs"]["stdout"]).is_file()
    assert store.object_path(valid_rec["outputs"]["stderr"]).is_file()
    assert len(captured_vc_stdout) == 1
    assert store.read_object_bytes(valid_rec["outputs"]["stdout"]) == captured_vc_stdout[0]

    # Run with an unknown option to trigger real ELF sea-vc stderr echoing bare argv[0].
    code_bogus, out_bogus, err_bogus = _run_cli(
        [
            "run",
            str(store_dir),
            "valid",
            "--producer=sea-vc",
            "--format=jsonl",
            "--",
            "--lower",
            "--bogus-option-xyz",
        ]
    )
    assert code_bogus == 0 and err_bogus == ""
    bogus_rec = json.loads(out_bogus.strip())
    assert bogus_rec["reading"] == "none"
    bogus_show = store.show(bogus_rec["record"]).data
    assert bogus_show is not None
    assert bogus_show["details"]["exit"] != 0
    bogus_stdout = store.read_object_bytes(bogus_show["outputs"]["stdout"])
    bogus_stderr = store.read_object_bytes(bogus_show["outputs"]["stderr"])
    assert b"sea-vc" in (bogus_stdout + bogus_stderr)

    # Run loop program with --unroll=1 and assert non-empty under == ["unroll-bound"].
    code_unroll, out_unroll, err_unroll = _run_cli(
        [
            "run",
            str(store_dir),
            "loop_under",
            "--producer=sea-vc",
            "--format=jsonl",
            "--",
            "--lower",
            "--unroll=1",
        ]
    )
    assert code_unroll == 0 and err_unroll == ""
    unroll_rec = json.loads(out_unroll.strip())
    assert unroll_rec["reading"] == "claim-holds"
    unroll_show = store.show(unroll_rec["record"]).data
    assert unroll_show is not None
    assert unroll_show["details"]["status"] == "unsat"
    assert unroll_show["details"]["exit"] == 0
    assert unroll_show["under"] == ["unroll-bound"]

    # Check eval on loop_under -> claim-holds-under (exit 2)
    eval_u_code, eval_u_out, eval_u_err = _run_cli(["eval", str(store_dir), "loop_under"])
    assert eval_u_code == 2 and eval_u_err == ""
    assert "status=claim-holds-under" in eval_u_out

    eval_code, eval_out, eval_err = _run_cli(["eval", str(store_dir), "valid"])
    assert eval_code == 0 and eval_err == ""
    assert "status=claim-holds" in eval_out

    # Second identical run skips with reef.run-skipped
    code, out, err = _run_cli(
        ["run", str(store_dir), "valid", "--producer=sea-vc", "--format=jsonl", "--", "--lower"]
    )
    assert code == 0 and err == ""
    lines = [json.loads(line) for line in out.strip().splitlines()]
    assert any(obj["kind"] == "diag" and obj["tag"] == "reef.run-skipped" for obj in lines)
    skipped_run = next(obj for obj in lines if obj["kind"] == "run")
    assert skipped_run["skipped"] is True

    # Non-property option: sea-vc --reach exits 0 with result=none ->
    # reading=none, reason=no-verdict.
    code, out, err = _run_cli(
        [
            "run",
            str(store_dir),
            "valid",
            "--producer=sea-vc",
            "--format=jsonl",
            "--",
            "--lower",
            "--reach",
        ]
    )
    assert code == 0 and err == ""
    other_rec = json.loads(out.strip())
    assert other_rec["reading"] == "none"
    assert other_rec["reason"] == "no-verdict"

    # Fuzz valid program -> reading=evidence
    code, out, err = _run_cli(
        [
            "run",
            str(store_dir),
            "valid",
            "--producer=sea-run-fuzz",
            "--format=jsonl",
            "--",
            "--fuzz=50",
            "--seed=1",
        ]
    )
    assert code == 0 and err == ""
    ev_rec = json.loads(out.strip())
    assert ev_rec["reading"] == "evidence"
    ev_show = store.show(ev_rec["record"]).data
    assert ev_show is not None and ev_show["details"]["exit"] == 0

    # 2. Failing program: sea-vc claim-fails -> eval claim-fails (exit 4)
    code, out, err = _run_cli(
        ["run", str(store_dir), "failing", "--producer=sea-vc", "--format=jsonl", "--", "--lower"]
    )
    assert code == 0 and err == ""
    vc_fail = json.loads(out.strip())
    assert vc_fail["reading"] == "claim-fails"

    eval_code, eval_out, eval_err = _run_cli(["eval", str(store_dir), "failing"])
    assert eval_code == 4 and eval_err == ""
    assert "status=claim-fails" in eval_out

    # Without an allowlist, --range-fold=check follows sea-vc's own unsat output
    # and preserves the argv as a fact on the record.
    code, out, err = _run_cli(
        [
            "run",
            str(store_dir),
            "failing",
            "--producer=sea-vc",
            "--format=jsonl",
            "--",
            "--lower",
            "--range-fold=check",
        ]
    )
    assert code == 0 and err == ""
    fold_check = json.loads(out.strip())
    assert fold_check["reading"] == "claim-holds"
    assert "--range-fold=check" in fold_check["argv"]

    # Fuzz failing program -> reading=claim-fails from stdout alone (no scratch file stored), exit 4
    code, out, err = _run_cli(
        [
            "run",
            str(store_dir),
            "failing",
            "--producer=sea-run-fuzz",
            "--format=jsonl",
            "--",
            "--fuzz=500",
            "--seed=1",
        ]
    )
    assert code == 0 and err == ""
    fuzz_fail = json.loads(out.strip())
    assert fuzz_fail["reading"] == "claim-fails"

    store = Store.open(store_dir)
    fail_rec = store.show(fuzz_fail["record"]).data
    assert fail_rec is not None
    assert "failing_input" not in fail_rec["outputs"]
    assert fail_rec["details"]["failure_trial"] >= 1
    assert "stdout" in fail_rec["outputs"]

    # failing now has both claim-holds (from --range-fold=check) and
    # claim-fails -> conflict (exit 5).
    eval_code, _, _ = _run_cli(["eval", str(store_dir), "failing"])
    assert eval_code == 5

    # 3. Always-blocked program: sea-run-fuzz -> none / no-run-reached-the-end
    code, out, err = _run_cli(
        [
            "run",
            str(store_dir),
            "blocked",
            "--producer=sea-run-fuzz",
            "--format=jsonl",
            "--",
            "--fuzz=20",
            "--seed=1",
        ]
    )
    assert code == 0 and err == ""
    blocked_rec = json.loads(out.strip())
    assert blocked_rec["reading"] == "none"
    assert blocked_rec["reason"] == "no-run-reached-the-end"

    # 4. Violated lemma: sea-run-fuzz -> reading=claim-fails from stdout alone, eval exit 4
    code, out, err = _run_cli(
        [
            "run",
            str(store_dir),
            "lemma_fail",
            "--producer=sea-run-fuzz",
            "--format=jsonl",
            "--",
            "--fuzz=100",
            "--seed=1",
        ]
    )
    assert code == 0 and err == ""
    lemma_rec = json.loads(out.strip())
    assert lemma_rec["reading"] == "claim-fails"

    lemma_show = store.show(lemma_rec["record"])
    assert lemma_show.data is not None
    assert "failing_input" not in lemma_show.data["outputs"]
    assert lemma_show.data["details"]["failure_kind"] == "lemma-violated"

    eval_code, _, _ = _run_cli(["eval", str(store_dir), "lemma_fail"])
    assert eval_code == 4

    # 5. Scan every stored object under objects/ for zero leaks of SEA_BIN or store/scratch path.
    vc_dir = str(find_tool_binary("sea-vc").parent).encode("utf-8")
    run_dir = str(find_tool_binary("sea-run").parent).encode("utf-8")
    store_bytes = str(store_dir).encode("utf-8")
    for obj_file in (store_dir / "objects").rglob("*"):
        if obj_file.is_file():
            raw = obj_file.read_bytes()
            assert vc_dir not in raw
            assert run_dir not in raw
            assert store_bytes not in raw

    # 6. Lint the integration store -> clean (exit 0)
    lint_code, lint_out, lint_err = _run_cli(["lint", str(store_dir)])
    assert lint_code == 0
    assert lint_err == ""
    assert lint_out.strip() == "lint: ok"


def test_worked_lemma_workflow_real_sea_mlir(tmp_path: Path) -> None:
    examples_dir = Path(__file__).resolve().parent.parent / "examples" / "lemma-workflow"
    div_mono_mlir = examples_dir / "div-mono.mlir"
    main_mlir = examples_dir / "main.mlir"
    lemma_mlir = examples_dir / "lemma-div-mono.mlir"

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
    deriv_sha = next(
        line.split(": ", 1)[1] for line in out.splitlines() if line.startswith("derivation: ")
    )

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
            "--format=jsonl",
            "--",
            "--lower",
            "--solver=bitwuzla",
        ]
    )
    assert code == 0 and err == ""
    assert json.loads(out.strip())["reading"] == "claim-holds"

    code, out, err = _run_cli(
        [
            "run",
            str(store_dir),
            main_sha,
            "--producer=sea-vc",
            "--format=jsonl",
            "--",
            "--lower",
            "--solver=z3",
        ]
    )
    assert code == 0 and err == ""
    assert json.loads(out.strip())["reading"] == "claim-holds"

    code, out, err = _run_cli(
        [
            "run",
            str(store_dir),
            main_sha,
            "--producer=sea-run-fuzz",
            "--format=jsonl",
            "--",
            "--fuzz=500",
            "--seed=1",
        ]
    )
    assert code == 0 and err == ""
    assert json.loads(out.strip())["reading"] == "evidence"

    lint_code, lint_out, lint_err = _run_cli(["lint", str(store_dir)])
    assert lint_code == 0 and lint_err == "" and lint_out.strip() == "lint: ok"

    export_code, export_out, export_err = _run_cli(["export", str(store_dir), "div-mono"])
    assert export_code == 0 and export_err == ""
    exported = [json.loads(line) for line in export_out.strip().splitlines()]
    artifacts = [obj for obj in exported if obj["kind"] == "artifact"]
    assert artifacts
    for art in artifacts:
        sha = art["sha256"]
        assert art["path"] == f"objects/{sha[:2]}/{sha[2:]}"

    eval_code, eval_out, eval_err = _run_cli(["eval", str(store_dir), "div-mono"])
    assert eval_code == 0 and eval_err == ""
    assert "eval: best-effort" in eval_out
    assert "status: claim-holds eval=best-effort" in eval_out
    assert "rests-on:" in eval_out
    assert "sea-vc" in eval_out
    assert f"hand-declared=[lemma-split@{deriv_sha[:8]}]" in eval_out


def _has_sea_split_lemmas() -> bool:
    import subprocess as sp

    try:
        opt = find_tool_binary("sea-opt")
    except ReefError:
        return False
    res = sp.run([str(opt), "--help"], capture_output=True, text=True, check=False)
    return "--sea-split-lemmas" in res.stdout


_FP_LEMMA_MLIR = """\
module attributes {sea.fp_env = {denormal = "ieee", fp_to_int = "saturate", nan = "canonical"}} {
  sea.lemma @fp_id engine "bitwuzla" requires {
    ^bb0(%x: f32):
      %t = sea.const 1 : i1
      sea.yield %t : i1
  } body {
    ^bb0(%x: f32):
      sea.lemma.end
  } ensures {
    ^bb0(%x: f32):
      %z = sea.fp.add to_nearest_even %x, %x : f32
      %ok = sea.fp.cmp ueq, %z, %z : f32
      sea.yield %ok : i1
  }
  sea.program @main {
    %x = sea.nondet "x" [0] : f32
    sea.apply @fp_id(%x : f32)
    %t = sea.const 1 : i1
    sea.assert %t
    sea.halt
  }
}
"""


@pytest.mark.skipif(
    not _has_sea_split_lemmas(),
    reason="requires sea-opt with --sea-split-lemmas (sea-mlir >= 0.12.0)",
)
def test_sea_mlir_v012_split_lemmas_fp_and_engine_end_to_end(tmp_path: Path) -> None:
    import subprocess as sp

    store_dir = tmp_path / "v012_reef"
    assert _run_cli(["init", str(store_dir)])[0] == 0

    src = tmp_path / "fp_lemma.mlir"
    src.write_text(_FP_LEMMA_MLIR, encoding="utf-8")
    code, _, err = _run_cli(["add", str(store_dir), str(src), "--name=fp-mod"])
    assert code == 0 and err == ""

    c_sp, o_sp, e_sp = _run_cli(
        ["split", str(store_dir), "fp-mod", "--producer=sea-split-lemmas", "--format=jsonl"]
    )
    assert c_sp == 0 and e_sp == ""
    sp_objs = [json.loads(line) for line in o_sp.splitlines()]
    split_rec = next(o for o in sp_objs if o["kind"] == "split")
    assert split_rec["relation"] == "lemma-split"
    assert split_rec["support"] == "exact"
    assert split_rec["producer"]["name"] == "sea-split-lemmas"
    assert split_rec["producer"]["tool"]["name"] == "sea-opt"
    assert split_rec["skipped"] is False
    assert split_rec["created"] is True
    sub_objs = [o for o in sp_objs if o["kind"] == "split.subgoal"]
    assert [s["role"] for s in sub_objs] == ["main", "lemma.fp_id"]
    assert sub_objs[0]["fields"]["rests_on"] == ["lemma.fp_id"]
    assert sub_objs[1]["fields"]["engine"] == "bitwuzla"

    # Stored derivation has manifest output, all recorded calls match direct re-runs byte-for-byte,
    # and /dev/null in list argv does not trigger scan_paths().
    store = Store.open(store_dir)
    deriv_show = store.show(split_rec["derivation"])
    assert deriv_show.data is not None
    manifest_sha = deriv_show.data["outputs"]["manifest"]
    manifest_obj = json.loads(store.read_object_bytes(manifest_sha).decode("utf-8"))
    assert manifest_obj["format"] == "sea-split-lemmas" and manifest_obj["version"] == 1
    calls = deriv_show.data["calls"]
    assert len(calls) == 3
    sea_opt_bin = find_tool_binary("sea-opt")
    goal_bytes = _FP_LEMMA_MLIR.encode("utf-8")
    for call in calls:
        direct = sp.run(
            [str(sea_opt_bin), *call["argv"][1:]],
            input=goal_bytes,
            capture_output=True,
            check=False,
        )
        assert direct.returncode == call["exit"]
        assert direct.stdout == store.read_object_bytes(call["stdout"])
        assert direct.stderr == store.read_object_bytes(call["stderr"])
    assert store.scan_paths() == []

    # Passing -- --mlir-timing records timing stderr in objects/ and is not skipped as identical
    c_tm, o_tm, e_tm = _run_cli(
        [
            "split",
            str(store_dir),
            "fp-mod",
            "--producer=sea-split-lemmas",
            "--format=jsonl",
            "--",
            "--mlir-timing",
        ]
    )
    assert c_tm == 0 and e_tm == ""
    tm_rec = next(
        json.loads(line) for line in o_tm.splitlines() if json.loads(line)["kind"] == "split"
    )
    assert tm_rec["skipped"] is False and tm_rec["created"] is True
    tm_deriv = store.show(tm_rec["derivation"]).data
    assert tm_deriv is not None
    assert b"Execution time" in store.read_object_bytes(tm_deriv["calls"][0]["stderr"])

    # Repeat split (no options) is skipped cleanly
    c_skip, o_skip, e_skip = _run_cli(
        ["split", str(store_dir), "fp-mod", "--producer=sea-split-lemmas", "--format=jsonl"]
    )
    assert c_skip == 0 and e_skip == ""
    skip_objs = [json.loads(line) for line in o_skip.splitlines()]
    assert any(o.get("tag") == "reef.split-skipped" for o in skip_objs if o["kind"] == "diag")
    skip_rec = next(o for o in skip_objs if o["kind"] == "split")
    assert skip_rec["skipped"] is True and skip_rec["created"] is False

    main_sha = sub_objs[0]["goal"]
    lem_sha = sub_objs[1]["goal"]

    # Run lemma part under Bitwuzla (picks up fp-nan-bits ledger assumption) and main under z3
    c_lem, o_lem, _ = _run_cli(
        [
            "run",
            str(store_dir),
            lem_sha,
            "--producer=sea-vc",
            "--format=jsonl",
            "--",
            "--lower",
            "--solver=bitwuzla",
        ]
    )
    assert c_lem == 0
    lem_res = json.loads(o_lem.strip())
    assert lem_res["reading"] == "claim-holds"
    assert "fp-nan-bits" in lem_res["under"]

    c_main, o_main, _ = _run_cli(
        [
            "run",
            str(store_dir),
            main_sha,
            "--producer=sea-vc",
            "--format=jsonl",
            "--",
            "--lower",
            "--solver=z3",
        ]
    )
    assert c_main == 0
    main_res = json.loads(o_main.strip())
    assert main_res["reading"] == "claim-holds"
    assert "lemma-obligations" in main_res["under"]

    c_fz, o_fz, _ = _run_cli(
        [
            "run",
            str(store_dir),
            lem_sha,
            "--producer=sea-run-fuzz",
            "--format=jsonl",
            "--",
            "--fuzz=50",
        ]
    )
    assert c_fz == 0
    assert json.loads(o_fz.strip())["reading"] == "evidence"

    # Evaluate and lint whole reef: tool-declared lemma-split -> hand-declared=[],
    # and under=[fp-nan-bits,lemma-obligations] -> claim-holds-under (exit 2)
    c_lint, o_lint, e_lint = _run_cli(["lint", str(store_dir)])
    assert c_lint == 0 and e_lint == "" and o_lint.strip() == "lint: ok"

    c_eval, o_eval, e_eval = _run_cli(["eval", str(store_dir), "fp-mod"])
    assert c_eval == 2 and e_eval == ""
    assert "status: claim-holds-under eval=best-effort" in o_eval
    assert "hand-declared=[]" in o_eval
    assert "lemma-obligations" in o_eval and "fp-nan-bits" in o_eval
