"""公共财报请求、证券匹配与估值截止日过滤。"""
from __future__ import annotations

from valuation.shared.io import evidence_dir

import re
from datetime import date
from pathlib import Path

from valuation.comein.errors import McpTransportError
from valuation.financial_data.field_aliases import CATALOG_VERSION, query_fields as catalog_fields, supplement_aliases
from valuation.shared.io import dump_json, load_json, logs_dir
from valuation.research.repair import fingerprint

def canonical_code(value):
    code = str(value).lower().replace('.sz', '').replace('.sh', '')
    if re.fullmatch(r'\d{6}', code):
        return ('sh' if code.startswith(('6', '9')) else 'bj' if code.startswith(('4', '8')) else 'sz') + code
    if code.endswith('.hk'):
        return 'hk' + code[:-3].zfill(5)
    if code.endswith('.us'):
        return 'us' + code[:-3]
    if code.startswith(('sz', 'sh', 'bj', 'hk', 'us')):
        return code
    return 'us' + code


def query_fields() -> list[str]:
    return catalog_fields()


def report_queries(year: int) -> list[dict]:
    return [
        {"fiscalYear": str(y), "reportType": report, "type": "year"}
        for y in range(year - 4, year + 2)
        for report in (("A", "Q1", "S1", "Q3") if y >= year - 1 else ("A",))
    ]


def request(mcp, tool: str, args: dict, directory: Path, as_of: str):
    import httpx
    import time

    key = fingerprint({"tool": tool, "arguments": args, "as_of": as_of})
    path = directory / f"{tool}_{key}.json"
    if path.exists():
        cached = load_json(path)["response"]
        if not _empty_payload(cached):
            return cached
    for attempt in range(3):
        try:
            response = mcp.call(tool, args)
        except (TimeoutError, httpx.TransportError, httpx.HTTPStatusError, McpTransportError) as exc:
            retryable_http = {429, 500, 502, 503, 504}
            if isinstance(exc, httpx.HTTPStatusError):
                retryable = exc.response.status_code in retryable_http
            elif isinstance(exc, McpTransportError):
                status = re.search(r"\bHTTP (\d{3})\b", str(exc))
                retryable = bool(status and int(status[1]) in retryable_http)
            else:
                retryable = True
            if attempt == 2 or not retryable:
                raise
            dump_json(directory / f"{tool}_{key}_retry_{attempt + 1}.json",
                      {"type": type(exc).__name__, "message": str(exc)})
            time.sleep(attempt + 1)
        else:
            if isinstance(response, dict) and str(response.get("code", 0)) not in {"0", "200"}:
                raise ValueError(f"{tool} 返回错误代码 {response.get('code')}")
            dump_json(path, {"request": args, "response": response})
            return response


def select_rows(payload: dict, ticker: str, as_of: str) -> list[dict]:
    code = canonical_code(ticker)
    if not isinstance(payload, dict) or not isinstance(payload.get("data"), list):
        raise ValueError("财务接口回包缺少财报列表")
    return [
        row for row in payload["data"]
        if isinstance(row, dict) and row.get("stockCode")
        and canonical_code(row["stockCode"]) == code
        and row.get("type") in {None, "", "当年累计"}
        and re.fullmatch(r"\d{4}-\d{2}-\d{2}", str(row.get("reportDate") or "")[:10])
        and str(row["reportDate"])[:10] <= as_of
        and str(row.get("publishDate") or "")[:10] <= as_of
    ]


def _empty_payload(payload) -> bool:
    if payload in (None, "", [], {}):
        return True
    if isinstance(payload, dict):
        data = payload.get("data")
        if data in (None, [], {}):
            return True
    return False


