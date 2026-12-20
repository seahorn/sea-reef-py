"""Comprehensive tests for best-effort evaluation (`sea_reef.evaluator` and `eval` CLI)."""

from __future__ import annotations

import io
import json
from pathlib import Path

import pytest

from sea_reef.canonical import encode_canonical_json, sha256_bytes
from sea_reef.cli import main as cli_main
from sea_reef.evaluator import (
    EvalStatus,
    HandDeclaredDerivation,
    ManualRef,
    RestsOn,
    ToolRef,
    TrustedRef,
    evaluate_graph,
    evaluate_store,
)
from sea_reef.records import (
    make_derivation_record,
    make_manual_producer,
    make_record,
    make_tool_producer,
    make_trusted_producer,
)
from sea_reef.store import (
    GoalGraph,
    GoalGraphNode,
    Store,
    StoredRecord,
    SubgoalInput,
)

_TOOL_SHA_A = "a" * 64
_TOOL_SHA_B = "b" * 64
_TOOL_SHA_C = "c" * 64


def _run_cli(argv: list[str]) -> tuple[int, str, str]:
    out = io.StringIO()
    err = io.StringIO()
    code = cli_main(argv, stdout=out, stderr=err)
    return code, out.getvalue(), err.getvalue()


def _make_goal(store: Store, tmp_path: Path, name: str, content: bytes) -> str:
    path = tmp_path / f"{name}.mlir"
    path.write_bytes(content)
    return store.add_file(path, name=name).goal


def _tool_prod(
    name: str, tool_name: str, sha: str = _TOOL_SHA_A, version: str = "1.0"
) -> dict[str, object]:
    return make_tool_producer(name, [tool_name, "-"], tool_name, version, sha)


def _add_subgoal_file(tmp_path: Path, name: str, content: bytes) -> Path:
    p = tmp_path / f"{name}.mlir"
    p.write_bytes(content)
    return p


