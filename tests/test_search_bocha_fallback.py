# -*- coding: utf-8 -*-
"""Bocha quota/auth failures disable the provider and fall back to Tavily."""

import json
import sys
import unittest
from datetime import datetime
from unittest.mock import MagicMock, patch

if "newspaper" not in sys.modules:
    mock_np = MagicMock()
    mock_np.Article = MagicMock()
    mock_np.Config = MagicMock()
    sys.modules["newspaper"] = mock_np

from src.search_service import (
    BochaSearchProvider,
    SearchResponse,
    SearchResult,
    SearchService,
    TavilySearchProvider,
)


class _FakeResponse:
    def __init__(self, status_code: int, payload: dict | None = None, text: str = ""):
        self.status_code = status_code
        self._payload = payload or {}
        self.headers = {"content-type": "application/json"}
        self.text = text or json.dumps(self._payload, ensure_ascii=False)

    def json(self):
        return self._payload


def _fresh_response(provider: str = "Tavily") -> SearchResponse:
    fresh = datetime.now().date().isoformat()
    return SearchResponse(
        query="贵州茅台 600519 最新 新闻 重大 事件",
        results=[
            SearchResult(
                title="贵州茅台 600519 发布公告",
                snippet="贵州茅台披露最新公告。",
                url="https://example.com/600519-news",
                source="example.com",
                published_date=fresh,
            )
        ],
        provider=provider,
        success=True,
    )


class TestBochaFatalFallback(unittest.TestCase):
    def test_quota_403_disables_provider_and_short_circuits(self) -> None:
        provider = BochaSearchProvider(["bad-key"])
        fake = _FakeResponse(403, {"message": "You do not have enough money or package quota"})

        with patch("src.search_service._post_with_retry", return_value=fake) as post, \
                self.assertLogs("src.search_service", level="WARNING") as logs:
            first = provider.search("test", max_results=3)
            second = provider.search("test-again", max_results=3)

        self.assertFalse(first.success)
        self.assertIn("余额不足", first.error_message)
        self.assertFalse(provider.is_available)
        self.assertEqual(provider.unavailable_reason, "余额不足 (HTTP 403)")
        self.assertEqual(post.call_count, 1)
        self.assertFalse(second.success)
        self.assertIn("不可用", second.error_message)
        self.assertEqual(sum("已标记不可用" in line for line in logs.output), 1)

    def test_auth_401_disables_provider(self) -> None:
        provider = BochaSearchProvider(["bad-key"])
        fake = _FakeResponse(401, {"message": "Invalid API key"})

        with patch("src.search_service._post_with_retry", return_value=fake):
            response = provider.search("test", max_results=3)

        self.assertFalse(response.success)
        self.assertIn("API KEY无效", response.error_message)
        self.assertFalse(provider.is_available)
        self.assertEqual(provider.unavailable_reason, "鉴权失败 (HTTP 401)")

    def test_fatal_business_code_with_http_200_disables_provider(self) -> None:
        provider = BochaSearchProvider(["bad-key"])
        fake = _FakeResponse(200, {"code": 403, "msg": "余额不足"})

        with patch("src.search_service._post_with_retry", return_value=fake):
            response = provider.search("test", max_results=3)

        self.assertFalse(response.success)
        self.assertFalse(provider.is_available)
        self.assertEqual(provider.unavailable_reason, "余额不足 (code 403)")

    def test_rate_limit_429_keeps_provider_available(self) -> None:
        provider = BochaSearchProvider(["key"])
        fake = _FakeResponse(429, {"message": "rate limit"})

        with patch("src.search_service._post_with_retry", return_value=fake):
            response = provider.search("test", max_results=3)

        self.assertFalse(response.success)
        self.assertTrue(provider.is_available)

    def test_comprehensive_intel_switches_current_dimension_to_tavily(self) -> None:
        service = SearchService(
            bocha_keys=["bad-key"],
            tavily_keys=["good-key"],
            searxng_public_instances_enabled=False,
            news_max_age_days=3,
            news_strategy_profile="short",
        )
        bocha = service._providers[0]
        tavily = service._providers[1]
        self.assertIsInstance(bocha, BochaSearchProvider)
        self.assertIsInstance(tavily, TavilySearchProvider)

        fake = _FakeResponse(403, {"message": "You do not have enough money or package quota"})
        with patch("src.search_service._post_with_retry", return_value=fake) as post, \
                patch.object(tavily, "search", return_value=_fresh_response()) as tavily_search, \
                patch("src.search_service.time.sleep"):
            intel = service.search_comprehensive_intel(
                stock_code="600519",
                stock_name="贵州茅台",
                max_searches=2,
            )

        self.assertEqual(post.call_count, 1)
        self.assertFalse(bocha.is_available)
        self.assertEqual(tavily_search.call_count, 2)
        self.assertTrue(intel["latest_news"].success)
        self.assertTrue(intel["market_analysis"].success)
        self.assertEqual(intel["latest_news"].provider, "Tavily")
        self.assertEqual(intel["market_analysis"].provider, "Tavily")


if __name__ == "__main__":
    unittest.main()
