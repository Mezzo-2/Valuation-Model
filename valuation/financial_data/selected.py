"""Agent 选定的建模值。重新解析后再次覆盖，不写回已披露行。"""
from __future__ import annotations

from pathlib import Path

from valuation.shared.io import dump_json, load_json


SELECTED_NAME = "selected_values.json"


SHARE_FIELDS = {"期末普通股股数", "期末普通股股份总数", "发行在外普通股股数"}
PER_SHARE_FIELDS = {"每股净资产", "基本每股收益", "EPS", "每交易单位普通股数"}
AMOUNT_FIELDS = {
    "营业收入", "归母净利润", "归母股东权益", "其他权益工具", "普通股权益",
    "普通股股东净利润", "少数股东损益", "毛利", "营业成本",
}
BVPS_CONFLICT_TOL = 0.02


def _shares_million(value: float, unit: str | None) -> float:
    text = str(unit or "")
    if any(token in text for token in ("百万", "百萬", "million", "Million")):
        return float(value)
    if "亿" in text or "億" in text:
        return float(value) * 100.0
    if "万" in text and "百万" not in text and "百萬" not in text:
        return float(value) / 100.0
    number = float(value)
    if abs(number) > 1e6:
        return number / 1_000_000.0
    return number


def _amount_yi(value: float, unit: str | None) -> float:
    """把选定金额换到模型使用的亿口径。"""
    text = str(unit or "")
    lower = text.lower()
    number = float(value)
    if any(token in text for token in ("亿元", "億元")) or (
        ("亿" in text or "億" in text) and "百万" not in text and "百萬" not in text
    ):
        return number
    if "billion" in lower:
        return number * 10.0
    if any(token in lower for token in ("百万", "百萬", "million")):
        return number / 100.0
    if "万" in text or "萬" in text:
        return number / 10000.0
    if "千" in text or "thousand" in lower:
        return number / 100000.0
    if any(token in lower for token in ("元", "yuan")):
        return number / 1e8
    if abs(number) > 1e5:
        return number / 1e8
    return number


def _selected_number(field: str, value: float, unit: str | None) -> float:
    if field in SHARE_FIELDS or ("股数" in field and "每交易" not in field):
        return _shares_million(value, unit)
    if field in PER_SHARE_FIELDS:
        return float(value)
    if field in AMOUNT_FIELDS or unit:
        return _amount_yi(value, unit)
    return float(value)


def refresh_period_equity(record: dict) -> dict:
    equity = record.get("common_equity_yi")
    shares = record.get("ending_shares_m")
    disclosed = record.get("disclosed_bvps")
    recomputed = (
        100.0 * float(equity) / float(shares)
        if equity is not None and shares and float(equity) > 0 and float(shares) > 0
        else None
    )
    record["recomputed_bvps"] = recomputed
    if disclosed is not None and float(disclosed) > 0 and recomputed is not None:
        record["bvps_check_diff_pct"] = abs(recomputed - float(disclosed)) / float(disclosed)
        record["common_bvps"] = float(disclosed)
        record["common_bvps_tag"] = "actual"
    elif recomputed is not None:
        record["common_bvps"] = recomputed
        record["common_bvps_tag"] = record.get("common_bvps_tag") or "derived"
    return record


def period_equity_conflict(record: dict) -> str | None:
    disclosed = record.get("disclosed_bvps")
    shares = record.get("ending_shares_m")
    equity = record.get("common_equity_yi")
    if disclosed is None or shares is None or equity is None:
        return None
    if float(disclosed) <= 0 or float(shares) <= 0:
        return None
    implied = float(disclosed) * float(shares) / 100.0
    if implied <= 0:
        return None
    if float(equity) <= 0 or abs(float(equity) - implied) / implied > BVPS_CONFLICT_TOL:
        return (
            f"普通股权益 {float(equity):.4f} 与披露每股净资产 {float(disclosed)} × "
            f"期末股数 {float(shares)} / 100 = {implied:.4f} 不一致。"
            "请核对其他权益工具是否属于归母权益端，并给出可与每股净资产对账的建模值。"
        )
    return None


