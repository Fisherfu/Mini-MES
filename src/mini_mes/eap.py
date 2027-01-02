"""Equipment automation program (EAP): runs machines over SECS/GEM for the MES.

It talks to the MES only through the REST API. What a machine reports is saved in an outbox before
the machine gets its acknowledgement, then sent to the MES in order. If the MES is away, messages
wait. Every message has a request_id, so sending one twice does no harm.

`Eap` holds the logic and knows nothing about SECS/GEM; `GemTool` is the connection to one machine.
"""

import json
import logging
import sqlite3
import threading
import time
import tomllib
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Protocol
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import Request, urlopen

log = logging.getLogger("mini_mes.eap")
DEMO_CONFIG = Path(__file__).with_name("demo_eap.toml")


def load_config(path: str | Path = DEMO_CONFIG) -> dict:
    cfg = tomllib.loads(Path(path).read_text("utf-8"))
    cfg["alarms"] = {int(k): v for k, v in cfg["alarms"].items()}
    return cfg


class Unavailable(Exception):
    """No usable answer from the MES. The request may or may not have been applied."""


class Refused(Exception):
    """The MES answered and said no. Trying again will not help."""


class MesClient:
    def __init__(self, url: str, timeout: float = 10):
        self.url, self.timeout = url.rstrip("/") + "/api/", timeout

    def _call(self, path: str, body: dict | None):
        data = None if body is None else json.dumps(body).encode()
        request = Request(self.url + path, data, {"Content-Type": "application/json"})
        try:
            with urlopen(request, timeout=self.timeout) as response:
                return json.load(response)
        except HTTPError as exc:
            if exc.code >= 500:
                raise Unavailable(f"HTTP {exc.code}") from exc
            raise Refused(exc.read().decode("utf-8", "replace")) from exc
        except (URLError, OSError, ValueError) as exc:
            raise Unavailable(str(exc)) from exc

    def get(self, path: str):
        return self._call(path, None)

    def post(self, path: str, body: dict):
        return self._call(path, body)


class Outbox:
    """What must survive a restart: messages for the MES, and lots that are being started.

    Refused messages are kept for a person to look at.
    """

    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._db() as db:
            db.execute("CREATE TABLE IF NOT EXISTS message (id INTEGER PRIMARY KEY,"
                       " path TEXT NOT NULL, body TEXT NOT NULL,"
                       " status TEXT NOT NULL DEFAULT 'waiting', answer TEXT)")
            db.execute("CREATE TABLE IF NOT EXISTS starting (machine TEXT PRIMARY KEY,"
                       " lot TEXT NOT NULL, run_id TEXT NOT NULL)")

    @contextmanager
    def _db(self):
        db = sqlite3.connect(self.path, timeout=10)
        try:
            with db:
                yield db
        finally:
            db.close()

    def add(self, path: str, body: dict) -> None:
        with self._db() as db:
            db.execute("INSERT INTO message (path, body) VALUES (?,?)", (path, json.dumps(body)))

    def first(self) -> tuple[int, str, dict] | None:
        with self._db() as db:
            row = db.execute("SELECT id, path, body FROM message WHERE status='waiting'"
                             " ORDER BY id LIMIT 1").fetchone()
        return row and (row[0], row[1], json.loads(row[2]))

    def close(self, message_id: int, status: str, answer: str = "") -> None:
        with self._db() as db:
            db.execute("UPDATE message SET status=?, answer=? WHERE id=?",
                       (status, answer, message_id))

    def starting(self) -> dict[str, tuple[dict, str]]:
        with self._db() as db:
            return {m: (json.loads(lot), run_id) for m, lot, run_id in db.execute(
                "SELECT machine, lot, run_id FROM starting")}

    def begin_start(self, machine: str, lot: dict, run_id: str) -> None:
        with self._db() as db:
            db.execute("INSERT INTO starting VALUES (?,?,?)", (machine, json.dumps(lot), run_id))

    def end_start(self, machine: str) -> None:
        with self._db() as db:
            db.execute("DELETE FROM starting WHERE machine=?", (machine,))

    def count(self, status: str) -> int:
        with self._db() as db:
            return db.execute("SELECT COUNT(*) FROM message WHERE status=?",
                              (status,)).fetchone()[0]


class Tool(Protocol):
    def ready(self) -> bool: ...

    def start(self, lot_id: str, run_id: str, product: str, qty: int) -> bool | None:
        """True: started. False: refused. None: no answer, so nobody knows.

        Starting the same run again must be harmless and answer True.
        """


