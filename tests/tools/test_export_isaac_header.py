import importlib.util
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "website/scripts/export-isaac.py"
spec = importlib.util.spec_from_file_location("export_isaac", SCRIPT)
export_isaac = importlib.util.module_from_spec(spec)
spec.loader.exec_module(export_isaac)


@pytest.mark.parametrize("name", ["One-Piece", "Wabi Record", "Wabi Ledger"])
def test_audited_report_header_links_site_and_viewer(name):
    page = f'<nav><a href="#">{name} / Engineering Agents</a></nav>'
    linked = export_isaac.link_report_header(page)
    assert 'href="#"' not in linked
    assert '<a href="/isaac/viewer/">Filterable campaign viewer</a>' in linked


def test_missing_report_header_fails():
    with pytest.raises(ValueError, match="Report header not found"):
        export_isaac.link_report_header("<nav>No header</nav>")
