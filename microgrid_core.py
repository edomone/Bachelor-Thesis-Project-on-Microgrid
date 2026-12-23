"""
Shared building blocks for the three microgrid cases.

    * load profiles (CSV, HOMER project, Excel workbook)
    * synthetic hourly solar resource and PV output from monthly NASA data
    * components: diesel/CHP gensets, boiler, battery bank, converter
    * load-following dispatch of the genset fleet
    * HOMER-style lifecycle economics (NPC, CRF, LCOE)
    * console report and plots

The case scripts (case1_fossil.py, case2_pv_diesel.py, case3_pv_hydrogen.py)
only describe their system and their dispatch order; everything else lives here.
"""

from __future__ import annotations

import itertools
import math
import zipfile
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np
import pandas as pd

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------
HOURS = 8760
MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun",
          "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]
DAYS_IN_MONTH = [31, 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31]

DIESEL_KWH_PER_L = 43.2 * 0.820 / 3.6      # LHV 43.2 MJ/kg, 0.820 kg/L -> 9.84 kWh/L
H2_HHV_KWH_PER_KG = 39.4                   # HOMER rates electrolyzers on the HHV

# Site: Cerea (VR), from the HOMER project
LATITUDE = 45.194
LONGITUDE = 11.211
UTC_OFFSET = 1
# NASA monthly averages stored in the HOMER project
GHI_MONTHLY = [1.59, 2.59, 3.81, 4.40, 5.41, 6.08, 6.18, 5.37, 3.94, 2.48, 1.60, 1.29]  # kWh/m2/day
T_MONTHLY = [2.40, 3.92, 8.10, 12.17, 17.44, 21.63, 24.86, 24.80, 19.62, 14.01, 7.75, 3.34]  # degC

HEAT_PUMP_COP = 4.0

DATA_DIR = Path(__file__).resolve().parent / "data"


# ---------------------------------------------------------------------------
# Loads
# ---------------------------------------------------------------------------
def add_heat_pump_load(df: pd.DataFrame, cop: float = HEAT_PUMP_COP) -> pd.DataFrame:
    """Electric load when heating/cooling is done by a heat pump (cases 2 and 3)."""
    df = df.copy()
    df["electric_hp_kW"] = df["electric_kW"] + df["thermal_kW"] / cop
    return df


def loads_from_csv(path: Path = DATA_DIR / "loads.csv") -> pd.DataFrame:
    df = pd.read_csv(path)
    return add_heat_pump_load(df[["electric_kW", "thermal_kW"]].reset_index(drop=True))


def loads_from_homer(path: Path) -> pd.DataFrame:
    """Hourly loads stored in a HOMER Pro project (zip archive with an XML 'problem')."""
    with zipfile.ZipFile(path) as z:
        root = ET.fromstring(z.read("problem"))
    series = {}
    for load in root.find("LoadFancy"):
        series[load.find("Name").text] = [float(v.text) for v in load.find("Data/TimeSeries")]
    elec = next(v for k, v in series.items() if "Electric" in k)
    therm = next(v for k, v in series.items() if "Thermal" in k)
    return add_heat_pump_load(pd.DataFrame({"electric_kW": elec, "thermal_kW": therm}))


def loads_from_excel(path: Path, office_area_m2: float = 100.0, warehouse_area_m2: float = 4100.0,
                     warehouse_height_m: float = 20.0, refrigerated_fraction: float = 0.20,
                     base_thermal_kw: float = 10.0) -> pd.DataFrame:
    """Rebuild the loads from the reference profiles in WAREHOUSE.xlsx.

    Reference profiles (1e-4 kW) of a 5500 ft2 small office and a 52045 ft2
    warehouse are scaled to the real floor areas; the warehouse electric load
    scales with height (reference 10 m); only the non-refrigerated area is
    heated; a constant 10 kWth covers canteen and domestic hot water.
    """
    ft2 = 0.3048 ** 2
    raw = pd.read_excel(path, header=None, skiprows=2, nrows=HOURS, usecols="C,E,G,I")
    raw.columns = ["office_el", "office_th", "wh_el", "wh_th"]
    raw = raw.astype(float) / 1e4
    office = office_area_m2 / (5500 * ft2)
    elec = raw.office_el * office + raw.wh_el * warehouse_area_m2 / (52045 * ft2) * warehouse_height_m / 10
    therm = (raw.office_th * office
             + raw.wh_th * (1 - refrigerated_fraction) * warehouse_area_m2 / (52045 * ft2)
             + base_thermal_kw)
    return add_heat_pump_load(pd.DataFrame({"electric_kW": elec.values, "thermal_kW": therm.values}))


