"""P/B 估值纯计算引擎。

无网络、无文件 IO、无 PE/DCF 依赖。
统一使用人民币亿元（权益/利润）与百万股（股数），BVPS = 100 * 亿元 / 百万股（元/股），
与 Excel 工作簿公式一一对应。
"""

from __future__ import annotations

import math
from typing import Any

from valuation.pb.schema import (
    MIN_CORE_PEERS,
    SCHEMA_VERSION,
    extract_tagged,
    is_finite_number,
)

UPSIDE_BUY_THRESHOLD = 0.15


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


def compute_bvps(common_equity_yi: float | None, ending_shares_m: float | None) -> float | None:
    """BVPS（元/股）= 100 * 归母普通股权益（亿元）/ 期末普通股股数（百万股）。"""
    if not (is_finite_number(common_equity_yi) and is_finite_number(ending_shares_m)):
        return None
    if common_equity_yi <= 0 or ending_shares_m <= 0:
        return None
    return 100.0 * float(common_equity_yi) / float(ending_shares_m)


def compute_pb(price: float | None, bvps: float | None) -> float | None:
    if not (is_finite_number(price) and is_finite_number(bvps)):
        return None
    if price <= 0 or bvps <= 0:
        return None
    return float(price) / float(bvps)


def _roll_single_year(
    *,
    begin_equity_yi: float | None,
    full_year_profit_yi: float | None,
    ytd_profit_yi: float | None,
    dividends_yi: float | None,
    oci_yi: float | None,
    other_equity_yi: float | None,
    ending_shares_m: float | None,
    fiscal_year: int,
    is_intra_year_start: bool,
    avg_equity_begin_yi: float | None = None,
) -> dict[str, Any]:
    missing: list[str] = []
    if not is_finite_number(begin_equity_yi):
        missing.append(f"{fiscal_year}E 起点普通股权益")
    if not is_finite_number(full_year_profit_yi):
        missing.append(f"{fiscal_year}E 归母普通股净利润")
    if is_intra_year_start and not is_finite_number(ytd_profit_yi):
        missing.append(f"{fiscal_year}E 起算期年内累计普通股利润")
    if not is_finite_number(dividends_yi):
        missing.append(f"{fiscal_year}E 普通股现金股利")
    if not is_finite_number(oci_yi):
        missing.append(f"{fiscal_year}E 归属于普通股的OCI")
    if not is_finite_number(other_equity_yi):
        missing.append(f"{fiscal_year}E 增发/回购及其他权益变动")
    if not is_finite_number(ending_shares_m) or float(ending_shares_m) <= 0:
        missing.append(f"{fiscal_year}E 期末普通股股数")

    effective_ytd = float(ytd_profit_yi) if (is_intra_year_start and is_finite_number(ytd_profit_yi)) else (
        0.0 if not is_intra_year_start else None
    )
    remaining_profit = (
        float(full_year_profit_yi) - float(effective_ytd)
        if (is_finite_number(full_year_profit_yi) and is_finite_number(effective_ytd))
        else None
    )

    ending_equity: float | None = None
    if (
        is_finite_number(begin_equity_yi)
        and is_finite_number(remaining_profit)
        and is_finite_number(dividends_yi)
        and is_finite_number(oci_yi)
        and is_finite_number(other_equity_yi)
    ):
        ending_equity = (
            float(begin_equity_yi)
            + float(remaining_profit)
            - float(dividends_yi)
            + float(oci_yi)
            + float(other_equity_yi)
        )
        if ending_equity <= 0:
            missing.append(f"{fiscal_year}E 期末普通股权益非正({ending_equity:.2f}亿元)")

    bvps = compute_bvps(ending_equity, ending_shares_m) if not missing else None
    roe_begin = avg_equity_begin_yi if is_finite_number(avg_equity_begin_yi) else begin_equity_yi
    roe: float | None = None
    if (
        is_finite_number(full_year_profit_yi)
        and is_finite_number(roe_begin)
        and is_finite_number(ending_equity)
    ):
        avg_eq = (float(roe_begin) + float(ending_equity)) / 2.0
        if avg_eq > 0:
            roe = float(full_year_profit_yi) / avg_eq

    return {
        "fiscal_year": fiscal_year,
        "period_label": f"{fiscal_year}E",
        "is_intra_year_start": is_intra_year_start,
        "begin_common_equity_yi": float(begin_equity_yi) if is_finite_number(begin_equity_yi) else None,
        "full_year_common_profit_yi": float(full_year_profit_yi) if is_finite_number(full_year_profit_yi) else None,
        "ytd_common_profit_yi": float(effective_ytd) if is_finite_number(effective_ytd) else None,
        "remaining_common_profit_yi": remaining_profit,
        "common_dividends_yi": float(dividends_yi) if is_finite_number(dividends_yi) else None,
        "common_oci_yi": float(oci_yi) if is_finite_number(oci_yi) else None,
        "other_equity_changes_yi": float(other_equity_yi) if is_finite_number(other_equity_yi) else None,
        "ending_common_equity_yi": ending_equity,
        "ending_common_shares_m": float(ending_shares_m) if is_finite_number(ending_shares_m) else None,
        "bvps": bvps,
        "roe": roe,
        "missing_items": missing,
    }


