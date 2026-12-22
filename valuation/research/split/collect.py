"""拆分取数：年报父口径 + 向量检索，供收入拆分 agent 使用。"""

from __future__ import annotations

from valuation.shared.io import evidence_dir

from datetime import datetime
from decimal import Decimal
from itertools import combinations
from pathlib import Path
from typing import Any

from valuation.research.split.split_agent import SplitAgentDeps, run_revenue_split
from valuation.research.split.split_plan import (
    RESIDUAL_NAMES, missing_parent_years, money_sum, read_annual_parent_mapping, require_split_plan,
)
from valuation.shared.io import SMOKE_OUTPUT_DIR, dump_json, load_json, logs_dir, spec_dir
from valuation.comein.comein import ComeinClient
from valuation.shared.cli import run_dir_arg
from valuation.financial_data.fetch import parse_amount
from valuation.research.agent_tools import (
    _biz_date, _dedupe_vector, _logged, _mcp_search_with_announcements, _records,
)

MAX_VECTOR = 14
TOTAL_NAMES = frozenset({"合计", "总计", "主营业务合计", "分部合计"})


def run_live_split(run_dir: Path) -> dict[str, Any]:
    """拉年报父口径，调用一次收入拆分 agent，写出 split_plan.json。"""
    from valuation.financial_data.research_view import attach_research_view, statement_official
    facts = attach_research_view(load_json(spec_dir(run_dir) / "facts.json"))
    from valuation.shared.markets import is_foreign
    if is_foreign(facts) and not facts.get("currency"):
        raise SystemExit("财报币种尚未确认，先完成历史财务币种映射，再进行收入拆分。")
    company = str(facts.get("company") or "")
    ticker = str(facts.get("ticker") or "")
    full_code = official_full_code(ticker, str(facts.get("full_code") or ""))
    hist = list(facts["hist_periods"])
    fcst = list(facts["forecast_periods"])
    revenue = list(facts["income"]["营业收入"])
    years = [period[:4] for period in hist]
    log_root = evidence_dir(run_dir) / "mcp"
    calls: list[dict[str, Any]] = []
    as_of = datetime.now().isoformat(timespec="seconds")
    mapping_path = spec_dir(run_dir) / "annual_parent_mapping.json"
    mappings = read_annual_parent_mapping(mapping_path, ticker) if mapping_path.is_file() else []

    with ComeinClient() as mcp:
        official, official_names = _fetch_official(
            mcp, calls, log_root, full_code, years, revenue=revenue[-1] if revenue else None
        )
        if not official.get("rows"):
            official, official_names = statement_official(facts)
        history_rows = list(official.get("rows") or [])
        history_gaps = missing_parent_years(history_rows, hist, official_names)
        deps = SplitAgentDeps(
            company=company,
            ticker=ticker,
            forecast_years=[period[:4] for period in fcst],
            official_names=official_names,
            official_rows=history_rows,
            parent_history_gaps=history_gaps,
            search=_mcp_search_with_announcements(
                mcp, calls, log_root, ticker, str(facts.get("as_of") or as_of),
            ),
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
        "full_code": full_code,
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
    dump_json(evidence_dir(run_dir) / "split" / "split_pack.json", pack)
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
    resolved = official_full_code(ticker, full_code)
    root = out_dir or (SMOKE_OUTPUT_DIR / ticker)
    root.mkdir(parents=True, exist_ok=True)
    log_root = evidence_dir(root) / "mcp"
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
            search=_mcp_search_with_announcements(
                mcp, calls, log_root, ticker, as_of,
            ),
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
    dump_json(evidence_dir(root) / "split" / "split_pack.json", pack)
    dump_json(root / "logs" / "search_log.json", calls)
    return pack


def official_full_code(ticker: str, full_code: str = "") -> str:
    from valuation.financial_data.statements import canonical_code

    return canonical_code(ticker or full_code)


def _official_failed(payload: Any) -> bool:
    if not isinstance(payload, dict):
        return False
    code = str(payload.get("code") or payload.get("errorcode") or "").strip()
    return bool(code) and code not in {"0", "200"}


def _merge_official_rows(*groups: dict[str, Any]) -> dict[str, Any]:
    classify = next((item.get("item_classify") for item in groups if item.get("item_classify")), "")
    rows: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    for group in groups:
        for row in group.get("rows") or []:
            key = (str(row.get("period") or ""), str(row.get("name") or ""))
            if not key[0] or not key[1] or key in seen:
                continue
            seen.add(key)
            rows.append(row)
    return {"item_classify": classify, "rows": rows}


def _fetch_classify(mcp, calls, log_root: Path, full_code: str, years: list[str], classify: str, filename: str) -> dict[str, Any]:
    raw = _logged(
        calls,
        "get_main_business_segments",
        {
            "companyInfos": [{"fullCode": full_code}],
            "itemClassify": [classify],
            "reportDates": [{"fiscalYear": year} for year in years],
            "searchData": ["营业收入"],
        },
        lambda: mcp.main_business_segments(
            [{"fullCode": full_code}],
            [{"fiscalYear": year} for year in years],
            ["营业收入"],
            [classify],
        ),
    )
    dump_json(log_root / filename, raw)
    official = {"item_classify": classify, "rows": []} if _official_failed(raw) else _parse_official(raw, classify)
    if years:
        begin = f"{min(years)}-01-01"
        end = f"{max(years)}-12-31"
        ranged = _logged(
            calls,
            "get_main_business_segments",
            {
                "companyInfos": [{"fullCode": full_code}],
                "itemClassify": [classify],
                "reportDates": [{"beginDate": begin, "endDate": end}],
                "searchData": ["营业收入"],
            },
            lambda: mcp.call(
                "get_main_business_segments",
                {
                    "companyInfos": [{"fullCode": full_code}],
                    "itemClassify": [classify],
                    "reportDates": [{"beginDate": begin, "endDate": end}],
                    "searchData": ["营业收入"],
                },
            ),
        )
        dump_json(log_root / filename.replace(".json", "_range.json"), ranged)
        if not _official_failed(ranged):
            official = _merge_official_rows(official, _parse_official(ranged, classify))
    wanted = {str(year) for year in years}
    official["rows"] = [
        row for row in official.get("rows") or []
        if str(row.get("period") or "")[:4] in wanted
    ]
    return official


def _latest_total(official: dict[str, Any]) -> float | None:
    latest = _latest_year(official)
    totals = [
        row["revenue_yi"]
        for row in official.get("rows") or []
        if row.get("is_total") and (not latest or str(row.get("period") or "")[:4] == latest)
        and row.get("revenue_yi") is not None
    ]
    return float(totals[0]) if len(totals) == 1 else None


def _choose_official(candidates: list[dict[str, Any]], revenue: float | None) -> dict[str, Any]:
    nonempty = [item for item in candidates if item.get("rows")]
    if not nonempty:
        return {"item_classify": "", "rows": []}
    if revenue is not None:
        matched = []
        for item in nonempty:
            total = _latest_total(item)
            if total is not None and abs(total - float(revenue)) <= 0.05:
                matched.append(item)
        if matched:
            return matched[0]
    return nonempty[0]


def _fetch_official(
    mcp, calls, log_root: Path, full_code: str, years: list[str], revenue: float | None = None
) -> tuple[dict[str, Any], list[str]]:
    full_code = official_full_code(full_code, full_code)
    product = _fetch_classify(
        mcp, calls, log_root, full_code, years, "按产品", "get_main_business_segments.json"
    )
    industry = _fetch_classify(
        mcp, calls, log_root, full_code, years, "按行业", "get_main_business_segments_industry.json"
    )
    region = _fetch_classify(
        mcp, calls, log_root, full_code, years, "按地区", "get_main_business_segments_region.json"
    )
    official = _choose_official([product, industry, region], revenue)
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
    parents = {name.split(":", 1)[0] for name in names if ":" in name}
    top = [name for name in names if ":" not in name]
    if top and parents <= set(top):
        return top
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


def _annual_record(rec: dict[str, Any]) -> bool:
    begin = str(rec.get("actualBeginDate") or "")[:10]
    end = str(rec.get("actualEndDate") or "")[:10]
    if not begin or not end:
        return True
    try:
        from datetime import date
        span = (date.fromisoformat(end) - date.fromisoformat(begin)).days
    except ValueError:
        return True
    return span >= 300


def _parse_official(payload: Any, classify: str) -> dict[str, Any]:
    rows: list[dict[str, Any]] = []
    for rec in _records(payload):
        if not _annual_record(rec):
            continue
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
                from valuation.financial_data.foreign import quantity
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


def _market_and_code(full_code: str, ticker: str) -> tuple[str, str]:
    resolved = official_full_code(ticker, full_code)
    lowered = resolved.lower()
    for prefix in ("sz", "sh", "bj", "hk", "us"):
        if lowered.startswith(prefix):
            return prefix, resolved[len(prefix) :]
    return "us", resolved


if __name__ == "__main__":
    raise SystemExit(main())
