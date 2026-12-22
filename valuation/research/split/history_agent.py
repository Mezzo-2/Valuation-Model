"""由 Agent 确认最终分部和历史收入，并复核提交的数字。"""

from __future__ import annotations

import json
import re
from collections import Counter
from collections.abc import Callable
from contextlib import ExitStack
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field
from pydantic_ai import Agent, RunContext

from valuation.comein.comein import ComeinClient
from valuation.research.split.split_plan import (
    _row_amount,
    missing_parent_years,
    money,
    money_sum,
    official_row_amount,
    read_annual_parent_mapping,
)
from valuation.research.split.split_agent import SearchTurn, _compact_hits
from valuation.research.agent_tools import _log, _log_messages
from valuation.research.split.schema import EXPLAIN_KEYS, QUALITY, REVENUE_SCOPE, require_split
from valuation.research.contracts import SchemaError
from valuation.shared.env import build_chat_model
from valuation.shared.io import dump_json, load_json, logs_dir, spec_dir

SearchFn = Callable[[str, bool, str], list[dict[str, Any]]]

MAX_HIST_SEARCHES = 4
_FORECAST_HINT = re.compile(r"展望|盈利预测|利润表|损益表|我们预计")
_ESTIMATED = {"推算", "倒推"}


HISTORY_TOLERANCE = Decimal("0.0001")


class Calculation(BaseModel):
    operation: Literal["sum", "difference", "product", "quotient"]
    operands: list[str | float] = Field(
        min_length=1, description="按算式顺序填原始行 ID、公司营收 TOTAL、同年最终业务 SEG:名称，或数值常量"
    )


class HistCell(BaseModel):
    year: str = Field(description="历史年，须与 facts 的 2023A 这种键一致")
    amount: float = Field(allow_inf_nan=False, description="该年该分部营业收入，采用事实文件的币种和金额单位")
    quality: Literal["直接披露", "有据可查", "推算", "倒推", "前置零"] = Field(
        description="年报原行用直接披露，研究资料有同口径实际数字用有据可查，按现口径重估用推算或倒推"
    )
    why: str = Field(description="收入的出处，或推算所用的历史数据、分配方法和算式")
    calculation: Calculation | None = Field(default=None, description="可复算的收入算式，直接披露须引用单条年报行")


class HistSeg(BaseModel):
    name: str = Field(description="最终预测分部的完整名称")
    parent: str = Field(default="", description="展示用的年报父项，独立业务可留空")
    years: list[HistCell] = Field(description="每个历史年一格")


class SourceDocument(BaseModel):
    title: str = Field(description="检索结果中的完整文件标题")
    date: str = Field(description="检索结果中的发布日期，YYYY-MM-DD")
    institution: str = Field(default="", description="券商或发布机构")


class SubtotalCheck(BaseModel):
    year: str
    source: str = Field(description="Agent 确认同口径的原始年报行 ID")
    segments: list[str] = Field(min_length=1, description="纳入该小计的最终分部名称")


class HistFill(BaseModel):
    """Agent 提交的最终分部及逐年收入。"""

    fill_method: Literal["官方抄录", "卖方抄录", "残差倒推", "结构推算"] = Field(
        description="历史填数方法，必填，只能是这四者之一：官方抄录、卖方抄录、残差倒推、结构推算"
    )
    segments: list[HistSeg]
    split_logic: str
    other_note: str
    source_documents: list[SourceDocument] = Field(default_factory=list)
    final_rationale: str = ""
    subtotals: list[SubtotalCheck] = Field(default_factory=list, description="有明确可比依据的分部小计")


