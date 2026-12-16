"""P/B 财务与同业取数及普通股口径规范化。

完全独立于 valuation.historical_financials（不导入通用工业企业科目校验），
直接通过 ComeinClient 取行情、BS/IS/indicators、财务快照与机构盈利预测。
"""

from __future__ import annotations

import re
from datetime import date, datetime
from pathlib import Path
from statistics import median
from typing import Any

from valuation.pb.routing import canonical_a_full_code, parse_a_share_code
from valuation.pb.schema import SCHEMA_VERSION, is_finite_number
from valuation.shared.io import dump_json, logs_dir

YUAN_PER_YI = 100_000_000.0
SHARES_PER_MILLION = 1_000_000.0

# 按金融子行业维护默认 A 股同业候选池（取数时自动剔除标的自身）
SUBSECTOR_PEER_POOLS: dict[str, list[tuple[str, str]]] = {
    "state_owned_bank": [
        ("601398.SH", "工商银行"),
        ("601939.SH", "建设银行"),
        ("601288.SH", "农业银行"),
        ("601988.SH", "中国银行"),
        ("601328.SH", "交通银行"),
        ("601658.SH", "邮储银行"),
    ],
    "joint_stock_bank": [
        ("600036.SH", "招商银行"),
        ("601166.SH", "兴业银行"),
        ("601998.SH", "中信银行"),
        ("000001.SZ", "平安银行"),
        ("600000.SH", "浦发银行"),
        ("601818.SH", "光大银行"),
        ("600016.SH", "民生银行"),
    ],
    "regional_bank": [
        ("600919.SH", "江苏银行"),
        ("002142.SZ", "宁波银行"),
        ("601009.SH", "南京银行"),
        ("601169.SH", "北京银行"),
        ("601229.SH", "上海银行"),
        ("600926.SH", "杭州银行"),
    ],
    "bank": [
        ("600036.SH", "招商银行"),
        ("601398.SH", "工商银行"),
        ("601939.SH", "建设银行"),
        ("601166.SH", "兴业银行"),
        ("601998.SH", "中信银行"),
    ],
    "life_insurance": [
        ("601628.SH", "中国人寿"),
        ("601336.SH", "新华保险"),
        ("601601.SH", "中国太保"),
        ("601318.SH", "中国平安"),
        ("601319.SH", "中国人保"),
    ],
    "p_and_c_insurance": [
        ("601319.SH", "中国人保"),
        ("601318.SH", "中国平安"),
        ("601601.SH", "中国太保"),
    ],
    "comprehensive_insurance": [
        ("601318.SH", "中国平安"),
        ("601601.SH", "中国太保"),
        ("601319.SH", "中国人保"),
        ("601628.SH", "中国人寿"),
        ("601336.SH", "新华保险"),
    ],
    "broker": [
        ("600030.SH", "中信证券"),
        ("601688.SH", "华泰证券"),
        ("601211.SH", "国泰君安"),
        ("601881.SH", "中国银河"),
        ("000776.SZ", "广发证券"),
        ("600999.SH", "招商证券"),
        ("601066.SH", "中信建投"),
    ],
}

BS_SEARCH_FIELDS = [
    "所有者权益合计",
    "归属于母公司所有者权益合计",
    "少数股东权益",
    "其他权益工具",
    "实收资本(或股本)",
    "股本",
    "总资产",
    "总负债",
]

IS_SEARCH_FIELDS = [
    "营业收入",
    "净利润",
    "归属于母公司所有者的净利润",
    "少数股东损益",
    "基本每股收益",
    "其他综合收益的税后净额",
    "归属于母公司所有者的其他综合收益的税后净额",
]

