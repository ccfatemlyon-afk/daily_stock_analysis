# -*- coding: utf-8 -*-
"""
AkShare fundamental adapter (fail-open).

This adapter intentionally uses capability probing against multiple AkShare
endpoint candidates. It should never raise to caller; partial data is allowed.
"""

from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import pandas as pd

logger = logging.getLogger(__name__)

# --- S-7：个股资金流兜底（同花顺缓存）----------------------------------------
#
# 病根：`get_capital_flow` 只走东财 `push2his`（`stock_individual_fund_flow` 等），
# 单源无兜底 —— 该族接口自 2026-09-15 起间歇性 `RemoteDisconnected`，DB 逐日实证
# `stock_flow ok=0` ⇒ analyzer 的 fail-soft 门把所有买入结论降级「持有观察」+ 评分
# 钳 [45,59]，daily 邮件实质退化成纯技术面。
#
# 兜底形态：**同花顺全市场表由编排层每日预热成缓存文件**（`tools/ths_fund_flow_warm.py`），
# 这里只读文件。不在本函数里现取 —— 那张表 66s / 105 页，而本函数预算只有
# `fundamental_fetch_timeout_seconds`（默认 8s）。缓存同时合并同花顺 5 日/10 日排行表。
THS_CACHE_FILENAME = "ths_fund_flow_latest.json"
#: 缓存最大年龄：超过就当没有（周末/节假日跑也不至于拿上周的流当今天的）。
THS_CACHE_MAX_AGE_SEC = 3 * 24 * 3600
#: 东财逐股候选的**硬预算**（akshare 的 `requests.get` 没超时，单次可能挂 60s）。
#: 不硬切的话：整个 `get_capital_flow` 会被外层 8s 预算放弃 ⇒ 兜底分支永远跑不到。
CAPITAL_FLOW_EM_BUDGET_SEC = 2.0
#: 东财板块排行候选的硬预算（它只影响 `sector_rankings`，不参与买入判定）。
CAPITAL_FLOW_EM_SECTOR_BUDGET_SEC = 1.0
#: 基本面 bundle 各段候选接口的硬预算（秒）。外层 `_run_with_retry` 超时会丢弃整份
#: 返回值，所以内部必须按段切时间：已拿到的 financial_report 要能作为 partial 返回。
#: 财报与业绩预告优先用满预算；其余可选段每段最多 1 秒。
FUNDAMENTAL_BUNDLE_DEFAULT_BUDGET_SEC = 19.0
FUNDAMENTAL_BUNDLE_FIN_BUDGET_SEC = 12.0
FUNDAMENTAL_BUNDLE_FORECAST_BUDGET_SEC = 7.0
FUNDAMENTAL_BUNDLE_AUX_BUDGET_SEC = 1.0

_REPORT_PERIOD_RE = re.compile(r"^\d{8}$")

_FINANCIAL_FIELD_ALIASES: Dict[str, List[str]] = {
    "revenue": ["营业总收入", "营业收入", "主营业务收入", "营收"],
    "net_profit_parent": ["归母净利润", "归属于母公司股东的净利润", "母公司股东净利润", "净利润"],
    "operating_cash_flow": ["经营活动产生的现金流量净额", "经营现金流量净额", "经营现金流", "经营活动现金流"],
    "roe": ["净资产收益率(ROE)", "净资产收益率", "ROE", "净资产收益"],
    "gross_margin": ["销售毛利率", "毛利率"],
    "revenue_yoy": [
        "营业总收入增长率", "营业总收入同比增长率", "营业总收入同比增长",
        "营业收入同比增长率", "营业收入同比增长", "营业收入同比",
        "主营业务收入增长率", "营收同比", "收入同比",
    ],
    "net_profit_yoy": [
        "归属母公司净利润增长率", "归母净利润同比增长率", "归母净利润同比增长",
        "净利润同比增长率", "净利润同比增长", "归母净利润同比",
        "净利润同比", "净利同比",
    ],
}


def _ths_cache_path() -> Path:
    override = os.getenv("THS_FUND_FLOW_CACHE_FILE")
    if override:
        return Path(override)
    return Path(__file__).resolve().parents[1] / "data" / "cache" / THS_CACHE_FILENAME