@dataclass
class HistFillDeps:
    company: str
    ticker: str
    hist_periods: list[str]
    forecast_years: list[str]
    revenue: list[float]
    plan_names: list[str]
    plan_segments: list[dict[str, Any]]
    official_names: list[str]
    official_rows: list[dict[str, Any]]
    search: SearchFn
    max_searches: int = MAX_HIST_SEARCHES
    verbose: bool = True
    stage: str = "hist"
    amount_unit: str = "亿元"
    hits: list[dict[str, Any]] = field(default_factory=list)
    prior_hits: list[dict[str, Any]] = field(default_factory=list)
    queries: list[dict[str, Any]] = field(default_factory=list)
    search_seq: int = 0
    parent_history_gaps: dict[str, list[str]] = field(default_factory=dict)
    run_dir: Path | None = None
    mapping_hints: list[dict[str, Any]] = field(default_factory=list)

    @property
    def searches_left(self) -> int:
        return max(0, self.max_searches - len(self.queries))

    @property
    def stage_queries(self) -> list[dict[str, Any]]:
        return self.queries

    @property
    def label(self) -> str:
        if self.company and self.ticker:
            return f"{self.company}（{self.ticker}）"
        return self.company or self.ticker


def _search_instructions(ctx: RunContext[HistFillDeps]) -> str:
    deps = ctx.deps
    return (
        f"你为{deps.label}补齐历史分部收入。候选分部：{deps.plan_names}。"
        f"进门 MCP 分部行：{_official_text(deps)}。还可检索 {deps.searches_left} 次。"
        "先用进门 MCP 已返回的同年同口径分部行和已有材料。"
        "只通过进门 MCP 补查仍缺的年份、子项或可比口径。材料足够回填时即停搜。"
        "分部间收入抵消会改变各分部金额，统一使用接口的收入口径。"
    )


def _fill_instructions(ctx: RunContext[HistFillDeps]) -> str:
    deps = ctx.deps
    return (
        f"你负责{deps.label}最终分部及各历史年营业收入（{deps.amount_unit}）。"
        "拆分名单是候选。结合历史证据决定最终分部，可以保留、改名、归并或细分。"
        "提交参与预测且互不重复的业务行，并为每行填写展示用 parent（独立行可留空）。"
        "父项作为子项的小计时，父项不再单独作为业务行。公司收入与已列业务有差额时，由你决定归属并填写。"
        "逐年填 amount、quality、why，说明来源、统计范围、分类判断和估算方法。"
        "历史依据来自进门 MCP。若有同年同业务范围的分部原始行，沿用接口收入口径和金额。"
        "接口给出抵消分部间收入后的对外收入时，沿用这组分部值。对外收入与含分部间收入的集团合计可能相同，逐年对账时保持各分部口径一致。"
        "缺少同口径原始行时，用进门 MCP 材料补足。已有同口径的重列数可补缺失年度。"
        "直接披露用 calculation 的 sum 引用一条同年原始行，改名沿用同一行时在 why 说明。"
        "归并、差额、占比或量价推算用 calculation 提交可复算的算式。"
        "operands 可用原始行 ID、当年公司收入 TOTAL、同年最终分部 SEG:名称或数值常量。"
        "按运算顺序填 operands，difference 为首项减其余项，quotient 为两项相除。"
        "跨年引用时用算式及 why 说明调整。来源币种不同须说明转换。"
        "明确可比的父项小计可在 subtotals 里引用源行，并列出承接它的业务。"
        "口径调整后同步更新涉及的业务及其他，逐年与公司营业收入对账。"
        "剩余缺口可结合旧口径金额、历史份额、已知子项或量价推算。"
        "split_logic 说明最终分部和历史口径调整，other_note 说明其他的来源或构成。"
        "source_documents 只列实际采用的进门 MCP 检索资料，标题和日期与检索结果一致。"
    )


search_agent = Agent(
    output_type=SearchTurn,
    deps_type=HistFillDeps,
    retries=2,
    instructions=_search_instructions,
)

fill_agent = Agent(
    output_type=HistFill,
    deps_type=HistFillDeps,
    retries=2,
    instructions=_fill_instructions,
)


