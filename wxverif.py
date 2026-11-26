#!/usr/bin/env python3
# /// script
# requires-python = ">=3.11"
# dependencies = [
#     "pandas>=2.2",
#     "pyarrow>=15",
#     "requests>=2.31",
# ]
# ///
"""Forecast verification for Nantes: compare raw NWP models on temperature and
precipitation against Meteo-France station observations.

Forecasts:    Open-Meteo Previous Runs API (archived lead-time offsets, Jan 2024+)
Observations: Meteo-France "Donnees climatologiques de base - horaires",
              station 44020001 Nantes-Bouguenais (the LFRS site), hours in UTC.

Both sources define hourly precipitation as the sum over the *preceding* hour,
so the hourly series align without shifting.

Usage:
    python wxverif.py              # fetch (cached) + report
    python wxverif.py --selftest   # run pipeline on synthetic data, no network
"""

import argparse
import gzip
import io
import json
import re
import sys
import time
from pathlib import Path

import numpy as np
import pandas as pd

# ---------------------------------------------------------------- configuration

LAT, LON = 47.15, -1.61          # Nantes-Bouguenais airport, matches the station
START, END = "2024-01-01", None  # END=None -> yesterday
TZ = "Europe/Paris"              # daily aggregation window

MODELS = {
    # model id -> max lead (days) worth requesting
    "ecmwf_ifs025": 5,
    "gfs_seamless": 5,
    "icon_seamless": 5,
    "meteofrance_seamless": 4,   # ARPEGE horizon ~4 days
    "meteofrance_arome_france": 2,  # ~51 h horizon, leads 1-2 only
}
LEADS = range(1, 6)
RAIN_THRESHOLDS_MM = [0.1, 1.0, 5.0]   # daily totals
MIN_HOURS_PER_DAY = 22                 # completeness required to score a day
N_BOOT = 2000

STATION_ID = "44020001"
DEPT = "44"
FORECAST_API = "https://previous-runs-api.open-meteo.com/v1/forecast"
OBS_DATASET_V1 = (
    "https://www.data.gouv.fr/api/1/datasets/"
    "donnees-climatologiques-de-base-horaires/"
)
OBS_STORAGE = ("https://object.files.data.gouv.fr/meteofrance/data/"
               "synchro_ftp/BASE/HOR/")

CACHE = Path("cache")
OUT = Path("out")


# ------------------------------------------------------------------- fetching

def _get(url, params=None, retries=4):
    import requests
    for attempt in range(retries):
        r = requests.get(url, params=params, timeout=120)
        if r.status_code == 429:
            time.sleep(10 * (attempt + 1))
            continue
        r.raise_for_status()
        return r
    raise RuntimeError(f"rate-limited after {retries} attempts: {url}")


def _date_chunks(start, end, months=6):
    edges = pd.date_range(start, end, freq=f"{months}MS").tolist()
    points = sorted({pd.Timestamp(start), *edges, pd.Timestamp(end)})
    for a, b in zip(points, points[1:]):
        yield a.date().isoformat(), b.date().isoformat()


def fetch_forecasts(start, end):
    """One request per model per ~6-month chunk. Returns long-format frame:
    columns time (UTC), model, lead, t2m, precip."""
    frames = []
    for model, max_lead in MODELS.items():
        cache_file = CACHE / f"fc_{model}_{start}_{end}.parquet"
        if cache_file.exists():
            frames.append(pd.read_parquet(cache_file))
            continue
        leads = [d for d in LEADS if d <= max_lead]
        hourly = ",".join(
            f"{v}_previous_day{d}"
            for v in ("temperature_2m", "precipitation")
            for d in leads
        )
        parts = []
        for a, b in _date_chunks(start, end):
            print(f"  {model} {a}..{b}")
            r = _get(FORECAST_API, {
                "latitude": LAT, "longitude": LON,
                "start_date": a, "end_date": b,
                "hourly": hourly, "models": model, "timezone": "UTC",
            })
            h = r.json()["hourly"]
            t = pd.to_datetime(h["time"], utc=True)
            for d in leads:
                parts.append(pd.DataFrame({
                    "time": t, "model": model, "lead": d,
                    "t2m": h[f"temperature_2m_previous_day{d}"],
                    "precip": h[f"precipitation_previous_day{d}"],
                }))
            time.sleep(1.0)
        df = pd.concat(parts, ignore_index=True)
        df.to_parquet(cache_file)
        frames.append(df)
    return pd.concat(frames, ignore_index=True)


