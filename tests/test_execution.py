import random
import re
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from mini_mes import MES, Item, NotFound, Rejected, Step

A = {"actor": "ann"}
GOOD = {"thickness": 10.0}


class Clock:
    def __init__(self):
        self.t = datetime(2026, 1, 1, tzinfo=UTC)

    def __call__(self):
        self.t += timedelta(minutes=1)
        return self.t


@pytest.fixture
def mes(tmp_path):
    m = MES(tmp_path / "t.sqlite", Clock())
    m.add_product("P", "part", **A)
    for code in ("D1", "D2"):
        m.add_defect_code(code, code, **A)
    m.add_material_lot("R1", "resin", 12.0, **A)
    m.add_material_lot("R2", "resin", 12.1, **A)
    m.add_machine("M1", ["COAT", "TEST"], **A)
    m.add_machine("M2", ["COAT", "TEST"], **A)
    m.add_machine("CUT1", ["CUT"], **A)
    m.release_route("P", [
        Step("COAT", (Item("thickness", low=9, high=11), Item("temp", "PARAM", required=False))),
        Step("CUT"), Step("TEST")], **A)
    m.create_work_order("W", "P", 300, **A)
    for lot in ("L1", "L2"):
        m.create_lot(lot, "W", 100, **A)
    return m


def dump(mes):
    db = sqlite3.connect(mes.path)
    try:
        return list(db.iterdump())
    finally:
        db.close()


def coat(mes, lot="L1", thickness=10.0, defects=None):
    mes.track_in(lot, "M1", ["R1"], **A)
    return mes.track_out(lot, {"thickness": thickness}, defects, **A)


def finish(mes, lot="L1"):
    coat(mes, lot)
    mes.track_in(lot, "CUT1", **A)
    mes.track_out(lot, **A)
    mes.track_in(lot, "M2", **A)
    return mes.track_out(lot, **A)


def hold(mes, lot="L1", reason="check"):
    return mes.place_hold(lot, reason, **A)["open_holds"][-1]


def test_lot_runs_through_its_route(mes):
    assert coat(mes, defects={"D1": 3, "D2": 0})["qty"] == 97
    mes.track_in("L1", "CUT1", **A)
    assert mes.track_out("L1", **A)["seq"] == 3
    mes.track_in("L1", "M2", **A)
    lot = mes.track_out("L1", **A)
    assert (lot["status"], lot["qty"], lot["open_holds"]) == ("COMPLETED", 97, [])
    assert [e["type"] for e in mes.history("L1")] == ["CREATE_LOT"] + ["TRACK_IN", "TRACK_OUT"] * 3


