import xml.etree.ElementTree as ET
import glob

files = glob.glob('Options/BPMN-Pipeline/Scenario/**/*.bpmn', recursive=True)

for file in files:
    try:
        tree = ET.parse(file)
        root = tree.getroot()
        ns = {
            'bpmn': 'http://www.omg.org/spec/BPMN/20100524/MODEL',
            'bpmndi': 'http://www.omg.org/spec/BPMN/20100524/DI',
        }
        
        # Collect all semantic IDs
        semantic_ids = set()
        for elem in root.findall('.//bpmn:process//*[@id]', ns):
            semantic_ids.add(elem.attrib['id'])
        process = root.find('.//bpmn:process', ns)
        if process is not None and 'id' in process.attrib:
            semantic_ids.add(process.attrib['id'])
            
        # Collect all diagram element refs
        di_refs = set()
        for shape in root.findall('.//bpmndi:BPMNShape', ns):
            if 'bpmnElement' in shape.attrib:
                di_refs.add(shape.attrib['bpmnElement'])
        for edge in root.findall('.//bpmndi:BPMNEdge', ns):
            if 'bpmnElement' in edge.attrib:
                di_refs.add(edge.attrib['bpmnElement'])
        
        missing_semantics = di_refs - semantic_ids
        unmapped_semantics = semantic_ids - di_refs
        
        print(f"File: {file}")
        if missing_semantics:
            print(f"  DI references semantic IDs that don't exist: {missing_semantics}")
        else:
            print("  All DI references are valid.")
            
        diagram = root.find('.//bpmndi:BPMNDiagram', ns)
        if diagram is None:
            print("  ERROR: Missing BPMNDiagram block.")
            
    except Exception as e:
        print(f"File: {file} failed to parse: {e}")

