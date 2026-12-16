"""P/B 独立事件研究阶段。

检索估值日前近 12 个月的公司公告（分红、资本工具、增发/回购、业绩快报/预告）
及机构研报/纪要，严格执行估值日截止过滤，归并去重后写入 pb_research.json。
不依赖任何 PE/DCF/分部研究模块。
"""

from __future__ import annotations

import re
from datetime import date, timedelta
from pathlib import Path
from typing import Any

from valuation.pb.schema import SCHEMA_VERSION
from valuation.shared.io import dump_json, logs_dir

_EVENT_CATEGORIES: tuple[tuple[str, str, tuple[str, ...]], ...] = (
    ("dividend", "common_dividends", ("利润分配", "分红", "派息", "中期分红", "现金股利")),
    ("capital_tool", "other_equity_changes", ("优先股", "永续债", "二级资本债", "无固定期限资本债券", "资本补充")),
    ("share_change", "ending_shares", ("增发", "定增", "配股", "回购", "可转债转股", "股本变动")),
    ("earnings", "common_net_profit", ("业绩快报", "业绩预告", "业绩说明会", "盈利预测", "净利润")),
)


def _extract_date(raw: Any) -> str:
    text = str(raw or "").strip()
    m = re.search(r"(\d{4}-\d{2}-\d{2})", text)
    if m:
        return m.group(1)
    if text.isdigit() and len(text) >= 10:
        from datetime import datetime, timezone
        ts = int(text[:10])
        return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%d")
    return ""


def _extract_items(raw: Any) -> list[dict[str, Any]]:
    if isinstance(raw, list):
        return [x for x in raw if isinstance(x, dict)]
    if isinstance(raw, dict):
        for key in ("data", "items", "records", "list", "hits"):
            val = raw.get(key)
            if isinstance(val, list):
                return [x for x in val if isinstance(x, dict)]
            if isinstance(val, dict):
                for inner in ("items", "list", "records", "data"):
                    if isinstance(val.get(inner), list):
                        return [x for x in val[inner] if isinstance(x, dict)]
    return []


def _classify_event(title: str, snippet: str) -> tuple[str, str]:
    text = f"{title} {snippet}"
    for cat, target, keywords in _EVENT_CATEGORIES:
        if any(kw in text for kw in keywords):
            return cat, target
    return "operating", "common_net_profit"


def _infer_status(title: str, snippet: str) -> str:
    text = f"{title} {snippet}"
    if any(k in text for k in ("取消", "终止", "未获通过")):
        return "cancelled"
    if any(k in text for k in ("实施公告", "已完成", "实施完毕", "派发公告")):
        return "executed"
    if any(k in text for k in ("股东大会决议", "获批", "核准", "通过")):
        return "approved"
    return "proposed"


def _extract_dividend_per_share(text: str) -> float | None:
    """从分红公告文本中提取每股现金股利（元/股，如「每10股派发现金红利X元」或「每股派发现金红利X元」）。"""
    m10 = re.search(r"每\s*10\s*股派发现金(?:红利|股利)?(?:（含税）|\(含税\))?[^0-9]{0,6}(\d+(?:\.\d+)?)\s*元", text)
    if m10:
        return float(m10.group(1)) / 10.0
    m1 = re.search(r"每\s*股派发现金(?:红利|股利)?(?:（含税）|\(含税\))?[^0-9]{0,6}(\d+(?:\.\d+)?)\s*元", text)
    if m1:
        return float(m1.group(1))
    return None


def _sector_research_queries(company: str, sector: str, target_fy: int) -> list[tuple[str, str]]:
    """生成针对金融子行业的公告与研报检索清单 (source_type, query)。"""
    base = [
        ("announcement", f"{company} 利润分配 分红 {target_fy}"),
        ("announcement", f"{company} 优先股 永续债 资本 增发 回购"),
        ("announcement", f"{company} 业绩快报 业绩预告 业绩说明会"),
    ]
    if sector == "bank":
        base.append(("report", f"{company} 净息差 信用成本 分红 ROE {target_fy}"))
    elif sector == "insurance":
        base.append(("report", f"{company} 保险服务 投资收益 OCI 偿付能力 分红 {target_fy}"))
    else:
        base.append(("report", f"{company} 成交额 经纪 投行 净资本 ROE {target_fy}"))
    return base


