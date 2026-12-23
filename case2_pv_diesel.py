#!/usr/bin/env python3
"""
Case 2 — PV + battery + diesel back-up (the configuration selected in the thesis).

Python re-implementation of the HOMER Pro model of this case (components,
sizes and costs of the HOMER study); results are compared with HOMER's.

    PV:        1104 x Hyundai HiE-S410VG (453 kWp) on the warehouse roof
    Storage:   40 x Fortress eVault LFP-15 (576 kWh)
    Converter: 172 kW
    Back-up:   CAT 120 kW + Kohler 48 kW (diesel)
    Heat:      electric heat pump (COP 4), included in the electric load

Usage:  python case2_pv_diesel.py [--diesel-price 1.8] [--no-plots]
"""

from __future__ import annotations

import argparse
from pathlib import Path

import pandas as pd

import microgrid_core as mc

THESIS = {
    "NPC [EUR]": 2_005_511.0,
    "LCOE [EUR/kWh]": 0.3130,
    "Operating cost [EUR/yr]": 99_145.17,
    "Diesel [L/yr]": 45_108.0,
    "Renewable fraction [%]": 69.0,
    "PV share of production [%]": 79.3,
    "CAT share of production [%]": 17.8,
    "Kohler share of production [%]": 2.83,
}


def build_system():
    pv = mc.PVArray(n_modules=1104)
    battery = mc.fortress_lfp15(40)
    converter = mc.Converter(172)
    gens = [mc.cat_120(), mc.kohler_48()]
    return pv, battery, converter, gens, mc.Economics()


def run(loads: pd.DataFrame, diesel_price: float | None = None, solar: pd.DataFrame | None = None):
    pv, battery, converter, gens, eco = build_system()
    if diesel_price:
        eco.diesel_price_eur_l = diesel_price
    solar = mc.synthetic_solar() if solar is None else solar
    fleet = mc.GenFleet(gens, eco)
    sim = mc.simulate_hybrid(loads["electric_hp_kW"].to_numpy(), pv.output_dc(solar),
                             battery, converter, fleet)

    items = [mc.pv_cost_item(pv), mc.battery_cost_item(battery), mc.converter_cost_item(converter)]
    items += [mc.generator_cost_item(g, sim, eco) for g in gens]
    items.append(mc.heat_pump_cost_item())
    costs = mc.cost_table(items, eco)

    e_served = (sim["load_kW"] - sim["unmet_kW"]).sum()
    kpi = mc.summary_economics(costs, eco, e_served)
    e_pv = sim["PV_dc_kW"].sum() * converter.inverter_eff        # PV production (AC equivalent)
    e_gen = {g.name: sim[f"P_{g.name}"].sum() for g in gens}
    total = e_pv + sum(e_gen.values())
    kpi.update({
        "Diesel [L/yr]": sim.filter(like="fuel_").to_numpy().sum(),
        "Renewable fraction [%]": 100 * (1 - sum(e_gen.values()) / e_served),
        "PV share of production [%]": 100 * e_pv / total,
        "CAT share of production [%]": 100 * e_gen["CAT 120 kW"] / total,
        "Kohler share of production [%]": 100 * e_gen["Kohler 48 kW"] / total,
        "PV specific yield [kWh/kWp]": sim["PV_dc_kW"].sum() / pv.kwp,
        "PV curtailed [MWh/yr]": sim["PV_curtailed_kW"].sum() / 1e3,
        "Battery throughput [MWh/yr]": battery.throughput / 1e3,
        "Battery life [yr]": battery.life_yr(),
        "Electric load served [MWh/yr]": e_served / 1e3,
        "Unmet load [kWh/yr]": sim["unmet_kW"].sum(),
    })
    return sim, costs, {k: float(v) for k, v in kpi.items()}, gens


def plots(sim: pd.DataFrame, gens, out: Path) -> None:
    sources = ["PV", "Battery"] + [g.name for g in gens]
    mc.plot_monthly(sim, sources, "load_kW", "Case 2 — monthly electricity supply", out / "monthly_electric.png")
    mc.plot_weeks(sim, sources, "load_kW", out / "dispatch_weeks.png", extra=("SOC", "Battery SOC"))


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    mc.add_common_args(ap)
    ap.add_argument("--outdir", type=Path, default=Path(__file__).resolve().parent / "results" / "case2")
    args = ap.parse_args()

    sim, costs, kpi, gens = run(mc.load_profiles(args), args.diesel_price)
    mc.print_report("Case 2 — PV + battery + diesel", costs, kpi, THESIS)

    args.outdir.mkdir(parents=True, exist_ok=True)
    sim.to_csv(args.outdir / "hourly_dispatch.csv", index_label="hour", float_format="%.3f")
    pd.Series(kpi).to_csv(args.outdir / "kpi.csv", header=["value"])
    if not args.no_plots:
        plots(sim, gens, args.outdir)
    print(f"\nResults saved in {args.outdir}")


if __name__ == "__main__":
    main()
