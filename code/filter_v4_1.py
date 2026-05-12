"""
filter_v4_1.py
==============
Bluetooth travel-time estimation pipeline.
Supports multiple corridors defined only by their ID range and travel direction.
Actual detector nodes are discovered dynamically from the data directory.

This file contains Steps 1, 2a, 2b and 5.
Steps 3–4 live in filter_v4_2.py (which imports this module).
"""

import os
import csv
import re
import warnings
import pandas as pd
import numpy as np
import matplotlib
matplotlib.use('Agg')
import matplotlib.pyplot as plt

warnings.filterwarnings('ignore', category=FutureWarning)
warnings.filterwarnings('ignore', category=UserWarning)

# ---------------------------------------------------------------------------
# Corridor configuration
# ---------------------------------------------------------------------------
# Define ONLY the corridor boundaries and travel direction.
#
#   id_min / id_max  – numeric range that any detector node ID must fall within
#                      (inclusive) to belong to this corridor.
#   ascending        – True  → travel direction is increasing node ID
#                               (e.g. Corridor C: 10210 → 10221)
#                      False → travel direction is decreasing node ID
#                               (e.g. Corridor M: 10128 → 10034)
#   label / plot_dir – human-readable name and output folder.
#
# Actual node IDs and their ordering are resolved at runtime by
# discover_corridor_nodes(), so adding or removing detector files
# requires NO changes here.

CORRIDOR_CONFIG = {
    'C': {
        'label':     'Corridor C – Coronation Drive',
        'id_min':    10210,
        'id_max':    10221,
        'ascending': True,
        'plot_dir':  'plots/corridor_C',
    },
    'M': {
        'label':     'Corridor M – Milton Road',
        'id_min':    10034,
        'id_max':    10128,
        'ascending': False,   # travel direction: 10128 → 10034 (decreasing ID)
        'plot_dir':  'plots/corridor_M',
    },
}

# ---------------------------------------------------------------------------
# CSV helpers
# ---------------------------------------------------------------------------

def read_csv_file(target_file):
    with open(target_file, 'r') as file:
        reader = csv.reader(file)
        return [row for row in reader]


# Generic regex: matches any filename whose numeric stem falls in [id_min, id_max].
# Built once per corridor by discover_corridor_nodes().
_NODE_STEM_RE = re.compile(r'^(?:.*?[_\-])?(\d+)\.csv$')


def _stem_id(filename):
    """Extract the integer node ID embedded in a CSV filename, or None."""
    m = _NODE_STEM_RE.match(filename)
    return int(m.group(1)) if m else None


def discover_corridor_nodes(directory, id_min, id_max, ascending=True):
    """
    Scan *directory* (recursively) for CSV files whose numeric stem falls in
    [id_min, id_max].  Return (files, nodes) where:
      files – sorted list of matching file paths (ordered by node ID)
      nodes – corresponding node IDs sorted in travel direction
    """
    candidates = {}   # node_id → filepath
    for root, _dirs, files in os.walk(directory):
        for fname in files:
            if not fname.lower().endswith('.csv'):
                continue
            nid = _stem_id(fname)
            if nid is not None and id_min <= nid <= id_max:
                candidates[nid] = os.path.join(root, fname)

    # Sort node IDs in travel direction
    sorted_ids   = sorted(candidates.keys(), reverse=(not ascending))
    sorted_files = [candidates[nid] for nid in sorted_ids]

    print(f"[discover] Range [{id_min}, {id_max}]  "
          f"{'ascending' if ascending else 'descending'}  →  "
          f"found {len(sorted_ids)} node(s): {sorted_ids}")
    return sorted_files, sorted_ids


def to_panda_with_index(data, indexname):
    return pd.DataFrame(data, columns=indexname)


# ---------------------------------------------------------------------------
# Step 1 – Load data
# ---------------------------------------------------------------------------

