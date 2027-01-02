import os
import socket
import subprocess
import sys
import threading
import time

import pytest
import uvicorn

from mini_mes import MES, Item, Step
from mini_mes.api import create_app
from mini_mes.eap import DEMO_CONFIG, Eap, MesClient, Outbox, Refused, Unavailable, load_config

A = {"actor": "ann"}


class DirectMes:
    """The real rules without HTTP. `away` fails before the request, `lost` after it."""

    def __init__(self, mes):
        self.mes, self.away, self.lost = mes, False, False

    def get(self, path):
        if self.away:
            raise Unavailable
        return self.mes.machines() if path == "machines" else self.mes.lots("QUEUED")

    def post(self, path, body):
        from mini_mes import MESError
        if self.away:
            raise Unavailable
        kind, name, action = path.split("/")
        call = {"track-in": self.mes.track_in, "track-out": self.mes.track_out,
                "cancel-track-in": self.mes.cancel_track_in,
                "status": self.mes.set_machine_status, "holds": self.mes.place_hold}[action]
        try:
            call(name, **body)
        except MESError as exc:
            raise Refused(str(exc)) from exc
        if self.lost:
            raise Unavailable


class FakeTool:
    def __init__(self):
        self.answer, self.runs = True, []

    def ready(self):
        return True

    def start(self, lot_id, run_id, product, qty):
        self.runs.append((lot_id, run_id))
        return self.answer


@pytest.fixture
def line(tmp_path):
    mes = MES(tmp_path / "m.sqlite")
    mes.add_product("P", "part", **A)
    mes.add_defect_code("D", "dent", **A)
    mes.add_material_lot("R", "resin", **A)
    mes.add_machine("M1", ["COAT"], **A)
    mes.release_route("P", [Step("COAT", (Item("um"),))], **A)
    mes.create_work_order("W", "P", 100, **A)
    for lot in ("L1", "L2"):
        mes.create_lot(lot, "W", 10, **A)
    eap = Eap(DirectMes(mes), Outbox(tmp_path / "o.sqlite"), {3001}, {"M1": ["R"]}, pause=0)
    eap.tools["M1"] = FakeTool()
    return eap


def finish(eap, run=0):
    lot_id, run_id = eap.tools["M1"].runs[run]
    eap.lot_completed("M1", lot_id, run_id, {"um": 10.0}, {"D": 1})


def status(eap, lot="L1"):
    return eap.mes.mes.lot(lot)["status"]


def test_lot_is_tracked_in_run_and_tracked_out(line):
    line.step()
    line.step()  # the machine is busy, so nothing more starts
    assert [r[0] for r in line.tools["M1"].runs] == ["L1"] and status(line) == "RUNNING"
    finish(line)
    line.step()
    assert (status(line), status(line, "L2")) == ("COMPLETED", "RUNNING")
    assert line.mes.mes.lot("L1")["qty"] == 9
    assert line.mes.mes.trace_forward("R") == ["L1", "L2"]


def test_held_lot_is_passed_over(line):
    line.mes.mes.place_hold("L1", "x", **A)
    line.step()
    assert line.tools["M1"].runs[0][0] == "L2"


def test_reports_wait_while_the_mes_is_away(line, tmp_path):
    line.step()
    line.mes.away = True
    finish(line)
    with pytest.raises(Unavailable):
        line.step()
    assert status(line) == "RUNNING"
    # A new EAP process finds the report on disk.
    again = Eap(line.mes, Outbox(tmp_path / "o.sqlite"))
    line.mes.away = False
    again.step()
    assert status(line) == "COMPLETED" and again.outbox.count("waiting") == 0


