"""A derivation may declare which `under` assumptions its subgoals account for."""

from __future__ import annotations

import io
from pathlib import Path

import pytest

from sea_reef.cli import main as cli_main
from sea_reef.errors import ReefError
from sea_reef.evaluator import evaluate_store
from sea_reef.producers import SplitSubgoal
from sea_reef.producers.sea_split_lemmas import _discharges
from sea_reef.records import make_derivation_record, make_manual_producer, validate_record
from sea_reef.store import Store, SubgoalInput

_WHO = make_manual_producer("ann", "by hand")


def _split_store(
    tmp_path: Path,
    *,
    discharges: list[str] | None,
    main_reading: str = "claim-holds",
    lemma_reading: str = "claim-holds",
    lemma_under: tuple[str, ...] = (),
) -> Store:
    """A goal split into `main` (holds under lemma-obligations) and one lemma."""
    store = Store.init(tmp_path / "reef")
    files = {}
    for name in ("g", "main", "lemma"):
        files[name] = tmp_path / f"{name}.mlir"
        files[name].write_bytes(f"module @{name} {{}}\n".encode())
    store.add_file(files["g"], name="g")
    _sha, subs, _created = store.add_derivation(
        "g",
        "lemma-split",
        "exact",
        _WHO,
        [
            SubgoalInput(role="main", path=files["main"]),
            SubgoalInput(role="lemma.a", path=files["lemma"]),
        ],
        discharges=discharges,
    )
    store.add_record(subs[0], main_reading, _WHO, under=("lemma-obligations",))
    store.add_record(subs[1], lemma_reading, _WHO, under=lemma_under)
    return store


def test_discharged_assumption_gives_unconditional_hold(tmp_path: Path) -> None:
    store = _split_store(tmp_path, discharges=["lemma-obligations"])
    res = evaluate_store(store, "g")
    root = res.roots[0]
    assert root.status == "claim-holds"
    assert root.rests_on.under == ()
    # The part still holds only under the assumption when read by itself.
    assert [c.status for c in root.children] == ["claim-holds-under", "claim-holds"]
    assert res.exit_code == 0
    assert evaluate_store(store).exit_code == 0


def test_without_discharges_the_assumption_stays(tmp_path: Path) -> None:
    store = _split_store(tmp_path, discharges=None)
    res = evaluate_store(store, "g")
    assert res.roots[0].status == "claim-holds-under"
    assert res.roots[0].rests_on.under == ("lemma-obligations",)
    assert res.exit_code == 2


def test_only_the_named_assumption_is_discharged(tmp_path: Path) -> None:
    store = _split_store(tmp_path, discharges=["lemma-obligations"], lemma_under=("unroll-bound",))
    res = evaluate_store(store, "g")
    assert res.roots[0].status == "claim-holds-under"
    assert res.roots[0].rests_on.under == ("unroll-bound",)
    assert res.exit_code == 2


def test_nothing_is_discharged_unless_every_subgoal_holds(tmp_path: Path) -> None:
    store = _split_store(tmp_path, discharges=["lemma-obligations"], lemma_reading="evidence")
    res = evaluate_store(store, "g")
    assert res.roots[0].status == "evidence"
    assert res.roots[0].rests_on.under == ("lemma-obligations",)
    assert res.exit_code == 3


def test_failing_lemma_still_fails_the_goal(tmp_path: Path) -> None:
    store = _split_store(tmp_path, discharges=["lemma-obligations"], lemma_reading="claim-fails")
    res = evaluate_store(store, "g")
    assert res.roots[0].status == "claim-fails"
    assert res.exit_code == 4


def test_display_shows_discharges(tmp_path: Path) -> None:
    store = _split_store(tmp_path, discharges=["lemma-obligations"])
    for cmd in ("tree", "eval"):
        out = io.StringIO()
        cli_main([cmd, str(store.root), "g"], stdout=out, stderr=io.StringIO())
        assert "discharges=[lemma-obligations]" in out.getvalue(), cmd
    deriv = store.get_derivations(store.resolve_goal_ref("g"))[0]
    out = io.StringIO()
    cli_main(["show", str(store.root), deriv.sha], stdout=out, stderr=io.StringIO())
    assert "discharges: [lemma-obligations]" in out.getvalue().splitlines()


def test_derive_option_stores_discharges(tmp_path: Path) -> None:
    store = Store.init(tmp_path / "reef")
    g = tmp_path / "g.mlir"
    g.write_bytes(b"g\n")
    part = tmp_path / "part.mlir"
    part.write_bytes(b"part\n")
    store.add_file(g, name="g")
    code = cli_main(
        [
            "derive", str(store.root), "g", "--relation=split", "--support=exact",
            "--manual=ann", "--note=by hand", "--discharges=b", "--discharges=a",
            f"p={part}",
        ],
        stdout=io.StringIO(),
        stderr=io.StringIO(),
    )  # fmt: skip
    assert code == 0
    deriv = store.get_derivations(store.resolve_goal_ref("g"))[0]
    assert deriv.data["discharges"] == ["a", "b"]


@pytest.mark.parametrize("bad", [[], ["b", "a"], ["a", "a"], [""], [1], "a", None])
def test_reader_refuses_malformed_discharges(bad: object) -> None:
    rec = make_derivation_record(
        "0" * 64, "r", "exact", _WHO, [{"role": "p", "goal": "1" * 64, "fields": {}}]
    )
    rec["discharges"] = bad
    _usable, findings = validate_record(rec, "derivation")
    assert [f.kind for f in findings if f.level == "error"] == ["reef.bad-derivation"]


def test_writer_omits_empty_discharges_and_refuses_non_strings() -> None:
    subs = [{"role": "p", "goal": "1" * 64, "fields": {}}]
    assert "discharges" not in make_derivation_record("0" * 64, "r", "exact", _WHO, subs)
    assert "discharges" not in make_derivation_record(
        "0" * 64, "r", "exact", _WHO, subs, discharges=[]
    )
    with pytest.raises(ReefError):
        make_derivation_record("0" * 64, "r", "exact", _WHO, subs, discharges=[""])


def _part(role: str, rests_on: list[str]) -> SplitSubgoal:
    return SplitSubgoal(role=role, goal_bytes=b"x", fields={"rests_on": rests_on})


def test_lemma_split_declares_discharge_only_when_its_parts_cover_it() -> None:
    covered = [_part("main", ["lemma.a"]), _part("lemma.a", [])]
    assert _discharges(covered) == ("lemma-obligations",)
    # A part rests on a lemma that is not a part of this split.
    assert _discharges([_part("main", ["lemma.a", "lemma.b"]), _part("lemma.a", [])]) == ()
    # No part rests on anything: there is nothing to discharge.
    assert _discharges([_part("main", [])]) == ()