def load_profiles(args) -> pd.DataFrame:
    if getattr(args, "homer", None):
        return loads_from_homer(args.homer)
    if getattr(args, "excel", None):
        return loads_from_excel(args.excel)
    return loads_from_csv(args.loads)


# ---------------------------------------------------------------------------
# Solar resource and PV
# ---------------------------------------------------------------------------
def synthetic_solar(tilt_deg: float = 30.0, azimuth_deg: float = 15.0, albedo: float = 0.2,
                    seed: int = 2023) -> pd.DataFrame:
    """Hourly irradiance on the tilted PV plane from monthly average GHI.

    HOMER builds its hourly data from monthly averages with a stochastic
    algorithm (Graham & Hollands); this function does the same in spirit:
      1. daily clearness index drawn as an AR(1) process around the monthly
         value, then rescaled so every month matches the NASA average exactly;
      2. daily energy split into hours with the Collares-Pereira & Rabl profile;
      3. diffuse fraction from the Erbs correlation;
      4. transposition to the tilted plane with the isotropic-sky model.
    Azimuth follows Duffie & Beckman (0 = south, positive towards west).
    """
    rng = np.random.default_rng(seed)
    phi = math.radians(LATITUDE)
    beta = math.radians(tilt_deg)
    gamma = math.radians(azimuth_deg)
    g_sc = 1.367                                  # kW/m2

    doy = np.arange(1, 366)
    b = 2 * np.pi * (doy - 1) / 365
    decl = np.radians(23.45) * np.sin(2 * np.pi * (284 + doy) / 365)
    ecc = 1 + 0.033 * np.cos(2 * np.pi * doy / 365)
    ws = np.arccos(np.clip(-np.tan(phi) * np.tan(decl), -1, 1))
    h0 = 24 / np.pi * g_sc * ecc * (np.cos(phi) * np.cos(decl) * np.sin(ws)
                                     + ws * np.sin(phi) * np.sin(decl))   # kWh/m2/day
    eot = 229.2 / 60 * (0.000075 + 0.001868 * np.cos(b) - 0.032077 * np.sin(b)
                        - 0.014615 * np.cos(2 * b) - 0.04089 * np.sin(2 * b))   # hours

    month_of_day = np.repeat(np.arange(12), DAYS_IN_MONTH)
    h_day = np.empty(365)
    kt_prev = 0.0
    for m in range(12):
        idx = month_of_day == m
        kt_m = GHI_MONTHLY[m] / h0[idx].mean()
        sigma = 0.1 + 0.15 * (1 - kt_m)              # cloudier months vary more
        kt = np.empty(idx.sum())
        for j in range(len(kt)):
            kt_prev = 0.3 * kt_prev + rng.normal(0, sigma)
            kt[j] = np.clip(kt_m + kt_prev, 0.05, 0.80)
        h = kt * h0[idx]
        h_day[idx] = h * GHI_MONTHLY[m] * idx.sum() / h.sum()

    ghi = np.zeros(HOURS)
    gt = np.zeros(HOURS)
    for d in range(365):
        solar_hours = np.arange(24) + 0.5 + (LONGITUDE - 15 * UTC_OFFSET) / 15 + eot[d]
        w = np.radians(15 * (solar_hours - 12))
        cos_z = np.cos(phi) * np.cos(decl[d]) * np.cos(w) + np.sin(phi) * np.sin(decl[d])
        up = cos_z > 0
        a = 0.409 + 0.5016 * np.sin(ws[d] - np.pi / 3)
        bb = 0.6609 - 0.4767 * np.sin(ws[d] - np.pi / 3)
        rt = np.where(up, (a + bb * np.cos(w)) * (np.cos(w) - np.cos(ws[d])), 0.0)
        rt = np.clip(rt, 0, None)
        if rt.sum() == 0:
            continue
        g = h_day[d] * rt / rt.sum()                                  # kW/m2 hourly mean
        i0 = np.where(up, g_sc * ecc[d] * cos_z, 0.0)
        kt_h = np.where(i0 > 0, np.clip(g / np.maximum(i0, 1e-6), 0, 1), 0)
        fd = np.where(kt_h <= 0.22, 1 - 0.09 * kt_h,
                      np.where(kt_h <= 0.80,
                               0.9511 - 0.1604 * kt_h + 4.388 * kt_h**2 - 16.638 * kt_h**3 + 12.336 * kt_h**4,
                               0.165))
        gd = fd * g
        gb = g - gd
        cos_t = (np.sin(decl[d]) * np.sin(phi) * np.cos(beta)
                 - np.sin(decl[d]) * np.cos(phi) * np.sin(beta) * np.cos(gamma)
                 + np.cos(decl[d]) * np.cos(phi) * np.cos(beta) * np.cos(w)
                 + np.cos(decl[d]) * np.sin(phi) * np.sin(beta) * np.cos(gamma) * np.cos(w)
                 + np.cos(decl[d]) * np.sin(beta) * np.sin(gamma) * np.sin(w))
        rb = np.where(cos_z > 0.087, np.clip(cos_t, 0, None) / np.maximum(cos_z, 0.087), 0.0)
        tilted = gb * rb + gd * (1 + np.cos(beta)) / 2 + g * albedo * (1 - np.cos(beta)) / 2
        ghi[d * 24:(d + 1) * 24] = g
        gt[d * 24:(d + 1) * 24] = np.clip(tilted, 0, None)

    hour = np.arange(HOURS) % 24
    t_amb = np.repeat([T_MONTHLY[m] for m in month_of_day], 24) + 5 * np.sin(2 * np.pi * (hour - 9) / 24)
    return pd.DataFrame({"ghi_kW_m2": ghi, "poa_kW_m2": gt, "t_amb_C": t_amb})