class Eap:
    def __init__(self, mes: MesClient, outbox: Outbox, stop_alarms: set[int] = frozenset(),
                 materials: dict[str, list[str]] | None = None, pause: float = 30):
        """`materials`: the material lots loaded on each machine.
        `pause`: seconds to leave a machine alone after it refused a lot."""
        self.mes, self.outbox, self.stop_alarms = mes, outbox, stop_alarms
        self.materials, self.pause = materials or {}, pause
        self.tools: dict[str, Tool] = {}
        self._not_before: dict[str, float] = {}

    @staticmethod
    def _actor(machine: str) -> str:
        return f"system:eap:{machine}"

    # Called from the machine connections. Nothing here waits for the MES.

    def lot_completed(self, machine: str, lot_id: str, run_id: str, values: dict[str, float],
                      defects: dict[str, int]) -> None:
        self.outbox.add(f"lots/{quote(lot_id, safe='')}/track-out", {
            "actor": self._actor(machine), "request_id": f"{run_id}:out", "values": values,
            "defects": defects})

    def lot_interrupted(self, machine: str, lot_id: str, run_id: str, reason: str) -> None:
        """Ask for a hold. The lot can still finish this step; a person decides what follows."""
        log.warning("%s: %s was interrupted: %s", machine, lot_id, reason)
        self.outbox.add(f"lots/{quote(lot_id, safe='')}/holds", {
            "actor": self._actor(machine), "request_id": f"{run_id}:hold", "source": "equipment",
            "source_ref": run_id, "reason": f"{machine} interrupted processing: {reason}"})

    def alarm(self, machine: str, alarm_id: int, text: str, active: bool) -> None:
        log.warning("%s alarm %s %s: %s", machine, alarm_id, "on" if active else "off", text)
        if active and alarm_id in self.stop_alarms:
            self.outbox.add(f"machines/{quote(machine, safe='')}/status", {
                "actor": self._actor(machine), "request_id": uuid.uuid4().hex, "status": "DOWN",
                "reason": f"alarm {alarm_id}: {text}"})

    # Called from the main loop.

    def step(self) -> None:
        """Send what is waiting, then give free machines work. Raises Unavailable."""
        self.flush()
        self.dispatch()

    def flush(self) -> None:
        while message := self.outbox.first():
            message_id, path, body = message
            try:
                self.mes.post(path, body)
            except Refused as exc:
                log.error("the MES refused %s: %s", path, exc)
                self.outbox.close(message_id, "refused", str(exc))
            else:
                self.outbox.close(message_id, "sent")

    def dispatch(self) -> None:
        starting = self.outbox.starting()
        machines = self.mes.get("machines")
        waiting = [x for x in self.mes.get("lots?status=QUEUED") if not x["open_holds"]]
        for m in machines:
            name = m["machine_id"]
            tool = self.tools.get(name)
            if tool is None or not tool.ready():
                continue
            if name in starting:  # interrupted halfway: do it again with the same run_id
                lot, run_id = starting[name]
            elif (m["status"] != "UP" or m["lot_id"]
                  or time.monotonic() < self._not_before.get(name, 0)):
                continue
            else:
                lot = next((x for x in waiting if x["operation"] in m["operations"]), None)
                if lot is None:
                    continue
                run_id = uuid.uuid4().hex
                lot["materials"] = self.materials.get(name, [])  # as loaded now
                self.outbox.begin_start(name, lot, run_id)
            waiting = [x for x in waiting if x["lot_id"] != lot["lot_id"]]
            self._start(name, tool, lot, run_id, again=name in starting)

    def _start(self, machine: str, tool: Tool, lot: dict, run_id: str, again: bool) -> None:
        """Track in first: the MES checks the hold, the route and the machine."""
        lot_id = lot["lot_id"]
        path = f"lots/{quote(lot_id, safe='')}/"
        try:
            self.mes.post(path + "track-in", {
                "actor": self._actor(machine), "request_id": f"{run_id}:in",
                "machine_id": machine, "materials": lot["materials"]})
        except Refused as exc:  # somebody was faster, or put the lot on hold
            log.info("%s not started on %s: %s", lot_id, machine, exc)
            self.outbox.end_start(machine)
            self._not_before[machine] = time.monotonic() + self.pause
            return
        if again and not any(m["machine_id"] == machine and m["lot_id"] == lot_id
                             for m in self.mes.get("machines")):
            self.outbox.end_start(machine)  # it has finished, or a person cancelled it
            return
        started = tool.start(lot_id, run_id, lot["product_id"], lot["qty"])
        if started is None:
            # Cancelling could free a lot that is being processed, so ask again later.
            log.error("%s gave no answer for %s, will ask again", machine, lot_id)
            return
        if not started:
            log.warning("%s refused %s", machine, lot_id)
            self._not_before[machine] = time.monotonic() + self.pause
            self.outbox.add(path + "cancel-track-in", {
                "actor": self._actor(machine), "request_id": f"{run_id}:cancel",
                "reason": "the machine refused to start"})
        self.outbox.end_start(machine)


