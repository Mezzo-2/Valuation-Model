"""收入拆分 agent：结合历史覆盖提出名单，由回填确认最终口径。"""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field
from pydantic_ai import Agent, RunContext

from valuation.research.split.split_plan import (
    CALIBER_RULES,
    hit_traces,
    is_residual_name,
    require_split_plan,
)
from valuation.research.contracts import SchemaError
from valuation.research.repair import StructuredStep
from valuation.research.agent_tools import _log, _log_messages

SearchFn = Callable[[str, bool, str], list[dict[str, Any]]]

MAX_CALIBER_SEARCHES = 3
_FORECAST_HINT = re.compile(r"展望|盈利预测|利润表|损益表|我们预计")
_PEEK_HINTS = ("分业务", "分产品", "业务分部", "業務分部", "分部资料", "营业收入", "營業收益", "营业收益", "营收", "亿元", "出货")
_DISCLOSURE = (
    "IMPORTANT DISCLOSURES",
    "conflict of interest",
    "52周收益率",
    "分析师：",
    "Rating and Target Price",
)


class SegmentPick(BaseModel):
    name: str = Field(description="券商拆分表里的一行，或年报父口径本身")
    parent: str = Field(default="", description="挂回的年报父口径")
    source_terms: list[str] = Field(
        default_factory=list,
        description="若合并多家券商近似拆法，填入切片原文出现过的原词",
    )


class SplitPlan(BaseModel):
    """拆分卡。不含历史金额或预测数字。"""

    caliber: Literal["official", "drilled"] = Field(
        description="停在年报口径，还是已用券商更细口径"
    )
    official_parents: list[str] = Field(default_factory=list, description="年报父口径")
    segments: list[SegmentPick] = Field(default_factory=list, description="交给历史回填的候选行")
    closed_parents: list[str] = Field(default_factory=list, description="已选具名子项完整覆盖的父项，差额分给组内子项")


class SearchTurn(BaseModel):
    """loop 里一拍：写下一句检索，或停下来写卡。"""

    stop: bool = Field(False, description="已够时为 True，不再检索")
    query: str = Field("", description="一句中文检索问题；stop 时留空")
    allow_image: bool = Field(False, description="分规格表在附图里时为 True")
    why: str = Field("", description="为何搜或为何停")


@dataclass
class SplitAgentDeps:
    company: str
    ticker: str
    forecast_years: list[str]
    official_names: list[str]
    official_rows: list[dict[str, Any]]
    search: SearchFn
    max_caliber_searches: int = MAX_CALIBER_SEARCHES
    verbose: bool = True
    stage: Literal["caliber"] = "caliber"
    draft: SplitPlan | None = None
    hits: list[dict[str, Any]] = field(default_factory=list)
    queries: list[dict[str, Any]] = field(default_factory=list)
    search_seq: int = 0
    parent_history_gaps: dict[str, list[str]] = field(default_factory=dict)
    run_dir: Path | None = None

    @property
    def stage_queries(self) -> list[dict[str, Any]]:
        return [item for item in self.queries if item.get("intent") == self.stage]

    @property
    def searches_left(self) -> int:
        return max(0, self.max_caliber_searches - len(self.stage_queries))

    @property
    def label(self) -> str:
        if self.company and self.ticker:
            return f"{self.company}（{self.ticker}）"
        return self.company or self.ticker


def query_errors(query: str, deps: SplitAgentDeps) -> list[str]:
    text = str(query or "").strip()
    errors: list[str] = []
    if not text:
        errors.append("问句不能为空")
        return errors
    if deps.company not in text and deps.ticker not in text:
        errors.append(f"问句须包含公司名或代码（{deps.label}）")
    if "父口径" in text:
        errors.append("问句不要写内部术语「父口径」")
    return errors