@dataclass
class PVArray:
    """Hyundai HiE-S410VG modules (410 Wp, mono-Si), roof-mounted, tilt 30 deg, azimuth 15 deg W."""
    n_modules: int
    module_wp: float = 410.0
    derating: float = 0.848
    temp_coeff: float = -0.0035     # 1/degC
    noct: float = 45.0
    cost_per_module: float = 356.70
    om_per_module_yr: float = 6.0
    lifetime_yr: float = 25.0
    module_area_m2: float = 1.719 * 1.140

    @property
    def kwp(self) -> float:
        return self.n_modules * self.module_wp / 1000

    def output_dc(self, solar: pd.DataFrame) -> np.ndarray:
        g = solar["poa_kW_m2"].to_numpy()
        t_cell = solar["t_amb_C"].to_numpy() + (self.noct - 20) / 0.8 * g
        return self.kwp * self.derating * g * (1 + self.temp_coeff * (t_cell - 25))


# ---------------------------------------------------------------------------
# Components
# ---------------------------------------------------------------------------
@dataclass
class Generator:
    """Dispatchable unit with HOMER-style linear fuel curve.

    fuel [unit/h] = F0 * P_rated + F1 * P_out   while running
    """
    name: str
    rated_kw: float
    min_load_ratio: float
    min_runtime_h: int
    f0: float                       # intercept [fuel unit / h per kW rated]
    f1: float                       # slope [fuel unit / kWh]
    capital_eur: float
    replacement_eur: float
    om_eur_per_h: float
    lifetime_h: float
    heat_recovery: float = 0.0      # CHP: share of waste heat recovered
    fuel_type: str = "diesel"       # "diesel" (L) or "hydrogen" (kg)

    @property
    def p_min(self) -> float:
        return self.min_load_ratio * self.rated_kw

    def fuel(self, p_kw: float) -> float:
        return self.f0 * self.rated_kw + self.f1 * p_kw

    def heat(self, p_kw: float) -> float:
        if self.heat_recovery == 0.0:
            return 0.0
        return self.heat_recovery * (self.fuel(p_kw) * DIESEL_KWH_PER_L - p_kw)


def cat_120() -> Generator:
    return Generator("CAT 120 kW", 120, 0.25, 4, f0=0.020, f1=0.2617,
                     capital_eur=17_000, replacement_eur=17_000, om_eur_per_h=0.56, lifetime_h=60_000)


def kohler_48() -> Generator:
    return Generator("Kohler 48 kW", 48, 0.40, 2, f0=0.020, f1=0.2667,
                     capital_eur=9_500, replacement_eur=9_500, om_eur_per_h=0.22, lifetime_h=60_000)


