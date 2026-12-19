#!/usr/bin/env python3
"""
Off-grid microgrid for a logistics warehouse — Case 1 (fully fossil).

Python re-implementation of the HOMER Pro model built for the BSc final project
"Progetto di una microrete per la logistica" (Politecnico di Milano, 2023-2024).

The site is a distribution warehouse with offices in Cerea (VR, Italy). The
microgrid is islanded: no connection to the electricity grid nor to the gas
network, so all fuel is diesel delivered by truck. Case 1 serves:

    * the electric load with three diesel units
        - Caterpillar CAT-150kVA-50Hz-PP   120 kWe
        - Kohler 48 kW Standby              48 kWe
        - G-Box 60 CHP                       60 kWe  (heat recovery 72.4 %)
    * the thermal load with the CHP recovered heat plus a 130 kWth diesel boiler.

What the script does
--------------------
1. Loads the 8760-h electric and thermal load profiles (from the CSV shipped
   with the repo, from the original HOMER ``.homer`` project, or rebuilt from
   the Excel workbook used to scale the reference building profiles).
2. Simulates one year, hour by hour, with a *load-following* dispatch similar to
   HOMER's: at every hour it picks the cheapest feasible set of running units
   (respecting operating reserve, minimum load and minimum run time), shares
   the load among them in merit order and credits the CHP heat that displaces
   boiler fuel.
3. Computes the lifecycle economics the way HOMER does: Net Present Cost,
   annualised cost, operating cost and Levelized Cost of Electricity.
4. Compares the results with the values reported in the thesis and saves
   plots and an hourly time series.

Usage
-----
    python microgrid_fossil.py                       # uses data/loads.csv
    python microgrid_fossil.py --homer fossile.homer # loads read from HOMER file
    python microgrid_fossil.py --excel WAREHOUSE.xlsx
    python microgrid_fossil.py --diesel-price 1.80 --no-plots
"""

from __future__ import annotations

import argparse
import itertools
import math
import zipfile
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from pathlib import Path

import numpy as np
import pandas as pd

# ---------------------------------------------------------------------------
# Physical constants and global assumptions
# ---------------------------------------------------------------------------
DIESEL_LHV_MJ_KG = 43.2        # lower heating value [MJ/kg] (HOMER default)
DIESEL_DENSITY_KG_L = 0.820    # density [kg/L]
DIESEL_KWH_PER_L = DIESEL_LHV_MJ_KG * DIESEL_DENSITY_KG_L / 3.6   # ≈ 9.84 kWh/L

HOURS = 8760
MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun",
          "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]

# Values reported in the thesis for Case 1 (HOMER Pro output), used as benchmark
THESIS_CASE1 = {
    "NPC [EUR]": 3_513_562.0,
    "LCOE [EUR/kWh]": 0.5329,
    "Operating cost [EUR/yr]": 257_826.90,
    "Fuel consumption [L/yr]": 148_990.0,
    "Elec. share CAT [%]": 60.4,
    "Elec. share Kohler [%]": 23.4,
    "Elec. share G-Box [%]": 16.2,
    "Thermal share G-Box [%]": 37.2,
    "Thermal share boiler [%]": 62.8,
}


# ---------------------------------------------------------------------------
# Components
# ---------------------------------------------------------------------------
@dataclass
class Generator:
    """Dispatchable genset with HOMER-style linear fuel curve.

    Fuel use [L/h] = F0 * P_rated + F1 * P_out   (only while running)
    """
    name: str
    rated_kw: float
    min_load_ratio: float        # minimum output as a fraction of rated power
    min_runtime_h: int           # once started, must run at least this long
    f0_l_per_h_kw: float         # fuel curve intercept [L/h per kW rated]
    f1_l_per_kwh: float          # fuel curve slope [L/kWh]
    capital_eur: float
    replacement_eur: float
    om_eur_per_h: float          # O&M per operating hour
    lifetime_h: float
    heat_recovery: float = 0.0   # fraction of waste heat recovered (CHP)

    @property
    def p_min(self) -> float:
        return self.min_load_ratio * self.rated_kw

    def fuel(self, p_kw: float) -> float:
        """Fuel consumption [L/h] at output p_kw (unit running)."""
        return self.f0_l_per_h_kw * self.rated_kw + self.f1_l_per_kwh * p_kw

    def heat(self, p_kw: float) -> float:
        """Recovered heat [kWth] at output p_kw: share of (fuel energy - electricity)."""
        if self.heat_recovery == 0.0:
            return 0.0
        return self.heat_recovery * (self.fuel(p_kw) * DIESEL_KWH_PER_L - p_kw)


