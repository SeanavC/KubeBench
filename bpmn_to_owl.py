"""
Author: Seanav chattopadhyay

BPMN to OWL-S Converter
Converts BPMN 2.0 XML workflows to OWL-S ontologies using proper
OWL-S control construct classes (Sequence, If-Then-Else, Repeat-While,
Repeat-Until, Split, Split+Join, Choice, Any-Order).

OWL-S reference:
  http://www.daml.org/services/owl-s/1.2/Process.owl

The generated OWL file contains TWO complementary layers:
  1. Flat BPMN individual declarations (Activities, Gateways, Events)
     — used by owl_to_yaml.py to build the KAT YAML config.
  2. Proper OWL-S control construct instances (Sequence, If-Then-Else,
     Repeat-While, Split) wrapping those individuals
     — provides formal semantic expressiveness for academic claims.


"""
# Standard library imports
import html as _html
import xml.etree.ElementTree as ET
from collections import Counter, deque
from typing import Dict, List, Set, Tuple
import sys



# OWL-S namespaces (simplified local URIs — no external dependency)
OWLS_NS   = 'http://kent.ac.uk/kat/owls#'
BPMN_NS   = 'http://kent.ac.uk/kat/bpmn#'
KAT_NS    = 'http://kent.ac.uk/kat#'       # <-- kat: extension namespace
RDF_NS    = 'http://www.w3.org/1999/02/22-rdf-syntax-ns#'
RDFS_NS   = 'http://www.w3.org/2000/01/rdf-schema#'
OWL_NS    = 'http://www.w3.org/2002/07/owl#'
XSD_NS    = 'http://www.w3.org/2001/XMLSchema#'

