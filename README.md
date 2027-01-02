# mini-mes

A small, lot-based manufacturing execution system (MES) that closes the quality loop: a process
alert puts the affected lots on hold, and a person decides what happens to them.

```mermaid
flowchart LR
  M[Machines, simulated] <-->|SECS/GEM| EAP[EAP]
  EAP <-->|REST: track-in, values, alarms| MES[mini-mes]
  MES -->|finished passes| LW[LotWatch: SPC]
  LW -->|alert: hold the lot, suggest a cause| MES
  P[Person] -->|release holds, return machines| MES
```

**Status: early development.** The lot state machine, REST API, simulator, web page, the link to
[LotWatch](https://github.com/Fisherfu/LotWatch) and the EAP work. Design and limits are in
[docs/DESIGN.md](docs/DESIGN.md).

All data in this project is synthetic. There are no logins, so it is not fit to run a real line.

## Results

Three faults with known causes are injected into a simulated line. Each shifts a measurement by 4
normal spreads, while the spec limits are 6 away, so most faulty lots still pass the spec check.

![The shifted measurement for every lot, by fault](docs/images/faults.png)

One run of 400 lots. Before about lot 120 LotWatch has too little history and stays silent.

![Share of faulty passes held, and how many in time](docs/images/results.png)

Over 30 runs, with LotWatch checking after each track-out:

- It held 99.9% of faulty passes (2,031 of 2,033). The spec check alone held 3.6%.
- It also held 1.3% of good passes (296 of 23,111), and 2.4% of the lots that had no fault at all
  were held at least once.
- **When it checks matters.** With hourly checks it found as many faulty lots, but only 13% were
  held before their next step began.

**The benchmark is easy**: the faults are large, do not overlap and also raise the defect rate.
Expect less on real data. Full reports are in [docs/results](docs/results); repeat them with
`mini-mes evaluate` and `mini-mes evaluate --every 1`.

## Live demo

```bash
pip install -e ".[lotwatch,eap]"
mini-mes demo      # http://127.0.0.1:8010
```

Six simulated machines run 40 lots over SECS/GEM, at 2 seconds per simulated hour. COAT-2 coats too
thick, so its lots end up on hold, and MOLD-3 breaks down during its third lot, which is held too. Release the holds and
return the machine to service in the browser.

![Lots on hold and a machine down during the demo](docs/images/live.png)

The equipment automation program (EAP) is a separate process that only uses the REST API. It saves
each machine report before acknowledging it, so restarts of the EAP or the MES lose nothing and
count nothing twice. The automated end-to-end test restarts both. It covers a small part of
SECS/GEM and does **not** claim GEM compliance.

## Try the parts

```bash
mini-mes simulate --hours 200 --lotwatch    # a fictional line, stopped with lots in progress
mini-mes serve                              # http://127.0.0.1:8010, interactive API docs at /docs
```

The web page shows work in progress, open holds and the history of each lot. People place and
release holds there. Leave out `--hours` to run all 400 lots to the end, and `--lotwatch` to run
without LotWatch. To watch a live database, run `mini-mes monitor --every 1` beside the server.

## Use it as a library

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
