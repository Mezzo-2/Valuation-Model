"""主营业务拆分规范及旧字段兼容。"""

from __future__ import annotations

from typing import Any

from valuation.research.contracts import METHODS, REVENUE_SCOPE, SchemaError, _is_number, canonical_method, t_recon

QUALITY = frozenset({"直接披露", "有据可查", "行业推算", "推算", "倒推", "兜底", "前置零"})
FILL_METHODS = frozenset({"官方抄录", "卖方抄录", "残差倒推", "结构推算"})
SPLIT_CALIBERS = frozenset({"official", "sellside", "spec_mix"})
EXPLAIN_KEYS = ("拆分逻辑", "结构变化", "其他业务说明", "来源文件")


def unsupported_zero_history(seg: dict, periods: list[str]) -> bool:
    """全历史兜底零是缺数据占位，不能作为独立预测业务。真实披露零不在此列。"""
    revenue = seg.get("historical_revenue") or {}
    quality = seg.get("data_quality") or {}
    return bool(periods) and all(
        _is_number(revenue.get(year)) and revenue[year] == 0
        and quality.get(year) == "兜底"
        for year in periods
    )


def require_split(payload: dict, facts: dict, *, require_method: bool = False) -> dict:
    canonical = normalize_split(payload, facts)
    errors = validate_split(canonical, facts, require_method=require_method)
    if errors:
        raise SchemaError(errors)
    return canonical


def normalize_split(raw: dict, facts: dict) -> dict:
    hist = list(facts["hist_periods"])
    segs_in = list(raw.get("final_segments") or [])
    if segs_in and _is_canonical_seg(segs_in[0]):
        segs = [_fill_canonical_seg(seg, hist, facts) for seg in segs_in]
        expl = dict(raw.get("split_explanation") or {})
    else:
        segs = [_upgrade_legacy_seg(seg, hist, facts) for seg in segs_in]
        expl = {
            "拆分逻辑": str(raw.get("split_logic") or ""),
            "结构变化": str(raw.get("structure_change") or raw.get("hist_data_note") or ""),
            "其他业务说明": str(raw.get("other_note") or ""),
            "来源文件": _legacy_sources_text(raw.get("sources")),
        }
    # 老卡保留兼容；新工作簿以四个清晰标题呈现。
    if "结构变化" not in expl:
        expl["结构变化"] = str(expl.get("历史数据说明") or "由历史收入计算")
    if "来源文件" not in expl:
        expl["来源文件"] = str(expl.get("主要来源") or _legacy_sources_text(raw.get("sources")) or "见来源清单")
    sources = raw.get("sources")
    if not isinstance(sources, list):
        sources = [
            {
                "source_id": "S1",
                "source_tool": "fixture",
                "source_title": "历史拆分来源",
                "summary": expl.get("来源文件") or "未单列来源",
                "segments_identified": [seg["name"] for seg in segs],
            }
        ]
        for seg in segs:
            seg["source_refs"] = ["S1"]
    official_parents = [
        str(name).strip() for name in (raw.get("official_parents") or []) if str(name).strip()
    ]
    if not official_parents:
        seen: list[str] = []
        for seg in segs:
            parent = str(seg.get("parent") or "").strip()
            if parent and parent not in seen:
                seen.append(parent)
        official_parents = seen
    return {
        "company": raw.get("company") or facts.get("company"),
        "ticker": raw.get("ticker") or facts.get("ticker"),
        "ts": raw.get("ts") or facts.get("as_of") or "",
        "historical_periods": list(raw.get("historical_periods") or raw.get("hist_periods") or hist),
        "revenue_unit": raw.get("revenue_unit") or facts.get("unit") or "亿元",
        "revenue_scope": raw.get("revenue_scope") or REVENUE_SCOPE,
        "split_caliber": raw.get("split_caliber") or "official",
        "fill_method": raw.get("fill_method") or "官方抄录",
        "official_parents": official_parents,
        "final_segments": segs,
        "split_explanation": {key: str(expl.get(key) or "") for key in EXPLAIN_KEYS},
        "final_rationale": str(raw.get("final_rationale") or expl.get("拆分逻辑") or ""),
        "sources": sources,
    }


