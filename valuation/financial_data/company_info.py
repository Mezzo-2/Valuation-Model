"""第一步公司档案。只保留进门能取到的字段，缺的不写。"""

from __future__ import annotations

from typing import Any

from valuation.shared.markets import stock_listing_key

YUAN_PER_YI = 100_000_000.0

PROFILE_LABELS = (
    ("short_name", "公司简称"),
    ("ticker", "证券代码"),
    ("industry_levels", "行业"),
    ("main_business", "主营业务"),
    ("legal_representative", "法定代表人"),
)

MARKET_LABELS = (
    ("price", "当前股价（元）"),
    ("as_of", "数据日期"),
    ("chg_1d", "1日涨跌幅"),
    ("chg_1w", "近1周涨跌幅"),
    ("chg_1m", "1月涨跌幅"),
    ("chg_3m", "3月涨跌幅"),
    ("chg_6m", "6月涨跌幅"),
    ("chg_ytd", "年初至今涨跌幅"),
    ("mcap_yi", "总市值（亿元）"),
    ("float_mcap_yi", "流通市值（亿元）"),
)

PCT_MARKET_KEYS = frozenset(
    {"chg_1d", "chg_1w", "chg_1m", "chg_3m", "chg_6m", "chg_ytd"}
)
MARKET_QUOTE_FIELDS = ("regular_market", "market_value", "valuation", "standardized_info", "period_change")


def build_company_info(
    details: Any,
    price: Any,
    *,
    ticker: str,
    company: str,
) -> dict[str, Any]:
    detail = match_stock_row(details, ticker)
    quote = match_stock_row(price, ticker)
    quote_std = _block(quote, "standardized_info")
    regular = _block(quote, "regular_market")
    change = _block(quote, "period_change")
    mcap = _block(quote, "market_value") or _block(detail, "market_value")

    out_profile = _omit(stock_profile(detail, ticker=ticker, company=company, quote_std=quote_std))
    out_market = _omit(
        {
            "price": _plain(regular.get("latestPrice") or regular.get("latest_price")),
            "as_of": next(
                (value[:10] for key in ("snapshotDate", "snapshot_date", "dataTime", "data_time")
                 if (value := _text(quote_std.get(key)))),
                "",
            ),
            "chg_1d": _pct(change, "pctChange", "pct_change"),
            "chg_1w": _pct(change, "periodReturn1w", "period_return_1w"),
            "chg_1m": _pct(change, "periodReturn1m", "period_return_1m"),
            "chg_3m": _pct(change, "periodReturn3m", "period_return_3m"),
            "chg_6m": _pct(change, "periodReturn6m", "period_return_6m"),
            "chg_ytd": _pct(change, "periodReturnYtd", "period_return_ytd"),
            "mcap_yi": _yi(mcap.get("totalMarketValue") or mcap.get("total_market_value")),
            "float_mcap_yi": _yi(mcap.get("floatMarketValue") or mcap.get("float_market_value")),
        }
    )
    payload: dict[str, Any] = {
        "query": company or ticker,
        "source": {
            "profile": "get_stock_details",
            "market": "pricePerformance",
        },
    }
    if out_profile:
        payload["profile"] = out_profile
    if out_market:
        payload["market"] = out_market
    as_of = out_market.get("as_of") if out_market else ""
    if as_of:
        payload["ts"] = as_of
    return payload


def profile_rows(info: dict[str, Any]) -> list[tuple[str, str]]:
    profile = info.get("profile") or {}
    rows: list[tuple[str, str]] = []
    for key, label in PROFILE_LABELS:
        value = profile.get(key)
        if key == "industry_levels":
            value = " / ".join(value or [])
        if value in (None, ""):
            continue
        rows.append((label, str(value)))
    return rows


def market_rows(info: dict[str, Any], *, show_missing: bool = False) -> list[tuple[str, Any, bool]]:
    market = info.get("market") or {}
    rows: list[tuple[str, Any, bool]] = []
    for key, label in MARKET_LABELS:
        value = market.get(key)
        if value in (None, ""):
            if not show_missing or (key != "as_of" and key not in PCT_MARKET_KEYS):
                continue
            value = "-"
        rows.append((label, value, key in PCT_MARKET_KEYS))
    return rows


def stock_profile(
    detail: dict[str, Any],
    *,
    ticker: str,
    company: str,
    quote_std: dict[str, Any] | None = None,
) -> dict[str, Any]:
    std = _block(detail, "standardized_info") or quote_std or detail
    industry = _block(detail, "industry_concepts")
    profile = _block(detail, "business_profile")
    management = _block(detail, "management")
    return {
        "short_name": _field(std, "stock_short_name", "stockShortName") or company,
        "ticker": _field(std, "stock_code", "stockCode") or ticker,
        "full_code": _field(std, "stock_full_code", "stockFullCode"),
        "industry_levels": _industry_levels(industry),
        "main_business": _field(profile, "main_business", "mainBusiness"),
        "legal_representative": _field(management, "legal_representative", "legalRepresentative"),
    }


def _industry_levels(block: dict[str, Any]) -> list[str]:
    levels = [
        value for idx, ordinal in enumerate(("first", "second", "third"), start=1)
        if (value := _field(block, f"level{idx}_industry", f"level{idx}Industry",
                            f"sw_level{idx}", f"swLevel{idx}", f"sw_{ordinal}"))
    ]
    joined = _field(block, "sw_industry", "swIndustry")
    return levels or ([joined] if joined else [])


def match_stock_row(raw: Any, ticker: str) -> dict[str, Any]:
    """匹配同一上市证券。完整代码优先于简称代码。"""
    if isinstance(raw, dict):
        for key in ("data", "stocks", "items", "result"):
            if isinstance(raw.get(key), (list, dict)):
                raw = raw[key]
                break
    rows = raw if isinstance(raw, list) else [raw]
    target = stock_listing_key(ticker)
    short_match = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        std = _block(row, "standardized_info")
        full = _field(std, "stock_full_code", "stockFullCode") or _field(row, "stock_full_code", "stockFullCode")
        if full:
            if stock_listing_key(full) == target:
                return row
        else:
            code = _field(std, "stock_code", "stockCode") or _field(row, "stock_code", "stockCode")
            if code and stock_listing_key(code) == target:
                short_match = row
    return short_match


def _field(row: dict[str, Any], *keys: str) -> str:
    for key in keys:
        if value := _text(row.get(key)):
            return value
    return ""


def _block(row: dict[str, Any], key: str) -> dict[str, Any]:
    value = row.get(key)
    return value if isinstance(value, dict) else {}


def _text(value: Any) -> str:
    text = str(value or "").strip()
    if text in {"无数据", "None", "null", "--"}:
        return ""
    return text


def _plain(value: Any) -> float | None:
    from valuation.financial_data.fetch import parse_plain

    return parse_plain(value)


def _pct(change: dict, *keys: str) -> float | None:
    for key in keys:
        text = str(change.get(key, "")).strip()
        percent = text.endswith("%")
        number = _plain(text[:-1] if percent else text)
        if number is not None:
            return number / 100.0 if percent else number
    return None


def _yi(value: Any) -> float | None:
    text = str(value or "").strip()
    if "亿" in text:
        number = _plain(text.replace("亿", ""))
        return number
    number = _plain(value)
    if number is None:
        return None
    if abs(number) >= YUAN_PER_YI:
        return round(number / YUAN_PER_YI, 4)
    return number


def _omit(raw: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in raw.items() if value not in (None, "", [])}
