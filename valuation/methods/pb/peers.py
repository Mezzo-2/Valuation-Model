"""金融同业候选。只筛选发行人，不取数、不计算倍数。"""
from __future__ import annotations

from valuation.shared.markets import same_issuer_code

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


def select_peer_candidates(sector: str, subsector: str, ticker: str) -> list[tuple[str, str]]:
    """按子行业取候选，并去掉同一发行人的其他上市代码。"""
    raw = SUBSECTOR_PEER_POOLS.get(subsector) or SUBSECTOR_PEER_POOLS.get(sector) or []
    return [(code, name) for code, name in raw if not same_issuer_code(code, ticker)]