# Each case: (setup, forbidden action, words expected in the error).
FORBIDDEN = {
    "track in twice": (lambda m: m.track_in("L1", "M1", **A),
                       lambda m: m.track_in("L1", "M2", **A), "RUNNING, not QUEUED"),
    "track in completed": (finish, lambda m: m.track_in("L1", "M1", **A), "COMPLETED"),
    "track in on hold": (hold, lambda m: m.track_in("L1", "M1", **A), "open holds"),
    "machine down": (lambda m: m.set_machine_status("M1", "DOWN", **A),
                     lambda m: m.track_in("L1", "M1", **A), "M1 is DOWN"),
    "machine busy": (lambda m: m.track_in("L2", "M1", **A),
                     lambda m: m.track_in("L1", "M1", **A), "running L2"),
    "skip a step": (None, lambda m: m.track_in("L1", "CUT1", **A), "not qualified for COAT"),
    "unknown material": (None, lambda m: m.track_in("L1", "M1", ["R9"], **A), "R9"),
    "unknown lot": (None, lambda m: m.track_in("L9", "M1", **A), "L9"),
    "track out queued": (None, lambda m: m.track_out("L1", GOOD, **A), "not RUNNING"),
    "program returns a machine": (None, lambda m: m.set_machine_status(
        "M1", "UP", actor="system:eap:M1"), "only a person"),
    "cancel without track-in": (None, lambda m: m.cancel_track_in("L1", "x", **A), "not RUNNING"),
    "cancel without reason": (lambda m: m.track_in("L1", "M1", **A),
                              lambda m: m.cancel_track_in("L1", "", **A), "reason"),
    "missing value": (lambda m: m.track_in("L1", "M1", **A),
                      lambda m: m.track_out("L1", **A), "missing"),
    "unknown value": (lambda m: m.track_in("L1", "M1", **A),
                      lambda m: m.track_out("L1", {**GOOD, "x": 1}, **A), "not on the route"),
    "nan value": (lambda m: m.track_in("L1", "M1", **A),
                  lambda m: m.track_out("L1", {"thickness": float("nan")}, **A), "finite"),
    "too many defects": (lambda m: m.track_in("L1", "M1", **A),
                         lambda m: m.track_out("L1", GOOD, {"D1": 60, "D2": 41}, **A), "exceed"),
    "negative defects": (lambda m: m.track_in("L1", "M1", **A),
                         lambda m: m.track_out("L1", GOOD, {"D1": -1}, **A), "whole number"),
    "unknown defect": (lambda m: m.track_in("L1", "M1", **A),
                       lambda m: m.track_out("L1", GOOD, {"D9": 1}, **A), "D9"),
    "hold scrapped": (lambda m: m.release_hold(hold(m), "SCRAP", "bad", **A),
                      lambda m: m.place_hold("L1", "again", **A), "SCRAPPED"),
    "track in scrapped": (lambda m: m.release_hold(hold(m), "SCRAP", "bad", **A),
                          lambda m: m.track_in("L1", "M1", **A), "SCRAPPED"),
    "hold without reason": (None, lambda m: m.place_hold("L1", " ", **A), "reason"),
    "automatic hold without ref": (None, lambda m: m.place_hold(
        "L1", "x", source="lotwatch", actor="system:lotwatch"), "source_ref"),
    "equipment hold without ref": (None, lambda m: m.place_hold(
        "L1", "x", source="equipment", actor="system:eap:M1"), "source_ref"),
    "forged spec hold": (None, lambda m: m.place_hold("L1", "x", source="spec", **A), "source"),
    "release twice": (lambda m: m.release_hold(hold(m), "CONTINUE", "ok", **A),
                      lambda m: m.release_hold(1, "CONTINUE", "ok", **A), "already released"),
    "release by a program": (hold, lambda m: m.release_hold(
        1, "CONTINUE", "ok", actor="system:lotwatch"), "only a person"),
    "release without note": (hold, lambda m: m.release_hold(1, "CONTINUE", "", **A), "note"),
    "unknown disposition": (hold, lambda m: m.release_hold(1, "SHIP", "ok", **A), "SHIP"),
    "rework without step": (hold, lambda m: m.release_hold(1, "REWORK", "x", **A), "rework_seq"),
    "rework to current step": (lambda m: (coat(m), hold(m)), lambda m: m.release_hold(
        1, "REWORK", "x", rework_seq=2, **A), "not been passed"),
    "rework to step 0": (lambda m: (coat(m), hold(m)), lambda m: m.release_hold(
        1, "REWORK", "x", rework_seq=0, **A), "not been passed"),
    "scrap while running": (lambda m: (m.track_in("L1", "M1", **A), hold(m)),
                            lambda m: m.release_hold(1, "SCRAP", "x", **A), "track it out"),
    "rework while running": (
        lambda m: (coat(m), m.track_in("L1", "CUT1", **A), hold(m)),
        lambda m: m.release_hold(1, "REWORK", "x", rework_seq=1, **A), "track it out"),
    "order overrun": (None, lambda m: m.create_lot("L3", "W", 101, **A), "only 100"),
    "empty lot": (None, lambda m: m.create_lot("L3", "W", 0, **A), "positive"),
    "duplicate lot": (None, lambda m: m.create_lot("L1", "W", 1, **A), "constraint"),
    "no actor": (None, lambda m: m.track_in("L1", "M1", actor=" "), "actor"),
}


@pytest.mark.parametrize("name", FORBIDDEN)
def test_forbidden_action_changes_nothing(mes, name):
    setup, action, words = FORBIDDEN[name]
    if setup:
        setup(mes)
    before = dump(mes)
    with pytest.raises((Rejected, NotFound), match=re.escape(words)):
        action(mes)
    assert dump(mes) == before


