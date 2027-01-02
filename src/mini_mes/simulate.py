"""A fictional moulding line that runs lots through the MES on a simulated clock.

Faults have known causes. Which passes they touched is returned by `run` and never written to the
MES, so nothing that reads the MES can see the answers.
"""

import heapq
import random
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from itertools import count
from pathlib import Path

from .execution import MES, Item, Step

START = datetime(2026, 1, 1, tzinfo=UTC)
MACHINES = {"MOLD": ("MOLD-1", "MOLD-2", "MOLD-3"), "COAT": ("COAT-1", "COAT-2"),
            "TEST": ("TEST-1",)}
HOURS = {"MOLD": 3.0, "COAT": 2.0, "TEST": 0.8}  # mean time per pass
RELEASE_EVERY = 1.25    # hours between lots; the slowest operation needs 1 hour per lot
REVIEW_AFTER = 4.0      # hours until a person looks at a hold
LOT_QTY = 1000
LOTS_PER_MATERIAL = 20
DEFECT_CODES = {"MOLD": "SHORT_SHOT", "COAT": "FLASH", "TEST": "SCRATCH"}

# operation -> value: (kind, normal spread). Specs are 6 spreads wide each side.
VALUES = {
    "MOLD": {"part_weight_g": ("METRIC", 0.10), "wall_mm": ("METRIC", 0.02),
             "mold_temp_c": ("PARAM", 1.0)},
    "COAT": {"coat_um": ("METRIC", 0.8), "oven_temp_c": ("PARAM", 1.0)},
    "TEST": {},
}
NOMINAL = {
    "P-100": {"part_weight_g": 20.0, "wall_mm": 2.0, "mold_temp_c": 210.0, "coat_um": 30.0,
              "oven_temp_c": 140.0},
    "P-200": {"part_weight_g": 24.0, "wall_mm": 2.4, "mold_temp_c": 222.0, "coat_um": 34.0,
              "oven_temp_c": 146.0},
}


@dataclass(frozen=True)
class Fault:
    """Shifts `value` by `size` spreads while lots number `start` to `stop` - 1 are processed."""

    fault_id: str
    cause: str        # "machine", "material" or "parameter"
    target: str       # machine id, material lot id or parameter name
    operation: str
    value: str
    size: float
    start: int = 0
    stop: int = 10**9


def default_faults(lots: int) -> list[Fault]:
    """One fault of each cause, after enough normal lots to set control limits.

    At 4 spreads most affected lots stay inside the specs (6 spreads), so spec checks alone miss
    them. That gap is what statistical monitoring is for.
    """
    material = f"R{int(lots * 0.65) // LOTS_PER_MATERIAL:03d}"
    return [
        Fault("F1", "machine", "MOLD-2", "MOLD", "wall_mm", 4, int(lots * .45), int(lots * .57)),
        Fault("F2", "material", material, "MOLD", "part_weight_g", 4),
        Fault("F3", "parameter", "oven_temp_c", "COAT", "coat_um", 4,
              int(lots * .80), int(lots * .88)),
    ]