def run_live_hist_fill(run_dir: Path) -> dict:
    from valuation.research.agent_tools import _mcp_search_with_announcements

    root = spec_dir(run_dir)
    from valuation.financial_data.research_view import attach_research_view
    facts = attach_research_view(load_json(root / "facts.json"))
    plan_path = root / "split_plan.json"
    if not plan_path.is_file():
        raise SystemExit("缺少 split_plan.json。先跑 segment_split 并确认口径。")
    plan = load_json(plan_path)
    segs = plan.get("segments") or []
    official = _load_official(run_dir, facts)
    split_pack_path = logs_dir(run_dir) / "evidence" / "split_pack.json"
    split_pack = load_json(split_pack_path) if split_pack_path.is_file() else {}
    hist = list(facts["hist_periods"])
    parents = list(plan["official_parents"])
    rows = list(official.get("rows") or [])
    mapping_hints = list(plan.get("annual_parent_mapping") or [])
    mapping_path = root / "annual_parent_mapping.json"
    if mapping_path.is_file():
        mapping_hints = read_annual_parent_mapping(mapping_path, str(facts.get("ticker") or ""))
    history_gaps = missing_parent_years(rows, hist, parents)
    log_root = logs_dir(run_dir) / "mcp"
    calls: list[dict[str, Any]] = []
    with ExitStack() as stack:
        search = None

        def search_history(query: str, allow_image: bool, query_id: str):
            nonlocal search
            if search is None:
                mcp = stack.enter_context(ComeinClient())
                search = _mcp_search_with_announcements(
                    mcp, calls, log_root,
                    str(facts.get("ticker") or plan.get("ticker") or ""),
                    str(facts.get("as_of") or ""),
                )
            return search(query, allow_image, query_id)

        deps = HistFillDeps(
            company=str(facts.get("company") or plan.get("company") or ""),
            amount_unit=facts.get("unit") or "亿元",
            ticker=str(facts.get("ticker") or plan.get("ticker") or ""),
            hist_periods=hist,
            forecast_years=[str(item)[:4] for item in facts.get("forecast_periods") or []],
            revenue=[float(item) for item in facts["income"][REVENUE_SCOPE]],
            plan_names=[item["name"] for item in segs],
            plan_segments=segs,
            official_names=parents,
            official_rows=rows,
            parent_history_gaps=history_gaps,
            prior_hits=list(split_pack.get("vector_hits") or []),
            mapping_hints=mapping_hints,
            run_dir=run_dir,
            search=search_history,
        )
        try:
            draft = run_hist_fill(deps)
        finally:
            dump_json(logs_dir(run_dir) / "search_log_hist.json", calls)

    hits = [*deps.prior_hits, *deps.hits]
    dump_json(log_root / "hist_fill_raw.json", draft.model_dump())
    dump_json(logs_dir(run_dir) / "evidence" / "hist_fill_pack.json", {
        "company": deps.company,
        "ticker": deps.ticker,
        "as_of": datetime.now().isoformat(timespec="seconds"),
        "official_segments": official,
        "vector_queries": deps.queries,
        "parent_history_gaps": history_gaps,
        "hist_fill": draft.model_dump(),
        "sources_by_id": _evidence_by_id(deps),
    })
    return notes_from_draft(facts, plan, official, draft, hits=hits)



def run_hist_fill(deps: HistFillDeps, *, model=None) -> HistFill:
    chat = model or build_chat_model()
    if all(_reconciled_official_amounts(deps.official_rows, deps.plan_names, year, money(total))
           for year, total in zip(deps.hist_periods, deps.revenue, strict=True)):
        _log(deps, "[hist] 接口分部已覆盖各年且合计对账，直接回填")
        return compile_hist_fill(deps, model=chat)
    _log(deps, "[hist] 按拆分计划补搜历史分部收入")
    while deps.searches_left > 0:
        turn = _run_search_turn(deps, chat)
        if turn.stop:
            _log(deps, f"[hist] 停搜：{turn.why or '已够'}")
            break
        _execute_search(deps, turn.query, turn.allow_image)
    return compile_hist_fill(deps, model=chat)


