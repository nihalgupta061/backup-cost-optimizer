"""Read Terraform files as plain Python data, so that tests can check what a configuration allows."""

import pathlib

import hcl2

ROOT = pathlib.Path(__file__).resolve().parents[1]


def _plain(value):
    # python-hcl2 keeps the quotes around literal strings. Expressions stay as "${...}" text.
    if isinstance(value, str):
        return value[1:-1] if len(value) >= 2 and value[0] == value[-1] == '"' else value
    if isinstance(value, list):
        return [_plain(item) for item in value]
    if isinstance(value, dict):
        return {_plain(key): _plain(item) for key, item in value.items() if key != "__is_block__"}
    return value


def terraform(name):
    """Return (resources, variables, locals) of one file: resources[type][name] is the block's body."""
    parsed = _plain(hcl2.loads((ROOT / name).read_text()))
    resources, variables, local_values = {}, {}, {}
    for entry in parsed.get("resource", []):
        for resource_type, named in entry.items():
            resources.setdefault(resource_type, {}).update(named)
    for entry in parsed.get("variable", []):
        variables.update(entry)
    for entry in parsed.get("locals", []):
        local_values.update(entry)
    return resources, variables, local_values
