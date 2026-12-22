"""金融企业逐项经营预测。模型提交驱动，程序计算合并口径收入与归母利润。"""
from __future__ import annotations

import json
import math
import re
from pathlib import Path
from types import SimpleNamespace
from typing import Literal

from decimal import Decimal, ROUND_HALF_UP

from pydantic import BaseModel, Field, FiniteFloat
from pydantic_ai import Agent

from valuation.forecast.financial.income_statement import historical_lines, roll_forecast
from valuation.forecast.financial.schema import is_finite_number
from valuation.research.agent_tools import _log_messages
from valuation.research.contracts import SchemaError
from valuation.research.repair import StructuredStep, fingerprint
from valuation.shared.env import build_chat_model
from valuation.shared.io import dump_json, item_dir, load_json


class Driver(BaseModel):
    year: int
    method: Literal["金额", "增速", "规模乘费率", "成交额乘份额乘费率"]
    value: FiniteFloat = Field(description="金额、增速、平均规模或成交额，金额单位亿元，比率用小数")
    direction: Literal["正", "负", "零"] | None = None
    rate: FiniteFloat | None = None
    share: FiniteFloat | None = Field(default=None, ge=0, le=1)
    reason: str = Field(min_length=8)


class HistoricalDriver(BaseModel):
    period: str
    value: FiniteFloat = Field(ge=0, description="规模或成交额，亿元")
    rate: FiniteFloat
    share: FiniteFloat | None = Field(default=None, ge=0, le=1)
    derive: Literal["value", "rate", "none"] = Field(description="用报表金额反推的字段，独立披露且一致时填none")
    reason: str = Field(min_length=4)


class Card(BaseModel):
    scale_label: str = ""
    rate_label: str = ""
    historical_drivers: list[HistoricalDriver] = Field(default_factory=list)
    evidence: list[str] = Field(default_factory=list, description="可选。事件键名或已核实期间；估算可留空，理由写在 reason")
    assumptions: list[Driver]
    gap: str = ""


def operating_history(inputs: dict, notes: dict | None = None) -> dict:
    sector = inputs["security"].get("sector") or ""
    from valuation.financial_data.research_view import clean_operating_items

    annual = []
    for row in inputs["historical_annual"][-3:]:
        item = dict(row)
        item["operating_items"] = clean_operating_items(row.get("operating_items"))
        annual.append(item)
    interim = inputs.get("latest_interim") or None
    history = {
        "periods": [r["period_label"] for r in annual],
        "annual_count": len(annual),
        "years": inputs["forecast_years"],
        "lines": [],
        "gaps": [],
        "unavailable": [],
        "interim_reference": _interim_reference(interim),
    }
    if (not annual or annual[-1]["fiscal_year"] != inputs["forecast_years"][0] - 1
            or any(not is_finite_number(r.get(k)) for r in annual
                   for k in ("revenue_yi", "parent_net_profit_yi"))):
        history["gaps"].append("缺少上一完整财年的收入或归母利润，无法衔接全年预测")
        return history
    plan_items = None
    if notes:
        plan_items = list(notes.get("final_segments") or notes.get("items") or [])
    history["lines"], history["unavailable"] = historical_lines(sector, annual, plan_items=plan_items)
    interims = list((interim or {}).get("interim_history") or ([interim] if interim else []))
    for line in history["lines"]:
        line["comparables"] = _line_comparables(line, annual, interims)
    return history


def _line_comparables(line: dict, annual: list[dict], interims: list[dict]) -> list[dict]:
    rows = []
    for row, value in zip(annual, line.get("actual") or []):
        if is_finite_number(value):
            rows.append({
                "period": row.get("period_label"),
                "report_date": row.get("report_date"),
                "publish_date": row.get("publish_date"),
                "value": value,
                "source": "年报",
            })
    for item in interims:
        value = (item.get("operating_items") or {}).get(line["name"])
        if is_finite_number(value):
            rows.append({
                "period": item.get("period_label"),
                "report_date": item.get("report_date"),
                "publish_date": item.get("publish_date"),
                "value": value,
                "source": "中期",
            })
    return rows


