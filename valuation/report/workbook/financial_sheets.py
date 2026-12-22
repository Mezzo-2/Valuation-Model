"""金融企业六表工作簿。"""

from __future__ import annotations

import math
from copy import copy
from pathlib import Path
from typing import Any

from valuation.forecast.financial.financials import load_inputs

from openpyxl import Workbook
from openpyxl.styles import Alignment
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.worksheet import Worksheet

from valuation.report.workbook import PB_SHEET_ORDER
from valuation.report.sources import display_line, readable, source_names
from valuation.forecast.financial.schema import SUBSECTOR_LABELS, extract_tagged, is_finite_number
from valuation.methods.pb.calculate import trading_multiple_basis
from valuation.shared.excel_style import (
    AMT_FMT,
    BODY_ROW_HEIGHT,
    CROSS_GREEN,
    DATE_FMT,
    EXTERNAL_RED,
    FORMULA_BLACK,
    INPUT_BLUE,
    MULTIPLE_FMT,
    NEAR,
    PALE,
    PCT_FMT,
    PX_FMT,
    RESULT_LARGE_SIZE,
    SIGNED_PCT_FMT,
    finish_sheet,
    font_of,
    set_column_widths,
    style_data_cell,
    style_label_cell,
    style_result_row,
    write_block_header,
    write_group_row,
    write_note,
    write_page_title,
    write_section_row,
    write_spacer,
)
from valuation.shared.io import load_json, workbook_path

from .cover import write_cover_points


def effective_bvps_formula(disclosed_ref: str, recomputed_ref: str) -> str:
    """披露值是数字时用披露值，否则用同一列的复算 BVPS。"""
    return f"IF(ISNUMBER({disclosed_ref}),{disclosed_ref},{recomputed_ref})"


def _val_or_dash(val: Any) -> Any:
    if val is None:
        return "-"
    if isinstance(val, (int, float)) and not isinstance(val, bool):
        return float(val) if math.isfinite(val) else "-"
    return val


def _reporting_unit(inputs: dict[str, Any]) -> str:
    market = inputs.get("market") or {}
    reporting = str(market.get("reporting_currency") or market.get("currency") or "CNY")
    return {"CNY": "亿元人民币", "USD": "亿美元", "HKD": "亿港元"}.get(reporting, "亿元")


def _trading_factor_ref(hist_anchors: dict[str, Any]) -> str:
    return f"历史财务数据!G{hist_anchors['market_rows']['交易换算系数']}"


def _col_letter(col: int) -> str:
    return get_column_letter(col)


def _ref(sheet: str | None, col: int, row: int) -> str:
    coord = f"{_col_letter(col)}{row}"
    return f"{sheet}!{coord}" if sheet else coord


# ---------------------------------------------------------------------------
# Sheet 4: 历史财务数据（A:D 与 F:I 双栏，E 留空）
# ---------------------------------------------------------------------------

def _build_historical_sheet(
    wb: Workbook,
    inputs: dict[str, Any],
) -> dict[str, Any]:
    ws = wb["历史财务数据"]
    sec = inputs["security"]
    company = sec["company"]
    annuals = list(inputs.get("historical_annual") or [])[-3:]
    # 保证 3 列布局（不足 3 年时左侧留空占位）
    hist_periods = [r["period_label"] for r in annuals]
    while len(hist_periods) < 3:
        hist_periods.append("-")
        annuals.append({})

    write_page_title(ws, f"{company}-财务报表", 9)

    # 左栏 A:D 盈利与回报；右栏 F:I 权益与 BVPS；E 列留空
    amount_unit = _reporting_unit(inputs)
    row_start = write_block_header(ws, 2, 1, [f"利润表（{amount_unit}）", *hist_periods])
    write_block_header(ws, 2, 6, [f"资产负债表（{amount_unit}）", *hist_periods])

    anchors: dict[str, Any] = {
        "hist_periods": hist_periods,
        "left_rows": {},
        "right_rows": {},
        "interim_rows": {},
        "market_rows": {},
    }

    left_defs = [
        ("营业收入", "revenue_yi", AMT_FMT, False),
        ("净利润", "net_profit_yi", AMT_FMT, False),
        ("归母净利润", "parent_net_profit_yi", AMT_FMT, True),
        ("减：非普通股权益分派", "non_common_distribution_yi", AMT_FMT, False),
        ("归母普通股净利润", "common_net_profit_yi", AMT_FMT, True),
        ("其他综合收益（归母）", "oci_yi", AMT_FMT, False),
        ("基本EPS（元/股）", "basic_eps", PX_FMT, False),
        ("披露加权ROE", "roe", PCT_FMT, False),
    ]

    r = row_start
    for label, key, fmt, bold in left_defs:
        anchors["left_rows"][label] = r
        style_label_cell(ws, r, 1, label, bold=bold)
        for idx, rec in enumerate(annuals):
            col = 2 + idx
            style_data_cell(ws, r, col, _val_or_dash(rec.get(key)), number_format=fmt, bold=bold)
        ws.row_dimensions[r].height = BODY_ROW_HEIGHT
        r += 1
    left_end = r

    right_defs = [
        ("所有者权益合计", "total_equity_yi", AMT_FMT, False),
        ("减：少数股东权益", "minority_equity_yi", AMT_FMT, False),
        ("归母权益", "parent_equity_yi", AMT_FMT, True),
        ("减：非普通股权益工具", "other_equity_instruments_yi", AMT_FMT, False),
        ("归母普通股权益", "common_equity_yi", AMT_FMT, True),
        ("期末普通股股数（百万股）", "ending_shares_m", AMT_FMT, False),
        ("披露普通股BVPS（元/股）", "disclosed_bvps", PX_FMT, True),
        ("复算普通股BVPS（元/股）", "__recomputed_bvps__", PX_FMT, False),
        ("有效普通股BVPS（元/股）", "__effective_bvps__", PX_FMT, True),
    ]

    r = row_start
    for label, key, fmt, bold in right_defs:
        anchors["right_rows"][label] = r
        style_label_cell(ws, r, 6, label, bold=bold)
        for idx, rec in enumerate(annuals):
            col = 7 + idx
            if key == "__recomputed_bvps__":
                eq_r = anchors["right_rows"]["归母普通股权益"]
                sh_r = anchors["right_rows"]["期末普通股股数（百万股）"]
                eq_ref = _ref(None, col, eq_r)
                sh_ref = _ref(None, col, sh_r)
                formula = f'=IF(AND(COUNT({eq_ref},{sh_ref})=2,{sh_ref}>0,{eq_ref}>0),100*{eq_ref}/{sh_ref},"-")'
                style_data_cell(ws, r, col, formula, number_format=fmt, bold=bold)
            elif key == "__effective_bvps__":
                disclosed_ref = _ref(None, col, anchors["right_rows"]["披露普通股BVPS（元/股）"])
                recomputed_ref = _ref(None, col, anchors["right_rows"]["复算普通股BVPS（元/股）"])
                formula = f"={effective_bvps_formula(disclosed_ref, recomputed_ref)}"
                style_data_cell(ws, r, col, formula, number_format=fmt, bold=bold)
            else:
                style_data_cell(ws, r, col, _val_or_dash(rec.get(key)), number_format=fmt, bold=bold)
        ws.row_dimensions[r].height = BODY_ROW_HEIGHT
        r += 1
    right_end = r

    # 留空一行后展示：最新已披露季末快照（左 A:D）与 同批行情快照（右 F:I）
    r = max(left_end, right_end)
    write_spacer(ws, r)
    r += 1

    interim = inputs.get("latest_interim") or {}
    market = inputs.get("market") or {}
    write_section_row(ws, r, ["最新季末（普通股口径）", "数值", "口径与备注"], 4, start_col=1)
    write_section_row(ws, r, ["市场快照", "数值", "口径与备注"], 9, start_col=6)
    ws.merge_cells(start_row=r, start_column=3, end_row=r, end_column=4)
    ws.merge_cells(start_row=r, start_column=8, end_row=r, end_column=9)
    r += 1

    interim_items = [
        ("最新报告期", interim.get("period_label") or "-", None, "披露期", interim.get("report_date") or ""),
        ("披露日期", interim.get("publish_date") or "-", DATE_FMT, "公告日", ""),
        ("季末归母权益（亿元）", _val_or_dash(interim.get("parent_equity_yi")), AMT_FMT, "合并口径", ""),
        ("季末非普通股权益（亿元）", _val_or_dash(interim.get("other_equity_instruments_yi")), AMT_FMT, "权益工具", "不含资产端其他权益工具投资"),
        ("季末普通股权益（亿元）", _val_or_dash(interim.get("common_equity_yi")), AMT_FMT, interim.get("common_equity_tag", ""), interim.get("common_equity_basis", "")),
        ("年内累计普通股净利润（亿元）", _val_or_dash(interim.get("common_net_profit_yi")), AMT_FMT, interim.get("common_net_profit_tag", ""), ""),
        ("季末普通股股数（百万股）", _val_or_dash(interim.get("ending_shares_m")), AMT_FMT, "期末普通股", ""),
        ("季末普通股BVPS（元/股）", _val_or_dash(interim.get("common_bvps")), PX_FMT, interim.get("common_bvps_tag", ""), "当期P/B分母"),
    ]

    trading_ccy = market.get("trading_currency") or market.get("currency") or "CNY"
    reporting_ccy = market.get("reporting_currency") or market.get("currency") or "CNY"
    factor, fx_gap = trading_multiple_basis(market)
    market_items = [
        ("当前股价（元）", _val_or_dash(market.get("price")), PX_FMT, trading_ccy, "同批行情报价"),
        ("报价时点", market.get("quote_time") or inputs.get("valuation_date", ""), None, "估值基准", ""),
        ("估值基准日", inputs.get("valuation_date", ""), DATE_FMT, "截断日期", "晚于该日公告不入模"),
        ("交易币种", trading_ccy, None, reporting_ccy, "报表币种"),
        ("交易换算系数", factor, PX_FMT, "报表每股×系数=交易币种每股", fx_gap or "每股价值只换算一次"),
        ("当前总股本（百万股）", _val_or_dash(market.get("total_shares_m")), AMT_FMT, "行情日股本", "不回填历史期末股数"),
        ("总市值（亿元）", _val_or_dash(market.get("mcap_yi")), AMT_FMT, amount_unit, ""),
        ("行情参考P/B", _val_or_dash(market.get("quote_pb")), MULTIPLE_FMT, "仅作对照", "可能含非普通股权益"),
        ("行情参考BVPS（元/股）", _val_or_dash(market.get("quote_bvps")), PX_FMT, "仅作对照", ""),
    ]

    for idx in range(max(len(interim_items), len(market_items))):
        cur_r = r + idx
        ws.row_dimensions[cur_r].height = BODY_ROW_HEIGHT
        if idx < len(interim_items):
            lbl, val, fmt, tag, note = interim_items[idx]
            anchors["interim_rows"][lbl] = cur_r
            style_label_cell(ws, cur_r, 1, lbl, bold=(lbl in {"季末普通股权益（亿元）", "季末普通股BVPS（元/股）"}))
            style_data_cell(ws, cur_r, 2, val, number_format=fmt, bold=(lbl in {"季末普通股权益（亿元）", "季末普通股BVPS（元/股）"}))
            ws.merge_cells(start_row=cur_r, start_column=3, end_row=cur_r, end_column=4)
            write_note(ws, cur_r, 3, " ".join(str(x) for x in (tag, note) if x))
        if idx < len(market_items):
            lbl, val, fmt, tag, note = market_items[idx]
            anchors["market_rows"][lbl] = cur_r
            style_label_cell(ws, cur_r, 6, lbl, bold=(lbl == "当前股价（元）"))
            style_data_cell(ws, cur_r, 7, val, number_format=fmt, bold=(lbl == "当前股价（元）"))
            ws.merge_cells(start_row=cur_r, start_column=8, end_row=cur_r, end_column=9)
            write_note(ws, cur_r, 8, " ".join(str(x) for x in (tag, note) if x))

    set_column_widths(ws, {1: 32, 2: 13, 3: 13, 4: 13, 5: 3, 6: 32, 7: 13, 8: 13, 9: 13})
    finish_sheet(ws)
    return anchors


