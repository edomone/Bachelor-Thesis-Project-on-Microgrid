#!/usr/bin/env python3
"""
Case 3 — PV + battery + hydrogen (electrolyzer, tank, fuel cell) + diesel back-up.

Python re-implementation of the HOMER Pro model of this case (components,
sizes and costs of the HOMER study); results are compared with HOMER's.

    PV:        2482 x Hyundai HiE-S410VG (1018 kWp)
    Storage:   5 x SAFT Intensium Max+ 20M (275 kWh)
    Hydrogen:  250 kW PEM electrolyzer -> 1300 kg tank -> 60 kW fuel cell
    Converter: 215 kW
    Back-up:   CAT 120 kW (diesel)
    Heat:      electric heat pump (COP 4), included in the electric load

Surplus PV goes first to the battery, then to the electrolyzer. At night and
in winter the battery is used first, then the fuel cell while hydrogen is
available, then the diesel genset. As in the thesis, the tank starts the year
full and refilling it costs 20,000 EUR/yr.

Usage:  python case3_pv_hydrogen.py [--diesel-price 1.8] [--no-plots]
"""

from __future__ import annotations

import argparse
from pathlib import Path

import pandas as pd

import microgrid_core as mc

THESIS = {
    "NPC [EUR]": 3_969_593.14,
    "LCOE [EUR/kWh]": 0.6195,
    "Operating cost [EUR/yr]": 110_031.40,
    "Diesel [L/yr]": 5_096.0,
    "Renewable fraction [%]": 96.5,
    "PV share of production [%]": 90.9,
    "Fuel cell share of production [%]": 7.95,
    "H2 consumed [kg/yr]": 6_435.0,
}

H2_REFILL_EUR_YR = 20_000.0


def build_system():
    pv = mc.PVArray(n_modules=2482)
    battery = mc.saft_intensium(5)
    converter = mc.Converter(215)
    electrolyzer = mc.Electrolyzer()
    tank = mc.HydrogenTank()
    fuel_cell = mc.fuel_cell_60()
    gens = [mc.cat_120()]
    return pv, battery, converter, electrolyzer, tank, fuel_cell, gens, mc.Economics()


def run(loads: pd.DataFrame, diesel_price: float | None = None, solar: pd.DataFrame | None = None):
    pv, battery, converter, elz, tank, fc, gens, eco = build_system()
    if diesel_price:
        eco.diesel_price_eur_l = diesel_price
    solar = mc.synthetic_solar() if solar is None else solar
    fleet = mc.GenFleet(gens, eco)
    sim = mc.simulate_hybrid(loads["electric_hp_kW"].to_numpy(), pv.output_dc(solar),
                             battery, converter, fleet, elz, tank, fc)

    fc_hours = int((sim["P_Fuel cell"] > 0).sum())
    items = [mc.pv_cost_item(pv), mc.battery_cost_item(battery), mc.converter_cost_item(converter),
             mc.CostItem("Electrolyzer 250 kW", elz.capital_eur, elz.capital_eur, elz.lifetime_yr, elz.om_eur_yr),
             mc.CostItem("H2 tank 1300 kg", tank.capital_eur, tank.capital_eur, tank.lifetime_yr,
                         tank.om_eur_yr + H2_REFILL_EUR_YR),
             mc.CostItem("Fuel cell 60 kW", fc.capital_eur, fc.replacement_eur,
                         fc.lifetime_h / fc_hours if fc_hours else float("inf"), fc.om_eur_per_h * fc_hours)]
    items += [mc.generator_cost_item(g, sim, eco) for g in gens]
    items.append(mc.heat_pump_cost_item())
    costs = mc.cost_table(items, eco)

    e_served = (sim["load_kW"] - sim["unmet_kW"]).sum()
    kpi = mc.summary_economics(costs, eco, e_served)
    e_pv = sim["PV_dc_kW"].sum() * converter.inverter_eff
    e_fc = sim["P_Fuel cell"].sum()
    e_diesel = sum(sim[f"P_{g.name}"].sum() for g in gens)
    total = e_pv + e_fc + e_diesel
    kpi.update({
        "Diesel [L/yr]": sum(sim[f"fuel_{g.name}"].sum() for g in gens),
        "Renewable fraction [%]": 100 * (1 - e_diesel / e_served),
        "PV share of production [%]": 100 * e_pv / total,
        "Fuel cell share of production [%]": 100 * e_fc / total,
        "H2 consumed [kg/yr]": sim["H2_used_kg"].sum(),
        "H2 produced [kg/yr]": sim["H2_produced_kg"].sum(),
        "Tank level at year end [kg]": sim["tank_level_kg"].iloc[-1],
        "PV curtailed [MWh/yr]": sim["PV_curtailed_kW"].sum() / 1e3,
        "Electric load served [MWh/yr]": e_served / 1e3,
        "Unmet load [kWh/yr]": sim["unmet_kW"].sum(),
    })
    return sim, costs, {k: float(v) for k, v in kpi.items()}, gens


def plots(sim: pd.DataFrame, gens, out: Path) -> None:
    sources = ["PV", "Battery", "Fuel cell"] + [g.name for g in gens]
    mc.plot_monthly(sim, sources, "load_kW", "Case 3 — monthly electricity supply", out / "monthly_electric.png")
    mc.plot_weeks(sim, sources, "load_kW", out / "dispatch_weeks.png", extra=("SOC", "Battery SOC"))
    mc.plot_series(sim["tank_level_kg"].to_numpy(), "kg", "Case 3 — hydrogen tank level",
                   out / "h2_tank_level.png", color="#64B5CD")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    mc.add_common_args(ap)
    ap.add_argument("--outdir", type=Path, default=Path(__file__).resolve().parent / "results" / "case3")
    args = ap.parse_args()

    sim, costs, kpi, gens = run(mc.load_profiles(args), args.diesel_price)
    mc.print_report("Case 3 — PV + battery + hydrogen + diesel", costs, kpi, THESIS)

    args.outdir.mkdir(parents=True, exist_ok=True)
    sim.to_csv(args.outdir / "hourly_dispatch.csv", index_label="hour", float_format="%.3f")
    pd.Series(kpi).to_csv(args.outdir / "kpi.csv", header=["value"])
    if not args.no_plots:
        plots(sim, gens, args.outdir)
    print(f"\nResults saved in {args.outdir}")


if __name__ == "__main__":
    main()