INDICATOR_SEARCH_FIELDS = [
    "每股净资产",
    "基本每股收益",
    "加权平均净资产收益率",
    "净资产收益率",
]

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
    """A 股默认目标财年为估值时点首个尚未结束的财年。"""
    as_of = date.fromisoformat(valuation_date_str[:10])
    # A 股财年截至 12 月 31 日；估值日当天所在自然年尚未结束（或正在收官）
    return as_of.year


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
    total_shares_m = parse_shares_million(
        mv.get("totalShares") or mv.get("total_shares") or reg.get("totalShares")
    )
    mcap_yi = parse_amount_yi(mv.get("totalMarketValue") or mv.get("total_market_value"))
    if total_shares_m is None and price and price > 0 and mcap_yi and mcap_yi > 0:
        # 亿元 / (元/股) * 100 = 百万股
        total_shares_m = (mcap_yi / price) * 100.0

    return {
        "full_code": full_code,
        "code6": code6,
        "name": str(std.get("stockShortName") or std.get("stock_short_name") or "").strip(),
        "price": price,
        "valuation_date": as_of,
        "quote_time": quote_time,
        "currency": str(std.get("currency") or "CNY").strip().upper() or "CNY",
        "total_shares_m": total_shares_m,
        "mcap_yi": mcap_yi,
        "float_mcap_yi": parse_amount_yi(mv.get("floatMarketValue") or mv.get("float_market_value")),
        "quote_pb": parse_plain_number(val.get("pb")),
        "quote_bvps": parse_plain_number(val.get("bookValuePerShare") or val.get("book_value_per_share")),
        "quote_pb_lyr": parse_plain_number(val.get("pbLyr") or val.get("pb_lyr")),
        "chg_1d": parse_plain_number(chg.get("pctChange") or chg.get("pct_change")),
        "chg_ytd": parse_plain_number(chg.get("periodReturnYtd") or chg.get("period_return_ytd")),
        "source": "pricePerformance",
    }


def _extract_finance_rows(raw: Any) -> list[dict[str, Any]]:
    if isinstance(raw, list):
        return [r for r in raw if isinstance(r, dict)]
    if isinstance(raw, dict):
        data = raw.get("data")
        if isinstance(data, list):
            return [r for r in data if isinstance(r, dict)]
    return []


def _match_code6(row: dict[str, Any], target_code6: str) -> bool:
    raw_code = str(
        row.get("stockCode") or row.get("stock_code") or row.get("stockFullCode") or ""
    ).strip().upper()
    code6, _ = parse_a_share_code(raw_code)
    return code6 == target_code6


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
    candidates = [r for r in records if parse_iso_date(r.get("reportDate")) == report_date]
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
            if k not in merged:
                merged[k] = item
    return {"report_date": report_date, "publish_date": publish_date, "indicators": merged}, versions


