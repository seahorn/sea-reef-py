"""Tests for Store operations, reference resolution, read checks, and traversals."""

from __future__ import annotations

import io
import json
import os
import stat
from pathlib import Path

import pytest

from sea_reef.canonical import encode_canonical_json, sha256_bytes
from sea_reef.cli import main as cli_main
from sea_reef.errors import Finding, ReefError
from sea_reef.evaluator import evaluate_store
from sea_reef.records import (
    make_derivation_record,
    make_manual_producer,
    make_record,
    make_tool_producer,
    make_trusted_producer,
)
from sea_reef.store import Store, SubgoalInput


def test_store_init_and_open(tmp_path: Path) -> None:
    store_dir = tmp_path / "reef"
    store = Store.init(store_dir)
    for sub in ("objects", "names", "derivations", "records", "tmp"):
        assert (store_dir / sub).is_dir()
    assert (store_dir / "reef.json").read_bytes() == encode_canonical_json(
        {"format": "sea-reef", "version": 1}
    )

    # Idempotent init on existing store and open without tmp/.
    Store.init(store_dir)
    (store_dir / "tmp").rmdir()
    reopened = Store.open(store_dir)
    assert reopened.root == store.root

    # Reject non-empty incompatible directory.
    non_empty = tmp_path / "other"
    non_empty.mkdir()
    (non_empty / "stray.txt").write_text("hello", encoding="utf-8")
    with pytest.raises(ReefError) as exc_info:
        Store.init(non_empty)
    assert exc_info.value.kind == "reef.bad-store"


def test_atomic_write_never_overwrites_and_hashes_stored_bytes(tmp_path: Path) -> None:
    store = Store.init(tmp_path / "reef")
    sha = store.put_bytes(b"payload")
    assert list((store.root / "tmp").iterdir()) == []

    # Idempotent write succeeds.
    assert store.put_bytes(b"payload") == sha

    # Corrupt existing object on disk -> put_bytes refuses to overwrite and raises hash-mismatch.
    obj_path = store.object_path(sha)
    obj_path.write_bytes(b"tampered")
    with pytest.raises(ReefError) as exc_info:
        store.put_bytes(b"payload")
    assert exc_info.value.kind == "reef.hash-mismatch"
    assert obj_path.read_bytes() == b"tampered"

    # Unknown-kind canonical JSON round-trips cleanly via read_json_object.
    future_raw = encode_canonical_json({"version": 2, "kind": "custom-future"})
    future_sha = store.put_bytes(future_raw)
    parsed, stored_raw = store.read_json_object(future_sha)
    assert parsed == {"version": 2, "kind": "custom-future"}
    assert stored_raw == future_raw

    # Non-canonical JSON (even unknown kind) is rejected with reef.bad-record.
    non_canonical_raw = b'{  "version": 1, "kind": "custom-future" }\n'
    custom_sha = store.put_bytes(non_canonical_raw)
    with pytest.raises(ReefError) as exc_nc:
        store.read_json_object(custom_sha)
    assert exc_nc.value.kind == "reef.bad-record"


def test_add_idempotency_and_ambiguous_name(tmp_path: Path) -> None:
    store = Store.init(tmp_path / "reef")
    src = tmp_path / "subdir" / "div-mono.v1.mlir"
    src.parent.mkdir()
    src.write_bytes(b"module v1\n")

    res1 = store.add_file(src)
    assert res1.name == "div-mono.v1"
    assert res1.created is True
    assert res1.source == "div-mono.v1.mlir"

    # Same bytes under same name -> no new add record.
    src_copy = tmp_path / "other" / "different-filename.mlir"
    src_copy.parent.mkdir()
    src_copy.write_bytes(b"module v1\n")
    res2 = store.add_file(src_copy, name="div-mono.v1")
    assert res2.created is False
    assert res2.add_sha == res1.add_sha
    assert store.resolve_ref("div-mono.v1") == res1.goal

    # New bytes under same name -> ambiguous name.
    src.write_bytes(b"module v2\n")
    res3 = store.add_file(src, name="div-mono.v1")
    assert res3.created is True
    assert res3.goal != res1.goal
    assert store.get_named_goals("div-mono.v1") == sorted([res1.goal, res3.goal])

    with pytest.raises(ReefError) as exc_info:
        store.resolve_ref("div-mono.v1")
    assert exc_info.value.kind == "reef.ambiguous-name"


def test_prefix_resolution_and_ambiguity(tmp_path: Path) -> None:
    store = Store.init(tmp_path / "reef")
    sha1 = store.put_bytes(b"alpha")
    assert store.resolve_ref(sha1[:8]) == sha1

    # Inject a synthetic second object sharing the first 8 hex chars to test prefix ambiguity.
    prefix8 = sha1[:8]
    fake_sha = prefix8 + ("0" * 56)
    if fake_sha == sha1:
        fake_sha = prefix8 + ("1" * 56)
    fake_path = store.object_path(fake_sha)
    fake_path.parent.mkdir(parents=True, exist_ok=True)
    fake_path.write_bytes(b"synthetic")

    with pytest.raises(ReefError) as exc_info:
        store.resolve_ref(prefix8)
    assert exc_info.value.kind == "reef.ambiguous-ref"

    with pytest.raises(ReefError) as exc_info_dangling:
        store.resolve_ref("ffffffff")
    assert exc_info_dangling.value.kind == "reef.dangling"


def test_derivation_record_tree_leaves_export_and_show(tmp_path: Path) -> None:
    store = Store.init(tmp_path / "reef")
    goal_file = tmp_path / "prog.mlir"
    goal_file.write_bytes(b"func @main() {}\n")
    add_res = store.add_file(goal_file)

    part0 = tmp_path / "part0.mlir"
    part1 = tmp_path / "part1.mlir"
    part0.write_bytes(b"part0\n")
    part1.write_bytes(b"part1\n")
    stderr_file = tmp_path / "split.err"
    stderr_file.write_bytes(b"split ok\n")

    tool_prod = make_tool_producer(
        "sea-split-asserts",
        ["sea-opt", "--sea-split-asserts"],
        "sea-opt",
        "1.0.0",
        sha256_bytes(b"sea-opt-bin"),
    )
    deriv_sha, sub_shas, _ = store.add_derivation(
        "prog",
        "assert-split",
        "exact",
        tool_prod,
        [
            SubgoalInput(role="part0", path=part0, fields={"index": 0}),
            SubgoalInput(role="part1", path=part1, fields={"index": 1}),
        ],
        outputs={"stderr": stderr_file},
    )
    assert len(sub_shas) == 2
    # Subgoal files do not create names/ entries.
    assert list(store.all_named_goals().keys()) == ["prog"]

    # Deterministic derivation: repeating same split produces identical sha.
    deriv_sha2, _, _ = store.add_derivation(
        add_res.goal,
        "assert-split",
        "exact",
        tool_prod,
        [
            SubgoalInput(role="part0", path=part0, fields={"index": 0}),
            SubgoalInput(role="part1", path=part1, fields={"index": 1}),
        ],
        outputs={"stderr": stderr_file},
    )
    assert deriv_sha2 == deriv_sha

    stdout_file = tmp_path / "vc.out"
    stdout_file.write_bytes(b"unsat\n")
    rec_sha = store.add_record(
        sub_shas[0][:8],
        "claim-holds",
        make_manual_producer("alice", "verified part0"),
        under=["addr0-is-null"],
        outputs={"stdout": stdout_file},
        start_ms=1000,
        wall_ms=12,
    )

    tree = store.walk_tree("prog")
    assert tree.warnings == ()
    assert len(tree.roots) == 1
    root = tree.roots[0]
    assert root.goal == add_res.goal
    assert root.names == ("prog",)
    assert len(root.derivations) == 1
    assert len(root.derivations[0].subgoals) == 2
    assert root.derivations[0].subgoals[0].node.records[0].sha == rec_sha

    all_leaves = store.list_leaves("prog")
    assert all_leaves.leaves == (sub_shas[0], sub_shas[1])
    unrec_leaves = store.list_leaves("prog", unrecorded=True)
    assert unrec_leaves.leaves == (sub_shas[1],)

    exported = store.collect_export("prog")
    exported_shas = {entry.sha for entry in exported.entries}
    assert {
        add_res.add_sha,
        add_res.goal,
        deriv_sha,
        sub_shas[0],
        sub_shas[1],
        rec_sha,
        sha256_bytes(b"split ok\n"),
        sha256_bytes(b"unsat\n"),
    } <= exported_shas

    shown_goal = store.show("prog")
    assert shown_goal.object_type == "artifact"
    assert len(shown_goal.derivations) == 1
    shown_rec = store.show(rec_sha[:8])
    assert shown_rec.object_type == "record"
    assert shown_rec.data is not None and shown_rec.data["reading"] == "claim-holds"


