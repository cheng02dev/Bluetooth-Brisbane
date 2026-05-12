"""
filter_v4_2.py
==============
Bluetooth travel-time estimation pipeline – Steps 3, 4 and pipeline runner.

Runs the full pipeline (Steps 1–5) for BOTH corridors:
  Corridor C – Coronation Drive  (10210 → 10214 → 10219 → 10221)
  Corridor M – Milton Road       (10128 → 10152 → 10086 → 10034)

Output plots are written to separate sub-directories:
  plots/corridor_C/  ← all 5 plots for Corridor C
  plots/corridor_M/  ← all 5 plots for Corridor M

Steps 1, 2 and 5 are implemented in filter_v4_1.py (imported as v4).
"""

import os
import warnings
import pandas as pd
import numpy as np
import matplotlib
matplotlib.use('Agg')
import matplotlib.pyplot as plt

import filter_v4_1 as v4

warnings.filterwarnings('ignore', category=FutureWarning)
warnings.filterwarnings('ignore', category=UserWarning)


# ---------------------------------------------------------------------------
# Step 3 – Segment summary + binned corridor time-series
# ---------------------------------------------------------------------------

def step3_estimate_travel_time(valid_pairs, bin_size_min=15):
    """
    Aggregate valid pairs into per-segment, per-time-bin summary statistics.

    Returns
    -------
    summary : DataFrame with columns
              [from_inter, to_inter, time_stamp, n_samples,
               median_tt_sec, mean_tt_sec, std_tt_sec]
    """
    ts = bin_size_min / 60.0       # bin width in hours

    df = valid_pairs.copy()

    # Time bin aligned to wall-clock fractional hours
    df['time_stamp'] = np.floor(df['Time stamp in Hrs'] / ts) * ts
    df['time_stamp'] = df['time_stamp'].round(5)

    grouped = df.groupby(['Intersection ID', 'next_inter', 'time_stamp'])

    summary = grouped['travel_time_sec'].agg(
        n_samples    = 'count',
        median_tt_sec= 'median',
        mean_tt_sec  = 'mean',
        std_tt_sec   = 'std',
    ).reset_index()

    summary = summary.rename(columns={
        'Intersection ID': 'from_inter',
        'next_inter':      'to_inter',
    })
    summary['mean_tt_sec'] = summary['mean_tt_sec'].round(2)
    summary['std_tt_sec']  = summary['std_tt_sec'].round(2)

    summary = summary.sort_values(
        ['from_inter', 'to_inter', 'time_stamp']
    ).reset_index(drop=True)

    return summary


# ---------------------------------------------------------------------------
# Step 4 – Multi-horizon prediction & accuracy evaluation
# ---------------------------------------------------------------------------

def step4_predict_multihorizon(corridor_ts, horizons_min=(5, 15, 30, 60), alpha=0.3):
    """
    Build HA and EWMA prediction models and evaluate their accuracy
    at each requested forecast horizon.

    Returns
    -------
    accuracy_df  : DataFrame indexed by (model, horizon_min) with MAE/RMSE/MAPE
    ha_profile   : Series  – historical-average diurnal profile (tod_slot → median TT)
    ewma_vals    : ndarray – EWMA-smoothed values aligned to corridor_ts sorted by time_stamp
    predict_ha   : callable(future_hour) → float
    predict_ewma : callable(future_hour, horizon_min) → float
    """

    df = corridor_ts.copy()

    # ── helpers ──────────────────────────────────────────────────────────
    def _mae(a, p):
        mask = ~(np.isnan(a) | np.isnan(p))
        return np.mean(np.abs(a[mask] - p[mask])) if mask.sum() else np.nan

    def _rmse(a, p):
        mask = ~(np.isnan(a) | np.isnan(p))
        return np.sqrt(np.mean((a[mask] - p[mask]) ** 2)) if mask.sum() else np.nan

    def _mape(a, p):
        mask = (~(np.isnan(a) | np.isnan(p))) & (a != 0)
        return np.mean(np.abs((a[mask] - p[mask]) / a[mask])) * 100 if mask.sum() else np.nan

    # ── 1. Infer bin size (hours) ────────────────────────────────────────
    ts_sorted = np.sort(df['time_stamp'].unique())
    if len(ts_sorted) >= 2:
        diffs     = np.diff(ts_sorted)
        bin_hours = float(np.median(diffs[diffs > 0]))
    else:
        bin_hours = 0.25

    # ── 2. HA profile  (median of medians per time-of-day slot) ─────────
    df['tod_slot'] = (df['time_stamp'] % 24).round(10)

    ha_profile = (
        df.groupby('tod_slot')['median_tt_sec']
        .median()
        .rename('ha_tt_sec')
    )

    def predict_ha(future_hour: float) -> float:
        slot = round(future_hour % 24, 10)
        return float(ha_profile[slot]) if slot in ha_profile.index else np.nan

    # ── 3. EWMA on the time-sorted series ───────────────────────────────
    df_sorted = df.sort_values('time_stamp').reset_index(drop=True)
    ewma_vals = (
        df_sorted['median_tt_sec']
        .ewm(alpha=alpha, adjust=False)
        .mean()
        .values
    )

    ewma_series = pd.Series(ewma_vals, index=df_sorted['time_stamp'])

    def predict_ewma(future_hour: float, horizon_min: float) -> float:
        """Last known EWMA value before `future_hour` (flat forecast)."""
        past_hour  = future_hour - horizon_min / 60.0
        candidates = ewma_series.index[ewma_series.index <= past_hour]
        if candidates.size == 0:
            return np.nan
        last_ts = candidates.max()
        val     = ewma_series[last_ts]
        if isinstance(val, pd.Series):
            val = val.iloc[-1]
        return float(val)

    # ── 4. Evaluate at each horizon ──────────────────────────────────────
    rows = []
    for h in horizons_min:
        h_hours = h / 60.0
        n       = len(df_sorted)
        actual   = np.full(n, np.nan)
        pred_ha  = np.full(n, np.nan)
        pred_ewm = np.full(n, np.nan)

        for i, row in df_sorted.iterrows():
            current_ts  = row['time_stamp']
            future_ts   = current_ts + h_hours
            future_slot = round(future_ts % 24, 10)

            future_rows = df_sorted[
                np.abs(df_sorted['time_stamp'] - future_ts) < bin_hours / 2
            ]
            if not future_rows.empty:
                actual[i] = future_rows.iloc[0]['median_tt_sec']

            pred_ha[i]  = predict_ha(future_slot)
            pred_ewm[i] = predict_ewma(future_ts, h)

        rows.append({'model': 'HA',   'horizon_min': h,
                     'MAE': _mae(actual, pred_ha),
                     'RMSE': _rmse(actual, pred_ha),
                     'MAPE': _mape(actual, pred_ha)})
        rows.append({'model': 'EWMA', 'horizon_min': h,
                     'MAE': _mae(actual, pred_ewm),
                     'RMSE': _rmse(actual, pred_ewm),
                     'MAPE': _mape(actual, pred_ewm)})

    accuracy_df = pd.DataFrame(rows).set_index(['model', 'horizon_min'])
    return accuracy_df, ha_profile, ewma_vals, predict_ha, predict_ewma


