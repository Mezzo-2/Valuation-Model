"""拆分取数：年报父口径 + 向量检索，供收入拆分 agent 使用。"""

from __future__ import annotations

import re
from datetime import datetime, timedelta
from decimal import Decimal
from itertools import combinations
from pathlib import Path
from typing import Any

from valuation.segment_split.split_agent import SplitAgentDeps, run_revenue_split
from valuation.segment_split.split_plan import (
    RESIDUAL_NAMES, missing_parent_years, money_sum, read_annual_parent_mapping, require_split_plan,
)
from valuation.shared.io import OUTPUT_DIR, dump_json, load_json, logs_dir, spec_dir
from valuation.comein.comein import ComeinClient
from valuation.shared.cli import run_dir_arg
from valuation.historical_financials.fetch import parse_amount

MAX_VECTOR = 14
VECTOR_SNIPPET = 16000
TOTAL_NAMES = frozenset({"合计", "总计", "主营业务合计", "分部合计"})
REPORT_TYPES = frozenset({"REPORT", "FOREIGN_REPORT"})
IMAGE_TYPES = frozenset({"IMAGE"})
_SEGMENT = (
    "分业务",
    "分产品",
    "分部",
    "业务线",
    "分项收入",
    "营收拆分",
    "收入拆分",
    "收入构成",
    "主营构成",
)
_PNL = (
    "销售费用",
    "管理费用",
    "研发费用",
    "税金及附加",
    "资产总计",
    "负债合计",
    "少数股东损益",
)


def run_live_split(run_dir: Path) -> dict[str, Any]:
    """拉年报父口径，调用一次收入拆分 agent，写出 split_plan.json。"""
    facts = load_json(spec_dir(run_dir) / "facts.json")
    from valuation.shared.markets import is_foreign
    if is_foreign(facts) and not facts.get("currency"):
        raise SystemExit("财报币种尚未确认，先完成历史财务币种映射，再进行收入拆分。")
    company = str(facts.get("company") or "")
    ticker = str(facts.get("ticker") or "")
    full_code = str(facts.get("full_code") or "")
    hist = list(facts["hist_periods"])
    fcst = list(facts["forecast_periods"])
    revenue = list(facts["income"]["营业收入"])
    market, code = _market_and_code(full_code, ticker)
    years = [period[:4] for period in hist]
    log_root = logs_dir(run_dir) / "mcp"
    calls: list[dict[str, Any]] = []
    as_of = datetime.now().isoformat(timespec="seconds")
    mapping_path = spec_dir(run_dir) / "annual_parent_mapping.json"
    mappings = read_annual_parent_mapping(mapping_path, ticker) if mapping_path.is_file() else []

    with ComeinClient() as mcp:
        official, official_names = _fetch_official(
            mcp, calls, log_root, full_code or f"{market}{code}", years
        )
        history_rows = list(official.get("rows") or [])
        history_gaps = missing_parent_years(history_rows, hist, official_names)
        deps = SplitAgentDeps(
            company=company,
            ticker=ticker,
            forecast_years=[period[:4] for period in fcst],
            official_names=official_names,
            official_rows=history_rows,
            parent_history_gaps=history_gaps,
            search=_mcp_search(mcp, calls, log_root),
            run_dir=run_dir,
        )
        plan = run_revenue_split(deps)
        dump_json(log_root / "split_plan_raw.json", plan.model_dump())
        all_hits = list(deps.hits)
        vector_hits = _dedupe_vector(all_hits)[:MAX_VECTOR]
        queries = deps.queries

    payload = {
        "company": company,
        "ticker": ticker,
        "ts": as_of,
        **plan.model_dump(),
    }
    if mappings:
        payload["annual_parent_mapping"] = mappings
    canonical = require_split_plan(
        payload, hits=all_hits, official_rows=list(official.get("rows") or [])
    )
    dump_json(spec_dir(run_dir) / "split_plan.json", canonical)
    pack = {
        "company": company,
        "ticker": ticker,
        "full_code": full_code or f"{market}{code}",
        "as_of": as_of,
        "facts_slice": {
            "hist_periods": hist,
            "forecast_periods": fcst,
            "unit": facts.get("unit") or "亿元",
            "营业收入": revenue,
        },
        "official_segments": official,
        "parent_history_gaps": history_gaps,
        "split_plan": canonical,
        "vector_queries": queries,
        "vector_hits": vector_hits,
        "constraints": {
            "goal": "结合年度父项覆盖提出拆分名单，历史回填阶段核对证据并确认最终预测口径",
            "numbers_out_of_scope": "不填历史金额、不填预测数字",
        },
    }
    dump_json(logs_dir(run_dir) / "evidence" / "split_pack.json", pack)
    dump_json(logs_dir(run_dir) / "search_log.json", calls)
    dump_json(log_root / "split_calls.json", calls)
    return pack