def _overlaps(title, y0, y1):
    m = re.search(r"(\d{4})-(\d{4})", title)
    return bool(m and int(m.group(2)) >= y0 and int(m.group(1)) <= y1)


def _list_obs_files(y0, y1):
    """Find H_{DEPT} csv.gz files covering [y0, y1] -> [(title, url), ...].

    The dataset has ~1500 resources; the v1 dataset payload only inlines the
    first page, so we use the paginated v2 resources endpoint with a title
    search. If the portal API is unreachable, fall back to probing likely
    filenames directly on object storage (decade-in-progress and rolling
    "latest" files).
    """
    import requests
    try:
        dsid = _get(OBS_DATASET_V1).json()["id"]
        url = f"https://www.data.gouv.fr/api/2/datasets/{dsid}/resources/"
        params = {"q": f"H_{DEPT}", "page_size": 50}
        found = []
        while url:
            js = _get(url, params).json()
            for res in js.get("data", []):
                title = res.get("title", "")
                if title.startswith(f"H_{DEPT}_") and _overlaps(title, y0, y1):
                    found.append((title, res["url"]))
            url, params = js.get("next_page"), None
        if found:
            return found
        raise RuntimeError("v2 listing returned no matching files")
    except Exception as exc:
        print(f"  portal API listing failed ({exc}); probing object storage")
        this_year = pd.Timestamp.now().year
        candidates = sorted(
            {f"H_{DEPT}_previous-2020-{y}.csv.gz"
             for y in range(2023, this_year)} |
            {f"H_{DEPT}_latest-{y}-{y + 1}.csv.gz"
             for y in range(y0 - 1, this_year + 1)})
        found = []
        for name in candidates:
            if not _overlaps(name, y0, y1):
                continue
            r = requests.head(OBS_STORAGE + name, timeout=30)
            if r.status_code == 200:
                found.append((name, OBS_STORAGE + name))
        return found


def fetch_observations(start, end):
    """Station 44020001 hourly T and RR1 from Meteo-France open data.

    The dataset publishes per-department csv.gz files whose names carry the
    covered years (e.g. H_44_previous-2020-2024.csv.gz, H_44_latest-*.csv.gz).
    """
    cache_file = CACHE / f"obs_{STATION_ID}_{start}_{end}.parquet"
    if cache_file.exists():
        return pd.read_parquet(cache_file)

    wanted = _list_obs_files(int(start[:4]), int(end[:4]))
    if not wanted:
        raise RuntimeError(
            f"no H_{DEPT} files found covering {start}..{end}; inspect the "
            "resource list at https://www.data.gouv.fr/datasets/"
            "donnees-climatologiques-de-base-horaires")

    frames = []
    for title, url in wanted:
        print(f"  obs {title}")
        raw = _get(url).content
        with gzip.open(io.BytesIO(raw), "rt", encoding="utf-8", errors="replace") as f:
            df = pd.read_csv(f, sep=";", dtype=str)
        df.columns = [c.strip() for c in df.columns]
        df = df[df["NUM_POSTE"].str.strip() == STATION_ID]
        frames.append(df[["AAAAMMJJHH", "T", "RR1"]])
    obs = pd.concat(frames, ignore_index=True)
    obs["time"] = pd.to_datetime(obs["AAAAMMJJHH"].str.strip(),
                                 format="%Y%m%d%H", utc=True)
    for col in ("T", "RR1"):
        obs[col] = pd.to_numeric(
            obs[col].astype(str).str.strip().str.replace(",", ".", regex=False),
            errors="coerce")
    obs = (obs[["time", "T", "RR1"]]
           .rename(columns={"T": "t2m_obs", "RR1": "precip_obs"})
           .drop_duplicates("time")
           .sort_values("time"))
    mask = (obs["time"] >= pd.Timestamp(start, tz="UTC")) & \
           (obs["time"] <= pd.Timestamp(end, tz="UTC") + pd.Timedelta(days=1))
    obs = obs[mask].reset_index(drop=True)
    obs.to_parquet(cache_file)
    return obs


# ------------------------------------------------------------------ pipeline

