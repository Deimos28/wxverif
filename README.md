# wxverif

Single-location weather forecast verification: score archived NWP model
forecasts against station observations, per model and per lead time, and find
out which weather model to trust for your town.

- **Forecasts**: [Open-Meteo Previous Runs API](https://open-meteo.com/en/docs/previous-runs-api)
  — what each model predicted 1–5 days ahead of each hour, archived since
  January 2024 for most models.
- **Observations**: Météo-France hourly station data
  ([open data](https://www.data.gouv.fr/datasets/donnees-climatologiques-de-base-horaires),
  via data.gouv.fr).
- **Default setup**: Nantes-Bouguenais (LFRS, station 44020001), comparing
  ECMWF IFS 0.25°, GFS, ICON, Météo-France seamless (AROME+ARPEGE), and
  AROME standalone.

Forecast and observation hours are paired one-to-one, aggregated to local-time
days (≥22 of 24 hours required), and scored on complete cases per lead so no
model gets an easier sample:

- **Temperature**: MAE and bias on daily Tmin/Tmax.
- **Precipitation**: daily-amount MAE plus contingency scores (POD, FAR, CSI,
  ETS) at 0.1, 1 and 5 mm/day thresholds.
- **Significance**: paired bootstrap 95% CIs on Tmax MAE differences between
  every model pair, at every lead.

## Usage

```sh
uv run wxverif.py             # fetch (cached under cache/) + report to out/
uv run wxverif.py --selftest  # pipeline check on synthetic data, no network
```

Dependencies (pandas, pyarrow, requests) are declared inline per PEP 723, so
any PEP 723 runner works; without one, `pip install pandas pyarrow requests`
and run with plain `python`. Configuration (coordinates, station, models,
period, thresholds) is at the top of the file. API pulls are cached, so reruns
only fetch what's new.

## Sample results — Nantes, Jan 2024 to Jul 2026 (~865 days)

Daily Tmax MAE (°C) by lead time:

| Lead (days) | ECMWF | GFS  | ICON | MF seamless | AROME |
|-------------|-------|------|------|-------------|-------|
| 1           | 1.06  | 1.35 | **0.97** | 1.02    | **0.97** |
| 2           | **1.19** | 1.51 | 1.08 | 1.43     | —     |
| 3           | **1.28** | 1.68 | 1.23 | 1.57     | —     |
| 4           | **1.46** | 1.77 | 1.47 | —        | —     |
| 5           | **1.60** | 1.98 | 1.72 | —        | —     |

What the full tables showed:

- **ECMWF is the safest single choice beyond 48 h** — best or statistically
  tied nearly everywhere from lead 2 on, with a remarkably stable ~−0.5 °C
  cold bias on Tmax that a trivial calibration would remove.
- **At day 1 the top four are interchangeable** on temperature (within
  ~0.1 °C), and **AROME has the best heavy-rain detection** (POD 0.77 at
  ≥5 mm/day) at the cost of the noisiest point amounts — the expected
  double-penalty trade for a km-scale model.
- **Météo-France seamless makes the AROME→ARPEGE handover visible**: day-1
  quality is AROME quality, then Tmax MAE jumps from 1.02 to 1.43 at lead 2
  and a +0.7 °C warm Tmin bias appears.
- **GFS is clearly worst at every lead** on both variables; its day-5
  heavy-rain forecast is near-worthless here (POD 0.20, ETS 0.13 at ≥5 mm).

## Methodology notes and caveats

- **Grid cell vs point**: a forecast is for a grid cell, an observation is a
  point; the gap puts a floor under measurable error that isn't the model's
  fault. Rankings between models are still fair.
- **Double penalty**: km-scale models produce realistic small-scale rain
  structures that, when displaced, score as a miss *and* a false alarm, while
  a smoother model that hedged takes one moderate error. Daily totals soften
  this but don't remove it — read AROME's contingency scores accordingly.
- **Daily min/max are derived from hourly values** on both sides (not the
  station's minute-based Tn/Tx), so the two are aggregated identically.
- **Hourly precipitation is a preceding-hour sum** in both sources, so the
  series align without shifting.
- **Complete-case matching per lead**: every model is scored on the same
  dates at a given lead; a model with sparse coverage at a lead (e.g. AROME
  at its 51 h horizon edge) is excluded from that lead rather than shrinking
  everyone else's sample.
- **A full year minimum** before trusting precipitation comparisons — skill
  differs sharply between winter frontal rain and summer convection.
- Differences between good models are small: judge them on the paired
  bootstrap CIs, not on aggregate MAE alone.

## Adapting to another location

Within France: change `LAT`/`LON`, `STATION_ID` and `DEPT` at the top of the
file (station inventories are on
[meteo.data.gouv.fr](https://meteo.data.gouv.fr)). Elsewhere: keep the
forecast side as is — Open-Meteo is global — and swap `fetch_observations()`
for any source of hourly temperature and precipitation (NOAA GHCNh works
well), returning the same three-column frame.

## License

MIT.
