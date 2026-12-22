"""P/B 盈利、普通股权益与同业前瞻 BVPS 预测生成阶段。

读取 pb_inputs.json 与 pb_research.json，生成可审核、可编辑的 pb_forecast.json。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from valuation.forecast.financial.schema import compute_bvps
from valuation.forecast.financial.schema import SCHEMA_VERSION, is_finite_number, tagged_value
from valuation.shared.io import dump_json

def _payout_ratio(annuals: list[dict[str, Any]], subsector: str = "") -> float:
    """优先用已披露的历史分派比例；没有历史时给出明示估计，不按子行业套固定答案。"""
    del subsector
    for row in reversed(annuals or []):
        profit = row.get("common_net_profit_yi")
        if not is_finite_number(profit) or profit <= 0:
            profit = row.get("parent_net_profit_yi")
        dividend = row.get("common_dividend_yi")
        if dividend is None:
            dividend = row.get("cash_dividend_yi")
        if is_finite_number(profit) and profit > 0 and is_finite_number(dividend) and dividend >= 0:
            return min(max(float(dividend) / float(profit), 0.0), 1.0)
    return 0.30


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


def roll_common_equity_year(
    *,
    begin_equity_yi: float | None,
    full_year_profit_yi: float | None,
    dividends_yi: float | None,
    oci_yi: float | None,
    other_equity_yi: float | None,
    ending_shares_m: float | None,
    fiscal_year: int,
    latest_equity_yi: float | None = None,
    latest_profit_yi: float | None = None,
    latest_dividends_yi: float | None = None,
    latest_oci_yi: float | None = None,
    latest_other_yi: float | None = None,
) -> dict[str, Any]:
    """期初仍是上一完整财年。季末余额只在累计利润和已入账变动都能分开时接入。"""
    missing: list[str] = []
    if not is_finite_number(begin_equity_yi):
        missing.append(f"{fiscal_year}E 期初普通股权益")
    if not is_finite_number(full_year_profit_yi):
        missing.append(f"{fiscal_year}E 归母普通股净利润")
    if not is_finite_number(dividends_yi):
        missing.append(f"{fiscal_year}E 普通股现金股利")
    if not is_finite_number(oci_yi):
        missing.append(f"{fiscal_year}E 归属于普通股的OCI")
    if not is_finite_number(other_equity_yi):
        missing.append(f"{fiscal_year}E 增发/回购及其他权益变动")
    if not is_finite_number(ending_shares_m) or float(ending_shares_m) <= 0:
        missing.append(f"{fiscal_year}E 期末普通股股数")

    bridge_inputs = (
        latest_equity_yi, latest_profit_yi, latest_dividends_yi, latest_oci_yi, latest_other_yi,
    )
    use_bridge = all(is_finite_number(value) for value in bridge_inputs)
    balance_note = ""
    if is_finite_number(latest_equity_yi) and not use_bridge:
        balance_note = "已有更新余额，但累计利润或已入账变动无法拆分，未把缺失累计数当零，仍从期初按全年变动滚动"
    ending_equity = None
    ytd_profit = float(latest_profit_yi) if use_bridge else 0.0
    if not missing:
        if use_bridge:
            ending_equity = (
                float(latest_equity_yi)
                + (float(full_year_profit_yi) - float(latest_profit_yi))
                - (float(dividends_yi) - float(latest_dividends_yi))
                + (float(oci_yi) - float(latest_oci_yi))
                + (float(other_equity_yi) - float(latest_other_yi))
            )
            balance_note = "季末普通股权益加上季末之后的利润、股利、OCI 和其他权益变动"
        else:
            ending_equity = (
                float(begin_equity_yi)
                + float(full_year_profit_yi)
                - float(dividends_yi)
                + float(oci_yi)
                + float(other_equity_yi)
            )
        if ending_equity <= 0:
            missing.append(f"{fiscal_year}E 期末普通股权益非正({ending_equity:.2f}亿元)")
            ending_equity = None
    bvps = compute_bvps(ending_equity, ending_shares_m) if not missing else None
    roe = None
    if (
        is_finite_number(full_year_profit_yi)
        and is_finite_number(begin_equity_yi)
        and is_finite_number(ending_equity)
    ):
        average = (float(begin_equity_yi) + float(ending_equity)) / 2.0
        if average > 0:
            roe = float(full_year_profit_yi) / average
    profit = float(full_year_profit_yi) if is_finite_number(full_year_profit_yi) else None
    return {
        "fiscal_year": fiscal_year,
        "period_label": f"{fiscal_year}E",
        "is_intra_year_start": False,
        "begin_common_equity_yi": float(begin_equity_yi) if is_finite_number(begin_equity_yi) else None,
        "full_year_common_profit_yi": profit,
        "ytd_common_profit_yi": ytd_profit,
        "remaining_common_profit_yi": None if profit is None else profit - ytd_profit,
        "common_dividends_yi": float(dividends_yi) if is_finite_number(dividends_yi) else None,
        "common_oci_yi": float(oci_yi) if is_finite_number(oci_yi) else None,
        "other_equity_changes_yi": float(other_equity_yi) if is_finite_number(other_equity_yi) else None,
        "ending_common_equity_yi": ending_equity,
        "ending_common_shares_m": float(ending_shares_m) if is_finite_number(ending_shares_m) else None,
        "bvps": bvps,
        "roe": roe,
        "missing_items": missing,
        "balance_note": balance_note,
    }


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

    base = annuals[-1] if annuals else {}
    blank = {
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
        "note": "",
    }
    if not is_finite_number(base.get("common_equity_yi")):
        return {**blank, "excluded_reason": "缺少上一完整财年普通股权益"}
    last_fy = int(base.get("fiscal_year") or target_fy - 1)
    if last_fy >= target_fy:
        return {**blank, "excluded_reason": "已披露年报不早于目标财年"}
    consensus_all = peer.get("consensus_forecast") or {}
    ending_sh = base.get("ending_shares_m") or market.get("total_shares_m")
    share_reference = (interim or {}).get("forecast_share_reference") or base.get("forecast_share_reference")
    if share_reference:
        ending_sh = share_reference["shares_m"]
    non_common_ratio, _ = _estimate_non_common_ratio(annuals)
    payout = _payout_ratio(annuals, subsector)
    equity = float(base["common_equity_yi"])
    rolled = None
    full_common_profit = None
    div_yi = None
    inst_cnt = 0
    path: dict[str, float] = {}
    for year in range(last_fy + 1, target_fy + 1):
        consensus = consensus_all.get(str(year)) or {}
        cons_pnp = consensus.get("parent_net_profit_median_yi")
        if not is_finite_number(cons_pnp):
            return {**blank, "excluded_reason": f"缺少 {year}E 机构盈利一致预期"}
        inst_cnt = consensus.get("institution_count", 0) or inst_cnt
        full_common_profit = float(cons_pnp) * (1.0 - non_common_ratio)
        div_yi = max(0.0, full_common_profit * payout)
        rolled = roll_common_equity_year(
            begin_equity_yi=equity,
            full_year_profit_yi=full_common_profit,
            dividends_yi=div_yi,
            oci_yi=0.0,
            other_equity_yi=0.0,
            ending_shares_m=float(ending_sh) if is_finite_number(ending_sh) else None,
            fiscal_year=year,
        )
        if rolled["ending_common_equity_yi"] is None:
            return {**blank, "excluded_reason": f"{year}E 预测期末普通股权益或股数无效"}
        equity = float(rolled["ending_common_equity_yi"])
        path[f"{year}E"] = round(equity, 4)
    fwd_bvps = rolled["bvps"] if rolled else None
    return {
        **blank,
        "forward_bvps": round(fwd_bvps, 4) if fwd_bvps is not None else None,
        "roe": round(rolled["roe"], 4) if rolled and rolled["roe"] is not None else actual_roe,
        "eligible": fwd_bvps is not None and not rolled["missing_items"],
        "excluded_reason": "" if fwd_bvps is not None else "预测期末普通股权益或股数无效",
        "note": (
            f"{inst_cnt}家机构一致预期逐年滚动；起点{base.get('period_label', '')}；"
            f"分红率假设{payout:.0%}"
            + (f"；{actual_period}仅作当期对照" if interim else "")
            + (f"；{share_reference['basis']}" if share_reference else "")
        ),
        "equity_roll": {
            "start_common_equity_yi": round(float(base["common_equity_yi"]), 4),
            "full_year_common_profit_yi": round(full_common_profit, 4) if full_common_profit is not None else None,
            "ytd_common_profit_yi": 0.0,
            "remaining_dividends_yi": round(div_yi, 4) if div_yi is not None else None,
            "ending_common_equity_yi": round(equity, 4),
            "ending_common_shares_m": rolled["ending_common_shares_m"] if rolled else None,
            "by_year": path,
        },
    }


_INTERIM_MARKS = ("中期", "半年度", "中报", "中報", "半年报", "半年報")
_INSTALLMENT_MARKS = ("末期", "年终", "年終")


def _is_interim_dividend(title: str) -> bool:
    return any(word in str(title or "") for word in _INTERIM_MARKS)


def _is_full_year_scheme(title: str) -> bool:
    text = str(title or "")
    if _is_interim_dividend(text) or any(word in text for word in _INSTALLMENT_MARKS):
        return False
    return any(word in text for word in ("年度", "全年"))


def _selected_dividends(events: list[dict[str, Any]], target_fy: int) -> list[dict[str, Any]]:
    """同一确认年的不同方案分开保留。已经记进权益余额的派息不再扣一次。"""
    chosen = []
    for event in events:
        if (
            event.get("category") == "dividend"
            and event.get("in_baseline") != "actual_reflected"
            and event.get("status") in {"approved", "executed"}
            and is_finite_number(event.get("dividend_per_share_yuan"))
            and int(event.get("applicable_fiscal_year") or 0) == target_fy
        ):
            chosen.append(event)
    return chosen


def _disclosed_dividend(
    events: list[dict[str, Any]], shares_m: float | None,
) -> tuple[float | None, bool, list[str]]:
    if not events or not is_finite_number(shares_m):
        return None, False, []
    full = [event for event in events if _is_full_year_scheme(event.get("title"))]
    group = full if full else events
    total = round(sum(float(event["dividend_per_share_yuan"]) * float(shares_m) / 100.0 for event in group), 4)
    refs = [str(event["event_id"]) for event in group if event.get("event_id")]
    return total, not bool(full), refs


def cash_dividend(
    *,
    model_profit: float | None,
    payout: float,
    disclosed_yi: float | None,
    interim: bool,
) -> tuple[float | None, str, str, float | None]:
    """返回股利金额、标记、依据和分红率。中期已公告部分之外才用分红率估计未覆盖金额。"""
    payout_amount = max(0.0, float(model_profit) * payout) if is_finite_number(model_profit) else None
    if disclosed_yi is not None and not interim:
        return disclosed_yi, "actual", "已确认的全年普通股现金股利，不再叠加分红率", None
    if disclosed_yi is not None and interim:
        if payout_amount is None:
            return disclosed_yi, "actual", "已确认中期股利；全年利润未定，暂不估计未覆盖部分", None
        rest = max(0.0, payout_amount - disclosed_yi)
        amount = round(disclosed_yi + rest, 4)
        if rest:
            return amount, "estimated", "中期已公告股利加上按分红率估计的未覆盖部分，不把全年分红率再加一遍", payout
        return amount, "actual", "中期已公告股利已覆盖按分红率估计的全年金额", None
    if payout_amount is not None:
        return payout_amount, "estimated", f"缺少已核实全年分红方案，按历史分派或建模估计分红率 {payout:.0%} 估算该财年普通股现金股利", payout
    return None, "missing", "缺少盈利预测，暂无法估算现金股利", None


def resolve_forecast_shares(
    *,
    annual_shares,
    annual_date: str,
    interim_shares,
    interim_date: str,
    quote_shares,
    quote_date: str,
) -> tuple[float | None, str, float | None]:
    """期末股数取估值日前最新同口径股本。明确的非正数不回退。行情晚于报告时只改股数。"""
    chosen = None
    chosen_date = ""
    basis = ""
    if is_finite_number(annual_shares) and float(annual_shares) > 0:
        chosen = float(annual_shares)
        chosen_date = str(annual_date or "")[:10]
        basis = "最近完整财年期末股本"
    if interim_shares is not None and is_finite_number(interim_shares) and str(interim_date or "")[:10] >= chosen_date:
        if float(interim_shares) <= 0:
            return None, "期末股本非正，不回退", None
        chosen = float(interim_shares)
        chosen_date = str(interim_date or "")[:10]
        basis = "最新报告期末股本"
    gap = None
    quote_day = str(quote_date or "")[:10]
    if (
        is_finite_number(quote_shares)
        and float(quote_shares) > 0
        and quote_day
        and chosen_date
        and quote_day > chosen_date
        and float(quote_shares) != chosen
    ):
        gap = float(quote_shares) - float(chosen)
        chosen = float(quote_shares)
        basis = "行情总股本晚于报告，只更新股数，未把未核实的差额计入权益"
    elif chosen is None and is_finite_number(quote_shares) and float(quote_shares) > 0:
        chosen = float(quote_shares)
        basis = "行情总股本"
    return chosen, basis, gap


def _bridge_components(interim: dict[str, Any] | None) -> dict[str, float] | None:
    if not interim:
        return None
    mapping = (
        ("latest_equity_yi", "common_equity_yi"),
        ("latest_profit_yi", "common_net_profit_yi"),
        ("latest_dividends_yi", "recognized_dividends_yi"),
        ("latest_oci_yi", "recognized_oci_yi"),
        ("latest_other_yi", "recognized_other_yi"),
    )
    values = {name: interim.get(source) for name, source in mapping}
    if not all(is_finite_number(value) for value in values.values()):
        return None
    return {name: float(value) for name, value in values.items()}


def build_pb_forecast(
    *,
    pb_inputs: dict[str, Any],
    pb_research: dict[str, Any],
    earnings: dict[str, Any],
    run_dir: Path,
) -> dict[str, Any]:
    """根据 pb_inputs.json 与 pb_research.json 生成 pb_forecast.json。"""
    sec = pb_inputs["security"]
    subsector = sec.get("subsector") or sec["sector"]
    target_fy = int(pb_inputs["target_fiscal_year"])
    forecast_years = [int(y) for y in pb_inputs["forecast_years"]]
    annuals = pb_inputs.get("historical_annual") or []
    market = pb_inputs.get("market") or {}
    consensus = pb_inputs.get("consensus_forecast") or {}

    start_rec = annuals[-1] if annuals else {}
    start_fy = int(start_rec.get("fiscal_year") or (target_fy - 1))
    start_period_label = str(start_rec.get("period_label") or "")
    start_eq = start_rec.get("common_equity_yi")
    interim = pb_inputs.get("latest_interim") or {}
    base_shares_m, share_basis, share_gap = resolve_forecast_shares(
        annual_shares=start_rec.get("ending_shares_m"),
        annual_date=str(start_rec.get("report_date") or ""),
        interim_shares=interim.get("ending_shares_m"),
        interim_date=str(interim.get("report_date") or ""),
        quote_shares=market.get("total_shares_m"),
        quote_date=str(market.get("valuation_date") or "")[:10],
    )
    if share_basis != "期末股本非正，不回退" and base_shares_m is None:
        base_shares_m = start_rec.get("ending_shares_m") or market.get("total_shares_m")
        share_basis = share_basis or "沿用最近已披露股本"
    share_reference = interim.get("forecast_share_reference") or start_rec.get("forecast_share_reference")
    if share_reference:
        base_shares_m = share_reference["shares_m"]
        share_basis = share_reference["basis"]
        share_gap = None
    bridge = _bridge_components(interim)

    non_common_ratio, non_common_basis = _estimate_non_common_ratio(annuals)
    payout = _payout_ratio(annuals, subsector)

    # 提取研究阶段已核实的增量调整（按财年汇总）
    quant_by_fy: dict[int, list[dict[str, Any]]] = {}
    for adj in pb_research.get("quantified_adjustments") or []:
        if isinstance(adj, dict) and adj.get("applicable_fiscal_year"):
            fy_key = int(adj["applicable_fiscal_year"])
            quant_by_fy.setdefault(fy_key, []).append(adj)

    dividend_events = _selected_dividends(pb_research.get("events") or [], target_fy)

    embedded_events = {ref for line in earnings["lines"] for ref in line["evidence"]}
    yearly_forecast: dict[str, dict[str, Any]] = {}
    for fy in forecast_years:
        c_rec = consensus.get(str(fy)) or {}
        cons_pnp = c_rec.get("parent_net_profit_median_yi")
        inst_cnt = c_rec.get("institution_count", 0)

        independent = earnings["annual"].get(str(fy), {}).get("parent_net_profit_yi")
        non_common_adj = (
            -float(independent) * non_common_ratio
            if is_finite_number(independent)
            else None
        )

        event_profit_adj = 0.0
        event_refs: list[str] = []
        for adj in quant_by_fy.get(fy, []):
            if adj.get("event_id") in embedded_events:
                continue
            if adj.get("impact_target") == "common_net_profit" and is_finite_number(adj.get("amount_yi")):
                event_profit_adj += float(adj["amount_yi"])
                if adj.get("event_id"):
                    event_refs.append(adj["event_id"])

        model_profit = (
            float(independent) + float(non_common_adj or 0.0) + event_profit_adj
            if is_finite_number(independent)
            else None
        )

        disclosed = None
        interim_dividend = False
        div_refs: list[str] = []
        if fy == target_fy:
            disclosed, interim_dividend, div_refs = _disclosed_dividend(dividend_events, base_shares_m)
        div_val, div_tag, div_basis, dividend_ratio = cash_dividend(
            model_profit=model_profit, payout=payout, disclosed_yi=disclosed, interim=interim_dividend,
        )

        yearly_forecast[str(fy)] = {
            "fiscal_year": fy,
            "non_common_ratio": non_common_ratio,
            "dividend_ratio": dividend_ratio,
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
                basis="研究阶段已核实增量事件汇总" if event_refs else "已计入经营预测的事件不重复调整",
                event_refs=event_refs,
            ),
            "model_common_net_profit_yi": tagged_value(
                model_profit,
                "derived" if model_profit is not None else "missing",
                basis="经营预测归母净利润 + 非普通股口径调整 + 研究事件增量",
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
                basis=(share_basis or "假设期末普通股股数与最新已披露股本保持一致")
                + (f"；行情比报告多 {share_gap:.0f} 百万股，未计入权益" if is_finite_number(share_gap) else ""),
            ),
        }
        if fy == forecast_years[0] and bridge:
            for key, value in bridge.items():
                yearly_forecast[str(fy)][key] = tagged_value(
                    value, "actual", basis="季末已入账，只滚季末之后的剩余变动",
                )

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
            "is_full_year": True,
            "report_type": "A",
            "common_equity_yi": tagged_value(
                start_eq,
                start_rec.get("common_equity_tag", "actual") if is_finite_number(start_eq) else "missing",
                basis=start_rec.get("common_equity_basis", "上一完整财年期末普通股权益"),
            ),
            "ytd_common_profit_yi": tagged_value(
                0.0,
                "estimated",
                basis="年度模型不扣减季报累计利润",
            ),
        },
        "operating": earnings,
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
