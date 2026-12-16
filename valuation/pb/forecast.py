"""P/B 盈利、普通股权益与同业前瞻 BVPS 预测生成阶段。

读取 pb_inputs.json 与 pb_research.json，生成可审核、可编辑的 pb_forecast.json。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from valuation.pb.calculate import compute_bvps
from valuation.pb.schema import SCHEMA_VERSION, is_finite_number, tagged_value
from valuation.shared.io import dump_json

# 各金融子行业默认保守现金分红率（仅在无直接公告分红方案时，结合历史分红政策作明示估计）
_DEFAULT_PAYOUT_RATIO: dict[str, float] = {
    "state_owned_bank": 0.30,
    "joint_stock_bank": 0.30,
    "regional_bank": 0.25,
    "bank": 0.30,
    "life_insurance": 0.30,
    "p_and_c_insurance": 0.35,
    "comprehensive_insurance": 0.30,
    "broker": 0.35,
}


def _estimate_non_common_ratio(annuals: list[dict[str, Any]]) -> tuple[float, str]:
    """根据最近历史年度核对非普通股分派占归母净利润的比例。"""
    for row in reversed(annuals):
        pnp = row.get("parent_net_profit_yi")
        dist = row.get("non_common_distribution_yi")
        if is_finite_number(pnp) and pnp > 0 and is_finite_number(dist) and dist >= 0:
            ratio = dist / pnp
            return ratio, f"参照 {row['period_label']} 优先股/永续债分派占归母净利润比例 ({ratio:.2%})"
    # 若报表存在权益端其他权益工具但未反推出历史分派，按 4.0% 票息率估算
    for row in reversed(annuals):
        oei = row.get("other_equity_instruments_yi")
        pnp = row.get("parent_net_profit_yi")
        if is_finite_number(oei) and oei > 0 and is_finite_number(pnp) and pnp > 0:
            est_dist = oei * 0.04
            ratio = min(est_dist / pnp, 0.20)
            return ratio, f"按权益端其他权益工具余额 {oei:.2f} 亿元×4.0% 票息率估算非普通股分派"
    return 0.0, "报表未见非普通股权益工具，非普通股分派为 0"


def _estimate_remaining_year_dividend_fraction(start_report_type: str, is_full_year: bool) -> float:
    """估算起算点至年末期间在权益表确认的现金股利比例。

    A 股年度分红通常在次年 Q2（股东大会通过后）计入权益；
    若起算点为 Q3（9 月 30 日），年度分红已反映在 Q3 期初权益中，余季仅计已披露的中期分红或 0。
    """
    if is_full_year:
        return 1.0
    if start_report_type == "Q3":
        return 0.0
    if start_report_type == "H1":
        return 0.25
    if start_report_type == "Q1":
        return 1.0
    return 0.0


def _roll_peer_forward_bvps(
    peer: dict[str, Any],
    target_fy: int,
    subsector: str,
) -> dict[str, Any]:
    """用与标的完全相同的普通股权益滚动法估算同业目标财年预测 BVPS。"""
    market = peer.get("market") or {}
    price = market.get("price")
    price_date = market.get("valuation_date", "")
    annuals = peer.get("historical_annual") or []
    interim = peer.get("latest_interim")
    latest_actual = interim if (interim and is_finite_number(interim.get("common_bvps"))) else (
        annuals[-1] if annuals else None
    )

    actual_bvps = latest_actual.get("common_bvps") if latest_actual else None
    actual_period = latest_actual.get("period_label", "") if latest_actual else ""
    actual_roe = (annuals[-1].get("roe") if annuals else None) or (
        latest_actual.get("roe") if latest_actual else None
    )

    consensus = (peer.get("consensus_forecast") or {}).get(str(target_fy)) or {}
    cons_pnp = consensus.get("parent_net_profit_median_yi")
    inst_cnt = consensus.get("institution_count", 0)

    if not latest_actual or not is_finite_number(latest_actual.get("common_equity_yi")):
        return {
            "ticker": peer["ticker"],
            "name": peer["name"],
            "subsector": peer.get("subsector", subsector),
            "price": price,
            "price_date": price_date,
            "actual_period": actual_period,
            "actual_bvps": actual_bvps,
            "target_fiscal_year": target_fy,
            "forward_bvps": None,
            "roe": actual_roe,
            "eligible": False,
            "excluded_reason": "缺少同业最新普通股权益数据",
            "note": "",
        }

    if not is_finite_number(cons_pnp):
        return {
            "ticker": peer["ticker"],
            "name": peer["name"],
            "subsector": peer.get("subsector", subsector),
            "price": price,
            "price_date": price_date,
            "actual_period": actual_period,
            "actual_bvps": actual_bvps,
            "target_fiscal_year": target_fy,
            "forward_bvps": None,
            "roe": actual_roe,
            "eligible": False,
            "excluded_reason": f"缺少 {target_fy}E 机构盈利一致预期",
            "note": "",
        }

    start_eq = float(latest_actual["common_equity_yi"])
    ending_sh = latest_actual.get("ending_shares_m") or market.get("total_shares_m")
    non_common_ratio, _ = _estimate_non_common_ratio(annuals)
    full_common_profit = float(cons_pnp) * (1.0 - non_common_ratio)

    is_intra = bool(interim and int(interim.get("fiscal_year") or 0) == target_fy)
    ytd_profit = (
        float(interim["common_net_profit_yi"])
        if (is_intra and is_finite_number(interim.get("common_net_profit_yi")))
        else (0.0 if not is_intra else None)
    )
    if ytd_profit is None:
        return {
            "ticker": peer["ticker"],
            "name": peer["name"],
            "subsector": peer.get("subsector", subsector),
            "price": price,
            "price_date": price_date,
            "actual_period": actual_period,
            "actual_bvps": actual_bvps,
            "target_fiscal_year": target_fy,
            "forward_bvps": None,
            "roe": actual_roe,
            "eligible": False,
            "excluded_reason": f"缺少 {actual_period} 年内累计普通股利润",
            "note": "",
        }

    rem_profit = full_common_profit - ytd_profit
    payout = _DEFAULT_PAYOUT_RATIO.get(subsector, 0.30)
    div_frac = _estimate_remaining_year_dividend_fraction(
        str(interim.get("report_type", "")) if is_intra else "",
        is_full_year=not is_intra,
    )
    div_yi = max(0.0, full_common_profit * payout * div_frac)
    end_eq = start_eq + rem_profit - div_yi
    fwd_bvps = compute_bvps(end_eq, ending_sh)

    # 目标财年普通股 ROE
    prior_eq = annuals[-1].get("common_equity_yi") if annuals else start_eq
    fwd_roe = None
    if is_finite_number(prior_eq) and (float(prior_eq) + end_eq) > 0:
        fwd_roe = full_common_profit / ((float(prior_eq) + end_eq) / 2.0)

    return {
        "ticker": peer["ticker"],
        "name": peer["name"],
        "subsector": peer.get("subsector", subsector),
        "price": price,
        "price_date": price_date,
        "actual_period": actual_period,
        "actual_bvps": actual_bvps,
        "target_fiscal_year": target_fy,
        "forward_bvps": round(fwd_bvps, 4) if fwd_bvps is not None else None,
        "roe": round(fwd_roe, 4) if fwd_roe is not None else actual_roe,
        "eligible": fwd_bvps is not None,
        "excluded_reason": "" if fwd_bvps is not None else "预测期末普通股权益或股数无效",
        "note": f"{inst_cnt}家机构一致预期滚动；起点{actual_period}；分红率假设{payout:.0%}",
        "equity_roll": {
            "start_common_equity_yi": round(start_eq, 4),
            "full_year_common_profit_yi": round(full_common_profit, 4),
            "ytd_common_profit_yi": round(ytd_profit, 4),
            "remaining_dividends_yi": round(div_yi, 4),
            "ending_common_equity_yi": round(end_eq, 4),
            "ending_common_shares_m": round(float(ending_sh), 4) if is_finite_number(ending_sh) else None,
        },
    }


def build_pb_forecast(
    *,
    pb_inputs: dict[str, Any],
    pb_research: dict[str, Any],
    run_dir: Path,
) -> dict[str, Any]:
    """根据 pb_inputs.json 与 pb_research.json 生成 pb_forecast.json。"""
    sec = pb_inputs["security"]
    subsector = sec.get("subsector") or sec.get("sector") or "bank"
    target_fy = int(pb_inputs["target_fiscal_year"])
    forecast_years = [int(y) for y in pb_inputs["forecast_years"]]
    annuals = pb_inputs.get("historical_annual") or []
    interim = pb_inputs.get("latest_interim")
    market = pb_inputs.get("market") or {}
    consensus = pb_inputs.get("consensus_forecast") or {}

    # 确定起算点（优先最新已披露季末，其次最近完整年报）
    use_interim = bool(interim and is_finite_number(interim.get("common_equity_yi")))
    start_rec = interim if use_interim else (annuals[-1] if annuals else {})
    start_fy = int(start_rec.get("fiscal_year") or target_fy)
    start_is_full_year = not use_interim
    start_report_type = str(start_rec.get("report_type") or ("A" if start_is_full_year else ""))
    start_period_label = str(start_rec.get("period_label") or "")

    start_eq = start_rec.get("common_equity_yi")
    start_ytd = start_rec.get("common_net_profit_yi") if use_interim else 0.0
    base_shares_m = start_rec.get("ending_shares_m") or market.get("total_shares_m")

    non_common_ratio, non_common_basis = _estimate_non_common_ratio(annuals)
    payout = _DEFAULT_PAYOUT_RATIO.get(subsector, 0.30)

    # 提取研究阶段已核实的增量调整（按财年汇总）
    quant_by_fy: dict[int, list[dict[str, Any]]] = {}
    for adj in pb_research.get("quantified_adjustments") or []:
        if isinstance(adj, dict) and adj.get("applicable_fiscal_year"):
            fy_key = int(adj["applicable_fiscal_year"])
            quant_by_fy.setdefault(fy_key, []).append(adj)

    # 检查是否存在起算后尚未入账的中期分红公告
    post_start_dps: float | None = None
    post_start_div_refs: list[str] = []
    for evt in pb_research.get("events") or []:
        if (
            evt.get("category") == "dividend"
            and evt.get("in_baseline") != "actual_reflected"
            and evt.get("status") in {"approved", "executed"}
            and is_finite_number(evt.get("dividend_per_share_yuan"))
            and int(evt.get("applicable_fiscal_year") or 0) == target_fy
        ):
            post_start_dps = float(evt["dividend_per_share_yuan"])
            post_start_div_refs.append(evt["event_id"])
            break

    yearly_forecast: dict[str, dict[str, Any]] = {}
    for idx, fy in enumerate(forecast_years):
        c_rec = consensus.get(str(fy)) or {}
        cons_pnp = c_rec.get("parent_net_profit_median_yi")
        inst_cnt = c_rec.get("institution_count", 0)

        non_common_adj = (
            -round(float(cons_pnp) * non_common_ratio, 4)
            if is_finite_number(cons_pnp)
            else None
        )

        event_profit_adj = 0.0
        event_refs: list[str] = []
        for adj in quant_by_fy.get(fy, []):
            if adj.get("impact_target") == "common_net_profit" and is_finite_number(adj.get("amount_yi")):
                event_profit_adj += float(adj["amount_yi"])
                if adj.get("event_id"):
                    event_refs.append(adj["event_id"])

        model_profit = (
            round(float(cons_pnp) + float(non_common_adj or 0.0) + event_profit_adj, 4)
            if is_finite_number(cons_pnp)
            else None
        )

        # 现金股利：首年若为季末起算，按剩余期间确认规则或公告中期分红；次年及以后按全年分红政策估计
        is_intra_first = (idx == 0 and start_fy == fy and not start_is_full_year)
        if is_intra_first and post_start_dps is not None and is_finite_number(base_shares_m):
            div_val = round(post_start_dps * float(base_shares_m) / 100.0, 4)
            div_tag = "actual"
            div_basis = f"公告每股现金分红 {post_start_dps:.4f} 元 × 期末普通股股数"
            div_refs = post_start_div_refs
        elif model_profit is not None:
            div_frac = _estimate_remaining_year_dividend_fraction(start_report_type, not is_intra_first)
            div_val = round(max(0.0, model_profit * payout * div_frac), 4)
            div_tag = "estimated"
            div_basis = (
                f"起算点 {start_period_label} 已过年度分红除权期，余季无新确认分红假设为 0"
                if (is_intra_first and div_frac == 0.0)
                else f"按行业常态现金分红率 {payout:.0%}（区间确认系数 {div_frac:.0%}）估计"
            )
            div_refs = []
        else:
            div_val = None
            div_tag = "missing"
            div_basis = "缺少盈利预测，暂无法估算现金股利"
            div_refs = []

        yearly_forecast[str(fy)] = {
            "fiscal_year": fy,
            "consensus_institution_count": inst_cnt,
            "consensus_net_profit_yi": tagged_value(
                cons_pnp,
                "actual" if is_finite_number(cons_pnp) else "missing",
                basis=f"截至估值日 {inst_cnt} 家机构盈利预测中位数" if is_finite_number(cons_pnp) else "缺少机构一致预期",
                source="getStockProfitForecast",
            ),
            "non_common_profit_adjustment_yi": tagged_value(
                non_common_adj,
                "derived" if non_common_adj is not None else "missing",
                basis=non_common_basis,
            ),
            "event_profit_adjustment_yi": tagged_value(
                event_profit_adj,
                "derived" if event_refs else "estimated",
                basis="研究阶段已核实增量事件汇总" if event_refs else "经核对近期公告与研报，无须在一致预期外重复调整",
                event_refs=event_refs,
            ),
            "model_common_net_profit_yi": tagged_value(
                model_profit,
                "derived" if model_profit is not None else "missing",
                basis="一致预期归母净利润 + 非普通股口径调整 + 研究事件增量",
                event_refs=event_refs,
            ),
            "common_dividends_yi": tagged_value(
                div_val,
                div_tag,
                basis=div_basis,
                event_refs=div_refs,
            ),
            "common_oci_yi": tagged_value(
                0.0,
                "estimated",
                basis="基准情景明示假设普通股OCI变动为 0（利率与金融资产重估波动在风险区提示）",
            ),
            "other_equity_changes_yi": tagged_value(
                0.0,
                "estimated",
                basis="基准情景假设无未披露的增发/回购/转股等普通股资本变动",
            ),
            "ending_common_shares_m": tagged_value(
                round(float(base_shares_m), 4) if is_finite_number(base_shares_m) else None,
                "estimated" if is_finite_number(base_shares_m) else "missing",
                basis="假设期末普通股股数与最新已披露股本保持一致（无已核准未实施股本变动）",
            ),
        }

    peers_forecast = [
        _roll_peer_forward_bvps(peer, target_fy, subsector)
        for peer in (pb_inputs.get("peers") or [])
    ]

    payload = {
        "schema_version": SCHEMA_VERSION,
        "valuation_date": pb_inputs["valuation_date"],
        "target_fiscal_year": target_fy,
        "forecast_years": forecast_years,
        "starting_point": {
            "period_label": start_period_label,
            "report_date": start_rec.get("report_date", ""),
            "fiscal_year": start_fy,
            "is_full_year": start_is_full_year,
            "report_type": start_report_type,
            "common_equity_yi": tagged_value(
                start_eq,
                start_rec.get("common_equity_tag", "actual") if is_finite_number(start_eq) else "missing",
                basis=start_rec.get("common_equity_basis", "最新已披露普通股权益"),
            ),
            "ytd_common_profit_yi": tagged_value(
                start_ytd,
                "actual" if is_finite_number(start_ytd) else "missing",
                basis="最新季末年内累计普通股净利润" if use_interim else "年度起点已入账利润为 0",
            ),
        },
        "yearly_forecast": yearly_forecast,
        "peers": peers_forecast,
        "target_pb_override": {
            "value": None,
            "basis": "",
            "event_refs": [],
        },
    }
    dump_json(run_dir / "pb_forecast.json", payload)
    return payload
