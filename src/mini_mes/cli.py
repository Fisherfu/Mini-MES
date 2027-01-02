import argparse
import json
import sys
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
    serve = sub.add_parser("serve", help="serve the web page and REST API")
    serve.add_argument("--db", type=Path, default=Path("var/demo.sqlite"))
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=8010)
    args = parser.parse_args(argv)

    if args.command == "serve":
        import uvicorn

        from .api import create_app
        uvicorn.run(create_app(args.db), host=args.host, port=args.port)
        return 0

    from .simulate import Simulator
    if args.lots < 1:
        parser.error("--lots must be at least 1")
    if args.db.exists():
        print(f"{args.db} already exists; choose another --db or delete it", file=sys.stderr)
        return 1
    report = Simulator(args.db, args.lots, args.seed).run(args.hours)
    truth = args.db.with_suffix(".truth.json")
    truth.write_text(json.dumps(report.pop("truth"), indent=1), "utf-8")
    print(json.dumps(report))
    print(f"database: {args.db}\nfault truth, for scoring only: {truth}")
    return 0
