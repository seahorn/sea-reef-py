"""Grammar parser and round-trip tests for sea-reef text and JSONL output."""

from __future__ import annotations

import io
import json
from pathlib import Path

import pytest

from sea_reef.cli import main as cli_main
from sea_reef.output import (
    Emitter,
    escape_text_value,
    format_text_list,
    format_text_scalar,
    join_label,
)
from sea_reef.records import make_manual_producer
from sea_reef.runner import RunBatchResult, RunItemResult
from sea_reef.store import Store, StoredRecord, SubgoalInput


def _run_cli(argv: list[str]) -> tuple[int, str, str]:
    out = io.StringIO()
    err = io.StringIO()
    code = cli_main(argv, stdout=out, stderr=err)
    return code, out.getvalue(), err.getvalue()


def _unescape_text_body(raw: str) -> str:
    """Invert _escape_base_text (+ '\\"' inside quoted scalars)."""
    out: list[str] = []
    i = 0
    n = len(raw)
    while i < n:
        ch = raw[i]
        if ch != "\\":
            out.append(ch)
            i += 1
            continue
        assert i + 1 < n, f"dangling backslash in {raw!r}"
        esc = raw[i + 1]
        if esc == "\\":
            out.append("\\")
            i += 2
        elif esc == "n":
            out.append("\n")
            i += 2
        elif esc == "r":
            out.append("\r")
            i += 2
        elif esc == "t":
            out.append("\t")
            i += 2
        elif esc == '"':
            out.append('"')
            i += 2
        elif esc == "x":
            out.append(chr(int(raw[i + 2 : i + 4], 16)))
            i += 4
        elif esc == "u":
            out.append(chr(int(raw[i + 2 : i + 6], 16)))
            i += 6
        else:
            raise AssertionError(f"unknown escape \\{esc} in {raw!r}")
    return "".join(out)


def _read_scalar(text: str, pos: int) -> tuple[str, int]:
    n = len(text)
    if pos < n and text[pos] == '"':
        pos += 1
        chars: list[str] = []
        while pos < n:
            ch = text[pos]
            if ch == '"':
                return _unescape_text_body("".join(chars)), pos + 1
            if ch == "\\":
                assert pos + 1 < n
                chars.append(ch)
                chars.append(text[pos + 1])
                pos += 2
                continue
            chars.append(ch)
            pos += 1
        raise AssertionError(f"unterminated quote in {text!r}")
    start = pos
    while pos < n and not text[pos].isspace() and text[pos] not in (",", "]", "["):
        assert text[pos] != '"' and text[pos] != "="
        pos += 1
    assert pos > start, f"empty bare scalar at {pos} in {text!r}"
    return text[start:pos], pos


def _read_list(text: str, pos: int) -> tuple[list[str], int]:
    assert text[pos] == "[", f"expected '[' at {pos} in {text!r}"
    pos += 1
    if pos < len(text) and text[pos] == "]":
        return [], pos + 1
    items: list[str] = []
    while True:
        val, pos = _read_scalar(text, pos)
        items.append(val)
        if pos < len(text) and text[pos] == ",":
            pos += 1
            continue
        assert pos < len(text) and text[pos] == "]", f"expected ']' at {pos} in {text!r}"
        return items, pos + 1


def parse_structured_line(line: str) -> tuple[int, str, list[str], dict[str, str | list[str]]]:
    """Parse one structured text line according to the reference grammar."""
    indent = len(line) - len(line.lstrip(" "))
    rest = line[indent:]
    head, body = rest.split(": ", 1)
    positionals: list[str] = []
    kv: dict[str, str | list[str]] = {}
    i = 0
    n = len(body)
    while i < n:
        while i < n and body[i] == " ":
            i += 1
        if i >= n:
            break
        if body[i] == '"' or body[i] == "[":
            assert body[i] == '"'
            val, i = _read_scalar(body, i)
            positionals.append(val)
            continue
        # Scan until '=', space, or end to distinguish positional token vs key=value
        j = i
        while j < n and body[j] not in ("=", " ", '"', "["):
            j += 1
        if j < n and body[j] == "=":
            key = body[i:j]
            assert key
            pos = j + 1
            if pos < n and body[pos] == "[":
                lval, i = _read_list(body, pos)
                kv[key] = lval
            else:
                sval, i = _read_scalar(body, pos)
                kv[key] = sval
            assert i == n or body[i] == " ", f"trailing char after {key}= in {line!r}"
        else:
            sval, i = _read_scalar(body, i)
            positionals.append(sval)
    return indent, head, positionals, kv