def execute_search(deps: SplitAgentDeps, query: str, allow_image: bool = False) -> dict[str, Any]:
    _log(deps, f"\n[loop] 检索  stage={deps.stage}  allow_image={allow_image}")
    _log(deps, f"[loop] 问句：{query}")
    if deps.searches_left <= 0:
        raise RuntimeError("检索次数已用完")
    deps.search_seq += 1
    query_id = f"search_{deps.search_seq}"
    _log(deps, f"[loop] 调用 searchComeinResource  {query_id}")
    hits = deps.search(query, allow_image, query_id)
    _log(deps, f"[loop] 回来 {len(hits)} 条（累计 {len(deps.hits) + len(hits)}）")
    for i, hit in enumerate(_compact_hits(hits, limit=6), 1):
        _log(
            deps,
            f"  hit[{i}] {hit.get('date')} {hit.get('institution')} {hit.get('title')}\n"
            f"         specs={hit.get('specs')} traces={hit.get('traces')} table={hit.get('has_table')}\n"
            f"         {hit.get('peek')}",
        )
    deps.queries.append(
        {
            "id": query_id,
            "intent": deps.stage,
            "query": query,
            "allow_image": allow_image,
            "anchor_segments": list(deps.official_names),
        }
    )
    deps.hits.extend(hits)
    return {
        "query_id": query_id,
        "searches_left": deps.searches_left,
        "new_hits": len(hits),
        "total_hits": len(deps.hits),
        "hits": _compact_hits(hits),
    }


def _official_lines(deps: SplitAgentDeps) -> tuple[str, str, str]:
    official = json.dumps(deps.official_names, ensure_ascii=False)
    rows = "；".join(
        f"{row.get('period')} {row.get('name')} {row.get('revenue_yi')}"
        for row in deps.official_rows
        if not row.get("is_total")
    )
    example = f"{deps.company} 如何取得收入、承担成本和风险，披露了哪些可对账的经营口径"
    return official, rows, example


def _caliber_search_instructions(ctx: RunContext[SplitAgentDeps]) -> str:
    deps = ctx.deps
    official, rows, example = _official_lines(deps)
    gaps = json.dumps(deps.parent_history_gaps, ensure_ascii=False)
    return (
        f"你正在为 {deps.label} 调研主营业务拆分口径（剩余检索次数：{deps.searches_left}）。\n"
        f"已知官方年报分部：{official}（近期明细：{rows or '无'}；往年改名不是并列分部；缺同口径年份：{gaps}）。\n"
        "任务：\n"
        f"- 首轮检索：围绕公司如何取得收入、市场主流研报如何拆分其业务线发起中文检索（问句须包含公司名或代码，例如：{example}）。\n"
        "- 后续轮次：若已有结果已能清晰覆盖主要业务且可与年报分部对账，将 stop 设为 true；"
        "若仍缺关键业务拆分或历史缺口影响判断，请针对材料中出现的具体业务名称写下一句检索。"
    )


def _caliber_instructions(ctx: RunContext[SplitAgentDeps]) -> str:
    deps = ctx.deps
    official, rows, _example = _official_lines(deps)
    gaps = json.dumps(deps.parent_history_gaps, ensure_ascii=False)
    return (
        f"你负责确定 {deps.label} 的主营收入拆分候选名单，供下一步历史回填验证。\n"
        f"已知官方年报分部：{official}（近期明细：{rows or '无'}；往年改名不是并列分部；缺同口径年份：{gaps}）。\n"
        "选口原则：\n"
        "1. 跨期可比、互不重叠、能解释核心经营驱动，且能加总对账至公司营业收入。\n"
        "2. 若研报有更细且具备历史数据支撑的拆法，选 caliber=\"drilled\"，每条子项须挂回对应的年报父口径（parent）；"
        "若无可靠更细口径，选 caliber=\"official\" 停在年报分部。\n"
        "3. 仅在早期年份出现、近期已合并的旧分部不单独拆出；合并多家近似表述时，在 source_terms 保留原文词组以便回指。\n"
        "4. 不要为凑数量而硬拆；总营收与父口径间的微小差额归入「其他」。"
    )


