"""金融企业年度利润汇总。已单列的费用只减一次，差额保留符号。"""
from __future__ import annotations

from valuation.financial_data.field_aliases import CATALOG, lookup_name
from valuation.financial_data.research_view import TOTAL_NAMES
from valuation.forecast.financial.schema import is_finite_number

TAX_LINES = frozenset({"所得税费用"})
MINORITY_LINES = frozenset({"少数股东损益"})
DEDUCTION_HINTS = ("费用", "成本", "减值", "税金", "所得税", "支出", "损失")
# 营业收入已是净额时，利息支出不再从收入中扣一次。
NETTED_INTEREST_EXPENSE = "利息支出"
GROSS_INTEREST_INCOME = "利息收入"


def historical_lines(sector: str, annual: list[dict], *, plan_items: list | None = None) -> tuple[list[dict], list[str]]:
    """按拆分计划或已披露科目形成可加总行。缺一年不删除整项，也不按行业名单裁剪。"""
    del sector
    lines: list[dict] = []
    unavailable: list[str] = []
    planned = [item for item in (plan_items or []) if isinstance(item, dict) and item.get("name")]
    if planned:
        income_items = [item for item in planned if item.get("kind") != "扣减"]
        deduction_items = [item for item in planned if item.get("kind") == "扣减"]
        lines.extend(_lines_from_plan(income_items, annual, "收入"))
        covered = {item.get("name") for item in planned}
        _, extra_deduction = _disclosed_items(annual, skip=covered)
        deduction_lines = _lines_from_plan(deduction_items, annual, "扣减") if deduction_items else extra_deduction
        income = _with_income_residual(list(lines), annual)
        extra_income = [line for line in income if line not in lines]
        deduction_lines = _cost_scope(annual, _drop_netted_interest(income, deduction_lines))
        if not deduction_lines:
            deduction_lines = [{
                "name": "收入至归母净扣减",
                "kind": "扣减",
                "actual": [
                    (row["revenue_yi"] - row["parent_net_profit_yi"])
                    if is_finite_number(row.get("revenue_yi")) and is_finite_number(row.get("parent_net_profit_yi"))
                    else None
                    for row in annual
                ],
            }]
        else:
            deduction_lines = _with_deduction_residual(income, deduction_lines, annual)
        return [*income, *deduction_lines], unavailable

    income_lines, deduction_lines = _disclosed_items(annual)
    if not income_lines:
        income_lines = [{"name": "合并营业收入", "kind": "收入", "actual": [row.get("revenue_yi") for row in annual]}]
    else:
        income_lines = _with_income_residual(income_lines, annual)
    if not deduction_lines:
        deduction_lines = [{
            "name": "收入至归母净扣减",
            "kind": "扣减",
            "actual": [
                (row["revenue_yi"] - row["parent_net_profit_yi"])
                if is_finite_number(row.get("revenue_yi")) and is_finite_number(row.get("parent_net_profit_yi"))
                else None
                for row in annual
            ],
        }]
    else:
        deduction_lines = _cost_scope(annual, _drop_netted_interest(income_lines, deduction_lines))
        if not deduction_lines:
            deduction_lines = [{
                "name": "收入至归母净扣减",
                "kind": "扣减",
                "actual": [
                    (row["revenue_yi"] - row["parent_net_profit_yi"])
                    if is_finite_number(row.get("revenue_yi")) and is_finite_number(row.get("parent_net_profit_yi"))
                    else None
                    for row in annual
                ],
            }]
        else:
            deduction_lines = _with_deduction_residual(income_lines, deduction_lines, annual)
    return [*income_lines, *deduction_lines], unavailable


def _lines_from_plan(items: list[dict], annual: list[dict], kind: str) -> list[dict]:
    lines = []
    periods = [row.get("period_label") for row in annual]
    for item in items:
        name = str(item.get("name") or "")
        history = item.get("historical_revenue") or item.get("history") or {}
        actual = []
        for period, row in zip(periods, annual):
            value = history.get(period) if isinstance(history, dict) else None
            if value is None and isinstance(history, list):
                index = periods.index(period)
                value = history[index] if index < len(history) else None
            if value is None:
                value = (row.get("operating_items") or {}).get(name)
            actual.append(value if is_finite_number(value) else None)
        lines.append({"name": name, "kind": item.get("kind") or kind, "actual": actual, "item_id": item.get("item_id") or name})
    return lines