def _reconciled_official_amounts(
    rows: list[dict], names: list[str], year: str, total: Decimal,
) -> dict[str, Decimal]:
    amounts = {name: amount for name in names if (amount := official_row_amount(rows, year, name)) is not None}
    if amounts and len(amounts) == len(names) and abs(money_sum(list(amounts.values())) - total) <= HISTORY_TOLERANCE:
        return amounts
    return {}


def compile_hist_fill(deps: HistFillDeps, *, model=None) -> HistFill:
    chat = model or build_chat_model()
    hint = ""
    last_errors: list[str] = []

    for attempt in range(1, 5):
        _log(deps, f"[hist] 写回填 第{attempt}次")
        result = fill_agent.run_sync(_fill_user(deps, hint), deps=deps, model=chat)
        _log_messages(deps, result.all_messages())
        draft = result.output
        last_errors = hist_errors(deps, draft)
        if not last_errors:
            return draft
        _log(deps, "[hist] 回填不合法：" + "；".join(last_errors))
        prev_json = json.dumps(draft.model_dump(), ensure_ascii=False)
        hint = f"上次回填草稿：{prev_json}\n回填不合法：{'；'.join(last_errors)}。请基于上次草稿直接修正上述问题。"
    raise SchemaError(last_errors)


def notes_from_draft(
    facts: dict, plan: dict, official: dict, draft: HistFill, *, hits: list[dict[str, Any]] | None = None
) -> dict:
    hist = list(facts["hist_periods"])
    last_total = float(facts["income"][REVENUE_SCOPE][-1]) if facts["income"][REVENUE_SCOPE] else 0.0
    official_parents = list(plan.get("official_parents") or [])
    sources: list[dict[str, Any]] = []
    seen_years: set[str] = set()
    for official_row in official.get("rows") or []:
        year = str(official_row.get("period") or "")[:4]
        if not year or year in seen_years:
            continue
        seen_years.add(year)
        sources.append({
            "source_id": f"S{len(sources) + 1}",
            "source_tool": "get_main_business_segments",
            "source_title": f"年报主营构成数据（{facts.get('company') or plan.get('company')} {year} 年度；接口未提供文件名）",
            "published": str(official_row.get("publish_date") or ""),
            "summary": official.get("item_classify") or "按产品",
            "segments_identified": [item.name for item in draft.segments],
        })
    available = {
        (str(hit.get("title") or "").strip(), str(hit.get("date") or "").strip()): hit
        for hit in (hits or []) if hit.get("title") and hit.get("date")
    }
    seen_docs: set[tuple[str, str]] = set()
    for doc in draft.source_documents:
        key = (doc.title.strip(), doc.date.strip())
        hit = available.get(key)
        if hit is None or key in seen_docs:
            continue
        seen_docs.add(key)
        sources.append({
            "source_id": f"S{len(sources) + 1}",
            "source_tool": "searchAnnouncementReport" if hit.get("content_type") == "announcement" else "searchComeinResource",
            "source_title": doc.title.strip(),
            "institution": str(hit.get("institution") or doc.institution).strip(),
            "published": doc.date.strip(),
            "segments_identified": [str(item.name) for item in draft.segments],
        })
    sources.append({
        "source_id": f"S{len(sources) + 1}",
        "source_tool": "historical_financials",
        "source_title": "公司年度营业收入（facts.json）",
        "published": str(facts.get("as_of") or ""),
        "segments_identified": [item.name for item in draft.segments],
    })
    if errors := _draft_structure_errors(draft, hist):
        raise SchemaError(errors)
    final_segments = [
        {
            "name": segment.name,
            "parent": segment.parent,
            "预测方法": "",
            "historical_revenue": {cell.year: cell.amount for cell in segment.years},
            "data_quality": {cell.year: cell.quality for cell in segment.years},
            "historical_basis": {cell.year: cell.why for cell in segment.years},
            "source_refs": [source["source_id"] for source in sources],
            "revenue_share_latest": next(
                cell.amount / last_total for cell in segment.years if cell.year == hist[-1]
            ) if last_total else None,
            "note": _note_tag(next(cell.quality for cell in segment.years if cell.year == hist[-1])),
        }
        for segment in draft.segments
    ]
    fill_method = draft.fill_method
    caliber = {"官方抄录": "official", "卖方抄录": "sellside"}.get(fill_method, "spec_mix")
    notes = {
        "company": plan.get("company") or facts.get("company"),
        "ticker": plan.get("ticker") or facts.get("ticker"),
        "ts": datetime.now().isoformat(timespec="seconds"),
        "historical_periods": hist,
        "revenue_unit": facts.get("unit") or "亿元",
        "revenue_scope": REVENUE_SCOPE,
        "split_caliber": caliber,
        "fill_method": fill_method,
        "official_parents": official_parents,
        "final_segments": final_segments,
        "split_explanation": {
            "拆分逻辑": draft.split_logic,
            "结构变化": "由历史收入计算",
            "其他业务说明": draft.other_note,
            "来源文件": "见来源清单",
        },
        "final_rationale": draft.final_rationale,
        "sources": sources,
    }
    for key in EXPLAIN_KEYS:
        if not str(notes["split_explanation"].get(key) or "").strip():
            notes["split_explanation"][key] = "见历史数据及来源清单。"
    if not str(notes["final_rationale"] or "").strip():
        notes["final_rationale"] = notes["split_explanation"]["拆分逻辑"]
    return require_split(notes, facts, require_method=False)