caliber_search_agent = Agent(
    output_type=SearchTurn,
    deps_type=SplitAgentDeps,
    retries=0,
    instructions=_caliber_search_instructions,
)

caliber_draft_agent = Agent(
    output_type=SplitPlan,
    deps_type=SplitAgentDeps,
    retries=0,
    instructions=_caliber_instructions,
)


def _invented_names(deps: SplitAgentDeps, rows: list[SegmentPick]) -> list[str]:
    official = list(deps.official_names)
    hist_official = {
        str(row.get("name") or "").strip()
        for row in deps.official_rows
        if str(row.get("name") or "").strip() and not row.get("is_total")
    }
    return [
        item.name
        for item in rows
        if item.name
        and not is_residual_name(item.name, official_parents=official)
        and item.name not in official
        and item.name not in hist_official
        and not _name_in_hits(item.name, deps.hits, source_terms=item.source_terms)
    ]


def _caliber_errors(deps: SplitAgentDeps, output: SplitPlan) -> list[str]:
    if not deps.stage_queries and not any(item.get("intent") == "caliber" for item in deps.queries):
        return ["还没有检索"]
    errors: list[str] = []
    invented = _invented_names(deps, output.segments)
    if invented:
        errors.append("这些名称无法回指切片或官方表：" + "、".join(invented))
    try:
        require_split_plan(output.model_dump(), hits=deps.hits, official_rows=deps.official_rows)
    except SchemaError as exc:
        errors.extend(exc.errors)
    return errors


def _name_in_hits(
    name: str,
    hits: list[dict[str, Any]],
    *,
    source_terms: list[str] | None = None,
) -> bool:
    candidates = [name.strip(), *(str(t).strip() for t in (source_terms or []) if str(t).strip())]
    candidates = [c for c in candidates if c]
    if not candidates:
        return False
    for hit in hits:
        blob = f"{hit.get('title') or ''} {hit.get('snippet') or ''}"
        specs = hit.get("specs") or []
        if any(needle in blob or needle in specs for needle in candidates):
            return True
    return False


def _dedupe_hits(hits: list[dict[str, Any]]) -> list[dict[str, Any]]:
    seen: set[Any] = set()
    out: list[dict[str, Any]] = []
    for hit in hits:
        key = hit.get("chunk_id") or hit.get("doc_id") or (
            hit.get("title"),
            hit.get("date"),
            str(hit.get("snippet") or "")[:80],
        )
        if key in seen:
            continue
        seen.add(key)
        out.append(hit)
    return out


def _rank_hits(hits: list[dict[str, Any]], names: list[str] | None = None) -> list[dict[str, Any]]:
    names = names or []

    def key(hit: dict[str, Any]) -> tuple[int, ...]:
        text = f"{hit.get('title') or ''} {hit.get('snippet') or ''}"
        named = 1 if any(name and name in text for name in names) else 0
        income = 1 if _LINE_INCOME.search(text) or _SPEC_SPLIT.search(text) else 0
        section = 1 if any(token in text for token in ("分业务", "分产品", "分部", "業務分部", "业务线", "按传输速率")) else 0
        disclosure = 1 if any(token in text for token in _DISCLOSURE) else 0
        pnl = 1 if sum(token in text for token in ("销售费用", "管理费用", "研发费用")) >= 2 else 0
        announce = 1 if hit.get("content_type") == "announcement" or str(hit.get("doc_type") or "").upper() == "ANNOUNCEMENT_REPORT" else 0
        table = 1 if hit.get("has_table") or "<table" in str(hit.get("snippet") or "").lower() else 0
        return (announce, table, named, income, section, -disclosure, -pnl)

    return sorted(hits, key=key, reverse=True)


_LINE_INCOME = re.compile(r".{0,20}(?:业务|设备|产品|器件|板块).{0,12}(?:营业收入|营收|收入)")
_SPEC_SPLIT = re.compile(r".{0,8}(?:\d+(?:\.\d+)?(?:G|T)).{0,20}(?:收入|营收|出货|单价|ASP)", re.I)