def test_lost_answers_and_repeated_reports_do_no_harm(line):
    line.mes.lost = True
    with pytest.raises(Unavailable):
        line.step()
    assert status(line) == "RUNNING" and line.tools["M1"].runs == []  # tracked in, not started
    line.mes.lost = False
    line.step()
    assert [r[0] for r in line.tools["M1"].runs] == ["L1"]
    finish(line)
    line.mes.lost = True
    with pytest.raises(Unavailable):
        line.step()
    line.mes.lost = False
    finish(line)  # and the machine sends it again too
    line.flush()
    events = [e["type"] for e in line.mes.mes.history("L1")]
    assert events == ["CREATE_LOT", "TRACK_IN", "TRACK_OUT"]
    assert line.outbox.count("refused") == 0


def test_refused_start_is_cancelled(line):
    line.tools["M1"].answer = False
    line.step()
    line.flush()
    assert status(line) == "QUEUED"
    assert line.mes.mes.history("L1")[-1]["type"] == "CANCEL_TRACK_IN"


def test_start_without_an_answer_is_asked_again_as_the_same_run(line):
    line.tools["M1"].answer = None
    line.step()
    line.step()
    assert status(line) == "RUNNING"
    assert len(line.tools["M1"].runs) == 2 and len(set(line.tools["M1"].runs)) == 1
    finish(line)  # it had started after all
    line.flush()
    assert status(line) == "COMPLETED"


@pytest.mark.parametrize("finished", [False, True])
def test_restart_between_track_in_and_start(line, tmp_path, finished):
    def dies(*args):
        raise SystemExit
    line.tools["M1"].start = dies
    with pytest.raises(SystemExit):
        line.step()
    assert status(line) == "RUNNING"
    again = Eap(line.mes, Outbox(tmp_path / "o.sqlite"))
    again.tools["M1"] = FakeTool()
    if finished:  # the command had arrived, and the report came in before the next start
        run_id = again.outbox.starting()["M1"][1]
        again.lot_completed("M1", "L1", run_id, {"um": 10.0}, {})
    again.step()
    assert [r[0] for r in again.tools["M1"].runs] == ([] if finished else ["L1"])
    assert again.outbox.starting() == {}
    assert len(line.mes.mes.trace_back("L1")) == 1


def test_cancelled_by_a_person_is_not_started_again(line):
    line.tools["M1"].answer = None
    line.step()
    line.mes.mes.cancel_track_in("L1", "machine is broken", **A)
    line.step()
    assert len(line.tools["M1"].runs) == 1 and status(line) == "QUEUED"


def test_stop_alarm_takes_the_machine_down_until_a_person_returns_it(line):
    line.alarm("M1", 3002, "filter", True)
    assert line.outbox.count("waiting") == 0
    line.alarm("M1", 3001, "heater", True)
    line.alarm("M1", 3001, "heater", False)  # clearing it changes nothing in the MES
    line.step()
    assert line.tools["M1"].runs == []
    line.mes.mes.set_machine_status("M1", "UP", "fixed", **A)
    line.step()
    assert len(line.tools["M1"].runs) == 1


def test_interrupted_lot_finishes_its_step_on_hold(line):
    line.step()
    lot_id, run_id = line.tools["M1"].runs[0]
    for _ in range(2):  # the machine may repeat its report
        line.lot_interrupted("M1", lot_id, run_id, "Heater fault")
    finish(line)
    line.flush()
    (hold,) = line.mes.mes.holds(lot_id)
    assert (hold["source"], hold["placed_by"]) == ("equipment", "system:eap:M1")
    assert "M1" in hold["reason"] and "Heater fault" in hold["reason"]
    lot = line.mes.mes.lot(lot_id)
    assert lot["status"] == "COMPLETED" and lot["open_holds"] == [hold["hold_id"]]
    assert line.outbox.count("refused") == 0


def test_report_the_mes_refuses_is_kept_and_does_not_block(line):
    line.lot_completed("M1", "L1", "nope", {"um": 1.0}, {})  # never tracked in
    line.step()
    assert (line.outbox.count("refused"), line.outbox.count("waiting")) == (1, 0)
    assert status(line) == "RUNNING"


# Over real connections ------------------------------------------------------------

def free_ports(n):
    sockets = [socket.create_server(("127.0.0.1", 0)) for _ in range(n)]
    ports = [s.getsockname()[1] for s in sockets]
    for s in sockets:
        s.close()
    return ports


