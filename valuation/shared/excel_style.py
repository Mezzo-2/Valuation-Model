"""与业务无关的通用 Excel 样式与低层写表能力。

供 P/B 等独立估值工作簿直接复用，不导入 valuation.report.workbook，避免耦合旧 PE/DCF 编表器。
配色、字体、字号、行高与数字格式与项目既有工作簿保持一致。
"""

from __future__ import annotations

import math
import os
import re
from copy import copy
from datetime import date, datetime
from typing import Any
from unicodedata import east_asian_width

from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.worksheet import Worksheet

# 配色体系（与 valuation/report/workbook/styles.py 保持一致）
PAGE = "0E2744"
SECTION = "2A4A70"
GROUP = "C5D0DE"
PARENT_GROUP = "526D8A"
NEAR = "F4F7FB"
HEADER = "D3DEEA"
PALE = "EAF0F7"
WHITE = "FFFFFF"
INK = "152033"
MUTED = "647084"
HAIRLINE = "D0D8E4"
ON_SECTION = "0E2744"

INPUT_BLUE = "0000FF"
FORMULA_BLACK = "000000"
CROSS_GREEN = "1D4E89"
EXTERNAL_RED = "FF0000"

YAHEI = "微软雅黑"
PINGFANG = "PingFang SC"
NUMBER_FONT = "Arial"

_YAHEI_PATHS = (
    "/Library/Fonts/Microsoft YaHei.ttf",
    "/Library/Fonts/msyh.ttc",
    "/Library/Fonts/msyh.ttf",
    os.path.expanduser("~/Library/Fonts/Microsoft YaHei.ttf"),
    os.path.expanduser("~/Library/Fonts/msyh.ttc"),
)


def _pick_text_font() -> str:
    if any(os.path.exists(path) for path in _YAHEI_PATHS):
        return YAHEI
    return PINGFANG


TEXT_FONT = _pick_text_font()

BODY_SIZE = 10.5
NUMBER_SIZE = 10
SECTION_SIZE = 11
TITLE_SIZE = 16
RESULT_LARGE_SIZE = 12

HEADER_ROW_HEIGHT = 22
BODY_ROW_HEIGHT = 18
TITLE_ROW_HEIGHT = 32
SPACER_ROW_HEIGHT = 12

# 数字格式
NUM_FMT = "#,##0.00"
AMT_FMT = '#,##0.00;[Red]-#,##0.00;0.00;@'
PX_FMT = "0.00;[Red]-0.00;0.00;@"
MULTIPLE_FMT = '0.00"x";[Red]-0.00"x";0.00"x";@'
PCT_FMT = "0.00%;[Red]-0.00%;0.00%;@"
SIGNED_PCT_FMT = "+0.00%;[Red]-0.00%;0.00%;@"
DATE_FMT = "yyyy-mm-dd"

_HIST_PERIOD = re.compile(r"^\d{4}(?:A|Q[1-4]A)$")
_FCST_PERIOD = re.compile(r"^\d{4}(?:E|Q[1-4]E)$")
_EXTERNAL_REF = re.compile(r"\[[^\]]+\]")

def fill_of(color: str) -> PatternFill:
    return PatternFill(fill_type="solid", fgColor=color)


def font_of(
    *,
    name: str = TEXT_FONT,
    size: float = BODY_SIZE,
    color: str = INK,
    bold: bool = False,
    italic: bool = False,
) -> Font:
    return Font(name=name, size=size, color=color, bold=bold, italic=italic)


def formula_role_color(value: Any, *, is_input: bool = False, is_summary: bool = False) -> str:
    if is_summary:
        return INK
    if is_input:
        return INPUT_BLUE
    if isinstance(value, str) and value.startswith("="):
        if _EXTERNAL_REF.search(value):
            return EXTERNAL_RED
        if "!" in value:
            return CROSS_GREEN
        return FORMULA_BLACK
    return FORMULA_BLACK


def write_page_title(ws: Worksheet, title: str, last_col: int, *, start_col: int = 1) -> None:
    ws.cell(row=1, column=start_col, value=title)
    if last_col > start_col:
        ws.merge_cells(start_row=1, start_column=start_col, end_row=1, end_column=last_col)
    for col in range(start_col, last_col + 1):
        c = ws.cell(row=1, column=col)
        c.fill = fill_of(PAGE)
        c.font = font_of(name=TEXT_FONT, size=TITLE_SIZE, color=WHITE, bold=True)
        c.alignment = Alignment(horizontal="center", vertical="center")
    ws.row_dimensions[1].height = TITLE_ROW_HEIGHT


def write_section_row(
    ws: Worksheet,
    row: int,
    headers: list[Any],
    last_col: int,
    *,
    start_col: int = 1,
) -> None:
    for offset, val in enumerate(headers):
        col = start_col + offset
        if col > last_col:
            break
        ws.cell(row=row, column=col, value=val)
    if len(headers) == 1 and last_col > start_col:
        ws.merge_cells(start_row=row, start_column=start_col, end_row=row, end_column=last_col)
    for col in range(start_col, last_col + 1):
        c = ws.cell(row=row, column=col)
        c.fill = fill_of(SECTION)
        c.font = font_of(size=SECTION_SIZE, color=WHITE, bold=True)
        c.alignment = Alignment(
            horizontal="left" if col == start_col else "center",
            vertical="center",
            wrap_text=True,
        )
    ws.row_dimensions[row].height = HEADER_ROW_HEIGHT


def write_block_header(
    ws: Worksheet,
    row: int,
    start_col: int,
    headers: list[Any],
) -> int:
    end_col = start_col + len(headers) - 1
    write_section_row(ws, row, headers, end_col, start_col=start_col)
    return row + 1


