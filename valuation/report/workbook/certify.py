from __future__ import annotations

from valuation.report.workbook import WorkbookArtifactError

import math
import re
from pathlib import Path
from xml.etree.ElementTree import ParseError
from zipfile import BadZipFile

from openpyxl import load_workbook
from openpyxl.utils.cell import coordinate_from_string
from openpyxl.utils.exceptions import InvalidFileException
from openpyxl.worksheet.worksheet import Worksheet

from valuation.financial_data.subjects import fs_label
from valuation.research.segment_research.methods import formula_errors, method_spec
from valuation.research.contracts import t_recon
from valuation.report.workbook.anchors import (
    CellAnchor,
    find_col_by_header,
    find_label_position,
    find_row_by_label,
    find_row_in_group,
    group_title_above,
    verify_formula_anchors,
)
from valuation.report.workbook.layout import (
    RELATIVE_TARGET_LABEL,
    SHEET_ORDER,
    consensus_median_formula,
    sheet_order,
    summary_overview_labels,
)
from valuation.methods.corporate_spec import load_spec
from valuation.shared.markets import is_foreign
from valuation.report.workbook.market_config import register_labels
from valuation.report.workbook.tree import (
    build_split_groups,
    revenue_group_titles,
    segment_group_title,
)

_A1_RE = re.compile(r"(?:'[^']+'!)?(\$?[A-Z]{1,3}\$?\d+)")
_DANGER_FORMULA = re.compile(r"#DIV/0!|#REF!|/\s*0\b", re.I)
_PNL_CALC_LABELS = ("毛利", "息税前利润", "归母净利润", "EPS")


def formula_ref_rows(ws: Worksheet, formula: str) -> list[tuple[int, str]]:
    """把公式里的 A1 引用还原成 (行号, A 列标签)。"""
    refs: list[tuple[int, str]] = []
    for token in _A1_RE.findall(str(formula).replace(" ", "")):
        _col, row = coordinate_from_string(token.replace("$", ""))
        refs.append((row, str(ws.cell(row=row, column=1).value or "")))
    return refs


def formula_row_labels(ws: Worksheet, formula: str) -> list[str]:
    """把公式里的 A1 引用还原成该行 A 列标签。"""
    return [label for _row, label in formula_ref_rows(ws, formula)]


