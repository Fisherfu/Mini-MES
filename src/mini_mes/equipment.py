"""Simulated machines that speak SECS/GEM over HSMS, for trying out the EAP.

A small part of the equipment side: one remote command, two events, alarms. Not GEM compliant.
"""

import logging
import random
import threading
import time
from collections import deque

import secsgem.common
import secsgem.gem as gem
import secsgem.hsms
import secsgem.secs.variables as types

from .simulate import DEFECT_CODES, HOURS, MACHINES, NOMINAL, VALUES

log = logging.getLogger("mini_mes.equipment")
OPERATION = {m: op for op, machines in MACHINES.items() for m in machines}
HEATER_FAULT = 3001


class SimulatedTool(gem.GemEquipmentHandler):
    def __init__(self, machine: str, port: int, cfg: dict, hour: float = 3600, seed: int = 0,
                 shifts: dict[str, float] | None = None, alarm_after: int | None = None):
        """`hour`: real seconds per simulated hour. `shifts`: value name to normal spreads.
        `alarm_after`: raise a heater fault, once, in the middle of this lot (1: the first)."""
        super().__init__(secsgem.hsms.HsmsSettings(
            address="127.0.0.1", port=port, session_id=0,
            connect_mode=secsgem.hsms.HsmsConnectMode.PASSIVE,
            device_type=secsgem.common.DeviceType.EQUIPMENT,
            t3=3))
        self.machine, self.cfg, self.hour = machine, cfg, hour
        self.rng = random.Random(f"{seed}:{machine}")
        self.shifts, self.alarm_after = shifts or {}, alarm_after
        self.done, self.busy = 0, False
        self._guard = threading.Lock()
        self._runs: set[str] = set()
        self._unsent: deque[tuple[str, object]] = deque()  # (event name or "alarm", content)
        self._reporting: dict[int, object] = {}

        for kind, of_type in (("variables", types.String), ("values", types.F8),
                              ("defects", types.U4)):
            self.data_values.update({i: gem.DataValue(i, name, of_type, True)
                                     for name, i in cfg[kind].items()})
        events = cfg["events"]
        self.collection_events.update({i: gem.CollectionEvent(i, name, [])
                                       for name, i in events.items()})
        self.remote_commands.update({"LOT_START": gem.RemoteCommand(
            "LOT_START", "start a lot", ["LOT_ID", "RUN_ID", "PRODUCT", "QTY"],
            events["lot_started"])})
        self.alarms.update({i: gem.Alarm(i, a["text"], a["text"], 2 if a["stop"] else 6, 0, 0)
                            for i, a in cfg["alarms"].items()})
        threading.Thread(target=self._send_reports, daemon=True).start()
        self.enable()

    def on_connection_closed(self, connection) -> None:
        super().on_connection_closed(connection)
        for event in self.registered_collection_events.values():
            event.enabled = False  # a new host has to subscribe before it gets reports

    def on_dv_value_request(self, dvid, dv):
        return dv.value_type(self._reporting[dv.dvid])

    def _on_s02f41(self, handler, message):
        command = self.settings.streams_functions.decode(message)
        if command.RCMD.get() == "LOT_START":
            run_id = {p["CPNAME"]: p["CPVAL"] for p in command.PARAMS.get()}.get("RUN_ID")
            with self._guard:
                if run_id in self._runs:
                    return self.stream_function(2, 42)({"HCACK": 5, "PARAMS": []})  # already did
                if self.busy or any(a.set and self.cfg["alarms"][i]["stop"]
                                    for i, a in self.alarms.items()):
                    return self.stream_function(2, 42)({"HCACK": 2, "PARAMS": []})  # not now
                self.busy = True
                self._runs.add(run_id)
        return super()._on_s02f41(handler, message)

    def _on_rcmd_LOT_START(self, LOT_ID, RUN_ID, PRODUCT, QTY):  # noqa: N802, N803
        threading.Thread(target=self._process, args=(LOT_ID, RUN_ID, PRODUCT, int(QTY)),
                         daemon=True).start()

    def _process(self, lot_id: str, run_id: str, product: str, qty: int) -> None:
        op = OPERATION[self.machine]
        half = HOURS[op] * self.hour * self.rng.uniform(0.8, 1.2) / 2
        ids = self.cfg["variables"]
        report = {ids["LOT_ID"]: lot_id, ids["RUN_ID"]: run_id}
        time.sleep(half)
        if self.done + 1 == self.alarm_after:
            alarm = self.alarms[HEATER_FAULT]
            alarm.set = True  # no new lot starts; this one still runs to its end
            self._unsent.append(("lot_interrupted", {**report, ids["REASON"]: alarm.text}))
            self._unsent.append(("alarm", True))
            threading.Timer(4 * self.hour, self._clear_alarm).start()
        time.sleep(half)
        for name, (_, spread) in VALUES[op].items():
            report[self.cfg["values"][name]] = round(NOMINAL[product][name] + spread * (
                self.rng.gauss(0, 1) + self.shifts.get(name, 0)), 4)
        rate = 0.004 + 0.004 * sum(abs(s) for s in self.shifts.values())
        report[self.cfg["defects"][DEFECT_CODES[op]]] = sum(
            self.rng.random() < rate for _ in range(qty))
        self._unsent.append(("lot_completed", report))
        self.done += 1
        self.busy = False
        log.info("%s finished %s", self.machine, lot_id)

    def _clear_alarm(self) -> None:
        self.alarms[HEATER_FAULT].set = False
        self._unsent.append(("alarm", False))

    def _send_reports(self) -> None:
        """Send reports in order, each until the host acknowledges it."""
        while True:
            if not self._unsent or not self._send(*self._unsent[0]):
                time.sleep(0.05)
                continue
            self._unsent.popleft()

    def _send(self, kind: str, what) -> bool:
        event_id = self.cfg["events"]["lot_completed" if kind == "alarm" else kind]
        link = self.registered_collection_events.get(event_id)
        if link is None or not link.enabled:
            return False
        try:
            if kind != "alarm":
                self._reporting = what
                message, expected = self.stream_function(6, 11)({
                    "DATAID": 1, "CEID": event_id,
                    "RPT": self._build_collection_event(event_id)}), (6, 12)
            else:
                alarm = self.alarms[HEATER_FAULT]
                if not alarm.enabled:
                    return False
                message, expected = self.stream_function(5, 1)({
                    "ALCD": alarm.code | (0x80 if what else 0), "ALID": alarm.alid,
                    "ALTX": alarm.text}), (5, 2)
            answer = self.send_and_waitfor_response(message)
        except Exception as exc:  # the library raises many types when a link drops
            log.warning("%s: report not sent, will retry: %r", self.machine, exc)
            time.sleep(0.5)
            return False
        return answer is not None and (answer.header.stream, answer.header.function) == expected


def quiet_known_error() -> None:
    """On Windows secsgem 0.3.0 raises in its listening thread after each accepted connection.

    The connection itself works, so only that one traceback is hidden.
    """
    default = threading.excepthook

    def hook(args) -> None:
        if not (args.thread and args.thread.name.startswith("secsgem_tcpServerConnection")
                and getattr(args.exc_value, "winerror", None) == 10057):
            default(args)
    threading.excepthook = hook
