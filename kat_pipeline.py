"""
Author: Seanavchattopadhyay

KAT Pipeline — Unified BPMN → OWL → YAML runner.

Usage (standalone):
    python3 kat_pipeline.py workflow.bpmn
    python3 kat_pipeline.py workflow.bpmn --output-dir pipeline_output

Usage (from KAT.py — triggered automatically when a .bpmn file is passed):
    python3 KAT.py Periodic_Job.bpmn


"""
# importing necessary libraries and modules
import argparse
import os
import sys
from pathlib import Path

from bpmn_to_owl import BPMNToOWL
from owl_to_yaml import OWLToYAML


# Main Pipeline Function Definition
# Orchestrates the full BPMN → OWL → YAML conversion process, handling file paths, intermediate artefacts, and user feedback through console output. It ensures that the input BPMN file exists, creates necessary directories for intermediate files, and provides clear status updates at each stage of the pipeline.
def run_pipeline(bpmn_path: str, output_dir: str = 'pipeline_output') -> str:
    """
    Run the full BPMN → OWL → YAML pipeline.

    Args:
        bpmn_path:  Path to the source BPMN file.
        output_dir: Directory for intermediate OWL file. The final YAML is
                    written to the same directory as the BPMN file (or cwd if
                    the path has no directory component).

    Returns:
        Absolute path to the generated YAML configuration file.
    """
    if not os.path.exists(bpmn_path):
        print(f"Error: BPMN file not found: {bpmn_path}", file=sys.stderr)
        sys.exit(1)

    # Intermediate and output paths
    os.makedirs(output_dir, exist_ok=True)
    base_name = Path(bpmn_path).stem

    # OWL goes into pipeline_output/ (intermediate artefact)
    owl_path = os.path.join(output_dir, f'{base_name}.owl')

    # YAML goes next to the original BPMN file (or cwd for bare filenames)
    bpmn_dir = os.path.dirname(os.path.abspath(bpmn_path))
    yaml_path = os.path.join(bpmn_dir, f'{base_name}.yaml')

    print('=' * 60)
    print('  KAT BPMN Pipeline')
    print('=' * 60)

    # Stage 1: BPMN → OWL
    print(f'\n[1/2] BPMN → OWL  ({os.path.basename(bpmn_path)} → {owl_path})')
    BPMNToOWL(bpmn_path).convert(owl_path)

    # Stage 2: OWL → YAML
    print(f'\n[2/2] OWL → YAML  ({owl_path} → {yaml_path})')
    OWLToYAML(owl_path, bpmn_file=bpmn_path).convert(yaml_path)

    print('\n' + '=' * 60)
    print('  ✓ Pipeline complete!')
    print(f'  OWL  : {owl_path}')
    print(f'  YAML : {yaml_path}')
    print('=' * 60 + '\n')

    return yaml_path


if __name__ == '__main__':
    parser = argparse.ArgumentParser(
        description='BPMN → OWL → YAML pipeline for KAT.'
    )
    parser.add_argument('bpmn_file', help='Path to the input .bpmn file')
    parser.add_argument(
        '--output-dir', default='pipeline_output',
        help='Directory for intermediate OWL file (default: pipeline_output/)'
    )
    args = parser.parse_args()
    run_pipeline(args.bpmn_file, args.output_dir)
