# -*- coding: utf-8 -*-
"""Short retry and last-success cache for chip distribution."""

import sys
import time
from types import SimpleNamespace
from unittest.mock import patch

import pandas as pd
import pytest

from data_provider.akshare_fetcher import AkshareFetcher
from data_provider.base import DataFetcherManager
from data_provider.chip_cache import load_cached_chip, save_cached_chip
from data_provider.realtime_types import ChipDistribution, get_chip_circuit_breaker


def _chip_frame():
    return pd.DataFrame([
        {
            "日期": "2026-12-15",
            "获利比例": 0.62,
            "平均成本": 12.3,
            "90成本-低": 11.0,
            "90成本-高": 13.6,
            "90集中度": 0.1,
            "70成本-低": 11.6,
            "70成本-高": 13.0,
            "70集中度": 0.06,
        }
    ])


@pytest.fixture(autouse=True)
def _isolate_chip_cache(tmp_path, monkeypatch):
    monkeypatch.setenv(
        "CHIP_DISTRIBUTION_CACHE_FILE",
        str(tmp_path / "chip_distribution_latest.json"),
    )


def test_akshare_chip_retries_then_succeeds_and_writes_cache():
    calls = []

    def _fake_cyq(symbol):
        calls.append(symbol)
        if len(calls) == 1:
            raise ConnectionError("RemoteDisconnected")
        return _chip_frame()

    fetcher = AkshareFetcher()
    with patch.dict(sys.modules, {"akshare": SimpleNamespace(stock_cyq_em=_fake_cyq)}), \
            patch.object(fetcher, "_set_random_user_agent"), \
            patch.object(fetcher, "_enforce_rate_limit"), \
            patch("data_provider.akshare_fetcher.time.sleep") as sleep_mock:
        chip = fetcher.get_chip_distribution("600519")

    assert chip is not None
    assert calls == ["600519", "600519"]
    assert sleep_mock.call_count == 1
    assert chip.profit_ratio == pytest.approx(0.62)
    cached = load_cached_chip("600519")
    assert cached is not None
    assert cached.avg_cost == pytest.approx(12.3)
    assert cached.date == "2026-12-15"


def test_akshare_chip_falls_back_to_last_success_cache():
    fetcher = AkshareFetcher()
    with patch.dict(sys.modules, {"akshare": SimpleNamespace(
            stock_cyq_em=lambda symbol: _chip_frame())}), \
            patch.object(fetcher, "_set_random_user_agent"), \
            patch.object(fetcher, "_enforce_rate_limit"):
        first = fetcher.get_chip_distribution("600519")
    assert first is not None

    calls = []

    def _always_fail(symbol):
        calls.append(symbol)
        raise ConnectionError("RemoteDisconnected")

    with patch.dict(sys.modules, {"akshare": SimpleNamespace(stock_cyq_em=_always_fail)}), \
            patch.object(fetcher, "_set_random_user_agent"), \
            patch.object(fetcher, "_enforce_rate_limit"), \
            patch("data_provider.akshare_fetcher.time.sleep"):
        second = fetcher.get_chip_distribution("600519")

    assert len(calls) == 2
    assert second is not None
    assert getattr(second, "_from_cache", False) is True
    assert second.avg_cost == pytest.approx(12.3)
    assert second.concentration_90 == pytest.approx(0.1)


def test_manager_uses_last_success_cache_when_all_providers_fail():
    get_chip_circuit_breaker().reset()

    class _ValidChipFetcher:
        name = "ValidFetcher"
        priority = 0

        def get_chip_distribution(self, stock_code):
            return ChipDistribution(
                code=stock_code,
                date="2026-12-15",
                profit_ratio=0.62,
                avg_cost=12.3,
                concentration_90=0.1,
                concentration_70=0.06,
            )

    class _FailingChipFetcher:
        name = "FailingFetcher"
        priority = 0

        def get_chip_distribution(self, stock_code):
            raise RuntimeError("all providers down")

    config = SimpleNamespace(enable_chip_distribution=True)
    with patch("src.config.get_config", return_value=config):
        first = DataFetcherManager(fetchers=[_ValidChipFetcher()]).get_chip_distribution("600519")
        second = DataFetcherManager(fetchers=[_FailingChipFetcher()]).get_chip_distribution("600519")

    assert first is not None
    assert second is not None
    assert second.code == "600519"
    assert second.avg_cost == pytest.approx(12.3)
    assert second.date == "2026-12-15"


def test_chip_cache_expires_stale_entry():
    save_cached_chip(ChipDistribution(
        code="600519",
        date="2026-12-15",
        profit_ratio=0.62,
        avg_cost=12.3,
        concentration_90=0.1,
    ))
    assert load_cached_chip("600519") is not None
    assert load_cached_chip("600519", now=time.time() + 8 * 24 * 3600) is None
