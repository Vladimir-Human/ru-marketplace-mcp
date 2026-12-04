"""Verify FUNPAY_PROXY credentials stay masked in repr/dump."""

from __future__ import annotations

import pytest
from funpay_connector.settings import FunpaySettings


@pytest.mark.req("R-FUNPAY-CONNECTOR.transport-cache-selfcheck")
def test_proxy_secret_is_masked(monkeypatch: pytest.MonkeyPatch) -> None:
    secret = "http://user:s3cr3tpass@proxy.example:8080"
    monkeypatch.setenv("FUNPAY_PROXY", secret)
    cfg = FunpaySettings()
    assert "s3cr3tpass" not in repr(cfg)
    assert "s3cr3tpass" not in str(cfg.model_dump())
    assert cfg.proxy.get_secret_value() == secret