def _peek_text(text: str, width: int = 1200) -> str:
    cleaned = re.sub(r"<[^>]+>", " ", str(text or ""))
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    for token in ("分业务", "分产品", "业务分部", "業務分部", "分部资料"):
        at = cleaned.find(token)
        if at >= 0:
            return cleaned[max(0, at - 48) : at - 48 + width]
    match = _LINE_INCOME.search(cleaned)
    if match:
        start = max(0, match.start() - 48)
        return cleaned[start : start + width]
    for token in _PEEK_HINTS:
        at = cleaned.find(token)
        if at >= 0:
            start = max(0, at - 64)
            return cleaned[start : start + width]
    return cleaned[:width]


def _compact_hits(
    hits: list[dict[str, Any]],
    limit: int = 8,
    names: list[str] | None = None,
) -> list[dict[str, Any]]:
    compact: list[dict[str, Any]] = []
    for hit in _rank_hits(_dedupe_hits(hits), names)[:limit]:
        text = _peek_text(str(hit.get("snippet") or ""))
        compact.append(
            {
                "title": hit.get("title"),
                "institution": hit.get("institution"),
                "date": hit.get("date"),
                "has_table": hit.get("has_table"),
                "specs": hit.get("specs") or [],
                "traces": hit_traces(str(hit.get("snippet") or "")),
                "peek": text,
            }
        )
    return compact


def run_revenue_split(deps: SplitAgentDeps, *, model=None) -> SplitPlan:
    """检索并给出候选名单，实际历史覆盖由回填验证。"""
    from valuation.shared.env import build_chat_model

    chat = model or build_chat_model()
    _log(deps, "[loop] 确认券商口径")
    deps.stage = "caliber"
    while deps.searches_left > 0:
        turn = _run_search_turn(deps, chat)
        if turn.stop:
            _log(deps, f"[loop] 停搜：{turn.why or '口径已够'}")
            break
        execute_search(deps, turn.query, turn.allow_image)
    if not any(item.get("intent") == "caliber" for item in deps.queries):
        raise RuntimeError("拆分 loop 没有检索")
    deps.draft = compile_caliber(deps, model=chat)
    _log(deps, "[loop] 拆分计划：" + "、".join(item.name for item in deps.draft.segments))
    return compile_split_plan(deps)


def compile_caliber(deps: SplitAgentDeps, *, model=None) -> SplitPlan:
    from valuation.shared.env import build_chat_model

    if not any(item.get("intent") == "caliber" for item in deps.queries):
        raise RuntimeError("compile_caliber 需要已有检索")
    chat = model or build_chat_model()
    hint = ""
    last_errors: list[str] = []
    for attempt in range(1, 4):
        user_msg = _caliber_user(deps, hint)
        _log(deps, f"[loop] 写口径 第{attempt}次新会话")
        result = caliber_draft_agent.run_sync(user_msg, deps=deps, model=chat)
        _log_messages(deps, result.all_messages())
        draft = result.output.model_copy(update={"official_parents": list(deps.official_names)})
        last_errors = _caliber_errors(deps, draft)
        if not last_errors:
            return draft
        _log(deps, "[loop] 口径不合法：" + "；".join(last_errors))
        prev_json = json.dumps(draft.model_dump(), ensure_ascii=False)
        hint = f"上次草稿：{prev_json}\n口径不合法：{'；'.join(last_errors)}"
    raise SchemaError(last_errors or ["写口径失败"])


def compile_split_plan(deps: SplitAgentDeps) -> SplitPlan:
    """已确认的口径直接成为计划，只做结构及来源校验，不再调用模型。"""
    if deps.draft is None:
        raise RuntimeError("compile_split_plan 需要已确认口径")
    canonical = require_split_plan(
        deps.draft.model_dump(), hits=deps.hits, official_rows=deps.official_rows
    )
    return SplitPlan.model_validate(canonical)