def _code6(raw: Any) -> str:
    digits = "".join(ch for ch in str(raw) if ch.isdigit())
    return digits.zfill(6)[-6:] if digits else ""


def load_ths_fund_flow(stock_code: str, *, now: Optional[float] = None) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    """从预热缓存里取该股当日资金流。

    返回 `(flow, reason)`：`flow` 非空时字段与东财路径**同名**
    （`main_net_inflow` / `inflow_5d` / `inflow_10d`），但缺的窗口显式 `None`；
    取不到时 `flow=None` 且 `reason` 说明是哪一步（缺失/过期/无该股/坏文件），
    便于 `errors` 里留痕 —— 不允许静默。
    """
    path = _ths_cache_path()
    if not path.is_file():
        return None, f"ths_cache_missing:{path.name}"
    age = (now if now is not None else time.time()) - path.stat().st_mtime
    if age > THS_CACHE_MAX_AGE_SEC:
        return None, f"ths_cache_stale:{int(age // 3600)}h"
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001 —— 兜底路径绝不因缓存坏而抛
        return None, f"ths_cache_invalid:{type(exc).__name__}"
    flow_map = payload.get("flow") if isinstance(payload, dict) else None
    if not isinstance(flow_map, dict):
        return None, "ths_cache_invalid:no_flow"
    entry = flow_map.get(_code6(stock_code))
    if not isinstance(entry, dict):
        return None, "ths_cache_no_symbol"
    return (
        {
            "main_net_inflow": entry.get("main_net_inflow"),
            "inflow_5d": entry.get("inflow_5d"),
            "inflow_10d": entry.get("inflow_10d"),
        },
        None,
    )

_DIVIDEND_KEYWORD_MAP: Dict[str, List[str]] = {
    "per_share": [
        "每股派息",
        "每股现金红利",
        "每股分红",
        "每股派现",
        "派现(元/股)",
        "派息(元/股)",
        "税前派息(元/股)",
        "现金分红(税前)",
    ],
    "plan_text": [
        "分配方案",
        "分红方案",
        "实施方案",
        "派息方案",
        "方案",
        "预案",
        "方案说明",
    ],
    "ex_dividend_date": ["除权除息日", "除息日", "除权日", "除权除息", "除息日期"],
    "record_date": ["股权登记日", "登记日"],
    "announce_date": ["公告日期", "公告日", "实施公告日", "预案公告日"],
    "report_date": ["报告期", "报告日期", "截止日期", "统计截止日期"],
}


def _safe_float(value: Any) -> Optional[float]:
    """Best-effort float conversion."""
    if value is None:
        return None
    if isinstance(value, (int, float)):
        try:
            return float(value)
        except (TypeError, ValueError):
            return None
    s = str(value).strip().replace(",", "").replace("%", "")
    if not s:
        return None
    try:
        return float(s)
    except (TypeError, ValueError):
        return None


def _safe_str(value: Any) -> str:
    if value is None:
        return ""
    return str(value).strip()


def _safe_datetime(value: Any) -> Optional[datetime]:
    if value is None:
        return None
    try:
        parsed = pd.to_datetime(value)
    except Exception:
        return None
    if pd.isna(parsed):
        return None
    try:
        return parsed.to_pydatetime()
    except Exception:
        return None


def _normalize_code(raw: Any) -> str:
    s = _safe_str(raw).upper()
    if "." in s:
        s = s.split(".", 1)[0]
    s = re.sub(r"^(SH|SZ|BJ)", "", s)
    return s


_BLANK_FINANCIAL_VALUES = frozenset({"", "-", "--", "nan", "none", "null", "n/a", "na"})


def _is_blank_financial_value(value: Any) -> bool:
    if value is None:
        return True
    if isinstance(value, str):
        return value.strip().lower() in _BLANK_FINANCIAL_VALUES
    try:
        return bool(pd.isna(value))
    except (TypeError, ValueError):
        return False


def _latest_report_period(as_of: Optional[date] = None) -> str:
    """最近一个已结束的报告期（YYYYMMDD），用于业绩预告/快报等按日期查询的接口。"""
    today = as_of or date.today()
    for month, day in ((9, 30), (6, 30), (3, 31)):
        period = date(today.year, month, day)
        if today >= period:
            return period.strftime("%Y%m%d")
    return f"{today.year - 1}1231"


