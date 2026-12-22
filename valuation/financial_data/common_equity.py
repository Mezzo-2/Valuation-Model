"""标的与同业共用的普通股股数、利润和权益估算。披露值优先，估算留下算式。"""
from __future__ import annotations

from typing import Any


SHARE_FIELDS = ("totalShare", "totalShares", "total_shares")


def first_present(source: dict[str, Any] | None, names: tuple[str, ...]) -> Any:
    if not isinstance(source, dict):
        return None
    for name in names:
        if source.get(name) not in (None, "", "-", "--"):
            return source.get(name)
    return None


def shares_from_market_cap(mcap_yi: float | None, price: float | None) -> float | None:
    """总市值（亿元）÷ 股价（元）× 100 = 百万股。"""
    if mcap_yi and price and mcap_yi > 0 and price > 0:
        return (mcap_yi / price) * 100.0
    return None


def shares_from_paid_in_capital(paid_in_capital_yi: float | None) -> float | None:
    """面值 1 元且股本范围一致时，实收资本（亿元）× 100 = 百万股。"""
    if paid_in_capital_yi and paid_in_capital_yi > 0:
        return paid_in_capital_yi * 100.0
    return None


def resolve_ending_shares(
    disclosed_m: float | None,
    paid_in_capital_yi: float | None,
    reference_m: float | None,
    *,
    par_value_yuan: float | None = None,
) -> tuple[float | None, str]:
    if disclosed_m is not None:
        if disclosed_m > 0:
            return disclosed_m, "报告期末普通股股数"
        return None, "期末普通股股数为非正数，不改用其他股数"
    if par_value_yuan == 1:
        converted = shares_from_paid_in_capital(paid_in_capital_yi)
        if converted is not None:
            return converted, "已确认每股面值 1 元，按实收资本换算"
    if reference_m is not None and reference_m > 0:
        return reference_m, "缺少期末股本，暂用参考股数并假设期间股本持平"
    return None, ""


def implied_common_profit(basic_eps: float | None, shares_m: float | None) -> float | None:
    """普通股利润（亿元）= EPS（元）× 股数（百万股）÷ 100。"""
    if basic_eps is None or not shares_m or shares_m <= 0:
        return None
    return basic_eps * shares_m / 100.0


def accept_distribution_gap(parent_net_profit_yi: float, implied_common_yi: float) -> bool:
    """盈利公司反推分派：差额为正且低于归母利润绝对值的 25%。"""
    if parent_net_profit_yi <= 0:
        return False
    diff = parent_net_profit_yi - implied_common_yi
    return 0.0 < diff < abs(parent_net_profit_yi) * 0.25


def resolve_common_profit(
    *,
    disclosed_yi: float | None,
    parent_yi: float | None,
    other_equity_yi: float | None,
    basic_eps: float | None,
    shares_m: float | None,
) -> tuple[float | None, float | None, str, str]:
    """返回普通股利润、非普通股分派、标记和依据。"""
    if disclosed_yi is not None:
        dist = parent_yi - disclosed_yi if parent_yi is not None else None
        return disclosed_yi, dist, "actual", "披露的普通股股东净利润"
    if other_equity_yi == 0 and parent_yi is not None:
        return parent_yi, 0.0, "actual", "已确认无其他权益工具，使用归母净利润"
    implied = implied_common_profit(basic_eps, shares_m)
    if (
        parent_yi is not None
        and implied is not None
        and (other_equity_yi is None or other_equity_yi > 0)
        and accept_distribution_gap(parent_yi, implied)
    ):
        diff = parent_yi - implied
        return (
            round(implied, 4),
            round(diff, 4),
            "derived",
            "按基本EPS与参考股数反推普通股净利润，差额视为非普通股分派",
        )
    if other_equity_yi is None:
        return None, None, "missing", "其他权益工具缺失，不能把归母净利润直接当作普通股利润"
    return None, None, "missing", ""


def resolve_common_equity(
    *,
    parent_equity_yi: float | None,
    other_equity_yi: float | None,
    disclosed_bvps: float | None,
    shares_m: float | None,
) -> tuple[float | None, str, str]:
    if parent_equity_yi is not None and other_equity_yi is not None and other_equity_yi > 0:
        return (
            parent_equity_yi - other_equity_yi,
            "derived",
            "归母权益减去权益端其他权益工具（优先股/永续债）",
        )
    if parent_equity_yi is not None and other_equity_yi == 0:
        return parent_equity_yi, "actual", "已确认无其他权益工具"
    implied = (
        disclosed_bvps * shares_m / 100.0
        if disclosed_bvps and disclosed_bvps > 0 and shares_m and shares_m > 0
        else None
    )
    if other_equity_yi is None and implied is not None:
        gap = parent_equity_yi - implied if parent_equity_yi is not None else None
        basis = "同期普通股BVPS乘以期末股数"
        if gap is not None:
            basis += f"；归母权益与反算相差 {gap:.2f} 亿元，缺失的其他权益工具未按零处理"
        return implied, "derived", basis
    if other_equity_yi is None and parent_equity_yi is not None:
        return None, "missing", "其他权益工具缺失，不能把归母权益直接当作普通股权益"
    if implied is not None:
        return implied, "derived", "披露普通股BVPS乘以期末普通股股数"
    return None, "missing", ""