# ---------------------------------------------------------------------------
# 主营业务拆分和收入预测
# ---------------------------------------------------------------------------

def _assumption_note(card: dict, years: list[int]) -> str:
    """备注从完整的预测理由开始，逐年列出假设和引用依据。"""
    by_year = {d["year"]: d for d in card["assumptions"]}
    drivers = [by_year[y] for y in years if y in by_year]
    reasons = {}
    for d in drivers:
        reason = d["reason"].strip().replace("item_history", "历史财务数据")
        reasons.setdefault(reason, []).append(f"{d['year']}E")
    paragraphs = [
        reason if len(periods) == len(drivers) else "、".join(periods) + "  " + reason
        for reason, periods in reasons.items()
    ]
    yearly = []
    for d in drivers:
        value = f"{d['value']:.2%}" if d["method"] == "增速" else f"{d['value']:,.2f} 亿元"
        if d["method"] == "成交额乘份额乘费率":
            value += f" × 份额 {d['share']:.2%}"
        if d["method"] in ("规模乘费率", "成交额乘份额乘费率"):
            value += f" × 费率 {d['rate']:.2%}"
        yearly.append(f"{d['year']}E  {value}")
    paragraphs.append("建模时的假设\n" + "\n".join(yearly))
    if years and card.get("values") and card.get("comparables"):
        from valuation.forecast.financial.earnings import remaining_check
        check = remaining_check(card, years[0])
        if check:
            full = card["values"][0]
            actual = check["cumulative"]
            paragraphs.append(f"按建模参数复算（亿元）  全年 {full:,.2f} − {check['period']}累计 "
                              f"{actual:,.2f} = 剩余期间 {full - actual:,.2f}")
    if card.get("evidence"):
        paragraphs.append("依据  " + "、".join(card["evidence"]))
    return "\n\n".join(paragraphs)


