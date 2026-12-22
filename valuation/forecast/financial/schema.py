"""P/B 估值流程的数据契约、常量与校验。"""

from __future__ import annotations

import math
from typing import Any

SCHEMA_VERSION = 1

VALID_SECTORS = frozenset({"bank", "insurance", "broker"})
VALID_SUBSECTORS = frozenset({
    "state_owned_bank",
    "joint_stock_bank",
    "regional_bank",
    "bank",
    "life_insurance",
    "p_and_c_insurance",
    "comprehensive_insurance",
    "broker",
})

VALID_VALUATION_STATUSES = frozenset({
    "forward_valued",
    "actual_only",
    "insufficient_data",
})

VALID_VALUE_TAGS = frozenset({"actual", "derived", "estimated", "missing"})

SUBSECTOR_LABELS: dict[str, str] = {
    "state_owned_bank": "国有大型银行",
    "joint_stock_bank": "股份制银行",
    "regional_bank": "城农商行",
    "bank": "银行",
    "life_insurance": "寿险",
    "p_and_c_insurance": "财险",
    "comprehensive_insurance": "综合保险",
    "broker": "证券",
}

MIN_CORE_PEERS = 3


class PbSchemaError(ValueError):
    """P/B 阶段产物不符合契约。"""


def is_finite_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def tagged_value(
    value: float | None,
    tag: str,
    *,
    basis: str = "",
    source: str = "",
    event_refs: list[str] | None = None,
) -> dict[str, Any]:
    if tag not in VALID_VALUE_TAGS:
        raise PbSchemaError(f"无效的数据标记: {tag}")
    if value is None:
        tag = "missing"
    elif not is_finite_number(value):
        raise PbSchemaError(f"非有限数值: {value!r}")
    payload: dict[str, Any] = {
        "value": float(value) if value is not None else None,
        "tag": tag,
        "basis": basis,
    }
    if source:
        payload["source"] = source
    if event_refs:
        payload["event_refs"] = list(event_refs)
    return payload


def extract_tagged(item: Any) -> float | None:
    if item is None:
        return None
    if isinstance(item, dict):
        val = item.get("value")
        return float(val) if is_finite_number(val) else None
    if is_finite_number(item):
        return float(item)
    return None


def validate_inputs(data: dict[str, Any]) -> None:
    if not isinstance(data, dict):
        raise PbSchemaError("pb_inputs.json 必须为对象")
    if data.get("schema_version") != SCHEMA_VERSION:
        raise PbSchemaError(f"pb_inputs.json schema_version 无效: {data.get('schema_version')}")
    for key in ("valuation_date", "target_fiscal_year", "forecast_years", "security", "market"):
        if key not in data:
            raise PbSchemaError(f"pb_inputs.json 缺少字段: {key}")
    years = data.get("forecast_years")
    if not isinstance(years, list) or len(years) < 1:
        raise PbSchemaError("pb_inputs.json forecast_years 不能为空")


def validate_research(data: dict[str, Any]) -> None:
    if not isinstance(data, dict):
        raise PbSchemaError("pb_research.json 必须为对象")
    if data.get("schema_version") != SCHEMA_VERSION:
        raise PbSchemaError(f"pb_research.json schema_version 无效: {data.get('schema_version')}")
    if not isinstance(data.get("events"), list):
        raise PbSchemaError("pb_research.json events 必须为列表")


def validate_forecast(data: dict[str, Any]) -> None:
    if not isinstance(data, dict):
        raise PbSchemaError("pb_forecast.json 必须为对象")
    if data.get("schema_version") != SCHEMA_VERSION:
        raise PbSchemaError(f"pb_forecast.json schema_version 无效: {data.get('schema_version')}")
    for key in ("target_fiscal_year", "forecast_years", "starting_point", "yearly_forecast", "operating"):
        if key not in data:
            raise PbSchemaError(f"pb_forecast.json 缺少字段: {key}")


def validate_results(data: dict[str, Any]) -> None:
    if not isinstance(data, dict):
        raise PbSchemaError("pb_results.json 必须为对象")
    if data.get("schema_version") != SCHEMA_VERSION:
        raise PbSchemaError(f"pb_results.json schema_version 无效: {data.get('schema_version')}")
    if data.get("valuation_status") not in VALID_VALUATION_STATUSES:
        raise PbSchemaError(f"无效的 valuation_status: {data.get('valuation_status')}")


def compute_bvps(common_equity_yi: float | None, ending_shares_m: float | None) -> float | None:
    """BVPS（元/股）= 100 * 归母普通股权益（亿元）/ 期末普通股股数（百万股）。"""
    if not (is_finite_number(common_equity_yi) and is_finite_number(ending_shares_m)):
        return None
    if common_equity_yi <= 0 or ending_shares_m <= 0:
        return None
    return 100.0 * float(common_equity_yi) / float(ending_shares_m)