def fetch_split_evidence(run_dir: Path) -> dict[str, Any]:
    return run_live_split(run_dir)


def run_split_smoke(
    company: str,
    ticker: str,
    *,
    out_dir: Path | None = None,
    full_code: str = "",
) -> dict[str, Any]:
    """只跑拆分判断：拉年报父口径 + 检索，不依赖 historical_financials。"""
    from valuation.shared.env import load_env

    load_env()
    now = datetime.now()
    last = now.year - 1
    years = [str(last - 2), str(last - 1), str(last)]
    forecast_years = [str(last + 1), str(last + 2), str(last + 3)]
    market, code = _market_and_code(full_code, ticker)
    resolved = full_code or f"{market}{code}"
    root = out_dir or (OUTPUT_DIR / "smoke" / ticker)
    root.mkdir(parents=True, exist_ok=True)
    log_root = root / "logs" / "mcp"
    log_root.mkdir(parents=True, exist_ok=True)
    calls: list[dict[str, Any]] = []
    as_of = now.isoformat(timespec="seconds")

    print(f"[official] 调 get_main_business_segments  fullCode={resolved}  years={years}", flush=True)
    with ComeinClient() as mcp:
        official, official_names = _fetch_official(mcp, calls, log_root, resolved, years)
        print(f"[official] 最新年报父口径：{official_names or '（空）'}", flush=True)
        for row in official.get("rows") or []:
            if row.get("is_total"):
                continue
            print(f"  {row.get('period')}  {row.get('name')}  {row.get('revenue_yi')}", flush=True)
        deps = SplitAgentDeps(
            company=company,
            ticker=ticker,
            forecast_years=forecast_years,
            official_names=official_names,
            official_rows=list(official.get("rows") or []),
            search=_mcp_search(mcp, calls, log_root),
        )
        plan = run_revenue_split(deps)
        all_hits = list(deps.hits)
        vector_hits = _dedupe_vector(all_hits)[:MAX_VECTOR]
        queries = deps.queries

    payload = {"company": company, "ticker": ticker, "ts": as_of, **plan.model_dump()}
    canonical = require_split_plan(
        payload, hits=all_hits, official_rows=list(official.get("rows") or [])
    )
    plan_path = root / "split_plan.json"
    dump_json(plan_path, canonical)
    pack = {
        "company": company,
        "ticker": ticker,
        "full_code": resolved,
        "as_of": as_of,
        "official_segments": official,
        "split_plan": canonical,
        "vector_queries": queries,
        "vector_hits": vector_hits,
        "plan_path": str(plan_path),
    }
    dump_json(root / "logs" / "evidence" / "split_pack.json", pack)
    dump_json(root / "logs" / "search_log.json", calls)
    return pack


def _fetch_official(mcp, calls, log_root: Path, full_code: str, years: list[str]) -> tuple[dict[str, Any], list[str]]:
    official_raw = _logged(
        calls,
        "get_main_business_segments",
        {
            "companyInfos": [{"fullCode": full_code}],
            "itemClassify": ["按产品"],
            "reportDates": [{"fiscalYear": year} for year in years],
            "searchData": ["营业收入"],
        },
        lambda: mcp.main_business_segments(
            [{"fullCode": full_code}],
            [{"fiscalYear": year} for year in years],
            ["营业收入"],
            ["按产品"],
        ),
    )
    dump_json(log_root / "get_main_business_segments.json", official_raw)
    official = _parse_official(official_raw, "按产品")
    if not official["rows"]:
        industry_raw = _logged(
            calls,
            "get_main_business_segments",
            {
                "companyInfos": [{"fullCode": full_code}],
                "itemClassify": ["按行业"],
                "reportDates": [{"fiscalYear": year} for year in years],
                "searchData": ["营业收入"],
            },
            lambda: mcp.main_business_segments(
                [{"fullCode": full_code}],
                [{"fiscalYear": year} for year in years],
                ["营业收入"],
                ["按行业"],
            ),
        )
        dump_json(log_root / "get_main_business_segments_industry.json", industry_raw)
        official = _parse_official(industry_raw, "按行业")
    return official, _product_names(official, latest_only=True)