def run_pb_research(
    *,
    pb_inputs: dict[str, Any],
    run_dir: Path,
    mcp: Any = None,
) -> dict[str, Any]:
    """执行 P/B 事件研究并写入 pb_research.json。"""
    sec = pb_inputs["security"]
    company = sec["company"]
    full_code = sec["canonical_code"]
    sector = sec.get("sector") or "bank"
    valuation_date = pb_inputs["valuation_date"]
    target_fy = int(pb_inputs["target_fiscal_year"])

    as_of_dt = date.fromisoformat(valuation_date[:10])
    start_dt = (as_of_dt - timedelta(days=365)).isoformat()

    latest_interim = pb_inputs.get("latest_interim") or {}
    latest_report_date = str(latest_interim.get("report_date") or "")

    log_root = logs_dir(run_dir) / "mcp" / "pb_research"
    log_root.mkdir(parents=True, exist_ok=True)

    queries = _sector_research_queries(company, sector, target_fy)
    raw_hits: list[dict[str, Any]] = []
    retrieval_errors: list[str] = []

    owns_client = mcp is None
    if owns_client:
        from valuation.comein.comein import ComeinClient
        client_ctx = ComeinClient()
        api = client_ctx.__enter__()
    else:
        client_ctx = None
        api = mcp

    try:
        for idx, (source_type, query) in enumerate(queries, 1):
            qid = f"q{idx:02d}_{source_type}"
            try:
                if source_type == "announcement":
                    args = {"fullCode": full_code, "query": query, "topK": 5}
                    dump_json(log_root / f"{qid}_request.json", args)
                    raw = api.call("searchAnnouncementReport", args)
                    dump_json(log_root / f"{qid}_response.json", raw)
                    for h in _extract_items(raw):
                        raw_hits.append({
                            "source_type": "announcement",
                            "title": str(h.get("title") or "").strip(),
                            "date": _extract_date(h.get("businessTime") or h.get("publishDate")),
                            "institution": company,
                            "url": str(h.get("url") or "").strip(),
                            "pointer": h.get("locations"),
                            "snippet": str(h.get("chunkText") or h.get("viewpoint") or h.get("mainText") or "").strip(),
                        })
                else:
                    args = {
                        "query": query,
                        "filterImage": True,
                        "contentTypes": ["research_report"],
                        "topK": 6,
                        "start_time": start_dt,
                    }
                    dump_json(log_root / f"{qid}_request.json", args)
                    raw = api.search_comein_resource(**args)
                    dump_json(log_root / f"{qid}_response.json", raw)
                    for h in _extract_items(raw):
                        raw_hits.append({
                            "source_type": "report",
                            "title": str(h.get("title") or "").strip(),
                            "date": _extract_date(h.get("businessTime") or h.get("publishDate")),
                            "institution": str(h.get("institutionName") or h.get("author") or "").strip(),
                            "url": str(h.get("url") or h.get("displayUrl") or "").strip(),
                            "pointer": h.get("locations"),
                            "snippet": str(h.get("chunkText") or h.get("viewpoint") or h.get("mainText") or "").strip(),
                        })
            except Exception as exc:
                retrieval_errors.append(f"{qid} 检索失败: {type(exc).__name__}: {exc}")
    finally:
        if client_ctx is not None:
            client_ctx.__exit__(None, None, None)

    # 严格按估值日过滤 + 去重归并
    events: list[dict[str, Any]] = []
    excluded_after_cutoff = 0
    seen_keys: set[tuple[str, str, str]] = set()

    for hit in raw_hits:
        title = hit["title"]
        snippet = hit["snippet"]
        pub_date = hit["date"]
        if not title and not snippet:
            continue
        if pub_date and valuation_date and pub_date > valuation_date:
            excluded_after_cutoff += 1
            continue
        if pub_date and pub_date < start_dt:
            continue

        category, impact_target = _classify_event(title, snippet)
        dedup_key = (category, pub_date[:7], title[:24])
        if dedup_key in seen_keys:
            continue
        seen_keys.add(dedup_key)

        status = _infer_status(title, snippet)
        in_baseline = "actual_reflected" if (
            pub_date and latest_report_date and pub_date <= latest_report_date
        ) else "consensus_or_review"

        quantified_note = ""
        dps = _extract_dividend_per_share(f"{title} {snippet}") if category == "dividend" else None
        if dps is not None:
            quantified_note = f"公告提及每股现金分红 {dps:.4f} 元"

        event_id = f"EVT-{len(events) + 1:03d}"
        events.append({
            "event_id": event_id,
            "scope": "company" if hit["source_type"] == "announcement" else "research",
            "category": category,
            "title": title,
            "event_date": pub_date,
            "first_disclosed_at": pub_date,
            "status": status,
            "applicable_fiscal_year": target_fy,
            "impact_target": impact_target,
            "in_baseline": in_baseline,
            "quantified_impact_yi": None,
            "dividend_per_share_yuan": dps,
            "verified_facts": snippet[:400],
            "formula_and_basis": quantified_note or "作为风险提示或基准核对材料保留，未做无依据的重复调整",
            "source_ref": {
                "source_type": hit["source_type"],
                "institution": hit["institution"],
                "url": hit["url"],
                "pointer": hit["pointer"],
            },
        })

    research_gaps: list[str] = []
    if retrieval_errors and not events:
        research_gaps.extend(retrieval_errors)

    payload = {
        "schema_version": SCHEMA_VERSION,
        "valuation_date": valuation_date,
        "search_window_start": start_dt,
        "target_fiscal_year": target_fy,
        "security": {
            "ticker": sec["ticker"],
            "company": company,
            "sector": sector,
        },
        "retrieval_status": "ok" if not retrieval_errors else ("partial" if events else "failed"),
        "retrieval_errors": retrieval_errors,
        "excluded_after_valuation_date_count": excluded_after_cutoff,
        "events": events,
        "quantified_adjustments": [],
        "qualitative_risks": [
            {
                "event_id": e["event_id"],
                "title": e["title"],
                "category": e["category"],
                "date": e["event_date"],
                "summary": e["verified_facts"][:160],
            }
            for e in events[:8]
        ],
        "research_gaps": research_gaps,
    }
    dump_json(run_dir / "pb_research.json", payload)
    return payload