# ---------------------------------------------------------------------------
# Full pipeline for one corridor
# ---------------------------------------------------------------------------

def run_full_pipeline(corridor_key, data_dir='data', bin_size_min=15):
    """
    Execute Steps 1–5 for the specified corridor key ('C' or 'M').
    All plots are saved to the corridor's dedicated plot_dir.
    Returns (valid_pairs, summary, accuracy_df, predict_ha, predict_ewma).
    """
    # Steps 1 & 2
    _dataset, valid_pairs, cfg, nodes = v4.run_corridor_steps12(corridor_key,
                                                                 data_dir=data_dir)
    plot_dir       = cfg['plot_dir']
    corridor_label = cfg['label']

    print(f"\n[Step 2 summary] {len(valid_pairs)} valid pairs for {corridor_label}")
    print(f"  Nodes in travel order: {nodes}")

    # Step 3
    summary = step3_estimate_travel_time(valid_pairs, bin_size_min=bin_size_min)
    print(f"[Step 3] Segment summary rows: {len(summary)}")

    # Step 4
    accuracy_df, ha_profile, ewma_vals, predict_ha, predict_ewma = \
        step4_predict_multihorizon(
            summary,
            horizons_min=(5, 15, 30, 60),
            alpha=0.3,
        )
    print(f"[Step 4] Accuracy metrics computed.")
    print(accuracy_df.round(2))

    # Step 5
    v4.step5_plot(
        valid_pairs    = valid_pairs,
        summary        = summary,
        corridor_ts    = summary,
        accuracy_df    = accuracy_df,
        ha_profile     = ha_profile,
        ewma_vals      = ewma_vals,
        save_dir       = plot_dir,
        corridor_label = corridor_label,
    )

    # On-demand predictions for 08:30
    print(f"\n[On-demand predictions – 08:30 AM]  {corridor_label}")
    for h_min in [5, 15, 30, 60]:
        print(f"  {h_min:2d}-min ahead ->  "
              f"HA={predict_ha(8.5):.0f}s   "
              f"EWMA={predict_ewma(8.5, h_min):.0f}s")

    return valid_pairs, summary, accuracy_df, predict_ha, predict_ewma


# ---------------------------------------------------------------------------
# Main – runs both corridors sequentially
# ---------------------------------------------------------------------------

def main():
    data_dir     = 'data'
    bin_size_min = 15        # <<< CHANGE HERE: 5 / 15 / 30

    results = {}
    for key in v4.CORRIDOR_CONFIG:
        results[key] = run_full_pipeline(
            corridor_key  = key,
            data_dir      = data_dir,
            bin_size_min  = bin_size_min,
        )

    print("\n" + "="*60)
    print("  All corridors processed.")
    for key, cfg in v4.CORRIDOR_CONFIG.items():
        print(f"  {cfg['label']}  →  {cfg['plot_dir']}/")
    print("="*60)


if __name__ == '__main__':
    main()