def save_selected(run_dir: Path, estimates: list[dict]) -> None:
    path = run_dir / "financial_data" / SELECTED_NAME
    current = load_json(path) if path.is_file() else {"values": []}
    by_key = {(row.get("period"), row.get("field")): row for row in current.get("values") or []}
    for row in estimates:
        by_key[(row.get("period"), row.get("field"))] = row
    dump_json(path, {"values": list(by_key.values())})


def load_selected(run_dir: Path) -> list[dict]:
    path = run_dir / "financial_data" / SELECTED_NAME
    if not path.is_file():
        return []
    return list((load_json(path) or {}).get("values") or [])


def apply_selected_to_facts(facts: dict, estimates: list[dict]) -> None:
    periods = list(facts.get("hist_periods") or [])
    income = facts.setdefault("income", {})
    balance = facts.setdefault("balance", {})
    notes = facts.setdefault("notes", {})
    for row in estimates:
        period = str(row.get("period") or "")
        field = str(row.get("field") or "")
        value = row.get("numeric")
        if value is None:
            continue
        converted = _selected_number(field, float(value), row.get("unit"))
        if field == "每交易单位普通股数":
            facts.setdefault("market", {})["每交易单位普通股数"] = converted
            notes["交易单位/每交易单位普通股数"] = row.get("reason") or "估算"
        else:
            target = income if field in income or field in {
                "营业收入", "归母净利润", "毛利", "营业成本",
            } else balance
            series = list(target.get(field) or [None] * len(periods))
            if period in periods:
                series[periods.index(period)] = converted
                target[field] = series
                notes[f"{period}/{field}"] = row.get("reason") or "估算"
        estimated = [
            item for item in facts.get("estimated_fields") or []
            if not (item.get("period") == period and item.get("field") == field)
        ]
        estimated.append({
            "period": period, "field": field, "value": converted,
            "reason": row.get("reason") or "", "unit": facts.get("unit") or row.get("unit"),
        })
        facts["estimated_fields"] = estimated


def apply_selected_to_period(record: dict, estimates: list[dict]) -> dict:
    label = str(record.get("period_label") or "")
    mapping = {
        "营业收入": "revenue_yi",
        "归母净利润": "parent_net_profit_yi",
        "归母股东权益": "parent_equity_yi",
        "其他权益工具": "other_equity_instruments_yi",
        "普通股权益": "common_equity_yi",
        "期末普通股股数": "ending_shares_m",
        "每股净资产": "common_bvps",
        "普通股股东净利润": "common_net_profit_yi",
    }
    for row in estimates:
        if str(row.get("period") or "") != label:
            continue
        key = mapping.get(row.get("field"))
        if not key or row.get("numeric") is None:
            continue
        value = _selected_number(str(row.get("field") or ""), float(row["numeric"]), row.get("unit"))
        record[key] = value
        record[f"{key}_basis"] = row.get("reason") or "估算"
        if key == "common_equity_yi":
            record["common_equity_tag"] = "estimated"
            record["common_equity_basis"] = row.get("reason") or "估算"
        if key == "common_bvps":
            record["common_bvps_tag"] = "estimated"
        if key == "ending_shares_m":
            record["ending_shares_basis"] = row.get("reason") or "估算"
    if record.get("common_equity_tag") != "actual":
        from valuation.financial_data.common_equity import resolve_common_equity
        equity, tag, basis = resolve_common_equity(
            parent_equity_yi=record.get("parent_equity_yi"),
            other_equity_yi=record.get("other_equity_instruments_yi"),
            disclosed_bvps=record.get("common_bvps") or record.get("disclosed_bvps"),
            shares_m=record.get("ending_shares_m"),
        )
        if equity is not None:
            record["common_equity_yi"] = equity
            record["common_equity_tag"] = tag
            record["common_equity_basis"] = basis
    return refresh_period_equity(record)
