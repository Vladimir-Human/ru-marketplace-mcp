"""Verify PRICERU_PROXY credentials stay masked in repr/dump."""

from __future__ import annotations

import pytest
from priceru_connector.settings import PriceRuSettings


def test_proxy_secret_is_masked(monkeypatch: pytest.MonkeyPatch) -> None:
    secret = "http://user:s3cr3tpass@proxy.example:8080"
    monkeypatch.setenv("PRICERU_PROXY", secret)
    cfg = PriceRuSettings()
    assert "s3cr3tpass" not in repr(cfg)
    assert "s3cr3tpass" not in str(cfg.model_dump())
    assert cfg.proxy.get_secret_value() == secret
