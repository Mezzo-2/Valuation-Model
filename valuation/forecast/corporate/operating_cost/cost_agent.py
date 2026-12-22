"""cost_agent：公司级成本假设。历史轨迹已算好，只搜卖方、只拍预测年。"""

from __future__ import annotations

from valuation.shared.io import evidence_dir

import json
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field
from pydantic_ai import Agent, RunContext, capture_run_messages
from pydantic_ai.exceptions import UnexpectedModelBehavior

from valuation.comein.comein import ComeinClient
from valuation.forecast.corporate.operating_cost.schema import (
    AMOUNT_KEYS,
    RATIO_KEYS,
    format_hist_track,
    hist_cost_track,
    require_cost,
)
from valuation.research.segment_research.brief_agent import format_brief_for_forecast
from valuation.research.agent_tools import _mcp_typed_search
from valuation.research.contracts import SchemaError
from valuation.research.agent_tools import _log, _log_messages
from valuation.shared.env import build_chat_model
from valuation.shared.io import active_segment_artifacts, dump_json, item_dir, load_json, logs_dir, spec_dir
from valuation.research.repair import RepairRequest, capture_draft, is_output_error, output_error_details, repair_artifact

MAX_SEARCHES = 4
PEEK = 800
CONTENT_LABEL = {
    "domestic_report": "内资研报",
    "foreign_report": "外资研报",
    "minutes": "纪要",
    "comment": "点评",
}
ContentType = Literal["domestic_report", "foreign_report", "minutes", "comment"]
TypedSearchFn = Callable[[str, bool, str, str], list[dict[str, Any]]]
_COST_HINTS = ("毛利率", "费用率", "税率", "财务费用", "销售费用", "管理费用", "研发费用")


class CostDraft(BaseModel):
    gross_margin: dict[str, float] = Field(
        description='预测年合并毛利率，小数如 {"2026E": 0.08}'
    )
    sales_ratio: dict[str, float] = Field(default_factory=dict, description="适用时填写预测年销售费用率，小数")
    admin_ratio: dict[str, float] = Field(default_factory=dict, description="适用时填写预测年管理费用率，小数")
    rd_ratio: dict[str, float] = Field(default_factory=dict, description="适用时填写预测年研发费用率，小数")
    sga_ratio: dict[str, float] = Field(default_factory=dict, description="美股 SG&A 费用率，小数；与另列研发避免重复")
    associates: dict[str, float] = Field(default_factory=dict, description="仅在实际适用时填写联营公司损益，利润为正、亏损为负，采用事实文件金额单位")
    preferred_dividends: dict[str, float] = Field(default_factory=dict, description="仅在实际适用时填写优先股股息扣减，采用事实文件金额单位")
    tax_rate: dict[str, float] = Field(description="预测年税费比率，小数；A股0–1，港美按有依据的税费假设，允许税收收益")
    minority: dict[str, float] = Field(
        description="预测年少数股东损益占合并净利润比率，小数；可为负。A股-1–1，港美按实际利润归属解释"
    )
    fin_exp: dict[str, float] = Field(default_factory=dict, description="适用时填写预测财务费用，费用为正、净收益为负；金额采用事实文件单位，A股亿元")
    nonop_inc: dict[str, float] = Field(default_factory=dict, description="适用时填写预测营业外收入，金额采用事实文件单位，A股亿元")
    nonop_exp: dict[str, float] = Field(default_factory=dict, description="适用时填写预测营业外支出，金额采用事实文件单位，A股亿元")
    other_op: dict[str, float] = Field(default_factory=dict, description="其他经营净收益，可为负，金额采用事实文件单位。A股必填；港美历史已由毛利减适用费用与营业利润的差额派生时，预测年须填写")
    rationale: str = Field(description="按理由模板三段写：历史轨迹、卖方假设、我们的数")
    open_gaps: list[str] = Field(default_factory=list)
    sources: list[dict[str, str]] = Field(default_factory=list)


@dataclass
class CostDeps:
    company: str
    ticker: str
    facts: dict
    hist_track: dict
    forecast_periods: list[str]
    briefs_text: str
    search: TypedSearchFn
    max_searches: int = MAX_SEARCHES
    verbose: bool = True
    hits: list[dict[str, Any]] = field(default_factory=list)
    queries: list[dict[str, Any]] = field(default_factory=list)
    search_seq: int = 0

    @property
    def searches_left(self) -> int:
        return max(0, self.max_searches - self.search_seq)

    @property
    def label(self) -> str:
        if self.company and self.ticker:
            return f"{self.company}（{self.ticker}）"
        return self.company or self.ticker


