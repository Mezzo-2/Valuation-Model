"""P/B 财务与同业取数及普通股口径规范化。

完全独立于 valuation.financial_data（不导入通用工业企业科目校验），
直接通过 ComeinClient 取行情、BS/IS/indicators、财务快照与机构盈利预测。
"""

from __future__ import annotations

from valuation.shared.io import evidence_dir

import re
from datetime import date, datetime
from pathlib import Path
from statistics import median
from typing import Any

from valuation.financial_data.common_equity import (
    first_present,
    resolve_common_equity,
    resolve_common_profit,
    resolve_ending_shares,
    shares_from_market_cap,
)
from valuation.financial_data.fiscal import align_forecast_window, fiscal_period_ends, fiscal_year_of, year_end_of
from valuation.financial_data.latest import select_fields
from valuation.routing import canonical_a_full_code, listing_market, parse_a_share_code
from valuation.forecast.financial.schema import SCHEMA_VERSION, is_finite_number
from valuation.shared.io import dump_json, load_json, logs_dir

YUAN_PER_YI = 100_000_000.0
SHARES_PER_MILLION = 1_000_000.0

_ASSET_EQUITY_INSTRUMENT_NAMES = frozenset({
    "其他权益工具投资",
    "其他非流动金融资产",
})


def parse_plain_number(raw: Any) -> float | None:
    """将接口返回的数字或带单位/逗号的字符串解析为浮点数（原始数值，不做亿元换算）。"""
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        return float(raw) if is_finite_number(raw) else None
    text = str(raw).strip()
    if not text or text in {"-", "--", "N/A", "null", "None", "nan"}:
        return None
    text = text.replace(",", "").replace(" ", "")
    is_pct = text.endswith("%")
    if is_pct:
        text = text[:-1]
    mult = 1.0
    if text.endswith("万亿"):
        mult = 1e12
        text = text[:-2]
    elif text.endswith("亿"):
        mult = 1e8
        text = text[:-1]
    elif text.endswith("万"):
        mult = 1e4
        text = text[:-1]
    elif text.endswith("元"):
        text = text[:-1]
    elif text.endswith("股"):
        text = text[:-1]
    try:
        val = float(text) * mult
    except ValueError:
        return None
    if is_pct:
        val /= 100.0
    return val if is_finite_number(val) else None


def parse_amount_yi(raw: Any) -> float | None:
    """将金额字段规范为亿元（若原值绝对值 > 1e5 且无单位，默认原单位为元并除以 1e8）。"""
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, str):
        s = raw.strip().replace(",", "")
        if s.endswith("亿元") or s.endswith("亿"):
            num = parse_plain_number(s.replace("亿元", "").replace("亿", ""))
            return num
        if s.endswith("万元") or s.endswith("万"):
            num = parse_plain_number(s.replace("万元", "").replace("万", ""))
            return (num / 1e4) if num is not None else None
        if s.endswith("百万元"):
            num = parse_plain_number(s.replace("百万元", ""))
            return (num / 100.0) if num is not None else None
    val = parse_plain_number(raw)
    if val is None:
        return None
    if abs(val) > 1e5:
        return val / YUAN_PER_YI
    return val


def parse_shares_million(raw: Any) -> float | None:
    """将股数字段规范为百万股（若原值 > 1e6，默认原单位为股并除以 1e6）。"""
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, str):
        s = raw.strip().replace(",", "")
        if re.fullmatch(r"[+-]?[\d.]+股", s):
            return float(s[:-1]) / SHARES_PER_MILLION
        if s.endswith("亿股") or s.endswith("亿"):
            num = parse_plain_number(s.replace("亿股", "").replace("亿", ""))
            return (num * 100.0) if num is not None else None
        if s.endswith("万股") or s.endswith("万"):
            num = parse_plain_number(s.replace("万股", "").replace("万", ""))
            return (num / 100.0) if num is not None else None
    val = parse_plain_number(raw)
    if val is None:
        return None
    if val > 1e6:
        return val / SHARES_PER_MILLION
    return val


def parse_iso_date(raw: Any) -> str:
    text = str(raw or "").strip()
    m = re.search(r"(\d{4}-\d{2}-\d{2})", text)
    if m:
        return m.group(1)
    m2 = re.search(r"(\d{4})(\d{2})(\d{2})", text)
    if m2:
        return f"{m2.group(1)}-{m2.group(2)}-{m2.group(3)}"
    return ""


def determine_target_fiscal_year(valuation_date_str: str) -> int:
    """目标列是估值日所在、尚未结束的财年，不固定为预测第一列。"""
    return fiscal_year_of(valuation_date_str)


def normalize_quote_row(row: dict[str, Any]) -> dict[str, Any]:
    std = row.get("standardized_info") or {}
    reg = row.get("regular_market") or {}
    val = row.get("valuation") or {}
    mv = row.get("market_value") or {}
    chg = row.get("period_change") or {}

    full_code = str(std.get("stockFullCode") or std.get("stock_full_code") or "").strip().upper()
    code6, _ = parse_a_share_code(full_code or str(std.get("stockCode") or ""))
    as_of = parse_iso_date(
        std.get("snapshotDate") or std.get("snapshot_date") or std.get("dataTime") or std.get("data_time")
    )
    quote_time = str(std.get("dataTime") or std.get("data_time") or as_of).strip()

    price = parse_plain_number(reg.get("latestPrice") or reg.get("latest_price"))
    total_shares_m = parse_shares_million(first_present(mv, ("totalShare", "totalShares", "total_shares"))
                                          or first_present(reg, ("totalShare", "totalShares", "total_shares")))
    float_shares_m = parse_shares_million(first_present(mv, ("floatShare", "floatShares", "float_shares")))
    mcap_yi = parse_amount_yi(mv.get("totalMarketValue") or mv.get("total_market_value"))
    shares_basis = "行情总股本" if total_shares_m is not None else ""
    if total_shares_m is None:
        total_shares_m = shares_from_market_cap(mcap_yi, price)
        if total_shares_m is not None:
            shares_basis = "总市值除以股价"
    raw_currency = str(std.get("currency") or "").strip().upper()
    suffix = full_code.rsplit(".", 1)[-1] if "." in full_code else ""
    if raw_currency:
        currency = raw_currency
    elif suffix in {"HK", "US", "NYSE", "NASDAQ"}:
        currency = ""
    else:
        currency = "CNY"

    return {
        "full_code": full_code,
        "code6": code6,
        "name": str(std.get("stockShortName") or std.get("stock_short_name") or "").strip(),
        "price": price,
        "valuation_date": as_of,
        "quote_time": quote_time,
        "currency": currency,
        "total_shares_m": total_shares_m,
        "float_shares_m": float_shares_m,
        "total_shares_basis": shares_basis,
        "share_scope": "总股本与流通股本分开保存，估值分母用总股本",
        "mcap_yi": mcap_yi,
        "float_mcap_yi": parse_amount_yi(mv.get("floatMarketValue") or mv.get("float_market_value")),
        "quote_pb": parse_plain_number(val.get("pb")),
        "quote_bvps": parse_plain_number(val.get("bookValuePerShare") or val.get("book_value_per_share")),
        "quote_pb_lyr": parse_plain_number(val.get("pbLyr") or val.get("pb_lyr")),
        "chg_1d": parse_plain_number(chg.get("pctChange") or chg.get("pct_change")),
        "chg_ytd": parse_plain_number(chg.get("periodReturnYtd") or chg.get("period_return_ytd")),
        "source": "pricePerformance",
    }


