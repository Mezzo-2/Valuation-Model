"""金融企业经营与权益事件研究。

检索估值日前近 12 个月的公司公告（分红、资本工具、增发/回购、业绩快报/预告）
及机构研报/纪要，严格执行估值日截止过滤，归并去重后写入 pb_research.json。
不依赖任何 PE/DCF/分部研究模块。
"""

from __future__ import annotations

from valuation.shared.io import evidence_dir

import re
import time

import httpx
from datetime import date, timedelta
from pathlib import Path
from typing import Any

from valuation.forecast.financial.schema import SCHEMA_VERSION
from valuation.shared.io import dump_json, load_json, logs_dir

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


_BODY_KEYS = ("chunkText", "viewpoint", "mainText", "snippet", "text")


def announcement_excerpt(row: dict, focus: str = "", limit: int = 1200) -> str:
    """取公告正文。命中科目时保留该段及上下文，只有标题不算正文。"""
    bodies = [str(row.get(key)).strip() for key in _BODY_KEYS if str(row.get(key) or "").strip()]
    if not bodies:
        return ""
    title = str(row.get("title") or "").strip()
    focus = focus.strip()
    if focus:
        hit = next((body for body in bodies if focus in body and body != title), "")
        if not hit:
            return ""
        at = hit.find(focus)
        start = max(0, at - limit // 4)
        return hit[start:start + limit]
    body = max(bodies, key=len)
    if body == title:
        return ""
    return body[:limit]


def _extract_items(raw: Any) -> list[dict[str, Any]]:
    if isinstance(raw, list):
        return [x for x in raw if isinstance(x, dict)]
    if isinstance(raw, dict):
        for key in ("data", "items", "records", "list", "hits"):
            val = raw.get(key)
            if isinstance(val, list):
                return [x for x in val if isinstance(x, dict)]
            if isinstance(val, dict):
                for inner in ("items", "list", "records", "data", "hits"):
                    if isinstance(val.get(inner), list):
                        return [x for x in val[inner] if isinstance(x, dict)]
    return []


def _classify_event(title: str, snippet: str) -> tuple[str, str]:
    text = f"{title} {snippet}"
    for cat, target, keywords in _EVENT_CATEGORIES:
        if any(kw in text for kw in keywords):
            return cat, target
    return "operating", "common_net_profit"


_FUTURE_ACTION = re.compile(r"(将|拟|计划|预计|待)[^。；]{0,40}(实施|派发|发放|发布)")
_DONE_ACTION = re.compile(r"已(经)?(实施|派发|完成)|实施完毕")


def _infer_status(title: str, snippet: str) -> str:
    """完整句子里的未来安排和否定优先于关键词。将发布实施公告不是已经派发。"""
    text = f"{title} {snippet}"
    if any(k in text for k in ("取消", "终止", "未获通过", "否决", "不再实施")):
        return "cancelled"
    future = _FUTURE_ACTION.search(text)
    done = _DONE_ACTION.search(text)
    if future and not done:
        if any(k in text for k in ("股东大会决议", "获批", "核准", "审议通过", "已批准")):
            return "approved"
        return "proposed"
    if done or any(k in text for k in ("实施公告", "派发公告", "已完成")):
        return "executed"
    if any(k in text for k in ("股东大会决议", "获批", "核准", "审议通过")):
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
    """收集分红、股本和业绩等公司事件。行业标签不生成业务检索清单。"""
    del sector
    return [
        ("announcement", f"{company} 利润分配 分红 {target_fy}"),
        ("announcement", f"{company} 增发 回购 股本变动"),
        ("announcement", f"{company} 业绩快报 业绩预告 业绩说明会"),
        ("report", f"{company} 经营情况 年度业绩 {target_fy}"),
    ]


def _query(api, source: str, args: dict, root: Path, qid: str, cutoff: str):
    """仅重试临时错误，续跑复用同一截止日和查询条件下的成功结果。"""
    request = root / f"{qid}_request.json"
    response = root / f"{qid}_response.json"
    stamp = root / f"{qid}_complete.json"
    identity = {"cutoff": cutoff, "args": args}
    try:
        if load_json(stamp) == identity:
            saved = load_json(response)
            if _usable_search(saved):
                return saved
    except (OSError, ValueError):
        pass
    dump_json(request, args)
    dump_json(stamp, {})
    for attempt in range(3):
        try:
            raw = (api.call("searchAnnouncementReport", args) if source == "announcement"
                   else api.search_comein_resource(**args))
        except (TimeoutError, httpx.TimeoutException, httpx.NetworkError, httpx.HTTPStatusError) as exc:
            if isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code not in (429, 500, 502, 503, 504):
                raise
            if attempt == 2:
                raise
            dump_json(root / f"{qid}_retry_{attempt + 1}.json",
                      {"type": type(exc).__name__, "wait_seconds": attempt + 1})
            time.sleep(attempt + 1)
            continue
        dump_json(response, raw)
        dump_json(stamp, identity if _usable_search(raw) else {})
        return raw


_STATUS_RANK = {"proposed": 1, "approved": 2, "executed": 3, "cancelled": 4}
_INTERIM_MARKS = ("中期", "半年度", "中报", "中報", "半年报", "半年報")


def dividend_period(text: str) -> str:
    if any(word in text for word in _INTERIM_MARKS):
        return "interim"
    if any(word in text for word in ("末期", "年终", "年終")):
        return "final"
    if any(word in text for word in ("年度", "全年")):
        return "annual"
    return "unspecified"


def dividend_year(text: str) -> str:
    found = re.findall(r"20\d{2}", text)
    return found[0] if found else ""


def _usable_search(raw: Any) -> bool:
    if raw in (None, "", [], {}):
        return False
    if isinstance(raw, list):
        return bool(raw)
    if isinstance(raw, dict):
        if raw.get("error"):
            return False
        lists = [raw.get(key) for key in ("hits", "data", "results") if key in raw]
        if lists and all(item in (None, [], {}) for item in lists):
            return False
    return True


def merge_events(
    raw_hits: list[dict[str, Any]],
    *,
    valuation_date: str,
    start_dt: str,
    latest_report_date: str,
    target_fy: int,
) -> tuple[list[dict[str, Any]], int]:
    """同一方案的多个片段合成一个事件，时间线保留，结论取估值日能确认的最新进度。"""
    grouped: dict[tuple, dict[str, Any]] = {}
    excluded_after_cutoff = 0
    for hit in raw_hits:
        title = hit["title"]
        snippet = hit["snippet"]
        pub_date = hit["date"]
        if not pub_date or not (title or snippet):
            continue
        if valuation_date and pub_date > valuation_date:
            excluded_after_cutoff += 1
            continue
        if pub_date < start_dt:
            continue
        category, impact_target = _classify_event(title, snippet)
        text = f"{title} {snippet}"
        dps = _extract_dividend_per_share(text) if category == "dividend" else None
        kind = dividend_period(text) if category == "dividend" else ""
        year_text = dividend_year(text) if category == "dividend" else ""
        applicable_year = int(year_text) if year_text else target_fy
        if dps is not None:
            key = (category, "dividend", kind, year_text, round(dps, 4))
        else:
            key = (category, "title", re.sub(r"\s+", "", title)[:40])
        status = _infer_status(title, snippet)
        item = grouped.get(key)
        fragment = {"date": pub_date, "title": title, "status": status, "snippet": snippet[:400]}
        if item is None:
            grouped[key] = {
                "category": category,
                "impact_target": impact_target,
                "title": title,
                "event_date": pub_date,
                "first_disclosed_at": pub_date,
                "status": status,
                "dividend_per_share_yuan": dps,
                "applicable_fiscal_year": applicable_year,
                "fragments": [fragment],
                "source_ref": {
                    "source_type": hit["source_type"],
                    "institution": hit["institution"],
                    "url": hit["url"],
                    "pointer": hit["pointer"],
                },
                "scope": "company" if hit["source_type"] == "announcement" else "research",
            }
            continue
        item["fragments"].append(fragment)
        if pub_date < item["first_disclosed_at"]:
            item["first_disclosed_at"] = pub_date
        if pub_date >= item["event_date"] and _STATUS_RANK[status] >= _STATUS_RANK[item["status"]]:
            item["event_date"] = pub_date
            item["status"] = status
            item["title"] = title
    events = []
    for item in grouped.values():
        dps = item["dividend_per_share_yuan"]
        note = f"公告提及每股现金分红 {dps:.4f} 元" if dps is not None else "作为风险提示或基准核对材料保留，未做无依据的重复调整"
        if len(item["fragments"]) > 1:
            note += f"；{len(item['fragments'])} 个片段归并为同一事项"
        in_baseline = "actual_reflected" if (
            item["event_date"] and latest_report_date and item["event_date"] <= latest_report_date
        ) else "consensus_or_review"
        events.append({
            "event_id": f"EVT-{len(events) + 1:03d}",
            "scope": item["scope"],
            "category": item["category"],
            "title": item["title"],
            "event_date": item["event_date"],
            "first_disclosed_at": item["first_disclosed_at"],
            "status": item["status"],
            "applicable_fiscal_year": item.get("applicable_fiscal_year", target_fy),
            "impact_target": item["impact_target"],
            "in_baseline": in_baseline,
            "quantified_impact_yi": None,
            "dividend_per_share_yuan": dps,
            "verified_facts": item["fragments"][-1]["snippet"],
            "formula_and_basis": note,
            "timeline": item["fragments"],
            "source_ref": item["source_ref"],
        })
    events.sort(key=lambda row: (row["event_date"], row["event_id"]))
    for index, row in enumerate(events, 1):
        row["event_id"] = f"EVT-{index:03d}"
    return events, excluded_after_cutoff


def search_item_announcements(api, valuation_date: str, root: Path):
    """按科目补搜公告。空结果和失败不写入成功缓存，下次仍会再查。"""

    def search(payload: dict) -> list[dict]:
        if api is None:
            from valuation.comein.comein import ComeinClient
            with ComeinClient() as client:
                return search_item_announcements(client, valuation_date, root)(payload)
        root.mkdir(parents=True, exist_ok=True)
        found = []
        for index, query in enumerate(payload.get("queries") or []):
            try:
                raw = _query(
                    api, "announcement", {"query": query, "endDate": valuation_date},
                    root, f"item_{payload.get('item_id') or index}", valuation_date,
                )
            except Exception as exc:
                dump_json(root / f"item_{payload.get('item_id') or index}_error.json", {"error": type(exc).__name__, "query": query})
                raise
            rows = _extract_items(raw)
            focus = str(payload.get("name") or "")
            terms = [focus, *[str(item) for item in (payload.get("queries") or []) if str(item).strip()]]
            for row in rows:
                if not isinstance(row, dict):
                    continue
                day = _extract_date(row.get("date") or row.get("businessTime") or row.get("publishDate"))
                if not day or day > valuation_date:
                    continue
                body = next((excerpt for term in terms if term
                             if (excerpt := announcement_excerpt(row, term))), "")
                if not body:
                    body = announcement_excerpt(row)
                if not body:
                    continue
                found.append({
                    "event_id": str(row.get("event_id") or f"SEARCH-{len(found) + 1:03d}"),
                    "title": str(row.get("title") or ""),
                    "verified_facts": body,
                    "event_date": day,
                    "source_ref": str(row.get("url") or row.get("docId") or ""),
                })
        return found

    return search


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
    sector = sec["sector"]
    valuation_date = pb_inputs["valuation_date"]
    target_fy = int(pb_inputs["target_fiscal_year"])

    as_of_dt = date.fromisoformat(valuation_date[:10])
    start_dt = (as_of_dt - timedelta(days=365)).isoformat()

    latest_interim = pb_inputs.get("latest_interim") or {}
    latest_report_date = str(latest_interim.get("report_date") or "")

    log_root = evidence_dir(run_dir) / "mcp" / "pb_research"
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
                announcement = source_type == "announcement"
                args = ({"fullCode": full_code, "query": query, "topK": 5} if announcement else
                        {"query": query, "filterImage": True, "contentTypes": ["research_report"],
                         "topK": 6, "start_time": start_dt})
                raw = _query(api, source_type, args, log_root, qid, valuation_date)
                for h in _extract_items(raw):
                    raw_hits.append({
                        "source_type": source_type,
                        "title": str(h.get("title") or "").strip(),
                        "date": _extract_date(h.get("businessTime") or h.get("publishDate")),
                        "institution": company if announcement else str(h.get("institutionName") or h.get("author") or "").strip(),
                        "url": str(h.get("url") or h.get("displayUrl") or "").strip(),
                        "pointer": h.get("locations"),
                        "snippet": announcement_excerpt(h),
                    })
            except Exception as exc:
                retrieval_errors.append(f"{qid} 检索失败: {type(exc).__name__}: {exc}")
    finally:
        if client_ctx is not None:
            client_ctx.__exit__(None, None, None)

    events, excluded_after_cutoff = merge_events(
        raw_hits,
        valuation_date=valuation_date,
        start_dt=start_dt,
        latest_report_date=latest_report_date,
        target_fy=target_fy,
    )

    research_gaps: list[str] = []
    if retrieval_errors:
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
        "retrieval_status": "ok" if not retrieval_errors else ("partial" if len(retrieval_errors) < len(queries) else "failed"),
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