def gbox_60() -> Generator:
    return Generator("G-Box 60 CHP", 60, 0.50, 2, f0=0.0894, f1=0.2058,
                     capital_eur=120_000, replacement_eur=120_000, om_eur_per_h=2.20,
                     lifetime_h=60_000, heat_recovery=0.724)


@dataclass
class Boiler:
    name: str = "Diesel boiler"
    capacity_kw: float = math.inf   # HOMER: no capacity limit (thesis nominal: 130 kWth)
    efficiency: float = 0.90
    capital_eur: float = 14_000
    om_eur_per_yr: float = 300
    lifetime_yr: float = 25

    def fuel(self, q_kwth: float) -> float:
        return q_kwth / (self.efficiency * DIESEL_KWH_PER_L)


@dataclass
class Battery:
    """Battery bank as an energy bucket between SOC_min and SOC_max."""
    name: str
    n_units: int
    unit_kwh: float
    round_trip_eff: float
    unit_cost: float
    unit_om_yr: float
    float_life_yr: float
    unit_throughput_kwh: float
    soc_min: float = 0.10
    soc_max: float = 0.90
    c_rate: float = 1.0
    energy: float = field(init=False)
    throughput: float = field(init=False, default=0.0)

    def __post_init__(self):
        self.energy = self.soc_max * self.capacity

    @property
    def capacity(self) -> float:
        return self.n_units * self.unit_kwh

    @property
    def eta(self) -> float:
        return math.sqrt(self.round_trip_eff)

    def charge(self, p_kw: float) -> float:
        """Offer p_kw (DC) for one hour; return the power actually absorbed."""
        room = (self.soc_max * self.capacity - self.energy) / self.eta
        p = max(0.0, min(p_kw, room, self.c_rate * self.capacity))
        self.energy += p * self.eta
        return p

    def discharge(self, p_kw: float) -> float:
        """Request p_kw (DC) for one hour; return the power actually delivered."""
        avail = (self.energy - self.soc_min * self.capacity) * self.eta
        p = max(0.0, min(p_kw, avail, self.c_rate * self.capacity))
        self.energy -= p / self.eta
        self.throughput += p
        return p

    @property
    def soc(self) -> float:
        return self.energy / self.capacity

    def life_yr(self) -> float:
        if self.throughput <= 0:
            return self.float_life_yr
        return min(self.float_life_yr, self.n_units * self.unit_throughput_kwh / self.throughput)


def fortress_lfp15(n: int) -> Battery:
    # 350 EUR/kWh assumed in the thesis for lack of data
    return Battery("Fortress eVault LFP-15", n, 14.4, 0.98, 5_040, 100, 15, 60_000)


def saft_intensium(n: int) -> Battery:
    return Battery("SAFT Intensium Max+ 20M", n, 55.0, 0.97, 60_000, 6_000, 25, 200_000)


@dataclass
class Converter:
    capacity_kw: float
    inverter_eff: float = 0.95
    rectifier_eff: float = 0.98
    cost_per_kw: float = 300.0
    om_per_kw_yr: float = 3.0
    lifetime_yr: float = 15.0


@dataclass
class Economics:
    nominal_discount_rate: float = 0.08
    inflation_rate: float = 0.02
    project_lifetime_yr: int = 25
    diesel_price_eur_l: float = 1.70
    hydrogen_price_eur_kg: float = 0.0     # produced on site; water cost neglected
    operating_reserve: float = 0.10

    @property
    def real_rate(self) -> float:
        return (self.nominal_discount_rate - self.inflation_rate) / (1 + self.inflation_rate)

    def crf(self) -> float:
        i, n = self.real_rate, self.project_lifetime_yr
        return i * (1 + i) ** n / ((1 + i) ** n - 1)

    def fuel_price(self, fuel_type: str) -> float:
        return self.diesel_price_eur_l if fuel_type == "diesel" else self.hydrogen_price_eur_kg