def step1_data_load(file_paths):
    """
    Load and concatenate CSV files for one corridor.

    Parameters
    ----------
    file_paths : list[str]
        Ordered list of CSV paths returned by discover_corridor_nodes().
        No regex or max_files cap is applied here – discovery already handled that.
    """
    if not file_paths:
        raise FileNotFoundError("step1_data_load received an empty file list.")

    indexname = [
        "Index", "MAC Device ID", "Intersection ID",
        "Day of Month", "Time stamp in Hrs", "Duration in seconds"
    ]

    data_panda_list = []
    for path in file_paths:
        raw = read_csv_file(path)
        df  = to_panda_with_index(raw, indexname)
        data_panda_list.append(df)
        print(f"  Loaded: {os.path.basename(path)}  ({len(df)} rows)")

    combined = pd.concat(data_panda_list, ignore_index=True)
    print(f"\n[Step 1] Total rows loaded: {len(combined)}  "
          f"(from {len(file_paths)} files)\n")
    return combined


# ---------------------------------------------------------------------------
# Step 2a – Time conversion, dwell-time filter & deduplication
# ---------------------------------------------------------------------------

def time_conversion(data, min_duration_sec=1, max_duration_sec=600):
    df = data.copy()

    df['Day of Month']        = pd.to_numeric(df['Day of Month'],        errors='coerce')
    df['Time stamp in Hrs']   = pd.to_numeric(df['Time stamp in Hrs'],   errors='coerce')
    df['Duration in seconds'] = pd.to_numeric(df['Duration in seconds'], errors='coerce')
    df['Intersection ID']     = pd.to_numeric(df['Intersection ID'],     errors='coerce')
    df = df.dropna(subset=['Day of Month', 'Time stamp in Hrs', 'Intersection ID'])
    df['Day of Month'] = df['Day of Month'].astype(int)

    # Continuous absolute time axis (hours from earliest day)
    day_min = df['Day of Month'].min()
    df['abs_time'] = (df['Day of Month'] - day_min) * 24 + df['Time stamp in Hrs']

    # Dwell-time filter
    before = len(df)
    df = df[
        (df['Duration in seconds'] >= min_duration_sec) &
        (df['Duration in seconds'] <= max_duration_sec)
    ]
    removed = before - len(df)
    print(f"[Step 2a] Dwell-time filter removed {removed} rows "
          f"({100 * removed / max(before, 1):.1f}%) "
          f"(< {min_duration_sec}s or > {max_duration_sec}s).")

    # Sort + deduplicate: keep first read = entry time
    df = df.sort_values(['MAC Device ID', 'abs_time']).reset_index(drop=True)
    key = df['MAC Device ID'].astype(str) + '_' + df['Intersection ID'].astype(str)
    df  = df.groupby(key, sort=False).first().reset_index(drop=True)

    print(f"[Step 2a] Rows after deduplication (first-read entry time): {len(df)}")
    return df


# ---------------------------------------------------------------------------
# Kalman filter smoother
# ---------------------------------------------------------------------------

def kalman_smooth(series, Q=25.0, R=100.0):
    values = series.values.astype(float)
    n      = len(values)
    x_hat  = np.full(n, np.nan)
    P      = np.full(n, np.nan)

    start = -1
    for i, v in enumerate(values):
        if not np.isnan(v):
            x_hat[i] = v
            P[i]     = R
            start    = i
            break
    if start == -1:
        return values

    for k in range(start + 1, n):
        x_pred = x_hat[k - 1]
        P_pred = P[k - 1] + Q
        if np.isnan(values[k]):
            x_hat[k] = x_pred
            P[k]     = P_pred
        else:
            K         = P_pred / (P_pred + R)
            x_hat[k]  = x_pred + K * (values[k] - x_pred)
            P[k]      = (1 - K) * P_pred

    return x_hat


# ---------------------------------------------------------------------------
# Step 2b – Valid-pair extraction, speed filter & IQR outlier removal
# ---------------------------------------------------------------------------

