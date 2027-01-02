"""Scores the closed loop on simulated faults. The only reader of the fault truth."""

import tempfile
from collections import Counter
from concurrent.futures import ProcessPoolExecutor
from datetime import datetime
from pathlib import Path
from statistics import median

from .lotwatch_link import LotWatchLink
from .simulate import MACHINES, START, Simulator

CAUSES = ("machine", "material", "parameter")


def run_seed(seed: int, lots: int = 400, every: float = 0) -> dict:
    with tempfile.TemporaryDirectory() as tmp:
        links = []

        def monitor(mes):
            links.append(LotWatchLink(mes, Path(tmp) / "lotwatch", since=START))
            return links[0].sync
        sim = Simulator(Path(tmp) / "mes.sqlite", lots, seed, monitor=monitor,
                        monitor_every=every)
        try:
            sim.run()
            return score(sim, links[0])
        finally:
            sim.mes.close()


def score(sim: Simulator, link: LotWatchLink) -> dict:
    """Counts over first passes, the unit LotWatch monitors."""
    from lotwatch.pipeline import store_for

    from .lotwatch_link import OperationSource

    rows = sim.mes._rows
    truth = {(t["lot_id"], t["operation"]): t["cause"] for t in sim.truth if t["pass_no"] == 1}
    faulty_lots = {t["lot_id"] for t in sim.truth}
    passes = rows("SELECT s.lot_id, s.seq, s.operation, s.ended_at, r.product_id FROM lot_step s"
                  " JOIN lot USING (lot_id) JOIN route r USING (route_id) WHERE s.pass_no=1"
                  " ORDER BY s.ended_at, s.lot_step_id")
    held = {(h["lot_id"], h["source_ref"]): h["placed_at"] for h in rows(
        "SELECT * FROM hold WHERE source='lotwatch'")}
    spec = {(h["lot_id"], h["operation"]) for h in rows(
        "SELECT h.lot_id, s.operation FROM hold h JOIN lot_step s"
        " ON s.lot_step_id = CAST(h.source_ref AS INTEGER) WHERE h.source='spec' AND s.pass_no=1")}
    started = {(r["lot_id"], r["seq"]): r["started_at"] for r in rows(
        "SELECT lot_id, seq, started_at FROM lot_step WHERE pass_no=1")}
    alerted, baseline = set(), 60
    for op in MACHINES:
        cfg = OperationSource(sim.mes, op).config(**link.settings)
        baseline = cfg.baseline_lots
        with store_for(cfg, link.folder).connect() as db:
            alerted |= {(r["lot_id"], op) for r in db.execute("SELECT lot_id FROM alert_lots")}

    n, seen, delays = Counter(), Counter(), []
    for p in passes:
        key = (p["lot_id"], p["operation"])
        group = (p["operation"], p["product_id"])
        seen[group] += 1
        cause = truth.get(key)
        if cause is None:
            if seen[group] > baseline:  # before that nothing can be held
                n["good"] += 1
                n["good_held"] += key in held
                n["good_alerted"] += key in alerted
            continue
        n[f"{cause}_all"] += 1
        n[f"{cause}_spec"] += key in spec
        n[f"{cause}_held"] += key in held
        n[f"{cause}_alerted"] += key in alerted
        if key in held:
            delays.append((datetime.fromisoformat(held[key])
                           - datetime.fromisoformat(p["ended_at"])).total_seconds() / 60)
            if p["seq"] < len(MACHINES):
                n["could_stop"] += 1
                after = started.get((p["lot_id"], p["seq"] + 1))
                n["stopped"] += after is None or after >= held[key]
    for h in sim.placed:
        cause = truth.get((h["lot_id"], h["operation"]))
        if h["cause"]:
            n["hint_good" if cause is None else "hint"] += 1
            n["hint_right"] += h["cause"] == cause
    clean = {p["lot_id"] for p in passes} - faulty_lots
    n["clean_lots"] = len(clean)
    n["clean_lots_held"] = len(clean & {lot for lot, _ in held})
    return {"counts": dict(n), "delays": delays}


def evaluate(seeds: int, lots: int = 400, jobs: int = 4, every: float = 0) -> str:
    """Run seeds 0 to `seeds` - 1 in parallel and return a Markdown report."""
    with ProcessPoolExecutor(min(jobs, seeds)) as pool:
        results = list(pool.map(run_seed, range(seeds), [lots] * seeds, [every] * seeds))
    n = sum((Counter(r["counts"]) for r in results), Counter())
    delays = [d for r in results for d in r["delays"]]

    def rate(part: str, whole: str) -> str:
        return f"{n[part] / n[whole]:.1%} ({n[part]}/{n[whole]})" if n[whole] else "none"
    timing = f"every {every:g} hours" if every else "after each track-out"
    lines = [f"{seeds} runs of {lots} lots, LotWatch checked {timing}.", "",
             "| Passes | Spec check only | LotWatch hold | Any LotWatch alert |",
             "|---|---|---|---|"]
    lines += [f"| Faulty: {c} | " + " | ".join(
        rate(f"{c}_{k}", f"{c}_all") for k in ("spec", "held", "alerted")) + " |" for c in CAUSES]
    lines += [f"| Good, once limits exist | 0 | {rate('good_held', 'good')}"
              f" | {rate('good_alerted', 'good')} |", "",
              f"- Lots with no fault at all that were held at least once: "
              f"{rate('clean_lots_held', 'clean_lots')}",
              f"- Faulty lots held before their next step began: {rate('stopped', 'could_stop')}",
              f"- Delay from track-out to hold, minutes: median "
              f"{median(delays) if delays else float('nan'):.0f}, longest "
              f"{max(delays, default=float('nan')):.0f}",
              f"- Suggested cause was right, on faulty passes with a suggestion: "
              f"{rate('hint_right', 'hint')}",
              f"- Good passes held with a suggested cause: {n['hint_good']}"]
    return "\n".join(lines)