def write_column_header_row(
    ws: Worksheet,
    row: int,
    headers: list[Any],
    *,
    start_col: int = 1,
) -> None:
    for offset, val in enumerate(headers):
        col = start_col + offset
        c = ws.cell(row=row, column=col, value=val)
        text = str(val or "")
        if _HIST_PERIOD.match(text):
            c.fill = fill_of(NEAR)
            c.font = font_of(name=NUMBER_FONT, size=NUMBER_SIZE, color=ON_SECTION, bold=True)
            c.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        elif _FCST_PERIOD.match(text):
            c.fill = fill_of(HEADER)
            c.font = font_of(name=NUMBER_FONT, size=NUMBER_SIZE, color=ON_SECTION, bold=True)
            c.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        else:
            c.fill = fill_of(HEADER)
            c.font = font_of(name=TEXT_FONT, size=BODY_SIZE, color=ON_SECTION, bold=True)
            c.alignment = Alignment(
                horizontal="center",
                vertical="center",
                wrap_text=True,
            )
    ws.row_dimensions[row].height = HEADER_ROW_HEIGHT


def write_group_row(
    ws: Worksheet,
    row: int,
    title: str,
    last_col: int,
    *,
    start_col: int = 1,
) -> None:
    ws.cell(row=row, column=start_col, value=title)
    for col in range(start_col, last_col + 1):
        c = ws.cell(row=row, column=col)
        c.fill = fill_of(GROUP)
        c.font = font_of(name=TEXT_FONT, size=BODY_SIZE, color=ON_SECTION, bold=True)
        c.alignment = Alignment(horizontal="left", vertical="center")
    ws.row_dimensions[row].height = BODY_ROW_HEIGHT


def write_spacer(ws: Worksheet, row: int) -> None:
    ws.row_dimensions[row].height = SPACER_ROW_HEIGHT


def style_label_cell(
    ws: Worksheet,
    row: int,
    col: int,
    text: str,
    *,
    bold: bool = False,
    fill_color: str = NEAR,
    indent: int = 0,
) -> None:
    c = ws.cell(row=row, column=col, value=text)
    c.fill = fill_of(fill_color)
    c.font = font_of(name=TEXT_FONT, size=BODY_SIZE, color=ON_SECTION, bold=bold)
    c.alignment = Alignment(horizontal="left", vertical="center", indent=indent, wrap_text=True)


def style_data_cell(
    ws: Worksheet,
    row: int,
    col: int,
    value: Any,
    *,
    number_format: str | None = None,
    is_input: bool = False,
    is_summary: bool = False,
    bold: bool = False,
    fill_color: str | None = None,
    align: str | None = None,
    size: float | None = None,
) -> None:
    c = ws.cell(row=row, column=col, value=value)
    is_missing = value == "-" or value is None
    is_num_or_formula = (
        isinstance(value, (int, float, date, datetime))
        and not isinstance(value, bool)
    ) or (isinstance(value, str) and value.startswith("="))
    color = formula_role_color(value, is_input=is_input, is_summary=is_summary) if is_num_or_formula else INK
    font_name = NUMBER_FONT if (is_num_or_formula or is_missing) else TEXT_FONT
    font_size = size if size is not None else (NUMBER_SIZE if (is_num_or_formula or is_missing) else BODY_SIZE)
    c.font = font_of(name=font_name, size=font_size, color=color, bold=bold)
    if fill_color:
        c.fill = fill_of(fill_color)
    if number_format and not is_missing:
        c.number_format = number_format
    horizontal = align or ("right" if (is_num_or_formula or is_missing) else "left")
    c.alignment = Alignment(horizontal=horizontal, vertical="center", wrap_text=not (is_num_or_formula or is_missing))


def write_note(ws: Worksheet, row: int, col: int, text: str, *, wrap: bool = True) -> None:
    c = ws.cell(row=row, column=col, value=text)
    c.font = font_of(name=TEXT_FONT, size=BODY_SIZE, color=MUTED, italic=True)
    c.alignment = Alignment(horizontal="left", vertical="center", wrap_text=wrap)


def style_result_row(ws: Worksheet, row: int, start_col: int, end_col: int) -> None:
    for col in range(start_col, end_col + 1):
        c = ws.cell(row=row, column=col)
        c.fill = fill_of(PALE)
        font = copy(c.font)
        font.bold = True
        c.font = font


def set_column_widths(ws: Worksheet, widths: dict[int, float]) -> None:
    for col, width in widths.items():
        ws.column_dimensions[get_column_letter(col)].width = width


def finish_sheet(ws: Worksheet) -> None:
    merged_ends = {(r.min_row, r.min_col): r.max_col for r in ws.merged_cells.ranges}
    for row in ws.iter_rows(min_row=2):
        for cell in row:
            if not cell.alignment.wrap_text or cell.data_type == "f" or not isinstance(cell.value, str):
                continue
            end_col = merged_ends.get((cell.row, cell.column), cell.column)
            width = sum(ws.column_dimensions[get_column_letter(col)].width
                        for col in range(cell.column, end_col + 1))
            # Chinese text consumes roughly twice the width of a Latin digit.
            usable = max(1, (width - 1) * NUMBER_SIZE / (cell.font.sz or BODY_SIZE))
            lines = sum(max(1, math.ceil(sum(2 if east_asian_width(char) in "FWA" else 1
                                              for char in part) / usable))
                        for part in cell.value.splitlines())
            if lines > 1:
                dim = ws.row_dimensions[cell.row]
                dim.height = max(dim.height or BODY_ROW_HEIGHT, min(409, lines * 15 + 4))
    ws.views.sheetView[0].showGridLines = False
    ws.freeze_panes = None
