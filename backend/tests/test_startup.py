from __future__ import annotations

import asyncio
import logging

import pytest

from app import main, storage


def test_ensure_bucket_retries_until_success(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = 0

    def flaky() -> None:
        nonlocal calls
        calls += 1
        if calls <= 2:
            raise ConnectionError("minio not up yet")

    monkeypatch.setattr(storage, "ensure_bucket", flaky)
    assert asyncio.run(main.ensure_bucket_with_retries(retries=30, delay_s=0)) is True
    assert calls == 3


def test_ensure_bucket_total_failure_does_not_raise(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    calls = 0

    def always_fails() -> None:
        nonlocal calls
        calls += 1
        raise ConnectionError("minio down")

    monkeypatch.setattr(storage, "ensure_bucket", always_fails)
    with caplog.at_level(logging.WARNING, logger="app.main"):
        assert asyncio.run(main.ensure_bucket_with_retries(retries=5, delay_s=0)) is False
    assert calls == 5
    assert "Could not ensure MinIO bucket" in caplog.text
