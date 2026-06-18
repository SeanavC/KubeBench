"""
Author: Seanav chattopadhyay
Based on KAT framework by Alex Dickers (2025)
"""
## importing necessary libraries and modules
import os
import sys
import yaml
import time
import threading
import json
import random
import subprocess
from typing import Union

try:
    import jsonschema
except ImportError:
    jsonschema = None

# Matplotlib imported lazily so "breakdown" and other non-plot paths work without it
_plt = None

## get_plt() function definition to import matplotlib.pyplot only when needed.
def _get_plt():
    global _plt
    if _plt is None:
        import matplotlib

        matplotlib.use("agg")
        import matplotlib.pyplot as plt

        _plt = plt
    return _plt


LOG = "\033[94m"
STARTUP = "\033[95m"
END = "\033[0m"

## Logging function definition
def log(msg: str):
    print(f"{LOG}{msg}{END}")

## Startup logging function definition
def log_startup(msg: str):
    print(f"{STARTUP}{msg}{END}")


HPA_TYPE_MAP = {
    "cpu": {"type": "Utilization", "average": "averageUtilization"},
    "memory": {"type": "AverageValue", "average": "averageValue"},
}

HPA_RESOURCE_BASE = r"""
  - type: Resource
    resource:
      name: %Rtype%
      target:
        type: %type%
        %average%: %value%

"""

LINE_COLOURS = [
    "#1f77b4",
    "#ff7f0e",
    "#2ca02c",
    "#d62728",
    "#9467bd",
    "#8c564b",
    "#e377c2",
    "#7f7f7f",
    "#bcbd22",
    "#17becf",
]

# Function definition to run OS commands and return the output
def os_cmd(cmd: str) -> str:
    """
    Run a command in the OS and return the output
    """
    return os.popen(cmd).read()

# Function definition to run OS commands in the background using threading
def os_cmd_background(cmd: str):
    """
    Run a command in the background
    """
    threading.Thread(target=os_cmd, kwargs={"cmd": cmd}).start()

# Function definition to convert memory quantity strings to Mi
def k_to_mi(v: str) -> str:
    """
    Converts memory quantity strings to Mi.
    Supports Ki/k, Mi, and Gi suffixes.
    """
    raw = str(v).strip()
    lower = raw.lower()

    if lower.endswith("mi"):
        return f"{int(float(raw[:-2]))}Mi"
    if lower.endswith("gi"):
        return f"{int(float(raw[:-2]) * 1024)}Mi"
    if lower.endswith("ki"):
        return f"{int(float(raw[:-2]) / 1000)}Mi"
    if lower.endswith("k"):
        return f"{int(float(raw[:-1]) / 1000)}Mi"
    # Fallback for bare numeric strings.
    return f"{int(float(raw))}Mi"

# Custom exception classes for specific error handling
class PodDataError(Exception):
    """
    Raised when pod data couldn't be decoded from JSON
    """

    def __init__(self, *args):
        super().__init__(*args)


class BadPlotsError(Exception):
    """
    Raised when the number of plots given for the X axis
    do not match the number of plots given for the Y axis
    """

    def __init__(self, *args):
        super().__init__(*args)

