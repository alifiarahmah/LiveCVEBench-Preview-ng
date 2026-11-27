"""JSON and YAML file helpers that tolerate missing or malformed files."""

import json
from pathlib import Path

import yaml

from .process import ConfigurationNeeded


def read_json(path):
    """Return the JSON object at path, or an empty dict when it is absent or invalid."""
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def write_json_atomic(path, data):
    """Write JSON through a sibling temporary file so readers never see a partial file."""
    path = Path(path)
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    temporary.replace(path)


def load_mapping(path):
    """Read a YAML file that must contain a mapping."""
    data = yaml.safe_load(Path(path).read_text())
    if not isinstance(data, dict):
        raise ConfigurationNeeded(f"{Path(path).name} must contain a mapping")
    return data
