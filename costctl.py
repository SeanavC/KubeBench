"""
Author: Seanav chattopadhyay
"""

# Standard library imports
import json
import math
import random
import os
import sys
import yaml



if len(sys.argv) < 2:
    print("Usage: python costctl.py <path_to_yaml_or_json>")
    sys.exit(1)

yaml_path = sys.argv[1]

HOURS_PER_MONTH = 730


# PRICING (London regions)
PRICING = {
    "aws": {
        "vm": {"vcpu": 2, "mem": 8, "ondemand": 0.096, "spot": 0.035},
        "control_plane": 0.10,
        "lb_hourly": 0.022,             
        "nat_hourly": 0.045,
        "nat_per_gb": 0.045,
        "cross_az_per_gb": 0.01,
        "egress_per_gb": 0.09,
        "storage_per_gb": 0.08
    },
    "gcp": {
        "vm": {"vcpu": 2, "mem": 8, "ondemand": 0.085, "spot": 0.030},
        "control_plane": 0.10,
        "lb_hourly": 0.025,
        "nat_hourly": 0.00,
        "nat_per_gb": 0.045,
        "cross_az_per_gb": 0.01,
        "egress_per_gb": 0.08,
        "storage_per_gb": 0.04
    },
    "azure": {
        "vm": {"vcpu": 2, "mem": 8, "ondemand": 0.090, "spot": 0.032},
        "control_plane": 0.00,
        "lb_hourly": 0.020,
        "nat_hourly": 0.045,
        "nat_per_gb": 0.045,
        "cross_az_per_gb": 0.01,
        "egress_per_gb": 0.087,
        "storage_per_gb": 0.05
    }
}

# AUTOSCALING PROFILE
# Simulated hourly load pattern for a typical application, used to drive the autoscaler simulation. This function models lower load during nighttime hours, moderate load during the day, and peak load in the evening, creating a realistic demand curve for cost estimation.
def hourly_load_factor(hour):
    """Simulated daily traffic pattern"""
    if 0 <= hour % 24 < 6:
        return 0.4   # night
    elif 6 <= hour % 24 < 18:
        return 0.7   # daytime
    else:
        return 1.0   # peak evening


MIN_REPLICAS = 1
MAX_REPLICAS = 6

# HELPERS
def parse_cpu(cpu):
    return float(cpu.replace("m", "")) / 1000 if "m" in cpu else float(cpu)


def parse_mem(mem):
    if "Mi" in mem:
        return float(mem.replace("Mi", "")) / 1024
    if "Gi" in mem:
        return float(mem.replace("Gi", ""))
    return float(mem)


# LOAD INVENTORY
with open(yaml_path, "r") as f:
    # json is a valid subset of yaml, so safe_load handles both flawlessly
    parsed_config = yaml.safe_load(f)

base_cpu = 0
base_mem = 0
pod_templates = 0
MIN_REPLICAS = 1
MAX_REPLICAS = 6

if "items" in parsed_config:
    # Path A: It's a KWOK JSON inventory
    for item in parsed_config.get("items", []):
        if item.get("kind") != "Pod":
            continue

        pod_templates += 1
        spec = item.get("spec", {})
        metadata = item.get("metadata", {})
        annotations = metadata.get("annotations", {})

        for c in spec.get("containers", []):
            req = c.get("resources", {}).get("requests", {})
            cpu = req.get("cpu") or annotations.get("kwok.x-k8s.io/usage-cpu", "0")
            mem = req.get("memory") or annotations.get("kwok.x-k8s.io/usage-memory", "0")

            base_cpu += parse_cpu(cpu)
            base_mem += parse_mem(mem)

elif "master" in parsed_config:
    # Path B: It's a KAT metrics JSON (output from a simulation run)
    # Extract cpuRequest and memoryRequest from the first non-master pod entry
    pod_keys = [k for k in parsed_config if k != "master"]
    pod_templates = len(pod_keys)

    if pod_keys:
        sample_pod = parsed_config[pod_keys[0]]

        # cpuRequest / memoryRequest are dicts of {timestamp: value} — take the first value
        cpu_requests = sample_pod.get("cpuRequest", {})
        mem_requests = sample_pod.get("memoryRequest", {})

        cpu_val = next(iter(cpu_requests.values()), "0") if cpu_requests else "0"
        mem_val = next(iter(mem_requests.values()), "0") if mem_requests else "0"

        base_cpu = parse_cpu(str(cpu_val))
        base_mem = parse_mem(str(mem_val))

    # Replica bounds from master numPods history
    num_pods_vals = list(parsed_config["master"].get("numPods", {}).values())
    if num_pods_vals:
        MIN_REPLICAS = int(min(num_pods_vals))
        MAX_REPLICAS = int(max(num_pods_vals))
    else:
        MIN_REPLICAS = 1
        MAX_REPLICAS = 6

else:
    # Path C: It's a KAT YAML Scenario Configuration
    deployment = parsed_config.get("deployment", {})
    autoscaler = parsed_config.get("autoscaler", {})

    base_cpu = parse_cpu(deployment.get("cpuRequest", "0"))
    base_mem = parse_mem(deployment.get("memoryRequest", "0"))
    pod_templates = max(1, len(deployment.get("containers", [])))

    MIN_REPLICAS = int(autoscaler.get("hpaMinReplicas", 1))
    MAX_REPLICAS = int(autoscaler.get("hpaMaxReplicas", 6))

