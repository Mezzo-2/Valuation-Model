"""P/B 估值纯计算引擎。

无网络、无文件 IO、无 PE/DCF 依赖。
统一使用人民币亿元（权益/利润）与百万股（股数），BVPS = 100 * 亿元 / 百万股（元/股），
与 Excel 工作簿公式一一对应。
"""

from __future__ import annotations

import math
from typing import Any

from valuation.forecast.financial.equity import roll_common_equity_year
from valuation.forecast.financial.schema import (
    MIN_CORE_PEERS,
    compute_bvps,
    SCHEMA_VERSION,
    extract_tagged,
    is_finite_number,
)

UPSIDE_BUY_THRESHOLD = 0.15


def trading_multiple_basis(market: dict | None) -> tuple[float | None, str]:
    """报表每股价值换到交易单位和交易币种只乘一次。缺参数时保留报表口径。"""
    market = market or {}
    reporting = str(market.get("reporting_currency") or market.get("currency") or "")
    trading = str(market.get("trading_currency") or market.get("currency") or reporting)
    unit = market.get("shares_per_trading_unit", market.get("每交易单位普通股数"))
    fx = market.get("reporting_to_trading_fx", market.get("报表币种兑交易币种"))
    if unit is None:
        unit = 1.0
    need_fx = bool(reporting and trading and reporting != trading)
    if not need_fx and unit == 1.0:
        return 1.0, ""
    if not is_finite_number(unit) or float(unit) <= 0:
        return None, "缺少每交易单位普通股数，每股价值保留报表口径"
    if need_fx and (not is_finite_number(fx) or float(fx) <= 0):
        return None, "缺少报表币种兑交易币种汇率，每股价值保留报表口径"
    rate = float(fx) if need_fx else 1.0
    return float(unit) * rate, ""


def percentile_inc(values: list[float], p: float) -> float | None:
    """与 Excel PERCENTILE.INC 完全一致的线性分位数算法。"""
    clean = sorted(float(v) for v in values if is_finite_number(v))
    n = len(clean)
    if n == 0 or not (0.0 <= p <= 1.0):
        return None
    if n == 1:
        return clean[0]
    rank = p * (n - 1)
    lo = math.floor(rank)
    hi = math.ceil(rank)
    if lo == hi:
        return clean[lo]
    frac = rank - lo
    return clean[lo] + frac * (clean[hi] - clean[lo])


def compute_pb(price: float | None, bvps: float | None) -> float | None:
    if not (is_finite_number(price) and is_finite_number(bvps)):
        return None
    if price <= 0 or bvps <= 0:
        return None
    return float(price) / float(bvps)


def _same_issuer(peer: dict[str, Any], company: str, code: str) -> bool:
    from valuation.shared.markets import same_issuer_code

    name = str(peer.get("name") or "").strip()
    ticker = str(peer.get("ticker") or "")
    if company and name == company:
        return True
    if same_issuer_code(ticker, code):
        return True
    peer_code = ticker.split(".")[0].lstrip("0")
    target_code = str(code or "").lstrip("0")
    return bool(target_code) and peer_code == target_code and "." in ticker


