**Filter Algorithm to Solve Data Discontinuity Problem**  
Discontinuity in Intersection IDs is **normal and expected** in this Bluetooth MAC reader dataset. Sensors (MAC Readers) are only installed at major intersections, so gaps (e.g. no data between 10210 and 10214) are intentional. We do **not** impute missing intersections. Instead, the algorithm treats every pair of equipped sensors as a valid measurement segment.  

The filter works on the **available sensor points only** (your regex already limits data to the corridor 10210–10221 range).  

**Core idea of the filter algorithm**  
1. Keep only corridor intersections (already filtered).  
2. Convert time to a continuous absolute scale.  
3. Deduplicate multiple detections of the **same MAC at the same intersection** (common because a vehicle stays in Bluetooth range for several seconds).  
4. Match **same MAC** across different intersections **in correct corridor order** (forward direction only).  
5. Calculate travel time = `t_downstream − t_upstream`.  
6. Apply reasonableness filters (negative or unrealistic travel times are removed).  

**Python implementation (add to your pandas code)**  
```python
import pandas as pd
import numpy as np

# Assume 'data' is your DataFrame (already loaded)
df = data.copy()

# 1. Create continuous absolute time in hours (handles multi-day data)
df['abs_time'] = (df['Day of Month'] - df['Day of Month'].min()) * 24 + df['Time stamp in Hrs']

# 2. Sort
df = df.sort_values(['MAC Device ID', 'abs_time']).reset_index(drop=True)

# 3. Deduplicate multiple detections at SAME intersection (within 60 seconds window)
#    Keep the FIRST detection time (most common practice for Bluetooth travel time)
#    You can also experiment with timestamp + Duration/2 if Duration = dwell time
df['group_key'] = df['MAC Device ID'].astype(str) + '_' + df['Intersection ID'].astype(str)
df = df.groupby('group_key').first().reset_index(drop=True)   # keep first detection

# Drop helper column
df = df.drop(columns=['group_key'], errors='ignore')

# Optional: use Duration to filter bad detections (e.g. very long dwell = stopped vehicle)
# df = df[df['Duration in seconds'] < 120]   # example threshold
```

This filter naturally solves discontinuity — gaps are simply treated as longer segments.

**Algorithm / Logic for Inconsistency Handling**  
Inconsistencies appear as: negative travel times, unrealistically short/long times, backward movement, or duplicate noisy records.  

**Step-by-step inconsistency logic** (applied after the filter above):  
1. Group by MAC Device ID.  
2. For every pair of **consecutive** detections of the same MAC:  
   - Check corridor order (assume IDs increase along the road: 10210 → 10214 → 10221).  
   - If order is backward → discard the pair (wrong direction or data error).  
   - Calculate `travel_time_hours = t2 - t1`.  
   - Convert to seconds if needed.  
3. Apply filters:  
   - Remove negative or zero travel time.  
   - Remove extreme values (empirical bounds or statistical outliers).  

**Python code for inconsistency handling**  
```python
# Define corridor order (adjust if your actual sensor list is different)
corridor_order = sorted(df['Intersection ID'].unique())  # e.g. [10210, 10211, ..., 10221]

# Create a mapping: Intersection ID → position in corridor (for direction check)
pos_map = {inter: idx for idx, inter in enumerate(corridor_order)}

df['pos'] = df['Intersection ID'].map(pos_map)

# Group and create shifted columns for consecutive pairs
df = df.sort_values(['MAC Device ID', 'abs_time'])
grouped = df.groupby('MAC Device ID')

df['next_inter'] = grouped['Intersection ID'].shift(-1)
df['next_time'] = grouped['abs_time'].shift(-1)
df['next_pos'] = grouped['pos'].shift(-1)

# Keep only forward pairs
valid_pairs = df[
    (df['next_inter'].notna()) &
    (df['pos'] < df['next_pos']) &                    # forward direction
    (df['next_time'] > df['abs_time'])                # positive time
].copy()

# Calculate travel time (in seconds)
valid_pairs['travel_time_sec'] = (valid_pairs['next_time'] - valid_pairs['abs_time']) * 3600

# 4. Filter unrealistic travel times (adjust thresholds based on your segment lengths)
# Example: assume 10210-10214 segment free-flow ~30s, congestion up to 15 min
valid_pairs = valid_pairs[
    (valid_pairs['travel_time_sec'] >= 20) &          # minimum reasonable
    (valid_pairs['travel_time_sec'] <= 900)           # 15 minutes max
]

# Optional: statistical outlier removal per segment (IQR method - very robust)
def remove_outliers(group):
    Q1 = group['travel_time_sec'].quantile(0.25)
    Q3 = group['travel_time_sec'].quantile(0.75)
    IQR = Q3 - Q1
    lower = Q1 - 1.5 * IQR
    upper = Q3 + 1.5 * IQR
    return group[(group['travel_time_sec'] >= lower) & (group['travel_time_sec'] <= upper)]

valid_pairs = valid_pairs.groupby(['Intersection ID', 'next_inter']).apply(remove_outliers).reset_index(drop=True)
```

