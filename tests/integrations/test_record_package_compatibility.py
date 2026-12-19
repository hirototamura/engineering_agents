import importlib
import subprocess
import sys

import pytest

from integrations.wabi_ledger import _package


@pytest.fixture
def installed(monkeypatch):
    def select(*names):
        _package._package_name.cache_clear()
        monkeypatch.setattr(_package, "find_spec", lambda name: object() if name in names else None)
    yield select
    _package._package_name.cache_clear()


@pytest.mark.parametrize(("names", "expected"), [
    (("wabi_ledger", "wabi_record", "onepiece"), "wabi_ledger"),
    # A checkout between the renames has wabi_record plus a CLI-only onepiece package.
    (("wabi_record", "onepiece"), "wabi_record"),
    (("onepiece",), "onepiece"),
])
def test_record_package_prefers_the_newest_installed_name(installed, names, expected):
    installed(*names)
    assert _package._package_name() == expected


@pytest.mark.parametrize("legacy", ["integrations.one_piece", "integrations.wabi_record"])
def test_former_integration_paths_share_current_modules(legacy):
    package = importlib.import_module(legacy)
    current = importlib.import_module("integrations.wabi_ledger")
    assert package.export_run_provenance is current.export_run_provenance
    for module in ("balancing_cube_trace", "client", "mechanical_bridge"):
        assert importlib.import_module(f"{legacy}.{module}") is importlib.import_module(f"integrations.wabi_ledger.{module}")
    assert (importlib.import_module(f"{legacy}.balancing_cube_import")
            is importlib.import_module("integrations.wabi_ledger.balancing_cube_import"))


@pytest.mark.parametrize("legacy", ["integrations.one_piece", "integrations.wabi_record"])
def test_former_importer_commands_still_run(legacy):
    result = subprocess.run([sys.executable, "-m", f"{legacy}.balancing_cube_import", "--help"],
                            capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stderr