def index_listing_quotes(rows: list[dict[str, Any]]) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
    """按规范代码和六位 A 股代码分别索引。同名的另一上市地不会覆盖目标代码。"""
    from valuation.financial_data.statements import canonical_code

    by_code6: dict[str, dict[str, Any]] = {}
    by_canonical: dict[str, dict[str, Any]] = {}
    for row in rows:
        norm = normalize_quote_row(row)
        if norm["full_code"]:
            by_canonical[canonical_code(norm["full_code"])] = norm
        if norm["code6"] and re.fullmatch(r"\d{6}", norm["code6"]):
            by_code6[norm["code6"]] = norm
    return by_canonical, by_code6


def _extract_finance_rows(raw: Any) -> list[dict[str, Any]]:
    if isinstance(raw, list):
        return [r for r in raw if isinstance(r, dict)]
    if isinstance(raw, dict):
        data = raw.get("data")
        if isinstance(data, list):
            return [r for r in data if isinstance(r, dict)]
    return []


QUOTE_BATCH_LIMIT = 10
QUOTE_INCLUDE = ["standardized_info", "regular_market", "market_value", "valuation", "period_change"]


def quote_query_batches(queries: list[str], size: int = QUOTE_BATCH_LIMIT) -> list[list[str]]:
    unique = list(dict.fromkeys(str(item).strip() for item in queries if str(item).strip()))
    return [unique[i:i + size] for i in range(0, len(unique), size)]


def fetch_price_performance(api: Any, queries: list[str], include: list[str] | None = None) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """行情接口一次最多 10 只证券。按代码分批请求并合并，名称只作缺码回退。"""
    include = include or QUOTE_INCLUDE
    batches = []
    rows: list[dict[str, Any]] = []
    for chunk in quote_query_batches(queries):
        raw = api.price_performance(chunk, include=include)
        batches.append({"queries": chunk, "response": raw})
        rows.extend(_extract_finance_rows(raw))
    return {"batches": batches, "data": rows}, rows


def pick_listing_quote(
    quotes_by_canonical: dict[str, dict[str, Any]],
    quotes_by_code6: dict[str, dict[str, Any]],
    ticker: str,
) -> dict[str, Any] | None:
    from valuation.financial_data.statements import canonical_code

    found = quotes_by_canonical.get(canonical_code(ticker))
    if found is None and listing_market(ticker) == "A":
        code6, _ = parse_a_share_code(ticker)
        found = quotes_by_code6.get(code6)
    return found


