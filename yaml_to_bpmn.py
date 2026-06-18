"""
Author: Seanavchattopadhyay

yaml_to_bpmn.py — YAML → BPMN Reconstruction + Fidelity Matrix

Reads a KAT YAML file (produced by the BPMN→OWL→YAML pipeline) and:
  1. Reconstructs a valid BPMN 2.0 XML file from the process/construct data
  2. Prints a fidelity matrix showing what was FULL / PARTIAL / LOST / GAINED
     through the BPMN → OWL-S → YAML transformation

Usage:
    python3 yaml_to_bpmn.py <input.yaml>              # write .bpmn + print matrix
    python3 yaml_to_bpmn.py <input.yaml> --matrix     # matrix only
    python3 yaml_to_bpmn.py <input.yaml> --bpmn-only  # write .bpmn only
    python3 yaml_to_bpmn.py <input.yaml> -o out.bpmn  # custom output path


"""
## Standard library imports
import yaml
import sys
import argparse
import os
from typing import Dict, List, Optional


# Fidelity catalogue  (category, bpmn_construct, yaml_field, status, notes)
# status: FULL / PARTIAL / LOST / GAINED
FIDELITY_CATALOGUE = [
    ("Events",
     "startEvent",
     "processes[type=event, name~Start]",
     "FULL",
     "ID and name preserved; directly reconstructable"),

    ("Events",
     "endEvent",
     "processes[type=event, name~End]",
     "FULL",
     "ID and name preserved; directly reconstructable"),

    ("Events",
     "intermediateCatchEvent (timer)",
     "processes[type=activity]  ← downgraded",
     "PARTIAL",
     "Timer semantics lost; reconstructed as plain serviceTask with same name"),

    ("Events",
     "intermediateCatchEvent (message/signal)",
     "bpmn.flowElements.events[type=intermediateCatchEvent]",
     "PARTIAL",
     "Event type and kind (message/signal/timer) stored in OWL layer; event definitions reconstructed in lossless mode"),

    ("Tasks",
     "serviceTask",
     "processes[type=activity]",
     "FULL",
     "ID, name, controlFlow annotation all preserved"),

    ("Tasks",
     "task (generic)",
     "processes[type=activity]",
     "FULL",
     "Reconstructed as serviceTask (same semantics for simulation)"),

    ("Tasks",
     "userTask / scriptTask / businessRuleTask",
     "processes[type=activity]  ← type erased",
     "PARTIAL",
     "Sub-type not tracked in OWL; all reconstructed as serviceTask"),

    ("Tasks",
     "subProcess / callActivity",
     "bpmn.flowElements.tasks[type=subProcess|callActivity]",
     "PARTIAL",
     "Type and id stored in OWL layer; nested elements preserved in lossless bpmn block"),

    ("Gateways",
     "exclusiveGateway (XOR)",
     "processes[type=gateway, gatewayType=exclusive]",
     "FULL",
     "Type, ID, conditions all preserved; OWL-S If-Then-Else generated"),

    ("Gateways",
     "parallelGateway (AND)",
     "processes[type=gateway, gatewayType=parallel]",
     "FULL",
     "Type and branches preserved; OWL-S Split/Split+Join generated"),

    ("Gateways",
     "inclusiveGateway (OR)",
     "processes[type=gateway, gatewayType=inclusive]",
     "PARTIAL",
     "Tag preserved but OWL-S uses If-Then-Else (OR semantics partially lost)"),

    ("Gateways",
     "eventBasedGateway",
     "bpmn.flowElements.gateways[gatewayType=eventBasedGateway]",
     "FULL",
     "Recognised gateway type; edges classified as conditional; OWL-S If-Then-Else generated"),

    ("Flows",
     "sequenceFlow (sequential)",
     "processes[].precedes + controlFlow=sequential",
     "FULL",
     "Source→target edge fully preserved"),

    ("Flows",
     "sequenceFlow (conditional, named)",
     "processes[].condition + controlFlow=conditional",
     "FULL",
     "Flow name label (e.g. 'Yes') preserved in OWL and YAML"),

    ("Flows",
     "sequenceFlow (loop back-edge)",
     "controlConstructs[Repeat-While] + controlFlow=loop",
     "FULL",
     "Detected via Kahn's topological sort; OWL-S Repeat-While emitted"),

    ("Flows",
     "sequenceFlow (parallel branch)",
     "controlConstructs[Split] + controlFlow=parallel",
     "FULL",
     "Parallel branches preserved; OWL-S Split+Join emitted"),

    ("Flows",
     "conditionExpression (FEEL/XPath body)",
     "processes[].condition  ← label only",
     "PARTIAL",
     "Only the flow name survives (e.g. 'Yes'); expression body =expr lost"),

    ("Diagram",
     "BPMNDiagram / BPMNShape / BPMNEdge (layout)",
     "— not captured",
     "LOST",
     "All x/y coordinates lost; reconstructed BPMN has no diagram section"),

    ("OWL-S (NEW)",
     "owls:Sequence",
     "controlConstructs[owlsType=Sequence]",
     "GAINED",
     "Not in original BPMN — added; sequential chain formally modelled"),

    ("OWL-S (NEW)",
     "owls:If-Then-Else",
     "controlConstructs[owlsType=If-Then-Else]",
     "GAINED",
     "Not in original BPMN — added; XOR gateway mapped to OWL-S 1.2 construct"),

    ("OWL-S (NEW)",
     "owls:Repeat-While",
     "controlConstructs[owlsType=Repeat-While]",
     "GAINED",
     "Not in original BPMN — added; loop back-edge mapped to OWL-S iterate"),

    ("OWL-S (NEW)",
     "owls:Split / owls:Split-Join",
     "controlConstructs[owlsType=Split]",
     "GAINED",
     "Not in original BPMN — added; AND gateway mapped to OWL-S parallel"),

    ("Extensions",
     "kat:resource (cpu/memory limits)",
     "deployment.*",
     "FULL",
     "All 6 resource parameters preserved and reconstructable"),

    ("Extensions",
     "kat:workload (distribution, requests, etc.)",
     "workRequests.*",
     "FULL",
     "All workload parameters preserved and reconstructable"),

    ("Extensions",
     "kat:autoscaler (process-level)",
     "autoscaler.*",
     "PARTIAL",
     "Values preserved in YAML; origin (process vs task) not tracked in OWL"),

    ("Extensions",
     "kat:failure (rate, interval, type)",
     "failureInjection.*",
     "FULL",
     "All failure params preserved if present"),

    ("Extensions",
     "kat:taskDefinition / kat:config (job worker)",
     "deployment.* + bpmn.flowElements.tasks[].type",
     "FULL",
     "kat: extensions replace Zeebe; type, retries, retryDelay and config all preserved"),

    ("Metadata",
     "process id + name",
     "title (partial)",
     "PARTIAL",
     "Process name→YAML title; original process/@id not preserved"),

    ("Metadata",
     "isExecutable",
     "\u2014 not captured",
     "LOST",
     "Reconstructed BPMN always writes isExecutable='true'"),

    ("Metadata",
     "targetNamespace",
     "\u2014 not captured",
     "PARTIAL",
     "Reconstructed using KAT default namespace, not original value"),

    ("Metadata",
     "definitions id / exporter / exporterVersion",
     "\u2014 not captured",
     "LOST",
     "BPMN definitions attributes not preserved by OWL-S pipeline"),
]