# class for generating OWL-S from BPMN
class BPMNToOWL:
    """
    Converts BPMN 2.0 XML to an OWL-S ontology with full control construct
    class hierarchy (Sequence, If-Then-Else, Repeat-While, Split, etc.).
    """

    # Initialization and BPMN parsing
    def __init__(self, bpmn_file: str):
        self.bpmn_file = bpmn_file
        self.tree = ET.parse(bpmn_file)
        self.root = self.tree.getroot()

        self.ns = {
            'bpmn':   'http://www.omg.org/spec/BPMN/20100524/MODEL',
            'bpmndi': 'http://www.omg.org/spec/BPMN/20100524/DI',
            'kat':    KAT_NS,
        }

        # Parsed BPMN elements
        self.tasks          = []
        self.gateways       = []
        self.sequence_flows = []
        self.start_events   = []
        self.end_events     = []

        # KAT extension data — set by _parse_kat_extensions()
        # process-level (autoscaler, workload on the <process> element)
        self.kat_process: dict = {}
        # per-task keyed by task id
        self.kat_tasks: dict = {}

        # Derived graph data (populated by _analyse_graph)
        self._outgoing:  Dict[str, List[str]] = {}   # node → [successors]
        self._incoming:  Dict[str, List[str]] = {}   # node → [predecessors]
        self._conditions: Dict[Tuple, str] = {}      # (src, tgt) → label
        self._gateway_type: Dict[str, str] = {}      # gateway id → BPMN type
        self._topo_rank: Dict[str, int] = {}
        self._flow_cf:  Dict[Tuple, str] = {}        # (src,tgt) → cf type
        self._counter = 0   # unique ID counter for construct instances

    # Internal helpers
    # Find all elements with a given local tag, trying both namespaced and non-namespaced forms
    def _find_all(self, parent, local_tag: str):
        results = parent.findall(f'.//bpmn:{local_tag}', self.ns)
        if not results:
            results = parent.findall(f'.//{local_tag}')
        return results

    # Generate a unique ID with a given prefix
    def _uid(self, prefix: str) -> str:
        self._counter += 1
        return f'{prefix}_{self._counter}'


    # Parse KAT extensionElements
    def _parse_kat_extensions(self, elem) -> dict:
        """
        Parse <bpmn:extensionElements> children for kat: namespace elements.
        Returns a flat dict of all attributes found across all kat: children.

        Supported children (all attributes become dict keys):
          <kat:resource      cpuStart cpuLimit memoryStart memoryLimit
                             cpuRequest memoryRequest/>
          <kat:autoscaler    type hpaMinReplicas hpaMaxReplicas hpaCPUAverage/>
          <kat:workload      distribution timeframe requests
                             workProcessTime workProcessCPU workProcessMemory/>
          <kat:failure       rate interval type/>
        """
        data = {}
        ext = elem.find('bpmn:extensionElements', self.ns)
        if ext is None:
            ext = elem.find('extensionElements')
        if ext is None:
            return data

        kat_tags = ('resource', 'autoscaler', 'workload', 'failure')
        for tag in kat_tags:
            child = ext.find(f'kat:{tag}', self.ns)
            if child is None:
                # also try un-namespaced fallback
                child = ext.find(f'{{{KAT_NS}}}{tag}')
            if child is None:
                # also try the updated path-based namespace
                child = ext.find(f'{{http://kent.ac.uk/kat/bpmn}}{tag}')
            if child is not None:
                # store all XML attributes under a sub-key matching the tag name
                data[tag] = dict(child.attrib)
        return data

    # Parse BPMN elements and populate self.tasks, self.gateways, self.sequence_flows, etc.
    def parse(self) -> None:
        process = self.root.find('.//bpmn:process', self.ns)
        if process is None:
            process = self.root.find('.//process')
        if process is None:
            raise ValueError('No BPMN process found in file')

        # Parse process-level KAT extensions (autoscaler, workload defaults)
        self.kat_process = self._parse_kat_extensions(process)

        for t in self._find_all(process, 'userTask'):
            ext = self._parse_kat_extensions(t)
            self.tasks.append({'id': t.get('id'), 'name': t.get('name', 'UserTask'),
                               'type': 'userTask', 'kat': ext})
            if ext:
                self.kat_tasks[t.get('id')] = ext

        for t in self._find_all(process, 'scriptTask'):
            ext = self._parse_kat_extensions(t)
            self.tasks.append({'id': t.get('id'), 'name': t.get('name', 'ScriptTask'),
                               'type': 'scriptTask', 'kat': ext})
            if ext:
                self.kat_tasks[t.get('id')] = ext

        for t in self._find_all(process, 'businessRuleTask'):
            ext = self._parse_kat_extensions(t)
            self.tasks.append({'id': t.get('id'), 'name': t.get('name', 'BusinessRuleTask'),
                               'type': 'businessRuleTask', 'kat': ext})
            if ext:
                self.kat_tasks[t.get('id')] = ext

        for t in self._find_all(process, 'sendTask'):
            ext = self._parse_kat_extensions(t)
            self.tasks.append({'id': t.get('id'), 'name': t.get('name', 'SendTask'),
                               'type': 'sendTask', 'kat': ext})
            if ext:
                self.kat_tasks[t.get('id')] = ext

        for t in self._find_all(process, 'receiveTask'):
            ext = self._parse_kat_extensions(t)
            self.tasks.append({'id': t.get('id'), 'name': t.get('name', 'ReceiveTask'),
                               'type': 'receiveTask', 'kat': ext})
            if ext:
                self.kat_tasks[t.get('id')] = ext

        for t in self._find_all(process, 'manualTask'):
            ext = self._parse_kat_extensions(t)
            self.tasks.append({'id': t.get('id'), 'name': t.get('name', 'ManualTask'),
                               'type': 'manualTask', 'kat': ext})
            if ext:
                self.kat_tasks[t.get('id')] = ext

        # subProcess — treat as an atomic activity (nested elements preserved in
        # the lossless bpmn block; OWL-S layer models it as a single step)
        for t in self._find_all(process, 'subProcess'):
            ext = self._parse_kat_extensions(t)
            self.tasks.append({'id': t.get('id'), 'name': t.get('name', 'SubProcess'),
                               'type': 'subProcess', 'kat': ext})
            if ext:
                self.kat_tasks[t.get('id')] = ext

        # callActivity — calledElement attribute preserved as a property
        for t in self._find_all(process, 'callActivity'):
            ext = self._parse_kat_extensions(t)
            self.tasks.append({'id': t.get('id'), 'name': t.get('name', 'CallActivity'),
                               'type': 'callActivity',
                               'calledElement': t.get('calledElement', ''),
                               'kat': ext})
            if ext:
                self.kat_tasks[t.get('id')] = ext

        # intermediateCatchEvent — detect event definition sub-type
        _icdefs = ('messageEventDefinition', 'signalEventDefinition',
                   'timerEventDefinition', 'conditionalEventDefinition',
                   'escalationEventDefinition', 'compensateEventDefinition')
        for ie in self._find_all(process, 'intermediateCatchEvent'):
            evt_kind = 'generic'
            for def_tag in _icdefs:
                if (ie.find(f'bpmn:{def_tag}', self.ns) is not None
                        or ie.find(def_tag) is not None):
                    evt_kind = def_tag.replace('EventDefinition', '')   # e.g. 'message'
                    break
            ext = self._parse_kat_extensions(ie)
            self.tasks.append({'id': ie.get('id'),
                               'name': ie.get('name', 'Intermediate Event'),
                               'type': f'intermediateCatchEvent',
                               'eventKind': evt_kind,
                               'kat': ext})

        for g in self._find_all(process, 'exclusiveGateway'):
            self.gateways.append({'id': g.get('id'), 'name': g.get('name', 'XOR'), 'type': 'exclusiveGateway'})
        for g in self._find_all(process, 'parallelGateway'):
            self.gateways.append({'id': g.get('id'), 'name': g.get('name', 'AND'), 'type': 'parallelGateway'})
        for g in self._find_all(process, 'inclusiveGateway'):
            self.gateways.append({'id': g.get('id'), 'name': g.get('name', 'OR'), 'type': 'inclusiveGateway'})
        # eventBasedGateway — routes based on which event fires first (like XOR)
        for g in self._find_all(process, 'eventBasedGateway'):
            self.gateways.append({'id': g.get('id'), 'name': g.get('name', 'Event-Based'), 'type': 'eventBasedGateway'})
        for f in self._find_all(process, 'sequenceFlow'):
            self.sequence_flows.append({
                'id': f.get('id'), 'name': f.get('name', ''),
                'sourceRef': f.get('sourceRef'), 'targetRef': f.get('targetRef'),
            })
        for s in self._find_all(process, 'startEvent'):
            self.start_events.append({'id': s.get('id'), 'name': s.get('name', 'Start')})
        for e in self._find_all(process, 'endEvent'):
            self.end_events.append({'id': e.get('id'), 'name': e.get('name', 'End')})

        self._analyse_graph()


    # Graph analysis — topo sort, loop detection, control flow types

    # Get list of all node IDs in the graph (tasks, gateways, events)
    def _all_ids(self) -> List[str]:
        ids = [e['id'] for e in self.start_events]
        ids += [t['id'] for t in self.tasks]
        ids += [g['id'] for g in self.gateways]
        ids += [e['id'] for e in self.end_events]
        return ids

    # Analyze the graph structure
    def _analyse_graph(self) -> None:
        self._gateway_type = {g['id']: g['type'] for g in self.gateways}

        for flow in self.sequence_flows:
            s, t = flow['sourceRef'], flow['targetRef']
            self._outgoing.setdefault(s, []).append(t)
            self._incoming.setdefault(t, []).append(s)
            if flow['name']:
                self._conditions[(s, t)] = flow['name']

        # Kahn's algorithm for topological ordering
        all_ids = self._all_ids()
        in_deg = {n: 0 for n in all_ids}
        for flow in self.sequence_flows:
            if flow['targetRef'] in in_deg:
                in_deg[flow['targetRef']] += 1

        queue = deque(n for n, d in in_deg.items() if d == 0)
        order = []
        while queue:
            n = queue.popleft()
            order.append(n)
            for nxt in self._outgoing.get(n, []):
                if nxt in in_deg:
                    in_deg[nxt] -= 1
                    if in_deg[nxt] == 0:
                        queue.append(nxt)
        self._topo_rank = {n: i for i, n in enumerate(order)}

        # Classify each edge
        for flow in self.sequence_flows:
            s, t = flow['sourceRef'], flow['targetRef']
            sr = self._topo_rank.get(s, 0)
            tr = self._topo_rank.get(t, 0)
            if tr < sr:
                self._flow_cf[(s, t)] = 'loop'
            elif self._gateway_type.get(s) == 'parallelGateway':
                self._flow_cf[(s, t)] = 'parallel'
            elif self._gateway_type.get(s) in ('exclusiveGateway', 'inclusiveGateway', 'eventBasedGateway'):
                self._flow_cf[(s, t)] = 'conditional'
            else:
                self._flow_cf[(s, t)] = 'sequential'


    # OWL-S construct detection

    # Detect maximal sequential chains: runs of nodes each with one outgoing non-back-edge to a node with one non-back incoming edge.
    def _detect_sequences(self) -> List[List[str]]:
        """
        Detect maximal sequential chains: runs of nodes each with one
        outgoing non-back-edge to a node with one non-back incoming edge.
        """
        gateway_ids = set(self._gateway_type.keys())
        event_ids  = {e['id'] for e in self.start_events + self.end_events}

        def fwd_edges(n):
            return [(n, t) for t in self._outgoing.get(n, [])
                    if self._flow_cf.get((n, t)) not in ('loop',)]

        def bwd_edges(n):
            return [(s, n) for s in self._incoming.get(n, [])
                    if self._flow_cf.get((s, n)) not in ('loop',)]

        visited: Set[str] = set()
        chains: List[List[str]] = []

        for start_id in self._topo_rank:
            if start_id in visited:
                continue
            fwd = fwd_edges(start_id)
            bwd = bwd_edges(start_id)
            # Start of a chain: single forward edge, no predecessor or multiple predecessors
            if len(fwd) == 1 and (len(bwd) != 1):
                chain = [start_id]
                cur = start_id
                while True:
                    nexts = fwd_edges(cur)
                    if len(nexts) != 1:
                        break
                    nxt = nexts[0][1]
                    if len(bwd_edges(nxt)) != 1:
                        break
                    if nxt in visited or nxt in gateway_ids:
                        break
                    chain.append(nxt)
                    cur = nxt
                if len(chain) >= 2:
                    for n in chain:
                        visited.add(n)
                    chains.append(chain)

        return chains

    # Detect If-Then-Else patterns from exclusive/inclusive gateways.
    def _detect_if_then_else(self):
        """
        Detect If-Then-Else patterns from exclusive/inclusive gateways.
        Returns list of dicts with keys: gw_id, gw_name, condition, then_id, else_id
        """
        patterns = []
        for gw in self.gateways:
            if gw['type'] not in ('exclusiveGateway', 'inclusiveGateway'):
                continue
            targets = self._outgoing.get(gw['id'], [])
            if len(targets) < 2:
                continue

            # Separate loop-back edges from forward conditional edges
            forward = [t for t in targets
                       if self._flow_cf.get((gw['id'], t)) != 'loop']
            back    = [t for t in targets
                       if self._flow_cf.get((gw['id'], t)) == 'loop']

            if len(forward) >= 1:
                then_id = forward[0]
                then_cond = self._conditions.get((gw['id'], then_id), 'conditionTrue')
                # else: second forward branch or loop-back
                else_id = forward[1] if len(forward) > 1 else (back[0] if back else None)
                patterns.append({
                    'gw_id':     gw['id'],
                    'gw_name':   gw['name'],
                    'condition': then_cond,
                    'then_id':   then_id,
                    'else_id':   else_id,
                })
        return patterns

    # Detect Repeat-While patterns from back-edges.
    def _detect_loops(self):
        """
        Detect Repeat-While patterns from back-edges.
        Returns list of dicts: loop_body_id, condition, back_src_id
        """
        loops = []
        for (src, tgt), cf in self._flow_cf.items():
            if cf == 'loop':
                # The loop body starts at 'tgt'; the termination condition
                # comes from any gateway that controls whether we re-enter.
                gw_ctrl = next(
                    (gw['name'] for gw in self.gateways
                     if gw['id'] in self._outgoing.get(tgt, []) or tgt in self._outgoing.get(gw['id'], [])),
                    None
                )
                loops.append({
                    'loop_body_id': tgt,
                    'back_src_id':  src,
                    'condition':    self._conditions.get((src, tgt), 'repeatCondition'),
                    'gw_ctrl':      gw_ctrl,
                })
        return loops

    # Detect Split/Split+Join patterns from parallel gateways.
    def _detect_splits(self):
        """Detect Split/Split+Join patterns from parallel gateways."""
        splits = []
        parallel_ids = {gw['id'] for gw in self.gateways if gw['type'] == 'parallelGateway'}
        used_as_join: Set[str] = set()

        for gw in self.gateways:
            if gw['type'] != 'parallelGateway' or gw['id'] in used_as_join:
                continue
            targets = self._outgoing.get(gw['id'], [])
            # Look for a corresponding join gateway
            join_id = next(
                (n for n in parallel_ids
                 if n != gw['id'] and any(t in self._outgoing.get(n, []) or False
                                          for t in targets)),
                None
            )
            if join_id:
                used_as_join.add(join_id)
                splits.append({'type': 'Split+Join', 'split_id': gw['id'],
                                'join_id': join_id, 'branches': targets, 'name': gw['name']})
            else:
                splits.append({'type': 'Split', 'split_id': gw['id'],
                                'branches': targets, 'name': gw['name']})
        return splits


    # OWL-S class hierarchy header
    
    # Generate OWL-S class declarations for control constructs
    def _owls_class_hierarchy(self) -> List[str]:
        """
        Return OWL-S control construct class declarations following the
        OWL-S 1.2 Process Ontology specification.
        """
        lines = [
            '',
            '<!-- ============================================================ -->',
            '<!-- OWL-S Control Construct Class Hierarchy                       -->',
            '<!-- (following OWL-S 1.2 Process Ontology specification)          -->',
            '<!-- ============================================================ -->',
            '',
            '<!-- Abstract base class for all control constructs -->',
            '<owl:Class rdf:about="owls:ControlConstruct">',
            '    <rdfs:comment>Abstract superclass of all OWL-S control constructs</rdfs:comment>',
            '</owl:Class>',
            '',
            '<owl:ObjectProperty rdf:about="owls:components">',
            '    <rdfs:comment>Ordered or unordered set of sub-constructs or process steps</rdfs:comment>',
            '    <rdfs:domain rdf:resource="owls:ControlConstruct"/>',
            '</owl:ObjectProperty>',
            '',
            '<!-- Sequence: ordered list of steps executed one after another -->',
            '<owl:Class rdf:about="owls:Sequence">',
            '    <rdfs:subClassOf rdf:resource="owls:ControlConstruct"/>',
            '    <rdfs:subClassOf>',
            '        <owl:Restriction>',
            '            <owl:onProperty rdf:resource="owls:components"/>',
            '            <owl:allValuesFrom rdf:resource="owls:ControlConstructList"/>',
            '        </owl:Restriction>',
            '    </rdfs:subClassOf>',
            '    <rdfs:comment>A list of control constructs to be executed in order</rdfs:comment>',
            '</owl:Class>',
            '',
            '<owl:Class rdf:about="owls:ControlConstructList">',
            '    <rdfs:comment>An ordered list of control constructs (used by Sequence)</rdfs:comment>',
            '</owl:Class>',
            '',
            '<owl:Class rdf:about="owls:ControlConstructBag">',
            '    <rdfs:comment>An unordered multiset of control constructs (used by Split, Choice, etc.)</rdfs:comment>',
            '</owl:Class>',
            '',
            '<!-- Split: concurrent execution; completes when all are scheduled -->',
            '<owl:Class rdf:about="owls:Split">',
            '    <rdfs:subClassOf rdf:resource="owls:ControlConstruct"/>',
            '    <rdfs:subClassOf>',
            '        <owl:Restriction>',
            '            <owl:onProperty rdf:resource="owls:components"/>',
            '            <owl:allValuesFrom rdf:resource="owls:ControlConstructBag"/>',
            '        </owl:Restriction>',
            '    </rdfs:subClassOf>',
            '    <rdfs:comment>Concurrent execution of component processes (AND-fork)</rdfs:comment>',
            '</owl:Class>',
            '',
            '<!-- Split+Join: concurrent execution with barrier synchronisation -->',
            '<owl:Class rdf:about="owls:Split-Join">',
            '    <rdfs:subClassOf rdf:resource="owls:ControlConstruct"/>',
            '    <rdfs:subClassOf>',
            '        <owl:Restriction>',
            '            <owl:onProperty rdf:resource="owls:components"/>',
            '            <owl:allValuesFrom rdf:resource="owls:ControlConstructBag"/>',
            '        </owl:Restriction>',
            '    </rdfs:subClassOf>',
            '    <rdfs:comment>Concurrent execution with barrier synchronisation (AND-fork + AND-join)</rdfs:comment>',
            '</owl:Class>',
            '',
            '<!-- Choice: execute exactly one construct from a bag (non-deterministic) -->',
            '<owl:Class rdf:about="owls:Choice">',
            '    <rdfs:subClassOf rdf:resource="owls:ControlConstruct"/>',
            '    <rdfs:subClassOf>',
            '        <owl:Restriction>',
            '            <owl:onProperty rdf:resource="owls:components"/>',
            '            <owl:allValuesFrom rdf:resource="owls:ControlConstructBag"/>',
            '        </owl:Restriction>',
            '    </rdfs:subClassOf>',
            '    <rdfs:comment>Select and execute exactly one from a set of alternatives</rdfs:comment>',
            '</owl:Class>',
            '',
            '<!-- Any-Order: all components executed, order unspecified, not concurrent -->',
            '<owl:Class rdf:about="owls:Any-Order">',
            '    <rdfs:subClassOf rdf:resource="owls:ControlConstruct"/>',
            '    <rdfs:subClassOf>',
            '        <owl:Restriction>',
            '            <owl:onProperty rdf:resource="owls:components"/>',
            '            <owl:allValuesFrom rdf:resource="owls:ControlConstructBag"/>',
            '        </owl:Restriction>',
            '    </rdfs:subClassOf>',
            '    <rdfs:comment>All components executed in any (non-concurrent) order</rdfs:comment>',
            '</owl:Class>',
            '',
            '<!-- If-Then-Else: conditional branching -->',
            '<owl:Class rdf:about="owls:If-Then-Else">',
            '    <rdfs:subClassOf rdf:resource="owls:ControlConstruct"/>',
            '    <rdfs:comment>Conditional branch: test ifCondition; if true execute then, else execute else</rdfs:comment>',
            '</owl:Class>',
            '',
            '<owl:DatatypeProperty rdf:about="owls:ifCondition">',
            '    <rdfs:comment>The boolean condition tested by an If-Then-Else construct</rdfs:comment>',
            '    <rdfs:domain rdf:resource="owls:If-Then-Else"/>',
            '    <rdfs:range rdf:resource="&xsd;string"/>',
            '</owl:DatatypeProperty>',
            '',
            '<owl:ObjectProperty rdf:about="owls:then">',
            '    <rdfs:comment>The process to execute when ifCondition is true</rdfs:comment>',
            '    <rdfs:domain rdf:resource="owls:If-Then-Else"/>',
            '    <rdfs:range rdf:resource="owls:ControlConstruct"/>',
            '</owl:ObjectProperty>',
            '',
            '<owl:ObjectProperty rdf:about="owls:else">',
            '    <rdfs:comment>The process to execute when ifCondition is false</rdfs:comment>',
            '    <rdfs:domain rdf:resource="owls:If-Then-Else"/>',
            '    <rdfs:range rdf:resource="owls:ControlConstruct"/>',
            '</owl:ObjectProperty>',
            '',
            '<!-- Iterate: abstract superclass for iteration constructs -->',
            '<owl:Class rdf:about="owls:Iterate">',
            '    <rdfs:subClassOf rdf:resource="owls:ControlConstruct"/>',
            '    <rdfs:comment>Abstract iteration construct (superclass of Repeat-While and Repeat-Until)</rdfs:comment>',
            '</owl:Class>',
            '',
            '<!-- Repeat-While: test condition first; loop body executes while condition is true -->',
            '<owl:Class rdf:about="owls:Repeat-While">',
            '    <rdfs:subClassOf rdf:resource="owls:Iterate"/>',
            '    <rdfs:comment>Execute whileProcess repeatedly while whileCondition holds</rdfs:comment>',
            '</owl:Class>',
            '',
            '<owl:DatatypeProperty rdf:about="owls:whileCondition">',
            '    <rdfs:comment>Condition tested before each iteration of a Repeat-While</rdfs:comment>',
            '    <rdfs:domain rdf:resource="owls:Repeat-While"/>',
            '    <rdfs:range rdf:resource="&xsd;string"/>',
            '</owl:DatatypeProperty>',
            '',
            '<owl:ObjectProperty rdf:about="owls:whileProcess">',
            '    <rdfs:comment>The process body of a Repeat-While construct</rdfs:comment>',
            '    <rdfs:domain rdf:resource="owls:Repeat-While"/>',
            '    <rdfs:range rdf:resource="owls:ControlConstruct"/>',
            '</owl:ObjectProperty>',
            '',
            '<!-- Repeat-Until: execute body first, then test condition; exits when condition is true -->',
            '<owl:Class rdf:about="owls:Repeat-Until">',
            '    <rdfs:subClassOf rdf:resource="owls:Iterate"/>',
            '    <rdfs:comment>Execute untilProcess, then test untilCondition; exit when condition holds</rdfs:comment>',
            '</owl:Class>',
            '',
            '<owl:DatatypeProperty rdf:about="owls:untilCondition">',
            '    <rdfs:comment>Condition tested after each iteration of a Repeat-Until</rdfs:comment>',
            '    <rdfs:domain rdf:resource="owls:Repeat-Until"/>',
            '    <rdfs:range rdf:resource="&xsd;string"/>',
            '</owl:DatatypeProperty>',
            '',
            '<owl:ObjectProperty rdf:about="owls:untilProcess">',
            '    <rdfs:comment>The process body of a Repeat-Until construct</rdfs:comment>',
            '    <rdfs:domain rdf:resource="owls:Repeat-Until"/>',
            '    <rdfs:range rdf:resource="owls:ControlConstruct"/>',
            '</owl:ObjectProperty>',
            '',
        ]
        return lines

    # OWL-S construct instances derived from BPMN analysis

    # Emit OWL-S control construct instances derived from graph analysis. These wrap the flat BPMN individuals declared elsewhere in the file.
    def _owls_construct_instances(self) -> List[str]:
        """
        Emit OWL-S control construct instances derived from graph analysis.
        These wrap the flat BPMN individuals declared elsewhere in the file.
        """
        lines = [
            '<!-- ============================================================ -->',
            '<!-- OWL-S Control Construct Instances (derived from BPMN graph)   -->',
            '<!-- ============================================================ -->',
            '',
        ]
        self._counter = 0
        cf_emitted = Counter()

        # 1. Sequence instances
        sequences = self._detect_sequences()
        if sequences:
            lines.append('<!-- Sequence constructs: ordered chains of activities -->')
        for chain in sequences:
            uid = self._uid('Seq')
            label = ' → '.join(chain)
            lines.append(f'<owls:Sequence rdf:about="bpmn:{uid}">')
            lines.append(f'    <rdfs:label>Sequential chain: {chain[0]} to {chain[-1]}</rdfs:label>')
            lines.append(f'    <rdfs:comment>{label}</rdfs:comment>')
            for node in chain:
                lines.append(f'    <owls:components rdf:resource="bpmn:{node}"/>')
            lines.append('</owls:Sequence>')
            lines.append('')
            cf_emitted['Sequence'] += 1

        # 2. If-Then-Else instances (from XOR / inclusive gateways)
        if_patterns = self._detect_if_then_else()
        if if_patterns:
            lines.append('<!-- If-Then-Else constructs: conditional branching from gateway decisions -->')
        for p in if_patterns:
            uid = self._uid('ITE')
            lines.append(f'<owls:If-Then-Else rdf:about="bpmn:{uid}">')
            lines.append(f'    <rdfs:label>If-Then-Else: {p["gw_name"]}</rdfs:label>')
            lines.append(f'    <rdfs:comment>XOR gateway decision derived from BPMN exclusive gateway {p["gw_id"]}</rdfs:comment>')
            lines.append(f'    <owls:ifCondition rdf:datatype="&xsd;string">{p["condition"]}</owls:ifCondition>')
            lines.append(f'    <owls:then rdf:resource="bpmn:{p["then_id"]}"/>')
            if p['else_id']:
                lines.append(f'    <owls:else rdf:resource="bpmn:{p["else_id"]}"/>')
            lines.append('</owls:If-Then-Else>')
            lines.append('')
            cf_emitted['If-Then-Else'] += 1

        # 3. Repeat-While instances (from back-edges / loops)
        loops = self._detect_loops()
        if loops:
            lines.append('<!-- Repeat-While constructs: feedback loops detected via topological back-edges -->')
        for loop in loops:
            uid = self._uid('RW')
            cond = loop['condition'] if loop['condition'] else 'continueCondition'
            lines.append(f'<owls:Repeat-While rdf:about="bpmn:{uid}">')
            lines.append(f'    <rdfs:label>Repeat-While: loop body starting at {loop["loop_body_id"]}</rdfs:label>')
            lines.append(f'    <rdfs:comment>Back-edge from {loop["back_src_id"]} to {loop["loop_body_id"]} detected by topological sort</rdfs:comment>')
            lines.append(f'    <owls:whileCondition rdf:datatype="&xsd;string">{cond}</owls:whileCondition>')
            lines.append(f'    <owls:whileProcess rdf:resource="bpmn:{loop["loop_body_id"]}"/>')
            lines.append('</owls:Repeat-While>')
            lines.append('')
            cf_emitted['Repeat-While'] += 1

        # 4. Split / Split+Join instances (from parallel gateways)
        splits = self._detect_splits()
        if splits:
            lines.append('<!-- Split / Split+Join constructs: parallel execution from AND gateways -->')
        for sp in splits:
            uid = self._uid('Split')
            cls = 'owls:Split-Join' if sp['type'] == 'Split+Join' else 'owls:Split'
            lines.append(f'<{cls} rdf:about="bpmn:{uid}">')
            lines.append(f'    <rdfs:label>{sp["type"]}: {sp["name"]}</rdfs:label>')
            for branch in sp['branches']:
                lines.append(f'    <owls:components rdf:resource="bpmn:{branch}"/>')
            lines.append(f'</{cls}>')
            lines.append('')
            cf_emitted[sp['type']] += 1

        # Summary comment
        summary_parts = [f'{count} {kind}' for kind, count in sorted(cf_emitted.items())]
        lines.append(f'<!-- OWL-S construct summary: {", ".join(summary_parts) if summary_parts else "none"} -->')
        lines.append('')
        return lines


    # Generate the full OWL document as a string, including namespaces, ontology declaration, class hierarchy, and construct instances.
    def generate_owl(self) -> str:
        lines = []

        # Header — include all namespaces
        lines.append('<?xml version="1.0" encoding="UTF-8"?>')
        lines.append('<!DOCTYPE rdf:RDF [')
        lines.append(f'    <!ENTITY xsd  "{XSD_NS}">')
        lines.append(']>')
        lines.append('<rdf:RDF')
        lines.append(f'    xmlns:rdf="{RDF_NS}"')
        lines.append(f'    xmlns:rdfs="{RDFS_NS}"')
        lines.append(f'    xmlns:owl="{OWL_NS}"')
        lines.append(f'    xmlns:xsd="{XSD_NS}"')
        lines.append(f'    xmlns:owls="{OWLS_NS}"')
        lines.append(f'    xmlns:bpmn="{BPMN_NS}">')
        lines.append('')

        # Ontology declaration
        lines.append(f'<owl:Ontology rdf:about="{BPMN_NS}">')
        lines.append('    <owl:versionInfo>2.0</owl:versionInfo>')
        lines.append(f'    <owl:imports rdf:resource="{OWLS_NS}"/>')
        lines.append('    <rdfs:comment>BPMN-to-KAT ontology with full OWL-S control construct class hierarchy</rdfs:comment>')
        lines.append('</owl:Ontology>')
        lines.append('')

        # OWL-S class hierarchy
        lines.extend(self._owls_class_hierarchy())

        # BPMN-specific class / property declarations
        lines.append('<!-- ============================================================ -->')
        lines.append('<!-- BPMN Individual Class Declarations                           -->')
        lines.append('<!-- ============================================================ -->')
        lines.append('')
        lines.append('<owl:Class rdf:about="bpmn:Activity"/>')
        lines.append('<owl:Class rdf:about="bpmn:Gateway"/>')
        lines.append('<owl:Class rdf:about="bpmn:Event"/>')
        lines.append('')
        lines.append('<owl:ObjectProperty rdf:about="bpmn:precedes"/>')
        lines.append('<owl:ObjectProperty rdf:about="bpmn:triggers"/>')
        lines.append('<owl:ObjectProperty rdf:about="bpmn:monitors"/>')
        lines.append('<owl:DatatypeProperty rdf:about="bpmn:condition"/>')
        lines.append('<owl:DatatypeProperty rdf:about="bpmn:phase"/>')
        lines.append('<owl:DatatypeProperty rdf:about="bpmn:kwokStage"/>')
        lines.append('<owl:DatatypeProperty rdf:about="bpmn:eventKind"/>')
        lines.append('<owl:DatatypeProperty rdf:about="bpmn:controlFlow"/>')
        # KAT resource constraint properties
        lines.append('<owl:DatatypeProperty rdf:about="bpmn:katCpuStart"/>')
        lines.append('<owl:DatatypeProperty rdf:about="bpmn:katCpuRequest"/>')
        lines.append('<owl:DatatypeProperty rdf:about="bpmn:katCpuLimit"/>')
        lines.append('<owl:DatatypeProperty rdf:about="bpmn:katMemoryStart"/>')
        lines.append('<owl:DatatypeProperty rdf:about="bpmn:katMemoryRequest"/>')
        lines.append('<owl:DatatypeProperty rdf:about="bpmn:katMemoryLimit"/>')
        lines.append('<owl:DatatypeProperty rdf:about="bpmn:katAutoscalerType"/>')
        lines.append('<owl:DatatypeProperty rdf:about="bpmn:katHpaMinReplicas"/>')
        lines.append('<owl:DatatypeProperty rdf:about="bpmn:katHpaMaxReplicas"/>')
        lines.append('<owl:DatatypeProperty rdf:about="bpmn:katHpaCPUAverage"/>')
        lines.append('<owl:DatatypeProperty rdf:about="bpmn:katHpaMemoryAverage"/>')
        lines.append('<owl:DatatypeProperty rdf:about="bpmn:katVpaMinCPU"/>')
        lines.append('<owl:DatatypeProperty rdf:about="bpmn:katVpaMaxCPU"/>')
        lines.append('<owl:DatatypeProperty rdf:about="bpmn:katVpaMinMemory"/>')
        lines.append('<owl:DatatypeProperty rdf:about="bpmn:katVpaMaxMemory"/>')
        lines.append('<owl:DatatypeProperty rdf:about="bpmn:katWorkloadDistribution"/>')
        lines.append('<owl:DatatypeProperty rdf:about="bpmn:katWorkloadTimeframe"/>')
        lines.append('<owl:DatatypeProperty rdf:about="bpmn:katWorkloadRequests"/>')
        lines.append('<owl:DatatypeProperty rdf:about="bpmn:katWorkProcessTime"/>')
        lines.append('<owl:DatatypeProperty rdf:about="bpmn:katWorkProcessCPU"/>')
        lines.append('<owl:DatatypeProperty rdf:about="bpmn:katWorkProcessMemory"/>')
        lines.append('<owl:DatatypeProperty rdf:about="bpmn:katFailureRate"/>')
        lines.append('<owl:DatatypeProperty rdf:about="bpmn:katFailureInterval"/>')
        lines.append('<owl:DatatypeProperty rdf:about="bpmn:katFailureType"/>')
        lines.append('')

        # Flat BPMN individual declarations (Layer 1)
        lines.append('<!-- ============================================================ -->')
        lines.append('<!-- Layer 1: Flat BPMN Individuals                               -->')
        lines.append('<!-- (used by owl_to_yaml.py to generate KAT YAML config)          -->')
        lines.append('<!-- ============================================================ -->')
        lines.append('')

        for ev in self.start_events:
            lines.append(f'<!-- Start Event: {ev["name"]} -->')
            lines.append(f'<bpmn:Event rdf:about="bpmn:{ev["id"]}">')
            lines.append(f'    <rdfs:label>{_html.escape(ev["name"])}</rdfs:label>')
            lines.append(f'    <bpmn:eventKind>start</bpmn:eventKind>')
            lines.append('</bpmn:Event>')
            lines.append('')

        for ev in self.end_events:
            lines.append(f'<!-- End Event: {ev["name"]} -->')
            lines.append(f'<bpmn:Event rdf:about="bpmn:{ev["id"]}">')
            lines.append(f'    <rdfs:label>{_html.escape(ev["name"])}</rdfs:label>')
            lines.append(f'    <bpmn:eventKind>end</bpmn:eventKind>')
            lines.append('</bpmn:Event>')
            lines.append('')

        for task in self.tasks:
            lines.append(f'<!-- Activity: {task["name"]} -->')
            lines.append(f'<bpmn:Activity rdf:about="bpmn:{task["id"]}">') 
            lines.append(f'    <rdfs:label>{_html.escape(task["name"])}</rdfs:label>')
            lines.append(f'    <bpmn:type>{task["type"]}</bpmn:type>')
            # Emit KAT resource extension properties if present on this task
            kat = task.get('kat', {})
            res = kat.get('resource', {})
            if res.get('cpuStart'):       lines.append(f'    <bpmn:katCpuStart>{res["cpuStart"]}</bpmn:katCpuStart>')
            if res.get('cpuRequest'):     lines.append(f'    <bpmn:katCpuRequest>{res["cpuRequest"]}</bpmn:katCpuRequest>')
            if res.get('cpuLimit'):       lines.append(f'    <bpmn:katCpuLimit>{res["cpuLimit"]}</bpmn:katCpuLimit>')
            if res.get('memoryStart'):    lines.append(f'    <bpmn:katMemoryStart>{res["memoryStart"]}</bpmn:katMemoryStart>')
            if res.get('memoryRequest'):  lines.append(f'    <bpmn:katMemoryRequest>{res["memoryRequest"]}</bpmn:katMemoryRequest>')
            if res.get('memoryLimit'):    lines.append(f'    <bpmn:katMemoryLimit>{res["memoryLimit"]}</bpmn:katMemoryLimit>')
            wl = kat.get('workload', {})
            if wl.get('distribution'):    lines.append(f'    <bpmn:katWorkloadDistribution>{wl["distribution"]}</bpmn:katWorkloadDistribution>')
            if wl.get('timeframe'):       lines.append(f'    <bpmn:katWorkloadTimeframe>{wl["timeframe"]}</bpmn:katWorkloadTimeframe>')
            if wl.get('requests'):        lines.append(f'    <bpmn:katWorkloadRequests>{wl["requests"]}</bpmn:katWorkloadRequests>')
            if wl.get('workProcessTime'): lines.append(f'    <bpmn:katWorkProcessTime>{wl["workProcessTime"]}</bpmn:katWorkProcessTime>')
            if wl.get('workProcessCPU'):  lines.append(f'    <bpmn:katWorkProcessCPU>{wl["workProcessCPU"]}</bpmn:katWorkProcessCPU>')
            if wl.get('workProcessMemory'): lines.append(f'    <bpmn:katWorkProcessMemory>{wl["workProcessMemory"]}</bpmn:katWorkProcessMemory>')
            fi = kat.get('failure', {})
            if fi.get('rate'):            lines.append(f'    <bpmn:katFailureRate>{fi["rate"]}</bpmn:katFailureRate>')
            if fi.get('interval'):        lines.append(f'    <bpmn:katFailureInterval>{fi["interval"]}</bpmn:katFailureInterval>')
            if fi.get('type'):            lines.append(f'    <bpmn:katFailureType>{fi["type"]}</bpmn:katFailureType>')
            lines.append('</bpmn:Activity>')
            lines.append('')

        # Emit process-level KAT config (autoscaler, workload) as a dedicated individual
        # so owl_to_yaml.py can read the autoscaler type and generate the correct block.
        as_cfg = self.kat_process.get('autoscaler', {})
        wl_cfg = self.kat_process.get('workload', {})
        res_cfg = self.kat_process.get('resource', {})
        fi_cfg = self.kat_process.get('failure', {})
        if as_cfg or wl_cfg or res_cfg or fi_cfg:
            lines.append('<!-- Process-level KAT configuration (autoscaler / workload / resource / failure) -->')
            lines.append('<bpmn:Activity rdf:about="bpmn:_kat_process_config">')
            lines.append('    <rdfs:label>KAT Process Configuration</rdfs:label>')
            lines.append('    <bpmn:type>kat-process-config</bpmn:type>')
            if as_cfg.get('type'):           lines.append(f'    <bpmn:katAutoscalerType>{as_cfg["type"]}</bpmn:katAutoscalerType>')
            if as_cfg.get('hpaMinReplicas'): lines.append(f'    <bpmn:katHpaMinReplicas>{as_cfg["hpaMinReplicas"]}</bpmn:katHpaMinReplicas>')
            if as_cfg.get('hpaMaxReplicas'): lines.append(f'    <bpmn:katHpaMaxReplicas>{as_cfg["hpaMaxReplicas"]}</bpmn:katHpaMaxReplicas>')
            if as_cfg.get('hpaCPUAverage'):  lines.append(f'    <bpmn:katHpaCPUAverage>{as_cfg["hpaCPUAverage"]}</bpmn:katHpaCPUAverage>')
            if as_cfg.get('hpaMemoryAverage'): lines.append(f'    <bpmn:katHpaMemoryAverage>{as_cfg["hpaMemoryAverage"]}</bpmn:katHpaMemoryAverage>')
            if as_cfg.get('vpaMinCPU'):      lines.append(f'    <bpmn:katVpaMinCPU>{as_cfg["vpaMinCPU"]}</bpmn:katVpaMinCPU>')
            if as_cfg.get('vpaMaxCPU'):      lines.append(f'    <bpmn:katVpaMaxCPU>{as_cfg["vpaMaxCPU"]}</bpmn:katVpaMaxCPU>')
            if as_cfg.get('vpaMinMemory'):   lines.append(f'    <bpmn:katVpaMinMemory>{as_cfg["vpaMinMemory"]}</bpmn:katVpaMinMemory>')
            if as_cfg.get('vpaMaxMemory'):   lines.append(f'    <bpmn:katVpaMaxMemory>{as_cfg["vpaMaxMemory"]}</bpmn:katVpaMaxMemory>')
            # Process-level resource overrides
            if res_cfg.get('cpuStart'):      lines.append(f'    <bpmn:katCpuStart>{res_cfg["cpuStart"]}</bpmn:katCpuStart>')
            if res_cfg.get('cpuRequest'):    lines.append(f'    <bpmn:katCpuRequest>{res_cfg["cpuRequest"]}</bpmn:katCpuRequest>')
            if res_cfg.get('cpuLimit'):      lines.append(f'    <bpmn:katCpuLimit>{res_cfg["cpuLimit"]}</bpmn:katCpuLimit>')
            if res_cfg.get('memoryStart'):   lines.append(f'    <bpmn:katMemoryStart>{res_cfg["memoryStart"]}</bpmn:katMemoryStart>')
            if res_cfg.get('memoryRequest'): lines.append(f'    <bpmn:katMemoryRequest>{res_cfg["memoryRequest"]}</bpmn:katMemoryRequest>')
            if res_cfg.get('memoryLimit'):   lines.append(f'    <bpmn:katMemoryLimit>{res_cfg["memoryLimit"]}</bpmn:katMemoryLimit>')
            # Process-level workload overrides
            if wl_cfg.get('distribution'):   lines.append(f'    <bpmn:katWorkloadDistribution>{wl_cfg["distribution"]}</bpmn:katWorkloadDistribution>')
            if wl_cfg.get('timeframe'):       lines.append(f'    <bpmn:katWorkloadTimeframe>{wl_cfg["timeframe"]}</bpmn:katWorkloadTimeframe>')
            if wl_cfg.get('requests'):        lines.append(f'    <bpmn:katWorkloadRequests>{wl_cfg["requests"]}</bpmn:katWorkloadRequests>')
            if wl_cfg.get('workProcessTime'):lines.append(f'    <bpmn:katWorkProcessTime>{wl_cfg["workProcessTime"]}</bpmn:katWorkProcessTime>')
            if wl_cfg.get('workProcessCPU'): lines.append(f'    <bpmn:katWorkProcessCPU>{wl_cfg["workProcessCPU"]}</bpmn:katWorkProcessCPU>')
            if wl_cfg.get('workProcessMemory'): lines.append(f'    <bpmn:katWorkProcessMemory>{wl_cfg["workProcessMemory"]}</bpmn:katWorkProcessMemory>')
            # Process-level failure injection
            if fi_cfg.get('rate'):            lines.append(f'    <bpmn:katFailureRate>{fi_cfg["rate"]}</bpmn:katFailureRate>')
            if fi_cfg.get('interval'):        lines.append(f'    <bpmn:katFailureInterval>{fi_cfg["interval"]}</bpmn:katFailureInterval>')
            if fi_cfg.get('type'):            lines.append(f'    <bpmn:katFailureType>{fi_cfg["type"]}</bpmn:katFailureType>')
            lines.append('</bpmn:Activity>')
            lines.append('')

        for gw in self.gateways:
            lines.append(f'<!-- Gateway: {gw["name"]} ({gw["type"]}) -->')
            lines.append(f'<bpmn:Gateway rdf:about="bpmn:{gw["id"]}">')
            lines.append(f'    <rdfs:label>{_html.escape(gw["name"])}</rdfs:label>')
            lines.append(f'    <bpmn:gatewayType>{gw["type"]}</bpmn:gatewayType>')
            lines.append('</bpmn:Gateway>')
            lines.append('')

        # Sequence flow relationships with control flow annotations
        lines.append('<!-- Sequence Flow Relationships (with OWL-S control flow annotations) -->')
        gateway_ids = {gw['id'] for gw in self.gateways}
        for flow in self.sequence_flows:
            s, t = flow['sourceRef'], flow['targetRef']
            cf = self._flow_cf.get((s, t), 'sequential')
            lines.append(f'<rdf:Description rdf:about="bpmn:{s}">')
            if s in gateway_ids:
                lines.append(f'    <bpmn:triggers rdf:resource="bpmn:{t}"/>')
                if flow['name']:
                    lines.append(f'    <bpmn:condition>{flow["name"]}</bpmn:condition>')
            else:
                lines.append(f'    <bpmn:precedes rdf:resource="bpmn:{t}"/>')
            lines.append(f'    <bpmn:controlFlow>{cf}</bpmn:controlFlow>')
            lines.append('</rdf:Description>')
            lines.append('')

        # OWL-S construct instances (Layer 2)
        lines.append('<!-- ============================================================ -->')
        lines.append('<!-- Layer 2: OWL-S Control Construct Instances                   -->')
        lines.append('<!-- (formal semantic layer for reasoning and academic claims)     -->')
        lines.append('<!-- ============================================================ -->')
        lines.append('')
        lines.extend(self._owls_construct_instances())

        lines.append('</rdf:RDF>')
        return '\n'.join(lines)


    # Main entry point: parse BPMN and write OWL-S output, with summary statistics.
    def convert(self, output_file: str) -> None:
        """Parse BPMN and write OWL-S output."""
        self.parse()
        owl_content = self.generate_owl()

        cf_counts = Counter(self._flow_cf.values())

        with open(output_file, 'w') as f:
            f.write(owl_content)

        print(f"  ✓ Converted {self.bpmn_file} → {output_file}")
        print(f"    Layer 1 (BPMN individuals):")
        print(f"      - {len(self.start_events)} start event(s), {len(self.end_events)} end event(s)")
        print(f"      - {len(self.tasks)} activity/activities, {len(self.gateways)} gateway(s)")
        print(f"    Layer 2 (OWL-S control constructs):")
        for cft, count in sorted(cf_counts.items()):
            print(f"      • {cft}: {count} edge(s)")
        seqs  = self._detect_sequences()
        loops = self._detect_loops()
        iftes = self._detect_if_then_else()
        spls  = self._detect_splits()
        print(f"      • Sequence instances:     {len(seqs)}")
        print(f"      • If-Then-Else instances: {len(iftes)}")
        print(f"      • Repeat-While instances: {len(loops)}")
        print(f"      • Split instances:        {len(spls)}")


def main():
    if len(sys.argv) != 3:
        print("Usage: python bpmn_to_owl.py <input.bpmn> <output.owl>")
        sys.exit(1)
    BPMNToOWL(sys.argv[1]).convert(sys.argv[2])


if __name__ == "__main__":
    main()