def certify_workbook(run_dir: Path, workbook_path: Path) -> dict:
    spec = load_spec(run_dir)
    try:
        wb = load_workbook(workbook_path, data_only=False)
    except (FileNotFoundError, BadZipFile, InvalidFileException, KeyError, ParseError, ValueError) as exc:
        raise WorkbookArtifactError(f"无法读取工作簿 {workbook_path.name}：{exc}") from exc
    register_labels(wb, spec["facts"])
    calc_fails: list[str] = []
    format_fails: list[str] = []
    fails = calc_fails
    titles = [ws.title for ws in wb.worksheets]
    expected_order = sheet_order(spec)
    if titles != expected_order:
        format_fails.append(f"tab 顺序 {titles} != {expected_order}")

    missing = [name for name in expected_order if name not in wb.sheetnames]
    if missing:
        raise WorkbookArtifactError(f"工作簿缺少工作表：{'、'.join(missing)}")

    rev = wb["收入预测"]
    y1 = _target_period(spec)
    try:
        y1_col = find_col_by_header(rev, y1)
    except ValueError:
        y1_col = 5
    try:
        r = find_row_by_label(rev, "营业收入")
        sample = rev.cell(row=r, column=y1_col).value
        if not (isinstance(sample, str) and sample.startswith("=")):
            fails.append("收入预测!营业收入 预测列不是公式")
    except ValueError as exc:
        fails.append(str(exc))

    group_titles = revenue_group_titles(spec["split"])
    try:
        build_start = find_row_by_label(rev, "收入构建区") + 1
        build_end = find_row_by_label(rev, "收入归因")
    except ValueError as exc:
        fails.append(str(exc))
        build_start, build_end = 1, None

    for seg in spec["split"]["final_segments"]:
        title = segment_group_title(seg["name"], seg["method"])
        label = f"分部收入/{seg['name']}"
        try:
            r = find_row_in_group(
                rev,
                title,
                "分部收入",
                after_row=build_start,
                until_row=build_end,
                group_titles=group_titles,
            )
        except ValueError as exc:
            fails.append(str(exc))
            continue
        formula = str(rev.cell(row=r, column=y1_col).value or "")
        for item in formula_errors(seg["method"], formula):
            fails.append(f"{label} {item}")
        if method_spec(seg["method"]).needs_fx:
            labels = formula_row_labels(rev, formula)
            if not any(lab == "单位换算因子" or lab.startswith("单位换算因子") for lab in labels):
                fails.append(f"{label} 分部收入公式未引用单位换算因子行: {formula}")

    groups, _company_res = build_split_groups(spec["split"])
    for group in groups:
        if not group.drilled:
            continue
        label = f"分部收入/{group.parent}"
        try:
            r = find_row_in_group(
                rev,
                group.parent,
                "分部收入",
                after_row=build_start,
                until_row=build_end,
                group_titles=group_titles,
            )
        except ValueError as exc:
            fails.append(str(exc))
            continue
        formula = str(rev.cell(row=r, column=y1_col).value or "")
        if "(1+" in formula.replace(" ", ""):
            fails.append(f"{label} 应是子项加总，不能是增速外推: {formula}")
        ref_groups = {
            group_title_above(rev, row, group_titles)
            for row, lab in formula_ref_rows(rev, formula)
            if lab == "分部收入"
        }
        for child in group.children:
            child_title = segment_group_title(child["name"], child["method"])
            if child_title not in ref_groups:
                fails.append(f"{label} 未引用 {child['name']}")
    try:
        r = find_row_by_label(rev, "营业收入")
        formula = str(rev.cell(row=r, column=y1_col).value or "")
        ref_groups = {
            group_title_above(rev, row, group_titles)
            for row, lab in formula_ref_rows(rev, formula)
            if lab == "分部收入"
        }
        for group in groups:
            if not group.drilled:
                continue
            for child in group.children:
                child_title = segment_group_title(child["name"], child["method"])
                if child_title in ref_groups:
                    fails.append(f"营业收入 不应引用子项 {child['name']}")
    except ValueError as exc:
        fails.append(str(exc))

    pnl = wb["利润表预测"]
    y1 = _target_period(spec)
    try:
        r = find_row_by_label(pnl, "少数股东损益")
        c = find_col_by_header(pnl, y1)
        cell = pnl.cell(row=r, column=c).value
        text = str(cell or "")
        if not (isinstance(cell, str) and text.startswith("=")):
            fails.append(f"利润表预测!少数股东损益 {y1} 不是公式: {cell!r}")
        elif "少数股东比率" not in text and "运营成本预测" not in text:
            fails.append(f"利润表预测!少数股东损益 {y1} 未引用少数股东比率: {text}")
    except ValueError as exc:
        fails.append(str(exc))

    val = wb["相对估值预测"]
    for label in ("目标PE", RELATIVE_TARGET_LABEL, "较现价空间", "投资评级"):
        try:
            r = find_row_by_label(val, label)
            cell = val.cell(row=r, column=2).value
            if not (isinstance(cell, str) and str(cell).startswith("=")):
                fails.append(f"相对估值预测!{label} 不是公式")
        except ValueError as exc:
            fails.append(str(exc))

    sm = wb["总结"]
    overview_names = summary_overview_labels(spec["facts"])
    overview_labels = (
        "目标PE",
        overview_names["range"],
        overview_names["target"],
        "较现价空间",
        "投资评级",
        overview_names["price"],
        overview_names["actual_eps"],
        overview_names["forecast_eps"],
    )
    for label in overview_labels:
        try:
            cell = _summary_adjacent_value(sm, label).value
            if not (isinstance(cell, str) and str(cell).startswith("=")):
                fails.append(f"总结!{label} 不是公式")
        except ValueError as exc:
            fails.append(str(exc))
    matrix_labels = (
        "营业收入",
        "营业收入同比增速",
        "毛利",
        "息税前利润",
        "息税前利润率",
        "归母净利润",
        "EPS",
        "合并毛利率",
        "销售费用率",
        "管理费用率",
        "研发费用率",
        "有效税率",
    )
    if is_foreign(spec["facts"]):
        from valuation.report.workbook.market_config import assumption_rows, operating_margin_name
        matrix_labels = ("营业收入", "毛利", "营业利润", "归母净利润", "EPS",
                         "营业收入同比增速", operating_margin_name(spec["facts"]),
                         *(name for _, name, _, _ in assumption_rows(spec["facts"], spec["cost"])))
    for label in matrix_labels:
        try:
            cell = _summary_adjacent_value(sm, label).value
            if not (isinstance(cell, str) and str(cell).startswith("=")):
                fails.append(f"总结!{label} 不是公式")
        except ValueError as exc:
            fails.append(str(exc))

    narrative = ("投资逻辑", "未来展望", "主要风险")
    for title in narrative:
        try:
            find_row_by_label(sm, title)
        except ValueError as exc:
            format_fails.append(str(exc))
    if any(
        "数据缺口" in str(sm.cell(row=r, column=c).value or "")
        for r in range(1, (sm.max_row or 1) + 1)
        for c in range(1, 13)
    ):
        format_fails.append("总结出现数据缺口")
    last_row = sm.max_row or 1
    last_text = " ".join(
        str(sm.cell(row=last_row, column=c).value or "") for c in range(1, 13)
    )
    if "不构成投资建议" not in last_text:
        format_fails.append("总结最后一行不是免责声明")

    for left, right in (("估值概览", "当前行情"), ("财务预测", "关键经营假设"), ("投资逻辑", "未来展望")):
        try:
            lr, lc = find_label_position(sm, left)
            rr, rc = find_label_position(sm, right)
            if lr != rr or (lc, rc) != (1, 7):
                format_fails.append(f"总结!{left}/{right} 未使用公共左右分栏")
        except ValueError as exc:
            format_fails.append(str(exc))
    for name, labels in (("运营成本预测", ("成本毛利区", "费用区", "总费用")),
                         ("利润表预测", ("营业收入同比", "营业成本", "合并毛利率", "归母净利润同比"))):
        sheet = wb[name]
        if sheet.cell(2, 8).value != "备注":
            format_fails.append(f"{name} 未使用公共历史/预测/备注列布局")
        for label in labels:
            try:
                find_row_by_label(sheet, label)
            except ValueError as exc:
                format_fails.append(str(exc))

    fs = wb["历史财务数据"]
    unit = spec["facts"].get("unit") if is_foreign(spec["facts"]) else "亿元"
    if fs.cell(row=2, column=1).value != f"利润表（{unit}）":
        format_fails.append(f"历史财务数据!A2={fs.cell(row=2, column=1).value}")
    if fs.cell(row=2, column=6).value != f"资产负债表（{unit}）":
        format_fails.append(f"历史财务数据!F2={fs.cell(row=2, column=6).value}")
    if fs.max_column > 4 and any(
        str(fs.cell(row=2, column=c).value or "") == "备注" for c in range(1, fs.max_column + 1)
    ):
        format_fails.append("历史财务数据仍有备注列表头")

    calc_fails.extend(hist_recon_errors(spec["facts"], spec["split"]["final_segments"]))
    calc_fails.extend(_pnl_year_errors(wb, spec))
    calc_fails.extend(_consensus_median_errors(wb, spec))
    calc_fails.extend(_relative_valuation_errors(wb, spec))
    calc_fails.extend(_snapshot_replay_errors(spec))
    from valuation.report.workbook.dcf_checks import certify_dcf
    calc_fails.extend(certify_dcf(wb, spec))

    pes = [float(c["pe_y1"]) for c in spec["comps"]["core"]]
    report = {
        "pass": not calc_fails,
        "fails": calc_fails + format_fails,
        "calc_fails": calc_fails,
        "format_fails": format_fails,
        "core_pe_mean": sum(pes) / len(pes) if pes else None,
        "model_pe": spec["comps"].get("model_pe"),
        "workbook": str(workbook_path),
        "data_warnings": spec["facts"].get("notes", {}).get("profit_checks", []),
    }
    return report


