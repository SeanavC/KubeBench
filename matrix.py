"""

Author: Seanavchattopadhyay

matrix.py  —  Observability matrix + normalised weighted scoring for KAT simulations.

Usage:
    # Raw metrics for one or more scenarios
    python3 matrix.py <metrics_json> [<metrics_json2> ...]

    # Normalised HPA vs VPA comparison (pass exactly HPA then VPA json)
    python3 matrix.py <hpa.json> <vpa.json>

When two JSONs are supplied the script also prints a normalised weighted-score
table where every metric is scaled to [0, 1] (1 = best) before weights are
applied, making cross-metric and cross-autoscaler comparison valid.

"""
## Standard library imports only, no external dependencies.
import json
import sys
import os
import subprocess


# Weights (must sum to 1.0) 
# Adjust these to match your dissertation's weighting rationale.
METRICS_CONFIG = [
    # (key,              label,              weight, lower_is_better)
    ("cpu_usage_mean",  "CPU Usage",          0.10,  True),
    ("cpu_waste_mean",  "CPU Waste",          0.20,  True),
    ("mem_usage_mean",  "Memory Usage",       0.10,  True),
    ("mem_waste_mean",  "Memory Waste",       0.20,  True),
    ("latency_p95",     "Response Time p95",  0.20,  True),
    ("power_mean",      "Power Consumption",  0.10,  True),
    ("cost",            "Cost (AWS OD/mo £)", 0.10,  True),
]


# Helpers 

## Simple statistics helpers (mean, percentile) and parsers for Kubernetes resource strings.

def mean(vals):
    return sum(vals) / len(vals) if vals else 0.0


def percentile(vals, p):
    if not vals:
        return 0.0
    s = sorted(vals)
    idx = (len(s) - 1) * p / 100
    lo = int(idx)
    hi = min(lo + 1, len(s) - 1)
    return s[lo] + (s[hi] - s[lo]) * (idx - lo)


def parse_m(val):
    v = str(val)
    return float(v.replace("m", "")) if "m" in v else float(v) * 1000


def parse_mi(val):
    v = str(val)
    if "Ki" in v:
        return float(v.replace("Ki", "")) / 1024
    if "Mi" in v:
        return float(v.replace("Mi", ""))
    if "Gi" in v:
        return float(v.replace("Gi", "")) * 1024
    return float(v)


# Core extraction

# Extracts and aggregates metrics from a KAT JSON output file, returning a dict of summary metrics.
def analyse(json_path):
    with open(json_path) as f:
        d = json.load(f)

    pods   = [k for k in d if k != "master"]
    master = d["master"]

    cpu_usage_all, cpu_waste_all = [], []
    mem_usage_all, mem_waste_all = [], []

    for pname in pods:
        pd = d[pname]

        for v in pd.get("cpuUsage", {}).values():
            cpu_usage_all.append(parse_m(v))

        req_map = pd.get("cpuRequest", {})
        use_map = pd.get("cpuUsage", {})
        for ts in use_map:
            if ts in req_map:
                cpu_waste_all.append(max(0.0, parse_m(req_map[ts]) - parse_m(use_map[ts])))

        for v in pd.get("memoryUsage", {}).values():
            mem_usage_all.append(parse_mi(v))

        mreq_map = pd.get("memoryRequest", {})
        muse_map = pd.get("memoryUsage", {})
        for ts in muse_map:
            if ts in mreq_map:
                mem_waste_all.append(max(0.0, parse_mi(mreq_map[ts]) - parse_mi(muse_map[ts])))

    wait_times     = master.get("waitTimes", [])
    response_times = master.get("responseTimes", [])
    latency        = wait_times if wait_times else response_times
    latency_type   = "waitTime" if wait_times else "responseTime"

    power_vals     = list(master.get("powerConsumption", {}).values())
    pod_count_vals = list(master.get("numPods", {}).values())

    return {
        "cpu_usage_mean":  mean(cpu_usage_all),
        "cpu_waste_mean":  mean(cpu_waste_all),
        "mem_usage_mean":  mean(mem_usage_all),
        "mem_waste_mean":  mean(mem_waste_all),
        "latency_mean":    mean(latency),
        "latency_p50":     percentile(latency, 50),
        "latency_p95":     percentile(latency, 95),
        "power_mean":      mean(power_vals),
        "pod_count_mean":  mean(pod_count_vals),
        "pod_count_max":   max(pod_count_vals) if pod_count_vals else 0,
        "n_latency":       len(latency),
        "latency_type":    latency_type,
        "cost":            0.0,   # filled in by run_costctl
    }


# Runs the costctl.py script on the given JSON path and extracts the total cost from its output.
def run_costctl(json_path):
    script = os.path.join(os.path.dirname(os.path.abspath(__file__)), "costctl.py")
    try:
        out = subprocess.check_output(
            [sys.executable, script, json_path],
            stderr=subprocess.DEVNULL
        ).decode()
        for line in out.splitlines():
            if line.strip().startswith("total:"):
                return float(line.strip().replace("total: £", "").strip())
    except Exception:
        pass
    return 0.0


# Print helpers

