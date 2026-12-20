"""Tests for Store.lint() diagnostics and Store.import_from() union merge."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from sea_reef.canonical import encode_canonical_json, sha256_bytes
from sea_reef.errors import ReefError
from sea_reef.records import (
    make_derivation_record,
    make_manual_producer,
    make_record,
    make_trusted_producer,
)
from sea_reef.store import Store, SubgoalInput


def test_lint_clean_and_raw_json_artifacts_not_parsed_as_records(tmp_path: Path) -> None:
    store = Store.init(tmp_path / "reef")
    goal_file = tmp_path / "data.json"
    # Raw artifact happens to be JSON with floats and non-ASCII keys, or malformed JSON.
    goal_file.write_bytes(b'{"caf\xc3\xa9": 1.5, "bad": [}\n')
    res = store.add_file(goal_file, name="data")

    sub_file = tmp_path / "sub.json"
    sub_file.write_bytes(b'{"float_payload": 3.14}\n')
    prod = make_trusted_producer("artifact-test")
    store.add_derivation("data", "split", "exact", prod, [SubgoalInput(role="part", path=sub_file)])
    store.add_record(res.goal, "evidence", prod, start_ms=1)

    assert store.lint() == []


def test_lint_reports_every_finding_kind(tmp_path: Path) -> None:
    # 1. hash-mismatch
    s_hash = Store.init(tmp_path / "s_hash")
    sha = s_hash.put_bytes(b"original")
    s_hash.object_path(sha).write_bytes(b"corrupt")
    assert any(f.kind == "reef.hash-mismatch" for f in s_hash.lint())

    # 2. missing-object (marker without object)
    s_missing = Store.init(tmp_path / "s_missing")
    g_sha = s_missing.put_bytes(b"goal")
    missing_rec_sha = sha256_bytes(b"missing-rec")
    s_missing.put_marker(s_missing.root / "records" / g_sha / missing_rec_sha)
    assert any(f.kind == "reef.missing-object" for f in s_missing.lint())
    with pytest.raises(ReefError) as exc_missing:
        s_missing.get_records(g_sha)
    assert exc_missing.value.kind == "reef.missing-object"

    # 3. bad-marker (non-empty marker + wrong goal bucket + wrong kind)
    s_marker = Store.init(tmp_path / "s_marker")
    g1 = s_marker.put_bytes(b"g1")
    rec_g1 = make_record(g1, "evidence", make_manual_producer("u", "n"), start_ms=1)
    rec_g1_sha, _ = s_marker.put_record(rec_g1)
    # Non-empty marker.
    bad_m = s_marker.root / "records" / g1 / rec_g1_sha
    bad_m.parent.mkdir(parents=True, exist_ok=True)
    bad_m.write_bytes(b"not-empty")
    assert any(f.kind == "reef.bad-marker" for f in s_marker.lint())
    # Wrong goal bucket.
    s_marker2 = Store.init(tmp_path / "s_marker2")
    g1b = s_marker2.put_bytes(b"g1")
    g2b = s_marker2.put_bytes(b"g2")
    rec_g1b_sha, _ = s_marker2.put_record(
        make_record(g1b, "evidence", make_manual_producer("u", "n"), start_ms=1)
    )
    s_marker2.put_marker(s_marker2.root / "records" / g2b / rec_g1b_sha)
    assert any(f.kind == "reef.bad-marker" for f in s_marker2.lint())
    # Wrong kind in derivations/.
    s_marker3 = Store.init(tmp_path / "s_marker3")
    g3 = s_marker3.put_bytes(b"g3")
    rec_g3_sha, _ = s_marker3.put_record(
        make_record(g3, "evidence", make_manual_producer("u", "n"), start_ms=1)
    )
    s_marker3.put_marker(s_marker3.root / "derivations" / g3 / rec_g3_sha)
    assert any(f.kind == "reef.bad-marker" for f in s_marker3.lint())

    # 4. bad-record (non-canonical / wrong-schema record JSON dict)
    s_badrec = Store.init(tmp_path / "s_badrec")
    gb = s_badrec.put_bytes(b"gb")
    bad_rec_sha = s_badrec.put_bytes(
        encode_canonical_json({"goal": gb, "kind": "record", "version": 1})
    )
    s_badrec.put_marker(s_badrec.root / "records" / gb / bad_rec_sha)
    assert any(f.kind == "reef.bad-record" for f in s_badrec.lint())

    # 5. bad-derivation (empty subgoals)
    s_badderiv = Store.init(tmp_path / "s_badderiv")
    gd = s_badderiv.put_bytes(b"gd")
    bad_deriv_obj = make_derivation_record(
        gd,
        "split",
        "exact",
        make_trusted_producer("t"),
        [{"role": "p", "goal": sha256_bytes(b"sub"), "fields": {}}],
    )
    bad_deriv_obj["subgoals"] = []
    bad_deriv_sha = s_badderiv.put_bytes(encode_canonical_json(bad_deriv_obj))
    s_badderiv.put_marker(s_badderiv.root / "derivations" / gd / bad_deriv_sha)
    assert any(f.kind == "reef.bad-derivation" for f in s_badderiv.lint())

    # 6. unknown-record
    s_unk = Store.init(tmp_path / "s_unk")
    gu = s_unk.put_bytes(b"gu")
    unk_sha = s_unk.put_bytes(encode_canonical_json({"kind": "future", "version": 1, "goal": gu}))
    s_unk.put_marker(s_unk.root / "records" / gu / unk_sha)
    unk_findings = s_unk.lint()
    assert len(unk_findings) == 1
    assert unk_findings[0].kind == "reef.unknown-record"
    assert unk_findings[0].level == "warning"

    # 7. dangling reference
    s_dang = Store.init(tmp_path / "s_dang")
    gdg = s_dang.put_bytes(b"gdg")
    missing_out_sha = sha256_bytes(b"absent-output")
    dang_rec = make_record(
        gdg,
        "evidence",
        make_trusted_producer("t"),
        outputs={"log": missing_out_sha},
        start_ms=1,
    )
    dang_sha, _ = s_dang.put_record(dang_rec)
    s_dang.put_marker(s_dang.root / "records" / gdg / dang_sha)
    assert any(f.kind == "reef.dangling" for f in s_dang.lint())

    # 8. cycle + 9. ambiguous-name
    s_cyc = Store.init(tmp_path / "s_cyc")
    f1 = tmp_path / "f1.mlir"
    f2 = tmp_path / "f2.mlir"
    f1.write_bytes(b"one\n")
    f2.write_bytes(b"two\n")
    r1 = s_cyc.add_file(f1, name="shared")
    r2 = s_cyc.add_file(f2, name="shared")
    prod = make_trusted_producer("t")
    s_cyc.add_derivation(r1.goal, "step", "proves", prod, [SubgoalInput("n", goal_sha=r2.goal)])
    s_cyc.add_derivation(r2.goal, "step", "proves", prod, [SubgoalInput("n", goal_sha=r1.goal)])
    cyc_kinds = {f.kind for f in s_cyc.lint()}
    assert "reef.cycle" in cyc_kinds
    assert "reef.ambiguous-name" in cyc_kinds


def test_import_union_merge_unknown_preservation_and_corruption_rejection(tmp_path: Path) -> None:
    dest = Store.init(tmp_path / "dest")
    src = Store.init(tmp_path / "src")

    f_common = tmp_path / "common.mlir"
    f_common.write_bytes(b"common\n")
    common_dest = dest.add_file(f_common, name="common")
    src.add_file(f_common, name="common")

    f_extra = tmp_path / "extra.mlir"
    f_extra.write_bytes(b"extra\n")
    extra_res = src.add_file(f_extra, name="extra")
    src.add_record(
        extra_res.goal,
        "claim-holds",
        make_manual_producer("bob", "ok"),
        start_ms=10,
    )

    # Unknown record (canonically encoded) in src must be preserved verbatim.
    unknown_raw = encode_canonical_json({"goal": extra_res.goal, "kind": "vnext", "version": 1})
    unknown_sha = src.put_bytes(unknown_raw)
    src.put_marker(src.root / "records" / extra_res.goal / unknown_sha)

    # Stray file in src/tmp/ must be skipped.
    (src.root / "tmp" / "partial.tmp").write_bytes(b"incomplete")

    result = dest.import_from(src.root)
    assert result.objects_copied >= 3
    assert result.objects_existing >= 1
    assert result.markers_copied >= 2
    assert list((dest.root / "tmp").iterdir()) == []
    assert dest.object_path(unknown_sha).read_bytes() == unknown_raw
    assert dest.resolve_ref("common") == common_dest.goal
    assert dest.resolve_ref("extra") == extra_res.goal
    lint_findings = dest.lint()
    assert [f.kind for f in lint_findings] == ["reef.unknown-record"]

    # Idempotent re-import.
    result2 = dest.import_from(src.root)
    assert result2.objects_copied == 0
    assert result2.markers_copied == 0

    # Corrupt object in another source rejects import without modifying dest.
    bad_src = Store.init(tmp_path / "bad_src")
    new_sha = bad_src.put_bytes(b"clean-before-tamper")
    bad_src.object_path(new_sha).write_bytes(b"tampered!")
    extra_good_sha = bad_src.put_bytes(b"should-not-be-copied")
    with pytest.raises(ReefError) as exc_hash:
        dest.import_from(bad_src.root)
    assert exc_hash.value.kind == "reef.hash-mismatch"
    assert not dest.object_path(extra_good_sha).exists()

    # Missing marker target in source rejects import.
    dangling_src = Store.init(tmp_path / "dangling_src")
    g_sha = dangling_src.put_bytes(b"goal-only")
    dangling_src.put_marker(dangling_src.root / "records" / g_sha / sha256_bytes(b"absent"))
    with pytest.raises(ReefError) as exc_missing:
        dest.import_from(dangling_src.root)
    assert exc_missing.value.kind == "reef.missing-object"
    assert json.loads((dest.root / "reef.json").read_text(encoding="utf-8")) == {
        "format": "sea-reef",
        "version": 1,
    }


def test_import_marker_target_only_in_dest_verifies_dest_integrity(tmp_path: Path) -> None:
    # Valid target only in dest succeeds.
    dest = Store.init(tmp_path / "dest")
    src = Store.init(tmp_path / "src")
    g_sha = dest.put_bytes(b"shared-goal\n")
    rec_sha, _ = dest.put_record(
        make_record(g_sha, "evidence", make_trusted_producer("dest-only"), start_ms=1)
    )
    src.put_marker(src.root / "records" / g_sha / rec_sha)

    res = dest.import_from(src.root)
    assert res.markers_copied == 1
    assert (dest.root / "records" / g_sha / rec_sha).is_file()

    # Corrupt target in dest rejects import before copying markers.
    dest_bad = Store.init(tmp_path / "dest_bad")
    g2_sha = dest_bad.put_bytes(b"g2\n")
    rec2_sha, _ = dest_bad.put_record(
        make_record(g2_sha, "evidence", make_trusted_producer("dest-bad"), start_ms=1)
    )
    dest_bad.object_path(rec2_sha).write_bytes(b"corrupted-in-dest")
    src2 = Store.init(tmp_path / "src2")
    src2.put_marker(src2.root / "records" / g2_sha / rec2_sha)

    with pytest.raises(ReefError) as exc_corrupt:
        dest_bad.import_from(src2.root)
    assert exc_corrupt.value.kind == "reef.hash-mismatch"
    assert not (dest_bad.root / "records" / g2_sha / rec2_sha).exists()

    # Symlinked target in dest rejects import before copying markers.
    dest_sym = Store.init(tmp_path / "dest_sym")
    g3_sha = dest_sym.put_bytes(b"g3\n")
    rec3_obj = make_record(g3_sha, "evidence", make_trusted_producer("dest-sym"), start_ms=1)
    rec3_bytes = encode_canonical_json(rec3_obj)
    rec3_sha = sha256_bytes(rec3_bytes)
    outside = tmp_path / "outside_rec"
    outside.write_bytes(rec3_bytes)
    sym_target = dest_sym.object_path(rec3_sha)
    sym_target.parent.mkdir(parents=True, exist_ok=True)
    sym_target.symlink_to(outside)

    src3 = Store.init(tmp_path / "src3")
    src3.put_marker(src3.root / "records" / g3_sha / rec3_sha)
    with pytest.raises(ReefError) as exc_sym:
        dest_sym.import_from(src3.root)
    assert exc_sym.value.kind == "reef.hash-mismatch"
    assert not (dest_sym.root / "records" / g3_sha / rec3_sha).exists()


def test_import_rejects_bad_markers_noncanonical_and_dangling_refs_before_copy(
    tmp_path: Path,
) -> None:
    prod = make_trusted_producer("imp")

    # 1. Source marker in wrong goal bucket -> reef.bad-marker, nothing copied.
    dest1 = Store.init(tmp_path / "d1")
    src1 = Store.init(tmp_path / "s1")
    g1 = src1.put_bytes(b"g1")
    g2 = src1.put_bytes(b"g2")
    rec_sha, _ = src1.put_record(make_record(g1, "evidence", prod, start_ms=1))
    src1.put_marker(src1.root / "records" / g2 / rec_sha)
    with pytest.raises(ReefError) as exc1:
        dest1.import_from(src1.root)
    assert exc1.value.kind == "reef.bad-marker"
    assert not dest1.object_path(g1).exists()

    # 2. Source marker with wrong kind (record marker in derivations/) -> reef.bad-marker.
    dest2 = Store.init(tmp_path / "d2")
    src2 = Store.init(tmp_path / "s2")
    ga = src2.put_bytes(b"ga")
    ra_sha, _ = src2.put_record(make_record(ga, "evidence", prod, start_ms=1))
    src2.put_marker(src2.root / "derivations" / ga / ra_sha)
    with pytest.raises(ReefError) as exc2:
        dest2.import_from(src2.root)
    assert exc2.value.kind == "reef.bad-marker"
    assert not dest2.object_path(ga).exists()

    # 3. Source marker pointing to non-canonical v1 record -> reef.bad-marker;
    #    canonical JSON with invalid v1 schema -> reef.bad-record.
    dest3 = Store.init(tmp_path / "d3")
    src3 = Store.init(tmp_path / "s3")
    gb = src3.put_bytes(b"gb")
    nc_raw = encode_canonical_json(make_record(gb, "evidence", prod, start_ms=1)).replace(
        b":", b": "
    )
    nc_sha = src3.put_bytes(nc_raw)
    src3.put_marker(src3.root / "records" / gb / nc_sha)
    with pytest.raises(ReefError) as exc3:
        dest3.import_from(src3.root)
    assert exc3.value.kind == "reef.bad-marker"
    assert not dest3.object_path(gb).exists()

    dest3b = Store.init(tmp_path / "d3b")
    src3b = Store.init(tmp_path / "s3b")
    gb2 = src3b.put_bytes(b"gb2")
    bad_v1 = encode_canonical_json(
        {"goal": gb2, "kind": "record", "reading": "evidence", "version": 1}
    )
    bad_v1_sha = src3b.put_bytes(bad_v1)
    src3b.put_marker(src3b.root / "records" / gb2 / bad_v1_sha)
    with pytest.raises(ReefError) as exc3b:
        dest3b.import_from(src3b.root)
    assert exc3b.value.kind == "reef.bad-record"
    assert not dest3b.object_path(gb2).exists()

    # 4. Source marker with dangling referenced output -> reef.dangling.
    dest4 = Store.init(tmp_path / "d4")
    src4 = Store.init(tmp_path / "s4")
    gc = src4.put_bytes(b"gc")
    dang_sha, _ = src4.put_record(
        make_record(gc, "evidence", prod, outputs={"out": sha256_bytes(b"missing")}, start_ms=1)
    )
    src4.put_marker(src4.root / "records" / gc / dang_sha)
    with pytest.raises(ReefError) as exc4:
        dest4.import_from(src4.root)
    assert exc4.value.kind == "reef.dangling"
    assert not dest4.object_path(gc).exists()


def test_lint_and_resolve_reject_symlinked_index_and_bucket_dirs(tmp_path: Path) -> None:
    external_dir = tmp_path / "external"
    external_dir.mkdir()
    # Put a bad/invalid directory inside external_dir to ensure lint does NOT traverse into it.
    (external_dir / "bad-entry").write_text("should not be visited", encoding="utf-8")

    for index_name in ("names", "derivations", "records"):
        store = Store.init(tmp_path / f"sym_{index_name}")
        target = store.root / index_name
        target.rmdir()
        target.symlink_to(external_dir)
        findings = store.lint()
        assert len(findings) == 1
        assert findings[0].kind == "reef.bad-store"
        assert findings[0].level == "error"

    # Symlinked objects/<aa> bucket directory.
    store_b = Store.init(tmp_path / "sym_bucket")
    sample_sha = sha256_bytes(b"bucket-target")
    bucket_ext = tmp_path / "bucket_ext"
    bucket_ext.mkdir()
    (bucket_ext / sample_sha[2:]).write_bytes(b"bucket-target")
    bucket_link = store_b.root / "objects" / sample_sha[:2]
    bucket_link.symlink_to(bucket_ext)

    findings_b = store_b.lint()
    assert len(findings_b) == 1
    assert findings_b[0].kind == "reef.bad-store"

    with pytest.raises(ReefError) as exc_ref:
        store_b.resolve_ref(sample_sha[:8])
    assert exc_ref.value.kind == "reef.bad-store"


def test_lint_canonical_stray_markers_stale_tmp_self_cycle_and_check_paths(
    tmp_path: Path,
) -> None:
    import io

    from sea_reef.cli import main as cli_main

    def run_cli(argv: list[str]) -> tuple[int, str, str]:
        out = io.StringIO()
        err = io.StringIO()
        code = cli_main(argv, stdout=out, stderr=err)
        return code, out.getvalue(), err.getvalue()

    # 1. Non-canonical & 5000-deep objects behind markers yield reef.bad-marker (skipped warning
    #    on show/export, error on lint/import); canonical invalid v1 schema yields reef.bad-record.
    s_nc = Store.init(tmp_path / "nc_unk")
    g_nc = s_nc.put_bytes(b"module @nc {}\n")
    nc_unk_raw = b'{"version":2, "kind":"record", "goal":"' + g_nc.encode("ascii") + b'"}\n'
    nc_sha = s_nc.put_bytes(nc_unk_raw)
    s_nc.put_marker(s_nc.root / "records" / g_nc / nc_sha)

    assert any(f.kind == "reef.bad-marker" for f in s_nc.lint())
    for cmd in ("show", "export"):
        target = [cmd, str(s_nc.root), nc_sha if cmd == "show" else g_nc]
        c, o, e = run_cli(target)
        assert c == 0 and "[reef.bad-marker]" in e and "skipped" in e
        if cmd == "show":
            assert "kind: artifact" in o
    dest_nc = Store.init(tmp_path / "dest_nc")
    with pytest.raises(ReefError) as exc_imp_nc:
        dest_nc.import_from(s_nc.root)
    assert exc_imp_nc.value.kind == "reef.bad-marker"

    # 5000-deep nesting does not raise RecursionError; treated as non-record (reef.bad-marker).
    s_d5000 = Store.init(tmp_path / "d5000")
    gd5000 = s_d5000.put_bytes(b"module @d5000 {}\n")
    deep_5000_raw = (
        b'{"goal":"'
        + gd5000.encode("ascii")
        + b'","kind":"future","payload":'
        + (b"[" * 5000)
        + b"1"
        + (b"]" * 5000)
        + b',"version":99}\n'
    )
    d5000_sha = s_d5000.put_bytes(deep_5000_raw)
    s_d5000.put_marker(s_d5000.root / "records" / gd5000 / d5000_sha)
    assert any(f.kind == "reef.bad-marker" for f in s_d5000.lint())
    for cmd in ("show", "export"):
        c, o, e = run_cli([cmd, str(s_d5000.root), d5000_sha if cmd == "show" else gd5000])
        assert c == 0 and "[reef.bad-marker]" in e
        if cmd == "show":
            assert "kind: artifact" in o
    with pytest.raises(ReefError) as exc_d5000:
        dest_nc.import_from(s_d5000.root)
    assert exc_d5000.value.kind == "reef.bad-marker"

    # Canonical invalid v1 schema under matching marker fails reads, lint, and import.
    s_bv1 = Store.init(tmp_path / "bad_v1_schema")
    gbv = s_bv1.put_bytes(b"module @bv1 {}\n")
    bv1_sha = s_bv1.put_bytes(encode_canonical_json({"goal": gbv, "kind": "record", "version": 1}))
    s_bv1.put_marker(s_bv1.root / "records" / gbv / bv1_sha)
    assert any(f.kind == "reef.bad-record" for f in s_bv1.lint())
    for cmd in ("show", "export"):
        c, _, e = run_cli([cmd, str(s_bv1.root), bv1_sha if cmd == "show" else gbv])
        assert c == 1 and "[reef.bad-record]" in e
    with pytest.raises(ReefError) as exc_bv1:
        dest_nc.import_from(s_bv1.root)
    assert exc_bv1.value.kind == "reef.bad-record"

    # 2. Stray non-record markers (`touch records/<g>/<g>`, `derivations/<g>/<g>`)
    #    skip with warning.
    s_stray = Store.init(tmp_path / "stray")
    gf = tmp_path / "g_stray.mlir"
    gf.write_bytes(b"module @stray {}\n")
    gs = s_stray.add_file(gf, name="gstray").goal
    (s_stray.root / "records" / gs).mkdir(parents=True, exist_ok=True)
    (s_stray.root / "records" / gs / gs).touch()
    (s_stray.root / "derivations" / gs).mkdir(parents=True, exist_ok=True)
    (s_stray.root / "derivations" / gs / gs).touch()

    for args in (
        ["show", str(s_stray.root), gs],
        ["tree", str(s_stray.root), gs],
        ["leaves", str(s_stray.root), gs],
        ["export", str(s_stray.root), gs],
        ["eval", str(s_stray.root), gs],
    ):
        c, _o, e = run_cli(args)
        expected_code = 3 if args[0] == "eval" else 0
        assert c == expected_code
        assert "[reef.bad-marker]" in e
        assert f"records/{gs}/{gs}" in e
        assert "skipped" in e

    c_lint, _, e_lint = run_cli(["lint", str(s_stray.root)])
    assert c_lint == 6 and "[reef.bad-marker]" in e_lint
    assert "skipped" not in e_lint
    with pytest.raises(ReefError) as exc_imp_stray:
        dest_nc.import_from(s_stray.root)
    assert exc_imp_stray.value.kind == "reef.bad-marker"

    # Bad marker under names/foo/<bad> still warns when resolving 'foo' fails!
    (s_stray.root / "names" / "foo").mkdir(parents=True, exist_ok=True)
    (s_stray.root / "names" / "foo" / ("e" * 64)).write_bytes(b"garbage")
    c_fn, _, e_fn = run_cli(["show", str(s_stray.root), "foo"])
    assert c_fn == 1
    assert "[reef.bad-marker]" in e_fn
    assert "names/foo/" in e_fn and "skipped" in e_fn
    assert "[reef.dangling]" in e_fn

    c_fe, _, e_fe = run_cli(["eval", str(s_stray.root), "foo"])
    assert c_fe == 1
    assert "[reef.bad-marker]" in e_fe
    assert "[reef.dangling]" in e_fe

    # 3. Stale tmp/run-stale directory reported as reef.stale-tmp by lint (exit 6).
    s_tmp = Store.init(tmp_path / "stale_tmp")
    stale_dir = s_tmp.root / "tmp" / "run-stale"
    stale_dir.mkdir()
    before_tmp = sorted(p.relative_to(s_tmp.root).as_posix() for p in s_tmp.root.rglob("*"))
    c_st, _, e_st = run_cli(["lint", str(s_tmp.root)])
    assert c_st == 6
    assert "[reef.stale-tmp]" in e_st
    assert "tmp/run-stale" in e_st
    assert "(may belong to a running command)" in e_st
    after_tmp = sorted(p.relative_to(s_tmp.root).as_posix() for p in s_tmp.root.rglob("*"))
    assert before_tmp == after_tmp

    # 4. Self-cycle (`g -> g`) detected by lint().
    s_self = Store.init(tmp_path / "self_cycle")
    gsf = s_self.put_bytes(b"module @self {}\n")
    s_self.add_derivation(
        gsf,
        "self-step",
        "proves",
        make_trusted_producer("self"),
        [SubgoalInput("loop", goal_sha=gsf)],
    )
    assert any(f.kind == "reef.cycle" for f in s_self.lint())

    # 5. lint --check-paths reports local-path objects without modifying store or exit code.
    s_paths = Store.init(tmp_path / "check_paths")
    g_clean = s_paths.put_bytes(b"// https://example.com/a/b\nmodule @clean {}\n")
    s_paths.add_record(
        g_clean,
        "claim-holds",
        make_manual_producer("u", "rel=out/cov.json"),
        start_ms=1,
    )
    g_leak = s_paths.put_bytes(b"// clean artifact\nmodule @leak {}\n")
    leak_out = s_paths.put_bytes(b"profile at /tmp/secret/profile.json and ~/home/cfg\n")
    rec_leak = s_paths.add_record(
        g_leak,
        "evidence",
        {
            "type": "tool",
            "name": "tool",
            "argv": ["tool", "--out=/opt/build/out.txt", "file:///var/tmp/x.log"],
            "tool": {"name": "tool", "version": "1.0", "sha256": "a" * 64},
        },
        output_shas={"stdout": leak_out},
        start_ms=2,
    )
    c_cp, o_cp, e_cp = run_cli(["lint", str(s_paths.root), "--check-paths"])
    assert c_cp == 0 and e_cp == ""
    assert "lint: ok" in o_cp
    assert f"path-check: {leak_out}" in o_cp
    assert f"path-check: {rec_leak}" in o_cp
    assert f"path-check: {g_clean}" not in o_cp
    assert f"path-check: {g_leak}" not in o_cp

    c_cpj, o_cpj, _ = run_cli(["lint", str(s_paths.root), "--check-paths", "--format=jsonl"])
    assert c_cpj == 0
    cpj_objs = [json.loads(line) for line in o_cpj.splitlines()]
    path_objs = [o for o in cpj_objs if o["kind"] == "lint.path"]
    assert {o["sha256"] for o in path_objs} == {leak_out, rec_leak}


def test_lint_check_paths_edge_cases_store_immutability_and_unknown_sha(
    tmp_path: Path,
) -> None:
    store = Store.init(tmp_path / "r3_lint")
    g_edge = store.put_bytes(b"module @edge {}\n")
    a_tilde = store.put_bytes(b"see ~/proj/a for details\n")
    a_utf8 = store.put_bytes("user file /home/josé/work/x.mlir and ~bob/notes\n".encode())
    a_ansi = store.put_bytes(b"\x1b[31m /tmp/ansi/path\x1b[0m\n")
    a_straddle = store.put_bytes((b" " * 65530) + b"/tmp/straddle/boundary.mlir\n")

    store.add_record(
        g_edge,
        "evidence",
        make_manual_producer("u", "edge cases"),
        output_shas={
            "tilde": a_tilde,
            "utf8": a_utf8,
            "ansi": a_ansi,
            "straddle": a_straddle,
        },
        start_ms=1,
    )

    def _snapshot(root: Path) -> dict[str, bytes | None]:
        return {
            p.relative_to(root).as_posix(): (p.read_bytes() if p.is_file() else None)
            for p in sorted(root.rglob("*"))
        }

    before = _snapshot(store.root)
    assert store.lint() == []
    assert _snapshot(store.root) == before

    matches = {m.sha: m.paths for m in store.scan_paths()}
    assert _snapshot(store.root) == before
    assert matches[a_tilde] == ("~/proj/a",)
    assert matches[a_utf8] == ("/home/josé/work/x.mlir", "~bob/notes")
    assert matches[a_ansi] == ("/tmp/ansi/path",)
    assert matches[a_straddle] == ("/tmp/straddle/boundary.mlir",)

    # reef.unknown-record includes the object SHA in lint findings and read warnings
    g_unk = store.put_bytes(b"module @unk {}\n")
    unk_sha = store.put_bytes(
        encode_canonical_json({"goal": g_unk, "kind": "future", "version": 99})
    )
    store.put_marker(store.root / "records" / g_unk / unk_sha)
    unk_findings = [f for f in store.lint() if f.kind == "reef.unknown-record"]
    assert len(unk_findings) == 1
    assert f"object {unk_sha}: " in unk_findings[0].message
    show_unk = store.show(unk_sha)
    assert any(
        w.kind == "reef.unknown-record" and f"object {unk_sha}: " in w.message
        for w in show_unk.warnings
    )


def test_lint_check_paths_chunk_straddle_caps_and_single_hash_pass(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import io

    from sea_reef.cli import main as cli_main

    store = Store.init(tmp_path / "check_paths_hardening")
    # Chunk boundary at 65536 without whitespace: quote delimiter keeps path intact
    delim_straddle = store.put_bytes((b"x" * 65520) + b'"/home/carol/q/straddle_path.mlir"\n')
    # Delimiter-free >64 KiB token followed later by a delimited path
    long_tok = store.put_bytes((b"y" * 70000) + b" /opt/after_long/file.txt\n")
    # Base64-like object with >64 paths and >512 char path token
    many_paths = " ".join(f"+/d{i}/f{i}" for i in range(100))
    huge_path = "/seg/" + "/".join(f"sub{i}" for i in range(120))
    capped = store.put_bytes(f"{many_paths} {huge_path}\n".encode("ascii"))

    g = store.put_bytes(b"module @cp {}\n")
    store.add_record(
        g,
        "evidence",
        make_manual_producer("u", "cp"),
        output_shas={"a": delim_straddle, "b": long_tok, "c": capped},
        start_ms=1,
    )

    matches = {m.sha: m for m in store.scan_paths()}
    assert matches[delim_straddle].paths == ("/home/carol/q/straddle_path.mlir",)
    assert matches[delim_straddle].truncated is False
    assert matches[long_tok].paths == ("/opt/after_long/file.txt",)
    assert matches[long_tok].truncated is False
    assert len(matches[capped].paths) == 64
    assert all(len(p) <= 512 for p in matches[capped].paths)
    assert matches[capped].truncated is True

    scan_calls = 0
    orig_scan = Store._scan_objects_for_lint

    def spy_scan(self: Store) -> tuple[set[str], set[str], list[Any]]:
        nonlocal scan_calls
        scan_calls += 1
        return orig_scan(self)

    from typing import Any

    monkeypatch.setattr(Store, "_scan_objects_for_lint", spy_scan)
    out = io.StringIO()
    err = io.StringIO()
    code = cli_main(["lint", str(store.root), "--check-paths"], stdout=out, stderr=err)
    assert code == 0 and err.getvalue() == ""
    assert scan_calls == 1
    assert f"path-check: {delim_straddle}" in out.getvalue()

    # Additional --check-paths straddle & truncation boundaries:
    s_edge = Store.init(tmp_path / "cp_edge")
    ge = s_edge.put_bytes(b"module @edge {}\n")
    # 1. Filler right across 64 KiB boundary ending in //q/r must NOT invent fake '/q/r'
    false_slash = s_edge.put_bytes((b"x" * 65535) + b"//q/r\n")
    # 2. Filler with '=' right before straddling path must preserve the full path whole
    eq_straddle = s_edge.put_bytes((b"x" * 65520) + b"=/home/carol/q/stuvwxyz\n")
    # 3. Single >512 char path (< 64 paths) -> truncated=True and capped at 512
    single_long = s_edge.put_bytes(("/a/" + "z" * 600 + "\n").encode("ascii"))
    # 4. Exactly 64 paths -> truncated=False; 65 distinct paths -> truncated=True
    exact_64 = s_edge.put_bytes(" ".join(f"/p{i}/f{i}" for i in range(64)).encode("ascii") + b"\n")
    over_65 = s_edge.put_bytes(" ".join(f"/q{i}/f{i}" for i in range(65)).encode("ascii") + b"\n")
    s_edge.add_record(
        ge,
        "evidence",
        make_manual_producer("u", "edge"),
        output_shas={
            "fs": false_slash,
            "eq": eq_straddle,
            "sl": single_long,
            "e64": exact_64,
            "o65": over_65,
        },
        start_ms=1,
    )
    edge_matches = {m.sha: m for m in s_edge.scan_paths()}
    assert false_slash not in edge_matches
    assert edge_matches[eq_straddle].paths == ("/home/carol/q/stuvwxyz",)
    assert edge_matches[eq_straddle].truncated is False
    assert len(edge_matches[single_long].paths) == 1
    assert len(edge_matches[single_long].paths[0]) == 512
    assert edge_matches[single_long].truncated is True
    assert len(edge_matches[exact_64].paths) == 64 and edge_matches[exact_64].truncated is False
    assert len(edge_matches[over_65].paths) == 64 and edge_matches[over_65].truncated is True

    out_ej = io.StringIO()
    err_ej = io.StringIO()
    c_ej = cli_main(
        ["lint", str(s_edge.root), "--check-paths", "--format=jsonl"], stdout=out_ej, stderr=err_ej
    )
    assert c_ej == 0 and err_ej.getvalue() == ""
    import json

    lp_by_sha = {
        obj["sha256"]: obj
        for obj in (json.loads(line) for line in out_ej.getvalue().splitlines())
        if obj.get("kind") == "lint.path"
    }
    assert lp_by_sha[single_long]["truncated"] is True
    assert " truncated=true" in lp_by_sha[single_long]["text"]
    assert lp_by_sha[exact_64]["truncated"] is False
    assert "truncated=true" not in lp_by_sha[exact_64]["text"]
    assert lp_by_sha[over_65]["truncated"] is True

    # 5. Objects exceeding _MAX_PATH_SCAN_BYTES emit reef.check-paths-skipped warning.
    import sea_reef.store as store_mod

    with monkeypatch.context() as mp:
        mp.setattr(store_mod, "_MAX_PATH_SCAN_BYTES", 256)
        out_big = io.StringIO()
        err_big = io.StringIO()
        c_big = cli_main(
            ["lint", str(s_edge.root), "--check-paths"], stdout=out_big, stderr=err_big
        )
        assert c_big == 0
        assert "[reef.check-paths-skipped]" in err_big.getvalue()