def make_bin(x, bin_hrs):
    return np.floor(x / bin_hrs) * bin_hrs


def step2_data_filter(data, corridor_nodes=None,
                      segment_length_m=500, min_speed_kmh=10):
    """
    corridor_nodes : ordered list of intersection IDs in travel direction,
                     as returned by discover_corridor_nodes().
                     Rows not in this list are dropped; position index is
                     assigned by list order so forward pairs satisfy
                     pos(current) < pos(next).
                     If None, falls back to ascending numeric sort
                     (backwards-compatible).
    """
    df = data.copy()

    if corridor_nodes is not None:
        # Keep only rows that belong to this corridor's detectors
        df = df[df['Intersection ID'].isin(corridor_nodes)].copy()
        pos_map = {inter: idx for idx, inter in enumerate(corridor_nodes)}
    else:
        corridor_order = sorted(df['Intersection ID'].dropna().unique())
        pos_map = {inter: idx for idx, inter in enumerate(corridor_order)}

    df['pos'] = df['Intersection ID'].map(pos_map)

    df = df.sort_values(['MAC Device ID', 'abs_time']).reset_index(drop=True)
    grouped      = df.groupby('MAC Device ID', sort=False)
    df['next_inter'] = grouped['Intersection ID'].shift(-1)
    df['next_time']  = grouped['abs_time'].shift(-1)
    df['next_pos']   = grouped['pos'].shift(-1)

    # Forward-direction pairs only (position index strictly increases)
    valid_pairs = df[
        (df['next_inter'].notna()) &
        (df['pos'] < df['next_pos']) &
        (df['next_time'] > df['abs_time'])
    ].copy()

    valid_pairs['next_inter'] = valid_pairs['next_inter'].astype(int)
    valid_pairs['travel_time_sec'] = (
        (valid_pairs['next_time'] - valid_pairs['abs_time']) * 3600
    )

    # Hard travel-time bounds
    valid_pairs = valid_pairs[
        (valid_pairs['travel_time_sec'] >= 20) &
        (valid_pairs['travel_time_sec'] <= 900)
    ].copy()

    # Non-vehicular speed filter on adjacent pairs only
    valid_pairs['pos_diff'] = valid_pairs['next_pos'] - valid_pairs['pos']
    valid_pairs['implied_speed_kmh'] = (
        segment_length_m / valid_pairs['travel_time_sec'] * 3.6
    )
    before        = len(valid_pairs)
    adjacent_mask = valid_pairs['pos_diff'] == 1
    slow_adj      = adjacent_mask & (valid_pairs['implied_speed_kmh'] < min_speed_kmh)
    valid_pairs   = valid_pairs[~slow_adj].copy()
    print(f"[Step 2b] Non-vehicular filter (adjacent pairs only) removed "
          f"{before - len(valid_pairs)} rows "
          f"(implied speed < {min_speed_kmh} km/h on adjacent segments).")

    # Time-of-day binned IQR outlier removal (per segment)
    bin_hrs   = 15 / 60.0
    keep_mask = pd.Series(True, index=valid_pairs.index)

    for (from_id, to_id), seg_group in valid_pairs.groupby(
            ['Intersection ID', 'next_inter']):
        seg_group = seg_group.copy()
        seg_group['tod_bin'] = make_bin(seg_group['abs_time'] % 24, bin_hrs)

        for _tod_key, bin_group_idx in seg_group.groupby('tod_bin').groups.items():
            bin_grp = seg_group.loc[bin_group_idx, 'travel_time_sec']
            if len(bin_grp) < 4:
                continue
            Q1    = bin_grp.quantile(0.25)
            Q3    = bin_grp.quantile(0.75)
            IQR   = Q3 - Q1
            lower = Q1 - 1.5 * IQR
            upper = Q3 + 1.5 * IQR
            out_mask = (bin_grp < lower) | (bin_grp > upper)
            keep_mask.loc[bin_group_idx[out_mask]] = False

    valid_pairs = valid_pairs[keep_mask].reset_index(drop=True)
    print(f"[Step 2b] Valid pairs after time-binned IQR filter (15-min bins): {len(valid_pairs)}")
    return valid_pairs