def validate_split(payload: dict, facts: dict, *, require_method: bool = False) -> list[str]:
    errors: list[str] = []
    hist = list(facts["hist_periods"])
    if list(payload.get("historical_periods") or []) != hist:
        errors.append(f"historical_periods {payload.get('historical_periods')} != facts {hist}")
    if payload.get("revenue_scope") != REVENUE_SCOPE:
        errors.append(f"revenue_scope 必须是 {REVENUE_SCOPE}，实际 {payload.get('revenue_scope')}")
    if payload.get("revenue_unit") not in {None, "亿元", facts.get("unit")}:
        errors.append(f"revenue_unit 必须与事实单位一致，实际 {payload.get('revenue_unit')}")
    if payload.get("split_caliber") not in SPLIT_CALIBERS:
        errors.append(f"split_caliber 非法: {payload.get('split_caliber')}")
    if payload.get("fill_method") not in FILL_METHODS:
        errors.append(f"fill_method 非法: {payload.get('fill_method')}（这是历史填数方法，不是预测方法）")
    segs = payload.get("final_segments") or []
    if not segs:
        errors.append("final_segments 至少一个分部")
    source_ids = {str(item.get("source_id") or "") for item in payload.get("sources") or [] if isinstance(item, dict)}
    names = [str(seg.get("name") or "").strip() for seg in segs]
    if names and len(names) != len(set(names)):
        errors.append("分部名称重复")
    revenue = facts["income"][REVENUE_SCOPE]
    for seg in segs:
        name = str(seg.get("name") or "").strip()
        if unsupported_zero_history(seg, hist):
            errors.append(f"{name} 历史全为兜底零，须补齐证据或退回年报父项，不能进入预测")
        method = canonical_method(seg.get("预测方法") or "")
        if require_method:
            if method not in METHODS:
                errors.append(f"{name or '?'} 预测方法不在白名单: {method}")
        elif method and method not in METHODS:
            errors.append(f"{name or '?'} 预测方法不在白名单: {method}")
    for i, year in enumerate(hist):
        total = 0.0
        for seg in segs:
            name = str(seg.get("name") or "").strip()
            hist_rev = seg.get("historical_revenue") or {}
            if year not in hist_rev or not _is_number(hist_rev[year]):
                errors.append(f"{name} 缺少 {year} historical_revenue")
                continue
            amount = float(hist_rev[year])
            total += amount
            quality = (seg.get("data_quality") or {}).get(year)
            if quality not in QUALITY:
                errors.append(f"{name} {year} data_quality 非法: {quality}")
            for ref in seg.get("source_refs") or []:
                if str(ref) not in source_ids:
                    errors.append(f"{name} source_refs 无法回指 {ref}")
            note = str(seg.get("note") or "")
            if not note.startswith("["):
                errors.append(f"{name} note 须以质量标签开头")
        if _is_number(revenue[i]):
            reported = float(revenue[i])
            if abs(total - reported) > t_recon(reported):
                errors.append(
                    f"{year} 分部加总 {total} 对不上 {REVENUE_SCOPE} {reported}（容差 {t_recon(reported)}）"
                )
    expl = payload.get("split_explanation") or {}
    for key in EXPLAIN_KEYS:
        if not str(expl.get(key) or "").strip():
            errors.append(f"split_explanation 缺 {key}")
    if not str(payload.get("final_rationale") or "").strip():
        errors.append("缺 final_rationale")
    if not source_ids:
        errors.append("sources 不能为空")
    return errors


def _is_canonical_seg(seg: dict) -> bool:
    return isinstance(seg.get("historical_revenue"), dict)


def _fill_canonical_seg(seg: dict, hist: list[str], facts: dict) -> dict:
    revenue = dict(seg.get("historical_revenue") or {})
    quality = dict(seg.get("data_quality") or {})
    last = hist[-1]
    reported = facts["income"][REVENUE_SCOPE]
    last_rev = revenue.get(last)
    last_total = reported[-1] if reported else None
    share = None
    if _is_number(last_rev) and _is_number(last_total) and float(last_total) != 0:
        share = float(last_rev) / float(last_total)
    raw_method = str(seg.get("预测方法") or seg.get("method") or "").strip()
    return {
        "name": seg["name"],
        "parent": str(seg.get("parent") or "").strip(),
        "预测方法": canonical_method(raw_method) if raw_method else "",
        "historical_revenue": revenue,
        "data_quality": quality,
        **({"historical_basis": dict(seg["historical_basis"])} if isinstance(seg.get("historical_basis"), dict) else {}),
        "source_refs": list(seg.get("source_refs") or []),
        "revenue_share_latest": seg.get("revenue_share_latest", share),
        "note": seg.get("note") or "",
    }


def _upgrade_legacy_seg(seg: dict, hist: list[str], facts: dict) -> dict:
    values = list(seg.get("hist_revenue") or [])
    revenue = {year: values[i] for i, year in enumerate(hist) if i < len(values)}
    tag = _strip_tag(seg.get("quality") or seg.get("note") or "")
    quality = {year: tag or "有据可查" for year in hist}
    reported = facts["income"][REVENUE_SCOPE]
    last_rev = revenue.get(hist[-1]) if hist else None
    share = None
    if _is_number(last_rev) and reported and _is_number(reported[-1]) and float(reported[-1]) != 0:
        share = float(last_rev) / float(reported[-1])
    note = str(seg.get("note") or "")
    if note and not note.startswith("["):
        note = f"[{tag or '有据可查'}] {note}"
    raw_method = str(seg.get("预测方法") or seg.get("method") or "").strip()
    return {
        "name": seg["name"],
        "parent": str(seg.get("parent") or "").strip(),
        "预测方法": canonical_method(raw_method) if raw_method else "",
        "historical_revenue": revenue,
        "data_quality": quality,
        "source_refs": list(seg.get("source_refs") or ["S1"]),
        "revenue_share_latest": share,
        "note": note,
    }


def _legacy_sources_text(sources: Any) -> str:
    if isinstance(sources, str):
        return sources
    if isinstance(sources, list):
        parts = []
        for item in sources:
            if isinstance(item, dict):
                parts.append(str(item.get("source_title") or item.get("summary") or ""))
            else:
                parts.append(str(item))
        return "；".join(p for p in parts if p)
    return ""


def _strip_tag(text: str) -> str:
    text = str(text).strip()
    if text.startswith("[") and "]" in text:
        return text[1 : text.index("]")]
    return text
