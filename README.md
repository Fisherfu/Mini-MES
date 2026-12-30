# mini-mes

A small, lot-based manufacturing execution system (MES) that closes the quality loop: a process
alert puts the affected lots on hold, and a person decides what happens to them.

**Status: early development.** The lot state machine works as a Python library. There is no REST
API, simulator, web page or LotWatch link yet; see the plan in [docs/DESIGN.md](docs/DESIGN.md).

All data in this project is synthetic. There are no logins, so it is not fit to run a real line.

## Example

```python
from mini_mes import MES, Item, Step

mes = MES("var/demo.sqlite")
mes.add_product("P1", "Demo part", actor="ann")
mes.add_machine("M1", ["COAT"], actor="ann")
mes.release_route("P1", [Step("COAT", (Item("thickness", low=9, high=11),))], actor="ann")
mes.create_work_order("WO1", "P1", 100, actor="ann")
mes.create_lot("L1", "WO1", 100, actor="ann")

mes.track_in("L1", "M1", actor="bob")
lot = mes.track_out("L1", {"thickness": 12.5}, actor="bob")  # out of spec: held automatically
mes.release_hold(lot["open_holds"][0], "REWORK", "strip and recoat", rework_seq=1, actor="ann")
```

## Development

```bash
pip install -e ".[dev]"
ruff check . && pytest -q
```

## Licence

[Apache-2.0](LICENSE)
