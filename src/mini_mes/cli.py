import argparse
import json
import logging
import os
import subprocess
import sys
import threading
import time
from datetime import UTC, datetime
from pathlib import Path


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="mini-mes")
    sub = parser.add_subparsers(dest="command", required=True)
    sim = sub.add_parser("simulate", help="run a fictional line into a new database")
    sim.add_argument("--db", type=Path, default=Path("var/demo.sqlite"))
    sim.add_argument("--lots", type=int, default=400)
    sim.add_argument("--seed", type=int, default=0)
    sim.add_argument("--hours", type=float, help="stop after this much simulated time,"
                     " leaving lots in progress (default: run until all are finished)")
    sim.add_argument("--lotwatch", action="store_true",
                     help="let LotWatch check every track-out and hold lots")
    serve = sub.add_parser("serve", help="serve the web page and REST API")
    serve.add_argument("--db", type=Path, default=Path("var/demo.sqlite"))
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=8010)
    serve.add_argument("--lotwatch", action="store_true",
                       help="let LotWatch check every track-out and hold lots")
    eap = sub.add_parser("eap", help="run machines for the MES over SECS/GEM")
    eap.add_argument("--mes", default="http://127.0.0.1:8010", metavar="URL")
    eap.add_argument("--config", type=Path, help="machines and message ids (default: demo line)")
    eap.add_argument("--outbox", type=Path, default=Path("var/eap.sqlite"))
    eap.add_argument("--material", action="append", default=[], metavar="MACHINE=LOT",
                     help="a material lot loaded on a machine; repeatable")
    eap.add_argument("--poll", type=float, default=1, metavar="SECONDS")
    eap.add_argument("--pause", type=float, default=30, metavar="SECONDS",
                     help="how long to leave a machine alone after it refused a lot")
    eq = sub.add_parser("equipment", help="run the demo line's simulated machines")
    eq.add_argument("--config", type=Path, help="machines and message ids (default: demo line)")
    eq.add_argument("--hour", type=float, default=2, metavar="SECONDS",
                    help="real time per simulated hour (default 2)")
    eq.add_argument("--seed", type=int, default=0)
    eq.add_argument("--shift", action="append", default=[], metavar="MACHINE:VALUE:SPREADS",
                    help="inject a fault, e.g. COAT-2:coat_um:4.5; repeatable")
    eq.add_argument("--alarm", action="append", default=[], metavar="MACHINE:LOTS",
                    help="raise a heater fault in the middle of this lot, counted from 1;"
                    " repeatable")
    for child in (eap, eq):
        child.add_argument("--stop-with-stdin", action="store_true", help=argparse.SUPPRESS)
    demo = sub.add_parser("demo", help="web page, LotWatch, EAP and machines together")
    demo.add_argument("--db", type=Path, default=Path("var/live.sqlite"))
    demo.add_argument("--lots", type=int, default=40, help="live lots to run")
    demo.add_argument("--port", type=int, default=8010)
    demo.add_argument("--hour", type=float, default=2, metavar="SECONDS")
    mon = sub.add_parser("monitor", help="hold lots that LotWatch raises alerts on")
    mon.add_argument("--db", type=Path, default=Path("var/demo.sqlite"))
    mon.add_argument("--state", type=Path, help="LotWatch results (default: next to the database)")
    mon.add_argument("--since", type=datetime.fromisoformat,
                     help="first use only: never hold lots finished before this time, UTC unless"
                     " it has an offset (default: now)")
    mon.add_argument("--every", type=float, metavar="MINUTES", help="repeat (default: run once)")
    ev = sub.add_parser("evaluate", help="score the closed loop on simulated faults")
    ev.add_argument("--seeds", type=int, default=30)
    ev.add_argument("--lots", type=int, default=400)
    ev.add_argument("--jobs", type=int, default=4)
    ev.add_argument("--every", type=float, default=0, metavar="HOURS",
                    help="time between LotWatch checks (default 0: after each track-out)")
    args = parser.parse_args(argv)

    if args.command == "serve":
        import uvicorn

        from .api import create_app
        uvicorn.run(create_app(args.db, lotwatch(args.db) if args.lotwatch else None),
                    host=args.host, port=args.port)
        return 0
    if args.command in ("eap", "equipment"):
        return until_stopped(run_eap if args.command == "eap" else run_equipment, args)
    if args.command == "demo":
        if args.lots < 1:
            parser.error("--lots must be at least 1")
        return run_demo(args)

    if args.command == "evaluate":
        from .evaluate import evaluate
        if min(args.seeds, args.lots, args.jobs) < 1 or args.every < 0:
            parser.error("--seeds, --lots and --jobs must be at least 1, --every at least 0")
        print(evaluate(args.seeds, args.lots, args.jobs, args.every))
        return 0
    if args.command == "monitor":
        return monitor(args)

    from .simulate import START, Simulator
    if args.lots < 1:
        parser.error("--lots must be at least 1")
    if args.db.exists():
        print(f"{args.db} already exists; choose another --db or delete it", file=sys.stderr)
        return 1
    link = None
    if args.lotwatch:
        link = lotwatch(args.db, START)
    if state_folder(args.db).exists():
        print(f"{state_folder(args.db)} is left from another run; delete it", file=sys.stderr)
        return 1
    report = Simulator(args.db, args.lots, args.seed, monitor=link, monitor_every=0).run(args.hours)
    truth = args.db.with_suffix(".truth.json")
    truth.write_text(json.dumps(report.pop("truth"), indent=1), "utf-8")
    print(json.dumps(report))
    print(f"database: {args.db}\nfault truth, for scoring only: {truth}")
    return 0


