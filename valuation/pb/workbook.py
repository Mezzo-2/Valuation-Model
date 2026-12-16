"""P/B 独立四页 Excel 工作簿编表与验表。

页签顺序（沿用项目原阅读顺序）：
1. 总结（A:E 与 G:K 双栏，F 留空）
2. 权益预测（A 科目，B:D 完整实际年，E:G 预测年，H 备注）
3. 相对估值预测（A:F 同业表、分位数与三档情景）
4. 历史财务数据（A:D 与 F:I 双栏，E 留空）

不导入 valuation.workbook，仅使用 valuation.shared.excel_style 与 openpyxl。
"""

from __future__ import annotations

import math
import re
from pathlib import Path
from typing import Any
from xml.etree.ElementTree import ParseError
from zipfile import BadZipFile

from openpyxl import Workbook, load_workbook
from openpyxl.styles import Alignment
from openpyxl.utils import column_index_from_string, get_column_letter
from openpyxl.utils.exceptions import InvalidFileException
from openpyxl.worksheet.worksheet import Worksheet

from valuation.pb.calculate import percentile_inc
from valuation.pb.schema import SUBSECTOR_LABELS, extract_tagged, is_finite_number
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
    PAGE,
    PALE,
    PCT_FMT,
    PX_FMT,
    RESULT_LARGE_SIZE,
    SECTION,
    SIGNED_PCT_FMT,
    finish_sheet,
    font_of,
    set_column_widths,
    style_data_cell,
    style_label_cell,
    style_result_row,
    write_block_header,
    write_note,
    write_page_title,
    write_section_row,
    write_spacer,
)
from valuation.shared.io import load_json, workbook_path

PB_SHEET_ORDER = ["总结", "权益预测", "相对估值预测", "历史财务数据"]
_DANGER_RE = re.compile(r"#DIV/0!|#REF!|#VALUE!|#NAME\?|#N/A", re.I)

DISCLAIMER = (
    "免责声明：本 P/B 估值模型基于公开披露财务数据、同批行情快照及研究阶段已核对事件构建，"
    "仅作量化研究与内部参考，不构成任何投资建议。蓝色字体单元格为可编辑假设，修改后工作簿内公式将联动重算。"
)


class PbWorkbookError(ValueError):
    """P/B 工作簿读取或结构校验异常。"""