def _extract_indicators_map(row: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """提取一条财报回包中的指标映射，保留原字段名、原值与来源表。"""
    out: dict[str, dict[str, Any]] = {}
    for ind in row.get("indicators") or []:
        if not isinstance(ind, dict):
            continue
        name = str(ind.get("name") or "").strip()
        if not name:
            continue
        source = str(ind.get("source") or "").strip()
        # 严防把资产端「其他权益工具投资」混作权益端「其他权益工具」
        if name in _ASSET_EQUITY_INSTRUMENT_NAMES:
            out[f"__asset__{name}"] = {"name": name, "raw": ind.get("value"), "source": source}
            continue
        if name not in out:
            out[name] = {"name": name, "raw": ind.get("value"), "source": source}
    return out


def _select_period_record(
    records: list[dict[str, Any]],
    report_date: str,
    valuation_date: str,
) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
    """按报告期筛选估值日前可得的记录，同时保留多版本（如保险重述版）供核对。"""
    candidates = [r for r in records if not r.get("share_reference_only")
                  and parse_iso_date(r.get("reportDate")) == report_date]
    if not candidates:
        return None, []
    versions: list[dict[str, Any]] = []
    for rec in candidates:
        pub = parse_iso_date(
            rec.get("publishDate") or rec.get("announceDate") or rec.get("disclosureDate") or ""
        )
        # 若披露日晚于估值日，过滤出估值日不可得版本
        if pub and valuation_date and pub > valuation_date:
            continue
        versions.append({
            "report_date": report_date,
            "publish_date": pub,
            "indicators": _extract_indicators_map(rec),
        })
    if not versions:
        return None, []
    # 若存在多个同报告期版本（如重述对比列），按披露日从晚到早优先取最新同口径重述版
    versions.sort(key=lambda v: v["publish_date"] or "", reverse=True)
    # 合并同报告期不同 statementType（BS/IS/indicators）的字段
    merged: dict[str, dict[str, Any]] = {}
    publish_date = ""
    for v in versions:
        if not publish_date and v["publish_date"]:
            publish_date = v["publish_date"]
        for k, item in v["indicators"].items():
            if item.get("source") == "公告复核" or k not in merged or (
                merged[k].get("raw") in (None, "", "-", "--") and item.get("raw") not in (None, "", "-", "--")
            ):
                merged[k] = item
    return {"report_date": report_date, "publish_date": publish_date, "indicators": merged}, versions


def normalize_period_common_equity(
    *,
    report_date: str,
    period_label: str,
    merged_record: dict[str, Any],
    fallback_shares_m: float | None = None,
    strict_equity: bool = False,
) -> dict[str, Any]:
    """将单期财报记录统一为普通股口径。标的和同业使用同一套估算，披露值优先。"""
    del strict_equity
    ind = merged_record.get("indicators") or {}

    def _amt(*names: str) -> float | None:
        for n in names:
            if n in ind:
                if ind[n].get("source") == "公告复核":
                    from valuation.financial_data.foreign import quantity
                    v = quantity(ind[n].get("raw"))
                else:
                    v = parse_amount_yi(ind[n].get("raw"))
                if v is not None:
                    return v
        return None

    def _plain(*names: str) -> float | None:
        for n in names:
            if n in ind:
                if ind[n].get("source") == "公告复核":
                    from valuation.financial_data.foreign import quantity
                    v = quantity(ind[n].get("raw"), kind="eps")
                else:
                    v = parse_plain_number(ind[n].get("raw"))
                if v is not None:
                    return v
        return None

    def _shares(*names: str) -> float | None:
        for n in names:
            if n in ind:
                v = parse_shares_million(ind[n].get("raw"))
                if v is not None:
                    return v
        return None

    revenue_yi = _amt("营业收入", "营业总收入")
    net_profit_yi = _amt("净利润")
    parent_net_profit_yi = _amt("归母净利润", "归属于母公司所有者的净利润")
    minority_profit_yi = _amt("少数股东损益")

    total_equity_yi = _amt("所有者权益合计", "股东权益合计")
    minority_equity_yi = _amt("少数股东权益")
    parent_equity_yi = _amt("归母股东权益", "归母所有者权益合计", "归属于母公司所有者权益合计", "归属于母公司股东权益合计", "归母权益")
    if parent_equity_yi is None and total_equity_yi is not None and minority_equity_yi is not None:
        parent_equity_yi = total_equity_yi - minority_equity_yi

    # 权益端其他权益工具（优先股、永续债）；绝不扣除资产端「其他权益工具投资」
    other_equity_instruments_yi = _amt("其他权益工具")
    # 股本：A 股面值 1 元，实收资本（元）数值等于普通股股数（股），即 亿元 * 100 = 百万股
    paid_in_capital_yi = _amt("实收资本", "实收资本(或股本)", "股本")
    par_value = _plain("每股面值")
    ending_shares_m, shares_basis = resolve_ending_shares(
        _shares("期末普通股股数", "期末普通股股份总数", "发行在外普通股股数",
                "Ordinary shares in issue", "Number of ordinary shares", "Shares in issue"),
        paid_in_capital_yi, fallback_shares_m, par_value_yuan=par_value,
    )
    disclosed_bvps = _plain("每股净资产")
    basic_eps = _plain("基本每股收益")
    roe_raw = _plain("加权平均净资产收益率", "净资产收益率")
    # 若接口返回百分数数值（如 14.5 表示 14.5%），统一换算为小数
    roe = (roe_raw / 100.0) if (roe_raw is not None and abs(roe_raw) > 1.5) else roe_raw
    oci_yi = _amt("归属于母公司所有者的其他综合收益的税后净额", "其他综合收益的税后净额")
    common_equity_yi, common_equity_tag, common_equity_basis = resolve_common_equity(
        parent_equity_yi=parent_equity_yi,
        other_equity_yi=other_equity_instruments_yi,
        disclosed_bvps=disclosed_bvps,
        shares_m=ending_shares_m,
    )
    recomputed_bvps = (
        (100.0 * common_equity_yi / ending_shares_m)
        if (common_equity_yi is not None and common_equity_yi > 0 and ending_shares_m and ending_shares_m > 0)
        else None
    )
    bvps_check_diff_pct: float | None = None
    if disclosed_bvps is not None and disclosed_bvps > 0 and recomputed_bvps is not None:
        bvps_check_diff_pct = abs(recomputed_bvps - disclosed_bvps) / disclosed_bvps
    final_bvps = disclosed_bvps if (disclosed_bvps is not None and disclosed_bvps > 0) else recomputed_bvps
    bvps_tag = "actual" if (disclosed_bvps is not None and disclosed_bvps > 0) else (
        "derived" if recomputed_bvps is not None else "missing"
    )
    common_net_profit_yi, non_common_dist_yi, common_profit_tag, common_profit_basis = resolve_common_profit(
        disclosed_yi=_amt("普通股股东净利润"),
        parent_yi=parent_net_profit_yi,
        other_equity_yi=other_equity_instruments_yi,
        basic_eps=basic_eps,
        shares_m=ending_shares_m,
    )

    return {
        "report_date": report_date,
        "period_label": period_label,
        "publish_date": merged_record.get("publish_date", ""),
        "revenue_yi": revenue_yi,
        "operating_items": _operating_items(ind, _amt),
        "operating_profit_yi": _amt("营业利润"),
        "total_operating_cost_yi": _amt("营业总成本"),
        "net_profit_yi": net_profit_yi,
        "parent_net_profit_yi": parent_net_profit_yi,
        "minority_profit_yi": minority_profit_yi,
        "non_common_distribution_yi": non_common_dist_yi,
        "common_net_profit_yi": common_net_profit_yi,
        "common_net_profit_tag": common_profit_tag,
        "common_net_profit_basis": common_profit_basis,
        "total_equity_yi": total_equity_yi,
        "minority_equity_yi": minority_equity_yi,
        "parent_equity_yi": parent_equity_yi,
        "other_equity_instruments_yi": other_equity_instruments_yi,
        "common_equity_yi": common_equity_yi,
        "common_equity_tag": common_equity_tag,
        "common_equity_basis": common_equity_basis,
        "ending_shares_m": ending_shares_m,
        "ending_shares_basis": shares_basis,
        "disclosed_bvps": disclosed_bvps,
        "recomputed_bvps": recomputed_bvps,
        "common_bvps": final_bvps,
        "common_bvps_tag": bvps_tag,
        "bvps_check_diff_pct": bvps_check_diff_pct,
        "basic_eps": basic_eps,
        "roe": roe,
        "oci_yi": oci_yi,
        "has_asset_other_equity_investment": "__asset__其他权益工具投资" in ind,
    }


def _repair_equity_conflicts(
    api, run_dir: Path, *, ticker: str, company: str, as_of: str,
    annuals: list[dict], interim: dict | None, estimates: list[dict],
    model=None, persist: bool = True,
) -> tuple[list[dict], dict | None, list[dict]]:
    """选定值与披露每股净资产冲突时，把差额交回财务 Agent 修订一次。"""
    from valuation.financial_data.financial_agent import _estimate_fields
    from valuation.financial_data.selected import (
        apply_selected_to_period, load_selected, period_equity_conflict, save_selected,
    )

    records = list(annuals) + ([interim] if interim else [])
    conflicts: dict[str, dict[str, str]] = {}
    for row in records:
        reason = period_equity_conflict(row)
        if reason:
            conflicts[str(row.get("period_label") or "")] = {
                "其他权益工具": reason,
                "普通股权益": reason,
            }
    if not conflicts:
        return annuals, interim, estimates
    repaired: list[dict] = []
    evidence: dict = {}
    for period, fields in conflicts.items():
        if not period:
            continue
        repaired.extend(_estimate_fields(
            api, run_dir, ticker=ticker, company=company, as_of=as_of,
            period=period, fields=fields, evidence=evidence, model=model,
        ))
    if not repaired:
        return annuals, interim, estimates
    if persist:
        save_selected(run_dir, repaired)
        estimates = load_selected(run_dir)
    else:
        by_key = {(row.get("period"), row.get("field")): row for row in estimates}
        for row in repaired:
            by_key[(row.get("period"), row.get("field"))] = row
        estimates = list(by_key.values())
    annuals = [apply_selected_to_period(dict(row), estimates) for row in annuals]
    if interim:
        interim = apply_selected_to_period(dict(interim), estimates)
    return annuals, interim, estimates


def _operating_items(ind: dict, amount) -> dict:
    """保留利润表已返回的全部金额科目，不按行业名单裁剪。"""
    from valuation.financial_data.field_aliases import CATALOG, lookup_name
    from valuation.financial_data.research_view import TOTAL_NAMES, is_amount_line

    skip_sources = {"资产负债表", "现金流量表"}
    items = {}
    for name, meta in ind.items():
        if str(name).startswith("__") or name in TOTAL_NAMES or not is_amount_line(name):
            continue
        source = str((meta or {}).get("source") or "")
        if source in skip_sources:
            continue
        canonical = lookup_name(name) or name
        entry = CATALOG.get(canonical)
        if entry and entry.get("statement") not in {"income"}:
            continue
        if not is_amount_line(canonical):
            continue
        value = amount(name)
        if value is None and canonical != name:
            value = amount(canonical)
        if value is not None:
            items[canonical] = value
    for alias, canonical in (("净利息收入", "利息净收入"), ("净手续费及佣金收入", "手续费及佣金净收入")):
        if canonical not in items:
            value = amount(canonical, alias)
            if value is not None:
                items[canonical] = value
    return items


def _same_security(raw_code: str, target: str) -> bool:
    from valuation.financial_data.statements import canonical_code

    if not raw_code or not target:
        return False
    try:
        return canonical_code(raw_code) == canonical_code(target)
    except Exception:
        left, _ = parse_a_share_code(raw_code.split(".")[0])
        right, _ = parse_a_share_code(str(target).split(".")[0])
        return bool(left) and left == right


def _reporting_currency(rows: list[dict[str, Any]]) -> str:
    from valuation.financial_data.foreign import currency_of_unit

    found = set()
    for row in rows:
        code = currency_of_unit(row.get("unit"))
        if code:
            found.add(code)
        for item in row.get("indicators") or []:
            if item.get("name") in {"币种", "列报币种"} and item.get("value") in {"USD", "CNY", "HKD"}:
                found.add(item["value"])
    return next(iter(found)) if len(found) == 1 else ""


def _forecast_matches(raw: Any, target: str) -> bool:
    if not isinstance(raw, dict):
        return bool(raw)
    data = raw.get("data")
    if isinstance(data, dict) and data:
        codes = []
        for entity in data.values():
            if not isinstance(entity, dict):
                continue
            std = entity.get("standardizedInfo") or {}
            code = str(std.get("ticker") or std.get("fullCode") or std.get("assetCode") or "").strip()
            if code:
                codes.append(code)
        if codes:
            return any(_same_security(code, target) for code in codes)
        return True
    rows = _extract_finance_rows(raw)
    codes = [str(row.get("stockCode") or row.get("stockFullCode") or "") for row in rows]
    codes = [code for code in codes if code]
    if codes:
        return any(_same_security(code, target) for code in codes)
    return bool(data or rows)


def parse_profit_forecast_records(
    raw: Any,
    target_code6: str,
    forecast_years: list[int],
    valuation_date: str,
) -> dict[str, dict[str, Any]]:
    """解析 getStockProfitForecast，仅保留估值日前每机构最近一条，按财年取中位数。"""
    by_year_inst: dict[int, dict[str, dict[str, Any]]] = {y: {} for y in forecast_years}

    def _ingest_item(inst: str, rep_date: str, item: dict[str, Any]) -> None:
        fy_raw = item.get("fiscalYear") or item.get("forecastYear") or item.get("year")
        try:
            fy = int(str(fy_raw)[:4])
        except (TypeError, ValueError):
            return
        if fy not in by_year_inst:
            return
        if rep_date and valuation_date and rep_date > valuation_date:
            return
        pnp = parse_amount_yi(
            item.get("parentNetProfit") or item.get("parent_net_profit") or item.get("netProfit")
        )
        eps = parse_plain_number(item.get("basicEps") or item.get("eps"))
        rev = parse_amount_yi(item.get("revenue") or item.get("operatingRevenue"))
        if pnp is None and eps is None and rev is None:
            return
        row = by_year_inst[fy].setdefault(inst, {
            "institution": inst, "report_date": "", "metric_dates": {},
            "parent_net_profit_yi": None, "basic_eps": None, "revenue_yi": None,
        })
        for key, value in (("parent_net_profit_yi", pnp), ("basic_eps", eps), ("revenue_yi", rev)):
            if value is not None and rep_date >= row["metric_dates"].get(key, ""):
                row[key] = value
                row["metric_dates"][key] = rep_date
                row["report_date"] = max(row["report_date"], rep_date)

    # 1. Comein 实测格式：data 为 {公司名: {standardizedInfo, forecastList: [{publishDate, orgNameAbbr, forecastItems}]}}
    if isinstance(raw, dict) and isinstance(raw.get("data"), dict):
        for entity in raw["data"].values():
            if not isinstance(entity, dict):
                continue
            std = entity.get("standardizedInfo") or {}
            raw_code = str(std.get("ticker") or std.get("fullCode") or std.get("assetCode") or "").strip()
            if raw_code and not _same_security(raw_code, target_code6):
                continue
            for rec in entity.get("forecastList") or []:
                if not isinstance(rec, dict):
                    continue
                inst = str(
                    rec.get("orgNameAbbr") or rec.get("institutionName") or rec.get("institution") or "未具名机构"
                ).strip()
                rep_date = parse_iso_date(rec.get("publishDate") or rec.get("reportDate") or "")
                for item in rec.get("forecastItems") or []:
                    if isinstance(item, dict):
                        _ingest_item(inst, rep_date, item)

    # 2. 兼容平铺或嵌套 forecasts 列表格式
    rows = _extract_finance_rows(raw)
    if isinstance(raw, dict) and not rows:
        for key in ("forecasts", "records", "items"):
            if isinstance(raw.get(key), list):
                rows = [r for r in raw[key] if isinstance(r, dict)]
                break

    for row in rows:
        row_code = str(
            row.get("stockCode") or row.get("stock_code") or row.get("stockFullCode") or ""
        ).strip()
        if row_code and not _same_security(row_code, target_code6):
            continue
        items = row.get("forecasts") if isinstance(row.get("forecasts"), list) else [row]
        outer_inst = str(
            row.get("orgNameAbbr") or row.get("institutionName") or row.get("institution") or ""
        ).strip()
        outer_date = parse_iso_date(row.get("reportDate") or row.get("publishDate") or "")
        for item in items:
            if not isinstance(item, dict):
                continue
            inst = str(
                item.get("orgNameAbbr") or item.get("institutionName") or item.get("institution") or outer_inst or "未具名机构"
            ).strip()
            rep_date = parse_iso_date(item.get("reportDate") or item.get("publishDate") or outer_date)
            _ingest_item(inst, rep_date, item)

    summary: dict[str, dict[str, Any]] = {}
    for fy in forecast_years:
        recs = list(by_year_inst[fy].values())
        pnps = [r["parent_net_profit_yi"] for r in recs if r["parent_net_profit_yi"] is not None]
        revenues = [r["revenue_yi"] for r in recs if r["revenue_yi"] is not None]
        epss = [r["basic_eps"] for r in recs if r["basic_eps"] is not None]
        summary[str(fy)] = {
            "fiscal_year": fy,
            "institution_count": len(recs),
            "revenue_count": len(revenues),
            "parent_net_profit_count": len(pnps),
            "parent_net_profit_median_yi": round(median(pnps), 4) if pnps else None,
            "revenue_median_yi": round(median(revenues), 4) if revenues else None,
            "basic_eps_median": round(median(epss), 4) if epss else None,
            "records": sorted(recs, key=lambda r: r.get("report_date", ""), reverse=True)[:15],
        }
    return summary


def _build_report_date_queries(
    target_fy: int,
    year_end: tuple[int, int] = (12, 31),
    valuation_date: str | None = None,
) -> tuple[list[dict[str, Any]], list[int], list[tuple[int, str, str]]]:
    """年报查最近三个完整财年。季报覆盖这些年份和目标年里、截止日已经结束的期间。"""
    hist_years = [target_fy - 3, target_fy - 2, target_fy - 1]
    queries: list[dict[str, Any]] = [
        {"fiscalYear": str(y), "reportType": "A", "type": "year"} for y in hist_years
    ]
    cutoff = str(valuation_date or "9999-12-31")[:10]
    interim_specs: list[tuple[int, str, str]] = []
    for year in hist_years + [target_fy]:
        ends = fiscal_period_ends(year, year_end)
        for kind in ("Q3", "H1", "Q1"):
            if ends[kind] <= cutoff:
                interim_specs.append((year, kind, ends[kind]))
    for fy, rtype, _ in interim_specs:
        queries.append({"fiscalYear": str(fy), "reportType": "S1" if rtype == "H1" else rtype, "type": "year"})
    return queries, hist_years, interim_specs


def collect_and_normalize_pb_inputs(
    *,
    ticker: str,
    company: str,
    route_evidence: dict[str, Any],
    run_dir: Path,
    mcp: Any = None,
    financial_model=None,
    peer_candidates: list[tuple[str, str]] | None = None,
) -> dict[str, Any]:
    """阶段 2 & 3：取行情、财务、盈利预测与同业数据，并统一为普通股口径，写入 pb_inputs.json。"""
    log_root = evidence_dir(run_dir) / "mcp"
    log_root.mkdir(parents=True, exist_ok=True)

    from valuation.financial_data.statements import canonical_code

    full_code = canonical_a_full_code(ticker)
    code6, _ = parse_a_share_code(full_code)
    target_code = canonical_code(ticker)
    industry = route_evidence.get("industry") or {}
    sector = industry["sector"]
    subsector = industry.get("subsector") or sector

    # 同业候选由估值层传入。未传入时不在预测模块里自行选池。
    if peer_candidates is None:
        peer_candidates = []

    peer_codes = [canonical_code(code) for code, _ in peer_candidates]
    statement_queries = list(dict.fromkeys([target_code, *peer_codes]))

    owns_client = mcp is None
    if owns_client:
        from valuation.comein.comein import ComeinClient
        client_ctx = ComeinClient()
        api = client_ctx.__enter__()
    else:
        client_ctx = None
        api = mcp

    try:
        # 1. 同批行情（标的 + 同业）。先按规范代码取，名称命中必须再按代码核验。
        quote_raw, quote_rows = fetch_price_performance(api, statement_queries)
        quotes_by_canonical, quotes_by_code6 = index_listing_quotes(quote_rows)
        target_quote = pick_listing_quote(quotes_by_canonical, quotes_by_code6, ticker)
        missing_names = []
        if target_quote is None and company:
            missing_names.append(company)
        for p_code, p_name in peer_candidates:
            if pick_listing_quote(quotes_by_canonical, quotes_by_code6, p_code) is None and p_name:
                missing_names.append(p_name)
        if missing_names:
            name_raw, name_rows = fetch_price_performance(api, missing_names)
            wanted = {target_code, *peer_codes}
            kept = []
            for row in name_rows:
                norm = normalize_quote_row(row)
                if canonical_code(norm.get("full_code") or "") in wanted:
                    kept.append(row)
            quote_rows.extend(kept)
            quotes_by_canonical, quotes_by_code6 = index_listing_quotes(quote_rows)
            target_quote = pick_listing_quote(quotes_by_canonical, quotes_by_code6, ticker)
            quote_raw = {"code_batches": quote_raw, "name_fallback": name_raw, "data": quote_rows}
        dump_json(log_root / "pb_price_performance.json", quote_raw)
        valuation_date = (
            (target_quote or {}).get("valuation_date")
            or datetime.now().strftime("%Y-%m-%d")
        )
        year_end = year_end_of(route_evidence)
        target_fy = fiscal_year_of(valuation_date, year_end)
        forecast_years = [target_fy, target_fy + 1, target_fy + 2]

        period_queries, hist_years, interim_specs = _build_report_date_queries(
            target_fy, year_end, valuation_date,
        )

        from valuation.financial_data.statements import attach_statements, fetch_missing_statements, fetch_statements, select_rows
        from valuation.financial_data.disclosure_agent import merge_rows, supplement
        all_fin = fetch_statements(api, run_dir, ticker, valuation_date, queries=statement_queries)
        target_rows = select_rows(all_fin, ticker, valuation_date)
        if (all_fin.get("data") if isinstance(all_fin, dict) else None) and not target_rows:
            retry = fetch_statements(api, run_dir, ticker, valuation_date, queries=[target_code])
            target_rows = select_rows(retry, ticker, valuation_date)
            if isinstance(all_fin, dict) and isinstance(retry, dict):
                all_fin = {"code": retry.get("code", 0), "data": [*(all_fin.get("data") or []), *(retry.get("data") or [])]}
        target_annuals, target_interim = _periods(
            target_rows, hist_years, interim_specs, valuation_date,
            fallback=(target_quote or {}).get("total_shares_m"), year_end=year_end,
        )
        from valuation.financial_data.validate import financial_questions
        questions = financial_questions(target_annuals, target_interim, sector, hist_years)
        if questions:
            extra = fetch_missing_statements(api, run_dir, ticker, valuation_date, questions, queries=[target_code])
            if extra:
                target_rows.extend(row for row in extra if row not in target_rows)
                target_annuals, target_interim = _periods(
                    target_rows, hist_years, interim_specs, valuation_date,
                    fallback=(target_quote or {}).get("total_shares_m"), year_end=year_end,
                )
                questions = financial_questions(target_annuals, target_interim, sector, hist_years)
        dump_json(run_dir / "financial_data" / "questions.json", questions)
        additions = supplement(api, run_dir, ticker=ticker, company=company, as_of=valuation_date,
                               tasks=questions, model=financial_model) if questions else []
        extracts = [row for row in additions if row.get("source") != "估算"]
        estimates = [row for row in additions if row.get("source") == "估算"]
        if extracts:
            merge_rows(target_rows, extracts, ticker)
        target_annuals, target_interim = _periods(
            target_rows, hist_years, interim_specs, valuation_date,
            fallback=(target_quote or {}).get("total_shares_m"), year_end=year_end,
        )
        if estimates:
            from valuation.financial_data.selected import apply_selected_to_period, save_selected
            save_selected(run_dir, estimates)
            target_annuals = [apply_selected_to_period(row, estimates) for row in target_annuals]
            if target_interim:
                target_interim = apply_selected_to_period(target_interim, estimates)
        target_annuals, target_interim, estimates = _repair_equity_conflicts(
            api, run_dir, ticker=ticker, company=company, as_of=valuation_date,
            annuals=target_annuals, interim=target_interim, estimates=estimates,
            model=financial_model, persist=True,
        )
        published = [int(row["fiscal_year"]) for row in target_annuals if row.get("fiscal_year")]
        last_complete = max(published) if published else target_fy - 1
        if last_complete >= target_fy:
            last_complete = target_fy - 1
        forecast_years, target_fy = align_forecast_window(valuation_date, last_complete, year_end=year_end)
        forecast_set = set(forecast_years)
        target_annuals = [row for row in target_annuals if int(row["fiscal_year"]) not in forecast_set]
        listed_market = route_evidence.get("market_type") or listing_market(ticker)
        quote_currency = (target_quote or {}).get("currency") or ""
        reporting = _reporting_currency(target_rows) or ("CNY" if listed_market == "A" else "")
        market_view = dict(target_quote or {})
        market_view["reporting_currency"] = reporting
        market_view["trading_currency"] = quote_currency or reporting
        market_view["currency"] = reporting or quote_currency
        facts = {
            "historical_annual": target_annuals, "latest_interim": target_interim,
            "latest": (target_interim or {}).get("field_selection") or {},
            "ticker": ticker, "company": company, "full_code": target_code, "market_type": listed_market,
            "business_type": "financial", "industry": industry,
            "currency": reporting or quote_currency or ("CNY" if listed_market == "A" else ""),
            "reporting_currency": reporting,
            "trading_currency": quote_currency or reporting,
            "unit": {"CNY": "亿元", "USD": "亿美元", "HKD": "亿港元"}.get(reporting or "", "亿元"),
            "year_end": list(year_end),
            "market": market_view, "as_of": valuation_date,
            "hist_periods": [f"{int(row['fiscal_year'])}A" for row in target_annuals],
            "forecast_periods": [f"{year}E" for year in forecast_years],
        }
        attach_statements(facts, target_rows, additions, run_dir)
        from valuation.financial_data.research_view import attach_research_view
        attach_research_view(facts)
        dump_json(run_dir / "facts.json", facts)

        # 4. 机构全年盈利预测（标的 + 同业）
        forecast_raw_by_code6: dict[str, Any] = {}
        for q_code, q_name in [(ticker, company), *peer_candidates]:
            q_key = canonical_code(q_code)
            try:
                f_raw = api.profit_forecast([q_key], fiscalYears=[str(y) for y in forecast_years])
                if not _forecast_matches(f_raw, q_key):
                    f_raw = api.profit_forecast([q_name], fiscalYears=[str(y) for y in forecast_years])
                forecast_raw_by_code6[q_key] = f_raw
                dump_json(log_root / f"pb_profit_forecast_{q_key}.json", f_raw)
            except Exception as exc:
                forecast_raw_by_code6[q_key] = {"error": str(exc)}
                dump_json(log_root / f"pb_profit_forecast_{q_key}_error.json", {"error": str(exc)})

        target_consensus = parse_profit_forecast_records(
            forecast_raw_by_code6.get(target_code), target_code, forecast_years, valuation_date
        )

        peers_data: list[dict[str, Any]] = []
        for p_code, p_name in peer_candidates:
            p_key = canonical_code(p_code)
            p_c6, _ = parse_a_share_code(p_code)
            p_quote = pick_listing_quote(quotes_by_canonical, quotes_by_code6, p_code)
            p_rows = select_rows(all_fin, p_code, valuation_date)
            p_annuals, p_interim = _periods(p_rows, hist_years, interim_specs, valuation_date,
                                           fallback=(p_quote or {}).get("total_shares_m"))
            p_questions = financial_questions(p_annuals, p_interim, None, hist_years)
            if p_questions:
                extra = fetch_missing_statements(api, run_dir, p_code, valuation_date, p_questions, queries=[p_key])
                if extra:
                    p_rows.extend(row for row in extra if row not in p_rows)
                additions = supplement(api, run_dir, ticker=p_code, company=p_name, as_of=valuation_date,
                                       tasks=p_questions, model=financial_model)
                extracts = [row for row in additions if row.get("source") != "估算"]
                estimates = [row for row in additions if row.get("source") == "估算"]
                if extracts:
                    merge_rows(p_rows, extracts, p_code)
                p_annuals, p_interim = _periods(p_rows, hist_years, interim_specs, valuation_date,
                                               fallback=(p_quote or {}).get("total_shares_m"))
                if estimates:
                    from valuation.financial_data.selected import apply_selected_to_period
                    p_annuals = [apply_selected_to_period(row, estimates) for row in p_annuals]
                    if p_interim:
                        p_interim = apply_selected_to_period(p_interim, estimates)
                p_annuals, p_interim, estimates = _repair_equity_conflicts(
                    api, run_dir, ticker=p_code, company=p_name, as_of=valuation_date,
                    annuals=p_annuals, interim=p_interim, estimates=estimates,
                    model=financial_model, persist=False,
                )
            p_consensus = parse_profit_forecast_records(
                forecast_raw_by_code6.get(p_key), p_key, forecast_years, valuation_date
            )
            peers_data.append({
                "ticker": p_code,
                "code6": p_c6,
                "name": p_name,
                "subsector": subsector,
                "market": p_quote or {"price": None, "valuation_date": "", "currency": (p_quote or {}).get("currency") or ""},
                "historical_annual": p_annuals,
                "latest_interim": p_interim,
                "consensus_forecast": p_consensus,
            })
    finally:
        if client_ctx is not None:
            client_ctx.__exit__(None, None, None)

    data_gaps: list[str] = []
    if not target_quote or not target_quote.get("price"):
        data_gaps.append("缺少标的估值日行情股价")
    if not target_annuals:
        data_gaps.append("缺少标的近三年历史年报财务数据")
    if target_interim is None and (not target_annuals or target_annuals[-1].get("common_bvps") is None):
        data_gaps.append("缺少已核对的标的普通股BVPS")

    payload = {
        "schema_version": SCHEMA_VERSION,
        "valuation_date": valuation_date,
        "target_fiscal_year": target_fy,
        "forecast_years": forecast_years,
        "security": {
            "ticker": ticker,
            "canonical_code": target_code,
            "code6": code6,
            "company": company,
            "matched_name": route_evidence.get("matched_name") or company,
            "market_type": listed_market,
            "sector": sector,
            "subsector": subsector,
            "sw_industry": industry.get("sw_industry", ""),
        },
        "market": market_view if target_quote else {
            "full_code": full_code,
            "code6": code6,
            "name": company,
            "price": None,
            "valuation_date": valuation_date,
            "quote_time": "",
            "currency": "CNY",
            "total_shares_m": None,
            "mcap_yi": None,
            "quote_pb": None,
            "quote_bvps": None,
        },
        "historical_annual": target_annuals,
        "latest_interim": target_interim,
        "consensus_forecast": target_consensus,
        "peers": peers_data,
        "data_gaps": data_gaps,
        "sources": {
            "quote": "pricePerformance",
            "financials": "facts.json",
            "consensus": "getStockProfitForecast",
        },
    }
    dump_json(run_dir / "pb_inputs.json", {k: v for k, v in payload.items()
                                         if k not in {"historical_annual", "latest_interim", "market"}})
    return payload

_FILL_FROM_EARLIER = (
    "common_equity_yi", "ending_shares_m", "common_bvps", "parent_equity_yi",
    "common_net_profit_yi", "other_equity_instruments_yi", "disclosed_bvps", "recomputed_bvps", "oci_yi",
)


def _discloses_ending_shares(merged: dict[str, Any]) -> bool:
    item = (merged.get("indicators") or {}).get("期末普通股股数")
    return isinstance(item, dict) and item.get("raw") not in (None, "", "-", "--")


def _periods(rows, years, interim_specs, cutoff, *, strict=False, fallback=None, year_end=(12, 31)):
    annuals = []
    interims = []
    annual_dates = [(y, "A", fiscal_period_ends(y, year_end)["A"]) for y in years]
    staged = []
    for year, kind, report_date in annual_dates + list(interim_specs):
        merged, versions = _select_period_record(rows, report_date, cutoff)
        if merged is None:
            continue
        staged.append((report_date, year, kind, merged, versions))
    latest_date = max((item[0] for item in staged), default="")
    # 某一期自己披露了期末股数时，不用行情股数回填更早的期间。
    # 所有期间都没有期末股数时，参考股数是唯一可得口径，按期间持平写进每一期，才能用已披露 BVPS 反推普通股权益。
    any_disclosed_shares = any(_discloses_ending_shares(item[3]) for item in staged)
    for report_date, year, kind, merged, versions in staged:
        share_fallback = fallback if (not any_disclosed_shares or report_date == latest_date) else None
        record = normalize_period_common_equity(report_date=report_date, period_label=f"{year}{kind}",
                                                merged_record=merged, strict_equity=strict,
                                                fallback_shares_m=share_fallback)
        record.update(fiscal_year=year, report_type=kind, version_count=len(versions))
        if kind == "A":
            annuals.append(record)
        else:
            interims.append(record)
    interims.sort(key=lambda row: row.get("report_date") or "")
    interim = None
    if interims:
        selected = select_fields(interims, as_of=cutoff)
        interim = dict(interims[-1])
        interim["field_dates"] = selected["dates"]
        interim["field_periods"] = selected["labels"]
        interim["field_selection"] = selected
        for key in _FILL_FROM_EARLIER:
            if interim.get(key) is None and key in selected["values"]:
                interim[key] = selected["values"][key]
        interim["interim_history"] = [_slim_period(row) for row in interims]
    latest = interim if interim is not None else (annuals[-1] if annuals else None)
    if latest is not None:
        references = []
        for row in rows:
            if not row.get("share_reference_only"):
                continue
            report_date = parse_iso_date(row.get("reportDate"))
            published = parse_iso_date(row.get("publishDate"))
            shares = parse_shares_million(_extract_indicators_map(row).get("期末普通股股数", {}).get("raw"))
            if report_date and published and report_date <= published <= cutoff and shares is not None and shares > 0:
                references.append((report_date, published, shares))
        if references:
            report_date, published, shares = max(references, key=lambda ref: (ref[0], ref[1]))
            has_newer_disclosure = any(
                row.get("ending_shares_basis") in {"报告期末普通股股数", "已确认每股面值 1 元，按实收资本换算"}
                and row["report_date"] >= report_date
                for row in [*annuals, *interims]
            )
            if not has_newer_disclosure:
                latest["forecast_share_reference"] = {
                    "shares_m": shares, "report_date": report_date, "publish_date": published,
                    "basis": f"采用最新披露普通股股数，股数截至 {report_date}，披露日 {published}",
                }
    return annuals, interim


def _slim_period(row: dict) -> dict:
    """保留可比中期的科目金额，不把字段选择过程再嵌一份。"""
    return {
        "period_label": row.get("period_label"),
        "report_date": row.get("report_date"),
        "publish_date": row.get("publish_date"),
        "operating_items": dict(row.get("operating_items") or {}),
        "revenue_yi": row.get("revenue_yi"),
        "parent_net_profit_yi": row.get("parent_net_profit_yi"),
    }


def load_inputs(run_dir: Path) -> dict:
    payload = load_json(run_dir / "pb_inputs.json")
    if payload.get("sources", {}).get("financials") == "facts.json":
        facts = load_json(run_dir / "facts.json")
        if facts["ticker"] != payload["security"]["ticker"] or facts["as_of"] != payload["valuation_date"]:
            raise ValueError("P/B 财务快照主体或截止日不一致")
        if "historical_annual" in facts:
            payload.update(historical_annual=facts["historical_annual"], latest_interim=facts["latest_interim"],
                           market=facts["market"])
        else:
            year_end = year_end_of(facts)
            _, years, periods = _build_report_date_queries(
                payload["target_fiscal_year"], year_end, facts.get("as_of"),
            )
            annuals, interim = _periods(
                facts["statement_rows"], years, periods, facts["as_of"],
                fallback=(facts.get("market") or {}).get("total_shares_m"), year_end=year_end,
            )
            payload.update(historical_annual=annuals, latest_interim=interim, market=facts["market"])
    from valuation.financial_data.selected import apply_selected_to_period, load_selected
    estimates = load_selected(run_dir)
    if estimates:
        payload["historical_annual"] = [apply_selected_to_period(dict(row), estimates)
                                        for row in payload.get("historical_annual") or []]
        if payload.get("latest_interim"):
            payload["latest_interim"] = apply_selected_to_period(dict(payload["latest_interim"]), estimates)
    return payload


def collect_pb_peers(
    inputs: dict[str, Any],
    peer_candidates: list[tuple[str, str]],
    *,
    run_dir: Path,
    mcp: Any = None,
    financial_model: Any = None,
) -> list[dict[str, Any]]:
    """为已有 pb_inputs.json 补拉同业行情、历史财报与机构一致预期，写回 pb_inputs.json。"""
    if not peer_candidates:
        return []
    sec = inputs.get("security") or {}
    ticker = str(sec.get("ticker") or "")
    subsector = str(sec.get("subsector") or sec.get("sector") or "")
    valuation_date = str(inputs.get("valuation_date") or datetime.now().strftime("%Y-%m-%d"))
    target_fy = int(inputs.get("target_fiscal_year") or int(valuation_date[:4]))
    forecast_years = [int(y) for y in (inputs.get("forecast_years") or [target_fy, target_fy + 1, target_fy + 2])]
    year_end = year_end_of(inputs)
    _, hist_years, interim_specs = _build_report_date_queries(target_fy, year_end, valuation_date)
    log_root = evidence_dir(run_dir) / "mcp" / "pb_collect"
    log_root.mkdir(parents=True, exist_ok=True)

    from valuation.financial_data.statements import canonical_code
    peer_codes = [canonical_code(code) for code, _ in peer_candidates]
    owns_client = mcp is None
    if owns_client:
        from valuation.comein.comein import ComeinClient
        client_ctx = ComeinClient()
        api = client_ctx.__enter__()
    else:
        client_ctx = None
        api = mcp

    try:
        quote_raw, quote_rows = fetch_price_performance(api, peer_codes)
        quotes_by_canonical, quotes_by_code6 = index_listing_quotes(quote_rows)
        missing_names = [
            p_name for p_code, p_name in peer_candidates
            if pick_listing_quote(quotes_by_canonical, quotes_by_code6, p_code) is None and p_name
        ]
        if missing_names:
            _, name_rows = fetch_price_performance(api, missing_names)
            wanted = set(peer_codes)
            quote_rows.extend(
                row for row in name_rows
                if canonical_code(normalize_quote_row(row).get("full_code") or "") in wanted
            )
            quotes_by_canonical, quotes_by_code6 = index_listing_quotes(quote_rows)
        dump_json(log_root / "pb_peers_price_performance.json", quote_raw)

        from valuation.financial_data.statements import fetch_statements, select_rows
        print(f"[peer] 拉取 {len(peer_candidates)} 家金融同业行情、财报与机构预期…", flush=True)
        all_fin = fetch_statements(api, run_dir, ticker, valuation_date, queries=peer_codes)

        forecast_raw_by_key: dict[str, Any] = {}
        for p_code, p_name in peer_candidates:
            p_key = canonical_code(p_code)
            try:
                f_raw = api.profit_forecast([p_key], fiscalYears=[str(y) for y in forecast_years])
                if not _forecast_matches(f_raw, p_key):
                    f_raw = api.profit_forecast([p_name], fiscalYears=[str(y) for y in forecast_years])
                forecast_raw_by_key[p_key] = f_raw
                dump_json(log_root / f"pb_profit_forecast_{p_key}.json", f_raw)
            except Exception as exc:
                forecast_raw_by_key[p_key] = {"error": str(exc)}

        peers_data: list[dict[str, Any]] = []
        for p_code, p_name in peer_candidates:
            p_key = canonical_code(p_code)
            p_c6, _ = parse_a_share_code(p_code)
            p_quote = pick_listing_quote(quotes_by_canonical, quotes_by_code6, p_code)
            p_rows = select_rows(all_fin, p_code, valuation_date)
            p_annuals, p_interim = _periods(p_rows, hist_years, interim_specs, valuation_date,
                                           fallback=(p_quote or {}).get("total_shares_m"))
            p_consensus = parse_profit_forecast_records(
                forecast_raw_by_key.get(p_key), p_key, forecast_years, valuation_date
            )
            peers_data.append({
                "ticker": p_code,
                "code6": p_c6,
                "name": p_name,
                "subsector": subsector,
                "market": p_quote or {"price": None, "valuation_date": "", "currency": (p_quote or {}).get("currency") or ""},
                "historical_annual": p_annuals,
                "latest_interim": p_interim,
                "consensus_forecast": p_consensus,
            })
        print(f"[peer] 同业数据拉取完成：{len(peers_data)} 家", flush=True)
    finally:
        if client_ctx is not None:
            client_ctx.__exit__(None, None, None)

    raw_inputs = load_json(run_dir / "pb_inputs.json")
    raw_inputs["peers"] = peers_data
    dump_json(run_dir / "pb_inputs.json", raw_inputs)
    inputs["peers"] = peers_data
    return peers_data