# Lossless-schema overrides 
# When the YAML has a full bpmn.processes[].flowElements block (dual-section
# lossless schema), these entries change status because the information was
# preserved in the bpmn: block and is now faithfully re-emitted.
LOSSLESS_OVERRIDES: dict = {
    # element name (must match FIDELITY_CATALOGUE[1]) → (new_status, new_notes)
    "conditionExpression (FEEL/XPath body)": (
        "FULL",
        "Stored in bpmn.sequenceFlows[].conditionExpression; "
        "emitted as <bpmn:conditionExpression> child element",
    ),
    "BPMNDiagram / BPMNShape / BPMNEdge (layout)": (
        "FULL",
        "Exact x/y coords, shape IDs and edge waypoints preserved "
        "in bpmn.diagram block; reconstructed 1:1",
    ),
    "userTask / scriptTask / businessRuleTask": (
        "FULL",
        "Exact original BPMN type tag stored in "
        "bpmn.flowElements.tasks[].type and used in reconstruction",
    ),
    "process id + name": (
        "FULL",
        "Exact process id and name from bpmn.processes[].id / .name",
    ),
    "isExecutable": (
        "FULL",
        "bpmn.processes[].isExecutable preserved from original BPMN",
    ),
    "targetNamespace": (
        "FULL",
        "Exact value from bpmn.definitions.targetNamespace",
    ),
    "definitions id / exporter / exporterVersion": (
        "FULL",
        "Exact values from bpmn.definitions.*; "
        "id, targetNamespace, exporter, exporterVersion all preserved",
    ),
    "intermediateCatchEvent (message/signal)": (
        "FULL",
        "Exact tag, event kind (message/signal/timer), and event definitions "
        "all stored in bpmn.flowElements.events and reconstructed verbatim",
    ),
    "subProcess / callActivity": (
        "FULL",
        "Type tag and calledElement stored in bpmn.flowElements.tasks; "
        "nested sub-process structure preserved in the raw bpmn block",
    ),
}

STATUS_EMOJI = {
    'FULL':    '✅ FULL',
    'PARTIAL': '⚠️  PARTIAL',
    'LOST':    '❌ LOST',
    'GAINED':  '🔵 GAINED',
}



# BPMN XML reconstruction