def test_read_checks_unknown_records_and_cycles(tmp_path: Path) -> None:
    store = Store.init(tmp_path / "reef")
    a_file = tmp_path / "a.mlir"
    b_file = tmp_path / "b.mlir"
    a_file.write_bytes(b"goal A\n")
    b_file.write_bytes(b"goal B\n")
    a_sha = store.add_file(a_file, name="goal-a").goal
    b_sha = store.put_bytes(b"goal B\n")

    prod = make_trusted_producer("cycle-test")
    store.add_derivation(a_sha, "step", "proves", prod, [SubgoalInput(role="next", goal_sha=b_sha)])
    store.add_derivation(b_sha, "step", "proves", prod, [SubgoalInput(role="back", goal_sha=a_sha)])

    # Unknown record stored directly via put_bytes + marker.
    unknown_bytes = (
        json.dumps(
            {"kind": "future-claim", "version": 1, "goal": a_sha},
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        + b"\n"
    )
    unknown_sha = store.put_bytes(unknown_bytes)
    store.put_marker(store.root / "records" / a_sha / unknown_sha)

    warnings: list[Finding] = []
    recs = store.get_records(a_sha, warnings=warnings)
    assert recs == []
    assert [w.kind for w in warnings] == ["reef.unknown-record"]

    tree = store.walk_tree("goal-a")
    warning_kinds = [w.kind for w in tree.warnings]
    assert "reef.unknown-record" in warning_kinds
    assert "reef.cycle" in warning_kinds

    leaves = store.list_leaves("goal-a")
    assert leaves.leaves == ()
    assert any(w.kind == "reef.cycle" for w in leaves.warnings)

    exported = store.collect_export("goal-a")
    assert any(e.sha == unknown_sha and e.object_type == "unknown-record" for e in exported.entries)
    assert any(w.kind == "reef.cycle" for w in exported.warnings)


def test_no_duplicate_unknown_record_warnings_in_dag_and_show(tmp_path: Path) -> None:
    store = Store.init(tmp_path / "reef")
    root_file = tmp_path / "root.mlir"
    left_file = tmp_path / "left.mlir"
    right_file = tmp_path / "right.mlir"
    shared_file = tmp_path / "shared.mlir"
    root_file.write_bytes(b"root\n")
    left_file.write_bytes(b"left\n")
    right_file.write_bytes(b"right\n")
    shared_file.write_bytes(b"shared\n")

    root_res = store.add_file(root_file, name="root-goal")
    left_sha = store.put_bytes(b"left\n")
    right_sha = store.put_bytes(b"right\n")
    shared_sha = store.put_bytes(b"shared\n")

    prod = make_trusted_producer("dag")
    store.add_derivation(
        root_res.goal,
        "split",
        "exact",
        prod,
        [
            SubgoalInput("l", goal_sha=left_sha),
            SubgoalInput("r", goal_sha=right_sha),
        ],
    )
    store.add_derivation(left_sha, "step", "proves", prod, [SubgoalInput("s", goal_sha=shared_sha)])
    store.add_derivation(
        right_sha, "step", "proves", prod, [SubgoalInput("s", goal_sha=shared_sha)]
    )

    # Unknown v2 add record under same name as root-goal.
    unk_add_sha = store.put_bytes(
        encode_canonical_json(
            {"kind": "add", "version": 2, "name": "root-goal", "goal": root_res.goal}
        )
    )
    store.put_marker(store.root / "names" / "root-goal" / unk_add_sha)

    # Unknown record on shared DAG leaf.
    unk_rec_sha = store.put_bytes(
        encode_canonical_json({"kind": "future", "version": 1, "goal": shared_sha})
    )
    store.put_marker(store.root / "records" / shared_sha / unk_rec_sha)

    tree = store.walk_tree(None)
    assert [w.kind for w in tree.warnings] == ["reef.unknown-record", "reef.unknown-record"]

    leaves = store.list_leaves(None)
    assert leaves.leaves == (shared_sha,)
    assert [w.kind for w in leaves.warnings] == ["reef.unknown-record", "reef.unknown-record"]

    exported = store.collect_export(None)
    assert [w.kind for w in exported.warnings] == ["reef.unknown-record", "reef.unknown-record"]

    shown = store.show("root-goal")
    assert [w.kind for w in shown.warnings] == ["reef.unknown-record"]


def test_unknown_reading_or_support_v1_still_checks_marker_and_refs(tmp_path: Path) -> None:
    store = Store.init(tmp_path / "reef")
    g1 = store.put_bytes(b"g1")
    g2 = store.put_bytes(b"g2")
    prod = make_trusted_producer("t")

    # V1 record with unknown reading in wrong goal bucket -> reef.bad-marker.
    rec_wrong_bucket = make_record(g1, "evidence", prod, start_ms=1)
    rec_wrong_bucket["reading"] = "partial"
    rec_sha = store.put_bytes(encode_canonical_json(rec_wrong_bucket))
    store.put_marker(store.root / "records" / g2 / rec_sha)

    bm_warnings: list[Finding] = []
    assert store.get_records(g2, warnings=bm_warnings) == []
    assert any(w.kind == "reef.bad-marker" and w.level == "warning" for w in bm_warnings)
    assert any(f.kind == "reef.bad-marker" for f in store.lint())

    # V1 derivation with unknown support and dangling output -> reef.dangling.
    store2 = Store.init(tmp_path / "reef2")
    ga = store2.put_bytes(b"ga")
    gb = store2.put_bytes(b"gb")
    unk_supp_deriv = make_derivation_record(
        ga,
        "split",
        "exact",
        prod,
        [{"role": "p", "goal": gb, "fields": {}}],
        outputs={"log": sha256_bytes(b"missing-log")},
    )
    unk_supp_deriv["support"] = "heuristic"
    d_sha = store2.put_bytes(encode_canonical_json(unk_supp_deriv))
    store2.put_marker(store2.root / "derivations" / ga / d_sha)

    with pytest.raises(ReefError) as exc_dang:
        store2.get_derivations(ga)
    assert exc_dang.value.kind == "reef.dangling"
    with pytest.raises(ReefError) as exc_show_dang:
        store2.show(d_sha)
    assert exc_show_dang.value.kind == "reef.dangling"
    assert any(f.kind == "reef.dangling" for f in store2.lint())


def test_canonical_on_read_and_hash_mismatch_on_reads(tmp_path: Path) -> None:
    store = Store.init(tmp_path / "reef")
    g = store.put_bytes(b"goal\n")

    # Non-canonical v1 record (spaces after ':') -> treated as artifact with reef.bad-marker.
    rec = make_record(g, "evidence", make_trusted_producer("ok"), start_ms=1)
    non_canon_bytes = encode_canonical_json(rec).replace(b":", b": ")
    nc_sha = store.put_bytes(non_canon_bytes)
    store.put_marker(store.root / "records" / g / nc_sha)

    w_nc: list[Finding] = []
    assert store.get_records(g, warnings=w_nc) == []
    assert any(f.kind == "reef.bad-marker" and "skipped" in f.message for f in w_nc)
    sh_nc = store.show(nc_sha)
    assert sh_nc.object_type == "artifact"
    assert any(f.kind == "reef.bad-marker" and "skipped" in f.message for f in sh_nc.warnings)
    tr_nc = store.walk_tree(g)
    assert any(f.kind == "reef.bad-marker" for f in tr_nc.warnings)
    assert any(f.kind == "reef.bad-marker" and f.level == "error" for f in store.lint())

    # Duplicate key -> also treated as artifact with reef.bad-marker even when hash matches.
    store_dup = Store.init(tmp_path / "dup")
    g_dup = store_dup.put_bytes(b"g_dup\n")
    dup_raw = (
        b'{"details":{},"goal":"'
        + g_dup.encode("ascii")
        + b'","host":"unlabeled","kind":"record","outputs":{},"producer":{"reason":"ok",'
        b'"type":"trusted"},"reading":"claim-holds","reading":"claim-fails","reason":null,'
        b'"start_ms":1,"under":[],"version":1,"wall_ms":0}\n'
    )
    dup_sha = store_dup.put_bytes(dup_raw)
    store_dup.put_marker(store_dup.root / "records" / g_dup / dup_sha)
    w_dup: list[Finding] = []
    assert store_dup.get_records(g_dup, warnings=w_dup) == []
    assert any(f.kind == "reef.bad-marker" and "skipped" in f.message for f in w_dup)

    # Canonical JSON with invalid v1 schema under matching marker -> reef.bad-record on all reads.
    store_bv1 = Store.init(tmp_path / "badv1")
    g_bv1 = store_bv1.put_bytes(b"g_bv1\n")
    bv1_raw = encode_canonical_json(
        {"goal": g_bv1, "kind": "record", "reading": "claim-holds", "version": 1}
    )
    bv1_sha = store_bv1.put_bytes(bv1_raw)
    store_bv1.put_marker(store_bv1.root / "records" / g_bv1 / bv1_sha)
    for fn in (
        lambda: store_bv1.get_records(g_bv1),
        lambda: store_bv1.show(bv1_sha),
        lambda: store_bv1.walk_tree(g_bv1),
    ):
        with pytest.raises(ReefError) as exc_info:
            fn()
        assert exc_info.value.kind == "reef.bad-record"
    assert any(f.kind == "reef.bad-record" for f in store_bv1.lint())

    # Hash mismatch on record object is caught by walk_tree and show (not just lint).
    store_hm = Store.init(tmp_path / "hm")
    g_hm = store_hm.put_bytes(b"g_hm\n")
    rec_hm_sha = store_hm.add_record(g_hm, "evidence", make_trusted_producer("ok"), start_ms=1)
    store_hm.object_path(rec_hm_sha).write_bytes(b"tampered")
    with pytest.raises(ReefError) as exc_hm:
        store_hm.walk_tree(g_hm)
    assert exc_hm.value.kind == "reef.hash-mismatch"
    with pytest.raises(ReefError) as exc_hm2:
        store_hm.show(rec_hm_sha)
    assert exc_hm2.value.kind == "reef.hash-mismatch"


def test_bad_marker_skipped_on_reads_and_roots_only_and_v2_wrong_goal(tmp_path: Path) -> None:
    store = Store.init(tmp_path / "reef")
    f_parent = tmp_path / "parent.mlir"
    f_sub = tmp_path / "sub.mlir"
    f_parent.write_bytes(b"parent\n")
    f_sub.write_bytes(b"sub\n")
    parent = store.add_file(f_parent, name="parent")
    sub = store.add_file(f_sub, name="sub")

    prod = make_trusted_producer("t")
    store.add_derivation(
        parent.goal,
        "context-link",
        "context",
        prod,
        [SubgoalInput("child", goal_sha=sub.goal)],
    )
    good_rec_sha = store.add_record(sub.goal, "claim-holds", prod, start_ms=1)

    # Inject bad marker (wrong bucket) AND v2 record in wrong bucket onto sub.goal.
    other_goal = store.put_bytes(b"other\n")
    wrong_rec_sha, _ = store.put_record(make_record(other_goal, "evidence", prod, start_ms=2))
    store.put_marker(store.root / "records" / sub.goal / wrong_rec_sha)

    v2_wrong_goal = encode_canonical_json({"kind": "record", "version": 2, "goal": other_goal})
    v2_sha = store.put_bytes(v2_wrong_goal)
    store.put_marker(store.root / "records" / sub.goal / v2_sha)

    # Normal reads skip bad markers (emitting warning), keep good record, and return roots only.
    tree = store.walk_tree(None)
    assert len(tree.roots) == 1
    assert tree.roots[0].goal == parent.goal
    sub_node = tree.roots[0].derivations[0].subgoals[0].node
    assert [r.sha for r in sub_node.records] == [good_rec_sha]
    assert sum(1 for w in tree.warnings if w.kind == "reef.bad-marker") == 2

    # lint still reports reef.bad-marker errors.
    lint_findings = store.lint()
    assert sum(1 for f in lint_findings if f.kind == "reef.bad-marker" and f.level == "error") == 2


def test_store_symlinks_nested_init_and_atomic_excl_fallback(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    real_dir = tmp_path / "real_store"
    Store.init(real_dir)

    # Symlinked store root (live and dangling) rejected by open and init.
    live_sym = tmp_path / "live_sym"
    live_sym.symlink_to(real_dir)
    dangling_sym = tmp_path / "dangling_sym"
    dangling_sym.symlink_to(tmp_path / "does_not_exist")
    for bad_root in (live_sym, dangling_sym):
        for op in (Store.open, Store.init):
            with pytest.raises(ReefError) as exc_sym:
                op(bad_root)
            assert exc_sym.value.kind == "reef.bad-store"

    # Initializing inside an ancestor store (objects/ or subdir) is refused.
    for nested in (real_dir / "objects" / "nested", real_dir / "subdir"):
        with pytest.raises(ReefError) as exc_nest:
            Store.init(nested)
        assert exc_nest.value.kind == "reef.bad-store"

    # Filesystems without hard links (ENOTSUP / EPERM) fail with reef.io-error
    # without writing to objects/.
    import errno
    import os

    store2 = Store.init(tmp_path / "enotsup_store")
    expected_sha = sha256_bytes(b"no-hardlinks")

    def fake_link(_src: Path, _dst: Path) -> None:
        raise OSError(errno.ENOTSUP, "hard links unsupported")

    monkeypatch.setattr(os, "link", fake_link)
    with pytest.raises(ReefError) as exc_excl:
        store2.put_bytes(b"no-hardlinks")
    assert exc_excl.value.kind == "reef.io-error"
    assert not store2.object_path(expected_sha).exists()
    assert (store2.root / "objects" / expected_sha[:2]).is_dir()
    assert list((store2.root / "tmp").iterdir()) == []
    assert store2.lint() == []


def test_fsync_tmp_staging_and_manifest_validation(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    file_fsync_calls = 0
    dir_fsync_calls = 0
    saw_tmp_staged = False
    real_fsync = os.fsync
    real_link = os.link

    def spy_fsync(fd: int) -> None:
        nonlocal file_fsync_calls, dir_fsync_calls
        mode = os.fstat(fd).st_mode
        if stat.S_ISDIR(mode):
            dir_fsync_calls += 1
        elif stat.S_ISREG(mode):
            file_fsync_calls += 1
        real_fsync(fd)

    def spy_link(src: Path, dst: Path) -> None:
        nonlocal saw_tmp_staged
        if src.parent.name == "tmp" and src.suffix == ".tmp" and src.exists():
            saw_tmp_staged = True
        real_link(src, dst)

    monkeypatch.setattr(os, "fsync", spy_fsync)
    monkeypatch.setattr(os, "link", spy_link)

    store = Store.init(tmp_path / "reef")
    assert file_fsync_calls >= 1
    assert dir_fsync_calls >= 1
    assert saw_tmp_staged
    assert list((store.root / "tmp").iterdir()) == []

    before_file, before_dir = file_fsync_calls, dir_fsync_calls
    saw_tmp_staged = False
    sha = store.put_bytes(b"staged-bytes")
    assert file_fsync_calls > before_file
    assert dir_fsync_calls > before_dir
    assert saw_tmp_staged
    assert list((store.root / "tmp").iterdir()) == []

    before_file, before_dir = file_fsync_calls, dir_fsync_calls
    saw_tmp_staged = False
    g_sha = sha
    store.put_marker(store.root / "records" / g_sha / sha256_bytes(b"dummy"))
    assert file_fsync_calls > before_file
    assert dir_fsync_calls > before_dir
    assert saw_tmp_staged
    assert list((store.root / "tmp").iterdir()) == []

    # Bad manifest format or version rejected as reef.bad-store.
    for bad_manifest in (
        {"format": "wrong-format", "version": 1},
        {"format": "sea-reef", "version": 99},
    ):
        bad_dir = tmp_path / f"bad_{bad_manifest['format']}_{bad_manifest['version']}"
        Store.init(bad_dir)
        (bad_dir / "reef.json").write_bytes(encode_canonical_json(bad_manifest))
        for op in (Store.open, Store.init):
            with pytest.raises(ReefError) as exc_bad:
                op(bad_dir)
            assert exc_bad.value.kind == "reef.bad-store"


def test_read_checks_hash_flip_canonical_variants_bad_producer_and_limits(
    tmp_path: Path,
) -> None:
    def run_cli(argv: list[str]) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        code = cli_main(argv, stdout=out, stderr=err)
        return code, out.getvalue(), err.getvalue()

    # 1. Flip one byte in stored record and artifact -> eval, tree, show fail with hash-mismatch.
    s_flip = Store.init(tmp_path / "flip")
    g_flip = s_flip.put_bytes(b"module @flip {}\n")
    rec_sha = s_flip.add_record(
        g_flip, "claim-fails", make_manual_producer("alice", "note-a"), start_ms=1
    )
    rec_path = s_flip.object_path(rec_sha)
    raw_rec = bytearray(rec_path.read_bytes())
    raw_rec[raw_rec.index(b"note-a") + 5] = ord("b")
    rec_path.write_bytes(bytes(raw_rec))
    for argv in (
        ["eval", str(s_flip.root), g_flip],
        ["tree", str(s_flip.root), g_flip],
        ["show", str(s_flip.root), rec_sha],
    ):
        code, out, err = run_cli(argv)
        assert code == 1
        assert "claim-holds" not in out
        assert "[reef.hash-mismatch]" in err

    s_flip_art = Store.init(tmp_path / "flip_art")
    g_art = s_flip_art.put_bytes(b"module @art {}\n")
    s_flip_art.add_record(g_art, "claim-holds", make_trusted_producer("ok"), start_ms=1)
    art_path = s_flip_art.object_path(g_art)
    art_bytes = bytearray(art_path.read_bytes())
    art_bytes[0] = ord("X")
    art_path.write_bytes(bytes(art_bytes))
    for argv in (
        ["eval", str(s_flip_art.root), g_art],
        ["tree", str(s_flip_art.root), g_art],
        ["show", str(s_flip_art.root), g_art],
    ):
        code, out, err = run_cli(argv)
        assert code == 1
        assert "claim-holds" not in out
        assert "[reef.hash-mismatch]" in err

    # 2. All 4 non-canonical forms -> reef.bad-marker (skipped warning on reads, error in lint).
    g_raw = b"module @nc {}\n"
    g_sha = sha256_bytes(g_raw)
    base_canon = encode_canonical_json(
        make_record(g_sha, "claim-holds", make_trusted_producer("ok"), start_ms=1)
    )
    non_canon_cases = {
        "dup": (
            b'{"details":{},"goal":"'
            + g_sha.encode("ascii")
            + b'","host":"unlabeled","kind":"record","outputs":{},"producer":{"reason":"ok",'
            b'"type":"trusted"},"reading":"claim-holds","reading":"claim-fails","reason":null,'
            b'"start_ms":1,"under":[],"version":1,"wall_ms":0}\n'
        ),
        "spaces": base_canon.replace(b",", b", "),
        "unsorted": (
            b'{"version":1,"kind":"record","goal":"'
            + g_sha.encode("ascii")
            + b'","details":{},"host":"unlabeled","outputs":{},"producer":{"reason":"ok",'
            b'"type":"trusted"},"reading":"claim-holds","reason":null,'
            b'"start_ms":1,"under":[],"wall_ms":0}\n'
        ),
        "bom": b"\xef\xbb\xbf" + base_canon,
    }
    for label, bad_raw in non_canon_cases.items():
        st = Store.init(tmp_path / f"nc_{label}")
        st.put_bytes(g_raw)
        bad_sha = st.put_bytes(bad_raw)
        st.put_marker(st.root / "records" / g_sha / bad_sha)
        assert any(f.kind == "reef.bad-marker" and f.level == "error" for f in st.lint())
        for argv in (
            ["lint", str(st.root)],
            ["eval", str(st.root), g_sha],
            ["tree", str(st.root), g_sha],
            ["show", str(st.root), bad_sha],
            ["export", str(st.root), g_sha],
        ):
            code, out, err = run_cli(argv)
            expected = 6 if argv[0] == "lint" else (3 if argv[0] == "eval" else 0)
            assert code == expected, f"{label} {argv}"
            assert "[reef.bad-marker]" in err
            if argv[0] == "show":
                assert "kind: artifact" in out

    # 3. Read-side validation of producer.tool.sha256 and producer.manual.who.
    bad_producers = [
        {
            "type": "tool",
            "name": "sea-vc",
            "argv": ["sea-vc"],
            "tool": {"name": "sea-vc", "version": "1", "sha256": "z" * 64},
        },
        {
            "type": "tool",
            "name": "sea-vc",
            "argv": ["sea-vc"],
            "tool": {"name": "sea-vc", "version": "1", "sha256": "a" * 63},
        },
        {"type": "manual", "who": "", "note": "n"},
        {"type": "manual", "who": 123, "note": "n"},
    ]
    for idx, bad_prod in enumerate(bad_producers):
        st = Store.init(tmp_path / f"bad_prod_{idx}")
        gp = st.put_bytes(b"gp\n")
        bad_obj = {
            "kind": "record",
            "version": 1,
            "goal": gp,
            "reading": "evidence",
            "under": [],
            "reason": None,
            "producer": bad_prod,
            "details": {},
            "outputs": {},
            "host": "unlabeled",
            "start_ms": 1,
            "wall_ms": 0,
        }
        b_sha = st.put_bytes(encode_canonical_json(bad_obj))
        st.put_marker(st.root / "records" / gp / b_sha)
        with pytest.raises(ReefError) as exc_bp:
            st.get_records(gp)
        assert exc_bp.value.kind == "reef.bad-record"
        assert any(f.kind == "reef.bad-record" for f in st.lint())

    # 4. Unknown kind with non-integer version -> reef.unknown-record warning (not bad-record).
    s_unk = Store.init(tmp_path / "unk_ver")
    gu = s_unk.put_bytes(b"gu\n")
    for unk_ver in ("v2", None):
        usha = s_unk.put_bytes(
            encode_canonical_json({"kind": "future-kind", "version": unk_ver, "goal": gu})
        )
        s_unk.put_marker(s_unk.root / "records" / gu / usha)
    w_unk: list[Finding] = []
    assert s_unk.get_records(gu, warnings=w_unk) == []
    assert [w.kind for w in w_unk] == ["reef.unknown-record", "reef.unknown-record"]
    assert all(f.kind == "reef.unknown-record" for f in s_unk.lint())

    # 5. Known kind with unknown version under wrong goal/name marker -> reef.bad-marker.
    s_bm = Store.init(tmp_path / "v2_bm")
    ga = s_bm.put_bytes(b"ga\n")
    gb = s_bm.put_bytes(b"gb\n")
    add_v2 = s_bm.put_bytes(
        encode_canonical_json({"kind": "add", "version": 2, "name": "alice", "goal": ga})
    )
    s_bm.put_marker(s_bm.root / "names" / "bob" / add_v2)
    deriv_v2 = s_bm.put_bytes(
        encode_canonical_json({"kind": "derivation", "version": 2, "goal": ga})
    )
    s_bm.put_marker(s_bm.root / "derivations" / gb / deriv_v2)
    w_bm: list[Finding] = []
    assert s_bm.get_named_goals("bob", warnings=w_bm) == []
    assert s_bm.get_derivations(gb, warnings=w_bm) == []
    assert [w.kind for w in w_bm if w.kind == "reef.bad-marker"] == [
        "reef.bad-marker",
        "reef.bad-marker",
    ]
    assert sum(1 for f in s_bm.lint() if f.kind == "reef.bad-marker" and f.level == "error") == 2

    # 6. 5000-digit integer and 1000-level deep JSON nesting -> reef.bad-marker (never bad-record).
    s_lim = Store.init(tmp_path / "limits")
    gl = s_lim.put_bytes(b"gl\n")
    big_int_raw = (
        b'{"details":{"n":'
        + (b"9" * 5000)
        + b'},"goal":"'
        + gl.encode("ascii")
        + b'","host":"unlabeled","kind":"record","outputs":{},"producer":{"reason":"ok",'
        b'"type":"trusted"},"reading":"evidence","reason":null,"start_ms":1,'
        b'"under":[],"version":1,"wall_ms":0}\n'
    )
    deep_raw = (
        b'{"details":{"n":'
        + (b"[" * 1000)
        + b"1"
        + (b"]" * 1000)
        + b'},"goal":"'
        + gl.encode("ascii")
        + b'","host":"unlabeled","kind":"record","outputs":{},"producer":{"reason":"ok",'
        b'"type":"trusted"},"reading":"evidence","reason":null,"start_ms":1,'
        b'"under":[],"version":1,"wall_ms":0}\n'
    )
    for idx, payload in enumerate((big_int_raw, deep_raw)):
        sl = Store.init(tmp_path / f"lim_{idx}")
        sl.put_bytes(b"gl\n")
        psha = sl.put_bytes(payload)
        sl.put_marker(sl.root / "records" / gl / psha)
        w_lim: list[Finding] = []
        assert sl.get_records(gl, warnings=w_lim) == []
        assert any(f.kind == "reef.bad-marker" and "skipped" in f.message for f in w_lim)
        assert any(f.kind == "reef.bad-marker" and f.level == "error" for f in sl.lint())
        code_e, _, err_e = run_cli(["eval", str(sl.root), gl])
        assert code_e == 3 and "[reef.bad-marker]" in err_e

    # 7. reef.bad-name for leading '-', leading '.', and hex-only names.
    s_name = Store.init(tmp_path / "names_bad")
    for fname, override in (
        ("-rf.mlir", None),
        ("ok.mlir", "-bad"),
        (".hidden.mlir", None),
        ("ok2.mlir", ".hidden"),
        ("deadbeef.mlir", None),
        ("ok3.mlir", "deadbeef"),
    ):
        fpath = tmp_path / fname
        fpath.write_bytes(b"module {}\n")
        with pytest.raises(ReefError) as exc_name:
            s_name.add_file(fpath, name=override)
        assert exc_name.value.kind == "reef.bad-name"


def test_deep_chain_and_stacked_diamonds_store_scaling(tmp_path: Path) -> None:
    prod = make_trusted_producer("scale")

    # 60-deep proves chain: walk_tree, list_leaves, collect_export, lint avoid RecursionError.
    s_chain = Store.init(tmp_path / "chain")
    nodes: list[str] = []
    for idx in range(60):
        raw = f"module @n{idx} {{}}\n".encode()
        if idx == 0:
            f = tmp_path / "root.mlir"
            f.write_bytes(raw)
            nodes.append(s_chain.add_file(f, name="chain-root").goal)
        else:
            nodes.append(s_chain.put_bytes(raw))
    for idx in range(59):
        s_chain.add_derivation(
            nodes[idx], "step", "proves", prod, [SubgoalInput("next", goal_sha=nodes[idx + 1])]
        )
    s_chain.add_record(nodes[-1], "claim-holds", prod, start_ms=1)

    tree = s_chain.walk_tree("chain-root")
    assert tree.warnings == ()
    assert len(tree.roots) == 1
    assert s_chain.list_leaves("chain-root").leaves == (nodes[-1],)
    assert len(s_chain.collect_export("chain-root").entries) > 60
    assert s_chain.lint() == []

    # 6 stacked diamonds: O(V+E) walk_tree, list_leaves, collect_export, and CLI tree.
    s_dag = Store.init(tmp_path / "diamonds")
    top_file = tmp_path / "top.mlir"
    top_file.write_bytes(b"module @top {}\n")
    cur_sha = s_dag.add_file(top_file, name="top").goal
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

    dag_tree = s_dag.walk_tree("top")
    assert dag_tree.warnings == ()
    assert s_dag.list_leaves("top").leaves == (cur_sha,)
    assert s_dag.lint() == []

    out, err = io.StringIO(), io.StringIO()
    code = cli_main(["tree", str(s_dag.root), "top"], stdout=out, stderr=err)
    assert code == 0 and err.getvalue() == ""
    tree_lines = out.getvalue().splitlines()
    assert len(tree_lines) < 100
    assert any("shared-ref=" in line for line in tree_lines)

    out_j, err_j = io.StringIO(), io.StringIO()
    code_j = cli_main(
        ["tree", str(s_dag.root), "top", "--format=jsonl"], stdout=out_j, stderr=err_j
    )
    assert code_j == 0 and err_j.getvalue() == ""
    objs = [json.loads(line) for line in out_j.getvalue().splitlines()]
    assert "".join(f"{o['text']}\n" for o in objs) == out.getvalue()
    assert any(o.get("shared_of") for o in objs)


def test_24_stacked_diamonds_with_cycles_store_scaling(tmp_path: Path) -> None:
    import time

    prod = make_trusted_producer("store-scale")
    for mode in ("acyclic", "self", "backedge"):
        store = Store.init(tmp_path / f"sd6_{mode}")
        top = store.put_bytes(b"module @sd_top {}\n")
        add_rec = encode_canonical_json(
            {
                "goal": top,
                "kind": "add",
                "name": "sdtop",
                "source": "top.mlir",
                "time_ms": 1,
                "version": 1,
            }
        )
        add_sha = store.put_bytes(add_rec)
        store.put_marker(store.root / "names" / "sdtop" / add_sha)
        cur = top
        for lvl in range(6):
            l_sha = store.put_bytes(f"module @SL_{lvl} {{}}\n".encode())
            r_sha = store.put_bytes(f"module @SR_{lvl} {{}}\n".encode())
            j_sha = store.put_bytes(f"module @SJ_{lvl} {{}}\n".encode())
            store.add_derivation(
                cur,
                "split",
                "proves",
                prod,
                [SubgoalInput("l", goal_sha=l_sha), SubgoalInput("r", goal_sha=r_sha)],
            )
            store.add_derivation(l_sha, "join", "proves", prod, [SubgoalInput("j", goal_sha=j_sha)])
            store.add_derivation(r_sha, "join", "proves", prod, [SubgoalInput("j", goal_sha=j_sha)])
            cur = j_sha
        if mode == "acyclic":
            store.add_record(cur, "claim-holds", prod, start_ms=1)
        elif mode == "self":
            store.add_derivation(cur, "self", "proves", prod, [SubgoalInput("s", goal_sha=cur)])
        else:
            store.add_derivation(cur, "back", "proves", prod, [SubgoalInput("b", goal_sha=top)])

        t0 = time.monotonic()
        tree_res = store.walk_tree("sdtop")
        leaves_res = store.list_leaves("sdtop")
        export_res = store.collect_export("sdtop")
        lint_res = store.lint()
        dt = time.monotonic() - t0
        assert dt < 2.0, f"store 6 diamonds ({mode}) took {dt:.2f}s"
        assert len(tree_res.roots) == 1
        assert len(export_res.entries) >= 19
        if mode == "acyclic":
            assert leaves_res.leaves == (cur,)
            assert lint_res == []
        else:
            assert leaves_res.leaves == ()
            assert any(f.kind == "reef.cycle" for f in lint_res)


def _run_store_cli(argv: list[str]) -> tuple[int, str, str]:
    out = io.StringIO()
    err = io.StringIO()
    code = cli_main(argv, stdout=out, stderr=err)
    return code, out.getvalue(), err.getvalue()


def test_tamper_subgoal_and_output_artifact_across_read_paths(tmp_path: Path) -> None:
    store = Store.init(tmp_path / "tamper_store")
    root_f = tmp_path / "t_root.mlir"
    root_f.write_bytes(b"module @root {}\n")
    store.add_file(root_f, name="root")
    sub_orig = b"module @sub {}\n"
    sub_sha = store.put_bytes(sub_orig)
    aux_orig = b"aux proof output\n"
    aux_sha = store.put_bytes(aux_orig)
    deriv_sha, _, _ = store.add_derivation(
        "root",
        "split",
        "exact",
        make_manual_producer("alice", ""),
        [SubgoalInput("sub", goal_sha=sub_sha)],
        output_shas={"log": aux_sha},
    )
    store.add_record(sub_sha, "claim-holds", make_manual_producer("alice", ""), host="h")

    # Tamper subgoal artifact: CLI and repeated single-Store calls must fail with corrupt-object
    sub_path = store.object_path(sub_sha)
    os.chmod(sub_path, stat.S_IRUSR | stat.S_IWUSR)
    sub_path.write_bytes(b"tampered subgoal bytes\n")

    for cmd in (
        ["tree", str(store.root), "root"],
        ["eval", str(store.root), "root"],
        ["leaves", str(store.root), "root"],
        ["show", str(store.root), "root"],
        ["show", str(store.root), sub_sha],
        ["export", str(store.root), "root"],
    ):
        code, _, err = _run_store_cli(cmd)
        assert code == 1, f"expected hash-mismatch exit 1 for {cmd}, got {code}: {err}"
        assert "reef.hash-mismatch" in err

    for call in (
        lambda: store.walk_tree("root"),
        lambda: evaluate_store(store, "root"),
        lambda: store.list_leaves("root"),
        lambda: store.show(sub_sha),
        lambda: store.collect_export("root"),
    ):
        with pytest.raises(ReefError) as exc_info:
            call()
        assert exc_info.value.kind == "reef.hash-mismatch"

    # Restore subgoal and tamper output artifact: show/export/tree/eval detect hash-mismatch
    sub_path.write_bytes(sub_orig)
    os.chmod(sub_path, stat.S_IRUSR)
    aux_path = store.object_path(aux_sha)
    os.chmod(aux_path, stat.S_IRUSR | stat.S_IWUSR)
    aux_path.write_bytes(b"tampered aux\n")

    for cmd in (
        ["tree", str(store.root), "root"],
        ["eval", str(store.root), "root"],
        ["show", str(store.root), "root"],
        ["show", str(store.root), deriv_sha],
        ["show", str(store.root), aux_sha],
        ["export", str(store.root), "root"],
    ):
        code, _, err = _run_store_cli(cmd)
        assert code == 1, f"expected tampered output exit 1 for {cmd}, got {code}: {err}"
        assert "reef.hash-mismatch" in err


def test_tree_cycle_then_clean_expansion(tmp_path: Path) -> None:
    store = Store.init(tmp_path / "tree_cycle")
    root_f = tmp_path / "c_root.mlir"
    root_f.write_bytes(b"root\n")
    root = store.add_file(root_f, name="root").goal
    branch_a = store.put_bytes(b"branch_a\n")
    branch_b = store.put_bytes(b"branch_b\n")
    leaf = store.put_bytes(b"clean_leaf\n")

    store.add_derivation(
        root,
        "split",
        "exact",
        make_manual_producer("alice", ""),
        [SubgoalInput("a", goal_sha=branch_a), SubgoalInput("b", goal_sha=branch_b)],
    )
    # First derivation on branch_a cycles back to root; second expands cleanly to leaf.
    store.add_derivation(
        branch_a,
        "cycle-rel",
        "exact",
        make_manual_producer("alice", ""),
        [SubgoalInput("back", goal_sha=root)],
    )
    store.add_derivation(
        branch_a,
        "clean-rel",
        "exact",
        make_manual_producer("alice", ""),
        [SubgoalInput("leaf", goal_sha=leaf)],
    )
    store.add_derivation(
        branch_b,
        "b-rel",
        "exact",
        make_manual_producer("alice", ""),
        [SubgoalInput("leaf", goal_sha=leaf)],
    )
    store.add_record(leaf, "claim-holds", make_manual_producer("alice", ""), host="h")

    tree = store.walk_tree("root")
    assert any(w.kind == "reef.cycle" for w in tree.warnings)
    # Verify both the clean sibling branch_b and clean second derivation on branch_a expanded
    a_node = next(sg.node for sg in tree.roots[0].derivations[0].subgoals if sg.role == "a")
    clean_d = next(d for d in a_node.derivations if d.record.data["relation"] == "clean-rel")
    assert clean_d.subgoals[0].node.goal == leaf
    assert len(clean_d.subgoals[0].node.records) == 1
    b_node = next(sg.node for sg in tree.roots[0].derivations[0].subgoals if sg.role == "b")
    assert b_node.derivations[0].subgoals[0].node.goal == leaf
    c_tree, o_tree, _ = _run_store_cli(["tree", str(store.root), "root"])
    assert c_tree == 0
    assert f"shared-ref={leaf}" in o_tree


def test_stray_and_self_markers_behavior(tmp_path: Path) -> None:
    store = Store.init(tmp_path / "stray_markers")
    z_file = tmp_path / "zgoal.json"
    z_file.write_bytes(encode_canonical_json({"kind": "zzz"}))
    unknown_goal = store.add_file(z_file, name="zgoal").goal

    # Plant zero-byte stray self-markers for zzz goal in records/ and derivations/
    for idx_dir in ("records", "derivations"):
        d = store.root / idx_dir / unknown_goal
        d.mkdir(parents=True, exist_ok=True)
        (d / unknown_goal).touch()

    # Read paths must warn reef.bad-marker and not fail or lose the goal
    show_res = store.show("zgoal")
    assert show_res.object_type == "artifact"
    assert any(w.kind == "reef.bad-marker" and "skipped" in w.message for w in show_res.warnings)

    tree_res = store.walk_tree("zgoal")
    assert len(tree_res.roots) == 1
    assert any(w.kind == "reef.bad-marker" for w in tree_res.warnings)

    eval_res = evaluate_store(store, "zgoal")
    assert eval_res.roots[0].goal == unknown_goal
    assert any(w.kind == "reef.bad-marker" for w in eval_res.warnings)

    # Real record with a stray names/<name>/<record_sha> copy
    real_goal = store.put_bytes(b"real\n")
    rec_sha = store.add_record(real_goal, "claim-holds", make_manual_producer("bob", ""), host="h")
    foo_dir = store.root / "names" / "foo"
    foo_dir.mkdir(parents=True, exist_ok=True)
    os.link(store.object_path(rec_sha), foo_dir / rec_sha)

    rec_show = store.show(rec_sha)
    assert rec_show.object_type == "record"
    lint_findings = store.lint()
    bad_markers = [f for f in lint_findings if f.kind == "reef.bad-marker"]
    assert any("points to its own goal object" in f.message for f in bad_markers)
    assert any(f"names/foo/{rec_sha}" in f.message for f in bad_markers)


def test_unified_marker_classification_across_all_commands(tmp_path: Path) -> None:
    # Check artifact-with-stray-marker cases and self-markers vs real non-canonical records
    # uniformly across show, tree, eval, leaves, export, lint, and import.
    stray_cases: list[tuple[str, bytes]] = [
        ("bad_brace", b"{bad\n"),
        ("unknown_kind_artifact", encode_canonical_json({"kind": "zzz"})),
        ("no_newline_json", b'{"x":1}'),
        ("bom_json", b'\xef\xbb\xbf{"x":1}\n'),
        ("path_holding_artifact", b"see /home/alice/path.mlir\n"),
    ]
    for label, payload in stray_cases:
        s = Store.init(tmp_path / f"stray_{label}")
        g = s.put_bytes(payload)
        s.add_record(g, "claim-holds", make_trusted_producer("ok"), start_ms=1)
        stray_m = s.root / "names" / "x" / g
        stray_m.parent.mkdir(parents=True, exist_ok=True)
        stray_m.touch()

        c_sh, o_sh, e_sh = _run_store_cli(["show", str(s.root), g])
        assert c_sh == 0
        assert "kind: artifact" in o_sh
        assert "[reef.bad-marker]" in e_sh

        for argv in (
            ["tree", str(s.root), g],
            ["eval", str(s.root), g],
            ["leaves", str(s.root), g],
            ["export", str(s.root), g],
        ):
            code, _, err = _run_store_cli(argv)
            assert code == 0, f"{label} {argv} failed: {err}"
            assert "[reef.bad-marker]" in err

        c_ln, o_ln, e_ln = _run_store_cli(["lint", str(s.root), "--check-paths"])
        assert c_ln == 6
        assert "[reef.bad-marker]" in e_ln
        if label == "path_holding_artifact":
            assert f"path-check: {g} kind=artifact " in o_ln

        dst = Store.init(tmp_path / f"imp_{label}")
        c_im, _, e_im = _run_store_cli(["import", str(dst.root), str(s.root)])
        assert c_im == 1 and "[reef.bad-marker]" in e_im

    # Self-marker derivations/G/G: read commands warn & skip; lint flags; import rejects.
    s_self = Store.init(tmp_path / "self_marker")
    gf = tmp_path / "self.mlir"
    gf.write_bytes(b"module @self {}\n")
    gs = s_self.add_file(gf, name="self").goal
    s_self.put_marker(s_self.root / "derivations" / gs / gs)
    for argv in (
        ["show", str(s_self.root), "self"],
        ["tree", str(s_self.root), "self"],
        ["leaves", str(s_self.root), "self"],
        ["export", str(s_self.root), "self"],
    ):
        c, _, e = _run_store_cli(argv)
        assert c == 0 and "[reef.bad-marker]" in e
    c_ev, _, e_ev = _run_store_cli(["eval", str(s_self.root), "self"])
    assert c_ev == 3 and "[reef.bad-marker]" in e_ev
    c_sl, _, e_sl = _run_store_cli(["lint", str(s_self.root)])
    assert c_sl == 6 and "[reef.bad-marker]" in e_sl
    dst_self = Store.init(tmp_path / "imp_self")
    c_si, _, e_si = _run_store_cli(["import", str(dst_self.root), str(s_self.root)])
    assert c_si == 1 and "[reef.bad-marker]" in e_si

    # Canonical invalid-v1 add record placed in names/x/ fails every command with reef.bad-record;
    # non-canonical JSON placed in names/x/ emits reef.bad-marker (skipped warning on read,
    # error in lint and import).
    s_nc = Store.init(tmp_path / "nc_add")
    gn = s_nc.put_bytes(b"module @ncadd {}\n")
    nc_raw = (
        b'{"goal":"'
        + gn.encode("ascii")
        + b'", "kind":"add","name":"x","source":"a","time_ms":1,"version":1}\n'
    )
    nc_sha = s_nc.put_bytes(nc_raw)
    s_nc.put_marker(s_nc.root / "names" / "x" / nc_sha)
    for argv in (
        ["show", str(s_nc.root), nc_sha],
        ["tree", str(s_nc.root)],
        ["leaves", str(s_nc.root)],
        ["export", str(s_nc.root)],
    ):
        c, _, e = _run_store_cli(argv)
        assert c == 0 and "[reef.bad-marker]" in e and "skipped" in e
    c_evn, _, e_evn = _run_store_cli(["eval", str(s_nc.root)])
    assert c_evn == 3 and "[reef.bad-marker]" in e_evn
    c_nl, _, e_nl = _run_store_cli(["lint", str(s_nc.root)])
    assert c_nl == 6 and "[reef.bad-marker]" in e_nl
    dst_nc = Store.init(tmp_path / "imp_nc_add")
    c_ni, _, e_ni = _run_store_cli(["import", str(dst_nc.root), str(s_nc.root)])
    assert c_ni == 1 and "[reef.bad-marker]" in e_ni

    s_bv1 = Store.init(tmp_path / "bv1_add")
    gbv = s_bv1.put_bytes(b"module @bv1add {}\n")
    bv1_sha = s_bv1.put_bytes(
        encode_canonical_json({"goal": gbv, "kind": "add", "name": "x", "version": 1})
    )
    s_bv1.put_marker(s_bv1.root / "names" / "x" / bv1_sha)
    for argv in (
        ["show", str(s_bv1.root), bv1_sha],
        ["tree", str(s_bv1.root)],
        ["eval", str(s_bv1.root)],
        ["leaves", str(s_bv1.root)],
        ["export", str(s_bv1.root)],
    ):
        c, _, e = _run_store_cli(argv)
        assert c == 1 and "[reef.bad-record]" in e
    c_bl, _, e_bl = _run_store_cli(["lint", str(s_bv1.root)])
    assert c_bl == 6 and "[reef.bad-record]" in e_bl
    dst_bv1 = Store.init(tmp_path / "imp_bv1_add")
    c_bi, _, e_bi = _run_store_cli(["import", str(dst_bv1.root), str(s_bv1.root)])
    assert c_bi == 1 and "[reef.bad-record]" in e_bi


def test_marker_classification_matrix_record_ref_refusal_and_unknown_multi_index(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # 1. Byte forms on records/ plus one bad-marker check each on names/ and derivations/.
    cases: list[tuple[str, str]] = [
        ("records", "non_canon_spaces"),
        ("records", "bom_json"),
        ("records", "dup_keys"),
        ("records", "big_int_5000"),
        ("records", "non_json"),
        ("records", "bad_v1_schema"),
        ("records", "unknown_kind"),
        ("names", "non_canon_spaces"),
        ("derivations", "bad_v1_schema"),
    ]
    for idx_name, form in cases:
        s = Store.init(tmp_path / f"mtx_{idx_name}_{form}")
        gf = tmp_path / f"g_{idx_name}_{form}.mlir"
        gf.write_bytes(f"module @m_{idx_name}_{form} {{}}\n".encode())
        g = s.add_file(gf, name="g").goal
        key_field = "name" if idx_name == "names" else "goal"
        bucket = "alt" if idx_name == "names" else g
        kind_str = (
            "add"
            if idx_name == "names"
            else ("derivation" if idx_name == "derivations" else "record")
        )
        if form == "non_canon_spaces":
            raw = f'{{"{key_field}": "{bucket}", "kind": "{kind_str}", "version": 1}}\n'.encode()
        elif form == "bom_json":
            raw = b"\xef\xbb\xbf" + encode_canonical_json(
                {key_field: bucket, "kind": kind_str, "version": 1}
            )
        elif form == "dup_keys":
            raw = (
                f'{{"{key_field}":"{bucket}","kind":"{kind_str}","kind":"{kind_str}",'
                f'"version":1}}\n'
            ).encode()
        elif form == "big_int_5000":
            raw = (
                f'{{"{key_field}":"{bucket}","kind":"{kind_str}","p":'
                + ("9" * 5000)
                + ',"version":1}\n'
            ).encode()
        elif form == "non_json":
            raw = b"{not-json\n"
        elif form == "bad_v1_schema":
            raw = encode_canonical_json({key_field: bucket, "kind": kind_str, "version": 1})
        else:
            raw = encode_canonical_json({key_field: bucket, "kind": "future-k", "version": 99})

        obj_sha = s.put_bytes(raw)
        s.put_marker(s.root / idx_name / bucket / obj_sha)

        c_sh, o_sh, e_sh = _run_store_cli(["show", str(s.root), obj_sha])
        c_tr, _, e_tr = _run_store_cli(["tree", str(s.root)])
        c_lv, _, e_lv = _run_store_cli(["leaves", str(s.root)])
        c_ev, _, e_ev = _run_store_cli(["eval", str(s.root)])
        c_ex, _, e_ex = _run_store_cli(["export", str(s.root)])
        c_ln, _, e_ln = _run_store_cli(["lint", str(s.root)])
        dst = Store.init(tmp_path / f"imp_{idx_name}_{form}")
        c_im, _, e_im = _run_store_cli(["import", str(dst.root), str(s.root)])

        if form == "bad_v1_schema":
            assert c_sh == c_tr == c_lv == c_ev == c_ex == c_im == 1
            assert c_ln == 6
            for err in (e_sh, e_tr, e_lv, e_ev, e_ex, e_ln, e_im):
                assert "[reef.bad-record]" in err
        elif form == "unknown_kind":
            assert c_sh == c_tr == c_lv == c_ex == c_im == 0
            assert c_ev == 3 and c_ln == 6
            assert "kind: unknown-record" in o_sh
            for err in (e_sh, e_tr, e_lv, e_ev, e_ex, e_ln):
                assert "[reef.unknown-record]" in err
        else:
            assert c_sh == c_tr == c_lv == c_ex == 0
            assert c_ev == 3 and c_ln == 6 and c_im == 1
            assert "kind: artifact" in o_sh
            for err in (e_sh, e_tr, e_lv, e_ev, e_ex, e_ln, e_im):
                assert "[reef.bad-marker]" in err

    # 2. Record SHAs (add, derivation, record) are accepted by show/path and refused with
    #    reef.bad-ref across eval, tree, leaves, export, split, run, derive, record.
    mock_bin = tmp_path / "mock_tool_bin"
    mock_bin.mkdir()
    for tool_name in ("sea-vc", "sea-opt"):
        tpath = mock_bin / tool_name
        tpath.write_text(f"#!/bin/sh\necho '{tool_name} 0.12.0'\n", encoding="utf-8")
        tpath.chmod(0o755)
    monkeypatch.setenv("SEA_BIN", str(mock_bin))

    s_ref = Store.init(tmp_path / "record_refs")
    rf = tmp_path / "rgoal.mlir"
    rf.write_bytes(b"module @rgoal {}\n")
    subf = tmp_path / "rsub.mlir"
    subf.write_bytes(b"module @rsub {}\n")
    add_res = s_ref.add_file(rf, name="rg")
    rec_sha = s_ref.add_record(add_res.goal, "evidence", make_trusted_producer("ok"), start_ms=1)
    deriv_sha, _, _ = s_ref.add_derivation(
        add_res.goal,
        "split",
        "exact",
        make_manual_producer("m", ""),
        [SubgoalInput("sub", goal_sha=s_ref.put_bytes(b"module @sub {}\n"))],
    )
    for r_sha in (add_res.add_sha, rec_sha, deriv_sha):
        assert _run_store_cli(["show", str(s_ref.root), r_sha])[0] == 0
        assert _run_store_cli(["path", str(s_ref.root), r_sha])[0] == 0
        for argv in (
            ["eval", str(s_ref.root), r_sha],
            ["tree", str(s_ref.root), r_sha],
            ["leaves", str(s_ref.root), r_sha],
            ["export", str(s_ref.root), r_sha],
            ["split", str(s_ref.root), r_sha, "--producer=sea-split-lemmas"],
            ["run", str(s_ref.root), r_sha, "--producer=sea-vc"],
            [
                "derive",
                str(s_ref.root),
                r_sha,
                "--relation=r",
                "--support=exact",
                "--manual=m",
                "--note=n",
                f"s={subf}",
            ],
            [
                "record",
                str(s_ref.root),
                r_sha,
                "--reading=evidence",
                "--trusted=t",
            ],
        ):
            code, _, err = _run_store_cli(argv)
            assert code == 1 and "[reef.bad-ref]" in err, f"failed on {argv}"

    # 3. Record having its own derivations/<rec>/ or records/<rec>/ directory warns in show().
    s_own = Store.init(tmp_path / "record_own_idx")
    g_own = s_own.put_bytes(b"module @own {}\n")
    r_own = s_own.add_record(g_own, "evidence", make_trusted_producer("ok"), start_ms=1)
    dummy_rec = s_own.put_bytes(
        encode_canonical_json(
            make_record(r_own, "evidence", make_trusted_producer("ok"), start_ms=2)
        )
    )
    s_own.put_marker(s_own.root / "records" / r_own / dummy_rec)
    sh_own = s_own.show(r_own)
    assert sh_own.object_type == "record"
    assert any(
        w.kind == "reef.bad-marker" and f"records/{r_own}" in w.message for w in sh_own.warnings
    )

    # 4. Unknown-kind record valid in two matching indexes does NOT emit stray warning in show().
    s_multi = Store.init(tmp_path / "unknown_multi")
    gm = s_multi.put_bytes(b"module @gm {}\n")
    multi_sha = s_multi.put_bytes(
        encode_canonical_json({"goal": gm, "kind": "future-multi", "name": "multi-k", "version": 9})
    )
    s_multi.put_marker(s_multi.root / "names" / "multi-k" / multi_sha)
    s_multi.put_marker(s_multi.root / "records" / gm / multi_sha)
    sh_multi = s_multi.show(multi_sha)
    assert sh_multi.object_type == "unknown-record"
    assert not any(w.kind == "reef.bad-marker" for w in sh_multi.warnings)


def test_unnamed_recorded_goal_hash_mismatch_and_show_edge_cases(tmp_path: Path) -> None:
    # Tamper an unnamed goal reachable only via records/<g>/: tree/eval/leaves fail exit 1.
    s_tamper = Store.init(tmp_path / "tamper_unnamed_rec")
    ug = s_tamper.put_bytes(b"module @unnamed_recorded {}\n")
    s_tamper.add_record(ug, "claim-holds", make_trusted_producer("ok"), start_ms=1)
    s_tamper.object_path(ug).write_bytes(b"tampered\n")
    for argv in (
        ["tree", str(s_tamper.root)],
        ["eval", str(s_tamper.root)],
        ["leaves", str(s_tamper.root)],
    ):
        code, _, err = _run_store_cli(argv)
        assert code == 1
        assert "[reef.hash-mismatch]" in err

    # Add file whose basename contains a newline and verify show <add_sha> escapes source:.
    s_show = Store.init(tmp_path / "show_edges")
    nl_file = tmp_path / "line1\nline2.mlir"
    nl_file.write_bytes(b"module @nl {}\n")
    add_res = s_show.add_file(nl_file, name="nl-goal")
    c_sa, o_sa, e_sa = _run_store_cli(["show", str(s_show.root), add_res.add_sha])
    assert c_sa == 0 and e_sa == ""
    sa_kv = dict(line.split(": ", 1) for line in o_sa.splitlines())
    assert sa_kv["source"] == r"line1\nline2.mlir"

    # Derivation with producer.name != producer.tool.name displays tool line/token in show.
    sub_g = s_show.put_bytes(b"module @sub_g {}\n")
    deriv_sha, _, _ = s_show.add_derivation(
        add_res.goal,
        "split-step",
        "exact",
        make_tool_producer(
            "custom-splitter",
            ["sea-opt", "--split"],
            "sea-opt",
            "sea-opt 0.12.0",
            "a" * 64,
        ),
        [SubgoalInput("part", goal_sha=sub_g)],
    )
    c_sd, o_sd, e_sd = _run_store_cli(["show", str(s_show.root), deriv_sha])
    assert c_sd == 0 and e_sd == ""
    sd_kv = dict(line.split(": ", 1) for line in o_sd.splitlines())
    assert sd_kv["producer"] == "tool:custom-splitter"
    assert sd_kv["tool"] == "sea-opt"
    c_sg, o_sg, _ = _run_store_cli(["show", str(s_show.root), add_res.goal])
    assert c_sg == 0
    assert any(
        line.startswith("derivation: ") and "tool=sea-opt" in line for line in o_sg.splitlines()
    )


def test_lint_warns_when_classified_record_used_as_goal(tmp_path: Path) -> None:
    s = Store.init(tmp_path / "rec_as_goal")
    gf = tmp_path / "g.mlir"
    gf.write_bytes(b"module @g {}\n")
    g = s.add_file(gf, name="g").goal
    rec_sha = s.add_record(g, "claim-holds", make_trusted_producer("ok"), start_ms=1)

    # Resolving a claim record as a goal refuses with clear wording (no "record record").
    c_bad, _, e_bad = _run_store_cli(["eval", str(s.root), rec_sha])
    assert c_bad == 1
    assert "[reef.bad-ref]" in e_bad
    assert "is a record, not a goal artifact" in e_bad
    assert "record record" not in e_bad

    # Passing a classified record's object file as a subgoal to derive triggers a lint warning
    # (exit 6) while remaining importable because it is a warning rather than an error.
    c_drv, _, _ = _run_store_cli(
        [
            "derive",
            str(s.root),
            "g",
            "--relation=r",
            "--support=context",
            "--manual=m",
            "--note=n",
            f"p={s.object_path(rec_sha)}",
        ]
    )
    assert c_drv == 0
    c_lint, o_lint, e_lint = _run_store_cli(["lint", str(s.root)])
    assert c_lint == 6
    assert o_lint.strip() == "lint: 1 findings"
    assert "Warning:" in e_lint
    assert "[reef.record-as-goal]" in e_lint
    assert rec_sha in e_lint
    assert "classified record" in e_lint
    lint_findings = s.lint()
    assert all(f.level == "warning" and f.kind == "reef.record-as-goal" for f in lint_findings)

    dst = Store.init(tmp_path / "rec_as_goal_imp")
    dst.import_from(s.root)
    assert any(f.level == "warning" and rec_sha in f.message for f in dst.lint())