def _interim_reference(interim: dict | None) -> dict | None:
    if not interim:
        return None
    from valuation.financial_data.research_view import is_amount_line

    return {
        "period_label": interim.get("period_label"),
        "report_date": interim.get("report_date"),
        "publish_date": interim.get("publish_date"),
        "revenue_yi": interim.get("revenue_yi"),
        "parent_net_profit_yi": interim.get("parent_net_profit_yi"),
        "common_net_profit_yi": interim.get("common_net_profit_yi"),
        "operating_items": {
            key: value for key, value in (interim.get("operating_items") or {}).items()
            if is_finite_number(value) and is_amount_line(key)
        },
        "use": "只用于对照全年假设，不加入预测基数",
    }


def _check_ratio(value: float, reason: str, year: int, label: str) -> None:
    stated = [float(match) for match in re.findall(r"([+-]?\d+(?:\.\d+)?)\s*[%％]", reason)]
    has_expected = any(math.isclose(percent, value * 100, abs_tol=0.03) for percent in stated)
    resembles_unconverted = any(math.isclose(percent, value, abs_tol=0.00001) for percent in stated)
    if value and not has_expected and (abs(value) >= 1 or resembles_unconverted):
        raise SchemaError([f"{year} 年{label} {value:g} 按小数解释等同 {value:.2%}，"
                           "与理由或比例单位不符。3% 应填写 0.03；如确为高比例，说明对应百分比和证据。"])