class Simulator:
    def __init__(self, path: str | Path, lots: int = 400, seed: int = 0,
                 faults: list[Fault] | None = None,
                 monitor: Callable[[MES], Callable[[], list[dict]]] | None = None,
                 monitor_every: float = 1.0):
        """`monitor` gets the MES and returns a function that may place holds, such as
        `LotWatchLink.sync`. It is called every `monitor_every` simulated hours, or right after
        each track-out if that is 0. What it returns is collected in `placed`."""
        self.n, self.rng = lots, random.Random(seed)
        self.faults = default_faults(lots) if faults is None else faults
        self.now = START
        self.mes = MES(path, clock=lambda: self.now, durable=False)
        self.truth: list[dict] = []
        self.placed: list[dict] = []
        self._monitor, self._monitor_every = monitor and monitor(self.mes), monitor_every
        self._heap: list[tuple] = []
        self._order = count()  # ties are handled first come, first served
        self._queue: dict[str, list[str]] = {op: [] for op in MACHINES}
        self._product: dict[str, str] = {}
        self._idle = {m for ms in MACHINES.values() for m in ms}

    def run(self, hours: float | None = None) -> dict:
        """Run until every lot is finished, or stop after `hours` and leave work in progress.

        Returns counts and the fault truth.
        """
        end = None if hours is None else START + timedelta(hours=hours)
        self._set_up()
        for i in range(self.n):
            self._at(i * RELEASE_EVERY, self._release_lot, i)
        if self._monitor and self._monitor_every:
            self._at(self._monitor_every, self._run_monitor)
        while self._heap and (end is None or self._heap[0][0] <= end):
            self.now, _, action, args = heapq.heappop(self._heap)
            action(*args)
            self._dispatch()
        lots = self.mes.lots()
        return {"lots": len(lots), "finished_at": self.now.isoformat(),
                **{s.lower(): sum(x["status"] == s for x in lots)
                   for s in ("QUEUED", "RUNNING", "COMPLETED", "SCRAPPED")},
                "truth": self.truth}

    def _at(self, hours: float, action, *args) -> None:
        heapq.heappush(self._heap, (self.now + timedelta(hours=hours), next(self._order), action,
                                    args))

    def _set_up(self) -> None:
        by = {"actor": "sim-engineer"}
        for op, code in DEFECT_CODES.items():
            self.mes.add_defect_code(code, f"found at {op}", **by)
            for machine in MACHINES[op]:
                self.mes.add_machine(machine, [op], **by)
        for product, nominal in NOMINAL.items():
            self.mes.add_product(product, "demo part", **by)
            self.mes.release_route(product, [Step(op, tuple(
                Item(name, kind, nominal[name] - 6 * spread, nominal[name] + 6 * spread)
                for name, (kind, spread) in VALUES[op].items())) for op in MACHINES], **by)
            self.mes.create_work_order(f"WO-{product}", product, self.n * LOT_QTY, **by)
        bad = {f.target: f.size for f in self.faults if f.cause == "material"}
        for i in range((self.n - 1) // LOTS_PER_MATERIAL + 1):
            name = f"R{i:03d}"  # melt index: the inspection result gives a bad lot away
            self.mes.add_material_lot(
                name, "resin", round(12 + 0.3 * (self.rng.gauss(0, 1) + bad.get(name, 0)), 3), **by)

    def _release_lot(self, i: int) -> None:
        lot_id = f"L{i:05d}"
        product = self._product[lot_id] = self.rng.choice(list(NOMINAL))
        self.mes.create_lot(lot_id, f"WO-{product}", LOT_QTY, actor="sim-planner")
        self._queue["MOLD"].append(lot_id)

    def _dispatch(self) -> None:
        """Give each idle machine the longest-waiting lot that is not on hold.

        Idle machines are picked at random.
        """
        held = {h["lot_id"] for h in self.mes.open_holds()}
        for op, waiting in self._queue.items():
            idle = [m for m in MACHINES[op] if m in self._idle]
            self.rng.shuffle(idle)
            ready = [lot_id for lot_id in waiting if lot_id not in held]
            for machine, lot_id in zip(idle, ready, strict=False):
                waiting.remove(lot_id)
                number = int(lot_id[1:])
                material = [f"R{number // LOTS_PER_MATERIAL:03d}"] if op == "MOLD" else []
                self.mes.track_in(lot_id, machine, material, actor=machine)
                self._idle.remove(machine)
                self._at(HOURS[op] * self.rng.uniform(0.8, 1.2), self._finish, lot_id, op,
                         machine, material)

    def _finish(self, lot_id: str, op: str, machine: str, material: list[str]) -> None:
        number = int(lot_id[1:])
        product = self._product[lot_id]
        shift = dict.fromkeys(VALUES[op], 0.0)
        active = [f for f in self.faults if f.operation == op and f.start <= number < f.stop and (
            f.cause == "parameter" or f.target == machine or f.target in material)]
        for f in active:
            shift[f.value] += f.size
            if f.cause == "parameter":
                shift[f.target] += f.size
        values = {name: round(NOMINAL[product][name] + spread * (self.rng.gauss(0, 1)
                                                                 + shift[name]), 4)
                  for name, (_, spread) in VALUES[op].items()}
        rate = 0.004 + 0.004 * sum(f.size for f in active)
        defects = {DEFECT_CODES[op]: sum(self.rng.random() < rate for _ in range(
            self.mes.lot(lot_id)["qty"]))}
        lot = self.mes.track_out(lot_id, values, defects, actor=machine)
        self._idle.add(machine)
        done = self.mes.trace_back(lot_id)[-1]
        self.truth += [{"lot_id": lot_id, "operation": op, "pass_no": done["pass_no"],
                        "fault_id": f.fault_id, "cause": f.cause, "target": f.target}
                       for f in active]
        self._enqueue(lot)
        if any(h["source"] == "spec" and h["released_at"] is None
               for h in self.mes.holds(lot_id)):
            self._at(REVIEW_AFTER, self._review_spec, lot_id, op, done["pass_no"])
        if self._monitor and not self._monitor_every:
            self._check_alerts()

    def _run_monitor(self) -> None:
        self._check_alerts()
        if self._heap:  # anything still to happen
            self._at(self._monitor_every, self._run_monitor)

    def _check_alerts(self) -> None:
        new = self._monitor()
        self.placed += new
        for lot_id in {h["lot_id"]: None for h in new}:
            self._at(REVIEW_AFTER, self._review_alert, lot_id)

    # The two reviews stand in for the person who decides about holds.

    def _review_alert(self, lot_id: str) -> None:
        """An alert on a lot inside its specs: inspect it and let it go on."""
        for h in self.mes.holds(lot_id):
            if h["source"] == "lotwatch" and h["released_at"] is None:
                self.mes.release_hold(h["hold_id"], "CONTINUE", "inspected, within spec",
                                      actor="sim-reviewer")

    def _review_spec(self, lot_id: str, op: str, pass_no: int) -> None:
        """Out of spec: recoat once, otherwise scrap."""
        by = {"actor": "sim-reviewer"}
        hold_id = next(h["hold_id"] for h in self.mes.holds(lot_id)
                       if h["source"] == "spec" and h["released_at"] is None)
        for waiting in self._queue.values():
            if lot_id in waiting:
                waiting.remove(lot_id)
        if op == "COAT" and pass_no == 1:
            lot = self.mes.release_hold(hold_id, "REWORK", "strip and recoat",
                                        rework_seq=list(MACHINES).index(op) + 1, **by)
        else:
            lot = self.mes.release_hold(hold_id, "SCRAP", "out of spec, cannot be reworked", **by)
        self._enqueue(lot)

    def _enqueue(self, lot: dict) -> None:
        if lot["status"] == "QUEUED":
            self._queue[list(MACHINES)[lot["seq"] - 1]].append(lot["lot_id"])
