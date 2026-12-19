"""Load the optional record backend, including the pinned historical wheel."""

from functools import lru_cache
from importlib import import_module
from importlib.util import find_spec

# Record core package names, newest first. A checkout made between the two
# renames provides `wabi_record`; the pinned historical wheel provides `onepiece`.
_PACKAGE_NAMES = ("wabi_ledger", "wabi_record")


@lru_cache(maxsize=1)
def _package_name() -> str:
    for name in _PACKAGE_NAMES:
        if find_spec(name) is not None:
            return name
    return "onepiece"


def record_module(name: str = ""):
    package = _package_name()
    return import_module(f"{package}.{name}" if name else package)