# ---------------------------------------------------------------------------
# Genset fleet: load-following dispatch with minimum runtime
# ---------------------------------------------------------------------------
class GenFleet:
    """Picks, hour by hour, the cheapest set of running units (HOMER 'load following').

    For each combination covering the demand plus the operating reserve, units
    start at minimum load and the rest is shared in merit order. A CHP unit gets
    a credit for the heat that displaces boiler fuel. Units that have not yet
    completed their minimum runtime must stay on.
    """

    def __init__(self, gens: list[Generator], eco: Economics, boiler_cost_kwh: float = 0.0):
        self.gens = gens
        self.eco = eco
        self.boiler_cost_kwh = boiler_cost_kwh
        self.on = [False] * len(gens)
        self.run_h = [0] * len(gens)
        self.combos = list(itertools.product([0, 1], repeat=len(gens)))

    def _price(self, g: Generator) -> float:
        return self.eco.fuel_price(g.fuel_type)

    def _share(self, units: list[Generator], p_load: float, q_load: float) -> tuple[list[float], float]:
        p = [u.p_min for u in units]
        remainder = p_load - sum(p)
        segments = []
        for k, u in enumerate(units):
            width = u.rated_kw - u.p_min
            c = u.f1 * self._price(u)
            if u.heat_recovery > 0:
                h_min = u.heat(u.p_min)
                dh = u.heat_recovery * (u.f1 * DIESEL_KWH_PER_L - 1)
                useful = max(0.0, min(width, (q_load - h_min) / dh)) if q_load > h_min else 0.0
                if useful > 0:
                    segments.append((c - dh * self.boiler_cost_kwh, k, useful))
                if width - useful > 0:
                    segments.append((c, k, width - useful))
            else:
                segments.append((c, k, width))
        for _, k, w in sorted(segments):
            if remainder <= 1e-9:
                break
            take = min(w, remainder)
            p[k] += take
            remainder -= take
        cost, heat = 0.0, 0.0
        for u, pk in zip(units, p):
            cost += u.fuel(pk) * self._price(u) + u.om_eur_per_h + u.replacement_eur / u.lifetime_h
            heat += u.heat(pk)
        cost += max(0.0, q_load - heat) * self.boiler_cost_kwh
        return p, cost

    def dispatch(self, p_load: float, q_load: float = 0.0) -> list[float]:
        """Return the output of every unit [kW] for this hour and update the on/off state."""
        n = len(self.gens)
        forced = [self.on[k] and self.run_h[k] < self.gens[k].min_runtime_h for k in range(n)]
        best = None
        for combo in self.combos:
            if any(f and not c for f, c in zip(forced, combo)):
                continue
            units = [g for g, c in zip(self.gens, combo) if c]
            if sum(u.rated_kw for u in units) < p_load * (1 + self.eco.operating_reserve) - 1e-9:
                continue
            if not units:
                if p_load > 1e-9:
                    continue
                p, cost = [], q_load * self.boiler_cost_kwh
            else:
                p, cost = self._share(units, max(p_load, 0.0), q_load)
            if best is None or cost < best[0]:
                best = (cost, combo, p)
        if best is None:                                      # capacity shortage
            combo = tuple([1] * n)
            p, _ = self._share(self.gens, p_load, q_load)
            best = (None, combo, p)
        _, combo, p_on = best

        out = [0.0] * n
        it = iter(p_on)
        for k in range(n):
            if combo[k]:
                out[k] = next(it)
            self.run_h[k] = self.run_h[k] + 1 if (combo[k] and self.on[k]) else int(combo[k])
            self.on[k] = bool(combo[k])
        return out

    def fuel(self, out: list[float]) -> list[float]:
        return [g.fuel(p) if p > 0 else 0.0 for g, p in zip(self.gens, out)]

    def heat(self, out: list[float]) -> float:
        return sum(g.heat(p) for g, p in zip(self.gens, out) if p > 0)


# ---------------------------------------------------------------------------
# Economics
# ---------------------------------------------------------------------------
@dataclass
class CostItem:
    component: str
    capital: float
    replacement_cost: float = 0.0
    lifetime_yr: float = math.inf
    om_yr: float = 0.0
    fuel_yr: float = 0.0


def generator_cost_item(g: Generator, sim: pd.DataFrame, eco: Economics) -> CostItem:
    hours = int((sim[f"P_{g.name}"] > 0).sum())
    fuel = sim[f"fuel_{g.name}"].sum() * eco.fuel_price(g.fuel_type)
    return CostItem(g.name, g.capital_eur, g.replacement_eur,
                    g.lifetime_h / hours if hours else math.inf,
                    g.om_eur_per_h * hours, fuel)


