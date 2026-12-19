"""Compatibility imports for the original `integrations.one_piece` path."""

import importlib
import sys

from integrations.wabi_ledger import build_provenance_records, export_run_provenance

__all__ = ["build_provenance_records", "export_run_provenance"]

for module in ("balancing_cube_trace", "client", "mechanical_bridge"):
    target = importlib.import_module(f"integrations.wabi_ledger.{module}")
    sys.modules[f"{__name__}.{module}"] = target
    globals()[module] = target
