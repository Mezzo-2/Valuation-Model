"""研究分析师：生成并校验底稿，再提取 Excel 摘要。没有搜索工具。"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path
from statistics import median
from typing import Any

from pydantic import BaseModel, Field
from pydantic_ai import Agent, RunContext

from valuation.research.dossier_schema import (
    DISCLAIMER,
    require_summary_notes,
    validate_dossier,
)
from valuation.research.agent_tools import _log, _log_messages
from valuation.shared.env import build_chat_model
from valuation.report.sources import REFERENCE, display_line, document_name, readable, source_names, source_title
from valuation.shared.houses import strip_inline_cites
from valuation.shared.io import artifacts_dir, dossier_path, dump_json, load_json, logs_dir, runtime_dir, spec_dir
from valuation.research.repair import StructuredStep, fingerprint
from valuation.research.contracts import SchemaError

REWRITE = (
    ("model_pe_reason", "模型给定PE的依据"),
    ("model_pe", "模型给定PE"),
    ("【事件发酵】", "行业与订单"),
    ("【卖方假设】", "卖方怎么看"),
    ("【我们的数】", "本模型怎么取"),
    ("final_rationale", "分部说明"),
    ("pe_adjust", "目标PE调整系数"),
    ("open_gaps", "未披露"),
)


class CoverPoint(BaseModel):
    title: str = Field(description="短标题，机制或结构，不超过12字")
    text: str = Field(description="一句带锁定数字的完整论据，不超过65字（严禁超过76字），必须能在对应底稿章节找到")


class SummaryDraft(BaseModel):
    thesis: list[CoverPoint] = Field(description="Excel 投资逻辑，取自底稿的投资逻辑或估值与评级")
    outlook: list[CoverPoint] = Field(description="Excel 未来展望，取自底稿的业务展望或盈利预测")
    risks: list[CoverPoint] = Field(description="Excel 主要风险，取自底稿的主要风险")


@dataclass
class AnalystDeps:
    company: str
    ticker: str
    snapshot: dict
    spec: dict
    pack_text: str
    run_dir: Path | None = None
    verbose: bool = True

    @property
    def label(self) -> str:
        if self.company and self.ticker:
            return f"{self.company}（{self.ticker}）"
        return self.company or self.ticker


def _dossier_instructions(ctx: RunContext[AnalystDeps]) -> str:
    return _body_instructions(ctx.deps)


def _uses_pb_prompt(snapshot: dict) -> bool:
    display = snapshot.get("display") or {}
    return (
        snapshot.get("business_type") == "financial"
        or snapshot.get("method") == "pb"
        or (snapshot.get("valuation") or {}).get("method") == "pb"
        or "eps_y1" not in display
    )


def _pb_body_instructions(deps: AnalystDeps) -> str:
    snapshot = deps.snapshot
    display = snapshot.get("display") or {}
    valuation = snapshot.get("valuation") or {}
    rating = display.get("rating") or valuation.get("rating") or ""
    price = display.get("target_price")
    if price is None:
        price = valuation.get("target_price")
    bvps = display.get("bvps") or display.get("target_bvps") or valuation.get("target_bvps")
    target_pb = display.get("target_pb") or valuation.get("target_pb")
    locked = (f"评级为{rating}，目标价{price}，目标P/B {target_pb}，目标财年普通股BVPS {bvps}。"
              if price is not None else "没有完整目标价，禁止推造评级和目标价，写清缺失条件与可判断的业务结论。")
    return f"""你是负责 {deps.label} 的证券研究分析师。请基于已锁定的模型数据与研究材料，撰写一篇可独立阅读的中文深度研究报告（直接输出 Markdown）。
核心结论已锁定：{locked}（金额单位、币种与期间以材料为准；价格与每股指标保留两位小数，倍数计算用未舍入值）。

【写作原则】
1. 预期差优先、观点先行：先提炼“市场在定价什么 vs 我们的核心判断与预期差”，再展开业务事实、传导机制与反证。模型局限与数据缺口统一收口到「二、研究口径」与「八、主要风险」，避免全篇反复辩解。
2. 证据扎实、去代码味：关键事实旁注明报告/公告名称与日期（正文至少明确引用一份材料中的《报告全名》，研报注明机构）；严格区分已披露事实、分析假设与市场定价，不出现内部编号或复述建模流程。

