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
