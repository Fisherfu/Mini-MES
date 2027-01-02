# Design, version 1

## Goal

Run lots through a route, record everything needed to trace them, and close the quality loop:

    simulated machines -> MES records -> LotWatch finds an alert -> MES holds the lots
                                               -> a person reviews the evidence -> release

[LotWatch](https://github.com/Fisherfu/LotWatch) is a separate project that monitors lot data with
statistical process control (SPC) and suggests causes. The MES must also work without it.

**In scope:** master data, work orders, lots, track-in and track-out, data collection, holds,
rework, scrap, two-way traceability, a machine simulator, a simple web page.

**Out of scope for version 1:** scheduling, ERP links, OPC UA, lot split and merge, logins and roles, electronic signatures. Names in the `actor` field are
therefore not verified, and the history is not suitable for regulated use.

## Where it fits

Checked on 2026-12-30:

| Project | Licence | Focus |
|---|---|---|
| [OpenMES](https://github.com/Mes-Open/OpenMes) | AGPL-3.0 | Small factories; planning, tablets, OEE, machine links |
| [MES AI](https://github.com/point85/mes-ai) | None detected by GitHub | FastAPI and React framework to customise per site |
| [SimpleMES](https://github.com/simplemes/simplemes-core) | GPL-3.0 | Groovy; last push in 2023 |

These cover far more ground. This project does not compete on breadth. Its focus is the loop from
a statistical alert to a hold and a documented release, small enough to read in full and testable
against simulated faults with known causes.

## Lot state machine

`status` says where the lot is in production. Hold is separate, because a running lot can be put on
hold and must still be able to finish the step it is in.

| Action | Allowed when | Result |
|---|---|---|
| Create | Product has a released route, work order has units left | `QUEUED` at the first step |
| Track in | `QUEUED`, no open hold, machine `UP`, free and qualified for the operation | `RUNNING` |
| Cancel track-in | `RUNNING` and the machine never started | `QUEUED`; the pass is removed, the log keeps both actions |
| Track out | `RUNNING`, all required values present, defects do not exceed quantity | `QUEUED` at the next step, or `COMPLETED` after the last |
| Place hold | Any status except `SCRAPPED` | Status unchanged; hold opened |
| Release: continue | Open hold | Hold closed; the lot can move once no holds are left |
| Release: rework | Open hold, `QUEUED` or `COMPLETED`, target is a step already passed | Hold closed; `QUEUED` at that step |
| Release: scrap | Open hold, `QUEUED` or `COMPLETED` | All holds closed; `SCRAPPED`, final |

Rules that follow:

- A lot can have several holds. Releasing one does not release the others.
- A hold on a running lot never blocks track-out. The lot stops before its next track-in.
- If track-out leaves zero good units, the lot becomes `SCRAPPED` and its open holds are closed.
- A value outside its engineering spec places a hold with source `spec`. The track-out is still
  accepted: refusing it would lose the measurement.
- Rework repeats every step from the target onwards. Each repeat is a new pass; old data stays.
- Each rejected unit is counted once, under one defect code.
- Material lots are recorded at track-in, so a running lot can already be traced.
- Only a person can release a hold. Actors named `system:...` are refused. The one exception is a
  lot with no good units left, where the MES closes the holds. Until there are logins this relies
  on programs using their own actor name, so LotWatch and agents must not get the release call.
- Programs may take a machine down, but only a person can return it to service.
- An automatic hold that a person released is not opened again for the same lot and operation.

## Data

[schema.sql](../src/mini_mes/schema.sql) holds the tables. The main choices:

- **Current state plus an append-only log.** Each action updates the state tables and adds an
  `event` in one transaction. Rebuilding state from events was rejected as more than this needs.
- **Database constraints back up the code.** One open step per lot, one lot per machine, and no
  edits to `event` are enforced in SQL. State rules live in one Python module.
- **Safe retries.** Clients send a `request_id`; a repeated request is applied once.
- **Versioned routes.** A route change never affects lots already in production.
- **SQLite first.** Writes are serialised, which is enough for a simulator and one site. A move to
  PostgreSQL would need the triggers rewritten.

## Simulator

A fictional moulding line (MOLD, COAT, TEST) runs on a simulated clock, with queues, machine choice,
material changes and a stand-in reviewer who recoats a held lot once and otherwise scraps it. It
calls the same `MES` class as the API. Three faults with known causes are injected: one machine,
one material lot, one process parameter. Most affected lots stay inside the engineering specs, so
spec holds alone miss them. The list of affected passes is written to a separate `.truth.json`
file and never to the database.

## LotWatch link

LotWatch reads `LineData`: one row per lot, with **one** machine, **one** material lot and one
`finished_at`. An MES lot visits many machines. Exporting a whole lot as one row would lose which
machine ran each step, and the lot would only appear after its last step, too late to hold it.

**Decision: one LotWatch line per operation.** Each finished pass becomes one row, with
`finished_at` set to its track-out time. The consequences:

| Issue | Handling |
|---|---|
| LotWatch needs one row per lot | Export the first pass only; rework passes are not monitored in version 1 |
| A step can use several material lots | One is monitored: the first lot of the first material by name. Genealogy keeps them all |
| Yield checks need every defect code | Export zero counts explicitly |
| One lot can trigger several alerts, and alerts gain lots over time | One hold per lot and operation, listing every reason; `(source, source_ref, lot_id)` prevents duplicates |
| The first run scores old lots | Ignore lots that finished before the link was switched on |
| Limits need history (60 lots per part by default) | No alerts before that; spec holds still work |

LotWatch raises false alarms: its README reports the measured rates. Holding on every alert would
stop good lots, so the hold policy is configurable and starts narrow:

| Alert | Default action |
|---|---|
| `spc`, lot beyond 3 sigma | Hold that lot |
| `spc`, other run rules | Show only |
| `yield` | Hold that lot |
| `high_risk`, `drift` | Show only |

LotWatch has to run before the next step begins, or the hold only stops the step after that.
`mini-mes serve --lotwatch` checks before it answers each track-out, so a hold is in place before the
next start. A failed check is logged and does not fail the track-out. `mini-mes monitor --every
MINUTES` polls instead, so a lot that moves on at once can slip through for one step.

The hold reason includes the cause LotWatch suggests looking at first. It is an association, not
proof, and it never changes what happens to the lot.

## EAP

`mini-mes eap` is a SECS/GEM host for each machine and a REST client of the MES. It assigns waiting
lots to free machines in lot order; there is no real scheduling.

```mermaid
sequenceDiagram
  participant T as Machine
  participant E as EAP
  participant M as MES
  E->>M: track-in
  M-->>E: accepted (no hold, right step, machine up)
  E->>T: S2F41 LOT_START
  T-->>E: S2F42 accepted
  T->>E: S6F11 lot completed, with values
  E->>E: save in the outbox
  T-->>E: S6F12 (acknowledged)
  E->>M: track-out
  M->>M: spec check, LotWatch check
```

| Situation | What happens |
|---|---|
| The MES is away | Reports wait in the outbox and are sent in order; no new lots start |
| The answer from the MES is lost | The same `request_id` is sent again and applied once |
| The machine connection drops | The machine keeps its report and repeats it until acknowledged |
| The machine refuses to start | The track-in is cancelled |
| The machine gives no answer, or the EAP restarts between track-in and start | The EAP saved the run first, so it sends the start again with the same `RUN_ID`. The machine must recognise a repeated `RUN_ID`; real equipment may not |
| The machine interrupts a lot | It reports the lot and the reason; the MES puts the lot on hold (source `equipment`). The lot finishes the step, then waits for a person |
| A stop alarm (S5F1) | The machine goes `DOWN` with the alarm as reason. Clearing the alarm does not bring it back |
| The MES refuses a report | It is kept in the outbox as refused and logged; later reports go on |

Known gaps: refused reports can only be seen in the log and the outbox
file. HSMS has no encryption or login, so machine and host belong on a closed network.

Message ids are in a configuration file, and all of them are made up. The machines are simulated by
`mini-mes equipment`, which implements only what the EAP needs: one remote command, two events and
alarms. Recipe transfer, GEM 300 and GEM compliance are out of scope.

`secsgem` is LGPL-2.1-or-later, so it is an optional dependency and none of its code is copied here.

## Evaluation

`mini-mes evaluate` runs the simulator with LotWatch in the loop and compares holds with the fault
truth. The unit is the first pass of a lot through an operation. Good passes are counted only once
LotWatch has limits (after 60 lots per product and operation), because none can be held before.
The policy above was fixed before the 30 scored runs (seeds 0 to 29); development used seed 1000.

What the numbers do not show: the faults are large (4 spreads), do not overlap and also raise
defects, so the benchmark is easy. Faults run their full length, because nobody in the simulation
repairs the machine after an alert.

## Plan

1. Schema, state machine and tests, including the forbidden actions. **Done.**
2. REST API and simulator. **Done.**
3. Web page: work in progress, lot history, holds. **Done.** Track-in and track-out are API only.
4. LotWatch link and hold policy, then measure faulty lots held, good lots held, and delay.
   **Done.**
5. EAP over SECS/GEM with simulated machines. **Done.**

## Decisions

Agreed on 2026-12-30:

1. **Licence:** Apache-2.0.
2. **Name:** `mini-mes`.
3. **Reach of a hold:** only the lots in the alert. Extending it to later lots from the same machine
   would catch more bad lots and stop more good ones; revisit if the wider reach is measured.
