# Off-grid microgrid for a logistics warehouse

Python models of the three microgrid configurations designed for my BSc final project in Energy Engineering at **Politecnico di Milano** (*Laboratorio di Microreti*, Prof. Simonetti, A.Y. 2023-2024).

The project designs an **islanded microgrid** for a distribution warehouse with offices in **Cerea (Verona, Italy)**. The site has no connection to the power grid or the gas network, so every unit must run on fuel delivered by truck or on local renewables. The configurations were designed and optimised in **HOMER Pro**. This repository rebuilds the three HOMER models from scratch in Python: hourly simulation, dispatch strategy and lifecycle economics. Each model is then checked against the HOMER results.

| | Case 1 — Fossil | Case 2 — PV + battery + diesel | Case 3 — PV + H₂ + diesel |
|---|---|---|---|
| Generation | CAT 120 kW, Kohler 48 kW, G-Box 60 CHP | 453 kWp PV, CAT 120 kW, Kohler 48 kW | 1018 kWp PV, 60 kW fuel cell, CAT 120 kW |
| Storage | — | 576 kWh Li-ion (40 × Fortress LFP-15) | 275 kWh Li-ion (5 × SAFT) + 1300 kg H₂ tank, 250 kW PEM electrolyzer |
| Heat | CHP heat recovery + diesel boiler | heat pump (COP 4) | heat pump (COP 4) |
| Script | `case1_fossil.py` | `case2_pv_diesel.py` | `case3_pv_hydrogen.py` |

## Results

```
                          Python                         Thesis (HOMER)
                          Case 1    Case 2    Case 3     Case 1    Case 2    Case 3
NPC [EUR]               3.65e+06  1.92e+06  4.11e+06   3.51e+06  2.01e+06  3.97e+06
LCOE [EUR/kWh]            0.536     0.300     0.642      0.533     0.313     0.620
Diesel [L/yr]            154,000    43,000     9,900    149,000    45,100     5,100
Renewable fraction [%]       0        71        94          0        69      96.5
```

![Comparison](results/comparison.png)

The Python models reproduce the HOMER economics **within about 4 %**. They reach the same conclusion as the thesis: **Case 2 has the lowest cost**. It cuts diesel use by about 70 % and the cost of electricity by about 40 % compared with the fossil base case. Case 3 reaches about 95 % renewables, but its hydrogen chain (tank, electrolyzer and fuel cell together cost €1.23 M) makes it the most expensive option.

### Case 1 — fossil base case
Fuel is about 93 % of the NPC. The G-Box CHP runs mainly in winter, when its recovered heat replaces boiler fuel. The CAT covers the daytime peak and the Kohler covers night-time base load.

![Case 1](results/case1/monthly_electric.png)

### Case 2 — PV + battery + diesel (selected)
PV and the battery cover the load almost entirely from March to October. The gensets cover the winter months. The battery charges during the day and supplies the night-time load.

![Case 2](results/case2/monthly_electric.png)
![Case 2 dispatch](results/case2/dispatch_weeks.png)

### Case 3 — PV + hydrogen + diesel
Surplus PV feeds the electrolyzer once the battery is full. The fuel cell runs mostly in winter and at night. The tank reaches its lowest level in late winter and refills in about two months, as described in the thesis.

![Case 3](results/case3/monthly_electric.png)
![H2 tank](results/case3/h2_tank_level.png)

## How the models work

**Loads.** 8,760-hour profiles: 424 MWh/yr electric and 287 MWh/yr thermal. They come from HOMER reference profiles of a small office (100 m²) and a warehouse (4,100 m², 20 m high, 20 % refrigerated), scaled to the real building. Cases 2 and 3 replace the boiler with a heat pump, so their electric load is `P_el + Q_th / COP` (496 MWh/yr). Profiles are read from `data/loads.csv`, from the original `.homer` project (a zip archive with an XML problem definition), or rebuilt from the Excel workbook.

