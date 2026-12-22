"""把金融财务快照映射成拆分与研究共用的 facts 视图。"""
from __future__ import annotations

from valuation.financial_data.field_aliases import CATALOG, lookup_name

_INDICATOR_TOKENS = ("同比", "环比", "占比", "比重", "增长率", "收益率", "每股")
_DEDUCTION_HINTS = ("费用", "成本", "减值", "税金", "所得税", "支出", "损失")


def is_finite_number(value) -> bool:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return False
    return number == number and number not in {float("inf"), float("-inf")}


TOTAL_NAMES = frozenset({
    "营业收入", "营业总收入", "营业总成本", "营业支出", "营业利润", "利润总额", "税前利润",
    "净利润", "归母净利润", "扣非归母净利润", "普通股股东净利润", "毛利", "综合收益总额",
})


def is_amount_line(name: str) -> bool:
    """利润表金额行。同比、每股、比率和股本不进入拆分或经营科目。"""
    text = str(name or "").strip()
    if not text or text.startswith("__"):
        return False
    if any(token in text for token in _INDICATOR_TOKENS):
        return False
    canonical = lookup_name(text) or text
    entry = CATALOG.get(canonical)
    if entry:
        return entry.get("statement") == "income" and entry.get("unit") == "amount"
    return True


def is_revenue_split_line(name: str) -> bool:
    """可作为收入拆分父口径的已披露金额行。"""
    text = str(name or "").strip()
    if text in {"营业收入", "营业总收入"}:
        return True
    if not is_amount_line(text) or text in TOTAL_NAMES:
        return False
    canonical = lookup_name(text) or text
    entry = CATALOG.get(canonical)
    if entry and entry.get("sign") == -1:
        return False
    return not any(token in text for token in _DEDUCTION_HINTS)


def clean_operating_items(items: dict | None) -> dict:
    return {
        name: value
        for name, value in (items or {}).items()
        if is_amount_line(name)
    }


def attach_research_view(facts: dict) -> dict:
    """金融 facts 补齐 hist/forecast 与 income 序列，原始 historical_annual 保持不变。"""
    annual = [row for row in (facts.get("historical_annual") or []) if isinstance(row, dict)]
    if not annual:
        return facts
    periods = list(facts.get("hist_periods") or [row.get("period_label") for row in annual])
    facts["hist_periods"] = periods
    if not facts.get("forecast_periods") and facts.get("forecast_years"):
        facts["forecast_periods"] = [f"{year}E" for year in facts["forecast_years"]]
    for row in annual:
        if isinstance(row.get("operating_items"), dict):
            row["operating_items"] = clean_operating_items(row["operating_items"])
    by_period = {str(row.get("period_label") or ""): row for row in annual}
    income = {
        "营业收入": [_period_value(by_period.get(period), "revenue_yi") for period in periods],
        "归母净利润": [_period_value(by_period.get(period), "parent_net_profit_yi") for period in periods],
    }
    names = []
    for row in annual:
        for name in (row.get("operating_items") or {}):
            if name not in income and name not in names and is_amount_line(name):
                names.append(name)
    for name in names:
        income[name] = [
            ((by_period.get(period) or {}).get("operating_items") or {}).get(name)
            for period in periods
        ]
    facts["income"] = income
    facts.setdefault("unit", "亿元")
    return facts


def statement_official(facts: dict) -> tuple[dict, list[str]]:
    """年报分部接口为空时，用已取到的利润表收入金额行作为父口径。"""
    facts = attach_research_view(dict(facts))
    periods = list(facts.get("hist_periods") or [])
    income = facts.get("income") or {}
    rows = []
    names = []
    ordered = ["营业收入", *[name for name in income if name != "营业收入"]]
    for name in ordered:
        series = income.get(name)
        if not is_revenue_split_line(name):
            continue
        if not any(is_finite_number(value) for value in series or []):
            continue
        names.append(name)
        for period, value in zip(periods, series or []):
            if is_finite_number(value):
                rows.append({
                    "period": period, "name": name, "revenue_yi": float(value),
                    "is_total": name in {"营业收入", "营业总收入"}, "source": "利润表",
                })
    latest = periods[-1] if periods else ""
    latest_names = [name for name in names if any(
        row["name"] == name and str(row.get("period") or "").startswith(str(latest)[:4]) for row in rows
    )] or names
    return {"rows": rows, "item_classify": "利润表"}, latest_names


def _period_value(row: dict | None, key: str):
    if not row:
        return None
    value = row.get(key)
    return float(value) if is_finite_number(value) else None
