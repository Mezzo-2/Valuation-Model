"""P/E 建表和验表共用的表序、标签与引用规则。"""

SHEET_ORDER = [
    "总结",
    "主营业务拆分",
    "收入预测",
    "运营成本预测",
    "利润表预测",
    "相对估值预测",
    "历史财务数据",
]


def sheet_order(spec):
    from valuation.report.workbook.dcf_sheet import enabled
    return SHEET_ORDER[:-1] + ["DCF估值", SHEET_ORDER[-1]] if enabled(spec) else list(SHEET_ORDER)

RELATIVE_TARGET_LABEL = "相对估值目标价"

RELATIVE_RANGE_LABEL = "相对估值区间"


def summary_overview_labels(facts: dict) -> dict[str, str]:
    from valuation.financial_data.fiscal import target_forecast_period

    units = {"CNY": "元", "HKD": "港元", "USD": "美元"}
    quote_unit = units.get(facts.get("trading_currency") or "CNY", facts.get("trading_currency"))
    eps_unit = units.get(facts.get("currency") or "CNY", facts.get("currency"))
    return {
        "price": f"当前股价（{quote_unit}）",
        "target": f"{RELATIVE_TARGET_LABEL}（{quote_unit}）",
        "range": f"{RELATIVE_RANGE_LABEL}（{quote_unit}）",
        "forecast_eps": f"{target_forecast_period(facts, facts['forecast_periods'])} EPS（{eps_unit}）",
        "actual_eps": f"{facts['hist_periods'][-1]} EPS（{eps_unit}）",
        "dcf_price": f"DCF每股价值（{quote_unit}）",
    }


def consensus_median_formula(first_inst: int, last_inst: int, col: str, *, guarded=False) -> str | None:
    if last_inst < first_inst:
        return None
    span = f"{col}{first_inst}:{col}{last_inst}"
    return f'=IF(COUNT({span})>0,MEDIAN({span}),"-")' if guarded else f"=MEDIAN({span})"