@dataclass
class Boiler:
    name: str
    capacity_kw: float
    efficiency: float
    capital_eur: float
    om_eur_per_yr: float
    lifetime_yr: float

    def fuel(self, q_kwth: float) -> float:
        return q_kwth / (self.efficiency * DIESEL_KWH_PER_L)


@dataclass
class Economics:
    nominal_discount_rate: float = 0.08
    inflation_rate: float = 0.02
    project_lifetime_yr: int = 25
    diesel_price_eur_l: float = 1.70
    system_fixed_capital_eur: float = 0.0
    system_fixed_om_eur_yr: float = 0.0
    operating_reserve: float = 0.10   # spare capacity as a fraction of hourly load

    @property
    def real_rate(self) -> float:
        i, f = self.nominal_discount_rate, self.inflation_rate
        return (i - f) / (1 + f)

    def crf(self) -> float:
        i, n = self.real_rate, self.project_lifetime_yr
        return i * (1 + i) ** n / ((1 + i) ** n - 1)


def default_system() -> tuple[list[Generator], Boiler, Economics]:
    """Case 1 configuration as described in the thesis (section 4.1.4 / 4.2.1).

    Fuel-curve slopes, costs, minimum loads and runtimes come from the report.
    The fuel-curve intercepts of CAT and Kohler are not in the report: a typical
    value for diesel gensets is assumed. The G-Box intercept is the one found in
    the original HOMER project file.
    """
    generators = [
        Generator("CAT 120 kW", rated_kw=120, min_load_ratio=0.25, min_runtime_h=4,
                  f0_l_per_h_kw=0.020, f1_l_per_kwh=0.2617,
                  capital_eur=17_000, replacement_eur=17_000,
                  om_eur_per_h=0.56, lifetime_h=60_000),
        Generator("Kohler 48 kW", rated_kw=48, min_load_ratio=0.40, min_runtime_h=2,
                  f0_l_per_h_kw=0.020, f1_l_per_kwh=0.2667,
                  capital_eur=9_500, replacement_eur=9_500,
                  om_eur_per_h=0.22, lifetime_h=60_000),
        Generator("G-Box 60 CHP", rated_kw=60, min_load_ratio=0.50, min_runtime_h=2,
                  f0_l_per_h_kw=0.0894, f1_l_per_kwh=0.2058,
                  capital_eur=120_000, replacement_eur=120_000,
                  om_eur_per_h=2.20, lifetime_h=60_000, heat_recovery=0.724),
    ]
    # HOMER models the boiler with no capacity limit, so it is unbounded here too.
    # The thesis sizes it at 130 kWth: pass capacity_kw=130 to see that this
    # leaves about 1 % of the annual heat unmet at the winter peaks (~262 kWth).
    boiler = Boiler("Diesel boiler", capacity_kw=math.inf, efficiency=0.90,
                    capital_eur=14_000, om_eur_per_yr=300, lifetime_yr=25)
    return generators, boiler, Economics()


# ---------------------------------------------------------------------------
# Load profiles
# ---------------------------------------------------------------------------
def loads_from_csv(path: Path) -> pd.DataFrame:
    df = pd.read_csv(path)
    return df[["electric_kW", "thermal_kW"]].reset_index(drop=True)


def loads_from_homer(path: Path) -> pd.DataFrame:
    """Read the hourly loads stored inside a HOMER Pro project.

    A ``.homer`` file is a zip archive; the ``problem`` entry is an XML document
    whose <LoadFancy> section holds one 8760-value <TimeSeries> per load.
    """
    with zipfile.ZipFile(path) as z:
        root = ET.fromstring(z.read("problem"))
    series = {}
    for load in root.find("LoadFancy"):
        name = load.find("Name").text
        values = [float(v.text) for v in load.find("Data/TimeSeries")]
        series[name] = values
    elec = next(v for k, v in series.items() if "Electric" in k)
    therm = next(v for k, v in series.items() if "Thermal" in k)
    return pd.DataFrame({"electric_kW": elec, "thermal_kW": therm})