【八章结构（严格按二级标题写作；第三、四章各至少两个主题三级标题，每章保持充实深入）】
## 一、投资要点
给出锁定评级与目标价（若有），用公司最核心的经营矛盾与预期差解释结论。
## 二、研究口径与最新经营验证
写明资料截止日 {snapshot.get("as_of")}，用最新季报/中报检验全年假设及隐含剩余期间要求；若累计费用已高于全年预测或隐含净转回，量化差额并区分隐含要求与已确认事实。
## 三、投资逻辑
拆解核心盈利驱动与市场预期差，检验盈利趋势与估值方向是否一致。
## 四、业务展望
按主要业务线说明量价/规模/费率与信用成本的变化依据，标明外推假设。
## 五、盈利预测
正文逐一覆盖 {"、".join(snapshot.get("forecast_periods") or [])}（不按年份作标题），对比机构中位数并量化偏离来自收入还是扣减，区分归母与普通股利润。
## 六、估值与评级
展示可比同业当期与前瞻 P/B 分布及现价隐含倍数（现价/目标年 BVPS），结合 ROE、资产质量与分红/回购论证模型目标 P/B 的合理性（沿用锁定倍数）。
## 七、反证与跟踪
### 替代解释
充分说明哪些相反证据将推翻主判断，以及对收入、盈利或目标价的影响路径。
### 跟踪指标
明确下期财报重点核对的指标及触发评级/假设调整的条件。
## 八、主要风险
按具体风险、传导路径与财务影响分点陈述。

文末仅保留一次免责声明：
> {DISCLAIMER}
"""


def _body_instructions(deps: AnalystDeps) -> str:
    if _uses_pb_prompt(deps.snapshot):
        return _pb_body_instructions(deps)
    display = deps.snapshot["display"]
    gaps = display.get("material_gaps") or []
    missing_consensus = [
        year
        for year in deps.snapshot.get("forecast_periods") or []
        if year not in (display.get("consensus_revenue") or {})
        or year not in (display.get("consensus_eps") or {})
    ]
    if gaps:
        gap_line = "必须写清这些偏差年：" + "；".join(
            f"{item['year']}{item['metric']}我们{item['direction']}{item['gap_pct']}%"
            for item in gaps
        )
    elif missing_consensus:
        gap_line = "部分期间缺少可比一致预期，不能据此判断模型与市场接近。"
    else:
        gap_line = (
            "各年相对一致预期的绝对偏差都不大于 15%。"
            "投资逻辑里写清哪一年营收或利润略高还是略低。"
        )
    if missing_consensus:
        gap_line += " 缺少可比收入或 EPS 一致预期的年份：" + "、".join(missing_consensus) + "。"
    core = "、".join(deps.snapshot.get("core_segments") or []) or "核心分部"
    tail = "、".join(deps.snapshot.get("tail_segments") or []) or "其余分部"
    fcst_years = "、".join(deps.snapshot.get("forecast_periods") or []) or "预测年"
    houses = "、".join(item.get("name") or "" for item in deps.snapshot.get("bibliography") or []) or "一致预期样本券商"
    price_unit = deps.snapshot.get("trading_currency") or "元"
    eps_unit = deps.snapshot.get("eps_unit") or "元"
    amount_unit = deps.snapshot.get("amount_unit") or "亿元"
    valuation = deps.snapshot.get("valuation") or {}
    pe_judgment = valuation.get("model_pe_reason") or "结合可比同业分布与公司盈利质量独立给定基础 PE。"
    pe_method_note = (
        "本次采用估值Agent独立给定的基础PE，仅解释本次实际采用的参照与判断。"
        if valuation.get("pe_basis_source") == "model" else
        "本次为旧版任务复现，基础PE沿用同业池均值，不得写成已完成独立PE判断。"
    )
    from valuation.forecast.corporate.markets import valuation_fx_note
    fx_note = valuation_fx_note(deps.snapshot)
    dcf_line = ""
    if deps.snapshot.get("dcf"):
        from valuation.methods.dcf.calculate import narrative
        dcf_line = (
            "\n估值与评级章须增加 ### DCF交叉验证，用一至两段引用锁定的 DCF 价格、WACC、g、终值占比并解释与 PE 主估值的差异，"
            "重点简述 Capex 判断及主要来源；重大限制合并简短说明，全部采用中文财务术语（不平均两种价格或替换 PE 主目标价）。\n"
            + narrative(deps.snapshot["dcf"])
        )
    return f"""你是 {deps.label} 的公司研究分析师。请基于注入的模型结果与研究材料，撰写一篇可复核关键判断的中文深度研究底稿（直接输出 Markdown）。

