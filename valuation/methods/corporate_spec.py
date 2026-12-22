"""装配落盘的 P/E 经营模型输入。"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from valuation.research.dossier_schema import SchemaError as CoverSchemaError, require_summary_notes
from valuation.research.split.schema import require_split
from valuation.research.contracts import SchemaError, require_consensus
from valuation.shared.io import item_dir, load_json, segment_artifact, spec_dir
from valuation.research.split.presentation import (
    other_business,
    row_remark,
    source_files,
    split_logic,
    structure_change,
)
from valuation.shared.houses import short_house_name


def adapt_split(canonical: dict, facts: dict, forecasts: dict | None = None) -> dict[str, Any]:
    hist = list(facts["hist_periods"])
    cards = forecasts or {}
    segs = []
    for seg in canonical["final_segments"]:
        revenue = seg["historical_revenue"]
        card = cards.get(str(seg.get("name") or "").strip()) or {}
        method = str(card.get("method") or card.get("预测方法") or "").strip()
        segs.append(
            {
                "name": seg["name"],
                "parent": str(seg.get("parent") or "").strip(),
                "method": method,
                "hist_revenue": [revenue[year] for year in hist],
                "unit": canonical.get("revenue_unit") or "亿元",
                "note": row_remark(seg, hist),
            }
        )
    return {
        "company": canonical.get("company"),
        "ticker": canonical.get("ticker"),
        "hist_periods": hist,
        "official_parents": [
            str(name).strip() for name in (canonical.get("official_parents") or []) if str(name).strip()
        ],
        "final_segments": segs,
        "split_logic": split_logic(canonical),
        "structure_change": structure_change(canonical, facts),
        "other_note": other_business(canonical, facts),
        "source_files": source_files(canonical),
    }


def adapt_consensus(canonical: dict, facts: dict) -> dict[str, Any]:
    fcst = list(facts["forecast_periods"])
    houses = []
    for item in canonical.get("institution_estimates") or []:
        estimates = item.get("estimates") or {}
        houses.append(
            {
                "name": short_house_name(item.get("institution")),
                "published": item.get("report_date"),
                "revenue": [
                    (estimates.get(year) or {}).get("revenue") for year in fcst
                ],
            }
        )
    if not houses:
        for item in canonical.get("provider_aggregates") or []:
            estimates = item.get("estimates") or item.get("values") or {}
            houses.append(
                {
                    "name": short_house_name(item.get("provider") or "提供方聚合"),
                    "published": item.get("as_of_date") or item.get("report_date"),
                    "revenue": [
                        (estimates.get(year) or {}).get("revenue") for year in fcst
                    ],
                }
            )
    from valuation.shared.markets import is_foreign
    if is_foreign(facts) and canonical.get("revenue_unit") != facts.get("unit"):
        for house in houses:
            house["revenue"] = [None for _ in fcst]
    result = {
        "company": canonical.get("company"),
        "ticker": canonical.get("ticker"),
        "forecast_periods": fcst,
        "as_of_date": canonical.get("as_of_date"),
        "institutions": houses,
        "coverage": canonical.get("coverage_status"),
        "revenue_scope": canonical.get("revenue_scope"),
    }
    revenue_gap = any("收入币种" in gap or "机构营收换算汇率" in gap
                      for gap in canonical.get("open_gaps") or [])
    converted = any((estimate.get("revenue_source") or {}).get("fx")
                    for item in canonical.get("institution_estimates") or []
                    for estimate in (item.get("estimates") or {}).values())
    if is_foreign(facts) or converted or revenue_gap:
        notes = [f"收入单位：{canonical.get('revenue_unit')}"]
        if revenue_gap:
            notes.append("部分机构营收因币种或汇率缺失未写入")
        for item in canonical.get("institution_estimates") or []:
            for year, estimate in (item.get("estimates") or {}).items():
                source = estimate.get("revenue_source") or {}
                fx = source.get("fx")
                if fx:
                    note = f"{fx['date']}：1 {fx['base']}={fx['rate']:.6f} {fx['quote']}（{fx['source']}）"
                    if note not in notes:
                        notes.append(note)
                if source.get("report_date") and source["report_date"] != item.get("report_date"):
                    notes.append(f"{short_house_name(item.get('institution'))} {year}采用{source['report_date']}报告")
        result["revenue_note"] = "；".join(notes)
    return result

def load_spec(run_dir: Path, *, require_notes: bool = False, load_dcf: bool = True) -> dict:
    root = spec_dir(run_dir)
    facts = load_json(root / "facts.json")
    try:
        split_notes = require_split(
            load_json(root / "segment_split_notes.json"), facts, require_method=False
        )
        consensus = require_consensus(load_json(root / "consensus_estimates.json"), facts)
    except SchemaError as exc:
        raise SystemExit("spec 未通过规范表校验:\n  " + "\n  ".join(exc.errors)) from exc
    forecasts = {}
    missing: list[str] = []
    empty_method: list[str] = []
    for seg in split_notes.get("final_segments") or []:
        name = str(seg.get("name") or "").strip()
        if not name:
            continue
        path = segment_artifact(root, "forecast_notes", name)
        if not path.is_file():
            missing.append(name)
            continue
        card = load_json(path)
        forecasts[name] = card
        if not str(card.get("method") or card.get("预测方法") or "").strip():
            empty_method.append(name)
    if missing:
        raise SystemExit("缺少分部预测卡：" + "、".join(missing))
    if empty_method:
        raise SystemExit("预测卡没有方法：" + "、".join(empty_method))
    split = adapt_split(split_notes, facts, forecasts)
    cost = load_json(item_dir(root, "cost") / "forecast.json")
    from valuation.shared.markets import is_foreign
    if is_foreign(facts):
        from valuation.forecast.corporate.operating_cost.schema import require_cost
        cost = require_cost(cost, facts)
    comps = load_json(root / "comps_spec.json")
    from valuation.methods.pe.peer_valuation.judgment import model_pe_errors
    errors = model_pe_errors(comps, required=True)
    if errors:
        raise ValueError("；".join(errors))
    info_path = root / "company_info.json"
    spec = {
        "facts": facts,
        "company_info": load_json(info_path) if info_path.is_file() else {},
        "split": split,
        "split_notes": split_notes,
        "consensus": adapt_consensus(consensus, facts),
        "consensus_canonical": consensus,
        "cost": cost,
        "comps": comps,
        "forecasts": forecasts,
    }
    if require_notes:
        notes_path = root / "summary_notes.json"
        if not notes_path.exists():
            raise FileNotFoundError(
                f"缺 summary_notes.json：先跑 research_dossier，或改封面后再 --rebuild-only。"
                f"路径 {notes_path}"
            )
        try:
            spec["summary_notes"] = require_summary_notes(load_json(notes_path))
        except CoverSchemaError as exc:
            raise SystemExit("summary_notes 未通过校验:\n  " + "\n  ".join(exc.errors)) from exc
    dcf_path = root / "dcf_inputs.json"
    if load_dcf and dcf_path.is_file():
        from valuation.methods.dcf.calculate import calculate_dcf
        spec["dcf_inputs"] = load_json(dcf_path)
        state_path = root / "run_state.json"
        if state_path.is_file() and load_json(state_path).get("dcf_enabled") is False:
            spec["dcf_inputs"] = {**spec["dcf_inputs"], "enabled": False}
        spec["dcf"] = calculate_dcf(spec, spec["dcf_inputs"])
    return spec