def _evaluate_peers(
    peers_forecast: list[dict[str, Any]],
    target_fiscal_year: int,
    *,
    company: str = "",
    code: str = "",
    input_peers: list[dict[str, Any]] | None = None,
) -> tuple[list[dict[str, Any]], list[float]]:
    evaluated: list[dict[str, Any]] = []
    core_pbs: list[float] = []
    input_by_ticker = {
        str(p.get("ticker") or ""): p
        for p in (input_peers or [])
        if isinstance(p, dict) and p.get("ticker")
    }

    for peer in peers_forecast:
        ticker = str(peer.get("ticker") or "")
        inp_peer = input_by_ticker.get(ticker) or {}
        inp_market = inp_peer.get("market") or {}
        inp_annuals = inp_peer.get("historical_annual") or []

        price = peer.get("price")
        if not is_finite_number(price):
            price = inp_market.get("price")

        actual_bvps = peer.get("actual_bvps")
        if not is_finite_number(actual_bvps) and is_finite_number(inp_market.get("quote_bvps")) and float(inp_market["quote_bvps"]) > 0:
            actual_bvps = float(inp_market["quote_bvps"])

        peer_fy = peer.get("target_fiscal_year")
        forward_bvps = peer.get("forward_bvps")
        if forward_bvps is None and isinstance(peer.get("equity_roll"), dict):
            roll = peer["equity_roll"]
            forward_bvps = compute_bvps(
                roll.get("ending_common_equity_yi"),
                roll.get("ending_common_shares_m"),
            )

        # 统一同业 P/B 口径：优先当期实际/行情 BVPS，若无（如合成测试仅给前瞻BVPS）则回退前瞻 BVPS
        display_bvps = actual_bvps if (is_finite_number(actual_bvps) and float(actual_bvps) > 0) else (
            forward_bvps if (is_finite_number(forward_bvps) and float(forward_bvps) > 0) else None
        )
        actual_pb = compute_pb(price, display_bvps)
        if actual_pb is None and is_finite_number(inp_market.get("quote_pb")) and float(inp_market["quote_pb"]) > 0:
            actual_pb = float(inp_market["quote_pb"])
        forward_pb = compute_pb(price, forward_bvps)

        reasons: list[str] = []
        if _same_issuer(peer, company, code):
            reasons.append("同一发行人的另一上市地")
        if not is_finite_number(price) or float(price) <= 0:
            reasons.append("缺少有效行情股价")
        if peer_fy is not None and int(peer_fy) != int(target_fiscal_year):
            reasons.append(f"预测财年错位({peer_fy} != {target_fiscal_year})")
        if peer.get("date_conflict"):
            reasons.append("日期或口径冲突")
        if not is_finite_number(display_bvps) or float(display_bvps) <= 0:
            reasons.append("缺少有效BVPS")
        if actual_pb is None or actual_pb <= 0:
            reasons.append("缺少有效P/B")

        in_core = not reasons and actual_pb is not None and actual_pb > 0
        if in_core and actual_pb is not None:
            core_pbs.append(actual_pb)

        roe = peer.get("roe")
        if not is_finite_number(roe) and inp_annuals:
            roe = inp_annuals[-1].get("roe")

        evaluated.append({
            "ticker": ticker,
            "name": peer.get("name", ""),
            "subsector": peer.get("subsector", ""),
            "price": float(price) if is_finite_number(price) else None,
            "price_date": peer.get("price_date") or str(inp_market.get("valuation_date") or ""),
            "actual_period": peer.get("actual_period", ""),
            "actual_bvps": float(display_bvps) if is_finite_number(display_bvps) else None,
            "actual_pb": actual_pb,
            "target_fiscal_year": peer_fy,
            "forward_bvps": float(forward_bvps) if is_finite_number(forward_bvps) else None,
            "forward_pb": forward_pb,
            "roe": float(roe) if is_finite_number(roe) else None,
            "in_core_pool": in_core,
            "exclusion_reason": "；".join(reasons) if reasons else "",
            "note": str(peer.get("note") or ""),
        })

    return evaluated, core_pbs