def _merge_payloads(parts: list[dict]) -> dict:
    rows = []
    seen = set()
    code = 0
    for part in parts:
        if not isinstance(part, dict):
            continue
        if str(part.get("code", 0)) not in {"0", "200"}:
            code = part.get("code", code)
        for row in part.get("data") or []:
            if not isinstance(row, dict):
                continue
            key = (row.get("stockCode"), row.get("reportPeriod"), row.get("reportDate"), row.get("publishDate"), row.get("type"))
            if key in seen:
                existing = next(item for item in rows if (
                    item.get("stockCode"), item.get("reportPeriod"), item.get("reportDate"),
                    item.get("publishDate"), item.get("type")) == key)
                names = {item.get("name") for item in existing.get("indicators") or []}
                for item in row.get("indicators") or []:
                    if item.get("name") not in names:
                        existing.setdefault("indicators", []).append(item)
                continue
            seen.add(key)
            rows.append(row)
    return {"code": code, "data": rows}


def fetch_statements(mcp, run_dir: Path, ticker: str, as_of: str, *, queries=None, periods=None, fields=None):
    search = list(fields or query_fields())
    args = {
        "querys": queries or [canonical_code(ticker)],
        "reportDates": periods or report_queries(date.fromisoformat(as_of).year),
        "searchData": search,
        "catalog_version": CATALOG_VERSION,
    }
    directory = evidence_dir(run_dir) / "financial_data"
    try:
        payload = request(mcp, "company_finance_search", {k: v for k, v in args.items() if k != "catalog_version"},
                          directory, as_of)
    except Exception as exc:
        if len(search) <= 1:
            raise
        dump_json(directory / "statement_split.json", {"reason": str(exc), "fields": len(search)})
        mid = max(1, len(search) // 2)
        left = fetch_statements(mcp, run_dir, ticker, as_of, queries=args["querys"], periods=args["reportDates"], fields=search[:mid])
        right = fetch_statements(mcp, run_dir, ticker, as_of, queries=args["querys"], periods=args["reportDates"], fields=search[mid:])
        payload = _merge_payloads([left, right])
    dump_json(directory / "statement_request.json", {
        "requested_code": canonical_code(ticker),
        "queries": args["querys"],
        "fields": len(search),
        "catalog_version": CATALOG_VERSION,
        "raw_rows": len((payload or {}).get("data") or []) if isinstance(payload, dict) else 0,
    })
    return payload


def attach_statements(facts: dict, rows: list[dict], additions: list[dict], run_dir: Path) -> None:
    """落盘报表明细供 DCF 等消费者读取，并提供年度现金流视图。"""
    from valuation.financial_data.foreign import quantity
    from valuation.financial_data.subjects import CASHFLOW_FIELDS

    cash = {}
    for name in CASHFLOW_FIELDS:
        series = []
        for period in facts["hist_periods"]:
            entries = [i for row in rows if row.get("reportPeriod") == period.replace("A", "Q4")
                       for i in row.get("indicators", []) if i.get("name") == name]
            entries.sort(key=lambda item: item.get("source") != "公告复核")
            series.append(next((v for item in entries if (v := quantity(item.get("value"))) is not None), None))
        cash[name] = series
    facts["cashflow"] = cash
    facts["financial_data_version"] = 1
    dump_json(run_dir / "financial_data" / "statements.json", {"data": rows})
    dump_json(run_dir / "financial_data" / "evidence.json", {"supplements": additions})


def fetch_missing_statements(mcp, run_dir, ticker, as_of, questions, *, queries=None):
    """只补查当前模型请求的科目与期间，仍按统一回包规则入库。"""
    filing_tasks = [
        (period, fields) for period, fields in questions.items()
        if re.fullmatch(r"\d{4}(?:A|Q[123]|S1|H1)", period)
    ]
    if not filing_tasks:
        return []
    fields = list(dict.fromkeys(
        alias for _, required in filing_tasks for name in required
        for alias in supplement_aliases(name)
    ))
    periods = [{"fiscalYear": period[:4], "reportType": period[4:].replace("H1", "S1").replace("Q2", "S1"),
                "type": "year"} for period, _ in filing_tasks]
    payload = fetch_statements(mcp, run_dir, ticker, as_of, queries=queries, periods=periods, fields=fields)
    return select_rows(payload, ticker, as_of)