【核心锁定结论（数字严格沿用 display 注入值）】
- 评级：「{display['rating']}」 | 目标价：{display['target_price']} {price_unit} | 预测首年 EPS：{display['eps_y1']} {eps_unit} | 目标 PE：{display['target_pe']} 倍
- 基础 PE 依据：{pe_judgment}（{pe_method_note}目标 PE 已含中性情景系数，不以同业均值/中位数替代目标 PE）
- 单位与汇率：营收按 {amount_unit} 一位小数，EPS 两位，PE 一位，增速百分数一位。{fx_note or '沿用注入换算结果，不另取汇率。'}

【写作规范】
1. 预期差优先、局限收口：投资要点与投资逻辑聚焦“市场在定价什么 vs 我们的核心判断与预期差”；资料局限与缺口统一收口到「二、研究口径」与「八、主要风险」。
2. 来源真实、去代码味：券商用简称（现有来源含 {houses}），仅引用注入材料中确有出处的机构；关键实际、机构预测或争议事实旁用括号注明出处、日期与适用期间，不另立“数据来源”章，不出现内部代码字段名。
3. 图表精简：全篇最多三张核心表（一致预期对照、盈利简表、同业 PE）。

【八章结构（大标题严格按中文序号「## 一、投资要点」写作，三年路径写在同一段）】
## 一、投资要点
结论先行（评级、目标价、较现价空间及三句核心判断），附三年模型营收/EPS vs 一致预期对照表（可用 ### 评级与判断）。
## 二、研究口径与最新经营验证
原样写明资料截止日（YYYY-MM-DD）、预测基期、业务与单位口径；用最新季报/中报算清全年隐含剩余期要求（缺失则直陈，不推造），区分披露事实、机构预测与本模型假设。
## 三、投资逻辑
必须包含 ### 主线、### 分歧归因、### 与市场的分歧、### 目标价口径。主线、分歧与目标价口径采用编号分点（16 字以内短标题概括机制或结构 + 一句带锁定数字的完整论据）；分歧归因讲清时效/口径及差在哪个分部或利润率，正文须涵盖 {fcst_years}。{gap_line}
## 四、业务展望
先写 ### 收入结构（年报分部、子项归类与历史调整）；核心分部 {core} 各设一个 ### 标题讲清驱动传导、假设与结果；尾部分部 {tail} 合并为一个 ### 突出边际影响。
## 五、盈利预测
先附历史+预测盈利简表，再设 ### 利润变化的原因 串联各预测年利润率、费用率与归母净利走势及与一致预期的主要差异。
## 六、估值与评级
设 ### 同业选取 与 ### 目标价与评级：讲清首年 EPS × 目标 PE（及适用换算）推导目标价的过程，对照现价隐含 EPS，结合核心同业样本论证本公司在同业中的倍数定位。{dcf_line}
## 七、反证与跟踪
必须包含 ### 替代解释 与 ### 跟踪指标：讨论最可能推翻主线的相反假设（说明率先冲击收入、毛利率、EPS、目标PE 或目标价中的哪一环），并给出下期可观察指标、时间窗口与调整触发条件。
## 八、主要风险
按“短标题。触发情景及对盈利或目标价的方向影响”分点列出。八章写完即止。

