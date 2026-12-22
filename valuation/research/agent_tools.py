"""P/E 研究工具调用、检索响应解析和日志。"""

from __future__ import annotations

import re
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from valuation.comein.comein import ComeinClient
from valuation.shared.io import dump_json

VECTOR_SNIPPET = 16000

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


def _parse_announcement(
    payload: Any,
    query_id: str,
    *,
    as_of: str = "",
) -> list[dict[str, Any]]:
    hits: list[dict[str, Any]] = []
    cutoff = str(as_of or "")[:10]
    for rec in _items(payload):
        if not isinstance(rec, dict):
            continue
        text = str(rec.get("chunkText") or rec.get("viewpoint") or rec.get("mainText") or "")
        if not text.strip():
            continue
        published = _biz_date(rec.get("businessTime") or rec.get("publishDate") or rec.get("date"))[:10]
        if cutoff and published and published > cutoff:
            continue
        hits.append(
            {
                "query_id": query_id,
                "title": str(rec.get("title") or "").strip(),
                "institution": str(rec.get("institutionName") or rec.get("author") or rec.get("companyName") or "").strip(),
                "date": published,
                "score": rec.get("score"),
                "doc_type": rec.get("docType") or "ANNOUNCEMENT_REPORT",
                "source": rec.get("source"),
                "doc_id": rec.get("docId") or rec.get("businessId"),
                "chunk_id": rec.get("chunkId"),
                "pointer": str(rec.get("url") or rec.get("displayUrl") or ""),
                "has_table": "<table" in text.lower(),
                "specs": _harvest_specs(text),
                "snippet": _keep_chunk(text),
                "content_type": "announcement",
            }
        )
    return hits


def _mcp_announcement_search(
    mcp: ComeinClient,
    calls: list[dict[str, Any]],
    log_root: Path,
    ticker: str,
    as_of: str = "",
):
    from valuation.financial_data.statements import canonical_code

    full_code = canonical_code(ticker)

    def search(query: str, allow_image: bool, query_id: str) -> list[dict[str, Any]]:
        del allow_image
        arguments = {"fullCode": full_code, "query": query, "topK": 6}
        print(
            f"[mcp] searchAnnouncementReport\n"
            f"      query={query}\n"
            f"      fullCode={full_code} topK=6",
            flush=True,
        )
        raw = _logged(
            calls,
            "searchAnnouncementReport",
            arguments,
            lambda: mcp.call("searchAnnouncementReport", arguments),
            allow_fail=True,
        )
        dump_json(log_root / f"searchAnnouncementReport_{query_id}.json", raw)
        if isinstance(raw, dict) and raw.get("error"):
            print(f"[mcp] 失败：{raw.get('error')}", flush=True)
        parsed = _parse_announcement(raw, query_id, as_of=as_of)
        print(f"[mcp] 公告解析后 {len(parsed)} 条进 agent", flush=True)
        return parsed

    return search


def _mcp_search_with_announcements(
    mcp: ComeinClient,
    calls: list[dict[str, Any]],
    log_root: Path,
    ticker: str,
    as_of: str = "",
):
    resource = _mcp_search(mcp, calls, log_root)
    announcement = _mcp_announcement_search(mcp, calls, log_root, ticker, as_of)

    def search(query: str, allow_image: bool, query_id: str) -> list[dict[str, Any]]:
        hits = resource(query, allow_image, query_id)
        hits.extend(announcement(query, allow_image, f"{query_id}_ann"))
        return _dedupe_vector(hits)

    return search


def _harvest_specs(*texts: str) -> list[str]:
    del texts
    return []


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


def _log(deps, text: str) -> None:
    if deps.verbose:
        print(text, flush=True)


def _log_messages(deps, messages) -> None:
    _log(deps, "[agent] 模型回合：")
    for msg in messages:
        kind = type(msg).__name__
        parts = getattr(msg, "parts", None) or []
        if not parts:
            _log(deps, f"  {kind}")
            continue
        for part in parts:
            name = type(part).__name__
            if hasattr(part, "tool_name"):
                args = getattr(part, "args", None) or getattr(part, "content", None)
                _log(deps, f"  {kind}.{name}  tool={part.tool_name}  args={args}")
            else:
                content = str(getattr(part, "content", "") or "")
                if content:
                    _log(deps, f"  {kind}.{name}: {content[:500]}")