def loads_from_excel(path: Path,
                     office_area_m2: float = 100.0,
                     warehouse_area_m2: float = 4100.0,
                     warehouse_height_m: float = 20.0,
                     refrigerated_fraction: float = 0.20,
                     base_thermal_kw: float = 10.0) -> pd.DataFrame:
    """Rebuild the loads from the reference building profiles in WAREHOUSE.xlsx.

    The workbook contains HOMER/DOE reference profiles (in 1e-4 kW) for a
    5500 ft² small office and a 52045 ft² warehouse. They are scaled to the
    real floor areas, the warehouse electric load is scaled with height
    (reference height 10 m), only the non-refrigerated area is heated, and a
    constant 10 kWth term is added (canteen / domestic hot water).
    """
    ft2_to_m2 = 0.3048 ** 2
    raw = pd.read_excel(path, header=None, skiprows=2, nrows=HOURS, usecols="C,E,G,I")
    raw.columns = ["office_el", "office_th", "wh_el", "wh_th"]
    raw = raw.astype(float) / 1e4                       # 1e-4 kW -> kW
    office_scale = office_area_m2 / (5500 * ft2_to_m2)
    wh_el_scale = warehouse_area_m2 / (52045 * ft2_to_m2) * (warehouse_height_m / 10)
    wh_th_scale = (1 - refrigerated_fraction) * warehouse_area_m2 / (52045 * ft2_to_m2)
    elec = raw.office_el * office_scale + raw.wh_el * wh_el_scale
    therm = raw.office_th * office_scale + raw.wh_th * wh_th_scale + base_thermal_kw
    return pd.DataFrame({"electric_kW": elec.values, "thermal_kW": therm.values})


# ---------------------------------------------------------------------------
# Dispatch
# ---------------------------------------------------------------------------
def _dispatch_combo(units: list[Generator], p_load: float, q_load: float,
                    price: float, boiler_cost_kwh: float) -> tuple[list[float], float]:
    """Share p_load among the running `units` at minimum cost.

    Every unit starts at its minimum load; the remainder is filled with
    piecewise-linear segments sorted by marginal cost. For the CHP, the first
    part of its range is cheaper because its heat displaces boiler fuel; once
    the thermal load is covered, extra heat has no value.
    Returns the outputs and the hourly cost (gensets + boiler).
    """
    p = [u.p_min for u in units]
    remainder = p_load - sum(p)
    segments = []                     # (marginal cost, unit index, width)
    for k, u in enumerate(units):
        width = u.rated_kw - u.p_min
        c = u.f1_l_per_kwh * price
        if u.heat_recovery > 0:
            h_min = u.heat(u.p_min)
            dh_dp = u.heat_recovery * (u.f1_l_per_kwh * DIESEL_KWH_PER_L - 1)
            useful = max(0.0, min(width, (q_load - h_min) / dh_dp)) if q_load > h_min else 0.0
            if useful > 0:
                segments.append((c - dh_dp * boiler_cost_kwh, k, useful))
            if width - useful > 0:
                segments.append((c, k, width - useful))
        else:
            segments.append((c, k, width))
    if remainder > 0:
        for _, k, w in sorted(segments):
            take = min(w, remainder)
            p[k] += take
            remainder -= take
            if remainder <= 1e-9:
                break

    cost = 0.0
    heat = 0.0
    for u, pk in zip(units, p):
        cost += u.fuel(pk) * price + u.om_eur_per_h + u.replacement_eur / u.lifetime_h
        heat += u.heat(pk)
    cost += max(0.0, q_load - heat) * boiler_cost_kwh
    return p, cost