def _replacement_salvage(cost: float, life: float, eco: Economics) -> tuple[float, float]:
    i, n = eco.real_rate, eco.project_lifetime_yr
    if not math.isfinite(life) or life <= 0 or cost == 0:
        return 0.0, 0.0
    pv, t, last = 0.0, life, 0.0
    while t < n - 1e-9:
        pv += cost / (1 + i) ** t
        last = t
        t += life
    remaining = max(0.0, last + life - n)
    return pv, cost * remaining / life / (1 + i) ** n


def cost_table(items: list[CostItem], eco: Economics) -> pd.DataFrame:
    pva = 1 / eco.crf()
    rows = []
    for it in items:
        repl, salv = _replacement_salvage(it.replacement_cost, it.lifetime_yr, eco)
        rows.append({"component": it.component, "capital": it.capital, "replacement": repl,
                     "om": it.om_yr * pva, "fuel": it.fuel_yr * pva, "salvage": -salv})
    t = pd.DataFrame(rows).set_index("component")
    t["NPC"] = t.sum(axis=1)
    return t


def summary_economics(costs: pd.DataFrame, eco: Economics, e_served: float,
                      heat_credit_eur: float = 0.0) -> dict:
    """NPC, operating cost and LCOE.

    LCOE = (annualised cost - value of heat served) / electricity served,
    where heat is valued at the boiler marginal cost (case 1 only).
    """
    crf = eco.crf()
    npc = costs["NPC"].sum()
    ann = npc * crf
    return {
        "NPC [EUR]": npc,
        "LCOE [EUR/kWh]": (ann - heat_credit_eur) / e_served,
        "Operating cost [EUR/yr]": ann - costs["capital"].sum() * crf,
        "Initial capital [EUR]": costs["capital"].sum(),
    }


# ---------------------------------------------------------------------------
# Output
# ---------------------------------------------------------------------------
def print_report(title: str, costs: pd.DataFrame, kpi: dict, reference: dict) -> None:
    print(f"\n=== {title} ===")
    with pd.option_context("display.float_format", lambda x: f"{x:,.0f}"):
        print("\nCost breakdown (present values, EUR)")
        print(costs.to_string())
    parts = costs.drop(columns="NPC").sum()
    print("Share of NPC: " + ", ".join(f"{k} {100 * v / parts.sum():.1f}%" for k, v in parts.items()))
    print(f"\n{'Indicator':36s}{'Python':>14s}{'Thesis':>14s}{'Diff':>9s}")
    for k, v in kpi.items():
        ref = reference.get(k)
        if ref is None:
            print(f"{k:36s}{v:14,.4g}")
        else:
            print(f"{k:36s}{v:14,.4g}{ref:14,.4g}{100 * (v - ref) / ref:8.1f}%")


def _plt():
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    return plt


COLORS = {"PV": "#E1A21B", "Battery": "#55A868", "Fuel cell": "#64B5CD",
          "CAT 120 kW": "#4C72B0", "Kohler 48 kW": "#8172B2", "G-Box 60 CHP": "#C44E52"}


def plot_monthly(sim: pd.DataFrame, sources: list[str], load_col: str, title: str, path: Path) -> None:
    """Stacked monthly energy by source (columns named P_<source>) against the load."""
    plt = _plt()
    idx = pd.date_range("2023-01-01", periods=len(sim), freq="h")
    monthly = sim.set_index(idx).resample("MS").sum() / 1e3
    x = np.arange(12)
    fig, ax = plt.subplots(figsize=(9, 4.5))
    bottom = np.zeros(12)
    for s in sources:
        v = monthly[f"P_{s}"].to_numpy()
        ax.bar(x, v, bottom=bottom, label=s, color=COLORS.get(s))
        bottom += v
    ax.plot(x, monthly[load_col], "k.-", label="Electric load")
    ax.set(xticks=x, xticklabels=MONTHS, ylabel="MWh", title=title)
    ax.legend(frameon=False, ncol=len(sources) + 1, loc="upper center", bbox_to_anchor=(0.5, -0.08))
    fig.tight_layout()
    fig.savefig(path, dpi=150)
    plt.close(fig)