def _rationale_template(years: list[str]) -> str:
    span = "、".join(years)
    return (
        "【历史轨迹】\n"
        "引用已算好的近年毛利率、费用率、税率、财务费用，提炼影响未来走势的关键拐点。\n"
        "【卖方假设】\n"
        f"归纳已检索机构对本公司 {span} 毛利率、费用率或税率的预测及核心依据；若未检索到具体数值則注明无直接卖方拆分。\n"
        "【我们的数】\n"
        f"逐年说明 {span} 合并毛利率、各项费用率、有效税率及主要非经营收支的取值与传导逻辑。"
        "比率写小数（如 0.08），财务费用等金额采用事实文件单位。"
    )


def _cost_instructions(ctx: RunContext[CostDeps]) -> str:
    deps = ctx.deps
    from valuation.shared.markets import is_foreign
    unit = deps.facts.get("unit") or "亿元"
    common_chain = (
        "【统一利润表计算口径】\n"
        "营业利润(EBIT) = 营业收入 × 毛利率 - 适用营业费用 + 其他经营净收益(other_op)\n"
        "税前利润 = 营业利润 - 净财务费用(fin_exp) + 营业外净收支(nonop_inc - nonop_exp) + 联营合营损益(associates)\n"
        "归母净利润 = 税前利润 × (1 - 有效税率) × (1 - 少数股东损益占比) - 优先股股息(若有)\n"
    )
    if is_foreign(deps.facts):
        return (
            f"你是 {deps.label} 的财务分析师，负责预测公司合并口径的毛利率、期间费用率、税率及非经营收支"
            f"（剩余检索 {deps.searches_left} 次，金额单位：{unit}，比率填小数）。历史原值不可改写。\n"
            + common_chain +
            "\n【港美股映射指引（严格按实际披露与适用字段填写）】\n"
            "1. 费用口径：按注入的适用字段填数（美股填 sga_ratio，港股填 sales_ratio / admin_ratio）；"
            "研发费用是否已含在 SG&A 或管理费用中，以注入的 rd_in_sga / rd_in_admin 标记为准，避免重复扣减。\n"
            "2. 不为模板填零：仅填写历史已有金额或确有预测依据的收支项（fin_exp、nonop_inc、nonop_exp、other_op、associates、preferred_dividends）；"
            "不适用的字段请留空（{}），不要为了凑齐 A 股科目而填 0。\n"
            "3. 历史差额衔接（重要）：\n"
            "   - 若历史期「营业利润」与「毛利 - 适用费用」存在差额（系统已派生或提示 other_op），预测期须填写 other_op 延续合理水平（可为负）；\n"
            "   - 若历史期「税前利润」与「营业利润」存在差额，预测期须至少提供一项有依据的税前收支（如 fin_exp、associates 或营业外收支）以衔接税前利润。\n"
            "4. 盈利口径与股本：美股营业利润采用 SOPR、基本 EPS 采用扣非口径（SBCOC）；港股采用列报口径（basic）。"
            "EPS 默认按财务快照普通股股本计算，不另填预测股数；仅确有优先股时填 preferred_dividends。\n"
            "\n【研究与撰写要求】\n"
            "1. 调用 search_research 检索卖方对毛利率、费用率、税率与利润衔接项的预测；材料足够即停，搜不到时结合历史轨迹合理外推，缺口记入 open_gaps（不改为净利率或独立 EPS 预测）。\n"
            "2. rationale 按以下三段撰写，写清实际收支与税费的来源、符号和单位：\n"
            f"{_rationale_template(deps.forecast_periods)}"
        )
    return (
        f"你是 {deps.label} 的财务分析师，负责预测公司合并口径的毛利率、期间费用率、有效税率及财务费用"
        f"（剩余检索 {deps.searches_left} 次，金额单位：{unit}，比率填小数）。\n"
        + common_chain +
        "【研究与撰写要求】\n"
        "1. 历史轨迹按注入数引用；调用 search_research 检索卖方对合并毛利率、三费率、有效税率及财务费用的假设，材料够了即停，搜不到则结合历史轨迹与业务结构合理外推，缺口记入 open_gaps。\n"
        "2. 只写预测年与公司合并口径；卖方假设作对照，我们的数须从经营轨迹与成本机制推导。\n"
        f"{_rationale_template(deps.forecast_periods)}"
    )