def simulate(loads: pd.DataFrame, gens: list[Generator], boiler: Boiler,
             eco: Economics) -> pd.DataFrame:
    """One-year hourly load-following simulation."""
    price = eco.diesel_price_eur_l
    boiler_cost_kwh = price / (boiler.efficiency * DIESEL_KWH_PER_L)   # EUR/kWh_th
    n = len(gens)
    combos = [c for c in itertools.product([0, 1], repeat=n) if any(c)]

    on = [False] * n
    run_h = [0] * n
    rows = []
    for p_load, q_load in loads[["electric_kW", "thermal_kW"]].itertuples(index=False):
        forced = [on[k] and run_h[k] < gens[k].min_runtime_h for k in range(n)]
        best = None
        for combo in combos:
            if any(f and not c for f, c in zip(forced, combo)):
                continue
            units = [g for g, c in zip(gens, combo) if c]
            if sum(u.rated_kw for u in units) < p_load * (1 + eco.operating_reserve):
                continue
            p, cost = _dispatch_combo(units, p_load, q_load, price, boiler_cost_kwh)
            if best is None or cost < best[0]:
                best = (cost, combo, p)
        if best is None:              # not enough capacity: run everything
            combo = tuple(1 for _ in gens)
            p, _ = _dispatch_combo(gens, p_load, q_load, price, boiler_cost_kwh)
            best = (None, combo, p)
        _, combo, p_on = best

        out = dict.fromkeys(range(n), 0.0)
        for k, pk in zip([k for k in range(n) if combo[k]], p_on):
            out[k] = pk
        for k in range(n):
            run_h[k] = run_h[k] + 1 if (combo[k] and on[k]) else (1 if combo[k] else 0)
            on[k] = bool(combo[k])

        row = {"load_el_kW": p_load, "load_th_kW": q_load}
        heat_chp = 0.0
        fuel_gen = 0.0
        for k, g in enumerate(gens):
            row[f"P_{g.name}"] = out[k]
            f = g.fuel(out[k]) if combo[k] else 0.0
            row[f"fuel_{g.name}"] = f
            fuel_gen += f
            if combo[k]:
                heat_chp += g.heat(out[k])
        produced = sum(out.values())
        row["unmet_el_kW"] = max(0.0, p_load - produced)
        row["excess_el_kW"] = max(0.0, produced - p_load)
        row["Q_CHP_useful_kW"] = min(heat_chp, q_load)
        row["Q_CHP_excess_kW"] = max(0.0, heat_chp - q_load)
        q_boiler = min(boiler.capacity_kw, max(0.0, q_load - heat_chp))
        row["Q_boiler_kW"] = q_boiler
        row["unmet_th_kW"] = max(0.0, q_load - row["Q_CHP_useful_kW"] - q_boiler)
        row["fuel_boiler"] = boiler.fuel(q_boiler)
        row["fuel_total_L"] = fuel_gen + row["fuel_boiler"]
        rows.append(row)
    return pd.DataFrame(rows)


# ---------------------------------------------------------------------------
# Economics (HOMER-style)
# ---------------------------------------------------------------------------
def _replacement_and_salvage(capital_repl: float, life_yr: float, eco: Economics) -> tuple[float, float]:
    """Present value of replacements and of salvage at the end of the project."""
    i, n = eco.real_rate, eco.project_lifetime_yr
    if not math.isfinite(life_yr) or life_yr <= 0:
        return 0.0, 0.0
    pv_repl, t = 0.0, life_yr
    last_install = 0.0
    while t < n - 1e-9:
        pv_repl += capital_repl / (1 + i) ** t
        last_install = t
        t += life_yr
    remaining = max(0.0, last_install + life_yr - n)
    salvage = capital_repl * remaining / life_yr / (1 + i) ** n
    return pv_repl, salvage


