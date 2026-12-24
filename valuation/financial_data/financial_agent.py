"""从可定位的公司披露中补充当前模型需要的历史事实。"""
from __future__ import annotations

from valuation.shared.io import evidence_dir

import json
import re
from html import unescape
from types import SimpleNamespace

from pydantic import BaseModel, Field
from pydantic_ai import Agent, RunContext

from valuation.financial_data.foreign import quantity
from valuation.financial_data.statements import canonical_code, request
from valuation.research.agent_tools import _biz_date, _items, _log_messages
from valuation.research.contracts import SchemaError
from valuation.research.repair import StructuredStep, fingerprint
from valuation.shared.env import build_chat_model
from valuation.shared.io import dump_json, load_json, logs_dir

PLATFORM_TYPES = ["minutes", "domestic_report", "foreign_report", "comment", "article"]
ENDING_SHARE_FIELD = "期末普通股股数"
MODELING_RULE = (
    "你对当前任务采用的建模值有最终决定权。先利用已有数据，遇到缺口或冲突时按需补搜。"
    "即使没有找到有效材料，也要根据现有线索、客观历史经验和合理假设给出可计算的基准值。"
    "说明采用什么数、如何得到、主要不确定性是什么。可以覆盖接口的建模值、调整先前估计或合理配平。"
    "没有原文时直接说明是估计，不编造公告、引文、精度或已发生的事件。"
    "不得因缺少证据返回空值、主动放弃预测或无限补搜。"
)


class ExtractedCell(BaseModel):
    field: str
    evidence_id: str
    report_date: str = Field(description="所引数字的实际报告截止日 YYYY-MM-DD")
    label: str = Field(description="报表原始行名，逐字摘录")
    quote: str = Field(description="含行名及选定数字的原文连续片段")
    raw: str = Field(description="逐字摘录原始数字，保留符号和括号")
    unit: str = Field(description="原表单位，例如 人民币百万元、港币千元、美元/股、股")
    explanation: str
    expenses_shown_negative: bool = Field(default=False, description="仅在该报表将正常费用以负数列示时设为 true")


class Extraction(BaseModel):
    cells: list[ExtractedCell]
    remaining: dict[str, str] = Field(description="无法确认的科目与原因")


class EstimatedCell(BaseModel):
    field: str
    period: str
    value: float
    unit: str
    reason: str = Field(min_length=4)
    calculation: str = ""


class EstimateResult(BaseModel):
    estimates: list[EstimatedCell]
    remaining: dict[str, str] = Field(default_factory=dict)


class SearchDeps:
    def __init__(self, mcp, root, ticker, company, as_of, evidence):
        self.mcp = mcp
        self.root = root
        self.ticker = ticker
        self.company = company
        self.as_of = as_of
        self.evidence = evidence
        self.run_dir = root
        self.verbose = False


def _text(value):
    return " ".join(unescape(re.sub(r"<[^>]+>", " ", str(value or ""))).split())


