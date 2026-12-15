# -*- coding: utf-8 -*-
"""
Tests for fundamental adapter helpers.
"""

import os
import sys
import time
import unittest
from datetime import date, datetime, timedelta
from unittest.mock import patch

import pandas as pd

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from data_provider.fundamental_adapter import (
    AkshareFundamentalAdapter,
    _build_dividend_payload,
    _extract_latest_row,
    _latest_report_period,
    _market_symbol,
    _parse_dividend_plan_to_per_share,
    _parse_financial_metrics,
)


class TestFundamentalAdapter(unittest.TestCase):
    def test_parse_dividend_plan_to_per_share_supports_cn_patterns(self) -> None:
        self.assertAlmostEqual(_parse_dividend_plan_to_per_share("10派3元(含税)"), 0.3, places=6)
        self.assertAlmostEqual(_parse_dividend_plan_to_per_share("每10股派发2.5元"), 0.25, places=6)
        self.assertAlmostEqual(_parse_dividend_plan_to_per_share("每股派0.8元"), 0.8, places=6)
        self.assertIsNone(_parse_dividend_plan_to_per_share("仅送股，不现金分红"))

    def test_extract_latest_row_returns_none_when_code_mismatch(self) -> None:
        df = pd.DataFrame(
            {
                "股票代码": ["600000", "000001"],
                "值": [1, 2],
            }
        )
        row = _extract_latest_row(df, "600519")
        self.assertIsNone(row)

    def test_extract_latest_row_fallback_when_no_code_column(self) -> None:
        df = pd.DataFrame({"值": [1, 2]})
        row = _extract_latest_row(df, "600519")
        self.assertIsNotNone(row)
        self.assertEqual(row["值"], 1)

    def test_capital_flow_uses_market_and_rolls_5d_10d(self) -> None:
        class _FakeAk:
            def __init__(self) -> None:
                self.calls = []

            def stock_individual_fund_flow(self, **kwargs):
                self.calls.append(kwargs)
                dates = pd.date_range("2026-11-01", periods=12, freq="D")
                rows = [
                    {"日期": d.strftime("%Y-%m-%d"), "主力净流入-净额": float(i + 1)}
                    for i, d in enumerate(dates)
                ]
                # 东财实际按日期返回；这里故意倒序验证排序后取最后一日。
                return pd.DataFrame(list(reversed(rows)))

        fake_ak = _FakeAk()
        adapter = AkshareFundamentalAdapter()
        with patch.dict(sys.modules, {"akshare": fake_ak}):
            payload = adapter.get_capital_flow("000001.SZ")

        self.assertEqual(fake_ak.calls[0], {"stock": "000001", "market": "sz"})
        flow = payload["stock_flow"]
        self.assertEqual(flow["main_net_inflow"], 12.0)
        self.assertEqual(flow["inflow_5d"], 50.0)
        self.assertEqual(flow["inflow_10d"], 75.0)

    def test_capital_flow_market_prefix_maps_sh_sz_bj(self) -> None:
        class _FakeAk:
            def __init__(self) -> None:
                self.calls = []

            def stock_individual_fund_flow(self, **kwargs):
                self.calls.append(kwargs)
                return pd.DataFrame({"日期": ["2026-11-01"], "主力净流入-净额": [1.0]})

        for code, stock, market in (
            ("600519.SH", "600519", "sh"),
            ("000001", "000001", "sz"),
            ("920748.BJ", "920748", "bj"),
        ):
            fake_ak = _FakeAk()
            with self.subTest(code=code), patch.dict(sys.modules, {"akshare": fake_ak}):
                AkshareFundamentalAdapter().get_capital_flow(code)
            self.assertEqual(fake_ak.calls[0], {"stock": stock, "market": market})

    def test_dragon_tiger_no_match_with_code_column_is_ok(self) -> None:
        adapter = AkshareFundamentalAdapter()
        df = pd.DataFrame(
            {
                "股票代码": ["600000"],
                "日期": ["2026-01-01"],
            }
        )
        with patch.object(adapter, "_call_df_candidates", return_value=(df, "stock_lhb_stock_statistic_em", [])):
            result = adapter.get_dragon_tiger_flag("600519")
        self.assertEqual(result["status"], "ok")
        self.assertFalse(result["is_on_list"])
        self.assertEqual(result["recent_count"], 0)

    def test_dragon_tiger_match_is_ok(self) -> None:
        adapter = AkshareFundamentalAdapter()
        today = pd.Timestamp.now().strftime("%Y-%m-%d")
        df = pd.DataFrame(
            {
                "股票代码": ["600519"],
                "日期": [today],
            }
        )
        with patch.object(adapter, "_call_df_candidates", return_value=(df, "stock_lhb_stock_statistic_em", [])):
            result = adapter.get_dragon_tiger_flag("600519")
        self.assertEqual(result["status"], "ok")
        self.assertTrue(result["is_on_list"])
        self.assertGreaterEqual(result["recent_count"], 1)

    def test_fundamental_bundle_includes_financial_report_and_dividend_payload(self) -> None:
        adapter = AkshareFundamentalAdapter()
        now = datetime.now()
        within_ttm = (now - timedelta(days=30)).strftime("%Y-%m-%d")
        future_day = (now + timedelta(days=10)).strftime("%Y-%m-%d")
        old_day = (now - timedelta(days=500)).strftime("%Y-%m-%d")
        fin_df = pd.DataFrame(
            {
                "股票代码": ["600519"],
                "报告期": [within_ttm],
                "营业总收入": [1000.0],
                "归母净利润": [300.0],
                "经营活动产生的现金流量净额": [500.0],
                "净资产收益率": [18.2],
                "营业收入同比": [12.0],
                "净利润同比": [9.5],
            }
        )
        forecast_df = pd.DataFrame({"股票代码": ["600519"], "预告": ["预增"]})
        quick_df = pd.DataFrame({"股票代码": ["600519"], "快报": ["快报摘要"]})
        dividend_df = pd.DataFrame(
            {
                "股票代码": ["600519", "600519", "600519", "600519"],
                "除息日": [within_ttm, within_ttm, future_day, old_day],
                "分配方案": ["10派3元(含税)", "10派3元(含税)", "10派5元", "10派1元"],
            }
        )

        with patch.object(
            adapter,
            "_call_df_candidates",
            side_effect=[
                (fin_df, "stock_financial_abstract", []),
                (forecast_df, "stock_yjyg_em", []),
                (quick_df, "stock_yjkb_em", []),
                (dividend_df, "stock_fhps_detail_em", []),
                (None, None, []),
                (None, None, []),
            ],
        ):
            result = adapter.get_fundamental_bundle("600519")

        financial_report = result["earnings"].get("financial_report", {})
        self.assertEqual(financial_report.get("report_date"), within_ttm)
        self.assertEqual(financial_report.get("revenue"), 1000.0)
        self.assertEqual(financial_report.get("net_profit_parent"), 300.0)
        self.assertEqual(financial_report.get("operating_cash_flow"), 500.0)
        self.assertEqual(financial_report.get("roe"), 18.2)

        dividend_payload = result["earnings"].get("dividend", {})
        events = dividend_payload.get("events", [])
        self.assertEqual(len(events), 2)  # duplicate + future day filtered
        self.assertEqual(dividend_payload.get("ttm_event_count"), 1)
        self.assertAlmostEqual(dividend_payload.get("ttm_cash_dividend_per_share"), 0.3, places=6)

    def test_latest_report_period_uses_latest_closed_quarter(self) -> None:
        self.assertEqual(_latest_report_period(date(2026, 12, 15)), "20260930")
        self.assertEqual(_latest_report_period(date(2026, 2, 1)), "20251231")

    def test_parse_financial_metrics_reads_indicator_by_period_table(self) -> None:
        df = pd.DataFrame(
            {
                "选项": ["常用指标", "常用指标", "常用指标", "常用指标", "成长能力", "成长能力"],
                "指标": ["营业总收入", "归母净利润", "经营现金流量净额", "净资产收益率(ROE)",
                       "营业总收入增长率", "归属母公司净利润增长率"],
                "20260930": [369087029000.0, 41393371000.0, 40187380000.0, 18.06, 1.19, 9.26],
                "20251231": [458502400000.0, 43945411000.0, 53345930000.0, 19.7, 2.0, 3.0],
            }
        )
        metrics = _parse_financial_metrics(df, "000333")
        self.assertIsNotNone(metrics)
        self.assertEqual(metrics["report_date"], "2026-09-30")
        self.assertEqual(metrics["revenue"], 369087029000.0)
        self.assertEqual(metrics["net_profit_parent"], 41393371000.0)
        self.assertEqual(metrics["operating_cash_flow"], 40187380000.0)
        self.assertEqual(metrics["roe"], 18.06)
        self.assertEqual(metrics["revenue_yoy"], 1.19)
        self.assertEqual(metrics["net_profit_yoy"], 9.26)

    def test_market_symbol_handles_bj_and_sh_sz(self) -> None:
        self.assertEqual(_market_symbol("920493"), "bj920493")
        self.assertEqual(_market_symbol("430047"), "bj430047")
        self.assertEqual(_market_symbol("600519"), "sh600519")
        self.assertEqual(_market_symbol("000001"), "sz000001")
        self.assertIsNone(_market_symbol("AAPL"))

    def test_parse_financial_metrics_falls_back_when_latest_period_blank(self) -> None:
        df = pd.DataFrame(
            {
                "指标": ["营业总收入", "归母净利润", "净资产收益率(ROE)"],
                "20260930": [None, "--", "N/A"],
                "20260630": [100.0, 20.0, 10.0],
            }
        )
        metrics = _parse_financial_metrics(df, "600519")
        self.assertIsNotNone(metrics)
        self.assertEqual(metrics["report_date"], "2026-06-30")
        self.assertEqual(metrics["revenue"], 100.0)
        self.assertEqual(metrics["net_profit_parent"], 20.0)
        self.assertEqual(metrics["roe"], 10.0)

    def test_parse_financial_metrics_returns_none_without_recognized_metrics(self) -> None:
        df = pd.DataFrame({"指标": ["其他指标"], "20260930": [1.0]})
        self.assertIsNone(_parse_financial_metrics(df, "600519"))

    def test_parse_financial_metrics_skips_unusable_latest_period(self) -> None:
        df = pd.DataFrame(
            {
                "指标": ["其他指标", "营业总收入", "归母净利润"],
                "20260930": [1.0, None, None],
                "20260630": [1.0, 100.0, 20.0],
            }
        )
        metrics = _parse_financial_metrics(df, "600519")
        self.assertIsNotNone(metrics)
        self.assertEqual(metrics["report_date"], "2026-06-30")
        self.assertEqual(metrics["revenue"], 100.0)

    def test_bundle_uses_date_signatures_and_per_section_budgets(self) -> None:
        adapter = AkshareFundamentalAdapter()
        calls = []

        def _fake_candidates(candidates, budget_seconds=None):
            calls.append((candidates, budget_seconds))
            return None, None, []

        with patch.object(adapter, "_call_df_candidates", side_effect=_fake_candidates):
            adapter.get_fundamental_bundle("600519", budget_seconds=5.0)

        self.assertEqual(len(calls), 6)
        for _candidates, budget in calls:
            self.assertIsNotNone(budget)
            self.assertGreater(budget, 0.0)
        period = _latest_report_period()
        forecast_candidates = calls[1][0]
        self.assertIn(("stock_yjyg_em", {"date": period}), forecast_candidates)
        self.assertIn(("stock_yjkb_em", {"date": period}), calls[2][0])
        for name, kwargs in forecast_candidates:
            if name in ("stock_yjyg_em", "stock_yjbb_em"):
                self.assertNotIn("symbol", kwargs)

    def test_bundle_returns_within_budget_when_candidate_hangs(self) -> None:
        import akshare  # noqa: F401 - 先完成 import，计时只测预算本身

        adapter = AkshareFundamentalAdapter()

        def _hang(**_kwargs):
            time.sleep(0.5)
            return pd.DataFrame()

        started = time.monotonic()
        with patch("akshare.stock_financial_abstract", side_effect=_hang):
            result = adapter.get_fundamental_bundle("600519", budget_seconds=0.15)
        elapsed = time.monotonic() - started

        self.assertLess(elapsed, 0.45)
        self.assertEqual(result["status"], "not_supported")
        self.assertTrue(any("timeout" in error or "budget_exhausted" in error
                            for error in result["errors"]))

    def test_build_dividend_payload_returns_empty_when_code_not_matched(self) -> None:
        now = datetime.now().strftime("%Y-%m-%d")
        df = pd.DataFrame(
            {
                "股票代码": ["000001"],
                "除息日": [now],
                "分配方案": ["10派3元(含税)"],
            }
        )

        payload = _build_dividend_payload(df, stock_code="600519")
        self.assertEqual(payload, {})

    def test_build_dividend_payload_skips_after_tax_plan(self) -> None:
        now = datetime.now().strftime("%Y-%m-%d")
        df = pd.DataFrame(
            {
                "股票代码": ["600519"],
                "除息日": [now],
                "分配方案": ["10派3元(税后)"],
            }
        )

        payload = _build_dividend_payload(df, stock_code="600519")
        self.assertEqual(payload, {})

    def test_build_dividend_payload_ttm_window_boundary(self) -> None:
        now = datetime.now()
        day_365 = (now - timedelta(days=365)).strftime("%Y-%m-%d")
        day_366 = (now - timedelta(days=366)).strftime("%Y-%m-%d")
        df = pd.DataFrame(
            {
                "股票代码": ["600519", "600519"],
                "除息日": [day_365, day_366],
                "分配方案": ["10派3元(含税)", "10派5元(含税)"],
            }
        )

        payload = _build_dividend_payload(df, stock_code="600519")
        self.assertEqual(payload.get("ttm_event_count"), 1)
        self.assertAlmostEqual(payload.get("ttm_cash_dividend_per_share"), 0.3, places=6)


if __name__ == "__main__":
    unittest.main()
