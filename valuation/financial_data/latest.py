"""按余额日逐字段选取估值日已经能够确认的数字。"""
from __future__ import annotations

_KIND_RANK = {"correction": 3, "actual": 2, "estimate": 1}


def select_fields(periods, *, as_of: str, require_public_date: bool = False) -> dict:
    """每个字段取截止日之前最新的同口径值。明确的 0 不回退，缺失才继续往前找。"""
    cutoff = str(as_of or "")[:10]
    usable = []
    for row in periods or []:
        if not isinstance(row, dict):
            continue
        public = str(row.get("public_date") or row.get("publish_date") or "")[:10]
        balance = str(row.get("balance_date") or row.get("report_date") or "")[:10]
        if require_public_date and not public:
            continue
        if cutoff and public and public > cutoff:
            continue
        if cutoff and balance and balance > cutoff:
            continue
        usable.append(row)
    usable.sort(
        key=lambda row: (
            str(row.get("balance_date") or row.get("report_date") or ""),
            _KIND_RANK.get(str(row.get("record_kind") or "actual"), 2),
        ),
        reverse=True,
    )
    values: dict = {}
    dates: dict = {}
    labels: dict = {}
    for row in usable:
        balance = str(row.get("balance_date") or row.get("report_date") or "")[:10]
        label = row.get("period_label") or ""
        for key, value in row.items():
            if key in {"balance_date", "report_date", "public_date", "publish_date", "period_label", "record_kind"}:
                continue
            if key in values or value is None:
                continue
            values[key] = value
            dates[key] = balance
            labels[key] = label
    return {"values": values, "dates": dates, "labels": labels}
