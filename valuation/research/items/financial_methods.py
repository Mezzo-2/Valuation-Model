"""单项预测方法。只描述可执行的数学关系与单位，不按行业预置问题。"""
from __future__ import annotations

METHODS = ("金额", "增速", "规模乘费率", "成交额乘份额乘费率")


def questions(item: dict) -> list[str]:
    name = str(item.get("name") or "该对象")
    return [f"{name}未来三个完整财年的关键驱动是什么，口径是否与合并报表一致"]


def options(item: dict) -> tuple[str, ...]:
    if (item.get("line") or item).get("kind") == "扣减":
        return ("金额", "增速")
    return METHODS


def is_formula_result(name: str) -> bool:
    return name in {"营业收入", "税前利润", "所得税费用", "归母净利润", "普通股BVPS"}