def test_hold_on_a_running_lot_stops_it_after_the_step(mes):
    mes.track_in("L1", "M1", **A)
    first, second = hold(mes), hold(mes)
    lot = mes.track_out("L1", GOOD, **A)
    assert (lot["status"], lot["seq"]) == ("QUEUED", 2)
    mes.release_hold(first, "CONTINUE", "ok", **A)
    with pytest.raises(Rejected, match="open holds"):  # the second hold still counts
        mes.track_in("L1", "CUT1", **A)
    mes.release_hold(second, "CONTINUE", "ok", **A)
    assert mes.track_in("L1", "CUT1", **A)["status"] == "RUNNING"


@pytest.mark.parametrize("value, held", [(9, 0), (11, 0), (8.99, 1), (11.01, 1)])
def test_out_of_spec_value_is_recorded_and_held(mes, value, held):
    lot = coat(mes, thickness=value)
    assert (lot["seq"], len(lot["open_holds"])) == (2, held)
    assert mes._rows("SELECT value FROM step_value") == [{"value": value}]
    last = mes.history("L1")[-1]
    assert (last["type"], last["actor"]) == (("PLACE_HOLD", "system:spec") if held
                                             else ("TRACK_OUT", "ann"))


def test_rework_repeats_the_steps_and_keeps_the_old_data(mes):
    finish(mes)
    lot = mes.release_hold(hold(mes), "REWORK", "recoat", rework_seq=1, **A)
    assert (lot["status"], lot["seq"]) == ("QUEUED", 1)
    mes.track_in("L1", "M2", ["R2"], **A)
    mes.track_out("L1", GOOD, **A)
    coats = [(r["pass_no"], r["machine_id"], r["material_lot_id"])
             for r in mes.trace_back("L1") if r["operation"] == "COAT"]
    assert coats == [(1, "M1", "R1"), (2, "M2", "R2")]


def test_scrap_closes_every_hold(mes):
    first = hold(mes)
    hold(mes)
    lot = mes.release_hold(first, "SCRAP", "cracked", **A)
    assert (lot["status"], lot["qty"], lot["open_holds"]) == ("SCRAPPED", 0, [])
    assert {h["disposition"] for h in mes.holds("L1")} == {"SCRAP"}


def test_lot_without_good_units_is_scrapped(mes):
    lot = coat(mes, thickness=20, defects={"D1": 100})
    assert (lot["status"], lot["open_holds"]) == ("SCRAPPED", [])
    assert [e["type"] for e in mes.history("L1")][-3:] == ["TRACK_OUT", "PLACE_HOLD", "SCRAP_LOT"]


def test_automatic_hold_is_opened_once_even_after_release(mes):
    auto = {"source": "lotwatch", "source_ref": "COAT:7", "actor": "system:lotwatch"}
    hold_id = mes.place_hold("L1", "alert 7", **auto)["open_holds"][0]
    mes.place_hold("L1", "alert 7", **auto)
    mes.release_hold(hold_id, "CONTINUE", "false alarm", **A)
    assert mes.place_hold("L1", "alert 7", **auto)["open_holds"] == []
    assert len(mes.holds("L1")) == 1


def test_retry_is_applied_once(mes):
    mes.track_in("L1", "M1", request_id="r1", **A)
    before = dump(mes)
    assert mes.track_in("L1", "M1", request_id="r1", **A)["status"] == "RUNNING"
    assert dump(mes) == before
    with pytest.raises(Rejected, match="another action"):
        mes.track_in("L1", "M2", request_id="r1", **A)


def test_new_route_version_leaves_existing_orders_alone(mes):
    mes.release_route("P", [Step("CUT")], **A)
    mes.create_work_order("W2", "P", 10, **A)
    mes.create_lot("N1", "W2", 10, **A)
    assert mes.track_in("N1", "CUT1", **A)["status"] == "RUNNING"
    assert coat(mes)["seq"] == 2