# Nicely print the raw metrics for a single scenario in a human-readable table format.
def print_raw(name, m):
    cost_str = f"£{m['cost']:.2f}" if m["cost"] else "n/a"
    rows = [
        ("CPU Usage",                        f"{m['cpu_usage_mean']:.2f}",  "m (millicores)"),
        ("CPU Waste",                         f"{m['cpu_waste_mean']:.2f}",  "m (millicores)"),
        ("Memory Usage",                      f"{m['mem_usage_mean']:.2f}",  "MiB"),
        ("Memory Waste",                      f"{m['mem_waste_mean']:.2f}",  "MiB"),
        (f"Latency mean ({m['latency_type']})",f"{m['latency_mean']:.4f}", "s"),
        ("Latency p50",                       f"{m['latency_p50']:.4f}",    "s"),
        ("Latency p95",                       f"{m['latency_p95']:.4f}",    "s"),
        ("Power Consumption",                 f"{m['power_mean']:.2f}",     "W"),
        ("Avg Pod Count",                     f"{m['pod_count_mean']:.2f}", "pods"),
        ("Max Pod Count",                     f"{m['pod_count_max']}",      "pods"),
        ("Cost (AWS on-demand/mo)",           cost_str,                     ""),
    ]
    print(f"\n{'='*62}")
    print(f"  {name}")
    print(f"{'='*62}")
    col_w = max(len(r[0]) for r in rows) + 2
    print(f"  {'Metric':<{col_w}} {'Value':>12}  Unit")
    print(f"  {'-'*col_w} {'':->12}  ----")
    for label, val, unit in rows:
        print(f"  {label:<{col_w}} {val:>12}  {unit}")


# Normalise a metric value to [0,1] where 1.0 = best, based on the observed min and max across scenarios and whether lower is better.
def minmax_normalise(val, lo, hi, lower_is_better):
    """Scale val to [0,1] where 1.0 = best."""
    if hi == lo:
        return 1.0
    norm = (val - lo) / (hi - lo)          # 0 = lo, 1 = hi
    return (1.0 - norm) if lower_is_better else norm


# Print a normalised weighted scoring table for exactly two autoscalers, showing raw values, normalised scores, and weighted scores for each metric, along with a final winner based on total weighted score.
def print_weighted_comparison(names, metrics):
    """
    Print a normalised weighted scoring table for exactly two autoscalers.
    names   : [label_a, label_b]
    metrics : [dict_a, dict_b]
    """
    assert len(names) == len(metrics) == 2

    total_weight = sum(w for _, _, w, _ in METRICS_CONFIG)
    if abs(total_weight - 1.0) > 0.001:
        print(f"  ⚠  Weights sum to {total_weight:.3f} — normalising automatically.")
        METRICS_CONFIG[:] = [(k, l, w/total_weight, lib) for k, l, w, lib in METRICS_CONFIG]

    print(f"\n{'='*80}")
    print("  NORMALISED WEIGHTED SCORING  (1.0 = best per metric)")
    print(f"{'='*80}")

    col_m  = 24
    col_rv = 12
    col_nv = 8
    col_ws = 9

    hdr = (f"  {'Metric':<{col_m}} {'Wt':>4}  "
           f"{'Raw '+names[0]:>{col_rv}}  {'Raw '+names[1]:>{col_rv}}  "
           f"{'Norm '+names[0]:>{col_nv}}  {'Norm '+names[1]:>{col_nv}}  "
           f"{'Wtd '+names[0]:>{col_ws}}  {'Wtd '+names[1]:>{col_ws}}")
    print(hdr)
    print("  " + "-" * (len(hdr) - 2))

    wtd_totals = [0.0, 0.0]

    for key, label, weight, lower_is_better in METRICS_CONFIG:
        vals = [m.get(key, 0.0) for m in metrics]
        lo, hi = min(vals), max(vals)

        norms = [minmax_normalise(v, lo, hi, lower_is_better) for v in vals]
        wtds  = [n * weight for n in norms]

        for i in range(2):
            wtd_totals[i] += wtds[i]

        direction = "↓ better" if lower_is_better else "↑ better"
        raw_strs  = [f"{v:>{col_rv}.3f}" for v in vals]
        norm_strs = [f"{n:>{col_nv}.3f}" for n in norms]
        wtd_strs  = [f"{w:>{col_ws}.4f}" for w in wtds]

        print(f"  {label:<{col_m}} {weight:>4.2f}  "
              f"{raw_strs[0]}  {raw_strs[1]}  "
              f"{norm_strs[0]}  {norm_strs[1]}  "
              f"{wtd_strs[0]}  {wtd_strs[1]}  {direction}")

    print("  " + "-" * (len(hdr) - 2))
    print(f"  {'WEIGHTED TOTAL':<{col_m}} {'':>4}  "
          f"{'':>{col_rv}}  {'':>{col_rv}}  "
          f"{'':>{col_nv}}  {'':>{col_nv}}  "
          f"{wtd_totals[0]:>{col_ws}.4f}  {wtd_totals[1]:>{col_ws}.4f}")

    winner_idx = wtd_totals.index(max(wtd_totals))
    winner     = names[winner_idx]
    margin     = abs(wtd_totals[0] - wtd_totals[1])
    print(f"\n  ✅ Winner: {winner}  (margin {margin:.4f})\n")


# Main 

if len(sys.argv) < 2:
    print("Usage: python3 matrix.py <hpa.json> [<vpa.json>]")
    sys.exit(1)

all_metrics = []
all_names   = []

for path in sys.argv[1:]:
    name = os.path.basename(path).replace(".json", "")
    m    = analyse(path)
    m["cost"] = run_costctl(path)
    print_raw(name, m)
    all_metrics.append(m)
    all_names.append(name)

# Normalised comparison (only when two files supplied) 
if len(all_metrics) == 2:
    # Use short labels HPA / VPA if detectable
    labels = []
    for n in all_names:
        if "hpa" in n.lower():
            labels.append("HPA")
        elif "vpa" in n.lower():
            labels.append("VPA")
        else:
            labels.append(n[:6])
    print_weighted_comparison(labels, all_metrics)