def _relative_valuation_errors(wb, spec: dict) -> list[str]:
    from valuation.methods.pe.peer_valuation.judgment import resolve_model_pe

    fails = []
    ws = wb["相对估值预测"]
    try:
        pe, reason, independent = resolve_model_pe(spec["comps"])
        row = find_row_by_label(ws, "模型给定PE")
        cell = ws.cell(row, 2)
        if independent:
            if isinstance(cell.value, bool) or not isinstance(cell.value, (int, float)) or not math.isclose(cell.value, pe):
                fails.append("模型给定PE与落盘判断不一致")
        elif cell.value != f"=B{find_row_by_label(ws, '核心池均值')}":
            fails.append("历史任务的模型给定PE行未链接核心池均值")
        if ws.cell(row, 3).value != reason:
            fails.append("模型给定PE的简要说明与落盘判断不一致")
        neutral = find_row_by_label(ws, "中性")
        if ws.cell(neutral, 2).value != spec["comps"]["pe_adjust"]:
            fails.append("中性PE调整系数与落盘假设不一致")
        for scenario in ("悲观", "中性", "乐观"):
            r = find_row_by_label(ws, scenario)
            if ws.cell(r, 3).value != f"=B{r}*$B${row}":
                fails.append(f"{scenario}目标PE未引用模型给定PE")
        if ws.cell(find_row_by_label(ws, "悲观"), 2).value != f"=B{neutral}*0.85":
            fails.append("悲观PE系数未沿用中性系数的0.85倍")
        if ws.cell(find_row_by_label(ws, "乐观"), 2).value != f"=B{neutral}*1.15":
            fails.append("乐观PE系数未沿用中性系数的1.15倍")
    except (KeyError, ValueError) as exc:
        fails.append(f"相对估值判断校验失败: {exc}")
    return fails


