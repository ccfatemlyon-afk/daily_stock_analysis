# -*- coding: utf-8 -*-
"""Persist the latest successful chip distribution per stock.

This cache is a last-resort fallback when live chip endpoints fail.  It is
stored as JSON under ``data/cache/`` and can be overridden for tests or
deployments with ``CHIP_DISTRIBUTION_CACHE_FILE``.
"""

from __future__ import annotations

import json
import logging
import os
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Dict, Optional

from .realtime_types import ChipDistribution

logger = logging.getLogger(__name__)

CACHE_FILENAME = "chip_distribution_latest.json"
DEFAULT_MAX_AGE_SEC = 7 * 24 * 3600
_CACHE_LOCK = threading.RLock()

_CHIP_FIELDS = (
    "date",
    "source",
    "profit_ratio",
    "avg_cost",
    "cost_90_low",
    "cost_90_high",
    "concentration_90",
    "cost_70_low",
    "cost_70_high",
    "concentration_70",
)


def _code6(raw: Any) -> str:
    digits = "".join(ch for ch in str(raw or "") if ch.isdigit())
    return digits.zfill(6)[-6:] if digits else ""


def _cache_path() -> Path:
    override = os.getenv("CHIP_DISTRIBUTION_CACHE_FILE")
    if override:
        return Path(override)
    return Path(__file__).resolve().parents[1] / "data" / "cache" / CACHE_FILENAME


def _max_age_sec() -> float:
    raw = os.getenv("CHIP_DISTRIBUTION_CACHE_MAX_AGE_SEC")
    if raw:
        try:
            value = float(raw)
            if value > 0:
                return value
        except (TypeError, ValueError):
            pass
    return float(DEFAULT_MAX_AGE_SEC)


def _as_float(value: Any, default: float = 0.0) -> float:
    try:
        if value is None:
            return default
        return float(value)
    except (TypeError, ValueError):
        return default


def _serialize_chip(chip: ChipDistribution) -> Dict[str, Any]:
    payload: Dict[str, Any] = {"code": _code6(getattr(chip, "code", ""))}
    for field in _CHIP_FIELDS:
        value = getattr(chip, field, None)
        if field in ("date", "source"):
            payload[field] = "" if value is None else str(value)
        else:
            payload[field] = _as_float(value, 0.0)
    payload["cached_at"] = time.time()
    return payload


def save_cached_chip(chip: Optional[ChipDistribution]) -> None:
    """Merge one successful chip result into the persistent cache."""
    if chip is None:
        return
    code = _code6(getattr(chip, "code", ""))
    if not code or _as_float(getattr(chip, "avg_cost", 0.0), 0.0) <= 0:
        return

    path = _cache_path()
    with _CACHE_LOCK:
        entries: Dict[str, Any] = {}
        try:
            if path.is_file():
                existing = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(existing, dict):
                    nested = existing.get("chips")
                    entries = dict(nested) if isinstance(nested, dict) else dict(existing)
        except Exception as exc:  # noqa: BLE001 —— 缓存损坏不应阻塞取数
            logger.debug("[筹码缓存] 读取旧缓存失败，重建: %s", exc)
            entries = {}
        entries[code] = _serialize_chip(chip)
        payload = {
            "updated_at": time.time(),
            "chips": entries,
        }
        tmp_path: Optional[str] = None
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp_path = tempfile.mkstemp(
                prefix=path.name, suffix=".tmp", dir=str(path.parent)
            )
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                json.dump(payload, stream, ensure_ascii=False)
            os.replace(tmp_path, path)
            tmp_path = None
        except Exception as exc:  # noqa: BLE001 —— 缓存写入失败只告警
            logger.warning("[筹码缓存] 写入失败: %s: %s", type(exc).__name__, exc)
        finally:
            if tmp_path:
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass


def load_cached_chip(
    stock_code: str,
    *,
    now: Optional[float] = None,
) -> Optional[ChipDistribution]:
    """Return the latest cached chip result for *stock_code* if fresh."""
    code = _code6(stock_code)
    if not code:
        return None
    path = _cache_path()
    with _CACHE_LOCK:
        try:
            if not path.is_file():
                return None
            file_mtime = path.stat().st_mtime
            payload = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(payload, dict):
                return None
            nested = payload.get("chips")
            entries = nested if isinstance(nested, dict) else payload
            entry = entries.get(code)
            if not isinstance(entry, dict):
                return None
            cached_at = entry.get("cached_at")
            try:
                timestamp = float(cached_at) if cached_at is not None else file_mtime
            except (TypeError, ValueError):
                timestamp = file_mtime
            current = now if now is not None else time.time()
            if current - timestamp > _max_age_sec():
                return None
            chip = ChipDistribution(
                code=code,
                date=str(entry.get("date") or ""),
                source=str(entry.get("source") or "cache"),
                profit_ratio=_as_float(entry.get("profit_ratio"), 0.0),
                avg_cost=_as_float(entry.get("avg_cost"), 0.0),
                cost_90_low=_as_float(entry.get("cost_90_low"), 0.0),
                cost_90_high=_as_float(entry.get("cost_90_high"), 0.0),
                concentration_90=_as_float(entry.get("concentration_90"), 0.0),
                cost_70_low=_as_float(entry.get("cost_70_low"), 0.0),
                cost_70_high=_as_float(entry.get("cost_70_high"), 0.0),
                concentration_70=_as_float(entry.get("concentration_70"), 0.0),
            )
        except Exception as exc:  # noqa: BLE001 —— 坏缓存按未命中处理
            logger.debug("[筹码缓存] 读取失败: %s", exc)
            return None
    if chip.avg_cost <= 0:
        return None
    return chip
