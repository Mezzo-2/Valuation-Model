"""完整财年窗口。预测列从最近已披露年报的下一财年开始，目标列是估值日所在财年。"""
from __future__ import annotations

import calendar
from datetime import date


def fiscal_year_of(valuation_date: str, year_end: tuple[int, int] = (12, 31)) -> int:
    """财年标签用该财年的截止日所在公历年。"""
    as_of = date.fromisoformat(str(valuation_date)[:10])
    if (as_of.month, as_of.day) <= year_end:
        return as_of.year
    return as_of.year + 1


def align_forecast_window(
    valuation_date: str,
    last_complete_fy: int,
    *,
    year_end: tuple[int, int] = (12, 31),
) -> tuple[list[int], int]:
    """返回连续三个预测财年，以及其中的目标列。

    已年结但年报未披露的年度排在第一列，按全年估计，不把第一列固定成目标列。
    """
    target = fiscal_year_of(valuation_date, year_end)
    start = int(last_complete_fy) + 1
    years = [start, start + 1, start + 2]
    if target not in years:
        end = max(target, start + 2)
        years = [end - 2, end - 1, end]
        years = [year for year in years if year >= start]
        while len(years) < 3:
            years.append(years[-1] + 1)
    return years, target


def annual_report_date(fiscal_year: int, year_end: tuple[int, int] = (12, 31)) -> str:
    month, day = year_end
    return f"{int(fiscal_year):04d}-{month:02d}-{day:02d}"


def year_end_of(source: dict | None) -> tuple[int, int]:
    """读取已确认的年结月日。未确认时按 12 月 31 日，不把季报截止日当成年结。"""
    raw = (source or {}).get("year_end")
    if isinstance(raw, (list, tuple)) and len(raw) == 2:
        return int(raw[0]), int(raw[1])
    text = str(raw or "").strip()
    if len(text) >= 5 and text[2] == "-":
        month, day = text[:5].split("-")
        return int(month), int(day)
    return (12, 31)


def target_forecast_period(facts: dict | None, periods) -> str:
    """目标列是估值日所在财年。没有截止日时沿用预测窗口的第一列。"""
    labels = [str(item) for item in (periods or [])]
    if not labels:
        return ""
    raw = (facts or {}).get("as_of") or (facts or {}).get("valuation_date") or ""
    text = str(raw)[:10]
    if len(text) < 10:
        return labels[0]
    label = f"{fiscal_year_of(text, year_end_of(facts))}E"
    return label if label in labels else labels[0]


def fiscal_period_ends(fiscal_year: int, year_end: tuple[int, int] = (12, 31)) -> dict[str, str]:
    """返回该财年年报、三季报、半年报和一季报的截止日。

    财年标签是年结日所在公历年。6 月年结的 FY2027，半年报截止日是 2026-12-31。
    """
    month, day = year_end
    last = calendar.monthrange(int(fiscal_year), int(month))[1]
    annual = date(int(fiscal_year), int(month), min(int(day), last))
    snap = annual.day == last

    def back(months: int) -> str:
        index = annual.month - 1 - months
        year = annual.year + index // 12
        month_no = index % 12 + 1
        end = calendar.monthrange(year, month_no)[1]
        chosen = end if snap else min(annual.day, end)
        return date(year, month_no, chosen).isoformat()

    return {"A": annual.isoformat(), "Q3": back(3), "H1": back(6), "Q1": back(9)}
