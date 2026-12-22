"""金融同业候选过滤。同业动态提名由编排层复用 peer_agent 完成，不维护硬编码同业死表。"""
from __future__ import annotations

from valuation.shared.markets import same_issuer_code


def filter_peer_candidates(
    candidates: list[tuple[str, str]],
    ticker: str,
) -> list[tuple[str, str]]:
    """去掉与标的同一发行人的所有上市代码并保持去重顺序。"""
    seen: set[str] = set()
    out: list[tuple[str, str]] = []
    for code, name in candidates or []:
        token = str(code or "").strip()
        if not token or token in seen or same_issuer_code(token, ticker):
            continue
        seen.add(token)
        out.append((token, str(name or "").strip()))
    return out


def select_peer_candidates(
    sector: str,
    subsector: str,
    ticker: str,
    *,
    candidates: list[tuple[str, str]] | None = None,
) -> list[tuple[str, str]]:
    """过滤同业候选并剔除标的同一发行人；动态提名由编排层调用 peer_agent 注入。"""
    del sector, subsector
    return filter_peer_candidates(candidates or [], ticker)
