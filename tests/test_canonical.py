"""Tests for canonical JSON encoding, hashing, names, and record validation."""

from __future__ import annotations

import json
from typing import Any

import pytest

from sea_reef.canonical import (
    INT64_MAX,
    INT64_MIN,
    encode_canonical_json,
    is_full_sha,
    is_hex_prefix,
    is_valid_name,
    parse_canonical_record_bytes,
    sha256_bytes,
)
from sea_reef.errors import ReefError
from sea_reef.records import (
    make_add_record,
    make_derivation_record,
    make_manual_producer,
    make_record,
    make_tool_producer,
    make_trusted_producer,
    validate_record,
)


def test_canonical_json_formatting_and_utf8() -> None:
    obj = {"b": "café", "a": [True, False, None, -5, 0, 42], "nested": {"z": 1, "a": 2}}
    raw = encode_canonical_json(obj)
    assert raw.endswith(b"\n")
    assert raw.count(b"\n") == 1
    assert raw == b'{"a":[true,false,null,-5,0,42],"b":"caf\xc3\xa9","nested":{"a":2,"z":1}}\n'
    assert json.loads(raw.decode("utf-8")) == obj


def test_canonical_json_int64_bounds_and_bool_distinction() -> None:
    raw_bounds = encode_canonical_json({"min": INT64_MIN, "max": INT64_MAX, "flag": True})
    assert b"true" in raw_bounds
    assert str(INT64_MIN).encode("ascii") in raw_bounds
    assert str(INT64_MAX).encode("ascii") in raw_bounds

    for bad_int in (INT64_MIN - 1, INT64_MAX + 1):
        with pytest.raises(ReefError) as exc_info:
            encode_canonical_json({"x": bad_int})
        assert exc_info.value.kind == "reef.bad-record"


def test_canonical_json_rejects_floats_non_ascii_keys_and_unsupported_types() -> None:
    for bad in (
        {"x": 1.5},
        {"x": 0.0},
        [float("nan")],
        {"café": 1},
        {1: "bad-key"},
        {"t": (1, 2)},
        {"s": {1, 2}},
    ):
        with pytest.raises(ReefError) as exc_info:
            encode_canonical_json(bad)
        assert exc_info.value.kind == "reef.bad-record"


def test_sha_prefix_and_name_validation() -> None:
    digest = sha256_bytes(b"hello")
    assert len(digest) == 64
    assert is_full_sha(digest)
    assert not is_full_sha(digest.upper())
    assert not is_full_sha(digest[:63])

    assert is_hex_prefix(digest[:8])
    assert is_hex_prefix(digest[:63])
    assert not is_hex_prefix(digest[:7])
    assert not is_hex_prefix(digest)
    assert not is_hex_prefix("ABCDEF12")

    assert is_valid_name("div-mono")
    assert is_valid_name("a.b_c-1")
    assert not is_valid_name("")
    assert not is_valid_name(".hidden")
    assert not is_valid_name("..")
    assert not is_valid_name("-rf")
    assert not is_valid_name("-")
    assert not is_valid_name("deadbeef")
    assert not is_valid_name("DEADBEEF")
    assert not is_valid_name("a/b")
    assert not is_valid_name("a b")


def test_record_constructors_and_validation() -> None:
    goal_sha = sha256_bytes(b"goal")
    sub_sha = sha256_bytes(b"sub")
    tool_sha = sha256_bytes(b"tool-bin")

    add_rec = make_add_record("div-mono", goal_sha, "div-mono.mlir", time_ms=1000)
    usable, findings = validate_record(add_rec, expected_kind="add")
    assert usable and findings == []

    tool_prod = make_tool_producer("sea-vc", ["sea-vc", "-"], "sea-vc", "1.0", tool_sha)
    deriv = make_derivation_record(
        goal_sha,
        "assert-split",
        "exact",
        tool_prod,
        [{"role": "part0", "goal": sub_sha, "fields": {"index": 0}}],
    )
    assert "time_ms" not in deriv
    assert "start_ms" not in deriv
    usable, findings = validate_record(deriv, expected_kind="derivation")
    assert usable and findings == []

    rec = make_record(
        goal_sha,
        "claim-holds",
        make_manual_producer("reviewer", "checked"),
        under=["b", "a", "b"],
        details={"note": "ok"},
        start_ms=2000,
        wall_ms=5,
    )
    assert rec["under"] == ["a", "b"]
    assert rec["reason"] is None
    usable, findings = validate_record(rec, expected_kind="record")
    assert usable and findings == []

    none_rec = make_record(
        goal_sha,
        "none",
        make_trusted_producer("axiom"),
        reason="timeout",
        start_ms=2000,
    )
    usable, findings = validate_record(none_rec, expected_kind="record")
    assert usable and findings == []