def _val_or_dash(val: Any) -> Any:
    if val is None:
        return "-"
    if isinstance(val, (int, float)) and not isinstance(val, bool):
        return float(val) if math.isfinite(val) else "-"
    return val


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
    row_start = write_block_header(ws, 2, 1, ["利润表（亿元）", *hist_periods])
    write_block_header(ws, 2, 6, ["资产负债表（亿元）", *hist_periods])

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

    market_items = [
        ("当前股价（元）", _val_or_dash(market.get("price")), PX_FMT, market.get("currency", "CNY"), "同批行情报价"),
        ("报价时点", market.get("quote_time") or inputs.get("valuation_date", ""), None, "估值基准", ""),
        ("估值基准日", inputs.get("valuation_date", ""), DATE_FMT, "截断日期", "晚于该日公告不入模"),
        ("交易币种", market.get("currency", "CNY"), None, "A股", ""),
        ("当前总股本（百万股）", _val_or_dash(market.get("total_shares_m")), AMT_FMT, "行情日股本", "不回填历史期末股数"),
        ("总市值（亿元）", _val_or_dash(market.get("mcap_yi")), AMT_FMT, "亿元", ""),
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
# Sheet 2: 权益预测（A 科目，B:D 完整实际年，E:G 预测年，H 备注）
# ---------------------------------------------------------------------------

def _build_equity_forecast_sheet(
    wb: Workbook,
    inputs: dict[str, Any],
    forecast: dict[str, Any],
    hist_anchors: dict[str, Any],
) -> dict[str, Any]:
    ws = wb["权益预测"]
    company = inputs["security"]["company"]
    hist_periods = hist_anchors["hist_periods"]
    fcst_years = [int(y) for y in forecast["forecast_years"][:3]]
    fcst_labels = [f"{y}E" for y in fcst_years]
    starting = forecast.get("starting_point") or {}

    write_page_title(ws, f"{company}-权益预测", 8)

    # 上方小区：起算期快照（跨表引用 历史财务数据）
    write_section_row(ws, 2, ["起算基准（普通股口径）", "数值", "口径", "备注"], 8, start_col=1)
    ws.merge_cells("D2:H2")
    start_use_interim = not bool(starting.get("is_full_year", False))
    interim_rows = hist_anchors["interim_rows"]

    r = 3
    start_anchors: dict[str, int] = {}
    if start_use_interim:
        start_eq_ref = f"=历史财务数据!B{interim_rows['季末普通股权益（亿元）']}"
        start_ytd_ref = f"=历史财务数据!B{interim_rows['年内累计普通股净利润（亿元）']}"
        start_period_ref = f"=历史财务数据!B{interim_rows['最新报告期']}"
    else:
        last_h_col = 9  # I 列为最近一个完整年
        start_eq_ref = f"=历史财务数据!{_col_letter(last_h_col)}{hist_anchors['right_rows']['归母普通股权益']}"
        start_ytd_ref = 0.0
        start_period_ref = starting.get("period_label", "-")

    for lbl, val, fmt, tag, note in (
        ("起算报告期", start_period_ref, None, "实际披露", starting.get("report_date", "")),
        ("起算普通股权益（亿元）", start_eq_ref, AMT_FMT, "跨表引用", "作为首年普通股权益滚动起点"),
        ("起算年内累计普通股利润（亿元）", start_ytd_ref, AMT_FMT, "跨表引用" if start_use_interim else "年度起点为0", "避免全年预测与已入账利润重复计算"),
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
        note="首年取最新季末普通股权益，次年起承接上年末期末权益",
    )

    # 2. 机构一致预期归母净利润
    r_cons = _add_row(
        "机构一致预期归母净利润（亿元）",
        hist_builder=lambda i, c: f"=历史财务数据!{_col_letter(2 + i)}{hr_l['归母净利润']}",
        fcst_builder=lambda j, fy, c: _val_or_dash(extract_tagged(_spec(fy).get("consensus_net_profit_yi"))),
        fmt=AMT_FMT,
        is_input_fcst=True,
        note="截至估值日机构预测中位数（仅作可核对基准）",
    )

    # 3. 非普通股分派及口径调整
    r_non_comm = _add_row(
        "非普通股分派及口径调整（亿元）",
        hist_builder=lambda i, c: f"=-历史财务数据!{_col_letter(2 + i)}{hr_l['减：非普通股权益分派']}" if False else "-",
        fcst_builder=lambda j, fy, c: _val_or_dash(extract_tagged(_spec(fy).get("non_common_profit_adjustment_yi"))),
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
            f'=IF(COUNT({cl}{r_cons},{cl}{r_non_comm},{cl}{r_evt_adj})=3,'
            f'{cl}{r_cons}+{cl}{r_non_comm}+{cl}{r_evt_adj},"-")'
        )

    r_model_prof = _add_row(
        "模型全年普通股净利润（亿元）",
        hist_builder=lambda i, c: f"=历史财务数据!{_col_letter(2 + i)}{hr_l['归母普通股净利润']}",
        fcst_builder=_model_profit_formula,
        fmt=AMT_FMT,
        bold=True,
        note="一致预期 + 非普通股口径调整 + 已核实事件增量",
    )

    # 6. 起算期已入账普通股利润
    is_intra_y1 = (int(starting.get("fiscal_year") or fcst_years[0]) == fcst_years[0] and not bool(starting.get("is_full_year", False)))
    r_ytd = _add_row(
        "减：起算期已入账普通股利润（亿元）",
        hist_builder=lambda i, c: "-",
        fcst_builder=lambda j, fy, c: (
            f"=B{start_anchors['起算年内累计普通股利润（亿元）']}" if (j == 0 and is_intra_y1) else 0.0
        ),
        fmt=AMT_FMT,
        note="首年季末起算扣除年内已入账利润，完整预测年为0",
    )

    # 7. 区间新增普通股利润
    r_rem_prof = _add_row(
        "区间新增普通股利润（亿元）",
        hist_builder=lambda i, c: "-",
        fcst_builder=lambda j, fy, c: (
            f'=IF(COUNT({_col_letter(c)}{r_model_prof},{_col_letter(c)}{r_ytd})=2,'
            f'{_col_letter(c)}{r_model_prof}-{_col_letter(c)}{r_ytd},"-")'
        ),
        fmt=AMT_FMT,
        bold=True,
        note="全年普通股净利润 - 起算期已入账利润",
    )

    # 8. 区间普通股现金股利
    r_div = _add_row(
        "减：区间普通股现金股利（亿元）",
        hist_builder=lambda i, c: "-",
        fcst_builder=lambda j, fy, c: _val_or_dash(extract_tagged(_spec(fy).get("common_dividends_yi"))),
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
            f'=IF(COUNT({cl}{r_begin_eq},{cl}{r_rem_prof},{cl}{r_div},{cl}{r_oci},{cl}{r_other_eq})=5,'
            f'{cl}{r_begin_eq}+{cl}{r_rem_prof}-{cl}{r_div}+{cl}{r_oci}+{cl}{r_other_eq},"-")'
        )

    r_end_eq = _add_row(
        "期末普通股权益（亿元）",
        hist_builder=lambda i, c: f"=历史财务数据!{_col_letter(7 + i)}{hr_r['归母普通股权益']}",
        fcst_builder=_end_eq_formula,
        fmt=AMT_FMT,
        bold=True,
        highlight=True,
        note="起点权益 + 区间利润 - 现金股利 + OCI + 其他权益变动",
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
        cl = _col_letter(col)
        beg_ref = f"D{r_end_eq}" if (j == 0 and is_intra_y1) else f"{cl}{r_begin_eq}"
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
        "target_col": 5,  # E 列对应首个预测财年（目标财年）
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
            f'=IF(AND(ISNUMBER(B{r}),ISNUMBER(C{r}),C{r}>0),B{r}*C{r},"-")',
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
        ("财务单位", "亿元人民币"),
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
        actual_bvps_ref = f"历史财务数据!I{hist_anchors['right_rows']['披露普通股BVPS（元/股）']}"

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
        ("当期普通股P/B", f'=IF(AND(ISNUMBER({price_ref}),ISNUMBER({actual_bvps_ref}),{actual_bvps_ref}>0),{price_ref}/{actual_bvps_ref},"-")', MULTIPLE_FMT, False),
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
        ("区间普通股现金股利", eq_rows["减：区间普通股现金股利（亿元）"], AMT_FMT, False),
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

    # 底部：估值依据（左 A:E）与 未来展望/事件核对（右 G:K）+ 主要风险与缺项（A:K）
    write_section_row(ws, row, ["估值依据与口径说明"], 5, start_col=1)
    write_section_row(ws, row, ["近期已核对事件与展望"], 11, start_col=7)
    row += 1

    basis_notes = [
        f"1. 口径：普通股账面价值（扣除权益端优先股/永续债，不含资产端其他权益工具投资）。",
        f"2. 倍数：{results['peers'].get('multiple_basis') or '核心同业池不足3家，暂仅保留当期P/B'}。",
        f"3. 预测起点：最新披露期 {results['actual'].get('period') or '-'}，目标财年 {target_fy}E。",
    ]
    event_notes = [
        f"{idx}. [{e.get('event_date') or '-'}] {e.get('title') or ''}（{e.get('status') or ''}）"
        for idx, e in enumerate((research.get("events") or [])[:3], 1)
    ] or ["1. 估值日前近12个月未检出需在一致预期外重复调整的重大权益变动事件。"]

    for idx in range(max(len(basis_notes), len(event_notes))):
        cur = row + idx
        ws.row_dimensions[cur].height = 24
        ws.merge_cells(start_row=cur, start_column=1, end_row=cur, end_column=5)
        write_note(ws, cur, 1, basis_notes[idx] if idx < len(basis_notes) else "", wrap=True)
        ws.merge_cells(start_row=cur, start_column=7, end_row=cur, end_column=11)
        write_note(ws, cur, 7, event_notes[idx] if idx < len(event_notes) else "", wrap=True)

    row += max(len(basis_notes), len(event_notes))
    write_spacer(ws, row)
    row += 1

    write_section_row(ws, row, ["主要风险与数据缺项"], 11, start_col=1)
    row += 1
    risks: list[str] = []
    if results.get("missing_items"):
        risks.append("缺项提示：" + "；".join(results["missing_items"]))
    risks.append("利率波动、信用成本超预期、金融资产公允价值变动（OCI）及资本补充政策变化均会影响普通股ROE与账面价值。")
    for text in risks:
        ws.merge_cells(start_row=row, start_column=1, end_row=row, end_column=11)
        write_note(ws, row, 1, text, wrap=True)
        ws.row_dimensions[row].height = 22
        row += 1

    ws.merge_cells(start_row=row, start_column=1, end_row=row, end_column=11)
    write_note(ws, row, 1, DISCLAIMER, wrap=True)
    ws.row_dimensions[row].height = 28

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
    """构建 P/B 四页 Excel 工作簿并原子落盘。"""
    inputs = inputs or load_json(run_dir / "pb_inputs.json")
    research = research or load_json(run_dir / "pb_research.json")
    forecast = forecast or load_json(run_dir / "pb_forecast.json")
    results = results or load_json(run_dir / "pb_results.json")

    wb = Workbook()
    ws0 = wb.active
    ws0.title = PB_SHEET_ORDER[0]
    for name in PB_SHEET_ORDER[1:]:
        wb.create_sheet(title=name)

    hist_anchors = _build_historical_sheet(wb, inputs)
    eq_anchors = _build_equity_forecast_sheet(wb, inputs, forecast, hist_anchors)
    rel_anchors = _build_relative_sheet(wb, inputs, forecast, results, hist_anchors, eq_anchors)
    _build_summary_sheet(wb, inputs, research, results, hist_anchors, eq_anchors, rel_anchors)

    out_path = workbook_path(run_dir, inputs["security"]["company"], inputs["security"]["ticker"])
    tmp_path = out_path.with_suffix(".tmp.xlsx")
    wb.save(tmp_path)
    tmp_path.replace(out_path)
    return out_path


# ---------------------------------------------------------------------------
# 独立 Excel 公式重算器与验表（certify_pb_workbook）
# ---------------------------------------------------------------------------

class _ExcelEvaluator:
    """轻量化、确定性的 Excel 公式求值器，用于无 LibreOffice 环境下对工作簿公式做真实重算对账。"""

    def __init__(self, wb: Workbook) -> None:
        self.wb = wb
        self._cache: dict[tuple[str, str], Any] = {}
        self._visiting: set[tuple[str, str]] = set()

    def eval_cell(self, sheet_name: str, coord: str) -> Any:
        key = (sheet_name, coord.upper().replace("$", ""))
        if key in self._cache:
            return self._cache[key]
        if key in self._visiting:
            raise ValueError(f"循环引用: {sheet_name}!{coord}")
        self._visiting.add(key)
        try:
            raw = self.wb[sheet_name][key[1]].value
            if isinstance(raw, str) and raw.startswith("="):
                val = self._eval_expr(sheet_name, raw[1:].strip())
            else:
                val = raw
            self._cache[key] = val
            return val
        finally:
            self._visiting.discard(key)

    def _expand_range(self, sheet_name: str, ref_text: str) -> list[Any]:
        ref_text = ref_text.strip()
        if ref_text.startswith("(") and ref_text.endswith(")"):
            items: list[Any] = []
            for part in self._split_args(ref_text[1:-1]):
                items.extend(self._expand_range(sheet_name, part))
            return items
        if "!" in ref_text:
            sh, rest = ref_text.split("!", 1)
            sh = sh.strip("'")
        else:
            sh, rest = sheet_name, ref_text
        if ":" in rest:
            a, b = rest.split(":", 1)
            m1 = re.fullmatch(r"\$?([A-Z]+)\$?(\d+)", a.strip().upper())
            m2 = re.fullmatch(r"\$?([A-Z]+)\$?(\d+)", b.strip().upper())
            if not (m1 and m2):
                return []
            c1, r1 = column_index_from_string(m1.group(1)), int(m1.group(2))
            c2, r2 = column_index_from_string(m2.group(1)), int(m2.group(2))
            out: list[Any] = []
            for r in range(min(r1, r2), max(r1, r2) + 1):
                for c in range(min(c1, c2), max(c1, c2) + 1):
                    out.append(self.eval_cell(sh, f"{get_column_letter(c)}{r}"))
            return out
        return [self.eval_cell(sh, rest.strip())]

    @staticmethod
    def _split_args(text: str) -> list[str]:
        parts: list[str] = []
        buf: list[str] = []
        depth = 0
        in_str = False
        for ch in text:
            if ch == '"':
                in_str = not in_str
                buf.append(ch)
            elif not in_str and ch == "(":
                depth += 1
                buf.append(ch)
            elif not in_str and ch == ")":
                depth -= 1
                buf.append(ch)
            elif not in_str and ch == "," and depth == 0:
                parts.append("".join(buf).strip())
                buf = []
            else:
                buf.append(ch)
        if buf:
            parts.append("".join(buf).strip())
        return parts

    def _eval_expr(self, sheet_name: str, expr: str) -> Any:
        expr = expr.strip()
        if not expr:
            return None
        # 字符串拼接 &（顶层）
        amp_parts = self._split_top_level(expr, "&")
        if len(amp_parts) > 1:
            return "".join(str(self._eval_expr(sheet_name, p)) for p in amp_parts)

        # 字符串字面量
        if expr.startswith('"') and expr.endswith('"') and expr.count('"') == 2:
            return expr[1:-1]

        # 顶层函数调用
        fn_match = re.fullmatch(r"([A-Z0-9_.]+)\((.*)\)", expr, re.DOTALL | re.I)
        if fn_match and self._parens_wrap_whole(expr, fn_match.start(2) - 1):
            fname = fn_match.group(1).upper()
            args = self._split_args(fn_match.group(2))
            return self._eval_func(sheet_name, fname, args)

        # 顶层比较运算 (>=, <=, >, <, =)
        for op in (">=", "<=", "=", ">", "<"):
            sides = self._split_top_level(expr, op)
            if len(sides) == 2:
                lv = self._eval_expr(sheet_name, sides[0])
                rv = self._eval_expr(sheet_name, sides[1])
                if not (is_finite_number(lv) and is_finite_number(rv)):
                    return lv == rv if op == "=" else False
                if op == ">=":
                    return float(lv) >= float(rv)
                if op == "<=":
                    return float(lv) <= float(rv)
                if op == ">":
                    return float(lv) > float(rv)
                if op == "<":
                    return float(lv) < float(rv)
                return float(lv) == float(rv)

        # 单个单元格引用（含跨表）
        cell_m = re.fullmatch(r"(?:(?:'([^']+)'|([^!]+))!)?(\$?[A-Z]{1,3}\$?\d+)", expr)
        if cell_m:
            sh = cell_m.group(1) or cell_m.group(2) or sheet_name
            return self.eval_cell(sh, cell_m.group(3))

        # 纯数值
        try:
            return float(expr)
        except ValueError:
            pass

        # 算术表达式：将单元格引用替换为数值后安全求值
        def _repl(match: re.Match[str]) -> str:
            sh = match.group(1) or match.group(2) or sheet_name
            val = self.eval_cell(sh, match.group(3))
            if not is_finite_number(val):
                raise ValueError(f"非数值参与算术: {match.group(0)}={val!r}")
            return repr(float(val))

        substituted = re.sub(
            r"(?:(?:'([^']+)'|([A-Za-z0-9_\u4e00-\u9fff]+))!)?(\$?[A-Z]{1,3}\$?\d+)",
            _repl,
            expr,
        )
        if not re.fullmatch(r"[0-9eE.+\-*/()\s]+", substituted):
            raise ValueError(f"不支持的公式表达式: {expr}")
        return float(eval(substituted, {"__builtins__": {}}, {}))

    @staticmethod
    def _parens_wrap_whole(expr: str, open_idx: int) -> bool:
        depth = 0
        in_str = False
        for i in range(open_idx, len(expr)):
            ch = expr[i]
            if ch == '"':
                in_str = not in_str
            elif not in_str:
                if ch == "(":
                    depth += 1
                elif ch == ")":
                    depth -= 1
                    if depth == 0:
                        return i == len(expr) - 1
        return False

    @staticmethod
    def _split_top_level(expr: str, sep: str) -> list[str]:
        parts: list[str] = []
        buf: list[str] = []
        depth = 0
        in_str = False
        i = 0
        n = len(expr)
        slen = len(sep)
        while i < n:
            ch = expr[i]
            if ch == '"':
                in_str = not in_str
                buf.append(ch)
                i += 1
            elif not in_str and ch == "(":
                depth += 1
                buf.append(ch)
                i += 1
            elif not in_str and ch == ")":
                depth -= 1
                buf.append(ch)
                i += 1
            elif not in_str and depth == 0 and expr[i:i + slen] == sep:
                # 防止把 >= 或 <= 中的 = 拆开
                if sep == "=" and ((i > 0 and expr[i - 1] in "<>!") or (i + 1 < n and expr[i + 1] == "=")):
                    buf.append(ch)
                    i += 1
                    continue
                if sep in (">", "<") and i + 1 < n and expr[i + 1] == "=":
                    buf.append(ch)
                    i += 1
                    continue
                parts.append("".join(buf).strip())
                buf = []
                i += slen
            else:
                buf.append(ch)
                i += 1
        parts.append("".join(buf).strip())
        return parts

    def _eval_func(self, sheet_name: str, fname: str, args: list[str]) -> Any:
        if fname == "IF":
            cond = bool(self._eval_expr(sheet_name, args[0]))
            return self._eval_expr(sheet_name, args[1] if cond else args[2])
        if fname == "AND":
            return all(bool(self._eval_expr(sheet_name, a)) for a in args)
        if fname == "ISNUMBER":
            return is_finite_number(self._eval_expr(sheet_name, args[0]))
        if fname == "COUNT":
            cnt = 0
            for a in args:
                for v in self._expand_range(sheet_name, a):
                    if is_finite_number(v):
                        cnt += 1
            return cnt
        if fname == "MEDIAN":
            nums = [float(v) for a in args for v in self._expand_range(sheet_name, a) if is_finite_number(v)]
            return percentile_inc(nums, 0.5)
        if fname == "PERCENTILE.INC":
            nums = [float(v) for v in self._expand_range(sheet_name, args[0]) if is_finite_number(v)]
            p = float(self._eval_expr(sheet_name, args[1]))
            return percentile_inc(nums, p)
        if fname == "TEXT":
            val = self._eval_expr(sheet_name, args[0])
            if is_finite_number(val):
                return f"{float(val):.2f}"
            return str(val)
        raise ValueError(f"未实现的公式函数: {fname}")


def _find_row(ws: Worksheet, label: str, col: int = 1) -> int | None:
    for r in range(1, ws.max_row + 1):
        if str(ws.cell(row=r, column=col).value or "").strip() == label:
            return r
    return None


def _rgb(color: Any) -> str:
    if color is None:
        return ""
    rgb = getattr(color, "rgb", None)
    return rgb[-6:].upper() if isinstance(rgb, str) else ""


def certify_pb_workbook(run_dir: Path, workbook_file: Path) -> dict[str, Any]:
    """P/B 独立验表：结构、公式、视觉样式及公式重算与 Python 独立对账。"""
    try:
        wb = load_workbook(workbook_file, data_only=False)
    except (FileNotFoundError, BadZipFile, InvalidFileException, KeyError, ParseError, ValueError) as exc:
        raise PbWorkbookError(f"无法读取 P/B 工作簿 {workbook_file.name}: {exc}") from exc

    inputs = load_json(run_dir / "pb_inputs.json")
    results = load_json(run_dir / "pb_results.json")

    calc_fails: list[str] = []
    format_fails: list[str] = []
    data_warnings: list[str] = list(results.get("missing_items") or [])
    recalc_checks: dict[str, Any] = {}

    # 1. 页签顺序与完整性
    if wb.sheetnames != PB_SHEET_ORDER:
        format_fails.append(f"工作表顺序 {wb.sheetnames} != {PB_SHEET_ORDER}")
    missing_sheets = [s for s in PB_SHEET_ORDER if s not in wb.sheetnames]
    if missing_sheets:
        raise PbWorkbookError(f"缺少工作表: {', '.join(missing_sheets)}")

    # 2. 扫描公式错误与样式
    for name in PB_SHEET_ORDER:
        ws = wb[name]
        if ws.views.sheetView[0].showGridLines is not False:
            format_fails.append(f"{name}: 未隐藏网格线")
        if ws.freeze_panes is not None:
            format_fails.append(f"{name}: 不应设置冻结窗格")
        if _rgb(ws["A1"].fill.fgColor) != PAGE:
            format_fails.append(f"{name}!A1 页头底色非 #{PAGE}")
        section_row = (_find_row(ws, "估值概览") or 2) if name == "总结" else 2
        if _rgb(ws.cell(section_row, 1).fill.fgColor) != SECTION:
            format_fails.append(f"{name}!A{section_row} 一级分区底色非 #{SECTION}")

        for row in ws.iter_rows():
            for cell in row:
                if isinstance(cell.value, str) and _DANGER_RE.search(cell.value):
                    calc_fails.append(f"{name}!{cell.coordinate} 含错误公式或值: {cell.value}")

    # 3. 独立重算工作簿公式并与 pb_results.json 对账
    evaluator = _ExcelEvaluator(wb)

    def _check_close(tag: str, sheet: str, coord: str, expected: float | None, tol: float = 1e-3) -> None:
        try:
            actual = evaluator.eval_cell(sheet, coord)
        except Exception as exc:
            calc_fails.append(f"{tag} ({sheet}!{coord}) 公式重算异常: {exc}")
            return
        recalc_checks[tag] = {"cell": f"{sheet}!{coord}", "excel_eval": actual, "python": expected}
        if expected is None:
            if actual not in ("-", None):
                calc_fails.append(f"{tag} ({sheet}!{coord}) 缺项应显示 '-'，实际求值 {actual!r}")
            return
        if not is_finite_number(actual):
            calc_fails.append(f"{tag} ({sheet}!{coord}) 期望 {expected:.4f}，实际求值 {actual!r}")
            return
        if abs(float(actual) - float(expected)) > tol:
            calc_fails.append(
                f"{tag} ({sheet}!{coord}) 重算不一致: Excel={float(actual):.4f} vs Python={float(expected):.4f}"
            )

    ws_sum = wb["总结"]
    ws_eq = wb["权益预测"]
    ws_rel = wb["相对估值预测"]
    overview_target_row = _find_row(ws_sum, "中性目标价（元）", col=3)

    # 总结页当期 P/B
    r_actual_pb = _find_row(ws_sum, "当期普通股P/B")
    if r_actual_pb is None:
        calc_fails.append("总结页缺少「当期普通股P/B」")
    else:
        actual_col = "B" if overview_target_row is not None else "C"
        _check_close("当期普通股P/B", "总结", f"{actual_col}{r_actual_pb}", results["actual"]["actual_pb"])

    # 权益预测页：目标财年期末普通股权益与 BVPS
    target_fy = int(results["target_fiscal_year"])
    target_roll = next((r for r in results["yearly_results"] if r["fiscal_year"] == target_fy), None)
    r_end_eq = _find_row(ws_eq, "期末普通股权益（亿元）")
    r_bvps = _find_row(ws_eq, "普通股BVPS（元/股）")
    if r_end_eq is None or r_bvps is None:
        calc_fails.append("权益预测页缺少期末普通股权益或普通股BVPS行")
    elif target_roll is not None:
        _check_close(f"{target_fy}E 期末普通股权益", "权益预测", f"E{r_end_eq}", target_roll["ending_common_equity_yi"])
        _check_close(f"{target_fy}E 普通股BVPS", "权益预测", f"E{r_bvps}", target_roll["bvps"])

    # 相对估值预测页：三档目标价与空间
    for key, label in (("bear", "悲观"), ("neutral", "中性"), ("bull", "乐观")):
        r_sc = _find_row(ws_rel, label)
        if r_sc is None:
            calc_fails.append(f"相对估值预测页缺少情景行「{label}」")
            continue
        sc = results["scenarios"][key]
        _check_close(f"{label}目标价", "相对估值预测", f"D{r_sc}", sc["target_price"])
        _check_close(f"{label}较现价空间", "相对估值预测", f"E{r_sc}", sc["upside"])

    # 总结页中性目标价与跨表引用校验
    r_sum_tp = overview_target_row or _find_row(ws_sum, "中性目标价（元）")
    if r_sum_tp is None:
        calc_fails.append("总结页缺少「中性目标价（元）」")
    else:
        target_coord = f"{'E' if overview_target_row is not None else 'C'}{r_sum_tp}"
        raw_tp_f = str(ws_sum[target_coord].value or "")
        if "相对估值预测!" not in raw_tp_f:
            calc_fails.append(f"总结页中性目标价未跨表引用相对估值预测: {raw_tp_f}")
        _check_close("总结中性目标价", "总结", target_coord, results["summary"]["target_price"])

    return {
        "schema_version": 1,
        "workflow": "pb",
        "valuation_status": results["valuation_status"],
        "workbook": str(workbook_file),
        "pass": len(calc_fails) == 0,
        "calc_fails": calc_fails,
        "format_fails": format_fails,
        "data_warnings": data_warnings,
        "recalc_checks": recalc_checks,
    }
