"""The lot state machine. Every change to a lot goes through `MES`.

Each action is one transaction: it checks the rules, updates the state tables and appends to the
event log. A rejected action changes nothing. See docs/DESIGN.md for the rules.
"""

import json
import math
import sqlite3
from collections.abc import Callable, Iterable, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from importlib.resources import files
from pathlib import Path

SYSTEM = "system:"  # prefix for actors that are programs; they may never release a hold


class MESError(Exception):
    """Base class for errors the caller can act on."""


class NotFound(MESError):
    pass


class Rejected(MESError):
    """The action breaks a rule in the current state."""


class _NoChange(Exception):
    """Raised by an action body when the work is already done: roll back and log nothing."""


@dataclass(frozen=True)
class Item:
    """A value recorded at track-out. The limits are engineering specs, not control limits."""

    name: str
    kind: str = "METRIC"  # or "PARAM"
    low: float | None = None
    high: float | None = None
    required: bool = True


@dataclass(frozen=True)
class Step:
    operation: str
    items: tuple[Item, ...] = ()


@dataclass
class _Tx:
    db: sqlite3.Connection
    now: str
    follow_ups: list[tuple[str, str, str, dict]] = field(default_factory=list)

    def one(self, what: str, sql: str, *args) -> sqlite3.Row:
        row = self.db.execute(sql, args).fetchone()
        if row is None:
            raise NotFound(f"{what} not found: {args[0]}")
        return row

    def lot(self, lot_id: str) -> sqlite3.Row:
        return self.one("lot", "SELECT * FROM lot WHERE lot_id=?", lot_id)

    def open_holds(self, lot_id: str) -> list[int]:
        return [r["hold_id"] for r in self.db.execute(
            "SELECT hold_id FROM hold WHERE lot_id=? AND released_at IS NULL", (lot_id,))]


def _utc_now() -> datetime:
    return datetime.now(UTC)