def _disclosed_items(annual: list[dict], skip: set | None = None) -> tuple[list[dict], list[dict]]:
    from valuation.financial_data.research_view import is_amount_line

    skip = set(skip or ()) | TOTAL_NAMES
    names: list[str] = []
    for row in annual:
        for name in (row.get("operating_items") or {}):
            if name not in names and name not in skip and is_amount_line(name):
                names.append(name)
    income, deduction = [], []
    for name in names:
        values = [(row.get("operating_items") or {}).get(name) for row in annual]
        if not any(is_finite_number(value) for value in values):
            continue
        line = {"name": name, "kind": _kind_of(name), "actual": values}
        (deduction if line["kind"] == "扣减" else income).append(line)
    return income, deduction


def _cost_scope(annual: list[dict], deductions: list[dict]) -> list[dict]:
    """Honor a disclosed total cost when the operating-profit bridge confirms its scope."""
    names = {line["name"] for line in deductions}
    if "营业成本" not in names or not annual:
        return deductions
    for row in annual:
        cost = (row.get("operating_items") or {}).get("营业成本")
        total = row.get("total_operating_cost_yi")
        revenue = row.get("revenue_yi")
        profit = row.get("operating_profit_yi")
        if not all(is_finite_number(x) for x in (cost, total, revenue, profit)):
            return deductions
        if abs(cost - total) > 0.0002 or abs(revenue - cost - profit) > 0.0002:
            return deductions
    included = {"税金及附加", "信用减值损失", "资产减值损失", "销售费用", "管理费用", "研发费用", "财务费用"}
    kept = [line for line in deductions if line["name"] not in included | {"其他净扣减（含少数股东损益）", "营业外收入冲减"}]
    values = [(row.get("operating_items") or {}).get("营业外收入") for row in annual]
    if any(is_finite_number(x) for x in values):
        kept.append({"name": "营业外收入冲减", "kind": "扣减",
                     "actual": [-x if is_finite_number(x) else None for x in values]})
    return kept


def _drop_netted_interest(income_lines: list[dict], deduction_lines: list[dict]) -> list[dict]:
    income_names = {str(line.get("name") or "") for line in income_lines}
    if GROSS_INTEREST_INCOME in income_names:
        return deduction_lines
    return [line for line in deduction_lines if str(line.get("name") or "") != NETTED_INTEREST_EXPENSE]


def _kind_of(name: str) -> str:
    canonical = lookup_name(name) or name
    entry = CATALOG.get(canonical)
    if entry and entry.get("sign") == -1:
        return "扣减"
    if any(token in name for token in DEDUCTION_HINTS):
        return "扣减"
    return "收入"


def _with_income_residual(income_lines: list[dict], annual: list[dict]) -> list[dict]:
    residual = []
    for index, row in enumerate(annual):
        revenue = row.get("revenue_yi")
        parts = [line["actual"][index] for line in income_lines]
        if not is_finite_number(revenue) or any(not is_finite_number(value) for value in parts):
            residual.append(None if not is_finite_number(revenue) else revenue - sum(value or 0 for value in parts))
        else:
            residual.append(round(revenue - sum(parts), 8))
    if any(is_finite_number(value) and abs(value) > 1e-8 for value in residual):
        income_lines = [*income_lines, {"name": "其他收入净额", "kind": "收入", "actual": residual}]
    return income_lines


def _with_deduction_residual(income_lines: list[dict], deduction_lines: list[dict], annual: list[dict]) -> list[dict]:
    residual = []
    for index, row in enumerate(annual):
        revenue = row.get("revenue_yi")
        profit = row.get("parent_net_profit_yi")
        parts = [line["actual"][index] for line in deduction_lines]
        if not is_finite_number(revenue) or not is_finite_number(profit):
            residual.append(None)
            continue
        known = sum(value for value in parts if is_finite_number(value))
        residual.append(round(revenue - profit - known, 8))
    if any(is_finite_number(value) and abs(value) > 1e-8 for value in residual):
        deduction_lines = [*deduction_lines, {
            "name": "其他净扣减（含少数股东损益）", "kind": "扣减", "actual": residual,
        }]
    return deduction_lines


def roll_forecast(lines: list[dict], index: int) -> dict[str, float]:
    """收入、费用、税费和少数股东各计一次，得到归母利润。"""
    revenue = tax = minority = other = 0.0
    for line in lines:
        value = float(line["values"][index])
        if line["kind"] == "收入":
            revenue += value
        elif line["name"] in TAX_LINES:
            tax += value
        elif line["name"] in MINORITY_LINES:
            minority += value
        else:
            other += value
    deductions = tax + minority + other
    return {
        "revenue_yi": revenue,
        "tax_yi": tax,
        "minority_yi": minority,
        "other_deductions_yi": other,
        "deductions_yi": deductions,
        "parent_net_profit_yi": revenue - deductions,
    }