def _evaluate_peers(
    peers_forecast: list[dict[str, Any]],
    target_fiscal_year: int,
) -> tuple[list[dict[str, Any]], list[float]]:
    evaluated: list[dict[str, Any]] = []
    core_forward_pbs: list[float] = []

    for peer in peers_forecast:
        price = peer.get("price")
        actual_bvps = peer.get("actual_bvps")
        peer_fy = peer.get("target_fiscal_year")
        forward_bvps = peer.get("forward_bvps")
        if forward_bvps is None and isinstance(peer.get("equity_roll"), dict):
            roll = peer["equity_roll"]
            forward_bvps = compute_bvps(
                roll.get("ending_common_equity_yi"),
                roll.get("ending_common_shares_m"),
            )

        actual_pb = compute_pb(price, actual_bvps)
        reasons: list[str] = []
        if peer.get("excluded_reason"):
            reasons.append(str(peer["excluded_reason"]))
        if not is_finite_number(price) or float(price) <= 0:
            reasons.append("缺少有效行情股价")
        if peer_fy is not None and int(peer_fy) != int(target_fiscal_year):
            reasons.append(f"预测财年错位({peer_fy} != {target_fiscal_year})")
        if not is_finite_number(forward_bvps) or float(forward_bvps) <= 0:
            reasons.append(f"缺少{target_fiscal_year}E有效预测BVPS")
        if peer.get("date_conflict"):
            reasons.append("日期或口径冲突")

        forward_pb = compute_pb(price, forward_bvps) if not reasons else None
        in_core = bool(peer.get("eligible", True)) and not reasons and forward_pb is not None
        if in_core and forward_pb is not None:
            core_forward_pbs.append(forward_pb)

        evaluated.append({
            "ticker": peer.get("ticker", ""),
            "name": peer.get("name", ""),
            "subsector": peer.get("subsector", ""),
            "price": float(price) if is_finite_number(price) else None,
            "price_date": peer.get("price_date", ""),
            "actual_period": peer.get("actual_period", ""),
            "actual_bvps": float(actual_bvps) if is_finite_number(actual_bvps) else None,
            "actual_pb": actual_pb,
            "target_fiscal_year": peer_fy,
            "forward_bvps": float(forward_bvps) if is_finite_number(forward_bvps) else None,
            "forward_pb": forward_pb,
            "roe": float(peer["roe"]) if is_finite_number(peer.get("roe")) else None,
            "in_core_pool": in_core,
            "exclusion_reason": "；".join(reasons) if reasons else "",
            "note": peer.get("note", ""),
        })

    return evaluated, core_forward_pbs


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
    actual_pb = compute_pb(price_val, actual_bvps)

    target_fy = int(forecast["target_fiscal_year"])
    forecast_years = [int(y) for y in forecast["forecast_years"]]
    starting = forecast.get("starting_point") or {}
    start_fy = int(starting.get("fiscal_year") or target_fy)
    start_is_annual = bool(starting.get("is_full_year", False))
    start_equity_yi = extract_tagged(starting.get("common_equity_yi"))
    start_ytd_profit_yi = extract_tagged(starting.get("ytd_common_profit_yi"))

    # 跨年起算桥接（若起点是上一年季末，先滚完起算年剩余期间）
    bridge_roll: dict[str, Any] | None = None
    running_equity_yi = start_equity_yi
    if start_fy < target_fy and not start_is_annual:
        bridge_spec = forecast.get("bridge_year_forecast") or {}
        bridge_roll = _roll_single_year(
            begin_equity_yi=start_equity_yi,
            full_year_profit_yi=extract_tagged(bridge_spec.get("model_common_net_profit_yi")),
            ytd_profit_yi=start_ytd_profit_yi,
            dividends_yi=extract_tagged(bridge_spec.get("common_dividends_yi")),
            oci_yi=extract_tagged(bridge_spec.get("common_oci_yi")),
            other_equity_yi=extract_tagged(bridge_spec.get("other_equity_changes_yi")),
            ending_shares_m=extract_tagged(bridge_spec.get("ending_common_shares_m")),
            fiscal_year=start_fy,
            is_intra_year_start=True,
        )
        running_equity_yi = bridge_roll.get("ending_common_equity_yi")

    # 取最近完整年度的期末普通股权益，作为目标年 ROE 平均权益的期初值（若目标年为起算当年）
    prior_annual_equity = latest_annual.get("common_equity_yi")

    yearly_specs = forecast.get("yearly_forecast") or {}
    rolled_years: list[dict[str, Any]] = []
    for idx, fy in enumerate(forecast_years):
        spec = yearly_specs.get(str(fy)) or yearly_specs.get(fy) or {}
        is_intra = (idx == 0 and start_fy == fy and not start_is_annual)
        ytd_for_year = start_ytd_profit_yi if is_intra else 0.0
        # 归母普通股净利润：支持显式 model_common_net_profit_yi，或由一致预期 + 调整汇总
        model_profit = extract_tagged(spec.get("model_common_net_profit_yi"))
        if model_profit is None:
            consensus_p = extract_tagged(spec.get("consensus_net_profit_yi"))
            non_common_adj = extract_tagged(spec.get("non_common_profit_adjustment_yi"))
            event_adj = extract_tagged(spec.get("event_profit_adjustment_yi"))
            if is_finite_number(consensus_p):
                model_profit = (
                    float(consensus_p)
                    + (float(non_common_adj) if is_finite_number(non_common_adj) else 0.0)
                    + (float(event_adj) if is_finite_number(event_adj) else 0.0)
                )

        avg_begin = prior_annual_equity if (is_intra and is_finite_number(prior_annual_equity)) else running_equity_yi
        row = _roll_single_year(
            begin_equity_yi=running_equity_yi,
            full_year_profit_yi=model_profit,
            ytd_profit_yi=ytd_for_year,
            dividends_yi=extract_tagged(spec.get("common_dividends_yi")),
            oci_yi=extract_tagged(spec.get("common_oci_yi")),
            other_equity_yi=extract_tagged(spec.get("other_equity_changes_yi")),
            ending_shares_m=extract_tagged(spec.get("ending_common_shares_m")),
            fiscal_year=fy,
            is_intra_year_start=is_intra,
            avg_equity_begin_yi=avg_begin,
        )
        rolled_years.append(row)
        running_equity_yi = row["ending_common_equity_yi"]

    target_roll = next((r for r in rolled_years if r["fiscal_year"] == target_fy), None)
    target_bvps = target_roll["bvps"] if target_roll else None

    # 同业验证与分位数倍数
    peers_evaluated, core_pbs = _evaluate_peers(forecast.get("peers") or [], target_fy)
    core_count = len(core_pbs)
    peer_p25 = percentile_inc(core_pbs, 0.25) if core_count >= MIN_CORE_PEERS else None
    peer_p50 = percentile_inc(core_pbs, 0.50) if core_count >= MIN_CORE_PEERS else None
    peer_p75 = percentile_inc(core_pbs, 0.75) if core_count >= MIN_CORE_PEERS else None

    # 目标倍数（支持研究证据覆盖，区间按原分位相对中位数的比例跟随）
    override = forecast.get("target_pb_override") or {}
    override_val = override.get("value") if isinstance(override, dict) else None
    has_override = is_finite_number(override_val) and float(override_val) > 0

    bear_pb: float | None = None
    neutral_pb: float | None = None
    bull_pb: float | None = None
    multiple_basis = ""

    if has_override and peer_p50 and peer_p25 and peer_p75 and peer_p50 > 0:
        neutral_pb = float(override_val)
        bear_pb = neutral_pb * (peer_p25 / peer_p50)
        bull_pb = neutral_pb * (peer_p75 / peer_p50)
        multiple_basis = str(override.get("basis") or "事件与基本面独立倍数判断（区间按同业分位比例跟随）")
    elif peer_p25 is not None and peer_p50 is not None and peer_p75 is not None:
        bear_pb, neutral_pb, bull_pb = peer_p25, peer_p50, peer_p75
        multiple_basis = f"核心同业池（{core_count}家）{target_fy}E 前瞻 P/B 分位数（P25/P50/P75）"

    # 三档估值倍数情景
    scenarios: dict[str, dict[str, Any]] = {}
    for key, label, mult in (
        ("bear", "悲观", bear_pb),
        ("neutral", "中性", neutral_pb),
        ("bull", "乐观", bull_pb),
    ):
        tp = (mult * target_bvps) if (mult is not None and target_bvps is not None) else None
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
    missing_items: list[str] = []
    if not price_valid:
        missing_items.append("缺少有效估值日股价")
    if actual_bvps is None or not is_finite_number(actual_bvps) or float(actual_bvps) <= 0:
        missing_items.append("缺少已核对的最近披露普通股BVPS")
    if bridge_roll and bridge_roll["missing_items"]:
        missing_items.extend(bridge_roll["missing_items"])
    if target_roll and target_roll["missing_items"]:
        missing_items.extend(target_roll["missing_items"])
    if core_count < MIN_CORE_PEERS:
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
        "missing_items": missing_items,
    }
