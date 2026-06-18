# KAT — Kubernetes Autoscaler Testbed
### COMP-6035 Final Project

A research testbed for evaluating **Horizontal Pod Autoscaler (HPA)** and **Vertical Pod Autoscaler (VPA)** behaviours under simulated Kubernetes workloads. It leverages [KWOK](https://kwok.sigs.k8s.io/) as a lightweight cluster simulator.

This project introduces an automated **BPMN → OWL-S → YAML** pipeline, allowing researchers to model complex load scenarios as visual, semantic workflows, enabling reproducible autoscaler experiments without the need for expensive physical infrastructure.

---

## 🏗️ Architecture Overview

```text
 ┌─────────────────────────────────────────────────────────────┐
 │                    BPMN → OWL → YAML Pipeline               │
 │                                                             │
 │  workflow.bpmn ──▶ bpmn_to_owl.py ──▶ .owl                 │
 │                                         │                   │
 │                                    owl_to_yaml.py           │
 │                                         │                   │
 │                                    config.yaml  ◀────────── │── (or hand-written v1.0)
 └─────────────────────────────────────────────────────────────┘
                              │
                         KAT.py (experiment engine)
                              │
          ┌───────────────────┼───────────────────┐
          │                   │                   │
   KWOK cluster         metrics.json         deployment.yaml
   (simulated)          (results)            autoscaler.yaml
          │
   ┌──────┴──────────────────────────┐
   │  matrix.py  │  costctl.py       │
   │  (scoring)  │  (cloud costs)    │
   └─────────────────────────────────┘
```

---

## 🚀 Quick Start

### 1. Prerequisites
- Python 3.10+
- [`kwokctl`]([https://kwok.sigs.k8s.io/docs/user/install/](https://kwok.sigs.k8s.io/docs/user/install/)) and `kubectl`
- Go (required only for VPA experiments to build VPA components from source)
- `pip install pyyaml jsonschema`

### 2. Running an Experiment
You can run an experiment directly from a visual BPMN model or a compiled YAML configuration file.

```bash
# Option A: Run the full BPMN → YAML pipeline, then immediately execute the experiment
python3 KAT.py Options/BPMN-Pipeline/Scenario/FloodedFrontEnd/HPA/Flooded_Frontend_hpa.bpmn

# Option B: Run an experiment from an already compiled YAML config
python3 KAT.py config.yaml

# Option C: Compile a BPMN to YAML without running the experiment
python3 kat_pipeline.py workflow.bpmn --output-dir pipeline_output/
```

---

## 📊 Post-Experiment Analysis

Once `KAT.py` finishes, it generates metrics JSON files and high-fidelity PNG charts. You can run further analytics on these outputs:

### HPA vs VPA Scoring Matrix
Compare the performance of HPA and VPA for a specific scenario. Outputs a normalised weighted score table to declare an optimal autoscaler based on response time, waste, and power consumption.
```bash
python3 matrix.py results/MyScenario_HPA.json results/MyScenario_VPA.json
```

### Cloud Cost Estimation
Simulate 730-hour monthly cloud infrastructure costs across **AWS, GCP, and Azure** (On-Demand and Spot instances) based on the exact resource usage from your simulation.
```bash
python3 costctl.py results/MyScenario_HPA.json
```

---

## ⚙️ The BPMN Pipeline & Extension Elements
To embed experiment parameters directly into your Camunda Modeler BPMN files, add `kat:` extension elements to process tasks or the process root. The pipeline automatically parses these into the final YAML:

```xml
<bpmn:extensionElements>
  <kat:resource cpuRequest="75m" cpuLimit="300m" memoryRequest="200Mi" memoryLimit="800Mi"/>

  <kat:autoscaler type="hpa" hpaMinReplicas="2" hpaMaxReplicas="10" hpaCPUAverage="70"/>

  <kat:workload distribution="random" timeframe="180" requests="500"/>

  <kat:failure rate="0.1" interval="60" type="pod-delete"/>
</bpmn:extensionElements>
```

*(Note: The pipeline also supports a reverse path. Run `python3 yaml_to_bpmn.py config.yaml` to reconstruct a BPMN diagram from a YAML file and generate a fidelity report).*

---

## 🧪 Included Scenarios
The repository includes five pre-configured operational scenarios, fully modelled in BPMN (`Options/BPMN-Pipeline/Scenario/`):

1. **Flooded Frontend:** High random request surge (DDoS-like); tests scale-out speed under saturation.
2. **Missing Infrastructure:** External dependency drops mid-experiment; tests resilience and graceful degradation.
3. **Periodic Batch Job:** Predictable burst workload; tests reaction lag and idle cost efficiency.
4. **Failure Injection:** Chaos testing (pods repeatedly deleted); measures recovery speed and capacity gaps.
5. **Rolling Deployment:** Pods cycle during a simulated version upgrade; tests autoscaler interference.

---

## 📁 Project Structure

| File / Directory | Description |
|---|---|
| **`KAT.py`** | Main experiment engine — orchestrates templates, applies configs to KWOK, and runs simulated traffic. |
| **`kat_pipeline.py`** | Pipeline orchestrator (`bpmn_to_owl.py` → `owl_to_yaml.py`). |
| **`matrix.py`** | Post-experiment mathematical scoring and decision matrix generator. |
| **`costctl.py`** | Multi-cloud financial cost estimator. |
| **`yaml_to_bpmn.py`** | Reverse pipeline for diagram reconstruction and fidelity testing. |
| **`kat_schema.json`** | JSON Schema (draft-07) used to strictly validate all config YAMLs on load. |
| **`*base.yaml`** | Core templates (Deployment, HPA, VPA) that `KAT.py` fills with parameters at runtime. |
| `Options/` | Contains all baseline manual configs (v1.0) and the new BPMN pipeline scenarios (v2.0). |