class YAMLToBPMN:
    """Reconstructs a BPMN 2.0 XML document from a KAT pipeline YAML."""

    GW_TAG = {
        'exclusive': 'bpmn:exclusiveGateway',
        'parallel':  'bpmn:parallelGateway',
        'inclusive': 'bpmn:inclusiveGateway',
    }

    # Initialization and YAML parsing
    def __init__(self, yaml_path: str):
        self.yaml_path = yaml_path
        with open(yaml_path) as f:
            self.config = yaml.safe_load(f)
        self.bpmn_block  = self.config.get('bpmn', {})
        self.constructs  = self.bpmn_block.get('controlConstructs', [])
        self.deployment  = self.config.get('deployment', {})
        self.workload    = self.config.get('workRequests', {})
        self.autoscaler  = self.config.get('autoscaler', {})
        self.failure     = self.config.get('failureInjection')
        self._flow_n     = 0
        self._prebuilt_flows: Optional[List[dict]] = None
        self._diagram_positions: Optional[dict]    = None

        raw_procs = self.bpmn_block.get('processes', [])

        # Structured / lossless format: bpmn.processes[].flowElements.{events,tasks,gateways}
        if raw_procs and isinstance(raw_procs, list) and raw_procs[0].get('flowElements'):
            flat: List[dict] = []
            preflows: List[dict] = []
            for proc in raw_procs:
                fe = proc.get('flowElements', {})
                for ev in fe.get('events', []):
                    # origType = the exact BPMN tag (startEvent, endEvent, etc.)
                    flat.append({**ev, 'origType': ev.get('type', 'startEvent'), 'type': 'event'})
                for tk in fe.get('tasks', []):
                    flat.append({**tk, 'origType': tk.get('type', 'serviceTask'), 'type': 'activity'})
                for gw in fe.get('gateways', []):
                    gtype_raw = gw.get('type', 'exclusiveGateway')
                    gtype = (gtype_raw.replace('exclusiveGateway', 'exclusive')
                                     .replace('parallelGateway',  'parallel')
                                     .replace('inclusiveGateway', 'inclusive'))
                    flat.append({**gw, 'origType': gtype_raw, 'type': 'gateway', 'gatewayType': gtype})
                for sf in proc.get('sequenceFlows', []):
                    preflows.append({
                        'id':   sf.get('id', f'Flow_{len(preflows)+1:03d}'),
                        'src':  sf.get('sourceRef', ''),
                        'tgt':  sf.get('targetRef', ''),
                        'name': str(sf.get('conditionExpression', ''))
                                if sf.get('conditionExpression') else '',
                    })
            self.processes = flat
            self._prebuilt_flows = preflows

            # Store original process / definitions metadata for lossless header
            self._lossless_defs   = self.bpmn_block.get('definitions', {})
            self._lossless_proc   = raw_procs[0] if raw_procs else {}  # first process
            self._lossless_procs  = raw_procs   # all processes

            # Re-use existing diagram coordinates (exact original positions)
            diagram = self.bpmn_block.get('diagram', {})
            if diagram:
                pos: dict = {}
                edge_wps: dict = {}  # flow_id → [{x,y}, ...]
                edge_ids: dict = {}  # flow_id → original shape id
                for plane in diagram.get('planes', []):
                    for shape in plane.get('shapes', []):
                        b  = shape.get('bounds', {})
                        ni = shape.get('bpmnElement', '')
                        si = shape.get('id', '')
                        if ni and b:
                            pos[ni] = (
                                int(float(b.get('x', 0))),
                                int(float(b.get('y', 0))),
                                int(float(b.get('width', 100))),
                                int(float(b.get('height', 80))),
                                si,   # original shape element id
                            )
                    for edge in plane.get('edges', []):
                        be = edge.get('bpmnElement', '')
                        ei = edge.get('id', '')
                        wps = edge.get('waypoints', [])
                        if be:
                            edge_wps[be] = wps
                            edge_ids[be] = ei
                if pos:
                    self._diagram_positions = pos
                    self._edge_waypoints = edge_wps
                    self._edge_ids       = edge_ids

        # KAT pipeline / owls format: flat list with type=event/activity/gateway
        else:
            self.processes = raw_procs
            self._lossless_defs  = {}
            self._lossless_proc  = {}
            self._lossless_procs = []

        # Also check owls.processes for flat KAT list when bpmn is structured
        owls_block          = self.config.get('owls', {})
        self._owls_block    = owls_block
        self._owls_procs    = owls_block.get('processes', [])
        self._owls_constructs = owls_block.get('controlConstructs', [])
        # Prefer owls constructs; fall back to bpmn.controlConstructs
        self.constructs = (self._owls_constructs or
                           self.bpmn_block.get('controlConstructs', []))
        # Edge waypoints / IDs (set in structured path above; init here for KAT path)
        if not hasattr(self, '_edge_waypoints'):
            self._edge_waypoints: dict = {}
        if not hasattr(self, '_edge_ids'):
            self._edge_ids: dict = {}


    # Helpers for reconstruction
    def _fid(self) -> str:
        self._flow_n += 1
        return f'Flow_{self._flow_n:03d}'

    # Strips 'bpmn:' prefix if present, for cleaner IDs and names
    def _bare(self, s: str) -> str:
        return s.replace('bpmn:', '').strip() if s else ''

    # node elements 

    # For events, use stored origType if present; otherwise guess start vs end by name
    def _event_xml(self, proc: dict) -> List[str]:
        bare = self._bare(proc['id'])
        name = proc.get('name', bare)
        is_end = 'end' in bare.lower() or 'end' in name.lower()
        tag = 'bpmn:endEvent' if is_end else 'bpmn:startEvent'
        return [f'    <{tag} id="{bare}" name="{name}"/>']

    # For activities, we create a serviceTask element with optional extension elements for resource/workload/failure config; if this is the primary activity and no per-node extensions are set, we use global config values
    def _activity_xml(self, proc: dict, is_primary: bool) -> List[str]:
        bare = self._bare(proc['id'])
        name = proc.get('name', bare)
        lines = [f'    <bpmn:serviceTask id="{bare}" name="{name}">',
                 '      <bpmn:extensionElements>']
        if is_primary and self.deployment:
            d = self.deployment
            lines.append(
                f'        <kat:resource'
                f' cpuStart="{d.get("cpuStart","10m")}"'
                f' memoryStart="{d.get("memoryStart","100Mi")}"'
                f' cpuRequest="{d.get("cpuRequest","50m")}"'
                f' cpuLimit="{d.get("cpuLimit","100m")}"'
                f' memoryRequest="{d.get("memoryRequest","200Mi")}"'
                f' memoryLimit="{d.get("memoryLimit","400Mi")}"/>'
            )
        if is_primary and self.workload:
            w = self.workload
            lines.append(
                f'        <kat:workload'
                f' distribution="{w.get("distribution","uniform")}"'
                f' timeframe="{w.get("timeframe",300)}"'
                f' requests="{w.get("requests",400)}"'
                f' workProcessTime="{w.get("workProcessTime",6)}"'
                f' workProcessCPU="{w.get("workProcessCPU","10m")}"'
                f' workProcessMemory="{w.get("workProcessMemory","25Mi")}"/>'
            )
        if self.failure:
            fi = self.failure
            lines.append(
                f'        <kat:failure'
                f' rate="{fi.get("failureRate",0.3)}"'
                f' interval="{fi.get("failureInterval",60)}"'
                f' type="{fi.get("failureType","pod-delete")}"/>'
            )
        lines += ['      </bpmn:extensionElements>', '    </bpmn:serviceTask>']
        return lines

    # For gateways, use stored gatewayType if present; otherwise default to exclusiveGateway
    def _gateway_xml(self, proc: dict) -> List[str]:
        bare = self._bare(proc['id'])
        name = proc.get('name', bare)
        tag  = self.GW_TAG.get(proc.get('gatewayType', 'exclusive'), 'bpmn:exclusiveGateway')
        return [f'    <{tag} id="{bare}" name="{name}"/>']

    # flow pre-computation

    # Computes all flows and incoming/outgoing maps, either from pre-extracted flows in structured format or by reconstructing from precedes/triggers in KAT format
    def _compute_all_flows(self):
        """
        Returns (flows, incoming_map, outgoing_map).
        flows        : [{'id', 'src', 'tgt', 'name'}, ...]
        incoming_map : {node_id: [flow_id, ...]}
        outgoing_map : {node_id: [flow_id, ...]}
        """
        inc: Dict[str, List[str]] = {}
        out: Dict[str, List[str]] = {}

        # Structured format: use pre-extracted flows directly
        if self._prebuilt_flows is not None:
            for f in self._prebuilt_flows:
                out.setdefault(f['src'], []).append(f['id'])
                inc.setdefault(f['tgt'], []).append(f['id'])
            return self._prebuilt_flows, inc, out

        # KAT pipeline format: reconstruct from precedes / triggers
        flows, seen = [], set()

        # Helper to add a flow and update maps, with deduplication
        def add(src, tgt, name=''):
            if (src, tgt) in seen:
                return
            seen.add((src, tgt))
            fid = self._fid()
            flows.append({'id': fid, 'src': src, 'tgt': tgt, 'name': name})
            out.setdefault(src, []).append(fid)
            inc.setdefault(tgt, []).append(fid)

        for proc in self.processes:
            src = self._bare(proc['id'])
            if proc.get('precedes'):
                add(src, self._bare(proc['precedes']))
            if proc.get('triggers'):
                triggers = proc['triggers'] if isinstance(proc['triggers'], list) else [proc['triggers']]
                cond = proc.get('condition', '')
                for i, tgt_raw in enumerate(triggers):
                    add(src, self._bare(tgt_raw), cond if (i == 0 and cond) else 'No')

        for c in self.constructs:
            if c.get('owlsType') == 'Repeat-While' and c.get('whileProcess'):
                wp = self._bare(c['whileProcess'])
                for ite in self.constructs:
                    if ite.get('owlsType') == 'If-Then-Else' and self._bare(ite.get('else', '')) == wp:
                        then_bare = self._bare(ite.get('then', ''))
                        gw = next(
                            (p for p in self.processes
                             if p.get('type') == 'gateway' and
                             any(self._bare(t) == then_bare for t in (p.get('triggers') or []))),
                            None
                        )
                        if gw:
                            add(self._bare(gw['id']), wp, c.get('whileCondition', 'No'))
        return flows, inc, out

    # auto-layout (BFS rank assignment, LR)

    # Computes node positions for BPMNDiagram layout, preferring original diagram coordinates if available, otherwise using a BFS rank-based layout.
    def _auto_layout(self, flows):
        """
        Returns {node_id: (x, y, width, height)} for every process node.
        Prefers original YAML diagram coordinates; falls back to BFS rank layout.
        """
        # If structured format preserved diagram positions, reuse them exactly
        if self._diagram_positions:
            # Fill in any missing nodes with BFS positions
            all_ids = [self._bare(p['id']) for p in self.processes]
            missing = [nid for nid in all_ids if nid not in self._diagram_positions]
            if not missing:
                return self._diagram_positions
            # Merge with BFS-computed positions for anything not in diagram
            bfs = self._bfs_layout(flows)
            return {**bfs, **self._diagram_positions}

        return self._bfs_layout(flows)

    # BFS rank assignment (left-to-right) layout.
    def _bfs_layout(self, flows):
        """BFS rank assignment (left-to-right) layout."""
        from collections import deque

        all_ids = [self._bare(p['id']) for p in self.processes]
        adj: Dict[str, List[str]] = {}
        for f in flows:
            adj.setdefault(f['src'], []).append(f['tgt'])

        ## Helper to determine node size based on type; used for layout spacing
        def _size(nid):
            proc = next((p for p in self.processes if self._bare(p['id']) == nid), {})
            t = proc.get('type', '')
            if t == 'event':   return (36, 36)
            if t == 'gateway': return (50, 50)
            return (120, 80)

        # BFS from start nodes
        starts = [self._bare(p['id']) for p in self.processes
                  if p.get('type') == 'event'
                  and 'end' not in (p.get('name', '') + p['id']).lower()]
        if not starts:
            starts = [all_ids[0]] if all_ids else []

        rank: Dict[str, int] = {}
        queue: deque = deque()
        for s in starts:
            rank[s] = 0
            queue.append(s)

        visited = set(starts)
        while queue:
            node = queue.popleft()
            for nxt in adj.get(node, []):
                new_rank = rank[node] + 1
                if rank.get(nxt, -1) < new_rank:
                    rank[nxt] = new_rank
                if nxt not in visited:
                    visited.add(nxt)
                    queue.append(nxt)

        for nid in all_ids:
            if nid not in rank:
                rank[nid] = 0

        rank_rows: Dict[int, List[str]] = {}
        for nid in all_ids:
            rank_rows.setdefault(rank[nid], []).append(nid)

        V_GAP, H_GAP = 40, 70
        rank_total_h = {r: sum(_size(n)[1] for n in ns) + V_GAP * (len(ns) - 1)
                        for r, ns in rank_rows.items()}
        max_h = max(rank_total_h.values(), default=200)

        # x positions (cumulative)
        x_starts: Dict[int, int] = {}
        curr_x = 60
        for r in sorted(rank_rows):
            x_starts[r] = curr_x
            curr_x += max(_size(n)[0] for n in rank_rows[r]) + H_GAP

        positions: Dict[str, tuple] = {}
        for r, ns in rank_rows.items():
            total_h = rank_total_h[r]
            curr_y = (max_h - total_h) // 2 + 80
            for nid in ns:
                w, h = _size(nid)
                positions[nid] = (x_starts[r], curr_y, w, h)
                curr_y += h + V_GAP

        return positions


    # assemble Camunda-compatible BPMN document (lossless path) 

    # Main method to generate BPMN XML string; uses lossless header and node/flow reconstruction
    def to_bpmn_string(self) -> str:
        stem  = os.path.splitext(os.path.basename(self.yaml_path))[0]
        title = self.config.get('title', stem)

        # Lossless header from bpmn.definitions / process metadata 
        defs     = self._lossless_defs
        lp       = self._lossless_proc
        proc_id  = lp.get('id', stem)
        proc_nm  = lp.get('name', title)
        proc_exe = str(lp.get('isExecutable', 'true'))
        def_id   = defs.get('id', f'Reconstructed_{stem}')
        tgt_ns   = defs.get('targetNamespace', 'http://kent.ac.uk/kat/bpmn')
        exporter      = defs.get('exporter', '')
        exporterVer   = defs.get('exporterVersion', '')
        exporter_attr = ''
        if exporter:
            exporter_attr = f'\n    exporter="{exporter}"'
        if exporterVer:
            exporter_attr += f'\n    exporterVersion="{exporterVer}"'

        # Pre-compute flows so we can build incoming/outgoing maps
        flows, inc_map, out_map = self._compute_all_flows()
        positions = self._auto_layout(flows)

        # Helper to generate incoming/outgoing XML elements for a given node ID
        def _inc(nid):
            return ''.join(f'\n      <bpmn:incoming>{fid}</bpmn:incoming>'
                           for fid in inc_map.get(nid, []))

        # Helper to generate incoming/outgoing XML elements for a given node ID
        def _out(nid):
            return ''.join(f'\n      <bpmn:outgoing>{fid}</bpmn:outgoing>'
                           for fid in out_map.get(nid, []))

        lines = [
            '<?xml version="1.0" encoding="UTF-8"?>',
            '<!-- Reconstructed by yaml_to_bpmn.py (lossless round-trip) -->',
            '<bpmn:definitions',
            '    xmlns:bpmn="http://www.omg.org/spec/BPMN/20100524/MODEL"',
            '    xmlns:bpmndi="http://www.omg.org/spec/BPMN/20100524/DI"',
            '    xmlns:dc="http://www.omg.org/spec/DD/20100524/DC"',
            '    xmlns:di="http://www.omg.org/spec/DD/20100524/DI"',
            '    xmlns:kat="http://kent.ac.uk/kat#"',
            f'    id="{def_id}"',
            f'    targetNamespace="{tgt_ns}"{exporter_attr}>',
            '',
            f'  <bpmn:process id="{proc_id}" name="{proc_nm}" isExecutable="{proc_exe}">',
            '',
        ]

        # Process-level kat:autoscaler extension
        proc_ext = lp.get('extensionElements', {})
        if not proc_ext and self.autoscaler:
            proc_ext = {'autoscaler': {k: str(v) for k, v in self.autoscaler.items()}}
        if proc_ext:
            lines.append('    <bpmn:extensionElements>')
            for kat_tag, attrs in proc_ext.items():
                if isinstance(attrs, dict):
                    attr_str = ' '.join(f'{k}="{v}"' for k, v in attrs.items())
                    lines.append(f'      <kat:{kat_tag} {attr_str}/>')
            lines.append('    </bpmn:extensionElements>')
            lines.append('')

        primary_activity = next((p for p in self.processes if p.get('type') == 'activity'), None)

        # Nodes with exact BPMN tags, inline incoming/outgoing
        for proc in self.processes:
            t   = proc.get('type')
            nid = self._bare(proc['id'])
            nm  = proc.get('name', nid)
            refs = _inc(nid) + _out(nid)
            # origType is the exact BPMN tag set in __init__ for lossless format
            orig = proc.get('origType', '')

            if t == 'event':
                # Use stored origType; fall back to start/end detection
                if orig in ('startEvent', 'endEvent', 'intermediateCatchEvent',
                            'intermediateThrowEvent', 'boundaryEvent'):
                    tag = f'bpmn:{orig}'
                else:
                    is_end = 'end' in nid.lower() or 'end' in nm.lower()
                    tag = 'bpmn:endEvent' if is_end else 'bpmn:startEvent'
                if refs:
                    lines.append(f'    <{tag} id="{nid}" name="{nm}">{refs}\n    </{tag}>')
                else:
                    lines.append(f'    <{tag} id="{nid}" name="{nm}"/>')

            elif t == 'activity':
                # Use stored origType; fall back to serviceTask
                if orig in ('task', 'serviceTask', 'userTask', 'scriptTask', 'manualTask',
                            'businessRuleTask', 'sendTask', 'receiveTask',
                            'callActivity', 'subProcess'):
                    task_tag = f'bpmn:{orig}'
                else:
                    task_tag = 'bpmn:serviceTask'

                # Gather extension elements: from node's own extensionElements OR global config
                is_primary = (proc is primary_activity)
                node_ext = proc.get('extensionElements', {})
                ext_lines = []

                if node_ext:
                    # Lossless path: emit exactly what was stored per-node
                    for kat_tag, attrs in node_ext.items():
                        if isinstance(attrs, dict):
                            attr_str = ' '.join(f'{k}="{v}"' for k, v in attrs.items())
                            ext_lines.append(f'        <kat:{kat_tag} {attr_str}/>')
                elif is_primary:
                    # KAT path: emit global config on the primary task
                    if self.deployment:
                        d = self.deployment
                        ext_lines.append(
                            f'        <kat:resource'
                            f' cpuStart="{d.get("cpuStart","10m")}"'
                            f' memoryStart="{d.get("memoryStart","100Mi")}"'
                            f' cpuRequest="{d.get("cpuRequest","50m")}"'
                            f' cpuLimit="{d.get("cpuLimit","100m")}"'
                            f' memoryRequest="{d.get("memoryRequest","200Mi")}"'
                            f' memoryLimit="{d.get("memoryLimit","400Mi")}"/>'
                        )
                    if self.workload:
                        w = self.workload
                        ext_lines.append(
                            f'        <kat:workload'
                            f' distribution="{w.get("distribution","uniform")}"'
                            f' timeframe="{w.get("timeframe",300)}"'
                            f' requests="{w.get("requests",400)}"'
                            f' workProcessTime="{w.get("workProcessTime",6)}"'
                            f' workProcessCPU="{w.get("workProcessCPU","10m")}"'
                            f' workProcessMemory="{w.get("workProcessMemory","25Mi")}"/>'
                        )
                    if self.failure:
                        fi = self.failure
                        ext_lines.append(
                            f'        <kat:failure'
                            f' rate="{fi.get("failureRate",0.3)}"'
                            f' interval="{fi.get("failureInterval",60)}"'
                            f' type="{fi.get("failureType","pod-delete")}"/>'
                        )

                lines.append(f'    <{task_tag} id="{nid}" name="{nm}">')
                if ext_lines:
                    lines += ['      <bpmn:extensionElements>'] + ext_lines + ['      </bpmn:extensionElements>']
                if refs:
                    lines.append(f'    {refs.strip()}')
                lines.append(f'    </{task_tag}>')

            elif t == 'gateway':
                # Use stored origType for exact tag
                if orig in ('exclusiveGateway', 'parallelGateway', 'inclusiveGateway',
                            'eventBasedGateway', 'complexGateway'):
                    gw_tag = f'bpmn:{orig}'
                else:
                    gw_tag = self.GW_TAG.get(proc.get('gatewayType', 'exclusive'), 'bpmn:exclusiveGateway')
                if refs:
                    lines.append(f'    <{gw_tag} id="{nid}" name="{nm}">{refs}\n    </{gw_tag}>')
                else:
                    lines.append(f'    <{gw_tag} id="{nid}" name="{nm}"/>')

            lines.append('')

        # Sequence flows — conditionExpression as child element 
        lines.append('    <!-- Sequence Flows -->')
        for f in flows:
            cond = f.get('name', '')
            if cond:
                lines.append(
                    f'    <bpmn:sequenceFlow id="{f["id"]}"'
                    f' sourceRef="{f["src"]}" targetRef="{f["tgt"]}">'
                )
                lines.append(f'      <bpmn:conditionExpression>{cond}</bpmn:conditionExpression>')
                lines.append('    </bpmn:sequenceFlow>')
            else:
                lines.append(
                    f'    <bpmn:sequenceFlow id="{f["id"]}"'
                    f' sourceRef="{f["src"]}" targetRef="{f["tgt"]}"/>'
                )

        lines += ['', '  </bpmn:process>', '']

        # bpmndi:BPMNDiagram — exact stored positions where available 
        # Use original plane bpmnElement (proc_id from YAML) not the filename stem
        bpmn_plane_elem = proc_id
        lines += [
            f'  <bpmndi:BPMNDiagram id="BPMNDiagram_{proc_id}">',
            f'    <bpmndi:BPMNPlane id="BPMNPlane_{proc_id}" bpmnElement="{bpmn_plane_elem}">',
        ]

        for proc in self.processes:
            nid = self._bare(proc['id'])
            pos = positions.get(nid)
            if not pos:
                continue
            x, y, w, h = pos[0], pos[1], pos[2], pos[3]
            # Use original shape id if available (5th element stored in __init__)
            shape_id = pos[4] if len(pos) > 4 else f'{nid}_di'
            t = proc.get('type', '')
            is_marker = (t == 'gateway')
            marker_attr = ' isMarkerVisible="true"' if is_marker else ''
            lines += [
                f'      <bpmndi:BPMNShape id="{shape_id}" bpmnElement="{nid}"{marker_attr}>',
                f'        <dc:Bounds x="{x}" y="{y}" width="{w}" height="{h}"/>',
                '      </bpmndi:BPMNShape>',
            ]

        for f in flows:
            fid      = f['id']
            edge_id  = self._edge_ids.get(fid, f'{fid}_di')
            wps      = self._edge_waypoints.get(fid, [])
            if not wps:
                # Fall back: compute straight-line waypoints from positions
                src_pos = positions.get(f['src'])
                tgt_pos = positions.get(f['tgt'])
                if src_pos and tgt_pos:
                    sx = src_pos[0] + src_pos[2]
                    sy = src_pos[1] + src_pos[3] // 2
                    tx = tgt_pos[0]
                    ty = tgt_pos[1] + tgt_pos[3] // 2
                    wps = [{'x': sx, 'y': sy}, {'x': tx, 'y': ty}]
            lines.append(f'      <bpmndi:BPMNEdge id="{edge_id}" bpmnElement="{fid}">')
            for wp in wps:
                lines.append(f'        <di:waypoint x="{int(wp["x"])}" y="{int(wp["y"])}"/>')
            lines.append('      </bpmndi:BPMNEdge>')

        lines += [
            '    </bpmndi:BPMNPlane>',
            '  </bpmndi:BPMNDiagram>',
            '',
            '</bpmn:definitions>',
        ]
        return '\n'.join(lines)


    ## Writes the generated BPMN XML string to the specified output path.
    def write_bpmn(self, out_path: str) -> None:
        with open(out_path, 'w') as f:
            f.write(self.to_bpmn_string())
        print(f"  ✓ Reconstructed BPMN → {out_path}")



