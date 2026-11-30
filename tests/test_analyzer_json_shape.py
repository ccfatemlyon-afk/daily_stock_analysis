# -*- coding: utf-8 -*-
"""JSON 形状：标题/说明包裹单个 fenced JSON 不算歧义（2026-11-30 000802 实况）。

背景：`main.py` 的 LLM 调用链先走 `_validate_json_response`（底层就是
`_extract_analysis_json_object`）做「唯一 JSON 对象」校验，校验失败才算该模型失败。
旧实现要求「整段响应就是一个 fenced 块，块外一个字符都不许有」，于是模型只要在 fence
前写一行股票名（`北京文化（000802.SZ）`）就被判 `ambiguous_json`：

    北京文化（000802.SZ）

    ```json
    { ... }
    ```

2026-11-30 daily 有 5 只票（601398/688535.SH/000988/301660.SZ/000802.SZ）因此被判
「分析未成功、不计入汇总」，报告缺块 → `report_incomplete` → exit 1，且重试 3 次拿到的是
**同样字符数**的响应（同一模型确定性输出），重试注定无效。

新口径：块外允许只有标题/说明，**只在出现两个及以上 JSON 对象时**判 `ambiguous_json`。
"""

import json
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock

# analyzer 依赖 litellm（可选运行时依赖），缺失时打桩后再导入
try:
    import litellm  # noqa: F401
except ModuleNotFoundError:
    sys.modules["litellm"] = MagicMock()

from src.analyzer import GeminiAnalyzer  # noqa: E402


#: 2026-11-30 000802 的响应主体（字段取自当晚 `dsa.log` 里模型返回的预览）
PAYLOAD = {
    "stock_name": "北京文化（000802.SZ）",
    "sentiment_score": 36,
    "trend_prediction": "强烈看空",
    "operation_advice": "卖出",
    "decision_type": "sell",
    "confidence_level": "中",
    "analysis_summary": "均线空头排列，量能萎缩",
    "dashboard": {
        "core_conclusion": {"one_sentence": "弱势整理，等待右侧信号"},
        "intelligence": {"risk_alerts": []},
        "battle_plan": {"sniper_points": {"stop_loss": "6.10 元"}},
    },
}


def _json_body() -> str:
    return json.dumps(PAYLOAD, ensure_ascii=False, indent=4)


def _analyzer() -> GeminiAnalyzer:
    analyzer = GeminiAnalyzer.__new__(GeminiAnalyzer)
    analyzer._config_override = SimpleNamespace(generation_backend="litellm")
    return analyzer


class TestJsonSurroundingProse(unittest.TestCase):
    """块外文字 ≠ 歧义；两个 JSON 对象才叫歧义。"""

    def test_accepts_stock_name_heading_before_single_json_fence(self) -> None:
        """钉住 2026-11-30 000802 的原始形态：标题行 + 单个 ```json 块。"""
        text = "北京文化（000802.SZ）\n\n```json\n" + _json_body() + "\n```\n"

        json_str, data = _analyzer()._extract_analysis_json_object(text)

        self.assertEqual(data["stock_name"], "北京文化（000802.SZ）")
        self.assertEqual(data["sentiment_score"], 36)
        self.assertEqual(json.loads(json_str)["decision_type"], "sell")

    def test_accepts_heading_before_fence_through_validator(self) -> None:
        """同一形态必须能过 `_validate_json_response`（否则模型被判失败、重试注定无效）。"""
        text = "北京文化（000802.SZ）\n\n```json\n" + _json_body() + "\n```\n"

        _analyzer()._validate_json_response(text)  # 不抛即通过

    def test_accepts_bare_fence_with_heading(self) -> None:
        """`` ``` `` 无语言标签 + 标题行：同样是常态写法。"""
        text = "华海诚科（688535.SH）\n\n```\n" + _json_body() + "\n```\n"

        _json_str, data = _analyzer()._extract_analysis_json_object(text)

        self.assertEqual(data["stock_name"], "北京文化（000802.SZ）")

    def test_accepts_closing_remark_after_fence(self) -> None:
        """块后补一句「以上为分析结果」不影响解析。"""
        text = "\n```json\n" + _json_body() + "\n```\n\n以上为本次分析结果，仅供参考。\n"

        _json_str, data = _analyzer()._extract_analysis_json_object(text)

        self.assertEqual(data["sentiment_score"], 36)

    def test_rejects_two_json_fences(self) -> None:
        """两个 fenced JSON 对象 ⇒ 仍然 `ambiguous_json`（新口径的唯一判据）。"""
        text = ("```json\n{\"sentiment_score\": 70}\n```\n"
                "```json\n{\"sentiment_score\": 80}\n```\n")

        with self.assertRaises(ValueError) as context:
            _analyzer()._extract_analysis_json_object(text)

        self.assertEqual(str(context.exception), "ambiguous_json")

    def test_rejects_second_json_object_in_surrounding_text(self) -> None:
        """块外还藏着一个 JSON 对象 ⇒ 仍判歧义（不能拿标题当借口放宽到两份）。"""
        text = ('参考上一版：{"sentiment_score": 70}\n\n'
                "```json\n" + _json_body() + "\n```\n")

        with self.assertRaises(ValueError) as context:
            _analyzer()._extract_analysis_json_object(text)

        self.assertEqual(str(context.exception), "ambiguous_json")

    def test_rejects_non_json_language_fence(self) -> None:
        """`` ```text `` 里的 JSON 不是候选（语言标签仍要认），无候选 ⇒ 歧义。"""
        text = "```text\n{\"sentiment_score\": 70, \"trend_prediction\": \"看多\"}\n```\n"

        with self.assertRaises(ValueError) as context:
            _analyzer()._extract_analysis_json_object(text)

        self.assertEqual(str(context.exception), "ambiguous_json")


if __name__ == "__main__":
    unittest.main()