# CustomMetricsCollector class definition to collect and manage metrics for the KAT scenarios
class CustomMetricsCollector:
    def __init__(self, config: dict, output_dir: str = ""):
        self.should_collect_personal_metrics = True
        self.data = {
            "master": {
                "times": [],
                "numPods": {},
                "podLifecycleEvents": [],  # Timed automaton events
                "responseTimes": [],       # Full end-to-end latency minus fixed workProcessTime (seconds)
                "waitTimes": [],           # Time waiting for a pod to accept the request (seconds)
                "powerConsumption": {},    # {t: total_cluster_watts}
            }
        }
        self.config = config
        self.output_dir = output_dir  # directory of the calling YAML; "" → CWD
        self.graph_manager = GraphManager(config, output_dir=output_dir)
        self.response_time_lock = threading.Lock()

        # NEW: Track pod states for lifecycle detection
        self.pod_states = (
            {}
        )  # {pod_name: {"phase": str, "first_seen": float, "last_seen": float}}
        # Track per-name restart instances so reused pod names become separate series.
        self.pod_instance_counts = {}  # {pod_name: int}


    # Method to collect personal metrics by polling the Kubernetes API for pod data and processing it
    def collect_personal_metrics(self):
        start = time.time()
        while self.should_collect_personal_metrics:
            pods = json.loads(os_cmd("kwokctl kubectl get pods -o json -n testbed"))
            self.process_pod_data(pods, start)
            time.sleep(1)
        time.sleep(2)
        log("Collect personal metrics OFF, dumping raw data")
        # log(json.dumps(data, indent=4))
        json_fname = f"{self.config['title']} ({self.config['autoscalerType']}).json"
        json_path = os.path.join(self.output_dir, json_fname) if self.output_dir else json_fname
        with open(json_path, "w") as f:
            json.dump(self.data, f, indent=4)

    # Method to process the pod data collected from the Kubernetes API and update the internal state and metrics accordingly
    def process_pod_data(self, pods: dict[list[dict]], start: int):
        t = time.time() - start  # Absolute time since situation start
        self.data["master"]["times"].append(t)
        self.data["master"]["numPods"][t] = len(pods["items"])

        # Track current pods to detect deletions (by live kubernetes pod name)
        current_pods = set()

        for pod in pods["items"]:
            name = pod["metadata"]["name"]
            current_pods.add(name)
            phase = pod["status"].get("phase", "Unknown")
            data_key = name

            # Initialize pod data structure if new live pod OR if pod name has reappeared
            # after deletion (same name, new instance).
            if name not in self.pod_states:
                if name not in self.data:
                    self.pod_instance_counts[name] = 1
                    data_key = name
                else:
                    next_instance = self.pod_instance_counts.get(name, 1) + 1
                    self.pod_instance_counts[name] = next_instance
                    data_key = f"{name}#{next_instance}"

                self.data[data_key] = {
                    "cpuUsage": {},
                    "cpuRequest": {},
                    "cpuLimit": {},
                    "memoryUsage": {},
                    "memoryRequest": {},
                    "memoryLimit": {},
                    "lifecycle": {
                        "createdAt": t,  # Relative to situation start
                        "events": [],  # Timed automaton state transitions
                    },
                }
                # Log pod creation
                log(f"[POD LIFECYCLE] Pod '{data_key}' CREATED at t={t:.2f}s (absolute)")
                self._record_lifecycle_event(data_key, "CREATED", t, phase)
            else:
                data_key = self.pod_states[name]["data_key"]

            # Detect phase changes (timed automaton state transitions)
            if name in self.pod_states:
                old_phase = self.pod_states[name]["phase"]
                if old_phase != phase:
                    pod_relative_time = t - self.data[data_key]["lifecycle"]["createdAt"]
                    log(
                        f"[POD LIFECYCLE] Pod '{data_key}' transitioned {old_phase} → {phase} "
                        f"at t={t:.2f}s (absolute), t_pod={pod_relative_time:.2f}s (relative)"
                    )
                    self._record_lifecycle_event(
                        data_key, f"{old_phase}_TO_{phase}", t, phase, pod_relative_time
                    )

                    # Special logging for failure states
                    if phase == "Failed":
                        log(f"  ⚠️  FAILURE DETECTED: Pod '{data_key}' entered Failed state")
                    elif phase == "Running" and old_phase in ["Pending", "Failed"]:
                        log(f"  ✓  RECOVERY: Pod '{data_key}' is now Running")

            # Update pod state tracking
            if name not in self.pod_states:
                self.pod_states[name] = {
                    "phase": phase,
                    "first_seen": t,
                    "last_seen": t,
                    "data_key": data_key,
                }
            else:
                self.pod_states[name]["phase"] = phase
                self.pod_states[name]["last_seen"] = t

            # Record metrics
            self.data[data_key]["cpuUsage"][t] = pod["metadata"]["annotations"][
                "kwok.x-k8s.io/usage-cpu"
            ]
            self.data[data_key]["cpuRequest"][t] = pod["spec"]["containers"][0][
                "resources"
            ]["requests"]["cpu"]
            self.data[data_key]["cpuLimit"][t] = pod["spec"]["containers"][0]["resources"][
                "limits"
            ]["cpu"]
            self.data[data_key]["memoryUsage"][t] = pod["metadata"]["annotations"][
                "kwok.x-k8s.io/usage-memory"
            ]
            self.data[data_key]["memoryRequest"][t] = k_to_mi(
                pod["spec"]["containers"][0]["resources"]["requests"]["memory"]
            )
            self.data[data_key]["memoryLimit"][t] = k_to_mi(
                pod["spec"]["containers"][0]["resources"]["limits"]["memory"]
            )

        # Detect deleted pods
        deleted_pods = set(self.pod_states.keys()) - current_pods
        for pod_name in deleted_pods:
            data_key = self.pod_states[pod_name]["data_key"]
            if data_key in self.data:
                pod_relative_time = t - self.data[data_key]["lifecycle"]["createdAt"]
                log(
                    f"[POD LIFECYCLE] Pod '{data_key}' DELETED at t={t:.2f}s (absolute), "
                    f"t_pod={pod_relative_time:.2f}s (relative), lifetime={pod_relative_time:.2f}s"
                )
                self._record_lifecycle_event(
                    data_key, "DELETED", t, "Deleted", pod_relative_time
                )
            del self.pod_states[pod_name]

        #Power consumption estimate 
        # Linear model: W = idlePowerW + utilisation × (maxPowerW - idlePowerW)
        # Utilisation = cpuUsage_m / cpuLimitM  (clamped to [0, 1])
        power_cfg  = self.config.get("metrics", {}).get("powerModel", {})
        idle_w     = float(power_cfg.get("idlePowerW", 5.0))
        max_w      = float(power_cfg.get("maxPowerW", 25.0))
        cpu_lim_m  = float(power_cfg.get("cpuLimitM", 100.0))
        total_power = 0.0
        for pod_name_pw, pod_data_pw in self.data.items():
            if pod_name_pw == "master":
                continue
            cpu_usage = pod_data_pw.get("cpuUsage", {})
            if t in cpu_usage:
                cpu_m       = float(cpu_usage[t].replace("m", ""))
                utilisation = min(cpu_m / cpu_lim_m, 1.0)
                total_power += idle_w + utilisation * (max_w - idle_w)
        self.data["master"]["powerConsumption"][t] = total_power

    # Method to record response time samples in a thread-safe manner
    def record_response_time(self, rt_s: float, wait_s: float) -> None:
        """
        Thread-safe append of response time samples (seconds).
        rt_s    — full end-to-end time minus the fixed workProcessTime constant.
        wait_s  — time the request spent waiting for a pod to accept it (the
                  meaningful HPA-vs-VPA differentiator: captures scale-out lag
                  for HPA and eviction downtime for VPA).
        Called by KAT.patch_pod once per completed work request.
        """
        with self.response_time_lock:
            self.data["master"]["responseTimes"].append(rt_s)
            self.data["master"]["waitTimes"].append(wait_s)

    # Method to record lifecycle events for pod lifecycle tracking
    def _record_lifecycle_event(
        self,
        pod_name: str,
        event_type: str,
        absolute_time: float,
        phase: str,
        relative_time: float = 0.0,
    ):
        """
        Records a timed automaton event for pod lifecycle tracking.

        Args:
            pod_name: Name of the pod
            event_type: Type of event (CREATED, PENDING_TO_RUNNING, RUNNING_TO_FAILED, DELETED, etc.)
            absolute_time: Time since situation start (seconds)
            phase: Current pod phase
            relative_time: Time since pod creation (seconds)
        """
        event = {
            "event": event_type,
            "absoluteTime": absolute_time,
            "relativeTime": relative_time,
            "phase": phase,
            "timestamp": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime()),
        }

        if pod_name in self.data:
            self.data[pod_name]["lifecycle"]["events"].append(event)

        # Also record in master timeline
        self.data["master"]["podLifecycleEvents"].append({"podName": pod_name, **event})

    # Method to create graphs for CPU usage/waste, Memory usage/waste, and pod counts based on the collected metrics
    def create_graphs(self):
        """
        Create graphs for CPU usage/waste, Memory usage/waste, and pod counts.
        """
        scenario_name = self.config.get(
            "scenario_name", self.config.get("title", "Scenario")
        )

        # 1. CPU Usage (per-pod lines)
        cpu_plots = self.graph_manager.format_plots_general("CPU", "m", self.data)
        self.graph_manager.create_graph(
            self.data["master"]["times"],
            cpu_plots,
            f"{scenario_name} - CPU Usage",
            self.graph_manager._out(f"{scenario_name}_CPU_Usage.png"),
            "m",
            ylabel="CPU Usage (m)",
        )

        # 2. CPU Waste
        cpu_waste = self.graph_manager.format_plots_waste("CPU", "m", self.data)
        self.graph_manager.create_graph(
            self.data["master"]["times"],
            cpu_waste,
            f"{scenario_name} - CPU Waste",
            self.graph_manager._out(f"{scenario_name}_CPU_Waste.png"),
            "m",
            ylabel="CPU Waste (m)",
        )

        # 3. Memory Usage (per-pod lines)
        memory_plots = self.graph_manager.format_plots_general(
            "Memory", "Mi", self.data
        )
        self.graph_manager.create_graph(
            self.data["master"]["times"],
            memory_plots,
            f"{scenario_name} - Memory Usage",
            self.graph_manager._out(f"{scenario_name}_Memory_Usage.png"),
            "Mi",
            ylabel="Memory Usage (Mi)",
        )

        # 4. Memory Waste
        memory_waste = self.graph_manager.format_plots_waste("Memory", "Mi", self.data)
        self.graph_manager.create_graph(
            self.data["master"]["times"],
            memory_waste,
            f"{scenario_name} - Memory Waste",
            self.graph_manager._out(f"{scenario_name}_Memory_Waste.png"),
            "Mi",
            ylabel="Memory Waste (Mi)",
        )

        # 5. Working Pods (Matplotlib Direct Plot)
        plt = _get_plt()
        plt.figure(figsize=(10, 5))

        # Convert keys to floats/ints for proper X-axis scaling
        x_vals = [float(t) for t in self.data["master"]["numPods"].keys()]
        y_vals = list(self.data["master"]["numPods"].values())

        plt.step(
            x_vals, y_vals, where="post", color=LINE_COLOURS[0], label="Active Pods"
        )
        plt.xlabel("Time since start (s)")
        plt.ylabel("Pods")
        plt.title(f"{scenario_name} - Number of Working Pods")
        plt.grid(True, linestyle="--", alpha=0.6)
        plt.legend(bbox_to_anchor=(1.05, 1), loc="upper left")
        plt.savefig(self.graph_manager._out(f"{scenario_name}_Working_Pods.png"), bbox_inches="tight")
        plt.close()

        # 6. Pod Lifecycle Timeline — always attempt; the method exits early
        #    gracefully if no lifecycle events were recorded.
        self._create_lifecycle_timeline_graph(scenario_name)

        # 7. Response Time Distribution
        self._create_response_time_graph(scenario_name)

        # 8. Power Consumption Time-Series
        self._create_power_consumption_graph(scenario_name)

        log("All graphs generated successfully.")

    # Method to create a timeline graph showing pod lifecycle events with colour-coded phase segments and event markers
    def _create_lifecycle_timeline_graph(self, scenario_name: str):
        """
        Creates a timeline graph showing pod lifecycle events.

        Each pod gets a horizontal bar with colour-coded phase segments:
          - Orange  = Pending  (always shown: synthetic window if poller missed it)
          - Green   = Running
          - Red     = Failed / Terminating (synthetic window before each deletion)

        For pod-delete injection scenarios, stage-fast.yaml and force-deletion mean
        the 1s poller never captures Pending or Failed states directly.  We reconstruct
        them faithfully using config fields `pendingDurationS` and `failureDurationS`.
        """
        if not self.data["master"].get("podLifecycleEvents"):
            log("No lifecycle events to plot, skipping lifecycle timeline graph")
            return

        plt = _get_plt()
        fig, ax = plt.subplots(figsize=(14, 8))

        # Collect unique pod names
        pod_names = [
            k for k in self.data
            if k != "master" and "lifecycle" in self.data[k]
        ]

        if not pod_names:
            log("No pods with lifecycle data, skipping lifecycle timeline graph")
            return

        pod_names.sort(key=lambda p: self.data[p]["lifecycle"]["createdAt"])
        pod_y_positions = {name: i for i, name in enumerate(reversed(pod_names))}

        # Phase colour map
        phase_colors = {
            "Pending":   "#FFA500",  # Orange
            "Running":   "#00AA00",  # Green
            "Failed":    "#CC2222",  # Red
            "Succeeded": "#0000FF",  # Blue
            "Unknown":   "#888888",  # Gray
        }

        # Read synthetic durations from config (display-only — not measured)
        fi_cfg = self.config.get("failureInjection", {})
        pending_dur  = float(fi_cfg.get("pendingDurationS", 2))
        failed_dur   = float(fi_cfg.get("failureDurationS", 3))
        failure_type = fi_cfg.get("failureType", "")

        # Track which phases are actually drawn so the legend stays accurate
        phases_drawn: set = set()
        has_failed_marker  = False
        has_deleted_marker = False

        for pod_name in pod_names:
            y_pos   = pod_y_positions[pod_name]
            lifecycle = self.data[pod_name]["lifecycle"]
            events    = lifecycle["events"]
            if not events:
                continue

            created_time = lifecycle["createdAt"]

            # Build a timeline of (start, end, phase) segments
            # Start with what the poller recorded, then prepend/inject
            # synthetic Pending and Failed windows where the poller was too slow.

            # 1. Find the end of this pod's life
            deleted_event = next((e for e in events if e["event"] == "DELETED"), None)
            deleted_time  = (
                deleted_event["absoluteTime"] if deleted_event
                else max(self.data["master"]["times"])
            )

            # 2. Check whether a real PENDING→RUNNING transition was recorded
            has_real_pending = any("PENDING" in e["event"] for e in events)

            # 3. Determine the phase seen at creation
            created_event = next((e for e in events if e["event"] == "CREATED"), None)
            first_phase   = created_event["phase"] if created_event else "Running"

            # Build segment list 
            segments = []  # list of (t_start, t_end, phase: str)
            current_phase = first_phase

            # (a) Synthetic Pending window — drawn FORWARD from CREATED for
            #     pendingDurationS. The pod was created, spent ~pendingDurationS
            #     in Pending, then transitioned to Running. stage-fast.yaml makes
            #     this too fast for the 1s poller to catch, so we synthesise it.
            if first_phase == "Running" and not has_real_pending:
                pend_start = created_time
                pend_end   = created_time + pending_dur
                segments.append((pend_start, pend_end, "Pending"))
                phases_drawn.add("Pending")
                # Running starts after the synthetic Pending window
                phase_start = pend_end
            else:
                phase_start = created_time

            # (b) Walk real transition events recorded by the poller
            for event in events:
                etype = event["event"]
                etime = event["absoluteTime"]
                ephase = event.get("phase", "Unknown")

                if "_TO_" in etype:
                    segments.append((phase_start, etime, current_phase))
                    phases_drawn.add(current_phase)
                    phase_start   = etime
                    current_phase = ephase

            # (c) Synthetic Failed/Terminating window — drawn BACKWARD from DELETED
            #     for failureDurationS. Represents the Terminating→deleted transient
            #     that force-delete makes invisible to the poller.
            if deleted_event is not None and failure_type in ("pod-delete", "container-crash", "pod-failed"):
                fail_end   = deleted_time
                fail_start = max(phase_start, fail_end - failed_dur)
                if fail_start > phase_start:
                    segments.append((phase_start, fail_start, current_phase))
                    phases_drawn.add(current_phase)
                    segments.append((fail_start, fail_end, "Failed"))
                    phases_drawn.add("Failed")
                else:
                    segments.append((phase_start, fail_end, "Failed"))
                    phases_drawn.add("Failed")
            else:
                segments.append((phase_start, deleted_time, current_phase))
                phases_drawn.add(current_phase)

            # ── Draw segments ─────────────────────────────────────────────
            for seg_start, seg_end, seg_phase in segments:
                if seg_end <= seg_start:
                    continue
                ax.plot(
                    [seg_start, seg_end],
                    [y_pos, y_pos],
                    color=phase_colors.get(seg_phase, "#888888"),
                    linewidth=4,
                    alpha=0.85,
                    solid_capstyle="butt",
                )

            # Draw event markers 
            for event in events:
                etype  = event["event"]
                etime  = event["absoluteTime"]
                ephase = event.get("phase", "Unknown")

                if etype == "CREATED":
                    ax.scatter([etime], [y_pos], marker="o", color="green",
                               s=90, zorder=10, edgecolors="black", linewidths=1.2)
                elif etype == "DELETED":
                    ax.scatter([etime], [y_pos], marker="x", color="black",
                               s=110, zorder=10, linewidths=2.5)
                    has_deleted_marker = True
                elif "FAILED" in etype:
                    ax.scatter([etime], [y_pos], marker="v", color="#CC2222",
                               s=110, zorder=10, edgecolors="black", linewidths=1.5)
                    has_failed_marker = True
                elif "_TO_" in etype:
                    marker = "^" if "RUNNING" in etype.split("_TO_")[1] else "v"
                    ax.scatter([etime], [y_pos], marker=marker,
                               color=phase_colors.get(ephase, "#888888"),
                               s=70, zorder=9, alpha=0.85)

        # Axis formatting
        ax.set_yticks(range(len(pod_names)))
        short_names = [
            n[-12:] if len(n) > 12 else n for n in reversed(pod_names)
        ]
        ax.set_yticklabels(short_names, fontsize=8)
        ax.set_xlabel("Time since start (s)", fontsize=12)
        ax.set_ylabel("Pods", fontsize=12)
        ax.set_title(
            f"{scenario_name} - Pod Lifecycle Timeline",
            fontsize=14, fontweight="bold",
        )
        ax.grid(True, axis="x", linestyle="--", alpha=0.3)

        # Legend — only include items that were actually drawn
        from matplotlib.patches import Patch
        from matplotlib.lines import Line2D

        legend_elements = [
            Line2D([0], [0], color="green", marker="o", linestyle="None",
                   markersize=9, label="Created", markeredgecolor="black"),
        ]
        if has_failed_marker:
            legend_elements.append(
                Line2D([0], [0], color="#CC2222", marker="v", linestyle="None",
                       markersize=9, label="Failed event", markeredgecolor="black")
            )
        if has_deleted_marker:
            legend_elements.append(
                Line2D([0], [0], color="black", marker="x", linestyle="None",
                       markersize=9, label="Deleted")
            )
        if "Running" in phases_drawn:
            legend_elements.append(Patch(facecolor="#00AA00", label="Running Phase"))
        if "Pending" in phases_drawn:
            legend_elements.append(
                Patch(facecolor="#FFA500",
                      label=f"Pending Phase (~{pending_dur:.0f}s, synthesised)")
            )
        if "Failed" in phases_drawn:
            legend_elements.append(
                Patch(facecolor="#CC2222",
                      label=f"Failed/Terminating Phase (~{failed_dur:.0f}s, synthesised)")
            )

        ax.legend(handles=legend_elements, loc="upper right", fontsize=9,
                  framealpha=0.9)

        plt.tight_layout()
        _lc_path = self.graph_manager._out(f"{scenario_name}_Pod_Lifecycle_Timeline.png")
        plt.savefig(_lc_path, dpi=150, bbox_inches="tight")
        plt.close()
        log(f"Pod lifecycle timeline graph created: {_lc_path}")


    # Method to create a dual-histogram graph showing request wait times and overhead, with KDE overlay and percentile reference lines
    def _create_response_time_graph(self, scenario_name: str) -> None:
        """
        Dual-histogram chart showing:
          - Wait time  (primary): how long each request queued before a pod
            accepted it.  This is the meaningful HPA-vs-VPA signal — captures
            scale-out lag for HPA and eviction downtime for VPA.
          - Overhead   (secondary): remaining end-to-end time after subtracting
            the fixed workProcessTime constant (KWOK patch latency etc.).
        Saved as  {scenario_name}_Response_Time.png
        """
        wait_samples = self.data["master"].get("waitTimes", [])
        rt_samples   = self.data["master"].get("responseTimes", [])

        if not wait_samples:
            log("No wait time samples recorded — skipping Response Time graph.")
            return

        import numpy as np
        plt = _get_plt()
        fig, ax = plt.subplots(figsize=(12, 5))

        wait_arr = np.array(wait_samples, dtype=float)
        rt_arr   = np.array(rt_samples,   dtype=float) if rt_samples else None

        #Primary histogram: wait time 
        n_bins = max(10, min(50, len(wait_arr) // 5))
        ax.hist(
            wait_arr, bins=n_bins,
            color="#1f77b4", alpha=0.70, edgecolor="white", linewidth=0.5,
            label="Wait time (queueing delay)",
        )

        #Secondary histogram: overhead (rt after subtracting workProcessTime)
        if rt_arr is not None and len(rt_arr):
            ax.hist(
                rt_arr, bins=n_bins,
                color="#ff7f0e", alpha=0.45, edgecolor="white", linewidth=0.5,
                label="KWOK overhead (excl. workProcessTime)",
            )

        #KDE overlay for wait time 
        ax2 = ax.twinx()
        try:
            from scipy.stats import gaussian_kde
            if wait_arr.std() > 1e-6:
                kde  = gaussian_kde(wait_arr, bw_method="scott")
                xs   = np.linspace(max(0, wait_arr.min()), wait_arr.max(), 300)
                ax2.plot(xs, kde(xs), color="#1f77b4", linewidth=2.0,
                         linestyle="--", label="Wait KDE")
            ax2.set_ylabel("Density", fontsize=10)
            ax2.tick_params(axis="y", labelsize=9)
        except ImportError:
            log("scipy not available — skipping KDE overlay.")
            ax2.set_visible(False)

        # ── Percentile reference lines (wait time) 
        for pct, ls in ((50, "--"), (95, "-."), (99, ":")):
            val = float(np.percentile(wait_arr, pct))
            ax.axvline(val, color="#d62728", linestyle=ls, linewidth=1.2, alpha=0.8,
                       label=f"Wait p{pct} = {val:.3f}s")

        work_t = self.config.get("workRequests", {}).get("workProcessTime", "?")
        ax.set_xlabel("Time (s)", fontsize=11)
        ax.set_ylabel("Number of requests", fontsize=11)
        ax.set_title(
            f"{scenario_name} - Request Wait Time Distribution\n"
            f"n={len(wait_arr)}  mean wait={wait_arr.mean():.3f}s  "
            f"p95 wait={np.percentile(wait_arr, 95):.3f}s  "
            f"[workProcessTime={work_t}s excluded from primary metric]",
            fontsize=12, fontweight="bold", pad=10,
        )
        ax.grid(True, linestyle="--", alpha=0.35)

        lines1, labels1 = ax.get_legend_handles_labels()
        lines2, labels2 = ax2.get_legend_handles_labels()
        ax.legend(lines1 + lines2, labels1 + labels2, loc="upper right",
                  framealpha=0.85, fontsize=9)

        fig.tight_layout()
        fname = self.graph_manager._out(f"{scenario_name}_Response_Time.png")
        fig.savefig(fname, dpi=150, bbox_inches="tight")
        plt.close(fig)
        log(f"Response time graph saved: {fname}")

    # Method to create a graph showing estimated total cluster power draw over time
    def _create_power_consumption_graph(self, scenario_name: str) -> None:
        """
        Time-series step plot of estimated total cluster power draw (Watts).
        Saved as  {scenario_name}_Power_Consumption.png
        """
        power_data = self.data["master"].get("powerConsumption", {})
        if not power_data:
            log("No power consumption data recorded — skipping Power Consumption graph.")
            return

        import numpy as np
        plt = _get_plt()
        fig, ax = plt.subplots(figsize=(12, 5))

        x_vals = sorted(float(t) for t in power_data.keys())
        y_vals = [power_data[t] for t in x_vals]

        # Raw step trace — faint
        ax.step(x_vals, y_vals, where="post",
                color="#2ca02c", alpha=0.25, linewidth=0.8)

        # Smoothed overlay
        arr    = np.array(y_vals, dtype=float)
        window = min(5, len(arr))
        smooth = np.convolve(arr, np.ones(window) / window, mode="same")
        ax.plot(x_vals, smooth, color="#2ca02c", linewidth=2.0, alpha=0.9,
                label="Total cluster power (smoothed)")

        # Reference lines
        power_cfg = self.config.get("metrics", {}).get("powerModel", {})
        idle_w = float(power_cfg.get("idlePowerW", 5.0))
        max_w  = float(power_cfg.get("maxPowerW", 25.0))
        hpa_min = self.config.get("autoscaler", {}).get("hpaMinReplicas", 1)
        hpa_max = self.config.get("autoscaler", {}).get("hpaMaxReplicas", 1)
        ax.axhline(idle_w * hpa_min, color="#1f77b4", linestyle=":",
                   linewidth=1.0, alpha=0.6, label=f"Min idle ({hpa_min} pods × {idle_w}W)")
        ax.axhline(max_w * hpa_max, color="#d62728", linestyle="--",
                   linewidth=1.0, alpha=0.6, label=f"Max ({hpa_max} pods × {max_w}W)")

        ax.set_xlabel("Time since start (s)", fontsize=11)
        ax.set_ylabel("Estimated power (W)", fontsize=11)
        ax.set_title(
            f"{scenario_name} - Cluster Power Consumption",
            fontsize=13, fontweight="bold", pad=10,
        )
        ax.grid(True, linestyle="--", alpha=0.35)
        ax.legend(loc="upper right", framealpha=0.85, fontsize=9,
                  title="— smooth    ░ raw", title_fontsize=7)
        ax.tick_params(axis="both", labelsize=10)

        fig.tight_layout()
        fname = self.graph_manager._out(f"{scenario_name}_Power_Consumption.png")
        fig.savefig(fname, dpi=150, bbox_inches="tight")
        plt.close(fig)
        log(f"Power consumption graph saved: {fname}")

# GraphManager class to handle graph creation and formatting based on collected metrics
class GraphManager:
    # Initialization method to set up the graph manager with the given configuration and output directory
    def __init__(self, config: dict, output_dir: str = ""):
        self.config = config
        self.output_dir = output_dir  # directory of the calling YAML; "" → CWD

    # Helper method to prefix output filenames with the output directory if set
    def _out(self, filename: str) -> str:
        """Return filename prefixed with output_dir when set."""
        return os.path.join(self.output_dir, filename) if self.output_dir else filename

    # Method to create a graph using xdata and ydata with custom title and filename
    def create_graph(
        self, xdata: list, ydata: list[dict], title: str, filename: str, unit: str, ylabel: str = ""
    ):
        """
        Creates a graph using xdata and ydata with custom title and filename
        """
        plt = _get_plt()
        import numpy as np
        fig, ax = plt.subplots(figsize=(12, 6))

        for plot in ydata:
            if "usage" in plot and plot["usage"]["axis"]:
                axis_data = plot["usage"]["axis"]
                if (lxd := len(xdata)) != (lyd := len(axis_data)):
                    print(f"Length of plots do not match: len(x) ({lxd}) != len(y) ({lyd})")
                    raise BadPlotsError

                label  = plot["usage"].get("label", "")
                colour = plot["colour"]

                # Raw step trace — faint, thin
                ax.step(
                    xdata, axis_data, where="post",
                    color=colour, alpha=0.20, linewidth=0.8,
                )
                # Smoothed overlay — rolling mean over 5 samples
                arr    = np.array(axis_data, dtype=float)
                window = min(5, len(arr))
                smooth = np.convolve(arr, np.ones(window)/window, mode="same")
                ax.plot(
                    xdata, smooth,
                    color=colour, linewidth=2.0, alpha=0.9,
                    label=label if label else None,
                )

                # Request / limit reference lines (first pod only to avoid clutter)
                if "request" in plot and plot["request"]["axis"]:
                    req_val = plot["request"]["axis"]
                    if any(v > 0 for v in req_val):
                        ax.axhline(
                            y=np.mean([v for v in req_val if v > 0]),
                            color=colour, linestyle=":", linewidth=1.0, alpha=0.4,
                        )
                if "limit" in plot and plot["limit"]["axis"]:
                    lim_val = plot["limit"]["axis"]
                    if any(v > 0 for v in lim_val):
                        ax.axhline(
                            y=np.mean([v for v in lim_val if v > 0]),
                            color=colour, linestyle="--", linewidth=1.0, alpha=0.35,
                        )

        ax.set_xlabel("Time since start (s)", fontsize=11)
        ax.set_ylabel(ylabel if ylabel else f"({unit})", fontsize=11)
        ax.set_title(title, fontsize=13, fontweight="bold", pad=10)
        ax.grid(True, linestyle="--", alpha=0.35)
        ax.tick_params(axis="both", labelsize=10)

        handles, labels = ax.get_legend_handles_labels()
        if labels:
            ax.legend(
                handles, labels,
                loc="upper left",
                framealpha=0.85,
                fontsize=9,
                title="— smooth    ░ raw",
                title_fontsize=7,
            )

        # Tight layout keeps everything inside the figure — no external legend
        fig.tight_layout()
        fig.savefig(filename, dpi=150, bbox_inches="tight")
        plt.close(fig)

    # Helper method to pad pod data and assign colors based on stable hashing of pod names
    def __pad_pod_data(
        self,
        podname: str,
        poddata: dict,
        _type: str,
        unit: str,
        data: dict,
        line_colours: list[str],
    ) -> tuple[dict, dict, dict, str]:
        """
        Pads the pod data and handles color assignment via stable hashing.
        """
        if podname == "master":
            return ()

        if len(line_colours) == 0:
            line_colours.extend(LINE_COLOURS)
        colour = line_colours.pop(0)

        usage = poddata[f"{_type.lower()}Usage"].copy()
        request = poddata[f"{_type.lower()}Request"].copy()
        limit = poddata[f"{_type.lower()}Limit"].copy()

        for _time in data["master"]["times"]:
            if _time not in usage.keys():
                usage[_time] = f"nan{unit}"
            if _time not in request.keys():
                request[_time] = f"nan{unit}"
            if _time not in limit.keys():
                limit[_time] = f"nan{unit}"

        # Ensure dicts remain sorted by time after padding
        usage = dict(sorted(usage.items(), key=lambda x: x[0]))
        request = dict(sorted(request.items(), key=lambda x: x[0]))
        limit = dict(sorted(limit.items(), key=lambda x: x[0]))

        return usage, request, limit, colour

    # Method to format waste data as per-pod lines, where waste is calculated as request minus usage for each pod
    def format_plots_waste(self, _type: str, unit: str, data: dict) -> list[dict]:
        """
        Formats waste data as per-pod lines (waste = request - usage per pod).
        Each pod gets its own coloured line, matching the style of format_plots_general.
        """
        plots = []
        line_colours = [c for c in LINE_COLOURS]
        times = data["master"]["times"]

        for podname, poddata in data.items():
            if podname == "master":
                continue

            padded_data = self.__pad_pod_data(
                podname, poddata, _type, unit, data, line_colours
            )

            if not padded_data:
                continue

            usage, request, _, colour = padded_data

            # Build per-time-step waste values; 0 when the pod didn't exist yet (padded)
            original_req = poddata.get(f"{_type.lower()}Request", {})
            waste_values = []
            for t in times:
                if t in original_req:
                    req_val = float(request[t].replace(unit, ""))
                    use_val = float(usage[t].replace(unit, ""))
                    waste_values.append(max(0.0, req_val - use_val))
                else:
                    waste_values.append(float('nan'))  # Pod not yet created / already gone

            base_podname, _, instance = podname.partition("#")
            instance_suffix = f" (inst {instance})" if instance else ""
            label = f"{base_podname}{instance_suffix} {_type} Waste"
            plots.append(
                {
                    "podname": podname,
                    "colour": colour,
                    "style": "-",
                    "usage": {"axis": waste_values, "label": label},
                }
            )

        return plots

    # Method to format general plots for CPU/Memory usage across all pods
    def format_plots_general(self, _type, unit, data):
        plots = []
        line_colours = [c for c in LINE_COLOURS]

        for podname, poddata in data.items():
            if podname == "master":
                continue

            padded_data = self.__pad_pod_data(
                podname, poddata, _type, unit, data, line_colours
            )

            if padded_data:
                usage, request, limit, colour = padded_data

                base_podname, _, instance = podname.partition("#")
                pod_suffix = base_podname.split("-")[-1]
                instance_suffix = f" (inst {instance})" if instance else ""
                label_to_use = f"Pod {pod_suffix}{instance_suffix} {_type}"

                plots.append(
                    {
                        "podname": podname,
                        "colour": colour,
                        "style": "-",
                        "usage": {
                            "axis": [
                                float(v.replace(unit, "")) for v in usage.values()
                            ],
                            "label": label_to_use,
                        },
                        "request": {
                            "axis": [
                                float(
                                    k_to_mi(r).replace(unit, "")
                                    if "k" in r.lower()
                                    else r.replace(unit, "")
                                )
                                for r in request.values()
                            ],
                            "label": f"{label_to_use} Request" if label_to_use else "",
                        },
                        "limit": {
                            "axis": [
                                float(l.replace(unit, "")) for l in limit.values()
                            ],
                            "label": f"{label_to_use} Limit" if label_to_use else "",
                        },
                    }
                )
        return plots

    # Method to format aggregated system-wide usage plots, showing total and average resource usage across all pods
    def format_plots_general_aggregated(
        self, _type: str, unit: str, data: dict
    ) -> list[dict]:
        """
        Format aggregated system-wide usage plots.
        Shows total and average resource usage across all pods.
        This replaces format_plots_general() for CPU/Memory Usage graphs.
        """
        times = data["master"]["times"]

        # Initialize aggregators
        total_usage = {t: 0.0 for t in times}
        total_request = {t: 0.0 for t in times}
        total_limit = {t: 0.0 for t in times}
        active_pod_counts = {t: 0 for t in times}

        # Aggregate across all pods
        for podname, poddata in data.items():
            if podname == "master":
                continue

            padded_data = self.__pad_pod_data(
                podname, poddata, _type, unit, data, LINE_COLOURS
            )

            if not padded_data:
                continue

            usage, request, limit, _ = padded_data

            # Check if pod existed at this time (not just padded zeros)
            original_usage = poddata.get(f"{_type.lower()}Usage", {})

            for t in times:
                if t in original_usage:
                    total_usage[t] += float(usage[t].replace(unit, ""))
                    total_request[t] += float(request[t].replace(unit, ""))
                    total_limit[t] += float(limit[t].replace(unit, ""))
                    active_pod_counts[t] += 1

        # Calculate averages
        avg_usage = [
            total_usage[t] / active_pod_counts[t] if active_pod_counts[t] > 0 else 0.0
            for t in times
        ]
        avg_request = [
            total_request[t] / active_pod_counts[t] if active_pod_counts[t] > 0 else 0.0
            for t in times
        ]
        avg_limit = [
            total_limit[t] / active_pod_counts[t] if active_pod_counts[t] > 0 else 0.0
            for t in times
        ]

        # Return aggregated plots
        return [
            # Plot 1: Total Usage
            {
                "podname": "Total System",
                "colour": "#1f77b4",  # Blue
                "style": "-",
                "usage": {
                    "axis": [total_usage[t] for t in times],
                    "label": f"Total {_type} Usage",
                },
            },
            # Plot 2: Average Usage per Pod
            {
                "podname": "Average Pod",
                "colour": "#ff7f0e",  # Orange
                "style": "--",
                "usage": {"axis": avg_usage, "label": f"Average {_type} Usage (per pod)"},
            },
            # Plot 3: Total Request (capacity allocated)
            {
                "podname": "Total Request",
                "colour": "#2ca02c",  # Green
                "style": ":",
                "usage": {
                    "axis": [total_request[t] for t in times],
                    "label": f"Total {_type} Request",
                },
            },
            # Plot 4: Average Request per Pod
            {
                "podname": "Average Request",
                "colour": "#d62728",  # Red
                "style": "-.",
                "usage": {
                    "axis": avg_request,
                    "label": f"Average {_type} Request (per pod)",
                },
            },
        ]   

# Class to represent external infrastructure that can be made unavailable for a specified period of time
class ExternalInfrastructure:
    # Initialization method to set the initial availability and provision status of the external infrastructure
    def __init__(self):
        self.available = False
        self.isProvided = False

    # Method to set the external infrastructure as provided
    def set_available(self):
        self.available = True

    # Method to set the external infrastructure as unavailable
    def set_unavailable(self):
        self.available = False

    # Method to handle an outage by setting the external infrastructure to be unavailable for a specified period of time
    def handle_outage(self, unavailable_from: int, unavaialble_for: int) -> None:
        """
        Sets the external infrastructure to be unavailable for
        the specified period of time
        """
        if unavailable_from == -1 or unavaialble_for == -1:
            return
        _time = 0
        while _time < unavailable_from:
            time.sleep(1)
            _time += 1
        self.set_unavailable()
        time.sleep(unavaialble_for)
        self.set_available()

# Class to manage KWOK cluster operations, including altering pod usage metrics and creating a default KWOK cluster with autoscaler components
class KWOK_Manager:
    # Initialization method to set up the KWOK manager with the given configuration and a lock for thread safety
    def __init__(self, config: dict):
        self.kube_lock = threading.Lock()
        self.config = config
        self._vpa_procs: list[subprocess.Popen] = []  # VPA background processes

    # Method to alter a pod's usage metrics with error handling for vanished pods
    def alter_pod(
        self,
        pod_name: str,
        multiplier: int,
        index: Union[int, float] = -1,
        for_external_infra: bool = False,
    ) -> bool:
        """
        Alter a pod's usage metrics with error handling for vanished pods
        """
        with self.kube_lock:
            try:
                pod_raw = os_cmd(
                    f"kwokctl kubectl get pod {pod_name} -o json -n testbed"
                )

                # Check if the command returned empty output (pod vanished)
                if not pod_raw.strip():
                    log(f"Notice: Pod {pod_name} vanished during patch. Skipping.")
                    return True

                pod = json.loads(pod_raw)

                current_kwok_cpu = pod["metadata"]["annotations"][
                    "kwok.x-k8s.io/usage-cpu"
                ]
                current_kwok_memory = pod["metadata"]["annotations"][
                    "kwok.x-k8s.io/usage-memory"
                ]
                if "k" in current_kwok_memory.lower():
                    current_kwok_memory = k_to_mi(current_kwok_memory)

                if for_external_infra:
                    calculated_cpu = (
                        int(
                            self.config["deployment"]["externalInfrastructure"][
                                "cpuUsage"
                            ].replace("m", "")
                        )
                        * multiplier
                    )
                    calculated_mem = (
                        int(
                            self.config["deployment"]["externalInfrastructure"][
                                "memoryUsage"
                            ].replace("Mi", "")
                        )
                        * multiplier
                    )
                else:
                    calculated_cpu = (
                        int(
                            self.config["workRequests"]["workProcessCPU"].replace(
                                "m", ""
                            )
                        )
                        * multiplier
                    )
                    calculated_mem = (
                        int(
                            self.config["workRequests"]["workProcessMemory"].replace(
                                "Mi", ""
                            )
                        )
                        * multiplier
                    )

                new_cpu = int(current_kwok_cpu.replace("m", "")) + calculated_cpu
                new_mem = int(current_kwok_memory.replace("Mi", "")) + calculated_mem

                # Boundary checking against limits
                if new_cpu > int(
                    pod["spec"]["containers"][0]["resources"]["limits"]["cpu"].replace(
                        "m", ""
                    )
                ):
                    return False
                if new_mem > int(
                    k_to_mi(
                        pod["spec"]["containers"][0]["resources"]["limits"]["memory"]
                    ).replace("Mi", "")
                ):
                    return False

                data = [
                    {
                        "op": "add",
                        "path": "/metadata/annotations",
                        "value": {
                            "kwok.x-k8s.io/usage-cpu": f"{new_cpu}m",
                            "kwok.x-k8s.io/usage-memory": f"{new_mem}Mi",
                        },
                    }
                ]

                patch_type = (
                    "[-] Patch DOWN \t" if multiplier == -1 else "[+] Patch UP   \t"
                )
                log(
                    f"({index}) {patch_type} {current_kwok_cpu}->{new_cpu}m | {current_kwok_memory}->{new_mem}Mi"
                )
                os_cmd(
                    f"kwokctl kubectl patch pod {pod_name} -n testbed --type=json -p='{json.dumps(data)}'"
                )
                return True

            except json.JSONDecodeError:
                # This handles cases where pod_raw contains an error message instead of JSON
                if "notfound" in pod_raw.lower():
                    log(f"Notice: Pod {pod_name} not found. Skipping.")
                    return True
                else:
                    log(
                        f"Issue decoding JSON from pod {pod_name}. Raw output: {pod_raw}"
                    )
                    return False
            except Exception as e:
                log(f"Unexpected error altering pod {pod_name}: {e}")
                return False

    # Method to create a default KWOK cluster with autoscaler components and optional chaos stage application
    def create_default_kwok_cluster(self, as_type: str = "none", apply_chaos_stage: bool = False):
        """
        Creates a KWOK cluster and initialises autoscaler components.
        Expanded capacity (10000m) handles 'headroom' needed during failure injection.

        apply_chaos_stage: when True, applies failure_stage.yaml (already generated by
        KAT.__apply_kwok_stage) before any pods are deployed, so KWOK's stage pipeline
        includes the chaos stage from the start.
        """

        # 1. Create the base cluster
        os_cmd(
            "kwokctl create cluster --runtime binary --enable-metrics-server --config metrics-usage.yaml"
        )

        # 2. Scale nodes to have significant headroom (Prevents "Out of Resources" retry loops)
        os_cmd(
            "kwokctl scale node root --replicas 2 "
            "--param '.allocatable.cpu=\"10000m\"' "
            "--param '.allocatable.memory=\"100Gi\"' "
            "--param '.capacity.cpu=\"10000m\"' "
            "--param '.capacity.memory=\"100Gi\"'"
        )

        # 3. Setup namespace
        os_cmd("kwokctl kubectl create namespace testbed")

        # 4. Install KWOK controller (provides Stage CRDs)
        log("Installing KWOK controller for Stage CRD support...")
        os_cmd(
            "kwokctl kubectl apply -f https://github.com/kubernetes-sigs/kwok/releases/download/v0.5.2/kwok.yaml"
        )
        time.sleep(3)  # Wait for CRDs to be registered

        # 5. Apply base KWOK stages for fast pod lifecycle
        log("Applying base KWOK stages for pod lifecycle simulation...")
        os_cmd(
            "kwokctl kubectl apply -f https://github.com/kubernetes-sigs/kwok/releases/download/v0.5.2/stage-fast.yaml"
        )

        # 6. Apply chaos stage NOW — before any pods exist — so KWOK's stage pipeline
        #    includes it from the start. When KAT has a failureInjection config, it
        #    pre-generates failure_stage.yaml and sets apply_chaos_stage=True.
        if apply_chaos_stage:
            log("Applying pre-generated chaos Stage (before pod deployment)...")
            os_cmd("kwokctl kubectl apply -f failure_stage.yaml")
            stages = os_cmd("kwokctl kubectl get stages")
            log(f"Active KWOK Stages: {stages}")

        if as_type == "vpa":
            log("Initialising VPA")
            self.init_vpa_components()
        elif as_type == "custom":
            log(
                "Please start your autoscaler targeting the KWOK cluster. Once started, press ENTER"
            )
            input(">")


    # Method to destroy the KWOK cluster and clean up associated resources
    def destroy_kwok_cluster(self):
        log("Simulation over, destroying cluster")
        # Kill VPA background processes before tearing down the cluster so their
        # watch-loop retry goroutines don't keep the script hanging.
        for proc in self._vpa_procs:
            try:
                proc.terminate()
            except Exception:
                pass
        # Give them up to 5 s to exit gracefully, then force-kill.
        deadline = time.time() + 5
        for proc in self._vpa_procs:
            remaining = max(0.0, deadline - time.time())
            try:
                proc.wait(timeout=remaining)
            except subprocess.TimeoutExpired:
                try:
                    proc.kill()
                except Exception:
                    pass
        self._vpa_procs.clear()
        if self.config.get("autoscaler", {}).get("type") == "vpa":
            log("VPA processes terminated")
        os_cmd("kwokctl stop cluster")
        os_cmd("kwokctl delete cluster")

    # Method to initialize the VPA components for the VPA to run, including cloning the autoscaler repository and applying necessary Kubernetes manifests
    def init_vpa_components(self):
        """
        Initialises the VPA components for the VPA to run
        """
        if not os.path.exists("autoscaler"):
            os_cmd("git clone https://github.com/kubernetes/autoscaler.git")
        else:
            log("autoscaler directory already exists, skipping git clone")

        os_cmd(
            "kwokctl kubectl apply -f ./autoscaler/vertical-pod-autoscaler/deploy/vpa-v1-crd-gen.yaml"
        )
        os_cmd(
            "kwokctl kubectl apply -f ./autoscaler/vertical-pod-autoscaler/deploy/vpa-rbac.yaml"
        )
        vpa_dir = os.path.join(os.getcwd(), "autoscaler", "vertical-pod-autoscaler")
        vpa_env = {**os.environ, "NAMESPACE": "kube-system"}
        kubeconfig = os.path.expanduser("~/.kube/config")
        ca = os.path.expanduser("~/.kwok/clusters/kwok/pki/ca.crt")
        crt = os.path.expanduser("~/.kwok/clusters/kwok/pki/admin.crt")
        key = os.path.expanduser("~/.kwok/clusters/kwok/pki/admin.key")

        self._vpa_procs = [
            subprocess.Popen(
                [
                    "go", "run", "./pkg/admission-controller",
                    "--kubeconfig", kubeconfig,
                    "--client-ca-file", ca,
                    "--tls-cert-file", crt,
                    "--tls-private-key", key,
                    "--webhook-address", "127.0.0.1",
                    "--webhook-port", "8080",
                    "--register-by-url",
                    "--port", "8080",
                ],
                cwd=vpa_dir,
                env=vpa_env,
            ),
            subprocess.Popen(
                ["go", "run", "./pkg/recommender", "--kubeconfig", kubeconfig],
                cwd=vpa_dir,
                env=vpa_env,
            ),
            subprocess.Popen(
                ["go", "run", "./pkg/updater", "--kubeconfig", kubeconfig],
                cwd=vpa_dir,
                env=vpa_env,
            ),
        ]
        log("VPA processes started (PIDs: " + ", ".join(str(p.pid) for p in self._vpa_procs) + ")")
        log("Waiting 60 seconds for background processes to start...")
        time.sleep(60)


# Helper function to determine the configuration file path based on environment variables and command-line arguments
def get_config_path():
    """Config file path: KAT_CONFIG env, or --config, or default config.yaml."""
    path = os.environ.get("KAT_CONFIG")
    if path:
        return path
    if (
        len(sys.argv) >= 2
        and sys.argv[1] not in ("breakdown",)
        and not sys.argv[1].startswith("-")
    ):
        return sys.argv[1]
    for i, a in enumerate(sys.argv):
        if a == "--config" and i + 1 < len(sys.argv):
            return sys.argv[i + 1]
    return "config.yaml"

# Main KAT class to manage the overall execution of the KAT, including loading configuration, setting up autoscaler components, and handling external infrastructure
class KAT:
    # Initialization method to set up the KAT with the given configuration path, load the configuration, and initialize components for external infrastructure, custom metrics collection, and KWOK management
    def __init__(self, config_path=None):
        self.config_path = config_path or get_config_path()
        self.config = {}
        self.load_config()
        # Derive the directory that contains the YAML config so all generated
        # files (PNGs, JSON) are placed next to the config that was passed in.
        _yaml_dir = os.path.dirname(os.path.abspath(self.config_path))
        self.external_infrastructure = ExternalInfrastructure()
        self.custom_metrics_collector = CustomMetricsCollector(self.config, output_dir=_yaml_dir)
        self.kwok_manager = KWOK_Manager(self.config)
        self._chaos_labeler_running: bool = False  # Controlled by run_situation

    # Method to load the configuration from the specified path
    def load_config(self):
        if not os.path.exists(self.config_path):
            found_paths = []
            if os.path.exists("Situations"):
                for root, dirs, files in os.walk("Situations"):
                    if self.config_path in files:
                        found_paths.append(os.path.join(root, self.config_path))
            
            if len(found_paths) == 1:
                log(f"Config file not found in root, but found in: {found_paths[0]}")
                self.config_path = found_paths[0]
            elif len(found_paths) > 1:
                log(f"Multiple config files found for {self.config_path}. Using {found_paths[0]}")
                self.config_path = found_paths[0]

        with open(self.config_path, "r") as file:
            self.config = yaml.safe_load(file)

        # ── JSON Schema validation ─────────────────────────────────────────
        _schema_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "kat_schema.json")
        if jsonschema is None:
            log("WARNING: 'jsonschema' package not installed — skipping schema validation.")
            log("         Install it with: pip install jsonschema")
        elif not os.path.exists(_schema_path):
            log(f"WARNING: Schema file not found at {_schema_path} — skipping validation.")
        else:
            with open(_schema_path, "r") as _sf:
                _schema = json.load(_sf)
            try:
                jsonschema.validate(instance=self.config, schema=_schema)
                log("Schema validation passed.")
            except jsonschema.ValidationError as _ve:
                log(f"ERROR: YAML config failed schema validation:")
                log(f"  Path   : {' -> '.join(str(p) for p in _ve.absolute_path) or '(root)'}")
                log(f"  Message: {_ve.message}")
                sys.exit(1)
        log("=============================")
        log(f"Config loaded from: {self.config_path}")
        log("Following config has been loaded:")
        log(f"Situation Title: {self.config['title']}")
        log(f"Application Type: {self.config['applicationType']}")
        log(
            f"Deployment has external infrastructure: {'externalInfrastructure' in self.config['deployment']}"
        )
        if "externalInfrastructure" in self.config["deployment"]:
            log(
                f"External Infrastructure will be unavailable: {'unavailableFrom' in self.config['deployment']['externalInfrastructure']}"
            )
            if "unavailableFrom" in self.config["deployment"]["externalInfrastructure"]:
                log(
                    f"\tUnavailable from {self.config['deployment']['externalInfrastructure']['unavailableFrom']} seconds for {self.config['deployment']['externalInfrastructure']['unavailableFor']} seconds"
                )
        log(f"Autoscaler enabled: {'autoscaler' in self.config}")
        if "autoscaler" in self.config:
            log(f"Autoscaler Type: {self.config['autoscaler']['type']}")
            self.config["autoscalerType"] = self.config["autoscaler"]["type"].upper()
        else:
            self.config["autoscalerType"] = "No Autoscaler"
        log(f"Work Request Distribution: {self.config['workRequests']['distribution']}")
        log(
            f"Each work request costs: {self.config['workRequests']['workProcessCPU']} CPU, {self.config['workRequests']['workProcessMemory']} memory, {self.config['workRequests']['workProcessTime']}s time"
        )
        log("=============================")

    
    # Autoscaler Setup Functions
    

    # Method to set up the autoscaler configuration based on the type specified in the configuration
    def setup_vpa_config(self) -> None:
        """
        Sets up the VPA autoscaler, substituting per-scenario resource limits.
        Also patches the targetRef to match the deployed workload kind/name so
        that stateful runs (StatefulSet) and stateless runs (Deployment) both
        work without touching the base YAML.
        """
        with open("vpa_base.yaml", "r") as file:
            vpa = file.read()

        # Point the VPA at the correct workload
        app_type = self.config.get("applicationType", "stateless")
        if app_type == "stateful":
            vpa = vpa.replace("kind: Deployment",  "kind: StatefulSet")
            vpa = vpa.replace("name: test-deployment", "name: test-statefulset")
        
        autoscaler_cfg = self.config.get("autoscaler", {})
        vpa = vpa.replace("%vpaMinCPU%",    str(autoscaler_cfg.get("vpaMinCPU",    "10m")))
        vpa = vpa.replace("%vpaMaxCPU%",    str(autoscaler_cfg.get("vpaMaxCPU",    "2000m")))
        vpa = vpa.replace("%vpaMinMemory%", str(autoscaler_cfg.get("vpaMinMemory", "50Mi")))
        vpa = vpa.replace("%vpaMaxMemory%", str(autoscaler_cfg.get("vpaMaxMemory", "4Gi")))

        with open("autoscaler.yaml", "w") as file:
            file.write(vpa)
        log("written autoscaler.yaml")

    # Method to set up the HPA autoscaler configuration based on the parameters specified in the configuration, including patching the scaleTargetRef for compatibility with different workload types
    def setup_hpa_config(self) -> None:
        """
        Sets up the HPA autoscaler.
        Also patches the scaleTargetRef to match the deployed workload kind/name
        so that stateful runs (StatefulSet) and stateless runs (Deployment) both
        work without touching the base YAML.
        """
        with open("hpa_base.yaml", "r") as file:
            hpa = file.read()

        # Point the HPA at the correct workload
        app_type = self.config.get("applicationType", "stateless")
        if app_type == "stateful":
            hpa = hpa.replace("kind: Deployment",  "kind: StatefulSet")
            hpa = hpa.replace("name: test-deployment", "name: test-statefulset")

        hpa = hpa.replace(
            "%hpaMinReplicas%", f"{self.config['autoscaler']['hpaMinReplicas']}"
        )
        hpa = hpa.replace(
            "%hpaMaxReplicas%", f"{self.config['autoscaler']['hpaMaxReplicas']}"
        )

        if "hpaCPUAverage" in self.config["autoscaler"]:
            cpu = HPA_RESOURCE_BASE
            cpu = (
                cpu.replace(r"%Rtype%", "cpu")
                .replace(r"%type%", HPA_TYPE_MAP["cpu"]["type"])
                .replace(r"%average%", HPA_TYPE_MAP["cpu"]["average"])
                .replace(r"%value%", f"{self.config['autoscaler']['hpaCPUAverage']}")
            )
            hpa += cpu

        if "hpaMemoryAverage" in self.config["autoscaler"]:
            memory = HPA_RESOURCE_BASE
            memory = (
                memory.replace(r"%Rtype%", "memory")
                .replace(r"%type%", HPA_TYPE_MAP["memory"]["type"])
                .replace(r"%average%", HPA_TYPE_MAP["memory"]["average"])
                .replace(r"%value%", f"{self.config['autoscaler']['hpaMemoryAverage']}")
            )
            hpa += memory

        with open("autoscaler.yaml", "w") as file:
            file.write(hpa)

        log("written autoscaler.yaml")

    
    # Situation Management       
    

    # Method to apply a KWOK Stage resource for failure injection based on the provided configuration
    def __apply_kwok_stage(self, fi_config: dict) -> None:
        """
        Generates and applies a KWOK Stage resource for failure injection.
        """
        stage_yaml = self.__generate_stage_yaml(fi_config)

        # Write Stage YAML to file
        with open("failure_stage.yaml", "w") as f:
            f.write(stage_yaml)

        # Apply the Stage resource
        os_cmd("kwokctl kubectl apply -f failure_stage.yaml")
        os_cmd("kwokctl kubectl delete stage pod-delete")
        #Debug statement
        stages = os_cmd("kwokctl kubectl get stages")
        log(f"Active KWOK Stages: {stages}")
        log(f"Applied KWOK Stage: {fi_config.get('stageName', 'chaos-stage')}")

    # Helper method to generate the YAML for a KWOK Stage based on the failure injection configuration
    def __generate_stage_yaml(self, fi_config: dict) -> str:
        """
        Generates KWOK Stage YAML from failureInjection config.
        """
        stage_name = fi_config.get("stageName", "chaos-stage")
        delay_ms = fi_config.get("delayMilliseconds", 30000)
        jitter_ms = fi_config.get("jitterMilliseconds", 5000)
        failure_type = fi_config.get("failureType", "pod-delete")
        exit_code = fi_config.get("exitCode", 137)

        # Check if user provided custom status template
        if "customStatusTemplate" in fi_config:
            status_template = fi_config["customStatusTemplate"]
        else:
            # Generate status template based on failure type
            status_template = self.__get_status_template(failure_type, exit_code)

        # Build the Stage YAML
        stage_yaml = f"""apiVersion: kwok.x-k8s.io/v1alpha1
kind: Stage
metadata:
  name: {stage_name}
spec:
  resourceRef:
    apiGroup: v1
    kind: Pod
  selector:
    matchLabels:
      kat-chaos-target: "enabled"
  delay:
    durationMilliseconds: {delay_ms}
    jitterDurationMilliseconds: {jitter_ms}
  weight: 10000
  next:
"""

        # Add delete or statusTemplate based on failure type
        if failure_type == "pod-delete":
            stage_yaml += "    delete: true\n"
        else:
            # Generate status template only for crashes
            status_template = self.__get_status_template(failure_type, exit_code)
            
            # Indent the status template properly
            indented_template = "\n".join(
                f"      {line}" if line.strip() else ""
                for line in status_template.split("\n")
            )
            # This line must be INSIDE the else block
            stage_yaml += f"    statusTemplate: |\n{indented_template}\n"

        return stage_yaml

    # Helper method to return a Go template for pod status based on the specified failure type and exit code
    def __get_status_template(self, failure_type: str, exit_code: int) -> str:
        """
        Returns a Go template for pod status based on failure type.
        """
        if failure_type == "pod-delete":
            return f"""{{{{ $now := Now }}}}
conditions:
- lastTransitionTime: {{{{ $now | Quote }}}}
  status: "False"
  type: Ready
- lastTransitionTime: {{{{ $now | Quote }}}}
  status: "False"
  type: ContainersReady
containerStatuses:
{{{{ range $index, $item := .spec.containers }}}}
- image: {{{{ $item.image | Quote }}}}
  name: {{{{ $item.name | Quote }}}}
  ready: false
  restartCount: 1
  started: false
  state:
    terminated:
      exitCode: {exit_code}
      finishedAt: {{{{ $now | Quote }}}}
      reason: Error
      message: Container crashed
      startedAt: {{{{ $now | Quote }}}}
{{{{ end }}}}
hostIP: {{{{ NodeIPWith .spec.nodeName | Quote }}}}
podIP: {{{{ PodIPWith .spec.nodeName ( or .spec.hostNetwork false ) ( or .metadata.uid "" ) ( or .metadata.name "" ) ( or .metadata.namespace "" ) | Quote }}}}
phase: Failed
startTime: {{{{ $now | Quote }}}}"""

        elif failure_type == "crashloop-backoff":
            return f"""{{{{ $now := Now }}}}
conditions:
- lastTransitionTime: {{{{ $now | Quote }}}}
  status: "False"
  type: Ready
- lastTransitionTime: {{{{ $now | Quote }}}}
  status: "False"
  type: ContainersReady
containerStatuses:
{{{{ range $index, $item := .spec.containers }}}}
- image: {{{{ $item.image | Quote }}}}
  name: {{{{ $item.name | Quote }}}}
  ready: false
  restartCount: 5
  started: false
  state:
    waiting:
      reason: CrashLoopBackOff
      message: Back-off restarting failed container
{{{{ end }}}}
hostIP: {{{{ NodeIPWith .spec.nodeName | Quote }}}}
podIP: {{{{ PodIPWith .spec.nodeName ( or .spec.hostNetwork false ) ( or .metadata.uid "" ) ( or .metadata.name "" ) ( or .metadata.namespace "" ) | Quote }}}}
phase: Running
startTime: {{{{ $now | Quote }}}}"""

        elif failure_type == "pod-failed":
            return """{{ $now := Now }}
conditions:
- lastTransitionTime: {{ $now | Quote }}
  status: "False"
  type: Ready
containerStatuses:
{{ range $index, $item := .spec.containers }}
- image: {{ $item.image | Quote }}
  name: {{ $item.name | Quote }}
  ready: false
  restartCount: 0
  started: false
  state:
    terminated:
      exitCode: 1
      finishedAt: {{ $now | Quote }}
      reason: Failed
      startedAt: {{ $now | Quote }}
{{ end }}
hostIP: {{ NodeIPWith .spec.nodeName | Quote }}
podIP: {{ PodIPWith .spec.nodeName ( or .spec.hostNetwork false ) ( or .metadata.uid "" ) ( or .metadata.name "" ) ( or .metadata.namespace "" ) | Quote }}
phase: Failed
startTime: {{ $now | Quote }}"""

        else:
            # Default to container-crash
            return self.__get_status_template("container-crash", exit_code)

    def __inject_pod_failures(self, fi_config: dict) -> None:
        """
        Directly deletes pods to simulate failures, bypassing KWOK stage evaluation.

        KWOK stages only re-evaluate pods during state transitions (creation), so
        labeling already-Running pods does not trigger them. Instead, this thread
        directly issues `kubectl delete pod --force` on a sample of Running pods
        at a configurable interval. The HPA then recreates the pods, and the full
        termination → reschedule → Running lifecycle is captured by the tracker.

        Config keys used:
          failureRate         - fraction of Running pods to delete per wave (default 0.1)
          delayMilliseconds   - initial wait before first deletion wave (default 30000)
          reinjectionInterval - seconds between deletion waves (default 60)
        """
        failure_rate = fi_config.get("failureRate", 0.1)
        initial_delay = fi_config.get("delayMilliseconds", 30000) / 1000
        reinjection_interval = fi_config.get("reinjectionInterval", 60)

        # Wait for the initial delay so pods are Running and under load before chaos
        log(f"[Chaos] Waiting {initial_delay:.0f}s before first failure wave...")
        elapsed = 0.0
        while elapsed < initial_delay and self._chaos_labeler_running:
            time.sleep(1)
            elapsed += 1

        wave = 0
        while self._chaos_labeler_running:
            wave += 1
            try:
                pods_raw = os_cmd("kwokctl kubectl get pods -n testbed -o json")
                pods = json.loads(pods_raw).get("items", [])

                running_pods = [
                    p for p in pods
                    if p.get("status", {}).get("phase") == "Running"
                ]

                if not running_pods:
                    log(f"[Chaos Wave {wave}] No Running pods found, skipping")
                else:
                    num_to_kill = max(1, int(len(running_pods) * failure_rate))
                    targets = random.sample(running_pods, min(num_to_kill, len(running_pods)))
                    log(f"[Chaos Wave {wave}] Deleting {len(targets)}/{len(running_pods)} pods "
                        f"(failureRate={failure_rate*100:.0f}%)")

                    for pod in targets:
                        pod_name = pod["metadata"]["name"]
                        # Label the pod first so it's visible in the timeline as a chaos target
                        os_cmd(
                            f"kwokctl kubectl label pod {pod_name} -n testbed "
                            f"kat-chaos-target=enabled --overwrite"
                        )
                        # Force-delete the pod — this triggers a real termination event
                        result = os_cmd(
                            f"kwokctl kubectl delete pod {pod_name} -n testbed "
                            f"--force --grace-period=0"
                        )
                        log(f"[Chaos Wave {wave}] Deleted pod {pod_name}: {result.strip()}")

            except Exception as e:
                log(f"[Chaos Wave {wave}] Error during failure injection: {e}")

            # Wait for next wave (interruptible)
            elapsed = 0.0
            while elapsed < reinjection_interval and self._chaos_labeler_running:
                time.sleep(1)
                elapsed += 1

    # Method to patch a pod with error handling for pods that vanish mid-request, while recording wait time and response time metrics
    def patch_pod(self, index: int, for_external_infra: bool = False) -> None:
        """
        Patches a pod with error handling for pods that vanish mid-request.

        Two timers are recorded per request:
          wait_time  — time from request arrival until a pod accepted it (the
                       queueing delay). This is the primary HPA-vs-VPA signal:
                       HPA scale-out lag vs VPA pod eviction downtime.
          rt         — full end-to-end time minus the fixed workProcessTime
                       constant, capturing KWOK overhead and patch latency.
        """
        pod_altered = False
        if for_external_infra:
            index += 0.5

        req_start = time.perf_counter()  # Request arrival time

        while not pod_altered:
            try:
                pods_raw = os_cmd("kwokctl kubectl get pods -o json -n testbed")
                pods = json.loads(pods_raw).get("items", [])
                if not pods:
                    time.sleep(1)
                    continue

                pod = random.choice(pods)
                pod_name = pod["metadata"]["name"]

                # Attempt to patch UP
                pod_altered = self.kwok_manager.alter_pod(
                    pod_name, 1, index, for_external_infra
                )
            except Exception:
                # If the pod vanishes between 'get' and 'patch', just try another one
                continue

            if not pod_altered:
                log(
                    f"({index}) Could not alter pod - Out of resources/Missing, retrying..."
                )
                time.sleep(1)

        # Wait time: how long did this request queue before being accepted
        wait_time = time.perf_counter() - req_start

        # Wait for the simulated work to finish (fixed constant — excluded from rt)
        time.sleep(self.config["workRequests"]["workProcessTime"])

        # Patch DOWN logic with safety check
        try:
            # Check if pod STILL exists before patching down
            check = os_cmd(
                f"kwokctl kubectl get pod {pod_name} -n testbed --no-headers"
            )
            if "not found" not in check.lower() and check.strip():
                self.kwok_manager.alter_pod(pod_name, -1, index, for_external_infra)
            else:
                log(
                    f"({index}) Pod {pod_name} vanished during work. Skipping patch down."
                )
        except Exception:
            log(f"({index}) Error during patch down for {pod_name}, ignoring.")

        # Full end-to-end time minus the fixed workProcessTime constant 
        rt = time.perf_counter() - req_start - self.config["workRequests"]["workProcessTime"]
        self.custom_metrics_collector.record_response_time(rt, wait_time)


    # Method to handle requests to external infrastructure
    def __handle_external_infrastructure(self) -> bool:
        """
        Handles requests to external infrastructure.
        Returns True if the work request is allowed to continue,
        False if it should be thrown away
        """
        if not self.external_infrastructure.isProvided:
            return True
        # external infrastructure is provided
        if self.external_infrastructure.available:
            thread = threading.Thread(
                target=self.patch_pod, kwargs={"index": 0, "for_external_infra": True}
            )
            thread.start()
            thread.join()
            return True
        else:
            return False

    # Method to handle external infrastructure and patch the pod, designed to run in a thread so that pod patching won't block/delay the spawning of other work requests
    def __go_patch(self, index: int) -> None:
        """
        A function to handle external infrastructure and patch the pod.
        Desgined to run in a thread so pod patching by self.__handle_external_infrastructure()
        won't block/delay the spawning of other work requests
        """
        if self.__handle_external_infrastructure():
            self.patch_pod(index=index)
        else:
            log(f"External infrastructure not available, skipping request {index}")

    # Methods to run the different distributions of requests (random, uniform, periodic) based on the configuration, spawning threads for each request and ensuring they are executed according to the specified timing and distribution patterns
    def __distribution_random(
        self,
        timeframe: int,
        num_requests: int,
        start_time: float,
    ) -> list[threading.Thread]:
        """
        Run the random distribution of requests
        """
        all_threads: list[threading.Thread] = []
        total_reqs = 0
        index = 0
        request_times = sorted(
            random.uniform(0, timeframe) for _ in range(num_requests)
        )
        for req_time in request_times:
            while time.time() - start_time < req_time:
                time.sleep(0.01)
            t = threading.Thread(target=self.__go_patch, kwargs={"index": index})
            all_threads.append(t)
            t.start()
            total_reqs += 1
            index += 1

        return all_threads

    # Method to run the uniform distribution of requests
    def __distribution_uniform(
        self,
        timeframe: int,
        num_requests: int,
    ) -> list[threading.Thread]:
        """
        Run the uniform distribution of requests
        """
        all_threads: list[threading.Thread] = []
        total_reqs = 0
        index = 0
        while total_reqs < num_requests:
            t = threading.Thread(target=self.__go_patch, kwargs={"index": index})
            all_threads.append(t)
            t.start()
            time.sleep(num_requests / timeframe)
            total_reqs += 1
            index += 1
        return all_threads

    # Method to run the periodic distribution of requests
    def __distribution_periodic(
        self,
        num_requests: int,
    ) -> list[threading.Thread]:
        """
        Run the periodic distribution of requests
        """
        all_threads: list[threading.Thread] = []
        total_reqs = 0
        index = 0
        period = self.config["workRequests"]["periodicPeriod"]
        batch = self.config["workRequests"]["periodicBatch"]
        while total_reqs < num_requests:
            if batch + total_reqs >= num_requests:
                batch = num_requests - total_reqs
            for _ in range(batch):
                t = threading.Thread(target=self.__go_patch, kwargs={"index": index})
                all_threads.append(t)
                t.start()
                index += 1
            time.sleep(period)
            total_reqs += batch
        return all_threads

    # Method to run the situation based on the specified timeframe and number of requests
    def run_situation(self, timeframe: int, num_requests: int):
        """
        Runs the situation
        """
        log("Starting collector for personal metrics")
        cpm = threading.Thread(
            target=self.custom_metrics_collector.collect_personal_metrics
        )
        cpm.start()

        # Start background failure injector (if failure injection configured)
        fi_config = self.config.get("failureInjection", {})
        chaos_labeler_thread = None
        if fi_config:
            self._chaos_labeler_running = True
            chaos_labeler_thread = threading.Thread(
                target=self.__inject_pod_failures,
                kwargs={"fi_config": fi_config},
                daemon=True,
            )
            chaos_labeler_thread.start()
            log("Failure injector started — will forcefully delete pods on a schedule")

        all_threads: list[threading.Thread] = []
        start_time = time.time()

        log("Starting external infrastructure outage handler")
        handle_external_infra = threading.Thread(
            target=self.external_infrastructure.handle_outage,
            kwargs={
                "unavailable_from": self.config["deployment"]
                .get("externalInfrastructure", {})
                .get("unavailableFrom", -1),
                "unavaialble_for": self.config["deployment"]
                .get("externalInfrastructure", {})
                .get("unavailableFor", -1),
            },
        )
        handle_external_infra.start()

        if self.config["workRequests"]["distribution"] == "random":
            all_threads = self.__distribution_random(
                timeframe, num_requests, start_time
            )
        elif self.config["workRequests"]["distribution"] == "uniform":
            all_threads = self.__distribution_uniform(timeframe, num_requests)
        elif self.config["workRequests"]["distribution"] == "periodic":
            all_threads = self.__distribution_periodic(num_requests)
        else:
            log("Invalid distribution type, stopping situation")
            log("Waiting for CPM thread to join...")
            self.custom_metrics_collector.should_collect_personal_metrics = False
            cpm.join()
            log("CPM joined")
            log("Finishing situation")
            self.finish_situation()
            exit(1)

        log("Waiting for all PATCHes to finish...")
        for thread in all_threads:
            thread.join()
        log("All patch threads joined")

        # Stop the chaos labeler background thread
        if chaos_labeler_thread is not None:
            self._chaos_labeler_running = False
            chaos_labeler_thread.join(timeout=5)
            log("Chaos labeler stopped")

        self.custom_metrics_collector.should_collect_personal_metrics = False
        log("Waiting for CPM thread to join...")
        cpm.join()
        log("CPM joined")
        log("Waiting for external infrastructure outage handler to finish...")
        handle_external_infra.join()
        log("External infrastructure outage handler joined, creating graphs")
        self.custom_metrics_collector.create_graphs()

    
    # Main entrypoint
    

    # Helper method to build the Kubernetes workload YAML string from the loaded configuration, supporting both stateless (Deployment) and stateful (StatefulSet) application types based on the applicationType field in the user's YAML configuration
    def _build_workload_yaml(self) -> str:
        """
        Builds the Kubernetes workload YAML string from the loaded config.

        The applicationType field in the user's YAML drives everything:
          - stateless → reads base_deployment.yaml and substitutes tokens (Deployment)
          - stateful  → generates StatefulSet + headless Service + PVC entirely in
                        Python; no second template file is required because the
                        structural differences are built here from config values.

        The end user never needs to touch KAT.py or provide extra files —
        setting applicationType in their YAML is the only required action.
        """
        d            = self.config["deployment"]
        cpu_start    = d["cpuStart"]
        mem_start    = d["memoryStart"]
        cpu_req      = d["cpuRequest"]
        mem_req      = d["memoryRequest"]
        cpu_lim      = d["cpuLimit"]
        mem_lim      = d["memoryLimit"]
        replicas     = d.get("replicas", 1)
        storage_size = d.get("storage", "1Gi")  # tuneable via YAML; defaults to 1Gi

        app_type = self.config.get("applicationType", "stateless")

        if app_type == "stateful":
            log("applicationType=stateful → generating StatefulSet workload yaml")
            # StatefulSets give ordered pod names (pod-0, pod-1…) and stable DNS
            # via the headless Service — the key stateful behavioural semantics.
            # We use emptyDir instead of a PVC because KWOK has no storage
            # provisioner: a PVC would stay Pending and silently block HPA scaling.
            # emptyDir is instantiated by KWOK immediately, so autoscaling works
            # correctly while stateful pod identity semantics are preserved.
            return f"""apiVersion: v1
kind: Service
metadata:
  name: test-stateful-svc
  namespace: testbed
spec:
  clusterIP: None
  selector:
    app: test-stateful-app
---
apiVersion: apps/v1
kind: StatefulSet
metadata:
  name: test-statefulset
  namespace: testbed
spec:
  serviceName: test-stateful-svc
  replicas: {replicas}
  selector:
    matchLabels:
      app: test-stateful-app
  template:
    metadata:
      labels:
        app: test-stateful-app
      annotations:
        kwok.x-k8s.io/usage-cpu:    "{cpu_start}"
        kwok.x-k8s.io/usage-memory: "{mem_start}"
    spec:
      containers:
      - name: test-container
        image: nginx:latest
        resources:
          requests:
            cpu:    "{cpu_req}"
            memory: "{mem_req}"
          limits:
            cpu:    "{cpu_lim}"
            memory: "{mem_lim}"
        volumeMounts:
        - name: data
          mountPath: /data
      volumes:
      - name: data
        emptyDir: {{}}
"""
        else:
            log("applicationType=stateless → reading base_deployment.yaml (Deployment)")
            with open("base_deployment.yaml", "r") as f:
                template = f.read()
            return (
                template
                .replace(r"%cpuStart%",      cpu_start)
                .replace(r"%memoryStart%",   mem_start)
                .replace(r"%cpuRequest%",    cpu_req)
                .replace(r"%memoryRequest%", mem_req)
                .replace(r"%cpuLimit%",      cpu_lim)
                .replace(r"%memoryLimit%",   mem_lim)
                .replace(r"%replicas%",      str(replicas))
            )

    # Main method to orchestrate the deployment process
    def main(self):
        log("Creating deployment yaml")
        workload_yaml = self._build_workload_yaml()

        if self.config["deployment"].get("externalInfrastructure", "") != "":
            self.external_infrastructure.available = True
            self.external_infrastructure.isProvided = True

        with open("deployment.yaml", "w") as file:
            file.write(workload_yaml)

        timeframe = self.config["workRequests"]["timeframe"]
        num_requests = self.config["workRequests"]["requests"]

        has_autoscaler = False
        fi_config = self.config.get("failureInjection") or {}
        apply_chaos_stage = False
        if fi_config:
            # Generate failure_stage.yaml now, before the cluster exists, so it's ready
            # to apply the moment the cluster is up — BEFORE pods are deployed.
            self.__apply_kwok_stage(fi_config)
            apply_chaos_stage = True

        if self.config.get("autoscaler", "") != "":
            has_autoscaler = True
            if self.config["autoscaler"]["type"] == "vpa":
                log("Setting up VPA config")
                self.setup_vpa_config()
                self.kwok_manager.create_default_kwok_cluster(as_type="vpa", apply_chaos_stage=apply_chaos_stage)
            elif self.config["autoscaler"]["type"] == "hpa":
                log("Setting up HPA config")
                self.setup_hpa_config()
                self.kwok_manager.create_default_kwok_cluster(as_type="hpa", apply_chaos_stage=apply_chaos_stage)
            elif self.config["autoscaler"]["type"] == "custom":
                self.kwok_manager.create_default_kwok_cluster(as_type="custom", apply_chaos_stage=apply_chaos_stage)
        else:
            self.kwok_manager.create_default_kwok_cluster(as_type="none", apply_chaos_stage=apply_chaos_stage)

        log("Deploying deployment")
        os_cmd("kwokctl kubectl apply -f deployment.yaml -n testbed")

        if has_autoscaler:
            log("Deploying autoscaler")
            os_cmd("kwokctl kubectl apply -f autoscaler.yaml -n testbed")
        else:
            log("No autoscaler specified, skipping")

        log("Waiting for metric server to collect at least 2 polls of data (30s)")
        time.sleep(30)

        log(f"Starting situation of {num_requests} over {timeframe} seconds")
        # input(">")

        self.run_situation(timeframe, num_requests)

        log("Simulation finished, press ENTER when you want to clean up")
        input(">")

        self.kwok_manager.destroy_kwok_cluster()
        log("Finished cleanup")


# Startup Checks and Main Entrypoint
def check_valid_installation():
    """
    Checks that go, kwokctl and the custom metrics usage definition are all installed
    """
    try:
        go_version = os_cmd("go version").split("version")[1].split(" ")[1]
    except IndexError:
        log_startup(
            "You do not have GO installed. A GO version of >= 1.23.3 is required to use KAT."
        )
        exit(1)

    if go_version < "1.23.3":
        log_startup("A GO version of >= 1.23.3 is required to use KAT.")
        exit(1)
    else:
        log_startup("GO version is valid")

    try:
        kwokctl_version = os_cmd("kwokctl --version").split("version")[1].split(" ")[1]
    except IndexError:
        log_startup(
            "You do not have kwokctl installed. A kwokctl version of >=v0.6.0 is required to use KAT."
        )
        log_startup(
            "Please install it using the instructions provided at https://kwok.sigs.k8s.io/docs/user/installation/"
        )

    if kwokctl_version < "v0.6.0":
        log_startup("A kwokctl version of >= v0.6.0 is required to use KAT")
        log_startup(
            "Please install it using the instructions provided at https://kwok.sigs.k8s.io/docs/user/installation/"
        )
    else:
        log_startup("kwokctl version is valid")

    if not os.path.exists("metrics-usage.yaml"):
        log_startup("Custom metrics usage does not exist, creating now...")
        url = f"https://github.com/kubernetes-sigs/kwok/releases/download/{kwokctl_version}/metrics-usage.yaml"

        # Try curl first (works on macOS), then wget (works on Linux)
        success = False
        try:
            # Try curl
            result = subprocess.run(
                ["curl", "-L", "-o", "metrics-usage.yaml", url],
                capture_output=True,
                timeout=30,
            )
            if result.returncode == 0 and os.path.exists("metrics-usage.yaml"):
                success = True
        except (FileNotFoundError, subprocess.TimeoutExpired):
            pass

        if not success:
            try:
                # Fall back to wget
                result = subprocess.run(["wget", url], capture_output=True, timeout=30)
                if result.returncode == 0 and os.path.exists("metrics-usage.yaml"):
                    success = True
            except (FileNotFoundError, subprocess.TimeoutExpired):
                pass

        if not success or not os.path.exists("metrics-usage.yaml"):
            log_startup(
                "Could not create metrics usage yaml file. Please download it with one of the following commands:"
            )
            log_startup(f"curl -L -o metrics-usage.yaml {url}")
            log_startup(f"wget {url}")
            log_startup("If that fails, use this command as a backup:")
            log_startup(
                f"curl -L -o metrics-usage.yaml https://github.com/kubernetes-sigs/kwok/releases/download/v0.6.0/metrics-usage.yaml"
            )
            exit(1)
        else:
            log_startup("Successfully created custom metrics usage")
    log_startup("metrics-usage.yaml is valid")




if __name__ == "__main__":
    log_startup("Checking environment...")
    check_valid_installation()

    if len(sys.argv) >= 2:
        # Breakdown shortcut 
        if sys.argv[1] == "breakdown":
            log("Detected breakdown request of any existing cluster...")
            os_cmd("kwokctl stop cluster")
            os_cmd("kwokctl delete cluster")
            log("Breakdown complete")
            exit(1)

        # BPMN Pipeline Bridge
        # If the first argument is a .bpmn file, run the BPMN → OWL → YAML
        # pipeline automatically, then continue with the generated YAML config.
        # Usage:  python3 KAT.py Periodic_Job.bpmn
        #         python3 KAT.py Failure_Injection_Scenario_A.bpmn
        if sys.argv[1].endswith('.bpmn'):
            log_startup(f"BPMN file detected: {sys.argv[1]}")
            log_startup("Running BPMN → OWL → YAML pipeline...")
            try:
                from kat_pipeline import run_pipeline
                yaml_path = run_pipeline(sys.argv[1])
            except ImportError as e:
                log_startup(
                    f"Error: Could not import kat_pipeline.py — make sure it is "
                    f"in the same directory as KAT.py.\n  {e}"
                )
                exit(1)
            except Exception as e:
                log_startup(f"Pipeline failed: {e}")
                exit(1)

            log_startup(f"Pipeline complete. Loading generated config: {yaml_path}")
            # Replace the .bpmn argument with the generated .yaml path so that
            # get_config_path() picks it up normally below.
            sys.argv[1] = yaml_path

    log_startup("Starting KAT...")

    kat = KAT()

    kat.main()