cost_agent = Agent(
    output_type=CostDraft,
    deps_type=CostDeps,
    retries={"tools": 0, "output": 1},
    instructions=_cost_instructions,
)


@cost_agent.tool(retries=2)
def search_research(
    ctx: RunContext[CostDeps],
    query: str,
    content_type: ContentType,
    allow_image: bool = False,
) -> str:
    """检索一类资料。问句尽量含公司名和毛利率/费用率/税率。

    Args:
        query: 包含公司名和研究主题的检索词。
        content_type: 必填资料类型：domestic_report 内资研报、foreign_report 外资研报、minutes 纪要、comment 点评。
        allow_image: 是否允许检索图片。
    """
    deps = ctx.deps
    if deps.searches_left <= 0:
        return "检索次数已用完，根据已有材料写假设。"
    deps.search_seq += 1
    query_id = f"cost_{deps.search_seq}"
    _log(deps, f"[cost] {CONTENT_LABEL[content_type]} {query}")
    hits = deps.search(query, allow_image, query_id, content_type)
    for hit in hits:
        hit["content_type"] = content_type
    deps.queries.append(
        {
            "id": query_id,
            "content_type": content_type,
            "query": query,
            "allow_image": allow_image,
            "hits": len(hits),
        }
    )
    deps.hits.extend(hits)
    view = _cost_hits_view(hits, deps.company)
    _log(deps, f"[cost] 回来 {len(hits)} 条，给模型 {len(view)} 条")
    for i, hit in enumerate(view[:5], 1):
        _log(
            deps,
            f"  hit[{i}] {hit.get('date')} {hit.get('institution')} {hit.get('title')}\n"
            f"         {hit.get('peek')}",
        )
    return json.dumps(view, ensure_ascii=False)


def run_live_cost(run_dir: Path) -> dict:
    facts = load_json(spec_dir(run_dir) / "facts.json")
    from valuation.shared.markets import is_foreign, number
    if is_foreign(facts):
        ratio = facts.get("market", {}).get("每交易单位普通股数")
        shares = facts.get("market", {}).get("当前总股本_百万股")
        if not facts.get("currency") or not number(ratio) or ratio <= 0 or not number(shares) or shares <= 0:
            raise SystemExit("财报币种、当前股数或普通股/ADS比例尚未确认，不能让模型猜测基本股数。先补齐 facts.json 中的对应来源数据。")
    hist_track = hist_cost_track(facts)
    log_root = evidence_dir(run_dir) / "mcp"
    log_root.mkdir(parents=True, exist_ok=True)
    calls: list[dict[str, Any]] = []
    chat = build_chat_model()
    with ComeinClient() as mcp:
        deps = CostDeps(
            company=str(facts.get("company") or ""),
            ticker=str(facts.get("ticker") or ""),
            facts=facts,
            hist_track=hist_track,
            forecast_periods=[str(year) for year in (facts.get("forecast_periods") or [])],
            briefs_text=_load_cost_context(run_dir),
            search=_mcp_typed_search(mcp, calls, log_root, start=_start_from_hist(facts)),
        )
        try:
            draft = compile_cost(deps, model=chat, run_dir=run_dir)
        finally:
            dump_json(log_root / "cost_hits.json", {"queries": deps.queries, "hits": deps.hits})
            dump_json(logs_dir(run_dir) / "search_log_cost.json", calls or deps.queries)
    dump_json(log_root / "cost_raw.json", draft.model_dump())
    payload = draft.model_dump()
    payload["ts"] = datetime.now().isoformat(timespec="seconds")
    try:
        card = require_cost(payload, facts)
    except SchemaError as exc:
        raise SystemExit("成本假设未通过规范表:\n  " + "\n  ".join(exc.errors)) from exc
    dump_json(item_dir(run_dir, "cost") / "forecast.json", card)
    return card