def test_record_readings_and_unknown_record(tmp_path: Path) -> None:
    store = Store.init(tmp_path / "reef")

    g_proof = _make_goal(store, tmp_path, "g_proof", b"module @proof {}\n")
    g_ref = _make_goal(store, tmp_path, "g_ref", b"module @ref {}\n")
    g_ev = _make_goal(store, tmp_path, "g_ev", b"module @ev {}\n")
    g_none = _make_goal(store, tmp_path, "g_none", b"module @none {}\n")
    g_unk = _make_goal(store, tmp_path, "g_unk", b"module @unk {}\n")

    store.add_record(
        g_proof,
        "claim-holds",
        _tool_prod("sea-vc", "sea-vc", _TOOL_SHA_A),
        under=["addr0-is-null"],
        start_ms=10,
    )
    store.add_record(
        g_ref,
        "claim-fails",
        _tool_prod("sea-run-fuzz", "sea-run", _TOOL_SHA_B),
        start_ms=20,
    )
    store.add_record(
        g_ev,
        "evidence",
        make_manual_producer("reviewer", "checked traces"),
        start_ms=30,
    )
    store.add_record(
        g_none,
        "none",
        make_trusted_producer("placeholder"),
        reason="timeout",
        start_ms=40,
    )

    unknown_bytes = (
        json.dumps(
            {"kind": "record", "version": 99, "goal": g_unk},
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        + b"\n"
    )
    unk_sha = store.put_bytes(unknown_bytes)
    store.put_marker(store.root / "records" / g_unk / unk_sha)

    assert evaluate_store(store, "g_proof").roots[0].status == "claim-holds-under"
    assert evaluate_store(store, "g_proof").exit_code == 2

    assert evaluate_store(store, "g_ref").roots[0].status == "claim-fails"
    assert evaluate_store(store, "g_ref").exit_code == 4

    assert evaluate_store(store, "g_ev").roots[0].status == "evidence"
    assert evaluate_store(store, "g_ev").exit_code == 3

    none_res = evaluate_store(store, "g_none")
    assert none_res.roots[0].status == "open"
    assert none_res.roots[0].rests_on == RestsOn.empty()
    assert none_res.exit_code == 3

    unk_res = evaluate_store(store, "g_unk")
    assert unk_res.roots[0].status == "open"
    assert unk_res.roots[0].way_kind == "none"
    assert unk_res.exit_code == 3
    assert any(w.kind == "reef.unknown-record" for w in unk_res.warnings)


def test_proves_support_and_failing_subgoal_stays_open_and_visible(tmp_path: Path) -> None:
    store = Store.init(tmp_path / "reef")
    g_root = _make_goal(store, tmp_path, "inv_goal", b"module @inv {}\n")
    p0 = _add_subgoal_file(tmp_path, "init", b"module @init {}\n")
    p1 = _add_subgoal_file(tmp_path, "step", b"module @step {}\n")

    # All claim-holds -> claim-holds
    _, [s0, s1], _ = store.add_derivation(
        g_root,
        "invariant",
        "proves",
        _tool_prod("sea-opt", "sea-opt", _TOOL_SHA_A),
        [SubgoalInput("init", path=p0), SubgoalInput("step", path=p1)],
    )
    store.add_record(s0, "claim-holds", _tool_prod("sea-vc", "sea-vc", _TOOL_SHA_B), start_ms=1)
    store.add_record(s1, "claim-holds", _tool_prod("sea-vc", "sea-vc", _TOOL_SHA_B), start_ms=2)
    res_holds = evaluate_store(store, "inv_goal")
    assert res_holds.roots[0].status == "claim-holds"
    assert res_holds.exit_code == 0

    # Replace step with a separate store where step is evidence -> parent evidence
    store2 = Store.init(tmp_path / "reef2")
    g2 = _make_goal(store2, tmp_path, "inv2", b"module @inv2 {}\n")
    _, [s20, s21], _ = store2.add_derivation(
        g2,
        "invariant",
        "proves",
        _tool_prod("sea-opt", "sea-opt", _TOOL_SHA_A),
        [SubgoalInput("init", path=p0), SubgoalInput("step", path=p1)],
    )
    store2.add_record(s20, "claim-holds", _tool_prod("sea-vc", "sea-vc", _TOOL_SHA_B), start_ms=1)
    store2.add_record(s21, "evidence", make_manual_producer("u", "plausible"), start_ms=2)
    res_ev = evaluate_store(store2, "inv2")
    assert res_ev.roots[0].status == "evidence"
    assert res_ev.exit_code == 3

    # proves with a claim-fails subgoal -> parent stays open AND failing subgoal drives exit 4
    store3 = Store.init(tmp_path / "reef3")
    g3 = _make_goal(store3, tmp_path, "inv3", b"module @inv3 {}\n")
    _, [s30, s31], _ = store3.add_derivation(
        g3,
        "invariant",
        "proves",
        make_manual_producer("author", "candidate inv"),
        [SubgoalInput("init", path=p0), SubgoalInput("step", path=p1)],
    )
    store3.add_record(s30, "claim-holds", _tool_prod("sea-vc", "sea-vc", _TOOL_SHA_B), start_ms=1)
    store3.add_record(s31, "claim-fails", _tool_prod("sea-vc", "sea-vc", _TOOL_SHA_B), start_ms=2)
    res_open = evaluate_store(store3, "inv3")
    root = res_open.roots[0]
    assert root.status == "open"
    assert root.rests_on == RestsOn.empty()
    assert res_open.exit_code == 4
    assert [c.goal for c in root.children] == [s30, s31]
    assert [c.status for c in root.children] == ["claim-holds", "claim-fails"]

    code, out, err = _run_cli(["eval", str(store3.root), "inv3"])
    assert code == 4
    assert err == ""
    assert "inv3/init" in out
    assert "inv3/step" in out
    assert "status=claim-fails" in out
    assert "status: open" in out


def test_refutes_support_combinations_and_selective_rests_on(tmp_path: Path) -> None:
    p0 = _add_subgoal_file(tmp_path, "u0", b"module @u0 {}\n")
    p1 = _add_subgoal_file(tmp_path, "u1", b"module @u1 {}\n")
    p2 = _add_subgoal_file(tmp_path, "u2", b"module @u2 {}\n")

    # 1. All claim-holds -> evidence
    s_ev = Store.init(tmp_path / "r_ev")
    g_ev = _make_goal(s_ev, tmp_path, "unroll_ev", b"module @unroll_ev {}\n")
    _, [a0, a1], _ = s_ev.add_derivation(
        g_ev,
        "unroll",
        "refutes",
        _tool_prod("sea-opt", "sea-opt", _TOOL_SHA_A),
        [SubgoalInput("k0", path=p0), SubgoalInput("k1", path=p1)],
    )
    s_ev.add_record(a0, "claim-holds", _tool_prod("sea-vc", "sea-vc", _TOOL_SHA_B), start_ms=1)
    s_ev.add_record(a1, "claim-holds", _tool_prod("sea-vc", "sea-vc", _TOOL_SHA_B), start_ms=2)
    res_ev = evaluate_store(s_ev, "unroll_ev")
    assert res_ev.roots[0].status == "evidence"
    assert res_ev.exit_code == 3

    # 2. claim-holds + evidence (no claim-fails) -> open
    s_op = Store.init(tmp_path / "r_op")
    g_op = _make_goal(s_op, tmp_path, "unroll_op", b"module @unroll_op {}\n")
    _, [b0, b1], _ = s_op.add_derivation(
        g_op,
        "unroll",
        "refutes",
        _tool_prod("sea-opt", "sea-opt", _TOOL_SHA_A),
        [SubgoalInput("k0", path=p0), SubgoalInput("k1", path=p1)],
    )
    s_op.add_record(b0, "claim-holds", _tool_prod("sea-vc", "sea-vc", _TOOL_SHA_B), start_ms=1)
    s_op.add_record(b1, "evidence", make_manual_producer("u", "fuzz"), start_ms=2)
    res_op = evaluate_store(s_op, "unroll_op")
    assert res_op.roots[0].status == "open"
    assert res_op.exit_code == 3

    # 3. One claim-fails among claim-holds + open siblings -> claim-fails,
    # resting ONLY on derivation + failing subgoal
    s_ref = Store.init(tmp_path / "r_ref")
    g_ref = _make_goal(s_ref, tmp_path, "unroll_ref", b"module @unroll_ref {}\n")
    _, [c0, c1, _c2], _ = s_ref.add_derivation(
        g_ref,
        "unroll",
        "refutes",
        _tool_prod("sea-opt", "sea-opt", _TOOL_SHA_A),
        [
            SubgoalInput("k0", path=p0),
            SubgoalInput("k1", path=p1),
            SubgoalInput("k2", path=p2),
        ],
    )
    s_ref.add_record(
        c0,
        "claim-holds",
        _tool_prod("sea-vc-sibling", "sea-vc", _TOOL_SHA_B),
        under=["unrelated-assumption"],
        start_ms=1,
    )
    s_ref.add_record(
        c1,
        "claim-fails",
        _tool_prod("sea-run-fuzz", "sea-run", _TOOL_SHA_C),
        under=["cex-assumption"],
        start_ms=2,
    )
    # c2 left unrecorded (open)
    res_ref = evaluate_store(s_ref, "unroll_ref")
    root_ref = res_ref.roots[0]
    assert root_ref.status == "claim-fails"
    assert res_ref.exit_code == 4
    assert len(root_ref.children) == 3
    assert [c.status for c in root_ref.children] == ["claim-holds-under", "claim-fails", "open"]
    assert root_ref.rests_on.under == ("cex-assumption",)
    tool_shas = {t.sha256 for t in root_ref.rests_on.tools}
    assert tool_shas == {_TOOL_SHA_A, _TOOL_SHA_C}
    assert _TOOL_SHA_B not in tool_shas


def test_exact_and_context_supports_and_conflict_propagation(tmp_path: Path) -> None:
    p0 = _add_subgoal_file(tmp_path, "e0", b"module @e0 {}\n")
    p1 = _add_subgoal_file(tmp_path, "e1", b"module @e1 {}\n")

    # exact: all claim-holds -> claim-holds; claim-holds+evidence -> evidence;
    # claim-holds+open -> open; any claim-fails -> claim-fails
    exact_cases: list[tuple[str, str | None, EvalStatus, int]] = [
        ("claim-holds", "claim-holds", "claim-holds", 0),
        ("claim-holds", "evidence", "evidence", 3),
        ("claim-holds", None, "open", 3),
        ("claim-holds", "claim-fails", "claim-fails", 4),
    ]
    for case, (r0, r1, expected, expected_code) in enumerate(exact_cases):
        store = Store.init(tmp_path / f"exact_{case}")
        g = _make_goal(store, tmp_path, f"g_{case}", f"module @g{case} {{}}\n".encode())
        _, [s0, s1], _ = store.add_derivation(
            g,
            "assert-split",
            "exact",
            _tool_prod("sea-split", "sea-opt", _TOOL_SHA_A),
            [SubgoalInput("p0", path=p0), SubgoalInput("p1", path=p1)],
        )
        store.add_record(s0, r0, _tool_prod("sea-vc", "sea-vc", _TOOL_SHA_B), start_ms=1)
        if r1 is not None:
            store.add_record(s1, r1, _tool_prod("sea-vc", "sea-vc", _TOOL_SHA_B), start_ms=2)
        res = evaluate_store(store, f"g_{case}")
        assert res.roots[0].status == expected
        assert res.exit_code == expected_code

    # conflict propagation under proves, refutes, exact vs context
    for support, expected_status in (
        ("proves", "conflict"),
        ("refutes", "conflict"),
        ("exact", "conflict"),
        ("context", "open"),
    ):
        store = Store.init(tmp_path / f"conf_{support}")
        g = _make_goal(store, tmp_path, "gc", b"module @gc {}\n")
        _, [s0, s1], _ = store.add_derivation(
            g,
            "split",
            support,
            _tool_prod("sea-split", "sea-opt", _TOOL_SHA_A),
            [SubgoalInput("p0", path=p0), SubgoalInput("p1", path=p1)],
        )
        store.add_record(s0, "claim-holds", _tool_prod("sea-vc", "sea-vc", _TOOL_SHA_B), start_ms=1)
        # s1 has both claim-holds and claim-fails -> conflict
        store.add_record(s1, "claim-holds", _tool_prod("sea-vc", "sea-vc", _TOOL_SHA_B), start_ms=2)
        store.add_record(
            s1, "claim-fails", _tool_prod("sea-run", "sea-run", _TOOL_SHA_C), start_ms=3
        )
        res = evaluate_store(store, "gc")
        assert res.roots[0].status == expected_status

    # context capped at evidence when all claim-holds; open when claim-fails
    for r0, r1, expected in (
        ("claim-holds", "claim-holds", "evidence"),
        ("claim-holds", "evidence", "evidence"),
        ("claim-holds", None, "open"),
        ("claim-holds", "claim-fails", "open"),
    ):
        store = Store.init(tmp_path / f"ctx_{r0}_{r1}")
        g = _make_goal(store, tmp_path, "gctx", b"module @gctx {}\n")
        _, [s0, s1], _ = store.add_derivation(
            g,
            "argument",
            "context",
            make_manual_producer("analyst", "supporting context"),
            [SubgoalInput("p0", path=p0), SubgoalInput("p1", path=p1)],
        )
        store.add_record(s0, r0, _tool_prod("sea-vc", "sea-vc", _TOOL_SHA_B), start_ms=1)
        if r1 is not None:
            store.add_record(s1, r1, _tool_prod("sea-vc", "sea-vc", _TOOL_SHA_B), start_ms=2)
        assert evaluate_store(store, "gctx").roots[0].status == expected


def test_multi_way_combination_conflict_and_tie_breaking(tmp_path: Path) -> None:
    # 1. unconditional holds + fails -> conflict (exit 5), both ways shown
    s_conf = Store.init(tmp_path / "conf")
    g_conf = _make_goal(s_conf, tmp_path, "div-mono", b"module @div {}\n")
    s_conf.add_record(
        g_conf,
        "claim-holds",
        _tool_prod("sea-vc", "sea-vc", _TOOL_SHA_A),
        under=[],
        start_ms=10,
    )
    p0 = _add_subgoal_file(tmp_path, "part0", b"module @part0 {}\n")
    _, [sub0], _ = s_conf.add_derivation(
        g_conf,
        "unroll",
        "refutes",
        _tool_prod("sea-opt", "sea-opt", _TOOL_SHA_B),
        [SubgoalInput("u0", path=p0)],
    )
    s_conf.add_record(
        sub0, "claim-fails", _tool_prod("sea-run", "sea-run", _TOOL_SHA_C), start_ms=20
    )

    res_conf = evaluate_store(s_conf, "div-mono")
    root_conf = res_conf.roots[0]
    assert root_conf.status == "conflict"
    assert root_conf.way_kind == "conflict"
    assert res_conf.exit_code == 5
    assert [w.status for w in root_conf.conflict_ways] == ["claim-holds", "claim-fails"]

    code, out, err = _run_cli(["eval", str(s_conf.root), "div-mono"])
    assert code == 5
    assert err == ""
    assert "way=conflict" in out
    assert "status=claim-holds" in out
    assert "status=claim-fails" in out
    assert "div-mono/u0" in out

    code_j, out_j, err_j = _run_cli(["eval", str(s_conf.root), "div-mono", "--format=jsonl"])
    assert code_j == 5
    assert err_j == ""
    conf_objs = [json.loads(line) for line in out_j.strip().splitlines()]
    assert "".join(f"{o['text']}\n" for o in conf_objs) == out

    # 2. Tie-breaking on claim-holds: prefers fewer `under` names, then fewer manual/trusted
    s_tie = Store.init(tmp_path / "tie")
    g_tie = _make_goal(s_tie, tmp_path, "tie-goal", b"module @tie {}\n")
    s_tie.add_record(
        g_tie,
        "claim-holds",
        _tool_prod("sea-vc-noisy", "sea-vc", _TOOL_SHA_A),
        under=["a1", "a2"],
        start_ms=1,
    )
    s_tie.add_record(
        g_tie,
        "claim-holds",
        make_trusted_producer("trusted-proof"),
        under=[],
        start_ms=2,
    )
    clean_sha = s_tie.add_record(
        g_tie,
        "claim-holds",
        _tool_prod("sea-vc-clean", "sea-vc", _TOOL_SHA_B),
        under=[],
        start_ms=999,
        origin="run",
    )
    res_tie = evaluate_store(s_tie, "tie-goal")
    assert res_tie.roots[0].status == "claim-holds"
    assert res_tie.roots[0].record is not None
    assert res_tie.roots[0].record.sha == clean_sha
    assert res_tie.roots[0].rests_on.under == ()
    assert res_tie.roots[0].rests_on.trusted == ()

    # 3. Open tie-breaking: prefers derivation containing a claim-fails subgoal
    s_open = Store.init(tmp_path / "open_pref")
    g_open = _make_goal(s_open, tmp_path, "open-goal", b"module @open {}\n")
    pa = _add_subgoal_file(tmp_path, "pa", b"module @pa {}\n")
    pb = _add_subgoal_file(tmp_path, "pb", b"module @pb {}\n")
    _, [sa, _sb], _ = s_open.add_derivation(
        g_open,
        "attempt-holds-sub",
        "proves",
        _tool_prod("sea-opt", "sea-opt", _TOOL_SHA_A),
        [SubgoalInput("a", path=pa), SubgoalInput("b", path=pb)],
    )
    s_open.add_record(sa, "claim-holds", _tool_prod("sea-vc", "sea-vc", _TOOL_SHA_B), start_ms=1)

    pc = _add_subgoal_file(tmp_path, "pc", b"module @pc {}\n")
    d_ref, [sc], _ = s_open.add_derivation(
        g_open,
        "attempt-fails-sub",
        "proves",
        _tool_prod("sea-opt", "sea-opt", _TOOL_SHA_A),
        [SubgoalInput("bad", path=pc)],
    )
    s_open.add_record(sc, "claim-fails", _tool_prod("sea-vc", "sea-vc", _TOOL_SHA_B), start_ms=2)

    res_open = evaluate_store(s_open, "open-goal")
    assert res_open.roots[0].status == "open"
    assert res_open.roots[0].derivation is not None
    assert res_open.roots[0].derivation.sha == d_ref


def test_cycle_and_diamond_dag(tmp_path: Path) -> None:
    # Cycle: A -> B -> A
    s_cyc = Store.init(tmp_path / "cyc")
    ga = _make_goal(s_cyc, tmp_path, "ga", b"module @ga {}\n")
    pb = _add_subgoal_file(tmp_path, "gb", b"module @gb {}\n")
    _, [gb], _ = s_cyc.add_derivation(
        ga,
        "step",
        "proves",
        _tool_prod("sea-opt", "sea-opt", _TOOL_SHA_A),
        [SubgoalInput("b", path=pb)],
    )
    s_cyc.add_derivation(
        gb,
        "back",
        "proves",
        _tool_prod("sea-opt", "sea-opt", _TOOL_SHA_A),
        [SubgoalInput("a", goal_sha=ga)],
    )
    res_cyc = evaluate_store(s_cyc, "ga")
    assert res_cyc.roots[0].status == "open"
    assert res_cyc.roots[0].way_kind == "cycle"
    assert res_cyc.roots[0].children == ()
    assert res_cyc.exit_code == 3
    assert any(w.kind == "reef.cycle" for w in res_cyc.warnings)

    # Diamond DAG: R -> (left -> shared), (right -> shared), shared holds -> R holds without cycle
    s_dag = Store.init(tmp_path / "dag")
    gr = _make_goal(s_dag, tmp_path, "root", b"module @root {}\n")
    p_left = _add_subgoal_file(tmp_path, "left", b"module @left {}\n")
    p_right = _add_subgoal_file(tmp_path, "right", b"module @right {}\n")
    shared_sha = s_dag.put_bytes(b"module @shared {}\n")

    _, [g_left, g_right], _ = s_dag.add_derivation(
        gr,
        "top-split",
        "exact",
        _tool_prod("sea-opt", "sea-opt", _TOOL_SHA_A),
        [SubgoalInput("left", path=p_left), SubgoalInput("right", path=p_right)],
    )
    s_dag.add_derivation(
        g_left,
        "left-split",
        "proves",
        _tool_prod("sea-opt", "sea-opt", _TOOL_SHA_A),
        [SubgoalInput("shared", goal_sha=shared_sha)],
    )
    s_dag.add_derivation(
        g_right,
        "right-split",
        "proves",
        _tool_prod("sea-opt", "sea-opt", _TOOL_SHA_A),
        [SubgoalInput("shared", goal_sha=shared_sha)],
    )
    s_dag.add_record(
        shared_sha, "claim-holds", _tool_prod("sea-vc", "sea-vc", _TOOL_SHA_B), start_ms=1
    )

    res_dag = evaluate_store(s_dag, "root")
    assert res_dag.roots[0].status == "claim-holds"
    assert res_dag.exit_code == 0
    assert res_dag.warnings == ()

    code_dag, out_dag, err_dag = _run_cli(["eval", str(s_dag.root), "root"])
    assert code_dag == 0 and err_dag == ""
    assert f"way=shared:{shared_sha}" in out_dag
    assert "status: claim-holds eval=best-effort" in out_dag


def test_rests_on_manual_trusted_hand_declared_and_multi_goal_exit_codes(tmp_path: Path) -> None:
    store = Store.init(tmp_path / "reef")
    g1 = _make_goal(store, tmp_path, "g1", b"module @g1 {}\n")
    p0 = _add_subgoal_file(tmp_path, "p0", b"module @p0 {}\n")
    p1 = _add_subgoal_file(tmp_path, "p1", b"module @p1 {}\n")

    deriv_sha, [s0, s1], _ = store.add_derivation(
        g1,
        "lemma-split",
        "exact",
        make_manual_producer("reviewer", "manual split"),
        [SubgoalInput("main", path=p0), SubgoalInput("lemma", path=p1)],
    )
    store.add_record(
        s0,
        "claim-holds",
        _tool_prod("sea-vc", "sea-vc", _TOOL_SHA_A),
        under=["addr0-is-null", "inbounds"],
        start_ms=1,
        origin="run",
    )
    store.add_record(
        s1,
        "claim-holds",
        make_trusted_producer("known-axiom"),
        under=["addr0-is-null"],
        start_ms=2,
    )

    res1 = evaluate_store(store, "g1")
    assert res1.roots[0].status == "claim-holds-under"
    rests = res1.roots[0].rests_on
    assert rests.tools == (
        ToolRef(producer="sea-vc", name="sea-vc", version="1.0", sha256=_TOOL_SHA_A),
    )
    assert rests.under == ("addr0-is-null", "inbounds")
    assert rests.manual == (ManualRef(who="reviewer", note="manual split"),)
    assert rests.trusted == (TrustedRef(reason="known-axiom"),)
    assert rests.hand_declared == (
        HandDeclaredDerivation(
            sha=deriv_sha,
            relation="lemma-split",
            support="exact",
            producer_type="manual",
        ),
    )

    # Check JSONL output carries full sha256 and matches text via jq -r .text parity
    code_t, out_t, err_t = _run_cli(["eval", str(store.root), "g1"])
    code_j, out_j, err_j = _run_cli(["eval", str(store.root), "g1", "--format=jsonl"])
    assert code_t == code_j == 2
    assert err_t == err_j == ""

    text_lines = out_t.splitlines()
    assert text_lines[0] == "eval: best-effort"
    assert all("best-effort" in line for line in text_lines)
    status_line = next(line for line in text_lines if line.startswith("status: "))
    assert f"hand-declared=[lemma-split@{deriv_sha[:8]}]" in status_line
    assert f"sea-vc@{_TOOL_SHA_A[:12]}" in status_line

    jsonl_objs = [json.loads(line) for line in out_j.strip().splitlines()]
    assert jsonl_objs[0]["kind"] == "eval.header"
    assert jsonl_objs[-1]["kind"] == "eval.summary"
    status_obj = next(o for o in jsonl_objs if o["kind"] == "eval.status")
    assert status_obj["rests_on"]["tools"][0]["sha256"] == _TOOL_SHA_A
    assert status_obj["rests_on"]["hand_declared"][0]["sha256"] == deriv_sha
    assert "".join(f"{obj['text']}\n" for obj in jsonl_objs) == out_t

    # Multi-goal exit precedence: holds (0) < open/evidence (3) < fails (4) < conflict (5)
    _make_goal(store, tmp_path, "g2_open", b"module @g2 {}\n")
    assert _run_cli(["eval", str(store.root)])[0] == 3

    g3 = _make_goal(store, tmp_path, "g3_ref", b"module @g3 {}\n")
    store.add_record(g3, "claim-fails", _tool_prod("sea-run", "sea-run", _TOOL_SHA_B), start_ms=3)
    assert _run_cli(["eval", str(store.root)])[0] == 4

    g4 = _make_goal(store, tmp_path, "g4_conf", b"module @g4 {}\n")
    store.add_record(g4, "claim-holds", _tool_prod("sea-vc", "sea-vc", _TOOL_SHA_A), start_ms=4)
    store.add_record(g4, "claim-fails", _tool_prod("sea-run", "sea-run", _TOOL_SHA_B), start_ms=5)
    assert _run_cli(["eval", str(store.root)])[0] == 5


def test_empty_store_and_corrupt_store_and_agent_guide(tmp_path: Path) -> None:
    empty_store = Store.init(tmp_path / "empty")
    code, out, err = _run_cli(["eval", str(empty_store.root)])
    assert code == 3
    assert err == ""
    assert all("best-effort" in line for line in out.splitlines())
    assert "reason=no-goals" in out

    code_j, out_j, err_j = _run_cli(["eval", str(empty_store.root), "--format=jsonl"])
    assert code_j == 3
    assert err_j == ""
    objs = [json.loads(line) for line in out_j.strip().splitlines()]
    assert "".join(f"{o['text']}\n" for o in objs) == out

    # Corrupt store object fails exit 1 with reef.hash-mismatch (never silent)
    bad_store = Store.init(tmp_path / "bad")
    g = _make_goal(bad_store, tmp_path, "corrupt", b"module @corrupt {}\n")
    obj_path = bad_store.object_path(g)
    obj_path.write_bytes(b"tampered\n")

    code_b, out_b, err_b = _run_cli(["eval", str(bad_store.root)])
    assert code_b == 1
    assert out_b == ""
    assert "[reef.hash-mismatch]" in err_b

    # Agent guides for eval
    code_a1, out_a1, err_a1 = _run_cli(["eval", "--agent"])
    code_a2, out_a2, err_a2 = _run_cli(["--agent=eval"])
    assert code_a1 == code_a2 == 0
    assert err_a1 == err_a2 == ""
    assert "TOPIC: eval" in out_a1
    assert out_a1 == out_a2
    assert "best-effort" in out_a1
    assert "rests-on:" in out_a1

    # Also verify make_derivation_record helper compatibility check (sanity)
    d = make_derivation_record(
        g,
        "split",
        "context",
        make_trusted_producer("note"),
        [{"role": "r", "goal": g, "fields": {}}],
    )
    assert d["support"] == "context"


def test_uniform_tie_breaking_claim_fails_and_evidence(tmp_path: Path) -> None:
    store = Store.init(tmp_path / "tie_uniform")
    g_ref = _make_goal(store, tmp_path, "g_ref", b"module @ref {}\n")
    g_ev = _make_goal(store, tmp_path, "g_ev", b"module @ev {}\n")

    # Earlier manual refutation and earlier under=["x"] tool refutation vs later clean tool
    store.add_record(
        g_ref,
        "claim-fails",
        make_manual_producer("analyst", "manual cex"),
        under=[],
        start_ms=1,
    )
    store.add_record(
        g_ref,
        "claim-fails",
        _tool_prod("sea-run-under", "sea-run", _TOOL_SHA_A),
        under=["x"],
        start_ms=2,
    )
    clean_ref_sha = store.add_record(
        g_ref,
        "claim-fails",
        _tool_prod("sea-run-clean", "sea-run", _TOOL_SHA_B),
        under=[],
        start_ms=999,
        origin="run",
    )

    res_ref = evaluate_store(store, "g_ref")
    assert res_ref.roots[0].status == "claim-fails"
    assert res_ref.roots[0].record is not None
    assert res_ref.roots[0].record.sha == clean_ref_sha
    assert res_ref.roots[0].rests_on.under == ()
    assert res_ref.roots[0].rests_on.manual == ()

    # Earlier under=["x"] evidence and earlier trusted evidence vs later clean tool evidence
    store.add_record(
        g_ev,
        "evidence",
        _tool_prod("sea-fuzz-under", "sea-run", _TOOL_SHA_A),
        under=["x"],
        start_ms=1,
    )
    store.add_record(
        g_ev,
        "evidence",
        make_trusted_producer("manual review"),
        under=[],
        start_ms=2,
    )
    clean_ev_sha = store.add_record(
        g_ev,
        "evidence",
        _tool_prod("sea-fuzz-clean", "sea-run", _TOOL_SHA_B),
        under=[],
        start_ms=999,
        origin="run",
    )

    res_ev = evaluate_store(store, "g_ev")
    assert res_ev.roots[0].status == "evidence"
    assert res_ev.roots[0].record is not None
    assert res_ev.roots[0].record.sha == clean_ev_sha
    assert res_ev.roots[0].rests_on.under == ()
    assert res_ev.roots[0].rests_on.trusted == ()


def test_multi_root_cli_and_reason_and_newlines_and_unknown_guard(tmp_path: Path) -> None:
    store = Store.init(tmp_path / "multi")
    g_a = _make_goal(store, tmp_path, "alpha", b"module @alpha {}\n")
    g_b = _make_goal(store, tmp_path, "beta", b"module @beta {}\n")
    g_c = _make_goal(store, tmp_path, "gamma", b"module @gamma {}\n")

    # alpha: reading="none" with embedded newline in reason
    store.add_record(
        g_a,
        "none",
        make_manual_producer("analyst", "note"),
        reason="line1\nline2",
        start_ms=1,
    )
    # beta: proof resting on trusted producer with embedded newline in reason
    store.add_record(
        g_b,
        "claim-holds",
        make_trusted_producer("axiom1\naxiom2"),
        start_ms=2,
    )
    # gamma: v1 records with unknown reading & unknown support alongside valid eval
    unk_rec_raw = encode_canonical_json(
        {
            "kind": "record",
            "version": 1,
            "goal": g_c,
            "reading": "future-reading",
            "under": [],
            "reason": None,
            "producer": make_trusted_producer("future"),
            "details": {},
            "outputs": {},
            "host": "unlabeled",
            "start_ms": 3,
            "wall_ms": 0,
        }
    )
    unk_rec_sha = store.put_bytes(unk_rec_raw)
    store.put_marker(store.root / "records" / g_c / unk_rec_sha)

    unk_deriv_raw = encode_canonical_json(
        {
            "kind": "derivation",
            "version": 1,
            "goal": g_c,
            "relation": "future-rel",
            "support": "future-support",
            "notes": None,
            "producer": make_trusted_producer("future"),
            "subgoals": [{"role": "s0", "goal": g_b, "fields": {}}],
            "outputs": {},
        }
    )
    unk_deriv_sha = store.put_bytes(unk_deriv_raw)
    store.put_marker(store.root / "derivations" / g_c / unk_deriv_sha)

    code_t, out_t, err_t = _run_cli(["eval", str(store.root)])
    code_j, out_j, err_j = _run_cli(["eval", str(store.root), "--format=jsonl"])
    assert code_t == code_j == 3
    assert "reef.unknown-record" in err_t
    assert err_j == ""

    # Every text line stays single-line, contains best-effort, and covers all 3 roots
    text_lines = out_t.splitlines()
    assert len(text_lines) == 1 + 3 * 2 + 1  # header + (node + status) per root + summary
    assert all("best-effort" in line for line in text_lines)
    assert any("goal=alpha" in line for line in text_lines)
    assert any("goal=beta" in line for line in text_lines)
    assert any("goal=gamma" in line for line in text_lines)
    assert any('reason="line1\\nline2"' in line for line in text_lines)
    assert any('trusted=["axiom1\\naxiom2"]' in line for line in text_lines)

    jsonl_objs = [json.loads(line) for line in out_j.strip().splitlines()]
    diag_objs = [o for o in jsonl_objs if o["kind"] == "diag"]
    non_diag_objs = [o for o in jsonl_objs if o["kind"] != "diag"]
    assert any(d["tag"] == "reef.unknown-record" for d in diag_objs)
    assert "".join(f"{o['text']}\n" for o in non_diag_objs) == out_t

    alpha_node = next(
        o for o in non_diag_objs if o["kind"] == "eval.node" and o.get("label") == "alpha"
    )
    assert alpha_node["reading"] == "none"
    assert alpha_node["reason"] == "line1\nline2"

    beta_status = next(
        o for o in non_diag_objs if o["kind"] == "eval.status" and o.get("label") == "beta"
    )
    assert beta_status["rests_on"]["trusted"] == [{"reason": "axiom1\naxiom2"}]

    # Direct evaluate_graph defensive guard: synthetic derivation with unknown support
    # and a conflicting subgoal evaluates to open (never conflict) with empty RestsOn
    sub_sha = "1" * 64
    root_sha = "2" * 64
    p_rec = make_record(sub_sha, "claim-holds", make_trusted_producer("ok"), start_ms=1)
    r_rec = make_record(sub_sha, "claim-fails", make_trusted_producer("bad"), start_ms=2)
    p_raw = encode_canonical_json(p_rec)
    r_raw = encode_canonical_json(r_rec)
    sub_node = GoalGraphNode(
        goal=sub_sha,
        names=("sub",),
        derivations=(),
        records=(
            StoredRecord(sha=sha256_bytes(p_raw), data=p_rec, raw=p_raw),
            StoredRecord(sha=sha256_bytes(r_raw), data=r_rec, raw=r_raw),
        ),
    )
    unk_deriv_dict = {
        "kind": "derivation",
        "version": 1,
        "goal": root_sha,
        "relation": "experimental",
        "support": "unknown-future-support",
        "notes": None,
        "producer": make_trusted_producer("future"),
        "subgoals": [{"role": "s0", "goal": sub_sha, "fields": {}}],
        "outputs": {},
    }
    unk_raw = encode_canonical_json(unk_deriv_dict)
    root_node = GoalGraphNode(
        goal=root_sha,
        names=("root",),
        derivations=(StoredRecord(sha=sha256_bytes(unk_raw), data=unk_deriv_dict, raw=unk_raw),),
        records=(),
    )
    synth_res = evaluate_graph(
        GoalGraph(roots=(root_sha,), nodes={root_sha: root_node, sub_sha: sub_node}, warnings=())
    )
    assert synth_res.roots[0].status == "open"
    assert synth_res.roots[0].rests_on == RestsOn.empty()
    assert synth_res.exit_code == 5


def test_proves_rests_on_merges_children_roots_only_and_bad_ref(tmp_path: Path) -> None:
    store = Store.init(tmp_path / "proves_rests")
    g_root = _make_goal(store, tmp_path, "top", b"module @top {}\n")
    # Also register one subgoal as a named goal to ensure eval with no goal evaluates roots only.
    g_named_sub = _make_goal(store, tmp_path, "named_sub", b"module @named_sub {}\n")
    p_other_sub = _add_subgoal_file(tmp_path, "other_sub", b"module @other_sub {}\n")

    _, [s0, s1], _ = store.add_derivation(
        g_root,
        "lemma-split",
        "proves",
        _tool_prod("sea-opt", "sea-opt", _TOOL_SHA_A),
        [SubgoalInput("named", goal_sha=g_named_sub), SubgoalInput("other", path=p_other_sub)],
    )
    assert s0 == g_named_sub
    rec_sha = store.add_record(
        s0,
        "claim-holds",
        _tool_prod("sea-vc-1", "sea-vc", _TOOL_SHA_B),
        under=["addr0-is-null"],
        start_ms=1,
    )
    store.add_record(
        s1,
        "claim-holds",
        _tool_prod("sea-vc-2", "sea-vc", _TOOL_SHA_C),
        under=["inbounds"],
        start_ms=2,
    )

    # 1. proves merges children's tools and under names in RestsOn, text, and JSONL.
    res = evaluate_store(store, "top")
    assert res.roots[0].status == "claim-holds-under"
    assert res.exit_code == 2
    assert {t.sha256 for t in res.roots[0].rests_on.tools} == {
        _TOOL_SHA_A,
        _TOOL_SHA_B,
        _TOOL_SHA_C,
    }
    assert res.roots[0].rests_on.under == ("addr0-is-null", "inbounds")

    # 2. eval with no <goal> evaluates roots only (named_sub is NOT repeated as a root).
    code_t, out_t, err_t = _run_cli(["eval", str(store.root)])
    code_j, out_j, err_j = _run_cli(["eval", str(store.root), "--format=jsonl"])
    assert code_t == code_j == 2
    assert err_t == err_j == ""
    assert "under=[addr0-is-null,inbounds]" in out_t
    assert out_t.count("status: claim-holds-under") == 1
    objs = [json.loads(line) for line in out_j.splitlines()]
    statuses = [o for o in objs if o["kind"] == "eval.status"]
    assert len(statuses) == 1
    assert statuses[0]["goal"] == g_root
    assert statuses[0]["rests_on"]["under"] == ["addr0-is-null", "inbounds"]
    assert {t["sha256"] for t in statuses[0]["rests_on"]["tools"]} == {
        _TOOL_SHA_A,
        _TOOL_SHA_B,
        _TOOL_SHA_C,
    }
    assert "".join(f"{o['text']}\n" for o in objs) == out_t

    # 3. eval <store> <record-sha> fails with reef.bad-ref (exit 1).
    code_rec, out_rec, err_rec = _run_cli(["eval", str(store.root), rec_sha])
    assert code_rec == 1 and out_rec == "" and "[reef.bad-ref]" in err_rec


def test_eval_deep_chain_350_and_16_stacked_diamonds(tmp_path: Path) -> None:
    prod = make_trusted_producer("scale")

    # 1. 60-deep proves chain: evaluate_store and CLI eval succeed without RecursionError.
    s_chain = Store.init(tmp_path / "chain_60")
    nodes = [_make_goal(s_chain, tmp_path, "chain_root", b"module @c0 {}\n")]
    for idx in range(1, 60):
        nodes.append(s_chain.put_bytes(f"module @c{idx} {{}}\n".encode()))
    for idx in range(59):
        s_chain.add_derivation(
            nodes[idx], "step", "proves", prod, [SubgoalInput("next", goal_sha=nodes[idx + 1])]
        )
    s_chain.add_record(nodes[-1], "claim-holds", prod, start_ms=1)

    res_chain = evaluate_store(s_chain, "chain_root")
    assert res_chain.roots[0].status == "claim-holds"
    assert res_chain.exit_code == 0

    code_c, out_c, err_c = _run_cli(["eval", str(s_chain.root), "chain_root"])
    assert code_c == 0 and err_c == ""
    assert "status: claim-holds eval=best-effort" in out_c
    assert len(out_c.splitlines()) == 63  # header + 60 nodes + status + summary

    # 2. 6 stacked diamonds: linear lines, claim-holds, exit 0.
    s_dag = Store.init(tmp_path / "diamonds_6")
    cur_sha = _make_goal(s_dag, tmp_path, "dag_root", b"module @dag_root {}\n")
    for level in range(6):
        left_sha = s_dag.put_bytes(f"module @L{level} {{}}\n".encode())
        right_sha = s_dag.put_bytes(f"module @R{level} {{}}\n".encode())
        join_sha = s_dag.put_bytes(f"module @J{level} {{}}\n".encode())
        s_dag.add_derivation(
            cur_sha,
            "split",
            "proves",
            prod,
            [SubgoalInput("l", goal_sha=left_sha), SubgoalInput("r", goal_sha=right_sha)],
        )
        s_dag.add_derivation(
            left_sha, "join", "proves", prod, [SubgoalInput("j", goal_sha=join_sha)]
        )
        s_dag.add_derivation(
            right_sha, "join", "proves", prod, [SubgoalInput("j", goal_sha=join_sha)]
        )
        cur_sha = join_sha
    s_dag.add_record(cur_sha, "claim-holds", prod, start_ms=1)

    code_d, out_d, err_d = _run_cli(["eval", str(s_dag.root), "dag_root"])
    assert code_d == 0 and err_d == ""
    dag_lines = out_d.splitlines()
    assert len(dag_lines) < 100
    assert "status: claim-holds eval=best-effort" in dag_lines[-2]
    assert dag_lines[-1].startswith("summary: eval=best-effort ")
    assert any("way=shared:" in line for line in dag_lines)

    code_dj, out_dj, err_dj = _run_cli(["eval", str(s_dag.root), "dag_root", "--format=jsonl"])
    assert code_dj == 0 and err_dj == ""
    dag_objs = [json.loads(line) for line in out_dj.splitlines()]
    assert "".join(f"{o['text']}\n" for o in dag_objs) == out_d
    shared_objs = [o for o in dag_objs if o.get("way_kind") == "shared"]
    assert len(shared_objs) == 6
    assert all(isinstance(o.get("shared_of"), str) and o["shared_of"] for o in shared_objs)


def test_eval_scc_cycles_diamond_conflicts_and_linear_scaling(
    tmp_path: Path,
) -> None:
    import time

    prod = make_trusted_producer("r2")

    # 1. Mixed cycle + context + opposite claims: r -> context [pa, pb], pa -> refutes [pb],
    #    pb -> proves [pa], pa: claim-holds, pb: claim-fails. Every goal has one status.
    s3a = Store.init(tmp_path / "sec3a")
    gr = _make_goal(s3a, tmp_path, "r", b"module @r {}\n")
    gpa = _make_goal(s3a, tmp_path, "pa", b"module @pa {}\n")
    gpb = _make_goal(s3a, tmp_path, "pb", b"module @pb {}\n")
    s3a.add_derivation(
        gr,
        "split",
        "context",
        make_manual_producer("m", "n"),
        [SubgoalInput("pa", goal_sha=gpa), SubgoalInput("pb", goal_sha=gpb)],
    )
    s3a.add_derivation(
        gpa, "l", "refutes", make_manual_producer("m", "n"), [SubgoalInput("pb", goal_sha=gpb)]
    )
    s3a.add_derivation(
        gpb, "l", "proves", make_manual_producer("m", "n"), [SubgoalInput("pa", goal_sha=gpa)]
    )
    s3a.add_record(gpa, "claim-holds", make_manual_producer("m", "n"), start_ms=1)
    s3a.add_record(gpb, "claim-fails", make_manual_producer("m", "n"), start_ms=2)

    res3a = evaluate_store(s3a, "r")
    assert res3a.roots[0].status == "open"
    assert [c.status for c in res3a.roots[0].children] == ["claim-holds", "claim-fails"]
    assert any(w.kind == "reef.cycle" for w in res3a.warnings)

    c3a, o3a, e3a = _run_cli(["eval", str(s3a.root), "r"])
    assert c3a == 4 and "[reef.cycle]" in e3a and "Warning (best-effort):" in e3a
    assert "way=conflict" not in o3a and "way=shared:" not in o3a

    # 2. Cycle mutant case: R proves [X, Y], X <-> Y cycle, X: claim-holds, Y unrecorded.
    smut = Store.init(tmp_path / "sec7_mutant")
    g_r = _make_goal(smut, tmp_path, "R", b"module @R {}\n")
    g_x = _make_goal(smut, tmp_path, "X", b"module @X {}\n")
    g_y = _make_goal(smut, tmp_path, "Y", b"module @Y {}\n")
    smut.add_derivation(
        g_r,
        "split",
        "proves",
        prod,
        [SubgoalInput("x", goal_sha=g_x), SubgoalInput("y", goal_sha=g_y)],
    )
    smut.add_derivation(g_x, "l", "proves", prod, [SubgoalInput("y", goal_sha=g_y)])
    smut.add_derivation(g_y, "l", "proves", prod, [SubgoalInput("x", goal_sha=g_x)])
    smut.add_record(g_x, "claim-holds", prod, start_ms=1)

    res_mut = evaluate_store(smut, "R")
    assert res_mut.roots[0].status == "open"
    assert [c.status for c in res_mut.roots[0].children] == ["claim-holds", "open"]
    assert res_mut.roots[0].children[1].way_kind == "cycle"

    # 3. Conflict rests-on (direct conflict + propagated through proves/refutes/exact) & markers
    sconf = Store.init(tmp_path / "conf_rests")
    gc = _make_goal(sconf, tmp_path, "gc", b"module @gc {}\n")
    sconf.add_record(
        gc,
        "claim-holds",
        _tool_prod("p1", "sea-vc", _TOOL_SHA_A),
        under=[],
        start_ms=1,
        origin="run",
    )
    sconf.add_record(
        gc,
        "claim-fails",
        _tool_prod("p2", "sea-run", _TOOL_SHA_B),
        under=["u-fails"],
        start_ms=2,
        origin="run",
    )
    for sup_idx, sup in enumerate(("proves", "refutes", "exact")):
        gp = _make_goal(sconf, tmp_path, f"gp_{sup_idx}", f"module @gp{sup_idx} {{}}\n".encode())
        sconf.add_derivation(
            gp,
            f"rel-{sup}",
            sup,
            make_manual_producer("m-deriv", "n"),
            [SubgoalInput("c", goal_sha=gc)],
        )
        res_p = evaluate_store(sconf, f"gp_{sup_idx}")
        assert res_p.roots[0].status == "conflict"
        assert res_p.roots[0].rests_on.under == ("u-fails",)
        assert {t.sha256 for t in res_p.roots[0].rests_on.tools} == {_TOOL_SHA_A, _TOOL_SHA_B}
        assert len(res_p.roots[0].rests_on.hand_declared) == 1

    cc, oc, _ = _run_cli(["eval", str(sconf.root), "gc"])
    assert cc == 5
    assert "conflict-way=1" in oc and "conflict-way=2" in oc
    _, ocj, _ = _run_cli(["eval", str(sconf.root), "gc", "--format=jsonl"])
    cnodes = [
        json.loads(line) for line in ocj.splitlines() if json.loads(line)["kind"] == "eval.node"
    ]
    assert [n.get("conflict_way") for n in cnodes] == [None, 1, 2]

    # 4. Scaling: 6 stacked diamonds (acyclic, self-derivation at bottom, back edge bottom -> top)
    for mode in ("acyclic", "self", "backedge"):
        sd6 = Store.init(tmp_path / f"d6_{mode}")
        top = _make_goal(sd6, tmp_path, "top", b"module @top6 {}\n")
        cur = top
        for lvl in range(6):
            l_sha = sd6.put_bytes(f"module @L6_{lvl} {{}}\n".encode())
            r_sha = sd6.put_bytes(f"module @R6_{lvl} {{}}\n".encode())
            j_sha = sd6.put_bytes(f"module @J6_{lvl} {{}}\n".encode())
            sd6.add_derivation(
                cur,
                "split",
                "proves",
                prod,
                [SubgoalInput("l", goal_sha=l_sha), SubgoalInput("r", goal_sha=r_sha)],
            )
            sd6.add_derivation(l_sha, "j", "proves", prod, [SubgoalInput("j", goal_sha=j_sha)])
            sd6.add_derivation(r_sha, "j", "proves", prod, [SubgoalInput("j", goal_sha=j_sha)])
            cur = j_sha
        if mode == "acyclic":
            sd6.add_record(cur, "claim-holds", prod, start_ms=1)
        elif mode == "self":
            sd6.add_derivation(cur, "self", "proves", prod, [SubgoalInput("s", goal_sha=cur)])
        else:
            sd6.add_derivation(cur, "back", "proves", prod, [SubgoalInput("b", goal_sha=top)])

        t0 = time.monotonic()
        res_6 = evaluate_store(sd6, "top")
        c6, o6, _ = _run_cli(["eval", str(sd6.root), "top"])
        dt = time.monotonic() - t0
        assert dt < 2.0, f"6 diamonds ({mode}) took too long: {dt:.2f}s"
        expected_status = "claim-holds" if mode == "acyclic" else "open"
        assert res_6.roots[0].status == expected_status
        assert c6 == (0 if mode == "acyclic" else 3)
        assert len(o6.splitlines()) < 100

    # 5. Depth > 32 chain triggers label compaction (@<parent-sha8>/<role>) linearly
    s60 = Store.init(tmp_path / "chain_60")
    cnodes_shas = [_make_goal(s60, tmp_path, "root60", b"module @ch0 {}\n")]
    for idx in range(1, 60):
        cnodes_shas.append(s60.put_bytes(f"module @ch{idx} {{}}\n".encode()))
    for idx in range(59):
        s60.add_derivation(
            cnodes_shas[idx],
            "step",
            "proves",
            prod,
            [SubgoalInput("n", goal_sha=cnodes_shas[idx + 1])],
        )
    s60.add_record(cnodes_shas[-1], "claim-holds", prod, start_ms=1)

    t0 = time.monotonic()
    res_60 = evaluate_store(s60, "root60")
    c60, o60, _ = _run_cli(["eval", str(s60.root), "root60"])
    c60j, o60j, _ = _run_cli(["eval", str(s60.root), "root60", "--format=jsonl"])
    dt60 = time.monotonic() - t0
    assert dt60 < 5.0, f"60-deep eval took too long: {dt60:.2f}s"
    assert res_60.roots[0].status == "claim-holds"
    assert c60 == c60j == 0
    assert any(f"@{cnodes_shas[32][:8]}/n" in line for line in o60.splitlines())
    assert len(o60j.splitlines()) == len(o60.splitlines())

    # 6. Ambiguous reference in eval prints (best-effort) on continuation note lines
    samb = Store.init(tmp_path / "eval_ambig")
    f_a = tmp_path / "fa.mlir"
    f_b = tmp_path / "fb.mlir"
    f_a.write_bytes(b"module @a {}\n")
    f_b.write_bytes(b"module @b {}\n")
    samb.add_file(f_a, name="dup")
    samb.add_file(f_b, name="dup")
    c_amb, _, e_amb = _run_cli(["eval", str(samb.root), "dup"])
    assert c_amb == 1
    note_lines = [line for line in e_amb.splitlines() if line.startswith("  ")]
    assert len(note_lines) >= 2
    assert all(line.startswith("  (best-effort) ") for line in note_lines)


def test_eval_cycles_rests_on_dedup_and_multiway_scaling(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # 1. Self-cycle reports relation in reef.cycle + cycle-ignored=1 / ignored_cycles=1
    s_cyc = Store.init(tmp_path / "r3_cyc")
    g_cyc = _make_goal(s_cyc, tmp_path, "cycroot", b"module @cyc {}\n")
    leaf = s_cyc.put_bytes(b"module @leaf {}\n")
    s_cyc.add_derivation(
        g_cyc,
        "loop-rel",
        "proves",
        make_manual_producer("alice", "n1"),
        [SubgoalInput("loop", goal_sha=g_cyc)],
    )
    c_only, o_only, e_only = _run_cli(["eval", str(s_cyc.root), "cycroot"])
    assert c_only == 3
    assert "loop-rel" in e_only and "[reef.cycle]" in e_only
    assert "way=cycle" in o_only

    # Add a winning clean derivation alongside the ignored cycle
    s_cyc.add_derivation(
        g_cyc,
        "win-rel",
        "proves",
        make_manual_producer("alice", "n1"),
        [SubgoalInput("ok", goal_sha=leaf)],
    )
    s_cyc.add_record(leaf, "claim-holds", make_manual_producer("bob", "n2"), start_ms=1)
    s_cyc.add_derivation(
        g_cyc,
        "dedup-rel",
        "proves",
        make_manual_producer("alice", "n3"),
        [SubgoalInput("ok", goal_sha=leaf)],
    )
    c_mix, o_mix, e_mix = _run_cli(["eval", str(s_cyc.root), "cycroot"])
    c_mixj, o_mixj, _ = _run_cli(["eval", str(s_cyc.root), "cycroot", "--format=jsonl"])
    assert c_mix == c_mixj == 0
    assert "loop-rel" in e_mix and "[reef.cycle]" in e_mix
    assert "cycle-ignored=1" in o_mix
    mix_objs = [json.loads(line) for line in o_mixj.splitlines()]
    root_j = next(o for o in mix_objs if o["kind"] == "eval.node")
    assert root_j["ignored_cycles"] == 1
    status_line = next(line for line in o_mix.splitlines() if line.startswith("status: "))
    assert "manual=[alice,bob]" in status_line

    # 2. exact claim-fails rests-on ONLY failing subgoal (not passing sibling)
    s_cf = Store.init(tmp_path / "r3_cf")
    r_cf = _make_goal(s_cf, tmp_path, "cfroot", b"module @cf {}\n")
    s1 = s_cf.put_bytes(b"module @s1 {}\n")
    s2 = s_cf.put_bytes(b"module @s2 {}\n")
    s_cf.add_derivation(
        r_cf,
        "split-cf",
        "exact",
        make_manual_producer("coord", "d"),
        [SubgoalInput("first", goal_sha=s1), SubgoalInput("second", goal_sha=s2)],
    )
    s_cf.add_record(s1, "claim-holds", make_trusted_producer("good-who"), start_ms=1)
    s_cf.add_record(s2, "claim-fails", make_trusted_producer("bad-who"), start_ms=2)
    res_cf = evaluate_store(s_cf, "cfroot")
    assert res_cf.roots[0].status == "claim-fails"
    assert res_cf.roots[0].rests_on.trusted == (TrustedRef(reason="bad-who"),)
    assert res_cf.roots[0].derivation is not None
    assert res_cf.roots[0].rests_on.hand_declared == (
        HandDeclaredDerivation(
            sha=res_cf.roots[0].derivation.sha,
            relation="split-cf",
            support="exact",
            producer_type="manual",
        ),
    )

    # 3. Second-subgoal cycle (`subgoals[1] -> root`) is caught (not masked by subgoals[0])
    s_sc = Store.init(tmp_path / "r3_sc")
    r_sc = _make_goal(s_sc, tmp_path, "scroot", b"module @sc {}\n")
    sc1 = s_sc.put_bytes(b"module @sc1 {}\n")
    sc2 = s_sc.put_bytes(b"module @sc2 {}\n")
    s_sc.add_derivation(
        r_sc,
        "two-sub",
        "proves",
        make_trusted_producer("p"),
        [SubgoalInput("s1", goal_sha=sc1), SubgoalInput("s2", goal_sha=sc2)],
    )
    s_sc.add_record(sc1, "claim-holds", make_trusted_producer("ok"), start_ms=1)
    s_sc.add_derivation(
        sc2,
        "back-edge",
        "proves",
        make_trusted_producer("p"),
        [SubgoalInput("back", goal_sha=r_sc)],
    )
    res_sc = evaluate_store(s_sc, "scroot")
    assert res_sc.roots[0].status == "open"
    assert any(w.kind == "reef.cycle" and "back-edge" in w.message for w in res_sc.warnings)

    # 4. Single reef.bad-marker warning (not duplicated) on eval <name>
    s_bm = Store.init(tmp_path / "r3_bm")
    g_bm = _make_goal(s_bm, tmp_path, "bmgoal", b"module @bm {}\n")
    (s_bm.root / "records" / g_bm).mkdir(parents=True, exist_ok=True)
    (s_bm.root / "records" / g_bm / g_bm).touch()
    c_bm, _, e_bm = _run_cli(["eval", str(s_bm.root), "bmgoal"])
    assert c_bm == 3
    assert e_bm.count("[reef.bad-marker]") == 1

    # 5. Scaling: 3000-deep 2-way-per-level in-memory GoalGraph with RestsOn.merge spy
    import time

    merge_calls = 0
    orig_merge = RestsOn.merge

    def counted_merge(cls: type[RestsOn], *items: RestsOn) -> RestsOn:
        nonlocal merge_calls
        merge_calls += 1
        return orig_merge(*items)

    monkeypatch.setattr(RestsOn, "merge", classmethod(counted_merge))

    shas = [sha256_bytes(f"deep2way-{idx}".encode()) for idx in range(3001)]
    graph_nodes: dict[str, GoalGraphNode] = {}
    leaf_rec = make_record(shas[-1], "claim-holds", make_trusted_producer("leaf"), start_ms=1)
    leaf_raw = encode_canonical_json(leaf_rec)
    graph_nodes[shas[-1]] = GoalGraphNode(
        goal=shas[-1],
        names=(),
        derivations=(),
        records=(StoredRecord(sha=sha256_bytes(leaf_raw), data=leaf_rec, raw=leaf_raw),),
    )
    prod = make_manual_producer("m", "")
    for idx in range(3000):
        d1 = make_derivation_record(
            shas[idx], "way-a", "proves", prod, [{"role": "n", "goal": shas[idx + 1]}]
        )
        d2 = make_derivation_record(
            shas[idx], "way-b", "proves", prod, [{"role": "n", "goal": shas[idx + 1]}]
        )
        d1_raw = encode_canonical_json(d1)
        d2_raw = encode_canonical_json(d2)
        graph_nodes[shas[idx]] = GoalGraphNode(
            goal=shas[idx],
            names=("root3000",) if idx == 0 else (),
            derivations=(
                StoredRecord(sha=sha256_bytes(d1_raw), data=d1, raw=d1_raw),
                StoredRecord(sha=sha256_bytes(d2_raw), data=d2, raw=d2_raw),
            ),
            records=(),
        )

    t0 = time.monotonic()
    res_3k = evaluate_graph(GoalGraph(roots=(shas[0],), nodes=graph_nodes, warnings=()))
    dt3k = time.monotonic() - t0
    assert dt3k < 2.0, f"3000-deep 2-way GoalGraph took too long: {dt3k:.2f}s"
    assert res_3k.roots[0].status == "claim-holds"
    assert merge_calls <= 5


def test_eval_full_sha_disambiguates_colliding_prefix_backrefs(tmp_path: Path) -> None:
    store = Store.init(tmp_path / "colliding_prefix")
    root = _make_goal(store, tmp_path, "root", b"module @root_collide {}\n")
    left_box = store.put_bytes(b"module @left_box {}\n")
    right_box = store.put_bytes(b"module @right_box {}\n")
    g_a = store.put_bytes(b"c4644\n")
    g_b = store.put_bytes(b"c51182\n")
    assert g_a[:8] == g_b[:8] == "3dd51c8a"
    assert g_a != g_b

    store.add_derivation(
        root,
        "split-boxes",
        "exact",
        make_trusted_producer("top"),
        [SubgoalInput("left", goal_sha=left_box), SubgoalInput("right", goal_sha=right_box)],
    )
    store.add_derivation(
        left_box,
        "left-pair",
        "exact",
        make_trusted_producer("l"),
        [SubgoalInput("a", goal_sha=g_a), SubgoalInput("b", goal_sha=g_b)],
    )
    store.add_derivation(
        right_box,
        "right-pair",
        "exact",
        make_trusted_producer("r"),
        [SubgoalInput("ra", goal_sha=g_a), SubgoalInput("rb", goal_sha=g_b)],
    )
    store.add_record(g_a, "claim-holds", make_trusted_producer("ok"), start_ms=1)
    store.add_record(g_b, "claim-holds", make_trusted_producer("ok"), start_ms=2)

    code, out, err = _run_cli(["eval", str(store.root), "root"])
    assert code == 0 and err == ""
    lines = out.splitlines()
    node_lines = [line for line in lines if line.startswith("node: ")]
    status_lines = [line for line in lines if line.startswith("status: ")]
    assert len(status_lines) == 1
    assert f"goal=root {root} " in status_lines[0]

    expanded_goals = [line.split()[2] for line in node_lines if " way=shared:" not in line]
    shared_targets = [
        line.split(" way=shared:", 1)[1].split()[0] for line in node_lines if " way=shared:" in line
    ]
    assert set(shared_targets) == {g_a, g_b}
    for target_sha in shared_targets:
        matches = [g for g in expanded_goals if g == target_sha]
        assert len(matches) == 1


def test_eval_multi_subgoal_multiway_scaling_and_hand_declared_tiebreak(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import time

    # 1. Multi-subgoal, multi-way chain: 250 levels, 2 ways each with [next_level, private_leaf].
    merge_calls = 0
    orig_merge = RestsOn.merge

    def counted_merge(cls: type[RestsOn], *items: RestsOn) -> RestsOn:
        nonlocal merge_calls
        merge_calls += 1
        return orig_merge(*items)

    monkeypatch.setattr(RestsOn, "merge", classmethod(counted_merge))

    depth = 250
    levels = [sha256_bytes(f"ms-lvl-{i}".encode()) for i in range(depth + 1)]
    prod_rec = make_trusted_producer("leaf")
    prod_man = make_manual_producer("m", "")
    nodes: dict[str, GoalGraphNode] = {}
    leaf_rec = make_record(levels[-1], "claim-holds", prod_rec, start_ms=1)
    leaf_raw = encode_canonical_json(leaf_rec)
    nodes[levels[-1]] = GoalGraphNode(
        goal=levels[-1],
        names=(),
        derivations=(),
        records=(StoredRecord(sha=sha256_bytes(leaf_raw), data=leaf_rec, raw=leaf_raw),),
    )
    for i in range(depth):
        d_recs: list[StoredRecord] = []
        for w in range(2):
            priv = sha256_bytes(f"ms-priv-{i}-{w}".encode())
            prec = make_record(priv, "claim-holds", prod_rec, start_ms=1)
            praw = encode_canonical_json(prec)
            nodes[priv] = GoalGraphNode(
                goal=priv,
                names=(),
                derivations=(),
                records=(StoredRecord(sha=sha256_bytes(praw), data=prec, raw=praw),),
            )
            d = make_derivation_record(
                levels[i],
                f"way-{w}",
                "proves",
                prod_man,
                [{"role": "next", "goal": levels[i + 1]}, {"role": "priv", "goal": priv}],
            )
            draw = encode_canonical_json(d)
            d_recs.append(StoredRecord(sha=sha256_bytes(draw), data=d, raw=draw))
        nodes[levels[i]] = GoalGraphNode(
            goal=levels[i],
            names=("ms-root",) if i == 0 else (),
            derivations=tuple(d_recs),
            records=(),
        )

    t0 = time.monotonic()
    res_ms = evaluate_graph(GoalGraph(roots=(levels[0],), nodes=nodes, warnings=()))
    dt = time.monotonic() - t0
    assert dt < 2.0, f"multi-subgoal multiway Graph took too long: {dt:.2f}s"
    assert res_ms.roots[0].status == "claim-holds"
    assert merge_calls <= 5

    # 2. Single-source hand-declared depth tie-break (same under=[], 1 step beats 2 steps).
    s_tie = Store.init(tmp_path / "hand_tie")
    rt = _make_goal(s_tie, tmp_path, "tie-root", b"module @tie_root {}\n")
    s1_a = s_tie.put_bytes(b"module @s1_a {}\n")
    s2_b1 = s_tie.put_bytes(b"module @s2_b1 {}\n")
    s2_b2 = s_tie.put_bytes(b"module @s2_b2 {}\n")
    s_tie.add_derivation(
        rt, "shallow", "proves", make_manual_producer("m1", ""), [SubgoalInput("a", goal_sha=s1_a)]
    )
    s_tie.add_derivation(
        rt, "deep1", "proves", make_manual_producer("m2", ""), [SubgoalInput("b1", goal_sha=s2_b1)]
    )
    s_tie.add_derivation(
        s2_b1,
        "deep2",
        "proves",
        make_manual_producer("m3", ""),
        [SubgoalInput("b2", goal_sha=s2_b2)],
    )
    s_tie.add_record(s1_a, "claim-holds", make_trusted_producer("ok"), start_ms=1)
    s_tie.add_record(s2_b2, "claim-holds", make_trusted_producer("ok"), start_ms=2)
    res_tie = evaluate_store(s_tie, "tie-root")
    assert res_tie.roots[0].status == "claim-holds"
    assert len(res_tie.roots[0].rests_on.hand_declared) == 1
    assert res_tie.roots[0].rests_on.hand_declared[0].relation == "shallow"

    # 3. Pure cycle root ordering prefers named goal over unnamed goal regardless of SHA order.
    s_cyc = Store.init(tmp_path / "cycle_named_first")
    named_bytes = b"module @named_cycle_top {}\n"
    named_sha = sha256_bytes(named_bytes)
    unnamed_bytes = b""
    for k in range(200):
        cand = f"module @u_{k} {{}}\n".encode()
        if sha256_bytes(cand) < named_sha:
            unnamed_bytes = cand
            break
    assert unnamed_bytes, "failed to pick smaller sha"
    top_f = tmp_path / "top.mlir"
    top_f.write_bytes(named_bytes)
    top_sha = s_cyc.add_file(top_f, name="top").goal
    other_sha = s_cyc.put_bytes(unnamed_bytes)
    assert other_sha < top_sha

    s_cyc.add_derivation(
        top_sha,
        "to-other",
        "exact",
        make_manual_producer("a", ""),
        [SubgoalInput("o", goal_sha=other_sha)],
    )
    s_cyc.add_derivation(
        other_sha,
        "to-top",
        "exact",
        make_manual_producer("a", ""),
        [SubgoalInput("t", goal_sha=top_sha)],
    )
    s_cyc.add_record(top_sha, "claim-holds", make_trusted_producer("ok"), start_ms=1)

    c_ev, o_ev, _ = _run_cli(["eval", str(s_cyc.root)])
    assert c_ev == 3
    node_lines = [line for line in o_ev.splitlines() if line.startswith("node: ")]
    assert top_sha in node_lines[0]
    assert any(other_sha in line and "status=open" in line for line in node_lines)
    c_top, _o_top, _ = _run_cli(["eval", str(s_cyc.root), "top"])
    assert c_top == 0
    tree_res = s_cyc.walk_tree()
    assert tree_res.roots[0].goal == top_sha
    exp_res = s_cyc.collect_export()
    art_order = [e.sha for e in exp_res.entries if e.object_type == "artifact"]
    assert art_order[0] == top_sha


def test_eval_store_wide_covers_all_goals_and_pure_hand_declared_tiebreak(
    tmp_path: Path,
) -> None:
    # 1. Root A has direct claim-holds AND an unchosen derivation A -> B where B is
    #    claim-fails / conflict / open: store-wide eval must cover B and propagate its exit code,
    #    whereas targeted `eval <store> A` covers only A and exits 0.
    for variant, expected_code, expected_status in (
        ("claim-fails", 4, "claim-fails"),
        ("conflict", 5, "conflict"),
        ("open", 3, "open"),
    ):
        s_cov = Store.init(tmp_path / f"cov_{variant}")
        g_a = _make_goal(s_cov, tmp_path, "goalA", b"module @goalA {}\n")
        g_b = s_cov.put_bytes(f"module @goalB_{variant} {{}}\n".encode())
        s_cov.add_record(g_a, "claim-holds", make_trusted_producer("direct"), start_ms=1)
        s_cov.add_derivation(
            g_a,
            "unchosen-split",
            "context",
            make_manual_producer("m", "split"),
            [SubgoalInput("part", goal_sha=g_b)],
        )
        if variant == "claim-fails":
            s_cov.add_record(g_b, "claim-fails", make_trusted_producer("f"), start_ms=2)
        elif variant == "conflict":
            s_cov.add_record(g_b, "claim-holds", make_trusted_producer("h"), start_ms=2)
            s_cov.add_record(g_b, "claim-fails", make_trusted_producer("f"), start_ms=3)
        else:
            s_cov.add_record(g_b, "none", make_trusted_producer("n"), reason="timeout", start_ms=2)

        c_a, o_a, _ = _run_cli(["eval", str(s_cov.root), "goalA"])
        assert c_a == 0
        assert g_b not in o_a

        c_all, o_all, err_all = _run_cli(["eval", str(s_cov.root)])
        c_all_j, o_all_j, err_all_j = _run_cli(["eval", str(s_cov.root), "--format=jsonl"])
        assert c_all == c_all_j == expected_code
        assert err_all == err_all_j == ""
        nodes = [
            json.loads(line)
            for line in o_all_j.splitlines()
            if json.loads(line)["kind"] == "eval.node"
        ]
        statuses = [
            json.loads(line)
            for line in o_all_j.splitlines()
            if json.loads(line)["kind"] == "eval.status"
        ]
        assert {n["goal"] for n in nodes} == {g_a, g_b}
        assert [st["goal"] for st in statuses] == [g_a, g_b]
        assert statuses[0]["status"] == "claim-holds"
        assert statuses[1]["status"] == expected_status
        assert any(f"{g_b} status={expected_status}" in line for line in o_all.splitlines())

    # 2. Pure hand-declared count tie-break with identical manual set & empty under.
    same_manual = make_manual_producer("same-author", "same note")
    s_tie = Store.init(tmp_path / "pure_hand_tie")
    rt = _make_goal(s_tie, tmp_path, "tie-root", b"module @pure_tie_root {}\n")
    s1 = s_tie.put_bytes(b"module @pure_s1 {}\n")
    s2_mid = s_tie.put_bytes(b"module @pure_s2_mid {}\n")
    s2_leaf = s_tie.put_bytes(b"module @pure_s2_leaf {}\n")
    # Order derivations with deeper (2 hand-declared steps) before shallower (1 step).
    s_tie.add_derivation(
        rt, "deep-step1", "proves", same_manual, [SubgoalInput("m", goal_sha=s2_mid)]
    )
    s_tie.add_derivation(
        s2_mid, "deep-step2", "proves", same_manual, [SubgoalInput("l", goal_sha=s2_leaf)]
    )
    s_tie.add_derivation(
        rt, "shallow-step", "proves", same_manual, [SubgoalInput("s", goal_sha=s1)]
    )
    s_tie.add_record(s1, "claim-holds", make_trusted_producer("ok"), start_ms=1)
    s_tie.add_record(s2_leaf, "claim-holds", make_trusted_producer("ok"), start_ms=2)

    res_tie = evaluate_store(s_tie, "tie-root")
    assert res_tie.roots[0].status == "claim-holds"
    assert [m.who for m in res_tie.roots[0].rests_on.manual] == ["same-author"]
    assert res_tie.roots[0].rests_on.under == ()
    assert len(res_tie.roots[0].rests_on.hand_declared) == 1
    assert res_tie.roots[0].rests_on.hand_declared[0].relation == "shallow-step"


def test_store_wide_eval_promoted_subtree_shown_once(tmp_path: Path) -> None:
    s = Store.init(tmp_path / "promoted_once")
    af = tmp_path / "a.mlir"
    af.write_bytes(b"module @a {}\n")
    a = s.add_file(af, name="ga").goal
    b = s.put_bytes(b"module @b {}\n")
    c = s.put_bytes(b"module @c {}\n")
    s.add_record(a, "claim-holds", make_trusted_producer("x"), start_ms=1)
    s.add_derivation(
        a, "r", "context", make_manual_producer("m", ""), [SubgoalInput("p", goal_sha=b)]
    )
    s.add_derivation(
        b, "r", "proves", make_manual_producer("m", ""), [SubgoalInput("q", goal_sha=c)]
    )
    s.add_record(c, "claim-fails", make_trusted_producer("y"), start_ms=2)
    code, out, _ = _run_cli(["eval", str(s.root), "--format=jsonl"])
    assert code == 4
    statuses = [
        json.loads(x)["goal"] for x in out.splitlines() if json.loads(x)["kind"] == "eval.status"
    ]
    assert statuses == [a, b]


def test_store_wide_eval_exit_uses_worst_goal_status_while_single_goal_keeps_root_status(
    tmp_path: Path,
) -> None:
    # Unified eval exit rule: both store-wide and single-goal eval exit with the worst
    # non-alternative node: line printed (even under context roots whose own status is open).
    s_cf = Store.init(tmp_path / "ctx_fail")
    r_f = _make_goal(s_cf, tmp_path, "r_fail", b"module @rf {}\n")
    sub_f = s_cf.put_bytes(b"module @sub_f {}\n")
    s_cf.add_derivation(
        r_f, "ctx", "context", make_manual_producer("m", ""), [SubgoalInput("p", goal_sha=sub_f)]
    )
    s_cf.add_record(sub_f, "claim-fails", make_trusted_producer("t"), start_ms=1)

    c_single, o_single, _ = _run_cli(["eval", str(s_cf.root), "r_fail"])
    assert c_single == 4
    assert "status: open" in o_single
    assert "status=claim-fails" in o_single
    c_wide, o_wide, _ = _run_cli(["eval", str(s_cf.root)])
    assert c_wide == 4
    assert "status=claim-fails" in o_wide

    # Add a conflicting subgoal -> both single-goal and store-wide exit 5.
    s_cf.add_record(sub_f, "claim-holds", make_trusted_producer("t2"), start_ms=2)
    c_single2, _, _ = _run_cli(["eval", str(s_cf.root), "r_fail"])
    assert c_single2 == 5
    c_wide2, _, _ = _run_cli(["eval", str(s_cf.root)])
    assert c_wide2 == 5