def _build_operating_sheets(wb: Workbook, inputs: dict, op: dict) -> dict[str, int]:
    history, ws = wb["主营业务拆分"], wb["收入预测"]
    n = op["annual_count"]
    labels = op["periods"][:n] + ["-"] * (3 - n)
    years = op["years"]
    future = [f"{y}E" for y in years]
    company = inputs["security"]["company"]
    write_page_title(history, f"{company}-主营业务拆分", 8)
    interim_label = op["periods"][-1] if len(op["periods"]) > n else "无中期"
    write_section_row(history, 2, ["项目", *labels, interim_label, "方向", "单位", "依据与口径"], 8)
    set_column_widths(history, {1: 34, **{i: 15 for i in range(2, 8)}, 8: 54})
    write_page_title(ws, f"{company}-收入预测", 9)
    set_column_widths(ws, {1: 32, **{i: 13 for i in range(2, 9)}, 9: 42})
    write_section_row(ws, 2, ["收入驱动假设区", *labels, *future, "单位", "备注"], 9)

    # 缺一张预测卡时，其余科目仍须对应各自的历史行。
    lines = op.get("history_lines", op["lines"])
    cards = {line["name"]: line for line in op["lines"]}
    grouped = {"收入": [], "扣减": []}
    for h, line in enumerate(lines, 3):
        name = line["name"]
        grouped[line["kind"]].append((h, name))
        style_label_cell(history, h, 1, name)
        for j, value in enumerate(line["actual"]):
            style_data_cell(history, h, j + 2 if j < n else 5, value, number_format=AMT_FMT)
        style_label_cell(history, h, 6, line["kind"])
        style_label_cell(history, h, 7, "亿元")
        write_note(history, h, 8, "合并表差额，保留正负号" if "其他" in name or "至归母" in name else "合并利润表")

    def label(r, name, unit="亿元", note=""):
        style_label_cell(ws, r, 1, name)
        style_data_cell(ws, r, 8, unit, align="center")
        if note:
            write_note(ws, r, 9, note)

    def amount(r, c, value):
        style_data_cell(ws, r, c, value, number_format=AMT_FMT)

    def growth(r, c, current, prior):
        value = "-" if not prior else (
            f'=IF(COUNT({current},{prior})=2,IF({prior}>0,{current}/{prior}-1,"-"),"-")'
        )
        style_data_cell(ws, r, c, value, number_format=PCT_FMT)

    source_row = history.max_row + 1
    if any(card.get("historical_drivers") for card in cards.values()):
        write_section_row(history, source_row, ["历史收入驱动", *labels, "", "对应科目", "单位", "历史依据"], 8)
        source_row += 1
        history.column_dimensions["F"].width = 22
    fields = {
        "金额": (("全年金额", "value", "亿元"),),
        "增速": (("同比增速", "value", "%"),),
        "规模乘费率": (("平均规模", "value", "亿元"), ("费率", "rate", "%")),
        "成交额乘份额乘费率": (("成交额", "value", "亿元"), ("市场份额", "share", "%"), ("费率", "rate", "%")),
    }
    inputs_by_name = {}
    section_rows = {2}
    totals = {}
    row = 3
    for kind, items in grouped.items():
        if kind == "扣减":
            section_rows.add(row)
            write_section_row(ws, row, ["费用与扣减假设区"], 9)
            row += 1
        for h, name in items:
            card = cards.get(name, {})
            assumptions = {d["year"]: d for d in card.get("assumptions", [])}
            positions = {}
            inputs_by_name[name] = (assumptions, positions)
            if not assumptions:
                label(row, name + "（缺少预测依据）", "")
                row += 1
                continue
            method = next(iter(assumptions.values()))["method"]
            if set(assumptions) != set(years) or any(d["method"] != method for d in assumptions.values()):
                raise ValueError(f"{name} 需重新预测，三个年度必须使用同一种方法")
            factors = fields[method]
            if kind == "收入":
                write_group_row(ws, row, f"{name}（{method}法）", 9)
                ws.merge_cells(start_row=row, end_row=row, start_column=1, end_column=9)
                row += 1
            elif len(factors) != 1:
                raise ValueError(f"{name} 费用仅支持金额或增速")
            past = card.get("historical_drivers") or []
            if len(factors) > 1 and [d["period"] for d in past] != labels[:n]:
                raise ValueError(f"{name} 需补齐历史驱动后重建")
            offsets = {key: source_row + k for k, (_, key, _) in enumerate(factors)}
            for title, key, unit in factors:
                positions[title] = row
                caption = title
                if kind == "扣减":
                    caption = f"{name.split('（')[0]} · {title}"
                elif len(factors) > 1:
                    caption = {"value": card.get("scale_label"), "rate": card.get("rate_label")}.get(key) or title
                    style_label_cell(history, source_row, 1, caption)
                    style_label_cell(history, source_row, 6, name)
                    style_label_cell(history, source_row, 7, unit)
                    if key == "value":
                        write_note(history, source_row, 8, "；".join(f"{x['period']} {x['reason']}" for x in past), wrap=False)
                    else:
                        write_note(history, source_row, 8, "同组口径，详见上方历史依据")
                label(row, caption, unit)
                fmt = PCT_FMT if unit == "%" else AMT_FMT
                for c in range(2, n + 2):
                    cl = _col_letter(c)
                    ref = f"主营业务拆分!{cl}{h}"
                    if method == "金额":
                        amount(row, c, "=" + ref)
                    elif method == "增速":
                        growth(row, c, ref, f"主营业务拆分!{_col_letter(c-1)}{h}" if c > 2 else None)
                    else:
                        item = past[c-2]
                        value = item[key]
                        if item["derive"] == key:
                            divisor = "*".join(f"{cl}{pos}" for field, pos in offsets.items() if field != key)
                            value = f"={cl}{h}/({divisor})"
                        style_data_cell(history, source_row, c, value, number_format=fmt)
                        style_data_cell(ws, row, c, f"=主营业务拆分!{cl}{source_row}", number_format=fmt)
                for c, year in enumerate(years, 5):
                    style_data_cell(ws, row, c, assumptions[year][key], number_format=fmt, is_input=True)
                if len(factors) > 1:
                    source_row += 1
                row += 1
            body = _assumption_note(card, years)
            if past:
                body += "\n\n历史依据\n" + "\n".join(f"{x['period']} {x['reason']}" for x in past)
            note = ws.cell(min(positions.values()), 9, body)
            note.font = font_of(size=10)
            note.alignment = Alignment(horizontal="left", vertical="top", wrap_text=True)

        section_rows.add(row)
        write_section_row(ws, row, ["收入构建区" if kind == "收入" else "利润表预测"], 9)
        row += 1
        if kind == "扣减":
            label(row, "营业收入合计")
            for c in range(2, 8):
                amount(row, c, f"={_col_letter(c)}{totals['收入']}")
            style_result_row(ws, row, 1, 9)
            row += 1
        components = []
        for h, name in items:
            assumptions, positions = inputs_by_name[name]
            label(row, name)
            components.append(row)
            for c in range(2, n + 2):
                cl = _col_letter(c)
                if len(positions) > 1:
                    refs = [f"{cl}{pos}" for pos in positions.values()]
                    amount(row, c, f'=IF(COUNT({",".join(refs)})={len(refs)},{"*".join(refs)},"-")')
                else:
                    amount(row, c, f"=主营业务拆分!{cl}{h}")
            for c, year in enumerate(years, 5):
                d = assumptions.get(year)
                if not d:
                    amount(row, c, "-")
                    continue
                refs = [f"{_col_letter(c)}{positions[t]}" for t, _, _ in fields[d["method"]]]
                expr = "*".join(refs)
                if d["method"] == "增速":
                    base = f"{_col_letter(c-1 if c > 5 else n+1)}{row}"
                    expr = f"{base}*(1+{expr})"
                    refs.append(base)
                amount(row, c, f'=IF(COUNT({",".join(refs)})={len(refs)},{expr},"-")')
            row += 1
        totals[kind] = row
        label(row, "营业收入" if kind == "收入" else "净扣减合计")
        for c in range(2, 8):
            if not components or (n + 1 < c < 5) or (c >= 5 and not op["annual"]):
                amount(row, c, "-")
                continue
            cl = _col_letter(c)
            span = f"{cl}{components[0]}:{cl}{components[-1]}"
            amount(row, c, f'=IF(COUNT({span})={len(components)},SUM({span}),"-")')
        style_result_row(ws, row, 1, 9)
        row += 1

    def difference(r, title, a, b, start):
        label(r, title)
        for c in range(start, 8):
            cl = _col_letter(c)
            amount(r, c, f'=IF(COUNT({cl}{a},{cl}{b})=2,{cl}{a}-{cl}{b},"-")')

    profit = row
    difference(row, "归母净利润", totals["收入"], totals["扣减"], 2)
    style_result_row(ws, row, 1, 9)
    row += 1
    section_rows.add(row)
    write_section_row(ws, row, ["机构一致预期对照"], 9)
    row += 1
    for title, key, source, delta in (
        ("机构收入中位数", "revenue_median_yi", totals["收入"], "收入差额"),
        ("机构归母利润中位数", "parent_net_profit_median_yi", profit, "利润差额"),
    ):
        if source == profit:
            consensus = row
        label(row, title, note="仅用于比较")
        for c, year in enumerate(years, 5):
            ref = inputs.get("consensus_forecast", {}).get(str(year), {})
            style_data_cell(ws, row, c, _val_or_dash(ref.get(key)), number_format=AMT_FMT, is_input=True)
        difference(row + 1, delta, source, row, 5)
        write_note(ws, row + 1, 9, "模型预测减机构中位数")
        row += 2

    if op.get("unavailable"):
        write_note(history, history.max_row + 1, 8, "缺完整明细，已保留在合并差额中。" + "、".join(op["unavailable"]))
    for sheet in (history, ws):
        if op["gaps"]:
            write_note(sheet, sheet.max_row + 1, sheet.max_column, "；".join(op["gaps"]))
        if sheet is history:
            # 拆分页保留完整文字，单行显示，避免长备注触发行高自适应。
            for cells in history.iter_rows():
                row = cells[0].row
                if row > 2 and cells[0].value != "历史收入驱动":
                    history.row_dimensions[row].height = BODY_ROW_HEIGHT
                for cell in cells:
                    if cell.alignment.wrap_text:
                        alignment = copy(cell.alignment)
                        alignment.wrap_text = False
                        cell.alignment = alignment
        finish_sheet(sheet)
    # 备注只预览首行，不能让自动适配将同类数据行撑成不同高度。
    for r in range(3, ws.max_row + 1):
        if r not in section_rows:
            ws.row_dimensions[r].height = BODY_ROW_HEIGHT
    ws.print_title_rows = "1:2"
    ws.sheet_properties.pageSetUpPr.fitToPage = True
    ws.page_setup.orientation = "landscape"
    ws.page_setup.fitToWidth = 1
    ws.page_setup.fitToHeight = 0
    return {"profit": profit, "consensus": consensus}