# Fidelity matrix

# Prints a fidelity matrix comparing the BPMN elements and constructs present in the YAML against what can be represented in BPMN and OWL-S, with notes on any losses or gains.
def print_fidelity_matrix(yaml_path: str) -> None:
    with open(yaml_path) as f:
        config = yaml.safe_load(f)

    bpmn_block = config.get('bpmn', {})
    constructs = bpmn_block.get('controlConstructs', [])
    cfs        = bpmn_block.get('controlFlowSummary', {})
    cc_types   = {c.get('owlsType') for c in constructs}

    # detect which YAML format we're reading 
    flat_processes = bpmn_block.get('processes', [])

    # Helper to get names for display
    def _names(elements, fmt):
        if fmt == 'kat':
            return ", ".join(e.get("name", "?") for e in elements)
        elif fmt == 'structured':
            return ", ".join(e.get("id", "?") for e in elements) # Structured BPMN uses 'id' for display
        return ""

    # KAT pipeline format: flat list where each item has {'type': 'event'/'activity'/'gateway'}
    if flat_processes and isinstance(flat_processes, list) and flat_processes[0].get('type') in ('event', 'activity', 'gateway'):
        fmt = 'kat'
        events     = [p for p in flat_processes if p.get('type') == 'event']
        activities = [p for p in flat_processes if p.get('type') == 'activity']
        gateways   = [p for p in flat_processes if p.get('type') == 'gateway']
        seq_flows  = sum(1 for p in flat_processes if p.get('precedes') or p.get('triggers'))

    # Structured BPMN format: bpmn.processes[].flowElements.{events,tasks,gateways}
    elif flat_processes and isinstance(flat_processes, list) and flat_processes[0].get('flowElements'):
        fmt = 'structured'
        events, activities, gateways, seq_flows = [], [], [], 0
        for proc in flat_processes:
            fe = proc.get('flowElements', {})
            events.extend(fe.get('events', []))
            activities.extend(fe.get('tasks', []))
            gateways.extend(fe.get('gateways', []))
            seq_flows += len(proc.get('sequenceFlows', []))

    # Unknown / legacy format
    else:
        fmt = 'unknown'
        events, activities, gateways, seq_flows = [], [], [], 0

    W = 104
    fmt_tag = {'kat': 'KAT pipeline format', 'structured': 'structured BPMN format', 'unknown': 'unknown format'}.get(fmt, fmt)
    print()
    print('═' * W)
    print('  BPMN → OWL-S → YAML   Fidelity Matrix')
    print(f'  Source: {yaml_path}   [{fmt_tag}]')
    print('═' * W)
    print()
    print('  WHAT THIS YAML CONTAINS')
    print('  ' + '─' * 60)
    ev_names = ', '.join(e.get('name', e.get('id', '?')) for e in events)
    print(f'  Events      : {len(events):>3}   ({ev_names})')
    print(f'  Activities  : {len(activities):>3}')
    print(f'  Gateways    : {len(gateways):>3}')
    if fmt == 'kat':
        print(f'  Control flow  : sequential={cfs.get("sequential",0)}  '
              f'conditional={cfs.get("conditional",0)}  '
              f'parallel={cfs.get("parallel",0)}  '
              f'loop={cfs.get("loop",0)}')
        print(f'  OWL-S constructs : {", ".join(sorted(cc_types)) if cc_types else "none"}')
    else:
        print(f'  Sequence flows: {seq_flows}')
        print(f'  OWL-S constructs : none  ← re-run kat_pipeline.py to get OWL-S layer')
        print(f'  [Diagram layout preserved: {"yes" if bpmn_block.get("diagram") else "no"}]')
    print(f'  Deployment config: {"yes" if config.get("deployment") else "no"}   '
          f'Workload: {"yes" if config.get("workRequests") else "no"}   '
          f'Failure injection: {"yes" if config.get("failureInjection") else "no"}')

    print()
    print('  ELEMENT-BY-ELEMENT FIDELITY')
    if fmt == 'structured':
        print('  \u24d8  [LOSSLESS] entries upgraded by the bpmn: dual-section schema')
    print('  ' + '─' * W)
    print(f'  {"Category":<16}  {"BPMN Element":<40}  {"Status":<17}  Notes')
    print('  ' + '─' * W)

    last_cat = None
    for cat, construct, yaml_field, status, notes in FIDELITY_CATALOGUE:
        if fmt == 'structured' and construct in LOSSLESS_OVERRIDES:
            status, notes = LOSSLESS_OVERRIDES[construct]
            tag = ' [LOSSLESS]'
        else:
            tag = ''
        if cat != last_cat:
            if last_cat is not None:
                print()
            last_cat = cat
        emoji = STATUS_EMOJI.get(status, status)
        print(f'  {cat:<16}  {construct:<40}  {emoji:<17}  {notes}{tag}')

    # Recompute totals applying overrides for lossless format
    totals: Dict[str, int] = {}
    for _, construct, _, status, _ in FIDELITY_CATALOGUE:
        if fmt == 'structured' and construct in LOSSLESS_OVERRIDES:
            status = LOSSLESS_OVERRIDES[construct][0]
        totals[status] = totals.get(status, 0) + 1

    print()
    print('  ' + '─' * W)
    print('  TOTALS')
    print(f'    ✅ FULL    : {totals.get("FULL",0):>2}  constructs — fully round-trippable')
    print(f'    ⚠️  PARTIAL : {totals.get("PARTIAL",0):>2}  constructs — information degraded but present')
    print(f'    ❌ LOST    : {totals.get("LOST",0):>2}  constructs — completely dropped')
    print(f'    🔵 GAINED  : {totals.get("GAINED",0):>2}  constructs — new in OWL-S, not in original BPMN')
    print()
    if fmt == 'structured':
        print('  LOSSLESS MODE — all constructs fully round-trippable:')
        print('    ✅ BPMNDiagram layout       — RECOVERED via bpmn.diagram block')
        print('    ✅ Formal condition exprs   — RECOVERED as <bpmn:conditionExpression> child')
        print('    ✅ Process metadata         — RECOVERED via bpmn.definitions block')
        print('    ✅ kat: job worker exts     — RECOVERED via kat:taskDefinition / kat:config')
        print('    ✅ All element types        — exact BPMN tag reconstructed from bpmn block')
        print('    ⚠️  PARTIAL items are OWL-S semantic layer only; BPMN reconstruction is FULL')
    else:
        print('  KEY LOSSES (non-lossless schema):')
        print('    ❌ BPMNDiagram layout       — visual positions gone; re-layout required after import')
        print('    ❌ Formal condition exprs   — only label survives (e.g. "Yes"), not =resourceExceeded')
        print('    ❌ kat: job worker exts     — not preserved in non-lossless YAML format')
        print('    ❌ Exact element types      — all tasks defaulted to serviceTask in reconstruction')
        print('    → Run kat_pipeline.py (lossless schema) to eliminate these losses')
    print('═' * W)
    print()



