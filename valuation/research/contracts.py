"""跨阶段复用的 P/E 校验规则。"""

from __future__ import annotations

from statistics import median
from typing import Any

REVENUE_SCOPE = "营业收入"

METHODS = frozenset(
    {
        "量价增速法",
        "量价绝对值法",
        "市场渗透法",
        "订单转化法",
        "门店坪效法",
        "用户单价法",
        "收入增速法",
    }
)

METHOD_ORDER = (
    "量价增速法",
    "量价绝对值法",
    "市场渗透法",
    "订单转化法",
    "门店坪效法",
    "用户单价法",
    "收入增速法",
)

METHOD_ALIASES = {"收入增速兜底": "收入增速法"}

FALLBACK_METHOD = "收入增速法"

RECON_PCT = 0.005

RECON_ABS = 0.1

COVERAGE = frozenset({"complete", "partial", "unavailable"})

SOURCE_MODES = frozenset({"institution_median", "provider_aggregate", "none"})

METRIC_COVERAGE = frozenset({"robust", "thin", "unavailable"})


class SchemaError(ValueError):
    def __init__(self, errors: list[str]) -> None:
        self.errors = errors
        super().__init__("\n".join(errors))


def t_recon(reported: float) -> float:
    return max(RECON_ABS, abs(reported) * RECON_PCT)


def canonical_method(method: str) -> str:
    name = str(method or "").strip()
    return METHOD_ALIASES.get(name, name)


def require_consensus(payload: dict, facts: dict) -> dict:
    canonical = normalize_consensus(payload, facts)
    errors = validate_consensus(canonical, facts)
    if errors:
        raise SchemaError(errors)
    return canonical


def normalize_consensus(raw: dict, facts: dict) -> dict:
    fcst = list(facts["forecast_periods"])
    if raw.get("institution_estimates") is not None or isinstance(raw.get("consensus"), dict):
        houses = list(raw.get("institution_estimates") or [])
        aggregates = list(raw.get("provider_aggregates") or [])
        consensus = raw.get("consensus") or _aggregate_consensus(houses, aggregates, fcst)
        status = raw.get("coverage_status") or _top_coverage(consensus, fcst)
        return {
            "company": raw.get("company") or facts.get("company"),
            "ticker": raw.get("ticker") or facts.get("ticker"),
            "ts": raw.get("ts") or facts.get("as_of") or "",
            "as_of_date": raw.get("as_of_date") or "",
            "forecast_periods": list(raw.get("forecast_periods") or fcst),
            "revenue_unit": raw.get("revenue_unit") or "亿元",
            "revenue_scope": raw.get("revenue_scope") or REVENUE_SCOPE,
            "eps_unit": raw.get("eps_unit") or "元/股",
            "eps_scope": raw.get("eps_scope") or "EPS",
            "aggregation_policy": raw.get("aggregation_policy") or _default_policy(),
            "institution_estimates": houses,
            "provider_aggregates": aggregates,
            "consensus": consensus,
            "coverage_status": status,
            "open_gaps": list(raw.get("open_gaps") or []),
        }
    houses = []
    for i, item in enumerate(raw.get("institutions") or [], 1):
        estimates = {}
        for j, year in enumerate(fcst):
            rev = (item.get("revenue") or [None] * len(fcst))
            eps = (item.get("eps") or [None] * len(fcst))
            estimates[year] = {
                "revenue": _num_or_none(rev[j] if j < len(rev) else None),
                "eps": _num_or_none(eps[j] if j < len(eps) else None),
            }
        houses.append(
            {
                "institution": item.get("name") or item.get("institution"),
                "report_date": item.get("published") or item.get("report_date"),
                "source_id": item.get("source_id") or f"C{i}",
                "source_tool": item.get("source_tool") or "fixture",
                "source_title": item.get("source_title") or str(item.get("name") or "机构预测"),
                "estimates": estimates,
            }
        )
    consensus = _aggregate_consensus(houses, [], fcst)
    gaps = []
    if any(
        (consensus[year]["eps"]["value"] is None) for year in fcst
    ):
        gaps.append("旧口径一致预期未提供 EPS，已按 unavailable 登记，未编造。")
    return {
        "company": raw.get("company") or facts.get("company"),
        "ticker": raw.get("ticker") or facts.get("ticker"),
        "ts": raw.get("ts") or "",
        "as_of_date": raw.get("as_of_date") or "",
        "forecast_periods": fcst,
        "revenue_unit": "亿元",
        "revenue_scope": REVENUE_SCOPE,
        "eps_unit": "元/股",
        "eps_scope": "EPS",
        "aggregation_policy": _default_policy(),
        "institution_estimates": houses,
        "provider_aggregates": [],
        "consensus": consensus,
        "coverage_status": _top_coverage(consensus, fcst),
        "open_gaps": gaps,
    }