def _market_symbol(stock_code: str) -> Optional[str]:
    code = _normalize_code(stock_code)
    if len(code) != 6:
        return None
    if code.startswith(("4", "8", "92")):
        return f"bj{code}"
    if code[0] in ("6", "9"):
        return f"sh{code}"
    if code[0] in ("0", "2", "3"):
        return f"sz{code}"
    return None


def _pick_by_keywords(row: pd.Series, keywords: List[str]) -> Optional[Any]:
    """
    Return first non-empty row value whose column name contains any keyword.
    """
    for col in row.index:
        col_s = str(col)
        if any(k in col_s for k in keywords):
            val = row.get(col)
            if val is not None and str(val).strip() not in ("", "-", "nan", "None"):
                return val
    return None


def _parse_dividend_plan_to_per_share(plan_text: str) -> Optional[float]:
    """Parse per-share cash dividend from Chinese plan text."""
    text = _safe_str(plan_text)
    if not text:
        return None

    for pattern in (
        r"(?:每)?\s*10\s*股?\s*派(?:发)?\s*([0-9]+(?:\.[0-9]+)?)\s*元",
        r"10\s*派\s*([0-9]+(?:\.[0-9]+)?)\s*元",
    ):
        match = re.search(pattern, text)
        if match:
            parsed = _safe_float(match.group(1))
            if parsed is not None and parsed > 0:
                return parsed / 10.0

    match_per_share = re.search(r"每\s*股\s*派(?:发)?\s*([0-9]+(?:\.[0-9]+)?)\s*元", text)
    if match_per_share:
        parsed = _safe_float(match_per_share.group(1))
        if parsed is not None and parsed > 0:
            return parsed
    return None


def _extract_cash_dividend_per_share(row: pd.Series) -> Optional[float]:
    """Extract pre-tax cash dividend per share from a row."""
    plan_text = _safe_str(_pick_by_keywords(row, _DIVIDEND_KEYWORD_MAP["plan_text"]))
    # Keep pre-tax semantics; skip explicit after-tax plans unless pre-tax marker exists.
    if "税后" in plan_text and "税前" not in plan_text and "含税" not in plan_text:
        return None

    direct = _safe_float(_pick_by_keywords(row, _DIVIDEND_KEYWORD_MAP["per_share"]))
    if direct is not None and direct > 0:
        return direct
    return _parse_dividend_plan_to_per_share(plan_text)


def _filter_rows_by_code(df: pd.DataFrame, stock_code: str) -> pd.DataFrame:
    if df is None or df.empty:
        return pd.DataFrame()
    code_cols = [c for c in df.columns if any(k in str(c) for k in ("代码", "股票代码", "证券代码", "symbol", "ts_code"))]
    if not code_cols:
        return df

    target = _normalize_code(stock_code)
    for col in code_cols:
        try:
            series = df[col].astype(str).map(_normalize_code)
            filtered = df[series == target]
            if not filtered.empty:
                return filtered
        except Exception:
            continue
    return pd.DataFrame()


def _normalize_report_date(value: Any) -> Optional[str]:
    parsed = _safe_datetime(value)
    return parsed.date().isoformat() if parsed else None