class MES:
    def __init__(self, path: str | Path, clock: Callable[[], datetime] = _utc_now,
                 durable: bool = True):
        """`clock` must return timezone-aware times. The simulator passes its own.

        `durable=False` is for simulated data only. It is much faster, but it can lose data in a
        power cut, works in one thread only, and keeps the file open until `close`.
        """
        self.path, self.clock, self.durable = Path(path), clock, durable
        self._kept: sqlite3.Connection | None = None
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as db:
            if not db.execute("SELECT 1 FROM sqlite_master WHERE name='lot'").fetchone():
                db.executescript(files("mini_mes").joinpath("schema.sql").read_text("utf-8"))

    @contextmanager
    def _connect(self):
        if self._kept is not None:
            yield self._kept
            return
        db = sqlite3.connect(self.path, timeout=10, isolation_level=None)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys = ON")
        if not self.durable:
            db.execute("PRAGMA synchronous = OFF")
            db.execute("PRAGMA journal_mode = MEMORY")
            self._kept = db
        try:
            yield db
        finally:
            if self._kept is None:
                db.close()

    def close(self) -> None:
        if self._kept is not None:
            self._kept.close()
            self._kept = None

    def _act(self, kind: str, actor: str, request_id: str | None, lot_id: str | None,
             request: dict, body: Callable[[_Tx], dict | None]) -> None:
        if not actor.strip():
            raise Rejected("actor is required")
        request = json.loads(json.dumps(request))  # compare retries in stored form
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")  # take the write lock before reading any state
            try:
                if request_id is not None:
                    old = db.execute("SELECT * FROM event WHERE request_id=?",
                                     (request_id,)).fetchone()
                    if old:
                        same = (old["type"], old["actor"], old["lot_id"]) == (kind, actor, lot_id)
                        if not same or json.loads(old["payload"])["request"] != request:
                            raise Rejected(f"request_id {request_id} was used for another action")
                        db.execute("ROLLBACK")
                        return
                now = self.clock().astimezone(UTC).isoformat(timespec="microseconds")
                tx = _Tx(db, now)
                payload = {"request": request, "result": body(tx) or {}}
                insert = ("INSERT INTO event (at, actor, type, lot_id, payload, request_id)"
                          " VALUES (?,?,?,?,?,?)")
                db.execute(insert, (now, actor, kind, lot_id, json.dumps(payload), request_id))
                for f_kind, f_actor, f_lot, result in tx.follow_ups:
                    db.execute(insert, (now, f_actor, f_kind, f_lot,
                                        json.dumps({"request": {}, "result": result}), None))
                db.execute("COMMIT")
            except BaseException as exc:
                if db.in_transaction:
                    db.execute("ROLLBACK")
                if isinstance(exc, _NoChange):
                    return
                if isinstance(exc, sqlite3.IntegrityError):
                    raise Rejected(f"database constraint: {exc}") from exc
                raise

    # Master data -----------------------------------------------------------

    def _insert(self, kind: str, actor: str, sql: str, **values) -> None:
        self._act(kind, actor, None, None, values,
                  lambda tx: tx.db.execute(sql, values) and None)

    def add_product(self, product_id: str, name: str, *, actor: str) -> None:
        self._insert("ADD_PRODUCT", actor, "INSERT INTO product VALUES (:product_id, :name)",
                     product_id=product_id, name=name)

    def add_defect_code(self, code: str, name: str, *, actor: str) -> None:
        self._insert("ADD_DEFECT_CODE", actor, "INSERT INTO defect_code VALUES (:code, :name)",
                     code=code, name=name)

    def add_material_lot(self, material_lot_id: str, material: str,
                         property_value: float | None = None, *, actor: str) -> None:
        self._insert("ADD_MATERIAL_LOT", actor,
                     "INSERT INTO material_lot VALUES (:material_lot_id, :material, :value)",
                     material_lot_id=material_lot_id, material=material, value=property_value)

    def add_machine(self, machine_id: str, operations: Iterable[str], *, actor: str) -> None:
        operations = list(operations)

        def body(tx: _Tx) -> None:
            tx.db.execute("INSERT INTO machine (machine_id) VALUES (?)", (machine_id,))
            tx.db.executemany("INSERT INTO operation_machine VALUES (?,?)",
                              [(op, machine_id) for op in operations])
        self._act("ADD_MACHINE", actor, None, None,
                  {"machine_id": machine_id, "operations": operations}, body)

    def set_machine_status(self, machine_id: str, status: str, reason: str = "", *, actor: str,
                           request_id: str | None = None) -> None:
        """Programs may take a machine down, but only a person can bring it back up.

        A machine that goes down mid-step still lets its lot track out.
        """
        if status == "UP" and actor.startswith(SYSTEM):
            raise Rejected("only a person can return a machine to service")

        def body(tx: _Tx) -> None:
            tx.one("machine", "SELECT 1 FROM machine WHERE machine_id=?", machine_id)
            tx.db.execute("UPDATE machine SET status=? WHERE machine_id=?", (status, machine_id))
        self._act("SET_MACHINE_STATUS", actor, request_id, None,
                  {"machine_id": machine_id, "status": status, "reason": reason}, body)

    def release_route(self, product_id: str, steps: Iterable[Step], *, actor: str) -> None:
        """Add the next route version. New work orders use it; existing ones keep theirs."""
        steps = list(steps)
        if not steps:
            raise Rejected("a route needs at least one step")

        def body(tx: _Tx) -> dict:
            tx.one("product", "SELECT 1 FROM product WHERE product_id=?", product_id)
            version = tx.db.execute("SELECT COALESCE(MAX(version), 0) + 1 FROM route"
                                    " WHERE product_id=?", (product_id,)).fetchone()[0]
            route_id = tx.db.execute(
                "INSERT INTO route (product_id, version, released_at) VALUES (?,?,?)",
                (product_id, version, tx.now)).lastrowid
            for seq, step in enumerate(steps, 1):
                tx.db.execute("INSERT INTO route_step VALUES (?,?,?)",
                              (route_id, seq, step.operation))
                tx.db.executemany(
                    "INSERT INTO collection_item VALUES (?,?,?,?,?,?,?)",
                    [(route_id, seq, i.name, i.kind, int(i.required), i.low, i.high)
                     for i in step.items])
            return {"route_id": route_id, "version": version}
        self._act("RELEASE_ROUTE", actor, None, None,
                  {"product_id": product_id, "operations": [s.operation for s in steps]}, body)

    # Execution -------------------------------------------------------------

    def create_work_order(self, work_order_id: str, product_id: str, qty: int, *, actor: str,
                          request_id: str | None = None) -> None:
        def body(tx: _Tx) -> dict:
            route = tx.one("released route for product",
                           "SELECT route_id FROM route WHERE product_id=?"
                           " ORDER BY version DESC LIMIT 1", product_id)
            tx.db.execute("INSERT INTO work_order VALUES (?,?,?,?)",
                          (work_order_id, route["route_id"], qty, tx.now))
            return {"route_id": route["route_id"]}
        self._act("CREATE_WORK_ORDER", actor, request_id, None,
                  {"work_order_id": work_order_id, "product_id": product_id, "qty": qty}, body)

    def create_lot(self, lot_id: str, work_order_id: str, qty: int, *, actor: str,
                   request_id: str | None = None) -> dict:
        def body(tx: _Tx) -> None:
            order = tx.one("work order", "SELECT * FROM work_order WHERE work_order_id=?",
                           work_order_id)
            if qty <= 0:
                raise Rejected("lot quantity must be positive")
            used = tx.db.execute("SELECT COALESCE(SUM(start_qty), 0) FROM lot"
                                 " WHERE work_order_id=?", (work_order_id,)).fetchone()[0]
            if used + qty > order["qty"]:
                raise Rejected(f"only {order['qty'] - used} units left on {work_order_id}")
            tx.db.execute("INSERT INTO lot (lot_id, work_order_id, route_id, seq, start_qty, qty)"
                          " VALUES (?,?,?,1,?,?)",
                          (lot_id, work_order_id, order["route_id"], qty, qty))
        self._act("CREATE_LOT", actor, request_id, lot_id,
                  {"work_order_id": work_order_id, "qty": qty}, body)
        return self.lot(lot_id)

    def track_in(self, lot_id: str, machine_id: str, materials: Iterable[str] = (), *,
                 actor: str, request_id: str | None = None) -> dict:
        materials = sorted(set(materials))

        def body(tx: _Tx) -> dict:
            lot = tx.lot(lot_id)
            if lot["status"] != "QUEUED":
                raise Rejected(f"{lot_id} is {lot['status']}, not QUEUED")
            if holds := tx.open_holds(lot_id):
                raise Rejected(f"{lot_id} has open holds: {holds}")
            machine = tx.one("machine", "SELECT * FROM machine WHERE machine_id=?", machine_id)
            if machine["status"] != "UP":
                raise Rejected(f"{machine_id} is {machine['status']}")
            operation = tx.db.execute("SELECT operation FROM route_step WHERE route_id=? AND seq=?",
                                      (lot["route_id"], lot["seq"])).fetchone()[0]
            if not tx.db.execute("SELECT 1 FROM operation_machine WHERE operation=?"
                                 " AND machine_id=?", (operation, machine_id)).fetchone():
                raise Rejected(f"{machine_id} is not qualified for {operation}")
            busy = tx.db.execute("SELECT lot_id FROM lot_step WHERE machine_id=?"
                                 " AND ended_at IS NULL", (machine_id,)).fetchone()
            if busy:
                raise Rejected(f"{machine_id} is running {busy['lot_id']}")
            for m in materials:
                tx.one("material lot", "SELECT 1 FROM material_lot WHERE material_lot_id=?", m)
            pass_no = 1 + tx.db.execute("SELECT COUNT(*) FROM lot_step WHERE lot_id=? AND seq=?",
                                        (lot_id, lot["seq"])).fetchone()[0]
            step_id = tx.db.execute(
                "INSERT INTO lot_step (lot_id, seq, operation, pass_no, machine_id, started_at,"
                " qty_in) VALUES (?,?,?,?,?,?,?)",
                (lot_id, lot["seq"], operation, pass_no, machine_id, tx.now,
                 lot["qty"])).lastrowid
            tx.db.executemany("INSERT INTO step_material VALUES (?,?)",
                              [(step_id, m) for m in materials])
            tx.db.execute("UPDATE lot SET status='RUNNING' WHERE lot_id=?", (lot_id,))
            return {"operation": operation, "pass_no": pass_no}
        self._act("TRACK_IN", actor, request_id, lot_id,
                  {"machine_id": machine_id, "materials": materials}, body)
        return self.lot(lot_id)

    def cancel_track_in(self, lot_id: str, reason: str, *, actor: str,
                        request_id: str | None = None) -> dict:
        """Undo a track-in when the machine never started. The event log keeps both actions."""
        if not reason.strip():
            raise Rejected("a cancelled track-in needs a reason")

        def body(tx: _Tx) -> dict:
            lot = tx.lot(lot_id)
            if lot["status"] != "RUNNING":
                raise Rejected(f"{lot_id} is {lot['status']}, not RUNNING")
            step = tx.db.execute("SELECT * FROM lot_step WHERE lot_id=? AND ended_at IS NULL",
                                 (lot_id,)).fetchone()
            # The pass never happened, so it must not count as rework or as use of a material.
            tx.db.execute("DELETE FROM step_material WHERE lot_step_id=?", (step["lot_step_id"],))
            tx.db.execute("DELETE FROM lot_step WHERE lot_step_id=?", (step["lot_step_id"],))
            tx.db.execute("UPDATE lot SET status='QUEUED' WHERE lot_id=?", (lot_id,))
            return {"operation": step["operation"], "machine_id": step["machine_id"]}
        self._act("CANCEL_TRACK_IN", actor, request_id, lot_id, {"reason": reason}, body)
        return self.lot(lot_id)

    def track_out(self, lot_id: str, values: Mapping[str, float] | None = None,
                  defects: Mapping[str, int] | None = None, *, actor: str,
                  request_id: str | None = None) -> dict:
        """Finish the running step. `defects` counts rejected units, each under one code."""
        values, defects = dict(values or {}), dict(defects or {})

        def body(tx: _Tx) -> dict:
            lot = tx.lot(lot_id)
            if lot["status"] != "RUNNING":
                raise Rejected(f"{lot_id} is {lot['status']}, not RUNNING")
            step = tx.db.execute("SELECT * FROM lot_step WHERE lot_id=? AND ended_at IS NULL",
                                 (lot_id,)).fetchone()
            items = {r["name"]: r for r in tx.db.execute(
                "SELECT * FROM collection_item WHERE route_id=? AND seq=?",
                (lot["route_id"], lot["seq"]))}
            if unknown := sorted(set(values) - set(items)):
                raise Rejected(f"values not on the route: {unknown}")
            if missing := sorted(n for n, i in items.items() if i["required"] and n not in values):
                raise Rejected(f"required values missing: {missing}")
            if bad := sorted(n for n, v in values.items() if not math.isfinite(v)):
                raise Rejected(f"values are not finite numbers: {bad}")
            for code, units in defects.items():
                tx.one("defect code", "SELECT 1 FROM defect_code WHERE code=?", code)
                if not isinstance(units, int) or units < 0:
                    raise Rejected(f"defect count for {code} must be a whole number, 0 or more")
            qty_out = step["qty_in"] - sum(defects.values())
            if qty_out < 0:
                raise Rejected(f"{sum(defects.values())} defects exceed {step['qty_in']} units")

            tx.db.execute("UPDATE lot_step SET ended_at=?, qty_out=? WHERE lot_step_id=?",
                          (tx.now, qty_out, step["lot_step_id"]))
            tx.db.executemany("INSERT INTO step_value VALUES (?,?,?)",
                              [(step["lot_step_id"], n, v) for n, v in values.items()])
            tx.db.executemany("INSERT INTO step_defect VALUES (?,?,?)",
                              [(step["lot_step_id"], c, u) for c, u in defects.items() if u])
            last = tx.db.execute("SELECT MAX(seq) FROM route_step WHERE route_id=?",
                                 (lot["route_id"],)).fetchone()[0]
            done = lot["seq"] == last
            tx.db.execute("UPDATE lot SET status=?, seq=?, qty=? WHERE lot_id=?",
                          ("COMPLETED" if done else "QUEUED", lot["seq"] + (not done), qty_out,
                           lot_id))

            out = [f"{n}={v:g} outside [{_limit(items[n]['spec_low'])},"
                   f" {_limit(items[n]['spec_high'])}]"
                   for n, v in sorted(values.items()) if _outside(items[n], v)]
            if out:
                self._open_hold(tx, lot_id, "spec", str(step["lot_step_id"]), "; ".join(out),
                                SYSTEM + "spec")
                tx.follow_ups.append(("PLACE_HOLD", SYSTEM + "spec", lot_id,
                                      {"source": "spec", "reason": "; ".join(out)}))
            if qty_out == 0:
                closed = self._scrap(tx, lot_id, SYSTEM + "mes", "no good units left")
                tx.follow_ups.append(("SCRAP_LOT", SYSTEM + "mes", lot_id,
                                      {"units": 0, "holds_closed": closed}))
            return {"operation": step["operation"], "pass_no": step["pass_no"],
                    "qty_out": qty_out}
        self._act("TRACK_OUT", actor, request_id, lot_id,
                  {"values": values, "defects": defects}, body)
        return self.lot(lot_id)

    # Holds -----------------------------------------------------------------

    @staticmethod
    def _open_hold(tx: _Tx, lot_id: str, source: str, source_ref: str | None, reason: str,
                   actor: str) -> int:
        return tx.db.execute(
            "INSERT INTO hold (lot_id, source, source_ref, reason, placed_by, placed_at)"
            " VALUES (?,?,?,?,?,?)", (lot_id, source, source_ref, reason, actor, tx.now)).lastrowid

    @staticmethod
    def _scrap(tx: _Tx, lot_id: str, actor: str, note: str) -> list[int]:
        closed = tx.open_holds(lot_id)
        tx.db.execute("UPDATE hold SET released_by=?, released_at=?, disposition='SCRAP',"
                      " release_note=? WHERE lot_id=? AND released_at IS NULL",
                      (actor, tx.now, note, lot_id))
        tx.db.execute("UPDATE lot SET status='SCRAPPED', qty=0 WHERE lot_id=?", (lot_id,))
        return closed

    def place_hold(self, lot_id: str, reason: str, *, actor: str, source: str = "operator",
                   source_ref: str | None = None, request_id: str | None = None) -> dict:
        """Stop a lot before its next step.

        With a `source_ref` the call is repeatable: the same source, reference and lot never open
        a second hold, even after a person released the first one.
        """
        if source not in ("operator", "lotwatch", "equipment"):
            raise Rejected(f"unknown hold source: {source}")
        if source != "operator" and not source_ref:
            raise Rejected("an automatic hold needs a source_ref")
        if not reason.strip():
            raise Rejected("a hold needs a reason")

        def body(tx: _Tx) -> dict:
            if source_ref is not None and tx.db.execute(
                    "SELECT 1 FROM hold WHERE source=? AND source_ref=? AND lot_id=?",
                    (source, source_ref, lot_id)).fetchone():
                raise _NoChange
            if tx.lot(lot_id)["status"] == "SCRAPPED":
                raise Rejected(f"{lot_id} is SCRAPPED")
            return {"hold_id": self._open_hold(tx, lot_id, source, source_ref, reason, actor)}
        self._act("PLACE_HOLD", actor, request_id, lot_id,
                  {"source": source, "source_ref": source_ref, "reason": reason}, body)
        return self.lot(lot_id)

    def release_hold(self, hold_id: int, disposition: str, note: str, *, actor: str,
                     rework_seq: int | None = None, request_id: str | None = None) -> dict:
        """Close a hold: CONTINUE, REWORK (back to step `rework_seq`) or SCRAP (closes all)."""
        if actor.startswith(SYSTEM):
            raise Rejected("only a person can release a hold")
        if disposition not in ("CONTINUE", "REWORK", "SCRAP"):
            raise Rejected(f"unknown disposition: {disposition}")
        if (disposition == "REWORK") != (rework_seq is not None):
            raise Rejected("rework_seq is required for REWORK and only for REWORK")
        if not note.strip():
            raise Rejected("a release needs a note")
        with self._connect() as db:
            row = db.execute("SELECT lot_id FROM hold WHERE hold_id=?", (hold_id,)).fetchone()
        if row is None:
            raise NotFound(f"hold not found: {hold_id}")
        lot_id = row["lot_id"]  # never changes, so reading it outside the transaction is safe

        def body(tx: _Tx) -> dict:
            lot = tx.lot(lot_id)
            if hold_id not in tx.open_holds(lot_id):
                raise Rejected(f"hold {hold_id} is already released")
            if disposition != "CONTINUE" and lot["status"] == "RUNNING":
                raise Rejected(f"{lot_id} is RUNNING; track it out first")
            if disposition == "SCRAP":
                return {"units": lot["qty"], "holds_closed": self._scrap(tx, lot_id, actor, note)}
            if disposition == "REWORK":
                last_done = lot["seq"] - (lot["status"] == "QUEUED")
                if not 1 <= rework_seq <= last_done:
                    raise Rejected(f"step {rework_seq} has not been passed yet")
                tx.db.execute("UPDATE lot SET status='QUEUED', seq=? WHERE lot_id=?",
                              (rework_seq, lot_id))
            tx.db.execute("UPDATE hold SET released_by=?, released_at=?, disposition=?,"
                          " release_note=? WHERE hold_id=?",
                          (actor, tx.now, disposition, note, hold_id))
            return {"from_seq": lot["seq"]}
        self._act("RELEASE_HOLD", actor, request_id, lot_id,
                  {"hold_id": hold_id, "disposition": disposition, "note": note,
                   "rework_seq": rework_seq}, body)
        return self.lot(lot_id)

    # Queries ---------------------------------------------------------------

    def _rows(self, sql: str, *args) -> list[dict]:
        with self._connect() as db:
            return [dict(r) for r in db.execute(sql, args)]

    def lot(self, lot_id: str) -> dict:
        rows = self._rows("SELECT * FROM lot WHERE lot_id=?", lot_id)
        if not rows:
            raise NotFound(f"lot not found: {lot_id}")
        return {**rows[0], "open_holds": [h["hold_id"] for h in self.holds(lot_id)
                                          if h["released_at"] is None]}

    def lots(self, status: str | None = None) -> list[dict]:
        """Every lot with the operation it is at and its number of open holds."""
        return self._rows(
            "SELECT l.*, r.product_id, s.operation, (SELECT COUNT(*) FROM hold h"
            "   WHERE h.lot_id = l.lot_id AND h.released_at IS NULL) AS open_holds"
            " FROM lot l JOIN route r USING (route_id)"
            " JOIN route_step s ON s.route_id = l.route_id AND s.seq = l.seq"
            " WHERE ? IS NULL OR l.status = ? ORDER BY l.lot_id", status, status)

    def machines(self) -> list[dict]:
        """Every machine with its operations, the lot it is running and its last status change."""
        rows = self._rows(
            "SELECT m.machine_id, m.status, s.lot_id, e.actor AS changed_by, e.at AS changed_at,"
            " json_extract(e.payload, '$.request.reason') AS reason,"
            " (SELECT json_group_array(operation) FROM operation_machine o"
            "   WHERE o.machine_id = m.machine_id) AS operations"
            " FROM machine m LEFT JOIN lot_step s"
            "  ON s.machine_id = m.machine_id AND s.ended_at IS NULL"
            " LEFT JOIN event e ON e.event_id = (SELECT MAX(event_id) FROM event"
            "  WHERE type='SET_MACHINE_STATUS'"
            "  AND json_extract(payload, '$.request.machine_id') = m.machine_id)"
            " ORDER BY m.machine_id")
        return [{**r, "operations": sorted(json.loads(r["operations"]))} for r in rows]

    def operations(self) -> list[str]:
        """Every operation on a route, in route order."""
        return [r["operation"] for r in self._rows(
            "SELECT operation FROM route_step GROUP BY operation ORDER BY MIN(seq), operation")]

    def open_holds(self) -> list[dict]:
        return self._rows("SELECT * FROM hold WHERE released_at IS NULL ORDER BY hold_id")

    def material_lot(self, material_lot_id: str) -> dict:
        rows = self._rows("SELECT * FROM material_lot WHERE material_lot_id=?", material_lot_id)
        if not rows:
            raise NotFound(f"material lot not found: {material_lot_id}")
        return rows[0]

    def holds(self, lot_id: str) -> list[dict]:
        return self._rows("SELECT * FROM hold WHERE lot_id=? ORDER BY hold_id", lot_id)

    def history(self, lot_id: str) -> list[dict]:
        rows = self._rows("SELECT * FROM event WHERE lot_id=? ORDER BY event_id", lot_id)
        return [{**r, "payload": json.loads(r["payload"])} for r in rows]

    def trace_back(self, lot_id: str) -> list[dict]:
        """Every machine and material lot that touched a lot, rework included."""
        return self._rows(
            "SELECT s.seq, s.pass_no, s.operation, s.machine_id, s.started_at, s.ended_at,"
            " m.material_lot_id FROM lot_step s LEFT JOIN step_material m USING (lot_step_id)"
            " WHERE s.lot_id=? ORDER BY s.lot_step_id, m.material_lot_id", lot_id)

    def trace_forward(self, material_lot_id: str) -> list[str]:
        """Every lot that used a material lot."""
        return [r["lot_id"] for r in self._rows(
            "SELECT DISTINCT s.lot_id FROM step_material m JOIN lot_step s USING (lot_step_id)"
            " WHERE m.material_lot_id=? ORDER BY s.lot_id", material_lot_id)]


def _outside(item: sqlite3.Row, value: float) -> bool:
    low, high = item["spec_low"], item["spec_high"]
    return (low is not None and value < low) or (high is not None and value > high)


def _limit(value: float | None) -> str:
    return "none" if value is None else f"{value:g}"
