"""普通企业与金融企业总结页的共用观点区。"""
from openpyxl.styles import Alignment
from valuation.research.dossier_schema import DISCLAIMER, point_text, point_title
from .anchors import write_note
from .styles import (ROW_LABEL_NOTE, apply_structure_style,
                     write_row_label, write_section_row, write_spacer)

_SUM_LEFT, _SUM_LEFT_END = 1, 5
_SUM_RIGHT, _SUM_RIGHT_END = 7, 11
_SUM_LAST = 11


def write_cover_points(ws, row, notes):
    thesis = list(notes.get("thesis") or [])
    outlook = list(notes.get("outlook") or [])
    write_section_row(ws, row, ["投资逻辑"], _SUM_LEFT_END, start_col=_SUM_LEFT)
    write_section_row(ws, row, ["未来展望"], _SUM_RIGHT_END, start_col=_SUM_RIGHT)
    row = _write_paired_points(ws, row + 1, thesis, outlook, point_title, point_text)
    write_spacer(ws, row)
    row += 1

    write_section_row(ws, row, ["主要风险"], _SUM_LAST, start_col=_SUM_LEFT)
    row += 1
    for index, point in enumerate(notes.get("risks") or [], 1):
        height = _point_height(point, 96, point_title, point_text)
        _place_point(ws, row, index, point, _SUM_LEFT, _SUM_LAST, point_title, point_text)
        ws.row_dimensions[row].height = height
        row += 1
    cell = ws.cell(row=row, column=_SUM_LEFT, value=DISCLAIMER)
    ws.merge_cells(start_row=row, start_column=_SUM_LEFT, end_row=row, end_column=_SUM_LAST)
    apply_structure_style(ws, [cell], "footnote")
    cell.alignment = Alignment(wrap_text=True, vertical="center")
    ws.row_dimensions[row].height = _wrapped_height(DISCLAIMER, width=110, min_h=24, max_h=80)


def _wrapped_height(text: str, *, width: float, min_h: float, max_h: float = 96) -> float:
    chars = max(8, int(width / 2.1))
    lines = 0
    for para in str(text or "").splitlines() or [""]:
        lines += max(1, -(-max(len(para), 1) // chars))
    return min(max_h, max(min_h, 6 + lines * 16))


def _point_height(point, width: float, title_of, text_of) -> float:
    title = title_of(point)
    text = text_of(point)
    return max(
        _wrapped_height(f"1. {title}", width=28, min_h=22, max_h=80),
        _wrapped_height(text, width=width, min_h=36, max_h=320),
    )


def _place_point(ws, row: int, index: int, point, label_col: int, end_col: int, title_of, text_of) -> None:
    title = f"{index}. {title_of(point)}".strip()
    write_row_label(ws, row, label_col, title, ROW_LABEL_NOTE)
    body_col = label_col + 1
    write_note(ws, row, body_col, text_of(point))
    ws.cell(row=row, column=body_col).alignment = Alignment(wrap_text=True, vertical="center")
    if end_col > body_col:
        ws.merge_cells(start_row=row, start_column=body_col, end_row=row, end_column=end_col)


def _write_paired_points(ws, row: int, left: list, right: list, title_of, text_of) -> int:
    count = max(len(left), len(right))
    for index in range(count):
        height = 22.0
        if index < len(left):
            height = max(height, _point_height(left[index], 48, title_of, text_of))
            _place_point(ws, row, index + 1, left[index], _SUM_LEFT, _SUM_LEFT_END, title_of, text_of)
        if index < len(right):
            height = max(height, _point_height(right[index], 40, title_of, text_of))
            _place_point(ws, row, index + 1, right[index], _SUM_RIGHT, _SUM_RIGHT_END, title_of, text_of)
        ws.row_dimensions[row].height = height
        row += 1
    return row
