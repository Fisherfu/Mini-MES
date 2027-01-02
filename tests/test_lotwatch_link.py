import random
import subprocess
import sys
from datetime import UTC, datetime, timedelta

import pytest

from mini_mes import MES, Item, Step
from mini_mes.evaluate import score
from mini_mes.lotwatch_link import LotWatchLink, OperationSource, should_hold
from mini_mes.simulate import START, Simulator

A = {"actor": "ann"}
T0 = datetime(2026, 1, 1, tzinfo=UTC)


class Line:
    """One operation with 70 normal lots behind it, enough for LotWatch to have limits."""

    def __init__(self, tmp_path):
        self.now, self.n, self.rng = T0, 0, random.Random(0)
        self.mes = MES(tmp_path / "m.sqlite", clock=lambda: self.now, durable=False)
        self.folder = tmp_path / "lw"
        self.mes.add_product("P", "part", **A)
        self.mes.add_defect_code("D1", "scratch", **A)
        self.mes.add_defect_code("D2", "dent", **A)
        self.mes.add_material_lot("R1", "resin", 12.0, **A)
        self.mes.add_machine("M1", ["COAT", "PACK"], **A)
        self.mes.release_route("P", [Step("COAT", (Item("um"), Item("temp", "PARAM"))),
                                     Step("PACK")], **A)
        self.mes.create_work_order("W", "P", 10**6, **A)
        for _ in range(70):
            self.lot(self.rng.gauss(10, 1))

    def lot(self, um, defects=None):
        lot_id = f"L{self.n}"
        self.n += 1
        self.mes.create_lot(lot_id, "W", 100, **A)
        self.coat(lot_id, um, defects)
        return lot_id

    def coat(self, lot_id, um, defects=None):
        self.mes.track_in(lot_id, "M1", ["R1"], **A)
        self.now += timedelta(hours=1)
        self.mes.track_out(lot_id, {"um": um, "temp": 140 + self.rng.gauss(0, 1)}, defects, **A)


@pytest.fixture
def line(tmp_path):
    made = Line(tmp_path)
    yield made
    made.mes.close()


def test_export_has_one_row_per_finished_first_pass(line):
    lot_id = line.lot(10, {"D1": 3})
    hold = line.mes.place_hold(lot_id, "x", **A)["open_holds"][0]
    line.mes.release_hold(hold, "REWORK", "x", rework_seq=1, **A)
    line.coat(lot_id, 99)                             # a rework pass: left out
    line.mes.create_lot("RUN", "W", 100, **A)
    line.mes.track_in("RUN", "M1", **A)               # still running: left out
    data = OperationSource(line.mes, "COAT").fetch()
    assert len(data.lots) == data.lots["lot_id"].nunique() == 71
    last = data.lots.set_index("lot_id").loc[lot_id]
    assert (last["machine"], last["material_lot"], last["qty"]) == ("M1", "R1", 100)
    assert str(last["finished_at"]) == "2026-01-03 23:00:00"
    assert data.measurements.set_index("lot_id")["value"][lot_id] == 10
    assert set(data.measurements["metric"]) == {"um"} and set(data.params["param"]) == {"temp"}
    units = data.defects.set_index(["lot_id", "code"])["units"]
    assert (units[lot_id, "D1"], units[lot_id, "D2"]) == (3, 0)


def test_extreme_lot_is_held_once_even_after_release(line):
    link = LotWatchLink(line.mes, line.folder, since=line.now)
    lot_id = line.lot(25)
    assert [h["lot_id"] for h in link.sync()] == [lot_id]
    (hold,) = line.mes.holds(lot_id)
    assert hold["placed_by"] == "system:lotwatch" and "um +" in hold["reason"]
    line.mes.release_hold(hold["hold_id"], "CONTINUE", "fine", **A)
    line.lot(10)
    assert link.sync() == []
    assert LotWatchLink(line.mes, line.folder).sync() == []  # nor after a restart


def test_lots_from_before_the_link_are_not_held(line):
    line.lot(25)
    line.now += timedelta(hours=1)
    link = LotWatchLink(line.mes, line.folder, since=line.now)
    later = line.lot(25)
    assert [h["lot_id"] for h in link.sync()] == [later]
    line.now += timedelta(hours=1)
    assert LotWatchLink(line.mes, line.folder, since=T0).since == link.since  # fixed at first use


def test_scrapped_lot_is_skipped(line):
    link = LotWatchLink(line.mes, line.folder, since=line.now)
    lot_id = line.lot(25)
    hold = line.mes.place_hold(lot_id, "x", **A)["open_holds"][0]
    line.mes.release_hold(hold, "SCRAP", "x", **A)
    assert link.sync() == []


def test_failed_cycle_is_retried(line, monkeypatch):
    link = LotWatchLink(line.mes, line.folder, since=line.now)
    lot_id = line.lot(25)
    with monkeypatch.context() as m:
        m.setattr("mini_mes.lotwatch_link.run_cycle", lambda *a: 1 / 0)
        with pytest.raises(ZeroDivisionError):
            link.sync()
    assert [h["lot_id"] for h in link.sync()] == [lot_id]


@pytest.mark.parametrize("kind, z, held", [
    ("spc", 3.1, True), ("spc", -3.1, True), ("spc", 2.9, False), ("yield", -3.5, True),
    ("high_risk", 9, False), ("drift", 9, False)])
def test_hold_policy(kind, z, held):
    assert should_hold(kind, z) is held


def test_closed_loop_holds_faulty_lots_and_finishes(tmp_path):
    links = []

    def monitor(mes):
        links.append(LotWatchLink(mes, tmp_path / "lw", since=START, baseline_lots=20))
        return links[0].sync
    sim = Simulator(tmp_path / "s.sqlite", lots=100, seed=2, monitor=monitor, monitor_every=0)
    report = sim.run()
    assert report["completed"] + report["scrapped"] == 100 and sim.mes.open_holds() == []
    counts = score(sim, links[0])["counts"]
    assert sum(counts.get(f"{c}_held", 0) for c in ("machine", "material", "parameter")) > 10
    assert counts["stopped"] == counts["could_stop"] > 0  # checked before the next step begins
    sim.mes.close()


def test_mes_works_without_lotwatch():
    code = ("import sys; sys.modules['lotwatch'] = None\n"
            "import mini_mes.api, mini_mes.cli, mini_mes.simulate")
    subprocess.run([sys.executable, "-c", code], check=True)
