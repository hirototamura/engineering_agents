"""Keep the bytes of digest-checked Cube evaluator files independent of renames.

`BalancingCubeAdapter._code_digests()` hashes these files in full, and
`tools.replay_cube_cpu_reference` refuses a recorded run whose digests differ.
A changed import line therefore blocks replay of every earlier run. These files
import the record core only through the frozen `onepiece` compatibility name,
which every record core release keeps, and never through an integration path.
"""

import ast
from pathlib import Path

import scenario.balancing_cube.adapter as adapter

HASHED = [Path(adapter.__file__).with_name(name) for name in ("adapter.py", "design.py", "evaluation.py")]
RECORD_CORE_NAMES = ("onepiece", "wabi_record", "wabi_ledger", "integrations")


def _imports(path):
    for node in ast.walk(ast.parse(path.read_text())):
        if isinstance(node, ast.ImportFrom) and node.level == 0:
            yield node.module
        elif isinstance(node, ast.Import):
            yield from (alias.name for alias in node.names)


def test_hashed_files_match_the_digest_list():
    assert {path.name for path in HASHED} <= set(adapter.BalancingCubeAdapter._code_digests())


def test_hashed_files_import_the_record_core_only_through_the_frozen_name():
    for path in HASHED:
        for module in _imports(path):
            root = module.split(".")[0]
            if root in RECORD_CORE_NAMES:
                assert root == "onepiece", f"{path.name} imports {module}; keep hashed bytes rename-independent"