def _build_equity_forecast_sheet(
    wb: Workbook,
    inputs: dict[str, Any],
    forecast: dict[str, Any],
    hist_anchors: dict[str, Any],
    operating: dict[str, int],
) -> dict[str, Any]:
    ws = wb["权益预测"]
    profit_row = operating["profit"]
    consensus_row = operating["consensus"]
    company = inputs["security"]["company"]
    hist_periods = hist_anchors["hist_periods"]
    fcst_years = [int(y) for y in forecast["forecast_years"][:3]]
    fcst_labels = [f"{y}E" for y in fcst_years]
    starting = forecast.get("starting_point") or {}

    write_page_title(ws, f"{company}-权益预测", 8)

    # 上方小区：起算期快照（跨表引用 历史财务数据）
    write_section_row(ws, 2, ["起算基准（普通股口径）", "数值", "口径", "备注"], 8, start_col=1)
    ws.merge_cells("D2:H2")
    hist_labels = [label for label in hist_anchors["hist_periods"] if label and label != "-"]
    last_h_col = 7 + max(len(hist_labels) - 1, 0)

    r = 3
    start_anchors: dict[str, int] = {}
    start_eq_ref = f"=历史财务数据!{_col_letter(last_h_col)}{hist_anchors['right_rows']['归母普通股权益']}"
    start_period_ref = starting.get("period_label") or (hist_labels[-1] if hist_labels else "-")

    for lbl, val, fmt, tag, note in (
        ("起算报告期", start_period_ref, None, "上一完整财年", starting.get("report_date", "")),
        ("起算普通股权益（亿元）", start_eq_ref, AMT_FMT, "跨表引用", "首年期初等于该年末普通股权益"),
    ):
        start_anchors[lbl] = r
        style_label_cell(ws, r, 1, lbl, bold=(lbl == "起算普通股权益（亿元）"))
        style_data_cell(ws, r, 2, val, number_format=fmt, bold=(lbl == "起算普通股权益（亿元）"))
        write_note(ws, r, 3, tag)
        ws.merge_cells(start_row=r, start_column=4, end_row=r, end_column=8)
        write_note(ws, r, 4, note)
        ws.row_dimensions[r].height = BODY_ROW_HEIGHT
        r += 1

    write_spacer(ws, r)
    r += 1

    # 主表头：A 科目，B:D 历史年，E:G 预测年，H 备注
    write_section_row(ws, r, ["盈利与权益预测", *hist_periods, *fcst_labels, "备注"], 8)
    r += 1

    row_map: dict[str, int] = {}
    yearly = forecast.get("yearly_forecast") or {}

    def _spec(fy: int) -> dict[str, Any]:
        return yearly.get(str(fy)) or yearly.get(fy) or {}

    def _add_row(
        label: str,
        *,
        hist_builder,
        fcst_builder,
        fmt: str,
        note: str = "",
        bold: bool = False,
        is_input_fcst: bool = False,
        highlight: bool = False,
    ) -> int:
        nonlocal r
        row_map[label] = r
        style_label_cell(ws, r, 1, label, bold=bold)
        for i in range(3):
            col = 2 + i
            val = hist_builder(i, col)
            style_data_cell(ws, r, col, val, number_format=fmt, bold=bold)
        for j, fy in enumerate(fcst_years):
            col = 5 + j
            val = fcst_builder(j, fy, col)
            is_inp = is_input_fcst and not (isinstance(val, str) and val.startswith("=")) and val != "-"
            style_data_cell(ws, r, col, val, number_format=fmt, is_input=is_inp, bold=bold)
        write_note(ws, r, 8, note)
        ws.row_dimensions[r].height = BODY_ROW_HEIGHT
        if highlight:
            style_result_row(ws, r, 1, 8)
        r += 1
        return row_map[label]

    hr_l = hist_anchors["left_rows"]
    hr_r = hist_anchors["right_rows"]

    # 1. 期初/起点普通股权益
    r_begin_eq = _add_row(
        "起点普通股权益（亿元）",
        hist_builder=lambda i, c: "-" if i == 0 else f"=历史财务数据!{_col_letter(7 + i - 1)}{hr_r['归母普通股权益']}",
        fcst_builder=lambda j, fy, c: (
            f"=B{start_anchors['起算普通股权益（亿元）']}"
            if j == 0
            else f"={_col_letter(c - 1)}{r + 10}"  # 将在写入期末权益后回填精确行号
        ),
        fmt=AMT_FMT,
        note="首年取上一完整财年期末普通股权益，次年起承接上年末",
    )

    # 2. 机构一致预期归母净利润
    _add_row(
        "机构一致预期归母净利润（亿元）",
        hist_builder=lambda i, c: f"=历史财务数据!{_col_letter(2 + i)}{hr_l['归母净利润']}",
        fcst_builder=lambda j, fy, c: f"=收入预测!{_col_letter(c)}{consensus_row}",
        fmt=AMT_FMT,
        is_input_fcst=True,
        note="截至估值日机构预测中位数（仅作可核对基准）",
    )

    def _adjustment(j, fy, c):
        if _spec(fy).get("non_common_ratio") is None:
            return _val_or_dash(extract_tagged(_spec(fy).get("non_common_profit_adjustment_yi")))
        cl = _col_letter(c)
        return f'=IF(COUNT(收入预测!{cl}{profit_row},{cl}{ratio_row})=2,-收入预测!{cl}{profit_row}*{cl}{ratio_row},"-")'

    ratio_row = _add_row(
        "非普通股分派比例", hist_builder=lambda i, c: "-",
        fcst_builder=lambda j, fy, c: _val_or_dash(_spec(fy).get("non_common_ratio")),
        fmt=PCT_FMT, is_input_fcst=True,
    )

    # 3. 非普通股分派及口径调整
    r_non_comm = _add_row(
        "非普通股分派及口径调整（亿元）",
        hist_builder=lambda i, c: f"=-历史财务数据!{_col_letter(2 + i)}{hr_l['减：非普通股权益分派']}" if False else "-",
        fcst_builder=_adjustment,
        fmt=AMT_FMT,
        is_input_fcst=True,
        note=(_spec(fcst_years[0]).get("non_common_profit_adjustment_yi") or {}).get("basis", ""),
    )

    # 4. 研究事件增量调整
    r_evt_adj = _add_row(
        "研究事件增量调整（亿元）",
        hist_builder=lambda i, c: "-",
        fcst_builder=lambda j, fy, c: _val_or_dash(extract_tagged(_spec(fy).get("event_profit_adjustment_yi"))),
        fmt=AMT_FMT,
        is_input_fcst=True,
        note=(_spec(fcst_years[0]).get("event_profit_adjustment_yi") or {}).get("basis", ""),
    )

    # 5. 模型全年普通股净利润（公式汇总）
    def _model_profit_formula(j: int, fy: int, col: int) -> str:
        cl = _col_letter(col)
        return (
            f'=IF(COUNT(收入预测!{cl}{profit_row},{cl}{r_non_comm},{cl}{r_evt_adj})=3,'
            f'收入预测!{cl}{profit_row}+{cl}{r_non_comm}+{cl}{r_evt_adj},"-")'
        )

    r_model_prof = _add_row(
        "模型全年普通股净利润（亿元）",
        hist_builder=lambda i, c: f"=历史财务数据!{_col_letter(2 + i)}{hr_l['归母普通股净利润']}",
        fcst_builder=_model_profit_formula,
        fmt=AMT_FMT,
        bold=True,
        note="经营预测归母利润 + 非普通股口径调整 + 已核实事件增量",
    )

    div_ratio_row = _add_row(
        "现金分红率", hist_builder=lambda i, c: "-",
        fcst_builder=lambda j, fy, c: _val_or_dash(_spec(fy).get("dividend_ratio")),
        fmt=PCT_FMT, is_input_fcst=True, note="全年确认的现金股利占普通股利润的比例，已公告金额单列",
    )

    def _dividend(j, fy, c):
        if _spec(fy).get("dividend_ratio") is None:
            return _val_or_dash(extract_tagged(_spec(fy).get("common_dividends_yi")))
        cl = _col_letter(c)
        amount = f"{cl}{r_model_prof}*{cl}{div_ratio_row}"
        return f'=IF(COUNT({cl}{r_model_prof},{cl}{div_ratio_row})=2,IF({amount}>0,{amount},0),"-")'

    r_div = _add_row(
        "减：全年普通股现金股利（亿元）",
        hist_builder=lambda i, c: "-",
        fcst_builder=_dividend,
        fmt=AMT_FMT,
        is_input_fcst=True,
        note=(_spec(fcst_years[0]).get("common_dividends_yi") or {}).get("basis", ""),
    )

    # 9. 归属于普通股的 OCI
    r_oci = _add_row(
        "加：归属于普通股的OCI（亿元）",
        hist_builder=lambda i, c: f"=历史财务数据!{_col_letter(2 + i)}{hr_l['其他综合收益（归母）']}",
        fcst_builder=lambda j, fy, c: _val_or_dash(extract_tagged(_spec(fy).get("common_oci_yi"))),
        fmt=AMT_FMT,
        is_input_fcst=True,
        note=(_spec(fcst_years[0]).get("common_oci_yi") or {}).get("basis", ""),
    )

    # 10. 增发/回购及其他权益变动
    r_other_eq = _add_row(
        "加：增发/回购及其他权益变动（亿元）",
        hist_builder=lambda i, c: "-",
        fcst_builder=lambda j, fy, c: _val_or_dash(extract_tagged(_spec(fy).get("other_equity_changes_yi"))),
        fmt=AMT_FMT,
        is_input_fcst=True,
        note=(_spec(fcst_years[0]).get("other_equity_changes_yi") or {}).get("basis", ""),
    )

    # 11. 期末普通股权益
    def _end_eq_formula(j: int, fy: int, col: int) -> str:
        cl = _col_letter(col)
        return (
            f'=IF(COUNT({cl}{r_begin_eq},{cl}{r_model_prof},{cl}{r_div},{cl}{r_oci},{cl}{r_other_eq})=5,'
            f'{cl}{r_begin_eq}+{cl}{r_model_prof}-{cl}{r_div}+{cl}{r_oci}+{cl}{r_other_eq},"-")'
        )

    r_end_eq = _add_row(
        "期末普通股权益（亿元）",
        hist_builder=lambda i, c: f"=历史财务数据!{_col_letter(7 + i)}{hr_r['归母普通股权益']}",
        fcst_builder=_end_eq_formula,
        fmt=AMT_FMT,
        bold=True,
        highlight=True,
        note="期初权益 + 全年普通股利润 - 现金股利 + OCI + 其他权益变动",
    )

    # 回填第 2、3 预测年的起点权益公式（指向前一年期末普通股权益）
    for j in (1, 2):
        col = 5 + j
        prev_cl = _col_letter(col - 1)
        style_data_cell(ws, r_begin_eq, col, f"={prev_cl}{r_end_eq}", number_format=AMT_FMT)

    # 12. 期末普通股股数（百万股）
    r_shares = _add_row(
        "期末普通股股数（百万股）",
        hist_builder=lambda i, c: f"=历史财务数据!{_col_letter(7 + i)}{hr_r['期末普通股股数（百万股）']}",
        fcst_builder=lambda j, fy, c: _val_or_dash(extract_tagged(_spec(fy).get("ending_common_shares_m"))),
        fmt=AMT_FMT,
        is_input_fcst=True,
        note=(_spec(fcst_years[0]).get("ending_common_shares_m") or {}).get("basis", ""),
    )

    # 13. 归母普通股 BVPS（元/股）
    r_bvps = _add_row(
        "普通股BVPS（元/股）",
        hist_builder=lambda i, c: f"=历史财务数据!{_col_letter(7 + i)}{hr_r['披露普通股BVPS（元/股）']}",
        fcst_builder=lambda j, fy, c: (
            f'=IF(AND(COUNT({_col_letter(c)}{r_end_eq},{_col_letter(c)}{r_shares})=2,'
            f'{_col_letter(c)}{r_shares}>0,{_col_letter(c)}{r_end_eq}>0),'
            f'100*{_col_letter(c)}{r_end_eq}/{_col_letter(c)}{r_shares},"-")'
        ),
        fmt=PX_FMT,
        bold=True,
        highlight=True,
        note="100 × 期末普通股权益（亿元）÷ 期末普通股股数（百万股）",
    )

    # 14. 普通股 ROE
    def _roe_formula(j: int, fy: int, col: int) -> str:
        del j, fy
        cl = _col_letter(col)
        beg_ref = f"{cl}{r_begin_eq}"
        return (
            f'=IF(AND(COUNT({cl}{r_model_prof},{beg_ref},{cl}{r_end_eq})=3,'
            f'({beg_ref}+{cl}{r_end_eq})/2>0),'
            f'{cl}{r_model_prof}/(({beg_ref}+{cl}{r_end_eq})/2),"-")'
        )

    r_roe = _add_row(
        "普通股ROE",
        hist_builder=lambda i, c: f"=历史财务数据!{_col_letter(2 + i)}{hr_l['披露加权ROE']}",
        fcst_builder=_roe_formula,
        fmt=PCT_FMT,
        bold=True,
        note="全年普通股净利润 ÷ 平均普通股权益",
    )

    set_column_widths(ws, {1: 32, 2: 13, 3: 13, 4: 13, 5: 13, 6: 13, 7: 13, 8: 36})
    finish_sheet(ws)
    return {
        "rows": row_map,
        "start_anchors": start_anchors,
        "fcst_years": fcst_years,
        "target_col": 5 + (fcst_years.index(int(forecast["target_fiscal_year"]))
                           if int(forecast["target_fiscal_year"]) in fcst_years else 0),
    }