# ---------------------------------------------------------------------------
# Step 5 – Plots  (one full set per corridor, saved under corridor's plot_dir)
# ---------------------------------------------------------------------------

def step5_plot(valid_pairs, summary, corridor_ts, accuracy_df,
               ha_profile, ewma_vals, save_dir='.', corridor_label=''):
    """
    Generates Plots A–E for one corridor and saves them under save_dir.

    Parameters
    ----------
    valid_pairs    : filtered pair DataFrame from step2
    summary        : segment summary from step3 (from_inter, to_inter, time_stamp, …)
    corridor_ts    : same as summary (passed separately for Plot C)
    accuracy_df    : accuracy metrics DataFrame from step4
    ha_profile     : HA diurnal profile Series from step4
    ewma_vals      : numpy array of EWMA values aligned to corridor_ts sorted by time_stamp
    save_dir       : output directory for this corridor's plots
    corridor_label : label shown in plot titles, e.g. "Corridor C – Coronation Drive"
    """
    os.makedirs(save_dir, exist_ok=True)
    tag = f"  [{corridor_label}]" if corridor_label else ""

    # ------------------------------------------------------------------ #
    # PLOT A – Detection counts per intersection per day
    # ------------------------------------------------------------------ #
    fig, ax = plt.subplots(figsize=(10, 4))
    counts = (
        valid_pairs.groupby(['Intersection ID', 'Day of Month'])
        ['MAC Device ID'].count()
        .reset_index()
        .rename(columns={'MAC Device ID': 'count'})
    )
    for inter_id, grp in counts.groupby('Intersection ID'):
        ax.plot(grp['Day of Month'], grp['count'], marker='o',
                label=str(int(inter_id)))
    ax.set_title(f'Plot A – Bluetooth Detections per Intersection per Day{tag}')
    ax.set_xlabel('Day of Month')
    ax.set_ylabel('Detection Count')
    ax.legend(title='Intersection', ncol=4, fontsize=7)
    ax.grid(True, alpha=0.3)
    plt.tight_layout()
    plt.savefig(os.path.join(save_dir, 'plotA_detections_per_day.png'), dpi=150)
    plt.close()
    print(f"[Step 5] Saved Plot A  →  {save_dir}/plotA_detections_per_day.png")

    # ------------------------------------------------------------------ #
    # PLOT B – Travel-time time-of-day box plots, one figure per segment
    #
    # X-axis  : 15-min time-of-day slots (HH:MM labels)
    # Y-axis  : travel time (s)
    # One PNG per unique (from_inter → to_inter) pair so each segment
    # gets its own readable chart.
    # ------------------------------------------------------------------ #
    bin_hrs          = 15 / 60.0
    unique_segments  = summary[['from_inter', 'to_inter']].drop_duplicates()

    for _, seg_row in unique_segments.iterrows():
        from_id = int(seg_row['from_inter'])
        to_id   = int(seg_row['to_inter'])

        seg_mask = (
            (valid_pairs['Intersection ID'] == from_id) &
            (valid_pairs['next_inter']       == to_id)
        )
        seg_vp = valid_pairs.loc[seg_mask].copy()
        if len(seg_vp) < 4:
            continue

        # Time-of-day bin (uses abs_time mod 24 so multi-day data collapses to one day)
        seg_vp['tod_bin'] = make_bin(seg_vp['abs_time'] % 24, bin_hrs)

        bins_sorted = sorted(seg_vp['tod_bin'].unique())
        box_data, box_labels = [], []
        for b in bins_sorted:
            vals = seg_vp.loc[seg_vp['tod_bin'] == b, 'travel_time_sec'].dropna().values
            if len(vals) >= 2:
                box_data.append(vals)
                h = int(b)
                m = int(round((b - h) * 60))
                box_labels.append(f"{h:02d}:{m:02d}")

        if not box_data:
            continue

        fig_w = max(8, len(box_data) * 0.5)
        fig, ax = plt.subplots(figsize=(fig_w, 5))
        try:
            ax.boxplot(box_data, tick_labels=box_labels, patch_artist=True,
                       medianprops=dict(color='red', linewidth=1.5))
        except TypeError:
            ax.boxplot(box_data, labels=box_labels, patch_artist=True,
                       medianprops=dict(color='red', linewidth=1.5))

        ax.set_title(
            f'Plot B – Travel Time by Time-of-Day  |  {from_id}→{to_id}{tag}'
        )
        ax.set_xlabel('Time of day (HH:MM, 15-min bins)')
        ax.set_ylabel('Travel Time (s)')
        ax.tick_params(axis='x', rotation=60, labelsize=7)
        ax.grid(True, axis='y', alpha=0.3)
        plt.tight_layout()

        fname = f'plotB_{from_id}_{to_id}_tod_boxplot.png'
        plt.savefig(os.path.join(save_dir, fname), dpi=150)
        plt.close()
        print(f"[Step 5] Saved Plot B  ({from_id}→{to_id})  →  {save_dir}/{fname}")

    # ------------------------------------------------------------------ #
    # PLOT C – Corridor TT time-series with EWMA overlay
    # ------------------------------------------------------------------ #
    df_c = corridor_ts.sort_values('time_stamp').reset_index(drop=True)

    if len(df_c) > 1:
        ts_vals = df_c['time_stamp'].values
        tt_vals = df_c['median_tt_sec'].values

        fig, ax = plt.subplots(figsize=(12, 4))
        ax.plot(ts_vals, tt_vals,
                color='steelblue', alpha=0.6, linewidth=0.8,
                label='Observed median TT')
        ax.plot(ts_vals, ewma_vals,
                color='darkorange', linewidth=1.2, label='EWMA (α=0.3)')
        ax.set_title(f'Plot C – Corridor Travel Time Series + EWMA Overlay{tag}')
        ax.set_xlabel('Time (fractional hours from day 0)')
        ax.set_ylabel('Corridor TT (s)')
        ax.legend()
        ax.grid(True, alpha=0.3)
        plt.tight_layout()
        plt.savefig(os.path.join(save_dir, 'plotC_corridor_timeseries.png'), dpi=150)
        plt.close()
        print(f"[Step 5] Saved Plot C  →  {save_dir}/plotC_corridor_timeseries.png")

    # ------------------------------------------------------------------ #
    # PLOT D – Diurnal profile (HA)
    # ------------------------------------------------------------------ #
    if len(ha_profile) > 1:
        fig, ax = plt.subplots(figsize=(10, 4))
        ax.plot(ha_profile.index.values, ha_profile.values,
                color='green', linewidth=1.5, marker='o', markersize=3)
        ax.set_title(f'Plot D – Historical Average Diurnal Corridor TT Profile{tag}')
        ax.set_xlabel('Time of day (hours)')
        ax.set_ylabel('Predicted Corridor TT (s)')
        ax.set_xticks(range(0, 25, 2))
        ax.grid(True, alpha=0.3)
        plt.tight_layout()
        plt.savefig(os.path.join(save_dir, 'plotD_ha_diurnal_profile.png'), dpi=150)
        plt.close()
        print(f"[Step 5] Saved Plot D  →  {save_dir}/plotD_ha_diurnal_profile.png")

    # ------------------------------------------------------------------ #
    # PLOT E – Prediction accuracy by horizon
    # ------------------------------------------------------------------ #
    if not accuracy_df.empty:
        acc      = accuracy_df.reset_index()
        horizons = sorted(acc['horizon_min'].unique())
        models   = acc['model'].unique()
        x        = np.arange(len(horizons))
        width    = 0.8 / max(len(models), 1)

        metric_map = {
            'MAE':  ('MAE',  'Seconds'),
            'RMSE': ('RMSE', 'Seconds'),
            'MAPE': ('MAPE', 'MAPE (%)'),
        }

        fig, axes = plt.subplots(1, 3, figsize=(14, 5))
        for ax, (col, ylabel) in zip(axes, metric_map.values()):
            for i, model in enumerate(models):
                sub  = acc[acc['model'] == model].set_index('horizon_min')
                vals = [sub.loc[h, col] if h in sub.index else np.nan
                        for h in horizons]
                ax.bar(x + i * width, vals, width, label=model, alpha=0.8)
            ax.set_title(col)
            ax.set_xticks(x + width * (len(models) - 1) / 2)
            ax.set_xticklabels([f"{h} min" for h in horizons])
            ax.set_xlabel('Prediction horizon')
            ax.set_ylabel(ylabel)
            ax.legend()
            ax.grid(True, axis='y', alpha=0.3)

        fig.suptitle(f'Plot E – Prediction Accuracy: HA vs EWMA by Horizon{tag}')
        plt.tight_layout()
        plt.savefig(os.path.join(save_dir, 'plotE_prediction_accuracy.png'), dpi=150)
        plt.close()
        print(f"[Step 5] Saved Plot E  →  {save_dir}/plotE_prediction_accuracy.png")


