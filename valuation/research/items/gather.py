"""按本轮清单汇总已经研究过的对象。已完成的项目直接引用，公式结果不再单独预测。"""
from __future__ import annotations

from collections import Counter


def gather_financial(plan: dict, cards: dict) -> dict:
    """按本轮历史清单核对预测卡，覆盖收入和费用。"""
    items = plan.get("items") or plan.get("final_segments") or plan.get("segments") or []
    formula = list(dict.fromkeys(
        item["name"] for item in items if item.get("name")
        and (item.get("formula") or item.get("role") == "formula")
    ))
    excluded = set(formula) | {item.get("name") for item in items if item.get("role") == "analysis"}
    history = cards.get("history_lines", items)
    expected = Counter(line["name"] for line in history if line.get("name") and line["name"] not in excluded)
    received = Counter(line["name"] for line in cards.get("lines") or [] if line.get("name"))
    duplicate = [name for name in dict.fromkeys([*expected, *received])
                 if expected[name] > 1 or received[name] > 1]
    return {
        "referenced": [name for name in expected if expected[name] == received[name] == 1],
        "formula": formula,
        "missing": [name for name in expected if not received[name]],
        "duplicate": duplicate,
        "unexpected": [name for name in received if name not in expected],
    }
