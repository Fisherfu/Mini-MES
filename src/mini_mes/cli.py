import argparse
import json
import sys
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
        uvicorn.run(create_app(args.db), host=args.host, port=args.port)
        return 0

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
        from .lotwatch_link import LotWatchLink

        def link(mes):
            return LotWatchLink(mes, state_folder(args.db), since=START).sync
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