def _summary_adjacent_value(ws: Worksheet, label: str):
    """总结页标签在 A/C 或 G/I。第二列标签跨两列时，数值在合并区右侧。"""
    row, col = find_label_position(ws, label)
    value_col = col + 1
    for merged in ws.merged_cells.ranges:
        if merged.min_row <= row <= merged.max_row and merged.min_col == col:
            value_col = merged.max_col + 1
            break
    return ws.cell(row=row, column=value_col)


def formula_is_dangerous(text: str) -> bool:
    return bool(_DANGER_FORMULA.search(str(text or "")))


def median_range_is_empty(formula: str) -> bool:
    match = re.search(
        r"MEDIAN\(([A-Z]+)(\d+):\1(\d+)\)",
        str(formula or "").replace("$", "").replace(" ", ""),
        re.I,
    )
    if not match:
        return False
    return int(match.group(3)) < int(match.group(2))


def _target_period(spec: dict) -> str:
    from valuation.financial_data.fiscal import target_forecast_period
    facts = spec["facts"]
    return target_forecast_period(facts, facts.get("forecast_periods") or [])


def _pnl_year_errors(wb, spec: dict) -> list[str]:
    fails: list[str] = []
    pnl = wb["利润表预测"]
    fcst = list(spec["facts"]["forecast_periods"])
    y1 = _target_period(spec)
    for year in fcst:
        try:
            col = find_col_by_header(pnl, year)
        except ValueError as exc:
            fails.append(str(exc))
            continue
        for label in _PNL_CALC_LABELS:
            try:
                row = find_row_by_label(pnl, label)
            except ValueError as exc:
                fails.append(str(exc))
                continue
            cell = pnl.cell(row=row, column=col)
            text = str(cell.value or "")
            if not (isinstance(cell.value, str) and text.startswith("=")):
                fails.append(f"利润表预测!{label} {year} 不是公式: {cell.value!r}")
                continue
            if formula_is_dangerous(text):
                fails.append(f"利润表预测!{label} {year} 公式危险: {text}")
    try:
        eps_row = find_row_by_label(pnl, "EPS")
        foreign = is_foreign(spec["facts"])
        ni_row = find_row_by_label(pnl, "归母净利润")
        col = find_col_by_header(pnl, y1)
        shares_row = find_row_by_label(wb["历史财务数据"], fs_label("当前总股本_百万股"))
        verify_formula_anchors(
            pnl,
            pnl.cell(row=eps_row, column=col),
            [
                CellAnchor("利润表预测", ni_row, col),
                CellAnchor("历史财务数据", shares_row, 2),
            ],
        )
        if foreign and spec["facts"]["market"]["每交易单位普通股数"] != 1:
            ratio_row = find_row_by_label(wb["历史财务数据"], "每交易单位普通股数")
            verify_formula_anchors(pnl, pnl.cell(eps_row, col), [CellAnchor("历史财务数据", ratio_row, 2)])
    except ValueError as exc:
        fails.append(str(exc))
    return fails