# ---------------------------------------------------------------------------
# Sheet 3: 相对估值预测（A:F）
# ---------------------------------------------------------------------------

def _build_relative_sheet(
    wb: Workbook,
    inputs: dict[str, Any],
    forecast: dict[str, Any],
    results: dict[str, Any],
    hist_anchors: dict[str, Any],
    eq_anchors: dict[str, Any],
) -> dict[str, Any]:
    ws = wb["相对估值预测"]
    company = inputs["security"]["company"]
    target_fy = int(results["target_fiscal_year"])
    peers = results["peers"]["candidates"]

    write_page_title(ws, f"{company}-相对估值预测", 6)

    # 块 1：同业基础指标（A:F）
    r = 2
    write_section_row(
        ws, r,
        ["同业基础指标", "同日股价（元）", "实际 BVPS", f"{target_fy}E BVPS", "普通股 ROE", "备注"],
        6,
    )
    r += 1
    peer_base_start = r
    if not peers:
        style_label_cell(ws, r, 1, "无同业候选")
        for col in range(2, 6):
            style_data_cell(ws, r, col, "-")
        write_note(ws, r, 6, "当前子行业未匹配到可比公司")
        ws.row_dimensions[r].height = BODY_ROW_HEIGHT
        r += 1
    else:
        for p in peers:
            label = f"{p['name']} ({p['ticker']})"
            style_label_cell(ws, r, 1, label)
            style_data_cell(ws, r, 2, _val_or_dash(p.get("price")), number_format=PX_FMT)
            style_data_cell(ws, r, 3, _val_or_dash(p.get("actual_bvps")), number_format=PX_FMT)
            style_data_cell(ws, r, 4, _val_or_dash(p.get("forward_bvps")), number_format=PX_FMT)
            style_data_cell(ws, r, 5, _val_or_dash(p.get("roe")), number_format=PCT_FMT)
            write_note(ws, r, 6, p.get("note") or p.get("exclusion_reason") or "")
            ws.row_dimensions[r].height = BODY_ROW_HEIGHT
            r += 1
    peer_base_end = r - 1

    write_spacer(ws, r)
    r += 1

    # 块 2：同业 P/B 倍数与核心池分位数
    write_section_row(
        ws, r,
        ["同业 P/B 倍数对比", "当期P/B", f"{target_fy}E前瞻P/B", "核心池", "目标财年", "入池/剔除说明"],
        6,
    )
    r += 1
    mult_start = r
    core_mult_cells: list[str] = []
    if not peers:
        style_label_cell(ws, r, 1, "无同业候选")
        for col in range(2, 6):
            style_data_cell(ws, r, col, "-")
        write_note(ws, r, 6, "")
        ws.row_dimensions[r].height = BODY_ROW_HEIGHT
        r += 1
    else:
        for idx, p in enumerate(peers):
            base_r = peer_base_start + idx
            label = f"{p['name']} ({p['ticker']})"
            style_label_cell(ws, r, 1, label)
            actual_f = f'=IF(AND(ISNUMBER(B{base_r}),ISNUMBER(C{base_r}),C{base_r}>0),B{base_r}/C{base_r},"-")'
            fwd_f = f'=IF(AND(ISNUMBER(B{base_r}),ISNUMBER(D{base_r}),D{base_r}>0),B{base_r}/D{base_r},"-")'
            style_data_cell(ws, r, 2, actual_f, number_format=MULTIPLE_FMT)
            style_data_cell(ws, r, 3, fwd_f, number_format=MULTIPLE_FMT)
            style_data_cell(ws, r, 4, "是" if p.get("in_core_pool") else "否", align="center")
            style_data_cell(ws, r, 5, f"{p.get('target_fiscal_year') or '-'}E", align="center")
            write_note(ws, r, 6, p.get("exclusion_reason") or "符合同业、同财年与普通股口径")
            if p.get("in_core_pool"):
                core_mult_cells.append(f"C{r}")
            ws.row_dimensions[r].height = BODY_ROW_HEIGHT
            r += 1
    mult_end = r - 1

    # 核心同业池统计（P25 / P50 / P75），严格用 PERCENTILE.INC 且要求 >= 3 家
    if core_mult_cells:
        # 若连续则用区间，否则用逗号并集
        if len(core_mult_cells) == (mult_end - mult_start + 1):
            core_range = f"C{mult_start}:C{mult_end}"
        else:
            core_range = "(" + ",".join(core_mult_cells) + ")"
        p25_f = f'=IF(COUNT({core_range})>=3,PERCENTILE.INC({core_range},0.25),"-")'
        p50_f = f'=IF(COUNT({core_range})>=3,MEDIAN({core_range}),"-")'
        p75_f = f'=IF(COUNT({core_range})>=3,PERCENTILE.INC({core_range},0.75),"-")'
    else:
        p25_f = "-"
        p50_f = "-"
        p75_f = "-"

    stat_rows: dict[str, int] = {}
    for lbl, formula, note in (
        ("核心池前瞻P/B P25（悲观参考）", p25_f, "核心同业 >= 3 家时有效"),
        ("核心池前瞻P/B 中位数（中性参考）", p50_f, "默认目标P/B基准"),
        ("核心池前瞻P/B P75（乐观参考）", p75_f, "核心同业 >= 3 家时有效"),
    ):
        stat_rows[lbl] = r
        style_label_cell(ws, r, 1, lbl, bold=("中位数" in lbl))
        style_data_cell(ws, r, 2, "-")
        style_data_cell(ws, r, 3, formula, number_format=MULTIPLE_FMT, bold=("中位数" in lbl))
        style_data_cell(ws, r, 4, len(core_mult_cells), align="right")
        style_data_cell(ws, r, 5, f"{target_fy}E", align="center")
        write_note(ws, r, 6, note)
        ws.row_dimensions[r].height = BODY_ROW_HEIGHT
        r += 1

    # 模型给定目标 P/B（支持覆盖）
    override = forecast.get("target_pb_override") or {}
    override_val = override.get("value")
    has_override = is_finite_number(override_val) and float(override_val) > 0
    r_model_pb = r
    style_label_cell(ws, r, 1, "模型目标P/B（中性）", bold=True)
    style_data_cell(ws, r, 2, "-")
    if has_override:
        style_data_cell(ws, r, 3, float(override_val), number_format=MULTIPLE_FMT, is_input=True, bold=True)
        basis_txt = override.get("basis") or "独立倍数覆盖（蓝色可编辑）"
    else:
        style_data_cell(ws, r, 3, f"=C{stat_rows['核心池前瞻P/B 中位数（中性参考）']}", number_format=MULTIPLE_FMT, bold=True)
        basis_txt = results["peers"].get("multiple_basis") or "默认取核心同业前瞻P/B中位数"
    ws.merge_cells(start_row=r, start_column=4, end_row=r, end_column=6)
    write_note(ws, r, 4, basis_txt)
    ws.row_dimensions[r].height = BODY_ROW_HEIGHT
    style_result_row(ws, r, 1, 6)
    r += 1

    write_spacer(ws, r)
    r += 1

    # 块 3：三档估值倍数情景（悲观 / 中性 / 乐观）
    write_section_row(
        ws, r,
        ["估值倍数情景", "目标P/B", f"{target_fy}E预测BVPS", "目标价（元）", "较现价空间", "备注"],
        6,
    )
    r += 1

    price_ref = f"历史财务数据!G{hist_anchors['market_rows']['当前股价（元）']}"
    factor_ref = _trading_factor_ref(hist_anchors)
    target_bvps_ref = f"权益预测!{_col_letter(eq_anchors['target_col'])}{eq_anchors['rows']['普通股BVPS（元/股）']}"
    r_p25 = stat_rows["核心池前瞻P/B P25（悲观参考）"]
    r_p50 = stat_rows["核心池前瞻P/B 中位数（中性参考）"]
    r_p75 = stat_rows["核心池前瞻P/B P75（乐观参考）"]

    scenario_rows: dict[str, int] = {}
    for key, label, pb_formula, note in (
        (
            "bear",
            "悲观",
            f'=IF(AND(ISNUMBER(C{r_model_pb}),ISNUMBER(C{r_p25}),ISNUMBER(C{r_p50}),C{r_p50}>0),C{r_model_pb}*(C{r_p25}/C{r_p50}),"-")',
            "倍数情景（同业P25比例跟随），空间仅为价格差",
        ),
        (
            "neutral",
            "中性",
            f'=IF(ISNUMBER(C{r_model_pb}),C{r_model_pb},"-")',
            "基准估值倍数情景，空间仅为价格差",
        ),
        (
            "bull",
            "乐观",
            f'=IF(AND(ISNUMBER(C{r_model_pb}),ISNUMBER(C{r_p75}),ISNUMBER(C{r_p50}),C{r_p50}>0),C{r_model_pb}*(C{r_p75}/C{r_p50}),"-")',
            "倍数情景（同业P75比例跟随），空间仅为价格差",
        ),
    ):
        scenario_rows[key] = r
        style_label_cell(ws, r, 1, label, bold=(key == "neutral"))
        style_data_cell(ws, r, 2, pb_formula, number_format=MULTIPLE_FMT, bold=(key == "neutral"))
        style_data_cell(ws, r, 3, f"={target_bvps_ref}", number_format=PX_FMT, bold=(key == "neutral"))
        style_data_cell(
            ws, r, 4,
            f'=IF(AND(ISNUMBER(B{r}),ISNUMBER(C{r}),ISNUMBER({factor_ref}),C{r}>0,{factor_ref}>0),B{r}*C{r}*{factor_ref},"-")',
            number_format=PX_FMT,
            bold=(key == "neutral"),
        )
        style_data_cell(
            ws, r, 5,
            f'=IF(AND(ISNUMBER(D{r}),ISNUMBER({price_ref}),{price_ref}>0),D{r}/{price_ref}-1,"-")',
            number_format=SIGNED_PCT_FMT,
            bold=(key == "neutral"),
        )
        write_note(ws, r, 6, note)
        ws.row_dimensions[r].height = BODY_ROW_HEIGHT
        if key == "neutral":
            style_result_row(ws, r, 1, 6)
        r += 1

    notes = ["普通股账面价值扣除权益端优先股和永续债，不扣除资产端其他权益工具投资。",
             "预测以最近完整财年为基期，中期累计值用于校验全年假设。"]
    for text in notes + list(results.get("missing_items") or []):
        ws.merge_cells(start_row=r, start_column=1, end_row=r, end_column=6)
        write_note(ws, r, 1, text, wrap=True)
        ws.row_dimensions[r].height = 36
        r += 1

    set_column_widths(ws, {1: 24, 2: 20, 3: 14, 4: 14, 5: 14, 6: 36})
    finish_sheet(ws)
    return {
        "peer_base_start": peer_base_start,
        "peer_base_end": peer_base_end,
        "mult_start": mult_start,
        "mult_end": mult_end,
        "stat_rows": stat_rows,
        "model_pb_row": r_model_pb,
        "scenario_rows": scenario_rows,
    }


