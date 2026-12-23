#!/usr/bin/env python3
"""
Case 1 — fully fossil off-grid microgrid.

Python re-implementation of the HOMER Pro model of this case.

    Electricity: CAT 120 kW + Kohler 48 kW + G-Box 60 CHP (diesel)
    Heat:        CHP heat recovery + diesel boiler (no heat pump)

Usage:  python case1_fossil.py [--homer fossile.homer | --excel WAREHOUSE.xlsx] [--diesel-price 1.8]
"""

from __future__ import annotations

import argparse
from pathlib import Path

import pandas as pd

import microgrid_core as mc

THESIS = {
    "NPC [EUR]": 3_513_562.0,
    "LCOE [EUR/kWh]": 0.5329,
    "Operating cost [EUR/yr]": 257_826.90,
    "Diesel [L/yr]": 148_990.0,
    "Renewable fraction [%]": None,
    "Elec. share CAT [%]": 60.4,
    "Elec. share Kohler [%]": 23.4,
    "Elec. share G-Box [%]": 16.2,
    "Thermal share G-Box [%]": 37.2,
    "Thermal share boiler [%]": 62.8,
}


def build_system():
    return [mc.cat_120(), mc.kohler_48(), mc.gbox_60()], mc.Boiler(), mc.Economics()


def simulate(loads: pd.DataFrame, gens, boiler: mc.Boiler, eco: mc.Economics) -> pd.DataFrame:
    boiler_cost = eco.diesel_price_eur_l / (boiler.efficiency * mc.DIESEL_KWH_PER_L)   # EUR/kWh_th
    fleet = mc.GenFleet(gens, eco, boiler_cost)
    rows = []
    for p_load, q_load in loads[["electric_kW", "thermal_kW"]].itertuples(index=False):
        out = fleet.dispatch(p_load, q_load)
        heat = fleet.heat(out)
        q_boiler = min(boiler.capacity_kw, max(0.0, q_load - heat))
        row = {"load_kW": p_load, "load_th_kW": q_load,
               "Q_CHP_useful_kW": min(heat, q_load), "Q_CHP_excess_kW": max(0.0, heat - q_load),
               "Q_boiler_kW": q_boiler, "fuel_boiler": boiler.fuel(q_boiler),
               "unmet_kW": max(0.0, p_load - sum(out)), "excess_el_kW": max(0.0, sum(out) - p_load)}
        row["unmet_th_kW"] = max(0.0, q_load - row["Q_CHP_useful_kW"] - q_boiler)
        for g, p, f in zip(gens, out, fleet.fuel(out)):
            row[f"P_{g.name}"] = p
            row[f"fuel_{g.name}"] = f
        rows.append(row)
    return pd.DataFrame(rows)


def evaluate(sim: pd.DataFrame, gens, boiler: mc.Boiler, eco: mc.Economics):
    items = [mc.generator_cost_item(g, sim, eco) for g in gens]
    items.append(mc.CostItem(boiler.name, boiler.capital_eur, boiler.capital_eur, boiler.lifetime_yr,
                             boiler.om_eur_per_yr, sim["fuel_boiler"].sum() * eco.diesel_price_eur_l))
    costs = mc.cost_table(items, eco)

    e_served = (sim["load_kW"] - sim["unmet_kW"]).sum()
    h_served = (sim["load_th_kW"] - sim["unmet_th_kW"]).sum()
    boiler_cost = eco.diesel_price_eur_l / (boiler.efficiency * mc.DIESEL_KWH_PER_L)
    kpi = mc.summary_economics(costs, eco, e_served, heat_credit_eur=boiler_cost * h_served)

    e = {g.name: sim[f"P_{g.name}"].sum() for g in gens}
    q_chp, q_b = sim["Q_CHP_useful_kW"].sum(), sim["Q_boiler_kW"].sum()
    kpi.update({
        "Diesel [L/yr]": sim.filter(like="fuel_").to_numpy().sum(),
        "Renewable fraction [%]": 0.0,
        "Elec. share CAT [%]": 100 * e["CAT 120 kW"] / sum(e.values()),
        "Elec. share Kohler [%]": 100 * e["Kohler 48 kW"] / sum(e.values()),
        "Elec. share G-Box [%]": 100 * e["G-Box 60 CHP"] / sum(e.values()),
        "Thermal share G-Box [%]": 100 * q_chp / (q_chp + q_b),
        "Thermal share boiler [%]": 100 * q_b / (q_chp + q_b),
        "Electric load served [MWh/yr]": e_served / 1e3,
        "Excess electricity [MWh/yr]": sim["excess_el_kW"].sum() / 1e3,
        "Unmet load [kWh/yr]": sim["unmet_kW"].sum(),
    })
    return costs, {k: float(v) for k, v in kpi.items()}


def run(loads: pd.DataFrame, diesel_price: float | None = None):
    gens, boiler, eco = build_system()
    if diesel_price:
        eco.diesel_price_eur_l = diesel_price
    sim = simulate(loads, gens, boiler, eco)
    costs, kpi = evaluate(sim, gens, boiler, eco)
    return sim, costs, kpi, gens


def plots(sim: pd.DataFrame, gens, out: Path) -> None:
    names = [g.name for g in gens]
    mc.plot_monthly(sim, names, "load_kW", "Case 1 — monthly electricity production", out / "monthly_electric.png")
    mc.plot_weeks(sim, names, "load_kW", out / "dispatch_weeks.png")
    plt = mc._plt()
    idx = pd.date_range("2023-01-01", periods=len(sim), freq="h")
    m = sim.set_index(idx).resample("MS").sum() / 1e3
    fig, ax = plt.subplots(figsize=(9, 4.5))
    ax.bar(mc.MONTHS, m["Q_CHP_useful_kW"], label="G-Box 60 CHP (recovered)", color="#C44E52")
    ax.bar(mc.MONTHS, m["Q_boiler_kW"], bottom=m["Q_CHP_useful_kW"], label="Boiler", color="#DD8452")
    ax.plot(mc.MONTHS, m["load_th_kW"], "k.-", label="Thermal load")
    ax.set(ylabel="MWh", title="Case 1 — monthly heat production")
    ax.legend(frameon=False, ncol=3, loc="upper center", bbox_to_anchor=(0.5, -0.08))
    fig.tight_layout()
    fig.savefig(out / "monthly_thermal.png", dpi=150)
    plt.close(fig)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    mc.add_common_args(ap)
    ap.add_argument("--outdir", type=Path, default=Path(__file__).resolve().parent / "results" / "case1")
    args = ap.parse_args()

    loads = mc.load_profiles(args)
    sim, costs, kpi, gens = run(loads, args.diesel_price)
    mc.print_report("Case 1 — fossil", costs, kpi, THESIS)

    args.outdir.mkdir(parents=True, exist_ok=True)
    sim.to_csv(args.outdir / "hourly_dispatch.csv", index_label="hour", float_format="%.3f")
    pd.Series(kpi).to_csv(args.outdir / "kpi.csv", header=["value"])
    if not args.no_plots:
        plots(sim, gens, args.outdir)
    print(f"\nResults saved in {args.outdir}")


if __name__ == "__main__":
    main()
