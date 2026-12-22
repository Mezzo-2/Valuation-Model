"""根据市场及申万行业确认企业类型，校验手动指定的方法。"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from valuation.shared.io import dump_json, logs_dir
from valuation.shared.markets import market_of

# 已知保险主体子行业映射（用于区分寿险、财险与综合保险集团）
_INSURANCE_SUBSECTOR_BY_CODE: dict[str, str] = {
    "601628": "life_insurance",           # 中国人寿
    "601336": "life_insurance",           # 新华保险
    "601318": "comprehensive_insurance",  # 中国平安
    "601601": "comprehensive_insurance",  # 中国太保
    "601319": "comprehensive_insurance",  # 中国人保
    "000627": "life_insurance",           # 天茂集团（国华人寿）
}

_BANK_L2_MAP: tuple[tuple[str, str], ...] = (
    ("国有大型银行", "state_owned_bank"),
    ("股份制银行", "joint_stock_bank"),
    ("城商行", "regional_bank"),
    ("农商行", "regional_bank"),
    ("区域性银行", "regional_bank"),
)


ROUTE_SCHEMA_VERSION = 1


class RoutingError(RuntimeError):
    """证券识别或行业分类失败（归因至 route 阶段，支持重试）。"""


def parse_a_share_code(ticker: str) -> tuple[str, str]:
    """解析 A 股证券代码，返回 (6位数字代码, 交易所后缀 SH/SZ/BJ 或空字符串)。"""
    token = str(ticker or "").strip().upper()
    m = re.fullmatch(r"(?:(SH|SZ|BJ)\.?(\d{6})|(\d{6})(?:\.(SH|SZ|BJ))?)", token)
    if not m:
        return token, ""
    if m.group(2):
        return m.group(2), m.group(1)
    code = m.group(3)
    exch = m.group(4) or _infer_a_exchange(code)
    return code, exch


def _infer_a_exchange(code6: str) -> str:
    if code6.startswith(("6", "9")):
        return "SH"
    if code6.startswith(("0", "2", "3")):
        return "SZ"
    if code6.startswith(("4", "8")):
        return "BJ"
    return ""


def listing_market(ticker: str) -> str:
    """后缀在最后一个点之后。BRK.B.US 的市场是 US，类别股标识保留在代码里。"""
    token = str(ticker or "").strip().upper()
    if "." in token:
        suffix = token.rsplit(".", 1)[-1]
        if suffix in {"SH", "SZ", "BJ"}:
            return "A"
        if suffix == "HK":
            return "HK"
        if suffix in {"US", "NASDAQ", "NYSE", "AMEX"}:
            return "US"
    return market_of(token)


def resolve_market(ticker: str, declared: str | None = None) -> str:
    found = listing_market(ticker)
    if declared and declared.strip().upper() not in {found, ""}:
        raise RoutingError(f"市场参数 {declared} 与证券代码 {ticker} 的后缀 {found} 冲突")
    return found


def canonical_a_full_code(ticker: str) -> str:
    code, exch = parse_a_share_code(ticker)
    if exch and re.fullmatch(r"\d{6}", code):
        return f"{code}.{exch}"
    return str(ticker or "").strip().upper()


def _is_bank(text: str) -> bool:
    return any(word in text for word in ("银行", "銀行"))


def _is_insurance(text: str) -> bool:
    return any(word in text for word in ("保险", "保險", "寿险", "壽險", "财险", "財險", "产险", "產險"))


def _extract_rows(raw: Any) -> list[dict[str, Any]]:
    if isinstance(raw, list):
        return [r for r in raw if isinstance(r, dict)]
    if isinstance(raw, dict):
        for key in ("data", "stocks", "items", "result"):
            val = raw.get(key)
            if isinstance(val, list):
                return [r for r in val if isinstance(r, dict)]
            if isinstance(val, dict):
                return [val]
        if any(k in raw for k in ("standardized_info", "industry_concepts", "stock_code", "stockCode")):
            return [raw]
    return []


def _match_stock_row(rows: list[dict[str, Any]], ticker: str) -> dict[str, Any] | None:
    from valuation.financial_data.statements import canonical_code

    target = canonical_code(ticker)
    target_code, target_exch = parse_a_share_code(ticker)
    target_full = f"{target_code}.{target_exch}" if target_exch else target_code
    for row in rows:
        std = row.get("standardized_info") if isinstance(row.get("standardized_info"), dict) else {}
        raw_full = str(
            std.get("stock_full_code") or std.get("stockFullCode")
            or row.get("stock_full_code") or row.get("stockFullCode") or ""
        ).strip()
        raw_code = str(
            std.get("stock_code") or std.get("stockCode")
            or row.get("stock_code") or row.get("stockCode") or ""
        ).strip()
        for candidate in (raw_full, raw_code):
            if candidate and canonical_code(candidate) == target:
                return row
        code_part, exch_part = parse_a_share_code((raw_full or raw_code).upper())
        if raw_full and raw_full.upper() == target_full:
            return row
        if code_part == target_code and (not target_exch or not exch_part or exch_part == target_exch):
            if listing_market(ticker) == "A":
                return row
    return None


def _extract_sw_levels(row: dict[str, Any]) -> tuple[str, str, str, str]:
    ic = row.get("industry_concepts") if isinstance(row.get("industry_concepts"), dict) else {}
    l1 = str(
        ic.get("level1_industry") or ic.get("sw_level1") or ic.get("swLevel1") or ic.get("sw_first") or ""
    ).strip()
    l2 = str(
        ic.get("level2_industry") or ic.get("sw_level2") or ic.get("swLevel2") or ic.get("sw_second") or ""
    ).strip()
    l3 = str(
        ic.get("level3_industry") or ic.get("sw_level3") or ic.get("swLevel3") or ic.get("sw_third") or ""
    ).strip()
    if not (l1 or l2 or l3):
        joined = str(ic.get("sw_industry") or ic.get("swIndustry") or "").strip()
        if joined:
            parts = [p.strip() for p in re.split(r"[/\-—>]+", joined) if p.strip()]
            l1 = parts[0] if len(parts) > 0 else ""
            l2 = parts[1] if len(parts) > 1 else ""
            l3 = parts[2] if len(parts) > 2 else ""
    display = " / ".join(p for p in (l1, l2, l3) if p)
    return l1, l2, l3, display


def _infer_insurance_subsector(code6: str, company: str, main_business: str) -> str:
    if code6 in _INSURANCE_SUBSECTOR_BY_CODE:
        return _INSURANCE_SUBSECTOR_BY_CODE[code6]
    text = f"{company} {main_business}"
    has_life = any(k in text for k in ("人寿", "寿险", "人身险"))
    has_pc = any(k in text for k in ("财险", "财产险", "产险"))
    has_bank = "银行" in text
    if (has_life and has_pc) or (has_life and has_bank) or "集团" in company:
        return "comprehensive_insurance"
    if has_pc and not has_life:
        return "p_and_c_insurance"
    if has_life:
        return "life_insurance"
    return "comprehensive_insurance"


def classify_from_detail_row(
    row: dict[str, Any],
    *,
    ticker: str,
    company: str,
) -> dict[str, Any]:
    """根据已匹配的 get_stock_details 记录执行确定性分类。"""
    std = row.get("standardized_info") if isinstance(row.get("standardized_info"), dict) else {}
    profile = row.get("business_profile") if isinstance(row.get("business_profile"), dict) else {}
    code6, exch = parse_a_share_code(ticker)
    full_code = str(
        std.get("stock_full_code") or std.get("stockFullCode") or canonical_a_full_code(ticker)
    ).strip().upper()
    short_name = str(
        std.get("stock_short_name") or std.get("stockShortName") or company
    ).strip()
    main_business = str(profile.get("main_business") or profile.get("mainBusiness") or "").strip()
    l1, l2, l3, sw_display = _extract_sw_levels(row)

    industry = {
        "sw_level1": l1,
        "sw_level2": l2,
        "sw_level3": l3,
        "sw_industry": sw_display,
        "sector": None,
        "subsector": None,
        "classification_gap": None,
    }

    business_type = "corporate"
    rule = "default_ordinary_a_share"

    if _is_bank(l1) or _is_bank(l2):
        business_type = "financial"
        subsector = "bank"
        for kw, tag in _BANK_L2_MAP:
            if kw in l2 or kw in l3:
                subsector = tag
                break
        industry["sector"] = "bank"
        industry["subsector"] = subsector
        rule = f"sw_bank:{l2 or l1}"
    elif _is_insurance(f"{l1} {l2} {l3}"):
        business_type = "financial"
        subsector = _infer_insurance_subsector(code6, short_name or company, main_business)
        industry["sector"] = "insurance"
        industry["subsector"] = subsector
        rule = f"sw_insurance:{subsector}"
    elif l1 in {"非银金融", "非銀金融"}:
        combined = f"{l2} {l3}"
        if _is_insurance(combined):
            business_type = "financial"
            subsector = _infer_insurance_subsector(code6, short_name or company, main_business)
            industry["sector"] = "insurance"
            industry["subsector"] = subsector
            rule = f"sw_insurance:{subsector}"
        elif any(word in combined for word in ("证券", "證券")):
            business_type = "financial"
            industry["sector"] = "broker"
            industry["subsector"] = "broker"
            rule = "sw_broker"
        else:
            business_type = "pending"
            industry["classification_gap"] = (
                f"仅识别到申万一级行业「非银金融」（二级：{l2 or '空'}），未能确认保险或券商子类"
            )
            rule = "ambiguous_non_bank_financial"
    elif not l1:
        business_type = "pending"
        industry["classification_gap"] = "证券详情缺少申万行业分类，无法自动分流"
        rule = "missing_sw_industry"

    return {
        "schema_version": ROUTE_SCHEMA_VERSION,
        "ticker": ticker,
        "canonical_code": full_code,
        "code6": code6,
        "exchange": exch,
        "company_input": company,
        "matched_name": short_name,
        "market_type": "A",
        "business_type": business_type,
        "rule": rule,
        "industry": industry,
        "main_business": main_business,
        "source": "get_stock_details",
    }


def classify_security(
    ticker: str,
    company: str,
    *,
    run_dir: Path | None = None,
    mcp: Any = None,
    forced_method: str | None = None,
    declared_market: str | None = None,
) -> dict[str, Any]:
    """识别证券并输出路由证据；若提供 run_dir 则落盘原始日志与 route_evidence.json。"""
    market = resolve_market(ticker, declared_market)
    if market != "A":
        return _classify_listed_market(
            ticker, company, market, run_dir=run_dir, mcp=mcp, forced_method=forced_method,
        )

    query_code = canonical_a_full_code(ticker)
    owns_client = mcp is None
    raw: Any = None
    try:
        if owns_client:
            from valuation.comein.comein import ComeinClient
            with ComeinClient() as client:
                raw = client.stock_details(
                    [query_code],
                    include=["standardized_info", "industry_concepts", "business_profile"],
                )
        else:
            raw = mcp.stock_details(
                [query_code],
                include=["standardized_info", "industry_concepts", "business_profile"],
            )
    except Exception as exc:
        raise RoutingError(f"证券分类接口 get_stock_details 调用失败: {type(exc).__name__}: {exc}") from exc

    if run_dir is not None:
        dump_json(logs_dir(run_dir) / "mcp" / "route_stock_details.json", raw)

    rows = _extract_rows(raw)
    matched = _match_stock_row(rows, ticker)
    if matched is None:
        raise RoutingError(
            f"get_stock_details 回包未能按交易所与代码精确匹配 {ticker}（查询 {query_code}）"
        )

    evidence = classify_from_detail_row(matched, ticker=ticker, company=company)
    if forced_method == "pb":
        evidence["forced_method"] = "pb"
        if not evidence["industry"].get("sector"):
            raise RoutingError("金融预测需要确认银行、保险或券商行业")
    elif forced_method == "pe" and evidence["business_type"] != "pending":
        if evidence["industry"].get("sector"):
            raise RoutingError("金融企业不能套用普通企业利润表")
        evidence["forced_method"] = "pe"
    elif evidence["business_type"] == "pending":
        if run_dir is not None:
            dump_json(run_dir / "route_evidence.json", evidence)
        raise RoutingError(evidence["industry"].get("classification_gap") or "证券分类未确认")

    if run_dir is not None:
        dump_json(run_dir / "route_evidence.json", evidence)
    return evidence


def _classify_listed_market(
    ticker: str,
    company: str,
    market: str,
    *,
    run_dir: Path | None,
    mcp: Any,
    forced_method: str | None,
) -> dict[str, Any]:
    """港股和美股同样先看公司资料。金融企业进入金融研究，不先当成普通企业再跳过。"""
    from valuation.financial_data.fetch import supported_financial_sector
    from valuation.financial_data.statements import canonical_code

    owns_client = mcp is None
    try:
        if owns_client:
            from valuation.comein.comein import ComeinClient
            with ComeinClient() as client:
                raw = client.stock_details(
                    [canonical_code(ticker)],
                    include=["standardized_info", "industry_concepts", "business_profile"],
                )
        else:
            raw = mcp.stock_details(
                [canonical_code(ticker)],
                include=["standardized_info", "industry_concepts", "business_profile"],
            )
    except Exception as exc:
        raise RoutingError(f"证券分类接口 get_stock_details 调用失败: {type(exc).__name__}: {exc}") from exc
    if run_dir is not None:
        dump_json(logs_dir(run_dir) / "mcp" / "route_stock_details.json", raw)
    rows = _extract_rows(raw)
    row = _match_stock_row(rows, ticker)
    if row is None:
        raise RoutingError(f"get_stock_details 回包未能按规范代码精确匹配 {ticker}")
    ic = row.get("industry_concepts") if isinstance(row.get("industry_concepts"), dict) else {}
    labels = {
        "level1_industry": ic.get("level1_industry") or ic.get("sw_level1") or "",
        "level2_industry": ic.get("level2_industry") or ic.get("sw_level2") or "",
        "level3_industry": ic.get("level3_industry") or ic.get("sw_level3") or "",
        "concepts": ic.get("concepts") or "",
        "company_name": "",
    }
    # 名称和概念只作弱证据，分类以行业字段和已匹配证券为准。
    sector = supported_financial_sector({
        "level2_industry": labels["level2_industry"],
        "level3_industry": labels["level3_industry"],
        "concepts": "",
        "company_name": "",
    })
    level1 = str(labels["level1_industry"])
    if sector is None and (_is_bank(level1) or _is_insurance(level1)):
        sector = "insurance" if _is_insurance(level1) else "bank"
    business_type = "financial" if sector else "corporate"
    if forced_method == "pe" and business_type == "financial":
        raise RoutingError("金融企业不能套用普通企业利润表")
    if forced_method == "pb" and business_type != "financial":
        raise RoutingError("金融预测需要确认银行、保险或券商行业")
    subsector = {"bank": "bank", "insurance": "comprehensive_insurance", "broker": "broker"}.get(sector or "")
    evidence = {
        "schema_version": ROUTE_SCHEMA_VERSION,
        "ticker": ticker,
        "canonical_code": canonical_code(ticker),
        "company_input": company,
        "matched_name": company,
        "market_type": market,
        "business_type": business_type,
        "rule": f"{market.lower()}_{sector or 'corporate'}",
        "industry": {
            "sw_level1": str(labels["level1_industry"]),
            "sw_level2": str(labels["level2_industry"]),
            "sw_level3": str(labels["level3_industry"]),
            "sw_industry": " / ".join(str(labels[k]) for k in ("level1_industry", "level2_industry", "level3_industry") if labels[k]),
            "sector": sector,
            "subsector": subsector,
            "classification_gap": None if sector or business_type == "corporate" else "未能确认金融子行业",
        },
        "source": "get_stock_details",
    }
    if run_dir is not None:
        dump_json(run_dir / "route_evidence.json", evidence)
    return evidence
