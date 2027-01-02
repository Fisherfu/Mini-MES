"""Feeds finished passes to LotWatch and puts the lots it alerts on on hold.

One LotWatch line per operation; see "LotWatch link" in docs/DESIGN.md. This is the only module
that imports LotWatch, and it can only place holds, never release them.
"""

import json
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import quote

import pandas as pd
from lotwatch.alerts import OutboxNotifier
from lotwatch.config import LineConfig, Station
from lotwatch.pipeline import run_cycle, store_for
from lotwatch.source import LineData

from .execution import MES, SYSTEM, Rejected

FIRST_PASSES = (" FROM lot_step s JOIN lot l USING (lot_id) JOIN route r USING (route_id)"
                " WHERE s.operation=? AND s.pass_no=1 AND s.ended_at IS NOT NULL")


def _frame(rows: list[dict], columns: list[str]) -> pd.DataFrame:
    return pd.DataFrame(rows, columns=columns)


def _naive_utc(times: pd.Series) -> pd.Series:
    """LotWatch works with times without a zone; the MES always stores UTC."""
    return pd.to_datetime(times, utc=True, format="ISO8601").dt.tz_localize(None)


class OperationSource:
    """One operation of the MES as a LotWatch data source. Rework passes are left out."""

    def __init__(self, mes: MES, operation: str):
        self.mes, self.operation = mes, operation

    def fetch(self) -> LineData:
        rows, op = self.mes._rows, self.operation
        lots = _frame(rows(
            "SELECT s.lot_id, r.product_id AS part, s.machine_id AS machine,"
            " (SELECT MIN(m.material_lot_id) FROM step_material m JOIN material_lot USING"
            "  (material_lot_id) WHERE m.lot_step_id = s.lot_step_id AND material = ?)"
            " AS material_lot, s.ended_at AS finished_at, s.qty_in AS qty" + FIRST_PASSES,
            self.material(), op),
            ["lot_id", "part", "machine", "material_lot", "finished_at", "qty"])
        lots["finished_at"] = _naive_utc(lots["finished_at"])
        values = _frame(rows(
            "SELECT s.lot_id, v.name, v.value, c.kind FROM step_value v"
            " JOIN lot_step s USING (lot_step_id) JOIN lot l USING (lot_id)"
            " JOIN collection_item c ON c.route_id = l.route_id AND c.seq = s.seq"
            "  AND c.name = v.name"
            " WHERE s.operation=? AND s.pass_no=1 AND s.ended_at IS NOT NULL", op),
            ["lot_id", "name", "value", "kind"])
        defects = _frame(rows(  # a count for every code, zeros included
            "SELECT s.lot_id, d.code, COALESCE(x.units, 0) AS units FROM lot_step s"
            " CROSS JOIN defect_code d LEFT JOIN step_defect x"
            "  ON x.lot_step_id = s.lot_step_id AND x.code = d.code"
            " WHERE s.operation=? AND s.pass_no=1 AND s.ended_at IS NOT NULL", op),
            ["lot_id", "code", "units"])
        materials = _frame(rows(
            "SELECT material_lot_id AS material_lot, property_value AS value FROM material_lot"
            " WHERE material=? AND property_value IS NOT NULL", self.material()),
            ["material_lot", "value"])

        def of_kind(kind: str, column: str) -> pd.DataFrame:
            part = values[values["kind"] == kind].drop(columns="kind")
            return part.rename(columns={"name": column}).reset_index(drop=True)
        return LineData(lots, of_kind("METRIC", "metric"), of_kind("PARAM", "param"), defects,
                        materials)

    def material(self) -> str | None:
        """The monitored material: the first by name if the operation uses several."""
        return self.mes._rows(
            "SELECT MIN(material) AS m FROM step_material JOIN material_lot USING"
            " (material_lot_id) JOIN lot_step USING (lot_step_id) WHERE operation=?",
            self.operation)[0]["m"]

    def config(self, **settings) -> LineConfig:
        rows, op = self.mes._rows, self.operation
        items = rows("SELECT DISTINCT c.name, c.kind FROM collection_item c JOIN route_step"
                     " USING (route_id, seq) WHERE operation=? ORDER BY c.name", op)
        material = self.material()
        return LineConfig(
            code=quote(op, safe=""),  # also a file name
            stations=(Station(op, tuple(i["name"] for i in items if i["kind"] == "METRIC"),
                              tuple(i["name"] for i in items if i["kind"] == "PARAM"),
                              material is not None),),
            parts={r["product_id"]: {} for r in rows("SELECT product_id FROM product")},
            machines=tuple(r["machine_id"] for r in rows(
                "SELECT machine_id FROM operation_machine WHERE operation=?", op)),
            defect_codes=tuple(r["code"] for r in rows("SELECT code FROM defect_code")),
            material_name=material or "", material_property="inspection result", **settings)


