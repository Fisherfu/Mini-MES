"""REST API: a thin layer over `MES`. All rules live in execution.py.

There are no logins: `actor` is whatever the client sends. Serve it on a trusted network only.
"""

import logging
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Annotated, Literal

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field

from .execution import MES, Item, NotFound, Rejected, Step

Id = Annotated[str, Field(pattern=r"^[A-Za-z0-9._:-]{1,64}$")]  # safe inside a URL path
Qty = Annotated[int, Field(gt=0, le=10**9)]
Units = Annotated[int, Field(ge=0, le=10**9)]
RowId = Annotated[int, Field(ge=1, le=2**62)]


log = logging.getLogger("mini_mes")
STATIC = Path(__file__).parent / "static"


class Body(BaseModel):
    model_config = ConfigDict(extra="forbid")  # a misspelt field is an error, not ignored
    actor: str


class Action(Body):
    request_id: str | None = None  # repeat it to retry safely


class ProductIn(Body):
    product_id: Id
    name: str


class DefectCodeIn(Body):
    code: Id
    name: str


class MaterialLotIn(Body):
    material_lot_id: Id
    material: str
    property_value: float | None = None


class MachineIn(Body):
    machine_id: Id
    operations: list[Id]


class MachineStatusIn(Action):
    status: Literal["UP", "DOWN"]
    reason: str = ""


class ItemIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: Id
    kind: Literal["METRIC", "PARAM"] = "METRIC"
    low: float | None = None
    high: float | None = None
    required: bool = True


class StepIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    operation: Id
    items: list[ItemIn] = []


class RouteIn(Body):
    steps: list[StepIn] = Field(min_length=1)


class WorkOrderIn(Action):
    work_order_id: Id
    product_id: Id
    qty: Qty


class LotIn(Action):
    lot_id: Id
    work_order_id: Id
    qty: Qty


class TrackIn(Action):
    machine_id: Id
    materials: list[Id] = []


class CancelIn(Action):
    reason: str


class TrackOut(Action):
    values: dict[str, float] = {}
    defects: dict[str, Units] = {}


class HoldIn(Action):
    reason: str
    source: Literal["operator", "lotwatch", "equipment"] = "operator"
    source_ref: str | None = None


class ReleaseIn(Action):
    disposition: Literal["CONTINUE", "REWORK", "SCRAP"]
    note: str
    rework_seq: RowId | None = None


def create_app(db_path: str | Path,
               monitor: Callable[[MES], Callable[[], object]] | None = None) -> FastAPI:
    """`monitor` gets the MES and returns a function to call after each track-out, such as
    `LotWatchLink.sync`. The track-out is answered after it ends, so a hold is in place before
    the client can start the next step."""
    mes = MES(db_path)
    check, lock = monitor and monitor(mes), threading.Lock()
    app = FastAPI(title="mini-mes")

    @app.exception_handler(NotFound)
    def not_found(_: Request, exc: NotFound):
        return JSONResponse({"detail": str(exc)}, 404)

    @app.exception_handler(Rejected)
    def rejected(_: Request, exc: Rejected):
        return JSONResponse({"detail": str(exc)}, 409)

    # Web page

    app.mount("/static", StaticFiles(directory=STATIC), name="static")

    @app.get("/", include_in_schema=False)
    def index():
        return FileResponse(STATIC / "index.html", headers={
            "Content-Security-Policy": "default-src 'self'; frame-ancestors 'none'"})

    # Master data

    @app.post("/api/products", status_code=201)
    def add_product(b: ProductIn) -> None:
        mes.add_product(b.product_id, b.name, actor=b.actor)

    @app.post("/api/products/{product_id}/routes", status_code=201)
    def release_route(product_id: str, b: RouteIn) -> None:
        mes.release_route(product_id, [
            Step(s.operation, tuple(Item(**i.model_dump()) for i in s.items)) for s in b.steps],
            actor=b.actor)

    @app.post("/api/defect-codes", status_code=201)
    def add_defect_code(b: DefectCodeIn) -> None:
        mes.add_defect_code(b.code, b.name, actor=b.actor)

    @app.post("/api/material-lots", status_code=201)
    def add_material_lot(b: MaterialLotIn) -> None:
        mes.add_material_lot(b.material_lot_id, b.material, b.property_value, actor=b.actor)

    @app.post("/api/machines", status_code=201)
    def add_machine(b: MachineIn) -> None:
        mes.add_machine(b.machine_id, b.operations, actor=b.actor)

    @app.post("/api/machines/{machine_id}/status")
    def set_machine_status(machine_id: str, b: MachineStatusIn) -> None:
        mes.set_machine_status(machine_id, **b.model_dump())

    # Execution

    @app.post("/api/work-orders", status_code=201)
    def create_work_order(b: WorkOrderIn) -> None:
        mes.create_work_order(**b.model_dump())

    @app.post("/api/lots", status_code=201)
    def create_lot(b: LotIn) -> dict:
        return mes.create_lot(**b.model_dump())

    @app.post("/api/lots/{lot_id}/track-in")
    def track_in(lot_id: str, b: TrackIn) -> dict:
        return mes.track_in(lot_id, **b.model_dump())

    @app.post("/api/lots/{lot_id}/track-out")
    def track_out(lot_id: str, b: TrackOut) -> dict:
        lot = mes.track_out(lot_id, **b.model_dump())
        if check is None:
            return lot
        try:
            with lock:
                check()
        except Exception:  # the track-out itself is done and must not look failed
            log.exception("monitoring failed after %s was tracked out", lot_id)
        return mes.lot(lot_id)

    @app.post("/api/lots/{lot_id}/cancel-track-in")
    def cancel_track_in(lot_id: str, b: CancelIn) -> dict:
        return mes.cancel_track_in(lot_id, **b.model_dump())

    @app.post("/api/lots/{lot_id}/holds")
    def place_hold(lot_id: str, b: HoldIn) -> dict:
        return mes.place_hold(lot_id, **b.model_dump())

    @app.post("/api/holds/{hold_id}/release")
    def release_hold(hold_id: RowId, b: ReleaseIn) -> dict:
        return mes.release_hold(hold_id, **b.model_dump())

    # Queries

    @app.get("/api/lots")
    def lots(status: Literal["QUEUED", "RUNNING", "COMPLETED", "SCRAPPED"] | None = None
             ) -> list[dict]:
        return mes.lots(status)

    @app.get("/api/lots/{lot_id}")
    def lot(lot_id: str) -> dict:
        return {**mes.lot(lot_id), "holds": mes.holds(lot_id), "trace": mes.trace_back(lot_id),
                "history": mes.history(lot_id)}

    @app.get("/api/operations")
    def operations() -> list[str]:
        return mes.operations()

    @app.get("/api/holds")
    def open_holds() -> list[dict]:
        return mes.open_holds()

    @app.get("/api/machines")
    def machines() -> list[dict]:
        return mes.machines()

    @app.get("/api/material-lots/{material_lot_id}")
    def material_lot(material_lot_id: str) -> dict:
        return {**mes.material_lot(material_lot_id), "lots": mes.trace_forward(material_lot_id)}

    return app
