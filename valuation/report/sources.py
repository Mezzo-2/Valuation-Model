"""将内部证据键解析为读者能查证的出处，保持计算和缓存中的原始引用。"""
from __future__ import annotations

import re

REFERENCE = re.compile(r"(?:SUPP-)?(?:EVT|SEARCH)[-－]\d+(?!\d)", re.I)
_PERIODS = {"A": "年年度报告", "Q1": "年第一季度报告", "H1": "年半年度报告", "Q3": "年第三季度报告"}


def document_name(event: dict) -> str:
    title = str(event.get("title") or "").strip()
    issuer, _, subject = title.partition("：")
    if issuer and subject.startswith(issuer):
        title = subject
    return title


def source_title(event: dict) -> str:
    title = document_name(event)
    ref = event.get("source_ref")
    institution = ref.get("institution") if isinstance(ref, dict) else None
    if not title:
        return "来源标题未记录"
    publisher = institution if institution and institution not in title else ""
    day = str(event.get("event_date") or "")[:10]
    return f"{publisher}《{title}》" + (f"（{day}）" if day else "")


def source_names(research: dict) -> dict:
    return {e["event_id"]: source_title(e) for e in research.get("events", []) if e.get("event_id")}


def readable(text: str, names: dict) -> str:
    def replace(match):
        key = match.group().upper().replace("－", "-")
        return names.get(key, "来源未能核实")

    return REFERENCE.sub(replace, text).replace("事件编号：", "参考资料：").replace("item_history", "历史财务数据")


def display_line(line: dict, names: dict) -> dict:
    # 专项补搜编号只在当前科目内有效。
    local = {**names, **source_names({"events": line.get("source_events") or []})}
    sources = []
    for key in line.get("evidence", []):
        period = re.fullmatch(r"(\d{4})(A|Q1|H1|Q3)", key)
        if period:
            sources.append(period[1] + _PERIODS[period[2]] + "（合并利润表）")
        else:
            sources.append(local.get(key) or readable(key, local))
    assumptions = [{**d, "reason": readable(d["reason"], local)} for d in line.get("assumptions", [])]
    past = []
    for driver in line.get("historical_drivers", []):
        reason = readable(driver["reason"], local).replace("annual_actual", "报表金额")
        reason = reason.replace("derive=rate", "费率").replace("derive=value", "规模")
        past.append({**driver, "reason": reason})
    return {**line, "historical_drivers": past, "assumptions": assumptions, "evidence": list(dict.fromkeys(sources))}