文末仅保留一次免责声明：
> {DISCLAIMER}
"""


class DossierBody(BaseModel):
    markdown: str


dossier_agent = Agent(output_type=str, deps_type=AnalystDeps, instructions=_dossier_instructions)
summary_agent = Agent(
    output_type=SummaryDraft,
    deps_type=AnalystDeps,
    instructions=(
        "请从已校验的研究底稿中提炼 Excel 估值模型封面摘要，输出 thesis（投资逻辑）、outlook（未来展望）与 risks（主要风险）。\n"
        "每组提炼 3-4 条独立核心观点（材料有限时减少条数，不凑数）：每条包含 title（12 字以内，概括机制或结构）与 text（约 50-65 字，保留一个核心判断及底稿中的锁定关键数字或触发条件）。\n"
        "投资逻辑取自投资逻辑/估值与评级，未来展望取自业务展望/盈利预测，风险取自主要风险；严禁编造底稿未出现的数字或内部编号。"
    ),
)


def compile_pb_dossier(run_dir, inputs: dict, research: dict, forecast: dict, results: dict, *,
                       model=None, offline=False):
    """正常执行使用共用分析师。仅本地重建允许使用已有报告或模板。"""
    from valuation.research.dossier_schema import validate_summary_notes
    snapshot = load_json(artifacts_dir(run_dir) / "snapshot.json")
    security = inputs["security"]
    spec = dict(inputs=inputs, research=research, forecast=forecast, results=results)
    deps = AnalystDeps(security["company"], security["ticker"], snapshot, spec,
                       format_pack(snapshot, spec, run_dir), run_dir, False)
    out_path = dossier_path(run_dir, security["company"])
    notes_path = run_dir / "summary_notes.json"
    stamp = runtime_dir(run_dir) / "pb_analyst.json"
    version = fingerprint([_body_instructions(deps), deps.pack_text])
    if offline:
        from valuation.report.research_dossier.pb_materials import render_pb_chapters
        if stamp.exists() and out_path.exists() and notes_path.exists():
            saved = load_json(stamp)
            if saved.get("version") == version:
                markdown = out_path.read_text(encoding="utf-8")
                notes = load_json(notes_path)
                if saved.get("outputs") == fingerprint([markdown, notes]):
                    return out_path
        markdown, notes = render_pb_chapters(inputs, research, forecast, results)
        names = source_names(research)
        markdown = readable(markdown, names)
        for section in ("thesis", "outlook", "risks"):
            for item in notes.get(section, []):
                for key in ("title", "text"):
                    item[key] = readable(item[key], names)
    else:
        markdown, notes = compile_dossier(deps, model=model)
    errors = validate_dossier(markdown, snapshot, notes)
    errors.extend(validate_summary_notes(notes))
    if errors:
        raise ValueError("金融底稿未通过八章校验：\n" + "\n".join(errors))
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(markdown, encoding="utf-8")
    dump_json(notes_path, notes)
    dump_json(stamp, {"version": version if not offline else None, "outputs": fingerprint([markdown, notes])})
    return out_path


def compile_dossier(deps: AnalystDeps, *, model=None) -> tuple[str, dict]:
    chat = model or build_chat_model()
    markdown = _compile_body(deps, chat)

    def validate(draft):
        notes = require_summary_notes(draft.model_dump())
        if _uses_pb_prompt(deps.snapshot):
            overlong = [
                f"「{point.title}」({len(point.text)}字)"
                for group in (draft.thesis, draft.outlook, draft.risks)
                for point in group
                if len(point.text) > 76
            ]
            if overlong:
                raise SchemaError([
                    f"封面以下条目超出76字上限：{', '.join(overlong)}；请压缩至65字以内，保留关键驱动与数字，避免重复列出三年数据"
                ])
        if _uses_pb_prompt(deps.snapshot) and REFERENCE.search(str(notes)):
            raise SchemaError(["封面不得展示内部证据编号"])
        if errors := validate_dossier(markdown, deps.snapshot, notes):
            raise SchemaError(errors)
        return notes

    step = StructuredStep(SummaryDraft, "research_dossier", "summary_notes", deps, chat, validate, _log_messages)
    hint = ""
    for attempt in range(1, 4):
        _log(deps, f"[analyst] 提取封面 第{attempt}次")
        draft = step.run(summary_agent, f"已校验底稿：\n{markdown}\n{hint}")
        try:
            return markdown, validate(draft)
        except (ValueError, SchemaError) as exc:
            last_errors = exc.errors if isinstance(exc, SchemaError) else [str(exc)]
            hint = "根据以下校验反馈修改封面：" + "；".join(last_errors)
    return markdown, validate(step.repair_business(last_errors, draft))


def _compile_body(deps, model):
    def validate(draft):
        markdown = _prepare_markdown(draft.markdown, deps.snapshot)
        if deps.snapshot.get("method") == "pb":
            if REFERENCE.search(markdown):
                raise SchemaError(["将内部编号改为可核实的材料名称及日期"])
            events = (deps.spec.get("research") or {}).get("events", [])
            titles = [document_name(e)
                      for e in events if (e.get("title") or "").strip() and e.get("verified_facts")]
            if titles and not any(title in markdown for title in titles):
                raise SchemaError(["在事实旁引用实际使用的一份公告或研报全名，沿用材料中的原题"])
        if errors := validate_dossier(markdown, deps.snapshot):
            raise SchemaError(errors)
        return markdown

    cache = runtime_dir(deps.run_dir) / "dossier_body.json" if deps.run_dir else None
    version = fingerprint([_body_instructions(deps), deps.pack_text]) if cache else None
    if cache and cache.is_file():
        try:
            saved = load_json(cache)
            if saved["version"] == version:
                return validate(DossierBody(markdown=saved["markdown"]))
        except (ValueError, TypeError, KeyError, SchemaError):
            pass

    step = StructuredStep(DossierBody, "research_dossier", "dossier_body", deps, model, validate, _log_messages)
    hint = ""
    for attempt in range(1, 4):
        _log(deps, f"[analyst] 写底稿 第{attempt}次")
        value = step.run(dossier_agent, _dossier_user(deps, hint))
        draft = DossierBody(markdown=value) if isinstance(value, str) else value
        try:
            markdown = validate(draft)
            break
        except SchemaError as exc:
            last_errors = exc.errors
            hint = "根据校验反馈修正正文：" + "；".join(last_errors) + "\n上次正文：\n" + draft.markdown
    else:
        markdown = validate(step.repair_business(last_errors, draft))

    if cache:
        dump_json(cache, {"version": version, "markdown": markdown})
    _persist_draft(deps, markdown)
    return markdown


def _format_financial_pack(snapshot: dict, spec: dict) -> str:
    display = snapshot.get("display") or {}
    valuation = snapshot.get("valuation") or {}
    payload = {
        "公司": snapshot.get("company"),
        "代码": snapshot.get("ticker"),
        "方法": "pb",
        "资料截止日": str(snapshot.get("as_of") or (spec.get("facts") or {}).get("as_of") or "")[:10],
        "必须使用的结论数字": {
            "评级": display.get("rating") or valuation.get("rating"),
            "目标价": display.get("target_price") if display.get("target_price") is not None else valuation.get("target_price"),
            "目标P/B": display.get("target_pb") or valuation.get("target_pb"),
            "普通股BVPS": display.get("bvps") or display.get("target_bvps") or valuation.get("target_bvps"),
        },
        "预测期间": snapshot.get("forecast_periods") or [],
    }
    if spec.get("forecast"):
        forecast, inputs = spec["forecast"], spec["inputs"]
        research = spec["research"]
        names = source_names(research)
        op = forecast["operating"]
        lines = []
        for line in op.get("lines", []):
            item = display_line(line, names)
            lines.append(_select(item, "name", "kind", "actual", "comparables", "values", "assumptions", "evidence"))
        keys = ("period_label", "report_date", "publish_date", "revenue_yi", "parent_net_profit_yi",
                "operating_items", "common_equity_yi", "common_bvps", "roe")
        payload.update({
            "行业": snapshot.get("sw_industry") or snapshot.get("sector"),
            "单位": "亿元，股数为百万股，比例为小数，报价币种见估值结果",
            "年度实际": [_select(row, *keys) for row in inputs.get("historical_annual", [])],
            "中期实际": _select(inputs.get("latest_interim") or {}, *keys),
            "预测及与机构差异": op.get("annual"), "逐项假设": lines,
            "权益假设": forecast["yearly_forecast"], "估值结果与同业": spec["results"],
            "可核对原文": [{"出处": source_title(e), "摘录": e.get("verified_facts")}
                         for e in research.get("events", []) if e.get("verified_facts")],
        })
        return readable(json.dumps(payload, ensure_ascii=False), names)
    return json.dumps(payload, ensure_ascii=False, indent=2)


def format_pack(snapshot: dict, spec: dict, run_dir: Path | None = None) -> str:
    if _uses_pb_prompt(snapshot):
        return _format_financial_pack(snapshot, spec)
    display = snapshot["display"]
    peer_pes = [float(item["pe_y1"]) for item in snapshot["valuation"].get("core") or []]
    payload = {
        "公司": snapshot["company"],
        "代码": snapshot.get("ticker"),
        "资料截止日": str(snapshot.get("as_of") or (spec.get("facts") or {}).get("as_of") or "")[:10],
        "最近完整财年": snapshot.get("last_actual"),
        "公司档案": spec.get("company_info") or {},
        "必须使用的结论数字": {
            "评级": display["rating"],
            "目标价_元": display["target_price"],
            "现价_元": display["price"],
            "较现价空间_百分数": display["upside_pct"],
            "目标PE": display["target_pe"],
            "核心池PE均值": display["pe_mean"],
            "预测首年": snapshot["y1"],
            "预测首年EPS": display["eps_y1"],
            "模型给定PE": display.get("model_pe"),
            "估值基础PE": display.get("pe_base", display["pe_mean"]),
            "中性情景调整系数": snapshot["valuation"].get("pe_adjust"),
            "PE基础来源": "模型独立判断" if snapshot["valuation"].get("pe_basis_source") == "model" else "旧版模型：同业池均值",
        },
        "核心分部": snapshot.get("core_segments"),
        "尾部分部": snapshot.get("tail_segments"),
        "分部收入_亿元一位": display["segment_revenue"],
        "盈利简表": {
            year: {
                "营收": display["revenue"].get(year),
                "同比_百分数": display["rev_yoy_pct"].get(year),
                "毛利率_百分数": display["gm_pct"].get(year),
                "销售费用率_百分数": _pct(snapshot["pnl"][year].get("sales_ratio")),
                "管理费用率_百分数": _pct(snapshot["pnl"][year].get("admin_ratio")),
                "研发费用率_百分数": _pct(snapshot["pnl"][year].get("rd_ratio")),
                "归母": _r1(snapshot["pnl"][year].get("ni")),
                "EPS": display["eps"].get(year),
            }
            for year in snapshot["hist_periods"] + snapshot["forecast_periods"]
        },
        "一致预期": {
            year: {
                "营收": display["consensus_revenue"].get(year),
                "EPS": display["consensus_eps"].get(year),
                "营收偏差_百分数": display["rev_gap_pct"].get(year),
                "EPS偏差_百分数": display["eps_gap_pct"].get(year),
            }
            for year in snapshot["forecast_periods"]
        },
        "需要解释的偏差": display.get("material_gaps") or [],
        "分歧归因": snapshot.get("attribution") or {},
        "目标价期限": display.get("target_horizon"),
        "现价隐含EPS": display.get("implied_eps"),
        "同业核心池": display.get("core_pe"),
        "同业PE中位数_仅作分散度诊断": round(median(peer_pes), 1) if peer_pes else None,
        "同业选取说明": _rewrite(snapshot.get("comps_rationale") or ""),
        "模型给定PE依据": _rewrite(snapshot["valuation"].get("model_pe_reason") or ""),
        "估值补查实际使用来源": snapshot["valuation"].get("model_pe_sources") or [],
        "拆分逻辑": snapshot.get("split_logic") or "",
        "成本怎么取": _rewrite(snapshot.get("cost_rationale") or ""),
        "各分部说明": [
            {
                "名称": item["name"],
                "方法": item["method"],
                "最近一年占比说明写进核心或尾部即可": item["name"] in (snapshot.get("core_segments") or []),
                "说明": _rewrite(item.get("rationale") or item.get("note") or ""),
            }
            for item in snapshot["segments"]
        ],
        "可用券商": [item.get("name") for item in snapshot.get("bibliography") or snapshot.get("sources") or []],
        "核心业务近期材料_直接引自已有brief": _brief_context(snapshot, run_dir),
    }
    if snapshot.get("amount_unit"):
        payload["金额单位"] = snapshot["amount_unit"]
        payload["EPS单位"] = snapshot.get("eps_unit")
        payload["EPS口径"] = snapshot.get("eps_scope")
        payload["目标价币种"] = snapshot.get("trading_currency")
        payload["分部收入"] = payload.pop("分部收入_亿元一位")
        conclusions = payload["必须使用的结论数字"]
        conclusions["目标价"] = conclusions.pop("目标价_元")
        conclusions["现价"] = conclusions.pop("现价_元")
        for year, row in payload["盈利简表"].items():
            row["SG&A费用率_百分数"] = _pct(snapshot["pnl"][year].get("sga_ratio"))
    if snapshot.get("dcf"):
        payload["DCF交叉验证"] = snapshot["dcf"]
        dcf_inputs = snapshot.get("dcf_inputs") or {}
        payload["DCF输入及依据"] = {k: dcf_inputs.get(k) for k in
            ('cashflow','terminal','capital_cost','bridge','capex_note','capex_references','rationale','open_gaps')}
    return json.dumps(payload, ensure_ascii=False, indent=2)


def _brief_context(snapshot: dict, run_dir: Path | None) -> list[dict[str, Any]]:
    if run_dir is None:
        return []
    core = list(snapshot.get("core_segments") or [])
    last_actual = snapshot.get("last_actual")
    last_forecast = (snapshot.get("forecast_periods") or [None])[-1]

    def increment(item: dict) -> float:
        revenue = item.get("revenue") or {}
        start = float(revenue.get(last_actual) or 0)
        end = float(revenue.get(last_forecast) or 0)
        return max(0.0, end - start)

    all_segments = snapshot.get("segments") or []
    total_increment = sum(increment(item) for item in all_segments) or 1.0
    tails = sorted(
        (item for item in all_segments if item.get("name") not in core),
        key=lambda item: -max(
            float(item.get("share_latest") or 0), increment(item) / total_increment
        ),
    )
    names = core + [item["name"] for item in tails[:2]]
    out: list[dict[str, Any]] = []
    for name in dict.fromkeys(names):
        from valuation.shared.io import segment_artifact
        path = segment_artifact(spec_dir(run_dir), "research_brief", name)
        if not path.is_file():
            continue
        brief = load_json(path)
        facts = [item for item in brief.get("facts") or [] if isinstance(item, dict)]
        sellside = [item for item in brief.get("sellside") or [] if isinstance(item, dict)]
        events = [item for item in brief.get("event_timeline") or [] if isinstance(item, dict)]
        out.append(
            {
                "分部": name,
                "关键发现": (brief.get("key_findings") or [])[:3],
                "近期实际": [
                    _select(item, "period", "metric", "value", "yoy", "what", "house", "as_of", "source_title", "source_ref", "source_type")
                    for item in facts[-4:]
                ],
                "机构预测": [
                    _select(item, "house", "as_of", "horizon", "metric", "value", "view", "source_title", "source_ref", "source_type")
                    for item in sorted(sellside, key=lambda item: str(item.get("as_of") or ""), reverse=True)[:3]
                ],
                "近期事件": [
                    _select(item, "date", "event", "why_it_matters", "house", "source_title", "source_ref", "source_type")
                    for item in events[-2:]
                ],
                "降低权重的材料": (brief.get("excluded") or [])[:1],
                "仍需核实": (brief.get("gaps") or [])[:2],
            }
        )
    return out


def _select(row: dict, *keys: str) -> dict[str, Any]:
    return {key: row[key] for key in keys if row.get(key) not in (None, "")}


def _dossier_user(deps: AnalystDeps, hint: str) -> str:
    text = (
        "用下面这份材料写底稿。数字已经锁死。\n"
        f"{deps.pack_text}\n"
    )
    if hint:
        text += "\n" + hint
    return text


def _persist_draft(deps: AnalystDeps, markdown: str) -> None:
    if not deps.run_dir:
        return
    from valuation.shared.io import dossier_path

    draft = runtime_dir(deps.run_dir) / "research_dossier.draft.md"
    draft.parent.mkdir(parents=True, exist_ok=True)
    draft.write_text(markdown, encoding="utf-8")


def prepare_dossier(text: str, snapshot: dict) -> str:
    markdown = strip_inline_cites(_strip_fence(text))
    return _drop_sources(markdown)


def _prepare_markdown(text: str, snapshot: dict) -> str:
    return prepare_dossier(text, snapshot)


def _drop_sources(markdown: str) -> str:
    text = re.sub(
        r"(?:\n)?#+\s*(?:[一二三四五六七八九十0-9]+[、.．]?\s*)?数据来源\b[\s\S]*\Z",
        "",
        markdown,
    )
    text = text.replace(f"> {DISCLAIMER}", "").rstrip()
    text = re.sub(rf"(?:^|\n){re.escape(DISCLAIMER)}\s*$", "", text).rstrip()
    return text + f"\n\n> {DISCLAIMER}\n"


def _strip_fence(text: str) -> str:
    raw = (text or "").strip()
    if raw.startswith("```"):
        raw = re.sub(r"^```(?:markdown|md)?\s*", "", raw)
        raw = re.sub(r"\s*```$", "", raw)
    raw = raw.strip()
    if not raw.endswith("\n"):
        raw += "\n"
    return raw


def _rewrite(text: str) -> str:
    out = text or ""
    for old, new in REWRITE:
        out = out.replace(old, new)
    out = re.sub(r"\bthin\b", "样本不足", out)
    return out.strip()


def _pct(value: object) -> float | None:
    if value is None:
        return None
    return round(float(value) * 100, 1)


def _r1(value: object) -> float | None:
    if value is None:
        return None
    return round(float(value), 1)
