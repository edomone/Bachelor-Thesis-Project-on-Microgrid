# Off-grid microgrid for a logistics warehouse — fossil base case

Python re-implementation of a **HOMER Pro** microgrid model developed for my BSc final project in Energy Engineering at **Politecnico di Milano** (*Laboratorio di Microreti*, Prof. Simonetti, A.Y. 2023-2024).

The project designs an islanded microgrid for a distribution warehouse with offices in **Cerea (Verona, Italy)**. The site has no connection to the power grid or to the natural gas network, so every unit must run on fuel delivered by truck or on local renewables. Three configurations were studied in HOMER Pro:

| | Case 1 – Fossil | Case 2 – PV + diesel | Case 3 – PV + H₂ + diesel |
|---|---|---|---|
| NPC [€] | 3,513,562 | **2,005,511** | 3,969,593 |
| LCOE [€/kWh] | 0.533 | **0.313** | 0.620 |
| Diesel use [L/yr] | 148,990 | 45,108 | 5,096 |
| Renewable fraction | 0 % | 69 % | 96.5 % |

*Results from the project report (HOMER Pro, 25-year lifetime).* Case 2 was selected as the best trade-off between cost and sustainability.

This repository rebuilds **Case 1**, the fossil reference that the renewable options are compared against, as a self-contained Python model: hourly simulation, dispatch strategy and lifecycle economics, without HOMER.

## System modelled

| Component | Rating | Key parameters |
|---|---|---|
| Caterpillar CAT-150kVA-50Hz-PP | 120 kWe | min. load 25 %, min. runtime 4 h, 0.2617 L/kWh |
| Kohler 48 kW Standby | 48 kWe | min. load 40 %, min. runtime 2 h, 0.2667 L/kWh |
| G-Box 60 (CHP) | 60 kWe | min. load 50 %, heat recovery 72.4 %, 0.2058 L/kWh |
| Diesel boiler | 130 kWth (nominal) | efficiency 90 % |

Loads (8760 h): **424 MWh/yr electric** (peak 169 kW) and **287 MWh/yr thermal** (peak 262 kW). They were obtained by scaling HOMER/DOE reference profiles of a small office (100 m²) and a warehouse (4,100 m², 20 m high, 20 % refrigerated) to the real building, plus a constant 10 kWth base load for the canteen and hot water.

## How the model works

**1. Load profiles** come from `data/loads.csv`, read straight from the original `.homer` project (a zip archive holding an XML problem definition), or rebuilt from the Excel workbook used in the project. All three give the same profiles.

**2. Dispatch (load following).** At every hour the model:
- lists every combination of running units that covers the load plus a 10 % operating reserve, keeping running any unit that has not yet reached its minimum runtime;
- for each combination, sets every unit to its minimum load and fills the rest in merit order, using a linear fuel curve `F = F0·P_rated + F1·P_out`;
- credits the CHP for the heat it recovers. The recovered heat `HR·(fuel energy − P_el)` displaces boiler fuel until the thermal load is met, so the first part of the G-Box range has a lower marginal cost;
- keeps the cheapest combination, counting fuel, O&M, genset wear (replacement cost / lifetime hours) and the boiler fuel still needed.

**3. Economics (HOMER method).** The real discount rate comes from 8 % nominal and 2 % inflation (5.88 %), over a 25-year project. Genset lifetime in years follows from their operating hours. The model computes the present value of capital, replacements, O&M, fuel and salvage, and from it:
- Net Present Cost;
- annualised cost via the capital recovery factor;
- LCOE = (annualised cost − boiler marginal cost × heat served) / electricity served.

## Results

```
Indicator                          Python    HOMER (thesis)   Diff
NPC [EUR]                       3.648e+06       3.514e+06     3.8%
LCOE [EUR/kWh]                     0.5358          0.5329     0.5%
Operating cost [EUR/yr]         2.698e+05       2.578e+05     4.6%
Fuel consumption [L/yr]          1.54e+05        1.49e+05     3.4%
Thermal share G-Box [%]             40.31            37.2
Thermal share boiler [%]            59.69            62.8
```

Fuel is **~93 % of the NPC**, which is why the renewable configurations win even with much larger up-front investment.

![Monthly electricity](results/monthly_electric.png)
![Dispatch](results/dispatch_weeks.png)
![Monthly heat](results/monthly_thermal.png)

The dispatch reproduces the behaviour described in the report:
- the G-Box CHP runs mostly in winter, when its heat is useful;
- the CAT covers the daytime peak;
- the small Kohler covers night-time base load in the warm months.

The economic indicators match HOMER within ~4 %. The split of energy between the CAT and the Kohler differs more (CAT 46 % vs 60 %), because it depends on the fuel-curve intercepts and on HOMER's internal dispatch details, which are not fully documented.

## Assumptions and differences from HOMER

- **Fuel-curve intercepts** of the CAT and Kohler are not in the report, so a typical 0.02 L/h per kW rated is assumed. The G-Box intercept (0.0894) comes from the HOMER project.
- **Diesel price:** 1.70 €/L. It is back-calculated from the reported operating cost and fuel use, and can be changed with `--diesel-price`.
- **Boiler capacity:** HOMER treats the boiler as unlimited, and so does this model. With the nominal 130 kWth rating, about 1 % of the annual heat would go unmet at winter peaks.
- **Genset O&M** is given per operating hour, as HOMER defines it.

## Usage

```bash
pip install -r requirements.txt

python microgrid_fossil.py                          # loads from data/loads.csv
python microgrid_fossil.py --homer fossile.homer    # loads read from a HOMER project
python microgrid_fossil.py --excel WAREHOUSE.xlsx   # loads rebuilt from the workbook
python microgrid_fossil.py --diesel-price 1.85 --outdir results_185
```

Outputs in `results/`:
- `hourly_dispatch.csv`: power, heat and fuel for each unit, every hour;
- `kpi.csv`: summary indicators;
- four PNG figures.

## Repository structure

```
├── microgrid_fossil.py     # model: loads, components, dispatch, economics, plots
├── data/loads.csv          # 8760-h electric and thermal load [kW]
├── results/                # figures and outputs
└── requirements.txt
```

## Skills shown

Energy system modelling · unit commitment and economic dispatch · CHP heat-recovery accounting · lifecycle cost analysis (NPC, LCOE, CRF) · reverse-engineering of a HOMER Pro project file · Python (NumPy, pandas, Matplotlib)

## Team

Francesco Magosso, Nicolò Mammola, **Edoardo Moneta**, Stefano Tiago. Supervisor: Prof. Riccardo Simonetti, Politecnico di Milano.