def _run_search_turn(deps: SplitAgentDeps, model) -> SearchTurn:
    def validate(turn):
        if turn.stop and not deps.stage_queries:
            raise SchemaError(["还没有检索，不能停"])
        if not turn.stop and (errors := query_errors(turn.query, deps)):
            raise SchemaError(errors)

    step = StructuredStep(SearchTurn, "segment_split", "search_turn", deps, model, validate, _log_messages)
    hint = ""
    last_errors: list[str] = []
    for attempt in range(1, 4):
        user_msg = _search_turn_user(deps, hint)
        _log(deps, f"[loop] 写问句  {deps.stage} 第{len(deps.stage_queries) + 1}拍 尝试{attempt}")
        turn = step.run(caliber_search_agent, user_msg + "\n仅返回 SearchTurn：停搜时 stop=true、query 为空；继续时 stop=false、query 为一句问句。理由只填 why。")
        if turn.stop:
            if deps.stage_queries:
                return turn
            last_errors = ["还没有检索，不能停"]
            hint = last_errors[0] + "。先写一条问句。"
            continue
        last_errors = query_errors(turn.query, deps)
        if last_errors:
            hint = "问句不合规：" + "；".join(last_errors)
            _log(deps, "[loop] " + hint)
            continue
        return turn
    return step.repair_business(last_errors, turn)


def _search_turn_user(deps: SplitAgentDeps, hint: str) -> str:
    asked = "；".join(item.get("query") or "" for item in deps.stage_queries) or "还没有检索"
    hits = json.dumps(_compact_hits(deps.hits, limit=10), ensure_ascii=False)
    text = (
        f"已问过：{asked}\n"
        f"还可检索 {deps.searches_left} 次。\n"
        f"hits={hits}\n"
    )
    text += "先写一条问券商怎么拆主营收入的中文问句。" if not deps.stage_queries else "要补搜就写下一句；够了就把 stop 设为 true。"
    if deps.parent_history_gaps:
        text += f"\n接口缺少同口径父项的年份：{json.dumps(deps.parent_history_gaps, ensure_ascii=False)}"
    if hint:
        text += "\n" + hint
    return text


def _caliber_user(deps: SplitAgentDeps, hint: str) -> str:
    hits = json.dumps(_compact_hits(deps.hits, limit=18), ensure_ascii=False)
    _official, rows, _example = _official_lines(deps)
    text = (
        "检索已完成。比较可选拆分口径，选择能解释经营变化、跨期可比、互不重复并能与合并报表对账的一套主口径。"
        "说明哪些对象需要独立预测。不要为达到固定数量而拆分。请给出待历史回填验证的名单。\n"
        f"最新年报父口径 JSON 数组（每个字符串为一个完整名称）：{json.dumps(deps.official_names, ensure_ascii=False)}\n"
        f"进门 MCP 近三年分部明细：{rows or '无'}\n"
        f"hits={hits}\n"
    )
    if hint:
        text += hint
    return text


def main(argv: list[str] | None = None) -> int:
    """单独测拆分 agent，不跑完整流水。"""
    import argparse

    from valuation.shared.env import describe
    from valuation.research.split.collect import run_split_smoke

    parser = argparse.ArgumentParser(description="单独测试收入拆分")
    parser.add_argument("--ticker", required=True)
    parser.add_argument("--name", required=True, help="公司名，如 中际旭创")
    parser.add_argument("--out-dir", default="", help="默认写到 output/smoke/<ticker>")
    args = parser.parse_args(argv)
    print(describe())
    pack = run_split_smoke(args.name, args.ticker, out_dir=Path(args.out_dir) if args.out_dir else None)
    plan = pack.get("split_plan") or {}
    print(f"caliber={plan.get('caliber')}")
    for item in plan.get("segments") or []:
        print(f"  {item.get('name')}  parent={item.get('parent')}")
    print(f"queries={len(pack.get('vector_queries') or [])}")
    for query in pack.get("vector_queries") or []:
        print(f"  {query.get('id')}[{query.get('intent')}]: {query.get('query')}")
    print(f"plan: {pack.get('plan_path')}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