def _draft_structure_errors(draft: HistFill, periods: list[str]) -> list[str]:
    errors = []
    names = [row.name for row in draft.segments]
    if not names or any(not name.strip() or name != name.strip() for name in names):
        errors.append("最终分部名称须非空且去除首尾空格")
    if len(names) != len(set(names)):
        errors.append("最终分部名称重复")
    for row in draft.segments:
        if Counter(cell.year for cell in row.years) != Counter(periods):
            errors.append(f"{row.name} 历史年份须完整且不重复：{periods}")
        if row.parent != row.name and row.parent in names:
            errors.append(f"{row.parent} 和其子项 {row.name} 同时列作预测业务，须提交互不重复的行")
    return errors


def _report_rows(rows: list[dict]) -> dict[str, dict]:
    return {f"R{index}": row for index, row in enumerate(rows, 1)
            if not row.get("is_total") and _row_amount(row) is not None}


def _calculated_amount(calculation: Calculation, reports: dict[str, dict], total: Decimal,
                       segments: dict[str, Decimal]) -> Decimal:
    amounts = []
    for operand in calculation.operands:
        if isinstance(operand, float):
            amount = money(operand)
        elif operand == "TOTAL":
            amount = total
        elif operand.startswith("SEG:"):
            amount = segments.get(operand[4:])
        else:
            amount = _row_amount(reports[operand]) if operand in reports else None
        if amount is None or not amount.is_finite():
            raise ValueError(f"无法取到算式输入 {operand}")
        amounts.append(amount)
    if calculation.operation == "sum":
        report_refs = [operand for operand in calculation.operands if operand in reports]
        if len(report_refs) != len(set(report_refs)):
            raise ValueError("同一原始行在算式中重复加计")
        return sum(amounts, Decimal(0))
    if calculation.operation == "difference" and len(amounts) >= 2:
        return amounts[0] - sum(amounts[1:], Decimal(0))
    if calculation.operation == "product" and len(amounts) >= 2:
        result = Decimal(1)
        for amount in amounts:
            result *= amount
        return result
    if calculation.operation == "quotient" and len(amounts) == 2 and amounts[1] != 0:
        return amounts[0] / amounts[1]
    raise ValueError("算式项数或除数无效")