def _convert(cell: ExtractedCell) -> tuple[str, str]:
    unit = cell.unit
    currency = next((code for code, names in {
        "CNY": ("人民币", "人民幣", "RMB", "CNY"),
        "HKD": ("港元", "港币", "港幣", "HKD"),
        "USD": ("美元", "USD", "US$"),
    }.items() if any(name in unit.upper() for name in names)), "")
    scale = next((scale for names, scale in [
        (("千", "000", "thousand"), "千"), (("百万元", "百万", "百萬", "million"), "百万"),
        (("亿元", "亿", "億", "billion"), "亿"), (("万元", "萬"), "万"),
    ] if any(name in unit.lower() for name in names)), "")
    if "billion" in unit.lower():
        if scale != "亿":
            raise ValueError("无法确认十亿的单位")
    raw = cell.raw.strip().replace(",", "").replace("−", "-")
    if raw.startswith("(") and raw.endswith(")"):
        raw = "-" + raw[1:-1]
    if cell.field == "每交易单位普通股数":
        value = quantity(raw, kind="eps")
        if value is None or value <= 0:
            raise ValueError("无效证券交易单位")
        return str(value), ""
    if "股" in cell.field and ("股数" in cell.field or "股本" in cell.field):
        value = quantity(raw + scale, kind="shares")
        if value is None or value <= 0 or "股" not in unit:
            raise ValueError("无效股数或单位")
        return f"{value * 1e6:.8f}股", ""
    if not currency:
        raise ValueError("币种缺失")
    marker = {"CNY": "人民币", "HKD": "港元", "USD": "美元"}[currency]
    value = quantity(raw, kind="eps") if cell.field in {"EPS", "基本每股收益", "每股净资产"} else quantity(raw + scale + marker)
    if value is None:
        raise ValueError("无法解析原始数字")
    if "billion" in unit.lower():
        value *= 10
    if cell.expenses_shown_negative and cell.field in {
        "营业成本", "销售费用", "管理费用", "研发费用", "财务费用", "营业外支出",
        "业务及管理费", "保险服务费用", "所得税费用", "SG&A", "销售及管理费用",
    }:
        value = -value
    return (f"{value:.10g}{marker}" if cell.field in {"EPS", "基本每股收益", "每股净资产"}
            else f"{value:.10g}亿{marker}"), currency


def _keep_hit(hit, as_of, evidence):
    if not isinstance(hit, dict):
        return
    published = _biz_date(hit.get("businessTime") or hit.get("publishDate") or hit.get("date"))[:10]
    content = hit.get("chunkText") or hit.get("viewpoint") or hit.get("mainText") or hit.get("snippet")
    document = hit.get("docId") or hit.get("businessId") or hit.get("url") or hit.get("title")
    if not published or published > as_of or not content or not document:
        return
    key = str(hit.get("chunkId") or fingerprint(hit))
    evidence[key] = {"date": published, "title": hit.get("title"), "url": hit.get("url") or hit.get("displayUrl"),
                     "location": hit.get("locations"), "document": document, "text": _text(content),
                     "institution": hit.get("institutionName") or hit.get("author") or "",
                     "doc_type": hit.get("docType") or ""}


def _search_announcements(mcp, root, ticker, as_of, period, terms, evidence):
    args = {"fullCode": canonical_code(ticker), "query": "合并 consolidated " + " ".join(terms), "topK": 6}
    labeled = dict(args)
    if period != "交易单位":
        labeled["labelList"] = period
    try:
        hits = list(_items(request(mcp, "searchAnnouncementReport", labeled,
                                   evidence_dir(root) / "financial_data", as_of)))
    except Exception as exc:
        dump_json(evidence_dir(root) / "financial_data" / "announcement_search_error.json",
                  {"error": type(exc).__name__, "message": str(exc)})
        hits = []
    if not hits and period != "交易单位":
        try:
            hits = list(_items(request(mcp, "searchAnnouncementReport", args,
                                       evidence_dir(root) / "financial_data", as_of)))
        except Exception as exc:
            dump_json(evidence_dir(root) / "financial_data" / "announcement_search_error.json",
                      {"error": type(exc).__name__, "message": str(exc)})
            hits = []
    for hit in hits:
        _keep_hit(hit, as_of, evidence)


def _search_platform(mcp, root, as_of, query, evidence, top_k=6):
    args = {"query": query, "filterImage": True, "contentTypes": PLATFORM_TYPES, "topK": top_k}
    try:
        raw = request(mcp, "searchComeinResource", args, evidence_dir(root) / "financial_data", as_of)
    except Exception as exc:
        dump_json(evidence_dir(root) / "financial_data" / "platform_search_error.json",
                  {"query": query, "error": type(exc).__name__, "message": str(exc)})
        return
    for hit in _items(raw):
        _keep_hit(hit, as_of, evidence)