def test_validate_record_growth_rules_and_errors() -> None:
    goal_sha = sha256_bytes(b"goal")
    sub_sha = sha256_bytes(b"sub")
    prod = make_trusted_producer("axiom")

    # Unknown extra keys on known v1 records are ignored.
    rec: dict[str, Any] = make_record(goal_sha, "evidence", prod, start_ms=1)
    rec["future_field"] = {"extra": 123}
    usable, findings = validate_record(rec, expected_kind="record")
    assert usable and findings == []

    # Unknown kind, version, reading, support -> reef.unknown-record warning, unusable.
    for unknown_obj in (
        {"kind": "signature", "version": 1, "goal": goal_sha},
        {"kind": "record", "version": 2, "goal": goal_sha},
        {**make_record(goal_sha, "evidence", prod, start_ms=1), "reading": "partial"},
        {
            **make_derivation_record(
                goal_sha, "split", "exact", prod, [{"role": "p", "goal": sub_sha, "fields": {}}]
            ),
            "support": "heuristic",
        },
    ):
        usable, findings = validate_record(unknown_obj)
        assert not usable
        assert len(findings) == 1
        assert findings[0].level == "warning"
        assert findings[0].kind == "reef.unknown-record"

    # Expected kind mismatch for known kind -> reef.bad-marker.
    usable, findings = validate_record(rec, expected_kind="derivation")
    assert not usable
    assert findings[0].kind == "reef.bad-marker"

    # Bad derivation cases.
    bad_deriv = make_derivation_record(
        goal_sha, "split", "exact", prod, [{"role": "p", "goal": sub_sha, "fields": {}}]
    )
    bad_deriv["subgoals"] = []
    usable, findings = validate_record(bad_deriv, expected_kind="derivation")
    assert not usable
    assert any(f.kind == "reef.bad-derivation" for f in findings)

    bad_deriv2 = make_derivation_record(
        goal_sha, "split", "exact", prod, [{"role": "p", "goal": sub_sha, "fields": {}}]
    )
    bad_deriv2["support"] = 123
    usable, findings = validate_record(bad_deriv2, expected_kind="derivation")
    assert not usable
    assert any(f.kind == "reef.bad-derivation" for f in findings)

    # Reason inconsistent with reading == "none".
    bad_rec = make_record(goal_sha, "claim-holds", prod, start_ms=1)
    bad_rec["reason"] = "unexpected"
    usable, findings = validate_record(bad_rec, expected_kind="record")
    assert not usable
    assert any(f.kind == "reef.bad-record" for f in findings)

    bad_rec2 = make_record(goal_sha, "none", prod, reason="why", start_ms=1)
    bad_rec2["reason"] = None
    usable, findings = validate_record(bad_rec2, expected_kind="record")
    assert not usable
    assert any(f.kind == "reef.bad-record" for f in findings)

    # Unknown kind with non-integer version -> reef.unknown-record (kind checked before version).
    usable, findings = validate_record({"kind": "future-kind", "version": "2.0"})
    assert not usable
    assert len(findings) == 1
    assert findings[0].kind == "reef.unknown-record"


