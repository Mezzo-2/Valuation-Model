"""按已启用的建模输入生成财务补证任务。"""
from __future__ import annotations

from collections import defaultdict

from valuation.financial_data.foreign import quantity, query_fields
from valuation.financial_data.subjects import ALIASES
from valuation.shared.markets import market_of, number


def model_questions(facts, rows, *, dcf):
    tasks = defaultdict(dict)
    market = market_of(facts)
    income = facts["income"]
    required = ["营业收入", "毛利", "归母净利润"]
    if market == "US":
        required += ["SG&A", "营业利润", "所得税费用", "税前利润"]
    else:
        required += ["管理费用", "销售费用", "所得税费用", "税前利润"]
    if market == "A":
        required += ["息税前利润"]
    for i, period in enumerate(facts["hist_periods"]):
        def get(name):
            return income.get(name, [None] * len(facts["hist_periods"]))[i]

        for field in required:
            if get(field) is None:
                tasks[period][field] = "当前盈利模型需要该科目，接口与确定性推导均未取得"
        aliases = ALIASES if market == "A" else query_fields(market)
        # 与营收总额、调整利润等可能不同口径的别名仍按独立科目核对。
        definitions = {field: [field] for field in required}
        for field in ("销售费用", "管理费用", "所得税费用", "税前利润", "SG&A"):
            if field in definitions:
                definitions[field] = aliases.get(field, [field])
        for field in sorted(conflicting_fields(rows, period.replace("A", "Q4"), definitions)):
            tasks[period][field] = "接口同一期同口径返回多个数值，请定位原表确认"
        revenue, cost, gross = (get(key) for key in ("营业收入", "营业成本", "毛利"))
        if all(number(n) for n in (revenue, cost, gross)) and abs(revenue - cost - gross) > .02:
            tasks[period]["毛利"] = "收入、成本及披露毛利存在口径差异，请查原表全部组成项"
        if dcf:
            values = {item["name"] for row in rows if row.get("reportPeriod") == period.replace("A", "Q4")
                      for item in row.get("indicators", []) if quantity(item.get("value")) is not None}
            for aliases in (("资本开支", "购建固定资产等支付现金", "资本性支出", "购买固定资产"),
                            ("折旧与摊销", "折旧及摊销", "折旧损耗摊销")):
                if not values.intersection(aliases):
                    tasks[period][aliases[0]] = "本次开启 DCF，需要现金流校准"
        if market == "US":
            messages = facts.get("notes", {}).get("profit_checks", [])
            if get("少数股东损益") is None and any(msg.startswith(period) and "调整范围" in msg for msg in messages):
                tasks[period]["少数股东损益"] = "净利润与归母利润调整范围不明，不能相减推算"
    if market == "US" and not facts.get("market", {}).get("每交易单位普通股数"):
        tasks["交易单位"]["每交易单位普通股数"] = "每股目标价需要普通股或 ADS 换算比例"
    return dict(tasks)


def _period_label(row: dict) -> str:
    label = str(row.get("period_label") or "").replace("H1", "S1")
    if label:
        return label
    year = row.get("fiscal_year")
    kind = row.get("report_type") or "A"
    return f"{year}{kind}" if year else ""


def _shares_unverified(row: dict) -> bool:
    if not isinstance(row, dict) or row.get("ending_shares_m") is None:
        return True
    basis = str(row.get("ending_shares_basis") or "")
    return any(token in basis for token in ("参考股数", "暂用", "行情总股本"))


def _has_common_equity(row: dict) -> bool:
    if not isinstance(row, dict):
        return False
    if row.get("common_equity_tag") == "actual" and row.get("common_equity_yi") is not None:
        return True
    if row.get("parent_equity_yi") is not None and row.get("other_equity_instruments_yi") is not None:
        return True
    return (
        row.get("common_bvps") is not None
        and row.get("ending_shares_m") is not None
        and not _shares_unverified(row)
    )


def financial_questions(annuals, interim, sector=None, years=None, *, needs=None):
    """按用途和期间判断缺口。行业标签不生成必查明细。"""
    del sector
    tasks = defaultdict(dict)
    annual_rows = [row for row in (annuals or []) if isinstance(row, dict)]
    years = list(years or [row.get("fiscal_year") for row in annual_rows if row.get("fiscal_year")])
    by_year = {row.get("fiscal_year"): row for row in annual_rows}
    wanted = set(needs or ("forecast_start", "latest_pb", "share_denominator", "operating_base"))

    if "operating_base" in wanted:
        for year in years:
            row = by_year.get(year) or {}
            period = f"{year}A"
            if row.get("revenue_yi") is None:
                tasks[period]["营业收入"] = "全年预测需要上一完整财年及历史收入"
            if row.get("parent_net_profit_yi") is None:
                tasks[period]["归母净利润"] = "全年预测需要合并归母利润"

    if "share_denominator" in wanted:
        for year in years:
            row = by_year.get(year) or {}
            if _shares_unverified(row):
                tasks[f"{year}A"]["期末普通股股数"] = "历史年度需要该年末对应普通股股数，参考股数不能当作已核实年末股数"

    if "forecast_start" in wanted and years:
        start_year = max(int(year) for year in years)
        start = by_year.get(start_year) or {}
        period = f"{start_year}A"
        if not _has_common_equity(start):
            if start.get("parent_equity_yi") is None:
                tasks[period]["归母股东权益"] = "全年预测起点需要上一完整财年末普通股权益"
            if start.get("other_equity_instruments_yi") is None and start.get("common_equity_tag") != "actual":
                tasks[period]["其他权益工具"] = "权益端其他权益工具未知，不能把空值当作零"
            if start.get("common_bvps") is None:
                tasks[period]["每股净资产"] = "可用同期普通股每股净资产推导普通股权益"
            if _shares_unverified(start):
                tasks[period]["期末普通股股数"] = "推导普通股权益需要该年末对应股数"

    latest = None
    candidates = list(annual_rows)
    if isinstance(interim, dict):
        candidates.append(interim)
    elif isinstance(interim, list):
        candidates.extend(row for row in interim if isinstance(row, dict))
    if candidates:
        latest = max(candidates, key=lambda row: str(row.get("report_date") or ""))

    if "latest_pb" in wanted and latest is not None:
        period = _period_label(latest) or "最新期"
        if latest.get("common_bvps") is None and not _has_common_equity(latest):
            tasks[period]["每股净资产"] = "最新实际市净率需要普通股每股净资产或同期权益与股数"

    if "share_denominator" in wanted and latest is not None:
        period = _period_label(latest) or "最新期"
        if _shares_unverified(latest):
            tasks[period]["期末普通股股数"] = "预测每股分母需要最新已披露普通股股数"

    return {period: fields for period, fields in tasks.items() if fields}


def conflicting_fields(rows, period, definitions):
    """同期间、同发布版本的不同数值交给公告核对。"""
    names = {alias: field for field, aliases in definitions.items() for alias in aliases}
    groups = defaultdict(list)
    verified = set()
    for row in rows:
        if row.get("reportPeriod") != period:
            continue
        for item in row.get("indicators", []):
            field = names.get(item.get("name"))
            if not field:
                continue
            if item.get("source") == "公告复核":
                verified.add(field)
                continue
            source = item.get("source")
            if source not in {"利润表", "资产负债表", "现金流量表"}:
                continue
            value = quantity(item.get("value"), kind="eps" if field in {"EPS", "基本每股收益"} else "amount")
            if value is not None:
                groups[field, source, row.get("publishDate")].append(value)
    return {
        field for (field, _, _), values in groups.items()
        if field not in verified and max(values) - min(values) > 0.02
    }