def supplement(mcp, root, *, ticker, company, as_of, tasks, model=None):
    """按报告提取。空任务直接返回。公告未命中时仍进入估算，不提前返回。"""
    values = []
    if not tasks:
        return values
    for period, fields in tasks.items():
        evidence = {}
        queries = [list(fields)]
        # 单科目检索用于覆盖合并查询容易漏掉的附注、股本或重述比较列。
        if len(fields) > 1:
            queries.extend([field] for field in fields)
        for terms in queries:
            _search_announcements(mcp, root, ticker, as_of, period, terms, evidence)
        path = root / "financial_data" / "reports" / (fingerprint([ticker, as_of, period, fields, evidence]) + ".json")
        if not evidence:
            values.extend(_estimate_fields(mcp, root, ticker=ticker, company=company, as_of=as_of,
                                           period=period, fields=fields, evidence=evidence, model=model))
            dump_json(path, {"period": period, "questions": fields, "cells": [],
                             "estimates": [row for row in values if row.get("period") == period],
                             "remaining": {}})
            continue

        def validate(result):
            errors = []
            found = set()
            for cell in result.cells:
                doc = evidence.get(cell.evidence_id)
                day = re.fullmatch(r"\d{4}-\d{2}-\d{2}", cell.report_date)
                if (cell.field not in fields or cell.field in found or not doc or not day
                        or cell.report_date > doc["date"]
                        or (period != "交易单位" and cell.field != ENDING_SHARE_FIELD
                            and cell.report_date[:4] not in {period[:4], str(int(period[:4])-1)})
                        or len(_text(cell.quote)) < 3 or _text(cell.quote) not in doc["text"] or not cell.label.strip()
                        or _text(cell.label) not in _text(cell.quote)
                        or not re.search(r"(?<![\d,.])" + re.escape(cell.raw) + r"(?![\d,.])", cell.quote)
                        or not re.search(r"\d", cell.raw)):
                    errors.append(f"{cell.field} 的期间、数字或原文引用不能验证")
                else:
                    try:
                        _convert(cell)
                    except ValueError as exc:
                        errors.append(f"{cell.field} {exc}")
                found.add(cell.field)
            if set(result.remaining) != set(fields) - found or any(not reason.strip() for reason in result.remaining.values()):
                errors.append("未找到的科目须逐项说明原因")
            if errors:
                raise SchemaError(errors)

        result = Extraction(cells=[], remaining=dict(fields))
        try:
            if path.is_file():
                document = load_json(path)
                result = Extraction.model_validate(document)
                validate(result)
            else:
                model = model or build_chat_model()
                deps = SimpleNamespace(run_dir=root, ticker=ticker, company=company, verbose=False)
                step = StructuredStep(Extraction, "historical_financials", period, deps, model, validate,
                                      _log_messages, input_evidence=evidence)
                agent = Agent(output_type=Extraction, instructions=(
                    "你是财务事实核对员。请从提供的本公司合并报表或附注材料中，提取目标财年所需科目的已披露历史数字。\n"
                    "提取原则：\n"
                    "1. 仅限同一发行人的合并口径实际披露值，不使用母公司单体报表或任何预测值。\n"
                    "2. 原样摘录原始数字、正负号及原表单位（如人民币百万元、港币千元），并注明实际报告截止日（report_date）与原文连续片段（quote）。\n"
                    "3. 「期末普通股股数」优先取目标期披露；若目标期缺失，可取已查到的最新披露股数，并在 report_date 填写该股数实际对应的截止日。\n"
                    "4. 净额科目不可用毛额替代。成功提取的科目不要放入 remaining；确实未披露的科目在 remaining 中简述原因。仅引用提供的证据键。"))
                prompt = json.dumps({"company": company, "period": period, "questions": fields, "reports": evidence}, ensure_ascii=False)
                for attempt in range(3):
                    result = step.run(agent, prompt)
                    try:
                        validate(result)
                    except SchemaError as exc:
                        if attempt == 2:
                            result = step.repair_business(exc.errors, result)
                            break
                        prompt += f"\n上一次输出 {result.model_dump_json()} 有误：{exc}"
                    else:
                        break
                dump_json(path, {**result.model_dump(), "period": period, "questions": fields,
                                 "evidence": {cell.evidence_id: evidence[cell.evidence_id] for cell in result.cells}})
        except Exception as exc:
            dump_json(path.with_name(path.stem + "_extract_error.json"),
                      {"period": period, "error": type(exc).__name__, "message": str(exc)})
            kept = []
            for cell in getattr(result, "cells", []) or []:
                try:
                    validate(Extraction(cells=[cell], remaining={name: "待估算" for name in fields if name != cell.field}))
                    kept.append(cell)
                except Exception:
                    continue
            result = Extraction(cells=kept, remaining={name: "提取未完成，转入估算" for name in fields
                                                       if name not in {cell.field for cell in kept}})
        found = set()
        for cell in result.cells:
            try:
                value, currency = _convert(cell)
            except ValueError:
                continue
            proof = evidence.get(cell.evidence_id) or {}
            found.add(cell.field)
            values.append({**cell.model_dump(), "period": period, "value": value, "currency": currency,
                           "publish_date": proof.get("date"), "document": proof.get("document"), "title": proof.get("title"),
                           "location": proof.get("location"), "url": proof.get("url")})
        leftover = {name: reason for name, reason in fields.items() if name not in found}
        if leftover:
            values.extend(_estimate_fields(mcp, root, ticker=ticker, company=company, as_of=as_of,
                                           period=period, fields=leftover, evidence=evidence, model=model))
    return values


