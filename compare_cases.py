#!/usr/bin/env python3
"""
Run the three microgrid configurations and compare them (thesis Table 20).

Usage:  python compare_cases.py [--diesel-price 1.8] [--no-plots]
"""

from __future__ import annotations

import argparse
from pathlib import Path

import numpy as np
import pandas as pd

import case1_fossil
import case2_pv_diesel
import case3_pv_hydrogen
import microgrid_core as mc

THESIS_TABLE20 = pd.DataFrame(
    {"Case 1": [3_513_562.00, 0.5329, 148_990, 0.0],
     "Case 2": [2_005_511.00, 0.3130, 45_108, 69.0],
     "Case 3": [3_969_593.13, 0.6195, 5_096, 96.5]},
    index=["NPC [EUR]", "LCOE [EUR/kWh]", "Diesel [L/yr]", "Renewable fraction [%]"])


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    mc.add_common_args(ap)
    ap.add_argument("--outdir", type=Path, default=Path(__file__).resolve().parent / "results")
    args = ap.parse_args()

    loads = mc.load_profiles(args)
    solar = mc.synthetic_solar()
    kpis = {
        "Case 1": case1_fossil.run(loads, args.diesel_price)[2],
        "Case 2": case2_pv_diesel.run(loads, args.diesel_price, solar)[2],
        "Case 3": case3_pv_hydrogen.run(loads, args.diesel_price, solar)[2],
    }
    py = pd.DataFrame(kpis).loc[THESIS_TABLE20.index]

    table = pd.concat({"Python": py, "Thesis (HOMER)": THESIS_TABLE20}, axis=1)
    with pd.option_context("display.float_format", lambda x: f"{x:,.4g}", "display.width", 160, "display.max_columns", None):
        print(table)
    best = py.loc["NPC [EUR]"].idxmin()
    print(f"\nLowest NPC: {best} (thesis: Case 2)")

    args.outdir.mkdir(parents=True, exist_ok=True)
    table.to_csv(args.outdir / "comparison.csv")
    if args.no_plots:
        return

    plt = mc._plt()
    fig, axes = plt.subplots(1, 4, figsize=(14, 3.8))
    x = np.arange(3)
    for ax, (row, unit) in zip(axes, [("NPC [EUR]", 1e6), ("LCOE [EUR/kWh]", 1),
                                      ("Diesel [L/yr]", 1e3), ("Renewable fraction [%]", 1)]):
        ax.bar(x - 0.2, py.loc[row] / unit, 0.4, label="Python", color="#4C72B0")
        ax.bar(x + 0.2, THESIS_TABLE20.loc[row] / unit, 0.4, label="Thesis (HOMER)", color="#BBBBBB")
        label = {"NPC [EUR]": "NPC [M EUR]", "Diesel [L/yr]": "Diesel [1000 L/yr]"}.get(row, row)
        ax.set(xticks=x, xticklabels=py.columns, title=label)
    h, lab = axes[0].get_legend_handles_labels()
    fig.legend(h, lab, frameon=False, ncol=2, loc="lower center")
    fig.tight_layout(rect=(0, 0.07, 1, 1))
    fig.savefig(args.outdir / "comparison.png", dpi=150)
    plt.close(fig)
    print(f"Saved {args.outdir / 'comparison.png'}")


if __name__ == "__main__":
    main()