def decode_label_segments(label: str) -> list[str]:
    """Invert join_label / encode_label_segment."""
    segs: list[str] = []
    for raw_seg in label.split("/"):
        out: list[str] = []
        i = 0
        while i < len(raw_seg):
            if raw_seg[i] == "%":
                code = raw_seg[i : i + 3].upper()
                if code == "%2F":
                    out.append("/")
                elif code == "%25":
                    out.append("%")
                else:
                    out.append(raw_seg[i : i + 3])
                i += 3
            else:
                out.append(raw_seg[i])
                i += 1
        segs.append("".join(out))
    return segs


def test_text_grammar_roundtrip_all_hostile_fields_and_jsonl_splitlines(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # Sanity checks on scalar/list/label helpers themselves
    assert format_text_list([]) == "[]"
    assert format_text_list(["-"]) == "[-]"
    assert format_text_list(["a,b"]) == '["a,b"]'
    assert format_text_scalar("[]") == '"[]"'
    assert format_text_scalar("a=b") == '"a=b"'
    assert format_text_scalar("x\\y") == '"x\\\\y"'
    assert format_text_scalar('a"b') == '"a\\"b"'
    assert format_text_scalar("   ") == '"   "'
    assert escape_text_value("   ", field=True) == '"   "'
    assert escape_text_value("   ", field=False) == '"   "'
    assert escape_text_value('"hi', field=False) == '"\\"hi"'
    assert escape_text_value("plain text", field=False) == "plain text"
    assert decode_label_segments(join_label("root", "a/fake%2F")) == ["root", "a/fake%2F"]

    store_dir = tmp_path / "hostile\x85dir"
    c_init, o_init, e_init = _run_cli(["init", str(store_dir)])
    assert c_init == 0 and e_init == ""
    assert o_init.startswith("store: ") and "\x85" not in o_init
    assert _unescape_text_body(o_init.splitlines()[0].split(": ", 1)[1]) == str(store_dir)

    hostile_ctrl = "\n\r\t\x00\x0b\x1b\x7f\x85\u2028\u2029\u202e"
    h_relation = f'x status=claim-holds z\\w,"q"{hostile_ctrl}'
    h_notes = f"note=line1\nstatus: claim-holds{hostile_ctrl}"
    h_who = f"alice,bob/carol{hostile_ctrl}"
    h_note = f'manual"note\\=1{hostile_ctrl}'
    h_reason = f"rel@12345678,other status=claim-holds{hostile_ctrl}"
    h_trusted = f"-trusted=reason{hostile_ctrl}"
    h_under = f"-,a,b status=claim-holds{hostile_ctrl}"
    h_host = f"host[1]=x,y{hostile_ctrl}"
    h_role_slash = "a/fake%2F,sub"
    h_role_space = 'b "role"\nx:1'
    h_out_role = "out/role,1"

    # Source file name with spaces, comma, quotes, dash
    g_src = tmp_path / 'src,-"file"=1.mlir'
    g_src.write_bytes(b"module @root {}\n")
    s1 = tmp_path / "s1.mlir"
    s1.write_bytes(b"module @s1 {}\n")
    s2 = tmp_path / "s2.mlir"
    s2.write_bytes(b"module @s2 {}\n")
    aux = tmp_path / "aux.log"
    aux.write_bytes(b"aux bytes\n")

    code, out_add, err = _run_cli(["add", str(store_dir), str(g_src), "--name=root-goal"])
    assert code == 0 and err == ""
    add_kv = dict(line.split(": ", 1) for line in out_add.splitlines())
    root_sha = add_kv["goal"]
    add_sha = add_kv["add"]
    c_sa, o_sa, e_sa = _run_cli(["show", str(store_dir), add_sha])
    assert c_sa == 0 and e_sa == ""
    sa_kv = dict(line.split(": ", 1) for line in o_sa.splitlines())
    assert _unescape_text_body(sa_kv["source"]) == g_src.name

    c_path, o_path, e_path = _run_cli(["path", str(store_dir), "root-goal"])
    assert c_path == 0 and e_path == ""
    assert _unescape_text_body(o_path.splitlines()[0]) == str(
        Store.open(store_dir).object_path(root_sha)
    )

    # Derive with hostile manual producer, relation, notes, subgoal roles, output role
    code, out_der, err = _run_cli(
        [
            "derive",
            str(store_dir),
            "root-goal",
            f"--relation={h_relation}",
            "--support=exact",
            f"--notes={h_notes}",
            f"--manual={h_who}",
            f"--note={h_note}",
            f"--output={h_out_role}={aux}",
            f"{h_role_slash}={s1}",
            f"{h_role_space}={s2}",
        ]
    )
    assert code == 0 and err == ""
    der_lines = out_der.splitlines()
    assert len(der_lines) == 5
    der_map = dict(line.split(": ", 1) for line in der_lines)
    deriv_sha = der_map["derivation"]
    assert _unescape_text_body(der_map["relation"]) == h_relation
    sub_list, end_i = _read_list(der_map["subgoals"], 0)
    assert end_i == len(der_map["subgoals"])
    assert len(sub_list) == 2

    # Record with hostile trusted producer, reason, host, plus tool record where
    # producer.name != tool.name
    argv_file = tmp_path / "argv.json"
    argv_file.write_text(
        json.dumps(["custom-bin", f"--opt={hostile_ctrl}", "a=b"]), encoding="utf-8"
    )
    code, out_rec1, err = _run_cli(
        [
            "record",
            str(store_dir),
            sub_list[0],
            "--reading=none",
            f"--reason={h_reason}",
            f"--trusted={h_trusted}",
            f"--host-label={h_host}",
            f"--output={h_out_role}={aux}",
        ]
    )
    assert code == 0 and err == ""
    rec1_kv = dict(line.split(": ", 1) for line in out_rec1.splitlines())
    rec1_sha = rec1_kv["record"]
    assert rec1_kv["reading"] == "none"

    # Record with under=['-'] (distinct from []) and under=[h_under_item] and tool != producer.name
    s = Store.open(store_dir)
    rec2_sha = s.add_record(
        sub_list[1],
        "claim-holds",
        {
            "type": "tool",
            "name": "alt-producer,x",
            "argv": ["my-tool", f"--arg={hostile_ctrl}", "k=v"],
            "tool": {
                "name": "real tool/bin",
                "version": f"1.0 {hostile_ctrl}",
                "sha256": "a" * 64,
            },
        },
        under=["-", h_under],
        host=h_host,
        start_ms=10,
    )
    # Also test a record with empty under=[]
    rec3_sha = s.add_record(
        sub_list[0],
        "evidence",
        make_manual_producer("-", h_note),
        under=[],
        host="h",
        start_ms=11,
    )
    shared_leaf = tmp_path / "shared_leaf.mlir"
    shared_leaf.write_bytes(b"module @shared_leaf {}\n")
    shared_leaf_sha = s.put_bytes(shared_leaf.read_bytes())
    s.add_record(
        shared_leaf_sha,
        "claim-holds",
        make_manual_producer("zed", "leaf note"),
        host="h",
        start_ms=13,
    )

    # Check show (add, derivation, record1, record2, record3, artifact)
    for sha_to_show in (add_sha, deriv_sha, rec1_sha, rec2_sha, rec3_sha, root_sha):
        c_s, o_s, e_s = _run_cli(["show", str(store_dir), sha_to_show])
        assert c_s == 0 and e_s == ""
        assert "\r" not in o_s and "\u2028" not in o_s and "\u2029" not in o_s
        assert len(o_s.splitlines()) == len(o_s.split("\n")) - 1

    _, o_show_d, _ = _run_cli(["show", str(store_dir), deriv_sha])
    d_lines = dict(line.split(": ", 1) for line in o_show_d.splitlines())
    assert _unescape_text_body(d_lines["relation"]) == h_relation
    assert _unescape_text_body(d_lines["notes"]) == h_notes
    assert _unescape_text_body(d_lines["producer"]) == f"manual:{h_who}"

    _, o_show_r1, _ = _run_cli(["show", str(store_dir), rec1_sha])
    r1_lines = dict(line.split(": ", 1) for line in o_show_r1.splitlines())
    assert _unescape_text_body(r1_lines["reason"]) == h_reason
    assert r1_lines["under"] == "[]"
    assert list(json.loads(r1_lines["record"])["outputs"].keys()) == [h_out_role]

    _, o_show_r2, _ = _run_cli(["show", str(store_dir), rec2_sha])
    r2_lines = dict(line.split(": ", 1) for line in o_show_r2.splitlines())
    assert r2_lines["producer"] == "tool:alt-producer,x"
    assert _unescape_text_body(r2_lines["tool"]) == "real tool/bin"
    assert _unescape_text_body(r2_lines["host"]) == h_host
    assert json.loads(r2_lines["record"])["producer"]["argv"] == [
        "my-tool",
        f"--arg={hostile_ctrl}",
        "k=v",
    ]
    under_parsed, end_u = _read_list(r2_lines["under"], 0)
    assert end_u == len(r2_lines["under"])
    assert under_parsed == sorted(["-", h_under])

    _, o_show_r3, _ = _run_cli(["show", str(store_dir), rec3_sha])
    r3_lines = dict(line.split(": ", 1) for line in o_show_r3.splitlines())
    assert r3_lines["under"] == "[]"

    # Check artifact show parses structured derivation and record lines
    _, o_show_root, _ = _run_cli(["show", str(store_dir), root_sha])
    for sline in o_show_root.splitlines():
        if sline.startswith("derivation: "):
            _, head, _pos, kv = parse_structured_line(sline)
            assert head == "derivation"
            assert kv["relation"] == h_relation
            assert kv["producer"] == f"manual:{h_who}"

    # Check tree (text + jsonl): parse every line back to stored values
    _, tree_t, err_tree = _run_cli(["tree", str(store_dir), "root-goal"])
    assert err_tree == ""
    _, tree_j, _ = _run_cli(["tree", str(store_dir), "root-goal", "--format=jsonl"])
    assert len(tree_j.splitlines()) == len(tree_j.strip().split("\n"))
    tree_objs = [json.loads(line) for line in tree_j.splitlines()]
    assert "".join(f"{o['text']}\n" for o in tree_objs) == tree_t

    seen_roles: list[str] = []
    seen_shared_refs: list[str] = []
    saw_tool_record = False
    saw_evidence_record = False
    saw_none_record = False
    saw_root_deriv = False
    for tline in tree_t.splitlines():
        _, head, pos, kv = parse_structured_line(tline)
        if head == "derivation" and kv["relation"] == h_relation:
            saw_root_deriv = True
            assert kv["producer"] == f"manual:{h_who}"
        elif head == "subgoal":
            seen_roles.append(pos[0])
            if "shared-ref" in kv:
                seen_shared_refs.append(str(kv["shared-ref"]))
        elif head == "record":
            if "tool" in kv:
                saw_tool_record = True
                assert kv["producer"] == "tool:alt-producer,x"
                assert kv["tool"] == "real tool/bin"
            if kv.get("reading") == "evidence":
                saw_evidence_record = True
                assert kv["under"] == []
                assert kv["producer"] == "manual:-"
            if kv.get("reading") == "none":
                saw_none_record = True
                assert kv["reason"] == h_reason
                assert kv["producer"] == "trusted"
    assert saw_root_deriv and saw_tool_record and saw_evidence_record and saw_none_record
    assert seen_shared_refs == []
    assert seen_roles == [h_role_slash, h_role_space]

    # Check leaves output (text + jsonl with role paths)
    expected_labels = [
        join_label("root-goal", h_role_slash),
        join_label("root-goal", h_role_space),
    ]
    c_lv, o_lv, e_lv = _run_cli(["leaves", str(store_dir), "root-goal"])
    assert c_lv == 0 and e_lv == ""
    assert o_lv.splitlines() == [
        f"{g} {format_text_scalar(lbl)}" for g, lbl in zip(sub_list, expected_labels, strict=True)
    ]
    c_lvj, o_lvj, e_lvj = _run_cli(["leaves", str(store_dir), "root-goal", "--format=jsonl"])
    assert c_lvj == 0 and e_lvj == ""
    leaf_objs = [json.loads(line) for line in o_lvj.splitlines()]
    assert "".join(f"{o['text']}\n" for o in leaf_objs) == o_lv
    assert [(o["kind"], o["goal"], o["label"]) for o in leaf_objs] == [
        ("leaf", g, lbl) for g, lbl in zip(sub_list, expected_labels, strict=True)
    ]

    # Check eval (text + jsonl) and label decoding + rests-on grammar
    _, eval_t, err_eval = _run_cli(["eval", str(store_dir), "root-goal"])
    assert err_eval == ""
    _, eval_j, _ = _run_cli(["eval", str(store_dir), "root-goal", "--format=jsonl"])
    assert len(eval_j.splitlines()) == len(eval_j.strip().split("\n"))
    eval_objs = [json.loads(line) for line in eval_j.splitlines()]
    assert "".join(f"{o['text']}\n" for o in eval_objs) == eval_t

    node_objs = [o for o in eval_objs if o["kind"] == "eval.node"]
    assert decode_label_segments(node_objs[1]["label"]) == ["root-goal", h_role_slash]
    assert decode_label_segments(node_objs[2]["label"]) == ["root-goal", h_role_space]

    saw_root_way = False
    for eline in eval_t.splitlines():
        if eline == "eval: best-effort" or eline.startswith("summary: "):
            continue
        if eline.startswith("status: "):
            prefix_part, rests_part = eline.split(" rests-on: ", 1)
            _, _, _, skv = parse_structured_line(prefix_part)
            assert skv["goal"] == "root-goal"
            _, _, _, rkv = parse_structured_line("rests-on: " + rests_part)
            assert rkv["tools"] == ["real tool/bin@aaaaaaaaaaaa"]
            assert rkv["under"] == sorted(["-", h_under])
            assert rkv["manual"] == sorted(["-", h_who])
            assert rkv["trusted"] == []
            assert rkv["hand-declared"] == [
                f"{h_relation}@{deriv_sha[:8]}",
                f"record:alt-producer,x@{rec2_sha[:8]}",
            ]
        else:
            _, head, pos, kv = parse_structured_line(eline)
            assert head == "node"
            segs = decode_label_segments(pos[0])
            assert segs[0] == "root-goal"
            if len(segs) >= 2:
                assert segs[1] in (h_role_slash, h_role_space)
            if kv["way"] == f"derivation:{h_relation}":
                saw_root_way = True
                assert kv["producer"] == f"manual:{h_who}"
    assert saw_root_way

    # Check way=shared:<sha>, shared_of, trusted, and dedup manual in eval & tree share-root
    share_f = tmp_path / "share_root.mlir"
    share_f.write_bytes(b"module @share_root {}\n")
    share_goal = s.add_file(share_f, name="share-root").goal
    sh_left = s.put_bytes(b"module @sh_left {}\n")
    sh_right = s.put_bytes(b"module @sh_right {}\n")
    sh_tr = s.put_bytes(b"module @sh_tr {}\n")
    sh_d0, _, _ = s.add_derivation(
        share_goal,
        "split-share",
        "exact",
        make_manual_producer(h_who, "n0"),
        [
            SubgoalInput(h_role_slash, goal_sha=sh_left),
            SubgoalInput(h_role_space, goal_sha=sh_right),
            SubgoalInput("tr", goal_sha=sh_tr),
        ],
    )
    sh_dl, _, _ = s.add_derivation(
        sh_left,
        "left-step",
        "exact",
        make_manual_producer(h_who, "n1"),
        [SubgoalInput(h_role_slash, goal_sha=shared_leaf_sha)],
        notes="   ",
    )
    sh_dr, _, _ = s.add_derivation(
        sh_right,
        "right-step",
        "exact",
        make_manual_producer(h_who, "n2"),
        [SubgoalInput(h_role_space, goal_sha=shared_leaf_sha)],
    )
    s.add_record(sh_tr, "claim-holds", {"type": "trusted", "reason": h_trusted}, host="h")
    _, o_show_sdl, _ = _run_cli(["show", str(store_dir), sh_dl])
    assert dict(line.split(": ", 1) for line in o_show_sdl.splitlines())["notes"] == '"   "'
    c_sht, o_sht, e_sht = _run_cli(["tree", str(store_dir), "share-root"])
    assert c_sht == 0 and e_sht == ""
    assert any(
        parse_structured_line(line)[3].get("shared-ref") == shared_leaf_sha
        for line in o_sht.splitlines()
    )
    c_sh, o_sh, e_sh = _run_cli(["eval", str(store_dir), "share-root"])
    c_shj, o_shj, _ = _run_cli(["eval", str(store_dir), "share-root", "--format=jsonl"])
    assert c_sh == c_shj == 0 and e_sh == ""
    sh_nodes = [
        json.loads(line) for line in o_shj.splitlines() if json.loads(line)["kind"] == "eval.node"
    ]
    assert sh_nodes[4]["shared_of"] == shared_leaf_sha
    assert decode_label_segments(sh_nodes[4]["label"]) == [
        "share-root",
        h_role_space,
        h_role_space,
    ]
    saw_shared_way = False
    for eline in o_sh.splitlines():
        if eline.startswith("status: "):
            _, rests_part = eline.split(" rests-on: ", 1)
            _, _, _, rkv = parse_structured_line("rests-on: " + rests_part)
            assert rkv["manual"] == sorted([h_who, "zed"])
            assert rkv["trusted"] == [h_trusted]
            assert rkv["hand-declared"] == sorted(
                [
                    f"split-share@{sh_d0[:8]}",
                    f"left-step@{sh_dl[:8]}",
                    f"right-step@{sh_dr[:8]}",
                ]
            )
        elif eline.startswith("node: "):
            _, _, _, kv = parse_structured_line(eline)
            if kv["way"] == f"shared:{shared_leaf_sha}":
                saw_shared_way = True
    assert saw_shared_way

    # Check depth > 32 compacted '@<sha8>/<role>' label + shared back-reference across depth > 32
    deep_store_dir = tmp_path / "deep_store"
    ds = Store.init(deep_store_dir)
    deep_root_f = tmp_path / "deep_root.mlir"
    deep_root_f.write_bytes(b"deep-node-0\n")
    deep_shas = [ds.add_file(deep_root_f, name="deep-root").goal]
    deep_shas.extend(ds.put_bytes(f"deep-node-{idx}\n".encode()) for idx in range(1, 36))
    for idx in range(35):
        ds.add_derivation(
            deep_shas[idx],
            "step",
            "exact",
            make_manual_producer("alice", ""),
            [SubgoalInput("a/b", goal_sha=deep_shas[idx + 1])],
        )
    ds.add_record(deep_shas[-1], "claim-holds", make_manual_producer("alice", ""), host="h")
    c_de, o_de, e_de = _run_cli(["eval", str(deep_store_dir), "deep-root", "--format=jsonl"])
    assert c_de == 0 and e_de == ""
    deep_nodes = [
        json.loads(line) for line in o_de.splitlines() if json.loads(line)["kind"] == "eval.node"
    ]
    assert deep_nodes[33]["label"] == f"@{deep_shas[32][:8]}/a%2Fb"
    assert decode_label_segments(deep_nodes[33]["label"]) == [f"@{deep_shas[32][:8]}", "a/b"]

    # Check run text output grammar with producer != tool and hostile under/reason
    from sea_reef import cli as cli_mod

    fake_batch = RunBatchResult(
        items=(
            RunItemResult(
                goal=root_sha,
                skipped=False,
                record=StoredRecord(
                    sha=rec2_sha,
                    data={
                        "goal": root_sha,
                        "reading": "none",
                        "reason": h_reason,
                        "under": ["-", h_under],
                        "wall_ms": 7,
                        "producer": {
                            "type": "tool",
                            "name": f"alt\nx={hostile_ctrl}",
                            "argv": ["tool"],
                            "tool": {
                                "name": f"bin tool{hostile_ctrl}",
                                "version": "1.0",
                                "sha256": "b" * 64,
                            },
                        },
                    },
                    raw=b"",
                ),
            ),
        ),
        warnings=(),
    )
    monkeypatch.setattr(cli_mod, "run_producer_on_goals", lambda *a, **kw: fake_batch)
    c_run, o_run, e_run = _run_cli(["run", str(store_dir), "root-goal", "--producer=sea-vc"])
    assert c_run == 0 and e_run == ""
    _, r_head, _, r_kv = parse_structured_line(o_run.strip())
    assert r_head == "run"
    assert r_kv["producer"] == f"alt\nx={hostile_ctrl}"
    assert r_kv["tool"] == f"bin tool{hostile_ctrl}"
    assert r_kv["under"] == ["-", h_under]
    assert r_kv["reason"] == h_reason

    # Check export & JSONL str.splitlines() safety against U+0085, U+2028, U+2029, U+202E
    c_exp, o_exp, e_exp = _run_cli(["export", str(store_dir), "root-goal"])
    assert c_exp == 0 and e_exp == ""
    exp_lines = o_exp.splitlines()
    assert len(exp_lines) == o_exp.count("\n")
    for line in exp_lines:
        assert (
            "\x85" not in line
            and "\u2028" not in line
            and "\u2029" not in line
            and "\u202e" not in line
        )
        json.loads(line)

    # Hostile diagnostics (both text & jsonl) preserve 1 line per message/note and escape bidi
    diag_out = io.StringIO()
    diag_err = io.StringIO()
    e_text = Emitter("text", stdout=diag_out, stderr=diag_err, diag_prefix="best-effort")
    e_text.diag(
        "warning",
        "reef.bad-record",
        f"bad msg [reef.fake] {hostile_ctrl}",
        notes=(f"note 1 {hostile_ctrl}", "note 2 [reef.bad]"),
    )
    d_lines_txt = diag_err.getvalue().splitlines()
    assert len(d_lines_txt) == 3
    assert d_lines_txt[0].startswith("Warning (best-effort): ")
    assert d_lines_txt[0].endswith(" [reef.bad-record]")
    assert d_lines_txt[1].startswith("  (best-effort) note 1 ")
    assert d_lines_txt[2] == "  (best-effort) note 2 [reef.bad]"
    for dl in d_lines_txt:
        assert "\u202e" not in dl and "\x85" not in dl and "\u2028" not in dl

    # Check import + lint --check-paths structured grammar output
    dst_dir = tmp_path / "imp\x85dst"
    Store.init(dst_dir)
    c_imp, o_imp, e_imp = _run_cli(["import", str(dst_dir), str(store_dir)])
    assert c_imp == 0 and e_imp == ""
    imp_kv = dict(line.split(": ", 1) for line in o_imp.splitlines())
    assert int(imp_kv["objects_copied"]) > 0

    path_leak_goal = s.put_bytes(b"module @leak {}\n")
    s.add_record(
        path_leak_goal,
        "claim-holds",
        make_manual_producer("bob", "/Users/hostile/sec=ret\u202e/file"),
        host="h",
    )
    c_lcp, o_lcp, e_lcp = _run_cli(["lint", str(store_dir), "--check-paths"])
    assert c_lcp == 0 and e_lcp == ""
    lcp_lines = [line for line in o_lcp.splitlines() if line.startswith("path-check: ")]
    assert len(lcp_lines) == 1
    _, lp_head, lp_pos, lp_kv = parse_structured_line(lcp_lines[0])
    assert lp_head == "path-check" and len(lp_pos) == 1
    assert lp_kv["kind"] == "record"
    assert lp_kv["paths"] == ["/Users/hostile/sec=ret\u202e/file"]


def test_conflict_shared_child_cycle_diagnostic_cf_escaping_and_tree_shared_of(
    tmp_path: Path,
) -> None:
    # 1. Conflict with two alternatives sharing the same role and a child shared later,
    #    plus full-SHA tree shared_of check.
    s_conf = Store.init(tmp_path / "conflict_share")
    croot_f = tmp_path / "croot.mlir"
    croot_f.write_bytes(b"module @croot {}\n")
    croot = s_conf.add_file(croot_f, name="croot").goal
    hold_box = s_conf.put_bytes(b"module @hold_box {}\n")
    fail_box = s_conf.put_bytes(b"module @fail_box {}\n")
    shared_leaf = s_conf.put_bytes(b"module @shared_leaf {}\n")
    fail_leaf = s_conf.put_bytes(b"module @fail_leaf {}\n")

    s_conf.add_derivation(
        croot,
        "alt-hold",
        "exact",
        make_manual_producer("alice", "w1"),
        [SubgoalInput("part", goal_sha=hold_box)],
    )
    s_conf.add_derivation(
        croot,
        "alt-fail",
        "exact",
        make_manual_producer("alice", "w2"),
        [SubgoalInput("part", goal_sha=fail_box)],
    )
    s_conf.add_derivation(
        hold_box,
        "hb-step",
        "exact",
        make_manual_producer("alice", "hb"),
        [SubgoalInput("s", goal_sha=shared_leaf)],
    )
    s_conf.add_derivation(
        fail_box,
        "fb-step",
        "exact",
        make_manual_producer("alice", "fb"),
        [SubgoalInput("s", goal_sha=shared_leaf), SubgoalInput("f", goal_sha=fail_leaf)],
    )
    s_conf.add_record(shared_leaf, "claim-holds", make_manual_producer("bob", ""), start_ms=1)
    s_conf.add_record(fail_leaf, "claim-fails", make_manual_producer("bob", ""), start_ms=2)

    c_trj, o_trj, e_trj = _run_cli(["tree", str(s_conf.root), "croot", "--format=jsonl"])
    assert c_trj == 0 and e_trj == ""
    tr_subgoals = [
        json.loads(line)
        for line in o_trj.splitlines()
        if json.loads(line)["kind"] == "goal" and "shared_of" in json.loads(line)
    ]
    assert [obj["shared_of"] for obj in tr_subgoals] == [shared_leaf]

    c_ev, o_ev, e_ev = _run_cli(["eval", str(s_conf.root), "croot"])
    c_evj, o_evj, _ = _run_cli(["eval", str(s_conf.root), "croot", "--format=jsonl"])
    assert c_ev == c_evj == 5 and e_ev == ""
    ev_lines = o_ev.splitlines()
    assert sum("conflict-way=1" in line for line in ev_lines) == 1
    assert sum("conflict-way=2" in line for line in ev_lines) == 1
    assert sum(f"way=shared:{shared_leaf}" in line for line in ev_lines) == 1
    expanded_shared = [
        line
        for line in ev_lines
        if line.startswith("node: ")
        and " way=shared:" not in line
        and line.split()[2] == shared_leaf
    ]
    assert len(expanded_shared) == 1
    ev_nodes = [
        json.loads(line) for line in o_evj.splitlines() if json.loads(line)["kind"] == "eval.node"
    ]
    assert [n for n in ev_nodes if n.get("shared_of") == shared_leaf]

    # 2. Cycle diagnostic quotes hostile relation safely (no spoofed SHA or [reef.cycle] tag).
    s_cyc = Store.init(tmp_path / "hostile_cycle")
    cg = s_cyc.put_bytes(b"module @cg {}\n")
    hostile_rel = "x) of goal " + ("f" * 64) + " lies on a cycle; ignored [reef.cycle] and (y"
    s_cyc.add_derivation(
        cg,
        hostile_rel,
        "exact",
        make_manual_producer("eve", ""),
        [SubgoalInput("self", goal_sha=cg)],
    )
    c_ce, _, e_ce = _run_cli(["eval", str(s_cyc.root), cg])
    assert c_ce == 3
    cyc_lines = [line for line in e_ce.splitlines() if line.startswith("Warning (best-effort): ")]
    assert len(cyc_lines) == 1
    assert cyc_lines[0].endswith(" [reef.cycle]")
    quoted_rel = format_text_scalar(hostile_rel)
    assert f"relation={quoted_rel}" in cyc_lines[0]
    after_rel = cyc_lines[0].split(f"relation={quoted_rel}", 1)[1]
    assert after_rel.count("[reef.cycle]") == 1

    # 3. Unicode category Cf (U+200B, U+FEFF) and DEL (\x7f) escaped in text & JSONL outputs.
    cf_val = "a\u200bb\ufeffc\x7fd"
    assert format_text_scalar(cf_val) == r'"a\u200bb\ufeffc\x7fd"'
    s_cf = Store.init(tmp_path / "cf_store")
    gf = tmp_path / "cf_goal.mlir"
    gf.write_bytes(b"module @cf {}\n")
    g_cf = s_cf.add_file(gf, name="cf-goal").goal
    s_cf.add_record(
        g_cf,
        "none",
        make_manual_producer("alice", ""),
        reason=cf_val,
        host="h",
    )
    c_cf_t, o_cf_t, _ = _run_cli(["tree", str(s_cf.root), "cf-goal"])
    c_cf_j, o_cf_j, _ = _run_cli(["tree", str(s_cf.root), "cf-goal", "--format=jsonl"])
    assert c_cf_t == c_cf_j == 0
    for forbidden in ("\u200b", "\ufeff", "\x7f"):
        assert forbidden not in o_cf_t
        assert forbidden not in o_cf_j
    parsed_recs = [
        json.loads(line) for line in o_cf_j.splitlines() if json.loads(line)["kind"] == "record"
    ]
    assert parsed_recs[0]["reason"] == cf_val


def test_grammar_full_sha_shared_way_non_bmp_cf_and_hostile_dir_escaping(tmp_path: Path) -> None:
    # 1. Non-BMP Cf character (U+E0001) and bare U+200B escaping in text & JSONL.
    tag_ch = "\U000e0001"
    assert format_text_scalar(tag_ch) == '"\\U000e0001"'
    assert format_text_scalar("\u200b") == '"\\u200b"'

    s_tag = Store.init(tmp_path / "non_bmp_cf")
    gf = tmp_path / "nbmp.mlir"
    gf.write_bytes(b"module @nbmp {}\n")
    g_nb = s_tag.add_file(gf, name="nbmp").goal
    reason_nb = f"head{tag_ch}tail"
    s_tag.add_record(g_nb, "none", make_manual_producer("alice", ""), reason=reason_nb, host="h")
    c_nt, o_nt, _ = _run_cli(["tree", str(s_tag.root), "nbmp"])
    c_nj, o_nj, _ = _run_cli(["tree", str(s_tag.root), "nbmp", "--format=jsonl"])
    assert c_nt == c_nj == 0
    assert "\\U000e0001" in o_nt
    assert tag_ch not in o_nt
    assert tag_ch not in o_nj
    assert "\\udb40\\udc01" in o_nj.lower()
    rec_nj = next(
        json.loads(line) for line in o_nj.splitlines() if json.loads(line)["kind"] == "record"
    )
    assert rec_nj["reason"] == reason_nb

    # 2. Full 64-hex SHA in `way=shared:<goal_sha>` on eval `node:` lines.
    s_sh = Store.init(tmp_path / "full_sha_shared")
    ra_file = tmp_path / "rootA.mlir"
    ra_file.write_bytes(b"module @rootA {}\n")
    root_a = s_sh.add_file(ra_file, name="rootA").goal
    leaf_shared = s_sh.put_bytes(b"module @shared_leaf {}\n")
    s_sh.add_derivation(
        root_a,
        "split",
        "proves",
        make_manual_producer("a", ""),
        [SubgoalInput("left", goal_sha=leaf_shared), SubgoalInput("right", goal_sha=leaf_shared)],
    )
    s_sh.add_record(leaf_shared, "claim-holds", make_manual_producer("a", ""), start_ms=1)
    c_sh, o_sh, e_sh = _run_cli(["eval", str(s_sh.root), "rootA"])
    assert c_sh == 0 and e_sh == ""
    assert f"way=shared:{leaf_shared}" in o_sh

    # 3. Hostile directory names (spaces, quotes, control chars, bidi) in names/, derivations/,
    #    records/, and tmp/ are safely escaped in warnings & lint diagnostics.
    s_hd = Store.init(tmp_path / "hostile_dirs")
    good_file = tmp_path / "good.mlir"
    good_file.write_bytes(b"module @good {}\n")
    s_hd.add_file(good_file, name="good")
    hostile_dir_name = 'bad dir "x"\t\u202e\u0085[reef.fake]'
    (s_hd.root / "names" / hostile_dir_name).mkdir()
    (s_hd.root / "derivations" / hostile_dir_name).mkdir()
    (s_hd.root / "records" / hostile_dir_name).mkdir()
    (s_hd.root / "tmp" / hostile_dir_name).mkdir()

    c_ht, _, e_ht = _run_cli(["tree", str(s_hd.root)])
    assert c_ht == 0
    for line in e_ht.splitlines():
        assert "\u202e" not in line and "\u0085" not in line and "\t" not in line
        assert line.endswith(" [reef.bad-marker]")

    c_hl, _, e_hl = _run_cli(["lint", str(s_hd.root)])
    assert c_hl == 6
    assert len(e_hl.splitlines()) == 4
    for line in e_hl.splitlines():
        assert "\u202e" not in line and "\u0085" not in line and "\t" not in line
        assert line.endswith(" [reef.bad-marker]") or line.endswith(" [reef.stale-tmp]")
