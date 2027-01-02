"""Draw the README figures.

    pip install -e ".[lotwatch,plots]"
    python scripts/figures.py            # about 1 minute

`faults.png` comes from one simulated run. `results.png` is read from the saved reports in
docs/results. No number on a figure is typed in by hand.
"""

import argparse
import re
import tempfile
from pathlib import Path

import matplotlib.pyplot as plt

from mini_mes.lotwatch_link import LotWatchLink
from mini_mes.simulate import NOMINAL, START, VALUES, Simulator

ROOT = Path(__file__).parents[1]
SURFACE, INK, INK_2 = "#ffffff", "#191919", "#666666"
GRID, AXIS, BAND = "#e7e7e7", "#c2c2c2", "#f1f1f1"
SERIES_1, SERIES_2, SERIES_3 = "#257de0", "#f47230", "#00b894"  # validated for all pairs
plt.rcParams.update({
    "font.family": "sans-serif", "font.sans-serif": ["Segoe UI", "Arial", "DejaVu Sans"],
    "font.size": 9, "text.color": INK, "axes.labelcolor": INK_2,
    "axes.edgecolor": AXIS, "axes.linewidth": 0.75, "axes.facecolor": SURFACE,
    "figure.facecolor": SURFACE, "xtick.color": INK_2, "ytick.color": INK_2,
    "xtick.major.size": 0, "ytick.major.size": 0, "axes.titlesize": 10,
    "axes.titleweight": "semibold", "axes.titlelocation": "left", "svg.fonttype": "none",
})


def tidy(ax, axis: str) -> None:
    ax.grid(axis=axis, color=GRID, linewidth=0.75)
    ax.set_axisbelow(True)
    for side in ("top", "right", "left"):
        ax.spines[side].set_visible(False)


def faults(out: Path, seed: int = 0) -> None:
    """The measurement each fault shifts, for every lot, with the lots LotWatch held."""
    with tempfile.TemporaryDirectory() as tmp:
        sim = Simulator(Path(tmp) / "s.sqlite", seed=seed, monitor_every=0, monitor=lambda mes: (
            LotWatchLink(mes, Path(tmp) / "lw", since=START).sync))
        sim.run()
        panels = []
        for f in sim.faults:
            rows = sim.mes._rows(
                "SELECT s.lot_id, r.product_id, v.value, (SELECT h.reason FROM hold h WHERE"
                " h.lot_id = s.lot_id AND h.source='lotwatch' AND h.source_ref = s.operation)"
                " AS reason FROM lot_step s JOIN step_value v USING (lot_step_id)"
                " JOIN lot USING (lot_id) JOIN route r USING (route_id)"
                " WHERE s.operation=? AND v.name=? AND s.pass_no=1", f.operation, f.value)
            hit = {t["lot_id"] for t in sim.truth if t["fault_id"] == f.fault_id}
            panels.append((f, rows, hit))
        sim.mes.close()

    names = {"machine": "{} runs off target", "material": "bad resin lot {}",
             "parameter": "{} set too high"}
    fig, axes = plt.subplots(3, 1, figsize=(8, 6.6), sharex=True, sharey=True)
    for ax, (f, rows, hit) in zip(axes, panels, strict=True):
        spread = VALUES[f.operation][f.value][1]
        points = {"no": ([], []), "other": ([], []), "this": ([], [])}
        for r in rows:
            # The reason lists what was out of limits, as "<name> <z> sigma".
            xs, ys = points["no" if r["reason"] is None else
                            "this" if f"{f.value} " in r["reason"] else "other"]
            xs.append(int(r["lot_id"][1:]))
            ys.append((r["value"] - NOMINAL[r["product_id"]][f.value]) / spread)
        lots = [int(x[1:]) for x in hit]
        ax.axvspan(min(lots) - 0.5, max(lots) + 0.5, color=BAND, linewidth=0, zorder=0)
        for limit in (-6, 6):
            ax.axhline(limit, color=INK_2, linewidth=1.5, dashes=(4, 2.7), zorder=1)
        ax.annotate("Spec limits", (0, 6), xytext=(0, 3), textcoords="offset points",
                    color=INK_2, fontsize=8)
        for held, color, label in (
                ("no", SERIES_1, "Not held"), ("this", SERIES_2, "Held for this measurement"),
                ("other", SERIES_3, "Held for another one, or for defects")):
            ax.scatter(*points[held], s=26, color=color, edgecolor=SURFACE, linewidth=0.8,
                       label=label, zorder=2 if held == "no" else 3)
        ax.set_title(f"{f.operation}, {f.value}: {names[f.cause].format(f.target)}")
        ax.set_ylim(-8, 8.9)
        ax.set_yticks([-6, -3, 0, 3, 6])
        tidy(ax, "y")
    axes[1].set_ylabel("Distance from target, in normal spreads")
    axes[2].set_xlabel("Lot number, in order of release (shaded: while the fault was active)")
    handles, labels = axes[0].get_legend_handles_labels()
    fig.legend(handles, labels, loc="upper left", ncols=3, frameon=False,
               bbox_to_anchor=(0.055, 1.0), handletextpad=0.2)
    fig.tight_layout(rect=(0, 0, 1, 0.96))
    fig.savefig(out / "faults.png", dpi=170)
    plt.close(fig)


