"""Load the optional record backend, including the pinned historical wheel."""

from functools import lru_cache
from importlib import import_module
from importlib.util import find_spec


@lru_cache(maxsize=1)
def _package_name() -> str:
    return "wabi_ledger" if find_spec("wabi_ledger") is not None else "onepiece"


def record_module(name: str = ""):
    package = _package_name()
    return import_module(f"{package}.{name}" if name else package)