def normalize_period_common_equity(
    *,
    report_date: str,
    period_label: str,
    merged_record: dict[str, Any],
    fallback_shares_m: float | None = None,
) -> dict[str, Any]:
    """将单期财报记录统一为普通股口径，并进行双向勾稽。"""
    ind = merged_record.get("indicators") or {}

    def _amt(*names: str) -> float | None:
        for n in names:
            if n in ind:
                v = parse_amount_yi(ind[n].get("raw"))
                if v is not None:
                    return v
        return None

    def _plain(*names: str) -> float | None:
        for n in names:
            if n in ind:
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
    parent_net_profit_yi = _amt("归属于母公司所有者的净利润", "归母净利润")
    minority_profit_yi = _amt("少数股东损益")

    total_equity_yi = _amt("所有者权益合计", "股东权益合计")
    minority_equity_yi = _amt("少数股东权益")
    parent_equity_yi = _amt("归属于母公司所有者权益合计", "归属于母公司股东权益合计", "归母权益")
    if parent_equity_yi is None and total_equity_yi is not None and minority_equity_yi is not None:
        parent_equity_yi = total_equity_yi - minority_equity_yi

    # 权益端其他权益工具（优先股、永续债）；绝不扣除资产端「其他权益工具投资」
    other_equity_instruments_yi = _amt("其他权益工具")
    # 股本：A 股面值 1 元，实收资本（元）数值等于普通股股数（股），即 亿元 * 100 = 百万股
    paid_in_capital_yi = _amt("实收资本(或股本)", "股本")
    ending_shares_m = (paid_in_capital_yi * 100.0) if (paid_in_capital_yi and paid_in_capital_yi > 0) else None
    shares_basis = "资产负债表实收资本(或股本)" if ending_shares_m is not None else ""
    if ending_shares_m is None and fallback_shares_m and fallback_shares_m > 0:
        ending_shares_m = fallback_shares_m
        shares_basis = "缺失历史期末股本，暂标注参考"

    disclosed_bvps = _plain("每股净资产")
    basic_eps = _plain("基本每股收益")
    roe_raw = _plain("加权平均净资产收益率", "净资产收益率")
    # 若接口返回百分数数值（如 14.5 表示 14.5%），统一换算为小数
    roe = (roe_raw / 100.0) if (roe_raw is not None and abs(roe_raw) > 1.5) else roe_raw
    oci_yi = _amt("归属于母公司所有者的其他综合收益的税后净额", "其他综合收益的税后净额")

    # 归母普通股权益计算与双向核对
    common_equity_yi: float | None = None
    common_equity_tag = "missing"
    common_equity_basis = ""
    if parent_equity_yi is not None:
        if other_equity_instruments_yi is not None and other_equity_instruments_yi > 0:
            common_equity_yi = parent_equity_yi - other_equity_instruments_yi
            common_equity_tag = "derived"
            common_equity_basis = "归母权益减去权益端其他权益工具（优先股/永续债）"
        else:
            common_equity_yi = parent_equity_yi
            common_equity_tag = "actual"
            common_equity_basis = "归母权益（报表未列示非普通股其他权益工具）"

    recomputed_bvps = (
        (100.0 * common_equity_yi / ending_shares_m)
        if (common_equity_yi is not None and common_equity_yi > 0 and ending_shares_m and ending_shares_m > 0)
        else None
    )

    # 若披露 BVPS 存在，优先采用经核对的披露 BVPS；并用权益与股数复算作差异校验
    bvps_check_diff_pct: float | None = None
    if disclosed_bvps is not None and disclosed_bvps > 0 and recomputed_bvps is not None:
        bvps_check_diff_pct = abs(recomputed_bvps - disclosed_bvps) / disclosed_bvps

    # 若归母普通股权益仍缺，但有披露 BVPS 和期末股本，可反推普通股权益并标记为 derived
    if common_equity_yi is None and disclosed_bvps and disclosed_bvps > 0 and ending_shares_m and ending_shares_m > 0:
        common_equity_yi = disclosed_bvps * ending_shares_m / 100.0
        common_equity_tag = "derived"
        common_equity_basis = "披露普通股BVPS乘以期末普通股股数"

    final_bvps = disclosed_bvps if (disclosed_bvps is not None and disclosed_bvps > 0) else recomputed_bvps
    bvps_tag = "actual" if (disclosed_bvps is not None and disclosed_bvps > 0) else (
        "derived" if recomputed_bvps is not None else "missing"
    )

    # 普通股归母净利润：若存在非普通股权益工具且有基本 EPS 与期末股数，估算非普通股分派供参考
    non_common_dist_yi: float | None = None
    common_net_profit_yi = parent_net_profit_yi
    common_profit_tag = "actual" if parent_net_profit_yi is not None else "missing"
    common_profit_basis = "合并利润表归母净利润"
    if (
        parent_net_profit_yi is not None
        and other_equity_instruments_yi is not None
        and other_equity_instruments_yi > 0
        and basic_eps is not None
        and ending_shares_m is not None
        and ending_shares_m > 0
    ):
        implied_common = basic_eps * ending_shares_m / 100.0
        diff = parent_net_profit_yi - implied_common
        # 仅当归母净利润高于 EPS*股数且差额合理（0 < diff < 25% * parent_net_profit）时标记为非普通股分派
        if 0.0 < diff < abs(parent_net_profit_yi) * 0.25:
            non_common_dist_yi = round(diff, 4)
            common_net_profit_yi = round(implied_common, 4)
            common_profit_tag = "derived"
            common_profit_basis = "按基本EPS与普通股股数核对归母普通股净利润（差额对应优先股/永续债当期分派）"

    return {
        "report_date": report_date,
        "period_label": period_label,
        "publish_date": merged_record.get("publish_date", ""),
        "revenue_yi": revenue_yi,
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
        if pnp is None and eps is None:
            return
        prev = by_year_inst[fy].get(inst)
        if prev is None or (rep_date and rep_date >= prev.get("report_date", "")):
            by_year_inst[fy][inst] = {
                "institution": inst,
                "report_date": rep_date,
                "parent_net_profit_yi": pnp,
                "basic_eps": eps,
                "revenue_yi": rev,
            }

    # 1. Comein 实测格式：data 为 {公司名: {standardizedInfo, forecastList: [{publishDate, orgNameAbbr, forecastItems}]}}
    if isinstance(raw, dict) and isinstance(raw.get("data"), dict):
        for entity in raw["data"].values():
            if not isinstance(entity, dict):
                continue
            std = entity.get("standardizedInfo") or {}
            raw_code = str(std.get("ticker") or std.get("fullCode") or std.get("assetCode") or "").strip()
            if raw_code:
                c6, _ = parse_a_share_code(raw_code.split(".")[0])
                if c6 != target_code6:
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
        if row_code:
            c6, _ = parse_a_share_code(row_code)
            if c6 != target_code6:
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
        epss = [r["basic_eps"] for r in recs if r["basic_eps"] is not None]
        summary[str(fy)] = {
            "fiscal_year": fy,
            "institution_count": len(recs),
            "parent_net_profit_median_yi": round(median(pnps), 4) if pnps else None,
            "basic_eps_median": round(median(epss), 4) if epss else None,
            "records": sorted(recs, key=lambda r: r.get("report_date", ""), reverse=True)[:15],
        }
    return summary


def _build_report_date_queries(target_fy: int) -> tuple[list[dict[str, Any]], list[int], list[tuple[int, str, str]]]:
    """构造最近 3 个完整年度 + 当年已披露季末查询参数。"""
    hist_years = [target_fy - 3, target_fy - 2, target_fy - 1]
    queries: list[dict[str, Any]] = [
        {"fiscalYear": str(y), "reportType": "A", "type": "year"} for y in hist_years
    ]
    interim_specs = [
        (target_fy, "Q3", f"{target_fy}-09-30"),
        (target_fy, "H1", f"{target_fy}-06-30"),
        (target_fy, "Q1", f"{target_fy}-03-31"),
    ]
    for fy, rtype, _ in interim_specs:
        queries.append({"fiscalYear": str(fy), "reportType": rtype, "type": "year"})
    return queries, hist_years, interim_specs


def collect_and_normalize_pb_inputs(
    *,
    ticker: str,
    company: str,
    route_evidence: dict[str, Any],
    run_dir: Path,
    mcp: Any = None,
) -> dict[str, Any]:
    """阶段 2 & 3：取行情、财务、盈利预测与同业数据，并统一为普通股口径，写入 pb_inputs.json。"""
    log_root = logs_dir(run_dir) / "mcp"
    log_root.mkdir(parents=True, exist_ok=True)

    full_code = canonical_a_full_code(ticker)
    code6, _ = parse_a_share_code(full_code)
    industry = route_evidence.get("industry") or {}
    sector = industry.get("sector") or "bank"
    subsector = industry.get("subsector") or sector

    # 选择同业候选（剔除标的自身）
    raw_peers = SUBSECTOR_PEER_POOLS.get(subsector) or SUBSECTOR_PEER_POOLS.get(sector) or []
    peer_candidates = [
        (p_code, p_name)
        for p_code, p_name in raw_peers
        if parse_a_share_code(p_code)[0] != code6
    ]

    all_queries = [company] + [name for _, name in peer_candidates]
    all_codes = [full_code] + [p_code for p_code, _ in peer_candidates]

    owns_client = mcp is None
    if owns_client:
        from valuation.comein.comein import ComeinClient
        client_ctx = ComeinClient()
        api = client_ctx.__enter__()
    else:
        client_ctx = None
        api = mcp

    try:
        # 1. 同批行情（标的 + 同业）
        quote_raw = api.price_performance(
            all_queries,
            include=["standardized_info", "regular_market", "market_value", "valuation", "period_change"],
        )
        dump_json(log_root / "pb_price_performance.json", quote_raw)

        quote_rows = _extract_finance_rows(quote_raw)
        quotes_by_code6: dict[str, dict[str, Any]] = {}
        for row in quote_rows:
            norm = normalize_quote_row(row)
            if norm["code6"]:
                quotes_by_code6[norm["code6"]] = norm

        target_quote = quotes_by_code6.get(code6)
        valuation_date = (
            (target_quote or {}).get("valuation_date")
            or datetime.now().strftime("%Y-%m-%d")
        )
        target_fy = determine_target_fiscal_year(valuation_date)
        forecast_years = [target_fy, target_fy + 1, target_fy + 2]

        period_queries, hist_years, interim_specs = _build_report_date_queries(target_fy)

        # 2. 历史及季末财务（BS / IS / indicators 分别请求并落盘）
        bs_raw = api.finance_search(all_queries, period_queries, BS_SEARCH_FIELDS, ["BS"])
        dump_json(log_root / "pb_finance_bs.json", bs_raw)

        is_raw = api.finance_search(all_queries, period_queries, IS_SEARCH_FIELDS, ["IS"])
        dump_json(log_root / "pb_finance_is.json", is_raw)

        ind_raw = api.finance_search(all_queries, period_queries, INDICATOR_SEARCH_FIELDS, ["indicators"])
        dump_json(log_root / "pb_finance_indicators.json", ind_raw)

        # 3. 财务快照核对披露日与归母权益
        snapshot_raw = None
        try:
            snapshot_raw = api.financial_snapshot([company])
            dump_json(log_root / "pb_financial_snapshot.json", snapshot_raw)
        except Exception as exc:
            dump_json(log_root / "pb_financial_snapshot_error.json", {"error": str(exc)})

        # 4. 机构全年盈利预测（标的 + 同业）
        forecast_raw_by_code6: dict[str, Any] = {}
        for q_code, q_name in [(full_code, company), *peer_candidates]:
            q_c6, _ = parse_a_share_code(q_code)
            try:
                f_raw = api.profit_forecast([q_name], fiscalYears=[str(y) for y in forecast_years])
                forecast_raw_by_code6[q_c6] = f_raw
                dump_json(log_root / f"pb_profit_forecast_{q_c6}.json", f_raw)
            except Exception as exc:
                forecast_raw_by_code6[q_c6] = {"error": str(exc)}
                dump_json(log_root / f"pb_profit_forecast_{q_c6}_error.json", {"error": str(exc)})
    finally:
        if client_ctx is not None:
            client_ctx.__exit__(None, None, None)

    all_fin_rows = (
        _extract_finance_rows(bs_raw)
        + _extract_finance_rows(is_raw)
        + _extract_finance_rows(ind_raw)
    )

    def _build_entity_financials(ent_code6: str, ent_quote: dict[str, Any] | None) -> tuple[list[dict[str, Any]], dict[str, Any] | None]:
        ent_rows = [r for r in all_fin_rows if _match_code6(r, ent_code6)]
        fallback_sh = (ent_quote or {}).get("total_shares_m")

        annuals: list[dict[str, Any]] = []
        for y in hist_years:
            rdate = f"{y}-12-31"
            merged, versions = _select_period_record(ent_rows, rdate, valuation_date)
            if merged is None:
                continue
            norm = normalize_period_common_equity(
                report_date=rdate,
                period_label=f"{y}A",
                merged_record=merged,
                fallback_shares_m=fallback_sh,
            )
            norm["fiscal_year"] = y
            norm["version_count"] = len(versions)
            annuals.append(norm)

        latest_interim: dict[str, Any] | None = None
        for fy, rtype, rdate in interim_specs:
            merged, versions = _select_period_record(ent_rows, rdate, valuation_date)
            if merged is not None:
                norm = normalize_period_common_equity(
                    report_date=rdate,
                    period_label=f"{fy}{rtype}",
                    merged_record=merged,
                    fallback_shares_m=fallback_sh,
                )
                norm["fiscal_year"] = fy
                norm["report_type"] = rtype
                norm["version_count"] = len(versions)
                latest_interim = norm
                break
        return annuals, latest_interim

    target_annuals, target_interim = _build_entity_financials(code6, target_quote)
    target_consensus = parse_profit_forecast_records(
        forecast_raw_by_code6.get(code6), code6, forecast_years, valuation_date
    )

    peers_data: list[dict[str, Any]] = []
    for p_code, p_name in peer_candidates:
        p_c6, _ = parse_a_share_code(p_code)
        p_quote = quotes_by_code6.get(p_c6)
        p_annuals, p_interim = _build_entity_financials(p_c6, p_quote)
        p_consensus = parse_profit_forecast_records(
            forecast_raw_by_code6.get(p_c6), p_c6, forecast_years, valuation_date
        )
        peers_data.append({
            "ticker": p_code,
            "code6": p_c6,
            "name": p_name,
            "subsector": subsector,
            "market": p_quote or {"price": None, "valuation_date": "", "currency": "CNY"},
            "historical_annual": p_annuals,
            "latest_interim": p_interim,
            "consensus_forecast": p_consensus,
        })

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
            "canonical_code": full_code,
            "code6": code6,
            "company": company,
            "matched_name": route_evidence.get("matched_name") or company,
            "market_type": "A",
            "sector": sector,
            "subsector": subsector,
            "sw_industry": industry.get("sw_industry", ""),
        },
        "market": target_quote or {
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
            "financials": "company_finance_search(BS/IS/indicators)",
            "snapshot": "get_financial_snapshot",
            "consensus": "getStockProfitForecast",
        },
    }
    dump_json(run_dir / "pb_inputs.json", payload)
    return payload