def read_report(path: Path) -> dict[str, list[float]]:
    """Percentages per table row or bullet of an `evaluate` report."""
    found = {}
    for line in path.read_text("utf-8").splitlines():
        values = [float(x) for x in re.findall(r"([\d.]+)% \(", line)]
        if values:
            name = line.split("|")[1] if line.startswith("|") else line.lstrip("- ").split(":")[0]
            found[name.strip()] = values
    return found


def results(out: Path) -> None:
    each = read_report(ROOT / "docs/results/after_each_track_out.md")
    hourly = read_report(ROOT / "docs/results/hourly.md")
    fig, (left, right) = plt.subplots(1, 2, figsize=(8, 3.1), width_ratios=[3, 2])
    causes = ["parameter", "material", "machine"]
    for k, (label, color) in enumerate((("Spec check only", SERIES_1),
                                        ("LotWatch hold", SERIES_2))):
        values = [each[f"Faulty: {c}"][k] for c in causes]
        at = [i + (0.17 if k == 0 else -0.17) for i in range(3)]
        left.barh(at, values, height=0.3, color=color, label=label)
        for y, v in zip(at, values, strict=True):
            left.annotate(f"{v:g}%", (v, y), xytext=(4, 0), textcoords="offset points",
                          va="center", fontsize=8)
    left.set_yticks(range(3), [f"{c.capitalize()} fault" for c in causes])
    left.set_title("Faulty passes held", pad=22)
    left.legend(loc="lower left", bbox_to_anchor=(-0.02, 1.0), ncols=2, frameon=False,
                borderpad=0, handlelength=1)
    key = "Faulty lots held before their next step began"
    values = [hourly[key][0], each[key][0]]
    right.barh(range(2), values, height=0.3, color=SERIES_2)
    for y, v in enumerate(values):
        right.annotate(f"{v:g}%", (v, y), xytext=(4, 0), textcoords="offset points",
                       va="center", fontsize=8)
    right.set_yticks(range(2), ["Every hour", "After each\ntrack-out"])
    right.set_ylim(-0.6, 1.6)
    right.set_title("Held before the next step began,\nby when LotWatch checks")
    for ax in (left, right):
        ax.set_xlim(0, 115)
        ax.set_xticks([0, 50, 100], ["0%", "50%", "100%"])
        tidy(ax, "x")
        ax.spines["bottom"].set_visible(False)
        ax.spines["left"].set_visible(True)
    fig.tight_layout(w_pad=2.5)
    fig.savefig(out / "results.png", dpi=170)
    plt.close(fig)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--only", choices=["faults", "results"])
    args = parser.parse_args()
    folder = ROOT / "docs/images"
    folder.mkdir(parents=True, exist_ok=True)
    if args.only != "results":
        faults(folder)
    if args.only != "faults":
        results(folder)