def _estimate_fields(mcp, root, *, ticker, company, as_of, period, fields, evidence, model=None):
    path = root / "financial_data" / "estimates" / (fingerprint([ticker, as_of, period, fields, sorted(evidence)]) + ".json")
    if path.is_file():
        saved = EstimateResult.model_validate(load_json(path))
        return [_estimate_row(cell, period) for cell in saved.estimates]

    model = model or build_chat_model()
    deps = SearchDeps(mcp, root, ticker, company, as_of, evidence)

    def validate(result):
        expected = set(fields)
        got = {cell.field for cell in result.estimates}
        errors = []
        missing = sorted(expected - got)
        extra = sorted(got - expected)
        if missing:
            errors.append(f"缺少待补科目：{', '.join(missing)}")
        if extra:
            errors.append(f"存在非待补科目（field 须与待补科目名一致）：{', '.join(extra)}")
        for cell in result.estimates:
            if cell.field in expected and not str(cell.reason).strip():
                errors.append(f"{cell.field} 缺少估算理由")
        if errors:
            raise SchemaError(errors)

    agent = Agent(output_type=EstimateResult, deps_type=SearchDeps, instructions=(
        "你是财务建模分析师，负责补齐缺失的历史财务科目。你对最终采用的可计算基准值拥有决定权。\n"
        "工作流程：\n"
        "1. 先审阅已有材料；如有缺口或口径冲突，按需调用 search_announcement 或 search_platform 补搜（仅采信估值日及之前披露的资料）。\n"
        "2. 即使补搜后仍无直接披露，也必须结合历史序列、同业比例或业务线索给出合理、可计算的基准估计值，并在 reason 中写明计算逻辑与不确定性。\n"
        "3. 严禁虚构原文或事件；确属估计的直接写明“按……估算”。\n"
        "交付要求：estimates 须覆盖全部待补科目，value 为建模数值，unit 写明单位，remaining 保持为空。"))

    @agent.tool
    def search_announcement(ctx: RunContext[SearchDeps], query: str, period_label: str = "") -> str:
        """按发行人和期间检索公告原文。无标签时可放宽。"""
        found = {}
        _search_announcements(ctx.deps.mcp, ctx.deps.root, ctx.deps.ticker, ctx.deps.as_of,
                              period_label or period, [query], found)
        ctx.deps.evidence.update(found)
        return json.dumps(found, ensure_ascii=False) if found else "公告检索没有新的可定位原文。"

    @agent.tool
    def search_platform(ctx: RunContext[SearchDeps], query: str, top_k: int = 6) -> str:
        """全平台搜索研报、纪要、点评和文章。"""
        found = {}
        _search_platform(ctx.deps.mcp, ctx.deps.root, ctx.deps.as_of, query, found, top_k=top_k)
        ctx.deps.evidence.update(found)
        return json.dumps({key: {k: v for k, v in item.items() if k != "text"} | {"text": item["text"][:1200]}
                           for key, item in found.items()}, ensure_ascii=False) if found else "全平台搜索没有新材料。"

    prompt = json.dumps({"company": company, "ticker": ticker, "period": period, "questions": fields,
                         "reports": evidence, "as_of": as_of}, ensure_ascii=False)
    step = StructuredStep(EstimateResult, "historical_financials", f"{period}-estimate", deps, model, validate,
                          _log_messages, input_evidence=evidence)
    result = None
    for attempt in range(3):
        result = step.run(agent, prompt)
        try:
            validate(result)
            break
        except SchemaError as exc:
            if attempt == 2:
                result = step.repair_business(exc.errors, result)
                break
            prompt += f"\n上一次输出有误：{exc}"
    if result is None or {cell.field for cell in result.estimates} != set(fields):
        # Agent 不可用时仍给出可计算占位会污染披露，这里把失败交给上层续跑。
        raise SchemaError(["财务估算未完成"])
    dump_json(path, result.model_dump())
    return [_estimate_row(cell, period) for cell in result.estimates]


