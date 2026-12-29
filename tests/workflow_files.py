"""Read the GitHub workflows of this repository, for the tests that pin what they do."""

from __future__ import annotations

from pathlib import Path

import yaml

WORKFLOWS = Path(__file__).resolve().parent.parent / '.github' / 'workflows'


def load(name: str) -> dict:
    return yaml.safe_load((WORKFLOWS / name).read_text())


def triggers(workflow: dict) -> dict:
    # YAML 1.1 reads the key `on` as the boolean true.
    return workflow.get('on') or workflow[True]


def runs(job: dict) -> list[str]:
    """The command of each step of a job, in order. A step that uses an action gives ''."""
    return [step.get('run', '') for step in job['steps']]