def test_cancelled_track_in_leaves_no_trace_but_stays_in_the_history(mes):
    mes.track_in("L1", "M1", ["R1"], **A)
    lot = mes.cancel_track_in("L1", "machine refused", **A)
    assert (lot["status"], lot["seq"]) == ("QUEUED", 1)
    assert mes.trace_back("L1") == [] and mes.trace_forward("R1") == []
    assert [e["type"] for e in mes.history("L1")][-2:] == ["TRACK_IN", "CANCEL_TRACK_IN"]
    coat(mes)  # the machine and the lot are free again, and this is not rework
    assert [t["pass_no"] for t in mes.trace_back("L1")] == [1]


def test_trace_forward(mes):
    coat(mes, "L1")
    mes.track_in("L2", "M2", ["R1", "R2"], **A)  # counts while still running
    assert (mes.trace_forward("R1"), mes.trace_forward("R2")) == (["L1", "L2"], ["L2"])


def test_history_and_routes_cannot_be_edited(mes):
    db = sqlite3.connect(mes.path)
    for sql in ("UPDATE event SET actor='x'", "DELETE FROM event",
                "UPDATE route_step SET operation='x'", "UPDATE collection_item SET spec_low=0"):
        with pytest.raises(sqlite3.IntegrityError):
            db.execute(sql)
    db.close()


def test_simultaneous_track_in_has_one_winner(mes):
    def attempt(i):
        try:
            mes.track_in(f"L{i % 2 + 1}", "M1", **A)
            return True
        except Rejected:
            return False
    with ThreadPoolExecutor(8) as pool:
        assert sum(pool.map(attempt, range(16))) == 1


def test_simultaneous_automatic_holds_open_one(mes):
    def attempt(_):
        mes.place_hold("L1", "a", source="lotwatch", source_ref="x", actor="system:lotwatch")
    with ThreadPoolExecutor(8) as pool:
        list(pool.map(attempt, range(16)))
    assert len(mes.holds("L1")) == 1


@pytest.mark.parametrize("seed", range(5))
def test_random_actions_keep_the_books_straight(mes, seed):
    rng = random.Random(seed)
    done = 0
    for _ in range(250):
        lot_id = rng.choice(["L1", "L2"])
        before = mes.lot(lot_id)
        action = rng.choice(["in", "in", "out", "out", "hold", "release", "release"])
        try:
            if action == "in":
                after = mes.track_in(lot_id, rng.choice(["M1", "M2", "CUT1"]), **A)
                assert before["status"] == "QUEUED" and not before["open_holds"]
            elif action == "out":
                values = {"thickness": rng.gauss(10, 0.7)} if before["seq"] == 1 else {}
                after = mes.track_out(lot_id, values, {"D1": rng.randint(0, 2)}, **A)
                assert before["status"] == "RUNNING"
            elif action == "hold":
                after = mes.place_hold(lot_id, "x", **A)
            elif before["open_holds"]:
                kind = rng.choices(["CONTINUE", "REWORK", "SCRAP"], [10, 5, 0.2])[0]
                after = mes.release_hold(before["open_holds"][0], kind, "x", **A,
                                         rework_seq=1 if kind == "REWORK" else None)
            else:
                continue
        except Rejected:
            assert mes.lot(lot_id) == before
            continue
        done += 1
        assert before["status"] != "SCRAPPED"
        lost = mes._rows("SELECT COALESCE(SUM(units), 0) n FROM step_defect"
                         " JOIN lot_step USING (lot_step_id) WHERE lot_id=?", lot_id)[0]["n"]
        assert after["qty"] == (0 if after["status"] == "SCRAPPED" else 100 - lost)
        running = mes._rows("SELECT 1 FROM lot_step WHERE lot_id=? AND ended_at IS NULL", lot_id)
        assert bool(running) == (after["status"] == "RUNNING")
    assert done > 10


def test_readme_example(tmp_path, monkeypatch):
    readme = Path(__file__).parents[1] / "README.md"
    code = re.search(r"```python\n(.*?)```", readme.read_text("utf-8"), re.S).group(1)
    monkeypatch.chdir(tmp_path)
    scope = {}
    exec(code, scope)
    assert scope["mes"].lot("L1")["status"] == "QUEUED"