# ---------------------------------------------------------------------------
# Convenience runner used by filter_v4_2.py
# ---------------------------------------------------------------------------

def run_corridor_steps12(corridor_key, data_dir='data'):
    """
    Discover available detector files, then run Steps 1 and 2 for the
    named corridor key ('C' or 'M').

    The node list is built purely from what files exist on disk whose
    numeric stem falls within the corridor's [id_min, id_max] range.
    No hardcoded node IDs or max_files cap is needed.

    Returns (dataset, valid_pairs, cfg, nodes)
      cfg   – the CORRIDOR_CONFIG entry (augmented with resolved 'nodes')
      nodes – discovered node IDs in travel order
    """
    cfg = CORRIDOR_CONFIG[corridor_key]
    print(f"\n{'='*60}")
    print(f"  {cfg['label']}")
    print(f"{'='*60}")

    # Dynamically discover which detector files exist for this corridor
    file_paths, nodes = discover_corridor_nodes(
        data_dir,
        id_min    = cfg['id_min'],
        id_max    = cfg['id_max'],
        ascending = cfg['ascending'],
    )
    if not file_paths:
        raise FileNotFoundError(
            f"No CSV files found in '{data_dir}' for {cfg['label']} "
            f"(ID range {cfg['id_min']}–{cfg['id_max']})."
        )

    # Attach resolved nodes back into cfg so callers can inspect them
    cfg = {**cfg, 'nodes': nodes}

    dataset     = step1_data_load(file_paths)
    dataset     = time_conversion(dataset)
    valid_pairs = step2_data_filter(dataset, corridor_nodes=nodes)
    return dataset, valid_pairs, cfg, nodes


# ---------------------------------------------------------------------------
# Main  (standalone sanity-check – Steps 1–2 only)
# ---------------------------------------------------------------------------

def main():
    data_dir = 'data'
    for key in CORRIDOR_CONFIG:
        dataset, valid_pairs, cfg, nodes = run_corridor_steps12(key, data_dir=data_dir)
        print(f"\n[{cfg['label']}]  discovered nodes: {nodes}")
        print(f"  valid pairs after Step 2: {len(valid_pairs)}")
        print(valid_pairs[['Intersection ID', 'next_inter',
                            'travel_time_sec', 'abs_time']].head())
    print("\n[main] Steps 3–5 are executed by filter_v4_2.py")


if __name__ == '__main__':
    main()