def make_daily(fc, obs):
    """Pair hourly forecast/obs, aggregate to local-time days.

    Daily obs tmin/tmax are derived from hourly values (not the station's
    minute-based Tn/Tx) so that forecasts and observations are aggregated
    identically; the comparison between models stays fair either way.
    Returns daily frame: date, model, lead, tmin/tmax/rr and their _obs pairs.
    """
    df = fc.merge(obs, on="time", how="inner")
    df["date"] = df["time"].dt.tz_convert(TZ).dt.date

    g = df.dropna(subset=["t2m", "t2m_obs", "precip", "precip_obs"]) \
          .groupby(["date", "model", "lead"])
    daily = g.agg(
        n_hours=("t2m", "size"),
        tmin=("t2m", "min"), tmax=("t2m", "max"),
        tmin_obs=("t2m_obs", "min"), tmax_obs=("t2m_obs", "max"),
        rr=("precip", "sum"), rr_obs=("precip_obs", "sum"),
    ).reset_index()
    return daily[daily["n_hours"] >= MIN_HOURS_PER_DAY].drop(columns="n_hours")


def complete_cases(daily, lead, min_frac=0.5):
    """For one lead, keep only dates present for every model that runs that far.

    Models whose day count at this lead is below min_frac of the best-covered
    model are excluded first (e.g. AROME at its horizon edge), so a sparse
    model cannot shrink everyone else's sample.
    """
    d = daily[daily["lead"] == lead]
    counts = d.groupby("model")["date"].nunique()
    keep = counts[counts >= min_frac * counts.max()].index
    dropped = sorted(set(counts.index) - set(keep))
    if dropped:
        print(f"# lead {lead}: excluded (sparse coverage): {', '.join(dropped)}")
    d = d[d["model"].isin(keep)]
    models = sorted(keep)
    per_date = d.groupby("date")["model"].nunique()
    dates = per_date[per_date == len(models)].index
    return d[d["date"].isin(dates)], models


def contingency(fc_rr, obs_rr, thr):
    f, o = fc_rr >= thr, obs_rr >= thr
    a = int((f & o).sum());  b = int((f & ~o).sum())
    c = int((~f & o).sum()); d = int((~f & ~o).sum())
    n = a + b + c + d
    a_rand = (a + b) * (a + c) / n if n else np.nan
    pod = a / (a + c) if a + c else np.nan
    far = b / (a + b) if a + b else np.nan
    csi = a / (a + b + c) if a + b + c else np.nan
    ets = ((a - a_rand) / (a + b + c - a_rand)
           if (a + b + c - a_rand) else np.nan)
    return dict(hits=a, false_alarms=b, misses=c, correct_neg=d,
                pod=pod, far=far, csi=csi, ets=ets)


def summarize(daily):
    temp_rows, precip_rows = [], []
    for lead in sorted(daily["lead"].unique()):
        d, models = complete_cases(daily, lead)
        for m in models:
            s = d[d["model"] == m]
            e_min, e_max = s["tmin"] - s["tmin_obs"], s["tmax"] - s["tmax_obs"]
            temp_rows.append(dict(
                model=m, lead=lead, n_days=len(s),
                mae_tmin=e_min.abs().mean(), bias_tmin=e_min.mean(),
                mae_tmax=e_max.abs().mean(), bias_tmax=e_max.mean(),
            ))
            for thr in RAIN_THRESHOLDS_MM:
                precip_rows.append(dict(
                    model=m, lead=lead, threshold_mm=thr, n_days=len(s),
                    mae_rr=(s["rr"] - s["rr_obs"]).abs().mean(),
                    **contingency(s["rr"].to_numpy(),
                                  s["rr_obs"].to_numpy(), thr)))
    return pd.DataFrame(temp_rows), pd.DataFrame(precip_rows)


