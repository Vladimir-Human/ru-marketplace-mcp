"""The provider, not the WB connector, owns SDK exception recognition."""

import ast
from pathlib import Path

import pytest
from wb_connector import dom_transport


@pytest.mark.req("R-BROWSER-PROVIDER", "R-WB-DOM-NAVIGATION-RETRY")
def test_dom_transport_does_not_import_browser_sdk():
    tree = ast.parse(Path(dom_transport.__file__).read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            assert (node.module or "").split(".")[0] != "playwright"
        elif isinstance(node, ast.Import):
            assert all(alias.name.split(".")[0] != "playwright" for alias in node.names)
