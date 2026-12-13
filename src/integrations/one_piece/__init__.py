"""Compatibility imports for the former Wabi Record integration path."""

import importlib
import sys

from integrations import wabi_record

for module in ("balancing_cube_import", "balancing_cube_trace", "client", "mechanical_bridge"):
    sys.modules[f"{__name__}.{module}"] = importlib.import_module(f"integrations.wabi_record.{module}")

sys.modules[__name__] = wabi_record