**Solar resource.** Only NASA monthly averages for Cerea are available. They are turned into hourly data in the same way HOMER does:
- a stochastic daily clearness index is rescaled to match each monthly average exactly;
- each day is split into hours with the Collares-Pereira & Rabl profile;
- the diffuse fraction comes from the Erbs correlation;
- irradiance is transposed to the 30° tilted, 15° west-facing roof with the isotropic-sky model;
- PV output includes a derating factor of 84.8 % and the effect of cell temperature.

The resulting yield is about 1,230 kWh/kWp.

**Dispatch** (load following, run hour by hour):
1. PV supplies the load through the converter.
2. Surplus PV charges the battery, then feeds the electrolyzer (Case 3); any remainder is curtailed.
3. A deficit is covered by the battery, then the fuel cell while hydrogen is available, then the diesel gensets.
4. The genset fleet picks the cheapest combination of running units that covers the load plus a 10 % reserve. Each unit respects its minimum load and minimum runtime, and the load is shared in merit order using linear fuel curves. In Case 1, CHP heat that displaces boiler fuel is credited at the boiler's marginal cost.

**Economics** follow the HOMER method:
- 8 % nominal discount rate and 2 % inflation, i.e. a 5.88 % real rate, over 25 years;
- present value of capital, replacements, O&M, fuel and salvage;
- gensets and fuel cell age with their operating hours, batteries with their energy throughput;
- LCOE = annualised cost / electricity served (in Case 1, the value of the heat served is subtracted first).

## Modelling notes

- **Inputs:** the Python models use the system design of the HOMER study, i.e. component models, sizes, unit costs, efficiencies, lifetimes, economic parameters and the site's solar and load data. Their initial capital matches the HOMER cases exactly (€161 k, €724 k and €2.55 M).
- **Parameters not documented in the study, so assumed:**
  - diesel price of 1.70 €/L, which can be changed with `--diesel-price`;
  - fuel-curve intercept of 0.02 L/h per kW for the CAT and Kohler gensets;
  - fuel-cell minimum load of 25 %;
  - battery C-rate of 1.
- **Differences from HOMER:**
  - In Case 1, the energy split between the CAT and Kohler gensets differs (46 % vs 60 % for the CAT).
  - In Case 3, diesel use is higher (9,900 vs 5,100 L/yr), because the dispatch here has no look-ahead and winter peaks above the fuel cell's 60 kW fall on the CAT.
  - HOMER's own synthetic solar year cannot be reproduced exactly, so PV output differs slightly.
- As in the HOMER study, Case 3 includes **€20,000/yr to refill the hydrogen tank** at the start of each year.

## Usage

```bash
pip install -r requirements.txt

python compare_cases.py                 # all three cases + comparison table and chart
python case2_pv_diesel.py               # a single case, with detailed cost breakdown
python case1_fossil.py --homer fossile.homer        # loads read from a HOMER project
python case3_pv_hydrogen.py --diesel-price 2.0      # sensitivity on fuel price
```

Each case writes the following to `results/caseN/`:
- `hourly_dispatch.csv`: power, state of charge, fuel and hydrogen, every hour;
- `kpi.csv`: summary indicators;
- figures.

## Repository structure

```
├── microgrid_core.py       # loads, solar model, components, dispatch, economics, plots
├── case1_fossil.py         # Case 1: diesel gensets + CHP + boiler
├── case2_pv_diesel.py      # Case 2: PV + battery + diesel back-up
├── case3_pv_hydrogen.py    # Case 3: PV + battery + hydrogen + diesel back-up
├── compare_cases.py        # runs all cases, compares with the thesis
├── data/loads.csv          # 8760-h electric and thermal load [kW]
├── results/                # figures and outputs
└── requirements.txt
```

## Skills shown

Energy system modelling · hybrid renewable microgrids · battery and hydrogen storage · unit commitment and economic dispatch · solar resource modelling · lifecycle cost analysis (NPC, LCOE) · translating HOMER Pro models into Python · Python (NumPy, pandas, Matplotlib)

## Team

Francesco Magosso, Nicolò Mammola, **Edoardo Moneta**, Stefano Tiago. Supervisor: Prof. Simonetti, Politecnico di Milano.