def _consensus_median_errors(wb, spec: dict) -> list[str]:
    fails: list[str] = []
    val = wb["相对估值预测"]
    try:
        row = find_row_by_label(val, "一致预期_中位数")
    except ValueError as exc:
        return [str(exc)]
    institutions = (spec.get("consensus") or {}).get("institutions") or []
    for i in range(3):
        cell = val.cell(row=row, column=3 + i)
        text = str(cell.value or "")
        if not institutions:
            if text.upper().startswith("=MEDIAN") or median_range_is_empty(text):
                fails.append(f"相对估值预测一致预期中位数在无机构时不应写 MEDIAN: {text}")
            continue
        if median_range_is_empty(text):
            fails.append(f"相对估值预测一致预期中位数区间为空: {text}")
        expected = consensus_median_formula(3, 2 + len(institutions), chr(ord("C") + i))
        _ = expected
    return fails


def _snapshot_replay_errors(spec: dict) -> list[str]:
    try:
        from valuation.report.research_dossier.snapshot import snapshot_from_spec

        snap = snapshot_from_spec(spec)
    except Exception as exc:
        return [f"snapshot 回放失败: {exc}"]
    y1 = _target_period(spec)
    fails: list[str] = []
    rev = (snap.get("revenue") or {}).get(y1)
    eps = ((snap.get("pnl") or {}).get(y1) or {}).get("eps")
    if rev is None or not math.isfinite(float(rev)):
        fails.append(f"snapshot {y1} 营收不是有限数")
    if eps is None or not math.isfinite(float(eps)):
        fails.append(f"snapshot {y1} EPS 不是有限数")
    return fails


def hist_recon_errors(facts: dict, segs: list[dict]) -> list[str]:
    fails: list[str] = []
    inc = facts["income"]
    for i, year in enumerate(facts["hist_periods"]):
        if not is_foreign(facts):
            required = [inc.get(key, [None] * len(facts["hist_periods"]))[i]
                        for key in ("税前利润", "营业利润", "营业外收入", "营业外支出")]
            if None not in required:
                pre, op, other_income, other_expense = required
                chk = op + other_income - other_expense
                if abs(pre - chk) > t_recon(float(pre)):
                    fails.append(f"{year} 税前利润勾稽失败 {pre} vs {chk}")
        total = inc["营业收入"][i]
        summed = sum(float(seg["hist_revenue"][i]) for seg in segs)
        if abs(summed - float(total)) > t_recon(float(total)):
            fails.append(f"{year} 分部加总 {summed} != {total}")
    return fails