def hist_errors(deps: HistFillDeps, draft: HistFill) -> list[str]:
    errors = _draft_structure_errors(draft, deps.hist_periods)
    if errors:
        return errors
    reports = _report_rows(deps.official_rows)
    by_year = {year: {} for year in deps.hist_periods}
    for row in draft.segments:
        for cell in row.years:
            by_year[cell.year][row.name] = money(cell.amount)
    totals = dict(zip(deps.hist_periods, map(money, deps.revenue), strict=True))
    for row in draft.segments:
        for cell in row.years:
            label = f"{cell.year} {row.name}"
            if cell.quality == "前置零" and cell.amount != 0:
                errors.append(f"{label} 前置零的金额须为 0，提交 {cell.amount}")
            if not cell.why.strip():
                errors.append(f"{label} 缺少取数依据")
            calculation = cell.calculation
            if cell.quality == "直接披露":
                refs = calculation.operands if calculation and calculation.operation == "sum" else []
                source = reports.get(refs[0]) if len(refs) == 1 else None
                if source is None or str(source.get("period", ""))[:4] != cell.year[:4]:
                    errors.append(f"{label} 直接披露须引用一条同年年报原始行")
                    continue
            if calculation is None:
                if cell.quality in _ESTIMATED:
                    errors.append(f"{label} 缺少可复算的金额算式")
                continue
            year_segments = {name: amount for name, amount in by_year[cell.year].items() if name != row.name}
            try:
                expected = _calculated_amount(calculation, reports, totals[cell.year], year_segments)
            except (ValueError, ArithmeticError) as exc:
                errors.append(f"{label} {exc}")
                continue
            amount = money(cell.amount)
            if abs(amount - expected) > HISTORY_TOLERANCE:
                errors.append(f"{label} 提交 {amount}，算式 {expected}，差额 {amount - expected}")
    for subtotal in draft.subtotals:
        report = reports.get(subtotal.source)
        amounts = by_year.get(subtotal.year, {})
        if (report is None or str(report.get("period", ""))[:4] != subtotal.year[:4]
                or len(subtotal.segments) != len(set(subtotal.segments))
                or any(name not in amounts for name in subtotal.segments)):
            errors.append(f"{subtotal.year} 小计 {subtotal.source} 的来源或分部无效")
            continue
        expected = _row_amount(report)
        actual = money_sum([amounts[name] for name in subtotal.segments])
        if abs(actual - expected) > HISTORY_TOLERANCE:
            errors.append(f"{subtotal.year} 小计 {subtotal.source} 合计 {actual}，原值 {expected}，差额 {actual - expected}")
    for year, reported in totals.items():
        actual = money_sum(list(by_year[year].values()))
        if abs(actual - reported) > HISTORY_TOLERANCE:
            errors.append(f"{year} 分部加总 {actual} 对不上 {REVENUE_SCOPE} {reported}，差额 {actual - reported}")
        official = _reconciled_official_amounts(deps.official_rows, list(by_year[year]), year, reported)
        for name, expected in official.items():
            amount = by_year[year][name]
            if abs(amount - expected) > HISTORY_TOLERANCE:
                errors.append(f"{year} {name} 提交 {amount}，同口径进门 MCP 分部原值为 {expected}，请沿用原值")
    available = {(str(hit.get("title") or "").strip(), str(hit.get("date") or "").strip())
                 for hit in [*deps.prior_hits, *deps.hits]}
    for doc in draft.source_documents:
        if (doc.title.strip(), doc.date.strip()) not in available:
            errors.append(f"来源文件不在检索结果中: {doc.title}｜{doc.date}")
    return errors


