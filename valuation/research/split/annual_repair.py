"""Propose evidenced changes to a locked split plan after historical fill fails."""

from __future__ import annotations

from valuation.shared.io import evidence_dir

import re
from pathlib import Path

from valuation.research.agent_tools import _biz_date, _items
from valuation.research.split.schema import REVENUE_SCOPE
from valuation.research.contracts import SchemaError
from valuation.research.split.split_plan import (
    annual_parent_rows, has_company_residual, missing_parent_years, money_sum, official_row_amount, same_money,
)
from valuation.shared.env import build_chat_model
from valuation.shared.io import dump_json, load_json, logs_dir, runtime_dir
from valuation.research.repair import RepairRequest, fingerprint, repair_artifact

MAPPING_READY = 75


def mapping_proposal_path(run_dir: Path) -> Path:
    return runtime_dir(run_dir) / "repair" / "historical_fill" / "pending_mapping.json"


def propose_annual_mapping(run_dir: Path, facts: dict, plan: dict, official: dict, gaps: dict,
                           hits: list[dict], error: SchemaError, *, model=None) -> None:
    root = mapping_proposal_path(run_dir).parent
    evidence = _issuer_disclosures(run_dir, facts, hits)
    if not evidence:
        dump_json(root / "missing_disclosure.json", {
            "target": "split_plan", "recovery_stage": "historical_fill", "errors": error.errors,
            "missing_parents": gaps, "required_evidence": "发行人有关各缺失年度口径对应、重述或零收入的披露",
        })
        raise error
    request = RepairRequest(
        run_dir, "historical_fill", "split_plan", str(facts.get("ticker") or ""), str(facts.get("company") or ""),
        inputs={"plan": plan, "missing_parents": gaps, "official_rows": official["rows"],
                "hist_periods": facts["hist_periods"], "company_revenue": facts["income"][REVENUE_SCOPE],
                "disclosure_version": fingerprint(evidence)},
        rules=("提交完整原计划，仅可在 annual_parent_mapping 末尾新增映射。"
               "每项须填 parent、year、source_rows、evidence、source_ref 和 quote。quote 须逐字引用所提供的发行人披露，"
               "说明该年度源行与目标父项的等价、重述或归并关系，须含年度及各行名称。"
               "只有披露明确为零时才可填 disclosed_zero=true 且 source_rows 为空。每个原始行只可在同年计入一次。"),
        evidence=evidence,
    )

    def validate(candidate, decision):
        return _validate_mapping(candidate, decision.evidence_refs, request, facts, plan, official, gaps)

    candidate = repair_artifact(request, model=model or build_chat_model(), errors=error.errors, draft=plan,
                                original_responses=[], validate=validate)
    dump_json(mapping_proposal_path(run_dir), {
        "original_plan": plan, "original_version": fingerprint(plan), "candidate": candidate,
        "facts_version": fingerprint(facts), "recovery_stage": "historical_fill",
    })
    print("historical_fill: 已提交有披露依据的年度映射候选", flush=True)
    raise SystemExit(MAPPING_READY)


def _issuer_disclosures(run_dir: Path, facts: dict, hits: list[dict]) -> dict:
    company = str(facts.get("company") or "").removesuffix("-W")
    if not company:
        return {}
    cutoff = str(facts.get("as_of") or "")[:10]
    issuer_hits = [hit for hit in hits if hit.get("institution") in {company, facts.get("company")}]
    # The DCF announcement tool is already scoped to the issuer's full code.
    dcf = evidence_dir(run_dir) / "dcf"
    code = str(facts.get("full_code") or facts.get("ticker") or "").casefold()
    for path in sorted(dcf.glob("*_response.json")):
        try:
            request = load_json(path.with_name(path.name.replace("_response.json", "_request.json")))
            if isinstance(request, dict) and request.get("tool") == "searchAnnouncementReport":
                request = request.get("arguments")
            if not isinstance(request, dict) or str(request.get("fullCode") or "").casefold() != code:
                continue
            response = load_json(path)
        except (OSError, ValueError):
            continue
        for hit in _items(response):
            if isinstance(hit, dict):
                issuer_hits.append({"title": hit.get("title"), "pointer": hit.get("url"),
                                    "snippet": hit.get("chunkText") or hit.get("viewpoint"),
                                    "date": _biz_date(hit.get("businessTime") or hit.get("publishDate"))})
    evidence = {}
    for hit in issuer_hits:
        title, snippet = str(hit.get("title") or ""), str(hit.get("snippet") or "")
        published = str(hit.get("date") or "")[:10]
        if published and cutoff and published > cutoff:
            continue
        if re.search(r"年度报告|年报|年度业绩|分部重述|annual report|annual results", title, re.I) and snippet:
            doc = {"title": title, "pointer": hit.get("pointer"), "snippet": snippet, "date": published}
            evidence[f"disclosure:{fingerprint(doc)[:16]}"] = doc
    return evidence


def _validate_mapping(candidate: dict, refs: list[str], request: RepairRequest, facts: dict, plan: dict,
                      official: dict, gaps: dict) -> dict:
    key = "annual_parent_mapping"
    if {name: value for name, value in candidate.items() if name != key} != {
        name: value for name, value in plan.items() if name != key
    }:
        raise SchemaError(["年度映射修复只允许新增 annual_parent_mapping，不得改动拆分计划其他字段"])
    old = plan.get(key) or []
    new = candidate.get(key)
    if not isinstance(new, list) or len(new) <= len(old) or new[:len(old)] != old:
        raise SchemaError(["候选须保留已有逐年映射并新增有证据的条目"])
    periods, parents = facts["hist_periods"], plan["official_parents"]
    rows = annual_parent_rows(official["rows"], periods, parents, new)
    touched = set()
    for item in new[len(old):]:
        if "comparative_amount" in item or item.get("prelisting_zero"):
            raise SchemaError(["官方比较金额和首次列示前置零须从已核实的年度映射输入"])
        parent, year, names = item["parent"], item["year"], item["source_rows"]
        if year not in gaps.get(parent, []):
            raise SchemaError([f"{year} {parent} 不属于本次缺失的年度口径"])
        ref, quote = item.get("source_ref"), item.get("quote")
        if (not isinstance(ref, str) or ref not in refs or ref not in request.evidence
                or not isinstance(quote, str) or quote not in request.evidence[ref]["snippet"]
                or any(term not in quote for term in (year[:4], parent, *names))):
            raise SchemaError([f"{year} {parent} 缺少可回查的发行人同口径原文"])
        if names:
            relation = r"同一口径|同口径|原名|更名|改称|重述|重列|重分类|由.{0,120}组成|restated|renamed|reclassified"
        else:
            relation = r"零收入|无收入|收入[为是：: ]*0(?![.\d])|no revenue|zero revenue"
        if not re.search(relation, quote, re.I):
            raise SchemaError([f"{year} {parent} 原文未明确说明口径关系或零收入"])
        touched.add(year)
    remaining = missing_parent_years(rows, sorted(touched), parents)
    if remaining:
        raise SchemaError([f"所修年度仍缺父项，无法对账：{remaining}"])
    residual = has_company_residual(plan["segments"], parents)
    for year in sorted(touched):
        amounts = [official_row_amount(rows, year, parent) for parent in parents]
        total = money_sum(amounts)
        reported = facts["income"][REVENUE_SCOPE][periods.index(year)]
        if not same_money(total, reported) and (not residual or total > reported):
            raise SchemaError([f"{year} 映射后的年报父项合计 {total} 无法对账至 {reported}"])
    return candidate