def compile_cost(deps: CostDeps, *, model=None, run_dir: Path | None = None) -> CostDraft:
    chat = model or build_chat_model()
    hint = ""
    last_errors: list[str] = []
    previous = None
    responses = []
    for attempt in range(1, 4):
        _log(deps, f"[cost] 写假设 第{attempt}次")
        with capture_run_messages() as messages:
            try:
                result = cost_agent.run_sync(_cost_user(deps, hint), deps=deps, model=chat)
            except UnexpectedModelBehavior as exc:
                if run_dir is None or not is_output_error(exc):
                    raise
                captured, responses = capture_draft(messages)
                if captured is not None:
                    previous = captured
                last_errors = output_error_details(exc)
                break
        _log_messages(deps, result.all_messages())
        draft = result.output
        last_errors = _cost_try_errors(deps, draft)
        if not last_errors:
            return draft
        _log(deps, "[cost] 不合法：" + "；".join(last_errors))
        previous = draft.model_dump()
        prev_json = json.dumps(previous, ensure_ascii=False)
        hint = f"上次草稿：{prev_json}\n不合法：{'；'.join(last_errors)}。请基于已有材料修正上述问题。"
    if run_dir is not None:
        if not responses and previous is not None:
            _, responses = capture_draft(result.all_messages())
        return _repair_cost(run_dir, deps, chat, last_errors, previous, responses)
    raise SchemaError(last_errors or ["写成本假设失败"])


def _repair_cost(run_dir: Path, deps: CostDeps, model, errors: list[str], draft: dict | None, responses: list[dict]) -> CostDraft:
    evidence = {f"cost_hit:{i}": hit for i, hit in enumerate(_cost_hits_view(deps.hits, deps.company, limit=15), 1)}
    tax_track = deps.hist_track.get("tax_rate") or {}
    if tax_track:
        evidence["historical_tax_rate"] = {"tax_rate": tax_track}
    request = RepairRequest(
        run_dir, "operating_cost", "cost_assumptions", deps.ticker, deps.company,
        inputs={"facts": deps.facts, "stage_input": _cost_user(deps, "", include_hits=False)},
        rules=("按原成本任务和 CostDraft 结构提交完整预测。补充税率须引用相关材料，"
               "在理由中列明依据年份和预测推导。无税费依据时返回 unable。"
               + json.dumps(CostDraft.model_json_schema(), ensure_ascii=False)),
        evidence=evidence,
    )

    def validate(candidate, decision):
        result = CostDraft.model_validate(candidate)
        before = (draft or {}).get("tax_rate")
        before = before if isinstance(before, dict) else {}
        if any(before.get(year) != value for year, value in result.tax_rate.items()):
            refs = [evidence[ref] for ref in decision.evidence_refs]
            if not any("tax_rate" in doc or re.search(r"税率|税费|所得税|tax rate", str(doc), re.I) for doc in refs):
                raise SchemaError(["补充或调整 tax_rate 须引用实际税费轨迹或研究片段"])
            if not re.search(r"(?<!\d)20\d{2}(?!\d)", result.rationale):
                raise SchemaError(["税率理由须标注依据年份和预测推导"])
        available_titles = {hit.get("title") for hit in evidence.values()}
        old_sources = (draft or {}).get("sources")
        for item in result.sources:
            if isinstance(old_sources, list) and item in old_sources:
                continue
            title = item.get("source_title") or item.get("title")
            if not title or (title not in available_titles and title not in deps.briefs_text):
                raise SchemaError([f"成本候选新增来源无法回查：{title}"])
        require_cost(result.model_dump(), deps.facts)
        return result

    return repair_artifact(request, model=model, errors=errors, draft=draft, original_responses=responses, validate=validate)


def _cost_try_errors(deps: CostDeps, draft: CostDraft) -> list[str]:
    try:
        require_cost(draft.model_dump(), deps.facts)
    except SchemaError as exc:
        return list(exc.errors)
    return []