def _build_dividend_payload(
    dividend_df: pd.DataFrame,
    stock_code: str,
    max_events: int = 5,
) -> Dict[str, Any]:
    work_df = _filter_rows_by_code(dividend_df, stock_code)
    if work_df.empty:
        return {}

    now_date = datetime.now().date()
    ttm_start_date = now_date - timedelta(days=365)
    dedupe_keys = set()
    events: List[Dict[str, Any]] = []

    for _, row in work_df.iterrows():
        if not isinstance(row, pd.Series):
            continue
        ex_dt = _safe_datetime(_pick_by_keywords(row, _DIVIDEND_KEYWORD_MAP["ex_dividend_date"]))
        record_dt = _safe_datetime(_pick_by_keywords(row, _DIVIDEND_KEYWORD_MAP["record_date"]))
        announce_dt = _safe_datetime(_pick_by_keywords(row, _DIVIDEND_KEYWORD_MAP["announce_date"]))
        event_dt = ex_dt or record_dt or announce_dt
        if event_dt is None:
            continue
        event_date = event_dt.date()
        if event_date > now_date:
            continue

        per_share = _extract_cash_dividend_per_share(row)
        if per_share is None or per_share <= 0:
            continue

        dedupe_key = (event_date.isoformat(), round(per_share, 6))
        if dedupe_key in dedupe_keys:
            continue
        dedupe_keys.add(dedupe_key)

        events.append(
            {
                "event_date": event_date.isoformat(),
                "ex_dividend_date": ex_dt.date().isoformat() if ex_dt else None,
                "record_date": record_dt.date().isoformat() if record_dt else None,
                "announcement_date": announce_dt.date().isoformat() if announce_dt else None,
                "cash_dividend_per_share": round(per_share, 6),
                "is_pre_tax": True,
            }
        )

    if not events:
        return {}

    events.sort(key=lambda item: item.get("event_date") or "", reverse=True)
    ttm_events: List[Dict[str, Any]] = []
    for item in events:
        event_dt = _safe_datetime(item.get("event_date"))
        if event_dt is None:
            continue
        event_date = event_dt.date()
        if ttm_start_date <= event_date <= now_date:
            ttm_events.append(item)

    return {
        "events": events[:max(1, max_events)],
        "ttm_event_count": len(ttm_events),
        "ttm_cash_dividend_per_share": (
            round(sum(float(item.get("cash_dividend_per_share") or 0.0) for item in ttm_events), 6)
            if ttm_events else None
        ),
        "coverage": "cash_dividend_pre_tax",
        "as_of": now_date.isoformat(),
    }


def _pick_financial_value(row: pd.Series, aliases: List[str], *, is_growth: bool = False) -> Optional[Any]:
    """Take a financial value from a row whose columns are metrics or indicator labels."""
    values: Dict[str, Any] = {}
    for col, value in row.items():
        if not _is_blank_financial_value(value):
            values.setdefault(str(col).strip(), value)

    for alias in aliases:
        if alias in values:
            return values[alias]

    block_words = ("每股",) if is_growth else (
        "增长率", "同比增长", "同比", "环比", "每股", "摊薄", "平均", "扣非",
    )
    for alias in aliases:
        for name, value in values.items():
            if alias in name and not any(word in name for word in block_words):
                return value
    return None


def _financial_metrics_from_row(row: pd.Series, report_date: Optional[str]) -> Optional[Dict[str, Any]]:
    metrics: Dict[str, Any] = {"report_date": report_date}
    for field, aliases in _FINANCIAL_FIELD_ALIASES.items():
        metrics[field] = _safe_float(
            _pick_financial_value(row, aliases, is_growth=field.endswith("_yoy"))
        )
    if all(metrics[field] is None for field in _FINANCIAL_FIELD_ALIASES):
        return None
    return metrics


def _parse_financial_metrics(df: pd.DataFrame, stock_code: str) -> Optional[Dict[str, Any]]:
    """Parse both row-oriented reports and stock_financial_abstract's indicator x period table."""
    if df is None or df.empty:
        return None

    indicator_col = next(
        (c for c in df.columns if str(c).strip() in ("指标", "项目", "科目")),
        None,
    )
    period_cols = sorted(
        (c for c in df.columns if _REPORT_PERIOD_RE.match(str(c).strip())),
        key=lambda c: str(c).strip(),
        reverse=True,
    )
    if indicator_col is not None and period_cols:
        for value_col in period_cols:
            labels: Dict[str, Any] = {}
            for _, record in df.iterrows():
                label = _safe_str(record.get(indicator_col))
                value = record.get(value_col)
                if label and label not in labels and not _is_blank_financial_value(value):
                    labels[label] = value
            if not labels:
                continue
            raw_date = str(value_col).strip()
            report_date = f"{raw_date[:4]}-{raw_date[4:6]}-{raw_date[6:8]}"
            metrics = _financial_metrics_from_row(pd.Series(labels, dtype=object), report_date)
            if metrics is not None:
                return metrics
        return None

    row = _extract_latest_row(df, stock_code)
    if row is None:
        return None
    report_date = _normalize_report_date(_pick_by_keywords(row, _DIVIDEND_KEYWORD_MAP["report_date"]))
    return _financial_metrics_from_row(row, report_date)


