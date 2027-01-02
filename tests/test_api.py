import pytest
from fastapi.testclient import TestClient

from mini_mes.api import create_app

A = {"actor": "ann"}


@pytest.fixture
def api(tmp_path):
    client = TestClient(create_app(tmp_path / "a.sqlite"))
    set_up(client)
    return client


def set_up(client):
    for path, body in [
        ("products", {"product_id": "P", "name": "part"}),
        ("defect-codes", {"code": "D1", "name": "scratch"}),
        ("material-lots", {"material_lot_id": "R1", "material": "resin", "property_value": 12}),
        ("machines", {"machine_id": "M1", "operations": ["COAT"]}),
        ("products/P/routes", {"steps": [
            {"operation": "COAT", "items": [{"name": "um", "low": 9, "high": 11}]}]}),
        ("work-orders", {"work_order_id": "W", "product_id": "P", "qty": 100}),
        ("lots", {"lot_id": "L1", "work_order_id": "W", "qty": 100}),
    ]:
        r = client.post(f"/api/{path}", json={**body, **A})
        assert r.status_code == 201, r.text


def post(api, path, **body):
    r = api.post(f"/api/{path}", json={**A, **body})
    return r.status_code, r.json()


def test_hold_and_rework_over_http(api):
    assert post(api, "lots/L1/track-in", machine_id="M1", materials=["R1"])[0] == 200
    (machine,) = api.get("/api/machines").json()
    assert (machine["status"], machine["lot_id"], machine["operations"]) == ("UP", "L1", ["COAT"])
    code, lot = post(api, "lots/L1/track-out", values={"um": 12}, defects={"D1": 2})
    assert (code, lot["status"], lot["qty"], len(lot["open_holds"])) == (200, "COMPLETED", 98, 1)
    hold = api.get("/api/holds").json()[0]
    assert "um=12 outside [9, 11]" in hold["reason"]
    code, lot = post(api, f"holds/{hold['hold_id']}/release", disposition="REWORK",
                     note="recoat", rework_seq=1)
    assert (code, lot["status"], lot["seq"]) == (200, "QUEUED", 1)
    assert api.get("/api/holds").json() == []
    detail = api.get("/api/lots/L1").json()
    assert detail["trace"][0]["material_lot_id"] == "R1"
    assert detail["history"][-1]["type"] == "RELEASE_HOLD"
    assert api.get("/api/material-lots/R1").json()["lots"] == ["L1"]


def test_web_page(api):
    page = api.get("/")
    assert page.status_code == 200 and "default-src 'self'" in page.headers[
        "content-security-policy"]
    for name in ("app.js", "style.css"):
        assert f"/static/{name}" in page.text
        assert api.get(f"/static/{name}").status_code == 200
    assert api.get("/api/operations").json() == ["COAT"]


def test_lot_list(api):
    post(api, "lots/L1/holds", reason="check")
    (lot,) = api.get("/api/lots", params={"status": "QUEUED"}).json()
    assert (lot["product_id"], lot["operation"], lot["open_holds"]) == ("P", "COAT", 1)
    assert api.get("/api/lots", params={"status": "RUNNING"}).json() == []


def test_retry_over_http(api):
    for _ in range(2):
        assert post(api, "lots/L1/track-in", machine_id="M1", request_id="r1")[0] == 200
    assert len(api.get("/api/lots/L1").json()["trace"]) == 1


@pytest.mark.parametrize("path, body, code", [
    ("lots/L9/track-in", {"machine_id": "M1"}, 404),
    ("lots/L1/track-out", {}, 409),
    ("holds/9/release", {"disposition": "CONTINUE", "note": "x"}, 404),
    ("holds/99999999999999999999/release", {"disposition": "CONTINUE", "note": "x"}, 422),
    ("lots", {"lot_id": "L1", "work_order_id": "W", "qty": 1}, 409),
    ("lots", {"lot_id": "a/b", "work_order_id": "W", "qty": 1}, 422),
    ("lots", {"lot_id": "L2", "work_order_id": "W", "qty": 10**30}, 422),
    ("lots/L1/track-in", {"machine_id": "M1", "material": ["R1"]}, 422),  # misspelt field
    ("lots/L1/holds", {"reason": "x", "source": "spec"}, 422),
    ("lots/L1/holds", {"reason": "x", "source": "lotwatch"}, 409),
])
def test_errors(api, path, body, code):
    status, answer = post(api, path, **body)
    assert status == code and answer["detail"]


def test_only_a_person_returns_a_machine_to_service(api):
    eap = {"actor": "system:eap:M1"}
    assert post(api, "machines/M1/status", status="DOWN", reason="alarm 3001", **eap)[0] == 200
    (m,) = api.get("/api/machines").json()
    assert (m["status"], m["reason"], m["changed_by"]) == ("DOWN", "alarm 3001", "system:eap:M1")
    assert post(api, "lots/L1/track-in", machine_id="M1")[0] == 409
    code, answer = post(api, "machines/M1/status", status="UP", **eap)
    assert code == 409 and "only a person" in answer["detail"]
    assert post(api, "machines/M1/status", status="UP", reason="new heater")[0] == 200
    assert post(api, "lots/L1/track-in", machine_id="M1")[0] == 200


def test_monitor_runs_before_the_track_out_is_answered(tmp_path):
    def monitor(mes):
        def check():
            if fail:
                raise RuntimeError("monitoring is broken")
            mes.place_hold("L1", "alert", source="lotwatch", source_ref="COAT",
                           actor="system:lotwatch")
        return check
    for fail in (False, True):
        client = TestClient(create_app(tmp_path / f"{fail}.sqlite", monitor))
        set_up(client)
        post(client, "lots/L1/track-in", machine_id="M1")
        code, lot = post(client, "lots/L1/track-out", values={"um": 10})
        assert (code, lot["status"], len(lot["open_holds"])) == (200, "COMPLETED", 0 if fail else 1)


def test_program_cannot_release(api):
    hold_id = post(api, "lots/L1/holds", reason="x")[1]["open_holds"][0]
    r = api.post(f"/api/holds/{hold_id}/release", json={
        "actor": "system:lotwatch", "disposition": "CONTINUE", "note": "x"})
    assert r.status_code == 409 and "only a person" in r.json()["detail"]