def main() -> int:
    run_dir, _ = run_dir_arg()
    pack = run_live_split(run_dir)
    plan = pack.get("split_plan") or {}
    print(
        f"split: caliber={plan.get('caliber')} "
        f"segments={len(plan.get('segments') or [])} "
        f"queries={len(pack.get('vector_queries') or [])}"
    )
    print(f"plan: {spec_dir(run_dir) / 'split_plan.json'}")
    return 0


def _mcp_typed_search(
    mcp: ComeinClient,
    calls: list[dict[str, Any]],
    log_root: Path,
    *,
    start: str | None = None,
):
    """单类 contentTypes 检索。brief_agent 按信息缺口控制多轮召回。"""
    start = start or (datetime.now() - timedelta(days=365 * 3)).strftime("%Y-%m-%d")

    def search(
        query: str,
        allow_image: bool,
        query_id: str,
        content_type: str,
    ) -> list[dict[str, Any]]:
        arguments = {
            "query": query,
            "filterImage": not allow_image,
            "start_time": start,
            "topK": 15,
            "contentTypes": [content_type],
        }
        print(
            f"[mcp] searchComeinResource\n"
            f"      query={query}\n"
            f"      type={content_type} filterImage={arguments['filterImage']} "
            f"start={start} topK=15",
            flush=True,
        )
        raw = _logged(
            calls,
            "searchComeinResource",
            arguments,
            lambda: mcp.search_comein_resource(**arguments),
            allow_fail=True,
        )
        dump_json(log_root / f"searchComeinResource_{query_id}.json", raw)
        if isinstance(raw, dict) and raw.get("error"):
            print(f"[mcp] 失败：{raw.get('error')}", flush=True)
        parsed = _parse_vector(
            raw, query_id, allow_image=allow_image, content_type=content_type
        )
        print(f"[mcp] 解析后 {len(parsed)} 条进 agent", flush=True)
        return parsed

    return search


def _mcp_search(mcp: ComeinClient, calls: list[dict[str, Any]], log_root: Path):
    start = (datetime.now() - timedelta(days=365 * 3)).strftime("%Y-%m-%d")
    types = ["domestic_report", "foreign_report"]

    def search(query: str, allow_image: bool, query_id: str) -> list[dict[str, Any]]:
        arguments = {
            "query": query,
            "filterImage": not allow_image,
            "start_time": start,
            "topK": 15,
            "contentTypes": types,
        }
        print(
            f"[mcp] searchComeinResource\n"
            f"      query={query}\n"
            f"      filterImage={arguments['filterImage']} start={start} topK=15 types={types}",
            flush=True,
        )
        raw = _logged(
            calls,
            "searchComeinResource",
            arguments,
            lambda: mcp.search_comein_resource(**arguments),
            allow_fail=True,
        )
        dump_json(log_root / f"searchComeinResource_{query_id}.json", raw)
        if isinstance(raw, dict) and raw.get("error"):
            print(f"[mcp] 失败：{raw.get('error')}", flush=True)
        parsed = _parse_vector(raw, query_id, allow_image=allow_image)
        print(f"[mcp] 解析后 {len(parsed)} 条进 agent", flush=True)
        return parsed

    return search


def _harvest_specs(*texts: str) -> list[str]:
    del texts
    return []


def _latest_year(official: dict[str, Any]) -> str:
    years: list[str] = []
    for row in official.get("rows") or []:
        period = str(row.get("period") or "")
        year = period[:4]
        if year.isdigit():
            years.append(year)
    return max(years) if years else ""


def _product_names(official: dict[str, Any], *, latest_only: bool = True) -> list[str]:
    latest = _latest_year(official) if latest_only else ""
    rows = official.get("rows") or []
    if latest:
        current = [row for row in rows if str(row.get("period") or "")[:4] == latest]
        if parents := _reconciled_parent_names(current):
            return parents
    names: list[str] = []
    seen: set[str] = set()
    for row in official.get("rows") or []:
        period = str(row.get("period") or "")
        if latest and period[:4] != latest:
            continue
        name = str(row.get("name") or "").strip()
        if not name or name in TOTAL_NAMES or name in RESIDUAL_NAMES or name in seen:
            continue
        seen.add(name)
        names.append(name)
    return names