def bootstrap_pairs(daily, var="tmax", n_boot=N_BOOT, seed=0):
    """Paired bootstrap of MAE differences on shared dates.
    diff < 0 means model_a beats model_b; significant if CI excludes 0."""
    rng = np.random.default_rng(seed)
    rows = []
    for lead in sorted(daily["lead"].unique()):
        d, models = complete_cases(daily, lead)
        err = d.pivot_table(index="date", columns="model", values=var) \
            .sub(d.pivot_table(index="date", columns="model",
                               values=f"{var}_obs"), axis=0).abs().dropna()
        idx = rng.integers(0, len(err), size=(n_boot, len(err)))
        for i, a in enumerate(models):
            for b in models[i + 1:]:
                diff = (err[a] - err[b]).to_numpy()
                boots = diff[idx].mean(axis=1)
                lo, hi = np.percentile(boots, [2.5, 97.5])
                rows.append(dict(lead=lead, model_a=a, model_b=b,
                                 mae_diff=diff.mean(), ci_lo=lo, ci_hi=hi,
                                 significant=bool(lo > 0 or hi < 0)))
    return pd.DataFrame(rows)


# ------------------------------------------------------------------ selftest

def selftest():
    """Synthetic data with known error structure through the full pipeline."""
    rng = np.random.default_rng(42)
    hours = pd.date_range("2024-01-01", periods=24 * 400, freq="h", tz="UTC")
    t_true = 12 + 8 * np.sin(2 * np.pi * hours.dayofyear / 365) \
               + 4 * np.sin(2 * np.pi * hours.hour / 24)
    wet = rng.random(len(hours)) < 0.10
    rr_true = np.where(wet, rng.gamma(1.2, 1.5, len(hours)), 0.0)
    obs = pd.DataFrame({"time": hours, "t2m_obs": t_true,
                        "precip_obs": rr_true})

    sigma = {"good_model": 1.0, "bad_model": 1.8}
    parts = []
    for model, s in sigma.items():
        for lead in (1, 2):
            noise = rng.normal(0, s * lead, len(hours))
            flip = rng.random(len(hours)) < 0.05 * s
            parts.append(pd.DataFrame({
                "time": hours, "model": model, "lead": lead,
                "t2m": t_true + noise,
                "precip": np.where(flip, np.where(wet, 0.0, 1.0), rr_true),
            }))
    daily = make_daily(pd.concat(parts, ignore_index=True), obs)

    temp, precip = summarize(daily)
    boot = bootstrap_pairs(daily, n_boot=300)

    t = temp.pivot_table(index="lead", columns="model", values="mae_tmax")
    assert (t["good_model"] < t["bad_model"]).all(), "MAE ordering wrong"
    assert (t.loc[2] > t.loc[1]).all(), "MAE should grow with lead"
    assert precip["ets"].between(-0.34, 1).all(), "ETS out of range"
    p = precip[precip["threshold_mm"] == 0.1].pivot_table(
        index="lead", columns="model", values="ets")
    assert (p["good_model"] > p["bad_model"]).all(), "ETS ordering wrong"
    assert boot["significant"].all(), \
        "known 1.0-vs-1.8 sigma gap should be significant"
    print(temp.round(2).to_string(index=False))
    print("selftest PASS")


# ---------------------------------------------------------------------- main

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--selftest", action="store_true")
    ap.add_argument("--start", default=START)
    ap.add_argument("--end", default=END)
    args = ap.parse_args()

    if args.selftest:
        selftest()
        return

    end = args.end or (pd.Timestamp.now(tz="UTC") -
                       pd.Timedelta(days=1)).date().isoformat()
    CACHE.mkdir(exist_ok=True)
    OUT.mkdir(exist_ok=True)

    print("fetching forecasts")
    fc = fetch_forecasts(args.start, end)
    print("fetching observations")
    obs = fetch_observations(args.start, end)

    daily = make_daily(fc, obs)
    daily.to_csv(OUT / "paired_daily.csv", index=False)

    temp, precip = summarize(daily)
    boot = bootstrap_pairs(daily)
    temp.to_csv(OUT / "summary_temperature.csv", index=False)
    precip.to_csv(OUT / "summary_precip.csv", index=False)
    boot.to_csv(OUT / "bootstrap_tmax.csv", index=False)

    pd.set_option("display.width", 160)
    print("\n== Temperature (daily min/max, degC) ==")
    print(temp.round(2).to_string(index=False))
    print("\n== Precipitation (daily totals, mm) ==")
    print(precip.round(3).to_string(index=False))
    print("\n== Paired bootstrap, Tmax MAE differences "
          "(negative: model_a better; significant: 95% CI excludes 0) ==")
    print(boot.round(3).to_string(index=False))
    print(f"\nwrote {OUT}/paired_daily.csv, summary_*.csv, bootstrap_tmax.csv")


if __name__ == "__main__":
    main()