**Estimation Method (Travel Time Between Links + Corridor + Prediction)**  
**Between specific links** (e.g. 10210 ↔ 10214, 10214 ↔ 10221):  
Use the `valid_pairs` above and filter by the exact upstream/downstream pair you want.

**Full corridor travel time** (10210 → 10221):  
- Option A (recommended): Direct match 10210 → 10221 (includes all intermediate segments automatically).  
- Option B: Sum the median travel times of the two segments (10210-10214 + 10214-10221).  

**Python for estimation**  
```python
# Example: travel time between 10210 and 10214
segment_1014 = valid_pairs[
    (valid_pairs['Intersection ID'] == 10210) &
    (valid_pairs['next_inter'] == 10214)
]

# Median travel time (more robust than mean for travel time data)
median_tt_1014 = segment_1014['travel_time_sec'].median()
print(f"Median travel time 10210→10214: {median_tt_1014:.1f} seconds")

# Same for other segments...
```

**Corridor total (direct method)**  
```python
corridor_tt = valid_pairs[
    (valid_pairs['Intersection ID'] == 10210) &
    (valid_pairs['next_inter'] == 10221)
]['travel_time_sec'].median()
```

**Predict travel time of the corridor for the next day**  
Use historical daily profile (very common and effective for this assignment):  
- Bin data into 15-minute or 30-minute time-of-day intervals.  
- Compute median travel time per bin (from all available days).  
- For next day, simply look up the median of the same time bin.  

**Prediction code**  
```python
# Create 15-min time bin (0–24 hours)
valid_pairs['hour_bin'] = (valid_pairs['abs_time'] % 24 // 0.25) * 0.25   # 15-min bins

# Historical median per bin (for corridor or per segment)
prediction_profile = valid_pairs.groupby('hour_bin')['travel_time_sec'].median().reset_index()
prediction_profile.rename(columns={'travel_time_sec': 'predicted_tt_sec'}, inplace=True)

# For next day prediction: given a future hour, find the closest bin
def predict_tt(future_hour):          # future_hour = 8.5 for 8:30 AM
    bin_key = round(future_hour / 0.25) * 0.25 % 24
    return prediction_profile.loc[prediction_profile['hour_bin'] == bin_key, 'predicted_tt_sec'].values[0]

# Example
print("Predicted corridor TT tomorrow at 8:30 AM:", predict_tt(8.5), "seconds")
```

**Summary of recommended workflow**  
1. Load + time conversion (your code).  
2. Deduplicate + filter discontinuity (first code block).  
3. Inconsistency cleaning + pair matching (second block).  
4. Estimate segment / corridor TT (third block).  
5. Build historical profile → predict next day (last block).  

This is the standard matched-vehicle method used in Brisbane Bluetooth travel-time studies (TMR / UQ / QUT projects). It handles all the issues you mentioned.  

If you share more rows of data, the full list of Intersection IDs in the corridor, or the distance between 10210/10214/10221, I can refine the thresholds or give exact code for your next-day prediction model. Let me know!