# Graphviz diagram generator

STATUS_COLOUR = {'FULL': '#2ecc71', 'PARTIAL': '#f39c12', 'LOST': '#e74c3c', 'GAINED': '#3498db'}
STATUS_SYMBOL = {'FULL': '✔', 'PARTIAL': '~', 'LOST': '✘', 'GAINED': '+'}


# Helper to escape special characters in DOT labels and attributes.
def _dot_escape(s: str) -> str:
    return str(s).replace('&', '&amp;').replace('<', '&lt;').replace('>', '&gt;').replace('"', '&quot;')


# Generates a Graphviz diagram with two sections: the top shows the BPMN process flow with node shapes and OWL-S colour coding; the bottom shows a fidelity matrix as an HTML table embedded in a DOT node. Writes the DOT source to <out_prefix>.dot and attempts to render it as <out_prefix>.png.
def generate_diagram(yaml_path: str, out_prefix: str) -> None:
    """
    Build a Graphviz diagram with two sub-sections:
      TOP  — BPMN process flow  (node shapes + OWL-S colour coding)
      BOTTOM — Fidelity matrix  (HTML table embedded in a DOT node)
    Writes <out_prefix>.dot and attempts to render <out_prefix>.png.
    """
    with open(yaml_path) as f:
        config = yaml.safe_load(f)

    bpmn_block  = config.get('bpmn', {})
    constructs  = bpmn_block.get('controlConstructs', [])
    flat_procs  = bpmn_block.get('processes', [])
    title       = config.get('title', os.path.splitext(os.path.basename(yaml_path))[0])

    # detect format 
    if flat_procs and flat_procs[0].get('type') in ('event', 'activity', 'gateway'):
        fmt = 'kat'
        nodes  = flat_procs
        sflows = []          # edges derived from precedes/triggers
    elif flat_procs and flat_procs[0].get('flowElements'):
        fmt = 'structured'
        nodes, sflows = [], []
        for proc in flat_procs:
            fe = proc.get('flowElements', {})
            nodes.extend(fe.get('events', []))
            nodes.extend(fe.get('tasks', []))
            nodes.extend(fe.get('gateways', []))
            sflows.extend(proc.get('sequenceFlows', []))
    else:
        fmt = 'unknown'
        nodes, sflows = [], []

    # OWL-S colour membership
    # Helper to strip 'bpmn:' prefix and whitespace from IDs for consistent matching
    def _bare(s):
        return str(s).replace('bpmn:', '').strip()

    owls_colour = {}   # node_id → hex fill colour
    OWLS_FILLS = {
        'Sequence':      '#d0e8ff',   # soft sky-blue
        'If-Then-Else':  '#ffe4cc',   # soft orange
        'Repeat-While':  '#e8d0ff',   # soft purple
        'Repeat-Until':  '#e8d0ff',
        'Split':         '#d0ffe8',   # soft green
        'Split+Join':    '#d0ffe8',
    }
    for c in constructs:
        fill = OWLS_FILLS.get(c.get('owlsType', ''), None)
        if not fill:
            continue
        for comp in c.get('components', []):
            owls_colour[_bare(comp)] = fill
        for key in ('then', 'else', 'whileProcess', 'untilProcess'):
            if c.get(key):
                owls_colour[_bare(c[key])] = fill

    # node shape/fill helpers 
    # Helper to generate DOT node attributes (shape, fillcolor, label) based on BPMN type and OWL-S membership
    def _node_attrs(n: dict) -> str:
        nid = _bare(n.get('id', ''))
        ntype = n.get('type', '')
        name  = _dot_escape(n.get('name', nid))

        # Structured format uses different type names
        if ntype in ('startEvent',):
            shape, fill, penwidth = 'circle', '#a8e6a8', '2'
        elif ntype in ('endEvent',):
            shape, fill, penwidth = 'circle', '#f4a0a0', '3'
        elif ntype == 'event' and 'start' in (n.get('name','') + nid).lower():
            shape, fill, penwidth = 'circle', '#a8e6a8', '2'
        elif ntype == 'event':
            shape, fill, penwidth = 'circle', '#f4a0a0', '3'
        elif ntype in ('exclusiveGateway', 'parallelGateway', 'inclusiveGateway') or ntype == 'gateway':
            gw_label = 'name' if n.get('name') else nid
            sym = '+' if (n.get('gatewayType') == 'parallel' or ntype == 'parallelGateway') else '×'
            shape, fill, penwidth = 'diamond', '#fff0a0', '1.5'
            fill = owls_colour.get(nid, fill)
            return (f'{nid} [shape={shape}, style=filled, fillcolor="{fill}", '
                    f'penwidth={penwidth}, label="{sym}\\n{_dot_escape(n.get("name",nid))}", '
                    f'fontsize=10, width=0.8, height=0.8];')
        else:
            shape, fill, penwidth = 'box', '#cce5ff', '1'

        fill = owls_colour.get(nid, fill)
        return (f'{nid} [shape={shape}, style="rounded,filled", fillcolor="{fill}", '
                f'penwidth={penwidth}, label="{name}", fontsize=10, width=1.8, height=0.6];')

    # DOT source 
    lines = [
        'digraph BPMN_Fidelity {',
        '  rankdir=LR;',
        '  compound=true;',
        '  graph [fontname="Helvetica", bgcolor="#f8f8f8"];',
        '  node  [fontname="Helvetica", fontsize=10];',
        '  edge  [fontname="Helvetica", fontsize=9, color="#444444"];',
        '',
        f'  // ── BPMN Process: {_dot_escape(title)} ──',
        '  subgraph cluster_bpmn {',
        f'    label="BPMN Process: {_dot_escape(title)}";',
        '    style=filled; fillcolor="#ffffff"; color="#aaaaaa"; penwidth=1.5;',
        '    fontname="Helvetica-Bold"; fontsize=13;',
        '',
    ]

    node_ids = set()
    for n in nodes:
        nid = _bare(n.get('id', ''))
        if nid:
            node_ids.add(nid)
            lines.append(f'    {_node_attrs(n)}')

    lines.append('')

    # edges
    if fmt == 'kat':
        edge_seen = set()
        for n in nodes:
            src = _bare(n.get('id', ''))
            if n.get('precedes'):
                tgt = _bare(n['precedes'])
                if (src, tgt) not in edge_seen:
                    edge_seen.add((src, tgt))
                    lines.append(f'    {src} -> {tgt} [color="#333333"];')
            if n.get('triggers'):
                triggers = n['triggers'] if isinstance(n['triggers'], list) else [n['triggers']]
                cond = n.get('condition', '')
                for i, tgt_raw in enumerate(triggers):
                    tgt = _bare(tgt_raw)
                    if (src, tgt) not in edge_seen:
                        edge_seen.add((src, tgt))
                        lbl = _dot_escape(cond) if i == 0 and cond else 'No'
                        lbl_attr = f' [label="{lbl}", style=dashed, color="#cc6600"]'
                        lines.append(f'    {src} -> {tgt}{lbl_attr};')
        # loop back-edges from Repeat-While
        for c in constructs:
            if c.get('owlsType') == 'Repeat-While' and c.get('whileProcess'):
                wp = _bare(c['whileProcess'])
                for ite in constructs:
                    if ite.get('owlsType') == 'If-Then-Else' and _bare(ite.get('else','')) == wp:
                        then_b = _bare(ite.get('then',''))
                        gw = next((n for n in nodes if n.get('type') == 'gateway'
                                   and any(_bare(t) == then_b for t in (n.get('triggers') or []))), None)
                        if gw:
                            s = _bare(gw['id'])
                            lbl = _dot_escape(c.get('whileCondition','No'))
                            if (s, wp) not in edge_seen:
                                edge_seen.add((s, wp))
                                lines.append(f'    {s} -> {wp} [label="{lbl}", style=dashed, color="#aa00aa", constraint=false];')
    else:
        for sf in sflows:
            src = _bare(sf.get('sourceRef',''))
            tgt = _bare(sf.get('targetRef',''))
            cond = sf.get('conditionExpression','')
            lbl_attr = f' [label="{_dot_escape(cond)}", style=dashed, color="#cc6600"]' if cond else ''
            lines.append(f'    {src} -> {tgt}{lbl_attr};')

    lines += ['  }', '']

    # OWL-S legend 
    lines += [
        '  // ── OWL-S legend ──',
        '  subgraph cluster_legend {',
        '    label="OWL-S Construct Legend";',
        '    style=filled; fillcolor="#f0f0f0"; color="#aaaaaa";',
        '    fontname="Helvetica-Bold"; fontsize=11;',
        '    node [shape=box, style="rounded,filled", fontsize=9, width=1.5, height=0.4];',
        '    L_seq   [fillcolor="#d0e8ff", label="Sequence"];',
        '    L_ite   [fillcolor="#ffe4cc", label="If-Then-Else"];',
        '    L_rw    [fillcolor="#e8d0ff", label="Repeat-While"];',
        '    L_split [fillcolor="#d0ffe8", label="Split / Split+Join"];',
        '    L_seq -> L_ite -> L_rw -> L_split [style=invis];',
        '  }',
        '',
    ]

    # Fidelity matrix HTML table 
    is_lossless = (fmt == 'structured')
    totals = {'FULL': 0, 'PARTIAL': 0, 'LOST': 0, 'GAINED': 0}
    
    for *_, construct, _, st, _ in FIDELITY_CATALOGUE:
        if is_lossless and construct in LOSSLESS_OVERRIDES:
            st = LOSSLESS_OVERRIDES[construct][0]
        totals[st] = totals.get(st, 0) + 1

    tbl  = ['<TABLE BORDER="0" CELLBORDER="1" CELLSPACING="0" CELLPADDING="4" BGCOLOR="#ffffff">',
            '<TR>'
            '<TD COLSPAN="3" BGCOLOR="#1abc9c" ALIGN="CENTER"><FONT COLOR="white"><B>' +
            ('Lossless YAML → BPMN Reconstruction' if is_lossless else 'KAT YAML → BPMN Simulation Reconstruction') +
            '</B></FONT></TD></TR>',
            '<TR>'
            '<TD BGCOLOR="#2c3e50" ALIGN="LEFT"><FONT COLOR="white"><B>Category</B></FONT></TD>'
            '<TD BGCOLOR="#2c3e50" ALIGN="LEFT"><FONT COLOR="white"><B>BPMN Element</B></FONT></TD>'
            '<TD BGCOLOR="#2c3e50" ALIGN="CENTER"><FONT COLOR="white"><B>Status</B></FONT></TD>'
            '</TR>']
    last_cat = None
    row_bg = '#f9f9f9'
    for cat, construct, _, status, _ in FIDELITY_CATALOGUE:
        tag = ""
        if is_lossless and construct in LOSSLESS_OVERRIDES:
            status = LOSSLESS_OVERRIDES[construct][0]
            tag = " [LOSSLESS]"
            
        if cat != last_cat:
            bg = '#e8eaf6'
            last_cat = cat
        else:
            bg = row_bg
        sc = STATUS_COLOUR.get(status, '#888888')
        sym = STATUS_SYMBOL.get(status, '?')
        tbl.append(
            f'<TR>'
            f'<TD BGCOLOR="{bg}" ALIGN="LEFT"><FONT POINT-SIZE="9">{_dot_escape(cat)}</FONT></TD>'
            f'<TD BGCOLOR="{bg}" ALIGN="LEFT"><FONT POINT-SIZE="9">{_dot_escape(construct + tag)}</FONT></TD>'
            f'<TD BGCOLOR="{sc}" ALIGN="CENTER"><FONT COLOR="white" POINT-SIZE="9"><B>{sym} {status}</B></FONT></TD>'
            f'</TR>'
        )
    # Summary row
    summary = f'✔{totals["FULL"]} FULL  ~{totals["PARTIAL"]} PARTIAL  ✘{totals["LOST"]} LOST  +{totals["GAINED"]} GAINED'
    tbl.append(
        f'<TR>'
        f'<TD COLSPAN="3" BGCOLOR="#2c3e50" ALIGN="CENTER">'
        f'<FONT COLOR="white" POINT-SIZE="9"><B>{_dot_escape(summary)}</B></FONT>'
        f'</TD></TR>'
    )
    tbl.append('</TABLE>')

    lines += [
        '  // ── Fidelity matrix table ──',
        '  subgraph cluster_matrix {',
        '    label="Fidelity Matrix: BPMN → OWL-S → YAML";',
        '    style=filled; fillcolor="#fafafa"; color="#aaaaaa";',
        '    fontname="Helvetica-Bold"; fontsize=12;',
        '    matrix [shape=plain, label=<',
        *('      ' + row for row in tbl),
        '    >];',
        '  }',
        '}',
    ]

    dot_src = '\n'.join(lines)
    dot_file = out_prefix + '.dot'
    png_file = out_prefix + '.png'

    with open(dot_file, 'w') as f:
        f.write(dot_src)
    print(f'  ✓ DOT source  → {dot_file}')

    # Attempt to render via Graphviz CLI (dot) or Python graphviz package
    import subprocess
    try:
        result = subprocess.run(
            ['dot', '-Tpng', dot_file, '-o', png_file],
            capture_output=True, timeout=30
        )
        if result.returncode == 0:
            print(f'  ✓ PNG diagram → {png_file}')
        else:
            print(f'  ⚠ dot render failed: {result.stderr.decode().strip()}')
            print(f'    Run manually: dot -Tpng {dot_file} -o {png_file}')
    except FileNotFoundError:
        print('  ⚠ Graphviz CLI not found. Install with: brew install graphviz')
        print(f'    Once installed, run: dot -Tpng {dot_file} -o {png_file}')
    except subprocess.TimeoutExpired:
        print('  ⚠ Render timed out – try: dot -Tpng {dot_file} -o {png_file}')



