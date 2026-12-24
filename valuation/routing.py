"""用证券资料选择估值流程，并保存路由依据。"""

from __future__ import annotations

import json
from contextlib import nullcontext
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field
from pydantic_ai import Agent, PromptedOutput, UsageLimits

from valuation.financial_data.company_info import match_stock_row, stock_profile
from valuation.shared.env import build_chat_model
from valuation.shared.io import dump_json, evidence_dir
from valuation.shared.markets import listing_market, stock_listing_key

ROUTE_SCHEMA_VERSION = 2


class RoutingError(RuntimeError):
    """证券识别或流程选择失败，可在 route 阶段重试。"""


class RouteDecision(BaseModel):
    route: Literal["finance", "corporate"] = Field(
        description="finance 走金融 P/B 流程；corporate 走普通企业 P/E + DCF 流程"
    )
    reason: str = Field(min_length=4, description="一句话说明路由依据")


_router = Agent(
    output_type=PromptedOutput(RouteDecision),
    retries=0,
    instructions=(
        "根据公司名称、证券代码、上市市场、行业分类与主营业务简介，选择最合适的估值建模流程，必须二选一。\n"
        "finance：适用于以净资本或资产负债表驱动、按金融经营科目预测利润并滚动普通股权益的机构，"
        "例如商业银行、保险公司、综合券商与投资银行，含港股归在其他金融或投资及资产管理下的券商。\n"
        "corporate：适用于按业务分部预测收入与成本的企业，例如制造、消费、科技、医药、能源、地产开发，"
        "以及交易所、支付清算、金融软件、纯资管平台等轻资产金融服务或基础设施。\n"
        "证券资料仅用作业务事实。输出 route 和一句话 reason。"
    ),
)


def route_agent(profile: dict[str, Any], *, model: Any = None) -> RouteDecision:
    return _router.run_sync(
        json.dumps(profile, ensure_ascii=False),
        model=model if model is not None else build_chat_model(),
        usage_limits=UsageLimits(request_limit=1),
    ).output


def classify_security(
    ticker: str,
    company: str,
    *,
    run_dir: Path | None = None,
    mcp: Any = None,
    model: Any = None,
    forced_method: str | None = None,
    declared_market: str | None = None,
) -> dict[str, Any]:
    """精确识别上市证券，调用路由 Agent 并校验 CLI 方法约束。"""
    from valuation.comein.comein import ComeinClient

    market = listing_market(ticker)
    if declared_market and declared_market.strip().upper() != market:
        raise RoutingError(f"市场参数 {declared_market} 与证券代码 {ticker} 的市场 {market} 冲突")
    query_code = stock_listing_key(ticker)
    try:
        with (ComeinClient() if mcp is None else nullcontext(mcp)) as client:
            raw = client.stock_details(
                [query_code],
                include=["standardized_info", "industry_concepts", "business_profile"],
            )
    except Exception as exc:
        raise RoutingError(f"证券分类接口 get_stock_details 调用失败: {type(exc).__name__}: {exc}") from exc

    if run_dir is not None:
        dump_json(evidence_dir(run_dir) / "mcp" / "route_stock_details.json", raw)
    matched = match_stock_row(raw, ticker)
    if not matched:
        raise RoutingError(f"get_stock_details 回包未能按交易所与代码精确匹配 {ticker}（查询 {query_code}）")

    profile = stock_profile(matched, ticker=ticker, company=company)
    evidence = {
        "schema_version": ROUTE_SCHEMA_VERSION,
        "ticker": ticker,
        "canonical_code": query_code,
        "company_input": company,
        "matched_name": profile["short_name"],
        "market_type": market,
        "industry_levels": profile["industry_levels"],
        "main_business": profile["main_business"],
        "source": "get_stock_details",
    }
    try:
        decision = route_agent(evidence, model=model)
    except Exception as exc:
        raise RoutingError(f"估值路由 Agent 失败: {type(exc).__name__}: {exc}") from exc
    evidence.update(decision.model_dump())
    if forced_method:
        evidence["forced_method"] = forced_method
    if run_dir is not None:
        dump_json(run_dir / "route_evidence.json", evidence)

    expected_method = "pb" if decision.route == "finance" else "pe"
    if forced_method and forced_method != expected_method:
        raise RoutingError(f"--method {forced_method} 与 {decision.route} 路由冲突，应使用 --method {expected_method}")
    return evidence
