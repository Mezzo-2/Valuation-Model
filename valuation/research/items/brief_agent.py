"""制定研究方向、整理证据并生成简报。普通企业和金融企业都从这里进入。"""
from __future__ import annotations


def prepare(request: dict) -> dict:
    if request.get("role") == "cost" or request.get("item_id") == "cost":
        company = str(request.get("company") or "")
        return {
            "item_id": request["item_id"],
            "kind": request.get("kind") or "corporate",
            "role": "cost",
            "questions": ["毛利率、费用率、税费和少数股东是否代表完整财年，口径是否与合并收入一致"],
            "queries": [f"{company} 毛利率 费用率 所得税".strip()],
            "sufficient": True,
            "limit": "",
            "note": "成本专项研究沿用原成本研究。已经完成的分部预测只作上下文",
        }
    kind = request["kind"]
    if kind == "corporate" or request.get("live_research"):
        from valuation.research.segment_research.brief_agent import load_cached_brief, run_live_brief
        from valuation.research.segment_research.brief_agent import _load_segment
        from valuation.shared.io import load_json, spec_dir

        facts, notes_seg = _load_segment(request["run_dir"], request["item_id"])
        notes = load_json(spec_dir(request["run_dir"]) / "segment_split_notes.json")
        payload = load_cached_brief(request["run_dir"], request["item_id"], facts, notes_seg, notes)
        if payload is None:
            payload = run_live_brief(
                request["run_dir"],
                request["item_id"],
                reuse_search=True,
            )
        return {
            "item_id": request["item_id"],
            "kind": kind,
            "questions": _generic_questions(request),
            "sufficient": bool(payload),
            "limit": "" if payload else "简报未生成",
            "payload": payload,
        }
    return _generic_brief(request)


def item_terms(name: str) -> list[str]:
    return [name] if name else []


def _generic_questions(request: dict) -> list[str]:
    name = str(request.get("name") or request.get("item_id") or "该对象")
    return [f"{name}未来三个完整财年的关键驱动是什么，已有材料能否解释这些参数"]


def _event_text(payload) -> str:
    if isinstance(payload, dict):
        parts = [payload.get("verified_facts"), payload.get("snippet")]
    elif isinstance(payload, (list, tuple)):
        parts = list(payload[1:]) if len(payload) >= 2 else list(payload)
    else:
        parts = [payload]
    return " ".join(str(part) for part in parts if part)


def _has_item_history(request: dict) -> bool:
    from valuation.forecast.financial.schema import is_finite_number

    values = request.get("annual_actual")
    if values is None and isinstance(request.get("line"), dict):
        values = request["line"].get("actual")
    return any(is_finite_number(value) for value in values or [])


def _generic_brief(request: dict) -> dict:
    name = str(request.get("name") or "")
    company = str(request.get("company") or (request.get("inputs") or {}).get("security", {}).get("company") or "")
    questions = _generic_questions(request)
    queries = [f"{company} {name}".strip()]
    events = dict(request.get("events") or {})
    adopted: list[str] = []
    background: list[str] = []
    for event_id, payload in events.items():
        text = _event_text(payload)
        if name and name in text:
            adopted.append(event_id)
        else:
            background.append(event_id)
    search_notes: list = []
    search_error = ""
    asked = list(request.get("asked_queries") or [])
    pending = [query for query in queries if query not in asked]
    if not adopted and pending and callable(request.get("search")) and int(request.get("search_rounds") or 0) < 2:
        try:
            found = request["search"]({
                "item_id": request.get("item_id"), "name": name, "queries": pending,
            }) or []
        except Exception as exc:
            found = []
            search_error = type(exc).__name__
        request["search_rounds"] = int(request.get("search_rounds") or 0) + 1
        request["asked_queries"] = asked + pending
        search_notes = list(found)
        for row in search_notes:
            if not isinstance(row, dict) or not row.get("event_id"):
                continue
            event_id = str(row["event_id"])
            if not str(row.get("verified_facts") or "").strip():
                continue
            events[event_id] = row
            if name and name in _event_text(row):
                adopted.append(event_id)
            else:
                background.append(event_id)
    elif not adopted and pending:
        request["asked_queries"] = asked
    limit = ""
    if request.get("history_gaps"):
        limit = "；".join(request["history_gaps"])
        sufficient = False
    elif adopted or _has_item_history(request):
        sufficient = True
        if not adopted:
            limit = "没有直接解释该对象的证据，按已核实历史或明确假设推断三个完整财年"
            if search_error:
                limit = f"检索故障 {search_error}，不记为未披露。" + limit
            elif search_notes or request.get("search_rounds"):
                limit = "已补搜，仍无直接证据。" + limit
    else:
        sufficient = True
        limit = "补搜后仍无直接材料，按现有线索和明确假设给出三年预测"
        if not request.get("search_rounds") and not _has_item_history(request) and not adopted:
            sufficient = False
            limit = "尚未形成可采用的历史或估计基础"
    return {
        "item_id": request["item_id"],
        "kind": request.get("kind") or "financial",
        "name": request.get("name"),
        "questions": questions,
        "queries": queries,
        "adopted": adopted,
        "rejected": [],
        "background": background,
        "supplemental_events": {key: events[key] for key in adopted if key not in (request.get("events") or {})},
        "search_notes": search_notes,
        "search_rounds": int(request.get("search_rounds") or 0),
        "evidence": adopted,
        "sufficient": sufficient,
        "limit": limit,
        "annual_history": request.get("annual_actual"),
        "interim_reference": request.get("interim_reference"),
        "note": "中期数据只供对照，首年假设代表完整财年。证据不足时先补搜，补搜后仍须给出三年预测",
    }
