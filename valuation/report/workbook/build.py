from __future__ import annotations

import math
import re
from datetime import date
from copy import copy
from pathlib import Path
from valuation.methods.pe.peer_valuation.judgment import resolve_model_pe

from openpyxl import Workbook
from openpyxl.cell.rich_text import CellRichText, TextBlock
from openpyxl.cell.text import InlineFont
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter
from valuation.shared.markets import is_foreign
from valuation.report.workbook.market_config import register_labels
from valuation.forecast.corporate.markets import (
    valuation_factor,
    validate_pe_basis,
    valuation_fx_note,
    label as subject_label,
)
from valuation.report.workbook.market_config import (historical_rows, fee_rows, deductible_fees, assumption_rows, pnl_rows, operating_key, operating_margin_name, ratio_name, ratio_formula, foreign_pnl_formulas, pnl_notes, assumption_history_formula)

from valuation.research.segment_research.methods import (
    RATE_FIELDS,
    as_growth_rate,
    assume_unit,
    build_unit,
    fx_unit_note,
    method_spec,
)
from valuation.report.workbook.anchors import (
    cell_ref,
    cell_ref_at,
    find_col_by_header,
    find_row_by_label,
    write_note,
)
from valuation.financial_data.company_info import (
    market_rows as company_market_rows,
    profile_rows as company_profile_rows,
)
from valuation.financial_data.subjects import (
    BALANCE_BOLD,
    FS_LEFT_COL,
    FS_RIGHT_COL,
    INCOME_BOLD,
    MARKET_ROWS,
    fs_label,
)
from valuation.shared.io import artifacts_dir, spec_dir, workbook_filename
from valuation.methods.corporate_spec import load_spec
from valuation.report.workbook.tree import (
    build_split_groups,
    segment_group_title,
    top_level_names,
)
from valuation.report.workbook.styles import (
    AMT_FMT,
    MULTIPLE_FMT,
    NUM_FMT,
    PX_FMT,
    SIGNED_PCT_FMT,
    CROSS_GREEN,
    EXTERNAL_RED,
    FORMULA_BLACK,
    INPUT_BLUE,
    INK,
    MUTED,
    NEAR,
    ROW_LABEL_MARKET,
    ROW_LABEL_NOTE,
    ROW_LABEL_VAL,
    TEXT_FONT,
    apply_number_formats,
    apply_structure_style,
    choose_number_format,
    finish_sheet,
    mark_bold_row,
    mark_input,
    mark_result_cell,
    write_input,
    mark_subtotal,
    paint_stub_column,
    reset_style_marks,
    set_col_widths,
    write_block_header,
    write_column_header_row,
    write_field_label,
    write_first_section_header,
    write_group_row,
    write_page_title,
    write_row_label,
    write_section_row,
    write_sheet_title,
    write_spacer,
)
from valuation.report.workbook.layout import (
    RELATIVE_RANGE_LABEL, RELATIVE_TARGET_LABEL, SHEET_ORDER,
    consensus_median_formula, sheet_order, summary_overview_labels,
)


def build_workbook(run_dir: Path) -> Path:
    reset_style_marks()
    try:
        spec = load_spec(run_dir, require_notes=True)
    except FileNotFoundError as exc:
        raise SystemExit(str(exc)) from exc
    facts = spec["facts"]
    hist = facts["hist_periods"]
    fcst = facts["forecast_periods"]
    periods = hist + fcst

    wb = Workbook()
    default = wb.active
    wb.remove(default)
    order = sheet_order(spec)
    for name in order:
        wb.create_sheet(name)

    register_labels(wb, facts)

    _hist(wb, spec)
    _split(wb, spec)
    _revenue(wb, spec)
    _cost(wb, spec)
    _pnl(wb, spec)
    _valuation(wb, spec)
    from valuation.report.workbook.dcf_sheet import enabled, build_dcf_sheets
    if enabled(spec):
        build_dcf_sheets(wb, spec)
        from valuation.shared.io import dump_json
        dump_json(spec_dir(run_dir) / "dcf_results.json", spec["dcf"])
    _summary(wb, spec)

    wb._sheets.sort(key=lambda ws: order.index(ws.title))
    out = artifacts_dir(run_dir)
    out.mkdir(parents=True, exist_ok=True)
    path = out / workbook_filename(facts.get("company"), facts.get("ticker"))
    from tempfile import NamedTemporaryFile

    with NamedTemporaryFile(dir=out, prefix=".workbook-", suffix=".xlsx", delete=False) as temporary:
        temporary_path = Path(temporary.name)
    try:
        wb.save(temporary_path)
        temporary_path.replace(path)
    finally:
        temporary_path.unlink(missing_ok=True)
    return path


def build_hist_workbook(run_dir: Path) -> Path:
    from valuation.shared.io import load_json

    reset_style_marks()
    facts = load_json(spec_dir(run_dir) / "facts.json")
    wb = Workbook()
    default = wb.active
    default.title = "历史财务数据"
    register_labels(wb, facts)
    _hist(wb, {"facts": facts})
    out = artifacts_dir(run_dir)
    out.mkdir(parents=True, exist_ok=True)
    path = out / "historical_financials.xlsx"
    wb.save(path)
    return path


from valuation.report.workbook.corporate_sheets import (
    _cost,
    _hist,
    _pnl,
    _revenue,
    _split,
    _summary,
    _valuation,
)