def validate_consensus(payload: dict, facts: dict) -> list[str]:
    errors: list[str] = []
    fcst = list(facts["forecast_periods"])
    if list(payload.get("forecast_periods") or []) != fcst:
        errors.append(f"forecast_periods {payload.get('forecast_periods')} != facts {fcst}")
    if payload.get("revenue_scope") != REVENUE_SCOPE:
        errors.append(f"一致预期 revenue_scope 必须是 {REVENUE_SCOPE}")
    if payload.get("coverage_status") not in COVERAGE:
        errors.append(f"coverage_status 非法: {payload.get('coverage_status')}")
    houses = payload.get("institution_estimates") or []
    aggregates = payload.get("provider_aggregates") or []
    if houses and aggregates:
        errors.append("机构明细与提供方聚合不得写进同一份并混算")
    if not houses and not aggregates:
        if payload.get("coverage_status") != "unavailable":
            errors.append("无机构也无聚合时 coverage_status 须为 unavailable")
    consensus = payload.get("consensus") or {}
    if set(consensus) != set(fcst):
        errors.append(f"consensus 年度键必须恰好为 {fcst}")
    for year in fcst:
        block = consensus.get(year) or {}
        for metric in ("revenue", "eps"):
            cell = block.get(metric) or {}
            if cell.get("source_mode") not in SOURCE_MODES:
                errors.append(f"{year} {metric} source_mode 非法: {cell.get('source_mode')}")
            if cell.get("coverage_status") not in METRIC_COVERAGE | COVERAGE:
                errors.append(f"{year} {metric} coverage_status 非法: {cell.get('coverage_status')}")
            if cell.get("value") is not None and not _is_number(cell.get("value")):
                errors.append(f"{year} {metric}.value 不是数字")
            if int(cell.get("sample_count") or 0) < 0:
                errors.append(f"{year} {metric} sample_count 非法")
    for item in houses:
        if not item.get("institution") or not item.get("report_date"):
            errors.append("institution_estimates 缺 institution / report_date")
        if not item.get("source_id"):
            errors.append(f"{item.get('institution')} 缺 source_id")
    return errors


def _default_policy() -> dict[str, Any]:
    return {
        "institution_dedup": "latest_report_per_metric_per_period",
        "institution_method": "median",
        "min_robust_sample": 3,
        "aggregate_handling": "do_not_mix_with_institution_detail",
    }


def _aggregate_consensus(houses: list[dict], aggregates: list[dict], fcst: list[str]) -> dict:
    out: dict[str, Any] = {}
    use_houses = bool(houses) and not aggregates
    for year in fcst:
        out[year] = {
            "revenue": _metric_cell(houses if use_houses else [], aggregates, year, "revenue"),
            "eps": _metric_cell(houses if use_houses else [], aggregates, year, "eps"),
        }
    return out


def _metric_cell(houses: list[dict], aggregates: list[dict], year: str, metric: str) -> dict:
    values: list[float] = []
    if houses:
        for item in houses:
            cell = ((item.get("estimates") or {}).get(year) or {}).get(metric)
            if _is_number(cell):
                values.append(float(cell))
        mode = "institution_median" if values else "none"
    elif aggregates:
        for item in aggregates:
            cell = ((item.get("estimates") or {}).get(year) or {}).get(metric)
            if cell is None:
                cell = ((item.get("values") or {}).get(year) or {}).get(metric)
            if _is_number(cell):
                values.append(float(cell))
        mode = "provider_aggregate" if values else "none"
    else:
        mode = "none"
    n = len(values)
    if n == 0:
        status = "unavailable"
        value = None
    elif n < 3:
        status = "thin"
        value = float(median(values))
    else:
        status = "robust"
        value = float(median(values))
    return {
        "value": value,
        "sample_count": n,
        "source_mode": mode,
        "coverage_status": status,
    }


def _top_coverage(consensus: dict, fcst: list[str]) -> str:
    flags = []
    for year in fcst:
        for metric in ("revenue", "eps"):
            flags.append((consensus.get(year) or {}).get(metric, {}).get("value") is not None)
    if flags and all(flags):
        return "complete"
    if any(flags):
        return "partial"
    return "unavailable"


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _num_or_none(value: Any) -> float | None:
    return float(value) if _is_number(value) else None
