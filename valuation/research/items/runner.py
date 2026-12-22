"""每个独立研究对象只从 run_item 走完简报、预测、校验和保存。"""
from __future__ import annotations

import hashlib
import json

from valuation.research.items import brief_agent, forecast_agent
from valuation.research.items.schema import ItemSchemaError, validate_brief
from valuation.shared.io import dump_json, item_dir, load_json, logs_dir


def _jsonable(value) -> bool:
    if isinstance(value, (str, int, float, bool)) or value is None:
        return True
    if isinstance(value, list):
        return all(_jsonable(item) for item in value)
    if isinstance(value, dict):
        return all(isinstance(key, str) and _jsonable(item) for key, item in value.items())
    return False


def run_item(request: dict) -> dict:
    """第 6.2 节的唯一逐项入口。kind 只改变问题和预测方法。"""
    item_id = str(request["item_id"])
    run_dir = request["run_dir"]
    root = item_dir(run_dir, item_id)
    root.mkdir(parents=True, exist_ok=True)
    trace = logs_dir(run_dir) / "research" / root.name
    trace.mkdir(parents=True, exist_ok=True)
    request_summary = {}
    for key, value in request.items():
        if key in {"run_dir", "model_box"} or not _jsonable(value):
            continue
        if key in {"inputs", "research", "history", "events"}:
            encoded = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
            request_summary[key + "_sha256"] = hashlib.sha256(encoded).hexdigest()
        else:
            request_summary[key] = value
    dump_json(trace / "request.json", request_summary)

    brief = brief_agent.prepare(request)
    validate_brief(brief)
    brief_path = root / "brief.json"
    stored_brief = brief.get("payload") or brief
    try:
        unchanged = load_json(brief_path) == stored_brief
    except (OSError, ValueError):
        unchanged = False
    if not unchanged:
        dump_json(brief_path, stored_brief)
    try:
        forecast = forecast_agent.prepare(request, brief)
    except ItemSchemaError as exc:
        result = {"item_id": item_id, "status": "forecast_rejected", "brief": brief, "forecast": None, "errors": exc.errors}
        dump_json(trace / "trace.json", {"status": result["status"], "errors": exc.errors})
        return result
    if request["kind"] != "financial":
        forecast_path = root / "forecast.json"
        stored_forecast = forecast.get("card") or {k: v for k, v in forecast.items() if k != "line"}
        try:
            unchanged_forecast = load_json(forecast_path) == stored_forecast
        except (OSError, ValueError):
            unchanged_forecast = False
        if not unchanged_forecast:
            dump_json(forecast_path, stored_forecast)
    result = {"item_id": item_id, "status": "ok", "brief": brief, "forecast": forecast}
    details = {"status": "ok", "years": forecast.get("years")}
    if forecast.get("line", {}).get("prediction_origin"):
        details["prediction_origin"] = forecast["line"]["prediction_origin"]
        for key in ("evidence", "attempts", "search_rounds"):
            details[key] = forecast["line"].get(key)
    dump_json(trace / "trace.json", details)
    return result