def plot_weeks(sim: pd.DataFrame, sources: list[str], load_col: str, path: Path,
               extra: tuple[str, str] | None = None) -> None:
    """Hourly dispatch in a winter and a summer week; `extra` = (column, label) on a right axis."""
    plt = _plt()
    s = sim.set_index(pd.date_range("2023-01-01", periods=len(sim), freq="h"))
    fig, axes = plt.subplots(1, 2, figsize=(12, 4), sharey=True)
    for ax, start, label in zip(axes, ["2023-01-09", "2023-07-10"], ["Winter week", "Summer week"]):
        w = s.loc[start:pd.Timestamp(start) + pd.Timedelta(days=7)]
        ax.stackplot(w.index, *[w[f"P_{x}"] for x in sources], labels=sources,
                     colors=[COLORS.get(x) for x in sources], alpha=0.85)
        ax.plot(w.index, w[load_col], "k", lw=1, label="Electric load")
        ax.set_title(label)
        ax.tick_params(axis="x", rotation=30)
        if extra:
            ax2 = ax.twinx()
            ax2.plot(w.index, 100 * w[extra[0]], color="0.4", ls="--", lw=1, label=extra[1])
            ax2.set_ylim(0, 105)
            if ax is axes[1]:
                ax2.set_ylabel(extra[1] + " [%]")
            else:
                ax2.set_yticklabels([])
    axes[0].set_ylabel("kW")
    h, lab = axes[0].get_legend_handles_labels()
    fig.legend(h, lab, frameon=False, ncol=len(sources) + 1, loc="lower center")
    fig.tight_layout(rect=(0, 0.07, 1, 1))
    fig.savefig(path, dpi=150)
    plt.close(fig)


def plot_series(y: np.ndarray, ylabel: str, title: str, path: Path, color: str = "#4C72B0") -> None:
    plt = _plt()
    idx = pd.date_range("2023-01-01", periods=len(y), freq="h")
    fig, ax = plt.subplots(figsize=(9, 3.5))
    ax.plot(idx, y, color=color, lw=0.8)
    ax.set(ylabel=ylabel, title=title)
    fig.tight_layout()
    fig.savefig(path, dpi=150)
    plt.close(fig)


def add_common_args(ap) -> None:
    src = ap.add_mutually_exclusive_group()
    src.add_argument("--loads", type=Path, default=DATA_DIR / "loads.csv", help="CSV with hourly loads")
    src.add_argument("--homer", type=Path, help="read loads from a HOMER Pro .homer project")
    src.add_argument("--excel", type=Path, help="rebuild loads from the WAREHOUSE.xlsx workbook")
    ap.add_argument("--diesel-price", type=float, help="diesel price [EUR/L]")
    ap.add_argument("--no-plots", action="store_true")


# ---------------------------------------------------------------------------
# Hydrogen chain and hybrid (PV + storage + gensets) simulation
# ---------------------------------------------------------------------------
@dataclass
class Electrolyzer:
    """PEM electrolyzer fed by surplus PV (DC)."""
    rated_kw: float = 250.0
    efficiency: float = 0.60          # on the H2 higher heating value, as in HOMER
    capital_eur: float = 250_000
    om_eur_yr: float = 5_000
    lifetime_yr: float = 25

    def h2_kg(self, p_kw: float) -> float:
        return p_kw * self.efficiency / H2_HHV_KWH_PER_KG


@dataclass
class HydrogenTank:
    capacity_kg: float = 1_300.0
    initial_fraction: float = 1.0     # thesis: tank full at the start of the year
    capital_eur: float = 650_000
    om_eur_yr: float = 6_500
    lifetime_yr: float = 25
    level_kg: float = field(init=False)

    def __post_init__(self):
        self.level_kg = self.initial_fraction * self.capacity_kg


def fuel_cell_60() -> Generator:
    """60 kWe hydrogen fuel cell. 0.050 kg/kWh derived in the thesis (eq. 22).
    Minimum load (25 %) is an assumption: it is not given in the report."""
    return Generator("Fuel cell", 60, 0.25, 1, f0=0.0, f1=0.050,
                     capital_eur=330_000, replacement_eur=330_000, om_eur_per_h=1.8,
                     lifetime_h=60_000, fuel_type="hydrogen")