# ---------------------------------------------------------------------------
# Sheet 1: 总结（A:E 与 G:K 双栏，F 留空）
# ---------------------------------------------------------------------------

def _build_summary_sheet(
    wb: Workbook,
    inputs: dict[str, Any],
    research: dict[str, Any],
    results: dict[str, Any],
    hist_anchors: dict[str, Any],
    eq_anchors: dict[str, Any],
    rel_anchors: dict[str, Any],
    notes: dict[str, Any] | None = None,
) -> None:
    ws = wb["总结"]
    sec = inputs["security"]
    company = sec["company"]
    target_fy = int(results["target_fiscal_year"])
    fcst_years = eq_anchors["fcst_years"]
    fcst_labels = [f"{y}E" for y in fcst_years]

    write_page_title(ws, f"{company}（{sec['canonical_code']}）", 11)

    subsector = SUBSECTOR_LABELS.get(sec.get("subsector", ""), sec.get("subsector", ""))
    industry_labels = (sec.get("sw_industry") or "").split(" / ") + [subsector]
    industry = " / ".join(dict.fromkeys(label for label in industry_labels if label)) or "-"
    profile = (
        ("估值方法", "P/B"),
        ("目标财年", f"{target_fy}E"),
        ("财务单位", _reporting_unit(inputs)),
        ("申万行业 / 子类", industry),
    )
    legend = (
        ("蓝字", INPUT_BLUE, "手动输入"),
        ("黑字", FORMULA_BLACK, "本表公式"),
        ("深蓝字", CROSS_GREEN, "跨表引用"),
        ("红字", EXTERNAL_RED, "负数"),
    )
    for r, ((label, value), (role, color, description)) in enumerate(zip(profile, legend), 2):
        style_label_cell(ws, r, 1, label)
        ws.merge_cells(start_row=r, start_column=2, end_row=r, end_column=5)
        style_data_cell(ws, r, 2, value, is_summary=True)
        ws.cell(r, 7, role).font = font_of(color=color, bold=True)
        write_note(ws, r, 8, description)
        ws.row_dimensions[r].height = BODY_ROW_HEIGHT
    write_spacer(ws, 6)

    # 双栏顶部：A:E 估值概览，G:K 当前行情，F 留空
    row = 7
    write_section_row(ws, row, ["估值概览"], 5, start_col=1)
    write_section_row(ws, row, ["当前行情"], 11, start_col=7)
    row += 1

    m_rows = hist_anchors["market_rows"]
    i_rows = hist_anchors["interim_rows"]
    s_rows = rel_anchors["scenario_rows"]
    eq_rows = eq_anchors["rows"]

    price_ref = f"历史财务数据!G{m_rows['当前股价（元）']}"
    if (inputs.get("latest_interim") or {}).get("common_bvps") is not None:
        actual_bvps_ref = f"历史财务数据!B{i_rows['季末普通股BVPS（元/股）']}"
    else:
        actual_bvps_ref = f"历史财务数据!I{hist_anchors['right_rows']['有效普通股BVPS（元/股）']}"

    bear_tp = f"相对估值预测!D{s_rows['bear']}"
    neut_tp = f"相对估值预测!D{s_rows['neutral']}"
    bull_tp = f"相对估值预测!D{s_rows['bull']}"
    neut_pb = f"相对估值预测!B{s_rows['neutral']}"
    neut_up = f"相对估值预测!E{s_rows['neutral']}"
    target_bvps_ref = f"相对估值预测!C{s_rows['neutral']}"

    status_map = {
        "forward_valued": "前瞻估值完成",
        "actual_only": "仅当期账面P/B（前瞻缺项）",
        "insufficient_data": "数据缺项",
    }

    overview = [
        ("当期普通股P/B", f'=IF(AND(ISNUMBER({price_ref}),ISNUMBER({actual_bvps_ref}),ISNUMBER({_trading_factor_ref(hist_anchors)}),{actual_bvps_ref}>0,{_trading_factor_ref(hist_anchors)}>0),{price_ref}/({actual_bvps_ref}*{_trading_factor_ref(hist_anchors)}),"-")', MULTIPLE_FMT, False),
        ("中性目标价（元）", f"={neut_tp}", PX_FMT, True),
        ("较现价空间（仅价格差）", f"={neut_up}", SIGNED_PCT_FMT, True),
        ("中性目标P/B", f"={neut_pb}", MULTIPLE_FMT, False),
        (f"{target_fy}E BVPS（元/股）", f"={target_bvps_ref}", PX_FMT, False),
        ("目标价区间（元）", f'=IF(AND(ISNUMBER({bear_tp}),ISNUMBER({bull_tp})),TEXT({bear_tp},"0.00")&" - "&TEXT({bull_tp},"0.00"),"-")', None, False),
    ]

    market_pairs = [
        ("当前股价（元）", f"={price_ref}", PX_FMT, False),
        ("总市值（亿元）", f"=历史财务数据!G{m_rows['总市值（亿元）']}", AMT_FMT, False),
        ("最新已披露期", results["actual"].get("period") or "-", None, False),
        ("交易币种", f"=历史财务数据!G{m_rows['交易币种']}", None, False),
        ("行情参考P/B", f"=历史财务数据!G{m_rows['行情参考P/B']}", MULTIPLE_FMT, False),
    ]

    for origin, pairs in ((1, overview), (7, market_pairs)):
        for idx, (lbl, val, fmt, large) in enumerate(pairs):
            cur = row + idx // 2
            label_col, value_col = (origin, origin + 1) if idx % 2 == 0 else (origin + 2, origin + 4)
            if idx % 2:
                ws.merge_cells(start_row=cur, start_column=label_col, end_row=cur, end_column=label_col + 1)
            style_label_cell(ws, cur, label_col, lbl, bold=large, fill_color=PALE if large else NEAR)
            style_data_cell(ws, cur, value_col, val, number_format=fmt, is_summary=True, align="right",
                            bold=large, fill_color=PALE if large else None, size=RESULT_LARGE_SIZE if large else None)
            ws.row_dimensions[cur].height = max(ws.row_dimensions[cur].height or 20, 22 if large else 20)

    row += (max(len(overview), len(market_pairs)) + 1) // 2
    for start, label, value in (
        (1, "估值状态", status_map.get(results["valuation_status"], results["valuation_status"])),
        (7, "报价时点", f"=历史财务数据!G{m_rows['报价时点']}"),
    ):
        style_label_cell(ws, row, start, label)
        ws.merge_cells(start_row=row, start_column=start + 1, end_row=row, end_column=start + 4)
        style_data_cell(ws, row, start + 1, value, is_summary=True)
    ws.row_dimensions[row].height = 20
    row += 1
    write_spacer(ws, row)
    row += 1

    # 中部双栏：左 财务预测（A:E），右 关键估值假设（G:K）
    periods = [hist_anchors["hist_periods"][-1], *fcst_labels]
    write_section_row(ws, row, ["财务预测", *periods], 5, start_col=1)
    write_section_row(ws, row, ["关键权益假设", *periods], 11, start_col=7)
    row += 1

    left_fcst = [
        ("归母普通股净利润（亿元）", eq_rows["模型全年普通股净利润（亿元）"], AMT_FMT, True),
        ("期末普通股权益（亿元）", eq_rows["期末普通股权益（亿元）"], AMT_FMT, True),
        ("普通股BVPS（元/股）", eq_rows["普通股BVPS（元/股）"], PX_FMT, True),
        ("普通股ROE", eq_rows["普通股ROE"], PCT_FMT, False),
    ]
    right_fcst = [
        ("全年普通股现金股利", eq_rows["减：全年普通股现金股利（亿元）"], AMT_FMT, False),
        ("普通股OCI", eq_rows["加：归属于普通股的OCI（亿元）"], AMT_FMT, False),
        ("其他权益变动", eq_rows["加：增发/回购及其他权益变动（亿元）"], AMT_FMT, False),
        ("期末普通股股数（百万股）", eq_rows["期末普通股股数（百万股）"], AMT_FMT, False),
    ]

    for idx in range(len(left_fcst)):
        cur = row + idx
        ws.row_dimensions[cur].height = BODY_ROW_HEIGHT
        l_lbl, l_r, l_fmt, l_bold = left_fcst[idx]
        style_label_cell(ws, cur, 1, l_lbl, bold=l_bold)
        r_lbl, r_r, r_fmt, r_bold = right_fcst[idx]
        style_label_cell(ws, cur, 7, r_lbl, bold=r_bold)
        for j, eq_cl in enumerate("DEFG"):
            style_data_cell(ws, cur, 2 + j, f"=权益预测!{eq_cl}{l_r}", number_format=l_fmt, bold=l_bold)
            style_data_cell(ws, cur, 8 + j, f"=权益预测!{eq_cl}{r_r}", number_format=r_fmt, bold=r_bold)
        if "BVPS" in l_lbl or "普通股净利润" in l_lbl:
            style_result_row(ws, cur, 1, 5)

    row += len(left_fcst)
    write_spacer(ws, row)
    row += 1

    write_cover_points(ws, row, notes or {})

    set_column_widths(ws, dict(enumerate((28, 12, 12, 12, 12, 3, 20, 10, 10, 10, 10), 1)))
    finish_sheet(ws)