def _cost_user(deps: CostDeps, hint: str, *, include_hits: bool = True) -> str:
    from valuation.shared.markets import is_foreign
    from valuation.forecast.corporate.markets import forecast_keys
    hits_block = ""
    if include_hits and deps.hits:
        hits_json = json.dumps(_cost_hits_view(deps.hits, deps.company, limit=15), ensure_ascii=False)
        hits_block = f"【已检索卖方材料】\n{hits_json}\n"
    if is_foreign(deps.facts):
        ratios, amounts = forecast_keys(deps.facts)
        return (f"预测年：{deps.forecast_periods}\n适用比率字段：{ratios}\n"
                f"历史已有金额字段：{amounts}，金额为{deps.facts.get('unit')}。\n"
                "比率和实际适用的收支覆盖所有预测年。其他有明确来源的金额项目可按真实含义选填"
                "fin_exp、nonop_inc、nonop_exp、other_op、associates、preferred_dividends；非适用留空。\n"
                f"历史轨迹：{json.dumps(deps.hist_track, ensure_ascii=False)}\n"
                f"市场与股本信息：{json.dumps(deps.facts.get('market'), ensure_ascii=False)}\n"
                f"研发是否含在管理费用中：{deps.facts.get('rd_in_admin', False)}；是否含在SG&A中：{deps.facts.get('rd_in_sga', False)}\n"
                f"研究材料：{deps.briefs_text}\n"
                f"{hits_block}{hint}")
    years = "、".join(deps.forecast_periods)
    ratio = "、".join(RATIO_KEYS)
    amount = "、".join(AMOUNT_KEYS)
    text = (
        "rationale 按下面模板写。\n"
        f"{_rationale_template(deps.forecast_periods)}\n"
        f"预测年：{years}\n"
        f"比率字段（小数）：{ratio}\n"
        f"金额字段（亿元）：{amount}\n"
        "每个字段外层写预测年。\n"
        "【已算好的历史轨迹】\n"
        f"{format_hist_track(deps.hist_track)}\n"
    )
    if deps.briefs_text:
        text += "【分部收入与研究笔记】作产品结构背景，合并毛利率可写组合或单位盈利：\n"
        text += deps.briefs_text + "\n"
    if hits_block:
        text += hits_block
    if hint:
        text += hint
    return text


def _load_cost_context(run_dir: Path) -> str:
    return "\n\n".join(item for item in (_load_segment_revenue(run_dir), _load_briefs(run_dir)) if item)


def _load_segment_revenue(run_dir: Path) -> str:
    root = spec_dir(run_dir)
    lines: list[str] = []
    for path in active_segment_artifacts(root, "forecast_notes"):
        if not path.is_file():
            continue
        card = load_json(path)
        name = str(card.get("segment") or path.stem.replace("forecast_notes_", ""))
        hist = (card.get("historical_data") or {}).get("分部收入") or {}
        fcst = card.get("final_forecast") or {}
        lines.append(f"{name} 锁定历史收入 {hist}；预测驱动 {fcst}")
    if not lines:
        return ""
    return "【已落盘分部收入】作合并毛利率的产品结构背景：\n" + "\n".join(lines)


def _load_briefs(run_dir: Path) -> str:
    root = spec_dir(run_dir)
    blocks: list[str] = []
    for path in active_segment_artifacts(root, "research_brief"):
        if not path.is_file():
            continue
        brief = load_json(path)
        name = str(brief.get("segment") or path.stem.replace("research_brief_", ""))
        blocks.append(f"—— {name} ——\n{format_brief_for_forecast(brief)}")
    return "\n\n".join(blocks)


def _cost_hits_view(hits: list[dict[str, Any]], company: str, limit: int = 12) -> list[dict[str, Any]]:
    def score(hit: dict[str, Any]) -> tuple:
        text = f"{hit.get('title') or ''} {hit.get('snippet') or ''}"
        named = 1 if company and company in text else 0
        costed = 1 if any(word in text for word in _COST_HINTS) else 0
        has_num = 1 if re.search(r"\d", text) else 0
        inst = 1 if hit.get("institution") else 0
        return (costed, named, has_num, inst, str(hit.get("date") or ""))

    ranked = sorted(hits, key=score, reverse=True)
    view: list[dict[str, Any]] = []
    for hit in ranked[:limit]:
        view.append(
            {
                "title": hit.get("title"),
                "institution": hit.get("institution"),
                "date": hit.get("date"),
                "content_type": hit.get("content_type"),
                "peek": _peek_cost(str(hit.get("snippet") or ""), company),
            }
        )
    return view


def _peek_cost(text: str, company: str) -> str:
    cleaned = re.sub(r"<[^>]+>", " ", str(text or ""))
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    anchors = [company, *_COST_HINTS]
    for name in anchors:
        if name and name in cleaned:
            at = cleaned.find(name)
            start = max(0, at - 80)
            return cleaned[start : start + PEEK]
    return cleaned[:PEEK]


def _start_from_hist(facts: dict) -> str:
    for period in facts.get("hist_periods") or []:
        year = str(period)[:4]
        if year.isdigit():
            return f"{int(year) - 1}-01-01"
    return f"{datetime.now().year - 3}-01-01"