def _reconciled_parent_names(rows: list[dict]) -> list[str]:
    """Recover a single overlapping detail group from flat disclosure rows."""
    totals = [row["revenue_yi"] for row in rows if row.get("is_total")]
    detail = {row["name"]: row["revenue_yi"] for row in rows if not row.get("is_total")}
    if len(totals) != 1 or len(detail) != len(rows) - 1 or not 3 <= len(detail) <= 16:
        return []
    if any(value <= 0 for value in detail.values()):
        return []
    total = money_sum(totals)
    excess = money_sum(list(detail.values())) - total
    if excess <= 0:
        return []
    # The omitted rows must add back to a retained parent, and the retained rows to the reported total.
    tolerance = Decimal("0.0001")
    for size in range(2, len(detail) - 1):
        candidates = []
        for subset in combinations(detail, size):
            omitted = set(detail) - set(subset)
            if (abs(money_sum([detail[name] for name in subset]) - total) <= tolerance
                    and sum(abs(money_sum([detail[name]]) - excess) <= tolerance for name in subset) == 1
                    and not omitted <= RESIDUAL_NAMES):
                candidates.append(subset)
        if candidates:
            return list(candidates[0]) if len(candidates) == 1 else []
    return []


def _parse_official(payload: Any, classify: str) -> dict[str, Any]:
    rows: list[dict[str, Any]] = []
    for rec in _records(payload):
        year = str(rec.get("fiscalYear") or rec.get("year") or "")
        period = f"{year}A" if year.isdigit() else year
        indicators = rec.get("indicators") if isinstance(rec.get("indicators"), list) else [rec]
        for item in indicators:
            if not isinstance(item, dict):
                continue
            name = str(item.get("segmentName") or item.get("itemName") or item.get("name") or "").strip()
            indicator = str(item.get("indicatorName") or item.get("name") or "")
            if indicator and indicator != "营业收入" and "segmentName" not in item:
                continue
            raw = item.get("value") or item.get("营业收入") or item.get("revenue")
            amount = parse_amount(raw)
            if amount is None:
                from valuation.historical_financials.foreign import quantity
                amount = quantity(raw)
            if not name or amount is None:
                continue
            rows.append(
                {
                    "period": period,
                    "name": name,
                    "classify": classify,
                    "revenue_yi": amount,
                    "revenue_raw": raw,
                    "is_total": name in TOTAL_NAMES,
                    "source_tool": "get_main_business_segments",
                    "publish_date": _biz_date(rec.get("publishDate")),
                }
            )
    return {"item_classify": classify, "rows": rows}


def _parse_vector(
    payload: Any,
    query_id: str,
    *,
    allow_image: bool = False,
    content_type: str = "",
) -> list[dict[str, Any]]:
    hits: list[dict[str, Any]] = []
    allowed = REPORT_TYPES | {""}
    if allow_image:
        allowed |= IMAGE_TYPES
    loose = content_type in {"minutes", "comment", "article"}
    for rec in _items(payload):
        if not isinstance(rec, dict):
            continue
        doc = str(rec.get("docType") or "").upper()
        if not loose and doc not in allowed:
            continue
        if loose and not allow_image and doc == "IMAGE":
            continue
        text = str(rec.get("chunkText") or rec.get("viewpoint") or rec.get("mainText") or "")
        if not text.strip():
            continue
        if not loose and _is_forecast_sheet(text):
            continue
        hits.append(
            {
                "query_id": query_id,
                "title": str(rec.get("title") or "").strip(),
                "institution": str(rec.get("institutionName") or rec.get("author") or "").strip(),
                "date": _biz_date(rec.get("businessTime")),
                "score": rec.get("score"),
                "doc_type": rec.get("docType"),
                "source": rec.get("source"),
                "doc_id": rec.get("docId") or rec.get("businessId"),
                "chunk_id": rec.get("chunkId"),
                "pointer": str(rec.get("url") or rec.get("displayUrl") or ""),
                "has_table": "<table" in text.lower(),
                "specs": _harvest_specs(text),
                "snippet": _keep_chunk(text),
                "content_type": content_type,
            }
        )
    return hits


