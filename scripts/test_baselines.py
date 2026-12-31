"""Malformed or stale fixture evidence is not a candidate for baseline approval."""
# START_MODULE_CONTRACT
# PURPOSE: Require the existing provenance gate before running a fixture adapter.
# SCOPE: Isolated copy of a real capture and its sidecar, no requests or browser.
# DEPENDS: pytest; scripts.check_baselines,check_provenance; stdlib shutil,pathlib.
# LINKS: M-CHECK-BASELINES; R-GOLDEN-BASELINES.update; R-FIXTURES.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# test_bad_provenance_cannot_supply_baselines: Reject damaged evidence before any parser runs.
# END_MODULE_MAP

from __future__ import annotations

import shutil
from pathlib import Path

import pytest


@pytest.mark.req("R-GOLDEN-BASELINES.update")
@pytest.mark.parametrize("defect", ["tampered", "invalid-metadata"])
def test_bad_provenance_cannot_supply_baselines(defect: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = Path(__file__).resolve().parents[1]
    monkeypatch.syspath_prepend(str(root / "scripts"))
    import check_baselines as reader
    import check_provenance as provenance

    capture = Path("packages/wb-connector/tests/fixtures/search_v9_live.json")
    sidecar = capture.with_suffix(".provenance.json")
    (tmp_path / capture).parent.mkdir(parents=True)
    for relative in (capture, sidecar):
        shutil.copyfile(root / relative, tmp_path / relative)
    monkeypatch.setattr(provenance, "ROOT", tmp_path)
    with reader._isolated():
        pass
    if defect == "tampered":
        with (tmp_path / capture).open("ab") as stream:
            stream.write(b" ")  # same parse tree but no longer the pinned capture
    else:
        (tmp_path / sidecar).write_text("{}", encoding="utf-8")
    with pytest.raises(ValueError, match="provenance"), reader._isolated():
        pytest.fail("invalid capture reached the adapter")


@pytest.mark.req("R-GOLDEN-BASELINES.replay")
def test_reviewed_catalog_matches_every_replayed_source(monkeypatch: pytest.MonkeyPatch, capsys) -> None:
    """The regular offline script suite must compare the reviewed catalog to the real fixture adapters."""
    root = Path(__file__).resolve().parents[1]
    monkeypatch.syspath_prepend(str(root / "scripts"))
    import check_baselines as reader
    from mcp_core.baseline_catalog import SOURCE_NAMES

    result = reader.main([])
    output = capsys.readouterr()
    assert result == 0, output.err or output.out
    assert f"Verified {len(SOURCE_NAMES)} source(s) offline" in output.out