def _load_official(run_dir: Path, facts: dict) -> dict[str, Any]:
    from valuation.research.split.collect import _fetch_official, _parse_official

    pack_path = logs_dir(run_dir) / "evidence" / "split_pack.json"
    if pack_path.is_file():
        pack = load_json(pack_path)
        official = pack.get("official_segments") or {}
        if "rows" in official:
            if not official["rows"]:
                from valuation.financial_data.research_view import statement_official
                official, _ = statement_official(facts)
            if official["rows"] and not any(row.get("publish_date") for row in official["rows"]):
                raw_path = logs_dir(run_dir) / "mcp" / "get_main_business_segments.json"
                if raw_path.is_file():
                    dated = _parse_official(load_json(raw_path), official.get("item_classify") or "按产品")
                    dates = {
                        (row["period"], row["name"]): row.get("publish_date")
                        for row in dated.get("rows") or []
                    }
                    for row in official["rows"]:
                        row["publish_date"] = dates.get((row.get("period"), row.get("name")), "")
            return official
    from valuation.research.split.collect import official_full_code

    ticker = str(facts.get("ticker") or "")
    years = [str(period)[:4] for period in facts.get("hist_periods") or []]
    resolved = official_full_code(ticker, str(facts.get("full_code") or ""))
    log_root = logs_dir(run_dir) / "mcp"
    log_root.mkdir(parents=True, exist_ok=True)
    calls: list[dict[str, Any]] = []
    with ComeinClient() as mcp:
        revenue = None
        series = (facts.get("income") or {}).get("营业收入") or []
        if series:
            revenue = series[-1]
        official, _ = _fetch_official(mcp, calls, log_root, resolved, years, revenue=revenue)
    if not official.get("rows"):
        from valuation.financial_data.research_view import statement_official
        official, _ = statement_official(facts)
    return official


def _official_text(deps: HistFillDeps) -> str:
    return json.dumps([
        {"id": ref, "year": row["period"], "name": row["name"],
         "revenue_yi": str(_row_amount(row)), "revenue_raw": row.get("revenue_raw"),
         "publish_date": row.get("publish_date")}
        for ref, row in _report_rows(deps.official_rows).items()
    ], ensure_ascii=False)


def _evidence_by_id(deps: HistFillDeps) -> dict:
    hits = _compact_hits([*deps.prior_hits, *deps.hits], limit=24, names=deps.plan_names)
    return {
        **{row["id"]: row for row in json.loads(_official_text(deps))},
        **{f"D{index}": hit for index, hit in enumerate(hits, 1)},
    }


def _run_search_turn(deps: HistFillDeps, model) -> SearchTurn:
    hint = ""
    for attempt in range(1, 4):
        _log(deps, f"[hist] 写问句  第{len(deps.queries) + 1}拍 尝试{attempt}")
        prompt = _search_user(deps, hint) + "\n停搜时填写统计依据，继续时提交一句中文检索问句。"
        result = search_agent.run_sync(prompt, deps=deps, model=model)
        _log_messages(deps, result.all_messages())
        turn = result.output
        if turn.stop:
            return turn
        errors = _query_errors(deps, turn.query)
        if not errors:
            return turn
        hint = "问句不合规：" + "；".join(errors)
        _log(deps, "[hist] " + hint)
    raise SchemaError(errors)


def _execute_search(deps: HistFillDeps, query: str, allow_image: bool = False) -> None:
    _log(deps, f"[hist] 问句：{query}")
    if deps.searches_left <= 0:
        raise RuntimeError("检索次数已用完")
    deps.search_seq += 1
    query_id = f"hist_search_{deps.search_seq}"
    hits = deps.search(query, allow_image, query_id)
    _log(deps, f"[hist] 回来 {len(hits)} 条")
    for i, hit in enumerate(_compact_hits(hits, limit=6, names=deps.plan_names), 1):
        _log(
            deps,
            f"  hit[{i}] {hit.get('date')} {hit.get('institution')} {hit.get('title')}\n"
            f"         {hit.get('peek')}",
        )
    deps.queries.append(
        {
            "id": query_id,
            "intent": "hist",
            "query": query,
            "allow_image": allow_image,
            "anchor_segments": list(deps.plan_names),
        }
    )
    deps.hits.extend(hits)