def _dedupe_vector(hits: list[dict[str, Any]]) -> list[dict[str, Any]]:
    best: dict[str, dict[str, Any]] = {}
    for hit in hits:
        key = str(hit.get("chunk_id") or hit.get("pointer") or hit.get("title") or "")
        if not key:
            key = f"{hit.get('title')}|{hit.get('date')}|{len(hit.get('snippet') or '')}"
        prev = best.get(key)
        if prev is None or _vector_rank(hit) > _vector_rank(prev):
            merged = dict(hit)
            if prev and prev.get("query_id") != hit.get("query_id"):
                merged["query_id"] = "+".join(
                    sorted({str(prev.get("query_id") or ""), str(hit.get("query_id") or "")})
                )
            best[key] = merged
    return sorted(best.values(), key=_vector_rank, reverse=True)


_LINE_INCOME = re.compile(r"(?:业务|设备|产品|器件|板块).{0,12}(?:营业收入|营收|收入)")


def _is_forecast_sheet(text: str) -> bool:
    """仅过滤纯公司级三表附表；含分业务/分项收入或正常盈利预测讨论的切片保留。"""
    if any(token in text for token in _SEGMENT) or _LINE_INCOME.search(text):
        return False
    if sum(token in text for token in _PNL) >= 3 and "营业收入" in text:
        return True
    return False


def _vector_rank(hit: dict[str, Any]) -> tuple[int, int, int, float]:
    text = str(hit.get("snippet") or "")
    income = 1 if _LINE_INCOME.search(text) else 0
    segment = 1 if any(token in text for token in _SEGMENT) else 0
    table = 1 if hit.get("has_table") or "<table" in text.lower() else 0
    return (income, segment, table, float(hit.get("score") or 0))


def _keep_chunk(text: str) -> str:
    text = str(text or "").strip()
    if len(text) <= VECTOR_SNIPPET:
        return text
    return text[: VECTOR_SNIPPET - 1] + "…"


def _biz_date(value: Any) -> str:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        seconds = value / 1000 if value > 1e11 else value
        try:
            return datetime.fromtimestamp(seconds).strftime("%Y-%m-%d")
        except (OSError, OverflowError, ValueError):
            return ""
    return str(value or "")[:19]


def _items(payload: Any) -> list[Any]:
    if isinstance(payload, list):
        return payload
    if isinstance(payload, dict):
        for key in ("result", "data", "list", "records", "items", "content"):
            value = payload.get(key)
            if isinstance(value, list):
                return value
    return _records(payload)


def _records(payload: Any) -> list[dict[str, Any]]:
    found: list[dict[str, Any]] = []

    def walk(node: Any) -> None:
        if isinstance(node, list):
            if node and all(isinstance(item, dict) for item in node):
                found.extend(item for item in node if isinstance(item, dict))
                return
            for item in node:
                walk(item)
            return
        if isinstance(node, dict):
            for key in ("data", "list", "records", "items", "content"):
                if key in node:
                    walk(node[key])
                    if found:
                        return

    walk(payload)
    return found


def _market_and_code(full_code: str, ticker: str) -> tuple[str, str]:
    code = (full_code or ticker).strip()
    lowered = code.lower()
    for prefix in ("sz", "sh", "bj", "hk", "us"):
        if lowered.startswith(prefix):
            return prefix, code[len(prefix) :]
    if ticker.startswith("6"):
        return "sh", ticker
    if ticker.startswith(("4", "8", "9")):
        return "bj", ticker
    return "sz", ticker


def _logged(
    calls: list[dict[str, Any]],
    tool: str,
    arguments: dict[str, Any],
    fn,
    allow_fail: bool = False,
):
    try:
        result = fn()
    except Exception as exc:
        calls.append({"tool": tool, "arguments": arguments, "ok": False, "hits": 0, "error": str(exc)})
        if allow_fail:
            return {"error": str(exc)}
        raise
    hits = _hit_count(result)
    calls.append({"tool": tool, "arguments": arguments, "ok": True, "hits": hits})
    return result


def _hit_count(payload: Any) -> int:
    return len(_items(payload)) if not isinstance(payload, dict) or "error" not in payload else 0


if __name__ == "__main__":
    raise SystemExit(main())