# TELEMETRY OVERRIDE
empirical_avg_replicas = 0.0
try:
    output_dir = os.path.dirname(os.path.abspath(yaml_path))
    metrics_file = None
    for f in os.listdir(output_dir):
        if f.endswith(".json") and "kwok" not in f.lower():
            metrics_file = os.path.join(output_dir, f)
            break
            
    if metrics_file:
        with open(metrics_file, "r") as mf:
            m_data = json.load(mf)
            num_pods_dict = m_data.get("master", {}).get("numPods", {})
            if num_pods_dict:
                times = sorted([float(k) for k in num_pods_dict.keys()])
                if len(times) > 1:
                    total_time = times[-1] - times[0]
                    area = 0.0
                    for i in range(len(times) - 1):
                        dt = times[i+1] - times[i]
                        pods = float(num_pods_dict[str(times[i])])
                        area += dt * pods
                    empirical_avg_replicas = area / total_time
                elif len(times) == 1:
                    empirical_avg_replicas = float(num_pods_dict[str(times[0])])
except Exception as e:
    pass

# BIN PACKING
# Given the total CPU and memory requirements, calculate how many nodes are needed based on the VM configuration. This function uses a simple bin-packing approach, taking the maximum of CPU-based and memory-based node counts to ensure all resource requirements are met.
def nodes_needed(cpu, mem, vm):
    return max(
        math.ceil(cpu / vm["vcpu"]),
        math.ceil(mem / vm["mem"])
    )


# AUTOSCALER SIMULATION
# Simulate the autoscaler behavior over a month, calculating the total compute cost based on the number of nodes needed each hour, which is driven by the load pattern and the scaling rules. The function also estimates networking costs based on simulated traffic patterns, providing a comprehensive cost breakdown for both on-demand and spot pricing scenarios.
def simulate_month(cloud, spot=False):
    cfg = PRICING[cloud]
    vm = cfg["vm"]

    total_compute = 0
    total_nodes_hours = 0

    total_egress_gb = 0
    total_nat_gb = 0
    total_cross_az_gb = 0

    for hour in range(HOURS_PER_MONTH):
        load = hourly_load_factor(hour)

        if empirical_avg_replicas > 0:
            replicas = max(float(MIN_REPLICAS), empirical_avg_replicas)
        else:
            replicas = max(
                MIN_REPLICAS,
                int(MAX_REPLICAS * load)
            )

        cpu = base_cpu * replicas
        mem = base_mem * replicas

        nodes = nodes_needed(cpu, mem, vm)

        price = vm["spot"] if spot else vm["ondemand"]

        total_compute += nodes * price
        total_nodes_hours += nodes

        # traffic simulation
        traffic = replicas * 0.5  # GB per hour per replica
        total_egress_gb += traffic
        total_nat_gb += traffic * 0.6
        total_cross_az_gb += traffic * 0.3

    compute_cost = total_compute
    control_plane = cfg["control_plane"] * HOURS_PER_MONTH

    # networking
    lb_cost = cfg["lb_hourly"] * HOURS_PER_MONTH
    nat_cost = (cfg["nat_hourly"] * HOURS_PER_MONTH) + (total_nat_gb * cfg["nat_per_gb"])
    egress_cost = total_egress_gb * cfg["egress_per_gb"]
    cross_az_cost = total_cross_az_gb * cfg["cross_az_per_gb"]

    # storage (PVC-based assumption)
    pvc_count = max(1, pod_templates // 2)
    storage_cost = pvc_count * 20 * cfg["storage_per_gb"]  # 20GB per PVC

    total = (
        compute_cost
        + control_plane
        + lb_cost
        + nat_cost
        + egress_cost
        + cross_az_cost
        + storage_cost
    )

    return {
        "nodes_hours": total_nodes_hours,
        "compute": compute_cost,
        "control_plane": control_plane,
        "load_balancer": lb_cost,
        "nat": nat_cost,
        "egress": egress_cost,
        "cross_az": cross_az_cost,
        "storage": storage_cost,
        "total": total
    }

# RUN
output_dir = os.path.dirname(os.path.abspath(yaml_path))

costs_dir = os.path.join(output_dir, "costs")
os.makedirs(costs_dir, exist_ok=True)

base_name = os.path.splitext(os.path.basename(yaml_path))[0]
output_file = os.path.join(costs_dir, f"{base_name}_costs.txt")

report_lines = []

for cloud in ["aws", "gcp", "azure"]:
    report_lines.append(f"\n=== {cloud.upper()} ON-DEMAND (Monthly Cost) ===")
    res = simulate_month(cloud, spot=False)
    for k, v in res.items():
        if k == "nodes_hours":
            report_lines.append(f"{k}: {v}")
        else:
            report_lines.append(f"{k}: £{v:.2f}")

    report_lines.append(f"\n=== {cloud.upper()} SPOT (Monthly Cost) ===")
    res = simulate_month(cloud, spot=True)
    for k, v in res.items():
        if k == "nodes_hours":
            report_lines.append(f"{k}: {v}")
        else:
            report_lines.append(f"{k}: £{v:.2f}")

report_text = "\n".join(report_lines)
print(report_text)

with open(output_file, "w") as f:
    f.write(report_text + "\n")

print(f"\nCost report saved to: {output_file}")