class GemTool:
    """The host side of one machine's SECS/GEM connection."""

    def __init__(self, name: str, settings: dict, cfg: dict, eap: Eap, reply_timeout: float = 10):
        import secsgem.common
        import secsgem.gem
        import secsgem.hsms

        self.name, self.cfg, self.eap = name, cfg, eap
        self._names = {v: k for kind in ("variables", "values", "defects")
                       for k, v in cfg[kind].items()}
        ids = cfg["variables"]
        self._reports = {
            "lot_completed": [ids["LOT_ID"], ids["RUN_ID"],
                              *(cfg["values"][v] for v in settings.get("values", [])),
                              *(cfg["defects"][d] for d in settings.get("defects", []))],
            "lot_interrupted": [ids["LOT_ID"], ids["RUN_ID"], ids["REASON"]]}
        self._communicating = secsgem.gem.communication_state_machine.CommunicationState\
            .COMMUNICATING
        self._host = secsgem.gem.GemHostHandler(secsgem.hsms.HsmsSettings(
            address=settings.get("address", "127.0.0.1"), port=settings["port"],
            connect_mode=secsgem.hsms.HsmsConnectMode.ACTIVE, session_id=0,
            device_type=secsgem.common.DeviceType.HOST, t3=reply_timeout, t5=2))
        self._subscribed = False
        self._host.events.disconnected += self._on_disconnected
        self._host.events.collection_event_received += self._on_event
        self._host.events.alarm_received += self._on_alarm
        self._host.enable()

    def _on_disconnected(self, _) -> None:
        self._subscribed = False

    def ready(self) -> bool:
        """Connected and reporting. Subscribes after each new connection, so call it often."""
        if self._host.communication_state.current != self._communicating:
            return False
        if not self._subscribed:
            try:
                self._host.go_online()
                self._host.clear_collection_events()
                for event, report in self._reports.items():
                    self._host.subscribe_collection_event(self.cfg["events"][event], report)
                for alarm_id in self.cfg["alarms"]:
                    self._host.enable_alarm(alarm_id)
            except Exception as exc:  # the library raises many types when a link drops
                log.warning("%s: could not subscribe, will retry: %r", self.name, exc)
                return False
            self._subscribed = True
            log.info("%s connected", self.name)
        return True

    def start(self, lot_id: str, run_id: str, product: str, qty: int) -> bool | None:
        try:
            answer = self._host.send_remote_command("LOT_START", [
                ["LOT_ID", lot_id], ["RUN_ID", run_id], ["PRODUCT", product], ["QTY", str(qty)]])
            return answer.HCACK.get() in (0, 4, 5)  # done, will finish later, already started
        except Exception as exc:  # no reply
            log.warning("%s: no answer to LOT_START: %r", self.name, exc)
            return None

    # An exception in these two stops the library from acknowledging, so the machine sends again.

    def _on_event(self, data: dict) -> None:
        event = data["ceid"].get()
        got = {self._names[v["dvid"]]: v["value"] for v in data["values"]}
        if event == self.cfg["events"]["lot_interrupted"]:
            self.eap.lot_interrupted(self.name, got["LOT_ID"], got["RUN_ID"], got["REASON"])
            return
        if event != self.cfg["events"]["lot_completed"]:
            return
        self.eap.lot_completed(
            self.name, got["LOT_ID"], got["RUN_ID"],
            {k: float(v) for k, v in got.items() if k in self.cfg["values"]},
            {k: int(v) for k, v in got.items() if k in self.cfg["defects"]})

    def _on_alarm(self, data: dict) -> None:
        self.eap.alarm(self.name, data["alid"].get(), data["text"].get(),
                       bool(data["code"].get() & 0x80))  # the top bit: set or cleared


def run(cfg: dict, url: str, outbox: str | Path, poll: float = 1, pause: float = 30,
        stop: threading.Event | None = None) -> None:
    eap = Eap(MesClient(url), Outbox(outbox), {k for k, a in cfg["alarms"].items() if a["stop"]},
              {m: s.get("materials", []) for m, s in cfg["machines"].items()}, pause)
    eap.tools = {m: GemTool(m, s, cfg, eap) for m, s in cfg["machines"].items()}
    away = False
    while not (stop and stop.is_set()):
        for tool in eap.tools.values():
            tool.ready()
        try:
            eap.step()
            if away:
                log.info("the MES is back")
            away = False
        except Unavailable as exc:
            if not away:
                log.warning("the MES is away, reports are being kept: %s", exc)
            away = True
        time.sleep(poll)