def test_parse_canonical_record_bytes_rejects_non_canonical_bom_dups_and_limits() -> None:
    goal_sha = sha256_bytes(b"goal")
    rec = make_record(goal_sha, "evidence", make_trusted_producer("ok"), start_ms=1)
    canonical_raw = encode_canonical_json(rec)
    assert parse_canonical_record_bytes(canonical_raw) == rec

    # UTF-8 BOM, invalid UTF-8, non-canonical whitespace, duplicate keys.
    bad_payloads = [
        b"\xef\xbb\xbf" + canonical_raw,
        b"\xff\xfe",
        canonical_raw.replace(b":", b": "),
        (
            b'{"details":{},"goal":"'
            + goal_sha.encode("ascii")
            + b'","host":"unlabeled","kind":"record","outputs":{},"producer":{"reason":"ok",'
            b'"type":"trusted"},"reading":"claim-holds","reading":"claim-fails","reason":null,'
            b'"start_ms":1,"under":[],"version":1,"wall_ms":0}\n'
        ),
        # 5000-digit integer -> ValueError mapped to reef.bad-record
        b'{"kind":"record","version":1,"big":' + (b"9" * 5000) + b"}\n",
        # Very deep nesting -> RecursionError mapped to reef.bad-record
        (b"[" * 2500) + b"1" + (b"]" * 2500) + b"\n",
    ]
    for raw in bad_payloads:
        with pytest.raises(ReefError) as exc_info:
            parse_canonical_record_bytes(raw)
        assert exc_info.value.kind == "reef.bad-record"

    # Missing trailing newline is rejected.
    with pytest.raises(ReefError) as exc_nl:
        parse_canonical_record_bytes(canonical_raw[:-1], sha="abc123")
    assert exc_nl.value.kind == "reef.bad-record"

    # Duplicate key in unknown-kind record names the object label in the error message.
    dup_unknown = (
        b'{"goal":"' + goal_sha.encode("ascii") + b'","kind":"future","version":1,"version":2}\n'
    )
    fake_sha = "f" * 64
    with pytest.raises(ReefError) as exc_dup:
        parse_canonical_record_bytes(dup_unknown, sha=fake_sha)
    assert exc_dup.value.kind == "reef.bad-record"
    assert fake_sha in exc_dup.value.message

    # Explicit MAX_JSON_DEPTH (64) enforced identically on write and read for every kind.
    ok_inner: Any = 1
    for _ in range(62):  # make_record puts details at depth 2 -> total depth 64
        ok_inner = {"k": ok_inner}
    ok_rec = make_record(
        goal_sha,
        "evidence",
        make_trusted_producer("ok"),
        details=ok_inner,
        start_ms=1,
    )
    ok_raw = encode_canonical_json(ok_rec)
    assert parse_canonical_record_bytes(ok_raw) == ok_rec

    # Depth 65 rejected on write (make_record, make_derivation_record,
    # encode_canonical_json) and read.
    too_deep_details: Any = 1
    for _ in range(63):  # details at depth 2 -> total depth 65
        too_deep_details = {"k": too_deep_details}
    with pytest.raises(ReefError) as exc_wd:
        make_record(
            goal_sha,
            "evidence",
            make_trusted_producer("too-deep"),
            details=too_deep_details,
            start_ms=1,
        )
    assert exc_wd.value.kind == "reef.bad-record"

    too_deep_fields: Any = 1
    for _ in range(61):  # subgoal fields at depth 4 -> total depth 65
        too_deep_fields = {"f": too_deep_fields}
    with pytest.raises(ReefError) as exc_wf:
        make_derivation_record(
            goal_sha,
            "rel",
            "proves",
            make_trusted_producer("too-deep"),
            [{"role": "p", "goal": goal_sha, "fields": too_deep_fields}],
        )
    assert exc_wf.value.kind == "reef.bad-record"

    too_deep_unknown: Any = 1
    for _ in range(64):  # dict depth 65 total
        too_deep_unknown = {"k": too_deep_unknown}
    too_deep_unknown["kind"] = "future"
    too_deep_unknown["version"] = 2
    with pytest.raises(ReefError) as exc_wu:
        encode_canonical_json(too_deep_unknown)
    assert exc_wu.value.kind == "reef.bad-record"

    raw_deep_65 = (
        json.dumps(too_deep_unknown, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        + "\n"
    ).encode("utf-8")
    with pytest.raises(ReefError) as exc_rd:
        parse_canonical_record_bytes(raw_deep_65, sha="d" * 64)
    assert exc_rd.value.kind == "reef.bad-record"
