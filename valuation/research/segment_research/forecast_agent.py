"""forecast_agent：只读底稿，作为分析师给出我们的预测。不再检索。"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field
from pydantic_ai import Agent, RunContext

from valuation.research.items.corporate_methods import FORECAST_FIELDS, FX_METHODS, HIST_FIELDS, QTY_METHODS
from valuation.research.segment_research.schema import METHOD_PICK_RULES, SchemaError, require_forecast
from valuation.research.contracts import FALLBACK_METHOD, METHOD_ORDER, canonical_method
from valuation.research.agent_tools import _log, _log_messages
from valuation.research.split.split_plan import is_residual_name
from valuation.shared.env import build_chat_model
from valuation.shared.io import dump_json, exclusive_file_lock, load_json, logs_dir, runtime_dir, safe_segment_filename, segment_artifact, spec_dir
from valuation.research.repair import StructuredStep, fingerprint


class ForecastDraft(BaseModel):
    method: str = Field(
        default="",
        description="预测方法白名单之一。残差由代码指定为收入增速法",
    )
    why_method: str = Field(
        default="",
        description="说明所选方法怎样把分部的经营驱动转成收入。使用回推值或指数时，注明其分析性质。",
    )
    historical_data: dict[str, dict[str, float]] = Field(
        default_factory=dict,
        description="外层是方法字段，内层是年份。收入增速法如 {\"分部收入\": {\"2023A\": 3311}}",
    )
    final_forecast: dict[str, dict[str, float]] = Field(
        description="外层是方法字段，内层是年份。收入增速法如 {\"收入增速\": {\"2026E\": 0.18}}，用小数"
    )
    final_rationale: str = Field(
        description="分主题写给读者的预测理由。每段只写对本次假设有解释力的业务事实、判断或结果。"
    )
    open_gaps: list[str] = Field(
        default_factory=list,
        description="只写影响预测的资料缺口，以及它影响哪年、哪个假设。",
    )
    sources: list[dict[str, str]] = Field(
        default_factory=list,
        description="只列影响判断的来源；每条用 source_title、house、as_of、horizon、summary 键，不要把机构名当键",
    )
    unit_meta: dict[str, Any] = Field(default_factory=dict)


@dataclass
class ForecastDeps:
    company: str
    ticker: str
    segment: str
    brief: dict
    notes_seg: dict
    facts: dict
    method: str = ""
    verbose: bool = True
    run_dir: Path | None = None

    @property
    def label(self) -> str:
        return f"{self.company}（{self.ticker}）/{self.segment}"

    @property
    def forecast_periods(self) -> list[str]:
        return [str(year) for year in (self.facts.get("forecast_periods") or [])]


def _analyst_guidance() -> str:
    return (
        "【分析师三步推导路径】\n"
        "1. 定主线：通读研究笔记的关键发现、排除材料与缺口，识别未来三年驱动本业务增长或拐点的 1-2 个核心商业矛盾，不机械取卖方均值。\n"
        "2. 做推演：将商业判断映射为所选方法的三年可复算假设，讲清首年基数变化及后两年加速或放缓的驱动传导（严格区分已披露事实与预测假设）。\n"
        "3. 做自检：若已有首年季度或半年实际，反推全年预测隐含的剩余期间收入与增速，检验是否符合业务季节性与项目节奏；若趋势明显偏离，须有具体经营变化支撑。"
    )


def _field_map() -> str:
    lines = []
    for method in METHOD_ORDER:
        hist = "、".join(HIST_FIELDS.get(method, ()))
        fcst = "、".join(FORECAST_FIELDS.get(method, ()))
        lines.append(f"{method}：historical_data 写 {hist}；final_forecast 写 {fcst}。")
    return (
        "字段名用销量、单价这些汉字。"
        + "".join(lines)
        + "量价对账：每年 销量×单价/unit_meta.fx = 锁定分部收入。"
        "有搜证的一侧留下，另一侧用收入回推到对得上。"
        "量价、用户单价、门店坪效须自报 unit_meta.fx。"
        "渗透、订单没有 fx。量价增速法的预测年写销量增速、单价增速，用小数。"
    )


def _driver_hint(method: str, hist_need: str) -> str:
    if method in QTY_METHODS:
        return (
            "历史销量×单价/fx 对上已锁定的分部收入。"
            "先用笔记里已实现的量或价；缺的一侧可用锁定收入回推。"
            "指数必须有独立经营依据，不能把收入改名为销量再固定单价为1。unit_meta.fx 自报。"
        )
    if method in FX_METHODS:
        return (
            f"历史驱动（{hist_need}）从笔记的已实现里拆。"
            "有的就用，缺的用锁定收入回推。unit_meta.fx 自报。"
            "笔记没有的，缺口写进 open_gaps。"
        )
    if method != "收入增速法":
        return (
            f"历史驱动（{hist_need}）从笔记的已实现里拆。"
            "有的就用，缺的用锁定收入回推。笔记没有的，缺口写进 open_gaps。"
        )
    return ""


def _forecast_instructions(ctx: RunContext[ForecastDeps]) -> str:
    deps = ctx.deps
    methods = "、".join(METHOD_ORDER)
    if deps.method:
        hist_need = "、".join(HIST_FIELDS.get(deps.method, ()))
        fcst_need = "、".join(FORECAST_FIELDS.get(deps.method, ()))
        extra = _driver_hint(deps.method, hist_need)
        pick = (
            f"预测方法已指定为{deps.method}。"
            f"历史驱动要写：{hist_need}。未来要写：{fcst_need}。{extra}"
        )
    else:
        pick = (
            f"按下面规则自己选方法，写出 method 和 why_method，再按该方法填数。"
            f"方法属于：{methods}。{METHOD_PICK_RULES}"
            f"{_field_map()}"
        )
    return (
        f"你是{deps.label}的分析师。笔记是材料，用锁定分部收入对账。\n"
        f"锁定收入的金额单位为{deps.facts.get('unit') or '亿元'}，量价单位及转换须与该金额币种对应。\n"
        f"{pick}\n"
        "historical_data 只写历史年；预测数字由你根据材料独立判断。\n"
        "缺少独立量价依据时用收入增速法，不能以收入当量指数、等价销量乘固定单价伪装量价模型。"
        "缺失历史不能当作真实零或新增业务；发现此问题须指出上游拆分缺口。\n"
        f"{_analyst_guidance()}"
    )


forecast_agent = Agent(
    output_type=ForecastDraft,
    deps_type=ForecastDeps,
    retries=0,
    instructions=_forecast_instructions,
)


def run_live_forecast(run_dir: Path, segment: str, brief: dict) -> dict:
    from valuation.research.segment_research.brief_agent import _load_segment

    facts, notes_seg = _load_segment(run_dir, segment)
    locked = _forced_method(notes_seg, segment)
    deps = ForecastDeps(
        company=str(facts.get("company") or brief.get("company") or ""),
        ticker=str(facts.get("ticker") or brief.get("ticker") or ""),
        segment=segment,
        method=locked,
        brief=brief,
        notes_seg=notes_seg,
        facts=facts,
        run_dir=run_dir,
    )
    draft = compile_forecast(deps)
    payload = _forecast_payload(deps, draft)
    try:
        card = require_forecast(payload, facts, notes_seg=notes_seg)
    except SchemaError as exc:
        raise SystemExit("分部预测未通过规范表:\n  " + "\n  ".join(exc.errors)) from exc
    card["input_fingerprint"] = _forecast_input_version(facts, notes_seg, brief)
    card["why_method"] = str(draft.why_method or "")
    dump_json(segment_artifact(spec_dir(run_dir), "forecast_notes", segment), card)
    return card


def _forecast_input_version(facts: dict, notes_seg: dict, brief: dict) -> str:
    return fingerprint({
        "facts": {key: facts.get(key) for key in ("ticker", "hist_periods", "forecast_periods", "unit")},
        "segment": {key: notes_seg.get(key) for key in ("name", "parent", "historical_revenue", "data_quality")},
        "brief": brief,
    })


def reuse_forecast(run_dir: Path, segment: str, facts: dict, notes_seg: dict, brief: dict) -> bool:
    path = segment_artifact(spec_dir(run_dir), "forecast_notes", segment)
    try:
        raw = load_json(path)
        if not isinstance(raw, dict) or raw.get("segment") != segment:
            return False
        card = require_forecast(raw, facts, notes_seg=notes_seg)
    except (FileNotFoundError, ValueError, TypeError, AttributeError, SchemaError):
        return False
    historical = raw.get("historical_data")
    if not isinstance(historical, dict) or historical.get("分部收入") != card["historical_data"]["分部收入"]:
        return False
    if raw.get("input_fingerprint") != _forecast_input_version(facts, notes_seg, brief):
        return False
    reason = raw.get("why_method")
    if not isinstance(reason, str):
        return False
    return True


def _forced_method(notes_seg: dict, segment: str) -> str:
    parent = str(notes_seg.get("parent") or "")
    if is_residual_name(segment, parent=parent):
        return FALLBACK_METHOD
    return ""


def compile_forecast(deps: ForecastDeps, *, model=None) -> ForecastDraft:
    chat = model or build_chat_model()
    hint = ""
    step = StructuredStep(ForecastDraft, "segment_research", "forecast", deps, chat,
                          lambda draft: require_forecast(_forecast_payload(deps, draft), deps.facts,
                                                         notes_seg=deps.notes_seg), _log_messages)
    last_errors: list[str] = []
    for attempt in range(1, 4):
        _log(deps, f"[forecast] 写预测 第{attempt}次")
        draft = step.run(forecast_agent, _forecast_user(deps, hint))
        if deps.method:
            draft.method = deps.method
        last_errors = _forecast_try_errors(deps, draft)
        if not last_errors:
            return draft
        _log(deps, "[forecast] 不合法：" + "；".join(last_errors))
        hint = _retry_hint(deps, draft, last_errors)
    return step.repair_business(last_errors or ["写预测失败"], draft)


def _forecast_payload(deps: ForecastDeps, draft: ForecastDraft) -> dict:
    payload = draft.model_dump()
    payload["segment"] = deps.segment
    payload["method"] = deps.method or draft.method
    payload["ts"] = datetime.now().isoformat(timespec="seconds")
    return payload


def _forecast_try_errors(deps: ForecastDeps, draft: ForecastDraft) -> list[str]:
    payload = _forecast_payload(deps, draft)
    try:
        require_forecast(payload, deps.facts, notes_seg=deps.notes_seg)
    except SchemaError as exc:
        return list(exc.errors)
    return []


def _forecast_user(deps: ForecastDeps, hint: str) -> str:
    from valuation.research.segment_research.brief_agent import format_brief_for_forecast

    hist = "、".join(deps.facts["hist_periods"])
    fcst = "、".join(deps.facts["forecast_periods"])
    rev = deps.notes_seg.get("historical_revenue") or {}
    if deps.method:
        hist_need = "、".join(HIST_FIELDS.get(deps.method, ()))
        fcst_need = "、".join(FORECAST_FIELDS.get(deps.method, ()))
        method_line = (
            f"方法已指定：{deps.method}。historical_data 外层写 {hist_need}，"
            f"final_forecast 外层写 {fcst_need}，内层写对应年份。"
        )
    else:
        method_line = (
            "先写 method 和 why_method，再按该方法填 historical_data / final_forecast。"
            f"{_field_map()}"
        )
    text = (
        "请基于以下研究笔记与锁定历史收入，提交 ForecastDraft（增速填小数，如 18% 写 0.18）。\n"
        f"{method_line}\n"
        f"历史年：{hist}  预测年：{fcst}\n"
        f"已锁定分部收入：{json.dumps(rev, ensure_ascii=False)}\n"
        f"历史收入取数方式：{json.dumps(deps.notes_seg.get('data_quality') or {}, ensure_ascii=False)}\n"
        f"{format_brief_for_forecast(deps.brief)}\n"
        "\n【final_rationale 撰写规范（面向投资者，每段围绕一个判断，按以下适用标题分段）】\n"
        "【方法选择】一句话说明测算方法及核心驱动变量。\n"
        "【历史路径】点出决定预测起点的核心变化或最近实际（采用估算值须标明）。\n"
        "【预测依据】从具体经营事实推导出未来量、价或增速假设（事实与假设分句表述）。\n"
        "【卖方看法】简述与主流卖方观点的共识或分歧及原因（详细文献放 sources，缺口放 open_gaps）。\n"
        "【预测结果】用自然语言综述三年预测收入及增速趋势，确保与字段数值和“提速/放缓/持平”表述一致；"
        "基数为负或变号时须说明实际金额变化，勿省略符号。"
    )
    if hint:
        text += hint
    return text


def _retry_hint(deps: ForecastDeps, draft: ForecastDraft, errors: list[str]) -> str:
    method = canonical_method(deps.method or draft.method)
    hist_need = "、".join(HIST_FIELDS.get(method, ())) or "先选白名单方法"
    fcst_need = "、".join(FORECAST_FIELDS.get(method, ())) or "先选白名单方法"
    extra = ""
    if method in QTY_METHODS:
        extra = (
            "字段名是销量、单价。"
            "每年销量×单价/unit_meta.fx 等于锁定分部收入；"
            "有搜证的一侧留下，另一侧用收入回推。unit_meta.fx 自报。"
        )
        if method == "量价增速法":
            extra += "final_forecast 写销量增速、单价增速，用小数。"
    elif method in FX_METHODS:
        extra = "unit_meta.fx 自报，和单位对得上。"
    elif method not in {"", "收入增速法"}:
        extra = "驱动测算对上锁定分部收入。"
    prev_json = json.dumps(draft.model_dump(), ensure_ascii=False)
    return (
        f"上次草稿：{prev_json}\n"
        f"不合法：{'；'.join(errors)}。"
        f"你选了{method}。historical_data 外层只能写 {hist_need}。"
        f"final_forecast 外层只能写 {fcst_need}。{extra}"
    )


def run_live_research(run_dir: Path, segment: str, *, reuse_search: bool = False) -> dict:
    from valuation.research.items.runner import run_item

    result = run_item({
        "kind": "corporate",
        "item_id": segment,
        "name": segment,
        "run_dir": run_dir,
        "reuse_search": reuse_search,
    })
    if result["status"] != "ok":
        raise RuntimeError(result.get("brief", {}).get("limit") or "分部研究未完成")
    return result["forecast"]["card"]