def economics(sim: pd.DataFrame, gens: list[Generator], boiler: Boiler,
              eco: Economics) -> tuple[pd.DataFrame, dict]:
    price = eco.diesel_price_eur_l
    pva = 1 / eco.crf()               # present value of 1 EUR/yr over the project
    rows = []
    for g in gens:
        hours = int((sim[f"P_{g.name}"] > 0).sum())
        life_yr = g.lifetime_h / hours if hours else math.inf
        repl, salv = _replacement_and_salvage(g.replacement_eur, life_yr, eco)
        fuel_l = sim[f"fuel_{g.name}"].sum()
        rows.append({"component": g.name, "capital": g.capital_eur, "replacement": repl,
                     "om": g.om_eur_per_h * hours * pva, "fuel": fuel_l * price * pva,
                     "salvage": -salv, "hours": hours, "fuel_L": fuel_l,
                     "energy_kWh": sim[f"P_{g.name}"].sum()})
    repl, salv = _replacement_and_salvage(boiler.capital_eur, boiler.lifetime_yr, eco)
    fuel_b = sim["fuel_boiler"].sum()
    rows.append({"component": boiler.name, "capital": boiler.capital_eur, "replacement": repl,
                 "om": boiler.om_eur_per_yr * pva, "fuel": fuel_b * price * pva,
                 "salvage": -salv, "hours": int((sim["Q_boiler_kW"] > 0).sum()),
                 "fuel_L": fuel_b, "energy_kWh": sim["Q_boiler_kW"].sum()})
    if eco.system_fixed_capital_eur or eco.system_fixed_om_eur_yr:
        rows.append({"component": "System fixed", "capital": eco.system_fixed_capital_eur,
                     "replacement": 0.0, "om": eco.system_fixed_om_eur_yr * pva,
                     "fuel": 0.0, "salvage": 0.0, "hours": 0, "fuel_L": 0.0, "energy_kWh": 0.0})

    costs = pd.DataFrame(rows).set_index("component")
    cost_cols = ["capital", "replacement", "om", "fuel", "salvage"]
    costs["NPC"] = costs[cost_cols].sum(axis=1)

    npc = costs["NPC"].sum()
    crf = eco.crf()
    annualized = npc * crf
    operating = annualized - costs["capital"].sum() * crf
    e_served = (sim["load_el_kW"] - sim["unmet_el_kW"]).sum()
    h_served = (sim["load_th_kW"] - sim["unmet_th_kW"]).sum()
    boiler_cost_kwh = price / (boiler.efficiency * DIESEL_KWH_PER_L)
    lcoe = (annualized - boiler_cost_kwh * h_served) / e_served

    e_gen = {g.name: sim[f"P_{g.name}"].sum() for g in gens}
    e_tot = sum(e_gen.values())
    q_chp, q_boil = sim["Q_CHP_useful_kW"].sum(), sim["Q_boiler_kW"].sum()

    kpi = {
        "NPC [EUR]": npc,
        "LCOE [EUR/kWh]": lcoe,
        "Operating cost [EUR/yr]": operating,
        "Fuel consumption [L/yr]": sim["fuel_total_L"].sum(),
        "Elec. share CAT [%]": 100 * e_gen[gens[0].name] / e_tot,
        "Elec. share Kohler [%]": 100 * e_gen[gens[1].name] / e_tot,
        "Elec. share G-Box [%]": 100 * e_gen[gens[2].name] / e_tot,
        "Thermal share G-Box [%]": 100 * q_chp / (q_chp + q_boil),
        "Thermal share boiler [%]": 100 * q_boil / (q_chp + q_boil),
        "Electric load served [MWh/yr]": e_served / 1e3,
        "Thermal load served [MWh/yr]": h_served / 1e3,
        "Excess electricity [MWh/yr]": sim["excess_el_kW"].sum() / 1e3,
        "Unmet electric load [kWh/yr]": sim["unmet_el_kW"].sum(),
        "Real discount rate [%]": 100 * eco.real_rate,
    }
    kpi = {k: float(v) for k, v in kpi.items()}
    return costs, kpi


# ---------------------------------------------------------------------------
# Output
# ---------------------------------------------------------------------------
def print_report(costs: pd.DataFrame, kpi: dict) -> None:
    pd.set_option("display.float_format", lambda x: f"{x:,.0f}")
    print("\nCost breakdown (present values, EUR)")
    print(costs[["capital", "replacement", "om", "fuel", "salvage", "NPC"]].to_string())
    shares = costs[["capital", "replacement", "om", "fuel", "salvage"]].sum()
    total = shares.sum()
    print("\nShare of NPC: " + ", ".join(f"{k} {100 * v / total:.1f}%" for k, v in shares.items()))

    print("\nOperation")
    print(costs[["hours", "energy_kWh", "fuel_L"]].to_string())

    print(f"\n{'Indicator':34s}{'Python':>14s}{'HOMER (thesis)':>16s}{'Diff':>9s}")
    for k, v in kpi.items():
        ref = THESIS_CASE1.get(k)
        if ref is None:
            print(f"{k:34s}{v:14,.2f}")
        else:
            print(f"{k:34s}{v:14,.4g}{ref:16,.4g}{100 * (v - ref) / ref:8.1f}%")


