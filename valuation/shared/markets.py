"""港美市场的少量共用规则；未指定市场的旧事实文件仍走 A 股路径。"""
from __future__ import annotations

import math
import re


def market_of(value: dict | str) -> str:
    if isinstance(value, dict):
        if value.get("market_type") in {"A", "HK", "US"}:
            return value["market_type"]
        value = str(value.get("full_code") or value.get("ticker") or "")
    token = value.strip().upper()
    if re.fullmatch(r"HK\d{1,5}", token) or token.endswith(".HK") or re.fullmatch(r"\d{5}", token):
        return "HK"
    if token.startswith("US") or token.endswith((".US", ".NASDAQ", ".NYSE")) or re.fullmatch(r"[A-Z][A-Z.\-]*", token):
        return "US"
    return "A"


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


def canonical_a_full_code(ticker: str) -> str:
    code, exch = parse_a_share_code(ticker)
    if exch and re.fullmatch(r"\d{6}", code):
        return f"{code}.{exch}"
    return str(ticker or "").strip().upper()


def stock_listing_key(ticker: str) -> str:
    """为证券资料匹配统一交易所和代码写法。"""
    token = str(ticker or "").strip().upper()
    market = listing_market(token)
    if market == "A":
        return canonical_a_full_code(token)
    if market == "HK":
        code = token.removeprefix("HK").removesuffix(".HK")
        return "hk" + code.zfill(5)
    symbol = re.sub(r"\.(US|NASDAQ|NYSE|AMEX)$", "", token)
    if symbol == token:
        symbol = symbol.removeprefix("US")
    return "us" + symbol.lower()


def is_foreign(facts: dict) -> bool:
    return market_of(facts) != "A"


# 同一发行人的另一上市地。比较时去掉前导零，所以 06030.HK 与 600030.SH 同组。
ISSUER_CODES = (
    frozenset({"600036", "3968"}),
    frozenset({"601318", "2318"}),
    frozenset({"600030", "6030"}),
)


def code_key(ticker: str) -> str:
    digits = "".join(ch for ch in str(ticker or "") if ch.isdigit())
    return digits.lstrip("0")


def same_issuer_code(left: str, right: str) -> bool:
    a, b = code_key(left), code_key(right)
    if not a or not b:
        return False
    if a == b:
        return True
    return any(a in group and b in group for group in ISSUER_CODES)


def number(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)
