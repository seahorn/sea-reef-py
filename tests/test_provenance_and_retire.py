"""Tests for provenance, conditional holds, role/file paths, runs, and name retirement."""

from __future__ import annotations

import io
import json
import stat
from pathlib import Path

import pytest

from sea_reef.canonical import sha256_bytes
from sea_reef.cli import main as cli_main
from sea_reef.evaluator import evaluate_store
from sea_reef.output import format_utc_ms
from sea_reef.records import make_manual_producer, make_trusted_producer
from sea_reef.store import Store, SubgoalInput

_TOOL_SHA_A = "a" * 64
_TOOL_SHA_B = "b" * 64


def _run_cli(argv: list[str]) -> tuple[int, str, str]:
    out = io.StringIO()
    err = io.StringIO()
    code = cli_main(argv, stdout=out, stderr=err)
    return code, out.getvalue(), err.getvalue()


def _make_mock_sea_vc(bin_dir: Path, body: str, *, version: str = "sea-vc 0.12.0") -> Path:
    script = bin_dir / "sea-vc"
    script.write_text(
        "#!/usr/bin/env python3\n"
        "import json, sys\n"
        f"if '--version' in sys.argv:\n    print({version!r})\n    sys.exit(0)\n"
        f"{body}\n",
        encoding="utf-8",
    )
    script.chmod(script.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return script


def test_origin_tracking_hand_declared_tiebreak_and_no_skip(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    bin_dir = tmp_path / "bin_origin"
    bin_dir.mkdir()
    vc_bin = _make_mock_sea_vc(
        bin_dir,
        'sys.stdin.read()\nprint(json.dumps({"kind": "result", "value": "unsat"}))',
    )
    vc_sha = sha256_bytes(vc_bin.read_bytes())
    monkeypatch.setenv("SEA_BIN", str(bin_dir))

    store = Store.init(tmp_path / "reef")
    g_file = tmp_path / "g.mlir"
    g_file.write_bytes(b"module @g {}\n")
    store.add_file(g_file, name="g")

    argv_file = tmp_path / "argv.json"
    argv_file.write_text(json.dumps(["sea-vc", "--format=jsonl", "-"]), encoding="utf-8")
    details_file = tmp_path / "details.json"
    details_file.write_text(json.dumps({"exit": 0, "status": "unsat"}), encoding="utf-8")
    out_file = tmp_path / "vc.out"
    out_file.write_bytes(b'{"kind":"result","value":"unsat"}\n')

    # 1. Hand-entered tool record via CLI `record` gets origin=record and counts in hand-declared.
    c_rec, o_rec, e_rec = _run_cli(
        [
            "record",
            str(store.root),
            "g",
            "--reading=claim-holds",
            "--tool=sea-vc",
            "--tool-version=sea-vc 0.12.0",
            f"--tool-sha256={vc_sha}",
            f"--argv-file={argv_file}",
            f"--details={details_file}",
            f"--output=stdout={out_file}",
        ]
    )
    assert c_rec == 0 and e_rec == ""
    rec_manual_sha = next(
        line.split(": ", 1)[1] for line in o_rec.splitlines() if line.startswith("record: ")
    )

    c_eval1, o_eval1, _ = _run_cli(["eval", str(store.root), "g"])
    assert c_eval1 == 0
    assert "origin=record" in o_eval1
    assert f"hand-declared=[record:sea-vc@{rec_manual_sha[:8]}]" in o_eval1

    # 2. `sea-reef run` must NOT skip when only origin=record exists; creates origin=run record.
    c_run, o_run, e_run = _run_cli(["run", str(store.root), "g", "--producer=sea-vc"])
    assert c_run == 0 and e_run == ""
    assert "status=recorded" in o_run
    assert 'argv=[sea-vc,"--format=jsonl",-]' in o_run

    # Second run skips cleanly against the origin=run record.
    c_skip, o_skip, e_skip = _run_cli(["run", str(store.root), "g", "--producer=sea-vc"])
    assert c_skip == 0 and "[reef.run-skipped]" in e_skip and "status=skipped" in o_skip

    # 3. `eval` prefers origin=run over origin=record and drops hand-declared.
    c_eval2, o_eval2, _ = _run_cli(["eval", str(store.root), "g"])
    assert c_eval2 == 0
    assert "origin=run" in o_eval2
    assert "hand-declared=[]" in o_eval2

    # 4. `show <record>` displays new structured metadata fields.
    c_sh, o_sh, _ = _run_cli(["show", str(store.root), rec_manual_sha])
    assert c_sh == 0
    assert "origin: record" in o_sh
    assert 'argv: [sea-vc,"--format=jsonl",-]' in o_sh
    assert "tool-version: sea-vc 0.12.0" in o_sh
    assert "exit: 0" in o_sh
    assert "start: " in o_sh
    assert f'outputs: ["stdout={sha256_bytes(out_file.read_bytes())}"]' in o_sh

    # 5. `show <goal>` and `tree` order records chronologically by start_ms and carry argv.
    earlier_sha = store.add_record(
        "g",
        "evidence",
        make_manual_producer("early", "note"),
        start_ms=10,
    )
    _, o_show_g, _ = _run_cli(["show", str(store.root), "g"])
    _, o_tree_g, _ = _run_cli(["tree", str(store.root), "g"])
    assert o_show_g.index(earlier_sha) < o_show_g.index(rec_manual_sha)
    assert o_tree_g.index(earlier_sha) < o_tree_g.index(rec_manual_sha)
    assert 'argv=[sea-vc,"--format=jsonl",-]' in o_show_g
    assert 'argv=[sea-vc,"--format=jsonl",-]' in o_tree_g


def test_claim_holds_under_exit2_and_bounded_vs_fails(tmp_path: Path) -> None:
    store = Store.init(tmp_path / "reef_under")
    g_bounded = tmp_path / "bounded.mlir"
    g_bounded.write_bytes(b"module @bounded {}\n")
    store.add_file(g_bounded, name="bounded")
    store.add_record(
        "bounded",
        "claim-holds",
        {
            "type": "tool",
            "name": "sea-vc",
            "argv": ["sea-vc"],
            "tool": {"name": "sea-vc", "version": "1", "sha256": _TOOL_SHA_A},
        },
        under=["unroll-bound"],
        origin="run",
        start_ms=10,
    )

    c1, o1, e1 = _run_cli(["eval", str(store.root), "bounded"])
    assert c1 == 2 and e1 == ""
    assert "status=claim-holds-under" in o1
    assert "status: claim-holds-under eval=best-effort" in o1

    # Adding a real claim-fails resolves to claim-fails (exit 4), NOT a false conflict.
    store.add_record(
        "bounded",
        "claim-fails",
        {
            "type": "tool",
            "name": "sea-vc",
            "argv": ["sea-vc", "--cex"],
            "tool": {"name": "sea-vc", "version": "1", "sha256": _TOOL_SHA_A},
        },
        under=[],
        origin="run",
        start_ms=20,
    )
    c2, o2, _ = _run_cli(["eval", str(store.root), "bounded"])
    assert c2 == 4
    assert "status: claim-fails" in o2
    assert "way=conflict" not in o2

    # Unconditional claim-holds + claim-fails STILL raises conflict (exit 5).
    store.add_record(
        "bounded",
        "claim-holds",
        {
            "type": "tool",
            "name": "sea-vc",
            "argv": ["sea-vc", "--exact"],
            "tool": {"name": "sea-vc", "version": "1", "sha256": _TOOL_SHA_B},
        },
        under=[],
        origin="run",
        start_ms=30,
    )
    c3, o3, _ = _run_cli(["eval", str(store.root), "bounded"])
    assert c3 == 5
    assert "way=conflict" in o3

    # Propagation through proves / exact / refutes.
    p_a = tmp_path / "pa.mlir"
    p_a.write_bytes(b"module @pa {}\n")
    p_b = tmp_path / "pb.mlir"
    p_b.write_bytes(b"module @pb {}\n")
    for sup, expected_status, expected_code in (
        ("proves", "claim-holds-under", 2),
        ("exact", "claim-holds-under", 2),
        ("refutes", "evidence", 3),
    ):
        g_sup = tmp_path / f"{sup}.mlir"
        g_sup.write_bytes(f"module @{sup} {{}}\n".encode())
        root_sha = store.add_file(g_sup, name=f"r_{sup}").goal
        _, [sa, sb], _ = store.add_derivation(
            root_sha,
            "split",
            sup,
            make_manual_producer("m", ""),
            [SubgoalInput("a", path=p_a), SubgoalInput("b", path=p_b)],
        )
        store.add_record(sa, "claim-holds", make_trusted_producer("ok"), origin="run", start_ms=1)
        store.add_record(
            sb, "claim-holds", make_trusted_producer("ok"), under=["b1"], origin="run", start_ms=2
        )
        res = evaluate_store(store, f"r_{sup}")
        assert res.roots[0].status == expected_status
        assert res.exit_code == expected_code


def test_file_path_ref_derive_source_and_leaves_open(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    bin_dir = tmp_path / "bin_fpath"
    bin_dir.mkdir()
    _make_mock_sea_vc(
        bin_dir,
        'sys.stdin.read()\nprint(json.dumps({"kind": "result", "value": "unsat"}))',
    )
    monkeypatch.setenv("SEA_BIN", str(bin_dir))

    store = Store.init(tmp_path / "reef")
    root_f = tmp_path / "prog.mlir"
    root_f.write_bytes(b"module @prog {}\n")
    part_main = tmp_path / "dir_a" / "main_part.mlir"
    part_main.parent.mkdir()
    part_main.write_bytes(b"module @main_part {}\n")
    part_lem = tmp_path / "dir_a" / "lem_part.mlir"
    part_lem.write_bytes(b"module @lem_part {}\n")
    part_ev = tmp_path / "dir_a" / "ev_part.mlir"
    part_ev.write_bytes(b"module @ev_part {}\n")

    root_sha = store.add_file(root_f, name="prog").goal
    _, [s_main, s_lem, s_ev], _ = store.add_derivation(
        root_sha,
        "lemma-split",
        "exact",
        make_manual_producer("m", ""),
        [
            SubgoalInput("main", path=part_main, fields={"rests_on": ["lem"]}),
            SubgoalInput("lem", path=part_lem),
            SubgoalInput("ev", path=part_ev),
        ],
    )

    # 1.4: tree prints source=<basename> (never dir path) and rests-on=[...]
    c_tr, o_tr, _ = _run_cli(["tree", str(store.root), str(root_f)])
    assert c_tr == 0
    assert "source=main_part.mlir rests-on=[lem]" in o_tr
    assert "source=lem_part.mlir" in o_tr
    assert "dir_a" not in o_tr

    # 1.3: file path resolves when unchanged; editing without add fails with reef.dangling
    c_sh, _, _ = _run_cli(["show", str(store.root), str(part_lem)])
    assert c_sh == 0
    part_lem.write_bytes(b"module @lem_part_edited {}\n")
    c_stale, _, e_stale = _run_cli(["run", str(store.root), str(part_lem), "--producer=sea-vc"])
    assert c_stale == 1 and "[reef.dangling]" in e_stale
    assert "not in store" in e_stale

    # Restore original bytes to proceed
    part_lem.write_bytes(b"module @lem_part {}\n")

    # 1.5: leaves --open includes evidence & none & unrecorded, excludes claim-holds/claim-fails
    store.add_record(
        s_main, "none", make_manual_producer("a", "retry"), reason="timeout", start_ms=1
    )
    store.add_record(s_ev, "evidence", make_manual_producer("f", "fuzz"), start_ms=2)
    store.add_record(s_lem, "claim-holds", make_trusted_producer("ok"), origin="run", start_ms=3)

    c_unrec, o_unrec, _ = _run_cli(["leaves", str(store.root), "prog", "--unrecorded"])
    assert c_unrec == 0 and o_unrec == ""

    c_open, o_open, _ = _run_cli(["leaves", str(store.root), "prog", "--open"])
    assert c_open == 0
    assert o_open.splitlines() == [
        f"{s_main} prog/main",
        f"{s_ev} prog/ev",
    ]

    # Mutual exclusion check
    c_bad, _, e_bad = _run_cli(["leaves", str(store.root), "--open", "--unrecorded"])
    assert c_bad == 1 and "[reef.usage]" in e_bad


def test_role_paths_run_leaves_eval_only_runs_and_promoted_label(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    bin_dir = tmp_path / "bin_rl"
    bin_dir.mkdir()
    _make_mock_sea_vc(
        bin_dir,
        'sys.stdin.read()\nprint(json.dumps({"kind": "result", "value": "unsat"}))',
    )
    monkeypatch.setenv("SEA_BIN", str(bin_dir))

    store = Store.init(tmp_path / "reef")
    p_nested = tmp_path / "nested.mlir"
    p_nested.write_bytes(b"module @nested {}\n")
    p_slash = tmp_path / "slash.mlir"
    p_slash.write_bytes(b"module @slash {}\n")
    p_leaf = tmp_path / "leaf.mlir"
    p_leaf.write_bytes(b"module @leaf {}\n")

    # Add root under 'z_root' and another root 'a_root' to test name sorting
    zf = tmp_path / "z.mlir"
    zf.write_bytes(b"module @z {}\n")
    af = tmp_path / "a.mlir"
    af.write_bytes(b"module @a {}\n")
    a_sha = store.add_file(af, name="a_root").goal
    z_sha = store.add_file(zf, name="z_root").goal

    # Give z_root a direct hold AND an unchosen derivation with promoted unnamed subgoals
    _, [n_sha, slash_sha], _ = store.add_derivation(
        z_sha,
        "split",
        "exact",
        make_manual_producer("m", ""),
        [SubgoalInput("sub", path=p_nested), SubgoalInput("a/b", path=p_slash)],
    )
    _, [leaf_sha], _ = store.add_derivation(
        n_sha,
        "step",
        "proves",
        make_manual_producer("m", ""),
        [SubgoalInput("deep", path=p_leaf)],
    )
    # Record a_root as conflict (exit=5) and give z_root a direct hold (promoting subgoals)
    store.add_record(a_sha, "claim-holds", make_trusted_producer("t1"), start_ms=1, origin="run")
    store.add_record(a_sha, "claim-fails", make_trusted_producer("t2"), start_ms=2, origin="run")
    store.add_record(z_sha, "claim-holds", make_trusted_producer("t3"), start_ms=3, origin="run")

    # 2.3: role paths (including %2F escaped segment) work in show and eval
    c_rp1, o_rp1, _ = _run_cli(["show", str(store.root), "z_root/sub/deep"])
    assert c_rp1 == 0 and f"sha256: {leaf_sha}" in o_rp1
    c_rp2, o_rp2, _ = _run_cli(["show", str(store.root), "z_root/a%2Fb"])
    assert c_rp2 == 0 and f"sha256: {slash_sha}" in o_rp2
    c_rp_bad, _, e_rp_bad = _run_cli(["show", str(store.root), "z_root/nope"])
    assert c_rp_bad == 1 and "[reef.dangling]" in e_rp_bad

    # 2.3: `run --leaves --open` executes only open leaves under z_root (deep and a/b)
    c_rl, o_rl, e_rl = _run_cli(
        ["run", str(store.root), "--leaves", "z_root", "--open", "--producer=sea-vc"]
    )
    assert c_rl == 0 and e_rl == ""
    assert o_rl.count("status=recorded") == 2

    # Second call finds 0 open leaves and exits 0 cleanly without usage error
    c_rl0, o_rl0, e_rl0 = _run_cli(
        ["run", str(store.root), "--leaves", "z_root", "--open", "--producer=sea-vc"]
    )
    assert c_rl0 == 0 and o_rl0 == "" and e_rl0 == ""

    # `--open` without `--leaves` fails with reef.usage
    c_bad_run, _, e_bad_run = _run_cli(
        ["run", str(store.root), "a_root", "--open", "--producer=sea-vc"]
    )
    assert c_bad_run == 1 and "[reef.usage]" in e_bad_run

    # 2.1: `sea-reef runs` prints chronological runs with parents and argv
    store.add_record(leaf_sha, "evidence", make_manual_producer("u", "earlier"), start_ms=5)
    c_runs, o_runs, e_runs = _run_cli(["runs", str(store.root), "z_root"])
    assert c_runs == 0 and e_runs == ""
    assert f"parents=[deep@{n_sha[:8]}:step/proves]" in o_runs
    # Earlier manual evidence (start_ms=5) precedes later sea-vc run for leaf_sha
    leaf_section = o_runs[o_runs.index(f"goal: {leaf_sha}") :]
    ev_pos = leaf_section.index("reading=evidence")
    run_pos = leaf_section.index("origin=run")
    assert ev_pos < run_pos

    c_runs_j, o_runs_j, _ = _run_cli(["runs", str(store.root), "z_root", "--format=jsonl"])
    assert c_runs_j == 0
    runs_objs = [json.loads(line) for line in o_runs_j.splitlines()]
    assert "".join(f"{o['text']}\n" for o in runs_objs) == o_runs

    # 2.4: store-wide tree & eval sort by name (`a_root` before `z_root`) & keep parent label
    c_tr, o_tr, _ = _run_cli(["tree", str(store.root)])
    assert c_tr == 0
    assert o_tr.index(f"goal: {a_sha}") < o_tr.index(f"goal: {z_sha}")
    assert o_tr.splitlines()[-1].startswith("summary: roots=2 ")

    c_ev_all, o_ev_all, _ = _run_cli(["eval", str(store.root), "--format=jsonl"])
    assert c_ev_all == 5
    ev_objs = [json.loads(line) for line in o_ev_all.splitlines()]
    status_objs = [o for o in ev_objs if o["kind"] == "eval.status"]
    assert status_objs[0]["goal"] == a_sha
    assert status_objs[1]["goal"] == z_sha
    # Promoted subgoal root z_root/sub retained parent path label
    promoted_labels = [o["label"] for o in status_objs if o["goal"] == n_sha]
    assert promoted_labels == ["z_root/sub"]
    assert ev_objs[-1]["kind"] == "eval.summary"
    assert "eval=best-effort" in ev_objs[-1]["text"]

    # 2.4: `--only=conflict` filters output to a_root while exit code remains 5
    c_only, o_only, e_only = _run_cli(["eval", str(store.root), "--only=conflict"])
    assert c_only == 5 and e_only == ""
    assert "goal=a_root" in o_only
    assert "goal=z_root" not in o_only
    assert "shown=1" in o_only

    c_bad_only, _, e_bad_only = _run_cli(["eval", str(store.root), "--only=bogus"])
    assert c_bad_only == 1 and "[reef.usage]" in e_bad_only


def test_ambiguous_add_import_warnings_show_name_and_retire(tmp_path: Path) -> None:
    s1 = Store.init(tmp_path / "s1")
    s_dest = Store.init(tmp_path / "dest")
    s_src_v2 = Store.init(tmp_path / "src_v2")
    f1 = tmp_path / "mod.mlir"
    f1.write_bytes(b"module @v1 {}\n")
    res1 = s1.add_file(f1, name="mod")
    assert res1.created is True and res1.warnings == ()
    s_dest.add_file(f1, name="mod")

    # Re-adding different bytes warns reef.ambiguous-name
    f2 = tmp_path / "mod_v2.mlir"
    f2.write_bytes(b"module @v2 {}\n")
    s_src_v2.add_file(f2, name="mod")
    c_add2, o_add2, e_add2 = _run_cli(["add", str(s1.root), str(f2), "--name=mod"])
    assert c_add2 == 0 and "[reef.ambiguous-name]" in e_add2 and "created: true" in o_add2
    g1 = res1.goal
    g2 = next(line.split(": ", 1)[1] for line in o_add2.splitlines() if line.startswith("goal: "))

    # `show <ambiguous-name>` prints timed bindings instead of failing
    c_sh, o_sh, e_sh = _run_cli(["show", str(s1.root), "mod"])
    assert c_sh == 0 and e_sh == ""
    assert "status: ambiguous" in o_sh
    assert o_sh.count("binding: ") == 2
    assert f"source={f1.name}" in o_sh and f"source={f2.name}" in o_sh
    assert format_utc_ms(s1.get_name_bindings("mod")[0].time_ms) in o_sh

    # `retire mod` without goal fails with reef.ambiguous-name
    c_ret_amb, _, e_ret_amb = _run_cli(["retire", str(s1.root), "mod"])
    assert c_ret_amb == 1 and "[reef.ambiguous-name]" in e_ret_amb

    # `retire mod <g1>` resolves ambiguity cleanly and clears lint warning
    c_ret1, o_ret1, e_ret1 = _run_cli(
        ["retire", str(s1.root), "mod", g1, "--reason=superseded by v2"]
    )
    assert c_ret1 == 0 and e_ret1 == "" and "created: true" in o_ret1
    assert s1.resolve_ref("mod") == g2

    c_lint, o_lint, e_lint = _run_cli(["lint", str(s1.root)])
    assert c_lint == 0 and e_lint == "" and o_lint.strip() == "lint: ok"

    # Second retire on g1 is idempotent (created: false)
    c_ret1b, o_ret1b, _ = _run_cli(["retire", str(s1.root), "mod", g1])
    assert c_ret1b == 0 and "created: false" in o_ret1b

    # `import` merging conflicting v2 into s_dest warns reef.ambiguous-name;
    # merging s1 (which contains the later retire record for g1) resolves ambiguity in s_dest too!
    c_imp1, _, e_imp1 = _run_cli(["import", str(s_dest.root), str(s_src_v2.root)])
    assert c_imp1 == 0 and "[reef.ambiguous-name]" in e_imp1

    # Import s1 (which contains the retire record for g1) -> union merge retires g1 in s_dest too!
    c_imp2, _, e_imp2 = _run_cli(["import", str(s_dest.root), str(s1.root)])
    assert c_imp2 == 0 and "[reef.ambiguous-name]" not in e_imp2
    assert s_dest.resolve_ref("mod") == g2
    assert _run_cli(["lint", str(s_dest.root)])[0] == 0

    # Retiring remaining g2 -> `show mod` displays status: retired; re-adding re-activates it
    c_ret2, o_ret2, _ = _run_cli(["retire", str(s_dest.root), "mod"])
    assert c_ret2 == 0 and f"goal: {g2}" in o_ret2
    c_sh_ret, o_sh_ret, _ = _run_cli(["show", str(s_dest.root), "mod"])
    assert c_sh_ret == 0 and "status: retired" in o_sh_ret

    res_re = s_dest.add_file(f1, name="mod")
    assert res_re.created is True
    assert s_dest.resolve_ref("mod") == g1


def test_tool_sha256_hint_and_glossary_docs(tmp_path: Path) -> None:
    store = Store.init(tmp_path / "reef_hints")
    gf = tmp_path / "g.mlir"
    gf.write_bytes(b"module @g {}\n")
    store.add_file(gf, name="g")
    argv_f = tmp_path / "argv.json"
    argv_f.write_text('["sea-vc"]', encoding="utf-8")

    c_miss, _, e_miss = _run_cli(
        [
            "record",
            str(store.root),
            "g",
            "--reading=claim-holds",
            "--tool=sea-vc",
            "--tool-version=1.0",
            f"--argv-file={argv_f}",
        ]
    )
    assert c_miss == 1 and "[reef.usage]" in e_miss
    assert 'sha256sum "$(command -v sea-vc)"' in e_miss

    _, model_guide, _ = _run_cli(["--agent=model"])
    for term in (
        "GLOSSARY",
        "way",
        "support",
        "reading",
        "under",
        "rests-on",
        "hand-declared",
        "context",
    ):
        assert term in model_guide

    _, export_guide, _ = _run_cli(["--agent=export"])
    _, import_guide, _ = _run_cli(["--agent=import"])
    assert "NOT an input" in export_guide
    assert "store directory" in import_guide