def _extract_latest_row(df: pd.DataFrame, stock_code: str) -> Optional[pd.Series]:
    """
    Select the most relevant row for the given stock.
    """
    if df is None or df.empty:
        return None

    code_cols = [c for c in df.columns if any(k in str(c) for k in ("代码", "股票代码", "证券代码", "ts_code", "symbol"))]
    target = _normalize_code(stock_code)
    if code_cols:
        for col in code_cols:
            try:
                series = df[col].astype(str).map(_normalize_code)
                matched = df[series == target]
                if not matched.empty:
                    return matched.iloc[0]
            except Exception:
                continue
        return None

    # Fallback: use latest row
    return df.iloc[0]


def _extract_stock_flow(df: pd.DataFrame, stock_code: str) -> Optional[Dict[str, Any]]:
    """Extract latest main net flow and rolling 5/10 trading-day sums.

    Eastmoney `stock_individual_fund_flow` returns daily history rows with a
    date column and `主力净流入-净额`.  Sort by date so the latest day is the
    last row, then sum the last 5 / 10 valid trading days.  If fewer rows exist
    for a window, keep that window as None instead of substituting a shorter
    window.  Ranking-style frames without a date column keep the old direct
    keyword extraction.
    """
    if df is None or df.empty:
        return None
    work_df = _filter_rows_by_code(df, stock_code)
    if work_df.empty:
        return None

    date_col = next(
        (c for c in work_df.columns if any(k in str(c).lower() for k in ("日期", "date", "时间"))),
        None,
    )
    net_col = next(
        (c for c in work_df.columns if "主力净流入" in str(c) and "净额" in str(c)),
        None,
    )
    if date_col is not None and net_col is not None:
        history = pd.DataFrame({
            "dt": pd.to_datetime(work_df[date_col], errors="coerce"),
            "net": pd.to_numeric(work_df[net_col], errors="coerce"),
        }).dropna(subset=["dt", "net"])
        history = history.sort_values("dt", kind="mergesort")
        if not history.empty:
            nets = history["net"]
            return {
                "main_net_inflow": float(nets.iloc[-1]),
                "inflow_5d": float(nets.iloc[-5:].sum()) if len(nets) >= 5 else None,
                "inflow_10d": float(nets.iloc[-10:].sum()) if len(nets) >= 10 else None,
            }

    row = _extract_latest_row(work_df, stock_code)
    if row is None:
        return None
    return {
        "main_net_inflow": _safe_float(_pick_by_keywords(row, ["主力净流入", "净流入", "净额"])),
        "inflow_5d": _safe_float(_pick_by_keywords(row, ["5日", "五日"])),
        "inflow_10d": _safe_float(_pick_by_keywords(row, ["10日", "十日"])),
    }