def calculate_pb(inputs: dict[str, Any], forecast: dict[str, Any]) -> dict[str, Any]:
    """根据 pb_inputs.json 与 pb_forecast.json 独立计算当期 P/B、前瞻 BVPS、同业倍数与目标价。"""
    market = inputs.get("market") or {}
    price = market.get("price")
    price_valid = is_finite_number(price) and float(price) > 0
    price_val = float(price) if price_valid else None

    # 最新已披露实际普通股 BVPS（优先最新季末，否则最近年报）
    latest_interim = inputs.get("latest_interim") or {}
    annual_list = inputs.get("historical_annual") or []
    latest_annual = annual_list[-1] if annual_list else {}

    actual_source = latest_interim if is_finite_number(latest_interim.get("common_bvps")) else latest_annual
    actual_bvps = actual_source.get("common_bvps")
    actual_period = str(actual_source.get("period_label") or actual_source.get("report_date") or "")
    factor, fx_gap = trading_multiple_basis(market)

    def _trading_value(bvps):
        if not is_finite_number(bvps) or factor is None:
            return None
        return float(bvps) * factor

    actual_pb = compute_pb(price_val, _trading_value(actual_bvps))

    target_fy = int(forecast["target_fiscal_year"])
    forecast_years = [int(y) for y in forecast["forecast_years"]]
    starting = forecast.get("starting_point") or {}
    start_is_annual = bool(starting.get("is_full_year", False))
    start_equity_yi = extract_tagged(starting.get("common_equity_yi"))
    bridge_roll = None
    running_equity_yi = start_equity_yi if start_is_annual else None

    yearly_specs = forecast.get("yearly_forecast") or {}
    rolled_years: list[dict[str, Any]] = []
    for fy in forecast_years:
        spec = yearly_specs.get(str(fy)) or yearly_specs.get(fy) or {}
        if not start_is_annual:
            row = roll_common_equity_year(
                begin_equity_yi=None,
                full_year_profit_yi=None,
                dividends_yi=None,
                oci_yi=None,
                other_equity_yi=None,
                ending_shares_m=None,
                fiscal_year=fy,
            )
            row["missing_items"] = ["季度起算预测不能作为年度模型，需按完整财年重做假设"]
            row["bvps"] = None
            row["ending_common_equity_yi"] = None
        else:
            row = roll_common_equity_year(
                begin_equity_yi=running_equity_yi,
                full_year_profit_yi=extract_tagged(spec.get("model_common_net_profit_yi")),
                dividends_yi=extract_tagged(spec.get("common_dividends_yi")),
                oci_yi=extract_tagged(spec.get("common_oci_yi")),
                other_equity_yi=extract_tagged(spec.get("other_equity_changes_yi")),
                ending_shares_m=extract_tagged(spec.get("ending_common_shares_m")),
                fiscal_year=fy,
                latest_equity_yi=extract_tagged(spec.get("latest_equity_yi")),
                latest_profit_yi=extract_tagged(spec.get("latest_profit_yi")),
                latest_dividends_yi=extract_tagged(spec.get("latest_dividends_yi")),
                latest_oci_yi=extract_tagged(spec.get("latest_oci_yi")),
                latest_other_yi=extract_tagged(spec.get("latest_other_yi")),
            )
        rolled_years.append(row)
        running_equity_yi = row["ending_common_equity_yi"]

    target_roll = next((r for r in rolled_years if r["fiscal_year"] == target_fy), None)
    target_bvps = target_roll["bvps"] if target_roll else None

    # 同业验证与核心池统计
    security = inputs.get("security") or {}
    company_name = str(security.get("company") or "")
    company_code = str(security.get("code6") or security.get("ticker") or "")
    peers_evaluated, core_pbs = _evaluate_peers(
        forecast.get("peers") or [],
        target_fy,
        company=company_name,
        code=company_code,
        input_peers=inputs.get("peers") or [],
    )
    core_count = len(core_pbs)
    peer_p25 = percentile_inc(core_pbs, 0.25) if core_count >= MIN_CORE_PEERS else None
    peer_p50 = percentile_inc(core_pbs, 0.50) if core_count >= MIN_CORE_PEERS else None
    peer_p75 = percentile_inc(core_pbs, 0.75) if core_count >= MIN_CORE_PEERS else None

    # 目标倍数与情景系数（悲观 0.85x / 中性 1.00x / 乐观 1.15x）
    override = forecast.get("target_pb_override") or {}
    override_val = override.get("value") if isinstance(override, dict) else None
    has_override = is_finite_number(override_val) and float(override_val) > 0

    bear_pb: float | None = None
    neutral_pb: float | None = None
    bull_pb: float | None = None
    multiple_basis = ""

    if has_override and (core_count >= MIN_CORE_PEERS or len(core_pbs) >= 1):
        neutral_pb = float(override_val)
        bear_pb = neutral_pb * 0.85
        bull_pb = neutral_pb * 1.15
        multiple_basis = str(override.get("basis") or f"基于核心同业池（{core_count}家）的独立目标P/B判断")
    elif peer_p50 is not None and peer_p50 > 0:
        neutral_pb = float(peer_p50)
        bear_pb = neutral_pb * 0.85
        bull_pb = neutral_pb * 1.15
        multiple_basis = f"核心同业池（{core_count}家）P/B 中位数"

    # 三档估值倍数情景
    scenarios: dict[str, dict[str, Any]] = {}
    for key, label, mult in (
        ("bear", "悲观", bear_pb),
        ("neutral", "中性", neutral_pb),
        ("bull", "乐观", bull_pb),
    ):
        priced_bvps = _trading_value(target_bvps)
        tp = (mult * priced_bvps) if (mult is not None and priced_bvps is not None) else None
        up = (tp / price_val - 1.0) if (tp is not None and price_val is not None) else None
        scenarios[key] = {
            "label": label,
            "target_pb": mult,
            "target_bvps": target_bvps,
            "target_price": tp,
            "upside": up,
            "upside_note": "仅为价格差（不含股息回报）",
        }

    # 缺项收集与状态判定
    missing_items: list[str] = list(forecast.get("operating", {}).get("gaps", []))
    if fx_gap:
        missing_items.append(fx_gap)
    if not price_valid:
        missing_items.append("缺少有效估值日股价")
    if actual_bvps is None or not is_finite_number(actual_bvps) or float(actual_bvps) <= 0:
        missing_items.append("缺少已核对的最近披露普通股BVPS")
    if bridge_roll and bridge_roll["missing_items"]:
        missing_items.extend(bridge_roll["missing_items"])
    if target_roll and target_roll["missing_items"]:
        missing_items.extend(target_roll["missing_items"])
    if core_count < MIN_CORE_PEERS and not (has_override and neutral_pb is not None):
        missing_items.append(f"有效核心同业不足 {MIN_CORE_PEERS} 家（当前 {core_count} 家）")

    neutral_tp = scenarios["neutral"]["target_price"]
    neutral_up = scenarios["neutral"]["upside"]
    if neutral_tp is not None and actual_pb is not None and not missing_items:
        status = "forward_valued"
        rating = "买入" if (neutral_up is not None and neutral_up >= UPSIDE_BUY_THRESHOLD) else "观察"
    elif actual_pb is not None:
        status = "actual_only"
        rating = None
        # 当期可算但前瞻缺项时，清空三档目标价与空间
        for s in scenarios.values():
            s["target_price"] = None
            s["upside"] = None
    else:
        status = "insufficient_data"
        rating = None
        for s in scenarios.values():
            s["target_price"] = None
            s["upside"] = None

    return {
        "schema_version": SCHEMA_VERSION,
        "valuation_date": inputs.get("valuation_date", ""),
        "target_fiscal_year": target_fy,
        "forecast_years": forecast_years,
        "valuation_status": status,
        "price": price_val,
        "currency": market.get("currency", "CNY"),
        "reporting_currency": market.get("reporting_currency") or market.get("currency") or "CNY",
        "trading_currency": market.get("trading_currency") or market.get("currency") or "CNY",
        "actual": {
            "period": actual_period,
            "common_bvps": float(actual_bvps) if is_finite_number(actual_bvps) else None,
            "actual_pb": actual_pb,
            "quote_reference_pb": market.get("quote_pb"),
            "quote_reference_bvps": market.get("quote_bvps"),
        },
        "bridge_year": bridge_roll,
        "yearly_results": rolled_years,
        "peers": {
            "core_count": core_count,
            "min_core_required": MIN_CORE_PEERS,
            "p25": peer_p25,
            "p50": peer_p50,
            "p75": peer_p75,
            "multiple_basis": multiple_basis,
            "override_applied": has_override and neutral_pb is not None,
            "candidates": peers_evaluated,
        },
        "scenarios": scenarios,
        "summary": {
            "target_bvps": target_bvps,
            "target_pb": neutral_pb if status == "forward_valued" else None,
            "target_price": scenarios["neutral"]["target_price"],
            "target_price_low": scenarios["bear"]["target_price"],
            "target_price_high": scenarios["bull"]["target_price"],
            "upside": scenarios["neutral"]["upside"],
            "rating": rating,
        },
        "fx_gap": fx_gap,
        "missing_items": missing_items,
    }