def _money(value: float) -> float:
    return float(Decimal(str(value)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


def infer_amount_path(actuals: list, years: list[int], comparables: list[dict] | None = None) -> list[dict]:
    """历史外推对照值，仅供研究比较，不作为最终预测。"""
    if len(actuals) < 1 or any(not is_finite_number(value) for value in actuals):
        raise SchemaError(["没有可核实的年度历史，不能推断，也不能把缺失填成零"])
    finite = [float(value) for value in actuals]
    ordered = sorted(finite)
    mid = ordered[len(ordered) // 2]
    by_period = {str(row.get("period")): row for row in comparables or [] if row.get("period")}
    interims = [row for row in comparables or [] if row.get("source") == "中期" and is_finite_number(row.get("value"))]
    latest = interims[-1] if interims else None
    prior_same = prior_full = None
    if latest:
        matched = re.fullmatch(r"(\d{4})(Q[1-3]|H1)", str(latest.get("period") or ""))
        if matched:
            prior_same = by_period.get(f"{int(matched.group(1)) - 1}{matched.group(2)}")
            prior_full = by_period.get(f"{int(matched.group(1)) - 1}A")
    sign_change = (any(value < 0 for value in finite) and any(value > 0 for value in finite)) or finite[-1] <= 0
    usable_bridge = (
        sign_change and latest and prior_same and prior_full
        and all(is_finite_number(row.get("value")) for row in (latest, prior_same, prior_full))
    )
    notes = []
    if usable_bridge:
        rest = float(prior_full["value"]) - float(prior_same["value"])
        year1 = float(latest["value"]) + rest
        notes.append(
            f"首年用已实现{latest['period']} {latest['value']}加上年剩余期间{rest:.2f}，"
            f"得到全年{_money(year1)}，累计数不重复加入"
        )
    elif sign_change:
        year1 = mid
        notes.append("基数变号或为负，使用有符号的全年金额，首年取已核实全年中位数，不对负基数套增速")
    elif len(finite) >= 2 and finite[-2] > 0 and finite[-1] > 0:
        growth = finite[-1] / finite[-2] - 1
        year1 = finite[-1] * (1 + growth)
        notes.append(f"正基数采用最近一年已实现增速{growth:.2%}，只外推一次")
    else:
        year1 = finite[-1]
        notes.append("以最近完整年度的已核实金额为起点")
    if sign_change or usable_bridge:
        year2 = mid + (year1 - mid) * 0.5
        year3 = mid
        notes.append("后两年向三年中位数回归：第二年消化一半偏离，第三年回到中位数。这是缺少直接披露时的建模选择")
    elif len(finite) >= 2 and finite[-2] > 0 and finite[-1] > 0:
        growth = finite[-1] / finite[-2] - 1
        year2 = year1 * (1 + growth / 2)
        year3 = year2 * (1 + growth / 2)
        notes.append("后两年沿用一半的最近增速，避免把同一增长率机械套满三年")
    else:
        year2 = year3 = year1
    reason = "。".join(notes)
    return [
        {"year": year, "method": "金额", "value": _money(value), "reason": reason}
        for year, value in zip(years, (year1, year2, year3))
    ]


def reconcile_drivers(card: Card, line: dict, history: dict) -> None:
    methods = {d.method for d in card.assumptions}
    if len(methods) != 1:
        raise SchemaError(["同一科目三个完整财年须采用一种方法，请重新表达全部参数"])
    method = next(iter(methods))
    if method in ("金额", "增速"):
        card.historical_drivers = []
        return
    if line.get("kind") == "扣减":
        raise SchemaError(["费用与扣减仅可选择金额法或同比增速法"])
    periods = history.get("periods", [])[:history["annual_count"]]
    if not periods or [d.period for d in card.historical_drivers] != periods:
        raise SchemaError([f"按顺序补齐历史驱动 {periods}，允许参考相邻年份合理估算并配平"])
    if not card.scale_label.strip() or not card.rate_label.strip():
        raise SchemaError(["请填写规模与费率的业务名称"])
    if len(line["actual"]) < len(periods):
        raise SchemaError(["历史金额数量不足"])
    for d, actual in zip(card.historical_drivers, line["actual"][:len(periods)], strict=True):
        share = d.share if method == "成交额乘份额乘费率" else 1
        if share is None or not is_finite_number(actual):
            raise SchemaError([f"{d.period} 缺少市场份额或报表基准"])
        if d.derive != "none":
            divisor = share * (d.rate if d.derive == "value" else d.value)
            if not divisor:
                raise SchemaError([f"{d.period} 反推分母为零，请更换推导依据"])
            setattr(d, d.derive, actual / divisor)
        result = d.value * share * d.rate
        if d.value < 0 or not math.isfinite(result) or _money(result) != _money(actual):
            raise SchemaError([f"{d.period} 规模或费率不合理，复算{result}，报表{actual}，请核对单位或选择反推字段"])


def amounts(card: Card, line: dict, history: dict, ids: set[str], citations: list[str] | None = None) -> list[float]:
    allowed = set(ids) | set(citations or [])
    if card.evidence and not set(card.evidence) <= allowed:
        raise SchemaError([f"evidence 只能引用事件编号或已核实财务期间。可用 {sorted(allowed)}"])
    if not card.evidence and not all(str(driver.reason or "").strip() for driver in card.assumptions):
        raise SchemaError(["无引用时须在 reason 写明估算依据"])
    if [driver.year for driver in card.assumptions] != history["years"]:
        raise SchemaError(["须逐年覆盖三个预测期，不能提交空预测"])
    reconcile_drivers(card, line, history)
    n = history["annual_count"]
    prev = line["actual"][n - 1]
    result = []
    for d in card.assumptions:
        x = d.value
        if d.method == "增速":
            if prev <= 0 or x <= -1:
                raise SchemaError(["非正基数或反转请用金额法"])
            _check_ratio(x, d.reason, d.year, "增速")
            x = prev * (1 + x)
        elif d.method != "金额":
            if d.rate is None or x < 0:
                raise SchemaError(["须给出非负规模及费率"])
            _check_ratio(d.rate, d.reason, d.year, "费率")
            x *= d.rate
            if d.method == "成交额乘份额乘费率":
                if d.share is None:
                    raise SchemaError(["缺少市场份额"])
                _check_ratio(d.share, d.reason, d.year, "份额")
                x *= d.share
        if d.direction is not None and d.direction != ("正" if x > 0 else "负" if x < 0 else "零"):
            raise SchemaError([f"{d.year} 金额 {x} 与自然口径方向 {d.direction} 冲突"])
        prev = x
        if not is_finite_number(prev):
            raise SchemaError(["计算值溢出"])
        result.append(prev)
    return result


def forecast_lines(inputs: dict, history: dict, research: dict, root: Path, *, model=None, search=None, live_research=False) -> dict:
    names = [line.get("name") for line in history["lines"]]
    if any(not name for name in names) or len(names) != len(set(names)):
        raise ValueError("经营预测对象名称缺失或重复，无法分配独立预测文件")
    events = {e["event_id"]: [e["event_date"], e["title"], e["verified_facts"]]
              for e in research["events"] if e.get("verified_facts") and e.get("event_date")
              and e["event_date"] <= inputs["valuation_date"] and e["category"] != "dividend"}
    out = {**history, "gaps": list(history.get("gaps") or []), "limits": [],
           "history_lines": history["lines"], "lines": []}
    base_gaps = list(history.get("gaps") or [])
    sec = inputs["security"]
    model_box: dict = {"model": model}
    from valuation.research.items.runner import run_item

    def _company_context(done_lines: list[dict], current_line: dict) -> dict:
        if current_line.get("kind") == "revenue" and not done_lines:
            return {}
        years = history.get("years") or []
        rev_sum = {str(y): 0.0 for y in years}
        ded_sum = {str(y): 0.0 for y in years}
        has_rev = False
        has_ded = False
        for item in done_lines:
            vals = item.get("values") or []
            if len(vals) != len(years):
                continue
            if item.get("kind") == "revenue":
                has_rev = True
                for y, v in zip(years, vals):
                    if is_finite_number(v):
                        rev_sum[str(y)] = _money(rev_sum[str(y)] + float(v))
            else:
                has_ded = True
                for y, v in zip(years, vals):
                    if is_finite_number(v):
                        ded_sum[str(y)] = _money(ded_sum[str(y)] + float(v))
        ctx: dict = {}
        if has_rev:
            ctx["predicted_revenue_total_yi"] = rev_sum
        if has_ded:
            ctx["predicted_other_deductions_yi"] = ded_sum
        interim = history.get("interim_reference") or {}
        if interim:
            ctx["interim_reference"] = {
                k: v for k, v in interim.items()
                if k in {"period", "report_date", "revenue_yi", "parent_net_profit_yi", "common_equity_yi", "bvps"}
                and v is not None
            }
        return ctx

    for line in history["lines"]:
        name = line["name"]
        company_context = _company_context(out["lines"], line)
        request = {
            "kind": "financial",
            "item_id": name,
            "name": name,
            "company": sec.get("company") or "",
            "sector": sec["sector"],
            "run_dir": root,
            "years": history["years"],
            "events": events,
            "history_gaps": list(base_gaps),
            "search": search,
            "annual_actual": line["actual"],
            "interim_reference": history.get("interim_reference"),
            "company_context": company_context,
            "line": line,
            "history": history,
            "inputs": inputs,
            "research": research,
            "model_box": model_box,
            "live_research": live_research,
            "reuse_search": True,
        }
        print(f"经营预测 · {name}", flush=True)
        try:
            result = run_item(request)
        except SchemaError as exc:
            out["gaps"].append(f"{name}：{exc}")
            continue
        if result["status"] != "ok":
            limit = (result.get("brief") or {}).get("limit") or "；".join(result.get("errors") or [])
            out["gaps"].append(f"{name}：{limit or '缺少可校验的全年假设'}")
            continue
        line_out = result["forecast"]["line"]
        if line_out.get("limit"):
            out["limits"].append(f"{name}：{line_out['limit']}")
        out["lines"].append(line_out)
    return out


def remaining_check(line: dict, year: int) -> dict:
    periods = {row["period"]: row["value"] for row in line.get("comparables") or []
               if row.get("period") and is_finite_number(row.get("value"))}
    for suffix in ("Q3", "H1", "Q2", "Q1"):
        period = f"{year}{suffix}"
        if period in periods:
            prior = periods.get(f"{int(year)-1}{suffix}")
            annual = periods.get(f"{int(year)-1}A")
            return dict(period=period, cumulative=periods[period],
                        prior_remaining=_money(annual - prior) if annual is not None and prior is not None else None)
    return {}


def check_remaining(name, check, value, reason, evidence, events):
    del evidence, events
    if not check:
        return
    remaining = _money(value - check["cumulative"])
    prior = check["prior_remaining"]
    detail = f"{name} {check['period']}累计{check['cumulative']}，全年{value:.2f}隐含剩余期{remaining}，上年剩余期{prior}。"
    explained = bool(re.search("剩余|下半年|末季|四季度|Q4|后三季|转回|拨备", str(reason or "")))
    if remaining < 0 and not explained:
        raise SchemaError([detail + "剩余期为负，请解释为何预计转回及幅度，或改估全年。没有原文也可以提交估计。"])
    if prior is not None and abs(remaining - prior) > max(abs(prior), 0.01):
        if not explained:
            raise SchemaError([detail + "剩余期变化超过上年同期绝对额，请解释差异并核对口径。"])


def forecast_one_line(request: dict) -> dict:
    """在简报已通过后，为单个金融科目生成三个完整财年假设。"""
    line = request["line"]
    history = request["history"]
    inputs = request["inputs"]
    research = request["research"]
    events = request["events"]
    name = line["name"]
    root = request["run_dir"]
    sec = inputs["security"]
    material = dict(
        company=sec["company"], sector=sec["sector"], date=inputs["valuation_date"],
        history={k: v for k, v in history.items() if k != "lines"},
        annual_actual=list(line.get("actual") or []),
        balance_date=(history.get("interim_reference") or {}).get("report_date"),
        share_events=[
            {"event_id": event.get("event_id"), "title": event.get("title"), "date": event.get("event_date")}
            for event in research.get("events") or []
            if event.get("category") in {"dividend", "capital", "shares"}
        ],
        formula_version="annual-agent-v19",
        item_history=list(line.get("comparables") or []),
        research_brief={k: v for k, v in (request.get("research_brief") or {}).items() if k not in {"ts", "version"}},
        kind=line.get("kind"), target=name, events=events, separate=research.get("quantified_adjustments", []),
        rule="每个数值都是完整财年。中期参考不能加到首年。证据不足时先提出补搜问题；补搜结束后仍须给出三年可复算预测。",
    )
    citations = [str(row["period"]) for row in line.get("comparables") or [] if row.get("period")]
    if not citations and line.get("actual") and all(is_finite_number(value) for value in line["actual"]):
        citations = ["历史"]
    if "信用减值" in name:
        material["scope"] = ("未能核实信用成本分子范围时，请用合并信用减值损失直接建模，"
                             "信用成本只用于方向校验。不得另加未经核实的非贷款部分。"
                             "比较上年第四季度和本年第三季度，解释剩余期间水平和季节性。")
    check = remaining_check(line, history["years"][0])
    material["remaining_check"] = check
    if request.get("company_context"):
        material["company_context"] = request["company_context"]
    material["search_rounds"] = request.get("search_rounds", 0)
    material["questions"] = request.get("questions", [])
    version = fingerprint({"card_schema": Card.model_json_schema(), "material": material,
                           "instructions": _CARD_INSTRUCTIONS})
    path = item_dir(root, request["item_id"]) / "forecast.json"

    def validate(card):
        if card.gap.strip() and not card.assumptions:
            if not material.get("final_instruction") and int(request.get("search_rounds") or 0) < 2 and callable(request.get("search")):
                raise _NeedSearch(card.gap.strip())
            raise SchemaError(["须逐年覆盖三个预测期，不能提交空预测"])
        if request.get("live_research") and any(d.direction is None for d in card.assumptions):
            raise SchemaError(["须填写每年自然口径金额的方向 direction"])
        values = amounts(card, line, history, set(events), citations)
        check_remaining(name, check, values[0], card.assumptions[0].reason, card.evidence, events)
        return values

    request["attempts"] = 0
    origin = "cache"
    cached = None
    try:
        cached = load_json(path)
        card = Card.model_validate(cached["card"])
        if cached.get("search_error") or cached["version"] != version or card.gap.strip() and not card.assumptions:
            raise ValueError("材料改变或旧空卡不能复用")
        for event in cached.get("source_events", []):
            events[event["event_id"]] = event
        values = validate(card)
        if len(values) != len(history["years"]):
            raise ValueError("旧缓存没有三年数值")
    except _NeedSearch:
        raise
    except (OSError, ValueError, KeyError, TypeError, SchemaError):
        origin = "agent"
        card, values = _ask_model(request, material, line, history, events, citations, validate)

    limit = card.gap.strip()
    sources = [event for event in events.values() if isinstance(event, dict) and event.get("event_id")]
    line_result = {**line, **card.model_dump(), "values": values, "limit": limit, "source_events": sources}
    payload = {"version": version, "item_id": request["item_id"], "years": history["years"],
               "card": card.model_dump(), "source_events": sources, "line": line_result}
    if material.get("search_error"):
        payload["search_error"] = material["search_error"]
    if cached != payload:
        dump_json(path, payload)
    return {**line_result, "prediction_origin": origin, "attempts": request["attempts"],
            "search_rounds": request.get("search_rounds", 0)}


class _NeedSearch(SchemaError):
    def __init__(self, question: str) -> None:
        self.question = question
        super().__init__([question])


def _ask_model(request, material, line, history, events, citations, validate):
    root = request["run_dir"]
    sec = request["inputs"]["security"]
    name = line["name"]
    box = request["model_box"]
    box["model"] = box.get("model") or build_chat_model()
    deps = SimpleNamespace(company=sec["company"], ticker=sec["ticker"], run_dir=root,
                           segment=name, verbose=False)

    def once(current_events):
        step = StructuredStep(Card, "operating_forecast", name, deps, box["model"], validate,
                              _log_messages, input_evidence={"history": history, "research_brief": material["research_brief"], **current_events})
        prompt = json.dumps(material, ensure_ascii=False)
        agent = Agent(output_type=Card, instructions=_CARD_INSTRUCTIONS)
        card = None
        for attempt in range(3):
            request["attempts"] += 1
            card = step.run(agent, prompt)
            try:
                return card, validate(card)
            except _NeedSearch:
                raise
            except SchemaError as exc:
                if attempt == 2:
                    card = step.repair_business(exc.errors, card)
                    return card, validate(card)
                prompt += f"\n修正草稿 {card.model_dump_json()}，错误 {exc}"
        raise SchemaError(["预测未完成"])

    try:
        return once(events)
    except _NeedSearch as exc:
        question = exc.question
        asked = list(request.get("asked_queries") or [])
        query = f"{sec.get('company') or ''} {name} {question}".strip()
        if query not in asked and callable(request.get("search")):
            request["search_rounds"] = int(request.get("search_rounds") or 0) + 1
            request["asked_queries"] = asked + [query]
            try:
                found = request["search"]({"item_id": name, "name": name, "queries": [query]}) or []
            except Exception as error:
                material["search_error"] = type(error).__name__
                found = []
            extra = {
                str(row["event_id"]): row for row in found
                if isinstance(row, dict) and row.get("event_id") and str(row.get("verified_facts") or "").strip()
            }
            for key, event in extra.items():
                if key in events and events[key] != event:
                    key = f"SUPP-{key}"
                    event = dict(event, event_id=key)
                events[key] = event
            material["events"] = events
        material["search_rounds"] = request.get("search_rounds", 0)
        material["final_instruction"] = "补搜结束，必须依据可核实期间及已有材料完成三个财年，禁止提交空卡。"
        return once(events)


_CARD_INSTRUCTIONS = (
    "你是金融行业分析师，负责为金融企业合并利润表科目构建未来三个完整财年的可复算预测驱动。你对最终采用的建模基准值拥有决定权。\n"
    "【分析师三步推导】\n"
    "1. 定主线：先看历史变化、公告与宏观利率/市场环境，提炼驱动该科目的 1-2 个核心矛盾（禁止机械外推或直接套用机构盈利预测）。\n"
    "2. 做推演：将商业判断转化为逐年可复算假设，明确区分已披露事实与预测假设；无直接原文时坦诚说明按历史或行业常识估算，严禁虚构公告或事件。\n"
    "3. 做自检：结合最新中期/季度实际累计值反推首年隐含剩余期间金额与同比，核对是否符合季节性、拨备节奏及经营常识（中期累计值仅用于检验，严禁叠加到首年）。\n"
    "【建模与口径规则】\n"
    "1. 单位与口径：金额单位亿元，增速/费率/份额填小数（如 3% 填 0.03），首年假设代表完整财年并以最近完整年度为基数。\n"
    "2. 符号统一：收入类科目以正数为主（收入抵减项须填负数）；扣减类科目统一按「费用/支出为正，净收益/拨备转回为负」；direction 填复算后的自然口径金额方向；其他净扣减包含未单列税费、损益和少数股东影响。\n"
    "3. 方法选择（同一科目三年须选同一种方法）：\n"
    "   - 收入科目：可选金额、增速、规模乘费率、成交额乘份额乘费率；采用乘法驱动时，须先按 history.periods 交付完整历史年度 historical_drivers（period 如 2025A），填写业务中文名 scale_label、rate_label，并用 annual_actual 配平（derive 选 rate 或 value 由程序反推）。\n"
    "   - 扣减科目（费用/减值/税费）：仅可选金额或增速。\n"
    "   - 基数为负、接近零或发生正负反转时，一律采用金额法，禁止对负基数套用增速。\n"
    "4. 专项与证据：信用减值区分贷款与非贷款，信用成本仅作辅助校验；若首年隐含剩余期为负（净转回）或大幅偏离上年同期，须在 reason 中给出清晰的业务或拨备解释。"
    "reason 面向读者撰写（直接写公告/研报标题与日期及采用百分比，不出现内部编号或代码字段名）；内部事件键名或 item_history 期间写入 evidence（纯估算可留空）。\n"
    "5. 补搜与交付：若关键参数缺失且本次尚未针对该问题补搜，可将具体检索方向写入 gap 并把 assumptions 留空以触发补搜；补搜结束后必须基于已有数据与合理假设交付全部三个完整财年，严禁提交空预测。"
)


def consolidate(cards: dict, inputs: dict) -> dict:
    years = {}
    ready = cards.get("lines") or []
    expected = cards.get("history_lines") or ready
    complete = (
        ready and len(ready) == len(expected) and not cards.get("gaps")
        and all(len(line.get("values") or []) == len(cards.get("years") or []) for line in ready)
    )
    if complete:
        for i, year in enumerate(cards["years"]):
            bridge = roll_forecast(cards["lines"], i)
            revenue = bridge["revenue_yi"]
            costs = bridge["deductions_yi"]
            profit = bridge["parent_net_profit_yi"]
            ref = inputs.get("consensus_forecast", {}).get(str(year), {})
            row = dict(revenue_yi=revenue, parent_net_profit_yi=profit, deductions_yi=costs,
                       tax_yi=bridge["tax_yi"], minority_yi=bridge["minority_yi"],
                       coverage=ref.get("institution_count", 0))
            for metric, val in (("revenue", revenue), ("parent_net_profit", profit)):
                base = ref.get(metric + "_median_yi")
                row[metric + "_coverage"] = ref.get(metric + "_count", row["coverage"])
                row[metric + "_consensus"] = base
                row[metric + "_difference"] = val - base if is_finite_number(base) else None
                row[metric + "_relative_difference"] = (
                    val / base - 1 if is_finite_number(base) and base > 0 and val >= 0 else None
                )
            years[str(year)] = row
    return {**cards, "annual": years}
