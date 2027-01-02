import json
import sqlite3

import pytest

from mini_mes.cli import main
from mini_mes.simulate import LOT_QTY, Fault, Simulator


@pytest.fixture(scope="module")
def sim(tmp_path_factory):
    s = Simulator(tmp_path_factory.mktemp("sim") / "s.sqlite", lots=120, seed=1)
    s.report = s.run()
    return s


def test_every_lot_finishes_and_units_add_up(sim):
    r = sim.report
    assert r["lots"] == r["completed"] + r["scrapped"] == 120
    assert sim.mes.open_holds() == []
    assert all(m["lot_id"] is None for m in sim.mes.machines())
    for lot in sim.mes.lots("COMPLETED"):
        lost = sim.mes._rows("SELECT SUM(units) n FROM step_defect JOIN lot_step"
                             " USING (lot_step_id) WHERE lot_id=?", lot["lot_id"])[0]["n"] or 0
        assert lot["qty"] == LOT_QTY - lost


def test_times_are_simulated_and_in_order(sim):
    times = [r["at"] for r in sim.mes._rows("SELECT at FROM event ORDER BY event_id")]
    assert times == sorted(times) and times[0].startswith("2026-01-01")


def test_faults_hit_only_their_target(sim):
    steps = {(r["lot_id"], r["operation"], r["pass_no"]): r for r in sim.mes._rows(
        "SELECT s.*, m.material_lot_id FROM lot_step s LEFT JOIN step_material m"
        " USING (lot_step_id)")}
    assert {t["cause"] for t in sim.truth} == {"machine", "material", "parameter"}
    for t in sim.truth:
        step = steps[t["lot_id"], t["operation"], t["pass_no"]]
        if t["cause"] == "machine":
            assert step["machine_id"] == t["target"]
        elif t["cause"] == "material":
            assert step["material_lot_id"] == t["target"]


def test_faults_shift_the_values(tmp_path):
    fault = Fault("F", "machine", "MOLD-1", "MOLD", "wall_mm", 4)
    s = Simulator(tmp_path / "s.sqlite", lots=60, faults=[fault])
    s.run()
    rows = s.mes._rows(
        "SELECT s.machine_id, r.product_id, v.value FROM step_value v JOIN lot_step s"
        " USING (lot_step_id) JOIN lot USING (lot_id) JOIN route r USING (route_id)"
        " WHERE v.name='wall_mm'")
    z = {True: [], False: []}
    for r in rows:
        nominal = 2.0 if r["product_id"] == "P-100" else 2.4
        z[r["machine_id"] == "MOLD-1"].append((r["value"] - nominal) / 0.02)
    assert abs(sum(z[True]) / len(z[True]) - 4) < 1
    assert abs(sum(z[False]) / len(z[False])) < 0.6


def test_out_of_spec_lots_are_recoated_once_then_scrapped(tmp_path):
    fault = Fault("F", "machine", "COAT-1", "COAT", "coat_um", 12)
    s = Simulator(tmp_path / "s.sqlite", lots=30, faults=[fault])
    report = s.run()
    assert report["scrapped"] > 0 and report["completed"] > 0
    assert {h["source"] for x in s.mes.lots() for h in s.mes.holds(x["lot_id"])} == {"spec"}
    for lot in s.mes.lots():
        coats = [t for t in s.mes.trace_back(lot["lot_id"]) if t["operation"] == "COAT"]
        assert len(coats) <= 2
        if lot["status"] == "SCRAPPED":
            assert [t["machine_id"] for t in coats] == ["COAT-1", "COAT-1"]


def test_truth_never_reaches_the_mes(sim):
    db = sqlite3.connect(sim.mes.path)
    rows = [x.lower() for x in db.iterdump() if x.startswith("INSERT")]
    db.close()
    assert len(rows) > 1000
    assert not [x for x in rows if "fault" in x or "f1" in x or "cause" in x]


def test_same_seed_same_run(tmp_path):
    a, b = (Simulator(tmp_path / f"{n}.sqlite", lots=30, seed=3) for n in "ab")
    assert a.run() == b.run()
    assert a.mes._rows("SELECT * FROM event") == b.mes._rows("SELECT * FROM event")


def test_stopping_early_leaves_work_in_progress(tmp_path):
    s = Simulator(tmp_path / "s.sqlite", lots=60)
    report = s.run(hours=40)
    assert report["running"] > 0 and report["completed"] > 0
    assert report["lots"] < 60 and report["finished_at"] <= "2026-01-02T16:00:00+00:00"
    assert sum(m["lot_id"] is not None for m in s.mes.machines()) == report["running"]


def test_command_line_never_overwrites(tmp_path, capsys):
    db = tmp_path / "d.sqlite"
    args = ["simulate", "--db", str(db), "--lots", "25"]
    assert main(args) == 0
    assert isinstance(json.loads((tmp_path / "d.truth.json").read_text("utf-8")), list)
    before = db.read_bytes()
    assert main(args) == 1
    assert db.read_bytes() == before
    assert "already exists" in capsys.readouterr().err