# CLI

# Command-line interface to run the full pipeline: read KAT YAML, reconstruct BPMN, print fidelity matrix, and generate Graphviz diagram. Flags allow running individual steps or the full pipeline.
def main():
    parser = argparse.ArgumentParser(
        description='KAT YAML → BPMN reconstruction + fidelity matrix + Graphviz diagram'
    )
    parser.add_argument('yaml_file')
    parser.add_argument('--matrix',       action='store_true', help='Print fidelity matrix only')
    parser.add_argument('--bpmn-only',    action='store_true', help='Write reconstructed .bpmn only')
    parser.add_argument('--diagram',      action='store_true', help='Also generate Graphviz diagram')
    parser.add_argument('--diagram-only', action='store_true', help='Generate diagram only')
    parser.add_argument('-o', '--output', default=None, help='Output .bpmn path')
    parser.add_argument('-d', '--diagram-out', default=None,
                        help='Diagram output prefix (default: <stem>_diagram)')
    args = parser.parse_args()

    if not os.path.exists(args.yaml_file):
        print(f'Error: {args.yaml_file} not found')
        sys.exit(1)

    stem = os.path.splitext(args.yaml_file)[0]

    # BPMN reconstruction
    if not args.matrix and not args.diagram_only:
        converter = YAMLToBPMN(args.yaml_file)
        out = args.output or f'{stem}_reconstructed.bpmn'
        converter.write_bpmn(out)

    # Fidelity matrix
    if not args.bpmn_only and not args.diagram_only:
        print_fidelity_matrix(args.yaml_file)

    # Graphviz diagram
    if args.diagram or args.diagram_only:
        dirname, basename = os.path.split(stem)
        lossless_dir = os.path.join(dirname, "Lossless") if dirname else "Lossless"
        os.makedirs(lossless_dir, exist_ok=True)
        diag_prefix = args.diagram_out or os.path.join(lossless_dir, f'{basename}_diagram')
        print()
        print(f'  Generating diagram → {diag_prefix}.png')
        generate_diagram(args.yaml_file, diag_prefix)


if __name__ == '__main__':
    main()