def wait_for(check, what, children, seconds=40):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if check():
            return
        assert all(c.poll() is None for c in children), f"a program ended before {what}"
        time.sleep(0.1)
    pytest.fail(f"timed out waiting for {what}")


class Server:
    def __init__(self, db, port):
        self.server = uvicorn.Server(uvicorn.Config(create_app(db), port=port,
                                                    log_level="critical"))
        self.thread = threading.Thread(target=self.server.run)
        self.thread.start()

    def stop(self):
        self.server.should_exit = True
        self.thread.join(10)


def test_secs_gem_end_to_end(tmp_path):
    """Simulated machines, EAP and MES as they really run, with the EAP and the MES restarted."""
    from mini_mes.simulate import Simulator
    sim = Simulator(tmp_path / "m.sqlite", lots=1, faults=[])
    sim.run()
    sim.mes.close()
    mes = MES(tmp_path / "m.sqlite")
    mes.create_work_order("W", "P-100", 1000, **A)
    for i in range(6):
        mes.create_lot(f"E{i}", "W", 100, **A)

    *ports, web = free_ports(7)
    lines, used = [], iter(ports)
    for text in DEMO_CONFIG.read_text("utf-8").splitlines():
        lines.append(f"port = {next(used)}" if text.startswith("port") else text)
    config = tmp_path / "eap.toml"
    config.write_text("\n".join(lines), "utf-8")
    assert len(load_config(config)["machines"]) == 6

    def child(*args):
        return subprocess.Popen([sys.executable, "-m", "mini_mes.cli", *args, "--config",
                                 str(config), "--stop-with-stdin"], stdin=subprocess.PIPE,
                                env={**os.environ, "PYTHONIOENCODING": "utf-8"})

    def eap():
        return child("eap", "--mes", f"http://127.0.0.1:{web}", "--outbox",
                     str(tmp_path / "o.sqlite"), "--poll", "0.1", "--pause", "0.5")

    def done():
        return sum(x["lot_id"][0] == "E" for x in mes.lots("COMPLETED"))
    server = Server(tmp_path / "m.sqlite", web)
    children = [child("equipment", "--hour", "0.3", "--alarm", "MOLD-1:1"), eap()]
    try:
        wait_for(lambda: done() >= 1, "the first lot", children)
        wait_for(mes.open_holds, "the interrupted lot", children)
        (hold,) = mes.open_holds()
        (first_pass,) = [t for t in mes.trace_back(hold["lot_id"]) if t["operation"] == "MOLD"]
        assert (hold["source"], first_pass["machine_id"]) == ("equipment", "MOLD-1")
        first = children.pop()
        first.kill()  # the machines finish their lots with nobody listening
        first.wait()
        server.stop()
        children.append(eap())  # reconnects to the machines while the MES is away
        time.sleep(1)
        server = Server(tmp_path / "m.sqlite", web)
        wait_for(lambda: done() == 5, "all other lots after the restarts", children)
        assert mes.lot(hold["lot_id"])["seq"] == 2  # finished molding, then stopped
        mes.release_hold(hold["hold_id"], "CONTINUE", "inspected", **A)
        wait_for(lambda: done() == 6, "the released lot", children)
        wait_for(lambda: {m["machine_id"]: m["status"] for m in mes.machines()}["MOLD-1"]
                 == "DOWN", "the alarm", children)
        assert mes.open_holds() == []
        for i in range(6):
            assert [(t["operation"], t["pass_no"]) for t in mes.trace_back(f"E{i}")] == [
                ("MOLD", 1), ("COAT", 1), ("TEST", 1)]
        assert Outbox(tmp_path / "o.sqlite").count("refused") == 0
        assert MesClient(f"http://127.0.0.1:{web}").get("machines")
        with pytest.raises(Refused):
            MesClient(f"http://127.0.0.1:{web}").post("lots/E0/track-out", A)
    finally:
        for c in children:
            c.kill()
            c.wait()
        server.stop()