def _estimate_row(cell: EstimatedCell, period: str) -> dict:
    return {
        "field": cell.field, "period": period, "value": cell.value, "numeric": cell.value,
        "unit": cell.unit, "reason": cell.reason, "calculation": cell.calculation,
        "source": "估算", "estimated": True,
    }


def merge_rows(rows, supplements, ticker):
    """保留原始回包。有效提取值替换同口径数字，供所有后续计算重读。"""
    from copy import deepcopy
    merged = deepcopy(rows)
    for cell in supplements:
        if cell["period"] == "交易单位":
            continue
        period = cell["period"].replace("A", "Q4").replace("S1", "Q2").replace("H1", "Q2")
        matching = [r for r in merged if r.get("reportPeriod") == period]
        if cell["field"] == ENDING_SHARE_FIELD and matching:
            matching = [r for r in matching if r["reportDate"][:10] == cell["report_date"]]
            if not matching:
                merged.append({
                    "stockCode": canonical_code(ticker), "reportDate": cell["report_date"],
                    "publishDate": cell["publish_date"], "type": "当年累计", "share_reference_only": True,
                    "indicators": [{"name": ENDING_SHARE_FIELD, "value": cell["value"], "source": "公告复核"}],
                })
                continue
        if matching and any(r["reportDate"][:10] != cell["report_date"] for r in matching):
            raise ValueError(f"{period} 公告与接口实际财年截止日不同，需核实版本")
        currencies = {r.get("unit", "").rsplit("-", 1)[-1] for r in matching if isinstance(r.get("unit"), str)}
        currencies &= {"CNY", "HKD", "USD"}
        if cell["currency"] and currencies and cell["currency"] not in currencies:
            raise ValueError(f"{period} {cell['field']} 公告币种与财务快照不同")
        merged.append({
            "stockCode": canonical_code(ticker), "reportPeriod": period, "reportDate": cell["report_date"],
            "publishDate": cell["publish_date"], "unit": cell["currency"], "type": "当年累计",
            "indicators": [{"name": cell["field"], "value": cell["value"], "source": "公告复核"}],
        })
    rows[:] = merged
    return rows