class LotWatchLink:
    def __init__(self, mes: MES, folder: str | Path, since: datetime | None = None, **settings):
        """Lots that finished before `since` are never held. The first use fixes it (default: now).

        `settings` go to LotWatch's `LineConfig`, e.g. `baseline_lots`.
        """
        self.mes, self.folder, self.settings = mes, Path(folder), settings
        self.folder.mkdir(parents=True, exist_ok=True)
        state = self.folder / "link.json"
        if not state.exists():
            since = (since or datetime.now(UTC)).astimezone(UTC)
            state.write_text(json.dumps({"since": since.isoformat()}), "utf-8")
        self.since = datetime.fromisoformat(json.loads(state.read_text("utf-8"))["since"])
        self._seen: dict[str, int] = {}

    def sync(self) -> list[dict]:
        """One monitoring cycle for every operation with new passes. Returns the holds placed."""
        placed = []
        for operation in self.mes.operations():
            counts = [r["n"] for r in self.mes._rows(
                "SELECT COUNT(*) AS n" + FIRST_PASSES + " GROUP BY r.product_id", operation)]
            if sum(counts) == self._seen.get(operation, 0):
                continue
            source = OperationSource(self.mes, operation)
            cfg = source.config(**self.settings)
            if max(counts) > cfg.baseline_lots:  # below that LotWatch has no limits yet
                store = store_for(cfg, self.folder)
                run_cycle(cfg, source, store, OutboxNotifier(self.folder / "outbox.jsonl"))
                placed += self._hold(operation, store)
            self._seen[operation] = sum(counts)  # only after success, so a failure is retried
        return placed

    def _hold(self, operation: str, store) -> list[dict]:
        done = {r["lot_id"] for r in self.mes._rows(
            "SELECT lot_id FROM hold WHERE source='lotwatch' AND source_ref=?", operation)}
        done |= {r["lot_id"] for r in self.mes._rows(
            "SELECT lot_id FROM lot_step WHERE operation=? AND pass_no=1 AND ended_at < ?",
            operation, self.since.isoformat(timespec="microseconds"))}
        alerts = {a["alert_id"]: a for a in store.alerts()}
        with store.connect() as db:
            hits = [dict(r) for r in db.execute("SELECT * FROM alert_lots ORDER BY rowid")]
        by_lot: dict[str, list[dict]] = {}
        for hit in hits:
            if hit["lot_id"] not in done and should_hold(hit["kind"], hit["z"]):
                by_lot.setdefault(hit["lot_id"], []).append(hit)
        placed = []
        for lot_id, lot_hits in by_lot.items():
            found = [f for h in lot_hits for f in alerts[h["alert_id"]]["findings"][:1]
                     if f["verdict"] == "suspect"]
            best = max(found, key=lambda f: f["score"], default=None)
            reason = f"{operation}: " + ", ".join(
                f"{'yield' if h['subject'] == 'TOTAL' else h['subject']} {h['z']:+.1f} sigma"
                f" (LotWatch alert {h['alert_id']})" for h in lot_hits)
            if best:
                reason += f". Look first at the {best['cause']}: {best['evidence']}"
            try:
                self.mes.place_hold(lot_id, reason, source="lotwatch", source_ref=operation,
                                    actor=SYSTEM + "lotwatch")
            except Rejected:
                continue  # already scrapped: nothing left to stop
            placed.append({"lot_id": lot_id, "operation": operation,
                           "cause": best and best["cause"]})
        return placed


def should_hold(kind: str, z: float) -> bool:
    """The hold policy. Everything else stays an alert in LotWatch."""
    return kind == "yield" or (kind == "spc" and abs(z) > 3)