def state_folder(db: Path) -> Path:
    return db.with_suffix(".lotwatch")


def lotwatch(db: Path, since: datetime | None = None):
    from .lotwatch_link import LotWatchLink
    return lambda mes: LotWatchLink(mes, state_folder(db), since).sync


def until_stopped(action, args: argparse.Namespace) -> int:
    """Run until Ctrl+C. The SECS/GEM library's threads do not end by themselves, hence _exit."""
    # The library warns about normal traffic under many logger names, so only ours is shown.
    logging.basicConfig(level=logging.CRITICAL, format="%(asctime)s %(message)s",
                        datefmt="%H:%M:%S")
    logging.getLogger("mini_mes").setLevel(logging.INFO)
    logging.getLogger("mini_mes.equipment.SimulatedTool").setLevel(logging.CRITICAL)
    if args.stop_with_stdin:  # started by `demo`: end with it, even if it is killed
        threading.Thread(target=lambda: (sys.stdin.read(), os._exit(0)), daemon=True).start()
    try:
        action(args)
    except KeyboardInterrupt:
        pass
    except Exception:
        logging.getLogger("mini_mes").exception("stopped")
        os._exit(1)
    os._exit(0)


def run_eap(args: argparse.Namespace) -> None:
    from . import eap
    cfg = eap.load_config(args.config or eap.DEMO_CONFIG)
    for pair in args.material:
        machine, _, lot = pair.partition("=")
        cfg["machines"][machine].setdefault("materials", []).append(lot)
    eap.run(cfg, args.mes, args.outbox, args.poll, args.pause)


def run_equipment(args: argparse.Namespace) -> None:
    from . import eap, equipment
    cfg = eap.load_config(args.config or eap.DEMO_CONFIG)
    shifts: dict[str, dict[str, float]] = {}
    for text in args.shift:
        machine, value, size = text.split(":")
        shifts.setdefault(machine, {})[value] = float(size)
    alarms = {m: int(n) for m, n in (text.split(":") for text in args.alarm)}
    equipment.quiet_known_error()
    for machine, settings in cfg["machines"].items():
        equipment.SimulatedTool(machine, settings["port"], cfg, args.hour, args.seed,
                                shifts.get(machine), alarms.get(machine))
    print(f"{len(cfg['machines'])} simulated machines are listening", flush=True)
    while True:
        time.sleep(1)


def run_demo(args: argparse.Namespace) -> int:
    import uvicorn

    from .api import create_app
    from .execution import MES
    from .simulate import LOT_QTY, MACHINES, NOMINAL, Simulator
    outbox = args.db.with_suffix(".eap.sqlite")
    if old := [p for p in (args.db, state_folder(args.db), outbox) if p.exists()]:
        print(f"left from another run, choose another --db or delete: "
              f"{', '.join(map(str, old))}", file=sys.stderr)
        return 1
    print("Making 160 past lots, so that LotWatch has limits...", flush=True)
    past = Simulator(args.db, lots=160, faults=[])
    past.run()
    past.mes.close()
    mes, by = MES(args.db), {"actor": "demo-planner"}
    mes.add_material_lot("R-LIVE", "resin", 12.0, **by)
    for product in NOMINAL:
        mes.create_work_order(f"LIVE-{product}", product, args.lots * LOT_QTY, **by)
    for i in range(args.lots):
        product = list(NOMINAL)[i % len(NOMINAL)]
        mes.create_lot(f"LIVE-{i + 1:03d}", f"LIVE-{product}", LOT_QTY, **by)

    url = f"http://127.0.0.1:{args.port}"
    commands = [["equipment", "--hour", str(args.hour), "--shift", "COAT-2:coat_um:4.5",
                 "--alarm", "MOLD-3:3"],
                ["eap", "--mes", url, "--outbox", str(outbox), "--poll", "0.3", "--pause",
                 str(args.hour), *(f"--material={m}=R-LIVE" for m in MACHINES["MOLD"])]]
    children = [subprocess.Popen([sys.executable, "-m", "mini_mes.cli", *c, "--stop-with-stdin"],
                                 stdin=subprocess.PIPE) for c in commands]
    print(f"Open {url} . COAT-2 coats too thick, and MOLD-3 will break down during its third lot.\n"
          "Release the holds and return the machine to service there. Ctrl+C stops everything.",
          flush=True)
    try:
        uvicorn.run(create_app(args.db, lotwatch(args.db)), host="127.0.0.1", port=args.port,
                    log_level="warning")
    finally:
        for child in children:
            child.terminate()
    return 0


def monitor(args: argparse.Namespace) -> int:
    from .execution import MES
    from .lotwatch_link import LotWatchLink
    if not args.db.exists():
        print(f"{args.db} does not exist", file=sys.stderr)
        return 1
    since = args.since
    if since and since.tzinfo is None:
        since = since.replace(tzinfo=UTC)
    link = LotWatchLink(MES(args.db), args.state or state_folder(args.db), since)
    while True:
        try:
            for hold in link.sync():
                print(f"held {hold['lot_id']} after {hold['operation']}", flush=True)
        except Exception as exc:
            if not args.every:
                raise
            print(f"cycle failed, will retry: {exc}", file=sys.stderr, flush=True)
        if not args.every:
            return 0
        time.sleep(args.every * 60)


if __name__ == "__main__":
    sys.exit(main())