def simulate_hybrid(load: np.ndarray, pv_dc: np.ndarray, battery: Battery, converter: Converter,
                    fleet: GenFleet, electrolyzer: Electrolyzer | None = None,
                    tank: HydrogenTank | None = None, fuel_cell: Generator | None = None) -> pd.DataFrame:
    """Hourly dispatch of an AC-coupled load with DC-side PV and battery.

    Deficit: PV -> battery -> fuel cell (if H2 available) -> gensets (load following).
    Surplus: battery -> electrolyzer -> curtailment.
    Genset/fuel-cell output above the load (minimum load or runtime) charges the
    battery through the rectifier; what cannot be stored is excess electricity.
    """
    inv, rect = converter.inverter_eff, converter.rectifier_eff
    rows = []
    fc_on_h = 0
    for p_load, pv in zip(load, pv_dc):
        pv_ac = min(pv * inv, converter.capacity_kw, p_load)
        pv_surplus = pv - pv_ac / inv
        net = p_load - pv_ac

        batt_ac = 0.0
        if net > 0:
            room = converter.capacity_kw - pv_ac
            batt_ac = battery.discharge(min(net, room) / inv) * inv
            net -= batt_ac

        fc_p = 0.0
        if fuel_cell is not None and net > 1e-6:
            p = min(fuel_cell.rated_kw, max(net, fuel_cell.p_min))
            if tank.level_kg >= fuel_cell.fuel(p):
                fc_p = p
                tank.level_kg -= fuel_cell.fuel(p)
        fc_on_h = fc_on_h + 1 if fc_p > 0 else 0
        net_gen = max(0.0, net - fc_p)

        out = fleet.dispatch(net_gen)
        gen_total = sum(out)
        ac_surplus = max(0.0, fc_p - net) + max(0.0, gen_total - net_gen)
        unmet = max(0.0, net_gen - gen_total)

        charged = battery.charge(pv_surplus)
        pv_left = pv_surplus - charged
        elz_p, h2 = 0.0, 0.0
        if electrolyzer is not None and pv_left > 0:
            room_kg = tank.capacity_kg - tank.level_kg
            elz_p = min(pv_left, electrolyzer.rated_kw,
                        room_kg * H2_HHV_KWH_PER_KG / electrolyzer.efficiency)
            h2 = electrolyzer.h2_kg(elz_p)
            tank.level_kg += h2
        curtailed = pv_left - elz_p
        excess = 0.0
        if ac_surplus > 0:
            stored = battery.charge(ac_surplus * rect)
            excess = ac_surplus - stored / rect

        row = {"load_kW": p_load, "PV_dc_kW": pv, "P_PV": pv_ac, "P_Battery": batt_ac,
               "batt_charge_kW": charged, "SOC": battery.soc, "PV_curtailed_kW": curtailed,
               "excess_el_kW": excess, "unmet_kW": unmet}
        if fuel_cell is not None:
            row.update({"P_Fuel cell": fc_p, "H2_used_kg": fuel_cell.fuel(fc_p) if fc_p else 0.0,
                        "electrolyzer_kW": elz_p, "H2_produced_kg": h2,
                        "tank_level_kg": tank.level_kg})
        for g, p, f in zip(fleet.gens, out, fleet.fuel(out)):
            row[f"P_{g.name}"] = p
            row[f"fuel_{g.name}"] = f
        rows.append(row)
    return pd.DataFrame(rows)


def heat_pump_cost_item(kw_el: float = 25.3) -> CostItem:
    """Heat pump sized on the January heating peak (101.7 kWth / COP 4): 2000 EUR/kWel, O&M 1 %/yr."""
    return CostItem("Heat pump", 2_000 * kw_el, 2_000 * kw_el, 25, 20 * kw_el)


def pv_cost_item(pv: PVArray) -> CostItem:
    c = pv.n_modules * pv.cost_per_module
    return CostItem(f"PV {pv.kwp:.0f} kWp", c, c, pv.lifetime_yr, pv.n_modules * pv.om_per_module_yr)


def battery_cost_item(b: Battery) -> CostItem:
    c = b.n_units * b.unit_cost
    return CostItem(f"{b.n_units} x {b.name}", c, c, b.life_yr(), b.n_units * b.unit_om_yr)


def converter_cost_item(c: Converter) -> CostItem:
    cost = c.capacity_kw * c.cost_per_kw
    return CostItem(f"Converter {c.capacity_kw:.0f} kW", cost, cost, c.lifetime_yr,
                    c.capacity_kw * c.om_per_kw_yr)