def build_pb_workbook(
    run_dir: Path,
    *,
    inputs: dict[str, Any] | None = None,
    research: dict[str, Any] | None = None,
    forecast: dict[str, Any] | None = None,
    results: dict[str, Any] | None = None,
) -> Path:
    """构建 金融企业六页 Excel 工作簿并原子落盘。"""
    inputs = inputs or load_inputs(run_dir)
    research = research or load_json(run_dir / "pb_research.json")
    forecast = forecast or load_json(run_dir / "pb_forecast.json")
    results = results or load_json(run_dir / "pb_results.json")
    notes = load_json(run_dir / "summary_notes.json") if (run_dir / "summary_notes.json").is_file() else {}

    wb = Workbook()
    ws0 = wb.active
    ws0.title = PB_SHEET_ORDER[0]
    for name in PB_SHEET_ORDER[1:]:
        wb.create_sheet(title=name)

    names = source_names(research)
    op = forecast["operating"]
    operating = _build_operating_sheets(wb, inputs, {
        **op, "lines": [display_line(line, names) for line in op["lines"]],
    })
    hist_anchors = _build_historical_sheet(wb, inputs)
    eq_anchors = _build_equity_forecast_sheet(wb, inputs, forecast, hist_anchors, operating)
    rel_anchors = _build_relative_sheet(wb, inputs, forecast, results, hist_anchors, eq_anchors)
    _build_summary_sheet(wb, inputs, research, results, hist_anchors, eq_anchors, rel_anchors, notes)

    for sheet in wb:
        for row in sheet.iter_rows():
            for cell in row:
                if cell.data_type == "s" and cell.value:
                    value = readable(cell.value, names)
                    if value != cell.value:
                        cell.value = value
    out_path = workbook_path(run_dir, inputs["security"]["company"], inputs["security"]["ticker"])
    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = out_path.with_suffix(".tmp.xlsx")
    wb.save(tmp_path)
    tmp_path.replace(out_path)
    return out_path