def _search_user(deps: HistFillDeps, hint: str) -> str:
    asked = "；".join(item.get("query") or "" for item in deps.queries) or "还没有检索"
    hits = json.dumps(_compact_hits([*deps.prior_hits, *deps.hits], limit=16, names=deps.plan_names), ensure_ascii=False)
    text = (
        f"候选分部：{json.dumps(deps.plan_names, ensure_ascii=False)}\n"
        f"历史年：{'、'.join(deps.hist_periods)}\n"
        f"进门 MCP 分部行：{_official_text(deps)}\n"
        f"已问过：{asked}\n"
        f"还可检索 {deps.searches_left} 次。\n"
        f"已有口径参考={json.dumps(deps.mapping_hints, ensure_ascii=False)}\n"
        f"hits={hits}\n"
        "只针对现有材料仍无法回填的分部和年份写下一句；已够就把 stop 设为 true。"
    )
    if deps.parent_history_gaps:
        text += (f"\n缺同口径父项的年度：{json.dumps(deps.parent_history_gaps, ensure_ascii=False)}。"
                 "优先找比较披露、子项实际收入或可用于分配旧口径收入的历史占比与实际量价。")
    if hint:
        text += "\n" + hint
    return text


def _fill_user(deps: HistFillDeps, hint: str) -> str:
    hits = json.dumps({ref: row for ref, row in _evidence_by_id(deps).items() if ref.startswith("D")}, ensure_ascii=False)
    source_candidates = [
        {"title": hit.get("title"), "date": hit.get("date"), "institution": hit.get("institution")}
        for hit in [*deps.prior_hits, *deps.hits]
        if hit.get("title") and hit.get("date")
    ]
    source_candidates = list({(item["title"], item["date"]): item for item in source_candidates}.values())[:30]
    totals = "；".join(
        f"{year}={amount}" for year, amount in zip(deps.hist_periods, deps.revenue)
    )
    parent_map = json.dumps(deps.plan_segments, ensure_ascii=False)
    text = (
        f"提交最终分部名单与每个历史年的分部收入（{deps.amount_unit}）。\n"
        f"候选分部名称 JSON 数组：{json.dumps(deps.plan_names, ensure_ascii=False)}\n"
        f"候选分部挂靠关系：{parent_map}\n"
        f"年报父口径名单：{json.dumps(deps.official_names, ensure_ascii=False)}\n"
        f"历史年：{'、'.join(deps.hist_periods)}\n"
        f"{REVENUE_SCOPE}对账：{totals}\n"
        f"进门 MCP 分部行：{_official_text(deps)}\n"
        f"已有口径参考={json.dumps(deps.mapping_hints, ensure_ascii=False)}\n"
        f"hits={hits}\n"
        f"可选来源文件={json.dumps(source_candidates, ensure_ascii=False)}\n"
    )
    if deps.parent_history_gaps:
        text += (f"缺同口径父项的年度：{json.dumps(deps.parent_history_gaps, ensure_ascii=False)}。"
                 "可按现口径用已有历史材料重估缺口。若从旧同名分部划出收入，"
                 "对旧项同步扣减并标推算，写明原值、扣减额和依据。\n")
    if hint:
        text += hint
    return text


def _query_errors(deps: HistFillDeps, query: str) -> list[str]:
    text = str(query or "").strip()
    errors: list[str] = []
    if not text:
        errors.append("问句不能为空")
        return errors
    if deps.company not in text and deps.ticker not in text:
        errors.append(f"问句须包含公司名或代码（{deps.label}）")
    named = any(name and name in text for name in deps.plan_names)
    topical = any(token in text for token in ("分业务", "分产品", "分部", "营收", "收入", "主营", "费用", "利润", "科目"))
    if not named and not topical:
        errors.append("问句须点出当前研究对象或相关报表项目")
    return errors


def _note_tag(quality: str) -> str:
    if quality in QUALITY:
        return f"[{quality}]"
    return "[推算]"
