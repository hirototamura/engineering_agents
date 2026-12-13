"""Compatibility entry point for the historical Balancing Cube importer."""

import sys

from integrations.wabi_record import balancing_cube_import

if __name__ == "__main__":
    raise SystemExit(balancing_cube_import.main())

sys.modules[__name__] = balancing_cube_import