class AkshareFundamentalAdapter:
    """AkShare adapter for fundamentals, capital flow and dragon-tiger signals."""

    def _call_df_candidates(
        self,
        candidates: List[Tuple[str, Dict[str, Any]]],
        budget_seconds: Optional[float] = None,
    ) -> Tuple[Optional[pd.DataFrame], Optional[str], List[str]]:
        """逐个候选函数试；`budget_seconds` 给定时，整个循环有**硬预算**。

        S-7 的成因就在「没预算」：akshare 的请求**没有 timeout**，`push2his` 单次能
        挂 60s ⇒ 外层 `_run_with_retry`（默认 8s）把整个 `get_capital_flow` 放弃，
        后面的兜底分支根本没机会跑。这里每个候选丢进 daemon 线程、`join(budget)`，
        超时就当这个候选失败继续下一个（卡住的线程自行结束，不阻塞进程退出）。
        不传预算 ⇒ 与改动前逐字一致（同步直调）。
        """
        errors: List[str] = []
        try:
            import akshare as ak
        except Exception as exc:
            return None, None, [f"import_akshare:{type(exc).__name__}"]

        deadline = (
            time.monotonic() + max(0.0, float(budget_seconds))
            if budget_seconds is not None else None
        )

        for func_name, kwargs in candidates:
            fn = getattr(ak, func_name, None)
            if fn is None:
                continue
            if deadline is None:
                try:
                    df = fn(**kwargs)
                except Exception as exc:
                    errors.append(f"{func_name}:{type(exc).__name__}")
                    continue
            else:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    errors.append(f"{func_name}:budget_exhausted")
                    continue
                box: Dict[str, Any] = {}

                def _invoke(_fn=fn, _kwargs=kwargs, _box=box) -> None:
                    try:
                        _box["df"] = _fn(**_kwargs)
                    except Exception as exc:  # noqa: BLE001 —— 原样带回主线程
                        _box["err"] = f"{type(exc).__name__}"

                worker = threading.Thread(target=_invoke, daemon=True)
                worker.start()
                worker.join(remaining)
                if "df" not in box:
                    errors.append(f"{func_name}:{box.get('err') or 'timeout'}")
                    continue
                df = box["df"]
            if isinstance(df, pd.Series):
                df = df.to_frame().T
            if isinstance(df, pd.DataFrame) and not df.empty:
                return df, func_name, errors
        return None, None, errors

    def get_fundamental_bundle(
        self,
        stock_code: str,
        budget_seconds: Optional[float] = None,
    ) -> Dict[str, Any]:
        """
        Return normalized fundamental blocks from AkShare with partial tolerance.

        Every section has a hard budget inside the caller's bundle budget, so a
        slow optional endpoint cannot discard the financial report already read.
        """
        result: Dict[str, Any] = {
            "status": "not_supported",
            "growth": {},
            "earnings": {},
            "institution": {},
            "source_chain": [],
            "errors": [],
        }
        budget = (
            FUNDAMENTAL_BUNDLE_DEFAULT_BUDGET_SEC
            if budget_seconds is None else max(0.0, float(budget_seconds))
        )
        deadline = time.monotonic() + budget
        if budget <= 0:
            result["errors"].append("fundamental_bundle:budget_exhausted")
            return result
        budget_marked = False

        def _section(candidates: List[Tuple[str, Dict[str, Any]]], cap: float
                     ) -> Tuple[Optional[pd.DataFrame], Optional[str], List[str]]:
            nonlocal budget_marked
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                if not budget_marked:
                    result["errors"].append("fundamental_bundle:budget_exhausted")
                    budget_marked = True
                return None, None, []
            return self._call_df_candidates(candidates, budget_seconds=min(cap, remaining))

        report_period = _latest_report_period()

        # Financial indicators
        fin_df, fin_source, fin_errors = _section([
            ("stock_financial_abstract", {"symbol": stock_code}),
            ("stock_financial_analysis_indicator", {"symbol": stock_code}),
        ], FUNDAMENTAL_BUNDLE_FIN_BUDGET_SEC)
        result["errors"].extend(fin_errors)
        if fin_df is not None:
            metrics = _parse_financial_metrics(fin_df, stock_code)
            if metrics:
                growth_payload = {
                    "revenue_yoy": metrics.get("revenue_yoy"),
                    "net_profit_yoy": metrics.get("net_profit_yoy"),
                    "roe": metrics.get("roe"),
                    "gross_margin": metrics.get("gross_margin"),
                }
                financial_report_payload = {
                    "report_date": metrics.get("report_date"),
                    "revenue": metrics.get("revenue"),
                    "net_profit_parent": metrics.get("net_profit_parent"),
                    "operating_cash_flow": metrics.get("operating_cash_flow"),
                    "roe": metrics.get("roe"),
                }
                if any(v is not None for v in growth_payload.values()):
                    result["growth"] = growth_payload
                if any(v is not None for v in financial_report_payload.values()):
                    result["earnings"]["financial_report"] = financial_report_payload
                if result["growth"] or result["earnings"].get("financial_report"):
                    result["source_chain"].append(f"growth:{fin_source}")

        # Earnings forecast (current AkShare takes a report date, not a symbol)
        forecast_df, forecast_source, forecast_errors = _section([
            ("stock_yjyg_em", {"date": report_period}),
            ("stock_yjbb_em", {"date": report_period}),
        ], FUNDAMENTAL_BUNDLE_FORECAST_BUDGET_SEC)
        result["errors"].extend(forecast_errors)
        if forecast_df is not None:
            row = _extract_latest_row(forecast_df, stock_code)
            if row is not None:
                result["earnings"]["forecast_summary"] = _safe_str(
                    _pick_by_keywords(row, ["业绩变动", "预告", "内容", "摘要", "公告"])
                )[:200]
                result["source_chain"].append(f"earnings_forecast:{forecast_source}")

        # Earnings quick report
        quick_df, quick_source, quick_errors = _section([
            ("stock_yjkb_em", {"date": report_period}),
        ], FUNDAMENTAL_BUNDLE_AUX_BUDGET_SEC)
        result["errors"].extend(quick_errors)
        if quick_df is not None:
            row = _extract_latest_row(quick_df, stock_code)
            if row is not None:
                result["earnings"]["quick_report_summary"] = _safe_str(
                    _pick_by_keywords(row, ["快报", "摘要", "公告", "说明"])
                )[:200]
                result["source_chain"].append(f"earnings_quick:{quick_source}")

        # Dividend details (cash dividend, pre-tax)
        dividend_df, dividend_source, dividend_errors = _section([
            ("stock_fhps_detail_em", {"symbol": stock_code}),
            ("stock_history_dividend_detail", {"symbol": stock_code, "indicator": "分红", "date": ""}),
            ("stock_dividend_cninfo", {"symbol": stock_code}),
        ], FUNDAMENTAL_BUNDLE_AUX_BUDGET_SEC)
        result["errors"].extend(dividend_errors)
        if dividend_df is not None:
            dividend_payload = _build_dividend_payload(dividend_df, stock_code, max_events=5)
            if dividend_payload:
                result["earnings"]["dividend"] = dividend_payload
                result["source_chain"].append(f"dividend:{dividend_source}")

        # Institution / top shareholders
        inst_df, inst_source, inst_errors = _section([
            ("stock_institute_hold", {}),
            ("stock_institute_recommend", {}),
        ], FUNDAMENTAL_BUNDLE_AUX_BUDGET_SEC)
        result["errors"].extend(inst_errors)
        if inst_df is not None:
            row = _extract_latest_row(inst_df, stock_code)
            if row is not None:
                inst_change = _safe_float(_pick_by_keywords(row, ["增减", "变化", "变动", "持股变化"]))
                result["institution"]["institution_holding_change"] = inst_change
                result["source_chain"].append(f"institution:{inst_source}")

        top10_candidates: List[Tuple[str, Dict[str, Any]]] = []
        market_symbol = _market_symbol(stock_code)
        if market_symbol:
            top10_candidates.append(("stock_gdfx_top_10_em", {
                "symbol": market_symbol, "date": report_period,
            }))
        top10_candidates.append(("stock_zh_a_gdhs_detail_em", {"symbol": stock_code}))
        top10_df, top10_source, top10_errors = _section(
            top10_candidates, FUNDAMENTAL_BUNDLE_AUX_BUDGET_SEC,
        )
        result["errors"].extend(top10_errors)
        if top10_df is not None:
            row = _extract_latest_row(top10_df, stock_code)
            if row is not None:
                holder_change = _safe_float(_pick_by_keywords(row, ["增减", "变化", "持股变化", "变动"]))
                result["institution"]["top10_holder_change"] = holder_change
                result["source_chain"].append(f"top10:{top10_source}")

        has_content = bool(result["growth"] or result["earnings"] or result["institution"])
        result["status"] = "partial" if has_content else "not_supported"
        return result

    def get_capital_flow(self, stock_code: str, top_n: int = 5) -> Dict[str, Any]:
        """
        Return stock + sector capital flow.
        """
        result: Dict[str, Any] = {
            "status": "not_supported",
            "stock_flow": {},
            "sector_rankings": {"top": [], "bottom": []},
            "source_chain": [],
            "errors": [],
        }

        market_symbol = _market_symbol(stock_code)
        stock_candidates: List[Tuple[str, Dict[str, Any]]] = []
        if market_symbol:
            stock_candidates.append((
                "stock_individual_fund_flow",
                {"stock": market_symbol[2:], "market": market_symbol[:2]},
            ))
        stock_df, stock_source, stock_errors = self._call_df_candidates(
            stock_candidates,
            budget_seconds=CAPITAL_FLOW_EM_BUDGET_SEC,
        )
        result["errors"].extend(stock_errors)
        if stock_df is not None:
            stock_flow = _extract_stock_flow(stock_df, stock_code)
            if stock_flow is not None and any(v is not None for v in stock_flow.values()):
                result["stock_flow"] = stock_flow
                result["source_chain"].append(f"capital_stock:{stock_source}")

        sector_df, sector_source, sector_errors = self._call_df_candidates([
            ("stock_sector_fund_flow_rank", {}),
            ("stock_sector_fund_flow_summary", {}),
        ], budget_seconds=CAPITAL_FLOW_EM_SECTOR_BUDGET_SEC)
        result["errors"].extend(sector_errors)
        if sector_df is not None:
            name_col = next((c for c in sector_df.columns if any(k in str(c) for k in ("板块", "行业", "名称", "name"))), None)
            flow_col = next((c for c in sector_df.columns if any(k in str(c) for k in ("净流入", "主力", "flow", "净额"))), None)
            if name_col and flow_col:
                work_df = sector_df[[name_col, flow_col]].copy()
                work_df[flow_col] = pd.to_numeric(work_df[flow_col], errors="coerce")
                work_df = work_df.dropna(subset=[flow_col])
                top_df = work_df.nlargest(top_n, flow_col)
                bottom_df = work_df.nsmallest(top_n, flow_col)
                result["sector_rankings"] = {
                    "top": [{"name": _safe_str(r[name_col]), "net_inflow": float(r[flow_col])} for _, r in top_df.iterrows()],
                    "bottom": [{"name": _safe_str(r[name_col]), "net_inflow": float(r[flow_col])} for _, r in bottom_df.iterrows()],
                }
                result["source_chain"].append(f"capital_sector:{sector_source}")

        # S-7：东财路径没拿到**有效**值（空 dict，或全是 None）⇒ 读同花顺预热缓存。
        if not any(value is not None for value in (result["stock_flow"] or {}).values()):
            cached, cache_reason = load_ths_fund_flow(stock_code)
            if cached is not None:
                result["stock_flow"] = cached
                result["stock_flow_source"] = "ths"
                result["stock_flow_degraded"] = True
                result["stock_flow_metric"] = "net_inflow_all_orders"
                result["source_chain"].append("capital_stock:ths_cache")
                result["errors"].append("eastmoney_unavailable:ths_cache_used")
            elif cache_reason:
                result["errors"].append(cache_reason)

        has_content = bool(result["stock_flow"] or result["sector_rankings"]["top"] or result["sector_rankings"]["bottom"])
        result["status"] = "partial" if has_content else "not_supported"
        return result

    def get_dragon_tiger_flag(self, stock_code: str, lookback_days: int = 20) -> Dict[str, Any]:
        """
        Return dragon-tiger signal in lookback window.
        """
        result: Dict[str, Any] = {
            "status": "not_supported",
            "is_on_list": False,
            "recent_count": 0,
            "latest_date": None,
            "source_chain": [],
            "errors": [],
        }

        df, source, errors = self._call_df_candidates([
            ("stock_lhb_stock_statistic_em", {}),
            ("stock_lhb_detail_em", {}),
            ("stock_lhb_jgmmtj_em", {}),
        ])
        result["errors"].extend(errors)
        if df is None:
            return result

        # Try code filter
        code_cols = [c for c in df.columns if any(k in str(c) for k in ("代码", "股票代码", "证券代码"))]
        target = _normalize_code(stock_code)
        matched = pd.DataFrame()
        for col in code_cols:
            try:
                series = df[col].astype(str).map(_normalize_code)
                cur = df[series == target]
                if not cur.empty:
                    matched = cur
                    break
            except Exception:
                continue
        if matched.empty:
            result["source_chain"].append(f"dragon_tiger:{source}")
            result["status"] = "ok" if code_cols else "partial"
            return result

        date_col = next((c for c in matched.columns if any(k in str(c) for k in ("日期", "上榜", "交易日", "time"))), None)
        parsed_dates: List[datetime] = []
        if date_col is not None:
            for val in matched[date_col].astype(str).tolist():
                try:
                    parsed_dates.append(pd.to_datetime(val).to_pydatetime())
                except Exception:
                    continue
        now = datetime.now()
        start = now - timedelta(days=max(1, lookback_days))
        recent_dates = [d for d in parsed_dates if start <= d <= now]

        result["is_on_list"] = bool(recent_dates)
        result["recent_count"] = len(recent_dates) if recent_dates else int(len(matched))
        result["latest_date"] = max(recent_dates).date().isoformat() if recent_dates else (
            max(parsed_dates).date().isoformat() if parsed_dates else None
        )
        result["status"] = "ok"
        result["source_chain"].append(f"dragon_tiger:{source}")
        return result
