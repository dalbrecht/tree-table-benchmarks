#!/usr/bin/env python3
"""Render the article's benchmark plots from the recorded CSVs."""

import argparse
from collections import defaultdict
import csv
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib.lines import Line2D
from matplotlib.patches import Rectangle
from matplotlib.ticker import FixedLocator, FuncFormatter, NullLocator

ENGINES = {"postgres": "PostgreSQL", "mysql": "MySQL", "sqlite": "SQLite"}
MODELS = {
    "adjacency": ("Adjacency list", "#255985", "o"),
    "nested sets": ("Nested sets", "#a44429", "s"),
    "closure": ("Closure table", "#206c59", "D"),
}
OPERATIONS = {
    "read small": "Small subtree",
    "read large": "Large subtree",
    "insert": "Leaf insert",
    "move": "Subtree move",
}
CASES = {
    "insert_insert_overlap": "Insert → insert\nShared rows",
    "insert_move_overlap": "Insert → move\nShared rows",
    "insert_move_disjoint": "Insert → move\nDisjoint rows",
    "move_insert_overlap": "Move → insert\nShared rows",
    "move_insert_disjoint": "Move → insert\nDisjoint rows",
    "move_move_overlap": "Move → move\nShared rows",
    "move_move_disjoint": "Move → move\nDisjoint rows",
}
PAPER = "#fcfaf5"
INK = "#253039"
MUTED = "#4f5b62"
GRID = "#dedbd2"


def load(path):
    with path.open(newline="") as handle:
        return list(csv.DictReader(handle))


def save(figure, path):
    figure.savefig(path, dpi=180, facecolor=PAPER)
    plt.close(figure)


def plot_latency(results, operations, title, ticks, limits, path):
    figure, axes = plt.subplots(
        2, 1, sharex=True, figsize=(8.4, 6.1),
        gridspec_kw={"left": .21, "right": .95, "top": .77, "bottom": .13, "hspace": .42},
        facecolor=PAPER,
    )
    figure.text(.055, .942, title, fontsize=23, weight="bold", color=INK)
    legend = [
        Line2D([], [], color=color, marker=shape, lw=2, ms=6, label=name)
        for name, color, shape in MODELS.values()
    ]
    figure.legend(handles=legend, loc="upper left", bbox_to_anchor=(.044, .913), ncols=3,
                  frameon=False, fontsize=13, labelcolor=INK, columnspacing=1.3)

    for axis, operation in zip(axes, operations):
        axis.set_facecolor(PAPER)
        axis.set_title(OPERATIONS[operation], loc="left", fontsize=15, weight="bold", pad=8)
        axis.set_xscale("log")
        axis.set_xlim(*limits)
        axis.xaxis.set_major_locator(FixedLocator(ticks))
        axis.xaxis.set_major_formatter(FuncFormatter(lambda value, _: f"{value:g}"))
        axis.xaxis.set_minor_locator(NullLocator())
        axis.set_ylim(2.56, -.56)
        axis.set_yticks(range(len(ENGINES)), labels=ENGINES.values())
        axis.tick_params(axis="both", length=0, labelsize=12, pad=7, colors=MUTED)
        axis.grid(axis="x", color=GRID, linewidth=1)
        axis.set_axisbelow(True)
        axis.axhspan(.5, 1.5, color="#f3f0e8", zorder=-1)
        for spine in axis.spines.values():
            spine.set_visible(False)

        for index, engine in enumerate(ENGINES):
            for offset, (model, (_, color, shape)) in enumerate(MODELS.items()):
                row = results[engine, model, operation]
                p50, p95 = (float(row[column]) for column in ("p50_ms", "p95_ms"))
                y = index + (offset - 1) * .25
                axis.hlines(y, p50, p95, color=color, linewidth=2)
                axis.plot(p95, y, marker="|", ms=8, mew=1.4, color=color)
                axis.plot(p50, y, marker=shape, ms=5.5, color=color)
    axes[-1].set_xlabel("Milliseconds per operation (log scale)", fontsize=12, labelpad=9, color=MUTED)
    save(figure, path)


def plot_locks(records, path):
    outcomes = defaultdict(list)
    for row in records:
        outcomes[row["engine"], row["case"]].append(row["outcome"])

    figure = plt.figure(figsize=(8.4, 6.1), facecolor=PAPER)
    figure.text(.055, .927, "Can the second writer commit?", fontsize=23, weight="bold", color=INK)
    figure.text(.055, .875, "The first transaction stays open during the attempt.",
                fontsize=13, color=MUTED)
    axis = figure.add_axes([.385, .075, .565, .68])
    axis.set_xlim(-.5, 2.5)
    axis.set_ylim(len(CASES) - .5, -.5)
    axis.set_facecolor(PAPER)
    axis.xaxis.tick_top()
    axis.set_xticks(range(len(ENGINES)), labels=ENGINES.values(), fontsize=13, weight="bold")
    axis.set_yticks(range(len(CASES)), labels=CASES.values(), fontsize=13)
    axis.tick_params(axis="both", length=0, pad=9, colors=INK)
    for spine in axis.spines.values():
        spine.set_visible(False)

    for y, case in enumerate(CASES):
        for x, engine in enumerate(ENGINES):
            trials = outcomes[engine, case]
            committed = trials.count("committed")
            if committed == len(trials) and trials:
                label, ink, fill = "Committed", "#175640", "#d9eadf"
            elif trials and all(outcome == "blocked" for outcome in trials):
                label, ink, fill = "Blocked", "#813b25", "#f5e1d7"
            else:
                label, ink, fill = f"{committed}/{len(trials)} committed", INK, "#eee8da"
            axis.add_patch(Rectangle((x - .48, y - .44), .96, .88, color=fill, linewidth=0))
            axis.text(x, y, label, ha="center", va="center", color=ink, fontsize=12, weight="bold")
    save(figure, path)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path, help="directory for the three PNGs")
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)
    source = Path(__file__).resolve().parent
    plt.rcParams.update({"font.family": "DejaVu Sans", "text.color": INK})
    results = {
        (row["engine"], row["model"], row["operation"]): row
        for row in load(source / "results.csv") if row["repeat"] == "all"
    }
    plot_latency(results, ("read small", "read large"), "Subtree read latency",
                 [.01, .02, .05, .1, .2, .5, 1], (.01, 1.6), args.output / "tree-read-latency.png")
    plot_latency(results, ("insert", "move"), "Tree write latency",
                 [.05, .1, .5, 1, 5, 10, 50, 100], (.042, 190), args.output / "tree-write-latency.png")
    plot_locks(load(source / "lock-results.csv"), args.output / "tree-writer-locks.png")


if __name__ == "__main__":
    main()