def make_plots(sim: pd.DataFrame, gens: list[Generator], costs: pd.DataFrame, outdir: Path) -> None:
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    idx = pd.date_range("2023-01-01", periods=len(sim), freq="h")
    s = sim.set_index(idx)
    monthly = s.resample("MS").sum() / 1e3                      # MWh
    x = np.arange(12)
    colors = ["#4C72B0", "#55A868", "#C44E52", "#8172B2"]

    fig, ax = plt.subplots(figsize=(9, 4.5))
    bottom = np.zeros(12)
    for g, c in zip(gens, colors):
        ax.bar(x, monthly[f"P_{g.name}"], bottom=bottom, label=g.name, color=c)
        bottom += monthly[f"P_{g.name}"].values
    ax.plot(x, monthly["load_el_kW"], "k.-", label="Electric load")
    ax.set(xticks=x, xticklabels=MONTHS, ylabel="MWh", title="Monthly electricity production")
    ax.legend(frameon=False, ncol=4, loc="upper center", bbox_to_anchor=(0.5, -0.08))
    fig.tight_layout(); fig.savefig(outdir / "monthly_electric.png", dpi=150); plt.close(fig)

    fig, ax = plt.subplots(figsize=(9, 4.5))
    ax.bar(x, monthly["Q_CHP_useful_kW"], label="G-Box 60 CHP (recovered)", color=colors[2])
    ax.bar(x, monthly["Q_boiler_kW"], bottom=monthly["Q_CHP_useful_kW"], label="Boiler", color="#DD8452")
    ax.plot(x, monthly["load_th_kW"], "k.-", label="Thermal load")
    ax.set(xticks=x, xticklabels=MONTHS, ylabel="MWh", title="Monthly heat production")
    ax.legend(frameon=False, ncol=3, loc="upper center", bbox_to_anchor=(0.5, -0.08))
    fig.tight_layout(); fig.savefig(outdir / "monthly_thermal.png", dpi=150); plt.close(fig)

    fig, axes = plt.subplots(1, 2, figsize=(12, 4), sharey=True)
    for ax, start, label in zip(axes, ["2023-01-09", "2023-07-10"], ["Winter week", "Summer week"]):
        w = s.loc[start:pd.Timestamp(start) + pd.Timedelta(days=7)]
        ax.stackplot(w.index, *[w[f"P_{g.name}"] for g in gens],
                     labels=[g.name for g in gens], colors=colors[:len(gens)], alpha=0.85)
        ax.plot(w.index, w["load_el_kW"], "k", lw=1, label="Electric load")
        ax.set_title(label); ax.tick_params(axis="x", rotation=30)
    axes[0].set_ylabel("kW")
    handles, labels = axes[0].get_legend_handles_labels()
    fig.legend(handles, labels, frameon=False, ncol=4, loc="lower center")
    fig.tight_layout(rect=(0, 0.07, 1, 1)); fig.savefig(outdir / "dispatch_weeks.png", dpi=150); plt.close(fig)

    fig, ax = plt.subplots(figsize=(7, 4))
    parts = costs[["capital", "replacement", "om", "fuel", "salvage"]].sum() / 1e6
    ax.bar(parts.index, parts.values, color=["#4C72B0", "#8172B2", "#55A868", "#C44E52", "#937860"])
    ax.set(ylabel="Million EUR (present value)", title="Net Present Cost breakdown")
    fig.tight_layout(); fig.savefig(outdir / "npc_breakdown.png", dpi=150); plt.close(fig)


# ---------------------------------------------------------------------------
def main() -> None:
    here = Path(__file__).resolve().parent
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    src = ap.add_mutually_exclusive_group()
    src.add_argument("--loads", type=Path, default=here / "data" / "loads.csv", help="CSV with hourly loads")
    src.add_argument("--homer", type=Path, help="read loads from a HOMER Pro .homer project")
    src.add_argument("--excel", type=Path, help="rebuild loads from the WAREHOUSE.xlsx workbook")
    ap.add_argument("--diesel-price", type=float, help="diesel price [EUR/L]")
    ap.add_argument("--outdir", type=Path, default=here / "results")
    ap.add_argument("--no-plots", action="store_true")
    args = ap.parse_args()

    if args.homer:
        loads = loads_from_homer(args.homer)
    elif args.excel:
        loads = loads_from_excel(args.excel)
    else:
        loads = loads_from_csv(args.loads)

    gens, boiler, eco = default_system()
    if args.diesel_price:
        eco.diesel_price_eur_l = args.diesel_price

    print(f"Loads: {loads.electric_kW.sum() / 1e3:,.1f} MWh_el/yr (peak {loads.electric_kW.max():.1f} kW), "
          f"{loads.thermal_kW.sum() / 1e3:,.1f} MWh_th/yr (peak {loads.thermal_kW.max():.1f} kW)")

    sim = simulate(loads, gens, boiler, eco)
    costs, kpi = economics(sim, gens, boiler, eco)
    print_report(costs, kpi)

    args.outdir.mkdir(parents=True, exist_ok=True)
    sim.to_csv(args.outdir / "hourly_dispatch.csv", index_label="hour", float_format="%.3f")
    pd.Series(kpi).to_csv(args.outdir / "kpi.csv", header=["value"])
    if not args.no_plots:
        make_plots(sim, gens, costs, args.outdir)
    print(f"\nResults saved in {args.outdir}")


if __name__ == "__main__":
    main()
